"""Multimodal AI chart grader using Google GenAI SDK with deterministic risk validation."""

from __future__ import annotations

import json
import re
import time
from datetime import date
from pathlib import Path
from typing import Any, Literal, Optional

from google import genai
from google.genai import types
from pydantic import BaseModel, Field

from .position_manager import calculate_position_size

DEFAULT_AI_CONFIG: dict[str, Any] = {
    "primary_model": "gemini-4-hydrogen",
    "fallback_models": ["gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite"],
    "max_candidates": 5,
    "delay_between_calls_sec": 15,
    "max_risk_pct": 8.5,
}

FALLBACK_PLAYBOOK_TEXT = """# SWING TRADING ENGINE PLAYBOOK (4-GATE RULES)
- NSE/BSE cash segment only (zero F&O/intraday). Capital preservation first.
- Require liquid Stage-2 uptrend (Close >= 100, Turnover >= 10 Cr, EQ series, Band > 5%, no ESM/GSM/ASM/T2T).
- Valid setups: VCP Breakout, Pocket Pivot, No-Supply High Break, Moving Average Shakeout & Reclaim (MAUR), 60D Resistance Breakout.
- Reject extended charts (>15% above 50 SMA or >5-8% above 20 EMA), heavy overhead supply/resistance, weak delivery (<25% on breakouts), or binary earnings risk within 3 trading sessions.
- Never chase >3% gap-up above entry trigger. Risk from entry_trigger to hard_sl must be <= 2.0x ATR(14) and <= 8.5%.
"""


class AIGradeSchema(BaseModel):
    symbol: str
    verdict: Literal["BUY_TRIGGER", "GTT_WATCHLIST", "REJECT"]
    confidence: Literal["HIGH", "MEDIUM", "LOW"]
    setup_type: str
    entry_trigger: float
    max_chase_price: float
    hard_sl: float
    trail_sl_eod: float
    target_1: float
    catalyst_grade: Literal["HIGH", "MEDIUM", "LOW", "NONE"]
    chart_notes: str
    red_flags: list[str] = Field(default_factory=list)


def load_ai_config(config_path: Path | str = Path("config/ai_config.json")) -> dict[str, Any]:
    cfg = dict(DEFAULT_AI_CONFIG)
    path = Path(config_path)
    if not path.exists():
        return cfg
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            cfg.update({k: v for k, v in raw.items() if v is not None})
    except Exception:
        pass
    return cfg


def load_ai_playbook(
    agents_path: Path | str = Path("AGENTS.md"),
    playbook_path: Path | str = Path("config/ai_playbook.md"),
) -> str:
    a_path = Path(agents_path)
    if a_path.exists():
        base_rules = a_path.read_text(encoding="utf-8", errors="ignore").strip()
    else:
        p_path = Path(playbook_path)
        if not p_path.exists():
            p_path.parent.mkdir(parents=True, exist_ok=True)
            p_path.write_text(FALLBACK_PLAYBOOK_TEXT, encoding="utf-8")
        base_rules = p_path.read_text(encoding="utf-8", errors="ignore").strip()

    auditor_directive = (
        "\n\n---\n"
        "SYSTEM ROLE OVERRIDE FOR AUTOMATED CHART GRADING:\n"
        "You are a strict, skeptical institutional Indian equity swing desk auditor.\n"
        "Inspect BOTH the Daily (125 bars) and Weekly (104 bars) candlestick charts alongside the quantitative Sniper prompt.\n"
        "DEFAULT TO `REJECT` if ANY of these apply:\n"
        "1. The chart is sloppy, extended (>5-8% above 20 EMA), OR `Dist from 20 EMA > +6.0%` without a `HIGH` catalyst.\n"
        "2. `entry_trigger` sits below a `60D Pivot` with `< 5%` headroom to that pivot (overhead resistance trap — either place entry_trigger AT/ABOVE the 60D Pivot or REJECT).\n"
        "3. Trapped directly beneath heavy overhead supply/multi-year resistance, weak delivery (<25% on breakouts), 4x+ volume distribution closing in lower half (Vol/20D >= 4.0x and Close Range < 50%), or lacks a clean asymmetric risk-reward base.\n"
        "Never invent numbers outside the chart/prompt context. When verdict is REJECT, set entry_trigger=0.0 and max_chase_price=0.0.\n"
        "When verdict is BUY_TRIGGER or GTT_WATCHLIST:\n"
        "- entry_trigger must be a concrete breakout/trigger price (at/above 60D Pivot when within 5% of pivot, or clean VCP/pocket pivot with >=5% clear air).\n"
        "- max_chase_price must be <= +3.0% above entry_trigger.\n"
        "- hard_sl must sit cleanly below recent base/swing low AND within <= 2.25x ATR(14) of entry_trigger (ideal ~2.0x ATR, max risk <= 8.5%).\n"
        "- trail_sl_eod is the 3:15 PM closing-basis SL aligned near 1.5x ATR SL or 10/20 EMA.\n"
        "- target_1 must be at least 2.0R above entry_trigger (`entry_trigger + 2.0 * (entry_trigger - hard_sl)`).\n"
        "Return strict JSON matching the schema."
    )
    return base_rules + auditor_directive


