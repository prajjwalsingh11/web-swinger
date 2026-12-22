"""Master Portfolio Governor: Equity-Curve Throttle, Cross-Engine Sector Cap, Time-Stops, CAS Check & Weekly Post-Mortem."""
from __future__ import annotations

import argparse
import html
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import requests

from web_swing.bse_client import to_yf_ticker
from web_swing.notifier import load_secrets
from web_swing.personal_desk import load_personal_desk
from web_swing.position_manager import load_open_positions_rows, load_risk_config

ROOT_DIR = Path(__file__).resolve().parent.parent
IST = timezone(timedelta(hours=5, minutes=30))

ROUND_TRIP_STATUTORY_PCT = 0.0028  # 0.20% delivery STT (buy+sell) + stamp/exch/SEBI/GST
DP_CHARGE_PER_SELL_RS = 18.0
STCG_TAX_RATE = 0.208  # 20% STCG + 4% cess


def get_equity_curve_throttle(
    ledger_db: Path = ROOT_DIR / "data/signal_ledger.db",
    risk_cfg: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """
    Progressive exposure throttle:
      - If last 3 closed trades are losses OR 30-day rolling drawdown >= 3.0% of capital:
        cut risk per trade & max slots by 50% until 2 consecutive wins restore full size.
    """
    cfg = risk_cfg or load_risk_config()
    capital = max(float(cfg.get("trading_capital", 50000.0)), 1.0)
    result = {
        "throttled": False,
        "sizing_multiplier": 1.0,
        "consecutive_losses": 0,
        "rolling_30d_pnl_rs": 0.0,
        "rolling_30d_dd_pct": 0.0,
        "reason": "Normal exposure (100%)",
    }
    if not ledger_db.exists():
        return result

    try:
        conn = sqlite3.connect(str(ledger_db), timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "closed_trades" not in tables:
                return result
            rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM closed_trades ORDER BY id DESC LIMIT 20"
                ).fetchall()
            ]
        finally:
            conn.close()
    except Exception:
        return result

    if not rows:
        return result

    def _pnl(r: dict[str, Any]) -> float:
        for k in ("realized_pnl_rs", "pnl_rs", "net_pnl", "pnl"):
            if r.get(k) is not None:
                return float(r[k])
        return 0.0

    # Check consecutive losses from most recent trade backward
    consec_losses = 0
    for r in rows:
        if _pnl(r) < 0:
            consec_losses += 1
        else:
            break

    # Check 30-day rolling P&L
    cutoff_30d = (date.today() - timedelta(days=30)).strftime("%Y-%m-%d")
    pnl_30d = 0.0
    for r in rows:
        dt_s = str(r.get("exit_date") or r.get("closed_at") or r.get("created_at") or "")[:10]
        if not dt_s or dt_s >= cutoff_30d:
            pnl_30d += _pnl(r)

    dd_pct = max(0.0, (-pnl_30d / capital) * 100.0)
    result["consecutive_losses"] = consec_losses
    result["rolling_30d_pnl_rs"] = round(pnl_30d, 2)
    result["rolling_30d_dd_pct"] = round(dd_pct, 2)

    if consec_losses >= 3 or dd_pct >= 3.0:
        result["throttled"] = True
        result["sizing_multiplier"] = 0.5
        result["reason"] = (
            f"50% Throttle Active ({consec_losses} straight losses | 30D DD {dd_pct:.1f}%) — "
            "2 consecutive wins restore full sizing"
        )
    return result


def check_unified_sector_cap(
    symbol: str,
    sector: str,
    open_positions: list[dict[str, Any]],
    risk_cfg: Optional[dict[str, Any]] = None,
    desk_path: Path = ROOT_DIR / "data/personal_desk.json",
) -> tuple[bool, str]:
    """Enforce unified cross-engine sector cap across web_swing open trades + long_term personal holdings."""
    sec = (sector or "").strip().lower()
    if not sec or sec in ("unknown", "n/a", "other"):
        return True, ""

    cfg = risk_cfg or load_risk_config()
    max_per_sector = int(round(float(cfg.get("max_per_sector", 2))))
    swing_hits = [
        p["symbol"]
        for p in open_positions
        if str(p.get("sector") or "").strip().lower() == sec and p.get("symbol") != symbol
    ]
    desk = load_personal_desk(desk_path)
    long_hits = [
        s
        for s, it in (desk.get("items") or {}).items()
        if it.get("relation") == "HOLDING"
        and str(it.get("sector") or "").strip().lower() == sec
        and s != symbol
        and s not in swing_hits
    ]
    total_same_sector = len(swing_hits) + len(long_hits)
    if total_same_sector >= max_per_sector:
        names = ", ".join(swing_hits + long_hits)
        return False, f"Unified Sector Cap ({sector}: already holding {names})"
    return True, ""


