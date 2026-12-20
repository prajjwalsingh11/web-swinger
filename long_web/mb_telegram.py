"""Standalone Sunday Weekly Telegram Dossier formatter & sender (reads secrets.json directly)."""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any

import requests


def _esc(val: Any) -> str:
    return html.escape(str(val if val is not None else "-"))


def _truncate_words(val: Any, limit: int = 220) -> str:
    """Truncate text cleanly at a word boundary and append '...' if shortened."""
    s = " ".join(str(val or "").split())
    if len(s) <= limit:
        return s
    cut = s[:limit].rsplit(" ", 1)[0].rstrip(" ,;:-")
    return (cut if cut else s[:limit]) + "..."


def _horizon_label(bucket: str) -> str:
    b = (bucket or "").upper()
    if "DUAL" in b:
        return "Big Mover + Long-Term Compounder"
    if "3-5Y" in b:
        return "3–5 Year Compounder"
    if "6-18M" in b:
        return "6–18 Month Big Mover"
    return bucket or "Watchlist"


def _plain_tier_label(tier: str, weekly_pass: bool) -> str:
    if tier == "TIER 1" and weekly_pass:
        return "Strong Buy-Ready"
    if tier == "TIER 1":
        return "Strong Setup — Watchlist"
    return "Top Watchlist"


