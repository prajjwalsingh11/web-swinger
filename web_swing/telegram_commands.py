"""Two-way Telegram bot command listener & interactive trade manager."""

from __future__ import annotations

import argparse
import html
import json
import math
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

import requests

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from web_swing.market_mood import fetch_market_mood, format_mood_compact
from web_swing.notifier import load_secrets, send_telegram_message
from web_swing.position_manager import (
    _to_float,
    load_active_alerts_file,
    load_open_positions_rows,
    load_risk_config,
    read_positions_table,
    save_observation_mode,
    write_positions_table,
)
from web_swing.signal_ledger import record_closed_trade
from web_swing.stock_simulator import format_sim_telegram_html, simulate_stock


def _load_offset(offset_path: Path) -> int:
    if not offset_path.exists():
        return 0
    try:
        data = json.loads(offset_path.read_text(encoding="utf-8"))
        return int(data.get("last_update_id") or 0)
    except Exception:
        return 0


def _save_offset(offset_path: Path, last_update_id: int) -> None:
    offset_path.parent.mkdir(parents=True, exist_ok=True)
    offset_path.write_text(json.dumps({"last_update_id": int(last_update_id)}, indent=2), encoding="utf-8")


def _format_help_reply() -> str:
    return "\n".join(
        [
            "<b>🕷️ WebSwinger Bot Commands</b>",
            "- <code>/status</code> — Live Market Mood, alerts &amp; open P&amp;L",
            "- <code>/check SYMBOL</code> — Live chase check (Buy Zone / Extended / Wait)",
            "- <code>/review SYMBOL</code> — Fundamental + history/volume stock review",
            "- <code>/desk</code> — View/manage personal SWING &amp; LONG_TERM holdings/watchlist",
            "- <code>/postmortem</code> — Live signal win rate &amp; post-tax expectancy",
            "- <code>/ipo [allot NAME QTY]</code> — Mainboard IPOs, Expected Gains &amp; allotment tracker",
            "- <code>/migrate SYMBOL long|swing</code> — Move holding cleanly between Swing &amp; Long-Term (ledger-safe)",
            "💬 <i>Or just chat naturally (typos OK): e.g. \"I hold BEL at 290 for long term\"</i>",
            "- <code>/buy SYMBOL PRICE QTY</code> — Log OPEN trade with GTT SL/T1",
            "- <code>/add SYMBOL PRICE QTY</code> — Pyramid into OPEN trade &amp; trail SL",
            "- <code>/sell SYMBOL PRICE QTY|all</code> — Log partial/full exit to ledger",
            "- <code>/sl SYMBOL HARD_SL [TRAIL_SL]</code> — Update GTT stops",
            "- <code>/sim SYMBOL</code> — 3Y historical simulation &amp; Snake Score",
            "- <code>/paper on|off</code> — Toggle [OBSERVATION / PAPER] mode",
            "- <code>/help</code> — Show this command list",
        ]
    )


def _handle_status(
    now_dt: datetime,
    alerts_path: Path,
    positions_path: Path,
    risk_path: Path,
    state_data: dict[str, Any],
    mood_data: Optional[dict[str, Any]],
    quote_fetcher: Optional[Callable[[list[str]], dict[str, dict[str, Any]]]],
    raw_dir: Path,
) -> str:
    today_str = f"{now_dt:%Y-%m-%d}"
    day_state = state_data.get(today_str) or {}
    alerts_state = day_state.get("alerts") or {}
    alerts_payload = load_active_alerts_file(alerts_path)
    alerts = [a for a in (alerts_payload.get("alerts") or []) if isinstance(a, dict)]
    open_positions = load_open_positions_rows(positions_path)
    risk_cfg = load_risk_config(risk_path)
    mode_lbl = "OBSERVATION / PAPER" if risk_cfg.get("observation_mode", True) else "LIVE TRADING"

    if mood_data is None:
        mood_data = fetch_market_mood(raw_dir=raw_dir)

    pos_syms = [p["symbol"] for p in open_positions]
    quotes: dict[str, dict[str, Any]] = {}
    if pos_syms and quote_fetcher is not None:
        try:
            quotes = quote_fetcher(pos_syms)
        except Exception:
            quotes = {}

    ms = str(mood_data.get("mood_state") or "BULLISH").upper()
    plain_mood = "Healthy / Green" if ms == "BULLISH" else ("Cautious" if ms == "CAUTIOUS" else "Risk-Off (pausing buys)")
    lines = [
        f"📊 <b>Quick Status — {now_dt:%H:%M} IST</b> ({html.escape(mode_lbl)})",
        f"Market looks <b>{plain_mood}</b>. Watching <b>{len(alerts)}</b> breakout stock(s) &amp; <b>{len(open_positions)}</b> open trade(s).",
        "",
        f"<b>Stocks Watched ({len(alerts)}):</b>",
    ]
    if not alerts:
        lines.append("• None")
    else:
        for a in alerts:
            sym = str(a.get("symbol") or "").upper()
            st = alerts_state.get(sym) or {}
            if st.get("BUY_FIRED"):
                status_tag = "BUY CONFIRMED"
            elif st.get("GAP_TRAP_MUTED"):
                status_tag = "SKIPPED (GAP-UP)"
            elif st.get("HEAT_CAP_MUTED"):
                status_tag = "SKIPPED (RISK CAP)"
            elif st.get("SECTOR_HEADWIND_MUTED"):
                status_tag = "SKIPPED (WEAK SECTOR)"
            elif st.get("armed"):
                status_tag = f"EARLY WATCH ({st.get('armed_cycles', 1)}/2)"
            else:
                status_tag = "WAITING"
            lines.append(
                f"• <b>{html.escape(sym)}</b> [{status_tag}] — "
                f"starts above ₹{float(a.get('entry_trigger') or 0):.2f}, skip above ₹{float(a.get('max_chase_price') or 0):.2f}"
            )

    lines.extend(["", f"<b>Your Open Trades ({len(open_positions)}):</b>"])
    if not open_positions:
        lines.append("• None")
    else:
        for p in open_positions:
            sym = p["symbol"]
            ep = p.get("entry_price") or 0.0
            qty = int(p.get("qty") or 0)
            ltp = (quotes.get(sym) or {}).get("ltp")
            if ltp is not None and ep > 0:
                pnl_rs = (float(ltp) - ep) * qty
                pnl_pct = ((float(ltp) - ep) / ep) * 100.0
                ltp_txt = f"Now ₹{float(ltp):.2f} ({pnl_pct:+.2f}% / ₹{pnl_rs:+,.0f})"
            else:
                ltp_txt = f"Bought ₹{ep:.2f}"
            hsl = f"₹{p['hard_sl']:.2f}" if p.get("hard_sl") else "N/A"
            tsl = f"₹{p['trail_sl_eod']:.2f}" if p.get("trail_sl_eod") else "N/A"
            t1 = f"₹{p['target_1']:.2f}" if p.get("target_1") else "N/A"
            lines.append(
                f"• <b>{html.escape(sym)}</b> x{qty}: {ltp_txt} | SL {hsl} | Trail {tsl} | Target {t1}"
            )

    lines.extend(["", f"📋 <b>Proof:</b> {now_dt:%Y-%m-%d} | {html.escape(format_mood_compact(mood_data))}"])
    return "\n".join(lines)