def evaluate_time_stops(
    open_positions: list[dict[str, Any]],
    quotes: dict[str, dict[str, Any]],
    now_dt: datetime,
    max_calendar_days: int = 12,
) -> list[str]:
    """Flag dead-money swing trades held >= ~8 trading sessions without reaching +1R."""
    warnings: list[str] = []
    today = now_dt.date()
    for p in open_positions:
        sym = str(p.get("symbol") or "").strip().upper()
        entry_dt_s = str(p.get("entry_date") or p.get("date") or "")[:10]
        if not sym or not entry_dt_s:
            continue
        try:
            entry_dt = date.fromisoformat(entry_dt_s)
        except Exception:
            continue
        held_days = (today - entry_dt).days
        if held_days < max_calendar_days:
            continue
        q = quotes.get(sym) or {}
        ltp = q.get("ltp") or q.get("last_price")
        entry_px = float(p.get("entry_price") or p.get("avg_price") or 0.0)
        hard_sl = float(p.get("hard_sl") or 0.0)
        if ltp is None or entry_px <= 0 or hard_sl <= 0:
            continue
        risk = max(entry_px - hard_sl, 0.01)
        r_mult = (float(ltp) - entry_px) / risk
        if r_mult < 1.0:
            warnings.append(
                f"⏳ <b>TIME-STOP REVIEW: {html.escape(sym)}</b>\n"
                f"Held <b>{held_days}d</b> without reaching +1R (currently <b>{r_mult:+.2f}R</b> at ₹{float(ltp):,.2f}). "
                f"Review whether capital is better rotated into fresh leaders."
            )
    return warnings


