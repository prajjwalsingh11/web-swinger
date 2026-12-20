"""Pillar 5: Sector Mansfield RS, Basic Industry Cluster Breadth & Macro/Policy Pulse."""

from __future__ import annotations

import json
import sqlite3
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from typing import Any, Optional

import numpy as np
import pandas as pd
import requests
import yfinance as yf

from . import data_collector as dc
from . import db


def _to_weekly_close(df: pd.DataFrame) -> pd.Series:
    if df is None or df.empty:
        return pd.Series(dtype=float)
    w = df["close"].resample("W-FRI").last().dropna()
    return w


def compute_mansfield_rs(stock_w: pd.Series, bench_w: pd.Series, lookback: int = 52) -> tuple[Optional[float], Optional[float]]:
    """Return (mrs_now, mrs_4w_ago) where MRS = ((stock/bench) / SMA(lookback) - 1) * 100."""
    if stock_w.empty or bench_w.empty:
        return None, None
    sw = stock_w.resample("W-FRI").last().dropna()
    bw = bench_w.resample("W-FRI").last().dropna()
    joined = pd.concat([sw.rename("s"), bw.rename("b")], axis=1).dropna()
    min_lb = min(lookback, max(12, len(joined) - 5))
    if len(joined) < max(16, min_lb + 4):
        return None, None
    ratio = joined["s"] / joined["b"]
    base = ratio.rolling(min_lb, min_periods=max(10, min_lb // 2)).mean()
    mrs = ((ratio / base) - 1.0) * 100.0
    mrs = mrs.dropna()
    if mrs.empty:
        return None, None
    now = float(mrs.iloc[-1])
    prev4 = float(mrs.iloc[-5]) if len(mrs) >= 5 else float(mrs.iloc[0])
    return round(now, 2), round(prev4, 2)


def _fetch_bench_weekly(conn: sqlite3.Connection, cfg: dict[str, Any]) -> tuple[pd.Series, str]:
    """Load Nifty 500 (^CRSLDX) weekly close via yfinance cache, fallback to ^NSEI in ohlcv_cache.db."""
    cached = db.get_kv(conn, "bench_nifty500_w")
    if cached and cached.get("value"):
        try:
            dt = datetime.strptime(cached["updated_at"][:19], "%Y-%m-%dT%H:%M:%S")
            if (datetime.utcnow() - dt).days < 2:
                s = pd.Series(cached["value"], dtype=float)
                s.index = pd.to_datetime(s.index)
                s = s.resample("W-FRI").last().dropna()
                if len(s) >= 40:
                    return s.sort_index(), "^CRSLDX"
        except Exception:
            pass

    try:
        df = yf.download("^CRSLDX", period="3y", interval="1wk", progress=False, auto_adjust=False)
        if df is not None and not df.empty:
            col = df["Close"]
            if isinstance(col, pd.DataFrame):
                col = col.iloc[:, 0]
            col = col.dropna()
            col.index = pd.to_datetime(col.index)
            col = col.resample("W-FRI").last().dropna()
            if len(col) >= 40:
                payload = {d.strftime("%Y-%m-%d"): round(float(v), 2) for d, v in col.items()}
                db.set_kv(conn, "bench_nifty500_w", payload)
                conn.commit()
                return col.sort_index(), "^CRSLDX"
    except Exception:
        pass

    nsei_df = dc.load_ohlcv_df(cfg["paths"]["ohlcv_db"], "^NSEI")
    return _to_weekly_close(nsei_df), "^NSEI"


def _fetch_sector_index_mrs(
    conn: sqlite3.Connection,
    cfg: dict[str, Any],
    bench_w: pd.Series,
) -> dict[str, dict[str, Any]]:
    """Compute weekly Mansfield RS for mapped NSE sector indices (cached daily)."""
    cached = db.get_kv(conn, "sector_mrs_cache")
    if cached and cached.get("value"):
        try:
            dt = datetime.strptime(cached["updated_at"][:19], "%Y-%m-%dT%H:%M:%S")
            if (datetime.utcnow() - dt).days < 1:
                return cached["value"]
        except Exception:
            pass

    yf_map: dict[str, str] = cfg.get("sector_yf_fallback", {})
    out: dict[str, dict[str, Any]] = {}
    for idx_name, ticker in yf_map.items():
        try:
            df = yf.download(ticker, period="2y", interval="1wk", progress=False, auto_adjust=False)
            if df is None or df.empty:
                continue
            col = df["Close"]
            if isinstance(col, pd.DataFrame):
                col = col.iloc[:, 0]
            col = col.dropna()
            col.index = pd.to_datetime(col.index)
            # Align to W-FRI
            w = col.resample("W-FRI").last().dropna()
            mrs_now, mrs_4w = compute_mansfield_rs(w, bench_w, 52)
            out[idx_name] = {
                "ticker": ticker,
                "mrs": mrs_now,
                "mrs_4w": mrs_4w,
                "rising": (mrs_now is not None and mrs_4w is not None and mrs_now > mrs_4w),
                "positive_rising": (mrs_now is not None and mrs_now > 0 and mrs_4w is not None and mrs_now > mrs_4w),
            }
        except Exception:
            continue

    db.set_kv(conn, "sector_mrs_cache", out)
    conn.commit()
    return out


def _compute_cluster_breadth(conn: sqlite3.Connection, cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Compute Basic Industry (and Sector fallback) 30W SMA & 52W-high cluster breadth."""
    rows = conn.execute(
        "SELECT symbol, sector, basic_industry FROM universe_meta WHERE basic_industry IS NOT NULL OR sector IS NOT NULL"
    ).fetchall()
    groups: dict[str, list[str]] = {}
    for r in rows:
        sym = r["symbol"]
        if r["basic_industry"]:
            groups.setdefault(f"BI::{r['basic_industry']}", []).append(sym)
        if r["sector"]:
            groups.setdefault(f"SEC::{r['sector']}", []).append(sym)

    ohlcv_db = cfg["paths"]["ohlcv_db"]
    ohlcv_cache: dict[str, pd.Series] = {}

    def _get_w(s: str) -> pd.Series:
        if s not in ohlcv_cache:
            df = dc.load_ohlcv_df(ohlcv_db, s)
            ohlcv_cache[s] = _to_weekly_close(df)
        return ohlcv_cache[s]

    out: dict[str, dict[str, Any]] = {}
    for gkey, syms in groups.items():
        if len(syms) < 5:
            continue
        above_30_now = 0
        above_30_prev = 0
        near_52h = 0
        valid = 0
        for s in syms:
            w = _get_w(s)
            if len(w) < 35:
                continue
            valid += 1
            sma30 = w.rolling(30).mean()
            if float(w.iloc[-1]) > float(sma30.iloc[-1]):
                above_30_now += 1
            if len(w) >= 39 and not np.isnan(sma30.iloc[-5]) and float(w.iloc[-5]) > float(sma30.iloc[-5]):
                above_30_prev += 1
            h52 = float(w.tail(52).max())
            if h52 > 0 and float(w.iloc[-1]) >= 0.85 * h52:
                near_52h += 1
        if valid >= 5:
            b30 = round((above_30_now / valid) * 100.0, 1)
            b30_prev = round((above_30_prev / valid) * 100.0, 1)
            b52 = round((near_52h / valid) * 100.0, 1)
            out[gkey] = {
                "count": valid,
                "breadth_30w": b30,
                "breadth_30w_prev4w": b30_prev,
                "rising": b30 >= b30_prev,
                "breadth_52wh": b52,
            }
    return out


def _fetch_pib_policy_pulse(conn: sqlite3.Connection, cfg: dict[str, Any]) -> dict[str, Any]:
    """Soft-fail PIB Ministry RSS scan for policy/PLI keywords (cached daily)."""
    cached = db.get_kv(conn, "pib_rss_cache")
    if cached and cached.get("value"):
        try:
            dt = datetime.strptime(cached["updated_at"][:19], "%Y-%m-%dT%H:%M:%S")
            if (datetime.utcnow() - dt).days < 1:
                return cached["value"]
        except Exception:
            pass

    url = cfg.get("macro", {}).get("pib_rss_url", "https://pib.gov.in/RssMain.aspx?ModId=6&Lang=1&Regid=3")
    kws = [k.lower() for k in cfg.get("macro", {}).get("pib_keywords", [])]
    hits: list[str] = []
    kw_counts: dict[str, int] = {}
    try:
        r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
        if r.status_code == 200 and r.content:
            root = ET.fromstring(r.content)
            for item in root.iter("item"):
                title = (item.findtext("title") or "").strip()
                desc = (item.findtext("description") or "").strip()
                blob = f"{title} {desc}".lower()
                for kw in kws:
                    if kw in blob:
                        kw_counts[kw.strip()] = kw_counts.get(kw.strip(), 0) + 1
                        if len(hits) < 15:
                            hits.append(title[:100])
                        break
    except Exception:
        pass

    res = {"hit_count": len(hits), "kw_counts": kw_counts, "sample_titles": hits[:5]}
    db.set_kv(conn, "pib_rss_cache", res)
    conn.commit()
    return res


def _fetch_commodity_pulse(conn: sqlite3.Connection, cfg: dict[str, Any]) -> dict[str, Any]:
    """Soft-fail yfinance fetch for CL=F, HG=F, INR=X 3M trend (cached daily)."""
    cached = db.get_kv(conn, "commodity_pulse_cache")
    if cached and cached.get("value"):
        try:
            dt = datetime.strptime(cached["updated_at"][:19], "%Y-%m-%dT%H:%M:%S")
            if (datetime.utcnow() - dt).days < 1:
                return cached["value"]
        except Exception:
            pass

    comms = cfg.get("macro", {}).get("commodities", {"crude": "CL=F", "copper": "HG=F", "usdinr": "INR=X"})
    out: dict[str, Any] = {}
    for name, ticker in comms.items():
        try:
            df = yf.download(ticker, period="6mo", interval="1wk", progress=False, auto_adjust=False)
            if df is None or df.empty:
                continue
            col = df["Close"]
            if isinstance(col, pd.DataFrame):
                col = col.iloc[:, 0]
            col = col.dropna()
            if len(col) >= 13:
                cur = float(col.iloc[-1])
                p3m = float(col.iloc[-13])
                chg_pct = ((cur / p3m) - 1.0) * 100.0 if p3m > 0 else 0.0
                out[name] = {"ticker": ticker, "last": round(cur, 2), "chg_3m_pct": round(chg_pct, 1)}
        except Exception:
            continue
    db.set_kv(conn, "commodity_pulse_cache", out)
    conn.commit()
    return out


def build_macro_context(conn: sqlite3.Connection, cfg: dict[str, Any]) -> dict[str, Any]:
    """Build shared market/sector/macro context once per scanner run."""
    bench_w, bench_name = _fetch_bench_weekly(conn, cfg)
    regime_bullish = False
    if len(bench_w) >= 40:
        regime_bullish = float(bench_w.iloc[-1]) > float(bench_w.rolling(40).mean().iloc[-1])
    elif len(bench_w) >= 20:
        regime_bullish = float(bench_w.iloc[-1]) > float(bench_w.rolling(20).mean().iloc[-1])

    sector_mrs = _fetch_sector_index_mrs(conn, cfg, bench_w)
    cluster_breadth = _compute_cluster_breadth(conn, cfg)
    pib = _fetch_pib_policy_pulse(conn, cfg)
    comms = _fetch_commodity_pulse(conn, cfg)

    # Industry order-inflow velocity from cached symbol_aux reg30 records
    ind_orders: dict[str, float] = {}
    for r in conn.execute("SELECT m.sector, m.basic_industry, a.aux_json FROM universe_meta m JOIN symbol_aux a ON m.symbol = a.symbol").fetchall():
        try:
            aux = json.loads(r["aux_json"] or "{}")
            ord_cr = float((aux.get("reg30") or {}).get("order_wins_6m_cr") or 0.0)
        except Exception:
            ord_cr = 0.0
        if ord_cr > 0:
            if r["basic_industry"]:
                ind_orders[r["basic_industry"]] = ind_orders.get(r["basic_industry"], 0.0) + ord_cr
            if r["sector"]:
                ind_orders[r["sector"]] = ind_orders.get(r["sector"], 0.0) + ord_cr

    return {
        "bench_name": bench_name,
        "bench_weekly": bench_w,
        "regime_bullish": regime_bullish,
        "sector_mrs": sector_mrs,
        "cluster_breadth": cluster_breadth,
        "pib": pib,
        "commodities": comms,
        "industry_orders": ind_orders,
    }


def evaluate_sector_macro(
    meta: dict[str, Any],
    macro_ctx: dict[str, Any],
    cfg: dict[str, Any],
) -> dict[str, Any]:
    """Score Pillar 5 (Max 10 pts) for one stock using shared macro_ctx."""
    sector = meta.get("sector") or ""
    basic_ind = meta.get("basic_industry") or ""
    s_map = cfg.get("sector_index_map", {})

    idx_name = s_map.get(sector) or s_map.get(basic_ind)
    sec_mrs_info = (macro_ctx.get("sector_mrs") or {}).get(idx_name or "")

    score = 0.0
    notes: list[str] = []

    # 1. Sector Index Mansfield RS (+2 if >0 and rising vs 4W ago)
    if sec_mrs_info and sec_mrs_info.get("positive_rising"):
        score += 2.0
        notes.append(f"SEC_MRS_UP({idx_name}={sec_mrs_info.get('mrs')})")
    elif sec_mrs_info and (sec_mrs_info.get("mrs") or -99) > 0:
        score += 1.0
        notes.append(f"SEC_MRS_POS({idx_name}={sec_mrs_info.get('mrs')})")

    # 2. Basic Industry Cluster Breadth (fallback to Sector group if <5 stocks in BI)
    cb = macro_ctx.get("cluster_breadth") or {}
    grp = cb.get(f"BI::{basic_ind}") or cb.get(f"SEC::{sector}")
    grp_label = basic_ind if f"BI::{basic_ind}" in cb else (sector if f"SEC::{sector}" in cb else "NONE")
    if grp:
        b30 = grp["breadth_30w"]
        b52 = grp["breadth_52wh"]
        if b30 >= 60.0 and grp["rising"]:
            score += 2.0
            notes.append(f"BREADTH30W={b30}%_RISING({grp_label})")
        if b52 >= 35.0:
            score += 2.0
            notes.append(f"BREADTH52H={b52}%({grp_label})")
        if b30 < 30.0:
            score -= 2.0
            notes.append(f"BREADTH_DRAG={b30}%<30%({grp_label})")
    else:
        notes.append("CLUSTER_N<5")

    # 3. Macro / Policy Pulse (up to +4 pts)
    macro_pts = 0.0
    ind_ord = (macro_ctx.get("industry_orders") or {}).get(basic_ind, 0.0) or (macro_ctx.get("industry_orders") or {}).get(sector, 0.0)
    if ind_ord >= 500.0:
        macro_pts += 2.0
        notes.append(f"IND_ORDERS={ind_ord:.0f}Cr")
    elif ind_ord >= 100.0:
        macro_pts += 1.0
        notes.append(f"IND_ORDERS={ind_ord:.0f}Cr")

    # PIB policy keyword alignment
    pib = macro_ctx.get("pib") or {}
    sec_blob = f"{sector} {basic_ind}".lower()
    pib_hit = False
    for kw, cnt in (pib.get("kw_counts") or {}).items():
        if cnt >= 1 and (kw in sec_blob or (kw in ("capex", "infra", "power", "grid", "pli", "railway", "defence", "defense") and any(t in sec_blob for t in ("capital goods", "cable", "electrical", "industrial", "aerospace", "defence", "pipe", "auto", "pharma", "electronic")))):
            pib_hit = True
            break
    if pib_hit:
        macro_pts += 1.0
        notes.append("PIB_POLICY_TAILWIND")

    # Commodity spreads (soft-fail safe)
    comms = macro_ctx.get("commodities") or {}
    crude_chg = (comms.get("crude") or {}).get("chg_3m_pct")
    copper_chg = (comms.get("copper") or {}).get("chg_3m_pct")
    inr_chg = (comms.get("usdinr") or {}).get("chg_3m_pct")
    comm_good = False
    if "pharma" in sec_blob or "it " in sec_blob or "software" in sec_blob:
        comm_good = (inr_chg is not None and inr_chg >= 0.5)
    elif "cable" in sec_blob or "electrical" in sec_blob or "auto" in sec_blob or "pipe" in sec_blob:
        comm_good = (crude_chg is not None and crude_chg <= 5.0) or (copper_chg is not None and copper_chg <= 10.0)
    elif "financial" in sec_blob or "exchange" in sec_blob or "capital market" in sec_blob:
        comm_good = (crude_chg is not None and crude_chg <= 5.0)
    elif crude_chg is not None and crude_chg < 0:
        comm_good = True
    if comm_good:
        macro_pts += 1.0
        notes.append(f"COMM_OK(CRUDE={crude_chg}%,INR={inr_chg}%)")

    score = max(0.0, min(10.0, score + min(4.0, macro_pts)))
    return {
        "p5_macro": round(score, 1),
        "sector_index": idx_name,
        "sector_mrs": sec_mrs_info.get("mrs") if sec_mrs_info else None,
        "cluster_breadth": grp,
        "notes": notes,
    }