def _is_duplicate_fill(
    row: dict[str, Any],
    price: float,
    qty: int,
    today_str: str,
) -> bool:
    """True when an OPEN row matches today's entry_date, exact qty, and entry_price within 0.1%."""
    row_date = str(row.get("entry_date") or "").strip()[:10]
    if not row_date or row_date != today_str:
        return False
    row_qty = int(round(_to_float(row.get("qty")) or 0))
    row_px = _to_float(row.get("entry_price")) or 0.0
    if row_qty != qty or row_px <= 0:
        return False
    return abs(row_px - price) / row_px <= 0.001


def _handle_buy(
    parts: list[str],
    now_dt: datetime,
    alerts_path: Path,
    positions_path: Path,
    ledger_db: Optional[Path] = None,
) -> str:
    if len(parts) < 4:
        return "Usage: <code>/buy SYMBOL PRICE QTY</code> (e.g. <code>/buy MCX 4185 2</code>)"

    has_force = len(parts) >= 5 and parts[-1].strip().lower() == "force"
    sym = parts[1].strip().upper()
    price = _to_float(parts[2])
    qty_f = _to_float(parts[3])
    qty = int(round(qty_f)) if qty_f is not None else 0
    if not sym or price is None or price <= 0 or qty <= 0:
        return "❌ Invalid arguments. Usage: <code>/buy SYMBOL PRICE QTY</code>"

    today_str = f"{now_dt:%Y-%m-%d}"
    comments, rows = read_positions_table(positions_path)
    open_row = next(
        (
            r
            for r in rows
            if str(r.get("symbol") or "").strip().upper() == sym
            and str(r.get("status") or "").strip().upper() in ("OPEN", "")
        ),
        None,
    )
    if open_row is not None:
        if _is_duplicate_fill(open_row, price, qty, today_str) and not has_force:
            return (
                f"🛑 <b>DUPLICATE FILL BLOCKED: {html.escape(sym)}</b>\n"
                f"An identical OPEN row already exists for <b>{today_str}</b> "
                f"({qty} sh @ ₹{float(_to_float(open_row.get('entry_price')) or price):.2f} within ±0.1%). "
                f"Automatic doubling prevented to protect position sizing.\n\n"
                f"If this is truly a second identical execution, confirm explicitly with:\n"
                f"<code>/add {html.escape(sym)} {price:.2f} {qty} force</code>"
            )
        return (
            f"⚠️ <code>{html.escape(sym)}</code> is already OPEN. "
            f"Use <code>/add {html.escape(sym)} {price:.2f} {qty}"
            f"{' force' if has_force else ''}</code> to average/pyramid."
        )

    alerts_payload = load_active_alerts_file(alerts_path)
    matched = next(
        (
            a
            for a in (alerts_payload.get("alerts") or [])
            if isinstance(a, dict) and str(a.get("symbol") or "").strip().upper() == sym
        ),
        None,
    )

    if matched:
        hard_sl = _to_float(matched.get("hard_sl")) or round(price * 0.94, 2)
        trail_sl_eod = _to_float(matched.get("trail_sl_eod")) or round(price * 0.965, 2)
        target_1 = _to_float(matched.get("target_1")) or round(price + 2.0 * (price - hard_sl), 2)
        sector = str(matched.get("sector") or "").strip() or "Unknown"
        src_note = "active_alerts.json"
    else:
        hard_sl = round(price * 0.94, 2)
        trail_sl_eod = round(price * 0.965, 2)
        target_1 = round(price + 2.0 * (price - hard_sl), 2)
        sector = "Unknown"
        src_note = "default 6% SL / 2R T1"

    if not sector or sector.lower() == "unknown":
        from web_swing.position_manager import resolve_position_sector
        sector = resolve_position_sector(sym, ledger_db=ledger_db)

    rows.append(
        {
            "symbol": sym,
            "entry_date": today_str,
            "entry_price": f"{price:.2f}",
            "qty": str(qty),
            "hard_sl": f"{hard_sl:.2f}",
            "trail_sl_eod": f"{trail_sl_eod:.2f}",
            "target_1": f"{target_1:.2f}",
            "trail_ma": "10EMA",
            "sector": sector,
            "status": "OPEN",
            "notes": f"Logged via /buy ({src_note})",
        }
    )
    write_positions_table(positions_path, comments, rows)
    risk_rs = max(0.0, (price - hard_sl) * qty)

    return "\n".join(
        [
            f"✅ <b>TRADE SAVED: {html.escape(sym)}</b>",
            f"Place a GTT Safety Stop-Loss at <b>₹{hard_sl:.2f}</b> and First Profit Target (book half) at <b>₹{target_1:.2f}</b> in your broker.",
            "",
            f"📋 <b>Proof:</b> Entry ₹{price:.2f} x {qty} | Max Risk ₹{risk_rs:,.0f} | 3:15 PM Trail ₹{trail_sl_eod:.2f} | Sector: {html.escape(sector)}",
        ]
    )