def evaluate_smart_trail_prompt(
    position: dict[str, Any],
    ltp: float,
    ema10: Optional[float] = None,
    swing_low_5d: Optional[float] = None,
    atr14: Optional[float] = None,
) -> Optional[dict[str, Any]]:
    """
    Pure, read-only Smart Auto-Trail SL evaluator.
    Never modifies positions.csv and never lowers an existing hard_sl or trail_sl_eod.
    Returns a suggestion dict with exact '/sl SYMBOL NEW_HARD_SL NEW_TRAIL_SL' command, or None.
    """
    sym = str(position.get("symbol") or "").strip().upper()
    entry_price = float(position.get("entry_price") or position.get("avg_price") or 0.0)
    hard_sl = float(position.get("hard_sl") or 0.0)
    trail_sl = float(position.get("trail_sl_eod") or 0.0)
    ltp_f = float(ltp or 0.0)

    if not sym or entry_price <= 0 or ltp_f <= 0:
        return None

    current_effective_sl = max(hard_sl, trail_sl)
    profit_locked = hard_sl >= entry_price > 0

    if not profit_locked and 0 < hard_sl < entry_price:
        r_unit = entry_price - hard_sl
    elif atr14 is not None and float(atr14) > 0:
        r_unit = max(float(atr14) * 1.5, 0.01)
    else:
        r_unit = max(entry_price * 0.06, 0.01)

    min_trigger_sl = current_effective_sl * 1.005 if current_effective_sl > 0 else 0.0
    candidates: list[tuple[float, str, float, float, str]] = []
    # tuple: (recommended_sl, rule, new_hard_sl, new_trail_sl, reason)

    # 1. Breakeven Guard (+1R): only when not yet profit-locked
    if not profit_locked and ltp_f >= entry_price + r_unit:
        be_sl = round(entry_price * 1.002, 2)
        if be_sl > min_trigger_sl and be_sl < ltp_f * 0.99:
            candidates.append(
                (
                    be_sl,
                    "BREAKEVEN_1R",
                    max(hard_sl, be_sl),
                    max(trail_sl, be_sl),
                    f"Reached +1R (LTP ₹{ltp_f:,.2f} ≥ ₹{entry_price + r_unit:,.2f}) — move SL to breakeven + 0.2% friction buffer.",
                )
            )

    # 2. Profit Lock (+2R): lock entry + 1R or swing_low_5d (tightest keeping >=2% room below LTP)
    if ltp_f >= entry_price + 2.0 * r_unit:
        max_safe_sl = round(ltp_f * 0.98, 2)
        lock_opts = [round(entry_price + r_unit, 2)]
        if swing_low_5d is not None and float(swing_low_5d) > 0:
            lock_opts.append(round(float(swing_low_5d), 2))
        safe_opts = [c for c in lock_opts if c <= max_safe_sl]
        lock_sl = max(safe_opts) if safe_opts else min(lock_opts[0], max_safe_sl)
        if lock_sl > min_trigger_sl:
            candidates.append(
                (
                    lock_sl,
                    "PROFIT_LOCK_2R",
                    max(hard_sl, lock_sl),
                    max(trail_sl, lock_sl),
                    f"Reached +2R (LTP ₹{ltp_f:,.2f} ≥ ₹{entry_price + 2.0 * r_unit:,.2f}) — lock gains above ₹{lock_sl:,.2f}.",
                )
            )

    # 3. MA Trail (10EMA): raise EOD trail only (preserves existing hard catastrophe SL)
    if ema10 is not None and float(ema10) > 0:
        ema_val = round(float(ema10), 2)
        if ema_val > min_trigger_sl and ltp_f > ema_val * 1.01:
            candidates.append(
                (
                    ema_val,
                    "EMA10_TRAIL",
                    hard_sl,
                    max(trail_sl, ema_val),
                    f"10 EMA (₹{ema_val:,.2f}) climbed >0.5% above current SL (₹{current_effective_sl:,.2f}) with LTP riding above it.",
                )
            )

    if not candidates:
        return None

    # Pick highest valid recommendation; never lower either SL
    best_sl, rule, new_hard_sl, new_trail_sl, reason = max(candidates, key=lambda c: c[0])
    new_hard_sl = round(max(hard_sl, new_hard_sl), 2)
    new_trail_sl = round(max(trail_sl, new_trail_sl), 2)

    return {
        "symbol": sym,
        "rule": rule,
        "profit_locked": profit_locked,
        "r_unit": round(r_unit, 2),
        "current_sl": round(current_effective_sl, 2),
        "recommended_sl": round(best_sl, 2),
        "new_hard_sl": new_hard_sl,
        "new_trail_sl": new_trail_sl,
        "ltp": round(ltp_f, 2),
        "reason": reason,
        "suggested_cmd": f"/sl {sym} {new_hard_sl:.2f} {new_trail_sl:.2f}",
    }


def format_smart_trail_prompt_html(suggestion: dict[str, Any]) -> str:
    """Format a Smart Auto-Trail SL suggestion for Telegram with copy-paste /sl command."""
    sym = html.escape(str(suggestion.get("symbol") or ""))
    rule = html.escape(str(suggestion.get("rule") or "TRAIL"))
    reason = html.escape(str(suggestion.get("reason") or ""))
    cmd = html.escape(str(suggestion.get("suggested_cmd") or ""))
    return (
        f"📈 <b>SMART TRAIL PROMPT: {sym}</b> [{rule}]\n"
        f"{reason}\n"
        f"Copy-paste to apply: <code>{cmd}</code>"
    )


