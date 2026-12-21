"""3-Tier Market Breadth (% > 20/50-DMA, Mid/Smallcap trend) + Macro Event Calendar Guard."""
from __future__ import annotations

import calendar
import json
import sqlite3
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Optional

import pandas as pd
import yfinance as yf

ROOT_DIR = Path(__file__).resolve().parent.parent


def _load_holidays_set(holidays_path: Path = ROOT_DIR / "config/nse_holidays.json") -> set[str]:
    if not holidays_path.exists():
        return set()
    try:
        raw = json.loads(holidays_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            if "holidays" in raw and isinstance(raw["holidays"], list):
                return {str(x.get("date") if isinstance(x, dict) else x)[:10] for x in raw["holidays"]}
            return {str(k)[:10] for k in raw.keys()}
        if isinstance(raw, list):
            return {str(x.get("date") if isinstance(x, dict) else x)[:10] for x in raw}
    except Exception:
        pass
    return set()


def _last_weekday_of_month(year: int, month: int, target_weekday: int, holidays: set[str]) -> date:
    """Return last target_weekday (Mon=0..Sun=6) of month, shifted to prior trading day on holidays."""
    last_day = calendar.monthrange(year, month)[1]
    d = date(year, month, last_day)
    while d.weekday() != target_weekday:
        d -= timedelta(days=1)
    while d.weekday() >= 5 or d.strftime("%Y-%m-%d") in holidays:
        d -= timedelta(days=1)
    return d


def get_macro_events_for_date(
    ref_date: Optional[date] = None,
    events_path: Path = ROOT_DIR / "config/macro_events.json",
    holidays_path: Path = ROOT_DIR / "config/nse_holidays.json",
) -> list[dict[str, str]]:
    """Return active macro/expiry warnings for today (plus HIGH-severity tomorrow warnings)."""
    today = ref_date or date.today()
    today_str = today.strftime("%Y-%m-%d")
    tmrw_str = (today + timedelta(days=1)).strftime("%Y-%m-%d")
    holidays = _load_holidays_set(holidays_path)

    warnings: list[dict[str, str]] = []
    seen_titles: set[str] = set()

    # 1. Explicit macro calendar
    if events_path.exists():
        try:
            payload = json.loads(events_path.read_text(encoding="utf-8")) or {}
            for ev in payload.get("events") or []:
                ev_dt = str(ev.get("date") or "")[:10]
                sev = str(ev.get("severity") or "MEDIUM").upper()
                title = str(ev.get("title") or "Macro Event")
                action = str(ev.get("action") or "Stay selective")
                if ev_dt == today_str:
                    warnings.append({"severity": sev, "title": title, "action": action, "when": "TODAY"})
                    seen_titles.add(title.lower())
                elif ev_dt == tmrw_str and sev == "HIGH":
                    warnings.append({"severity": "MEDIUM", "title": f"Tomorrow: {title}", "action": f"Overnight event risk ({action})", "when": "TOMORROW"})
        except Exception:
            pass

    # 2. Dynamic SEBI 2026 expiry calendar: NSE Monthly = Last Tuesday, NSE Nifty Weekly = Tuesday
    nse_monthly = _last_weekday_of_month(today.year, today.month, 1, holidays)  # Tuesday = 1
    if today == nse_monthly and not any("monthly" in t for t in seen_titles):
        warnings.append(
            {
                "severity": "MEDIUM",
                "title": "NSE Monthly F&O Expiry (Last Tuesday)",
                "action": "Expect 3:00-3:40 PM VWAP/CAS settlement distortion on F&O stocks",
                "when": "TODAY",
            }
        )
    elif today.weekday() == 1 and today_str not in holidays:
        warnings.append(
            {
                "severity": "LOW",
                "title": "Nifty 50 Weekly Expiry (Tuesday)",
                "action": "Ignore choppy intraday index pin moves",
                "when": "TODAY",
            }
        )

    return warnings


def format_macro_warning_line(warnings: list[dict[str, str]]) -> str:
    if not warnings:
        return ""
    top = sorted(warnings, key=lambda w: {"HIGH": 0, "MEDIUM": 1, "LOW": 2}.get(w["severity"], 3))[0]
    icon = "🚨" if top["severity"] == "HIGH" else ("⚠️" if top["severity"] == "MEDIUM" else "📅")
    return f"{icon} <b>Event Risk:</b> {top['title']} — {top['action']}"


def _fetch_index_vs_emas(tickers: tuple[str, ...]) -> dict[str, Any]:
    for t in tickers:
        try:
            df = yf.download(t, period="6mo", interval="1d", progress=False, auto_adjust=False)
            if df is None or df.empty or len(df) < 55:
                continue
            close = df["Close"]
            if isinstance(close, pd.DataFrame):
                close = close.iloc[:, 0]
            close = close.dropna().astype(float)
            if len(close) < 55:
                continue
            last = float(close.iloc[-1])
            ema20 = float(close.ewm(span=20, adjust=False).mean().iloc[-1])
            ema50 = float(close.ewm(span=50, adjust=False).mean().iloc[-1])
            pct_1d = ((last / float(close.iloc[-2])) - 1.0) * 100.0
            state = "UPTREND" if (last > ema20 and last > ema50) else ("PULLBACK" if last > ema50 else "WEAK")
            return {
                "ticker": t,
                "close": round(last, 2),
                "pct_1d": round(pct_1d, 2),
                "above_ema20": last > ema20,
                "above_ema50": last > ema50,
                "state": state,
            }
        except Exception:
            continue
    return {"ticker": None, "state": "UNKNOWN"}


def compute_3tier_breadth(
    ohlcv_db_path: Path | str = ROOT_DIR / "data/ohlcv_cache.db",
    include_remote_indices: bool = True,
) -> dict[str, Any]:
    """
    Compute 3-Tier Breadth directly from local SQLite universe:
      - % of liquid stocks > 20-DMA and > 50-DMA
      - Net New 52W Highs minus 52W Lows
      - Midcap & Smallcap index trend (detects stealth smallcap bear markets)
    """
    db_path = Path(ohlcv_db_path)
    out: dict[str, Any] = {
        "universe_count": 0,
        "pct_above_20dma": None,
        "pct_above_50dma": None,
        "highs_52w": 0,
        "lows_52w": 0,
        "net_52w": 0,
        "midcap": {"state": "UNKNOWN"},
        "smallcap": {"state": "UNKNOWN"},
        "breadth_verdict": "NEUTRAL",
        "stealth_divergence": False,
    }

    if db_path.exists():
        try:
            conn = sqlite3.connect(str(db_path), timeout=10)
            try:
                # AUTO_DETECT_OHLCV_SCHEMA
                tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
                tbl = next((t for t in ("ohlcv_daily", "ohlcv", "daily_ohlcv", "sim_ohlcv") if t in tables), None)
                if tbl is None:
                    tbl = next((t for t in tables if "ohlcv" in t.lower()), None)
                df = pd.DataFrame()
                if tbl:
                    cols = [r[1] for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()]
                    col_map = {c.lower(): c for c in cols}
                    sym_c = col_map.get("symbol") or col_map.get("ticker")
                    dt_c = col_map.get("trade_date") or col_map.get("date") or col_map.get("dt")
                    cl_c = col_map.get("close")
                    hi_c = col_map.get("high")
                    lo_c = col_map.get("low")
                    if sym_c and dt_c and cl_c and hi_c and lo_c:
                        df = pd.read_sql_query(
                            f"""
                            SELECT "{sym_c}" AS symbol, "{dt_c}" AS trade_date,
                                   "{cl_c}" AS close, "{hi_c}" AS high, "{lo_c}" AS low
                            FROM "{tbl}"
                            WHERE "{dt_c}" >= date('now', '-390 days')
                            ORDER BY "{sym_c}", "{dt_c}"
                            """,
                            conn,
                        )
            finally:
                conn.close()

            if not df.empty:
                above_20 = 0
                above_50 = 0
                highs_52 = 0
                lows_52 = 0
                valid = 0
                for _, grp in df.groupby("symbol", sort=False):
                    if len(grp) < 55:
                        continue
                    valid += 1
                    c = grp["close"].astype(float)
                    last_c = float(c.iloc[-1])
                    if last_c > float(c.tail(20).mean()):
                        above_20 += 1
                    if last_c > float(c.tail(50).mean()):
                        above_50 += 1
                    win252 = grp.tail(252)
                    hi252 = float(win252["high"].astype(float).max())
                    lo252 = float(win252["low"].astype(float).min())
                    if hi252 > 0 and last_c >= hi252 * 0.98:
                        highs_52 += 1
                    if lo252 > 0 and last_c <= lo252 * 1.03:
                        lows_52 += 1

                if valid > 0:
                    out["universe_count"] = valid
                    out["pct_above_20dma"] = round((above_20 / valid) * 100.0, 1)
                    out["pct_above_50dma"] = round((above_50 / valid) * 100.0, 1)
                    out["highs_52w"] = highs_52
                    out["lows_52w"] = lows_52
                    out["net_52w"] = highs_52 - lows_52
        except Exception:
            pass

    if include_remote_indices:
        out["midcap"] = _fetch_index_vs_emas(("^NSEMDCP50", "MID150BEES.NS"))
        out["smallcap"] = _fetch_index_vs_emas(("HDFCSML250.NS", "SMALLCAP.NS", "^CNXSC"))

    p50 = out["pct_above_50dma"]
    p20 = out["pct_above_20dma"]
    sc_weak = out["smallcap"].get("state") == "WEAK"

    if p50 is not None:
        if p50 >= 55.0 and (p20 or 0.0) >= 50.0 and not sc_weak:
            out["breadth_verdict"] = "HEALTHY"
        elif p50 < 35.0 or (p50 < 45.0 and sc_weak):
            out["breadth_verdict"] = "WEAK"
            out["stealth_divergence"] = True
        else:
            out["breadth_verdict"] = "SELECTIVE"

    return out


def format_3tier_breadth_line(b: dict[str, Any]) -> str:
    if not b or not b.get("universe_count"):
        return ""
    mid_s = b.get("midcap", {}).get("state", "?")
    sml_s = b.get("smallcap", {}).get("state", "?")
    return (
        f"Breadth ({b['universe_count']} NSE): {b['pct_above_20dma']:.0f}%>20D | "
        f"{b['pct_above_50dma']:.0f}%>50D | Net52W {b['net_52w']:+d} | "
        f"Mid:{mid_s} Sml:{sml_s} [{b['breadth_verdict']}]"
    )
