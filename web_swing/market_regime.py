"""Market Regime Traffic Light using yfinance indices, India VIX, and NSE breadth."""

from __future__ import annotations

import math
from datetime import date, timedelta
from typing import Any, Optional

import pandas as pd
import yfinance as yf


def _extract_series(df: pd.DataFrame, field: str, ticker: str) -> pd.Series:
    """Safely extract a 1D numeric Series from yfinance output (flat or MultiIndex)."""
    if df is None or df.empty:
        return pd.Series(dtype=float)

    if isinstance(df.columns, pd.MultiIndex):
        if field in df.columns.get_level_values(0):
            sub = df[field]
            if isinstance(sub, pd.DataFrame):
                if ticker in sub.columns:
                    return pd.to_numeric(sub[ticker], errors="coerce").dropna()
                return pd.to_numeric(sub.iloc[:, 0], errors="coerce").dropna()
            return pd.to_numeric(sub, errors="coerce").dropna()
        if ticker in df.columns.get_level_values(0):
            sub = df[ticker]
            if isinstance(sub, pd.DataFrame) and field in sub.columns:
                return pd.to_numeric(sub[field], errors="coerce").dropna()
    elif field in df.columns:
        return pd.to_numeric(df[field], errors="coerce").dropna()

    return pd.Series(dtype=float)


def _compute_index_metrics(ticker: str, label: str) -> dict[str, Any]:
    """Download 6mo daily bars via yfinance and compute Close, 20 EMA, 50 SMA."""
    info: dict[str, Any] = {
        "ticker": ticker,
        "label": label,
        "close": None,
        "chg_pct": None,
        "ema_20": None,
        "sma_50": None,
        "above_20ema": None,
        "above_50sma": None,
        "ok": False,
    }
    try:
        df = yf.download(ticker, period="6mo", interval="1d", progress=False, auto_adjust=False)
        close_s = _extract_series(df, "Close", ticker)
        if len(close_s) < 2:
            return info

        latest = float(close_s.iloc[-1])
        prev = float(close_s.iloc[-2])
        ema20 = float(close_s.ewm(span=20, adjust=False).mean().iloc[-1])
        sma50 = float(close_s.rolling(50).mean().iloc[-1]) if len(close_s) >= 50 else None

        info.update(
            {
                "close": latest,
                "chg_pct": ((latest - prev) / prev) * 100.0 if prev else None,
                "ema_20": ema20,
                "sma_50": sma50,
                "above_20ema": latest > ema20,
                "above_50sma": (latest > sma50) if sma50 is not None and not math.isnan(sma50) else None,
                "ok": True,
            }
        )
    except Exception:
        pass
    return info


def _fetch_vix(nse_client: Any = None) -> dict[str, Any]:
    """Fetch India VIX via yfinance (^INDIAVIX) with NSE historical VIX fallback."""
    vix_info = _compute_index_metrics("^INDIAVIX", "India VIX")
    if vix_info["ok"] and vix_info["close"] is not None:
        return vix_info

    if nse_client is not None:
        try:
            d = date.today()
            rows = nse_client.nse.fetch_historical_vix_data(
                from_date=d - timedelta(days=10), to_date=d
            )
            if rows:
                latest_row = rows[0]
                val = float(latest_row.get("EOD_CLOSE_INDEX_VAL"))
                chg = float(latest_row.get("VIX_PERC_CHG") or 0.0)
                vix_info.update({"close": val, "chg_pct": chg, "ok": True})
        except Exception:
            pass
    return vix_info


def _fetch_breadth(bhav_df: pd.DataFrame, nse_client: Any = None) -> dict[str, Any]:
    """Fetch NSE advance/decline breadth with EQ bhavcopy fallback."""
    breadth: dict[str, Any] = {
        "source": "Unavailable",
        "advances": 0,
        "declines": 0,
        "unchanged": 0,
        "ratio": None,
        "eq_advances": 0,
        "eq_declines": 0,
        "eq_ratio": None,
    }

    # Always compute Cash EQ breadth from bhavcopy as reliable baseline
    if not bhav_df.empty and {"SERIES", "CLOSE_PRICE", "PREV_CLOSE"}.issubset(bhav_df.columns):
        eq = bhav_df[bhav_df["SERIES"] == "EQ"]
        valid = eq.dropna(subset=["CLOSE_PRICE", "PREV_CLOSE"])
        eq_adv = int((valid["CLOSE_PRICE"] > valid["PREV_CLOSE"]).sum())
        eq_dec = int((valid["CLOSE_PRICE"] < valid["PREV_CLOSE"]).sum())
        breadth["eq_advances"] = eq_adv
        breadth["eq_declines"] = eq_dec
        breadth["eq_ratio"] = (eq_adv / eq_dec) if eq_dec > 0 else None

    if nse_client is not None:
        for idx_name in ("NIFTY 500", "NIFTY 50"):
            try:
                ad = nse_client.nse.advance_decline(idx_name) or {}
                adv = int(float(ad.get("advances") or 0))
                dec = int(float(ad.get("declines") or 0))
                unch = int(float(ad.get("unchanged") or 0))
                if adv + dec > 0:
                    breadth.update(
                        {
                            "source": idx_name,
                            "advances": adv,
                            "declines": dec,
                            "unchanged": unch,
                            "ratio": (adv / dec) if dec > 0 else float(adv),
                        }
                    )
                    return breadth
            except Exception:
                continue

    # Fallback to Cash EQ breadth
    if breadth["eq_advances"] + breadth["eq_declines"] > 0:
        breadth.update(
            {
                "source": "NSE Cash EQ",
                "advances": breadth["eq_advances"],
                "declines": breadth["eq_declines"],
                "ratio": breadth["eq_ratio"],
            }
        )
    return breadth


