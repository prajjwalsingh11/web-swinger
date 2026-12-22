"""Horizon-aware Personal Watchlist & Holdings Desk (SWING vs LONG_TERM + History/Volume Levels + Reviews)."""
from __future__ import annotations

import csv
import html
import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import pandas as pd
import yfinance as yf

from web_swing.bse_client import fetch_nse_pit_insider_trades, is_bse_symbol, to_yf_ticker

ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DESK_PATH = ROOT_DIR / "data/personal_desk.json"
DEFAULT_LONG_HOLDINGS_CSV = ROOT_DIR / "data/long_holdings.csv"
DEFAULT_MB_DB = ROOT_DIR / "long_web/data/multibagger.db"
IST = timezone(timedelta(hours=5, minutes=30))


def _now_ist_str() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d %H:%M IST")


def load_personal_desk(desk_path: Path = DEFAULT_DESK_PATH) -> dict[str, Any]:
    if not desk_path.exists():
        return {"items": {}, "pending_question": None}
    try:
        data = json.loads(desk_path.read_text(encoding="utf-8")) or {}
        if not isinstance(data.get("items"), dict):
            data["items"] = {}
        return data
    except Exception:
        return {"items": {}, "pending_question": None}


def save_personal_desk(data: dict[str, Any], desk_path: Path = DEFAULT_DESK_PATH) -> None:
    desk_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = desk_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, desk_path)


