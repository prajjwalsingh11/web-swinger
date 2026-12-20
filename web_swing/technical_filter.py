"""Auto-technical extension filter using 1Y yfinance OHLCV per AGENTS.md Gate 1 & 4."""

from __future__ import annotations

import math
from typing import Any, Optional

import pandas as pd
import yfinance as yf


def _extract_ticker_df(raw: pd.DataFrame, yf_ticker: str) -> pd.DataFrame:
    """Extract a clean single-ticker OHLCV DataFrame from yfinance batch output."""
    if raw is None or raw.empty:
        return pd.DataFrame()

    if isinstance(raw.columns, pd.MultiIndex):
        lvl0 = raw.columns.get_level_values(0)
        lvl1 = raw.columns.get_level_values(1)
        if yf_ticker in lvl0:
            sub = raw[yf_ticker].copy()
        elif yf_ticker in lvl1:
            sub = raw.xs(yf_ticker, axis=1, level=1).copy()
        else:
            return pd.DataFrame()
    else:
        sub = raw.copy()

    sub.columns = [str(c).strip() for c in sub.columns]
    needed = {"High", "Low", "Close"}
    if not needed.issubset(sub.columns):
        return pd.DataFrame()

    sub = sub.dropna(subset=["Close", "High", "Low"])
    return sub