def _handle_add(
    parts: list[str],
    positions_path: Path,
    now_dt: Optional[datetime] = None,
) -> str:
    if len(parts) < 4:
        return "Usage: <code>/add SYMBOL PRICE QTY</code> (e.g. <code>/add MCX 4250 1</code>)"

    has_force = len(parts) >= 5 and parts[-1].strip().lower() == "force"
    sym = parts[1].strip().upper()
    add_price = _to_float(parts[2])
    qty_f = _to_float(parts[3])
    add_qty = int(round(qty_f)) if qty_f is not None else 0
    if not sym or add_price is None or add_price <= 0 or add_qty <= 0:
        return "❌ Invalid arguments. Usage: <code>/add SYMBOL PRICE QTY</code>"

    comments, rows = read_positions_table(positions_path)
    target_row = next(
        (
            r
            for r in rows
            if str(r.get("symbol") or "").strip().upper() == sym
            and str(r.get("status") or "").strip().upper() in ("OPEN", "")
        ),
        None,
    )
    if target_row is None:
        return f"⚠️ No OPEN position found for <code>{html.escape(sym)}</code>. Use <code>/buy {html.escape(sym)} {add_price:.2f} {add_qty}</code> first."

    from datetime import timedelta, timezone
    ref_dt = now_dt or datetime.now(timezone(timedelta(hours=5, minutes=30)))
    today_str = f"{ref_dt:%Y-%m-%d}"
    if _is_duplicate_fill(target_row, add_price, add_qty, today_str) and not has_force:
        old_px_s = _to_float(target_row.get("entry_price")) or add_price
        return (
            f"🛑 <b>DUPLICATE ADD BLOCKED: {html.escape(sym)}</b>\n"
            f"Matches existing OPEN row on <b>{today_str}</b> ({add_qty} sh @ ₹{old_px_s:.2f} within ±0.1%). "
            f"Blocked to avoid accidental doubling.\n\n"
            f"If this is genuinely a second identical fill, re-send:\n"
            f"<code>/add {html.escape(sym)} {add_price:.2f} {add_qty} force</code>"
        )

    old_entry = _to_float(target_row.get("entry_price")) or add_price
    old_qty = int(round(_to_float(target_row.get("qty")) or 0))
    old_hard_sl = _to_float(target_row.get("hard_sl")) or round(old_entry * 0.94, 2)

    if old_qty <= 0:
        old_qty = 0

    new_qty = old_qty + add_qty
    new_avg = round(((old_entry * old_qty) + (add_price * add_qty)) / new_qty, 2)

    orig_risk_rs = max(0.0, (old_entry - old_hard_sl) * old_qty) if old_entry > old_hard_sl else round(old_entry * 0.06 * old_qty, 2)
    budget_sl = round(new_avg - (orig_risk_rs / new_qty), 2) if new_qty > 0 else old_hard_sl
    suggested_sl = max(old_hard_sl, budget_sl)
    if add_price >= old_entry * 1.04 and suggested_sl < old_entry < add_price * 0.97:
        suggested_sl = round(old_entry, 2)
    if suggested_sl >= add_price:
        suggested_sl = round(add_price * 0.96, 2)

    target_row["entry_price"] = f"{new_avg:.2f}"
    target_row["qty"] = str(new_qty)
    target_row["hard_sl"] = f"{suggested_sl:.2f}"
    prev_notes = str(target_row.get("notes") or "").strip()
    add_note = f"+{add_qty}@{add_price:.2f}"
    target_row["notes"] = f"{prev_notes}; {add_note}".strip("; ")

    write_positions_table(positions_path, comments, rows)
    new_risk_rs = max(0.0, (new_avg - suggested_sl) * new_qty)

    return "\n".join(
        [
            f"➕ <b>SHARES ADDED: {html.escape(sym)}</b>",
            f"Your new average price is <b>₹{new_avg:.2f}</b> ({new_qty} shares total). Update your broker GTT Stop-Loss up to <b>₹{suggested_sl:.2f}</b> to stay safe.",
            "",
            f"📋 <b>Proof:</b> Old ₹{old_entry:.2f} (x{old_qty}) → New ₹{new_avg:.2f} (x{new_qty}) | SL ₹{old_hard_sl:.2f} → ₹{suggested_sl:.2f} | Risk ₹{new_risk_rs:,.0f} (orig ₹{orig_risk_rs:,.0f})",
        ]
    )


