"""Post-9:30 AM IST live buy/sell watcher with Anti-Snake, Market Mood & Telegram Bot."""

from __future__ import annotations

import argparse
import html
import json
import math
import sys
import time as time_mod
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf
from nse import NSE, RetryConfig

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from web_swing.market_mood import fetch_market_mood, format_mood_compact, get_sector_change
from web_swing.notifier import load_secrets, send_telegram_message, send_telegram_photo
from web_swing.position_manager import (
    _to_float,
    load_active_alerts_file,
    load_open_positions_rows,
    load_risk_config,
    read_positions_table,
    write_positions_table,
)
from web_swing.telegram_commands import poll_telegram_commands

try:
    IST = ZoneInfo("Asia/Kolkata")
except Exception:
    IST = timezone(timedelta(hours=5, minutes=30))

MARKET_ALERT_START = time(9, 30)
PREMARKET_WAIT_START = time(8, 30)
MARKET_ALERT_END = time(15, 25)
EOD_TRAIL_START = time(15, 10)
EOD_TRAIL_END = time(15, 25)
SESSION_TOTAL_MINUTES = 375.0
ERROR_ALERT_COOLDOWN_SEC = 3600


def now_ist(simulate_time_str: Optional[str] = None) -> datetime:
    """Return current IST datetime, optionally overriding time-of-day (HH:MM) for tests."""
    cur = datetime.now(IST)
    if simulate_time_str:
        parts = simulate_time_str.strip().split(":")
        if len(parts) != 2:
            raise ValueError(f"Invalid --simulate-time '{simulate_time_str}', expected HH:MM.")
        hh, mm = int(parts[0]), int(parts[1])
        cur = cur.replace(hour=hh, minute=mm, second=0, microsecond=0)
    return cur


def load_holidays(holidays_path: Path | str) -> dict[str, str]:
    """Load YYYY-MM-DD -> holiday name mapping from config/nse_holidays.json."""
    path = Path(holidays_path)
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}

    holidays: dict[str, str] = {}
    items = raw.get("holidays") if isinstance(raw, dict) else raw
    if isinstance(items, list):
        for entry in items:
            if isinstance(entry, str) and entry.strip():
                holidays[entry.strip()] = "NSE Holiday"
            elif isinstance(entry, dict) and entry.get("date"):
                d_str = str(entry["date"]).strip()
                name = str(entry.get("name") or "NSE Holiday").strip()
                status = str(entry.get("status") or "").strip()
                holidays[d_str] = f"{name} ({status})" if status else name
    return holidays


def load_watcher_state(state_path: Path | str, today_str: str) -> dict[str, Any]:
    """Load today's watcher state, automatically resetting stale prior days."""
    fresh = {
        "HEARTBEAT_SENT": False,
        "MOOD_RISK_OFF_NOTIFIED": False,
        "consecutive_failures": 0,
        "error_alert_last_ts": 0.0,
        "alerts": {},
        "positions": {},
    }
    path = Path(state_path)
    if not path.exists():
        return {today_str: fresh}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get(today_str), dict):
            day_state = raw[today_str]
            for k, v in fresh.items():
                day_state.setdefault(k, v if not isinstance(v, dict) else {})
            return {today_str: day_state}
    except Exception:
        pass
    return {today_str: fresh}


def save_watcher_state(state_path: Path | str, state: dict[str, Any]) -> None:
    path = Path(state_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=2), encoding="utf-8")


def _pick_first_float(sources: list[dict[str, Any]], keys: tuple[str, ...]) -> Optional[float]:
    for src in sources:
        if not isinstance(src, dict):
            continue
        for key in keys:
            if key in src and src[key] is not None:
                val = _to_float(src[key])
                if val is not None:
                    return val
    return None


def _extract_nse_quote(symbol: str, payload: Any) -> Optional[dict[str, Any]]:
    """Extract normalized OHLC/LTP/volume defensively across NSE response structures."""
    if not isinstance(payload, dict) or not payload:
        return None

    nested = [
        payload,
        payload.get("orderBook") or {},
        payload.get("priceInfo") or {},
        (payload.get("priceInfo") or {}).get("intraDayHighLow") or {},
        payload.get("metaData") or {},
        payload.get("tradeInfo") or {},
        payload.get("preOpenMarket") or {},
        payload.get("securityWiseDP") or {},
    ]

    ltp = _pick_first_float(nested, ("ltp", "lastPrice", "close", "closePrice", "IEP"))
    if ltp is None or ltp <= 0:
        return None

    day_open = _pick_first_float(nested, ("open", "openPrice"))
    day_high = _pick_first_float(nested, ("dayHigh", "high", "max"))
    day_low = _pick_first_float(nested, ("dayLow", "low", "min"))
    prev_close = _pick_first_float(nested, ("prevClose", "previousClose", "pClose"))
    volume = _pick_first_float(nested, ("totalTradedVolume", "volume", "quantitytraded"))
    vwap = _pick_first_float(nested, ("vwap", "averagePrice", "finalCTSVWAP"))

    return {
        "symbol": symbol,
        "ltp": ltp,
        "open": day_open if (day_open and day_open > 0) else ltp,
        "day_high": day_high if (day_high and day_high > 0) else ltp,
        "day_low": day_low if (day_low and day_low > 0) else ltp,
        "prev_close": prev_close,
        "volume": volume if (volume is not None and volume >= 0) else None,
        "vwap": vwap if (vwap and vwap > 0) else None,
        "source": "nse",
    }


def _fetch_yf_intraday_quote(symbol: str) -> Optional[dict[str, Any]]:
    """Fallback intraday 5m/1m quote via yfinance."""
    from web_swing.bse_client import is_bse_symbol, to_yf_ticker
    yf_sym = to_yf_ticker(symbol)
    for interval in ("5m", "1m"):
        try:
            df = yf.download(
                yf_sym,
                period="5d",
                interval=interval,
                auto_adjust=False,
                progress=False,
                multi_level_index=False,
            )
            if df is None or df.empty:
                continue
            df.columns = [str(c).strip() for c in df.columns]
            if not {"Open", "High", "Low", "Close"}.issubset(df.columns):
                continue
            df = df.dropna(subset=["Close"])
            if df.empty:
                continue

            idx = pd.to_datetime(df.index, errors="coerce")
            if idx.tz is None:
                idx = idx.tz_localize("UTC").tz_convert(IST)
            else:
                idx = idx.tz_convert(IST)
            df = df.copy()
            df.index = idx

            dates = sorted({ts.date() for ts in df.index})
            latest_d = dates[-1]
            today_bars = df[df.index.date == latest_d]
            if today_bars.empty:
                continue

            ltp = _to_float(today_bars["Close"].iloc[-1])
            if ltp is None or ltp <= 0:
                continue

            day_open = _to_float(today_bars["Open"].iloc[0]) or ltp
            day_high = _to_float(today_bars["High"].max()) or ltp
            day_low = _to_float(today_bars["Low"].min()) or ltp
            vol_sum = _to_float(today_bars["Volume"].sum()) if "Volume" in today_bars.columns else None
            prev_close = None
            if len(dates) >= 2:
                prev_bars = df[df.index.date == dates[-2]]
                if not prev_bars.empty:
                    prev_close = _to_float(prev_bars["Close"].iloc[-1])

            return {
                "symbol": symbol,
                "ltp": ltp,
                "open": day_open,
                "day_high": day_high,
                "day_low": day_low,
                "prev_close": prev_close,
                "volume": vol_sum if (vol_sum is not None and vol_sum > 0) else None,
                "vwap": None,
                "source": f"yfinance:{interval}",
            }
        except Exception:
            continue
    return None