def _format_exc_diag(exc: Exception) -> str:
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    if code is None:
        m = re.search(r"\b([45]\d{2})\b", str(exc))
        code = m.group(1) if m else "?"
    status = str(getattr(exc, "status", "") or "").strip()
    short_msg = " ".join(str(exc).split())[:110]
    code_lbl = f"HTTP {code} {status}".strip() if status else f"HTTP {code}"
    return f"{type(exc).__name__} | {code_lbl} | {short_msg}"


def _is_rate_limit_or_transient(exc: Exception) -> bool:
    msg = f"{type(exc).__name__}: {exc}".lower()
    return any(
        tok in msg
        for tok in ("429", "resource_exhausted", "resourceexhausted", "too many requests", "503", "unavailable", "timeout", "deadline")
    )


def _is_model_unavailable(exc: Exception) -> bool:
    msg = f"{type(exc).__name__}: {exc}".lower()
    return any(tok in msg for tok in ("404", "not found", "not_found", "unsupported", "invalid argument"))


def _parse_json_response(raw_text: str) -> dict[str, Any]:
    text = (raw_text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE | re.DOTALL).strip()
    parsed = json.loads(text)
    if isinstance(parsed, list) and parsed:
        parsed = parsed[0]
    if not isinstance(parsed, dict):
        raise ValueError("AI response is not a JSON object.")
    return parsed


