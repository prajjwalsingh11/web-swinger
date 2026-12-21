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


def _call_gemini_ev(
    user_text: str,
    context_summary: str,
    secrets_path: Path = ROOT_DIR / "config/secrets.json",
    ai_cfg_path: Path = ROOT_DIR / "config/ai_config.json",
) -> Optional[dict[str, Any]]:
    """Use Gemini (google.genai) for natural conversation or messy-typo intent extraction."""
    try:
        secrets = load_secrets(secrets_path=secrets_path)
        api_key = (secrets.get("gemini_api_key") or secrets.get("google_api_key") or "").strip()
        if not api_key:
            return None
        ai_cfg = json.loads(ai_cfg_path.read_text(encoding="utf-8")) if ai_cfg_path.exists() else {}
        models = [ai_cfg.get("primary_model") or "gemini-3.8-flash"] + list(ai_cfg.get("fallback_models") or [])
        models = [m for i in range(len(models)) if (m := models[i]) and m not in models[:i]]

        from google import genai
        from google.genai import types

        client = genai.Client(api_key=api_key)
        sys_prompt = (
            "You are E.V., the calm, sharp Telegram assistant for WebSwinger (NSE/BSE cash-only swing & long-term desk). "
            "Never suggest F&O or automated order execution. Understand typos and Hinglish/casual phrasing.\n"
            "Return ONLY valid JSON with keys:\n"
            '  "action": one of ["chat", "sim", "check", "review", "status", "desk_list", "desk_add", "desk_remove", "postmortem", "breadth"]\n'
            '  "query": stock name/ticker if applicable else ""\n'
            '  "relation": "HOLDING" or "WATCHLIST" (for desk_add)\n'
            '  "horizon": "SWING", "LONG_TERM", or "PENDING_HORIZON" (for desk_add)\n'
            '  "avg_price": number or null\n'
            '  "qty": integer or null\n'
            '  "thesis": short note or ""\n'
            '  "reply": concise plain-English reply if action=="chat" (max 80 words, no markdown backticks).\n'
            f"Current desk context: {context_summary}"
        )

        for model_name in models[:3]:
            try:
                resp = client.models.generate_content(
                    model=model_name,
                    contents=f"User message: {user_text}",
                    config=types.GenerateContentConfig(
                        system_instruction=sys_prompt,
                        response_mime_type="application/json",
                        temperature=0.2,
                    ),
                )
                raw = (resp.text or "").strip()
                if raw.startswith("```"):
                    raw = re.sub(r"^```(?:json)?|```$", "", raw, flags=re.MULTILINE).strip()
                parsed = json.loads(raw)
                if isinstance(parsed, dict) and parsed.get("action"):
                    return parsed
            except Exception:
                continue
    except Exception:
        return None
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
            return banner + review_stock_html(res["symbol"])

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

    # Guard real ledger mutations so free-text never accidentally writes positions.csv
    if re.search(r"\b(log\s+buy|log\s+sell|exit\s+trade|update\s+sl|change\s+sl)\b", low):
        return (
            "🔒 For trade-ledger safety, please log real executions with exact numbers:\n"
            "• <code>/buy SYMBOL PRICE QTY</code>\n"
            "• <code>/sell SYMBOL PRICE QTY|all</code>\n"
            "• <code>/sl SYMBOL HARD_SL [TRAIL_SL]</code>"
        )

    # 3. Gemini LLM Conversational Fallback (understands free-form chat & tricky typos)
    desk_syms = list((desk.get("items") or {}).keys())[:15]
    ctx = f"Personal desk symbols={desk_syms}; Mood={(mood_data or {}).get('mood_state', 'UNKNOWN')}"
    llm_plan = _call_gemini_ev(msg, ctx)
    if llm_plan:
        act = str(llm_plan.get("action") or "chat").lower()
        q = str(llm_plan.get("query") or "").strip()
        if act == "status":
            return command_dispatcher("/status", now_dt, alerts_path, positions_path, risk_path, ledger_db, state_data, mood_data, quote_fetcher, raw_dir)
        if act == "postmortem":
            return build_weekly_postmortem_html(ledger_db=ledger_db, risk_path=risk_path)
        if act == "desk_list":
            return list_desk_summary_html()
        if act == "breadth":
            b = compute_3tier_breadth(include_remote_indices=True)
            return f"🧭 <b>Breadth:</b> {html.escape(format_3tier_breadth_line(b) or 'N/A')}"
        if act in ("sim", "check") and q:
            return command_dispatcher(f"/{act} {q}", now_dt, alerts_path, positions_path, risk_path, ledger_db, state_data, mood_data, quote_fetcher, raw_dir)
        if act == "review" and q:
            res = resolve_symbol(q)
            if res.get("status") != "resolved":
                return format_resolution_prompt_html(res, cmd="/review")
            return review_stock_html(res["symbol"])
        if act == "desk_add" and q:
            res = resolve_symbol(q)
            if res.get("status") != "resolved":
                return format_resolution_prompt_html(res, cmd="/review")
            _, rep = add_or_update_desk_item(
                symbol=res["symbol"],
                name=res.get("name") or res["symbol"],
                exchange=res.get("exchange") or "NSE",
                relation=str(llm_plan.get("relation") or "WATCHLIST"),
                horizon=str(llm_plan.get("horizon") or "PENDING_HORIZON"),
                avg_price=llm_plan.get("avg_price"),
                qty=llm_plan.get("qty"),
                thesis=str(llm_plan.get("thesis") or msg[:120]),
            )
            return rep
        if act == "desk_remove" and q:
            res = resolve_symbol(q)
            if res.get("status") == "resolved":
                return remove_desk_item(res["symbol"])
        if llm_plan.get("reply"):
            return f"🕷️ <b>E.V.:</b> {html.escape(str(llm_plan['reply']))}"

    # 4. Final fallback: if the user just typed a stock name directly (e.g. "krishna defence"), review it!
    direct_res = resolve_symbol(msg)
    if direct_res.get("status") == "resolved":
        sym = direct_res["symbol"]
        banner = (
            f"🔎 <i>Matched \"{html.escape(msg)}\" → <b>{html.escape(sym)}</b> ({html.escape(direct_res.get('name') or sym)})</i>\n"
            if not direct_res.get("exact")
            else ""
        )
        return banner + review_stock_html(sym)
    if direct_res.get("status") == "ambiguous":
        return format_resolution_prompt_html(direct_res, cmd="/review")

    return (
        "🕷️ <b>E.V.:</b> Didn't quite catch that. Try natural phrasing like:\n"
        "• <i>\"review krishna defence\"</i> or <i>\"sim sbi\"</i>\n"
        "• <i>\"I hold BEL at 290 for long term\"</i>\n"
        "• <i>\"check MCX\"</i>, <i>\"market mood\"</i>, or <code>/help</code>"
    )