def _fetch_yf_avg_vol_20d(symbol: str) -> Optional[int]:
    try:
        df = yf.download(
            to_yf_ticker(symbol),
            period="2mo",
            interval="1d",
            auto_adjust=False,
            progress=False,
            multi_level_index=False,
        )
        if df is None or df.empty or "Volume" not in df.columns:
            return None
        vol_s = pd.to_numeric(df["Volume"], errors="coerce").dropna()
        if vol_s.empty:
            return None
        return int(round(float(vol_s.tail(20).mean())))
    except Exception:
        return None


def fetch_live_quotes(
    symbols: list[str],
    raw_dir: Path,
    simulated_prices: Optional[dict[str, float]] = None,
) -> tuple[dict[str, dict[str, Any]], int]:
    """Fetch quotes via NSE equity_quote with yfinance fallback, then apply --simulate-price."""
    clean_syms = sorted({s.strip().upper() for s in symbols if s and s.strip()})
    sim_map = simulated_prices or {}
    quotes: dict[str, dict[str, Any]] = {}
    failed_count = 0

    if not clean_syms:
        return quotes, 0

    nse_client: Optional[NSE] = None
    try:
        nse_client = NSE(
            download_folder=raw_dir,
            retry_config=RetryConfig(total=1, max_backoff_wait=2),
            timeout=6,
        )
        nse_client.__enter__()
    except Exception:
        nse_client = None

    try:
        for idx, sym in enumerate(clean_syms):
            sim_price = sim_map.get(sym)
            parsed: Optional[dict[str, Any]] = None

            if nse_client is not None:
                if idx > 0:
                    time_mod.sleep(0.35)
                try:
                    eq_raw = nse_client.equity_quote(sym)
                    parsed = _extract_nse_quote(sym, eq_raw)
                except Exception:
                    parsed = None

            if parsed is None:
                parsed = _fetch_yf_intraday_quote(sym)

            if sim_price is not None and math.isfinite(sim_price) and sim_price > 0:
                if parsed is not None:
                    parsed["ltp"] = float(sim_price)
                    parsed["day_high"] = max(float(parsed["day_high"]), float(sim_price))
                    parsed["day_low"] = min(float(parsed["day_low"]), float(sim_price))
                    if parsed.get("vwap") is not None and parsed["vwap"] > sim_price:
                        parsed["vwap"] = min(float(parsed["vwap"]), float(sim_price))
                    parsed["source"] = f"{parsed['source']}+sim"
                else:
                    parsed = {
                        "symbol": sym,
                        "ltp": float(sim_price),
                        "open": float(sim_price),
                        "day_high": float(sim_price),
                        "day_low": float(sim_price),
                        "prev_close": float(sim_price),
                        "volume": None,
                        "vwap": float(sim_price),
                        "source": "simulated",
                    }

            if parsed is not None and parsed["ltp"] > 0 and math.isfinite(parsed["ltp"]):
                quotes[sym] = parsed
            else:
                failed_count += 1
    finally:
        if nse_client is not None:
            try:
                nse_client.__exit__(None, None, None)
            except Exception:
                pass

    return quotes, failed_count


def _emit_alert(
    message_html: str,
    secrets: dict[str, str],
    dry_run: bool,
    no_telegram: bool,
    photo_path: Optional[Path] = None,
) -> bool:
    """Send Telegram alert (or print exact payload in --dry-run / --no-telegram)."""
    if dry_run:
        print("\n--- [DRY-RUN TELEGRAM PAYLOAD] ---")
        if photo_path is not None:
            print(f"[Attachment]: {photo_path}")
        print(message_html)
        print("----------------------------------\n")
        return True

    if no_telegram:
        print(f"[NO-TELEGRAM] {message_html.splitlines()[0]}")
        return True

    token = (secrets.get("telegram_bot_token") or "").strip()
    chat_id = (secrets.get("telegram_chat_id") or "").strip()
    if not token or not chat_id:
        print("      -> Skipping Telegram send: credentials not configured in config/secrets.json.")
        return False

    if photo_path is not None and photo_path.exists():
        return send_telegram_photo(token, chat_id, photo_path, caption=message_html)
    return send_telegram_message(token, chat_id, message_html)


def _find_latest_daily_chart(symbol: str, charts_root: Path, preferred_date: str = "") -> Optional[Path]:
    if preferred_date:
        cand = charts_root / preferred_date / f"{symbol}_daily.png"
        if cand.exists():
            return cand
    if not charts_root.exists():
        return None
    for folder in sorted((p for p in charts_root.iterdir() if p.is_dir()), reverse=True):
        cand = folder / f"{symbol}_daily.png"
        if cand.exists():
            return cand
    return None


def _compute_portfolio_heat(
    open_positions: list[dict[str, Any]],
    capital: float,
) -> tuple[float, float, dict[str, int]]:
    open_heat_rs = 0.0
    sector_counts: dict[str, int] = {}
    for pos in open_positions:
        ep = pos.get("entry_price")
        sl = pos.get("hard_sl")
        qty = int(pos.get("qty") or 0)
        if ep is not None and sl is not None and ep > sl and qty > 0:
            open_heat_rs += (ep - sl) * qty
        sec = str(pos.get("sector") or "Unknown").strip()
        if sec and sec.lower() != "unknown":
            sec_key = sec.lower()
            sector_counts[sec_key] = sector_counts.get(sec_key, 0) + 1
    heat_pct = (open_heat_rs / capital) * 100.0 if capital > 0 else 0.0
    return open_heat_rs, heat_pct, sector_counts


def _get_local_ip() -> str:
    """Return local LAN/Wi-Fi IPv4 address for SSH telemetry (never fails)."""
    import socket
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return str(s.getsockname()[0])
    except Exception:
        return "unknown"


def _load_fifo_locked_symbols(holdings_path: Path = Path("data/long_holdings.csv")) -> set[str]:
    """Load open long_web holdings to block conflicting short-term swing entries."""
    import csv as _csv
    if not holdings_path.exists():
        return set()
    locked: set[str] = set()
    try:
        with holdings_path.open("r", encoding="utf-8", newline="") as f:
            for row in _csv.DictReader(f):
                sym = str(row.get("symbol") or "").strip().upper()
                status = str(row.get("status") or "OPEN").strip().upper()
                if sym and status in ("", "OPEN", "HOLD", "ACTIVE"):
                    locked.add(sym)
    except Exception:
        return set()
    return locked


