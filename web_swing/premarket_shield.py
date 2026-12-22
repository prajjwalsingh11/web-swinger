"""08:45 IST Pre-Market Shield — Overnight NSE filings, earnings, surveillance & FIFO lock."""
from __future__ import annotations

import argparse
import csv
import html
import json
import os
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional

import requests

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from web_swing.catalyst_enricher import fetch_event_risk_shield
from web_swing.live_watcher import load_holidays, now_ist
from web_swing.notifier import load_secrets
from web_swing.nse_client import NSEClient
from web_swing.position_manager import load_active_alerts_file, load_open_positions_rows, load_risk_config

NEGATIVE_FILING_RE = re.compile(
    r"(resign\w*\s+of\s+(cfo|ceo|md|auditor|director|company\s+secretary)|"
    r"auditor\s+resign|sebi\s+(order|notice|penalty|ban|show\s*cause)|"
    r"usfda\s+(warning|oai|form\s*483|import\s+alert)|"
    r"search\s+and\s+seizure|income\s+tax\s+raid|ed\s+raid|cbi\s+|"
    r"default\s+in\s+payment|credit\s+rating\s+downgrade|fraud|insolvency|cirp|"
    r"offer\s+for\s+sale|\bofs\b|floor\s+price|\bqip\b|qualified\s+institutional\s+placement|"
    r"plant\s+(closure|shutdown|fire)|strike\s+at\s+plant|invocation\s+of\s+pledge)",
    re.IGNORECASE,
)

POSITIVE_FILING_RE = re.compile(
    r"(order\s+win|bagged\s+order|letter\s+of\s+(award|intent)|\bloa\b|contract\s+worth|"
    r"usfda\s+approval|commissioning|commercial\s+production|capacity\s+expansion|"
    r"strategic\s+acquisition|buyback|bonus\s+issue|record\s+(revenue|profit))",
    re.IGNORECASE,
)

CORP_ACTION_BLOCK_RE = re.compile(
    r"(split|sub-?division|bonus|demerger|rights\s+issue|amalgamation|merger)",
    re.IGNORECASE,
)

SURVEILLANCE_FLAG_RE = re.compile(r"\b(ASM|GSM|ESM|IRP|T2T|BE|BZ|SM|ST)\b", re.IGNORECASE)
RESTRICTED_SERIES = {"BE", "BZ", "SM", "ST", "IT", "IV"}

_FILING_PREFIX_RE = re.compile(
    r"^[A-Za-z0-9&\.\-\s]{2,80}?\bhas\s+informed\s+the\s+exchange\s+(?:about|regarding|that)\s+",
    re.IGNORECASE,
)


def _normalize_filing_key(symbol: str, category: str, headline: str) -> tuple[str, str]:
    """Normalize (symbol, subject_or_category) key to collapse duplicate NSE/BSE filings."""
    sym = str(symbol or "").strip().upper()
    cat_clean = re.sub(r"[^a-z0-9]+", " ", str(category or "").lower()).strip()
    head_clean = _FILING_PREFIX_RE.sub("", str(headline or "").strip())
    head_clean = re.sub(r"[^a-z0-9]+", " ", head_clean.lower()).strip()
    # Prefer normalized category when meaningful (e.g. "resignation of director kmp smp")
    # so identical regulatory filings with slightly varied boilerplate collapse to 1 entry.
    norm_subject = cat_clean if len(cat_clean) >= 6 else head_clean[:80]
    if not norm_subject:
        norm_subject = head_clean[:80] or "general"
    return (sym, norm_subject)


def _classify_filing_severity(blob: str) -> str:
    if NEGATIVE_FILING_RE.search(blob):
        return "NEGATIVE"
    if POSITIVE_FILING_RE.search(blob):
        return "POSITIVE"
    return "INFO"


