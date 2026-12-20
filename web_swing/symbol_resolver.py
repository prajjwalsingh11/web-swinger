"""Zero-dependency fuzzy NSE ticker resolver (Mainboard + SME + Aliases + BSE-only guard)."""
from __future__ import annotations

import csv
import html
import io
import json
import re
import sqlite3
import time
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Optional

import requests

ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_CACHE_PATH = ROOT_DIR / "data/raw/nse_symbol_master.json"

NSE_CSV_URLS = (
    ("EQ", "https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv"),
    ("SM", "https://nsearchives.nseindia.com/content/equities/SME_EQUITY_L.csv"),
)

NOISE_WORDS = {
    "limited", "ltd", "india", "indian", "industries", "industry", "ind",
    "corp", "corporation", "company", "co", "private", "pvt", "enterprises",
    "enterprise", "holdings", "holding", "the", "and", "of", "allied", "services",
}

COMMON_ALIASES: dict[str, str] = {
    "sbi": "SBIN",
    "state bank": "SBIN",
    "hdfc": "HDFCBANK",
    "hdfc bank": "HDFCBANK",
    "icici": "ICICIBANK",
    "icici bank": "ICICIBANK",
    "kotak": "KOTAKBANK",
    "kotak bank": "KOTAKBANK",
    "axis": "AXISBANK",
    "axis bank": "AXISBANK",
    "l&t": "LT",
    "lnt": "LT",
    "larsen": "LT",
    "larsen toubro": "LT",
    "m&m": "M&M",
    "mahindra": "M&M",
    "airtel": "BHARTIARTL",
    "bharti airtel": "BHARTIARTL",
    "ril": "RELIANCE",
    "reliance": "RELIANCE",
    "infosys": "INFY",
    "hul": "HINDUNILVR",
    "hindustan unilever": "HINDUNILVR",
    "zomato": "ETERNAL",
    "eternal": "ETERNAL",
    "paytm": "PAYTM",
    "dmart": "DMART",
    "avenue supermarts": "DMART",
    "bajaj finance": "BAJFINANCE",
    "bajaj finserv": "BAJAJFINSV",
    "asian paints": "ASIANPAINT",
    "dr reddy": "DRREDDY",
    "dr reddys": "DRREDDY",
    "sun pharma": "SUNPHARMA",
    "nestle": "NESTLEIND",
    "maruti": "MARUTI",
    "maruti suzuki": "MARUTI",
    "coal india": "COALINDIA",
    "power grid": "POWERGRID",
    "jio fin": "JIOFIN",
    "jio financial": "JIOFIN",
    "policybazaar": "POLICYBZR",
    "nykaa": "NYKAA",
    "indigo": "INDIGO",
    "interglobe": "INDIGO",
    "krishna defence": "KRISHNADEF",
}

_MEM_CACHE: dict[str, Any] = {"loaded_at": 0.0, "records": {}}


def _clean_text(text: str) -> str:
    s = (text or "").lower().strip()
    s = re.sub(r"\.(ns|bo)$", "", s)
    s = s.replace("&", " ").replace("-", " ").replace(".", " ")
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _strip_noise_tokens(cleaned: str) -> list[str]:
    toks = [t for t in cleaned.split() if t]
    filtered = [t for t in toks if t not in NOISE_WORDS]
    return filtered or toks