def _validate_and_size_grade(
    raw_grade: dict[str, Any],
    cand: dict[str, Any],
    tech: dict[str, Any],
    regime_code: str,
    risk_cfg: dict[str, float],
    max_risk_pct: float,
    model_used: str,
) -> dict[str, Any]:
    sym = cand["symbol"]
    verdict = str(raw_grade.get("verdict") or "REJECT").strip().upper()
    if verdict not in ("BUY_TRIGGER", "GTT_WATCHLIST", "REJECT"):
        verdict = "REJECT"

    confidence = str(raw_grade.get("confidence") or "LOW").strip().upper()
    if confidence not in ("HIGH", "MEDIUM", "LOW"):
        confidence = "LOW"

    cat_grade = str(raw_grade.get("catalyst_grade") or "NONE").strip().upper()
    if cat_grade not in ("HIGH", "MEDIUM", "LOW", "NONE"):
        cat_grade = "NONE"

    setup_type = str(raw_grade.get("setup_type") or "Unspecified").strip()
    chart_notes = " ".join(str(raw_grade.get("chart_notes") or "").split()).strip()
    red_flags = [str(f).strip() for f in (raw_grade.get("red_flags") or []) if str(f).strip()]

    def _f(val: Any) -> float:
        try:
            num = float(val)
            return round(num, 2) if num == num else 0.0
        except Exception:
            return 0.0

    entry_trigger = _f(raw_grade.get("entry_trigger"))
    max_chase = _f(raw_grade.get("max_chase_price"))
    hard_sl = _f(raw_grade.get("hard_sl"))
    trail_sl = _f(raw_grade.get("trail_sl_eod"))
    target_1 = _f(raw_grade.get("target_1"))

    risk_pct: Optional[float] = None
    rr_ratio: Optional[float] = None
    sized_qty = 0
    risk_rs = 0.0

    sig_close = round(
        float(cand.get("close") if cand.get("close") is not None else (tech.get("close_yf") or 0.0)),
        2,
    )
    pivot_60d = round(float(tech.get("pivot_high_60d") or 0.0), 2)
    atr14 = round(float(tech.get("atr_14") or 0.0), 2)
    avg_vol_20d = int(tech.get("avg_vol_20d") or 0)

    vol_ratio = tech.get("vol_20d_ratio")
    close_rng = tech.get("close_range_pct")
    if (
        verdict in ("BUY_TRIGGER", "GTT_WATCHLIST")
        and vol_ratio is not None
        and close_rng is not None
        and float(vol_ratio) >= 4.0
        and float(close_rng) < 50.0
    ):
        verdict = "REJECT"
        red_flags.append(
            f"Kill-switch fail: distribution spike ({float(vol_ratio):.2f}x vol >= 4.0x, close range {float(close_rng):.0f}% < 50%)"
        )

    if verdict in ("BUY_TRIGGER", "GTT_WATCHLIST"):
        if entry_trigger <= 0 or hard_sl <= 0 or hard_sl >= entry_trigger:
            verdict = "REJECT"
            red_flags.append(
                f"Sanity fail: invalid entry ({entry_trigger}) vs hard_sl ({hard_sl})"
            )
        else:
            risk_pct = round(((entry_trigger - hard_sl) / entry_trigger) * 100.0, 2)
            sl_width = entry_trigger - hard_sl
            if atr14 > 0 and sl_width > (2.25 * atr14):
                verdict = "REJECT"
                red_flags.append(
                    f"Sanity fail: SL width > 2.25x ATR(14) ({sl_width / atr14:.2f}x)"
                )
            elif risk_pct > max_risk_pct:
                verdict = "REJECT"
                red_flags.append(
                    f"Sanity fail: risk {risk_pct:.2f}% exceeds {max_risk_pct:.1f}% max ceiling"
                )
            elif confidence == "MEDIUM" and risk_pct > 7.5 and cat_grade == "NONE":
                verdict = "REJECT"
                red_flags.append(
                    f"Guardrail fail: MEDIUM confidence with {risk_pct:.2f}% risk (>7.5%) and catalyst=NONE"
                )

    if verdict in ("BUY_TRIGGER", "GTT_WATCHLIST"):
        if max_chase < entry_trigger or max_chase > round(entry_trigger * 1.035, 2):
            max_chase = round(entry_trigger * 1.03, 2)
        risk_per_share = entry_trigger - hard_sl
        min_target_1 = round(entry_trigger + 2.0 * risk_per_share, 2)
        if target_1 < min_target_1:
            target_1 = min_target_1
        rr_ratio = round((target_1 - entry_trigger) / risk_per_share, 1) if risk_per_share > 0 else None
        if trail_sl <= hard_sl or trail_sl >= entry_trigger:
            fallback_t = tech.get("sl_1_5x_atr")
            if fallback_t and hard_sl < float(fallback_t) < entry_trigger:
                trail_sl = round(float(fallback_t), 2)
            else:
                trail_sl = round(entry_trigger - 0.75 * risk_per_share, 2)
        sized_qty, risk_rs = calculate_position_size(entry_trigger, hard_sl, regime_code, risk_cfg)
    else:
        entry_trigger = 0.0
        max_chase = 0.0
        sized_qty = 0
        risk_rs = 0.0

    return {
        "symbol": sym,
        "score": cand.get("score"),
        "sector": str(cand.get("sector") or "Unknown"),
        "close": cand.get("close"),
        "deliv_pct": cand.get("deliv_pct"),
        "verdict": verdict,
        "confidence": confidence,
        "setup_type": setup_type,
        "entry_trigger": entry_trigger,
        "max_chase_price": max_chase,
        "hard_sl": hard_sl,
        "trail_sl_eod": trail_sl,
        "target_1": target_1,
        "risk_pct": risk_pct,
        "rr_ratio": rr_ratio,
        "sized_qty": sized_qty,
        "risk_rs": risk_rs,
        "catalyst_grade": cat_grade,
        "chart_notes": chart_notes,
        "red_flags": red_flags,
        "model_used": model_used,
        "signal_close": sig_close,
        "pivot_60d": pivot_60d,
        "atr14": atr14,
        "avg_vol_20d": avg_vol_20d,
        "dna_tag": cand.get("dna_tag"),
        "dna_summary": cand.get("dna_summary"),
    }


