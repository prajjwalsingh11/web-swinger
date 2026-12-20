"""Native zero-touch multi-strategy EOD scanner over local incremental OHLCV cache."""

from __future__ import annotations

import argparse
import math
import sys
from datetime import date
from pathlib import Path
from typing import Any, Callable, Optional

import numpy as np
import pandas as pd

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from web_swing.gate1_filter import (
    build_bhavcopy_lookup,
    build_priceband_lookup,
    evaluate_gate1,
)
from web_swing.ohlcv_cache import (
    DEFAULT_CACHE_DB,
    NIFTY_TICKER,
    find_latest_local_bhavcopy,
    find_latest_local_priceband,
    load_cached_ohlcv,
    load_local_etf_symbols,
    sync_ohlcv_cache,
)

SETUP_TAGS_ORDER = (
    "RADAR-RS",
    "SW-VCP",
    "SW-DARVAS",
    "SW-NOSUPPLY",
    "SW-POCKET",
    "SW-MAUR",
    "SW-BREAKOUT",
    "SW-EP",
)
BOOSTER_TAGS_ORDER = ("RSNHBP", "TIGHT3")

SETUP_WEIGHTS = {
    "SW-BREAKOUT": 3,
    "SW-POCKET": 3,
    "SW-EP": 3,
    "SW-VCP": 2,
    "SW-DARVAS": 2,
    "SW-MAUR": 2,
    "SW-NOSUPPLY": 2,
    "RADAR-RS": 1,
    "RSNHBP": 1,
    "TIGHT3": 1,
}


def compute_rs_universe(
    ohlcv_map: dict[str, pd.DataFrame],
    nifty_df: pd.DataFrame,
) -> tuple[dict[str, float], dict[str, bool]]:
    """Compute weighted Relative Strength percentile rank (0-100) and RSNHBP flag vs ^NSEI."""
    if nifty_df is None or nifty_df.empty:
        return {}, {}

    nifty_close = nifty_df[["Date", "Close"]].rename(columns={"Close": "NiftyClose"}).copy()
    nifty_close["NiftyClose"] = pd.to_numeric(nifty_close["NiftyClose"], errors="coerce")
    nifty_close = nifty_close.dropna(subset=["NiftyClose"])
    nifty_close = nifty_close[nifty_close["NiftyClose"] > 0]
    if nifty_close.empty:
        return {}, {}

    nifty_map = dict(zip(nifty_close["Date"], nifty_close["NiftyClose"]))

    raw_rs_map: dict[str, float] = {}
    rsnhbp_map: dict[str, bool] = {}

    windows = ((63, 0.40), (126, 0.20), (189, 0.20), (252, 0.20))

    for sym, df in ohlcv_map.items():
        if sym == NIFTY_TICKER or df is None or df.empty:
            continue
        dates = df["Date"].tolist()
        closes = pd.to_numeric(df["Close"], errors="coerce").to_numpy(dtype=float)
        highs = pd.to_numeric(df["High"], errors="coerce").to_numpy(dtype=float)
        n_bars = len(closes)
        if n_bars < 64:
            continue

        nifty_vals = np.array([nifty_map.get(d, np.nan) for d in dates], dtype=float)
        valid = np.isfinite(closes) & (closes > 0) & np.isfinite(nifty_vals) & (nifty_vals > 0)
        if int(valid.sum()) < 64:
            continue

        ratio = closes[valid] / nifty_vals[valid]
        m_len = len(ratio)

        # Weighted RS return over 3M, 6M, 9M, 12M
        total_w = 0.0
        weighted_sum = 0.0
        for lookback, weight in windows:
            if m_len > lookback and ratio[-1 - lookback] > 0:
                ret = (ratio[-1] / ratio[-1 - lookback]) - 1.0
                weighted_sum += weight * ret
                total_w += weight

        if total_w > 0:
            raw_rs_map[sym] = weighted_sum / total_w

        # RSNHBP: Close/Nifty50 ratio hit 60D high today while price is 1-8% below 60D pivot
        if m_len >= 61 and n_bars >= 61:
            prior_rs_max = float(np.max(ratio[-61:-1]))
            rs_new_high = ratio[-1] > prior_rs_max * 0.9999 and ratio[-1] >= prior_rs_max
            pivot_60d = float(np.nanmax(highs[-61:-1]))
            cur_close = float(closes[-1])
            if pivot_60d > 0 and rs_new_high:
                dist_below = (pivot_60d - cur_close) / pivot_60d
                rsnhbp_map[sym] = 0.01 <= dist_below <= 0.08
            else:
                rsnhbp_map[sym] = False

    if not raw_rs_map:
        return {}, rsnhbp_map

    sorted_syms = sorted(raw_rs_map.items(), key=lambda item: item[1])
    total = len(sorted_syms)
    rs_percentiles: dict[str, float] = {}
    if total == 1:
        rs_percentiles[sorted_syms[0][0]] = 100.0
    else:
        for idx, (sym, _) in enumerate(sorted_syms):
            rs_percentiles[sym] = round((idx / (total - 1)) * 100.0, 2)

    return rs_percentiles, rsnhbp_map