def compute_market_regime(bhav_df: pd.DataFrame, nse_client: Any = None) -> dict[str, Any]:
    """Compute Market Regime Traffic Light (GREEN / YELLOW / RED)."""
    nifty = _compute_index_metrics("^NSEI", "Nifty 50")
    vix = _fetch_vix(nse_client)
    midcap = _compute_index_metrics("NIFTYMIDCAP150.NS", "Nifty Midcap 150")
    if not midcap["ok"]:
        midcap = _compute_index_metrics("^NSEMDCP50", "Nifty Midcap 50")
    smallcap = _compute_index_metrics("NIFTYSMLCAP250.NS", "Nifty Smallcap 250")

    # Fallback spot info from nse.list_indices() if Yahoo index fails
    if (not midcap["ok"] or not smallcap["ok"]) and nse_client is not None:
        try:
            idx_rows = (nse_client.nse.list_indices() or {}).get("data") or []
            idx_map = {str(r.get("index") or "").upper(): r for r in idx_rows}
            if not midcap["ok"] and "NIFTY MIDCAP 150" in idx_map:
                row = idx_map["NIFTY MIDCAP 150"]
                midcap.update(
                    {
                        "close": float(row.get("last")),
                        "chg_pct": float(row.get("percentChange") or 0.0),
                        "ok": True,
                    }
                )
            if not smallcap["ok"] and "NIFTY SMALLCAP 250" in idx_map:
                row = idx_map["NIFTY SMALLCAP 250"]
                smallcap.update(
                    {
                        "close": float(row.get("last")),
                        "chg_pct": float(row.get("percentChange") or 0.0),
                        "ok": True,
                    }
                )
        except Exception:
            pass

    breadth = _fetch_breadth(bhav_df, nse_client=nse_client)

    nifty_above_20e = nifty.get("above_20ema")
    nifty_above_50s = nifty.get("above_50sma")
    vix_val = vix.get("close")
    ratio = breadth.get("ratio")
    mid_above_50 = midcap.get("above_50sma")
    sml_above_50 = smallcap.get("above_50sma")

    reasons: list[str] = []

    is_red = False
    if vix_val is not None and vix_val > 22.0:
        is_red = True
        reasons.append(f"India VIX elevated ({vix_val:.2f} > 22)")
    if nifty_above_50s is False and ratio is not None and ratio < 0.8:
        is_red = True
        reasons.append(f"Nifty < 50 SMA & weak breadth ({ratio:.2f} < 0.80)")

    broad_healthy = (ratio is not None and ratio >= 1.0) or bool(mid_above_50 and sml_above_50)
    is_green = (
        (not is_red)
        and bool(nifty_above_20e and nifty_above_50s)
        and broad_healthy
        and (vix_val is None or vix_val < 18.0)
    )

    if is_red:
        regime = "RED"
        status_label = "RED (Cash / Defensive)"
        sizing_guidance = "Defensive posture: avoid fresh breakouts, hold cash, tighten trailing stops."
    elif is_green:
        regime = "GREEN"
        status_label = "GREEN (Full Size)"
        sizing_guidance = "Confirmed uptrend: standard position sizing on A+ Stage-2 triggers."
        reasons.append("Nifty > 20 EMA & 50 SMA, healthy breadth/broad market, VIX < 18")
    else:
        regime = "YELLOW"
        status_label = "YELLOW (Half Size / Selective)"
        sizing_guidance = "Mixed tape: cut size 50%, demand tight VCP/Pocket pivots & high RS leaders only."
        if nifty_above_20e is False and nifty_above_50s is True:
            reasons.append("Nifty below 20 EMA but holding 50 SMA")
        elif nifty_above_50s is False:
            reasons.append("Nifty below 50 SMA")
        if vix_val is not None and 18.0 <= vix_val <= 22.0:
            reasons.append(f"VIX caution zone ({vix_val:.2f})")
        if ratio is not None and ratio < 1.0:
            reasons.append(f"Breadth soft ({breadth['source']} A/D {ratio:.2f})")
        if mid_above_50 is False or sml_above_50 is False:
            reasons.append("Mid/Smallcap lagging 50 SMA")
        if not reasons:
            reasons.append("Mixed trend / breadth signals")

    return {
        "regime": regime,
        "status_label": status_label,
        "sizing_guidance": sizing_guidance,
        "reasons": reasons,
        "nifty": nifty,
        "vix": vix,
        "midcap": midcap,
        "smallcap": smallcap,
        "breadth": breadth,
    }