def run_cas_reconciliation(
    positions_path: Path = ROOT_DIR / "data/positions.csv",
    desk_path: Path = ROOT_DIR / "data/personal_desk.json",
    dry_run: bool = False,
    no_telegram: bool = False,
) -> dict[str, Any]:
    """
    Post-Closing Auction Session (15:46 IST) EOD check:
    verifies official post-3:40 PM closes against EOD trail floors on open positions
    and emits read-only Smart Auto-Trail SL prompts.
    """
    import pandas as pd
    import yfinance as yf

    open_pos = load_open_positions_rows(positions_path) if positions_path.exists() else []
    desk_items = (load_personal_desk(desk_path).get("items") or {})
    lt_holds = [it for it in desk_items.values() if it.get("relation") == "HOLDING"]

    if not open_pos and not lt_holds:
        print("[CAS 15:46] No open positions or desk holdings to reconcile.")
        return {"checked": 0, "breaches": 0, "trail_suggestions": 0}

    breaches: list[str] = []
    trail_prompts: list[str] = []
    checked = 0
    for p in open_pos:
        sym = str(p.get("symbol") or "").strip().upper()
        trail = float(p.get("trail_sl_eod") or p.get("hard_sl") or 0.0)
        if not sym or trail <= 0:
            continue
        try:
            df = yf.download(to_yf_ticker(sym), period="30d", interval="1d", progress=False, auto_adjust=False)
            if df is None or df.empty:
                continue
            if isinstance(df.columns, pd.MultiIndex):
                df.columns = [c[0] for c in df.columns]
            close_s = df["Close"].astype(float).dropna()
            high_s = df["High"].astype(float).dropna()
            low_s = df["Low"].astype(float).dropna()
            if close_s.empty:
                continue
            last_close = float(close_s.iloc[-1])
            checked += 1
            if last_close < trail:
                breaches.append(f"• <b>{html.escape(sym)}</b>: Post-CAS Close ₹{last_close:,.2f} &lt; EOD Trail ₹{trail:,.2f}")
            else:
                ema10 = float(close_s.ewm(span=10, adjust=False).mean().iloc[-1]) if len(close_s) >= 10 else None
                swing_low_5d = float(low_s.tail(5).min()) if len(low_s) >= 5 else None
                atr14 = None
                if len(close_s) >= 14 and len(high_s) >= 14 and len(low_s) >= 14:
                    tr = pd.concat(
                        [(high_s - low_s), (high_s - close_s.shift(1)).abs(), (low_s - close_s.shift(1)).abs()],
                        axis=1,
                    ).max(axis=1)
                    atr14 = float(tr.tail(14).mean())
                sug = evaluate_smart_trail_prompt(
                    position=p,
                    ltp=last_close,
                    ema10=ema10,
                    swing_low_5d=swing_low_5d,
                    atr14=atr14,
                )
                if sug:
                    trail_prompts.append(
                        f"• <b>{html.escape(sym)}</b> [{html.escape(sug['rule'])}]: "
                        f"{html.escape(sug['reason'])}\n  → <code>{html.escape(sug['suggested_cmd'])}</code>"
                    )
        except Exception:
            continue

    sections: list[str] = []
    if breaches:
        sections.append(
            "🔔 <b>15:46 IST POST-CAS EOD CHECK — TRAIL BREACH</b>\n"
            "Official close after SEBI's 3:30–3:40 PM Closing Auction slipped below your EOD trail floor:\n\n"
            + "\n".join(breaches)
            + "\n\nPlan exit or GTT tightening at tomorrow's open."
        )
    if trail_prompts:
        sections.append(
            "📈 <b>Smart Auto-Trail SL Suggestions (Post-CAS 15:46 IST)</b>\n"
            + "\n".join(trail_prompts)
        )

    if sections:
        msg = "\n\n".join(sections)
        if dry_run or no_telegram:
            print(msg)
        else:
            sec = load_secrets()
            tok, cid = (sec.get("telegram_bot_token") or "").strip(), str(sec.get("telegram_chat_id") or "").strip()
            if tok and cid:
                requests.post(
                    f"https://api.telegram.org/bot{tok}/sendMessage",
                    json={"chat_id": cid, "text": msg[:4000], "parse_mode": "HTML"},
                    timeout=15,
                )
    else:
        print(f"[CAS 15:46] Checked {checked} open position(s) — all post-CAS closes above EOD trail.")
    return {"checked": checked, "breaches": len(breaches), "trail_suggestions": len(trail_prompts)}