def scan_symbol(
    symbol: str,
    df: pd.DataFrame,
    rs_score: Optional[float],
    rsnhbp: bool,
    deliv_pct: Optional[float],
) -> Optional[dict[str, Any]]:
    """Evaluate Minervini 8-Point Trend Template, 8 setup tags, and boosters for one symbol."""
    if df is None or df.empty or len(df) < 60:
        return None

    open_s = pd.to_numeric(df["Open"], errors="coerce")
    high_s = pd.to_numeric(df["High"], errors="coerce")
    low_s = pd.to_numeric(df["Low"], errors="coerce")
    close_s = pd.to_numeric(df["Close"], errors="coerce")
    vol_s = pd.to_numeric(df["Volume"], errors="coerce").fillna(0.0)

    valid = open_s.notna() & high_s.notna() & low_s.notna() & close_s.notna() & (close_s > 0)
    open_s = open_s[valid].reset_index(drop=True)
    high_s = high_s[valid].reset_index(drop=True)
    low_s = low_s[valid].reset_index(drop=True)
    close_s = close_s[valid].reset_index(drop=True)
    vol_s = vol_s[valid].reset_index(drop=True)

    n = len(close_s)
    if n < 60:
        return None

    c = float(close_s.iloc[-1])
    o = float(open_s.iloc[-1])
    h = float(high_s.iloc[-1])
    l = float(low_s.iloc[-1])
    v = float(vol_s.iloc[-1])
    prev_c = float(close_s.iloc[-2])

    close_range = ((c - l) / (h - l)) if h > l else 1.0
    close_range = max(0.0, min(1.0, close_range))
    green_candle = c > o

    ema10_s = close_s.ewm(span=10, adjust=False).mean()
    ema20_s = close_s.ewm(span=20, adjust=False).mean()
    sma50_s = close_s.rolling(50).mean()
    sma150_s = close_s.rolling(150).mean() if n >= 150 else None
    sma200_s = close_s.rolling(200).mean() if n >= 200 else None

    ema10 = float(ema10_s.iloc[-1])
    ema20 = float(ema20_s.iloc[-1])
    sma50 = float(sma50_s.iloc[-1])
    sma150 = float(sma150_s.iloc[-1]) if sma150_s is not None and not pd.isna(sma150_s.iloc[-1]) else None
    sma200 = float(sma200_s.iloc[-1]) if sma200_s is not None and not pd.isna(sma200_s.iloc[-1]) else None
    sma200_20ago = (
        float(sma200_s.iloc[-21])
        if sma200_s is not None and n >= 220 and not pd.isna(sma200_s.iloc[-21])
        else None
    )

    tr = pd.concat(
        [
            high_s - low_s,
            (high_s - close_s.shift(1)).abs(),
            (low_s - close_s.shift(1)).abs(),
        ],
        axis=1,
    ).max(axis=1)
    atr14 = float(tr.rolling(14).mean().iloc[-1])
    atr50 = float(tr.rolling(50).mean().iloc[-1]) if n >= 50 else None

    avg_vol_10 = float(vol_s.tail(10).mean())
    avg_vol_20 = float(vol_s.tail(20).mean())
    avg_vol_20_prior = float(vol_s.iloc[-21:-1].mean()) if n >= 21 else avg_vol_20
    avg_vol_50 = float(vol_s.tail(50).mean()) if n >= 50 else None

    win_252 = min(252, n)
    high_252 = float(high_s.tail(win_252).max())
    low_252 = float(low_s.tail(win_252).min())
    pivot_60 = float(high_s.iloc[-61:-1].max()) if n >= 61 else float(high_s.iloc[:-1].max())

    # Minervini 8-Point Trend Template
    trend_template = (
        n >= 220
        and sma150 is not None
        and sma200 is not None
        and sma200_20ago is not None
        and c > sma50 > sma150 > sma200
        and sma200 > sma200_20ago
        and c >= 1.30 * low_252
        and c >= 0.75 * high_252
        and (rs_score is not None and rs_score >= 75.0)
    )

    tags: list[str] = []
    notes: list[str] = []

    # 1. RADAR-RS
    if trend_template and (rs_score is not None and rs_score >= 85.0) and c >= 0.90 * high_252:
        tags.append("RADAR-RS")

    # 2. SW-VCP (True Progressive Minervini VCP)
    if trend_template and atr50 is not None and avg_vol_50 is not None and n >= 30:
        h10, l10 = float(high_s.tail(10).max()), float(low_s.tail(10).min())
        h21, l21 = float(high_s.tail(21).max()), float(low_s.tail(21).min())
        h30, l30 = float(high_s.tail(30).max()), float(low_s.tail(30).min())
        rng10 = ((h10 - l10) / h10) if h10 > 0 else 1.0
        rng21 = ((h21 - l21) / h21) if h21 > 0 else 1.0
        rng30 = ((h30 - l30) / h30) if h30 > 0 else 1.0
        if (
            atr14 < atr50
            and rng30 > 0
            and rng10 <= 0.65 * rng30
            and rng21 <= 0.14
            and avg_vol_10 < avg_vol_50
            and c >= 0.85 * high_252
        ):
            tags.append("SW-VCP")

    # 3. SW-DARVAS (Darvas Box / High-Tight Flag)
    if (
        trend_template
        and avg_vol_50 is not None
        and avg_vol_50 > 0
        and avg_vol_10 <= 0.85 * avg_vol_50
        and deliv_pct is not None
        and deliv_pct >= 30.0
    ):
        for box_len in (15, 10, 20):
            if n < box_len + 60:
                continue
            box_h = float(high_s.tail(box_len).max())
            box_l = float(low_s.tail(box_len).min())
            box_rng = ((box_h - box_l) / box_h) if box_h > 0 else 1.0
            if box_rng > 0.10 or box_h <= 0:
                continue
            prior_low = float(low_s.iloc[-(box_len + 60) : -box_len].min())
            prior_high = float(high_s.iloc[-(box_len + 60) : -box_len].max())
            prior_advance = ((prior_high / prior_low) - 1.0) if prior_low > 0 else 0.0
            box_start_c = float(close_s.iloc[-box_len])
            holding_ema20 = c > ema20 and float(close_s.tail(box_len).min()) >= float(ema20_s.tail(box_len).min()) * 0.98
            prior_avg_vol = float(vol_s.iloc[-(box_len + 30) : -box_len].mean())
            box_avg_vol = float(vol_s.tail(box_len).mean())
            drying_vol = prior_avg_vol > 0 and box_avg_vol < prior_avg_vol
            near_box_top = c >= 0.965 * box_h
            if (
                prior_advance >= 0.25
                and prior_low > 0
                and box_start_c >= 1.15 * prior_low
                and holding_ema20
                and drying_vol
                and near_box_top
            ):
                tags.append("SW-DARVAS")
                break

    # 4. SW-NOSUPPLY
    if trend_template and avg_vol_20 > 0:
        near_20e = abs(c - ema20) / ema20 <= 0.025 if ema20 > 0 else False
        near_50s = abs(c - sma50) / sma50 <= 0.025 if sma50 > 0 else False
        narrow_spread = (h - l) <= 0.80 * atr14
        low_vol = v <= 0.75 * avg_vol_20
        if (near_20e or near_50s) and c >= 0.99 * sma50 and narrow_spread and low_vol:
            tags.append("SW-NOSUPPLY")

    # 5. SW-POCKET
    if trend_template and avg_vol_20_prior > 0:
        near_10_20 = (
            c >= min(ema10, ema20) * 0.98
            and ((c - max(ema10, ema20)) / max(ema10, ema20) <= 0.05 if max(ema10, ema20) > 0 else False)
        )
        prior10_c = close_s.iloc[-11:-1].to_numpy(dtype=float)
        prior10_prev_c = close_s.iloc[-12:-2].to_numpy(dtype=float) if n >= 12 else close_s.iloc[-11:-1].to_numpy(dtype=float)
        prior10_v = vol_s.iloc[-11:-1].to_numpy(dtype=float)
        down_mask = prior10_c < prior10_prev_c
        max_down_vol = float(np.max(prior10_v[down_mask])) if np.any(down_mask) else 0.0
        deliv_ok = deliv_pct is not None and deliv_pct >= 30.0
        if (
            green_candle
            and close_range >= 0.60
            and near_10_20
            and v > max_down_vol
            and v >= 1.2 * avg_vol_20_prior
            and deliv_ok
        ):
            tags.append("SW-POCKET")

    # 6. SW-MAUR (2-day Moving Average Shakeout & Reclaim)
    if trend_template and avg_vol_20_prior > 0 and n >= 3:
        ema20_prev = float(ema20_s.iloc[-2])
        sma50_prev = float(sma50_s.iloc[-2])
        l_prev = float(low_s.iloc[-2])
        dipped = (l < ema20) or (l_prev < ema20_prev) or (l < sma50) or (l_prev < sma50_prev)
        reclaimed = c > ema20 and c > sma50 and c > prev_c and close_range >= 0.55
        if dipped and reclaimed and v >= 1.1 * avg_vol_20_prior:
            tags.append("SW-MAUR")

    # 7. SW-BREAKOUT
    if trend_template and avg_vol_20_prior > 0 and sma50 > 0:
        dist_50s = (c - sma50) / sma50
        deliv_ok = deliv_pct is not None and deliv_pct >= 30.0
        if (
            c > pivot_60
            and green_candle
            and close_range >= 0.60
            and v >= 1.5 * avg_vol_20_prior
            and dist_50s <= 0.15
            and deliv_ok
        ):
            tags.append("SW-BREAKOUT")

    # 8. SW-EP (Episodic Pivot — Institutional Re-Rating)
    if n >= 60 and avg_vol_20_prior > 0 and prev_c > 0:
        h40 = float(high_s.iloc[-41:-1].max())
        l40 = float(low_s.iloc[-41:-1].min())
        rng40 = ((h40 - l40) / h40) if h40 > 0 else 1.0
        day_chg = (c - prev_c) / prev_c
        gap_chg = (o - prev_c) / prev_c
        deliv_ok = deliv_pct is not None and deliv_pct >= 30.0
        if (
            rng40 <= 0.25
            and (day_chg >= 0.06 or (gap_chg >= 0.04 and c > prev_c))
            and v >= 3.0 * avg_vol_20_prior
            and close_range >= 0.65
            and deliv_ok
        ):
            tags.append("SW-EP")
            notes.append("CATALYST_CHECK_REQ")

    if not tags:
        return None

    # Boosters (never standalone buys — attached only when a setup tag fires)
    boosters: list[str] = []
    if rsnhbp:
        boosters.append("RSNHBP")

    c3_max = float(close_s.tail(3).max())
    c3_min = float(close_s.tail(3).min())
    if c3_max > 0 and ((c3_max - c3_min) / c3_max) <= 0.015:
        boosters.append("TIGHT3")

    vol_ratio = (v / avg_vol_20_prior) if avg_vol_20_prior > 0 else 0.0
    dist_50sma_pct = ((c - sma50) / sma50) * 100.0 if sma50 > 0 else None
    dist_pivot_pct = ((c - pivot_60) / pivot_60) * 100.0 if pivot_60 > 0 else None
    from_52w_hi_pct = ((c - high_252) / high_252) * 100.0 if high_252 > 0 else None
    rank_score = sum(SETUP_WEIGHTS.get(t, 1) for t in (tags + boosters))

    return {
        "symbol": symbol,
        "setup_tags": tags,
        "boosters": boosters,
        "notes": notes,
        "rs_score": rs_score,
        "trend_template": trend_template,
        "close": round(c, 2),
        "deliv_pct": deliv_pct,
        "vol_ratio_20d": round(vol_ratio, 2),
        "close_range_pct": round(close_range * 100.0, 1),
        "dist_50sma_pct": round(dist_50sma_pct, 2) if dist_50sma_pct is not None else None,
        "dist_pivot_pct": round(dist_pivot_pct, 2) if dist_pivot_pct is not None else None,
        "from_52w_hi_pct": round(from_52w_hi_pct, 2) if from_52w_hi_pct is not None else None,
        "atr14": round(atr14, 2),
        "rank_score": rank_score,
    }