def build_weekly_digest_html(
    run_date: str,
    results: list[dict[str, Any]],
    macro_ctx: dict[str, Any],
    refreshed_count: int,
    liquid_total: int,
) -> str:
    """Build ONE clean plain-English-first Telegram HTML message for the Sunday Multibagger Radar."""
    lines: list[str] = []
    regime = "Healthy / Bullish" if macro_ctx.get("regime_bullish") else "Defensive / Cautious"
    lines.append(f"<b>🕸️ Long-Web Multibagger Radar — {_esc(run_date)}</b>")
    lines.append(
        f"Overall market looks <b>{regime}</b>. Scanned <b>{refreshed_count} / {liquid_total}</b> liquid NSE stocks so far."
    )

    # Top 3 Leading Sectors in plain terms with MRS as proof
    sec_mrs = macro_ctx.get("sector_mrs") or {}
    cb = macro_ctx.get("cluster_breadth") or {}
    sec_ranked: list[tuple[float, str, str, str]] = []
    for idx_name, info in sec_mrs.items():
        mrs = info.get("mrs")
        if mrs is None:
            continue
        rising = bool(info.get("rising"))
        if float(mrs) > 0 and rising:
            plain_state = "Strong & rising"
        elif float(mrs) > 0:
            plain_state = "Leading, cooling"
        else:
            plain_state = "Recovering" if rising else "Lagging"
        b_txt = ""
        for gkey, gval in cb.items():
            if gkey.startswith("SEC::") and idx_name.split()[-1].lower() in gkey.lower():
                b_txt = f", 30W {gval['breadth_30w']:.0f}%"
                break
        sec_ranked.append((float(mrs), idx_name, plain_state, f"MRS {mrs:+.1f}{b_txt}"))
    sec_ranked.sort(key=lambda x: x[0], reverse=True)
    if sec_ranked:
        lines.append("")
        lines.append("<b>🧭 Strongest Sectors Right Now</b>")
        for _, name, plain_state, proof in sec_ranked[:3]:
            lines.append(f"• <b>{_esc(name)}</b> ({_esc(plain_state)}) — <code>{_esc(proof)}</code>")

    # Top 2 Highest-Conviction Dossiers (Tier 1 / top Tier 2, clean forensics & no bubble block)
    clean_picks = [
        r
        for r in results
        if not r.get("kill_reasons")
        and not r.get("bubble_block")
        and r.get("tier") in ("TIER 1", "TIER 2")
    ]
    clean_picks.sort(key=lambda r: (-float(r.get("total_score") or 0.0), -float(r.get("p6_dossier") or 0.0)))
    top2 = clean_picks[:2]

    lines.append("")
    lines.append("<b>🏆 Top Conviction Picks</b>")
    if not top2:
        lines.append("• <i>No picks cleared every safety, valuation, and quality check this week.</i>")
    else:
        for i, r in enumerate(top2, 1):
            val = r.get("valuation") or {}
            inst = r.get("inst") or {}
            wt = r.get("weekly_tech") or {}
            doss = r.get("dossier") or {}
            rr_pe = f"{val['rr_pe']:.1f}x" if val.get("rr_pe") is not None else "-"
            ev_eb = f"{val['rr_ev_ebitda']:.1f}x" if val.get("rr_ev_ebitda") is not None else "-"
            inst_d = inst.get("inst_1q_delta")
            inst_d_str = f"{inst_d:+.2f}%" if inst_d is not None else "-"
            gates_n = wt.get("gates_passed", 0)
            wk_pass = bool(wt.get("weekly_stage2_pass"))
            plain_lbl = _plain_tier_label(str(r.get("tier") or ""), wk_pass)
            status_txt = (
                f"Breakout ready ({gates_n}/7 checks passed)"
                if wk_pass
                else f"Waiting for weekly breakout ({gates_n}/7 checks passed)"
            )
            lines.append(
                f"\n<b>{i}. {_esc(r['symbol'])}</b> — <b>{r['total_score']:.1f}/100</b> ({_esc(plain_lbl)})"
            )
            lines.append(
                f"{_esc(_horizon_label(r.get('horizon_bucket', '')))} | Status: {_esc(status_txt)}"
            )
            bullets = doss.get("thesis_bullets") or []
            if bullets:
                lines.append("<b>Why it looks strong:</b>")
                for b in bullets[:2]:
                    lines.append(f"  ✓ {_esc(_truncate_words(b, 220))}")
            risk = doss.get("key_risk")
            if risk:
                lines.append(f"<b>Main risk to watch:</b>")
                lines.append(f"  ⚠ {_esc(_truncate_words(risk, 220))}")
            lines.append(
                f"📋 <b>Proof:</b> Track {_esc(','.join(r.get('tracks_matched') or ['-']))} | "
                f"P1:{r['p1_quant']:.0f} P2:{r['p2_inst']:.0f} P3:{r['p3_forensic']:.0f} "
                f"P4:{r['p4_val']:.0f} P5:{r['p5_macro']:.0f} P6:{r['p6_dossier']:.0f} | "
                f"RR_PE {rr_pe} | EV/EB {ev_eb} | Inst Δ1Q {inst_d_str}"
            )

    # Exit / Climax Alerts across evaluated results
    alerts: list[str] = []
    for r in results:
        wt = r.get("weekly_tech") or {}
        if (wt.get("climax") or {}).get("climax_flag"):
            alerts.append(f"🔥 <b>{_esc(r['symbol'])}</b>: Stretched climax top warning — avoid chasing (ext40W={wt['climax'].get('ext_40w')}x)")
        ex = wt.get("exit_signal")
        if ex and ex not in ("HOLD", "INSUFFICIENT_DATA"):
            alerts.append(f"🚪 <b>{_esc(r['symbol'])}</b>: Weekly exit signal triggered — {_esc(ex)} (Close ₹{_esc(wt.get('last_close'))})")
    if alerts:
        lines.append("")
        lines.append("<b>🚨 Exit / Risk Warnings</b>")
        for a in alerts[:6]:
            lines.append(f"• {a}")

    lines.append("")
    lines.append("<i>WebSwinger Long-Web Engine • Strictly NSE Cash Positional Research</i>")
    msg = "\n".join(lines)
    # Telegram hard limit is 4096 chars
    return msg[:4050] + ("…" if len(msg) > 4050 else "")


def send_telegram_html(html_text: str, secrets_path: Path | str = "config/secrets.json") -> bool:
    """Send HTML message via Bot API reading credentials directly from config/secrets.json."""
    p = Path(secrets_path)
    if not p.exists():
        print("[MB-TG] config/secrets.json not found; skipping send.")
        return False
    try:
        secrets = json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"[MB-TG] Failed to read secrets.json: {exc}")
        return False

    token = str(secrets.get("telegram_bot_token") or "").strip()
    chat_id = str(secrets.get("telegram_chat_id") or "").strip()
    if not token or not chat_id:
        print("[MB-TG] Missing telegram_bot_token or telegram_chat_id; skipping send.")
        return False

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": html_text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    try:
        r = requests.post(url, json=payload, timeout=20)
        if r.status_code == 200 and r.json().get("ok"):
            print("[MB-TG] Weekly Multibagger Digest delivered successfully.")
            return True
        print(f"[MB-TG] Telegram API returned {r.status_code}: {r.text[:200]}")
        return False
    except Exception as exc:
        print(f"[MB-TG] Telegram delivery error: {exc}")
        return False
