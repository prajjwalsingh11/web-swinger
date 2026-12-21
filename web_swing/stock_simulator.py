"""3-Year Historical Stock Simulator & Snake Score ('Stock DNA') backtester."""

from __future__ import annotations

import argparse
import math
import sqlite3
import statistics
import sys
from datetime import date
from pathlib import Path
from typing import Any, Optional

import numpy as np
import pandas as pd
import yfinance as yf

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from web_swing.gate1_filter import normalize_symbol
from web_swing.bse_client import to_yf_ticker
from web_swing.ohlcv_cache import DEFAULT_CACHE_DB, NIFTY_TICKER, _extract_yf_ticker_ohlcv

def _norm_sim_symbol(raw: Any) -> str:
    s = str(raw or '').strip().upper()
    if s.endswith('.BO'):
        return f"{normalize_symbol(s[:-3])}.BO"
    return normalize_symbol(s)

ROUND_TRIP_FRICTION = 0.0070  # 0.30% statutory + 0.40% slippage stress
MAX_RISK_CAP = 0.085  # 8.5% max Hard SL cap
COOLDOWN_BARS = 10
MAX_HOLD_BARS = 45


def _ensure_sim_cache_tables(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sim_ohlcv (
            symbol TEXT NOT NULL,
            date TEXT NOT NULL,
            open REAL NOT NULL,
            high REAL NOT NULL,
            low REAL NOT NULL,
            close REAL NOT NULL,
            volume REAL NOT NULL,
            PRIMARY KEY (symbol, date)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sim_meta (
            symbol TEXT PRIMARY KEY,
            fetched_date TEXT NOT NULL,
            bar_count INTEGER NOT NULL
        )
        """
    )
    conn.commit()


def fetch_3y_ohlcv_cached(
    symbols: list[str],
    db_path: Path | str = DEFAULT_CACHE_DB,
    force_refresh: bool = False,
) -> dict[str, pd.DataFrame]:
    """Fetch and 1-day-cache 3Y daily OHLCV via yfinance for target symbols + ^NSEI."""
    clean_syms = sorted({NIFTY_TICKER if s == NIFTY_TICKER else _norm_sim_symbol(s) for s in symbols if str(s).strip()})
    if NIFTY_TICKER not in clean_syms:
        clean_syms.append(NIFTY_TICKER)

    today_str = f"{date.today():%Y-%m-%d}"
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    _ensure_sim_cache_tables(conn)

    try:
        meta_rows = conn.execute("SELECT symbol, fetched_date, bar_count FROM sim_meta").fetchall()
        meta_map = {r[0]: (r[1], int(r[2])) for r in meta_rows}

        to_fetch = [
            sym
            for sym in clean_syms
            if force_refresh or meta_map.get(sym, ("", 0))[0] != today_str or meta_map.get(sym, ("", 0))[1] == 0
        ]

        if to_fetch:
            yf_map = {(NIFTY_TICKER if sym == NIFTY_TICKER else to_yf_ticker(sym)): sym for sym in to_fetch}
            yf_tickers = list(yf_map.keys())
            try:
                raw = yf.download(
                    tickers=yf_tickers if len(yf_tickers) > 1 else yf_tickers[0],
                    period="3y",
                    interval="1d",
                    group_by="ticker",
                    auto_adjust=True,
                    threads=True,
                    progress=False,
                )
            except Exception:
                raw = pd.DataFrame()

            for yf_t, db_sym in yf_map.items():
                sub_df = _extract_yf_ticker_ohlcv(raw, yf_t)
                if not sub_df.empty:
                    conn.execute("DELETE FROM sim_ohlcv WHERE symbol = ?", (db_sym,))
                    rows = [
                        (
                            db_sym,
                            str(r.Date),
                            float(r.Open),
                            float(r.High),
                            float(r.Low),
                            float(r.Close),
                            float(r.Volume),
                        )
                        for r in sub_df.itertuples(index=False)
                    ]
                    conn.executemany(
                        """
                        INSERT OR REPLACE INTO sim_ohlcv (symbol, date, open, high, low, close, volume)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        rows,
                    )
                    conn.execute(
                        "INSERT OR REPLACE INTO sim_meta (symbol, fetched_date, bar_count) VALUES (?, ?, ?)",
                        (db_sym, today_str, len(rows)),
                    )
            conn.commit()

        placeholders = ",".join("?" for _ in clean_syms)
        q = (
            f"SELECT symbol, date, open, high, low, close, volume FROM sim_ohlcv "
            f"WHERE symbol IN ({placeholders}) ORDER BY symbol ASC, date ASC"
        )
        all_df = pd.read_sql_query(q, conn, params=clean_syms)
    finally:
        conn.close()

    out: dict[str, pd.DataFrame] = {}
    if not all_df.empty:
        for sym, grp in all_df.groupby("symbol", sort=False):
            sub = grp[["date", "open", "high", "low", "close", "volume"]].rename(
                columns={
                    "date": "Date",
                    "open": "Open",
                    "high": "High",
                    "low": "Low",
                    "close": "Close",
                    "volume": "Volume",
                }
            ).reset_index(drop=True)
            out[str(sym)] = sub
    return out


def _build_nifty_regime_lookup(nifty_df: pd.DataFrame) -> dict[str, bool]:
    """Map YYYY-MM-DD -> True if Nifty50 > SMA50 (Bull), False if <= SMA50 (Choppy/Bear)."""
    if nifty_df is None or nifty_df.empty or len(nifty_df) < 50:
        return {}
    df = nifty_df.copy()
    df["Close"] = pd.to_numeric(df["Close"], errors="coerce")
    df = df.dropna(subset=["Close"]).reset_index(drop=True)
    df["SMA50"] = df["Close"].rolling(50).mean()
    lookup: dict[str, bool] = {}
    for row in df.itertuples(index=False):
        if pd.notna(row.SMA50):
            lookup[str(row.Date)] = bool(float(row.Close) > float(row.SMA50))
    return lookup


def _simulate_from_df(
    symbol: str,
    df: pd.DataFrame,
    nifty_regime_map: dict[str, bool],
) -> dict[str, Any]:
    base_na: dict[str, Any] = {
        "symbol": symbol,
        "bars": 0 if df is None else len(df),
        "total_trades": 0,
        "wins": 0,
        "losses": 0,
        "win_rate_pct": None,
        "snake_count": 0,
        "snake_rate_pct": None,
        "profit_factor": None,
        "avg_r": None,
        "median_mae_atr": None,
        "bull_trades": 0,
        "bull_win_rate_pct": None,
        "bull_avg_r": None,
        "bear_trades": 0,
        "bear_win_rate_pct": None,
        "bear_avg_r": None,
        "dna_tag": "INSUFFICIENT DATA",
        "dna_summary": f"{symbol}: Insufficient history (<65 bars) for 3Y sim.",
        "trades": [],
    }

    if df is None or df.empty or len(df) < 65:
        return base_na

    work = df.copy()
    for col in ("Open", "High", "Low", "Close", "Volume"):
        work[col] = pd.to_numeric(work[col], errors="coerce")
    work = work.dropna(subset=["Open", "High", "Low", "Close"]).reset_index(drop=True)
    work["Volume"] = work["Volume"].fillna(0.0)
    work = work[work["Close"] > 0].reset_index(drop=True)

    n = len(work)
    if n < 65:
        base_na["bars"] = n
        return base_na

    dates = work["Date"].astype(str).tolist()
    opens = work["Open"].to_numpy(dtype=float)
    highs = work["High"].to_numpy(dtype=float)
    lows = work["Low"].to_numpy(dtype=float)
    closes = work["Close"].to_numpy(dtype=float)
    vols = work["Volume"].to_numpy(dtype=float)

    close_s = work["Close"]
    ema10 = close_s.ewm(span=10, adjust=False).mean().to_numpy(dtype=float)
    ema20 = close_s.ewm(span=20, adjust=False).mean().to_numpy(dtype=float)
    sma50 = close_s.rolling(50).mean().to_numpy(dtype=float)
    sma150 = close_s.rolling(150).mean().to_numpy(dtype=float) if n >= 150 else np.full(n, np.nan)

    prev_close = close_s.shift(1)
    tr = pd.concat(
        [
            work["High"] - work["Low"],
            (work["High"] - prev_close).abs(),
            (work["Low"] - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    atr14 = tr.rolling(14).mean().to_numpy(dtype=float)
    avg_vol_20_prior = work["Volume"].shift(1).rolling(20).mean().to_numpy(dtype=float)

    start_idx = 60 if n < 170 else 150
    next_allowed_idx = start_idx
    trades: list[dict[str, Any]] = []

    i = start_idx
    while i < n - 3:
        if i < next_allowed_idx:
            i += 1
            continue

        c = closes[i]
        o = opens[i]
        h = highs[i]
        l = lows[i]
        v = vols[i]
        a14 = atr14[i]
        av20 = avg_vol_20_prior[i]
        s50 = sma50[i]
        s150 = sma150[i]

        if not (math.isfinite(a14) and a14 > 0 and math.isfinite(av20) and av20 > 0 and math.isfinite(s50)):
            i += 1
            continue

        # Stage-2 check: Close > SMA50 > SMA150 (graceful SMA50 fallback if stock < 150 bars old at bar i)
        if math.isfinite(s150):
            stage2_ok = c > s50 > s150
        else:
            stage2_ok = c > s50
        if not stage2_ok:
            i += 1
            continue

        # Breakout above prior 20D/60D pivot + >=1.3x AvgVol20 + Close Range >= 60%
        pivot_20 = float(np.max(highs[max(0, i - 20) : i]))
        pivot_60 = float(np.max(highs[max(0, i - 60) : i]))
        close_rng = ((c - l) / (h - l)) if h > l else 1.0
        vol_ok = v >= 1.3 * av20
        green_ok = c > o

        if not (green_ok and close_rng >= 0.60 and vol_ok and (c > pivot_20 or c > pivot_60)):
            i += 1
            continue

        entry_pivot = pivot_60 if c > pivot_60 else pivot_20
        entry_price = c
        raw_sl = entry_price - 2.0 * a14
        cap_sl = entry_price * (1.0 - MAX_RISK_CAP)
        hard_sl = max(raw_sl, cap_sl)
        risk_per_share = entry_price - hard_sl
        if risk_per_share <= 0:
            i += 1
            continue

        risk_pct = risk_per_share / entry_price
        t1_price = entry_price + 2.0 * risk_per_share
        t3_price = entry_price + 3.0 * risk_per_share

        t1_hit = False
        t1_exit_price = 0.0
        reached_3r = False
        min_low_during = entry_price
        snake_flag = False
        exit_price = closes[min(n - 1, i + MAX_HOLD_BARS)]
        exit_reason = "MAX_HOLD"
        exit_idx = min(n - 1, i + MAX_HOLD_BARS)

        end_j = min(n - 1, i + MAX_HOLD_BARS)
        for j in range(i + 1, end_j + 1):
            min_low_during = min(min_low_during, lows[j])
            active_sl = entry_price if t1_hit else hard_sl

            # Track <= 3-session closed below entry pivot (fakeout tendency)
            if j <= i + 3 and closes[j] < entry_pivot:
                snake_flag = True

            # 1. Gap down / intraday SL check
            if opens[j] <= active_sl:
                exit_price = opens[j]
                exit_idx = j
                exit_reason = "BE_SL" if t1_hit else "HARD_SL"
                if j <= i + 3 and not t1_hit:
                    snake_flag = True
                break
            if lows[j] <= active_sl:
                exit_price = active_sl
                exit_idx = j
                exit_reason = "BE_SL" if t1_hit else "HARD_SL"
                if j <= i + 3 and not t1_hit:
                    snake_flag = True
                break

            # 2. Target 1 (2.0R) partial book (50%) & move remainder SL to breakeven
            if not t1_hit and highs[j] >= t1_price:
                t1_hit = True
                t1_exit_price = max(opens[j], t1_price)

            if highs[j] >= t3_price or closes[j] >= t3_price:
                reached_3r = True

            # 3. Trailing Exit: close below EMA20 (or EMA10 once >= 3R)
            trail_level = ema10[j] if reached_3r else ema20[j]
            if math.isfinite(trail_level) and closes[j] < trail_level:
                exit_price = closes[j]
                exit_idx = j
                exit_reason = "TRAIL_10E" if reached_3r else "TRAIL_20E"
                break

            # 4. Max hold / end of series
            if j == end_j:
                exit_price = closes[j]
                exit_idx = j
                exit_reason = "MAX_HOLD" if (j == i + MAX_HOLD_BARS) else "EOD_MARK"
                break

        if t1_hit:
            gross_ret = 0.5 * ((t1_exit_price - entry_price) / entry_price) + 0.5 * (
                (exit_price - entry_price) / entry_price
            )
        else:
            gross_ret = (exit_price - entry_price) / entry_price

        net_ret = gross_ret - ROUND_TRIP_FRICTION
        net_r = net_ret / risk_pct
        mae_atr = max(0.0, (entry_price - min_low_during) / a14)
        is_bull = nifty_regime_map.get(dates[i])

        trades.append(
            {
                "entry_date": dates[i],
                "exit_date": dates[exit_idx],
                "entry_price": round(entry_price, 2),
                "pivot": round(entry_pivot, 2),
                "hard_sl": round(hard_sl, 2),
                "exit_price": round(exit_price, 2),
                "exit_reason": exit_reason,
                "t1_hit": t1_hit,
                "net_pct": round(net_ret * 100.0, 2),
                "net_r": round(net_r, 3),
                "mae_atr": round(mae_atr, 2),
                "snake": snake_flag,
                "nifty_bull": is_bull,
            }
        )

        next_allowed_idx = max(exit_idx + 1, i + COOLDOWN_BARS)
        i = next_allowed_idx

    total = len(trades)
    if total == 0:
        return {
            **base_na,
            "bars": n,
            "dna_tag": "SELECTIVE",
            "dna_summary": f"{symbol}: 0 Stage-2 breakout triggers in {n} bars.",
        }

    wins_list = [t for t in trades if t["net_r"] > 0]
    losses_list = [t for t in trades if t["net_r"] <= 0]
    win_rate = round((len(wins_list) / total) * 100.0, 1)

    snake_count = sum(1 for t in trades if t["snake"])
    snake_rate = round((snake_count / total) * 100.0, 1)

    gross_win_r = sum(t["net_r"] for t in wins_list)
    gross_loss_r = abs(sum(t["net_r"] for t in losses_list))
    if gross_loss_r > 0:
        profit_factor = round(gross_win_r / gross_loss_r, 2)
    else:
        profit_factor = 99.9 if gross_win_r > 0 else 0.0

    avg_r = round(sum(t["net_r"] for t in trades) / total, 2)
    winner_maes = [t["mae_atr"] for t in wins_list]
    median_mae_atr = round(float(statistics.median(winner_maes)), 2) if winner_maes else None

    bull_list = [t for t in trades if t["nifty_bull"] is True]
    bear_list = [t for t in trades if t["nifty_bull"] is False]

    def _reg_stats(sub: list[dict[str, Any]]) -> tuple[int, Optional[float], Optional[float]]:
        if not sub:
            return 0, None, None
        wr = round((sum(1 for t in sub if t["net_r"] > 0) / len(sub)) * 100.0, 1)
        ar = round(sum(t["net_r"] for t in sub) / len(sub), 2)
        return len(sub), wr, ar

    bull_n, bull_wr, bull_ar = _reg_stats(bull_list)
    bear_n, bear_wr, bear_ar = _reg_stats(bear_list)

    if snake_rate >= 55.0 or (profit_factor < 1.0 and total >= 4):
        dna_tag = "HIGH-SNAKE"
    elif total >= 3 and snake_rate <= 35.0 and profit_factor >= 1.5:
        dna_tag = "CLEAN RUNNER"
    else:
        dna_tag = "SELECTIVE"

    pf_s = f"{profit_factor:.2f}" if profit_factor < 99.0 else "INF"
    mae_s = f"{median_mae_atr:.2f} ATR" if median_mae_atr is not None else "N/A"
    bull_s = f"Bull {bull_wr:.0f}%/{bull_ar:+.2f}R (n={bull_n})" if bull_n > 0 else "Bull N/A"
    bear_s = f"Bear {bear_wr:.0f}%/{bear_ar:+.2f}R (n={bear_n})" if bear_n > 0 else "Bear N/A"

    dna_summary = (
        f"[{dna_tag}] {total} trades | WR {win_rate:.1f}% | Snake {snake_rate:.1f}% | "
        f"PF {pf_s} | Avg {avg_r:+.2f}R | Med MAE {mae_s} | {bull_s} vs {bear_s}"
    )

    return {
        "symbol": symbol,
        "bars": n,
        "total_trades": total,
        "wins": len(wins_list),
        "losses": len(losses_list),
        "win_rate_pct": win_rate,
        "snake_count": snake_count,
        "snake_rate_pct": snake_rate,
        "profit_factor": profit_factor,
        "avg_r": avg_r,
        "median_mae_atr": median_mae_atr,
        "bull_trades": bull_n,
        "bull_win_rate_pct": bull_wr,
        "bull_avg_r": bull_ar,
        "bear_trades": bear_n,
        "bear_win_rate_pct": bear_wr,
        "bear_avg_r": bear_ar,
        "dna_tag": dna_tag,
        "dna_summary": dna_summary,
        "trades": trades,
    }


def simulate_stocks(
    symbols: list[str],
    db_path: Path | str = DEFAULT_CACHE_DB,
    force_refresh: bool = False,
) -> dict[str, dict[str, Any]]:
    """Run 3-year historical simulation for multiple NSE symbols in one batch fetch."""
    clean_syms = [_norm_sim_symbol(s) for s in symbols if str(s).strip()]
    if not clean_syms:
        return {}
    ohlcv_map = fetch_3y_ohlcv_cached(clean_syms, db_path=db_path, force_refresh=force_refresh)
    nifty_regime = _build_nifty_regime_lookup(ohlcv_map.get(NIFTY_TICKER, pd.DataFrame()))
    return {
        sym: _simulate_from_df(sym, ohlcv_map.get(sym, pd.DataFrame()), nifty_regime)
        for sym in clean_syms
    }


def simulate_stock(
    symbol: str,
    db_path: Path | str = DEFAULT_CACHE_DB,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Run 3-year historical simulation + Snake Score for a single NSE symbol."""
    clean_sym = _norm_sim_symbol(symbol)
    res_map = simulate_stocks([clean_sym], db_path=db_path, force_refresh=force_refresh)
    return res_map[clean_sym]


def format_sim_telegram_html(sim: dict[str, Any]) -> str:
    """Format a compact HTML card for Telegram /sim <SYMBOL> replies."""
    import html

    sym = html.escape(str(sim.get("symbol") or ""))
    tag = html.escape(str(sim.get("dna_tag") or "N/A"))
    total = int(sim.get("total_trades") or 0)
    bars = int(sim.get("bars") or 0)

    if total == 0:
        return (
            f"🧬 <b>3Y Stock DNA: {sym}</b> [{tag}]\n"
            f"Bars: {bars} | Triggers: 0 (no Stage-2 breakout setups matched in window)."
        )

    tag_icon = "🟢" if sim["dna_tag"] == "CLEAN RUNNER" else ("🐍" if sim["dna_tag"] == "HIGH-SNAKE" else "🟡")
    pf = sim.get("profit_factor")
    pf_s = f"{pf:.2f}" if (pf is not None and pf < 99.0) else ("INF" if pf is not None else "N/A")
    mae_s = f"{sim['median_mae_atr']:.2f} ATR" if sim.get("median_mae_atr") is not None else "N/A"

    bull_n = int(sim.get("bull_trades") or 0)
    bear_n = int(sim.get("bear_trades") or 0)
    bull_s = (
        f"WR {sim['bull_win_rate_pct']:.0f}% | {sim['bull_avg_r']:+.2f}R (n={bull_n})"
        if bull_n > 0
        else "No trades"
    )
    bear_s = (
        f"WR {sim['bear_win_rate_pct']:.0f}% | {sim['bear_avg_r']:+.2f}R (n={bear_n})"
        if bear_n > 0
        else "No trades"
    )

    lines = [
        f"{tag_icon} <b>3Y Stock DNA: {sym} — [{tag}]</b>",
        f"Trades: <b>{total}</b> ({bars} bars) | Win Rate: <b>{sim['win_rate_pct']:.1f}%</b> | Snake Rate: <b>{sim['snake_rate_pct']:.1f}%</b>",
        f"Profit Factor: <b>{pf_s}</b> | Expectancy: <b>{sim['avg_r']:+.2f}R</b> | Winner MAE: <b>{mae_s}</b>",
        f"• Bull Nifty (&gt;50S): {bull_s}",
        f"• Bear/Chop (&lt;50S): {bear_s}",
        "<i>Assumes 20D/60D Stage-2 breakout, 2x ATR SL (cap 8.5%), 50% @ 2R + EMA20/10 trail, 0.70% friction.</i>",
    ]
    return "\n".join(lines)


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

    parser = argparse.ArgumentParser(description="Phase 3C: 3-Year Historical Stock Simulator & Snake Score")
    parser.add_argument("symbols", nargs="+", help="NSE symbols to simulate (e.g. MCX LENSKART KMEW)")
    parser.add_argument("--refresh", action="store_true", help="Force refresh 3Y yfinance cache.")
    parser.add_argument("--db-path", type=Path, default=DEFAULT_CACHE_DB)
    args = parser.parse_args()

    results = simulate_stocks(args.symbols, db_path=args.db_path, force_refresh=args.refresh)

    print(
        f"{'Symbol':<12} {'DNA Tag':<14} {'Bars':>4} {'N':>3} {'WR%':>6} {'Snake%':>7} "
        f"{'PF':>5} {'AvgR':>7} {'MedMAE':>8} {'Bull (>50S)':<18} {'Bear (<50S)':<18}"
    )
    print("-" * 118)
    for sym in [normalize_symbol(s) for s in args.symbols]:
        r = results[sym]
        wr_s = f"{r['win_rate_pct']:.1f}%" if r["win_rate_pct"] is not None else "N/A"
        sn_s = f"{r['snake_rate_pct']:.1f}%" if r["snake_rate_pct"] is not None else "N/A"
        pf_val = r["profit_factor"]
        pf_s = f"{pf_val:.2f}" if (pf_val is not None and pf_val < 99.0) else ("INF" if pf_val is not None else "N/A")
        ar_s = f"{r['avg_r']:+.2f}R" if r["avg_r"] is not None else "N/A"
        mae_s = f"{r['median_mae_atr']:.2f}ATR" if r["median_mae_atr"] is not None else "N/A"
        bull_s = (
            f"{r['bull_win_rate_pct']:.0f}%/{r['bull_avg_r']:+.2f}R(n={r['bull_trades']})"
            if r["bull_trades"] > 0
            else "N/A"
        )
        bear_s = (
            f"{r['bear_win_rate_pct']:.0f}%/{r['bear_avg_r']:+.2f}R(n={r['bear_trades']})"
            if r["bear_trades"] > 0
            else "N/A"
        )
        print(
            f"{sym:<12} {r['dna_tag']:<14} {r['bars']:>4} {r['total_trades']:>3} {wr_s:>6} {sn_s:>7} "
            f"{pf_s:>5} {ar_s:>7} {mae_s:>8} {bull_s:<18} {bear_s:<18}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