def _fetch_nse_master_remote(timeout: int = 15) -> dict[str, dict[str, str]]:
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Accept": "text/csv,text/plain,*/*",
    }
    records: dict[str, dict[str, str]] = {}
    for seg, url in NSE_CSV_URLS:
        try:
            resp = requests.get(url, headers=headers, timeout=timeout)
            if not resp.ok or len(resp.text) < 200:
                continue
            reader = csv.DictReader(io.StringIO(resp.text))
            for row in reader:
                norm = {k.strip().upper(): (v or "").strip() for k, v in row.items() if k}
                sym = norm.get("SYMBOL", "").upper()
                name = norm.get("NAME OF COMPANY") or norm.get("NAME_OF_COMPANY") or norm.get("COMPANY NAME") or ""
                if sym and sym not in records:
                    records[sym] = {"symbol": sym, "name": name or sym, "exchange": "NSE", "segment": seg}
        except Exception:
            continue
    return records


def _merge_local_symbols(records: dict[str, dict[str, str]], root: Path = ROOT_DIR) -> None:
    db_path = root / "data/ohlcv_cache.db"
    if db_path.exists():
        try:
            conn = sqlite3.connect(str(db_path), timeout=5)
            try:
                rows = conn.execute("SELECT DISTINCT symbol FROM ohlcv_daily").fetchall()
                for (sym,) in rows:
                    s = str(sym or "").strip().upper()
                    if s and s not in records:
                        records[s] = {"symbol": s, "name": s, "exchange": "NSE", "segment": "EQ"}
            finally:
                conn.close()
        except Exception:
            pass


def load_symbol_master(
    cache_path: Path = DEFAULT_CACHE_PATH,
    max_age_days: int = 7,
    force_refresh: bool = False,
) -> dict[str, dict[str, str]]:
    now_ts = time.time()
    if not force_refresh and _MEM_CACHE["records"] and (now_ts - _MEM_CACHE["loaded_at"] < 3600):
        return _MEM_CACHE["records"]

    records: dict[str, dict[str, str]] = {}
    cache_fresh = (
        not force_refresh
        and cache_path.exists()
        and (now_ts - cache_path.stat().st_mtime) < (max_age_days * 86400)
    )

    if cache_fresh:
        try:
            loaded = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and loaded:
                records = loaded
        except Exception:
            records = {}

    if not records:
        fetched = _fetch_nse_master_remote()
        if fetched:
            records = fetched
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(json.dumps(records, ensure_ascii=False), encoding="utf-8")
        elif cache_path.exists():
            try:
                records = json.loads(cache_path.read_text(encoding="utf-8")) or {}
            except Exception:
                records = {}

    _merge_local_symbols(records)
    _MEM_CACHE["loaded_at"] = now_ts
    _MEM_CACHE["records"] = records
    return records


def _yahoo_fallback_search(raw_query: str, timeout: int = 8) -> list[dict[str, Any]]:
    """Fallback to Yahoo Finance autocomplete for brand-new NSE IPOs or detecting BSE-only stocks."""
    try:
        resp = requests.get(
            "https://query2.finance.yahoo.com/v1/finance/search",
            params={"q": raw_query, "quotesCount": 6, "newsCount": 0},
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=timeout,
        )
        if not resp.ok:
            return []
        quotes = (resp.json() or {}).get("quotes") or []
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for q in quotes:
            yf_sym = str(q.get("symbol") or "").upper()
            exch = str(q.get("exchange") or "").upper()
            if not (yf_sym.endswith(".NS") or yf_sym.endswith(".BO") or exch in ("NSI", "BSE")):
                continue
            clean_sym = re.sub(r"\.(NS|BO)$", "", yf_sym)
            if not clean_sym or clean_sym in seen:
                continue
            seen.add(clean_sym)
            is_nse = yf_sym.endswith(".NS") or exch == "NSI"
            out.append(
                {
                    "symbol": clean_sym,
                    "name": str(q.get("longname") or q.get("shortname") or clean_sym),
                    "exchange": "NSE" if is_nse else "BSE",
                    "score": 86.0 if is_nse else 80.0,
                }
            )
        return out
    except Exception:
        return []


def _score_candidate(
    q_raw_upper: str,
    q_clean: str,
    q_compact: str,
    q_tokens: list[str],
    sym: str,
    name: str,
) -> float:
    if q_raw_upper == sym:
        return 100.0

    name_clean = _clean_text(name)
    name_tokens = _strip_noise_tokens(name_clean)
    name_core = " ".join(name_tokens)
    sym_compact = re.sub(r"[^a-z0-9]", "", sym.lower())

    score = 0.0

    if q_clean == name_clean or (q_tokens and " ".join(q_tokens) == name_core):
        return 98.5
    initials = "".join(t[0] for t in name_clean.split() if t)
    if len(q_compact) >= 3 and q_compact == initials:
        score = max(score, 93.0)

    if q_clean and name_clean.startswith(q_clean):
        cov = len(q_tokens) / max(len(name_tokens), 1)
        score = max(score, 84.0 + (12.0 * min(cov, 1.0)))
    elif q_compact and len(q_compact) >= 3 and sym_compact.startswith(q_compact):
        cov = len(q_compact) / max(len(sym_compact), 1)
        score = max(score, 80.0 + (15.0 * min(cov, 1.0)))

    if len(q_tokens) <= 1 and len(q_compact) >= 3:
        sym_ratio = SequenceMatcher(None, q_compact, sym_compact).ratio()
        if sym_ratio >= 0.72:
            bonus = 5.0 if sym_ratio >= 0.80 else 0.0
            score = max(score, sym_ratio * 94.0 + bonus)

    if q_tokens and name_tokens:
        per_token_best: list[float] = []
        leading_hits = 0
        for idx, qt in enumerate(q_tokens):
            best_t = 0.0
            for nt in name_tokens:
                if nt == qt:
                    r = 1.0
                elif nt.startswith(qt) and len(qt) >= 3:
                    r = 0.93
                else:
                    r = SequenceMatcher(None, qt, nt).ratio()
                if r > best_t:
                    best_t = r
            if len(qt) >= 4 and qt in sym_compact:
                best_t = max(best_t, 0.92)
            per_token_best.append(best_t)
            if idx < len(name_tokens) and SequenceMatcher(None, qt, name_tokens[idx]).ratio() >= 0.75:
                leading_hits += 1

        min_r = min(per_token_best)
        avg_r = sum(per_token_best) / len(per_token_best)
        if min_r >= 0.68:
            tok_score = avg_r * 93.0
            if len(q_tokens) >= 2 and leading_hits == len(q_tokens):
                tok_score += 3.5
            extra_words = max(0, len(name_tokens) - len(q_tokens))
            if extra_words > 0:
                tok_score -= min(extra_words * 4.0, 10.0)
            score = max(score, min(tok_score, 96.5))

    if q_clean and name_core:
        whole_r = SequenceMatcher(None, " ".join(q_tokens), name_core).ratio()
        if whole_r >= 0.68:
            score = max(score, whole_r * 90.0)

    return round(score, 2)


def resolve_symbol(
    raw_query: str,
    preferred_symbols: Optional[set[str]] = None,
    allow_yahoo_fallback: bool = True,
    cache_path: Path = DEFAULT_CACHE_PATH,
) -> dict[str, Any]:
    """Resolve ticker, company name, nickname, or typo to an NSE symbol (blocking BSE-only microcaps)."""
    q_raw = (raw_query or "").strip()
    if not q_raw:
        return {"status": "not_found", "query": "", "candidates": []}

    q_upper = re.sub(r"\.(NS|BO)$", "", q_raw.upper()).strip()
    q_clean = _clean_text(q_raw)
    q_compact = q_clean.replace(" ", "")
    q_tokens = _strip_noise_tokens(q_clean)
    preferred = {s.strip().upper() for s in (preferred_symbols or set()) if s}

    master = load_symbol_master(cache_path=cache_path)

    if q_upper in master:
        rec = master[q_upper]
        return {
            "status": "resolved",
            "symbol": q_upper,
            "name": rec.get("name") or q_upper,
            "exchange": "NSE",
            "exact": True,
            "score": 100.0,
        }

    alias_sym = COMMON_ALIASES.get(q_clean) or COMMON_ALIASES.get(q_raw.lower())
    if alias_sym and (not master or alias_sym in master):
        rec = master.get(alias_sym) or {"name": alias_sym, "exchange": "NSE"}
        return {
            "status": "resolved",
            "symbol": alias_sym,
            "name": rec.get("name") or alias_sym,
            "exchange": "NSE",
            "exact": False,
            "score": 99.0,
        }

    scored: list[dict[str, Any]] = []
    for sym, rec in master.items():
        sc = _score_candidate(q_upper, q_clean, q_compact, q_tokens, sym, rec.get("name") or sym)
        if sc >= 58.0:
            if sym in preferred:
                sc = min(99.0, sc + 4.0)
            scored.append(
                {
                    "symbol": sym,
                    "name": rec.get("name") or sym,
                    "exchange": "NSE",
                    "score": sc,
                }
            )

    scored.sort(key=lambda x: (-x["score"], len(x["name"]), x["symbol"]))

    bse_only_hits: list[dict[str, Any]] = []
    if (not scored or scored[0]["score"] < 80.0) and allow_yahoo_fallback:
        yf_hits = _yahoo_fallback_search(q_raw)
        existing_syms = {c["symbol"] for c in scored}
        for hit in yf_hits:
            if hit["exchange"] == "NSE":
                if hit["symbol"] not in existing_syms:
                    scored.append(hit)
                    existing_syms.add(hit["symbol"])
            else:
                bse_only_hits.append(hit)
        scored.sort(key=lambda x: (-x["score"], len(x["name"]), x["symbol"]))

    if not scored:
        if bse_only_hits:
            top_bse = bse_only_hits[0]
            return {
                "status": "bse_only",
                "query": q_raw,
                "symbol": top_bse["symbol"],
                "name": top_bse["name"],
                "exchange": "BSE",
                "candidates": bse_only_hits[:3],
            }
        return {"status": "not_found", "query": q_raw, "candidates": []}

    top = scored[0]
    second_score = scored[1]["score"] if len(scored) > 1 else 0.0
    gap = top["score"] - second_score

    if top["score"] >= 82.0 and (len(scored) == 1 or gap >= 7.0 or top["score"] >= 95.5):
        return {
            "status": "resolved",
            "symbol": top["symbol"],
            "name": top["name"],
            "exchange": "NSE",
            "exact": False,
            "score": top["score"],
        }

    return {
        "status": "ambiguous",
        "query": q_raw,
        "candidates": scored[:5],
    }


def format_resolution_prompt_html(res: dict[str, Any], cmd: str = "/sim") -> str:
    status = str(res.get("status") or "not_found")
    q = html.escape(str(res.get("query") or ""))
    if status == "bse_only":
        sym = html.escape(str(res.get("symbol") or ""))
        name = html.escape(str(res.get("name") or sym))
        return (
            f"⚠️ <b>{name}</b> (<code>{sym}</code>) is <b>BSE-only</b> (typically a microcap/illiquid scrip).\n"
            f"WebSwinger only tracks NSE-listed equities to avoid liquidity and circuit traps."
        )
    cands = res.get("candidates") or []
    if not cands:
        return (
            f"❓ Couldn't find an NSE stock matching <code>{q}</code>.\n"
            f"Try the exact NSE ticker (e.g. <code>{html.escape(cmd)} SBIN</code> or <code>{html.escape(cmd)} KRISHNADEF</code>)."
        )
    lines = [f"🔎 <b>Multiple NSE matches for</b> <code>{q}</code> — tap or copy one:"]
    for c in cands[:5]:
        sym = html.escape(c["symbol"])
        name = html.escape(c["name"])
        lines.append(f"• <code>{html.escape(cmd)} {sym}</code> — {name}")
    return "\n".join(lines)