def _call_with_retry_and_fallback(
    client: genai.Client,
    models_chain: list[str],
    contents: list[Any],
    system_instruction: str,
) -> tuple[dict[str, Any], str]:
    last_exc: Optional[Exception] = None
    config = types.GenerateContentConfig(
        system_instruction=system_instruction,
        response_mime_type="application/json",
        response_schema=AIGradeSchema,
        temperature=0.1,
    )

    for model_name in models_chain:
        backoffs = (20, 40)
        for attempt in range(len(backoffs) + 1):
            try:
                resp = client.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=config,
                )
                raw_text = getattr(resp, "text", None) or ""
                if not raw_text and getattr(resp, "parsed", None) is not None:
                    parsed_obj = resp.parsed
                    raw_dict = parsed_obj.model_dump() if hasattr(parsed_obj, "model_dump") else dict(parsed_obj)
                    return raw_dict, model_name
                return _parse_json_response(raw_text), model_name
            except Exception as exc:
                last_exc = exc
                diag = _format_exc_diag(exc)
                if _is_model_unavailable(exc):
                    print(f"      -> Model {model_name} unavailable ({diag}); falling back...")
                    break
                if _is_rate_limit_or_transient(exc) and attempt < len(backoffs):
                    wait_s = backoffs[attempt]
                    print(f"      -> Transient/429 on {model_name} ({diag}); retrying in {wait_s}s...")
                    time.sleep(wait_s)
                    continue
                print(f"      -> {model_name} failed ({diag}); falling back...")
                break

    raise RuntimeError(f"All Gemini models failed: {last_exc}")


def select_ranked_prompts(
    sniper_candidates: list[dict[str, Any]],
    prompt_files: list[Path],
    max_candidates: int = 5,
) -> list[tuple[int, str, Path]]:
    """Select top N sniper prompt files strictly sorted by leading integer rank prefix."""
    cand_by_sym = {c["symbol"]: c for c in sniper_candidates}
    ranked_prompts: list[tuple[int, str, Path]] = []
    for pf in prompt_files:
        m = re.match(r"^(\d+)_([^_]+)_S\d+\.txt$", pf.name)
        if m:
            rank_num = int(m.group(1))
            sym_name = m.group(2).upper()
            if sym_name in cand_by_sym:
                ranked_prompts.append((rank_num, sym_name, pf))

    ranked_prompts.sort(key=lambda item: (item[0], item[2].name))
    return ranked_prompts[:max_candidates]


def _parse_money_cell(cell: str) -> float:
    cleaned = cell.replace("₹", "").replace(",", "").replace("%", "").strip()
    if cleaned in ("", "-"):
        return 0.0
    try:
        return round(float(cleaned), 2)
    except Exception:
        return 0.0


