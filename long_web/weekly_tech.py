"""Weekly Stage-2 Entry Gates, Base Counter, O'Neil Climax Top & Dual Exit Engine."""

from __future__ import annotations

from typing import Any, Optional

import numpy as np
import pandas as pd

from . import data_collector as dc
from .sector_macro import compute_mansfield_rs


def resample_weekly(daily_df: pd.DataFrame) -> pd.DataFrame:
    """Resample daily OHLCV DataFrame into W-FRI weekly bars."""
    if daily_df is None or daily_df.empty:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
    w = daily_df.resample("W-FRI").agg(
        {
            "open": "first",
            "high": "max",
            "low": "min",
            "close": "last",
            "volume": "sum",
        }
    )
    return w.dropna(subset=["close"])


def _atr(df: pd.DataFrame, period: int) -> pd.Series:
    prev_close = df["close"].shift(1)
    tr = pd.concat(
        [
            df["high"] - df["low"],
            (df["high"] - prev_close).abs(),
            (df["low"] - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    return tr.rolling(period, min_periods=max(5, period // 2)).mean()


def compute_rs_percentiles(ohlcv_db_path: str, bench_w: pd.Series) -> dict[str, float]:
    """Compute cross-sectional Mansfield RS percentile rank (0–100) across ohlcv_cache.db."""
    syms = dc.load_all_ohlcv_symbols(ohlcv_db_path)
    raw_scores: dict[str, float] = {}
    for sym in syms:
        try:
            df = dc.load_ohlcv_df(ohlcv_db_path, sym)
            if len(df) < 120:
                continue
            w = resample_weekly(df)
            mrs, _ = compute_mansfield_rs(w["close"], bench_w, 52)
            if mrs is not None:
                raw_scores[sym] = mrs
        except Exception:
            continue
    if not raw_scores:
        return {}
    s = pd.Series(raw_scores)
    ranks = s.rank(pct=True) * 100.0
    return {k: round(float(v), 1) for k, v in ranks.items()}


def _count_bases(w: pd.DataFrame) -> int:
    """Heuristic Stage-2 base counter: counts distinct >=3W consolidations (>=8% depth) above 40W SMA."""
    if len(w) < 20:
        return 1
    sma40 = w["close"].rolling(min(40, len(w)), min_periods=15).mean()
    bases = 0
    in_base = False
    base_len = 0
    peak = float(w["high"].iloc[0])
    for i in range(1, len(w)):
        c = float(w["close"].iloc[i])
        h = float(w["high"].iloc[i])
        l = float(w["low"].iloc[i])
        s40 = sma40.iloc[i]
        if np.isnan(s40) or c < float(s40) * 0.95:
            # Reset base count on deep Stage-4 breakdown
            bases = 0
            in_base = False
            base_len = 0
            peak = h
            continue
        if h >= peak * 1.03:
            if in_base and base_len >= 3:
                bases += 1
            in_base = False
            base_len = 0
            peak = h
        elif l <= peak * 0.92:
            in_base = True
            base_len += 1
        elif in_base:
            base_len += 1
    if in_base and base_len >= 3:
        bases += 1
    return max(1, bases)


def _detect_climax_top(w: pd.DataFrame, cfg: dict[str, Any]) -> dict[str, Any]:
    """O'Neil Climax Top Detector: Cond A (>=18W run & >=1.85x 40W SMA) + >=2 of B-F."""
    wcfg = cfg.get("weekly_tech", {})
    if len(w) < 42:
        return {"climax_flag": False, "cond_a": False, "triggers": []}

    c = w["close"]
    h = w["high"]
    l = w["low"]
    o = w["open"]
    v = w["volume"]
    sma40 = c.rolling(40).mean()
    ext_40w = float(c.iloc[-1]) / float(sma40.iloc[-1]) if float(sma40.iloc[-1]) > 0 else 1.0

    # Run length: weeks since last close <= 1.05 * 40W SMA
    run_weeks = 0
    for i in range(len(w) - 1, -1, -1):
        if np.isnan(sma40.iloc[i]) or float(c.iloc[i]) <= float(sma40.iloc[i]) * 1.05:
            break
        run_weeks += 1

    cond_a = run_weeks >= int(wcfg.get("climax_min_run_weeks", 18)) and ext_40w >= float(wcfg.get("climax_min_ext_40w", 1.85))
    triggers: list[str] = []

    # B: Parabolic weekly surge (>=15% in 1W or >=30% in 3W)
    ret_1w = ((float(c.iloc[-1]) / float(c.iloc[-2])) - 1.0) * 100.0 if float(c.iloc[-2]) > 0 else 0.0
    ret_3w = ((float(c.iloc[-1]) / float(c.iloc[-4])) - 1.0) * 100.0 if (len(c) >= 4 and float(c.iloc[-4]) > 0) else 0.0
    if ret_1w >= 15.0 or ret_3w >= 30.0:
        triggers.append(f"B_PARABOLIC(1W={ret_1w:+.1f}%,3W={ret_3w:+.1f}%)")

    # C: Widest weekly spread in >=10 weeks
    spreads = (h - l)
    if float(spreads.iloc[-1]) >= float(spreads.iloc[-11:-1].max()) * 1.0:
        triggers.append("C_WIDEST_SPREAD_10W")

    # D: Exhaustion gap-up reversal (opened above prior high, closed in lower half)
    rng = float(h.iloc[-1] - l.iloc[-1])
    pos = ((float(c.iloc[-1]) - float(l.iloc[-1])) / rng) if rng > 0 else 0.5
    if float(o.iloc[-1]) > float(h.iloc[-2]) and pos < 0.5:
        triggers.append("D_EXHAUSTION_GAP_REVERSAL")

    # E: 7-of-8 up weekly closes streak
    up_8 = int((c.diff().tail(8) > 0).sum())
    if up_8 >= 7:
        triggers.append(f"E_UP_STREAK({up_8}/8W)")

    # F: Heavy churning / climax volume (>=2.0x 10W avg)
    v10 = float(v.iloc[-11:-1].mean()) if len(v) >= 12 else float(v.mean())
    if v10 > 0 and float(v.iloc[-1]) >= 2.0 * v10:
        triggers.append(f"F_CLIMAX_VOL({float(v.iloc[-1])/v10:.1f}x)")

    return {
        "climax_flag": bool(cond_a and len(triggers) >= 2),
        "cond_a": cond_a,
        "run_weeks": run_weeks,
        "ext_40w": round(ext_40w, 2),
        "triggers": triggers,
    }


def evaluate_weekly_tech(
    daily_df: pd.DataFrame,
    meta: dict[str, Any],
    aux: dict[str, Any],
    bench_w: pd.Series,
    rs_pct: Optional[float],
    regime_bullish: bool,
    primary_track: str,
    cfg: dict[str, Any],
) -> dict[str, Any]:
    """Evaluate all 7 Weekly Stage-2 Entry Gates, Base Count, Climax Top & Dual Exit flags."""
    wcfg = cfg.get("weekly_tech", {})
    w = resample_weekly(daily_df)
    if len(w) < 15:
        return {
            "weekly_stage2_pass": False,
            "gates_passed": 0,
            "gates": {},
            "climax": {"climax_flag": False, "triggers": []},
            "exit_signal": "INSUFFICIENT_DATA",
            "base_count": 1,
            "rs_pct": rs_pct,
        }

    c = w["close"]
    h = w["high"]
    l = w["low"]
    v = w["volume"]
    last_c = float(c.iloc[-1])

    sma10 = c.rolling(10).mean()
    sma20 = c.rolling(20).mean()
    sma30 = c.rolling(30).mean()
    sma40 = c.rolling(40).mean()

    s10 = float(sma10.iloc[-1]) if not np.isnan(sma10.iloc[-1]) else None
    s20 = float(sma20.iloc[-1]) if not np.isnan(sma20.iloc[-1]) else None
    s30 = float(sma30.iloc[-1]) if len(w) >= 30 and not np.isnan(sma30.iloc[-1]) else None
    s40 = float(sma40.iloc[-1]) if len(w) >= 40 and not np.isnan(sma40.iloc[-1]) else None

    # Gate 1: Stage-2 MA Stack (Track B <40W old uses Close > 10W > 20W)
    if len(w) < 40:
        g1 = bool(s10 and s20 and last_c > s10 > s20)
    else:
        s30_rising = bool(len(w) >= 34 and not np.isnan(sma30.iloc[-5]) and float(sma30.iloc[-1]) > float(sma30.iloc[-5]))
        s40_rising = bool(len(w) >= 44 and not np.isnan(sma40.iloc[-5]) and float(sma40.iloc[-1]) >= float(sma40.iloc[-5]))
        g1 = bool(s10 and s30 and s40 and last_c > s10 > s30 > s40 and s30_rising and s40_rising)

    # Gate 2: >=30% above 52W low, within 15% of 52W high, clearing 8–26W base high
    w52 = w.tail(52)
    low_52 = float(w52["low"].min())
    high_52 = float(w52["high"].max())
    above_low_pct = ((last_c / low_52) - 1.0) * 100.0 if low_52 > 0 else 0.0
    below_high_pct = ((high_52 - last_c) / high_52) * 100.0 if high_52 > 0 else 100.0
    pivot_slice = w["high"].iloc[-27:-1] if len(w) >= 27 else w["high"].iloc[:-1]
    base_pivot = float(pivot_slice.tail(26).max()) if not pivot_slice.empty else high_52
    g2 = (
        above_low_pct >= float(wcfg.get("min_above_52w_low_pct", 30.0))
        and below_high_pct <= float(wcfg.get("max_below_52w_high_pct", 15.0))
        and last_c >= base_pivot * 0.995
    )

    # Gate 3: Anti-Chasing (<=5% above pivot AND Close/30W_SMA <= 1.25)
    ext_pivot_pct = ((last_c / base_pivot) - 1.0) * 100.0 if base_pivot > 0 else 0.0
    close_to_30w = (last_c / s30) if (s30 and s30 > 0) else (last_c / s20 if (s20 and s20 > 0) else 1.0)
    g3 = (
        ext_pivot_pct <= float(wcfg.get("max_above_pivot_pct", 5.0))
        and close_to_30w <= float(wcfg.get("max_close_to_30w_sma", 1.25))
    )

    # Gate 4: VCP (ATR10/ATR50 <= 0.75 OR 3W range <= 12% with drying volume)
    atr10 = float(_atr(w, 10).iloc[-1]) if len(w) >= 12 else None
    atr50 = float(_atr(w, min(50, len(w))).iloc[-1]) if len(w) >= 20 else None
    atr_ratio = (atr10 / atr50) if (atr10 and atr50 and atr50 > 0) else None
    w3 = w.tail(4).iloc[:-1] if len(w) >= 5 else w.tail(3)
    rng_3w_pct = (((float(w3["high"].max()) - float(w3["low"].min())) / float(w3["close"].mean())) * 100.0) if (not w3.empty and float(w3["close"].mean()) > 0) else 99.0
    vol10_avg = float(v.iloc[-11:-1].mean()) if len(v) >= 12 else float(v.mean())
    vol_dry = float(w3["volume"].mean()) < vol10_avg if vol10_avg > 0 else False
    g4 = bool(
        (atr_ratio is not None and atr_ratio <= float(wcfg.get("vcp_atr_ratio_max", 0.75)))
        or (rng_3w_pct <= float(wcfg.get("vcp_3w_range_max_pct", 12.0)) and vol_dry)
    )

    # Gate 5: Weekly Breakout Vol >=1.5x 10W avg + Deliv >=45% (35% F&O) + Top 35% close
    vol_ratio = (float(v.iloc[-1]) / vol10_avg) if vol10_avg > 0 else 1.0
    is_fno = bool((aux.get("nse_meta") or {}).get("is_fno"))
    deliv_req = float(wcfg.get("breakout_deliv_fno_pct", 35.0) if is_fno else wcfg.get("breakout_deliv_cash_pct", 45.0))
    deliv_now = meta.get("avg_deliv_20d")
    w_rng = float(h.iloc[-1] - l.iloc[-1])
    close_pos_from_top_pct = (((float(h.iloc[-1]) - last_c) / w_rng) * 100.0) if w_rng > 0 else 0.0
    g5 = bool(
        vol_ratio >= float(wcfg.get("breakout_vol_mult", 1.5))
        and (deliv_now is None or float(deliv_now) >= deliv_req)
        and close_pos_from_top_pct <= float(wcfg.get("breakout_top_close_pct", 35.0))
    )

    # Gate 6: Weekly Mansfield RS > 0 + RS Percentile Rank >= 80
    mrs_now, mrs_4w = compute_mansfield_rs(c, bench_w, 52)
    g6 = bool(
        mrs_now is not None
        and mrs_now > 0
        and (rs_pct is None or rs_pct >= float(wcfg.get("min_rs_percentile", 80.0)))
    )

    # Gate 7: Base Count (1-2=100%, 3-4=75%, 5+=block) + Nifty 500 > 40W SMA regime
    base_count = _count_bases(w)
    base_mult = 1.0 if base_count <= 2 else (0.75 if base_count <= 4 else 0.0)
    g7 = bool(base_count <= 4 and regime_bullish)

    gates = {
        "G1_stage2_stack": g1,
        "G2_52w_pivot": g2,
        "G3_anti_chase": g3,
        "G4_vcp": g4,
        "G5_vol_deliv_close": g5,
        "G6_mrs_rs_rank": g6,
        "G7_base_regime": g7,
    }
    gates_passed = sum(1 for val in gates.values() if val)
    weekly_stage2_pass = all(gates.values())

    # Climax Top Detector
    climax = _detect_climax_top(w, cfg)

    # Dual-Horizon Exit Signals
    exit_signal = "HOLD"
    if primary_track in ("A", "B", "C") and len(w) >= 32:
        if float(c.iloc[-1]) < float(sma30.iloc[-1]) and float(c.iloc[-2]) < float(sma30.iloc[-2]):
            exit_signal = "EXIT_30W_2WK_BREACH"
    elif primary_track == "D" and len(w) >= 43:
        if (
            float(c.iloc[-1]) < float(sma40.iloc[-1])
            and float(c.iloc[-2]) < float(sma40.iloc[-2])
            and float(c.iloc[-3]) < float(sma40.iloc[-3])
        ):
            exit_signal = "EXIT_40W_3WK_BREACH"

    return {
        "weekly_stage2_pass": weekly_stage2_pass,
        "gates_passed": gates_passed,
        "gates": gates,
        "climax": climax,
        "exit_signal": exit_signal,
        "base_count": base_count,
        "base_size_mult": base_mult,
        "regime_bullish": regime_bullish,
        "last_close": round(last_c, 2),
        "sma_10w": round(s10, 2) if s10 else None,
        "sma_30w": round(s30, 2) if s30 else None,
        "sma_40w": round(s40, 2) if s40 else None,
        "pivot": round(base_pivot, 2),
        "above_52w_low_pct": round(above_low_pct, 1),
        "below_52w_high_pct": round(below_high_pct, 1),
        "close_to_30w": round(close_to_30w, 2),
        "ext_pivot_pct": round(ext_pivot_pct, 1),
        "atr_ratio": round(atr_ratio, 2) if atr_ratio is not None else None,
        "rng_3w_pct": round(rng_3w_pct, 1),
        "vol_ratio": round(vol_ratio, 2),
        "mrs": mrs_now,
        "mrs_4w": mrs_4w,
        "rs_pct": rs_pct,
    }