def _sync_long_holdings_fifo_lock(
    desk_data: dict[str, Any],
    holdings_csv: Path = DEFAULT_LONG_HOLDINGS_CSV,
) -> None:
    """Keep data/long_holdings.csv synced with LONG_TERM holdings to enforce FIFO STCG protection."""
    existing_rows: dict[str, dict[str, str]] = {}
    fieldnames = ["symbol", "qty", "avg_price", "buy_date", "broker", "status", "notes"]
    if holdings_csv.exists():
        try:
            with holdings_csv.open("r", encoding="utf-8", newline="") as f:
                for row in csv.DictReader(f):
                    sym = str(row.get("symbol") or "").strip().upper()
                    if sym:
                        existing_rows[sym] = row
        except Exception:
            pass

    changed = False
    for sym, item in (desk_data.get("items") or {}).items():
        if item.get("relation") == "HOLDING" and item.get("horizon") == "LONG_TERM":
            if sym not in existing_rows or existing_rows[sym].get("status", "").upper() != "OPEN":
                existing_rows[sym] = {
                    "symbol": sym,
                    "qty": str(item.get("qty") or ""),
                    "avg_price": str(item.get("avg_price") or ""),
                    "buy_date": str(item.get("added_at") or "")[:10],
                    "broker": "DESK_SYNC",
                    "status": "OPEN",
                    "notes": str(item.get("thesis") or "Synced from personal_desk LONG_TERM")[:80],
                }
                changed = True

    if changed:
        holdings_csv.parent.mkdir(parents=True, exist_ok=True)
        with holdings_csv.open("w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=fieldnames)
            w.writeheader()
            for r in existing_rows.values():
                w.writerow({k: r.get(k, "") for k in fieldnames})


def _download_daily_ohlcv(symbol: str, period: str = "2y") -> pd.DataFrame:
    yf_t = to_yf_ticker(symbol)
    try:
        df = yf.download(yf_t, period=period, interval="1d", progress=False, auto_adjust=False)
        if df is None or df.empty:
            return pd.DataFrame()
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = [c[0] for c in df.columns]
        df = df.dropna(subset=["Close", "High", "Low"])
        return df
    except Exception:
        return pd.DataFrame()


def compute_history_backed_levels(
    symbol: str,
    horizon: str = "SWING",
    avg_price: Optional[float] = None,
) -> dict[str, Any]:
    """
    Derive alert & risk levels from the stock's actual price history, ATR, volume profile,
    and 3-year breakout DNA (never blind fixed percentages).
    """
    df = _download_daily_ohlcv(symbol, period="2y")
    if df.empty:
        return {"ok": False, "error": f"No historical price data available for {symbol}"}

    close = df["Close"].astype(float)
    high = df["High"].astype(float)
    low = df["Low"].astype(float)
    opn = df["Open"].astype(float) if "Open" in df.columns else close
    vol = df["Volume"].astype(float) if "Volume" in df.columns else pd.Series([0.0] * len(df), index=df.index)

    ltp = float(close.iloc[-1])

    # Post-IPO Short-History Branch (1..34 trading sessions)
    if len(df) < 35:
        bars_count = len(df)
        listing_date = str(df.index[0])[:10]
        listing_open = float(opn.iloc[0])
        day1_high = float(high.iloc[0])
        day1_low = float(low.iloc[0])
        high_since = float(high.max())
        low_since = float(low.min())
        pct_vs_listing_open = ((ltp - listing_open) / listing_open * 100.0) if listing_open > 0 else None
        pnl_pct = ((ltp - avg_price) / avg_price * 100.0) if (avg_price and avg_price > 0) else None

        atr14 = None
        atr_pct = None
        if bars_count >= 14:
            tr = pd.concat([(high - low), (high - close.shift(1)).abs(), (low - close.shift(1)).abs()], axis=1).max(axis=1)
            atr14 = round(float(tr.tail(14).mean()), 2)
            atr_pct = round((atr14 / ltp * 100.0), 2) if ltp > 0 else None

        ema10 = round(float(close.ewm(span=10, adjust=False).mean().iloc[-1]), 2) if bars_count >= 10 else None
        ema20 = round(float(close.ewm(span=20, adjust=False).mean().iloc[-1]), 2) if bars_count >= 20 else None

        vol_day1 = float(vol.iloc[0]) if bars_count else 0.0
        vol_last = float(vol.iloc[-1]) if bars_count else 0.0
        avg_vol = float(vol.mean()) if bars_count else 0.0
        rvol = (vol_last / avg_vol) if avg_vol > 0 else 1.0
        adv_cr = (avg_vol * ltp) / 1e7

        if bars_count == 1:
            vol_trend = "Day-1 listing volume"
        elif avg_vol > 0 and vol_last >= avg_vol * 1.25:
            vol_trend = f"Expanding ({rvol:.2f}x avg)"
        elif avg_vol > 0 and vol_last <= avg_vol * 0.75:
            vol_trend = f"Cooling ({rvol:.2f}x avg)"
        else:
            vol_trend = f"Steady ({rvol:.2f}x avg)"

        h = (horizon or "SWING").upper()
        ref_trig = round(high_since * 1.001, 2)
        ref_sl = round(low_since * 0.992, 2)
        levels = {
            "mode": h,
            "entry_trigger": ref_trig,
            "max_chase_price": round(ref_trig * 1.025, 2),
            "hard_sl": ref_sl,
            "trail_sl_eod": round(day1_low, 2),
            "structural_sl": ref_sl,
            "entry_or_add_zone": f"₹{day1_low:,.2f} – ₹{day1_high:,.2f} (Day-1 range)",
            "target_1": round(ref_trig + 2.0 * max(ref_trig - ref_sl, ref_trig * 0.03), 2),
            "min_rvol_confirm": 1.25,
        }
        return {
            "ok": True,
            "is_post_ipo": True,
            "symbol": symbol,
            "bars_count": bars_count,
            "listing_date": listing_date,
            "listing_open": round(listing_open, 2),
            "day1_high": round(day1_high, 2),
            "day1_low": round(day1_low, 2),
            "high_since_listing": round(high_since, 2),
            "low_since_listing": round(low_since, 2),
            "ltp": round(ltp, 2),
            "pct_vs_listing_open": round(pct_vs_listing_open, 2) if pct_vs_listing_open is not None else None,
            "ema10": ema10,
            "ema20": ema20,
            "ema50": None,
            "sma200": None,
            "atr14": atr14,
            "atr_pct": atr_pct,
            "avg_vol_20d": int(avg_vol),
            "vol_day1": int(vol_day1),
            "vol_last": int(vol_last),
            "vol_trend": vol_trend,
            "rvol": round(rvol, 2),
            "adv_cr": round(adv_cr, 2),
            "pivot_60d": round(high_since, 2),
            "hi_52w": round(high_since, 2),
            "lo_52w": round(low_since, 2),
            "stage_2": False,
            "dna_tag": "POST-IPO (<35D)",
            "win_rate_pct": None,
            "snake_rate_pct": None,
            "mae_atr": 1.2,
            "pnl_pct": round(pnl_pct, 2) if pnl_pct is not None else None,
            "levels": levels,
        }

    ema10 = float(close.ewm(span=10, adjust=False).mean().iloc[-1])
    ema20 = float(close.ewm(span=20, adjust=False).mean().iloc[-1])
    ema50 = float(close.ewm(span=50, adjust=False).mean().iloc[-1])
    sma200 = float(close.tail(200).mean()) if len(close) >= 200 else float(close.mean())

    tr = pd.concat([(high - low), (high - close.shift(1)).abs(), (low - close.shift(1)).abs()], axis=1).max(axis=1)
    atr14 = float(tr.tail(14).mean())
    atr_pct = (atr14 / ltp * 100.0) if ltp > 0 else 2.5

    avg_vol_20d = float(vol.tail(20).mean()) if len(vol) >= 20 else float(vol.mean())
    last_vol = float(vol.iloc[-1]) if len(vol) else 0.0
    rvol = (last_vol / avg_vol_20d) if avg_vol_20d > 0 else 1.0
    adv_cr = (avg_vol_20d * ltp) / 1e7

    pivot_60d = float(high.tail(60).max())
    swing_low_20d = float(low.tail(20).min())
    hi_52w = float(high.tail(252).max())
    lo_52w = float(low.tail(252).min())

    # Weekly structure for LONG_TERM horizon
    w_close = close.resample("W-FRI").last().dropna()
    w30 = float(w_close.tail(30).mean()) if len(w_close) >= 30 else sma200
    w40 = float(w_close.tail(40).mean()) if len(w_close) >= 40 else sma200
    w10 = float(w_close.tail(10).mean()) if len(w_close) >= 10 else ema50

    # Pull 3Y simulator DNA (snake rate + typical pullback MAE in ATR)
    dna_tag = "UNKNOWN"
    snake_rate = None
    win_rate = None
    mae_atr = 1.2
    try:
        from web_swing.stock_simulator import simulate_stock
        sim = simulate_stock(symbol)
        if sim and int(sim.get("total_trades") or 0) > 0:
            dna_tag = str(sim.get("dna_tag") or "MIXED")
            snake_rate = float(sim.get("snake_rate_pct") or 0.0)
            win_rate = float(sim.get("win_rate_pct") or 0.0)
            if sim.get("median_mae_atr") is not None:
                mae_atr = max(0.8, min(2.2, float(sim["median_mae_atr"])))
    except Exception:
        pass

    h = (horizon or "SWING").upper()
    if h == "LONG_TERM":
        # Long-term levels respect weekly structure + institutional volume support
        accum_low = round(min(w10, ema50) * 0.985, 2)
        accum_high = round(max(w10, ema50) * 1.015, 2)
        structural_sl = round(min(w30, w40) * 0.97, 2)
        climax_warn = round(w30 * 1.45, 2)
        breakout_lvl = round(hi_52w * 1.002, 2)
        levels = {
            "mode": "LONG_TERM",
            "entry_or_add_zone": f"₹{accum_low:,.2f} – ₹{accum_high:,.2f} (10W/50D support)",
            "breakout_trigger": breakout_lvl,
            "structural_sl": structural_sl,
            "climax_warning": climax_warn,
            "min_rvol_confirm": 1.3 if dna_tag == "HIGH-SNAKE" else 1.15,
            "w10": round(w10, 2),
            "w30": round(w30, 2),
            "w40": round(w40, 2),
        }
    else:
        # Swing levels adapt stop buffer to stock's own 3Y MAE ATR + volatility
        sl_buffer = max(1.2, mae_atr + (0.35 if dna_tag == "HIGH-SNAKE" else 0.15))
        entry_trig = round(pivot_60d * 1.001, 2) if ltp < pivot_60d else round(ltp * 1.003, 2)
        max_chase = round(entry_trig + min(0.75 * atr14, entry_trig * 0.025), 2)
        hard_sl = round(max(swing_low_20d * 0.992, entry_trig - sl_buffer * atr14), 2)
        if hard_sl >= entry_trig * 0.985:
            hard_sl = round(entry_trig - max(1.5 * atr14, entry_trig * 0.04), 2)
        risk_per_sh = max(entry_trig - hard_sl, entry_trig * 0.02)
        target_1 = round(entry_trig + 2.0 * risk_per_sh, 2)
        trail_sl = round(max(hard_sl, min(ema10, ema20)), 2)
        levels = {
            "mode": "SWING",
            "entry_trigger": entry_trig,
            "max_chase_price": max_chase,
            "hard_sl": hard_sl,
            "trail_sl_eod": trail_sl,
            "target_1": target_1,
            "min_rvol_confirm": 1.5 if dna_tag == "HIGH-SNAKE" else 1.25,
        }

    pnl_pct = ((ltp - avg_price) / avg_price * 100.0) if (avg_price and avg_price > 0) else None
    stage_2 = (ltp > ema50) and (ema50 > sma200) and (ltp >= hi_52w * 0.75)

    return {
        "ok": True,
        "symbol": symbol,
        "ltp": round(ltp, 2),
        "ema10": round(ema10, 2),
        "ema20": round(ema20, 2),
        "ema50": round(ema50, 2),
        "sma200": round(sma200, 2),
        "atr14": round(atr14, 2),
        "atr_pct": round(atr_pct, 2),
        "avg_vol_20d": int(avg_vol_20d),
        "rvol": round(rvol, 2),
        "adv_cr": round(adv_cr, 2),
        "pivot_60d": round(pivot_60d, 2),
        "hi_52w": round(hi_52w, 2),
        "lo_52w": round(lo_52w, 2),
        "stage_2": stage_2,
        "dna_tag": dna_tag,
        "win_rate_pct": win_rate,
        "snake_rate_pct": snake_rate,
        "mae_atr": round(mae_atr, 2),
        "pnl_pct": round(pnl_pct, 2) if pnl_pct is not None else None,
        "levels": levels,
    }


def _load_mb_db_snapshot(symbol: str, mb_db: Path = DEFAULT_MB_DB) -> dict[str, Any]:
    if not mb_db.exists():
        return {}
    clean_sym = symbol.replace(".BO", "").replace(".NS", "").upper()
    try:
        conn = sqlite3.connect(str(mb_db), timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT * FROM mb_scores WHERE symbol = ? ORDER BY updated_at DESC LIMIT 1",
                (clean_sym,),
            ).fetchone()
            return dict(row) if row else {}
        finally:
            conn.close()
    except Exception:
        return {}


def _fetch_yf_fundamentals(symbol: str) -> dict[str, Any]:
    try:
        info = yf.Ticker(to_yf_ticker(symbol)).info or {}
        mcap_cr = (float(info["marketCap"]) / 1e7) if info.get("marketCap") else None
        return {
            "sector": info.get("sector") or info.get("industry") or "Unknown",
            "mcap_cr": round(mcap_cr, 0) if mcap_cr is not None else None,
            "pe": round(float(info["trailingPE"]), 1) if info.get("trailingPE") else None,
            "roe_pct": round(float(info["returnOnEquity"]) * 100.0, 1) if info.get("returnOnEquity") is not None else None,
            "rev_growth_pct": round(float(info["revenueGrowth"]) * 100.0, 1) if info.get("revenueGrowth") is not None else None,
            "earn_growth_pct": round(float(info["earningsGrowth"]) * 100.0, 1) if info.get("earningsGrowth") is not None else None,
            "opm_pct": round(float(info["operatingMargins"]) * 100.0, 1) if info.get("operatingMargins") is not None else None,
            "debt_to_eq": round(float(info["debtToEquity"]) / 100.0, 2) if info.get("debtToEquity") is not None else None,
        }
    except Exception:
        return {}


def add_or_update_desk_item(
    symbol: str,
    name: str,
    exchange: str = "NSE",
    relation: str = "WATCHLIST",
    horizon: str = "PENDING_HORIZON",
    avg_price: Optional[float] = None,
    qty: Optional[int] = None,
    thesis: str = "",
    desk_path: Path = DEFAULT_DESK_PATH,
) -> tuple[dict[str, Any], str]:
    """Add or update a personal holding/watchlist item and return (item, html_reply)."""
    data = load_personal_desk(desk_path)
    sym = symbol.strip().upper()
    existing = data["items"].get(sym) or {}

    rel = relation.upper() if relation else existing.get("relation", "WATCHLIST")
    hor = horizon.upper() if horizon else existing.get("horizon", "PENDING_HORIZON")

    item = {
        "symbol": sym,
        "name": name or existing.get("name") or sym,
        "exchange": exchange or existing.get("exchange") or ("BSE" if is_bse_symbol(sym) else "NSE"),
        "relation": rel,
        "horizon": hor,
        "avg_price": avg_price if avg_price is not None else existing.get("avg_price"),
        "qty": qty if qty is not None else existing.get("qty"),
        "thesis": thesis or existing.get("thesis") or "",
        "sector": existing.get("sector") or "",
        "added_at": existing.get("added_at") or _now_ist_str(),
        "updated_at": _now_ist_str(),
    }

    calc_horizon = "SWING" if hor == "PENDING_HORIZON" else hor
    metrics = compute_history_backed_levels(sym, horizon=calc_horizon, avg_price=item.get("avg_price"))
    if metrics.get("ok"):
        item["levels"] = metrics["levels"]
        item["dna_tag"] = metrics.get("dna_tag")
        item["adv_cr"] = metrics.get("adv_cr")
    fund = _fetch_yf_fundamentals(sym)
    if fund.get("sector"):
        item["sector"] = fund["sector"]

    data["items"][sym] = item
    if hor == "PENDING_HORIZON":
        data["pending_question"] = {"type": "ASK_HORIZON", "symbol": sym, "asked_at": _now_ist_str()}
    elif (data.get("pending_question") or {}).get("symbol") == sym:
        data["pending_question"] = None

    save_personal_desk(data, desk_path)
    _sync_long_holdings_fifo_lock(data)

    rel_label = "Held Position" if rel == "HOLDING" else "Personal Watchlist"
    lines = [f"📌 <b>Saved to {rel_label}: {html.escape(sym)}</b> ({html.escape(item['name'])})"]
    if item.get("avg_price"):
        qty_s = f" × {item['qty']} sh" if item.get("qty") else ""
        lines.append(f"• Entry: <b>₹{float(item['avg_price']):,.2f}</b>{qty_s}")
    if item.get("thesis"):
        lines.append(f"• Notes: <i>{html.escape(item['thesis'])}</i>")

    if hor == "PENDING_HORIZON":
        lines.append("")
        lines.append(
            f"❓ <b>Is {html.escape(sym)} for SWING (3–15d) or LONG-TERM (6m–5y)?</b>\n"
            f"Reply with <code>swing</code> or <code>long term</code> (or <code>/desk horizon {html.escape(sym)} long</code>) "
            f"so I tune alert rules, stop-losses, and FIFO protection properly."
        )
    else:
        lines.append(f"• Horizon: <b>{hor}</b>" + (" 🔒 <i>(FIFO-locked from swing overlap)</i>" if (rel == "HOLDING" and hor == "LONG_TERM") else ""))
        if metrics.get("ok"):
            lv = metrics["levels"]
            if hor == "LONG_TERM":
                lines.append(f"• Support / Add Zone: <b>{lv['entry_or_add_zone']}</b>")
                lines.append(f"• Structural Weekly Floor: <b>₹{lv['structural_sl']:,.2f}</b> (30W/40W guard)")
            else:
                lines.append(f"• Volume-Backed Trigger: <b>₹{lv['entry_trigger']:,.2f}</b> (Max Chase ₹{lv['max_chase_price']:,.2f})")
                lines.append(f"• History-Adjusted SL: <b>₹{lv['hard_sl']:,.2f}</b> | T1: <b>₹{lv['target_1']:,.2f}</b>")
            lines.append("")
            lines.append(
                f"📋 <b>Proof:</b> LTP ₹{metrics['ltp']:,.2f} | 3Y DNA: {metrics['dna_tag']} "
                f"| ATR {metrics['atr_pct']:.1f}% | ADV ₹{metrics['adv_cr']:.1f} Cr | Min RVOL {lv['min_rvol_confirm']}x"
            )

    return item, "\n".join(lines)


def set_desk_horizon(symbol: str, horizon: str, desk_path: Path = DEFAULT_DESK_PATH) -> str:
    data = load_personal_desk(desk_path)
    sym = symbol.strip().upper()
    if sym not in data["items"]:
        return f"❓ <b>{html.escape(sym)}</b> isn't in your Personal Desk yet."
    hor = "LONG_TERM" if "LONG" in horizon.upper() else "SWING"
    item = data["items"][sym]
    item["horizon"] = hor
    item["updated_at"] = _now_ist_str()
    metrics = compute_history_backed_levels(sym, horizon=hor, avg_price=item.get("avg_price"))
    if metrics.get("ok"):
        item["levels"] = metrics["levels"]
        item["dna_tag"] = metrics.get("dna_tag")
    if (data.get("pending_question") or {}).get("symbol") == sym:
        data["pending_question"] = None
    save_personal_desk(data, desk_path)
    _sync_long_holdings_fifo_lock(data)
    return review_stock_html(sym, desk_path=desk_path)


def remove_desk_item(symbol: str, desk_path: Path = DEFAULT_DESK_PATH) -> str:
    data = load_personal_desk(desk_path)
    sym = symbol.strip().upper()
    if sym not in data["items"]:
        return f"ℹ️ <b>{html.escape(sym)}</b> is not on your Personal Desk."
    del data["items"][sym]
    save_personal_desk(data, desk_path)
    return f"🗑️ Removed <b>{html.escape(sym)}</b> from your Personal Desk."


def list_desk_summary_html(desk_path: Path = DEFAULT_DESK_PATH) -> str:
    data = load_personal_desk(desk_path)
    items = data.get("items") or {}
    if not items:
        return (
            "📒 <b>Personal Desk is empty.</b>\n"
            "Tell me naturally (e.g. <i>\"I hold BEL at 290 for long term\"</i> or <i>\"watch MCX for swing\"</i>) "
            "or use <code>/review SYMBOL</code>."
        )
    lines = ["📒 <b>Your Personal Desk (Holdings &amp; Watchlist)</b>"]
    for sym, it in sorted(items.items()):
        tag = "💼 HOLD" if it.get("relation") == "HOLDING" else "👀 WATCH"
        hor = it.get("horizon") or "PENDING"
        avg_s = f" @ ₹{float(it['avg_price']):,.2f}" if it.get("avg_price") else ""
        lv = it.get("levels") or {}
        if hor == "LONG_TERM" and lv.get("structural_sl"):
            lvl_s = f"Floor ₹{lv['structural_sl']:,.2f}"
        elif lv.get("entry_trigger"):
            lvl_s = f"Trig ₹{lv['entry_trigger']:,.2f} / SL ₹{lv.get('hard_sl', 0):,.2f}"
        else:
            lvl_s = "Reply swing/long to set levels"
        lines.append(f"• <b>{html.escape(sym)}</b> [{tag} • {hor}]{avg_s} — {lvl_s}")
    return "\n".join(lines)


def review_stock_html(
    symbol: str,
    desk_path: Path = DEFAULT_DESK_PATH,
    positions_path: Path = ROOT_DIR / "data/positions.csv",
) -> str:
    """Comprehensive fundamental + technical + history/volume review tailored to SWING, LONG_TERM, or POST-IPO."""
    data = load_personal_desk(desk_path)
    sym = symbol.strip().upper()
    item = (data.get("items") or {}).get(sym)

    # Also inspect active swing positions in positions.csv so held entry/SL/target always show up
    swing_pos: Optional[dict[str, Any]] = None
    try:
        from web_swing.position_manager import load_open_positions_rows
        for p in load_open_positions_rows(positions_path):
            if str(p.get("symbol") or "").strip().upper() == sym:
                swing_pos = p
                break
    except Exception:
        swing_pos = None

    if swing_pos is not None:
        horizon = "SWING"
        avg_price = float(swing_pos["entry_price"]) if swing_pos.get("entry_price") else (
            float(item["avg_price"]) if (item and item.get("avg_price")) else None
        )
    else:
        horizon = (item.get("horizon") if item and item.get("horizon") != "PENDING_HORIZON" else "LONG_TERM")
        avg_price = float(item["avg_price"]) if (item and item.get("avg_price")) else None

    m = compute_history_backed_levels(sym, horizon=horizon, avg_price=avg_price)
    if not m.get("ok"):
        return f"⚠️ Could not review <b>{html.escape(sym)}</b>: {html.escape(str(m.get('error')))}"

    # Post-IPO Short-History Review (1..34 trading sessions)
    if m.get("is_post_ipo"):
        tag_hdr = (
            f"[OPEN SWING • POST-IPO]"
            if swing_pos is not None
            else (f"[{item['relation']} • {horizon} • POST-IPO]" if item else "[POST-IPO SHORT-HISTORY]")
        )
        vs_open_s = f"{m['pct_vs_listing_open']:+.1f}%" if m.get("pct_vs_listing_open") is not None else "N/A"
        lines = [
            f"🆕 <b>POST-IPO REVIEW: {html.escape(sym)}</b> <i>{tag_hdr}</i>",
            f"Early price-discovery phase ({m['bars_count']} trading session(s) since {html.escape(str(m.get('listing_date') or 'listing'))}).",
            "",
            "<b>📍 Listing-Day &amp; Price Action</b>",
            f"• Listing Open: <b>₹{m['listing_open']:,.2f}</b> | Day-1 High: ₹{m['day1_high']:,.2f} | Day-1 Low: ₹{m['day1_low']:,.2f}",
            f"• Latest Close: <b>₹{m['ltp']:,.2f}</b> ({vs_open_s} vs listing open)",
            f"• Range Since Listing: ₹{m['low_since_listing']:,.2f} – ₹{m['high_since_listing']:,.2f}",
        ]
        if avg_price:
            pnl_s = f"{m['pnl_pct']:+.1f}%" if m.get("pnl_pct") is not None else "N/A"
            qty_val = (swing_pos.get("qty") if swing_pos else (item.get("qty") if item else None))
            qty_s = f" × {qty_val} sh" if qty_val else ""
            lines.append(f"• <b>Your Entry:</b> ₹{avg_price:,.2f}{qty_s} → <b>{pnl_s}</b>")

        cur_sl = (swing_pos.get("hard_sl") if swing_pos else None) or ((item or {}).get("levels") or {}).get("hard_sl")
        cur_t1 = (swing_pos.get("target_1") if swing_pos else None) or ((item or {}).get("levels") or {}).get("target_1")
        dist_bits: list[str] = []
        if cur_sl and m["ltp"] > 0:
            sl_pct = ((m["ltp"] - float(cur_sl)) / m["ltp"]) * 100.0
            dist_bits.append(f"SL ₹{float(cur_sl):,.2f} ({sl_pct:+.1f}% buffer)")
        if cur_t1 and m["ltp"] > 0:
            t1_pct = ((float(cur_t1) - m["ltp"]) / m["ltp"]) * 100.0
            dist_bits.append(f"T1 ₹{float(cur_t1):,.2f} ({t1_pct:+.1f}% away)")
        if dist_bits:
            lines.append("• <b>Active Levels:</b> " + " | ".join(dist_bits))
        else:
            lines.append(
                f"• <b>Day-1 Reference Levels:</b> Support ₹{m['day1_low']:,.2f} | Breakout &gt; ₹{m['high_since_listing']:,.2f}"
            )

        lines.extend(
            [
                "",
                "<b>📊 Volume &amp; Short-Term Stats</b>",
                f"• Volume Trend: <b>{html.escape(str(m.get('vol_trend') or 'N/A'))}</b> "
                f"(Last {m.get('vol_last', 0):,} | Avg {m.get('avg_vol_20d', 0):,} | Day-1 {m.get('vol_day1', 0):,})",
                f"• Est. Liquidity: ADV ₹{m['adv_cr']:.1f} Cr"
                + (f" | ATR(14): ₹{m['atr14']:,.2f} ({m['atr_pct']:.1f}%)" if m.get("atr14") is not None else " | ATR(14): Unlocks at 14 sessions"),
                "",
                "<i>ℹ️ Full 50D / 200D moving averages and 3Y DNA metrics unlock after 35+ trading sessions.</i>",
            ]
        )
        return "\n".join(lines)

    fund = _fetch_yf_fundamentals(sym)
    mb = _load_mb_db_snapshot(sym)
    pit_map = {} if is_bse_symbol(sym) else fetch_nse_pit_insider_trades(days=30)
    pit = pit_map.get(sym.replace(".NS", ""))

    # Build plain-English verdict
    verdict_bits: list[str] = []
    if m["stage_2"]:
        verdict_bits.append("Price is in a healthy Stage-2 uptrend above 50D & 200D averages.")
    elif m["ltp"] > m["sma200"]:
        verdict_bits.append("Long-term trend above 200D is intact, though short-term momentum is consolidating.")
    else:
        verdict_bits.append("Caution: trading below 200D average — weak technical structure.")

    if m["dna_tag"] == "HIGH-SNAKE":
        verdict_bits.append("3Y history flags HIGH-SNAKE fakeouts — demand strong volume before adding.")
    elif m["dna_tag"] == "CLEAN RUNNER":
        verdict_bits.append("3Y breakout history is CLEAN RUNNER — tends to respect pivots well.")

    if m["adv_cr"] < 10.0:
        verdict_bits.append(f"Low liquidity warning (ADV ₹{m['adv_cr']:.1f} Cr < ₹10 Cr) — use strict limit orders.")

    if fund.get("rev_growth_pct") is not None and fund.get("earn_growth_pct") is not None:
        if fund["rev_growth_pct"] >= 15 and fund["earn_growth_pct"] >= 20:
            verdict_bits.append("Growth engine looks strong on both top-line and earnings.")
        elif fund["rev_growth_pct"] < 5 and fund["earn_growth_pct"] < 0:
            verdict_bits.append("Fundamentals look sluggish recently — verify latest concall/order book before sizing up.")

    tag_hdr = f"[{item['relation']} • {horizon}]" if item else "[ON-DEMAND REVIEW]"
    lines = [
        f"🧠 <b>STOCK REVIEW: {html.escape(sym)}</b> <i>{tag_hdr}</i>",
        " ".join(verdict_bits),
    ]

    if item and avg_price:
        pnl_s = f"{m['pnl_pct']:+.1f}%" if m.get("pnl_pct") is not None else "N/A"
        lines.append(f"• <b>Your Position:</b> Avg ₹{avg_price:,.2f} → Live ₹{m['ltp']:,.2f} (<b>{pnl_s}</b>)")
        if item.get("thesis"):
            lines.append(f"• <b>Your Thesis:</b> <i>{html.escape(item['thesis'])}</i>")

    lv = m["levels"]
    lines.append("")
    lines.append(f"<b>🎯 History &amp; Volume-Backed Levels ({horizon})</b>")
    if horizon == "LONG_TERM":
        lines.append(f"• Add / Accumulation Zone: <b>{lv['entry_or_add_zone']}</b>")
        lines.append(f"• Weekly Structural Floor: <b>₹{lv['structural_sl']:,.2f}</b> (exit/review if weekly close breaks)")
        lines.append(f"• Breakout / Climax Watch: 52W High ₹{lv['breakout_trigger']:,.2f} | Extended > ₹{lv['climax_warning']:,.2f}")
    else:
        lines.append(f"• Trigger: <b>₹{lv['entry_trigger']:,.2f}</b> (Skip > ₹{lv['max_chase_price']:,.2f} | Need RVOL ≥ {lv['min_rvol_confirm']}x)")
        lines.append(f"• History-Adjusted SL: <b>₹{lv['hard_sl']:,.2f}</b> | Trail: ₹{lv['trail_sl_eod']:,.2f} | T1: <b>₹{lv['target_1']:,.2f}</b>")

    # Fundamentals block
    f_bits: list[str] = []
    if fund.get("mcap_cr"):
        f_bits.append(f"MCap ₹{fund['mcap_cr']:,.0f} Cr")
    if fund.get("pe"):
        f_bits.append(f"PE {fund['pe']}x")
    if fund.get("roe_pct") is not None:
        f_bits.append(f"ROE {fund['roe_pct']}%")
    if fund.get("rev_growth_pct") is not None:
        f_bits.append(f"Rev {fund['rev_growth_pct']:+.0f}%")
    if fund.get("earn_growth_pct") is not None:
        f_bits.append(f"EPS {fund['earn_growth_pct']:+.0f}%")
    if fund.get("opm_pct") is not None:
        f_bits.append(f"OPM {fund['opm_pct']}%")
    if fund.get("debt_to_eq") is not None:
        f_bits.append(f"D/E {fund['debt_to_eq']}")

    if f_bits or mb or pit:
        lines.append("")
        lines.append("<b>📊 Fundamentals &amp; Footprints</b>")
        if f_bits:
            lines.append("• " + " | ".join(f_bits))
        if mb:
            lines.append(
                f"• Long-Web DB: Tier <b>{html.escape(str(mb.get('tier') or '?'))}</b> "
                f"| Score {mb.get('total_score') or 'N/A'} | Track {html.escape(str(mb.get('primary_track') or '?'))}"
            )
        if pit:
            lines.append(f"• 30D Promoter/Insider (NSE PIT): Net <b>₹{pit['net_cr']:+.2f} Cr</b> (Buy ₹{pit['buy_cr']} Cr / Sell ₹{pit['sell_cr']} Cr)")

    wr_s = f"{m['win_rate_pct']:.0f}% WR / {m['snake_rate_pct']:.0f}% Snake" if m.get("win_rate_pct") is not None else "No 3Y breaks"
    lines.append("")
    lines.append(
        f"📋 <b>Proof:</b> LTP ₹{m['ltp']:,.2f} | 50D ₹{m['ema50']:,.2f} | 200D ₹{m['sma200']:,.2f} "
        f"| RVOL {m['rvol']:.2f}x | ADV ₹{m['adv_cr']:.1f} Cr | 3Y: {m['dna_tag']} ({wr_s})"
    )
    return "\n".join(lines)


def evaluate_personal_desk_alerts(
    quotes: dict[str, dict[str, Any]],
    now_dt: datetime,
    day_state: dict[str, Any],
    desk_path: Path = DEFAULT_DESK_PATH,
) -> list[str]:
    """Generate horizon-aware intraday alerts for personal holdings & watchlist items."""
    data = load_personal_desk(desk_path)
    items = data.get("items") or {}
    if not items:
        return []

    desk_state = day_state.setdefault("personal_desk_fired", {})
    alerts_out: list[str] = []

    for sym, item in items.items():
        q = quotes.get(sym)
        if not q:
            continue
        ltp = q.get("ltp") or q.get("last_price") or q.get("price")
        if ltp is None:
            continue
        ltp_f = float(ltp)
        hor = str(item.get("horizon") or "PENDING_HORIZON").upper()
        rel = str(item.get("relation") or "WATCHLIST").upper()
        lv = item.get("levels") or {}
        if hor == "PENDING_HORIZON" or not lv:
            continue

        if hor == "LONG_TERM":
            floor = float(lv.get("structural_sl") or 0.0)
            climax = float(lv.get("climax_warning") or 0.0)
            if rel == "HOLDING" and floor > 0 and ltp_f <= floor and not desk_state.get(f"{sym}:LT_FLOOR"):
                desk_state[f"{sym}:LT_FLOOR"] = True
                alerts_out.append(
                    f"⚠️ <b>LONG-TERM FLOOR CHECK: {html.escape(sym)}</b>\n"
                    f"Trading at <b>₹{ltp_f:,.2f}</b>, below its 30W/40W structural floor (₹{floor:,.2f}). "
                    f"Monitor weekly close &amp; run <code>/review {html.escape(sym)}</code> before taking action."
                )
            elif climax > 0 and ltp_f >= climax and not desk_state.get(f"{sym}:LT_CLIMAX"):
                desk_state[f"{sym}:LT_CLIMAX"] = True
                alerts_out.append(
                    f"🔥 <b>LONG-TERM EXTENSION ALERT: {html.escape(sym)}</b>\n"
                    f"Price hit <b>₹{ltp_f:,.2f}</b> (&gt;45% above 30W average). Consider trailing stops or trimming partial profits."
                )
        else:
            trig = float(lv.get("entry_trigger") or 0.0)
            max_c = float(lv.get("max_chase_price") or 0.0)
            sl = float(lv.get("hard_sl") or 0.0)
            if rel == "HOLDING" and sl > 0 and ltp_f <= sl and not desk_state.get(f"{sym}:SW_SL"):
                desk_state[f"{sym}:SW_SL"] = True
                alerts_out.append(
                    f"🔴 <b>PERSONAL SWING SL HIT: {html.escape(sym)}</b>\n"
                    f"LTP <b>₹{ltp_f:,.2f}</b> breached your history-adjusted SL (₹{sl:,.2f})."
                )
            elif rel == "WATCHLIST" and trig > 0 and trig <= ltp_f <= (max_c or trig * 1.03) and not desk_state.get(f"{sym}:SW_TRIG"):
                desk_state[f"{sym}:SW_TRIG"] = True
                alerts_out.append(
                    f"🔔 <b>PERSONAL WATCHLIST TRIGGER: {html.escape(sym)}</b>\n"
                    f"Crossed ₹{trig:,.2f} (LTP <b>₹{ltp_f:,.2f}</b>). Confirm volume &gt;= {lv.get('min_rvol_confirm', 1.3)}x before entry.\n"
                    f"📋 <b>Proof:</b> Max Chase ₹{max_c:,.2f} | SL ₹{sl:,.2f} | T1 ₹{float(lv.get('target_1') or 0):,.2f}"
                )

    return alerts_out
def _unlock_long_holding_fifo(
    symbol: str,
    holdings_csv: Path = DEFAULT_LONG_HOLDINGS_CSV,
) -> bool:
    """Mark a symbol MIGRATED_SWING in data/long_holdings.csv so FIFO protection lifts cleanly."""
    if not holdings_csv.exists():
        return False
    sym = symbol.strip().upper()
    rows: list[dict[str, str]] = []
    fieldnames = ["symbol", "qty", "avg_price", "buy_date", "broker", "status", "notes"]
    changed = False
    try:
        with holdings_csv.open("r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            if reader.fieldnames:
                fieldnames = list(reader.fieldnames)
            for row in reader:
                if str(row.get("symbol") or "").strip().upper() == sym and str(row.get("status") or "").strip().upper() in ("OPEN", ""):
                    row["status"] = "MIGRATED_SWING"
                    changed = True
                rows.append(row)
        if changed:
            with holdings_csv.open("w", encoding="utf-8", newline="") as f:
                w = csv.DictWriter(f, fieldnames=fieldnames)
                w.writeheader()
                for r in rows:
                    w.writerow({k: r.get(k, "") for k in fieldnames})
    except Exception:
        return False
    return changed


def migrate_position(
    symbol: str,
    target_bucket: str,
    now_dt: datetime,
    positions_path: Path = ROOT_DIR / "data/positions.csv",
    desk_path: Path = DEFAULT_DESK_PATH,
    holdings_csv: Path = DEFAULT_LONG_HOLDINGS_CSV,
    resolved_name: str = "",
    exchange: str = "NSE",
) -> str:
    """
    Ledger-safe bucket migration between Swing (positions.csv) and Long-Term (personal_desk.json + FIFO lock).
    Never writes a fake exit into signal_ledger.db.
    """
    from web_swing.position_manager import _to_float, read_positions_table, write_positions_table

    sym = symbol.strip().upper()
    target = "LONG_TERM" if "LONG" in (target_bucket or "").upper() else "SWING"
    comments, pos_rows = read_positions_table(positions_path)
    open_idx = next(
        (
            i
            for i, r in enumerate(pos_rows)
            if str(r.get("symbol") or "").strip().upper() == sym
            and str(r.get("status") or "").strip().upper() in ("OPEN", "")
        ),
        None,
    )
    desk = load_personal_desk(desk_path)
    desk_item = (desk.get("items") or {}).get(sym)

    # --- DIRECTION A: Swing (positions.csv) -> Long-Term (personal_desk + FIFO lock) ---
    if target == "LONG_TERM":
        if open_idx is not None:
            row = pos_rows.pop(open_idx)
            write_positions_table(positions_path, comments, pos_rows)

            entry_px = _to_float(row.get("entry_price"))
            qty_f = _to_float(row.get("qty"))
            qty_i = int(round(qty_f)) if qty_f is not None and qty_f > 0 else None
            notes = str(row.get("notes") or "").strip() or f"Migrated from swing book ({row.get('entry_date') or now_dt.strftime('%Y-%m-%d')})"

            item, reply = add_or_update_desk_item(
                symbol=sym,
                name=resolved_name or (desk_item.get("name") if desk_item else sym),
                exchange=exchange,
                relation="HOLDING",
                horizon="LONG_TERM",
                avg_price=entry_px,
                qty=qty_i,
                thesis=notes,
                desk_path=desk_path,
            )
            # Ensure custom holdings_csv path is synced if non-default (tests)
            if holdings_csv != DEFAULT_LONG_HOLDINGS_CSV:
                _sync_long_holdings_fifo_lock(load_personal_desk(desk_path), holdings_csv=holdings_csv)

            return (
                f"🔀 <b>MIGRATED TO LONG-TERM: {html.escape(sym)}</b>\n"
                f"• Removed from <code>positions.csv</code> (swing heat freed; <code>signal_ledger.db</code> untouched)\n"
                f"• FIFO-locked in <code>long_holdings.csv</code>\n\n"
                + reply
            )

        if desk_item is not None:
            desk_item["horizon"] = "LONG_TERM"
            desk_item["updated_at"] = _now_ist_str()
            metrics = compute_history_backed_levels(sym, horizon="LONG_TERM", avg_price=desk_item.get("avg_price"))
            if metrics.get("ok"):
                desk_item["levels"] = metrics["levels"]
                desk_item["dna_tag"] = metrics.get("dna_tag")
            save_personal_desk(desk, desk_path)
            _sync_long_holdings_fifo_lock(desk, holdings_csv=holdings_csv)
            return f"🔀 <b>Updated {html.escape(sym)} → LONG_TERM</b> on your Personal Desk (FIFO-locked if held).\n\n" + review_stock_html(sym, desk_path=desk_path)

        return (
            f"❓ <b>{html.escape(sym)}</b> is not an open trade in <code>positions.csv</code> or on your Personal Desk.\n"
            f"To add it directly, text: <i>\"I hold {html.escape(sym)} at PRICE for long term\"</i>."
        )

    # --- DIRECTION B: Long-Term (personal_desk) -> Swing (positions.csv) ---
    if open_idx is not None:
        return f"ℹ️ <b>{html.escape(sym)}</b> is already an OPEN swing trade in <code>positions.csv</code>."

    if desk_item is None:
        return (
            f"❓ <b>{html.escape(sym)}</b> is not on your Personal Desk.\n"
            f"To log a new swing trade, use <code>/buy {html.escape(sym)} PRICE QTY</code>."
        )

    avg_px = _to_float(desk_item.get("avg_price"))
    qty_f = _to_float(desk_item.get("qty"))
    qty_i = int(round(qty_f)) if qty_f is not None and qty_f > 0 else 0

    if desk_item.get("relation") != "HOLDING" or not avg_px or avg_px <= 0 or qty_i <= 0:
        # Watchlist item or missing cost/qty -> keep on desk as SWING watchlist
        desk_item["horizon"] = "SWING"
        desk_item["updated_at"] = _now_ist_str()
        metrics = compute_history_backed_levels(sym, horizon="SWING", avg_price=avg_px)
        if metrics.get("ok"):
            desk_item["levels"] = metrics["levels"]
        save_personal_desk(desk, desk_path)
        return (
            f"🔀 <b>Updated {html.escape(sym)} → SWING</b> on your Personal Desk.\n"
            f"<i>(Kept on desk because it's a watchlist item or missing avg price/qty for positions.csv.)</i>"
        )

    # Compute history-backed swing SL & Target (fallback to -3% / +12%)
    metrics = compute_history_backed_levels(sym, horizon="SWING", avg_price=avg_px)
    lv = metrics.get("levels") if metrics.get("ok") else {}
    hard_sl = float(lv.get("hard_sl") or round(avg_px * 0.97, 2))
    trail_sl = float(lv.get("trail_sl_eod") or round(avg_px * 0.965, 2))
    target1 = float(lv.get("target_1") or round(avg_px * 1.12, 2))
    if hard_sl >= avg_px * 0.995:
        hard_sl = round(avg_px * 0.96, 2)
    if target1 <= avg_px * 1.03:
        target1 = round(avg_px * 1.12, 2)

    new_row = {
        "symbol": sym,
        "entry_date": str(desk_item.get("added_at") or now_dt.strftime("%Y-%m-%d"))[:10],
        "entry_price": f"{avg_px:.2f}",
        "qty": str(qty_i),
        "hard_sl": f"{hard_sl:.2f}",
        "trail_sl_eod": f"{trail_sl:.2f}",
        "target_1": f"{target1:.2f}",
        "trail_ma": "10EMA",
        "status": "OPEN",
        "notes": f"Migrated from Long-Term desk",
    }
    pos_rows.append(new_row)
    write_positions_table(positions_path, comments, pos_rows)

    del desk["items"][sym]
    save_personal_desk(desk, desk_path)
    unlocked = _unlock_long_holding_fifo(sym, holdings_csv=holdings_csv)

    return "\n".join(
        [
            f"🔀 <b>MIGRATED TO SWING: {html.escape(sym)}</b>",
            f"• Added to <code>positions.csv</code>: <b>{qty_i} sh @ ₹{avg_px:,.2f}</b>",
            f"• History-Adjusted SL: <b>₹{hard_sl:,.2f}</b> | EOD Trail: ₹{trail_sl:,.2f} | Target 1: <b>₹{target1:,.2f}</b>",
            f"• Removed from Personal Desk" + (" &amp; unlocked in <code>long_holdings.csv</code>" if unlocked else ""),
            f"• Adjust levels anytime with <code>/sl {html.escape(sym)} HARD_SL [TRAIL_SL]</code>",
        ]
    )