def load_cached_ai_audit(
    alerts_path: Path | str,
    reports_dir: Path | str,
    run_date: date,
    trading_date: date,
    target_symbols: list[str],
) -> Optional[tuple[list[dict[str, Any]], Path]]:
    """Reuse same-trading-date AI audit & active_alerts if audited_symbols match exactly."""
    if not target_symbols:
        return None
    a_path = Path(alerts_path)
    if not a_path.exists():
        return None
    try:
        cached_payload = json.loads(a_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(cached_payload, dict):
        return None

    td_str = f"{trading_date:%Y-%m-%d}"
    if cached_payload.get("trading_date") != td_str:
        return None
    if cached_payload.get("audited_symbols") != target_symbols:
        return None

    rep_dir = Path(reports_dir)
    today_audit_path = rep_dir / f"{run_date:%Y-%m-%d}_ai_audit.md"
    source_audit_path: Optional[Path] = None
    if today_audit_path.exists():
        source_audit_path = today_audit_path
    else:
        gen_date = str(cached_payload.get("generated_date") or "").strip()
        if gen_date:
            cand_path = rep_dir / f"{gen_date}_ai_audit.md"
            if cand_path.exists():
                source_audit_path = cand_path
    if source_audit_path is None:
        return None

    audit_text = source_audit_path.read_text(encoding="utf-8", errors="ignore")
    if f"Trading Date: {td_str}" not in audit_text:
        return None

    notes_by_sym: dict[str, str] = {}
    flags_by_sym: dict[str, list[str]] = {}
    cur_sym: Optional[str] = None
    for line in audit_text.splitlines():
        hdr_m = re.match(r"^###\s+([A-Z0-9&_-]+)\s+[—-]", line.strip())
        if hdr_m:
            cur_sym = hdr_m.group(1).upper()
            continue
        if cur_sym:
            if line.startswith("- **Chart Verdict:**"):
                notes_by_sym[cur_sym] = line.split(":**", 1)[1].strip()
            elif line.startswith("- **Red Flags:**"):
                raw_flags = line.split(":**", 1)[1].strip()
                flags_by_sym[cur_sym] = (
                    [] if raw_flags in ("", "None") else [f.strip() for f in raw_flags.split(",") if f.strip()]
                )

    alerts_by_sym = {
        str(a.get("symbol") or "").upper(): a
        for a in (cached_payload.get("alerts") or [])
        if isinstance(a, dict) and a.get("symbol")
    }

    parsed_results: list[dict[str, Any]] = []
    for line in audit_text.splitlines():
        s = line.strip()
        if not s.startswith("| ") or s.startswith("| Symbol |") or s.startswith("| :---"):
            continue
        cols = [c.strip() for c in s.strip("|").split("|")]
        if len(cols) < 14:
            continue
        sym = cols[0].upper()
        verdict = cols[1].upper()
        conf = cols[2].upper()
        setup_type = cols[3].replace("\\|", "|")
        entry_trigger = _parse_money_cell(cols[4])
        max_chase = _parse_money_cell(cols[5])
        hard_sl = _parse_money_cell(cols[6])
        trail_sl = _parse_money_cell(cols[7])
        target_1 = _parse_money_cell(cols[8])
        rr_raw = cols[9].rstrip("Rr ").strip()
        rr_ratio = float(rr_raw) if rr_raw not in ("", "-") else None
        rp_raw = cols[10].rstrip("% ").strip()
        risk_pct = float(rp_raw) if rp_raw not in ("", "-") else None
        qty_m = re.match(r"^(\d+)\s*\(₹([\d,]+)\)$", cols[11])
        sized_qty = int(qty_m.group(1)) if qty_m else 0
        risk_rs = float(qty_m.group(2).replace(",", "")) if qty_m else 0.0
        cat_grade = cols[12].upper()
        model_used = cols[13]

        cached_alert = alerts_by_sym.get(sym) or {}
        if verdict in ("BUY_TRIGGER", "GTT_WATCHLIST") and not cached_alert:
            return None

        parsed_results.append(
            {
                "symbol": sym,
                "sector": str(cached_alert.get("sector") or "Unknown"),
                "verdict": verdict,
                "confidence": conf,
                "setup_type": setup_type,
                "entry_trigger": float(cached_alert.get("entry_trigger", entry_trigger)),
                "max_chase_price": float(cached_alert.get("max_chase_price", max_chase)),
                "hard_sl": float(cached_alert.get("hard_sl", hard_sl)),
                "trail_sl_eod": float(cached_alert.get("trail_sl_eod", trail_sl)),
                "target_1": float(cached_alert.get("target_1", target_1)),
                "risk_pct": risk_pct,
                "rr_ratio": rr_ratio,
                "sized_qty": int(cached_alert.get("sized_qty", sized_qty)),
                "risk_rs": float(cached_alert.get("risk_rs", risk_rs)),
                "catalyst_grade": cat_grade,
                "chart_notes": str(cached_alert.get("chart_notes") or notes_by_sym.get(sym, "")),
                "red_flags": flags_by_sym.get(sym, []),
                "model_used": model_used,
                "signal_close": float(cached_alert.get("signal_close", 0.0)),
                "pivot_60d": float(cached_alert.get("pivot_60d", 0.0)),
                "atr14": float(cached_alert.get("atr14", 0.0)),
                "avg_vol_20d": int(cached_alert.get("avg_vol_20d", 0)),
                "dna_tag": cached_alert.get("dna_tag"),
                "dna_summary": cached_alert.get("dna_summary"),
            }
        )

    if [r["symbol"] for r in parsed_results] != target_symbols:
        return None

    if source_audit_path != today_audit_path:
        today_audit_path.write_text(audit_text, encoding="utf-8")

    return parsed_results, today_audit_path


def grade_sniper_candidates(
    sniper_candidates: list[dict[str, Any]],
    prompt_files: list[Path],
    chart_paths: dict[str, dict[str, Any]],
    tech_map: dict[str, dict[str, Any]],
    regime_data: dict[str, Any],
    risk_cfg: dict[str, float],
    secrets: dict[str, str],
    ai_cfg: Optional[dict[str, Any]] = None,
) -> Optional[list[dict[str, Any]]]:
    """Grade top N Sniper candidates using multimodal Gemini chart + prompt audit."""
    api_key = (secrets.get("gemini_api_key") or "").strip()
    if not api_key:
        print("      -> Skipping AI chart grading: gemini_api_key not configured in config/secrets.json.")
        return None

    cfg = ai_cfg or load_ai_config()
    max_candidates = int(cfg.get("max_candidates", 5))
    delay_sec = float(cfg.get("delay_between_calls_sec", 15))
    max_risk_pct = float(cfg.get("max_risk_pct", 8.5))

    models_chain: list[str] = []
    for m in [cfg.get("primary_model")] + list(cfg.get("fallback_models") or []):
        m_str = str(m or "").strip()
        if m_str and m_str not in models_chain:
            models_chain.append(m_str)

    playbook = load_ai_playbook()
    regime_code = str(regime_data.get("regime") or "YELLOW").upper()

    cand_by_sym = {c["symbol"]: c for c in sniper_candidates}
    selected_entries = select_ranked_prompts(
        sniper_candidates=sniper_candidates,
        prompt_files=prompt_files,
        max_candidates=max_candidates,
    )
    if selected_entries:
        print(
            "      -> Ranked Top prompts selected: "
            + ", ".join(f"{r:02d}_{s}" for r, s, _ in selected_entries)
        )

    client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(timeout=120_000),
    )
    graded: list[dict[str, Any]] = []

    for idx, (rank_num, sym, p_file) in enumerate(selected_entries):
        cand = cand_by_sym[sym]
        if idx > 0 and delay_sec > 0:
            time.sleep(delay_sec)

        if not p_file.exists():
            print(f"      -> AI skip [{sym}]: prompt file missing")
            continue

        charts = chart_paths.get(sym) or {}
        daily_png = charts.get("daily")
        weekly_png = charts.get("weekly")
        if not daily_png or not Path(daily_png).exists() or not weekly_png or not Path(weekly_png).exists():
            print(f"      -> AI skip [{sym}]: Daily/Weekly PNG charts missing")
            continue

        prompt_text = p_file.read_text(encoding="utf-8", errors="ignore")
        daily_bytes = Path(daily_png).read_bytes()
        weekly_bytes = Path(weekly_png).read_bytes()

        contents = [
            prompt_text,
            "Daily Chart (125 bars, 10/20 EMA, 50/150/200 SMA, 60D Pivot, 1.5x/2.0x ATR SL):",
            types.Part.from_bytes(data=daily_bytes, mime_type="image/png"),
            "Weekly Chart (104 bars, 10W/30W/40W SMA, 60D Pivot):",
            types.Part.from_bytes(data=weekly_bytes, mime_type="image/png"),
        ]

        print(f"      -> Grading [{idx + 1}/{len(selected_entries)}] #{rank_num:02d} {sym}...")
        try:
            raw_grade, model_used = _call_with_retry_and_fallback(
                client=client,
                models_chain=models_chain,
                contents=contents,
                system_instruction=playbook,
            )
            if model_used != models_chain[0]:
                models_chain = [model_used] + [m for m in models_chain if m != model_used]
            validated = _validate_and_size_grade(
                raw_grade=raw_grade,
                cand=cand,
                tech=tech_map.get(sym) or {},
                regime_code=regime_code,
                risk_cfg=risk_cfg,
                max_risk_pct=max_risk_pct,
                model_used=model_used,
            )
            graded.append(validated)
            print(f"         => {sym}: {validated['verdict']} ({validated['confidence']}) via {model_used}")
        except Exception as exc:
            print(f"      -> AI error [{sym}]: {exc}")
            tech = tech_map.get(sym) or {}
            graded.append(
                {
                    "symbol": sym,
                    "score": cand.get("score"),
                    "sector": str(cand.get("sector") or "Unknown"),
                    "close": cand.get("close"),
                    "deliv_pct": cand.get("deliv_pct"),
                    "verdict": "REJECT",
                    "confidence": "LOW",
                    "setup_type": "AI Error / Skipped",
                    "entry_trigger": 0.0,
                    "max_chase_price": 0.0,
                    "hard_sl": 0.0,
                    "trail_sl_eod": 0.0,
                    "target_1": 0.0,
                    "risk_pct": None,
                    "rr_ratio": None,
                    "sized_qty": 0,
                    "risk_rs": 0.0,
                    "catalyst_grade": "NONE",
                    "chart_notes": f"Grading skipped due to API error: {exc}",
                    "red_flags": ["AI API call failed"],
                    "model_used": "none",
                    "signal_close": round(float(cand.get("close") or 0.0), 2),
                    "pivot_60d": round(float(tech.get("pivot_high_60d") or 0.0), 2),
                    "atr14": round(float(tech.get("atr_14") or 0.0), 2),
                    "avg_vol_20d": int(tech.get("avg_vol_20d") or 0),
                    "dna_tag": cand.get("dna_tag"),
                    "dna_summary": cand.get("dna_summary"),
                }
            )

    return graded