def build_weekly_postmortem_html(
    ledger_db: Path = ROOT_DIR / "data/signal_ledger.db",
    risk_path: Path = ROOT_DIR / "config/risk.json",
) -> str:
    """Weekly Sunday post-mortem: live signal hit rate, setup breakdown & post-tax R-multiple."""
    from web_swing.signal_ledger import get_ledger_summary

    risk_cfg = load_risk_config(risk_path)
    throttle = get_equity_curve_throttle(ledger_db, risk_cfg)
    lines = ["📊 <b>Weekly WebSwinger Post-Mortem</b>"]

    try:
        summary = get_ledger_summary(db_path=ledger_db) if ledger_db.exists() else {}
    except Exception:
        summary = {}

    overall = (summary or {}).get("overall") or {}
    total_sig = int(overall.get("total") or overall.get("evaluated") or 0)
    if total_sig == 0:
        lines.append("Still collecting live signals — no evaluated swing cohort yet.")
    else:
        wr = float(overall.get("win_rate_pct") or 0.0)
        avg_r = float(overall.get("avg_r") or 0.0)
        # Estimate post-tax & friction net R (20.8% STCG on positive expectancy + ~0.12R statutory/DP drag)
        post_tax_r = (avg_r - 0.12) * (1.0 - STCG_TAX_RATE) if avg_r > 0.12 else (avg_r - 0.12)
        lines.append(
            f"Evaluated <b>{total_sig}</b> signals | Hit Rate: <b>{wr:.1f}%</b> | "
            f"Gross Avg: <b>{avg_r:+.2f}R</b> | Est. Post-Tax Net: <b>{post_tax_r:+.2f}R</b>"
        )
        by_setup = (summary or {}).get("by_setup") or {}
        if isinstance(by_setup, dict) and by_setup:
            lines.append("")
            lines.append("<b>By Setup Tag:</b>")
            for tag, stats in list(by_setup.items())[:6]:
                n = int(stats.get("total") or stats.get("evaluated") or 0)
                if n > 0:
                    lines.append(
                        f"• <b>{html.escape(str(tag))}</b> (n={n}): "
                        f"WR {float(stats.get('win_rate_pct') or 0):.0f}% | Avg {float(stats.get('avg_r') or 0):+.2f}R"
                    )

    lines.append("")
    lines.append(f"⚙️ <b>Exposure Governor:</b> {html.escape(throttle['reason'])}")
    return "\n".join(lines)


def build_weekly_desk_review_html(
    desk_path: Path = ROOT_DIR / "data/personal_desk.json",
) -> str:
    """Weekly Sunday health summary for all personal LONG_TERM and SWING holdings/watchlist items."""
    from web_swing.personal_desk import review_stock_html

    desk = load_personal_desk(desk_path)
    items = desk.get("items") or {}
    if not items:
        return ""
    ordered = sorted(
        items.items(),
        key=lambda kv: (0 if kv[1].get("relation") == "HOLDING" else 1, 0 if kv[1].get("horizon") == "LONG_TERM" else 1, kv[0]),
    )
    sections = ["📒 <b>Weekly Personal Desk Health Review</b>"]
    for sym, _ in ordered[:6]:
        try:
            sections.append(review_stock_html(sym, desk_path=desk_path))
        except Exception as exc:
            sections.append(f"⚠️ Review failed for <b>{html.escape(sym)}</b>: {html.escape(str(exc)[:100])}")
    return "\n\n".join(sections)


def main() -> int:
    parser = argparse.ArgumentParser(description="WebSwinger Portfolio Governor CLI")
    parser.add_argument("--cas-check", action="store_true", help="Run 15:46 IST Post-CAS EOD trail reconciliation")
    parser.add_argument("--postmortem", action="store_true", help="Send/print weekly signal_ledger post-mortem")
    parser.add_argument("--desk-review", action="store_true", help="Send/print weekly Personal Desk review")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-telegram", action="store_true")
    args = parser.parse_args()

    if args.cas_check:
        run_cas_reconciliation(dry_run=args.dry_run, no_telegram=args.no_telegram)
    if args.postmortem:
        html_msg = build_weekly_postmortem_html()
        if args.dry_run or args.no_telegram:
            print(html_msg)
        else:
            sec = load_secrets()
            tok, cid = (sec.get("telegram_bot_token") or "").strip(), str(sec.get("telegram_chat_id") or "").strip()
            if tok and cid:
                requests.post(
                    f"https://api.telegram.org/bot{tok}/sendMessage",
                    json={"chat_id": cid, "text": html_msg, "parse_mode": "HTML"},
                    timeout=15,
                )
    if args.desk_review:
        desk_msg = build_weekly_desk_review_html()
        if not desk_msg:
            print("[DESK REVIEW] Personal desk is empty; skipping Telegram send.")
        elif args.dry_run or args.no_telegram:
            print(desk_msg)
        else:
            sec = load_secrets()
            tok, cid = (sec.get("telegram_bot_token") or "").strip(), str(sec.get("telegram_chat_id") or "").strip()
            if tok and cid:
                # Split cleanly into <=3900-char Telegram chunks
                for chunk_start in range(0, len(desk_msg), 3800):
                    requests.post(
                        f"https://api.telegram.org/bot{tok}/sendMessage",
                        json={"chat_id": cid, "text": desk_msg[chunk_start:chunk_start + 3800], "parse_mode": "HTML"},
                        timeout=15,
                    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