def deduplicate_and_format_filings(
    announcements: list[dict[str, Any]],
    max_items: int = 8,
) -> list[dict[str, Any]]:
    """
    Deduplicate NSE/BSE filings per (symbol, normalized_subject_or_category) and enrich each
    entry with a concise headline snippet (<=100 chars), filing date, attachment link & severity.
    """
    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    order: list[tuple[str, str]] = []

    for ann in announcements or []:
        if not isinstance(ann, dict):
            continue
        sym = str(ann.get("symbol") or "").strip().upper()
        cat = str(ann.get("desc") or ann.get("category") or "").strip()
        raw_detail = str(ann.get("attchmntText") or ann.get("headline") or "").strip()
        cleaned_detail = _FILING_PREFIX_RE.sub("", raw_detail).strip()
        # Pick the most informative snippet (<=100 chars) so e.g. Plant Head vs CEO shows clearly
        if cleaned_detail and (not cat or len(cleaned_detail) >= len(cat)):
            best_headline = cleaned_detail
        else:
            best_headline = cat or raw_detail
        snippet = re.sub(r"\s+", " ", best_headline).strip()
        if len(snippet) > 100:
            snippet = snippet[:97].rstrip() + "..."

        filing_date = str(ann.get("an_dt") or ann.get("date") or ann.get("sort_date") or ann.get("exchdisstime") or "").strip()
        att_url = str(ann.get("attchmntFile") or ann.get("pdf_url") or ann.get("attFilePath") or "").strip()
        if att_url.lower() in ("none", "null", "-"):
            att_url = ""

        blob = f"{cat} {raw_detail}"
        severity = _classify_filing_severity(blob)

        key = _normalize_filing_key(sym, cat, raw_detail or cat)
        record = {
            "symbol": sym,
            "category": cat,
            "headline": snippet,
            "date": filing_date,
            "attachment_url": att_url,
            "severity": severity,
        }

        if key not in by_key:
            by_key[key] = record
            order.append(key)
        else:
            existing = by_key[key]
            # Upgrade entry if the duplicate carries richer headline, URL, date, or higher severity
            sev_rank = {"NEGATIVE": 2, "POSITIVE": 1, "INFO": 0}
            if sev_rank.get(severity, 0) > sev_rank.get(existing["severity"], 0):
                existing["severity"] = severity
            if len(snippet) > len(existing["headline"]):
                existing["headline"] = snippet
            if not existing["attachment_url"] and att_url:
                existing["attachment_url"] = att_url
            if not existing["date"] and filing_date:
                existing["date"] = filing_date

    results = [by_key[k] for k in order]
    return results[:max_items]


def _format_filing_plain(entry: dict[str, Any], prefix: str = "") -> str:
    """Plain-text filing summary suitable for JSON metadata (active_alerts.json)."""
    head = entry.get("headline") or entry.get("category") or "Update"
    dt = entry.get("date") or ""
    url = entry.get("attachment_url") or ""
    parts = [f"{prefix}{head}".strip()]
    if dt:
        parts.append(f"[{dt}]")
    if url:
        parts.append(f"PDF: {url}")
    return " ".join(parts)


def _format_filing_html(text: str) -> str:
    """Escape filing text safely for Telegram HTML while turning inline 'PDF: https://...' into clickable links."""
    escaped = html.escape(text)

    def _link_repl(m: re.Match[str]) -> str:
        raw_url = m.group(1)
        trimmed = raw_url.rstrip(").,;:")
        suffix = raw_url[len(trimmed):]
        if not trimmed:
            return m.group(0)
        return f'<a href="{trimmed}">PDF</a>{suffix}'

    return re.sub(r"PDF:\s*(https?://[^\s<>]+)", _link_repl, escaped)


