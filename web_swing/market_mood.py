"""Live intraday market mood & sector group gate via NSE indices with yfinance fallback."""

from __future__ import annotations

import math
import time
from pathlib import Path
from typing import Any, Optional

import pandas as pd
import yfinance as yf
from nse import NSE, RetryConfig

# Map sector names/keywords (lowercase substrings) -> (NSE index name, yfinance fallback ticker)
SECTOR_INDEX_RULES: list[tuple[tuple[str, ...], str, str]] = [
    (("capital market", "stock brok", "exchange", "wealth", "amc", "asset manage"), "NIFTY CAPITAL MARKETS", "^CNXFIN"),
    (("psu bank", "public bank"), "NIFTY PSU BANK", "^CNXPSUBANK"),
    (("financial", "bank", "nbfc", "insurance", "fintech", "housing finance"), "NIFTY FINANCIAL SERVICES", "^CNXFIN"),
    (("it ", "it-", "information tech", "software", "tech"), "NIFTY IT", "^CNXIT"),
    (("pharma", "health", "hospital", "diagnostic", "biotech"), "NIFTY PHARMA", "^CNXPHARMA"),
    (("auto", "tyre", "electric vehicle", "mobility"), "NIFTY AUTO", "^CNXAUTO"),
    (("metal", "steel", "alumin", "copper", "zinc", "mining"), "NIFTY METAL", "^CNXMETAL"),
    (("energy", "oil", "gas", "petro", "power", "coal", "utility", "renewable"), "NIFTY ENERGY", "^CNXENERGY"),
    (("infra", "capital good", "engineer", "construct", "cement", "railway", "defence", "defense", "logistics", "port"), "NIFTY INFRASTRUCTURE", "^CNXINFRA"),
    (("fmcg", "consumer", "food", "beverage", "retail", "apparel", "personal care"), "NIFTY FMCG", "^CNXFMCG"),
    (("realty", "real estate", "housing"), "NIFTY REALTY", "^CNXREALTY"),
]

_MOOD_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}


def resolve_sector_index(sector_name: str) -> tuple[str, str]:
    """Resolve an NSE industry/sector label to (NSE Index Name, Yahoo fallback ticker)."""
    sec_norm = f" {str(sector_name or '').strip().lower()} "
    for keywords, nse_idx, yf_tick in SECTOR_INDEX_RULES:
        if any(kw in sec_norm for kw in keywords):
            return nse_idx, yf_tick
    return "NIFTY 50", "^NSEI"


def _to_float(val: Any) -> Optional[float]:
    if val is None:
        return None
    try:
        num = float(val)
        return num if math.isfinite(num) else None
    except (TypeError, ValueError):
        return None


def _yf_pct_change(ticker: str) -> tuple[Optional[float], Optional[float]]:
    """Return (latest_close, pct_change_vs_prev_close) via yfinance."""
    try:
        df = yf.download(
            ticker,
            period="5d",
            interval="1d",
            progress=False,
            auto_adjust=False,
            multi_level_index=False,
        )
        if df is None or df.empty or "Close" not in df.columns:
            return None, None
        closes = pd.to_numeric(df["Close"], errors="coerce").dropna()
        if len(closes) < 2:
            if len(closes) == 1:
                return float(closes.iloc[-1]), None
            return None, None
        latest = float(closes.iloc[-1])
        prev = float(closes.iloc[-2])
        chg = ((latest - prev) / prev) * 100.0 if prev > 0 else None
        return latest, chg
    except Exception:
        return None, None


def classify_mood(
    nifty_chg_pct: Optional[float],
    vix_chg_pct: Optional[float],
    ad_ratio: Optional[float],
) -> str:
    """Classify market mood deterministically into RISK_OFF, CAUTIOUS, or BULLISH."""
    if (
        (nifty_chg_pct is not None and nifty_chg_pct <= -0.75)
        or (vix_chg_pct is not None and vix_chg_pct >= 6.0)
        or (ad_ratio is not None and ad_ratio < 0.55)
    ):
        return "RISK_OFF"

    if (
        (nifty_chg_pct is not None and nifty_chg_pct <= -0.35)
        or (vix_chg_pct is not None and vix_chg_pct >= 3.5)
        or (ad_ratio is not None and ad_ratio < 0.80)
    ):
        return "CAUTIOUS"

    return "BULLISH"