def render_ai_audit_markdown(
    run_date: date,
    trading_date: date,
    regime_data: dict[str, Any],
    graded_results: list[dict[str, Any]],
) -> str:
    approved = [g for g in graded_results if g["verdict"] in ("BUY_TRIGGER", "GTT_WATCHLIST")]
    lines = [
        f"# AI Multimodal Chart Audit — {run_date:%Y-%m-%d} (Trading Date: {trading_date:%Y-%m-%d})",
        "",
        f"**Regime:** {regime_data.get('status_label', 'UNKNOWN')} | **Approved:** {len(approved)} / {len(graded_results)}",
        "",
        "| Symbol | Verdict | Conf | Setup Type | Trigger (₹) | Max Chase | Hard SL | Trail EOD | Target 1 | R:R | Risk % | Qty (Risk ₹) | Catalyst | Model |",
        "| :--- | :--- | :---: | :--- | ---: | ---: | ---: | ---: | ---: | :---: | ---: | :---: | :---: | :--- |",
    ]

    for g in graded_results:
        trig_s = f"₹{g['entry_trigger']:.2f}" if g["entry_trigger"] > 0 else "-"
        chase_s = f"₹{g['max_chase_price']:.2f}" if g["max_chase_price"] > 0 else "-"
        hsl_s = f"₹{g['hard_sl']:.2f}" if g["hard_sl"] > 0 else "-"
        tsl_s = f"₹{g['trail_sl_eod']:.2f}" if g["trail_sl_eod"] > 0 else "-"
        t1_s = f"₹{g['target_1']:.2f}" if g["target_1"] > 0 else "-"
        rr_s = f"{g['rr_ratio']:.1f}R" if g.get("rr_ratio") is not None else "-"
        rp_s = f"{g['risk_pct']:.2f}%" if g["risk_pct"] is not None else "-"
        qty_s = f"{g['sized_qty']} (₹{g['risk_rs']:,.0f})" if g["sized_qty"] > 0 else "-"
        lines.append(
            "| "
            + " | ".join(
                [
                    g["symbol"],
                    g["verdict"],
                    g["confidence"],
                    g["setup_type"].replace("|", "\\|"),
                    trig_s,
                    chase_s,
                    hsl_s,
                    tsl_s,
                    t1_s,
                    rr_s,
                    rp_s,
                    qty_s,
                    g["catalyst_grade"],
                    g["model_used"],
                ]
            )
            + " |"
        )

    lines.extend(["", "## Chart Notes & Red Flags", ""])
    for g in graded_results:
        flags = ", ".join(g["red_flags"]) if g["red_flags"] else "None"
        lines.append(f"### {g['symbol']} — `{g['verdict']}` ({g['confidence']}, {g['setup_type']})")
        lines.append(f"- **Chart Verdict:** {g['chart_notes']}")
        lines.append(f"- **Red Flags:** {flags}")
        lines.append("")

    return "\n".join(lines)


