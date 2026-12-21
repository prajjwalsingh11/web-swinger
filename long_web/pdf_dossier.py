"""Pillar 6: Automated NSE PDF Deep-Dossier (pypdf + Gemini with strict caching)."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from io import BytesIO
from pathlib import Path
from typing import Any, Optional

import pypdf
import requests
from google import genai
from google.genai import types

from . import db

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/pdf,*/*",
    "Referer": "https://www.nseindia.com/",
}

PRIORITY_KEYWORDS = (
    "guidance",
    "outlook",
    "capex",
    "commissioning",
    "capacity",
    "utilisation",
    "utilization",
    "order book",
    "backlog",
    "margin",
    "ebitda",
    "usfda",
    "fda",
    "oai",
    "tariff",
    "customer concentration",
    "top customer",
    "product mix",
    "approval",
    "patent",
    "cdmo",
    "mou",
    "firm order",
    "l1",
    "debt",
    "guidance revised",
    "withdrawn",
)

DOSSIER_SYSTEM_PROMPT = """You are an institutional Indian equity forensic & fundamental analyst grading Pillar 6 (max 15 points) from an NSE Investor Presentation, Concall Transcript, or Results Press Release.

Be strict, skeptical of management spin, and cite concrete numbers/facts from the provided text ONLY. Do NOT hallucinate facts not present in the document.

Score these exact 5 dimensions:
1. capex_utilization (0 to 3): Concrete commissioning timelines, utilization ramp, ROCE/asset-turn visibility. (0 if vague/none, 3 if specific funded projects ramping with clear payback.)
2. approvals_product_mix (0 to 3): Regulatory approvals, export/high-margin mix shift, new product commercialization, pricing power.
3. management_say_do (-4 to 4): Compare any prior guidance provided against actual reported metrics or consistency within the filing. Award +3/+4 for beating/raising concrete guidance; 0 to +2 if neutral/limited prior baseline; -4 if guidance was lowered, deferred repeatedly, or withdrawn.
4. order_book_quality (0 to 3): Firm binding Purchase Orders / multi-year visibility with funded customers. Strictly give 0 if only MoUs, LoIs, L1 bids, or no firm order book disclosed.
5. concentration_supply_risk (-5 to 2): +2 if well-diversified with clean regulatory/supply chain; 0 if neutral/undisclosed; -2 to -5 if Top-1 customer >35%, active USFDA OAI/warning letter, severe raw-material/tariff hit, or major customer loss.