def fetch_market_mood(
    raw_dir: Path | str = Path("data/raw"),
    ttl_seconds: int = 60,
    force_refresh: bool = False,
    simulated_mood: Optional[str] = None,
) -> dict[str, Any]:
    """Fetch live Nifty 50, India VIX, NSE A/D ratio, and NSE sector index changes."""
    now_ts = time.time()
    cached = _MOOD_CACHE.get("data")
    if (
        not force_refresh
        and cached is not None
        and (now_ts - float(_MOOD_CACHE.get("ts") or 0.0)) <= ttl_seconds
    ):
        data = dict(cached)
        if simulated_mood:
            data["mood_state"] = simulated_mood.strip().upper()
            data["simulated"] = True
        return data

    indices_map: dict[str, dict[str, Optional[float]]] = {}
    advances: Optional[int] = None
    declines: Optional[int] = None
    ad_ratio: Optional[float] = None
    source = "nse"

    nse_client: Optional[NSE] = None
    try:
        nse_client = NSE(
            download_folder=Path(raw_dir),
            retry_config=RetryConfig(total=1, max_backoff_wait=2),
            timeout=6,
        )
        nse_client.__enter__()

        idx_payload = nse_client.list_indices() or {}
        if isinstance(idx_payload, dict):
            for row in idx_payload.get("data") or []:
                if not isinstance(row, dict):
                    continue
                name = str(row.get("index") or row.get("indexSymbol") or "").strip().upper()
                if not name:
                    continue
                indices_map[name] = {
                    "last": _to_float(row.get("last")),
                    "chg_pct": _to_float(row.get("percentChange")),
                }
            top_adv = _to_float(idx_payload.get("advances"))
            top_dec = _to_float(idx_payload.get("declines"))
            if top_adv is not None and top_dec is not None and (top_adv + top_dec) > 0:
                advances = int(top_adv)
                declines = int(top_dec)
                ad_ratio = round(advances / declines, 2) if declines > 0 else float(advances)

        try:
            ad_payload = nse_client.advance_decline("NIFTY 500") or {}
            a500 = _to_float(ad_payload.get("advances"))
            d500 = _to_float(ad_payload.get("declines"))
            if a500 is not None and d500 is not None and (a500 + d500) > 0:
                advances = int(a500)
                declines = int(d500)
                ad_ratio = round(advances / declines, 2) if declines > 0 else float(advances)
        except Exception:
            pass
    except Exception:
        source = "yfinance"
    finally:
        if nse_client is not None:
            try:
                nse_client.__exit__(None, None, None)
            except Exception:
                pass

    nifty_row = indices_map.get("NIFTY 50") or {}
    nifty_close = nifty_row.get("last")
    nifty_chg = nifty_row.get("chg_pct")
    if nifty_close is None or nifty_chg is None:
        yf_c, yf_p = _yf_pct_change("^NSEI")
        nifty_close = nifty_close if nifty_close is not None else yf_c
        nifty_chg = nifty_chg if nifty_chg is not None else yf_p
        if source == "nse":
            source = "nse+yfinance"

    vix_row = indices_map.get("INDIA VIX") or {}
    vix_close = vix_row.get("last")
    vix_chg = vix_row.get("chg_pct")
    if vix_close is None or vix_chg is None:
        yf_vc, yf_vp = _yf_pct_change("^INDIAVIX")
        vix_close = vix_close if vix_close is not None else yf_vc
        vix_chg = vix_chg if vix_chg is not None else yf_vp

    mood_state = classify_mood(nifty_chg, vix_chg, ad_ratio)
    result: dict[str, Any] = {
        "source": source,
        "nifty_close": nifty_close,
        "nifty_chg_pct": nifty_chg,
        "vix_level": vix_close,
        "vix_chg_pct": vix_chg,
        "advances": advances,
        "declines": declines,
        "ad_ratio": ad_ratio,
        "mood_state": mood_state,
        "indices_map": indices_map,
        "simulated": False,
    }

    _MOOD_CACHE["ts"] = now_ts
    _MOOD_CACHE["data"] = dict(result)

    if simulated_mood:
        result["mood_state"] = simulated_mood.strip().upper()
        result["simulated"] = True

    return result


def get_sector_change(sector_name: str, mood_data: dict[str, Any]) -> tuple[str, Optional[float]]:
    """Return (index_name, intraday_chg_pct) for a stock's sector."""
    nse_idx, yf_tick = resolve_sector_index(sector_name)
    indices_map: dict[str, dict[str, Optional[float]]] = mood_data.get("indices_map") or {}

    row = indices_map.get(nse_idx.upper())
    if row and row.get("chg_pct") is not None:
        return nse_idx, row["chg_pct"]

    if nse_idx == "NIFTY CAPITAL MARKETS":
        fin_row = indices_map.get("NIFTY FINANCIAL SERVICES")
        if fin_row and fin_row.get("chg_pct") is not None:
            return "NIFTY FINANCIAL SERVICES", fin_row["chg_pct"]

    _, yf_chg = _yf_pct_change(yf_tick)
    if yf_chg is not None:
        indices_map[nse_idx.upper()] = {"last": None, "chg_pct": yf_chg}
        return nse_idx, yf_chg

    if mood_data.get("nifty_chg_pct") is not None:
        return "NIFTY 50", mood_data["nifty_chg_pct"]
    return nse_idx, None


def format_mood_compact(mood_data: dict[str, Any]) -> str:
    """Render concise single-line Market Mood summary for logs and Telegram."""
    n_chg = mood_data.get("nifty_chg_pct")
    n_str = f"{n_chg:+.2f}%" if n_chg is not None else "N/A"
    vix = mood_data.get("vix_level")
    vix_chg = mood_data.get("vix_chg_pct")
    if vix is not None and vix_chg is not None:
        v_str = f"{vix:.2f} ({vix_chg:+.1f}%)"
    elif vix is not None:
        v_str = f"{vix:.2f}"
    else:
        v_str = "N/A"
    ad = mood_data.get("ad_ratio")
    ad_str = f"{ad:.2f}" if ad is not None else "N/A"
    sim_tag = " [SIM]" if mood_data.get("simulated") else ""
    return f"Nifty {n_str} | VIX {v_str} | A/D {ad_str} | {mood_data.get('mood_state', 'UNKNOWN')}{sim_tag}"