def evaluate_buy_alerts(
    alerts: list[dict[str, Any]],
    quotes: dict[str, dict[str, Any]],
    open_positions: list[dict[str, Any]],
    risk_cfg: dict[str, Any],
    mood_data: dict[str, Any],
    day_state: dict[str, Any],
    now_dt: datetime,
    charts_root: Path,
    preferred_chart_date: str,
    secrets: dict[str, str],
    dry_run: bool,
    no_telegram: bool,
    instant_confirm: bool = False,
) -> None:
    """Evaluate BUY alerts with Market Mood Gate, Anti-Snake 2-stage confirmation, and Risk Caps."""
    # POLISH_MACRO_AND_THROTTLE: Hard-mute on HIGH "NO NEW" macro days; halve sizing on HIGH event or equity-curve throttle
    _macro_half_size = False
    _gov_reason = ""
    try:
        from web_swing.breadth_and_macro import get_macro_events_for_date
        for _ev in get_macro_events_for_date(now_dt.date()):
            if _ev.get("when") == "TODAY" and str(_ev.get("severity") or "").upper() == "HIGH":
                _act = str(_ev.get("action") or "").upper()
                if "NO NEW" in _act:
                    print(f"      -> [MACRO GATE] {_ev.get('title')} — Muting all new BUY alerts today.")
                    if not day_state.get("MACRO_MUTE_NOTIFIED"):
                        day_state["MACRO_MUTE_NOTIFIED"] = True
                        _emit_alert(
                            f"🛑 <b>MACRO EVENT LOCK — PAUSING NEW BUYS</b>\n"
                            f"{html.escape(str(_ev.get('title') or ''))}: {html.escape(str(_ev.get('action') or ''))}",
                            secrets,
                            dry_run=dry_run,
                            no_telegram=no_telegram,
                        )
                    return
                _macro_half_size = True
                _gov_reason = f"Macro half-size ({_ev.get('title')})"
    except Exception:
        pass

    mood_state = str(mood_data.get("mood_state") or "BULLISH").upper()
    if mood_state == "RISK_OFF":
        print(f"      -> [MOOD GATE] {format_mood_compact(mood_data)} — Muting all new BUY alerts.")
        if not day_state.get("MOOD_RISK_OFF_NOTIFIED"):
            day_state["MOOD_RISK_OFF_NOTIFIED"] = True
            msg = (
                "🛑 <b>MARKET MOOD IS WEAK — PAUSING NEW BUYS</b>\n"
                "Today's overall market looks shaky, so the bot is skipping all new buy alerts to protect your capital. Existing trades are still watched for Stop-Loss &amp; Targets.\n\n"
                f"📋 <b>Proof:</b> {html.escape(format_mood_compact(mood_data))}"
            )
            _emit_alert(msg, secrets, dry_run=dry_run, no_telegram=no_telegram)
        return

    # POLISH_APPLY_SIZE_MULT: Enforce real 50% sizing multiplier inside evaluate_buy_alerts
    risk_cfg = dict(risk_cfg)
    _gov_size_mult = 0.5 if _macro_half_size else 1.0
    try:
        from web_swing.portfolio_governor import get_equity_curve_throttle
        _thr = get_equity_curve_throttle(risk_cfg=risk_cfg)
        if _thr.get("throttled"):
            _gov_size_mult = 0.5
            _gov_reason = str(_thr.get("reason") or "Equity-curve 50% throttle")
    except Exception:
        pass
    if _gov_size_mult < 1.0:
        risk_cfg["risk_per_trade_pct"] = float(risk_cfg.get("risk_per_trade_pct", 1.0)) * _gov_size_mult
        risk_cfg["max_position_pct"] = float(risk_cfg.get("max_position_pct", 20.0)) * _gov_size_mult
        print(f"      -> [GOVERNOR] Applying {_gov_size_mult:.1f}x sizing multiplier: {_gov_reason}")

    capital = float(risk_cfg.get("trading_capital", 500000.0))
    max_heat_pct = float(risk_cfg.get("max_portfolio_heat_pct", 5.0)) * _gov_size_mult
    max_per_sector = int(round(float(risk_cfg.get("max_per_sector", 2.0))))
    obs_mode = bool(risk_cfg.get("observation_mode", True))

    open_heat_rs, _, sector_counts = _compute_portfolio_heat(open_positions, capital)

    market_open_dt = now_dt.replace(hour=9, minute=15, second=0, microsecond=0)
    elapsed_min = max(0.0, (now_dt - market_open_dt).total_seconds() / 60.0)
    expected_frac = max(0.15, min(1.0, elapsed_min / SESSION_TOTAL_MINUTES))

    alerts_state = day_state.setdefault("alerts", {})
    fifo_locked_syms = _load_fifo_locked_symbols()  # SPRINT1_SHIELD_GATE

    for alert in alerts:
        alert = dict(alert)  # POLISH_SCALE_ALERT_DICT
        if _gov_size_mult < 1.0:
            for _qk in ("qty", "suggested_qty", "shares", "position_size"):
                if alert.get(_qk) is not None:
                    try:
                        _qv = int(round(float(alert[_qk]) * _gov_size_mult))
                        alert[_qk] = max(1, _qv) if float(alert[_qk]) >= 2 else _qv
                    except Exception:
                        pass
            for _rk in ("risk_rs", "risk_amount"):
                if alert.get(_rk) is not None:
                    try:
                        alert[_rk] = round(float(alert[_rk]) * _gov_size_mult, 2)
                    except Exception:
                        pass
        sym = str(alert.get("symbol") or "").strip().upper()
        if not sym:
            continue
        if alert.get("shield_blocked"):
            print(f"      -> [SHIELD BLOCK] {sym}: {alert.get('shield_reason') or 'Blocked by Pre-Market Shield'}")
            continue
        if sym in fifo_locked_syms:
            print(f"      -> [FIFO LOCK] {sym}: Held in data/long_holdings.csv — skipping swing alert.")
            continue
        # WAVE2_UNIFIED_SECTOR_CAP
        try:
            from web_swing.portfolio_governor import check_unified_sector_cap
            sec_ok, sec_reason = check_unified_sector_cap(sym, str(alert.get("sector") or ""), open_positions, risk_cfg)
            if not sec_ok:
                print(f"      -> [SECTOR CAP] {sym}: {sec_reason}")
                continue
        except Exception:
            pass
        sym_state = alerts_state.setdefault(
            sym,
            {
                "BUY_FIRED": False,
                "GAP_TRAP_MUTED": False,
                "HEAT_CAP_MUTED": False,
                "SECTOR_HEADWIND_MUTED": False,
                "EARLY_WATCH_SENT": False,
                "FAKEOUT_CANCEL_SENT": False,
                "armed": False,
                "armed_at": None,
                "armed_cycles": 0,
                "armed_price": 0.0,
                "fakeout_rejects": 0,
            },
        )

        if (
            sym_state.get("BUY_FIRED")
            or sym_state.get("GAP_TRAP_MUTED")
            or sym_state.get("HEAT_CAP_MUTED")
            or sym_state.get("SECTOR_HEADWIND_MUTED")
        ):
            done_flags = [k for k in ("BUY_FIRED", "GAP_TRAP_MUTED", "HEAT_CAP_MUTED", "SECTOR_HEADWIND_MUTED") if sym_state.get(k)]
            print(f"      -> [DEDUPE] {sym}: already processed today ({done_flags}).")
            continue

        quote = quotes.get(sym)
        if not quote:
            print(f"      -> {sym}: quote unavailable, skipping this cycle.")
            continue

        ltp = float(quote["ltp"])
        day_open = float(quote["open"])
        day_high = float(quote["day_high"])
        day_low = float(quote["day_low"])
        live_vol = quote.get("volume")
        vwap = quote.get("vwap")

        entry_trigger = float(alert.get("entry_trigger") or 0.0)
        max_chase = float(alert.get("max_chase_price") or 0.0)
        hard_sl = float(alert.get("hard_sl") or 0.0)
        trail_sl = float(alert.get("trail_sl_eod") or 0.0)
        target_1 = float(alert.get("target_1") or 0.0)
        sized_qty = int(alert.get("sized_qty") or 0)
        risk_rs = float(alert.get("risk_rs") or max(0.0, (entry_trigger - hard_sl) * sized_qty))
        sector = str(alert.get("sector") or "Unknown")
        setup_type = str(alert.get("setup_type") or "Setup")

        # 1. Gap-Up Trap Check
        if max_chase > 0 and (day_open > max_chase or ltp > max_chase):
            sym_state["GAP_TRAP_MUTED"] = True
            sym_state["armed"] = False
            sym_state["armed_cycles"] = 0
            open_note = f" (opened at ₹{day_open:.2f})" if day_open > max_chase and ltp <= max_chase else ""
            msg = (
                f"⚠️ <b>SKIP — GAP-UP TRAP: {html.escape(sym)}</b>\n"
                f"Jumped too high past the safe buy zone{open_note}. Do not chase expensive spikes — muting alerts for today.\n\n"
                f"📋 <b>Proof:</b> LTP ₹{ltp:.2f} | Open ₹{day_open:.2f} | Max Chase ₹{max_chase:.2f} | Trigger ₹{entry_trigger:.2f}"
            )
            print(f"      -> {sym}: GAP_TRAP_MUTED (LTP={ltp:.2f}, Open={day_open:.2f}, MaxChase={max_chase:.2f})")
            _emit_alert(msg, secrets, dry_run=dry_run, no_telegram=no_telegram)
            continue

        # 2. Trigger & Anti-Snake Fakeout Rejection Check
        if entry_trigger <= 0 or ltp < entry_trigger:
            if sym_state.get("armed") or int(sym_state.get("armed_cycles") or 0) > 0:
                was_early_sent = bool(sym_state.get("EARLY_WATCH_SENT"))
                sym_state["armed"] = False
                sym_state["armed_cycles"] = 0
                sym_state["armed_at"] = None
                sym_state["armed_price"] = 0.0
                sym_state["fakeout_rejects"] = int(sym_state.get("fakeout_rejects") or 0) + 1
                print(
                    f"      -> 🐍 FAKEOUT WICK AVOIDED: {sym} dropped back below trigger "
                    f"(LTP ₹{ltp:.2f} < Trigger ₹{entry_trigger:.2f}, rejects={sym_state['fakeout_rejects']})"
                )
                if was_early_sent and not sym_state.get("FAKEOUT_CANCEL_SENT"):
                    sym_state["FAKEOUT_CANCEL_SENT"] = True
                    cancel_msg = (
                        f"🐍 <b>FAKEOUT CANCELLED: {html.escape(sym)}</b>\n"
                        f"Slipped back below trigger during our observation check — skip it, trap avoided.\n\n"
                        f"📋 <b>Proof:</b> LTP ₹{ltp:.2f} &lt; Trigger ₹{entry_trigger:.2f} | Rejects today: {sym_state['fakeout_rejects']}"
                    )
                    _emit_alert(cancel_msg, secrets, dry_run=dry_run, no_telegram=no_telegram)
            else:
                print(f"      -> {sym}: waiting below trigger (LTP ₹{ltp:.2f} < Trigger ₹{entry_trigger:.2f})")
            continue

        # Stage 1 (ARMED): First cycle holding above trigger -> arm & wait for next cycle
        prev_cycles = int(sym_state.get("armed_cycles") or 0)
        if not instant_confirm and prev_cycles == 0:
            sym_state["armed"] = True
            sym_state["armed_at"] = f"{now_dt:%H:%M:%S}"
            sym_state["armed_cycles"] = 1
            sym_state["armed_price"] = ltp
            print(
                f"      -> [ARMED 1/2] {sym} above trigger (LTP ₹{ltp:.2f} >= ₹{entry_trigger:.2f}) "
                f"— waiting for fakeout confirmation."
            )
            if not sym_state.get("EARLY_WATCH_SENT"):
                sym_state["EARLY_WATCH_SENT"] = True
                obs_prefix = "[PRACTICE / OBSERVATION MODE]\n" if obs_mode else ""
                ew_msg = (
                    f"{obs_prefix}👀 <b>EARLY WATCH (WAIT — DO NOT BUY YET): {html.escape(sym)}</b>\n"
                    f"Just crossed the buy trigger (₹{entry_trigger:.2f}). Watching for 5–10 mins to make sure it isn't a fake spike.\n\n"
                    f"📋 <b>Proof:</b> LTP ₹{ltp:.2f} | Trigger ₹{entry_trigger:.2f} | Max Chase ₹{max_chase:.2f} | Market Mood: {html.escape(format_mood_compact(mood_data))}"
                )
                _emit_alert(ew_msg, secrets, dry_run=dry_run, no_telegram=no_telegram)
            continue

        # Stage 2: Second+ cycle above trigger -> increment confirmation counter
        sym_state["armed"] = True
        sym_state["armed_cycles"] = max(2, prev_cycles + 1) if not instant_confirm else max(1, prev_cycles)
        if not sym_state.get("armed_at"):
            sym_state["armed_at"] = f"{now_dt:%H:%M:%S}"
        sym_state["armed_price"] = ltp

        # VWAP confirmation (if available)
        if vwap is not None and vwap > 0 and ltp < vwap:
            print(f"      -> {sym}: ARMED ({sym_state['armed_cycles']}/2) waiting above VWAP (LTP ₹{ltp:.2f} < VWAP ₹{vwap:.2f})")
            continue

        # Candle strength: upper 35% of day's intraday range (>= 0.65)
        if day_high > day_low:
            range_pos = (ltp - day_low) / (day_high - day_low)
        else:
            range_pos = 1.0

        if range_pos < 0.65:
            print(f"      -> {sym}: ARMED ({sym_state['armed_cycles']}/2) weak range pos ({range_pos * 100:.0f}% < 65%)")
            continue

        # Time-adjusted RVOL (>= 1.3x)
        avg_vol_20d = int(alert.get("avg_vol_20d") or 0)
        if avg_vol_20d <= 0:
            avg_vol_20d = _fetch_yf_avg_vol_20d(sym) or 0

        if live_vol is not None and live_vol > 0 and avg_vol_20d > 0:
            rvol = float(live_vol) / (float(avg_vol_20d) * expected_frac)
            if rvol < 1.3:
                print(f"      -> {sym}: ARMED ({sym_state['armed_cycles']}/2) waiting for RVOL (RVOL {rvol:.2f}x < 1.30x)")
                continue
            rvol_str = f"{rvol:.2f}x"
        else:
            rvol_str = "N/A"

        # 3. Sector Group Gate
        sec_idx_name, sec_chg_pct = get_sector_change(sector, mood_data)
        if sec_chg_pct is not None and sec_chg_pct <= -0.80:
            sym_state["SECTOR_HEADWIND_MUTED"] = True
            sym_state["armed"] = False
            msg = (
                f"⚠️ <b>SKIP — WEAK SECTOR: {html.escape(sym)}</b>\n"
                f"Stock tried to break out, but its sector ({html.escape(sector)}) is falling today — skipping solo breakout to avoid traps.\n\n"
                f"📋 <b>Proof:</b> {html.escape(sec_idx_name)} {sec_chg_pct:+.2f}% (limit -0.80%) | LTP ₹{ltp:.2f}"
            )
            print(f"      -> {sym}: SECTOR_HEADWIND ({sec_idx_name} {sec_chg_pct:+.2f}% <= -0.80%)")
            _emit_alert(msg, secrets, dry_run=dry_run, no_telegram=no_telegram)
            continue

        # 4. Portfolio Risk & Sector Caps
        proj_heat_rs = open_heat_rs + risk_rs
        proj_heat_pct = (proj_heat_rs / capital) * 100.0 if capital > 0 else 100.0
        sec_key = sector.lower()
        sec_count = sector_counts.get(sec_key, 0) if sec_key != "unknown" else 0

        if proj_heat_pct > max_heat_pct or (sec_key != "unknown" and sec_count >= max_per_sector):
            sym_state["HEAT_CAP_MUTED"] = True
            sym_state["armed"] = False
            cap_reasons = []
            if proj_heat_pct > max_heat_pct:
                cap_reasons.append(f"Portfolio Heat {proj_heat_pct:.1f}% > {max_heat_pct:.1f}%")
            if sec_key != "unknown" and sec_count >= max_per_sector:
                cap_reasons.append(f"Sector '{sector}' {sec_count}/{max_per_sector} max")
            msg = (
                f"⛔ <b>SKIP — SAFETY CAP REACHED: {html.escape(sym)}</b>\n"
                f"Breakout looks active, but adding it would exceed your portfolio risk or sector limit — skip for now.\n\n"
                f"📋 <b>Proof:</b> {html.escape('; '.join(cap_reasons))} | LTP ₹{ltp:.2f}"
            )
            print(f"      -> {sym}: HEAT_CAP_MUTED ({'; '.join(cap_reasons)})")
            _emit_alert(msg, secrets, dry_run=dry_run, no_telegram=no_telegram)
            continue

        # 5. Confirmed Actionable Telegram BUY Card
        sym_state["BUY_FIRED"] = True
        sym_state["armed"] = False
        open_heat_rs += risk_rs
        if sec_key != "unknown":
            sector_counts[sec_key] = sec_count + 1

        strength_pct = min(100, max(0, int(round(range_pos * 100))))
        sec_pct_s = f" {sec_chg_pct:+.2f}%" if sec_chg_pct is not None else ""
        vwap_s = f"Above ₹{vwap:.2f}" if (vwap is not None and vwap > 0 and ltp >= vwap) else "N/A"
        card_lines = []
        if obs_mode:
            card_lines.append("[PRACTICE / OBSERVATION MODE]")
        card_lines.extend(
            [
                f"🟢 <b>FINAL CALL — GOOD TO BUY: {html.escape(sym)}</b>",
                "",
                "<b>📌 Plain Summary</b>",
                f"• <b>Buy around:</b> ₹{ltp:.2f} (never pay above ₹{max_chase:.2f})",
                f"• <b>Size &amp; Max Risk:</b> {sized_qty} shares (max loss ~₹{risk_rs:,.0f})",
                f"• <b>Safety Stop-Loss (Set GTT):</b> ₹{hard_sl:.2f}",
                f"• <b>First Profit Target:</b> ₹{target_1:.2f} (book half here)",
                f"• <b>3:15 PM Trail Floor:</b> ₹{trail_sl:.2f} (watched only near close)",
                "• <b>Why now:</b> Held strong for 10 mins with solid volume &amp; healthy market/sector.",
                "",
                "<b>📋 Proof (Behind the Scenes)</b>",
                f"Setup: {html.escape(setup_type)} | Trig ₹{entry_trigger:.2f} | Range {strength_pct}% | RVOL {rvol_str} | VWAP: {vwap_s}",
                f"Sector: {html.escape(sector)}{sec_pct_s} | Mood: {html.escape(format_mood_compact(mood_data))}",
            ]
        )
        dna_line = str(alert.get("dna_summary") or alert.get("dna_tag") or "").strip()
        if dna_line:
            card_lines.append(f"3Y DNA: {html.escape(dna_line)}")
        card_html = "\n".join(card_lines)
        chart_path = _find_latest_daily_chart(sym, charts_root, preferred_chart_date)
        print(
            f"      -> {sym}: BUY_FIRED [cycles={sym_state['armed_cycles']}] "
            f"(LTP=₹{ltp:.2f}, Range={strength_pct}%, RVOL={rvol_str}, Sector={sec_pct_s.strip() or 'N/A'})"
        )
        # POLISH_CARD_GOV_BANNER
        if _gov_size_mult < 1.0 and _gov_reason:
            card_html = f"⚙️ <b>GOVERNOR 50% SIZE THROTTLE:</b> {html.escape(_gov_reason)}\n\n" + card_html
        _emit_alert(card_html, secrets, dry_run=dry_run, no_telegram=no_telegram, photo_path=chart_path)


