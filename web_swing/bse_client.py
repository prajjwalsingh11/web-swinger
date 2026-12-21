"""BSE India scrip search/filings fallback + NSE PIT Insider Trading + .NS/.BO helpers."""
from __future__ import annotations

import json
import re
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Optional

import requests

ROOT_DIR = Path(__file__).resolve().parent.parent

BSE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://www.bseindia.com/",
    "Origin": "https://www.bseindia.com",
}

NSE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nseindia.com/companies-listing/corporate-filings-insider-trading",
}


def is_bse_symbol(symbol: str) -> bool:
    return (symbol or "").strip().upper().endswith(".BO")


def strip_exchange_suffix(symbol: str) -> str:
    return re.sub(r"\.(NS|BO)$", "", (symbol or "").strip().upper())


def to_yf_ticker(symbol: str) -> str:
    """Convert internal symbol (SBIN, XYZ.BO, ^NSEI) into a valid Yahoo Finance ticker."""
    s = (symbol or "").strip().upper()
    if not s:
        return s
    if s.startswith("^") or s.endswith(".NS") or s.endswith(".BO"):
        return s
    return f"{s}.NS"


def search_bse_scrip(query: str, timeout: int = 8) -> list[dict[str, Any]]:
    """Search BSE India live suggest endpoint for BSE-only companies or 6-digit scrip codes."""
    q = (query or "").strip()
    if not q:
        return []
    try:
        resp = requests.get(
            "https://api.bseindia.com/BseIndiaAPI/api/Suggest/w",
            params={"flag": "Equity", "ddlVal1": "Name", "ddlVal2": "All", "m": "0", "pgN": "1", "srchtxt": q},
            headers=BSE_HEADERS,
            timeout=timeout,
        )
        if not resp.ok or not resp.text:
            return []
        hits: list[dict[str, Any]] = []
        seen: set[str] = set()
        # BSE Suggest returns lightweight HTML spans or delimited text like "NAME<span>SC_ID  ISIN  SC_CODE</span>"
        text = resp.text
        for m in re.finditer(r"([A-Za-z0-9&\.\-\s]{3,80})<span[^>]*>([^<]+)</span>", text):
            name = re.sub(r"<[^>]+>", "", m.group(1)).strip()
            meta_parts = [p.strip() for p in m.group(2).split() if p.strip()]
            scrip_code = next((p for p in meta_parts if re.fullmatch(r"\d{6}", p)), "")
            ticker = next((p for p in meta_parts if re.fullmatch(r"[A-Z0-9&\-\.]{2,20}", p) and not p.startswith("INE") and not p.isdigit()), "")
            sym_core = ticker or scrip_code
            if not sym_core or sym_core in seen:
                continue
            seen.add(sym_core)
            hits.append(
                {
                    "symbol": f"{sym_core}.BO",
                    "name": name or sym_core,
                    "exchange": "BSE",
                    "bse_code": scrip_code,
                    "score": 84.0,
                }
            )
            if len(hits) >= 6:
                break
        return hits
    except Exception:
        return []