def _compute_metrics_for_df(symbol: str, df: pd.DataFrame) -> dict[str, Any]:
    na_result: dict[str, Any] = {
        "symbol": symbol,
        "tech_status": "DATA_NA",
        "close_yf": None,
        "ema_10": None,
        "ema_20": None,
        "sma_50": None,
        "sma_150": None,
        "sma_200": None,
        "ema10": None,
        "ema20": None,
        "sma50": None,
        "sma150": None,
        "sma200": None,
        "sma_200_rising": None,
        "stage2_ok": "NO",
        "from_52w_hi_pct": None,
        "dist_20ema_pct": None,
        "dist_50sma_pct": None,
        "atr_14": None,
        "atr_14_pct": None,
        "pivot_high_60d": None,
        "dist_pivot_pct": None,
        "sl_1_5x_atr": None,
        "sl_2_0x_atr": None,
        "avg_vol_20d": None,
        "vol_20d_ratio": None,
        "close_range_pct": None,
        "rsi14": None,
        "pullback_zone": "N/A",
    }

    if df.empty or len(df) < 50:
        return na_result

    close_s = pd.to_numeric(df["Close"], errors="coerce")
    high_s = pd.to_numeric(df["High"], errors="coerce")
    low_s = pd.to_numeric(df["Low"], errors="coerce")

    valid_mask = close_s.notna() & high_s.notna() & low_s.notna()
    close_s = close_s[valid_mask]
    high_s = high_s[valid_mask]
    low_s = low_s[valid_mask]

    if len(close_s) < 50:
        return na_result

    latest_close = float(close_s.iloc[-1])
    ema_10 = float(close_s.ewm(span=10, adjust=False).mean().iloc[-1])
    ema_20 = float(close_s.ewm(span=20, adjust=False).mean().iloc[-1])
    sma_50 = float(close_s.rolling(50).mean().iloc[-1])
    sma_150 = float(close_s.rolling(150).mean().iloc[-1]) if len(close_s) >= 150 else None
    sma_200_series = close_s.rolling(200).mean() if len(close_s) >= 200 else None
    sma_200 = float(sma_200_series.iloc[-1]) if sma_200_series is not None else None
    sma_200_rising: Optional[bool] = None
    if sma_200_series is not None and len(sma_200_series.dropna()) >= 21:
        prev_200 = float(sma_200_series.iloc[-21])
        if not math.isnan(prev_200) and sma_200 is not None:
            sma_200_rising = sma_200 > prev_200

    # ATR(14)
    prev_close = close_s.shift(1)
    tr = pd.concat(
        [
            high_s - low_s,
            (high_s - prev_close).abs(),
            (low_s - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    atr_14 = float(tr.rolling(14).mean().iloc[-1])
    atr_14_pct = (atr_14 / latest_close) * 100.0 if latest_close > 0 else None

    dist_20ema_pct = ((latest_close - ema_20) / ema_20) * 100.0 if ema_20 > 0 else None
    dist_50sma_pct = ((latest_close - sma_50) / sma_50) * 100.0 if sma_50 > 0 else None

    pivot_high_60d = float(high_s.tail(60).max())
    dist_pivot_pct = (
        ((latest_close - pivot_high_60d) / pivot_high_60d) * 100.0 if pivot_high_60d > 0 else None
    )

    sl_1_5x = latest_close - (1.5 * atr_14)
    sl_2_0x = latest_close - (2.0 * atr_14)

    high_252d = float(high_s.tail(252).max())
    from_52w_hi_pct = (
        ((latest_close - high_252d) / high_252d) * 100.0 if high_252d > 0 else None
    )

    latest_high = float(high_s.iloc[-1])
    latest_low = float(low_s.iloc[-1])
    if latest_high == latest_low:
        close_range_pct = 100.0
    else:
        close_range_pct = ((latest_close - latest_low) / (latest_high - latest_low)) * 100.0
        close_range_pct = max(0.0, min(100.0, close_range_pct))

    # 14-period Wilder RSI
    rsi14: Optional[float] = None
    delta = close_s.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_gain = gain.ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean()
    last_ag = float(avg_gain.iloc[-1])
    last_al = float(avg_loss.iloc[-1])
    if not math.isnan(last_ag) and not math.isnan(last_al):
        if last_al == 0.0:
            rsi14 = 100.0 if last_ag > 0 else 50.0
        else:
            rs_val = last_ag / last_al
            rsi14 = 100.0 - (100.0 / (1.0 + rs_val))

    stage2_ok = (
        "YES"
        if (
            sma_150 is not None
            and sma_200 is not None
            and sma_200_rising is True
            and latest_close > sma_50 > sma_150 > sma_200
        )
        else "NO"
    )

    avg_vol_20d: Optional[int] = None
    vol_20d_ratio: Optional[float] = None
    if "Volume" in df.columns:
        vol_s = pd.to_numeric(df.loc[valid_mask, "Volume"], errors="coerce").dropna()
        if not vol_s.empty:
            avg_vol_20d_f = float(vol_s.tail(20).mean())
            avg_vol_20d = int(round(avg_vol_20d_f))
            latest_vol = float(vol_s.iloc[-1])
            if avg_vol_20d_f > 0:
                vol_20d_ratio = latest_vol / avg_vol_20d_f

    pb_low = min(ema_10, ema_20)
    pb_high = max(ema_10, ema_20)
    pullback_zone = f"₹{pb_low:.2f}-₹{pb_high:.2f}"

    if latest_close < sma_50:
        tech_status = "BELOW_50SMA"
    elif (dist_50sma_pct is not None and dist_50sma_pct > 15.0) or (
        dist_20ema_pct is not None and dist_20ema_pct > 8.0
    ):
        tech_status = "EXTENDED"
    else:
        tech_status = "ACTIONABLE"

    return {
        "symbol": symbol,
        "tech_status": tech_status,
        "close_yf": latest_close,
        "ema_10": ema_10,
        "ema_20": ema_20,
        "sma_50": sma_50,
        "sma_150": sma_150,
        "sma_200": sma_200,
        "ema10": ema_10,
        "ema20": ema_20,
        "sma50": sma_50,
        "sma150": sma_150,
        "sma200": sma_200,
        "sma_200_rising": sma_200_rising,
        "stage2_ok": stage2_ok,
        "from_52w_hi_pct": from_52w_hi_pct,
        "dist_20ema_pct": dist_20ema_pct,
        "dist_50sma_pct": dist_50sma_pct,
        "atr_14": atr_14,
        "atr_14_pct": atr_14_pct,
        "pivot_high_60d": pivot_high_60d,
        "dist_pivot_pct": dist_pivot_pct,
        "sl_1_5x_atr": sl_1_5x,
        "sl_2_0x_atr": sl_2_0x,
        "avg_vol_20d": avg_vol_20d,
        "vol_20d_ratio": vol_20d_ratio,
        "close_range_pct": close_range_pct,
        "rsi14": rsi14,
        "pullback_zone": pullback_zone,
    }


def evaluate_technical_extensions(symbols: list[str]) -> dict[str, dict[str, Any]]:
    """Batch-download 1Y daily OHLCV for NSE symbols and classify extension/SL metrics."""
    clean_symbols = sorted({str(s).strip().upper() for s in symbols if str(s).strip()})
    if not clean_symbols:
        return {}

    yf_tickers = [f"{s}.NS" for s in clean_symbols]
    try:
        raw = yf.download(
            tickers=yf_tickers,
            period="1y",
            interval="1d",
            group_by="ticker",
            auto_adjust=False,
            threads=True,
            progress=False,
        )
    except Exception:
        raw = pd.DataFrame()

    results: dict[str, dict[str, Any]] = {}
    for sym, yf_t in zip(clean_symbols, yf_tickers):
        try:
            sub_df = _extract_ticker_df(raw, yf_t)
            results[sym] = _compute_metrics_for_df(sym, sub_df)
        except Exception:
            results[sym] = _compute_metrics_for_df(sym, pd.DataFrame())
    return results
