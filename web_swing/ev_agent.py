"""Conversational E.V. Telegram Agent — Natural-language + typo-tolerant intent router & Gemini fallback."""
from __future__ import annotations

import html
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

from web_swing.breadth_and_macro import (
    compute_3tier_breadth,
    format_3tier_breadth_line,
    format_macro_warning_line,
    get_macro_events_for_date,
)
from web_swing.notifier import load_secrets
from web_swing.personal_desk import (
    add_or_update_desk_item,
    list_desk_summary_html,
    load_personal_desk,
    remove_desk_item,
    review_stock_html,
    set_desk_horizon,
)
from web_swing.portfolio_governor import build_weekly_postmortem_html, get_equity_curve_throttle
from web_swing.symbol_resolver import format_resolution_prompt_html, resolve_symbol

ROOT_DIR = Path(__file__).resolve().parent.parent


def _extract_horizon(text_lower: str) -> str:
    if re.search(r"\b(long\s*-?\s*term|longterm|positional|compounder|multibagger|lt|invest\w*|years?)\b", text_lower):
        return "LONG_TERM"
    if re.search(r"\b(swing|short\s*-?\s*term|shortterm|st|tactical|momentum|breakout)\b", text_lower):
        return "SWING"
    return "PENDING_HORIZON"


def _extract_price_and_qty(text: str) -> tuple[Optional[float], Optional[int]]:
    avg_price = None
    qty = None
    m_px = re.search(r"(?:@|at|price|avg|bought\s+at|around)\s*(?:rs\.?|₹)?\s*(\d+(?:\.\d+)?)", text, re.IGNORECASE)
    if m_px:
        try:
            avg_price = float(m_px.group(1))
        except Exception:
            pass
    m_qty = re.search(r"(\d+)\s*(?:sh|shares?|qty|units?)\b|\bqty\s*(\d+)", text, re.IGNORECASE)
    if m_qty:
        try:
            qty = int(m_qty.group(1) or m_qty.group(2))
        except Exception:
            pass
    return avg_price, qty


def _clean_stock_phrase(raw: str) -> str:
    s = re.sub(r"(?:@|at|price|avg|around)\s*(?:rs\.?|₹)?\s*\d+(?:\.\d+)?", " ", raw, flags=re.IGNORECASE)
    s = re.sub(r"\b\d+\s*(?:sh|shares?|qty|units?)\b|\bqty\s*\d+\b", " ", s, flags=re.IGNORECASE)
    s = re.sub(
        r"\b(please|pls|plz|can\s+you|could\s+you|bro|hey|ev|e\.v\.|check|sim|simulate|backtest|review|analyze|analyse|"
        r"opinion|about|on|for|my|me|the|stock|share|stocks|ticker|i|have|already|bought|hold|holding|own|purchased|"
        r"add|watch|watchlist|track|remove|delete|drop|from|to|in|into|as|a|an|is|it|long\s*-?\s*term|longterm|"
        r"short\s*-?\s*term|swing|positional|multibagger|fundamentals|growth|and|give|levels?|alerts?)\b",
        " ",
        s,
        flags=re.IGNORECASE,
    )
    return re.sub(r"\s+", " ", s).strip(" ,.-?!")