def _handle_sell(
    parts: list[str],
    now_dt: datetime,
    positions_path: Path,
    ledger_db: Path,
) -> str:
    if len(parts) < 4:
        return "Usage: <code>/sell SYMBOL PRICE QTY|all</code> (e.g. <code>/sell MCX 4663 1</code>)"

    sym = parts[1].strip().upper()
    exit_price = _to_float(parts[2])
    qty_token = parts[3].strip().lower()
    if not sym or exit_price is None or exit_price <= 0:
        return "❌ Invalid arguments. Usage: <code>/sell SYMBOL PRICE QTY|all</code>"

    comments, rows = read_positions_table(positions_path)
    target_row = next(
        (
            r
            for r in rows
            if str(r.get("symbol") or "").strip().upper() == sym
            and str(r.get("status") or "").strip().upper() in ("OPEN", "")
        ),
        None,
    )
    if target_row is None:
        return f"⚠️ No OPEN position found for <code>{html.escape(sym)}</code>."

    open_qty = int(round(_to_float(target_row.get("qty")) or 0))
    entry_price = _to_float(target_row.get("entry_price")) or exit_price
    hard_sl = _to_float(target_row.get("hard_sl")) or 0.0
    entry_date = str(target_row.get("entry_date") or "")
    sector = str(target_row.get("sector") or "Unknown")

    if qty_token == "all":
        sell_qty = open_qty
    else:
        q_f = _to_float(qty_token)
        sell_qty = int(round(q_f)) if q_f is not None else 0

    if sell_qty <= 0 or open_qty <= 0:
        return "❌ Invalid sell quantity."

    if sell_qty >= open_qty:
        sold_qty = open_qty
        rem_qty = 0
        exit_type = "FULL_EXIT"
        target_row["status"] = "CLOSED"
        target_row["qty"] = str(open_qty)
        prev_notes = str(target_row.get("notes") or "").strip()
        target_row["notes"] = f"{prev_notes}; Closed {sold_qty}@{exit_price:.2f}".strip("; ")
    else:
        sold_qty = sell_qty
        rem_qty = open_qty - sold_qty
        exit_type = "PARTIAL_EXIT"
        target_row["qty"] = str(rem_qty)
        prev_notes = str(target_row.get("notes") or "").strip()
        target_row["notes"] = f"{prev_notes}; Partial -{sold_qty}@{exit_price:.2f}".strip("; ")

    write_positions_table(positions_path, comments, rows)

    pnl = record_closed_trade(
        db_path=ledger_db,
        symbol=sym,
        entry_date=entry_date,
        exit_date=f"{now_dt:%Y-%m-%d}",
        entry_price=entry_price,
        exit_price=exit_price,
        qty=sold_qty,
        exit_type=exit_type,
        sector=sector,
        notes=f"Telegram /sell ({exit_type})",
    )

    net_rs = pnl["net_pnl_rs"]
    outcome_word = "profit" if net_rs >= 0 else "loss"
    action_line = (
        f"You locked in a net {outcome_word} of <b>₹{net_rs:+,.2f}</b> on {sold_qty} share(s)."
        + (f" {rem_qty} share(s) still open." if rem_qty > 0 else " Trade is now closed.")
    )
    lines = [
        f"💰 <b>{exit_type.replace('_', ' ')}: {html.escape(sym)}</b>",
        action_line,
    ]
    if rem_qty > 0 and exit_price > entry_price and hard_sl < entry_price:
        lines.append(
            f"📌 Next step: Move Stop-Loss to your buy price for a risk-free ride via <code>/sl {html.escape(sym)} {entry_price:.2f}</code>"
        )
    lines.extend(
        [
            "",
            f"📋 <b>Proof:</b> Sold {sold_qty} @ ₹{exit_price:.2f} vs Avg ₹{entry_price:.2f} | Gross ₹{pnl['gross_pnl_rs']:+,.2f} ({pnl['gross_pnl_pct']:+.2f}%) | Net ₹{net_rs:+,.2f}",
        ]
    )
    if rem_qty == 0:
        lines.append("Saved to signal_ledger.db.")

    return "\n".join(lines)


def _handle_sl(parts: list[str], positions_path: Path) -> str:
    if len(parts) < 3:
        return "Usage: <code>/sl SYMBOL NEW_HARD_SL [NEW_TRAIL_SL]</code>"

    sym = parts[1].strip().upper()
    new_hard_sl = _to_float(parts[2])
    new_trail_sl = _to_float(parts[3]) if len(parts) >= 4 else None
    if not sym or new_hard_sl is None or new_hard_sl <= 0:
        return "❌ Invalid arguments. Usage: <code>/sl SYMBOL NEW_HARD_SL [NEW_TRAIL_SL]</code>"

    comments, rows = read_positions_table(positions_path)
    target_row = next(
        (
            r
            for r in rows
            if str(r.get("symbol") or "").strip().upper() == sym
            and str(r.get("status") or "").strip().upper() in ("OPEN", "")
        ),
        None,
    )
    if target_row is None:
        return f"⚠️ No OPEN position found for <code>{html.escape(sym)}</code>."

    target_row["hard_sl"] = f"{new_hard_sl:.2f}"
    if new_trail_sl is not None and new_trail_sl > 0:
        target_row["trail_sl_eod"] = f"{new_trail_sl:.2f}"
    write_positions_table(positions_path, comments, rows)

    trail_txt = f" and 3:15 PM Trail to <b>₹{new_trail_sl:.2f}</b>" if (new_trail_sl is not None and new_trail_sl > 0) else ""
    proof_trail = f" | Trail ₹{new_trail_sl:.2f}" if (new_trail_sl is not None and new_trail_sl > 0) else ""
    return (
        f"🛡️ <b>STOP-LOSS UPDATED: {html.escape(sym)}</b>\n"
        f"Safety Stop-Loss saved at <b>₹{new_hard_sl:.2f}</b>{trail_txt}. Remember to match this in your broker GTT.\n\n"
        f"📋 <b>Proof:</b> Hard SL ₹{new_hard_sl:.2f}{proof_trail}"
    )


def _handle_paper(parts: list[str], risk_path: Path) -> str:
    if len(parts) < 2 or parts[1].strip().lower() not in ("on", "off"):
        cur = load_risk_config(risk_path).get("observation_mode", True)
        cur_s = "ON (Observation/Paper)" if cur else "OFF (Live Trading)"
        return f"Current Paper mode: <b>{cur_s}</b>. Usage: <code>/paper on|off</code>"

    enabled = parts[1].strip().lower() == "on"
    save_observation_mode(risk_path, enabled)
    label = "ON ([OBSERVATION / PAPER] tag active)" if enabled else "OFF (LIVE TRADING mode)"
    return f"⚙️ Observation/Paper mode set to <b>{label}</b>."