def load_long_holdings_symbols(holdings_path: Path | str = ROOT_DIR / "data/long_holdings.csv") -> set[str]:
    """Return symbols held in long_web to prevent same-demat FIFO STCG tax collisions."""
    path = Path(holdings_path)
    if not path.exists():
        return set()
    locked: set[str] = set()
    try:
        with path.open("r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                sym = str(row.get("symbol") or "").strip().upper()
                status = str(row.get("status") or "OPEN").strip().upper()
                if sym and status in ("", "OPEN", "HOLD", "ACTIVE"):
                    locked.add(sym)
    except Exception:
        return set()
    return locked


def _parse_band_float(raw: Any) -> Optional[float]:
    if raw is None:
        return None
    m = re.search(r"(\d+(?:\.\d+)?)", str(raw))
    return float(m.group(1)) if m else None


def _send_tg_html(text: str, secrets: dict[str, str], dry_run: bool, no_telegram: bool) -> None:
    if dry_run or no_telegram:
        print("\n" + "=" * 60)
        print("[PRE-MARKET SHIELD OUTPUT]")
        print("=" * 60)
        print(text)
        print("=" * 60 + "\n")
        return
    token = (secrets.get("telegram_bot_token") or "").strip()
    chat_id = str(secrets.get("telegram_chat_id") or "").strip()
    if not token or not chat_id:
        print("[WARN] Missing Telegram credentials; printing shield output instead:\n" + text)
        return
    resp = requests.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        json={
            "chat_id": chat_id,
            "text": text[:4000],
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        },
        timeout=15,
    )
    if not resp.ok:
        print(f"[WARN] Telegram send failed ({resp.status_code}): {resp.text[:200]}")


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def run_premarket_shield(
    alerts_path: Path = ROOT_DIR / "data/active_alerts.json",
    positions_path: Path = ROOT_DIR / "data/positions.csv",
    long_holdings_path: Path = ROOT_DIR / "data/long_holdings.csv",
    risk_path: Path = ROOT_DIR / "config/risk.json",
    holidays_path: Path = ROOT_DIR / "config/nse_holidays.json",
    raw_dir: Path = ROOT_DIR / "data/raw",
    dry_run: bool = False,
    no_telegram: bool = False,
    ignore_holiday: bool = False,
    skip_nse: bool = False,
) -> dict[str, Any]:
    now_dt = now_ist()
    today = now_dt.date()
    today_str = today.strftime("%Y-%m-%d")

    holidays = load_holidays(holidays_path)
    if not ignore_holiday and today_str in holidays:
        print(f"[PRE-MARKET SHIELD] {today_str} is an NSE holiday ({holidays[today_str]}). Skipping.")
        return {"skipped": True, "reason": f"holiday:{holidays[today_str]}"}

    secrets = load_secrets()
    risk_cfg = load_risk_config(risk_path)
    alerts_payload = load_active_alerts_file(alerts_path) if alerts_path.exists() else {"alerts": []}
    alerts: list[dict[str, Any]] = list(alerts_payload.get("alerts") or [])
    open_positions = load_open_positions_rows(positions_path) if positions_path.exists() else []
    fifo_locked = load_long_holdings_symbols(long_holdings_path)

    # POLISH_BSE_DESK_SHIELD: Include Personal Desk items & check BSE .BO filings separately
    desk_items: dict[str, dict[str, Any]] = {}
    try:
        from web_swing.personal_desk import load_personal_desk
        desk_items = dict((load_personal_desk().get("items") or {}))
    except Exception:
        desk_items = {}
    all_symbols = sorted(
        {str(a.get("symbol") or "").strip().upper() for a in alerts if a.get("symbol")}
        | {str(p.get("symbol") or "").strip().upper() for p in open_positions if p.get("symbol")}
        | set(desk_items.keys())
    )
    watched_syms = [s for s in all_symbols if not s.endswith(".BO")]
    bse_desk_syms = [s for s in all_symbols if s.endswith(".BO")]

    event_shield: dict[str, dict[str, Any]] = {}
    announcements: list[dict[str, Any]] = []
    meta_map: dict[str, dict[str, Any]] = {}
    shield_ok = False
    ann_ok = False
    meta_ok_count = 0

    if not skip_nse and watched_syms:
        lookback_days = 3 if today.weekday() == 0 else 1
        try:
            with NSEClient(raw_dir=raw_dir) as nse_client:
                try:
                    event_shield = fetch_event_risk_shield(nse_client, reference_date=today) or {}
                    shield_ok = True
                except Exception as exc:
                    print(f"[WARN] Event risk shield fetch failed: {exc}")

                try:
                    announcements, _, _, _ = nse_client.fetch_announcements(
                        days=lookback_days, index="equities", reference_date=today
                    )
                    ann_ok = len(announcements) > 0
                except Exception as exc:
                    print(f"[WARN] Overnight announcements fetch failed: {exc}")

                for sym in watched_syms:
                    try:
                        meta = nse_client.fetch_quote_metadata(sym) or {}
                        meta_map[sym] = meta
                        if not meta.get("error"):
                            meta_ok_count += 1
                    except Exception as exc:
                        print(f"[WARN] Metadata fetch failed for {sym}: {exc}")
        except Exception as exc:
            print(f"[WARN] NSEClient init failed: {exc}")

    # WAVE2_BSE_AND_MACRO_SHIELD: BSE filings fallback if NSE announcements returned empty
    bse_fallback_count = 0
    if not skip_nse and not ann_ok and watched_syms:
        try:
            from web_swing.bse_client import fetch_bse_announcements
            bse_anns = fetch_bse_announcements(days=2)
            bse_fallback_count = len(bse_anns)
            for ba in bse_anns:
                announcements.append(
                    {
                        "symbol": ba.get("symbol", ""),
                        "desc": ba.get("category", "") or ba.get("headline", ""),
                        "attchmntText": ba.get("headline", ""),
                        "an_dt": ba.get("date", ""),
                        "attchmntFile": ba.get("pdf_url", ""),
                    }
                )
            if bse_fallback_count > 0:
                ann_ok = True
        except Exception:
            pass
    pipeline_degraded = (not skip_nse) and bool(watched_syms) and (not shield_ok and not ann_ok and meta_ok_count == 0)

    # Index recent announcements by watched symbol
    ann_by_sym: dict[str, list[dict[str, Any]]] = {}
    watched_set = set(watched_syms)
    for ann in announcements:
        sym = str(ann.get("symbol") or "").strip().upper()
        if sym in watched_set:
            ann_by_sym.setdefault(sym, []).append(ann)

    def inspect_symbol(sym: str) -> tuple[list[str], list[str]]:
        """Return (block_reasons, info_notes) for a symbol."""
        blocks: list[str] = []
        notes: list[str] = []

        # 1. Cross-Engine FIFO Lock
        if sym in fifo_locked:
            blocks.append("FIFO_LOCK (Held in long_web — avoid same-demat STCG reset)")

        # 2. Earnings & Corporate Actions
        ev = event_shield.get(sym) or {}
        if ev.get("has_earnings_risk"):
            blocks.append(f"EARNINGS_BLACKOUT ({ev.get('earnings_date')})")
        for flag in ev.get("flags") or []:
            if flag.startswith("[ACTION:") and CORP_ACTION_BLOCK_RE.search(flag):
                blocks.append(f"CORP_ACTION {flag}")
            elif flag.startswith("[BULK") or flag.startswith("[BLOCK"):
                notes.append(flag)
            elif flag.startswith("[ACTION:"):
                notes.append(flag)

        # 3. Surveillance & Price Band Trap
        meta = meta_map.get(sym) or {}
        if meta and not meta.get("error"):
            series = str(meta.get("series") or "EQ").strip().upper()
            band = _parse_band_float(meta.get("price_band"))
            surv_blob = " ".join(
                [
                    str(meta.get("sec_status") or ""),
                    str(meta.get("symbol_status") or ""),
                    str(meta.get("board_status") or ""),
                    " ".join(str(x) for x in (meta.get("surveillance_notes") or [])),
                ]
            )
            if meta.get("is_suspended") or meta.get("is_delisted"):
                blocks.append("SUSPENDED_OR_DELISTED")
            elif series in RESTRICTED_SERIES:
                blocks.append(f"RESTRICTED_SERIES ({series})")
            elif SURVEILLANCE_FLAG_RE.search(surv_blob):
                m = SURVEILLANCE_FLAG_RE.search(surv_blob)
                blocks.append(f"SURVEILLANCE ({m.group(1).upper()})")
            elif band is not None and band <= 5.0:
                blocks.append(f"TIGHT_CIRCUIT ({band:.0f}% band)")

        # 4. Overnight / Weekend Filings (deduplicated per symbol + normalized subject/category)
        dedup_filings = deduplicate_and_format_filings(ann_by_sym.get(sym, []), max_items=8)
        for entry in dedup_filings:
            if entry["severity"] == "NEGATIVE":
                blocks.append(_format_filing_plain(entry, prefix="NEGATIVE_FILING: "))
            elif entry["severity"] == "POSITIVE":
                notes.append(_format_filing_plain(entry, prefix="Catalyst: "))

        return blocks, notes

    blocked_alerts: list[tuple[str, str]] = []
    clear_alerts: list[tuple[str, list[str]]] = []

    for alert in alerts:
        sym = str(alert.get("symbol") or "").strip().upper()
        if not sym:
            continue
        blocks, notes = inspect_symbol(sym)
        alert["shield_checked_at"] = now_dt.strftime("%Y-%m-%d %H:%M IST")
        alert["shield_blocked"] = bool(blocks)
        alert["shield_reason"] = "; ".join(blocks) if blocks else ""
        alert["shield_notes"] = notes[:4]
        if blocks:
            blocked_alerts.append((sym, alert["shield_reason"]))
        else:
            clear_alerts.append((sym, notes[:2]))

    holding_warnings: list[tuple[str, str]] = []
    for pos in open_positions:
        sym = str(pos.get("symbol") or "").strip().upper()
        if not sym:
            continue
        blocks, notes = inspect_symbol(sym)
        # Exclude FIFO lock from open swing holdings warning (already held)
        urgent = [b for b in blocks if not b.startswith("FIFO_LOCK")]
        if urgent:
            holding_warnings.append((sym, "; ".join(urgent)))
        elif notes:
            holding_warnings.append((sym, " | ".join(notes[:2])))

    if alerts_path.exists() and not dry_run:
        alerts_payload["shield_checked_at"] = now_dt.strftime("%Y-%m-%d %H:%M IST")
        alerts_payload["alerts"] = alerts
        _atomic_write_json(alerts_path, alerts_payload)

    # Build Plain-English + Proof Telegram Brief
    obs_prefix = "[PRACTICE / OBSERVATION MODE]\n" if risk_cfg.get("observation_mode", True) else ""
    lines = [f"{obs_prefix}🛡️ <b>Pre-Market Shield ({now_dt:%H:%M} IST)</b>"]

    if pipeline_degraded:
        lines.append(
            "🚨 <b>PIPELINE DEGRADED:</b> NSE blocked or failed all pre-market checks. "
            "Verify watchlist news manually before taking any entry today."
        )
    elif not watched_syms:
        lines.append("No watchlist triggers or open trades scheduled for today.")
    else:
        lines.append(
            f"Checked <b>{len(alerts)}</b> watchlist trigger(s) &amp; <b>{len(open_positions)}</b> open trade(s). "
            f"<b>{len(clear_alerts)}</b> clear, <b>{len(blocked_alerts)}</b> blocked."
        )

    if blocked_alerts:
        lines.append("")
        lines.append("<b>⛔ Blocked Watchlist Triggers (Auto-Muted Today)</b>")
        for sym, reason in blocked_alerts:
            lines.append(f"• <b>{html.escape(sym)}</b>: {_format_filing_html(reason)}")

    if clear_alerts:
        lines.append("")
        lines.append("<b>✅ Clear Watchlist Triggers</b>")
        for sym, notes in clear_alerts:
            extra = f" — <i>{_format_filing_html(' | '.join(notes))}</i>" if notes else ""
            lines.append(f"• <b>{html.escape(sym)}</b>{extra}")

    if holding_warnings:
        lines.append("")
        lines.append("<b>⚠️ Open Holding Alerts</b>")
        for sym, note in holding_warnings:
            lines.append(f"• <b>{html.escape(sym)}</b>: {_format_filing_html(note)}")

    # POLISH_BSE_FILING_SCAN: Dedicated BSE corporate filing check for .BO holdings/watchlist
    bse_notes: list[tuple[str, str]] = []
    if not skip_nse and bse_desk_syms:
        try:
            from web_swing.bse_client import fetch_bse_announcements
            bse_anns_desk = fetch_bse_announcements(days=3 if today.weekday() == 0 else 1)
            for bsym in bse_desk_syms:
                bcore = bsym[:-3].upper()
                bname = str((desk_items.get(bsym) or {}).get("name") or bcore).upper()
                name_tok = next((t for t in re.findall(r"[A-Z]{4,}", bname) if t not in ("LIMITED", "INDIA", "INDUSTRIES")), "")
                matched_bse = []
                for ba in bse_anns_desk:
                    h_sym = str(ba.get("symbol") or "").upper()
                    h_code = str(ba.get("bse_code") or "").upper()
                    if (bcore and (bcore == h_code or bcore in h_sym)) or (name_tok and name_tok in h_sym):
                        matched_bse.append(
                            {
                                "symbol": bsym,
                                "desc": ba.get("category", "") or ba.get("headline", ""),
                                "attchmntText": ba.get("headline", ""),
                                "an_dt": ba.get("date", ""),
                                "attchmntFile": ba.get("pdf_url", ""),
                            }
                        )
                for entry in deduplicate_and_format_filings(matched_bse, max_items=6):
                    if entry["severity"] == "NEGATIVE":
                        bse_notes.append((bsym, _format_filing_plain(entry, prefix="RISK: ")))
                    elif entry["severity"] == "POSITIVE":
                        bse_notes.append((bsym, _format_filing_plain(entry, prefix="Catalyst: ")))
        except Exception:
            pass
    if bse_notes:
        lines.append("")
        lines.append("<b>🏛️ BSE (.BO) Personal Desk Filings</b>")
        for bsym, bnote in bse_notes[:6]:
            lines.append(f"• <b>{html.escape(bsym)}</b>: {_format_filing_html(bnote)}")

    if open_positions:
        lines.append("")
        lines.append(
            "🔐 <b>Pre-Open Broker Check:</b> Verify DDPI/CDSL TPIN &amp; active GTT Stop-Losses "
            f"for your <b>{len(open_positions)}</b> open position(s) before 9:15 AM."
        )

    # WAVE2_SHIELD_MACRO_LINE
    try:
        from web_swing.breadth_and_macro import compute_3tier_breadth, format_3tier_breadth_line, format_macro_warning_line, get_macro_events_for_date
        mac_l = format_macro_warning_line(get_macro_events_for_date(today))
        if mac_l:
            lines.append("")
            lines.append(mac_l)
        br_l = format_3tier_breadth_line(compute_3tier_breadth(include_remote_indices=True))
        if br_l:
            lines.append(f"🧭 {html.escape(br_l)}")
    except Exception:
        pass

    lines.extend(
        [
            "",
            (
                f"📋 <b>Proof:</b> {today_str} | NSE/BSE Ann: {len(announcements)} "
                f"| Shield API: {'OK' if shield_ok else 'OFF'} | Meta: {meta_ok_count}/{len(watched_syms)} "
                f"| FIFO Locks: {len(fifo_locked)}"
            ),
        ]
    )

    msg = "\n".join(lines)
    _send_tg_html(msg, secrets, dry_run=dry_run, no_telegram=no_telegram)

    return {
        "date": today_str,
        "watched": len(watched_syms),
        "blocked": len(blocked_alerts),
        "clear": len(clear_alerts),
        "pipeline_degraded": pipeline_degraded,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="WebSwinger 08:45 IST Pre-Market Shield")
    parser.add_argument("--dry-run", action="store_true", help="Do not write active_alerts.json or send Telegram")
    parser.add_argument("--no-telegram", action="store_true", help="Print output locally instead of sending Telegram")
    parser.add_argument("--ignore-holiday", action="store_true", help="Run even on NSE holidays / testing")
    parser.add_argument("--skip-nse", action="store_true", help="Offline mode: test FIFO locks & formatting only")
    args = parser.parse_args()

    res = run_premarket_shield(
        dry_run=args.dry_run,
        no_telegram=args.no_telegram,
        ignore_holiday=args.ignore_holiday,
        skip_nse=args.skip_nse,
    )
    print(f"[PRE-MARKET SHIELD] Done: {res}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