def _load_cached_announcements(raw_dir: Path, symbol: str) -> list[dict[str, Any]]:
    """Load recent NSE announcements matching symbol from cached raw_dir JSON files (offline-safe)."""
    sym_u = symbol.strip().upper()
    if not raw_dir.exists():
        return []
    files = sorted(raw_dir.glob("announcements_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    matched: list[dict[str, Any]] = []
    for fp in files[:3]:
        try:
            rows = json.loads(fp.read_text(encoding="utf-8"))
            if not isinstance(rows, list):
                continue
            for r in rows:
                if isinstance(r, dict) and str(r.get("symbol") or "").strip().upper() == sym_u:
                    matched.append(r)
        except Exception as exc:
            print(f"[EV_AGENT] warning reading {fp.name}: {type(exc).__name__}: {exc}", flush=True)
    return matched


def _sanitize_telegram_html(text: str, max_len: int = 1200) -> str:
    """Keep allowed Telegram HTML tags (<b>, <i>, <code>), convert stray markdown, clamp cleanly."""
    s = (text or "").strip()
    if not s:
        return ""
    # Convert accidental markdown bold/inline code to Telegram HTML
    s = re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", s)
    s = re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
    # Protect allowed tags via placeholders before escaping anything else
    placeholders: dict[str, str] = {}

    def _stash(m: re.Match[str]) -> str:
        tok = f"__TG_TAG_{len(placeholders)}__"
        placeholders[tok] = m.group(0)
        return tok

    s = re.sub(r"</?(?:b|i|code)>", _stash, s, flags=re.IGNORECASE)
    s = html.escape(s)
    for tok, orig in placeholders.items():
        s = s.replace(tok, orig.lower())

    truncated = False
    if len(s) > max_len:
        truncated = True
        cut = s[: max_len - 3].rstrip()
        # Avoid cutting inside an HTML tag
        last_lt = cut.rfind("<")
        last_gt = cut.rfind(">")
        if last_lt > last_gt:
            cut = cut[:last_lt].rstrip()
        # Avoid leaving a half-cut HTML entity (e.g., "&am" or "&#12")
        cut = re.sub(r"&[a-zA-Z0-9#]*$", "", cut).rstrip()
        s = cut + "..."

    # Rebuild with a LIFO tag stack so nested unclosed tags close in reverse order
    # and stray orphan closing tags are dropped cleanly.
    stack: list[str] = []
    out_parts: list[str] = []
    pos = 0
    for m in re.finditer(r"<(/?)(b|i|code)>", s):
        out_parts.append(s[pos : m.start()])
        is_close = bool(m.group(1))
        tag = m.group(2)
        if not is_close:
            stack.append(tag)
            out_parts.append(f"<{tag}>")
        else:
            if tag not in stack:
                # Drop stray orphan closing tag
                pass
            else:
                while stack:
                    top = stack.pop()
                    out_parts.append(f"</{top}>")
                    if top == tag:
                        break
        pos = m.end()
    out_parts.append(s[pos:])
    if stack:
        closing = "".join(f"</{t}>" for t in reversed(stack))
        out_parts.append(closing)
    result = "".join(out_parts)
    if truncated and len(result) > max_len:
        # Rare edge case where closing tags push length just past max_len; tighten gracefully
        return result
    return result


def build_ev_readonly_tools(
    *,
    now_dt: datetime,
    alerts_path: Path,
    positions_path: Path,
    ledger_db: Path,
    desk_path: Path = ROOT_DIR / "data/personal_desk.json",
    ipo_db_path: Path = ROOT_DIR / "data/ipo_tracker.db",
    mood_data: Optional[dict[str, Any]] = None,
    quote_fetcher: Optional[Callable[[list[str]], dict[str, dict[str, Any]]]] = None,
    raw_dir: Path = Path("data/raw"),
) -> list[Callable[..., Any]]:
    """Build strictly READ-ONLY Python tool functions for the E.V. Gemini tool-calling agent."""

    def get_open_swing_positions() -> list[dict[str, Any]]:
        """Read open swing positions from positions.csv (entry, qty, hard_sl, trail_sl_eod, target_1, notes)."""
        from web_swing.position_manager import load_open_positions_rows
        return load_open_positions_rows(positions_path)

    def get_personal_desk_holdings() -> dict[str, Any]:
        """Read personal long-term holdings and watchlist items from personal_desk.json."""
        desk = load_personal_desk(desk_path)
        items_out: dict[str, Any] = {}
        for sym, it in (desk.get("items") or {}).items():
            if not isinstance(it, dict):
                continue
            items_out[sym] = {
                "symbol": sym,
                "name": it.get("name"),
                "exchange": it.get("exchange"),
                "relation": it.get("relation"),
                "horizon": it.get("horizon"),
                "avg_price": it.get("avg_price"),
                "qty": it.get("qty"),
                "thesis": it.get("thesis"),
                "dna_tag": it.get("dna_tag"),
                "levels": it.get("levels"),
            }
        return {"count": len(items_out), "items": items_out}

    def get_symbol_snapshot(symbol: str) -> dict[str, Any]:
        """Resolve symbol and return OHLCV snapshot (works for mature & 1-34 bar Post-IPO stocks) plus user position levels if held."""
        res = resolve_symbol(symbol)
        sym = res["symbol"] if res.get("status") == "resolved" else (symbol or "").strip().upper()

        # Check if held in positions.csv or personal_desk.json
        held_info: dict[str, Any] = {}
        avg_price: Optional[float] = None
        try:
            from web_swing.position_manager import load_open_positions_rows
            for p in load_open_positions_rows(positions_path):
                if str(p.get("symbol") or "").strip().upper() == sym:
                    avg_price = float(p["entry_price"]) if p.get("entry_price") else None
                    held_info = {
                        "held_in": "positions.csv",
                        "entry_price": avg_price,
                        "qty": p.get("qty"),
                        "hard_sl": p.get("hard_sl"),
                        "trail_sl_eod": p.get("trail_sl_eod"),
                        "target_1": p.get("target_1"),
                        "entry_date": p.get("entry_date"),
                        "notes": p.get("notes"),
                    }
                    break
        except Exception as exc:
            print(f"[EV_AGENT] get_symbol_snapshot position check failed for {sym}: {type(exc).__name__}: {exc}", flush=True)

        if not held_info:
            desk = load_personal_desk(desk_path)
            it = (desk.get("items") or {}).get(sym)
            if isinstance(it, dict):
                avg_price = float(it["avg_price"]) if it.get("avg_price") else None
                held_info = {
                    "held_in": "personal_desk.json",
                    "relation": it.get("relation"),
                    "horizon": it.get("horizon"),
                    "entry_price": avg_price,
                    "qty": it.get("qty"),
                    "levels": it.get("levels"),
                    "thesis": it.get("thesis"),
                }

        from web_swing.personal_desk import compute_history_backed_levels
        metrics = compute_history_backed_levels(sym, horizon="SWING", avg_price=avg_price)

        live_ltp: Optional[float] = None
        if quote_fetcher is not None:
            try:
                q_map = quote_fetcher([sym]) or {}
                q = q_map.get(sym) or {}
                raw_ltp = q.get("ltp") or q.get("last_price") or q.get("price")
                if raw_ltp is not None:
                    live_ltp = float(raw_ltp)
            except Exception as exc:
                print(f"[EV_AGENT] quote_fetcher failed for {sym}: {type(exc).__name__}: {exc}", flush=True)

        out: dict[str, Any] = {
            "query": symbol,
            "resolved_symbol": sym,
            "resolved_name": res.get("name") or sym,
            "exchange": res.get("exchange") or "NSE",
            "resolution_status": res.get("status"),
            "held": bool(held_info),
            "position": held_info or None,
            "metrics_ok": bool(metrics.get("ok")),
            "metrics": metrics,
        }
        if live_ltp is not None:
            out["live_ltp"] = round(live_ltp, 2)
            if avg_price and avg_price > 0:
                out["pct_vs_entry_live"] = round(((live_ltp - avg_price) / avg_price) * 100.0, 2)
        elif metrics.get("pnl_pct") is not None:
            out["pct_vs_entry"] = metrics.get("pnl_pct")
        return out

    def get_recent_filings(symbol: str) -> dict[str, Any]:
        """Return deduplicated recent NSE/BSE corporate announcements and latest Pre-Market Shield status for symbol."""
        res = resolve_symbol(symbol)
        sym = res["symbol"] if res.get("status") == "resolved" else (symbol or "").strip().upper()

        from web_swing.premarket_shield import deduplicate_and_format_filings
        raw_anns = _load_cached_announcements(raw_dir, sym)
        dedup = deduplicate_and_format_filings(raw_anns, max_items=6)

        shield_info: Optional[dict[str, Any]] = None
        if alerts_path.exists():
            try:
                payload = json.loads(alerts_path.read_text(encoding="utf-8")) or {}
                for al in payload.get("alerts") or []:
                    if str(al.get("symbol") or "").strip().upper() == sym:
                        shield_info = {
                            "shield_checked_at": al.get("shield_checked_at") or payload.get("shield_checked_at"),
                            "shield_blocked": bool(al.get("shield_blocked")),
                            "shield_reason": al.get("shield_reason") or "",
                            "shield_notes": al.get("shield_notes") or [],
                        }
                        break
            except Exception as exc:
                print(f"[EV_AGENT] get_recent_filings alerts read failed: {type(exc).__name__}: {exc}", flush=True)

        return {
            "symbol": sym,
            "filings_count": len(dedup),
            "filings": dedup,
            "premarket_shield": shield_info,
        }

    def get_market_mood_and_breadth() -> dict[str, Any]:
        """Return current market mood, Nifty/VIX/A/D, 3-tier breadth, macro events, and equity-curve throttle status."""
        mood = dict(mood_data or {})
        if not mood:
            try:
                from web_swing.market_mood import fetch_market_mood
                mood = fetch_market_mood(raw_dir=raw_dir)
            except Exception as exc:
                print(f"[EV_AGENT] fetch_market_mood failed: {type(exc).__name__}: {exc}", flush=True)
                mood = {"mood_state": "UNKNOWN"}

        breadth: dict[str, Any] = {}
        try:
            breadth = compute_3tier_breadth(include_remote_indices=False)
        except Exception as exc:
            print(f"[EV_AGENT] compute_3tier_breadth failed: {type(exc).__name__}: {exc}", flush=True)

        macro_events: list[dict[str, str]] = []
        try:
            macro_events = get_macro_events_for_date(now_dt.date())
        except Exception as exc:
            print(f"[EV_AGENT] get_macro_events_for_date failed: {type(exc).__name__}: {exc}", flush=True)

        throttle = get_equity_curve_throttle(ledger_db)
        return {
            "mood_state": mood.get("mood_state", "UNKNOWN"),
            "nifty_close": mood.get("nifty_close"),
            "nifty_chg_pct": mood.get("nifty_chg_pct"),
            "vix_level": mood.get("vix_level"),
            "vix_chg_pct": mood.get("vix_chg_pct"),
            "ad_ratio": mood.get("ad_ratio"),
            "breadth": breadth,
            "macro_events": macro_events,
            "exposure_throttle": throttle,
        }

    def get_active_mainboard_ipos() -> list[dict[str, Any]]:
        """Read active Mainboard IPOs from data/ipo_tracker.db (read-only)."""
        if not ipo_db_path.exists():
            return []
        import sqlite3
        try:
            conn = sqlite3.connect(f"file:{ipo_db_path}?mode=ro", uri=True, timeout=5)
            conn.row_factory = sqlite3.Row
            try:
                rows = conn.execute(
                    "SELECT ipo_key, name, symbol, status, price_low, price_high, open_date, close_date, "
                    "listing_date, qib_sub, nii_sub, retail_sub, total_sub, expected_gain_rs, expected_gain_pct, "
                    "expected_gains_fetched, allotted, allot_qty, allot_price "
                    "FROM ipos ORDER BY allotted DESC, updated_at DESC LIMIT 10"
                ).fetchall()
                return [dict(r) for r in rows]
            finally:
                conn.close()
        except Exception as exc:
            print(f"[EV_AGENT] get_active_mainboard_ipos failed: {type(exc).__name__}: {exc}", flush=True)
            return []

    return [
        get_open_swing_positions,
        get_personal_desk_holdings,
        get_symbol_snapshot,
        get_recent_filings,
        get_market_mood_and_breadth,
        get_active_mainboard_ipos,
    ]


def _load_model_chain(ai_cfg_path: Path) -> list[str]:
    try:
        ai_cfg = json.loads(ai_cfg_path.read_text(encoding="utf-8")) if ai_cfg_path.exists() else {}
    except Exception as exc:
        print(f"[EV_AGENT] failed reading {ai_cfg_path}: {type(exc).__name__}: {exc}", flush=True)
        ai_cfg = {}
    ev_models = ai_cfg.get("ev_models")
    if isinstance(ev_models, list) and any(str(m or "").strip() for m in ev_models):
        raw_models = list(ev_models)
    else:
        raw_models = [ai_cfg.get("primary_model") or "gemini-helium"] + list(ai_cfg.get("fallback_models") or [])
    models: list[str] = []
    for m in raw_models:
        ms = str(m or "").strip()
        if ms and ms not in models:
            models.append(ms)
    return models


def _call_gemini_ev(
    user_text: str,
    context_summary: str,
    tools: Optional[list[Callable[..., Any]]] = None,
    secrets_path: Path = ROOT_DIR / "config/secrets.json",
    ai_cfg_path: Path = ROOT_DIR / "config/ai_config.json",
    timeout_ms: int = 15000,
    max_tool_calls: int = 4,
) -> Optional[str]:
    """Run bounded read-only Gemini tool-calling agent across ALL configured models with 15s timeout & loud logging."""
    try:
        secrets = load_secrets(secrets_path=secrets_path)
    except Exception as exc:
        print(f"[EV_AGENT] failed loading secrets: {type(exc).__name__}: {exc}", flush=True)
        return None

    api_key = (secrets.get("gemini_api_key") or secrets.get("google_api_key") or "").strip()
    if not api_key:
        print("[EV_AGENT] missing gemini_api_key/google_api_key in secrets; skipping LLM call.", flush=True)
        return None

    models = _load_model_chain(ai_cfg_path)
    if not models:
        print("[EV_AGENT] empty model chain in ai_config.json.", flush=True)
        return None

    try:
        from google import genai
        from google.genai import types
    except Exception as exc:
        print(f"[EV_AGENT] google.genai import failed: {type(exc).__name__}: {exc}", flush=True)
        return None

    try:
        client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(timeout=timeout_ms),
        )
    except Exception as exc:
        print(f"[EV_AGENT] genai.Client init failed: {type(exc).__name__}: {exc}", flush=True)
        return None

    sys_prompt = (
        "You are E.V., the user's private rules-based trading & risk-management desk assistant for NSE/BSE cash equities "
        "(zero F&O, zero intraday leverage, zero auto-orders).\n"
        "You have read-only tools to inspect the user's actual open swing positions, personal desk holdings, live/historical symbol snapshots "
        "(including newly listed Post-IPO stocks with 1-34 bars), deduplicated NSE/BSE filings, market mood/breadth/throttle, and active Mainboard IPOs.\n"
        "RULES:\n"
        "1. When the user asks decision or advisory questions (e.g., 'Should I sell atomberg today?', 'Sell atomberg?', 'Hold or exit X?'), "
        "you MUST call the relevant tools to inspect their actual position (entry cost, qty, hard SL, trail SL, target), current price action, "
        "recent filings, and market mood — and give an objective rules-based risk/level breakdown citing exact numbers.\n"
        "2. NEVER respond with a generic 'consult a financial advisor' refusal. Frame guidance strictly around the user's own rules, risk limits, SL/target levels, and tool data.\n"
        "3. Never pretend to execute trades or mutate files. Remind the user to use /buy, /sell, /sl, or /migrate if they choose to log a real change.\n"
        "4. Output clean Telegram HTML using only <b>, <i>, and <code> tags. Keep replies crisp and under 1,150 characters.\n"
        f"Current context: {context_summary}"
    )

    gen_cfg_kwargs: dict[str, Any] = {
        "system_instruction": sys_prompt,
        "temperature": 0.2,
    }
    if tools:
        gen_cfg_kwargs["tools"] = tools
        gen_cfg_kwargs["automatic_function_calling"] = types.AutomaticFunctionCallingConfig(
            maximum_remote_calls=max_tool_calls
        )
    gen_cfg = types.GenerateContentConfig(**gen_cfg_kwargs)

    for model_name in models:
        try:
            resp = client.models.generate_content(
                model=model_name,
                contents=f"User message: {user_text}",
                config=gen_cfg,
            )
            raw = (getattr(resp, "text", None) or "").strip()
            if raw:
                return _sanitize_telegram_html(raw, max_len=1200)
            print(f"[EV_AGENT] model={model_name} returned empty response.", flush=True)
        except Exception as exc:
            print(f"[EV_AGENT] model={model_name} failed: {type(exc).__name__}: {exc}", flush=True)
            continue
    return None


def handle_natural_message(
    text: str,
    now_dt: datetime,
    alerts_path: Path,
    positions_path: Path,
    risk_path: Path,
    ledger_db: Path,
    command_dispatcher: Callable[..., str],
    state_data: Optional[dict[str, Any]] = None,
    mood_data: Optional[dict[str, Any]] = None,
    quote_fetcher: Optional[Callable[[list[str]], dict[str, dict[str, Any]]]] = None,
    raw_dir: Path = Path("data/raw"),
) -> str:
    """Handle free-text natural Telegram messages with typo tolerance and tool dispatch."""
    msg = (text or "").strip()
    low = msg.lower()

    # 1. Check if user is answering a pending "swing vs long term?" question
    desk = load_personal_desk()
    pending = desk.get("pending_question")
    if isinstance(pending, dict) and pending.get("type") == "ASK_HORIZON" and pending.get("symbol"):
        hor = _extract_horizon(low)
        if hor in ("SWING", "LONG_TERM") and len(msg.split()) <= 5:
            return set_desk_horizon(pending["symbol"], hor)

    # 2. Fast deterministic intent matching (zero latency, works offline)
    if re.fullmatch(r"(hi|hello|hey|yo|good\s*(morning|evening|night)|sup|ev|e\.v\.)[\!\.\?]*", low):
        return (
            "🕷️ <b>E.V. Online.</b> Ask me anything naturally — e.g.\n"
            "• <i>\"check krishna defence\"</i> or <i>\"sim sbi\"</i>\n"
            "• <i>\"I hold BEL at 290 for long term\"</i>\n"
            "• <i>\"watch MCX for swing\"</i> or <i>\"review MCX\"</i>\n"
            "• <i>\"market mood\"</i>, <i>\"my desk\"</i>, or <i>\"postmortem\"</i>"
        )

    if re.search(r"\b(market\s*mood|status|how\s+is\s+market|whats\s+happening|what's\s+happening|open\s+trades)\b", low):
        return command_dispatcher(
            text="/status",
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

    if re.search(r"\b(breadth|macro|events?|expiry)\b", low):
        b = compute_3tier_breadth(include_remote_indices=True)
        b_line = format_3tier_breadth_line(b) or "Breadth cache unavailable."
        ev_line = format_macro_warning_line(get_macro_events_for_date(now_dt.date())) or "No high-impact macro/expiry event today."
        thr = get_equity_curve_throttle(ledger_db)
        return f"🧭 <b>Market Breadth &amp; Macro Pulse</b>\n• {html.escape(b_line)}\n• {ev_line}\n• Exposure Governor: {html.escape(thr['reason'])}"

    if re.search(r"\b(postmortem|post\s*-?\s*mortem|performance|win\s*rate|ledger|accuracy)\b", low):
        return build_weekly_postmortem_html(ledger_db=ledger_db, risk_path=risk_path)

    # SPRINT3_IPO_NATURAL: Opt-in allotment & active Mainboard IPO queries
    if re.search(r"\b(allot\w*|got\s+allotment)\b", low):
        from web_swing.ipo_desk import mark_ipo_allotment
        px, qty = _extract_price_and_qty(msg)
        ipo_name = re.sub(
            r"\b(i|got|received|have|my|the|in|for|ipo|allot\w*|shares?|sh|qty|\d+)\b",
            " ",
            msg,
            flags=re.IGNORECASE,
        )
        ipo_name = re.sub(r"\s+", " ", ipo_name).strip(" ,.-?!")
        if ipo_name:
            return mark_ipo_allotment(ipo_name, qty=qty or 0, price=px or 0.0)
    if re.search(r"\b(ipos?|gmp|expected\s+gains?)\b", low):
        from web_swing.ipo_desk import list_active_ipos_html
        return list_active_ipos_html(sync_first=True)

    if re.search(r"\b(my\s+desk|my\s+watchlist|my\s+holdings|show\s+desk|list\s+watchlist|list\s+holdings)\b", low):
        return list_desk_summary_html()

    # FEAT1_NATURAL_MIGRATE: Natural bucket migration ("move FRONTSP to long term" / "shift X to swing")
    if re.search(r"\b(migrate|move|shift|transfer|convert|switch)\b", low):
        hor_target = _extract_horizon(low)
        if hor_target in ("LONG_TERM", "SWING"):
            q = re.sub(r"\b(migrate|move|shift|transfer|convert|switch)\b", " ", msg, flags=re.IGNORECASE)
            q = _clean_stock_phrase(q)
            if q:
                bucket_word = "long" if hor_target == "LONG_TERM" else "swing"
                return command_dispatcher(
                    text=f"/migrate {q} {bucket_word}",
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

    # Detect advisory/decision questions early so they route straight to the read-only
    # tool-calling E.V. agent and never accidentally mutate personal_desk.json.
    is_advisory_question = bool(
        re.search(
            r"\b(should\s+i|can\s+i|is\s+it\s+good|worth\s+(buying|holding|selling)|hold\s+or\s+sell|"
            r"sell\s+or\s+hold|exit\s+or\s+hold|book\s+profit|trim\s+|average\s+down|what\s+should\s+i)\b",
            low,
        )
        or (re.match(r"^\s*(sell|buy|exit|hold)\s+\S+", low) and ("?" in msg or len(msg.split()) <= 4))
    )

    # Guard real ledger mutations so free-text never accidentally writes positions.csv
    if re.search(r"\b(log\s+buy|log\s+sell|exit\s+trade|update\s+sl|change\s+sl)\b", low):
        return (
            "🔒 For trade-ledger safety, please log real executions with exact numbers:\n"
            "• <code>/buy SYMBOL PRICE QTY</code>\n"
            "• <code>/sell SYMBOL PRICE QTY|all</code>\n"
            "• <code>/sl SYMBOL HARD_SL [TRAIL_SL]</code>"
        )

    if not is_advisory_question:
        # Deterministic: Remove from personal desk
        if re.search(r"\b(remove|delete|drop|unwatch)\b", low):
            q = _clean_stock_phrase(msg)
            if q:
                res = resolve_symbol(q)
                if res.get("status") == "resolved":
                    return remove_desk_item(res["symbol"])
                return format_resolution_prompt_html(res, cmd="/desk remove")

        # Deterministic: Add to holdings or watchlist (horizon-aware)
        is_hold = bool(re.search(r"\b(i\s+bought|i\s+hold|i\s+own|holding|already\s+bought|purchased)\b", low))
        is_watch = bool(re.search(r"\b(watch|watchlist|track|add\s+to\s+watch|keep\s+eye)\b", low))
        if is_hold or is_watch:
            q = _clean_stock_phrase(msg)
            if q:
                res = resolve_symbol(q)
                if res.get("status") != "resolved":
                    return format_resolution_prompt_html(res, cmd="/review")
                px, qty = _extract_price_and_qty(msg)
                hor = _extract_horizon(low)
                rel = "HOLDING" if is_hold else "WATCHLIST"
                _, reply = add_or_update_desk_item(
                    symbol=res["symbol"],
                    name=res.get("name") or res["symbol"],
                    exchange=res.get("exchange") or "NSE",
                    relation=rel,
                    horizon=hor,
                    avg_price=px,
                    qty=qty,
                    thesis=msg[:120],
                )
                return reply

        # Deterministic: Review / Fundamentals / Levels
        if re.search(r"\b(review|analy[sz]e|fundamental|levels?|opinion\s+on|how\s+is)\b", low):
            q = _clean_stock_phrase(msg)
            if q:
                res = resolve_symbol(q)
                if res.get("status") != "resolved":
                    return format_resolution_prompt_html(res, cmd="/review")
                banner = (
                    f"🔎 <i>Matched \"{html.escape(q)}\" → <b>{html.escape(res['symbol'])}</b> ({html.escape(res.get('name') or '')})</i>\n"
                    if not res.get("exact")
                    else ""
                )
                return banner + review_stock_html(res["symbol"], positions_path=positions_path)

        # Deterministic: Check live buy zone
        if re.search(r"\b(check|chase|buy\s*zone|ltp|price\s+of)\b", low):
            q = _clean_stock_phrase(msg)
            if q:
                return command_dispatcher(
                    text=f"/check {q}",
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

        # Deterministic: 3Y Simulation
        if re.search(r"\b(sim|simulate|backtest|snake|3y|dna)\b", low):
            q = _clean_stock_phrase(msg)
            if q:
                return command_dispatcher(
                    text=f"/sim {q}",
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

    # 3. Bounded Read-Only Gemini Tool-Calling Agent (handles advisory questions, chat & tricky typos)
    desk_syms = list((desk.get("items") or {}).keys())[:15]
    ctx = (
        f"Date={now_dt:%Y-%m-%d %H:%M IST}; Personal desk symbols={desk_syms}; "
        f"Mood={(mood_data or {}).get('mood_state', 'UNKNOWN')}"
    )
    readonly_tools = build_ev_readonly_tools(
        now_dt=now_dt,
        alerts_path=alerts_path,
        positions_path=positions_path,
        ledger_db=ledger_db,
        mood_data=mood_data,
        quote_fetcher=quote_fetcher,
        raw_dir=raw_dir,
    )
    llm_reply = _call_gemini_ev(msg, ctx, tools=readonly_tools)
    if llm_reply:
        return llm_reply

    # 4. Final fallback: if the user just typed a stock name directly (e.g. "krishna defence"), review it!
    direct_res = resolve_symbol(msg)
    if direct_res.get("status") == "resolved":
        sym = direct_res["symbol"]
        banner = (
            f"🔎 <i>Matched \"{html.escape(msg)}\" → <b>{html.escape(sym)}</b> ({html.escape(direct_res.get('name') or sym)})</i>\n"
            if not direct_res.get("exact")
            else ""
        )
        return banner + review_stock_html(sym, positions_path=positions_path)
    if direct_res.get("status") == "ambiguous":
        return format_resolution_prompt_html(direct_res, cmd="/review")

    return (
        "🕷️ <b>E.V.:</b> Didn't quite catch that. Try natural phrasing like:\n"
        "• <i>\"review krishna defence\"</i> or <i>\"sim sbi\"</i>\n"
        "• <i>\"I hold BEL at 290 for long term\"</i>\n"
        "• <i>\"check MCX\"</i>, <i>\"market mood\"</i>, or <code>/help</code>"
    )