def _handle_check(
    parts: list[str],
    alerts_path: Path,
    risk_path: Path,
    quote_fetcher: Optional[Callable[[list[str]], dict[str, dict[str, Any]]]] = None,
    raw_dir: Path = Path("data/raw"),
) -> str:
    """Instant meeting-latency check: is SYMBOL still in the buy zone, extended, or blocked?"""
    if len(parts) < 2:
        return "Usage: <code>/check SYMBOL</code> (e.g. <code>/check MCX</code> or <code>/check krishna defence</code>)"

    from web_swing.position_manager import load_active_alerts_file, load_risk_config
    from web_swing.symbol_resolver import format_resolution_prompt_html, resolve_symbol

    alerts_data = load_active_alerts_file(alerts_path) if alerts_path.exists() else {"alerts": []}
    watched_set = {str(a.get("symbol") or "").strip().upper() for a in (alerts_data.get("alerts") or []) if a.get("symbol")}
    raw_query = " ".join(parts[1:]).strip()  # SPRINT1_CHECK_RESOLVER
    res = resolve_symbol(raw_query, preferred_symbols=watched_set)
    if res.get("status") != "resolved":
        return format_resolution_prompt_html(res, cmd="/check")
    sym = res["symbol"]
    resolved_banner = (
        f"🔎 <i>Matched \"{html.escape(raw_query)}\" → <b>{html.escape(sym)}</b> ({html.escape(res.get('name') or sym)})</i>\n"
        if not res.get("exact")
        else ""
    )
    risk_cfg = load_risk_config(risk_path)
    match = next(
        (a for a in (alerts_data.get("alerts") or []) if str(a.get("symbol") or "").strip().upper() == sym),
        None,
    )

    quotes: dict[str, dict[str, Any]] = {}
    if quote_fetcher is not None:
        try:
            quotes = quote_fetcher([sym]) or {}
        except Exception:
            quotes = {}
    if not quotes:
        try:
            from web_swing.live_watcher import fetch_live_quotes
            quotes, _ = fetch_live_quotes([sym], raw_dir=raw_dir)
        except Exception:
            quotes = {}

    q = quotes.get(sym) or {}
    ltp = q.get("ltp") or q.get("last_price") or q.get("price")
    ltp_f = float(ltp) if ltp is not None else None

    if match is None:
        if ltp_f is None:
            return f"ℹ️ <b>{html.escape(sym)}</b> is not on today's watchlist, and live quote fetch failed."
        return resolved_banner + (
            f"ℹ️ <b>CHECK: {html.escape(sym)}</b> — Not on today's watchlist.\n"
            f"Live LTP: <b>₹{ltp_f:,.2f}</b> (use <code>/sim {html.escape(sym)}</code> for 3Y DNA)."
        )

    if match.get("shield_blocked"):
        reason = str(match.get("shield_reason") or "Pre-Market Shield block")
        return (
            f"🛡️ <b>CHECK: {html.escape(sym)} — BLOCKED TODAY</b>\n"
            f"Skip this trade: {html.escape(reason)}"
        )

    trig = float(match.get("entry_trigger") or 0.0)
    max_chase = float(match.get("max_chase_price") or 0.0)
    hard_sl = float(match.get("hard_sl") or 0.0)
    t1 = float(match.get("target_1") or 0.0)

    if ltp_f is None:
        return (
            f"⚠️ <b>CHECK: {html.escape(sym)}</b> — Could not fetch live price right now.\n"
            f"📋 <b>Proof:</b> Trigger ₹{trig:,.2f} | Max Chase ₹{max_chase:,.2f} | SL ₹{hard_sl:,.2f}"
        )

    capital = float(risk_cfg.get("trading_capital", 50000.0))
    risk_pct = float(risk_cfg.get("risk_per_trade_pct", 1.0))
    max_pos_pct = float(risk_cfg.get("max_position_pct", 20.0))
    risk_budget = capital * (risk_pct / 100.0)
    max_pos_rs = capital * (max_pos_pct / 100.0)
    per_share_risk = max(ltp_f - hard_sl, 0.01)
    live_qty = min(int(risk_budget // per_share_risk), int(max_pos_rs // max(ltp_f, 0.01)))
    live_qty = max(live_qty, 0)

    if ltp_f < trig:
        gap_pct = ((trig - ltp_f) / trig) * 100.0 if trig > 0 else 0.0
        header = f"⏳ <b>CHECK: {html.escape(sym)} — WAIT (BELOW TRIGGER)</b>"
        summary = f"Still <b>{gap_pct:.2f}%</b> below buy trigger ₹{trig:,.2f}. Wait for breakout confirmation."
    elif max_chase > 0 and ltp_f > max_chase:
        ext_pct = ((ltp_f - max_chase) / max_chase) * 100.0
        header = f"⛔ <b>CHECK: {html.escape(sym)} — EXTENDED (SKIP)</b>"
        summary = f"Price is <b>+{ext_pct:.2f}%</b> above max chase ₹{max_chase:,.2f}. Do not chase late."
    else:
        above_pct = ((ltp_f - trig) / trig) * 100.0 if trig > 0 else 0.0
        room_pct = ((max_chase - ltp_f) / ltp_f) * 100.0 if max_chase > 0 and ltp_f > 0 else 0.0
        header = f"🟢 <b>CHECK: {html.escape(sym)} — STILL IN BUY ZONE</b>"
        summary = (
            f"Live price is +{above_pct:.2f}% above trigger ({room_pct:.2f}% room left to max chase). "
            f"Live sized qty: <b>{live_qty} sh</b> (Risk ~₹{live_qty * per_share_risk:,.0f})."
        )

    return resolved_banner + "\n".join(
        [
            header,
            summary,
            "",
            f"📋 <b>Proof:</b> LTP ₹{ltp_f:,.2f} | Trigger ₹{trig:,.2f} | Max Chase ₹{max_chase:,.2f} | SL ₹{hard_sl:,.2f} | T1 ₹{t1:,.2f}",
        ]
    )


def handle_telegram_command(
    text: str,
    now_dt: datetime,
    alerts_path: Path,
    positions_path: Path,
    risk_path: Path,
    ledger_db: Path,
    state_data: Optional[dict[str, Any]] = None,
    mood_data: Optional[dict[str, Any]] = None,
    quote_fetcher: Optional[Callable[[list[str]], dict[str, dict[str, Any]]]] = None,
    raw_dir: Path = Path("data/raw"),
) -> str:
    """Dispatch a single Telegram bot command and return an HTML reply string."""
    parts = [p for p in (text or "").strip().split() if p]
    if not parts:
        return _format_help_reply()

    raw_stripped = (text or "").strip()
    if not raw_stripped.startswith("/"):
        # WAVE2_NATURAL_AND_DESK_CMDS
        from web_swing.ev_agent import handle_natural_message
        return handle_natural_message(
            text=raw_stripped,
            now_dt=now_dt,
            alerts_path=alerts_path,
            positions_path=positions_path,
            risk_path=risk_path,
            ledger_db=ledger_db,
            command_dispatcher=handle_telegram_command,
            state_data=state_data,
            mood_data=mood_data,
            quote_fetcher=quote_fetcher,
            raw_dir=raw_dir,
        )

    cmd = parts[0].split("@", 1)[0].lower()
    if cmd == "/help":
        return _format_help_reply()
    if cmd == "/status":
        return _handle_status(
            now_dt=now_dt,
            alerts_path=alerts_path,
            positions_path=positions_path,
            risk_path=risk_path,
            state_data=state_data or {},
            mood_data=mood_data,
            quote_fetcher=quote_fetcher,
            raw_dir=raw_dir,
        )
    if cmd == "/buy":
        return _handle_buy(
            parts,
            now_dt=now_dt,
            alerts_path=alerts_path,
            positions_path=positions_path,
            ledger_db=ledger_db,
        )
    if cmd == "/add":
        return _handle_add(parts, positions_path=positions_path, now_dt=now_dt)
    if cmd == "/sell":
        return _handle_sell(parts, now_dt=now_dt, positions_path=positions_path, ledger_db=ledger_db)
    if cmd == "/sl":
        return _handle_sl(parts, positions_path=positions_path)
    if cmd == "/paper":
        return _handle_paper(parts, risk_path=risk_path)
    if cmd == "/postmortem":
        from web_swing.portfolio_governor import build_weekly_postmortem_html
        return build_weekly_postmortem_html(ledger_db=ledger_db, risk_path=risk_path)
    if cmd == "/ipo":
        from web_swing.ipo_desk import list_active_ipos_html, mark_ipo_allotment, parse_ipo_set_command
        if len(parts) == 1:
            return list_active_ipos_html(sync_first=True)
        sub = parts[1].lower()
        if sub == "set" and len(parts) >= 3:
            return parse_ipo_set_command(" ".join(parts[2:]))
        if sub in ("allot", "allotted", "allotment") and len(parts) >= 3:
            qty_val = int(parts[-1]) if (len(parts) >= 4 and parts[-1].isdigit()) else 0
            name_tokens = parts[2:-1] if qty_val > 0 else parts[2:]
            return mark_ipo_allotment(" ".join(name_tokens), qty=qty_val)
        return list_active_ipos_html(sync_first=True)
    if cmd == "/review":
        if len(parts) < 2:
            return "Usage: <code>/review SYMBOL</code> (e.g. <code>/review krishna defence</code> or <code>/review 500325</code>)"
        from web_swing.personal_desk import review_stock_html
        from web_swing.symbol_resolver import format_resolution_prompt_html, resolve_symbol
        raw_q = " ".join(parts[1:]).strip()
        res = resolve_symbol(raw_q)
        if res.get("status") != "resolved":
            return format_resolution_prompt_html(res, cmd="/review")
        sym = res["symbol"]
        banner = (
            f"🔎 <i>Matched \"{html.escape(raw_q)}\" → <b>{html.escape(sym)}</b> ({html.escape(res.get('name') or sym)})</i>\n"
            if not res.get("exact")
            else ""
        )
        return banner + review_stock_html(sym)
    if cmd == "/migrate":
        if len(parts) < 3:
            return "Usage: <code>/migrate SYMBOL long|swing</code> (e.g. <code>/migrate FRONTSP long</code>)"
        from web_swing.personal_desk import migrate_position
        from web_swing.symbol_resolver import format_resolution_prompt_html, resolve_symbol
        target_tok = parts[-1].strip().lower()
        if target_tok in ("term", "lt") and len(parts) >= 4 and parts[-2].lower() == "long":
            target_bucket = "LONG_TERM"
            raw_q = " ".join(parts[1:-2]).strip()
        elif "long" in target_tok or target_tok == "lt":
            target_bucket = "LONG_TERM"
            raw_q = " ".join(parts[1:-1]).strip()
        elif "swing" in target_tok or target_tok == "st":
            target_bucket = "SWING"
            raw_q = " ".join(parts[1:-1]).strip()
        else:
            return "❌ Specify target bucket: <code>long</code> or <code>swing</code> (e.g. <code>/migrate FRONTSP long</code>)."
        res = resolve_symbol(raw_q)
        if res.get("status") != "resolved":
            return format_resolution_prompt_html(res, cmd="/migrate")
        return migrate_position(
            symbol=res["symbol"],
            target_bucket=target_bucket,
            now_dt=now_dt,
            positions_path=positions_path,
            resolved_name=res.get("name") or res["symbol"],
            exchange=res.get("exchange") or "NSE",
        )
    if cmd == "/desk":
        from web_swing.personal_desk import list_desk_summary_html, remove_desk_item, set_desk_horizon
        from web_swing.symbol_resolver import resolve_symbol
        if len(parts) == 1:
            return list_desk_summary_html()
        sub = parts[1].lower()
        if sub == "remove" and len(parts) >= 3:
            r = resolve_symbol(" ".join(parts[2:]))
            return remove_desk_item(r["symbol"] if r.get("status") == "resolved" else parts[2].upper())
        if sub == "horizon" and len(parts) >= 4:
            r = resolve_symbol(parts[2])
            return set_desk_horizon(r["symbol"] if r.get("status") == "resolved" else parts[2].upper(), parts[3])
        return list_desk_summary_html()
    if cmd == "/check":
        return _handle_check(
            parts,
            alerts_path=alerts_path,
            risk_path=risk_path,
            quote_fetcher=quote_fetcher,
            raw_dir=raw_dir,
        )
    if cmd == "/sim":
        if len(parts) < 2:
            return "Usage: <code>/sim SYMBOL</code> (e.g. <code>/sim MCX</code> or <code>/sim krishna defence</code>)"
        from web_swing.symbol_resolver import format_resolution_prompt_html, resolve_symbol
        raw_query = " ".join(parts[1:]).strip()  # SPRINT1_SIM_RESOLVER
        res = resolve_symbol(raw_query)
        if res.get("status") != "resolved":
            return format_resolution_prompt_html(res, cmd="/sim")
        sym = res["symbol"]
        sim_banner = (
            f"🔎 <i>Matched \"{html.escape(raw_query)}\" → <b>{html.escape(sym)}</b> ({html.escape(res.get('name') or sym)})</i>\n"
            if not res.get("exact")
            else ""
        )
        try:
            sim_res = simulate_stock(sym)
            total = int(sim_res.get("total_trades") or 0)
            dna_tag = str(sim_res.get("dna_tag") or "MIXED")
            if total == 0:
                verdict = "Not enough breakout history in the last 3 years to judge."
            elif dna_tag == "CLEAN RUNNER":
                verdict = "Good history in bullish markets — tends to follow through cleanly after breakouts."
            elif dna_tag == "HIGH-SNAKE":
                verdict = "High fakeout risk — be extra careful, this stock frequently traps breakout buyers."
            else:
                verdict = "Mixed breakout history — stick strictly to confirmation and stop-losses."
            icon = "🟢" if dna_tag == "CLEAN RUNNER" else ("🐍" if dna_tag == "HIGH-SNAKE" else "🟡")
            pf = sim_res.get("profit_factor")
            pf_s = f"{pf:.2f}" if (pf is not None and pf < 99.0) else ("INF" if pf is not None else "N/A")
            mae_s = f"{sim_res['median_mae_atr']:.2f} ATR" if sim_res.get("median_mae_atr") is not None else "N/A"
            bull_n = int(sim_res.get("bull_trades") or 0)
            bear_n = int(sim_res.get("bear_trades") or 0)
            bull_s = f"WR {sim_res['bull_win_rate_pct']:.0f}% / {sim_res['bull_avg_r']:+.2f}R (n={bull_n})" if bull_n > 0 else "none"
            bear_s = f"WR {sim_res['bear_win_rate_pct']:.0f}% / {sim_res['bear_avg_r']:+.2f}R (n={bear_n})" if bear_n > 0 else "none"
            if total == 0:
                return sim_banner + (
                    f"🧬 <b>3Y CHECK: {html.escape(sym)}</b>\n"
                    f"{verdict}\n\n"
                    f"📋 <b>Proof:</b> Bars: {int(sim_res.get('bars') or 0)} | Breakouts: 0"
                )
            return sim_banner + "\n".join(
                [
                    f"{icon} <b>3Y CHECK: {html.escape(sym)} — {html.escape(dna_tag)}</b>",
                    verdict,
                    "",
                    "<b>📋 Proof (3-Year Numbers)</b>",
                    f"Trades: {total} | Win Rate: {sim_res['win_rate_pct']:.0f}% | Fakeout (Snake) Rate: {sim_res['snake_rate_pct']:.0f}%",
                    f"Profit Factor: {pf_s} | Avg Return: {sim_res['avg_r']:+.2f}R | Typical Dip: {mae_s}",
                    f"Bull Market: {bull_s} | Weak Market: {bear_s}",
                ]
            )
        except Exception as exc:
            return f"⚠️ Failed to simulate <code>{html.escape(sym)}</code>: {html.escape(str(exc)[:180])}"

    return f"Unknown command <code>{html.escape(cmd)}</code>.\n\n" + _format_help_reply()


def poll_telegram_commands(
    secrets: dict[str, str],
    offset_path: Path,
    now_dt: datetime,
    alerts_path: Path,
    positions_path: Path,
    risk_path: Path,
    ledger_db: Path,
    state_data: dict[str, Any],
    mood_data: Optional[dict[str, Any]] = None,
    quote_fetcher: Optional[Callable[[list[str]], dict[str, dict[str, Any]]]] = None,
    raw_dir: Path = Path("data/raw"),
    long_poll_timeout: int = 8,
    dry_run: bool = False,
) -> int:
    """Long-poll Telegram getUpdates once, authenticate chat_id, and execute commands."""
    token = (secrets.get("telegram_bot_token") or "").strip()
    allowed_chat_id = str(secrets.get("telegram_chat_id") or "").strip()
    if not token or not allowed_chat_id or dry_run:
        return 0

    last_id = _load_offset(offset_path)
    url = f"https://api.telegram.org/bot{token}/getUpdates"
    params: dict[str, Any] = {
        "timeout": max(0, int(long_poll_timeout)),
        "allowed_updates": json.dumps(["message", "edited_message"]),
    }
    if last_id > 0:
        params["offset"] = last_id + 1

    try:
        resp = requests.get(url, params=params, timeout=max(5, long_poll_timeout + 5))
        if resp.status_code != 200:
            return 0
        payload = resp.json()
    except Exception:
        return 0

    if not isinstance(payload, dict) or not payload.get("ok"):
        return 0

    updates = payload.get("result") or []
    if not updates:
        return 0

    handled_count = 0
    max_update_id = last_id
    for upd in updates:
        if not isinstance(upd, dict):
            continue
        upd_id = int(upd.get("update_id") or 0)
        if upd_id > max_update_id:
            max_update_id = upd_id

        msg = upd.get("message") or upd.get("edited_message")
        if not isinstance(msg, dict):
            continue

        chat_id = str((msg.get("chat") or {}).get("id") or "").strip()
        if chat_id != allowed_chat_id:
            continue

        text = str(msg.get("text") or "").strip()
        if not text:  # WAVE2_ALLOW_FREETEXT
            continue

        reply_html = handle_telegram_command(
            text=text,
            now_dt=now_dt,
            alerts_path=alerts_path,
            positions_path=positions_path,
            risk_path=risk_path,
            ledger_db=ledger_db,
            state_data=state_data,
            mood_data=mood_data,
            quote_fetcher=quote_fetcher,
            raw_dir=raw_dir,
        )
        print(f"[TG CMD] {text} -> replied to chat {chat_id}")
        send_telegram_message(token, allowed_chat_id, reply_html)
        handled_count += 1

    if max_update_id > last_id:
        _save_offset(offset_path, max_update_id)

    return handled_count


TELEGRAM_MENU_COMMANDS = [
    {"command": "status", "description": "Live Market Mood, active alerts & open positions"},
    {"command": "check", "description": "Live chase check (Buy Zone / Extended / Wait)"},
    {"command": "review", "description": "Fundamental + history/volume stock review"},
    {"command": "desk", "description": "Personal SWING & LONG_TERM holdings/watchlist"},
    {"command": "postmortem", "description": "Weekly signal win-rate & post-tax expectancy"},
    {"command": "ipo", "description": "Mainboard IPOs, Expected Gains & allotment tracker"},
    {"command": "migrate", "description": "Move holding between Swing book and Long-Term desk"},
    {"command": "buy", "description": "Log new fill: /buy SYMBOL PRICE QTY"},
    {"command": "add", "description": "Pyramid/accumulate: /add SYMBOL PRICE QTY"},
    {"command": "sell", "description": "Partial or full exit: /sell SYMBOL PRICE QTY|all"},
    {"command": "sl", "description": "Trail GTT stop-loss: /sl SYMBOL HARD_SL [TRAIL_SL]"},
    {"command": "sim", "description": "3Y historical backtest & Snake Score: /sim SYMBOL"},
    {"command": "paper", "description": "Toggle observation/paper mode: /paper on|off"},
    {"command": "help", "description": "Show full command syntax & examples"},
]


def format_pinnable_cheat_sheet_html() -> str:
    """Return the one-time pinnable HTML cheat sheet message for Telegram."""
    return "\n".join(
        [
            "<b>🕷️ WebSwinger Bot — Quick Guide &amp; Commands (Pin Me)</b>",
            "<i>Your hands-free NSE cash desk (zero auto-orders — your money stays 100% in your control).</i>",
            "",
            "<b>💬 Commands You Can Text Anytime (9:30 AM – 3:25 PM)</b>",
            "• <code>/status</code> — Quick check: market mood, stocks being watched, and your open trades with live P&amp;L.",
            "• <code>/buy MCX 4185 2</code> — Tell the bot you bought a stock (Symbol, Price, Qty). It replies with exact GTT Stop-Loss &amp; Target levels to place in your broker.",
            "• <code>/add MCX 4250 1</code> — Tell the bot you bought more shares of an open trade. It recalculates your new average price and a safer trailed Stop-Loss.",
            "• <code>/sl MCX 4050</code> — Update your Stop-Loss after you trail it up (add a 2nd number to update EOD Trail too).",
            "• <code>/sell MCX 4663 1</code> (or <code>all</code>) — Log a partial or full sale. Calculates net profit/loss and tells you where to move SL for remaining shares.",
            "• <code>/sim ANANDRATHI</code> — Run a 3-year check on any stock to see its win rate and \"Snake Score\" (how often it fakes out).",
            "• <code>/paper on</code> or <code>/paper off</code> — Turn practice/observation mode on or off.",
            "• <code>/help</code> — Show this command list anytime.",
            "",
            "<b>🚦 What Each Alert Means (Plain English)</b>",
            "• <b>[OBSERVATION / PAPER]</b> — Watch-only mode; test the alerts with zero pressure to trade.",
            "• <b>🟢 BUY TRIGGER</b> — Real breakout confirmed! Held 10+ mins above trigger (Anti-Snake check) with strong volume and healthy market/sector mood.",
            "• <b>⚠️ GAP-UP TRAP</b> — Stock jumped too high past Max Chase. Skip it; never chase expensive spikes.",
            "• <b>🔴 HARD SL HIT</b> — Emergency safety floor breached. Exit immediately (always keep this set as a GTT in your broker).",
            "• <b>🟠 3:15 PM TRAIL</b> — Only checked near market close (3:10–3:25 PM) so morning shakeouts don't kick you out early.",
            "• <b>🎯 TARGET 1 (2R)</b> — Solid profit hit! Book 50% and move Stop-Loss to your buy price for a risk-free ride.",
            "• <b>🕸️ LONG-WEB MULTIBAGGER RADAR</b> — Sunday deep-research picks (6–18M movers &amp; 3–5Y compounders) filtered for clean financials and PDF concall/PPT checks.",
            "",
            "<b>⏰ Automated Schedule (IST — Laptop Plugged In &amp; Locked)</b>",
            "• <b>09:10 AM (Mon–Fri):</b> Watcher wakes up silently; pings Morning Heartbeat at <b>09:30 AM</b> (skips opening 15-min chaos).",
            "• <b>09:30–15:25 (Mon–Fri):</b> Scans every 5 mins &amp; answers your Telegram commands in ~10 secs.",
            "• <b>20:00 PM (Mon–Fri):</b> Auto Swing Digest — scans liquid NSE stocks &amp; sends tomorrow's AI-graded charts.",
            "• <b>20:30 PM (Mon–Sat):</b> Silent background Multibagger research (40 stocks/night).",
            "• <b>10:00 AM (Sunday):</b> Weekly Multibagger Radar — Top 2 high-conviction dossiers.",
        ]
    )


def setup_telegram_menu(
    secrets_path: Path | str = ROOT_DIR / "config/secrets.json",
    example_path: Path | str = ROOT_DIR / "config/secrets.example.json",
) -> dict[str, Any]:
    """Register Telegram native / menu via setMyCommands and send one pinnable cheat sheet."""
    secrets = load_secrets(secrets_path=secrets_path, example_path=example_path)
    token = (secrets.get("telegram_bot_token") or "").strip()
    chat_id = str(secrets.get("telegram_chat_id") or "").strip()
    if not token or not chat_id:
        raise RuntimeError("Missing telegram_bot_token or telegram_chat_id in config/secrets.json.")

    menu_resp = requests.post(
        f"https://api.telegram.org/bot{token}/setMyCommands",
        json={"commands": TELEGRAM_MENU_COMMANDS},
        timeout=15,
    )
    menu_json = menu_resp.json()

    msg_resp = requests.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        json={
            "chat_id": chat_id,
            "text": format_pinnable_cheat_sheet_html(),
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        },
        timeout=15,
    )
    msg_json = msg_resp.json()

    return {
        "setMyCommands": menu_json,
        "sendMessage": msg_json,
    }


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

    parser = argparse.ArgumentParser(description="Telegram command menu setup & helper")
    parser.add_argument(
        "--setup-menu",
        action="store_true",
        help="Register Telegram / command menu via setMyCommands and send pinnable cheat sheet.",
    )
    args = parser.parse_args()

    if args.setup_menu:
        res = setup_telegram_menu()
        menu_ok = bool(res["setMyCommands"].get("ok"))
        msg_ok = bool(res["sendMessage"].get("ok"))
        print(f"setMyCommands ok={menu_ok} -> {json.dumps(res['setMyCommands'])}")
        print(
            f"sendMessage ok={msg_ok} | message_id="
            f"{((res['sendMessage'].get('result') or {}).get('message_id'))}"
        )
        return 0 if (menu_ok and msg_ok) else 1

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
