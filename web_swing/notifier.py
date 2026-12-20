"""Lightweight Telegram Bot API notifier (pure requests.post, HTML parse mode)."""

from __future__ import annotations

import html
import json
import re
from datetime import date
from pathlib import Path
from typing import Any, Optional

import requests

TELEGRAM_MAX_MESSAGE_LEN = 4096
TELEGRAM_MAX_CAPTION_LEN = 1024
TELEGRAM_SAFE_CAPTION_LEN = 980

DEFAULT_SECRETS = {
    "telegram_bot_token": "",
    "telegram_chat_id": "",
    "gemini_api_key": "",
}


def load_secrets(
    secrets_path: Path | str = Path("config/secrets.json"),
    example_path: Path | str = Path("config/secrets.example.json"),
) -> dict[str, str]:
    """Load secrets.json, auto-creating it from secrets.example.json if missing."""
    s_path = Path(secrets_path)
    ex_path = Path(example_path)

    if not s_path.exists():
        s_path.parent.mkdir(parents=True, exist_ok=True)
        if ex_path.exists():
            s_path.write_text(ex_path.read_text(encoding="utf-8"), encoding="utf-8")
        else:
            s_path.write_text(json.dumps(DEFAULT_SECRETS, indent=2) + "\n", encoding="utf-8")

    try:
        data = json.loads(s_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {k: str(v or "").strip() for k, v in data.items()}
    except Exception:
        pass
    return dict(DEFAULT_SECRETS)


def _chunk_message(text: str, max_len: int = 4000) -> list[str]:
    if len(text) <= max_len:
        return [text]
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0
    for line in text.splitlines(keepends=True):
        if len(line) > max_len:
            if current:
                chunks.append("".join(current))
                current, current_len = [], 0
            for i in range(0, len(line), max_len):
                chunks.append(line[i : i + max_len])
            continue
        if current_len + len(line) > max_len:
            chunks.append("".join(current))
            current = [line]
            current_len = len(line)
        else:
            current.append(line)
            current_len += len(line)
    if current:
        chunks.append("".join(current))
    return chunks


def send_telegram_message(
    token: str,
    chat_id: str,
    text_html: str,
    timeout: int = 15,
) -> bool:
    """Send HTML-formatted message(s) safely under Telegram's 4096-char limit."""
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    ok = True
    for chunk in _chunk_message(text_html, max_len=TELEGRAM_MAX_MESSAGE_LEN - 96):
        try:
            resp = requests.post(
                url,
                json={
                    "chat_id": chat_id,
                    "text": chunk,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
                timeout=timeout,
            )
            if resp.status_code != 200:
                print(f"      -> Telegram sendMessage error ({resp.status_code}): {resp.text[:200]}")
                ok = False
        except Exception as exc:
            print(f"      -> Telegram sendMessage failed: {exc}")
            ok = False
    return ok


_HTML_TOKEN_RE = re.compile(r"<[^>]+>|&[a-zA-Z0-9#]+;|.", flags=re.DOTALL)


def _truncate_html_caption(caption: str, max_rendered: int = TELEGRAM_SAFE_CAPTION_LEN) -> str:
    """Truncate HTML caption cleanly at sentence/word boundary within rendered char limit."""
    tokens = _HTML_TOKEN_RE.findall(caption or "")
    rendered_positions: list[tuple[int, int, str, list[str]]] = []
    raw_pos = 0
    rendered_len = 0
    open_tags: list[str] = []

    for tok in tokens:
        raw_end = raw_pos + len(tok)
        if tok.startswith("<") and tok.endswith(">"):
            tag_m = re.match(r"^<\s*(/?)\s*([a-zA-Z0-9]+)", tok)
            if tag_m:
                is_close, tag_name = bool(tag_m.group(1)), tag_m.group(2).lower()
                if not is_close and not tok.endswith("/>"):
                    open_tags.append(tag_name)
                elif is_close and tag_name in open_tags:
                    idx = len(open_tags) - 1 - open_tags[::-1].index(tag_name)
                    open_tags.pop(idx)
        else:
            rendered_len += 1
            ch = html.unescape(tok) if tok.startswith("&") else tok
            rendered_positions.append((raw_pos, raw_end, ch, list(open_tags)))
        raw_pos = raw_end

    if rendered_len <= max_rendered:
        return caption

    limit = max(1, max_rendered - 3)
    within = rendered_positions[:limit]
    if not within:
        return "..."

    # Prefer full sentence boundary (>= 55% of limit), otherwise last word boundary.
    sentence_cut_idx: Optional[int] = None
    word_cut_idx: Optional[int] = None
    for i in range(len(within) - 1, 0, -1):
        ch = within[i][2]
        prev_ch = within[i - 1][2]
        if ch.isspace():
            if word_cut_idx is None:
                word_cut_idx = i
            if prev_ch in ".!?" and i >= int(limit * 0.55):
                sentence_cut_idx = i
                break

    cut_idx = sentence_cut_idx if sentence_cut_idx is not None else word_cut_idx
    if cut_idx is None or cut_idx <= 0:
        cut_idx = len(within)

    raw_cut_end = within[cut_idx - 1][1]
    closing_tags_at_cut = within[cut_idx - 1][3]
    truncated = caption[:raw_cut_end].rstrip(".,;:!?- \t\r\n")
    for tag in reversed(closing_tags_at_cut):
        truncated += f"</{tag}>"
    return truncated + "..."


def send_telegram_photo(
    token: str,
    chat_id: str,
    photo_path: Path,
    caption: str = "",
    timeout: int = 15,
) -> bool:
    """Send PNG chart via sendPhoto with caption strictly capped under 980 rendered chars."""
    if not photo_path.exists():
        return False

    safe_caption = _truncate_html_caption(caption, max_rendered=TELEGRAM_SAFE_CAPTION_LEN)

    url = f"https://api.telegram.org/bot{token}/sendPhoto"
    try:
        with photo_path.open("rb") as fh:
            resp = requests.post(
                url,
                data={
                    "chat_id": chat_id,
                    "caption": safe_caption,
                    "parse_mode": "HTML",
                },
                files={"photo": (photo_path.name, fh, "image/png")},
                timeout=timeout,
            )
        if resp.status_code != 200:
            print(f"      -> Telegram sendPhoto error ({resp.status_code}): {resp.text[:200]}")
            return False
        return True
    except Exception as exc:
        print(f"      -> Telegram sendPhoto failed: {exc}")
        return False


def send_evening_heartbeat(
    secrets: dict[str, str],
    run_date: date,
    trading_date: date,
    regime_data: dict[str, Any],
    open_positions: list[dict[str, Any]],
    sniper_candidates: list[dict[str, Any]],
    tech_map: dict[str, dict[str, Any]],
    ledger_summary: dict[str, Any],
    chart_paths: dict[str, dict[str, Any]],
    ai_audit_results: Optional[list[dict[str, Any]]] = None,
) -> bool:
    """Send evening heartbeat summary + approved Sniper Daily PNGs if Telegram credentials exist."""
    token = (secrets.get("telegram_bot_token") or "").strip()
    chat_id = (secrets.get("telegram_chat_id") or "").strip()
    if not token or not chat_id:
        print("      -> Skipping Telegram notification: credentials not configured in config/secrets.json.")
        return False

    is_stale = (run_date - trading_date).days > 3 or (run_date.weekday() < 5 and trading_date < run_date)
    stale_tag = " [STALE DATA]" if is_stale else ""
    regime_lbl = html.escape(str(regime_data.get("status_label") or "UNKNOWN"))

    lines = [
        f"🕷️ <b>WebSwinger Heartbeat — {run_date:%Y-%m-%d}</b>",
        f"Bhavcopy: <code>{trading_date:%Y-%m-%d}</code>{html.escape(stale_tag)} | Regime: <b>{regime_lbl}</b>",
        "",
    ]

    if open_positions:
        alerts = [p for p in open_positions if p.get("action") != "HOLD"]
        if alerts:
            alert_txt = "; ".join(f"{p['symbol']}: {p['action']}" for p in alerts[:5])
            lines.append(f"<b>Open Position Alerts ({len(alerts)}):</b> {html.escape(alert_txt)}")
        else:
            lines.append(f"<b>Open Positions:</b> {len(open_positions)} OPEN (all HOLD)")
    else:
        lines.append("<b>Open Positions:</b> None")
    lines.append("")

    uniq = ledger_summary.get("unique") or {}
    u_eval = uniq.get("evaluated", 0)
    u_piv = f"{uniq['pivot_trigger_rate_pct']:.1f}%" if uniq.get("pivot_trigger_rate_pct") is not None else "N/A"
    u_sl20 = f"{uniq['sl_20x_rate_pct']:.1f}%" if uniq.get("sl_20x_rate_pct") is not None else "N/A"
    u_net = f"{uniq['avg_net_open_pct']:+.2f}%" if uniq.get("avg_net_open_pct") is not None else "N/A"
    lines.append(
        f"<b>Ledger (30D Unique):</b> n={u_eval} | PivTrig={u_piv} | 2xSL={u_sl20} | NetOpen={u_net}"
    )
    lines.append("")

    approved: list[dict[str, Any]] = []
    if ai_audit_results is not None:
        approved = [g for g in ai_audit_results if g["verdict"] in ("BUY_TRIGGER", "GTT_WATCHLIST")]
        lines.append(f"<b>AI Chart Audit:</b> Approved {len(approved)} / Audited {len(ai_audit_results)}")
        for g in ai_audit_results:
            verdict_s = html.escape(g["verdict"])
            setup_s = html.escape(g["setup_type"])
            lines.append(f"- <code>{html.escape(g['symbol'])}</code>: <b>{verdict_s}</b> ({g['confidence']} | {setup_s})")
        if not approved:
            lines.extend(["", "0 A+ setups cleared AI chart audit tonight. Standing aside."])
    else:
        top5 = sniper_candidates[:5]
        if not top5:
            lines.append("<b>Top-5 Sniper:</b> 0 actionable setups today.")
        else:
            lines.append("<b>Top-5 Sniper Candidates:</b>")
            for idx, cand in enumerate(top5, start=1):
                sym = cand["symbol"]
                tech = tech_map.get(sym) or {}
                close_s = f"₹{cand['close']:.2f}" if cand.get("close") is not None else "N/A"
                piv = tech.get("pivot_high_60d")
                piv_s = f"₹{piv:.2f}" if piv is not None else "N/A"
                sl20 = tech.get("sl_2_0x_atr")
                sl20_s = f"₹{sl20:.2f}" if sl20 is not None else "N/A"
                lines.append(
                    f"{idx}. <code>{html.escape(sym)}</code> | S{cand['score']} | {close_s} | Piv {piv_s} | 2xSL {sl20_s}"
                )

    msg_ok = send_telegram_message(token, chat_id, "\n".join(lines))

    photo_ok = True
    if ai_audit_results is not None:
        for g in approved:
            sym = g["symbol"]
            daily_png = (chart_paths.get(sym) or {}).get("daily")
            if not daily_png or not Path(daily_png).exists():
                continue
            notes_plain = " ".join(str(g.get("chart_notes") or "").split()).strip()
            caption = "\n".join(
                [
                    f"<b>{html.escape(sym)} — {html.escape(g['verdict'])} ({html.escape(g['confidence'])})</b>",
                    f"Setup: {html.escape(g['setup_type'])}",
                    f"Trigger: ₹{g['entry_trigger']:.2f} (Max Chase: ₹{g['max_chase_price']:.2f})",
                    f"Hard SL (2x): ₹{g['hard_sl']:.2f} | EOD Trail SL: ₹{g['trail_sl_eod']:.2f} | Target 1: ₹{g['target_1']:.2f}",
                    f"Qty: {g['sized_qty']} (Risk ₹{g['risk_rs']:,.0f})",
                    html.escape(notes_plain),
                ]
            )
            if not send_telegram_photo(token, chat_id, Path(daily_png), caption=caption):
                photo_ok = False
    elif sniper_candidates:
        top1 = sniper_candidates[0]
        top1_sym = top1["symbol"]
        daily_png = (chart_paths.get(top1_sym) or {}).get("daily")
        if daily_png and Path(daily_png).exists():
            caption = (
                f"<b>#1 {html.escape(top1_sym)} (Score S{top1['score']})</b> — "
                f"Daily Chart ({trading_date:%Y-%m-%d})"
            )
            photo_ok = send_telegram_photo(token, chat_id, Path(daily_png), caption=caption)

    return msg_ok and photo_ok