def write_active_alerts(
    alerts_path: Path | str,
    run_date: date,
    trading_date: date,
    regime_code: str,
    graded_results: list[dict[str, Any]],
) -> Path:
    """Write ONLY BUY_TRIGGER and GTT_WATCHLIST alerts to data/active_alerts.json."""
    out_path = Path(alerts_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    approved_alerts = [
        {
            "symbol": g["symbol"],
            "sector": g["sector"],
            "verdict": g["verdict"],
            "confidence": g["confidence"],
            "setup_type": g["setup_type"],
            "signal_close": round(float(g.get("signal_close") or 0.0), 2),
            "pivot_60d": round(float(g.get("pivot_60d") or 0.0), 2),
            "atr14": round(float(g.get("atr14") or 0.0), 2),
            "avg_vol_20d": int(g.get("avg_vol_20d") or 0),
            "entry_trigger": g["entry_trigger"],
            "max_chase_price": g["max_chase_price"],
            "hard_sl": g["hard_sl"],
            "trail_sl_eod": g["trail_sl_eod"],
            "target_1": g["target_1"],
            "sized_qty": g["sized_qty"],
            "risk_rs": g["risk_rs"],
            "dna_tag": g.get("dna_tag") or "",
            "dna_summary": g.get("dna_summary") or "",
            "chart_notes": g["chart_notes"],
            "alerted_today": False,
        }
        for g in graded_results
        if g["verdict"] in ("BUY_TRIGGER", "GTT_WATCHLIST")
    ]

    payload = {
        "generated_date": f"{run_date:%Y-%m-%d}",
        "trading_date": f"{trading_date:%Y-%m-%d}",
        "regime": regime_code,
        "audited_symbols": [g["symbol"] for g in graded_results],
        "alerts": approved_alerts,
    }
    out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return out_path