def run_native_scan(
    bhav_df: Optional[pd.DataFrame] = None,
    trading_date: Optional[date] = None,
    pb_lookup: Optional[dict[str, dict[str, str]]] = None,
    etf_symbols: Optional[set[str]] = None,
    quote_fetcher: Optional[Callable[[str, str], dict[str, Any]]] = None,
    raw_dir: Path | str = Path("data/raw"),
    scans_dir: Path | str = Path("data/scans"),
    db_path: Path | str = DEFAULT_CACHE_DB,
    save_csv: bool = True,
) -> dict[str, Any]:
    """Sync OHLCV cache and run all 8 native setups + 2 boosters across the liquid universe."""
    if bhav_df is None or trading_date is None:
        bhav_df, trading_date, _ = find_latest_local_bhavcopy(raw_dir)
    if pb_lookup is None:
        pb_df = find_latest_local_priceband(raw_dir)
        pb_lookup = build_priceband_lookup(pb_df)
    if etf_symbols is None:
        etf_symbols = load_local_etf_symbols(raw_dir)

    bhav_lookup = build_bhavcopy_lookup(bhav_df)
    sync_stats = sync_ohlcv_cache(
        bhav_df=bhav_df,
        trading_date=trading_date,
        pb_lookup=pb_lookup,
        etf_symbols=etf_symbols,
        db_path=db_path,
    )

    liq_df: pd.DataFrame = sync_stats["universe_df"]
    universe_syms = liq_df["SYMBOL"].tolist()
    deliv_map: dict[str, Optional[float]] = {}
    for row in liq_df.itertuples(index=False):
        val = getattr(row, "DELIV_PER", None)
        deliv_map[str(row.SYMBOL)] = None if pd.isna(val) else float(val)

    ohlcv_map = load_cached_ohlcv(
        symbols=universe_syms + [NIFTY_TICKER],
        lookback_bars=300,
        db_path=db_path,
    )
    nifty_df = ohlcv_map.get(NIFTY_TICKER, pd.DataFrame())
    rs_scores, rsnhbp_map = compute_rs_universe(ohlcv_map, nifty_df)

    hits: list[dict[str, Any]] = []
    tag_counts: dict[str, int] = {t: 0 for t in SETUP_TAGS_ORDER + BOOSTER_TAGS_ORDER}

    for sym in universe_syms:
        df = ohlcv_map.get(sym)
        if df is None or df.empty:
            continue
        res = scan_symbol(
            symbol=sym,
            df=df,
            rs_score=rs_scores.get(sym),
            rsnhbp=bool(rsnhbp_map.get(sym, False)),
            deliv_pct=deliv_map.get(sym),
        )
        if res is None:
            continue
        hits.append(res)
        for t in res["setup_tags"]:
            tag_counts[t] = tag_counts.get(t, 0) + 1
        for b in res["boosters"]:
            tag_counts[b] = tag_counts.get(b, 0) + 1

    hits.sort(
        key=lambda x: (
            -x["rank_score"],
            -(x["rs_score"] if x["rs_score"] is not None else -1.0),
            -(x["deliv_pct"] if x["deliv_pct"] is not None else -1.0),
            x["symbol"],
        )
    )

    # Convert into Gate-1 audited scan_rows + scan_summaries compatible with web_digest.py
    quote_cache: dict[str, dict[str, Any]] = {}
    audited_rows: list[dict[str, Any]] = []
    by_tag_count: dict[str, int] = {t: 0 for t in SETUP_TAGS_ORDER + BOOSTER_TAGS_ORDER}

    for item in hits:
        sym = item["symbol"]
        q_meta = None
        if quote_fetcher is not None:
            if sym not in quote_cache:
                try:
                    quote_cache[sym] = quote_fetcher(sym, "EQ")
                except Exception:
                    quote_cache[sym] = {}
            q_meta = quote_cache[sym]

        all_item_tags = item["setup_tags"] + item["boosters"]
        for tag in all_item_tags:
            by_tag_count[tag] = by_tag_count.get(tag, 0) + 1
            ev_row = evaluate_gate1(
                symbol=sym,
                scan_tag=tag,
                bhav_lookup=bhav_lookup,
                pb_lookup=pb_lookup,
                quote_meta=q_meta,
            )
            ev_row["rs_score"] = item["rs_score"]
            ev_row["native_notes"] = item["notes"]
            audited_rows.append(ev_row)

    csv_name = f"native_scan_{trading_date:%Y-%m-%d}.csv"
    scan_summaries = [
        {
            "scan_tag": tag,
            "file": f"{csv_name} [native]",
            "count": by_tag_count[tag],
            "etfs_excluded": 0,
            "error": None,
        }
        for tag in SETUP_TAGS_ORDER + BOOSTER_TAGS_ORDER
        if by_tag_count[tag] > 0
    ]

    csv_path: Optional[Path] = None
    if save_csv:
        sdir = Path(scans_dir)
        sdir.mkdir(parents=True, exist_ok=True)
        csv_path = sdir / csv_name
        summary_records = []
        for item in hits:
            sym = item["symbol"]
            bhav = bhav_lookup.get(sym) or {}
            summary_records.append(
                {
                    "symbol": sym,
                    "trading_date": f"{trading_date:%Y-%m-%d}",
                    "setup_tags": ",".join(item["setup_tags"]),
                    "boosters": ",".join(item["boosters"]),
                    "rank_score": item["rank_score"],
                    "rs_score": item["rs_score"],
                    "close": item["close"],
                    "turnover_cr": round(float(bhav.get("TURNOVER_CR") or 0.0), 2),
                    "deliv_pct": item["deliv_pct"],
                    "vol_ratio_20d": item["vol_ratio_20d"],
                    "close_range_pct": item["close_range_pct"],
                    "dist_50sma_pct": item["dist_50sma_pct"],
                    "dist_pivot_pct": item["dist_pivot_pct"],
                    "from_52w_hi_pct": item["from_52w_hi_pct"],
                    "notes": ",".join(item["notes"]),
                }
            )
        pd.DataFrame(summary_records).to_csv(csv_path, index=False)

    return {
        "trading_date": trading_date,
        "sync_stats": sync_stats,
        "hits": hits,
        "tag_counts": tag_counts,
        "scan_rows": audited_rows,
        "scan_summaries": scan_summaries,
        "csv_path": csv_path,
    }


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

    parser = argparse.ArgumentParser(description="Phase 3C: Native Zero-Touch Multi-Strategy EOD Scanner")
    parser.add_argument("--dry-run", action="store_true", help="Run cache sync + native scan and print summary.")
    parser.add_argument("--raw-dir", type=Path, default=Path("data/raw"))
    parser.add_argument("--scans-dir", type=Path, default=Path("data/scans"))
    parser.add_argument("--db-path", type=Path, default=DEFAULT_CACHE_DB)
    parser.add_argument("--no-save", action="store_true", help="Do not write native_scan_YYYY-MM-DD.csv")
    args = parser.parse_args()

    print(f"[NATIVE SCAN] Syncing OHLCV cache ({args.db_path}) from latest bhavcopy...")
    res = run_native_scan(
        raw_dir=args.raw_dir,
        scans_dir=args.scans_dir,
        db_path=args.db_path,
        save_csv=not args.no_save,
    )
    sync_stats = res["sync_stats"]
    print(
        f"[NATIVE SCAN] Trading Date: {res['trading_date']:%Y-%m-%d} | "
        f"Liquid Universe: {sync_stats['universe_count']} | "
        f"Seeded 2Y: {sync_stats['seeded_count']} | "
        f"Appended: {sync_stats['appended_count']}"
    )
    print("\nSetup Tag Counts:")
    for tag in SETUP_TAGS_ORDER + BOOSTER_TAGS_ORDER:
        print(f"  - {tag:<12}: {res['tag_counts'].get(tag, 0)}")

    hits = res["hits"]
    # Print Top-10 non-RADAR-only action setups first, falling back to overall hits
    actionable_hits = [h for h in hits if any(t != "RADAR-RS" for t in h["setup_tags"])]
    top10 = (actionable_hits or hits)[:10]
    print(f"\nTop-{len(top10)} Candidates (out of {len(hits)} total hits, {len(actionable_hits)} actionable setup hits):")
    print(
        f"{'Symbol':<14} {'Score':>5} {'RS':>6} {'Close':>9} {'Deliv%':>7} {'VolX':>6} "
        f"{'50S%':>6} {'Tags & Boosters'}"
    )
    print("-" * 92)
    for h in top10:
        tags_str = ", ".join(h["setup_tags"] + h["boosters"])
        if h["notes"]:
            tags_str += f" [{','.join(h['notes'])}]"
        rs_s = f"{h['rs_score']:.1f}" if h["rs_score"] is not None else "N/A"
        deliv_s = f"{h['deliv_pct']:.1f}%" if h["deliv_pct"] is not None else "N/A"
        d50_s = f"{h['dist_50sma_pct']:+.1f}%" if h["dist_50sma_pct"] is not None else "N/A"
        print(
            f"{h['symbol']:<14} {h['rank_score']:>5} {rs_s:>6} {h['close']:>9.2f} {deliv_s:>7} "
            f"{h['vol_ratio_20d']:>5.2f}x {d50_s:>6} {tags_str}"
        )

    if res["csv_path"]:
        print(f"\nSaved audit CSV: {res['csv_path']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