Return ONLY valid JSON with this exact shape:
{
  "capex_utilization": 0,
  "approvals_product_mix": 0,
  "management_say_do": 0,
  "order_book_quality": 0,
  "concentration_supply_risk": 0,
  "thesis_bullets": ["crisp concrete bullet 1", "crisp concrete bullet 2"],
  "key_risk": "one crisp concrete risk sentence",
  "guidance_summary": "short extracted guidance/outlook for future say-do tracking",
  "red_flags": ["flag1 if any"],
  "evidence_notes": "concise 2-sentence justification citing concrete figures"
}"""


def _load_json(path: Path | str) -> dict[str, Any]:
    p = Path(path)
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _extract_prioritized_pdf_text(pdf_bytes: bytes, max_chars: int = 30000) -> tuple[str, int]:
    """Extract PDF text prioritizing slides/pages with guidance, capex, order book, margins, risks."""
    reader = pypdf.PdfReader(BytesIO(pdf_bytes))
    num_pages = len(reader.pages)
    scored_pages: list[tuple[int, int, str]] = []
    for idx, page in enumerate(reader.pages[:60]):
        try:
            txt = (page.extract_text() or "").strip()
        except Exception:
            continue
        if len(txt) < 40:
            continue
        tl = txt.lower()
        hits = sum(2 if kw in ("guidance", "order book", "capex", "usfda", "tariff", "oai") else 1 for kw in PRIORITY_KEYWORDS if kw in tl)
        # Mild boost for executive summary / opening slides
        if idx < 4:
            hits += 2
        scored_pages.append((hits, idx, f"[Page {idx + 1}]\n{txt}"))

    if not scored_pages:
        # WAVE2_SCANNED_PDF_GUARD: explicit marker when PDF is image-only/scanned
        return ("__SCANNED_PDF_MANUAL_CHECK__" if num_pages > 0 else ""), num_pages

    scored_pages.sort(key=lambda x: (-x[0], x[1]))
    chosen: list[tuple[int, str]] = []
    total = 0
    for hits, idx, block in scored_pages:
        if total + len(block) > max_chars:
            rem = max_chars - total
            if rem > 500:
                chosen.append((idx, block[:rem]))
                total += rem
            break
        chosen.append((idx, block))
        total += len(block)

    # Restore document reading order
    chosen.sort(key=lambda x: x[0])
    joined = "\n\n".join(b for _, b in chosen)
    if len(joined.strip()) < 300 and num_pages > 0:
        return "__SCANNED_PDF_MANUAL_CHECK__", num_pages
    return joined, num_pages


def record_and_compare_say_do_guidance(conn: Any, symbol: str, doc_date: str, summary_text: str) -> Optional[str]:
    """WAVE2_SAY_DO_MEMORY: Store quarterly guidance snippets and return prior promise for Say-Do comparison."""
    try:
        from long_web import db as _mb_db
        key = f"say_do_history:{symbol.upper()}"
        hist = _mb_db.get_kv(conn, key) or {"entries": []}
        entries = list(hist.get("entries") or [])
        prior = next((e for e in reversed(entries) if e.get("date") != doc_date), None)
        if summary_text and not any(e.get("date") == doc_date for e in entries):
            entries.append({"date": doc_date, "guidance": summary_text[:500]})
            _mb_db.set_kv(conn, key, {"entries": entries[-6:]})
        return f"Prior ({prior['date']}): {prior['guidance']}" if prior else None
    except Exception:
        return None


def _download_pdf(url: str, dest: Path) -> Optional[bytes]:
    if dest.exists() and dest.stat().st_size > 10_000:
        return dest.read_bytes()
    try:
        time.sleep(0.8)
        r = requests.get(url, headers=BROWSER_HEADERS, timeout=25)
        if r.status_code == 200 and len(r.content) > 5_000 and r.content[:4] == b"%PDF":
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(r.content)
            return r.content
    except Exception:
        return None
    return None


def _parse_json_obj(raw_text: str) -> dict[str, Any]:
    s = (raw_text or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s, flags=re.I)
        s = re.sub(r"\s*```$", "", s)
    try:
        obj = json.loads(s)
        return obj if isinstance(obj, dict) else {}
    except Exception:
        m = re.search(r"\{.*\}", s, re.S)
        if m:
            try:
                obj = json.loads(m.group(0))
                return obj if isinstance(obj, dict) else {}
            except Exception:
                pass
    return {}


def _clamp(val: Any, lo: float, hi: float) -> float:
    try:
        f = float(val)
    except Exception:
        return 0.0
    return max(lo, min(hi, round(f, 1)))


def _call_gemini_dossier(
    client: genai.Client,
    models_chain: list[str],
    prompt: str,
) -> tuple[dict[str, Any], str]:
    config = types.GenerateContentConfig(
        system_instruction=DOSSIER_SYSTEM_PROMPT,
        temperature=0.0,
        response_mime_type="application/json",
    )
    last_exc: Optional[Exception] = None
    for model_name in models_chain:
        for attempt in range(2):
            try:
                resp = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=config,
                )
                txt = getattr(resp, "text", None) or ""
                parsed = _parse_json_obj(txt)
                if parsed:
                    return parsed, model_name
                raise ValueError("Empty/invalid JSON returned by Gemini")
            except Exception as exc:
                last_exc = exc
                msg = str(exc).lower()
                if any(k in msg for k in ("not found", "unsupported", "invalid model", "404")):
                    break
                if attempt == 0 and any(k in msg for k in ("429", "quota", "timeout", "503", "500")):
                    time.sleep(15)
                    continue
                break
    raise RuntimeError(f"All Gemini models failed for Pillar 6 dossier: {last_exc}")


def _build_score_from_extracted(ext: dict[str, Any]) -> tuple[float, float, list[str]]:
    c1 = _clamp(ext.get("capex_utilization"), 0.0, 3.0)
    c2 = _clamp(ext.get("approvals_product_mix"), 0.0, 3.0)
    c3 = _clamp(ext.get("management_say_do"), -4.0, 4.0)
    c4 = _clamp(ext.get("order_book_quality"), 0.0, 3.0)
    c5 = _clamp(ext.get("concentration_supply_risk"), -5.0, 2.0)
    raw_total = c1 + c2 + c3 + c4 + c5
    p6_score = round(max(0.0, min(15.0, raw_total)), 1)
    rflags = [str(x) for x in (ext.get("red_flags") or []) if x]
    return p6_score, c3, rflags


def _select_best_docs(pdf_docs: list[dict[str, Any]], max_docs: int = 2) -> list[dict[str, Any]]:
    """Pick up to 2 substantive docs, preferring 1 latest PPT + 1 latest CONCALL."""
    if not pdf_docs:
        return []
    ppts = [d for d in pdf_docs if d.get("doc_type") == "PPT"]
    concalls = [d for d in pdf_docs if d.get("doc_type") == "CONCALL"]
    prs = [d for d in pdf_docs if d.get("doc_type") == "RESULTS_PR"]

    picked: list[dict[str, Any]] = []
    seen_seq: set[str] = set()
    for bucket in (ppts, concalls, prs):
        if bucket and len(picked) < max_docs:
            d = bucket[0]
            if d["seq_id"] not in seen_seq:
                picked.append(d)
                seen_seq.add(d["seq_id"])
    # Fill remaining slot with next newest PPT/CONCALL
    for d in pdf_docs:
        if len(picked) >= max_docs:
            break
        if d["seq_id"] not in seen_seq:
            picked.append(d)
            seen_seq.add(d["seq_id"])
    return picked


def run_pillar6_dossiers(
    conn: sqlite3.Connection,
    candidates: list[dict[str, Any]],
    cfg: dict[str, Any],
    max_candidates: int = 5,
    max_docs_per_sym: int = 2,
    secrets_path: Path | str = "config/secrets.json",
    ai_config_path: Path | str = "config/ai_config.json",
) -> dict[str, dict[str, Any]]:
    """Grade Pillar 6 PDF dossiers for Top N forensic-clean candidates with strict SQLite caching."""
    secrets = _load_json(secrets_path)
    api_key = str(secrets.get("gemini_api_key") or "").strip()
    ai_cfg = _load_json(ai_config_path)
    models_chain: list[str] = []
    for m in [ai_cfg.get("primary_model", "gemini-4-hydrogen")] + list(ai_cfg.get("fallback_models") or ["gemini-3.8-flash", "gemini-3.6-flash"]):
        ms = str(m or "").strip()
        if ms and ms not in models_chain:
            models_chain.append(ms)

    # Filter strictly forensic-clean, rank by Phase-1 score (P1+P2+P3+P4+P5)
    eligible = [c for c in candidates if not c.get("kill_reasons")]
    eligible.sort(key=lambda c: -float(c.get("phase1_score") or 0.0))
    top_n = eligible[:max_candidates]

    pdf_cache_dir = Path(cfg["paths"]["mb_cache_dir"]) / "pdf_dossiers"
    pdf_cache_dir.mkdir(parents=True, exist_ok=True)
    delay_s = float(ai_cfg.get("delay_between_calls_sec", 15))
    client: Optional[genai.Client] = None
    live_calls_made = 0

    out: dict[str, dict[str, Any]] = {}
    for cand in top_n:
        sym = cand["symbol"]
        aux_rec = db.get_aux(conn, sym)
        reg30 = (aux_rec.get("aux") or {}).get("reg30") or {}
        pdf_docs = reg30.get("pdf_docs") or []
        picked_docs = _select_best_docs(pdf_docs, max_docs=max_docs_per_sym)

        if not picked_docs:
            out[sym] = {
                "p6_score": 0.0,
                "say_do_score": 0.0,
                "docs_graded": 0,
                "cache_hits": 0,
                "thesis_bullets": [],
                "key_risk": "No recent NSE PPT/Concall PDF available.",
                "red_flags": [],
                "details": [],
            }
            continue

        # Load prior dossier guidance for Say-Do comparison
        prior_rows = db.get_latest_llm_dossiers(conn, sym, limit=3)
        prior_guidance = ""
        for pr in prior_rows:
            try:
                pe = json.loads(pr.get("extracted_json") or "{}")
                gs = pe.get("guidance_summary")
                if gs:
                    prior_guidance = f"Prior filing ({pr.get('filing_date')}, {pr.get('doc_type')}): {gs}"
                    break
            except Exception:
                continue

        # Load latest 2 quarters actuals for grounding
        q_rows = conn.execute(
            "SELECT period_end, revenue_cr, ebitda_cr, opm_pct, pat_cr FROM quarterly_financials WHERE symbol = ? ORDER BY period_end DESC LIMIT 2",
            (sym,),
        ).fetchall()
        actuals_txt = "\n".join(
            f"  Q ending {r['period_end']}: Rev=₹{r['revenue_cr']} Cr, EBITDA=₹{r['ebitda_cr']} Cr, OPM={r['opm_pct']}%, PAT=₹{r['pat_cr']} Cr"
            for r in q_rows
        )

        doc_results: list[dict[str, Any]] = []
        cache_hits = 0
        for doc in picked_docs:
            seq_id = str(doc["seq_id"])
            cached = db.get_llm_dossier(conn, sym, seq_id)
            if cached:
                cache_hits += 1
                try:
                    ext = json.loads(cached.get("extracted_json") or "{}")
                except Exception:
                    ext = {}
                try:
                    rflags = json.loads(cached.get("red_flags_json") or "[]")
                except Exception:
                    rflags = []
                doc_results.append(
                    {
                        "seq_id": seq_id,
                        "doc_type": cached.get("doc_type"),
                        "filing_date": cached.get("filing_date"),
                        "p6_score": float(cached.get("p6_score") or 0.0),
                        "say_do_score": float(cached.get("say_do_score") or 0.0),
                        "model_used": cached.get("model_used"),
                        "extracted": ext,
                        "red_flags": rflags,
                        "cached": True,
                    }
                )
                print(f"    [P6] {sym} seq={seq_id} ({doc['doc_type']}) -> CACHE HIT ({cached.get('p6_score')}/15)")
                continue

            if not api_key:
                print(f"    [P6] {sym} seq={seq_id}: skipped (missing gemini_api_key)")
                continue

            pdf_path = pdf_cache_dir / f"{sym}_{seq_id}.pdf"
            pdf_bytes = _download_pdf(doc["pdf_url"], pdf_path)
            if not pdf_bytes:
                print(f"    [P6] {sym} seq={seq_id}: PDF download failed/invalid ({doc['pdf_url']})")
                continue

            text, pages = _extract_prioritized_pdf_text(pdf_bytes, max_chars=30000)
            if len(text) < 250:
                print(f"    [P6] {sym} seq={seq_id}: extracted text too short ({len(text)} chars, {pages}p)")
                continue

            if client is None:
                client = genai.Client(
                    api_key=api_key,
                    http_options=types.HttpOptions(timeout=120000),
                )
            if live_calls_made > 0:
                time.sleep(min(delay_s, 10.0))

            user_prompt = (
                f"Company: {sym} | Document Type: {doc['doc_type']} | Filing Date: {doc['filing_date']} | Pages: {pages}\n"
                f"Reported Recent Quarterly Actuals:\n{actuals_txt or '  N/A'}\n"
                f"Prior Stored Guidance:\n  {prior_guidance or 'None stored yet (baseline run).'}\n\n"
                f"EXTRACTED PDF CONTENT:\n{text}"
            )
            try:
                ext, model_used = _call_gemini_dossier(client, models_chain, user_prompt)
                live_calls_made += 1
                p6_score, say_do, rflags = _build_score_from_extracted(ext)
                db.upsert_llm_dossier(
                    conn,
                    {
                        "symbol": sym,
                        "seq_id": seq_id,
                        "filing_date": doc["filing_date"],
                        "doc_type": doc["doc_type"],
                        "pdf_url": doc["pdf_url"],
                        "extracted": ext,
                        "p6_score": p6_score,
                        "say_do_score": say_do,
                        "red_flags": rflags,
                        "model_used": model_used,
                    },
                )
                # POLISH_WIRE_SAY_DO
                try:
                    _gs_txt = str((ext if 'ext' in locals() else {}).get('guidance_summary') or '')
                    if _gs_txt:
                        record_and_compare_say_do_guidance(conn, sym, str(doc.get('filing_date') or ''), _gs_txt)
                except Exception:
                    pass

                conn.commit()
                doc_results.append(
                    {
                        "seq_id": seq_id,
                        "doc_type": doc["doc_type"],
                        "filing_date": doc["filing_date"],
                        "p6_score": p6_score,
                        "say_do_score": say_do,
                        "model_used": model_used,
                        "extracted": ext,
                        "red_flags": rflags,
                        "cached": False,
                    }
                )
                print(f"    [P6] {sym} seq={seq_id} ({doc['doc_type']}) -> {p6_score}/15 via {model_used} (SayDo={say_do})")
            except Exception as exc:
                print(f"    [P6] {sym} seq={seq_id} Gemini error: {exc}")

        if doc_results:
            # Exclude 1-page link-only stub filings from diluting substantive docs
            substantive = [
                dr for dr in doc_results
                if not (
                    dr["p6_score"] == 0.0
                    and dr["say_do_score"] == 0.0
                    and any(
                        kw in str((dr.get("extracted") or {}).get("evidence_notes") or "").lower()
                        for kw in ("only notifies", "website link", "only provides a link", "intimation only", "audio link")
                    )
                )
            ]
            use_docs = substantive if substantive else doc_results
            # Prefer highest-information latest doc blended with second (60/40 if 2 docs)
            if len(use_docs) >= 2:
                agg_p6 = round(0.6 * use_docs[0]["p6_score"] + 0.4 * use_docs[1]["p6_score"], 1)
                agg_sd = round(0.6 * use_docs[0]["say_do_score"] + 0.4 * use_docs[1]["say_do_score"], 1)
            else:
                agg_p6 = use_docs[0]["p6_score"]
                agg_sd = use_docs[0]["say_do_score"]
            primary_ext = use_docs[0]["extracted"]
            all_flags = list(dict.fromkeys(f for dr in use_docs for f in dr.get("red_flags", [])))
            out[sym] = {
                "p6_score": round(max(0.0, min(15.0, agg_p6)), 1),
                "say_do_score": agg_sd,
                "docs_graded": len(doc_results),
                "cache_hits": cache_hits,
                "thesis_bullets": (primary_ext.get("thesis_bullets") or [])[:2],
                "key_risk": primary_ext.get("key_risk") or "",
                "red_flags": all_flags[:4],
                "details": doc_results,
            }
        else:
            out[sym] = {
                "p6_score": 0.0,
                "say_do_score": 0.0,
                "docs_graded": 0,
                "cache_hits": cache_hits,
                "thesis_bullets": [],
                "key_risk": "No substantive PDF could be parsed.",
                "red_flags": [],
                "details": [],
            }

    return out