def fetch_bse_announcements(
    days: int = 2,
    scrip_code: str = "",
    timeout: int = 12,
) -> list[dict[str, Any]]:
    """Fetch recent BSE corporate announcements (primary for BSE-only, fallback for NSE)."""
    to_dt = date.today()
    from_dt = to_dt - timedelta(days=max(days, 0))
    try:
        resp = requests.get(
            "https://api.bseindia.com/BseIndiaAPI/api/AnnSubCategoryGetData/w",
            params={
                "pageno": 1,
                "strCat": -1,
                "strPrevDate": from_dt.strftime("%Y%m%d"),
                "strScrip": scrip_code,
                "strSearch": "P",
                "strToDate": to_dt.strftime("%Y%m%d"),
                "strType": "C",
                "subcategory": -1,
            },
            headers=BSE_HEADERS,
            timeout=timeout,
        )
        if not resp.ok:
            return []
        payload = resp.json() or {}
        rows = payload.get("Table") or []
        out: list[dict[str, Any]] = []
        for r in rows:
            out.append(
                {
                    "symbol": str(r.get("SLONGNAME") or r.get("SCRIP_CD") or "").strip(),
                    "bse_code": str(r.get("SCRIP_CD") or "").strip(),
                    "headline": str(r.get("NEWSSUB") or r.get("HEADLINE") or "").strip(),
                    "category": str(r.get("CATEGORYNAME") or "").strip(),
                    "date": str(r.get("NEWS_DT") or r.get("DissemDT") or "").strip(),
                    "pdf_url": (
                        f"https://www.bseindia.com/xml-data/corpfiling/AttachLive/{r.get('ATTACHMENTNAME')}"
                        if r.get("ATTACHMENTNAME")
                        else ""
                    ),
                    "source": "BSE",
                }
            )
        return out
    except Exception:
        return []


def fetch_nse_pit_insider_trades(
    days: int = 14,
    cache_path: Path = ROOT_DIR / "data/raw/nse_pit_cache.json",
    max_age_hours: int = 12,
    timeout: int = 15,
) -> dict[str, dict[str, Any]]:
    """
    Fetch NSE PIT (Prohibition of Insider Trading) disclosures and aggregate open-market
    promoter/director net buy vs sell value (in Rs Cr) per symbol.
    """
    now_ts = time.time()
    if cache_path.exists() and (now_ts - cache_path.stat().st_mtime) < (max_age_hours * 3600):
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(cached, dict):
                return cached
        except Exception:
            pass

    to_dt = date.today()
    from_dt = to_dt - timedelta(days=max(days, 1))
    summary: dict[str, dict[str, Any]] = {}

    try:
        sess = requests.Session()
        sess.headers.update(NSE_HEADERS)
        # Warm cookies via filings page (more reliable than homepage)
        sess.get(
            "https://www.nseindia.com/companies-listing/corporate-filings-insider-trading",
            timeout=timeout,
        )
        resp = sess.get(
            "https://www.nseindia.com/api/corporates-pit",
            params={
                "index": "equities",
                "from_date": from_dt.strftime("%d-%m-%Y"),
                "to_date": to_dt.strftime("%d-%m-%Y"),
            },
            timeout=timeout,
        )
        if not resp.ok:
            return summary
        payload = resp.json() or {}
        rows = payload.get("data") if isinstance(payload, dict) else (payload if isinstance(payload, list) else [])

        for row in rows:
            sym = str(row.get("symbol") or "").strip().upper()
            if not sym:
                continue
            mode = str(row.get("acqMode") or "").strip().lower()
            cat = str(row.get("personCategory") or "").strip().lower()
            if "market" not in mode:
                continue  # ignore ESOPs, gifts, off-market pledges
            if not any(k in cat for k in ("promoter", "director", "kmp")):
                continue
            tx = str(row.get("tdpTransactionType") or "").strip().lower()
            try:
                val_cr = float(str(row.get("secVal") or "0").replace(",", "")) / 1e7
            except Exception:
                val_cr = 0.0
            if val_cr <= 0:
                continue

            entry = summary.setdefault(
                sym,
                {"buy_cr": 0.0, "sell_cr": 0.0, "net_cr": 0.0, "buy_count": 0, "sell_count": 0},
            )
            if "buy" in tx or "acq" in tx:
                entry["buy_cr"] = round(entry["buy_cr"] + val_cr, 2)
                entry["buy_count"] += 1
            elif "sell" in tx or "disp" in tx:
                entry["sell_cr"] = round(entry["sell_cr"] + val_cr, 2)
                entry["sell_count"] += 1
            entry["net_cr"] = round(entry["buy_cr"] - entry["sell_cr"], 2)

        if summary:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    except Exception:
        if cache_path.exists():
            try:
                return json.loads(cache_path.read_text(encoding="utf-8")) or {}
            except Exception:
                pass
    return summary