def evaluate_open_positions(
    open_positions: list[dict[str, Any]],
    quotes: dict[str, dict[str, Any]],
    day_state: dict[str, Any],
    now_dt: datetime,
    secrets: dict[str, str],
    dry_run: bool,
    no_telegram: bool,
) -> None:
    """Run hybrid exit state machine (intraday Hard SL & T1 + 15:10-15:25 EOD Trail)."""
    pos_state_map = day_state.setdefault("positions", {})
    in_eod_window = EOD_TRAIL_START <= now_dt.time() <= EOD_TRAIL_END

    for pos in open_positions:
        sym = pos["symbol"]
        quote = quotes.get(sym)
        if not quote:
            print(f"      -> [POS] {sym}: quote unavailable.")
            continue

        ltp = float(quote["ltp"])
        hard_sl = pos.get("hard_sl")
        target_1 = pos.get("target_1")
        trail_sl_eod = pos.get("trail_sl_eod")
        entry_price = pos.get("entry_price")

        p_state = pos_state_map.setdefault(
            sym, {"HARD_SL_FIRED": False, "TARGET_1_FIRED": False, "EOD_TRAIL_FIRED": False}
        )

        # 1. Immediate Intraday Hard SL (2.0x ATR catastrophe stop)
        if hard_sl is not None and hard_sl > 0 and ltp <= hard_sl:
            if not p_state.get("HARD_SL_FIRED"):
                p_state["HARD_SL_FIRED"] = True
                msg = (
                    f"🔴 <b>EXIT NOW — Safety Stop-Loss Hit: {html.escape(sym)}</b>\n"
                    f"Price dropped to your emergency floor. Exit immediately to protect capital (verify your broker GTT triggered).\n\n"
                    f"📋 <b>Proof:</b> LTP ₹{ltp:.2f} ≤ Hard SL ₹{hard_sl:.2f}"
                )
                print(f"      -> [POS] {sym}: HARD_SL_FIRED (LTP={ltp:.2f} <= HardSL={hard_sl:.2f})")
                _emit_alert(msg, secrets, dry_run=dry_run, no_telegram=no_telegram)

        # 2. Target 1 Free-Roll Alert (2.0R)
        if target_1 is not None and target_1 > 0 and ltp >= target_1:
            if not p_state.get("TARGET_1_FIRED"):
                p_state["TARGET_1_FIRED"] = True
                entry_s = f"₹{entry_price:.2f}" if entry_price is not None else "Entry"
                msg = (
                    f"🎯 <b>PROFIT TARGET HIT — {html.escape(sym)}</b>\n"
                    f"Book 50% profit &amp; move your GTT Stop-Loss to Buy Price ({entry_s}) for a risk-free ride.\n\n"
                    f"📋 <b>Proof:</b> LTP ₹{ltp:.2f} ≥ Target 1 (2R) ₹{target_1:.2f} | Entry {entry_s}"
                )
                print(f"      -> [POS] {sym}: TARGET_1_FIRED (LTP={ltp:.2f} >= T1={target_1:.2f})")
                _emit_alert(msg, secrets, dry_run=dry_run, no_telegram=no_telegram)

        # 3. 3:15 PM Closing-Basis Trail Check (15:10-15:25 IST ONLY; blocked if Hard SL hit)
        if (
            not p_state.get("HARD_SL_FIRED")
            and trail_sl_eod is not None
            and trail_sl_eod > 0
            and ltp < trail_sl_eod
        ):
            if in_eod_window:
                if not p_state.get("EOD_TRAIL_FIRED"):
                    p_state["EOD_TRAIL_FIRED"] = True
                    msg = (
                        f"🟠 <b>3:15 PM EXIT — {html.escape(sym)}</b>\n"
                        f"Closing weak below your trail floor near market close — exit remaining shares cleanly.\n\n"
                        f"📋 <b>Proof:</b> LTP ₹{ltp:.2f} &lt; EOD Trail ₹{trail_sl_eod:.2f} | Time {now_dt:%H:%M} IST"
                    )
                    print(
                        f"      -> [POS] {sym}: EOD_TRAIL_FIRED at {now_dt:%H:%M} IST "
                        f"(LTP={ltp:.2f} < Trail={trail_sl_eod:.2f})"
                    )
                    _emit_alert(msg, secrets, dry_run=dry_run, no_telegram=no_telegram)
            else:
                print(
                    f"      -> [POS] {sym}: LTP ₹{ltp:.2f} < Trail ₹{trail_sl_eod:.2f}, "
                    f"ignored outside 15:10-15:25 IST ({now_dt:%H:%M} IST)."
                )

        # 4. Smart Auto-Trail SL Prompts (read-only suggestion, deduped per milestone per day)
        if not p_state.get("HARD_SL_FIRED"):
            try:
                from web_swing.portfolio_governor import (
                    evaluate_smart_trail_prompt,
                    format_smart_trail_prompt_html,
                )
                sug = evaluate_smart_trail_prompt(
                    position=pos,
                    ltp=ltp,
                    ema10=quote.get("ema10"),
                    swing_low_5d=quote.get("swing_low_5d"),
                    atr14=quote.get("atr14"),
                )
                if sug:
                    sent_keys = p_state.setdefault("trail_prompts_sent", [])
                    dedup_key = f"{sug['rule']}:{sug['recommended_sl']:.0f}"
                    if dedup_key not in sent_keys:
                        sent_keys.append(dedup_key)
                        msg = format_smart_trail_prompt_html(sug)
                        print(
                            f"      -> [POS] {sym}: TRAIL_PROMPT [{sug['rule']}] "
                            f"-> {sug['suggested_cmd']}"
                        )
                        _emit_alert(msg, secrets, dry_run=dry_run, no_telegram=no_telegram)
            except Exception as exc:
                print(f"      -> [WARN] Smart trail evaluation failed for {sym}: {exc}")


