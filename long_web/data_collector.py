"""Read-only OHLCV reader and polite rate-limited NSE + yfinance collector."""

from __future__ import annotations

import json
import random
import re
import sqlite3
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional

import numpy as np
import pandas as pd
import requests
import yfinance as yf
from bs4 import BeautifulSoup
from dateutil import parser as date_parser
from nse import NSE, RetryConfig

from . import db

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json,text/xml,application/xml,*/*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nseindia.com/",
}

CONFIG_PATH = Path("long_web/config/mb_config.json")


def load_config(path: Path | str = CONFIG_PATH) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _safe_float(val: Any) -> Optional[float]:
    if val is None:
        return None
    if isinstance(val, (int, float, np.integer, np.floating)):
        f = float(val)
        return None if (np.isnan(f) or np.isinf(f)) else f
    s = str(val).strip().replace(",", "")
    if not s or s in ("-", "NA", "N/A", "null", "None", "nan"):
        return None
    try:
        f = float(s)
        return None if (np.isnan(f) or np.isinf(f)) else f
    except ValueError:
        return None


def _parse_date_iso(val: Any) -> Optional[str]:
    if not val:
        return None
    if isinstance(val, (pd.Timestamp, datetime, date)):
        return val.strftime("%Y-%m-%d")
    s = str(val).strip()
    if not s or s == "-":
        return None
    try:
        return date_parser.parse(s).strftime("%Y-%m-%d")
    except Exception:
        return None


def _is_stale(ts_iso: Optional[str], ttl_days: int) -> bool:
    if not ts_iso:
        return True
    try:
        dt = datetime.strptime(ts_iso[:19], "%Y-%m-%dT%H:%M:%S")
        return (datetime.utcnow() - dt) >= timedelta(days=ttl_days)
    except Exception:
        return True


def _polite_sleep(cfg: dict[str, Any]) -> None:
    u = cfg.get("universe", {})
    lo = float(u.get("polite_delay_min_s", 0.6))
    hi = float(u.get("polite_delay_max_s", 1.2))
    time.sleep(random.uniform(lo, hi))


def open_ohlcv_ro(ohlcv_db_path: Path | str = "data/ohlcv_cache.db") -> sqlite3.Connection:
    """Open data/ohlcv_cache.db strictly READ-ONLY."""
    p = Path(ohlcv_db_path).resolve()
    uri = f"file:{p.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def load_ohlcv_df(ohlcv_db_path: Path | str, symbol: str) -> pd.DataFrame:
    """Read daily OHLCV bars for a single symbol (strictly read-only)."""
    conn = open_ohlcv_ro(ohlcv_db_path)
    try:
        rows = conn.execute(
            "SELECT date, open, high, low, close, volume FROM ohlcv WHERE symbol = ? ORDER BY date ASC",
            (symbol,),
        ).fetchall()
    finally:
        conn.close()
    if not rows:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
    df = pd.DataFrame([dict(r) for r in rows])
    df["date"] = pd.to_datetime(df["date"])
    df = df.set_index("date").sort_index()
    for col in ("open", "high", "low", "close", "volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    return df.dropna(subset=["close"])


def load_all_ohlcv_symbols(ohlcv_db_path: Path | str) -> list[str]:
    conn = open_ohlcv_ro(ohlcv_db_path)
    try:
        rows = conn.execute(
            "SELECT DISTINCT symbol FROM ohlcv WHERE symbol NOT LIKE '^%' ORDER BY symbol"
        ).fetchall()
    finally:
        conn.close()
    return [r[0] for r in rows]


def _parse_ddmmyyyy_suffix(name: str, prefix: str) -> date:
    stem = Path(name).stem
    if stem.startswith(prefix):
        s = stem[len(prefix) :]
        if len(s) == 8 and s.isdigit():
            try:
                return datetime.strptime(s, "%d%m%Y").date()
            except ValueError:
                pass
    return date.min


def _strip_df(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    out.columns = [str(c).strip() for c in out.columns]
    for col in out.columns:
        out[col] = out[col].astype(str).str.strip()
    return out


def load_etf_set(raw_dir: Path | str = "data/raw") -> set[str]:
    p = Path(raw_dir) / "nse_etf_list.json"
    if not p.exists():
        return set()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return {str(x).strip().upper() for x in data if x}
    except Exception:
        pass
    return set()


def load_bhavcopy_delivery_stats(
    raw_dir: Path | str = "data/raw", max_files: int = 20
) -> dict[str, dict[str, Any]]:
    """Read up to latest 20 local sec_bhavdata_full_*.csv files (read-only) for EQ delivery & turnover."""
    rdir = Path(raw_dir)
    files = sorted(
        rdir.glob("sec_bhavdata_full_*.csv"),
        key=lambda p: (_parse_ddmmyyyy_suffix(p.name, "sec_bhavdata_full_"), p.stat().st_mtime),
        reverse=True,
    )[:max_files]
    if not files:
        return {}

    per_sym_deliv: dict[str, list[float]] = {}
    per_sym_series: dict[str, str] = {}
    per_sym_turn_cr: dict[str, list[float]] = {}
    per_sym_last_close: dict[str, float] = {}
    latest_date_str: Optional[str] = None

    for idx, fpath in enumerate(files):
        try:
            df = _strip_df(pd.read_csv(fpath, dtype=str, keep_default_na=False))
        except Exception:
            continue
        if "SYMBOL" not in df.columns or "SERIES" not in df.columns:
            continue
        df["SYMBOL"] = df["SYMBOL"].str.upper()
        df["SERIES"] = df["SERIES"].str.upper()
        eq = df[df["SERIES"] == "EQ"]
        if idx == 0 and "DATE1" in eq.columns and not eq.empty:
            latest_date_str = _parse_date_iso(eq["DATE1"].iloc[0])
        for row in eq.itertuples(index=False):
            sym = getattr(row, "SYMBOL", "")
            if not sym:
                continue
            per_sym_series.setdefault(sym, "EQ")
            dper = _safe_float(getattr(row, "DELIV_PER", None))
            if dper is not None and dper >= 0:
                per_sym_deliv.setdefault(sym, []).append(dper)
            tl = _safe_float(getattr(row, "TURNOVER_LACS", None))
            if tl is not None:
                per_sym_turn_cr.setdefault(sym, []).append(tl / 100.0)
            if idx == 0:
                cp = _safe_float(getattr(row, "CLOSE_PRICE", None))
                if cp is not None:
                    per_sym_last_close[sym] = cp

    stats: dict[str, dict[str, Any]] = {}
    for sym in per_sym_series:
        delivs = per_sym_deliv.get(sym, [])
        turns = per_sym_turn_cr.get(sym, [])
        stats[sym] = {
            "series": per_sym_series[sym],
            "avg_deliv_20d": float(np.mean(delivs)) if delivs else None,
            "latest_deliv_per": float(delivs[0]) if delivs else None,
            "deliv_obs": len(delivs),
            "bhav_turn_cr_median": float(np.median(turns)) if turns else None,
            "last_close": per_sym_last_close.get(sym),
            "bhav_date": latest_date_str,
        }
    return stats


def load_local_surveillance_map(raw_dir: Path | str = "data/raw") -> dict[str, dict[str, Any]]:
    """Parse newest sec_list_*.csv (read-only) for GSM remarks and circuit bands."""
    rdir = Path(raw_dir)
    files = sorted(
        rdir.glob("sec_list_*.csv"),
        key=lambda p: (_parse_ddmmyyyy_suffix(p.name, "sec_list_"), p.stat().st_mtime),
        reverse=True,
    )
    out: dict[str, dict[str, Any]] = {}
    for fpath in files:
        try:
            df = _strip_df(pd.read_csv(fpath, dtype=str, keep_default_na=False))
        except Exception:
            continue
        if not {"Symbol", "Series", "Band", "Remarks"}.issubset(df.columns):
            continue
        df["Symbol"] = df["Symbol"].str.upper()
        df["Series"] = df["Series"].str.upper()
        for row in df.itertuples(index=False):
            sym = row.Symbol
            if not sym:
                continue
            existing = out.get(sym)
            if existing and row.Series != "EQ":
                continue
            rem = (row.Remarks or "").strip()
            band = (row.Band or "").strip()
            out[sym] = {
                "series": row.Series,
                "band": band,
                "remarks": "" if rem == "-" else rem,
                "stage": _classify_surveillance_text(rem),
            }
        break
    return out


def _classify_surveillance_text(text: str) -> str:
    t = (text or "").upper()
    if not t or t == "-":
        return "NONE"
    if "GSM" in t:
        for roman in ("IV", "III", "II", "I", "0"):
            if re.search(rf"STAGE\s*-?\s*{roman}\b", t) or re.search(rf"\b{roman}\b", t):
                return f"GSM-{roman}"
        return "GSM-I"
    if "ESM" in t:
        if "II" in t or "2" in t:
            return "ESM-II"
        return "ESM-I"
    if "IBC" in t:
        return "ASM-IBC"
    if "LONG TERM" in t or "LTASM" in t or "LT-ASM" in t:
        for roman, num in (("IV", "4"), ("III", "3"), ("II", "2"), ("I", "1")):
            if re.search(rf"STAGE\s*-?\s*({roman}|{num})\b", t):
                return f"LTASM-{roman}"
        return "LTASM-I"
    if "SHORT TERM" in t or "STASM" in t or "ST-ASM" in t:
        if re.search(r"STAGE\s*-?\s*(II|2)\b", t):
            return "STASM-II"
        return "STASM-I"
    if "ASM" in t:
        return "LTASM-I"
    return "NONE"


def fetch_live_surveillance(conn: sqlite3.Connection, cfg: dict[str, Any]) -> dict[str, str]:
    """Best-effort daily fetch of NSE ASM/GSM/ESM lists. Falls back cleanly to empty dict."""
    ttl = int(cfg.get("universe", {}).get("surveillance_ttl_days", 1))
    cached = db.get_kv(conn, "surveillance_live")
    if cached and not _is_stale(cached.get("updated_at"), ttl):
        return cached.get("value") or {}

    result: dict[str, str] = {}
    sess = requests.Session()
    sess.headers.update(BROWSER_HEADERS)
    try:
        sess.get("https://www.nseindia.com/", timeout=8)
    except Exception:
        pass

    endpoints = [
        ("https://www.nseindia.com/api/reportASM", "ASM"),
        ("https://www.nseindia.com/api/reportGSM", "GSM"),
        ("https://www.nseindia.com/api/reportESM", "ESM"),
    ]
    for url, kind in endpoints:
        try:
            _polite_sleep(cfg)
            r = sess.get(url, timeout=10)
            if r.status_code != 200:
                continue
            payload = r.json()
            if isinstance(payload, dict):
                for bucket_name, items in payload.items():
                    if not isinstance(items, list):
                        continue
                    for it in items:
                        if not isinstance(it, dict):
                            continue
                        sym = str(it.get("symbol") or it.get("SYMBOL") or "").strip().upper()
                        if not sym:
                            continue
                        stage_raw = str(
                            it.get("adv")
                            or it.get("stage")
                            or it.get("surveillanceStage")
                            or it.get("remarks")
                            or bucket_name
                        )
                        if kind == "ASM":
                            if "longterm" in bucket_name.lower():
                                stage = _classify_surveillance_text(f"LTASM {stage_raw}")
                            elif "shortterm" in bucket_name.lower():
                                stage = _classify_surveillance_text(f"STASM {stage_raw}")
                            else:
                                stage = _classify_surveillance_text(f"ASM {stage_raw}")
                        elif kind == "GSM":
                            stage = _classify_surveillance_text(f"GSM {stage_raw}")
                        else:
                            stage = _classify_surveillance_text(f"ESM {stage_raw}")
                        # Keep the strictest stage if multiple hits.
                        result[sym] = _pick_stricter_stage(result.get(sym, "NONE"), stage)
        except Exception:
            continue

    db.set_kv(conn, "surveillance_live", result)
    conn.commit()
    return result


def _pick_stricter_stage(a: str, b: str) -> str:
    rank = {
        "NONE": 0,
        "GSM-0": 1,
        "STASM-I": 2,
        "LTASM-I": 3,
        "LTASM-II": 4,
        "STASM-II": 5,
        "LTASM-III": 6,
        "LTASM-IV": 7,
        "ESM-I": 8,
        "ESM-II": 9,
        "ASM-IBC": 10,
        "GSM-I": 11,
        "GSM-II": 12,
        "GSM-III": 13,
        "GSM-IV": 14,
    }
    return a if rank.get(a, 0) >= rank.get(b, 0) else b


def build_liquid_universe(
    cfg: dict[str, Any],
    bhav_stats: dict[str, dict[str, Any]],
    surv_local: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Filter ohlcv_cache.db + sec_bhavdata_full for EQ, non-ETF, ADV_20D >= min_adv_20d_cr."""
    ohlcv_db = cfg["paths"]["ohlcv_db"]
    raw_dir = cfg["paths"]["raw_dir"]
    min_adv = float(cfg["universe"].get("min_adv_20d_cr", 10.0))
    etf_set = load_etf_set(raw_dir)

    conn = open_ohlcv_ro(ohlcv_db)
    try:
        rows = conn.execute(
            """
            SELECT symbol, date, close, volume
            FROM ohlcv
            WHERE symbol NOT LIKE '^%'
            ORDER BY symbol, date DESC
            """
        ).fetchall()
    finally:
        conn.close()

    buckets: dict[str, list[tuple[str, float, float]]] = {}
    for r in rows:
        sym = str(r["symbol"]).upper()
        if len(buckets.get(sym, [])) < 20:
            c = _safe_float(r["close"])
            v = _safe_float(r["volume"])
            if c is not None and v is not None:
                buckets.setdefault(sym, []).append((r["date"], c, v))

    universe: list[dict[str, Any]] = []
    for sym, bars in buckets.items():
        if sym in etf_set or sym.endswith("BEES") or "ETF" in sym:
            continue
        bstat = bhav_stats.get(sym)
        if bstat and bstat.get("series") != "EQ":
            continue
        turns = [c * v / 1e7 for _, c, v in bars if c > 0 and v >= 0]
        adv_20d = float(np.median(turns)) if turns else 0.0
        if adv_20d < min_adv:
            continue
        sinfo = surv_local.get(sym, {})
        universe.append(
            {
                "symbol": sym,
                "adv_20d_cr": round(adv_20d, 2),
                "avg_deliv_20d": round(bstat["avg_deliv_20d"], 2) if bstat and bstat.get("avg_deliv_20d") is not None else None,
                "latest_deliv_per": round(bstat["latest_deliv_per"], 2) if bstat and bstat.get("latest_deliv_per") is not None else None,
                "surveillance_stage": sinfo.get("stage", "NONE"),
                "price_band": sinfo.get("band", ""),
            }
        )
    universe.sort(key=lambda x: x["adv_20d_cr"], reverse=True)
    return universe


def _detect_bfsi(cfg: dict[str, Any], *labels: Optional[str]) -> bool:
    joined = " ".join(str(x or "").lower() for x in labels)
    return any(kw in joined for kw in cfg.get("bfsi_keywords", []))


def _pick_row(df: Optional[pd.DataFrame], *names: str) -> Optional[pd.Series]:
    if df is None or df.empty:
        return None
    idx_map = {str(i).strip().lower(): i for i in df.index}
    for n in names:
        key = n.strip().lower()
        if key in idx_map:
            return df.loc[idx_map[key]]
    return None


def _val_at(series: Optional[pd.Series], col: Any) -> Optional[float]:
    if series is None or col not in series.index:
        return None
    return _safe_float(series[col])


def _div_cr(val: Optional[float], divisor: float = 1e7) -> Optional[float]:
    if val is None:
        return None
    return round(val / divisor, 4)


def _fetch_yfinance_bundle(
    symbol: str, cfg: dict[str, Any]
) -> dict[str, Any]:
    """Fetch yfinance info + quarterly & annual statements (INR -> Rs Cr)."""
    tax_rate = float(cfg.get("core_tax_rate", 0.2517))
    t = yf.Ticker(f"{symbol}.NS")
    info = {}
    try:
        info = t.info or {}
    except Exception:
        info = {}

    q_rows: list[dict[str, Any]] = []
    q_extra: dict[str, dict[str, Any]] = {}
    try:
        qf = t.quarterly_financials
        if qf is not None and not qf.empty:
            rev_s = _pick_row(qf, "Operating Revenue", "Total Revenue")
            ebitda_s = _pick_row(qf, "EBITDA", "Normalized EBITDA")
            ebit_s = _pick_row(qf, "EBIT", "Operating Income")
            dep_s = _pick_row(qf, "Reconciled Depreciation", "Depreciation And Amortization In Income Statement", "Depreciation Income Statement")
            oi_s = _pick_row(qf, "Other Non Operating Income Expenses", "Other Income Expense")
            int_inc_s = _pick_row(qf, "Interest Income Non Operating", "Interest Income")
            int_s = _pick_row(qf, "Interest Expense Non Operating", "Interest Expense")
            pbt_s = _pick_row(qf, "Pretax Income")
            tax_s = _pick_row(qf, "Tax Provision")
            pat_s = _pick_row(qf, "Net Income Common Stockholders", "Net Income", "Net Income From Continuing Operation Net Minority Interest")
            exc_s = _pick_row(qf, "Special Income Charges", "Total Unusual Items", "Total Unusual Items Excluding Goodwill")
            gp_s = _pick_row(qf, "Gross Profit")

            for col in qf.columns:
                pend = _parse_date_iso(col)
                if not pend:
                    continue
                rev = _div_cr(_val_at(rev_s, col))
                ebit = _div_cr(_val_at(ebit_s, col))
                dep = _div_cr(_val_at(dep_s, col)) or 0.0
                ebitda = _div_cr(_val_at(ebitda_s, col))
                oi_raw = _val_at(oi_s, col)
                int_inc_raw = _val_at(int_inc_s, col)
                oi = _div_cr(
                    (oi_raw or 0.0) + (int_inc_raw or 0.0)
                    if (oi_raw is not None or int_inc_raw is not None)
                    else None
                )
                interest = _div_cr(_val_at(int_s, col))
                if interest is not None:
                    interest = abs(interest)
                pbt = _div_cr(_val_at(pbt_s, col))
                tax = _div_cr(_val_at(tax_s, col))
                pat = _div_cr(_val_at(pat_s, col))
                exc = _div_cr(_val_at(exc_s, col))
                gp = _div_cr(_val_at(gp_s, col))

                if ebit is None and pbt is not None:
                    ebit = round(pbt + (interest or 0.0) - (oi or 0.0), 4)
                if ebitda is None and ebit is not None:
                    ebitda = round(ebit + abs(dep), 4)
                # Core PAT adjustment when Other Income > 15% of PBT
                core_pat = pat
                if (
                    pbt is not None
                    and pbt > 0
                    and oi is not None
                    and oi > 0.15 * pbt
                    and ebit is not None
                ):
                    core_pat = round((ebit - (interest or 0.0)) * (1.0 - tax_rate), 4)
                opm = round((ebitda / rev) * 100.0, 2) if (ebitda is not None and rev and rev > 0) else None
                if rev is None and pat is None:
                    continue
                q_rows.append(
                    {
                        "symbol": symbol,
                        "period_end": pend,
                        "filing_date": None,
                        "revenue_cr": rev,
                        "ebitda_cr": ebitda,
                        "ebit_cr": ebit,
                        "other_income_cr": oi if oi is not None else 0.0,
                        "interest_cr": interest if interest is not None else 0.0,
                        "pbt_cr": pbt,
                        "tax_cr": tax,
                        "pat_cr": pat,
                        "core_pat_cr": core_pat,
                        "opm_pct": opm,
                        "exceptional_cr": exc if exc is not None else 0.0,
                        "source": "yfinance",
                    }
                )
                q_extra[pend] = {
                    "gross_profit_cr": gp,
                    "gross_margin_pct": round((gp / rev) * 100.0, 2) if (gp is not None and rev and rev > 0) else None,
                }
    except Exception:
        pass

    a_rows: list[dict[str, Any]] = []
    a_extra: dict[str, dict[str, Any]] = {}
    try:
        af = t.financials
        bs = t.balance_sheet
        cf = t.cashflow

        cols = set()
        for df in (af, bs, cf):
            if df is not None and not df.empty:
                for c in df.columns:
                    cols.add(c)

        rev_s = _pick_row(af, "Operating Revenue", "Total Revenue")
        ebitda_s = _pick_row(af, "EBITDA", "Normalized EBITDA")
        ebit_s = _pick_row(af, "EBIT", "Operating Income")
        dep_s = _pick_row(af, "Reconciled Depreciation", "Depreciation And Amortization In Income Statement")
        oi_s = _pick_row(af, "Other Non Operating Income Expenses", "Other Income Expense")
        int_inc_s = _pick_row(af, "Interest Income Non Operating", "Interest Income")
        int_s = _pick_row(af, "Interest Expense Non Operating", "Interest Expense")
        pbt_s = _pick_row(af, "Pretax Income")
        tax_s = _pick_row(af, "Tax Provision")
        pat_s = _pick_row(af, "Net Income Common Stockholders", "Net Income")

        cfo_s = _pick_row(cf, "Operating Cash Flow", "Cash Flow From Continuing Operating Activities")
        capex_s = _pick_row(cf, "Capital Expenditure", "Capital Expenditure Reported")
        fcf_s = _pick_row(cf, "Free Cash Flow")
        iss_s = _pick_row(cf, "Issuance Of Capital Stock", "Common Stock Issuance")

        debt_s = _pick_row(bs, "Total Debt")
        cash_s = _pick_row(bs, "Cash Cash Equivalents And Short Term Investments", "Cash And Cash Equivalents", "Cash Financial")
        net_ppe_s = _pick_row(bs, "Net PPE")
        gross_ppe_s = _pick_row(bs, "Gross PPE")
        cwip_s = _pick_row(bs, "Construction In Progress")
        rec_s = _pick_row(bs, "Accounts Receivable", "Receivables")
        inv_s = _pick_row(bs, "Inventory", "Inventories")
        eq_s = _pick_row(bs, "Stockholders Equity", "Common Stock Equity", "Total Equity Gross Minority Interest")
        ta_s = _pick_row(bs, "Total Assets")
        sh_s = _pick_row(bs, "Ordinary Shares Number", "Share Issued")

        for col in sorted(cols, reverse=True):
            fy_end = _parse_date_iso(col)
            if not fy_end:
                continue
            rev = _div_cr(_val_at(rev_s, col))
            ebit = _div_cr(_val_at(ebit_s, col))
            dep = _div_cr(_val_at(dep_s, col)) or 0.0
            ebitda = _div_cr(_val_at(ebitda_s, col))
            pbt = _div_cr(_val_at(pbt_s, col))
            tax = _div_cr(_val_at(tax_s, col))
            interest = _div_cr(_val_at(int_s, col))
            if interest is not None:
                interest = abs(interest)
            oi_raw = _val_at(oi_s, col)
            int_inc_raw = _val_at(int_inc_s, col)
            oi = _div_cr(
                (oi_raw or 0.0) + (int_inc_raw or 0.0)
                if (oi_raw is not None or int_inc_raw is not None)
                else None
            )
            pat = _div_cr(_val_at(pat_s, col))
            if ebit is None and pbt is not None:
                ebit = round(pbt + (interest or 0.0) - (oi or 0.0), 4)
            if ebitda is None and ebit is not None:
                ebitda = round(ebit + abs(dep), 4)

            cfo = _div_cr(_val_at(cfo_s, col))
            capex_raw = _div_cr(_val_at(capex_s, col))
            capex = abs(capex_raw) if capex_raw is not None else None
            fcf_raw = _div_cr(_val_at(fcf_s, col))
            fcf = fcf_raw if fcf_raw is not None else (round(cfo - (capex or 0.0), 4) if cfo is not None else None)
            issuance = _div_cr(_val_at(iss_s, col))

            debt = _div_cr(_val_at(debt_s, col))
            cash = _div_cr(_val_at(cash_s, col))
            net_block = _div_cr(_val_at(net_ppe_s, col))
            gross_block = _div_cr(_val_at(gross_ppe_s, col))
            cwip = _div_cr(_val_at(cwip_s, col))
            rec = _div_cr(_val_at(rec_s, col))
            inv = _div_cr(_val_at(inv_s, col))
            equity = _div_cr(_val_at(eq_s, col))
            total_assets = _div_cr(_val_at(ta_s, col))
            shares_out = _val_at(sh_s, col)

            cap_emp = None
            if equity is not None:
                cap_emp = equity + (debt or 0.0) - (cash or 0.0)
                if cap_emp <= 0:
                    cap_emp = equity + (debt or 0.0)
            roce = round((ebit / cap_emp) * 100.0, 2) if (ebit is not None and cap_emp and cap_emp > 0) else None
            roe = round((pat / equity) * 100.0, 2) if (pat is not None and equity and equity > 0) else None
            roa = round((pat / total_assets) * 100.0, 2) if (pat is not None and total_assets and total_assets > 0) else None

            if rev is None and pat is None and equity is None:
                continue

            a_rows.append(
                {
                    "symbol": symbol,
                    "fy_end": fy_end,
                    "revenue_cr": rev,
                    "ebitda_cr": ebitda,
                    "ebit_cr": ebit,
                    "pat_cr": pat,
                    "cfo_cr": cfo,
                    "capex_cr": capex,
                    "fcf_cr": fcf,
                    "total_debt_cr": debt,
                    "cash_cr": cash,
                    "net_block_cr": net_block,
                    "cwip_cr": cwip,
                    "receivables_cr": rec,
                    "inventory_cr": inv,
                    "equity_cr": equity,
                    "roce_pct": roce,
                    "roe_pct": roe,
                    "roa_pct": roa,
                    "shares_out": shares_out,
                    "source": "yfinance",
                }
            )
            a_extra[fy_end] = {
                "pbt_cr": pbt,
                "tax_cr": tax,
                "interest_cr": interest,
                "other_income_cr": oi,
                "gross_block_cr": gross_block,
                "total_assets_cr": total_assets,
                "issuance_cr": issuance,
            }
    except Exception:
        pass

    # Also grab semi-annual cashflow if available (for Track B H1 CFO YoY improvement check)
    q_cfo_extra: dict[str, float] = {}
    try:
        qcf = t.quarterly_cashflow
        if qcf is not None and not qcf.empty:
            cfo_s = _pick_row(qcf, "Operating Cash Flow", "Cash Flow From Continuing Operating Activities")
            if cfo_s is not None:
                for col in qcf.columns:
                    pend = _parse_date_iso(col)
                    val = _div_cr(_val_at(cfo_s, col))
                    if pend and val is not None:
                        q_cfo_extra[pend] = val
    except Exception:
        pass

    mcap_cr = _div_cr(_safe_float(info.get("marketCap")))
    ev_cr = _div_cr(_safe_float(info.get("enterpriseValue")))
    first_trade_ms = _safe_float(info.get("firstTradeDateMilliseconds"))
    first_trade_iso = (
        datetime.utcfromtimestamp(first_trade_ms / 1000.0).strftime("%Y-%m-%d")
        if first_trade_ms
        else None
    )

    return {
        "info": {
            "sector": info.get("sector"),
            "industry": info.get("industry"),
            "company_name": info.get("longName") or info.get("shortName"),
            "market_cap_cr": mcap_cr,
            "enterprise_value_cr": ev_cr,
            "shares_outstanding": _safe_float(info.get("sharesOutstanding")),
            "trailing_pe": _safe_float(info.get("trailingPE")),
            "forward_pe": _safe_float(info.get("forwardPE")),
            "held_insiders_pct": round(float(info["heldPercentInsiders"]) * 100.0, 2) if _safe_float(info.get("heldPercentInsiders")) is not None else None,
            "held_inst_pct": round(float(info["heldPercentInstitutions"]) * 100.0, 2) if _safe_float(info.get("heldPercentInstitutions")) is not None else None,
            "first_trade_date": first_trade_iso,
            "total_cash_cr": _div_cr(_safe_float(info.get("totalCash"))),
            "total_debt_cr": _div_cr(_safe_float(info.get("totalDebt"))),
        },
        "quarterly": q_rows,
        "quarterly_extra": q_extra,
        "annual": a_rows,
        "annual_extra": a_extra,
        "q_cfo": q_cfo_extra,
    }


def _parse_nse_results_comparison(
    symbol: str, payload: Any, cfg: dict[str, Any]
) -> list[dict[str, Any]]:
    """Parse nse.results_comparison (values in INR Lakhs -> divide by 100 for Rs Cr)."""
    tax_rate = float(cfg.get("core_tax_rate", 0.2517))
    if not isinstance(payload, dict):
        return []
    items = payload.get("resCmpData") or []
    out: list[dict[str, Any]] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        pend = _parse_date_iso(it.get("re_to_dt"))
        if not pend:
            continue
        # Ensure it's a ~3-month quarterly bar (skip annual/half-year rows)
        pstart = _parse_date_iso(it.get("re_from_dt"))
        if pstart:
            try:
                days = (datetime.strptime(pend, "%Y-%m-%d") - datetime.strptime(pstart, "%Y-%m-%d")).days
                if days < 70 or days > 110:
                    continue
            except Exception:
                pass
        rev = _div_cr(_safe_float(it.get("re_net_sale")), 100.0)
        oi = _div_cr(_safe_float(it.get("re_oth_inc_new") or it.get("re_oth_inc")), 100.0) or 0.0
        interest = abs(_div_cr(_safe_float(it.get("re_int_new")), 100.0) or 0.0)
        dep = abs(_div_cr(_safe_float(it.get("re_depr_und_exp")), 100.0) or 0.0)
        exc = _div_cr(_safe_float(it.get("re_excepn_items_new") or it.get("re_excepn_items")), 100.0) or 0.0
        pbt = _div_cr(_safe_float(it.get("re_pro_loss_bef_tax")), 100.0)
        curr_tax = _div_cr(_safe_float(it.get("re_curr_tax")), 100.0) or 0.0
        def_tax = _div_cr(_safe_float(it.get("re_deff_tax")), 100.0) or 0.0
        tax = round(curr_tax + def_tax, 4) if (it.get("re_curr_tax") is not None or it.get("re_deff_tax") is not None) else None
        pat = _div_cr(_safe_float(it.get("re_con_pro_loss") or it.get("re_net_profit")), 100.0)
        ebit = round(pbt + interest - oi, 4) if pbt is not None else None
        ebitda = round(ebit + dep, 4) if ebit is not None else None
        core_pat = pat
        if pbt is not None and pbt > 0 and oi > 0.15 * pbt and ebit is not None:
            core_pat = round((ebit - interest) * (1.0 - tax_rate), 4)
        opm = round((ebitda / rev) * 100.0, 2) if (ebitda is not None and rev and rev > 0) else None
        out.append(
            {
                "symbol": symbol,
                "period_end": pend,
                "filing_date": _parse_date_iso(it.get("re_create_dt")),
                "revenue_cr": rev,
                "ebitda_cr": ebitda,
                "ebit_cr": ebit,
                "other_income_cr": oi,
                "interest_cr": interest,
                "pbt_cr": pbt,
                "tax_cr": tax,
                "pat_cr": pat,
                "core_pat_cr": core_pat,
                "opm_pct": opm,
                "exceptional_cr": exc,
                "source": "nse_results_comparison",
            }
        )
    return out


def _parse_indas_xbrl(symbol: str, url: str, period_end: str, filing_date: Optional[str], cache_dir: Path, cfg: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Parse one NSE INDAS quarterly XBRL XML (raw INR -> /1e7 for Rs Cr)."""
    tax_rate = float(cfg.get("core_tax_rate", 0.2517))
    xdir = cache_dir / "fr_xbrl"
    xdir.mkdir(parents=True, exist_ok=True)
    fname = re.sub(r"[^A-Za-z0-9_.-]", "_", url.split("/")[-1])
    fpath = xdir / fname
    raw_bytes: Optional[bytes] = None
    if fpath.exists() and fpath.stat().st_size > 200:
        raw_bytes = fpath.read_bytes()
    else:
        try:
            _polite_sleep(cfg)
            r = requests.get(url, headers=BROWSER_HEADERS, timeout=15)
            if r.status_code == 200 and len(r.content) > 200:
                raw_bytes = r.content
                fpath.write_bytes(raw_bytes)
        except Exception:
            return None
    if not raw_bytes:
        return None

    try:
        root = ET.fromstring(raw_bytes)
    except Exception:
        return None

    vals: dict[str, float] = {}
    for el in root.iter():
        if el.attrib.get("contextRef") != "OneD":
            continue
        tag = el.tag.split("}")[-1]
        v = _safe_float(el.text)
        if v is not None:
            vals[tag] = v

    rev = _div_cr(vals.get("RevenueFromOperations"))
    oi = _div_cr(vals.get("OtherIncome")) or 0.0
    interest = abs(_div_cr(vals.get("FinanceCosts")) or 0.0)
    dep = abs(_div_cr(vals.get("DepreciationDepletionAndAmortisationExpense")) or 0.0)
    exc = _div_cr(vals.get("ExceptionalItemsBeforeTax")) or 0.0
    pbt = _div_cr(vals.get("ProfitBeforeTax"))
    tax = _div_cr(vals.get("TaxExpense"))
    pat = _div_cr(vals.get("ProfitLossForPeriod") or vals.get("ProfitLossForPeriodFromContinuingOperations"))
    if rev is None and pat is None:
        return None
    ebit = round(pbt + interest - oi, 4) if pbt is not None else None
    ebitda = round(ebit + dep, 4) if ebit is not None else None
    core_pat = pat
    if pbt is not None and pbt > 0 and oi > 0.15 * pbt and ebit is not None:
        core_pat = round((ebit - interest) * (1.0 - tax_rate), 4)
    opm = round((ebitda / rev) * 100.0, 2) if (ebitda is not None and rev and rev > 0) else None
    return {
        "symbol": symbol,
        "period_end": period_end,
        "filing_date": filing_date,
        "revenue_cr": rev,
        "ebitda_cr": ebitda,
        "ebit_cr": ebit,
        "other_income_cr": oi,
        "interest_cr": interest,
        "pbt_cr": pbt,
        "tax_cr": tax,
        "pat_cr": pat,
        "core_pat_cr": core_pat,
        "opm_pct": opm,
        "exceptional_cr": exc,
        "source": "nse_xbrl",
    }


def _parse_shp_xbrl(symbol: str, url: str, quarter_end: str, cache_dir: Path, cfg: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Parse one NSE Shareholding Pattern XBRL XML file."""
    sdir = cache_dir / "shp_xbrl"
    sdir.mkdir(parents=True, exist_ok=True)
    fname = re.sub(r"[^A-Za-z0-9_.-]", "_", url.split("/")[-1])
    fpath = sdir / fname
    raw_bytes: Optional[bytes] = None
    if fpath.exists() and fpath.stat().st_size > 200:
        raw_bytes = fpath.read_bytes()
    else:
        try:
            _polite_sleep(cfg)
            r = requests.get(url, headers=BROWSER_HEADERS, timeout=15)
            if r.status_code == 200 and len(r.content) > 200:
                raw_bytes = r.content
                fpath.write_bytes(raw_bytes)
        except Exception:
            return None
    if not raw_bytes:
        return None

    try:
        root = ET.fromstring(raw_bytes)
    except Exception:
        return None

    pct_by_ctx: dict[str, float] = {}
    holders_by_ctx: dict[str, int] = {}
    names_by_ctx: dict[str, str] = {}
    pledge_prom_pct: Optional[float] = None
    pledge_flag = False

    for el in root.iter():
        tag = el.tag.split("}")[-1]
        ctx = el.attrib.get("contextRef", "")
        txt = (el.text or "").strip()
        if not txt:
            continue
        if tag == "ShareholdingAsAPercentageOfTotalNumberOfShares":
            v = _safe_float(txt)
            if v is not None:
                pct_by_ctx[ctx] = v * 100.0 if v <= 1.0001 else v
        elif tag == "NumberOfShareholders":
            v = _safe_float(txt)
            if v is not None:
                holders_by_ctx[ctx] = int(round(v))
        elif tag == "NameOfTheShareholder":
            names_by_ctx[ctx] = txt
        elif tag == "EncumberedSharesHeldAsPercentageOfTotalNumberOfShares" and ctx == "ShareholdingOfPromoterAndPromoterGroup_ContextI":
            v = _safe_float(txt)
            if v is not None:
                pledge_prom_pct = v * 100.0 if v <= 1.0001 else v
        elif tag == "SharesPledgedOrOtherwiseEncumberedAsPercentageOfTotalNumberOfShares" and ctx == "ShareholdingOfPromoterAndPromoterGroup_ContextI":
            v = _safe_float(txt)
            if v is not None and pledge_prom_pct is None:
                pledge_prom_pct = v * 100.0 if v <= 1.0001 else v
        elif tag in ("WhetherAnySharesHeldByPromotersAreEncumberedUnderPledgedForPromoterAndPromoterGroup", "WhetherAnySharesHeldByPromotersAreEncumberedUnderNonDisposalUndertakingForPromoterAndPromoterGroup"):
            if txt.lower() == "true":
                pledge_flag = True

    def _p(key: str) -> Optional[float]:
        v = pct_by_ctx.get(key)
        return round(v, 2) if v is not None else None

    promoter_pct = _p("ShareholdingOfPromoterAndPromoterGroup_ContextI")
    dii_pct = _p("InstitutionsDomestic_ContextI")
    mf_pct = _p("MutualFundsOrUTI_ContextI")
    fii_pct = _p("InstitutionsForeign_ContextI")
    public_pct = _p("PublicShareholding_ContextI")
    retail_pct = _p("ResidentIndividualShareholdersHoldingNominalShareCapitalUpToRsTwoLakh_ContextI")
    retail_folios = holders_by_ctx.get("ResidentIndividualShareholdersHoldingNominalShareCapitalUpToRsTwoLakh_ContextI")
    if pledge_prom_pct is None:
        pledge_prom_pct = 0.0 if not pledge_flag else None

    # Extract marquee institutional holders (>1% rows in SHP XML)
    marquee: list[dict[str, Any]] = []
    inst_ctx_keys = (
        "mutualfund",
        "foreignportfolio",
        "institutionsforeign",
        "institutionsdomestic",
        "insurance",
        "alternativeinvestment",
        "sovereignwealth",
        "venturecapital",
        "providentfund",
        "pensionfund",
    )
    for dctx, nm in names_by_ctx.items():
        clean_ctx = dctx[2:] if dctx.startswith("D_") else dctx
        if any(k in clean_ctx.lower() for k in inst_ctx_keys):
            pct = pct_by_ctx.get(clean_ctx)
            if pct is not None and pct >= 0.5:
                marquee.append({"name": nm, "pct": round(pct, 2), "category": clean_ctx.split("_")[0]})

    return {
        "symbol": symbol,
        "quarter_end": quarter_end,
        "promoter_pct": promoter_pct,
        "pledge_pct": round(pledge_prom_pct, 2) if pledge_prom_pct is not None else 0.0,
        "fii_pct": fii_pct if fii_pct is not None else 0.0,
        "dii_pct": dii_pct if dii_pct is not None else 0.0,
        "mf_pct": mf_pct if mf_pct is not None else 0.0,
        "public_pct": public_pct,
        "retail_pct": retail_pct,
        "retail_folios": retail_folios,
        "marquee_entries": marquee,
    }


# Reg 30 Regexes for Forensics, Order Wins, QIP, Pref/Warrants, Promoter Buying
_AUDITOR_RESIGN_RE = re.compile(
    r"auditor.*resign|resign.*(?:statutory\s+)?auditor|cessation\s+of\s+(?:statutory\s+)?auditor",
    re.I,
)
_AUDITOR_ROUTINE_RE = re.compile(
    r"completion\s+of\s+term|expiry\s+of\s+term|retirement|re-?appointment|rotation|internal\s+auditor|secretarial\s+auditor|cost\s+auditor",
    re.I,
)
_FORENSIC_RE = re.compile(r"forensic\s+audit|special\s+audit\s+ordered\s+by\s+sebi|show\s+cause\s+notice.*fraud", re.I)
_FRAUD_DEFAULT_RE = re.compile(
    r"\bfraud\b|loan\s+default|wilful\s+defaulter|account\s+classified\s+as\s+npa|default\s+in\s+payment\s+of\s+interest|debt\s+restructur",
    re.I,
)
_IBC_RE = re.compile(r"\bcirp\b|\bibc\b|corporate\s+insolvency\s+resolution|nclt.*insolvency|winding\s+up\s+petition", re.I)
_IBC_RESOLVED_RE = re.compile(r"setting\s+aside|set\s+aside|dismissed|withdrawn|quashed|stayed\s+by\s+nclat", re.I)
_ORDER_RE = re.compile(r"order\s+(?:win|bagged|received|award)|award(?:ed)?\s+(?:a\s+)?contract|letter\s+of\s+award|\bloa\b|purchase\s+order|work\s+order", re.I)
_MOU_NOISE_RE = re.compile(r"\bmou\b|memorandum\s+of\s+understanding|non-?binding|letter\s+of\s+intent|\bloi\b|exploratory|empanelment", re.I)
_ORDER_AMT_RE = re.compile(
    r"(?:rs\.?|inr|₹)\s*([\d,]+(?:\.\d+)?)\s*(cr(?:ore)?s?|lakh?s?|million|mn|billion|bn)",
    re.I,
)
_QIP_RE = re.compile(r"\bqip\b|qualified\s+institutional\s+placement", re.I)
_PREF_RE = re.compile(r"preferential\s+(?:issue|allotment)|convertible\s+warrant", re.I)
_PROMOTER_BUY_RE = re.compile(r"open\s+market\s+purchase|regulation\s+29\(|reg\.?\s*29\(|sast.*acqui|promoter.*acqui.*shares", re.I)


def _extract_order_cr(text: str) -> float:
    best = 0.0
    for m in _ORDER_AMT_RE.finditer(text or ""):
        num = _safe_float(m.group(1))
        if num is None or num <= 0:
            continue
        unit = m.group(2).lower()
        if unit.startswith("cr"):
            val = num
        elif unit.startswith("lakh"):
            val = num / 100.0
        elif unit in ("million", "mn"):
            val = num * 0.1  # approximate Rs M -> Cr
        elif unit in ("billion", "bn"):
            val = num * 100.0
        else:
            val = 0.0
        if val > best and val < 200000:
            best = val
    return round(best, 2)


def _classify_pdf_doc(desc: str, att_text: str, pdf_url: str) -> Optional[str]:
    """Classify substantive NSE Investor Presentation / Concall Transcript / Meet PDFs."""
    url_l = (pdf_url or "").lower()
    if not url_l.endswith(".pdf"):
        return None
    blob = f"{desc} {att_text} {url_l.split('/')[-1]}".lower()
    # Skip pure audio recordings & bare meeting schedule intimations
    if any(skip in blob for skip in ("audio", "recording", "video link")):
        return None
    if "transcript" in blob:
        return "CONCALL"
    if "investor presentation" in blob or "presentation" in blob:
        return "PPT"
    if any(k in blob for k in ("press release", "media release", "financial results", "earnings release")):
        return "RESULTS_PR"
    if any(k in blob for k in ("analyst", "investor meet", "con. call", "concall", "earnings call")):
        if any(noise in blob for noise in ("schedule", "intimation", "outcome of board", "postponement")):
            return None
        return "CONCALL"
    return None


def _parse_announcements(anns: list[dict[str, Any]]) -> dict[str, Any]:
    red_flags: list[dict[str, str]] = []
    order_wins_cr = 0.0
    order_count = 0
    order_details: list[dict[str, Any]] = []
    qip_hits: list[str] = []
    pref_hits: list[str] = []
    promoter_buy_hits: list[str] = []
    recent_result_dates: list[str] = []
    pdf_docs: list[dict[str, Any]] = []

    for a in anns:
        if not isinstance(a, dict):
            continue
        desc = str(a.get("desc") or "")
        att_text = str(a.get("attchmntText") or "")
        att_file = str(a.get("attchmntFile") or "").strip()
        seq_id = str(a.get("seq_id") or "").strip()
        blob = f"{desc} {att_text}".strip()
        dt_iso = _parse_date_iso(a.get("an_dt") or a.get("sort_date") or a.get("broadcastDate")) or ""

        if att_file and seq_id:
            dtype = _classify_pdf_doc(desc, att_text, att_file)
            if dtype:
                pdf_docs.append(
                    {
                        "seq_id": seq_id,
                        "filing_date": dt_iso,
                        "doc_type": dtype,
                        "desc": desc[:120],
                        "pdf_url": att_file,
                    }
                )

        if _AUDITOR_RESIGN_RE.search(blob) and not _AUDITOR_ROUTINE_RE.search(blob):
            red_flags.append({"type": "AUDITOR_RESIGNATION", "date": dt_iso, "text": blob[:180]})
        if _FORENSIC_RE.search(blob):
            red_flags.append({"type": "FORENSIC_AUDIT", "date": dt_iso, "text": blob[:180]})
        if _FRAUD_DEFAULT_RE.search(blob):
            red_flags.append({"type": "FRAUD_OR_DEFAULT", "date": dt_iso, "text": blob[:180]})
        if _IBC_RE.search(blob):
            is_resolved = bool(_IBC_RESOLVED_RE.search(blob))
            red_flags.append({"type": "CIRP_IBC_RESOLVED" if is_resolved else "CIRP_IBC", "date": dt_iso, "text": blob[:180]})

        if _ORDER_RE.search(blob) and not _MOU_NOISE_RE.search(blob):
            amt = _extract_order_cr(blob)
            if amt > 0:
                order_wins_cr += amt
                order_count += 1
                order_details.append({"date": dt_iso, "cr": amt, "text": desc[:100]})

        if _QIP_RE.search(blob) and any(k in blob.lower() for k in ("allot", "clos", "complet", "floor price", "issue")):
            qip_hits.append(f"{dt_iso}: {blob[:100]}")
        if _PREF_RE.search(blob) and any(k in blob.lower() for k in ("allot", "approv", "issue", "warrant")):
            pref_hits.append(f"{dt_iso}: {blob[:100]}")
        if _PROMOTER_BUY_RE.search(blob):
            promoter_buy_hits.append(f"{dt_iso}: {blob[:100]}")
        if "financial results" in desc.lower():
            recent_result_dates.append(dt_iso)

    # Sort PDF docs: prioritize PPT & CONCALL newest first
    prio = {"PPT": 0, "CONCALL": 1, "RESULTS_PR": 2}
    pdf_docs.sort(key=lambda d: (prio.get(d["doc_type"], 9), d["filing_date"]), reverse=False)
    # Within each doc type keep newest first
    pdf_docs_sorted = sorted(
        pdf_docs,
        key=lambda d: (d["filing_date"], -prio.get(d["doc_type"], 9)),
        reverse=True,
    )

    return {
        "red_flags": red_flags,
        "order_wins_6m_cr": round(order_wins_cr, 2),
        "order_count_6m": order_count,
        "order_details": order_details[:10],
        "qip_hits": qip_hits[:5],
        "pref_hits": pref_hits[:5],
        "promoter_buy_hits": promoter_buy_hits[:5],
        "ann_count_180d": len(anns),
        "pdf_docs": pdf_docs_sorted[:12],
    }


def _parse_quarter_label_iso(label: str) -> Optional[str]:
    """Convert Screener quarter header like 'Sep 2026' to '2026-09-30'."""
    s = (label or "").strip()
    if not s:
        return None
    try:
        dt = date_parser.parse(f"01 {s}")
        # Move to end of month
        next_mo = dt.replace(day=28) + timedelta(days=4)
        eom = next_mo - timedelta(days=next_mo.day)
        return eom.strftime("%Y-%m-%d")
    except Exception:
        return None


def _fetch_screener_shareholding_fallback(
    symbol: str, cfg: dict[str, Any]
) -> list[dict[str, Any]]:
    """Fallback public Screener.in SHP parser for stale/PTT NSE shareholding (e.g. MCX)."""
    hdr = {
        "User-Agent": BROWSER_HEADERS["User-Agent"],
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    urls = [
        f"https://www.screener.in/company/{symbol}/consolidated/",
        f"https://www.screener.in/company/{symbol}/",
    ]
    for url in urls:
        try:
            time.sleep(1.5)
            r = requests.get(url, headers=hdr, timeout=15)
            if r.status_code != 200 or not r.text:
                continue
            soup = BeautifulSoup(r.text, "lxml")
            sec = soup.find("section", id="shareholding")
            if not sec:
                continue
            tbl = sec.find("table", class_="data-table")
            if not tbl:
                continue
            ths = [th.get_text(strip=True) for th in tbl.select("thead th")]
            q_labels = ths[1:]
            if not q_labels:
                continue
            # Map row label -> list of values
            row_map: dict[str, list[str]] = {}
            for tr in tbl.select("tbody tr"):
                tds = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
                if len(tds) < 2:
                    continue
                lbl = re.sub(r"\s*\+\s*$", "", tds[0]).strip().lower()
                row_map[lbl] = tds[1:]

            take_idx = list(range(max(0, len(q_labels) - 4), len(q_labels)))
            rows: list[dict[str, Any]] = []
            for i in reversed(take_idx):
                q_iso = _parse_quarter_label_iso(q_labels[i])
                if not q_iso:
                    continue

                def _get_pct(key_prefix: str) -> Optional[float]:
                    for k, vals in row_map.items():
                        if k.startswith(key_prefix) and i < len(vals):
                            return _safe_float(vals[i].replace("%", "").strip())
                    return None

                def _get_int(key_prefix: str) -> Optional[int]:
                    for k, vals in row_map.items():
                        if key_prefix in k and i < len(vals):
                            v = _safe_float(vals[i].replace(",", "").strip())
                            return int(round(v)) if v is not None else None
                    return None

                prom = _get_pct("promoter")
                fii = _get_pct("fii")
                dii = _get_pct("dii")
                pub = _get_pct("public")
                folios = _get_int("no. of shareholders")
                if fii is None and dii is None and prom is None and pub is None:
                    continue
                rows.append(
                    {
                        "symbol": symbol,
                        "quarter_end": q_iso,
                        "promoter_pct": prom if prom is not None else 0.0,
                        "pledge_pct": None,
                        "fii_pct": fii if fii is not None else 0.0,
                        "dii_pct": dii if dii is not None else 0.0,
                        "mf_pct": None,
                        "public_pct": pub,
                        "retail_pct": None,
                        "retail_folios": folios,
                        "marquee_entries": [],
                    }
                )
            if rows:
                return rows
        except Exception:
            continue
    return []


def refresh_bulk_block_deals(
    nse: NSE, conn: sqlite3.Connection, cfg: dict[str, Any], days_back: int = 90
) -> int:
    """Fetch last 90D NSE bulk & block deals (cached daily) into deals_events."""
    ttl = int(cfg.get("universe", {}).get("deals_ttl_days", 1))
    last = db.get_kv(conn, "bulk_block_deals_sync")
    if last and not _is_stale(last.get("updated_at"), ttl):
        return 0

    to_d = date.today()
    from_d = to_d - timedelta(days=days_back)
    all_rows: list[dict[str, Any]] = []
    # NSE caps range queries; fetch in 30-day chunks cleanly.
    cursor = from_d
    while cursor <= to_d:
        chunk_end = min(cursor + timedelta(days=29), to_d)
        for kind in ("bulk_deals", "block_deals"):
            try:
                _polite_sleep(cfg)
                raw = nse.bulk_deals(kind, from_date=cursor, to_date=chunk_end) or []
            except Exception:
                raw = []
            for item in raw:
                if not isinstance(item, dict):
                    continue
                sym = str(item.get("BD_SYMBOL") or item.get("symbol") or "").strip().upper()
                dt_iso = _parse_date_iso(item.get("BD_DT_DATE") or item.get("date"))
                if not sym or not dt_iso:
                    continue
                client = str(item.get("BD_CLIENT_NAME") or item.get("clientName") or "").strip()
                bs = str(item.get("BD_BUY_SELL") or item.get("buySell") or "").strip().upper()
                qty = _safe_float(item.get("BD_QTY_TRD") or item.get("quantity")) or 0.0
                px = _safe_float(item.get("BD_TP_WATP") or item.get("tradePrice")) or 0.0
                val_cr = (qty * px) / 1e7
                signed_cr = val_cr if bs == "BUY" else (-val_cr if bs == "SELL" else 0.0)
                all_rows.append(
                    {
                        "symbol": sym,
                        "event_date": dt_iso,
                        "event_type": kind.upper(),
                        "net_inst_value_cr": round(signed_cr, 4),
                        "detail": {
                            "client": client,
                            "side": bs,
                            "qty": qty,
                            "price": px,
                            "value_cr": round(val_cr, 4),
                        },
                    }
                )
        cursor = chunk_end + timedelta(days=1)

    db.replace_deals_for_date_range(
        conn,
        from_d.strftime("%Y-%m-%d"),
        to_d.strftime("%Y-%m-%d"),
        ("BULK_DEALS", "BLOCK_DEALS"),
        all_rows,
    )
    db.set_kv(conn, "bulk_block_deals_sync", {"rows": len(all_rows), "from": from_d.isoformat(), "to": to_d.isoformat()})
    conn.commit()
    return len(all_rows)


def _nse_retry(fn, cfg: dict[str, Any]):
    _polite_sleep(cfg)
    try:
        return fn()
    except Exception:
        time.sleep(1.5)
        return fn()


def collect_symbol(
    symbol: str,
    conn: sqlite3.Connection,
    cfg: dict[str, Any],
    nse: Optional[NSE],
    bhav_stats: dict[str, dict[str, Any]],
    surv_local: dict[str, dict[str, Any]],
    surv_live: dict[str, str],
    adv_map: dict[str, float],
    force: bool = False,
) -> dict[str, Any]:
    """Collect & cache all fundamentals, shareholding, metadata, and announcements for one symbol."""
    u_cfg = cfg["universe"]
    cache_dir = Path(cfg["paths"]["mb_cache_dir"])
    cache_dir.mkdir(parents=True, exist_ok=True)
    aux_rec = db.get_aux(conn, symbol)
    aux = aux_rec["aux"]
    now_iso = db.utc_now_iso()
    meta_existing = conn.execute("SELECT * FROM universe_meta WHERE symbol = ?", (symbol,)).fetchone()
    meta_dict = dict(meta_existing) if meta_existing else {}

    errors: list[str] = []
    ts_updates: dict[str, str] = {}

    # 1. yfinance statements & info (7-day TTL)
    if force or _is_stale(aux_rec.get("last_yf_refresh"), int(u_cfg.get("yf_ttl_days", 7))):
        try:
            yfb = _fetch_yfinance_bundle(symbol, cfg)
            db.upsert_quarterly_financials(conn, yfb["quarterly"])
            db.upsert_annual_financials(conn, yfb["annual"])
            aux["yf_info"] = yfb["info"]
            aux["q_extra"] = yfb["quarterly_extra"]
            aux["a_extra"] = yfb["annual_extra"]
            aux["q_cfo"] = yfb["q_cfo"]
            ts_updates["last_yf_refresh"] = now_iso
        except Exception as exc:
            errors.append(f"yf:{exc}")

    # 2. NSE Quote / Metadata (14-day TTL)
    if nse is not None and (force or _is_stale(aux_rec.get("last_nse_meta_refresh"), int(u_cfg.get("nse_meta_ttl_days", 14)))):
        try:
            em = _nse_retry(lambda: nse.equity_meta_info(symbol), cfg) or {}
            q = _nse_retry(lambda: nse.quote(symbol), cfg) or {}
            si = q.get("secInfo", {}) if isinstance(q, dict) else {}
            md = q.get("metaData", {}) if isinstance(q, dict) else {}
            aux["nse_meta"] = {
                "company_name": em.get("companyName") or md.get("companyName"),
                "isin": em.get("isin") or md.get("isinCode"),
                "is_fno": str(em.get("isFNOSec", "")).lower() == "true",
                "is_etf": str(em.get("isETFSec", "")).lower() == "true",
                "macro": si.get("macro"),
                "sector": si.get("sector"),
                "industry_info": si.get("industryInfo"),
                "basic_industry": si.get("basicIndustry"),
                "listing_date": _parse_date_iso(si.get("listingDate")),
                "pd_symbol_pe": _safe_float(si.get("pdSymbolPe")),
                "pd_sector_pe": _safe_float(si.get("pdSectorPe")),
                "index_list": si.get("indexList") or [],
            }
            ts_updates["last_nse_meta_refresh"] = now_iso
        except Exception as exc:
            errors.append(f"nse_meta:{exc}")

    # 3. NSE Financial Results (results_comparison + newest XBRL) (14-day TTL)
    if nse is not None and (force or _is_stale(aux_rec.get("last_nse_fin_refresh"), int(u_cfg.get("nse_fin_ttl_days", 14)))):
        try:
            rc = _nse_retry(lambda: nse.results_comparison(symbol), cfg)
            rc_rows = _parse_nse_results_comparison(symbol, rc, cfg)
            # Also check financial_results for newer consolidated XBRL rows
            existing_yf_max = conn.execute(
                "SELECT MAX(period_end) FROM quarterly_financials WHERE symbol = ?", (symbol,)
            ).fetchone()[0]
            fr_list = _nse_retry(lambda: nse.financial_results(symbol=symbol, period="quarterly"), cfg) or []
            fr_list = sorted(
                [x for x in fr_list if isinstance(x, dict)],
                key=lambda x: _parse_date_iso(x.get("toDate")) or "",
                reverse=True,
            )
            seen_periods = set()
            xbrl_rows: list[dict[str, Any]] = []
            for fr in fr_list[:10]:
                if fr.get("consolidated") not in ("Consolidated", None, ""):
                    # Keep standalone only if no consolidated row exists for same period
                    pass
                pend = _parse_date_iso(fr.get("toDate"))
                xurl = fr.get("xbrl")
                if not pend or not xurl or pend in seen_periods:
                    continue
                if fr.get("consolidated") == "Consolidated" or len(seen_periods) < 4:
                    if not existing_yf_max or pend >= existing_yf_max:
                        xr = _parse_indas_xbrl(symbol, xurl, pend, _parse_date_iso(fr.get("filingDate")), cache_dir, cfg)
                        if xr:
                            xbrl_rows.append(xr)
                            seen_periods.add(pend)
            # Merge: upsert results_comparison first (older/historical), then newer XBRL overrides
            if rc_rows:
                # Only overwrite yfinance rows if NSE is newer or yfinance lacks that period
                for r in rc_rows:
                    ex = conn.execute(
                        "SELECT source FROM quarterly_financials WHERE symbol = ? AND period_end = ?",
                        (symbol, r["period_end"]),
                    ).fetchone()
                    if not ex:
                        db.upsert_quarterly_financials(conn, [r])
            if xbrl_rows:
                db.upsert_quarterly_financials(conn, xbrl_rows)
            ts_updates["last_nse_fin_refresh"] = now_iso
        except Exception as exc:
            errors.append(f"nse_fin:{exc}")

    # 4. NSE Shareholding Pattern (+ latest 5 quarterly XBRL parses) (14-day TTL)
    if nse is not None and (force or _is_stale(aux_rec.get("last_nse_shp_refresh"), int(u_cfg.get("nse_shp_ttl_days", 14)))):
        try:
            sh_list = _nse_retry(lambda: nse.shareholding(symbol), cfg) or []
            sh_list = sorted(
                [x for x in sh_list if isinstance(x, dict)],
                key=lambda x: _parse_date_iso(x.get("date")) or "",
                reverse=True,
            )
            sh_rows: list[dict[str, Any]] = []
            for entry in sh_list[:6]:
                qend = _parse_date_iso(entry.get("date"))
                if not qend:
                    continue
                xurl = entry.get("xbrl")
                parsed = _parse_shp_xbrl(symbol, xurl, qend, cache_dir, cfg) if xurl else None
                if parsed:
                    sh_rows.append(parsed)
                else:
                    sh_rows.append(
                        {
                            "symbol": symbol,
                            "quarter_end": qend,
                            "promoter_pct": _safe_float(entry.get("pr_and_prgrp")),
                            "public_pct": _safe_float(entry.get("public_val")),
                        }
                    )
            if sh_rows:
                db.upsert_shareholding_qtr(conn, sh_rows)
            # Stale / Permitted-to-Trade SHP fallback (e.g. MCX frozen at 2018 on NSE API)
            latest_q_iso = max((r["quarter_end"] for r in sh_rows), default=None)
            is_shp_stale = True
            if latest_q_iso:
                try:
                    age_days = (date.today() - datetime.strptime(latest_q_iso[:10], "%Y-%m-%d").date()).days
                    is_shp_stale = age_days > 180
                except Exception:
                    is_shp_stale = True
            if not sh_rows or is_shp_stale:
                scr_rows = _fetch_screener_shareholding_fallback(symbol, cfg)
                if scr_rows:
                    db.upsert_shareholding_qtr(conn, scr_rows)
                    aux["shp_source"] = "screener_fallback"
                elif not aux.get("shp_source"):
                    aux["shp_source"] = "nse_stale"
            else:
                aux["shp_source"] = "nse_xbrl"
            ts_updates["last_nse_shp_refresh"] = now_iso
        except Exception as exc:
            errors.append(f"nse_shp:{exc}")

    # 5. NSE Reg 30 Announcements (trailing 180 days) (14-day TTL)
    if nse is not None and (force or _is_stale(aux_rec.get("last_ann_refresh"), int(u_cfg.get("nse_meta_ttl_days", 14)))):
        try:
            to_d = date.today()
            from_d = to_d - timedelta(days=180)
            anns = _nse_retry(lambda: nse.announcements(symbol=symbol, from_date=from_d, to_date=to_d), cfg) or []
            aux["reg30"] = _parse_announcements(anns)
            ts_updates["last_ann_refresh"] = now_iso
        except Exception as exc:
            errors.append(f"nse_ann:{exc}")

    # Assemble universe_meta row
    nm = aux.get("nse_meta") or {}
    yi = aux.get("yf_info") or {}
    bstat = bhav_stats.get(symbol) or {}
    sloc = surv_local.get(symbol) or {}

    sector = nm.get("sector") or yi.get("sector")
    basic_ind = nm.get("basic_industry") or yi.get("industry")
    is_bfsi = _detect_bfsi(cfg, nm.get("macro"), nm.get("sector"), nm.get("industry_info"), nm.get("basic_industry"), yi.get("sector"), yi.get("industry"))
    stage = _pick_stricter_stage(sloc.get("stage", "NONE"), surv_live.get(symbol, "NONE"))
    listing_dt = nm.get("listing_date") or yi.get("first_trade_date")
    mcap_cr = yi.get("market_cap_cr")
    adv_20d = adv_map.get(symbol) or meta_dict.get("adv_20d_cr")

    db.upsert_universe_meta(
        conn,
        {
            "symbol": symbol,
            "company_name": nm.get("company_name") or yi.get("company_name") or symbol,
            "isin": nm.get("isin"),
            "sector": sector,
            "basic_industry": basic_ind,
            "is_bfsi": is_bfsi,
            "market_cap_cr": round(mcap_cr, 2) if mcap_cr is not None else None,
            "listing_date": listing_dt,
            "adv_20d_cr": round(adv_20d, 2) if adv_20d is not None else None,
            "avg_deliv_20d": round(bstat["avg_deliv_20d"], 2) if bstat.get("avg_deliv_20d") is not None else meta_dict.get("avg_deliv_20d"),
            "surveillance_stage": stage,
        },
    )
    aux["price_band"] = sloc.get("band", aux.get("price_band", ""))
    aux["latest_deliv_per"] = bstat.get("latest_deliv_per")
    db.upsert_aux(conn, symbol, aux_updates=aux, **ts_updates)
    conn.commit()
    return {"symbol": symbol, "errors": errors, "is_bfsi": is_bfsi, "market_cap_cr": mcap_cr}


def create_nse_session(cfg: dict[str, Any]) -> NSE:
    cache_dir = Path(cfg["paths"]["mb_cache_dir"]) / "nse_dl"
    cache_dir.mkdir(parents=True, exist_ok=True)
    return NSE(
        download_folder=cache_dir,
        retry_config=RetryConfig(total=2, max_backoff_wait=3),
        timeout=10,
    )