def run_cycle(
    now_dt: datetime,
    alerts_path: Path,
    positions_path: Path,
    risk_path: Path,
    state_path: Path,
    raw_dir: Path,
    charts_root: Path,
    secrets: dict[str, str],
    simulated_prices: Optional[dict[str, float]] = None,
    simulated_mood: Optional[str] = None,
    dry_run: bool = False,
    no_telegram: bool = False,
    instant_confirm: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Execute one watcher evaluation cycle, hot-reloading disk inputs every poll."""
    today_str = f"{now_dt:%Y-%m-%d}"
    state = load_watcher_state(state_path, today_str)
    day_state = state[today_str]

    alerts_payload = load_active_alerts_file(alerts_path)
    alerts = [a for a in (alerts_payload.get("alerts") or []) if isinstance(a, dict)]
    open_positions = load_open_positions_rows(positions_path)
    risk_cfg = load_risk_config(risk_path)

    mood_data = fetch_market_mood(
        raw_dir=raw_dir,
        force_refresh=True,
        simulated_mood=simulated_mood,
    )

    capital = float(risk_cfg.get("trading_capital", 500000.0))
    open_heat_rs, open_heat_pct, _ = _compute_portfolio_heat(open_positions, capital)
    regime = str(alerts_payload.get("regime") or "UNKNOWN")

    if not day_state.get("HEARTBEAT_SENT"):
        day_state["HEARTBEAT_SENT"] = True
        obs_prefix = "[PRACTICE / OBSERVATION MODE]\n" if risk_cfg.get("observation_mode", True) else ""
        ms = str(mood_data.get("mood_state") or "BULLISH").upper()
        plain_mood = "Healthy / Green — good for selective breakouts" if ms == "BULLISH" else (
            "Cautious — stay picky on entries" if ms == "CAUTIOUS" else "Risk-Off — pausing new buys today"
        )
        hb_lines = [
            f"{obs_prefix}🕷️ <b>WebSwinger Online — Good Morning ({now_dt:%H:%M} IST)</b>",
            f"<b>Market Mood:</b> {plain_mood}",
            f"Watching <b>{len(alerts)}</b> stock(s) for breakouts &amp; managing <b>{len(open_positions)}</b> open trade(s).",
        ]
        fifo_locked_hb = _load_fifo_locked_symbols()
        if alerts:
            hb_lines.append("")
            for a in alerts:
                a_sym = str(a.get('symbol', '')).strip().upper()
                if a.get("shield_blocked") or a_sym in fifo_locked_hb:
                    blk = a.get("shield_reason") or "FIFO_LOCK (long_web)"
                    hb_lines.append(
                        f"• <b>{html.escape(a_sym)}</b>: 🛡️ <i>BLOCKED ({html.escape(str(blk)[:70])})</i>"
                    )
                else:
                    hb_lines.append(
                        f"• <b>{html.escape(a_sym)}</b>: "
                        f"Alert starts above ₹{float(a.get('entry_trigger') or 0):.2f}, skip above ₹{float(a.get('max_chase_price') or 0):.2f}"
                    )
        if open_positions:
            hb_lines.append("")
            for p in open_positions:
                hb_lines.append(
                    f"• <b>[OPEN] {html.escape(p['symbol'])}</b>: "
                    f"Safety SL ₹{float(p.get('hard_sl') or 0):.2f} | Profit Target ₹{float(p.get('target_1') or 0):.2f}"
                )
        # WAVE2_HEARTBEAT_BREADTH_MACRO
        try:
            from web_swing.breadth_and_macro import compute_3tier_breadth, format_3tier_breadth_line, format_macro_warning_line, get_macro_events_for_date
            from web_swing.portfolio_governor import get_equity_curve_throttle
            mac_line = format_macro_warning_line(get_macro_events_for_date(now_dt.date()))
            if mac_line:
                hb_lines.append("")
                hb_lines.append(mac_line)
            thr = get_equity_curve_throttle(risk_cfg=risk_cfg)
            if thr.get("throttled"):
                hb_lines.append(f"⚙️ <b>Exposure Governor:</b> {html.escape(thr['reason'])}")
            b_line = format_3tier_breadth_line(compute_3tier_breadth(include_remote_indices=True))
            b_suffix = f" | {html.escape(b_line)}" if b_line else ""
        except Exception:
            b_suffix = ""
        hb_lines.extend(
            [
                "",
                f"📋 <b>Proof:</b> {html.escape(today_str)} | Regime: {html.escape(regime)} | {html.escape(format_mood_compact(mood_data))}{b_suffix} | Open Heat: ₹{open_heat_rs:,.0f} ({open_heat_pct:.1f}% of ₹{capital:,.0f}) | Node IP: {html.escape(_get_local_ip())}",
            ]
        )
        _emit_alert("\n".join(hb_lines), secrets, dry_run=dry_run, no_telegram=no_telegram)

    # WAVE2_DESK_SYMS
    try:
        from web_swing.personal_desk import load_personal_desk
        desk_syms = set((load_personal_desk().get("items") or {}).keys())
    except Exception:
        desk_syms = set()
    watched_syms = sorted(
        {str(a.get("symbol") or "").strip().upper() for a in alerts if a.get("symbol")}
        | {p["symbol"] for p in open_positions}
        | desk_syms
    )

    if not watched_syms:
        print(f"[{now_dt:%Y-%m-%d %H:%M IST}] {format_mood_compact(mood_data)} | No alerts or open positions.")
        save_watcher_state(state_path, state)
        return state, mood_data

    quotes, failed_count = fetch_live_quotes(watched_syms, raw_dir=raw_dir, simulated_prices=simulated_prices)

    if len(quotes) == 0 and failed_count == len(watched_syms):
        day_state["consecutive_failures"] = int(day_state.get("consecutive_failures") or 0) + 1
        print(
            f"[{now_dt:%H:%M IST}] WARNING: All {len(watched_syms)} quote fetches failed "
            f"(consecutive={day_state['consecutive_failures']})."
        )
        if day_state["consecutive_failures"] >= 3:
            now_epoch = time_mod.time()
            last_err_ts = float(day_state.get("error_alert_last_ts") or 0.0)
            if (now_epoch - last_err_ts) >= ERROR_ALERT_COOLDOWN_SEC:
                day_state["error_alert_last_ts"] = now_epoch
                err_msg = (
                    f"🚨 <b>[WATCHER ERROR]</b> Live quote fetch failed for all {len(watched_syms)} symbol(s) "
                    f"across {day_state['consecutive_failures']} consecutive cycles ({now_dt:%H:%M} IST). "
                    f"Check NSE/network connectivity."
                )
                _emit_alert(err_msg, secrets, dry_run=dry_run, no_telegram=no_telegram)
        save_watcher_state(state_path, state)
        return state, mood_data

    day_state["consecutive_failures"] = 0
    print(f"[{now_dt:%Y-%m-%d %H:%M IST}] Mood: {format_mood_compact(mood_data)} | Quotes: {len(quotes)}/{len(watched_syms)}")

    # WAVE2_DESK_AND_TIMESTOP
    try:
        from web_swing.personal_desk import evaluate_personal_desk_alerts
        for d_msg in evaluate_personal_desk_alerts(quotes=quotes, now_dt=now_dt, day_state=day_state):
            _emit_alert(d_msg, secrets, dry_run=dry_run, no_telegram=no_telegram)
    except Exception as exc:
        print(f"      -> [WARN] Personal Desk alert check failed: {exc}")
    if not day_state.get("TIME_STOP_CHECKED") and now_dt.hour >= 14:
        day_state["TIME_STOP_CHECKED"] = True
        try:
            from web_swing.portfolio_governor import evaluate_time_stops
            for ts_msg in evaluate_time_stops(open_positions=open_positions, quotes=quotes, now_dt=now_dt):
                _emit_alert(ts_msg, secrets, dry_run=dry_run, no_telegram=no_telegram)
        except Exception as exc:
            print(f"      -> [WARN] Time-stop check failed: {exc}")

    # SPRINT3_IPO_LISTING_ENGINE: 09:45 AM+ IEP & 10:00 AM+ Live IPO Listing Calls
    try:
        from web_swing.ipo_desk import evaluate_listing_day_ipos
        for ipo_msg in evaluate_listing_day_ipos(now_dt=now_dt, mood_data=mood_data, day_state=day_state):
            _emit_alert(ipo_msg, secrets, dry_run=dry_run, no_telegram=no_telegram)
    except Exception as exc:
        print(f"      -> [WARN] IPO listing-day check failed: {exc}")

    evaluate_buy_alerts(
        alerts=alerts,
        quotes=quotes,
        open_positions=open_positions,
        risk_cfg=risk_cfg,
        mood_data=mood_data,
        day_state=day_state,
        now_dt=now_dt,
        charts_root=charts_root,
        preferred_chart_date=str(alerts_payload.get("generated_date") or ""),
        secrets=secrets,
        dry_run=dry_run,
        no_telegram=no_telegram,
        instant_confirm=instant_confirm,
    )

    evaluate_open_positions(
        open_positions=open_positions,
        quotes=quotes,
        day_state=day_state,
        now_dt=now_dt,
        secrets=secrets,
        dry_run=dry_run,
        no_telegram=no_telegram,
    )

    save_watcher_state(state_path, state)
    return state, mood_data


def log_buy_position(
    symbol: str,
    price: Optional[float],
    qty: Optional[int],
    positions_path: Path,
    alerts_path: Path,
    today_str: str,
) -> int:
    """Append an OPEN trade row to positions.csv using levels from active_alerts.json."""
    sym = symbol.strip().upper()
    if price is None or price <= 0 or qty is None or qty <= 0:
        print(f"[POS ERROR] --log-buy {sym} requires valid --price (>0) and --qty (>0).")
        return 1

    alerts_payload = load_active_alerts_file(alerts_path)
    matched = next(
        (
            a
            for a in (alerts_payload.get("alerts") or [])
            if isinstance(a, dict) and str(a.get("symbol") or "").strip().upper() == sym
        ),
        None,
    )

    hard_sl = matched.get("hard_sl") if matched else ""
    trail_sl_eod = matched.get("trail_sl_eod") if matched else ""
    target_1 = matched.get("target_1") if matched else ""
    sector = str(matched.get("sector") or "Unknown") if matched else "Unknown"

    if not matched:
        print(
            f"[POS WARN] {sym} not found in {alerts_path}; logging OPEN row without prefilled SL/Target."
        )

    comments, rows = read_positions_table(positions_path)
    new_row = {
        "symbol": sym,
        "entry_date": today_str,
        "entry_price": f"{float(price):.2f}",
        "qty": str(int(qty)),
        "hard_sl": f"{float(hard_sl):.2f}" if _to_float(hard_sl) is not None else "",
        "trail_sl_eod": f"{float(trail_sl_eod):.2f}" if _to_float(trail_sl_eod) is not None else "",
        "target_1": f"{float(target_1):.2f}" if _to_float(target_1) is not None else "",
        "trail_ma": "10EMA",
        "sector": sector,
        "status": "OPEN",
        "notes": "Logged via --log-buy",
    }
    rows.append(new_row)
    write_positions_table(positions_path, comments, rows)
    print(
        f"[POS] Logged OPEN: {sym} | Entry ₹{new_row['entry_price']} x {new_row['qty']} | "
        f"HardSL ₹{new_row['hard_sl'] or 'N/A'} | EODTrail ₹{new_row['trail_sl_eod'] or 'N/A'} | "
        f"T1 ₹{new_row['target_1'] or 'N/A'} | Sector: {sector} -> {positions_path}"
    )
    return 0


def close_position(symbol: str, positions_path: Path) -> int:
    """Mark matching OPEN row(s) for symbol as CLOSED in positions.csv."""
    sym = symbol.strip().upper()
    comments, rows = read_positions_table(positions_path)
    closed_cnt = 0
    for r in rows:
        if str(r.get("symbol") or "").strip().upper() == sym and str(r.get("status") or "").strip().upper() in ("OPEN", ""):
            r["status"] = "CLOSED"
            closed_cnt += 1

    if closed_cnt == 0:
        print(f"[POS] No OPEN row found for {sym} in {positions_path}.")
        return 0

    write_positions_table(positions_path, comments, rows)
    print(f"[POS] Marked {closed_cnt} OPEN row(s) for {sym} as CLOSED in {positions_path}.")
    return 0


def _parse_simulated_prices(items: list[str]) -> dict[str, float]:
    out: dict[str, float] = {}
    for item in items:
        if "=" not in item:
            raise ValueError(f"Invalid --simulate-price '{item}', expected SYMBOL=PRICE.")
        sym_raw, price_raw = item.split("=", 1)
        sym = sym_raw.strip().upper()
        price = float(price_raw.strip())
        if not sym or price <= 0 or not math.isfinite(price):
            raise ValueError(f"Invalid --simulate-price '{item}'.")
        out[sym] = price
    return out


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Phase 3B: Anti-Snake Live Swing Watcher & Telegram Bot")
    parser.add_argument("--interval", type=int, default=300, help="Polling interval in seconds (default: 300).")
    parser.add_argument("--once", action="store_true", help="Run a single evaluation cycle and exit.")
    parser.add_argument("--dry-run", action="store_true", help="Print Telegram payloads without sending.")
    parser.add_argument(
        "--instant-confirm",
        action="store_true",
        help="Bypass 2-cycle Anti-Snake wait ONLY for --once --dry-run testing.",
    )
    parser.add_argument(
        "--simulate-price",
        action="append",
        default=[],
        help="Override LTP for off-hours simulation as SYMBOL=PRICE (repeatable).",
    )
    parser.add_argument(
        "--simulate-time",
        type=str,
        default=None,
        help="Override IST clock time as HH:MM (e.g., 15:15) for simulation.",
    )
    parser.add_argument(
        "--simulate-mood",
        type=str,
        default=None,
        choices=("BULLISH", "CAUTIOUS", "RISK_OFF"),
        help="Override Market Mood state in dry-run/test mode.",
    )
    parser.add_argument("--no-telegram", action="store_true", help="Suppress Telegram notifications.")
    parser.add_argument("--log-buy", type=str, default=None, help="Log a new OPEN trade for SYMBOL into positions.csv.")
    parser.add_argument("--price", type=float, default=None, help="Entry fill price for --log-buy.")
    parser.add_argument("--qty", type=int, default=None, help="Filled share quantity for --log-buy.")
    parser.add_argument("--close-pos", type=str, default=None, help="Mark OPEN position(s) for SYMBOL as CLOSED.")
    parser.add_argument("--alerts", type=Path, default=ROOT_DIR / "data/active_alerts.json")
    parser.add_argument("--positions", type=Path, default=ROOT_DIR / "data/positions.csv")
    parser.add_argument("--risk-config", type=Path, default=ROOT_DIR / "config/risk.json")
    parser.add_argument("--holidays", type=Path, default=ROOT_DIR / "config/nse_holidays.json")
    parser.add_argument("--state-file", type=Path, default=ROOT_DIR / "data/watcher_state.json")
    parser.add_argument("--offset-file", type=Path, default=ROOT_DIR / "data/telegram_offset.json")
    parser.add_argument("--ledger-db", type=Path, default=ROOT_DIR / "data/signal_ledger.db")
    parser.add_argument("--raw-dir", type=Path, default=ROOT_DIR / "data/raw")
    parser.add_argument("--charts-dir", type=Path, default=ROOT_DIR / "reports/charts")
    return parser.parse_args()


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

    args = parse_args()
    cur_dt = now_ist(args.simulate_time)
    today_str = f"{cur_dt:%Y-%m-%d}"

    if args.log_buy:
        return log_buy_position(
            symbol=args.log_buy,
            price=args.price,
            qty=args.qty,
            positions_path=args.positions,
            alerts_path=args.alerts,
            today_str=today_str,
        )
    if args.close_pos:
        return close_position(symbol=args.close_pos, positions_path=args.positions)

    sim_prices = _parse_simulated_prices(args.simulate_price)
    test_mode = bool(args.dry_run or sim_prices or args.simulate_mood)
    instant_confirm = bool(args.instant_confirm and args.dry_run and args.once)
    sim_mood = args.simulate_mood if test_mode else None

    holidays = load_holidays(args.holidays)
    secrets = load_secrets(ROOT_DIR / "config/secrets.json", ROOT_DIR / "config/secrets.example.json")

    if not test_mode:
        if cur_dt.weekday() >= 5:
            print(f"[WATCHER] {today_str} is a weekend. Market closed — exiting cleanly.")
            return 0
        if today_str in holidays:
            print(f"[WATCHER] {today_str} is an NSE holiday ({holidays[today_str]}). Exiting cleanly.")
            return 0
        if cur_dt.time() > MARKET_ALERT_END:
            print(f"[WATCHER] {cur_dt:%H:%M IST} is past 15:25 IST close window. Exiting cleanly.")
            return 0
        if args.once and cur_dt.time() < MARKET_ALERT_START:
            print(f"[WATCHER] {cur_dt:%H:%M IST} is before 09:30 IST post-open guard. Exiting cleanly.")
            return 0
        if cur_dt.time() < PREMARKET_WAIT_START:
            print(f"[WATCHER] {cur_dt:%H:%M IST} is before 08:30 IST pre-market window. Exiting cleanly.")
            return 0

    def _quote_lookup_cb(syms: list[str]) -> dict[str, dict[str, Any]]:
        q_map, _ = fetch_live_quotes(syms, raw_dir=args.raw_dir, simulated_prices=sim_prices)
        return q_map

    while True:
        cur_dt = now_ist(args.simulate_time)
        if not test_mode:
            if cur_dt.time() > MARKET_ALERT_END:
                print(f"[WATCHER] {cur_dt:%H:%M IST} passed 15:25 IST. Stopping watcher for today.")
                return 0
            if cur_dt.time() < MARKET_ALERT_START:
                target_open = cur_dt.replace(hour=9, minute=30, second=5, microsecond=0)
                wait_sec = max(1.0, (target_open - cur_dt).total_seconds())
                print(
                    f"[WATCHER] {cur_dt:%H:%M IST} — Waiting for 09:30 IST market open filter... "
                    f"(sleeping {int(wait_sec)}s until 09:30:05 IST)"
                )
                time_mod.sleep(wait_sec)
                continue

        state_data, mood_data = run_cycle(
            now_dt=cur_dt,
            alerts_path=args.alerts,
            positions_path=args.positions,
            risk_path=args.risk_config,
            state_path=args.state_file,
            raw_dir=args.raw_dir,
            charts_root=args.charts_dir,
            secrets=secrets,
            simulated_prices=sim_prices,
            simulated_mood=sim_mood,
            dry_run=args.dry_run,
            no_telegram=args.no_telegram,
            instant_confirm=instant_confirm,
        )

        if args.once:
            return 0

        poll_end = time_mod.time() + max(10, args.interval)
        while time_mod.time() < poll_end:
            now_loop = now_ist(args.simulate_time)
            if not test_mode and now_loop.time() > MARKET_ALERT_END:
                print(f"[WATCHER] {now_loop:%H:%M IST} passed 15:25 IST. Stopping watcher for today.")
                return 0
            if not args.dry_run and not args.no_telegram:
                poll_telegram_commands(
                    secrets=secrets,
                    offset_path=args.offset_file,
                    now_dt=now_loop,
                    alerts_path=args.alerts,
                    positions_path=args.positions,
                    risk_path=args.risk_config,
                    ledger_db=args.ledger_db,
                    state_data=state_data,
                    mood_data=mood_data,
                    quote_fetcher=_quote_lookup_cb,
                    raw_dir=args.raw_dir,
                    long_poll_timeout=8,
                    dry_run=False,
                )
                time_mod.sleep(2)
            else:
                remaining = max(0.0, poll_end - time_mod.time())
                time_mod.sleep(min(10.0, remaining))


if __name__ == "__main__":
    raise SystemExit(main())
