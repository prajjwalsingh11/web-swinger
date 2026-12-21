"""Main CLI entry point for Module 3A/3B/3C Indian equity swing-trading digest."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any, Optional

from web_swing.ai_grader import (
    grade_sniper_candidates,
    load_ai_config,
    load_cached_ai_audit,
    render_ai_audit_markdown,
    select_ranked_prompts,
    write_active_alerts,
)
from web_swing.catalyst_enricher import (
    enrich_order_pdfs,
    enrich_sniper_result_pdfs,
    fetch_event_risk_shield,
)
from web_swing.catalyst_filter import filter_catalysts
from web_swing.chart_generator import generate_sniper_charts
from web_swing.chartink_client import fetch_chartink_scans
from web_swing.gate1_filter import (
    audit_chartink_scans,
    build_bhavcopy_lookup,
    build_confluence_shortlist,
    build_priceband_lookup,
    summarize_radar_sectors,
)
from web_swing.market_regime import compute_market_regime
from web_swing.native_scanner import run_native_scan
from web_swing.news_fetcher import fetch_macro_news
from web_swing.notifier import load_secrets, send_evening_heartbeat
from web_swing.nse_client import NSEClient
from web_swing.position_manager import (
    calculate_position_size,
    load_risk_config,
    monitor_open_positions,
)
from web_swing.screener_client import fetch_screener_screens
from web_swing.signal_ledger import (
    evaluate_ledger_performance,
    format_ledger_audit_text,
    get_ledger_summary,
    record_sniper_signals,
    seed_existing_sniper_reports,
)
from web_swing.stock_simulator import simulate_stocks
from web_swing.technical_filter import evaluate_technical_extensions


def _fmt_num(val: Optional[float], decimals: int = 2) -> str:
    if val is None:
        return "N/A"
    return f"{val:.{decimals}f}"


def _fmt_pct(val: Optional[float]) -> str:
    if val is None:
        return "N/A"
    return f"{val:.1f}%"


def _safe_cell(text: str, max_len: int = 160) -> str:
    cleaned = " ".join(str(text or "").split()).replace("|", "\\|")
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 3].rstrip() + "..."
    return cleaned


def _format_pdf_links(item: dict[str, Any]) -> str:
    urls = item.get("pdf_urls") or ([item["pdf_url"]] if item.get("pdf_url") else [])
    if not urls:
        return "-"
    if len(urls) == 1:
        return f"[PDF]({urls[0]})"
    return ", ".join(f"[PDF {idx}]({url})" for idx, url in enumerate(urls, start=1))


def _format_signed_pct(val: Optional[float]) -> str:
    if val is None:
        return "N/A"
    return f"{val:+.1f}%"


def _format_dist_pair(tech: Optional[dict[str, Any]]) -> str:
    if not tech or tech.get("tech_status") == "DATA_NA":
        return "N/A"
    return f"{_format_signed_pct(tech.get('dist_20ema_pct'))} / {_format_signed_pct(tech.get('dist_50sma_pct'))}"


def _format_pivot(tech: Optional[dict[str, Any]]) -> str:
    if not tech or tech.get("pivot_high_60d") is None:
        return "N/A"
    return f"₹{tech['pivot_high_60d']:.2f} ({_format_signed_pct(tech.get('dist_pivot_pct'))})"


def _format_sl(val: Optional[float]) -> str:
    if val is None:
        return "N/A"
    return f"₹{val:.2f}"


def _format_tech_label(tech: Optional[dict[str, Any]]) -> str:
    if not tech:
        return "-"
    status = tech.get("tech_status", "DATA_NA")
    if status == "EXTENDED":
        return f"EXTENDED (PB: {tech.get('pullback_zone', 'N/A')})"
    return status


def _render_regime_section(regime_data: dict[str, Any], compact: bool = False) -> list[str]:
    status_label = regime_data.get("status_label", "UNKNOWN")
    guidance = regime_data.get("sizing_guidance", "")
    reasons = "; ".join(regime_data.get("reasons") or [])

    nifty = regime_data.get("nifty") or {}
    midcap = regime_data.get("midcap") or {}
    smallcap = regime_data.get("smallcap") or {}
    vix = regime_data.get("vix") or {}
    breadth = regime_data.get("breadth") or {}

    def _idx_vs(idx: dict[str, Any]) -> str:
        if not idx.get("ok"):
            return "N/A"
        e20 = "Above 20E" if idx.get("above_20ema") else ("Below 20E" if idx.get("above_20ema") is False else "N/A")
        s50 = "Above 50S" if idx.get("above_50sma") else ("Below 50S" if idx.get("above_50sma") is False else "N/A")
        return f"{e20} / {s50}"

    ratio = breadth.get("ratio")
    ratio_str = f"{ratio:.2f}" if ratio is not None else "N/A"
    eq_ratio = breadth.get("eq_ratio")
    eq_ratio_str = f"{eq_ratio:.2f}" if eq_ratio is not None else "N/A"

    lines = [
        f"**Regime:** **{status_label}** — {guidance}",
    ]
    if reasons:
        lines.append(f"*Drivers:* {reasons}")
    lines.append("")

    if compact:
        lines.extend(
            [
                f"- **Nifty 50:** {_fmt_num(nifty.get('close'))} ({_format_signed_pct(nifty.get('chg_pct'))}) | {_idx_vs(nifty)}",
                f"- **Midcap 150 / Smallcap 250:** {_fmt_num(midcap.get('close'))} ({_format_signed_pct(midcap.get('chg_pct'))}, {_idx_vs(midcap)}) | {_fmt_num(smallcap.get('close'))} ({_format_signed_pct(smallcap.get('chg_pct'))}, {_idx_vs(smallcap)})",
                f"- **India VIX:** {_fmt_num(vix.get('close'))} ({_format_signed_pct(vix.get('chg_pct'))}) | **Breadth ({breadth.get('source', 'N/A')}):** {breadth.get('advances', 0)}A / {breadth.get('declines', 0)}D (Ratio {ratio_str}) | Cash EQ: {breadth.get('eq_advances', 0)}A / {breadth.get('eq_declines', 0)}D ({eq_ratio_str})",
                "",
            ]
        )
        return lines

    lines.extend(
        [
            "| Indicator | Close | % Chg | Trend / Signal |",
            "| :--- | ---: | ---: | :--- |",
            f"| **Nifty 50** | {_fmt_num(nifty.get('close'))} | {_format_signed_pct(nifty.get('chg_pct'))} | {_idx_vs(nifty)} |",
            f"| **{midcap.get('label', 'Nifty Midcap 150')}** | {_fmt_num(midcap.get('close'))} | {_format_signed_pct(midcap.get('chg_pct'))} | {_idx_vs(midcap)} |",
            f"| **{smallcap.get('label', 'Nifty Smallcap 250')}** | {_fmt_num(smallcap.get('close'))} | {_format_signed_pct(smallcap.get('chg_pct'))} | {_idx_vs(smallcap)} |",
            f"| **India VIX** | {_fmt_num(vix.get('close'))} | {_format_signed_pct(vix.get('chg_pct'))} | {'Low (<18)' if (vix.get('close') or 0) < 18 else ('Elevated (>22)' if (vix.get('close') or 0) > 22 else 'Caution (18-22)')} |",
            f"| **Market Breadth ({breadth.get('source', 'N/A')})** | {breadth.get('advances', 0)}A / {breadth.get('declines', 0)}D | Ratio {ratio_str} | Cash EQ: {breadth.get('eq_advances', 0)}A / {breadth.get('eq_declines', 0)}D ({eq_ratio_str}) |",
            "",
        ]
    )
    return lines


def _select_sniper_candidates(
    shortlist: list[dict[str, Any]],
    tech_map: dict[str, dict[str, Any]],
    shield_map: dict[str, dict[str, Any]],
    limit: int = 8,
) -> list[dict[str, Any]]:
    """Filter strictly ACTIONABLE stocks with no imminent earnings risk."""
    selected: list[dict[str, Any]] = []
    for cand in shortlist:
        sym = cand["symbol"]
        tech = tech_map.get(sym) or {}
        ev = shield_map.get(sym) or {}
        if tech.get("tech_status") != "ACTIONABLE":
            continue
        if ev.get("has_earnings_risk"):
            continue
        selected.append(cand)
        if len(selected) >= limit:
            break
    return selected


def _render_positions_section(open_positions: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = ["## 1.2 Active Open Positions & Trail Alerts", ""]
    if not open_positions:
        lines.extend(
            [
                "No `OPEN` trades logged in `data/positions.csv`. Add active positions there to monitor trailing stops and Target 1 alerts.",
                "",
            ]
        )
        return lines

    lines.extend(
        [
            "| Symbol | Qty | Entry (₹) | Close (₹) | Hard SL | Trail MA | P&L (₹ / %) | R-Mult | Action Flag |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
        ]
    )
    for pos in open_positions:
        pnl_rs = pos.get("pnl_rs")
        pnl_pct = pos.get("pnl_pct")
        pnl_str = (
            f"₹{pnl_rs:+,.0f} ({pnl_pct:+.1f}%)"
            if pnl_rs is not None and pnl_pct is not None
            else (_format_signed_pct(pnl_pct) if pnl_pct is not None else "N/A")
        )
        r_mult = pos.get("r_multiple")
        r_str = f"{r_mult:+.2f}R" if r_mult is not None else "N/A"
        trail_str = (
            f"{pos['trail_ma']} (₹{pos['trail_ma_price']:.2f})"
            if pos.get("trail_ma_price") is not None
            else pos.get("trail_ma", "-")
        )
        lines.append(
            "| "
            + " | ".join(
                [
                    pos["symbol"],
                    str(pos["qty"]) if pos.get("qty") is not None else "N/A",
                    _fmt_num(pos.get("entry_price")),
                    _fmt_num(pos.get("close")),
                    _fmt_num(pos.get("hard_sl")),
                    trail_str,
                    pnl_str,
                    r_str,
                    _safe_cell(pos.get("action", "HOLD"), 60),
                ]
            )
            + " |"
        )
    lines.append("")
    return lines


def _render_ledger_section(ledger_summary: Optional[dict[str, Any]]) -> list[str]:
    if not ledger_summary:
        return []
    raw = ledger_summary.get("raw") or {}
    uniq = ledger_summary.get("unique") or {}
    cost = ledger_summary.get("statutory_cost_pct", 0.30)
    stress = cost + ledger_summary.get("slippage_stress_pct", 0.40)

    def _f(v: Optional[float], signed: bool = False) -> str:
        if v is None:
            return "N/A"
        return f"{v:+.2f}%" if signed else f"{v:.1f}%"

    return [
        f"## 6. Forward Ledger Health (Last {ledger_summary.get('window_days', 30)}D)",
        "",
        f"*Strict forward-only (`trading_date > signal_date`). Net = after {cost:.2f}% statutory cost; Stress = after {stress:.2f}% cost + slippage.*",
        "",
        "| Cohort | Signals (Eval) | Pivot Trig | SL Hit (1.5x / 1.75x / 2.0x) | Avg MFE / MAE | Net Open (Stress) | Net Pivot (Stress) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
        (
            f"| **All Raw Signals** | {raw.get('total', 0)} ({raw.get('evaluated', 0)}) | "
            f"{_f(raw.get('pivot_trigger_rate_pct'))} | "
            f"{_f(raw.get('sl_15x_rate_pct'))} / {_f(raw.get('sl_175x_rate_pct'))} / {_f(raw.get('sl_20x_rate_pct'))} | "
            f"{_f(raw.get('avg_mfe_pct'), True)} / {_f(raw.get('avg_mae_pct'), True)} | "
            f"{_f(raw.get('avg_net_open_pct'), True)} ({_f(raw.get('avg_net_open_slip_pct'), True)}) | "
            f"{_f(raw.get('avg_net_pivot_pct'), True)} ({_f(raw.get('avg_net_pivot_slip_pct'), True)}) |"
        ),
        (
            f"| **Unique Symbols** | {uniq.get('total', 0)} ({uniq.get('evaluated', 0)}) | "
            f"{_f(uniq.get('pivot_trigger_rate_pct'))} | "
            f"{_f(uniq.get('sl_15x_rate_pct'))} / {_f(uniq.get('sl_175x_rate_pct'))} / {_f(uniq.get('sl_20x_rate_pct'))} | "
            f"{_f(uniq.get('avg_mfe_pct'), True)} / {_f(uniq.get('avg_mae_pct'), True)} | "
            f"{_f(uniq.get('avg_net_open_pct'), True)} ({_f(uniq.get('avg_net_open_slip_pct'), True)}) | "
            f"{_f(uniq.get('avg_net_pivot_pct'), True)} ({_f(uniq.get('avg_net_pivot_slip_pct'), True)}) |"
        ),
        "",
    ]


def render_markdown_report(
    run_date: date,
    trading_date: date,
    pb_date: Optional[date],
    ann_from: date,
    ann_to: date,
    days: int,
    regime_data: dict[str, Any],
    open_positions: list[dict[str, Any]],
    scan_summaries: list[dict[str, Any]],
    scan_rows: list[dict[str, Any]],
    radar_clusters: list[dict[str, Any]],
    shortlist: list[dict[str, Any]],
    catalyst_data: dict[str, Any],
    macro_news: dict[str, list[dict[str, Any]]],
    tech_map: dict[str, dict[str, Any]],
    shield_map: dict[str, dict[str, Any]],
    ledger_summary: Optional[dict[str, Any]] = None,
) -> str:
    """Render the structured Markdown swing digest report."""
    orders = catalyst_data["orders"]
    results = catalyst_data["results"]
    stats = catalyst_data["stats"]

    total_scans_loaded = len(scan_summaries)
    total_scan_tickers = len(scan_rows)
    scan_pass = sum(1 for r in scan_rows if r["passed"])
    scan_reject = total_scan_tickers - scan_pass
    merged_count = stats.get("duplicates_merged", 0)
    etfs_excluded = sum(s.get("etfs_excluded", 0) for s in scan_summaries)

    lines: list[str] = [
        f"# WebSwinger Daily Digest — {run_date:%Y-%m-%d}",
        "",
        f"*Generated at {datetime.now():%Y-%m-%d %H:%M:%S IST} | See `reports/{run_date:%Y-%m-%d}_sniper.md` for ready-to-paste `/swing-trading-engine` prompt.*",
        "",
        "## 0. Market Regime Traffic Light",
        "",
    ]
    lines.extend(_render_regime_section(regime_data, compact=False))

    lines.extend(
        [
            "## 1. Run Metadata",
            "",
            "| Metric | Value |",
            "| :--- | :--- |",
            f"| **Actual Trading Date (`DATE1`)** | `{trading_date:%Y-%m-%d}` ({trading_date:%d-%b-%Y}) |",
            f"| **Priceband / Surveillance Report Date** | `{pb_date:%Y-%m-%d}` |" if pb_date else "| **Priceband / Surveillance Report Date** | Unavailable |",
            f"| **Announcement Window (`--days {days}`)** | `{ann_from:%Y-%m-%d}` to `{ann_to:%Y-%m-%d}` |",
            f"| **Chartink / Screener Scans Loaded** | {total_scans_loaded} file(s), {total_scan_tickers} ticker(s) ({scan_pass} PASS / {scan_reject} REJECT; {etfs_excluded} ETFs excluded) |",
            f"| **Total Corporate Filings Scanned** | {stats['total_scanned']} |",
            f"| **Catalysts Retained (Liquid)** | {stats['orders_kept']} Order Wins, {stats['results_kept']} Results & Updates (dropped {stats['dropped_illiquid']} illiquid, {stats['noise_or_other']} noise, merged {merged_count} duplicate) |",
            "",
        ]
    )
    lines.extend(_render_positions_section(open_positions))

    if radar_clusters:
        lines.extend(
            [
                "### Top Leading Sectors (`RADAR-RS` Cluster)",
                "",
                "| Industry / Sector | Leaders | Cluster Signal | Symbols |",
                "| :--- | :---: | :---: | :--- |",
            ]
        )
        for cluster in radar_clusters:
            signal = "**3+ LEADERS**" if cluster["is_hot_cluster"] else "-"
            lines.append(
                f"| {_safe_cell(cluster['industry'], 60)} | {cluster['count']} | {signal} | {', '.join(cluster['symbols'])} |"
            )
        lines.append("")

    lines.extend(
        [
            "## 1.5 A+ Confluence Shortlist (Paste Directly Into `/swing-trading-engine`)",
            "",
        ]
    )

    if not shortlist:
        lines.extend(
            [
                "No multi-factor PASS candidates met A+ confluence criteria (active technical setup or catalyst required).",
                "",
            ]
        )
    else:
        lines.extend(
            [
                "| Symbol | Score | Matching Tags, Catalysts & Event Flags | Sector | Close (₹) | Turnover Cr | Deliv % | Tech Status | Dist 20E / 50S | 1.5x ATR SL |",
                "| :--- | :---: | :--- | :--- | ---: | ---: | ---: | :--- | :---: | ---: |",
            ]
        )
        for cand in shortlist:
            sym = cand["symbol"]
            tech = tech_map.get(sym)
            ev_flags = (shield_map.get(sym) or {}).get("flags") or []
            tags_full = cand["tags_and_catalysts"] + (f" {' '.join(ev_flags)}" if ev_flags else "")
            lines.append(
                "| "
                + " | ".join(
                    [
                        sym,
                        str(cand["score"]),
                        _safe_cell(tags_full, 120),
                        _safe_cell(cand["sector"], 36),
                        _fmt_num(cand["close"]),
                        _fmt_num(cand["turnover_cr"]),
                        _fmt_pct(cand["deliv_pct"]),
                        _safe_cell(_format_tech_label(tech), 45),
                        _format_dist_pair(tech),
                        _format_sl(tech.get("sl_1_5x_atr") if tech else None),
                    ]
                )
                + " |"
            )
        lines.append("")

    lines.extend(
        [
            "## 2. Chartink Scan Audit Table",
            "",
        ]
    )

    if not scan_summaries:
        lines.extend(
            [
                "No Chartink CSV files found in `data/scans/`. Drop exports (`RADAR-RS.csv`, `SW-VCP.csv`, `SW-BREAKOUT.csv`, `SW-POCKET.csv`, `SW-NOSUPPLY.csv`, `SW-MAUR.csv`) and re-run.",
                "",
            ]
        )
    else:
        summary_bits = [
            f"`{s['scan_tag']}` ({s['count']} rows" + (f", err: {s['error']}" if s["error"] else "") + ")"
            for s in scan_summaries
        ]
        lines.append("Loaded scans: " + ", ".join(summary_bits))
        lines.append("")
        if not scan_rows:
            lines.append("All scan CSVs were empty.")
            lines.append("")
        else:
            lines.extend(
                [
                    "| Scan Tag | Symbol | Close (₹) | Turnover Cr | Deliv % | Series | Band | Gate-1 Status |",
                    "| :--- | :--- | ---: | ---: | ---: | :---: | :---: | :--- |",
                ]
            )
            for row in scan_rows:
                lines.append(
                    "| "
                    + " | ".join(
                        [
                            _safe_cell(row["scan_tag"], 30),
                            row["symbol"],
                            _fmt_num(row["close"]),
                            _fmt_num(row["turnover_cr"]),
                            _fmt_pct(row["deliv_pct"]),
                            row["series"],
                            _safe_cell(row["band"], 15),
                            _safe_cell(row["gate1_status"], 300),
                        ]
                    )
                    + " |"
                )
            lines.append("")

    lines.extend(
        [
            "## 3. High-Signal Order Wins (Liquid Stocks Only)",
            "",
            "*Liquidity filter: Close >= ₹100, Turnover >= ₹5 Cr (`Tier-1 Liquid` = >= ₹10 Cr). `[MoU WARNING]` flags non-binding MoUs per AGENTS.md.*",
            "",
        ]
    )

    if not orders:
        lines.append("No liquid order-win filings found in the selected window.")
        lines.append("")
    else:
        lines.extend(
            [
                "| Symbol | Tier | Close (₹) | Turnover Cr | Deliv % | Tech Status | Flags | Extracted Summary | Headline | Attachment |",
                "| :--- | :--- | ---: | ---: | ---: | :--- | :--- | :--- | :--- | :---: |",
            ]
        )
        for item in orders:
            flag_str = item["flags"] if item["flags"] != "-" else f"{item['series']} / {item['band']}%"
            if item["band"] == "No Band" and item["flags"] == "-":
                flag_str = f"{item['series']} / No Band"
            tech_lbl = _format_tech_label(tech_map.get(item["symbol"]))
            lines.append(
                "| "
                + " | ".join(
                    [
                        item["symbol"],
                        item["tier"],
                        _fmt_num(item["close"]),
                        _fmt_num(item["turnover_cr"]),
                        _fmt_pct(item["deliv_pct"]),
                        _safe_cell(tech_lbl, 40),
                        _safe_cell(flag_str, 40),
                        _safe_cell(item.get("extracted_summary", "-"), 90),
                        _safe_cell(item["headline"], 120),
                        _format_pdf_links(item),
                    ]
                )
                + " |"
            )
        lines.append("")

    lines.extend(
        [
            "## 4. Results & Business Updates (Liquid Stocks Only)",
            "",
            "*Covers financial results, board meeting outcomes, monthly sales, production/commissioning, capex, and credit rating upgrades.*",
            "",
        ]
    )

    if not results:
        lines.append("No liquid results or business-update filings found in the selected window.")
        lines.append("")
    else:
        lines.extend(
            [
                "| Symbol | Tier | Close (₹) | Turnover Cr | Deliv % | Flags | Extracted Summary | Headline | Attachment |",
                "| :--- | :--- | ---: | ---: | ---: | :--- | :--- | :--- | :---: |",
            ]
        )
        for item in results:
            flag_str = item["flags"] if item["flags"] != "-" else f"{item['series']} / {item['band']}%"
            if item["band"] == "No Band" and item["flags"] == "-":
                flag_str = f"{item['series']} / No Band"
            lines.append(
                "| "
                + " | ".join(
                    [
                        item["symbol"],
                        item["tier"],
                        _fmt_num(item["close"]),
                        _fmt_num(item["turnover_cr"]),
                        _fmt_pct(item["deliv_pct"]),
                        _safe_cell(flag_str, 40),
                        _safe_cell(item.get("extracted_summary", "-"), 80),
                        _safe_cell(item["headline"], 140),
                        _format_pdf_links(item),
                    ]
                )
                + " |"
            )
        lines.append("")

    india_news = macro_news.get("india") or []
    global_news = macro_news.get("global") or []

    lines.extend(
        [
            "## 5. National & International Macro / Sector Pulse (Last 48h)",
            "",
            "### India Markets, Economy & Policy",
            "",
        ]
    )
    if not india_news:
        lines.append("No recent India macro headlines retrieved.")
    else:
        for item in india_news:
            title = _safe_cell(item["title"], 200)
            link = item.get("link") or ""
            headline_md = f"[{title}]({link})" if link else title
            lines.append(f"- **{item['source']}** ({item['pub_str']}): {headline_md}")
    lines.extend(["", "### Global Macro, Geopolitics & Commodities", ""])
    if not global_news:
        lines.append("No recent global macro headlines retrieved.")
    else:
        for item in global_news:
            title = _safe_cell(item["title"], 200)
            link = item.get("link") or ""
            headline_md = f"[{title}]({link})" if link else title
            lines.append(f"- **{item['source']}** ({item['pub_str']}): {headline_md}")
    lines.append("")
    lines.extend(_render_ledger_section(ledger_summary))

    return "\n".join(lines)


def render_sniper_report(
    run_date: date,
    trading_date: date,
    regime_data: dict[str, Any],
    open_positions: list[dict[str, Any]],
    radar_clusters: list[dict[str, Any]],
    sniper_candidates: list[dict[str, Any]],
    catalyst_data: dict[str, Any],
    macro_news: dict[str, list[dict[str, Any]]],
    tech_map: dict[str, dict[str, Any]],
    shield_map: dict[str, dict[str, Any]],
    risk_cfg: dict[str, float],
    ledger_summary: Optional[dict[str, Any]] = None,
) -> str:
    """Render ultra-clean ready-to-paste sniper report for /swing-trading-engine."""
    lines: list[str] = [
        f"# WebSwinger Sniper Brief — {run_date:%Y-%m-%d} (Trading Date: {trading_date:%Y-%m-%d})",
        "",
        "## 1. Market Regime Traffic Light",
        "",
    ]
    lines.extend(_render_regime_section(regime_data, compact=True))
    lines.extend(_render_positions_section(open_positions))

    hot_clusters = [c for c in radar_clusters if c.get("is_hot_cluster")]
    lines.extend(["## 2. Top Leading Sectors (`3+ LEADERS`)", ""])
    if not hot_clusters:
        lines.append("No `RADAR-RS` industry reached 3+ leaders.")
    else:
        for c in hot_clusters:
            lines.append(f"- **{c['industry']} ({c['count']}):** {', '.join(c['symbols'])}")
    lines.append("")

    sniper_syms = {c["symbol"] for c in sniper_candidates}
    regime_code = str(regime_data.get("regime") or "YELLOW").upper()

    lines.extend(["## 3. Final Sniper Candidates (Actionable & Event-Safe, Top 8)", ""])
    if not sniper_candidates:
        lines.append("No `ACTIONABLE` candidates cleared extension & earnings-risk filters.")
    else:
        lines.extend(
            [
                "| Symbol | Score | Tags & Event Flags | Sector | Close (₹) | Dist 20E / 50S | 60D Pivot | 1.5x ATR SL | Qty (Risk ₹) | Deliv % |",
                "| :--- | :---: | :--- | :--- | ---: | :---: | ---: | ---: | :---: | ---: |",
            ]
        )
        for cand in sniper_candidates:
            sym = cand["symbol"]
            tech = tech_map.get(sym) or {}
            ev_flags = (shield_map.get(sym) or {}).get("flags") or []
            tags_full = cand["tags_and_catalysts"] + (f" {' '.join(ev_flags)}" if ev_flags else "")
            sl_val = tech.get("sl_1_5x_atr")
            qty, risk_rs = calculate_position_size(cand["close"], sl_val, regime_code, risk_cfg)
            qty_str = f"{qty} (₹{risk_rs:,.0f})" if qty > 0 else "0 (₹0)"
            lines.append(
                "| "
                + " | ".join(
                    [
                        sym,
                        str(cand["score"]),
                        _safe_cell(tags_full, 110),
                        _safe_cell(cand["sector"], 32),
                        _fmt_num(cand["close"]),
                        _format_dist_pair(tech),
                        _format_pivot(tech),
                        _format_sl(sl_val),
                        qty_str,
                        _fmt_pct(cand["deliv_pct"]),
                    ]
                )
                + " |"
            )
    lines.append("")

    orders = catalyst_data.get("orders") or []
    results = catalyst_data.get("results") or []
    sniper_orders = [o for o in orders if o["symbol"] in sniper_syms or o.get("is_tier1")]
    sniper_results = [r for r in results if r["symbol"] in sniper_syms and r.get("extracted_summary")]

    lines.extend(["## 4. Extracted Catalyst PDF Summaries (Sniper & Tier-1 Liquid)", ""])
    if not sniper_orders and not sniper_results:
        lines.append("No Tier-1 Liquid order-win or Sniper catalyst filings.")
    else:
        lines.extend(
            [
                "| Type | Symbol | Close (₹) | Turnover Cr | Deliv % | Tech Status | Extracted PDF Summary | Attachment |",
                "| :--- | :--- | ---: | ---: | ---: | :--- | :--- | :---: |",
            ]
        )
        for item in sniper_orders:
            tech_lbl = _format_tech_label(tech_map.get(item["symbol"]))
            lines.append(
                "| "
                + " | ".join(
                    [
                        "ORDER",
                        item["symbol"],
                        _fmt_num(item["close"]),
                        _fmt_num(item["turnover_cr"]),
                        _fmt_pct(item["deliv_pct"]),
                        _safe_cell(tech_lbl, 40),
                        _safe_cell(item.get("extracted_summary", "-"), 90),
                        _format_pdf_links(item),
                    ]
                )
                + " |"
            )
        for item in sniper_results:
            tech_lbl = _format_tech_label(tech_map.get(item["symbol"]))
            lines.append(
                "| "
                + " | ".join(
                    [
                        "UPDATE",
                        item["symbol"],
                        _fmt_num(item["close"]),
                        _fmt_num(item["turnover_cr"]),
                        _fmt_pct(item["deliv_pct"]),
                        _safe_cell(tech_lbl, 40),
                        _safe_cell(item.get("extracted_summary", "-"), 90),
                        _format_pdf_links(item),
                    ]
                )
                + " |"
            )
    lines.append("")

    india_top = (macro_news.get("india") or [])[:5]
    global_top = (macro_news.get("global") or [])[:3]
    lines.extend(["## 5. Macro Pulse (Top 5 India / Top 3 Global)", ""])
    for item in india_top:
        lines.append(f"- **[IN | {item['source']}]** {_safe_cell(item['title'], 160)}")
    for item in global_top:
        lines.append(f"- **[GLOBAL | {item['source']}]** {_safe_cell(item['title'], 160)}")
    lines.append("")
    lines.extend(_render_ledger_section(ledger_summary))
    lines.append("---")
    lines.append("Paste this Sniper Brief into `/swing-trading-engine` for TradingView chart audit, catalyst fuel grading, and exact GTT execution levels.")
    lines.append("")

    return "\n".join(lines)


def _format_idx_summary(idx: dict[str, Any]) -> str:
    if not idx or not idx.get("ok"):
        return "N/A"
    e20 = "Above 20E" if idx.get("above_20ema") else ("Below 20E" if idx.get("above_20ema") is False else "N/A")
    s50 = "Above 50S" if idx.get("above_50sma") else ("Below 50S" if idx.get("above_50sma") is False else "N/A")
    return f"{_fmt_num(idx.get('close'))} ({_format_signed_pct(idx.get('chg_pct'))}, {e20}/{s50})"


def write_sniper_prompts(
    prompts_dir: Path,
    trading_date: date,
    regime_data: dict[str, Any],
    open_positions: list[dict[str, Any]],
    open_pos_sectors: dict[str, str],
    radar_clusters: list[dict[str, Any]],
    sniper_candidates: list[dict[str, Any]],
    catalyst_data: dict[str, Any],
    macro_news: dict[str, list[dict[str, Any]]],
    tech_map: dict[str, dict[str, Any]],
    shield_map: dict[str, dict[str, Any]],
    risk_cfg: dict[str, float],
    sim_map: Optional[dict[str, dict[str, Any]]] = None,
) -> list[Path]:
    """Write individual ready-to-paste .txt prompts for each Top-8 Sniper candidate."""
    prompts_dir.mkdir(parents=True, exist_ok=True)
    for stale_file in prompts_dir.glob("*.txt"):
        stale_file.unlink(missing_ok=True)

    regime_label = str(regime_data.get("status_label") or "UNKNOWN")
    regime_code = str(regime_data.get("regime") or "YELLOW").upper()

    nifty_summary = _format_idx_summary(regime_data.get("nifty") or {})
    midcap_summary = _format_idx_summary(regime_data.get("midcap") or {})
    smallcap_summary = _format_idx_summary(regime_data.get("smallcap") or {})

    vix = regime_data.get("vix") or {}
    vix_str = f"{_fmt_num(vix.get('close'))} ({_format_signed_pct(vix.get('chg_pct'))})" if vix.get("ok") else "N/A"

    breadth = regime_data.get("breadth") or {}
    b_ratio = breadth.get("ratio")
    b_ratio_str = f"{b_ratio:.2f}" if b_ratio is not None else "N/A"
    breadth_str = f"{breadth.get('advances', 0)}A/{breadth.get('declines', 0)}D (Ratio {b_ratio_str})"

    if not open_positions:
        exposure_str = "None"
    else:
        exp_parts = []
        for pos in open_positions:
            p_sym = pos["symbol"]
            p_sec = open_pos_sectors.get(p_sym) or "Unknown"
            exp_parts.append(f"{p_sym} ({p_sec}, Qty {pos.get('qty') or 'N/A'})")
        exposure_str = "; ".join(exp_parts)

    cluster_by_sector = {c["industry"]: c for c in radar_clusters}
    top_market_sectors = ", ".join(
        f"{c['industry']} ({c['count']})" for c in radar_clusters[:3]
    ) or "None"

    orders_by_sym: dict[str, list[dict[str, Any]]] = {}
    for item in catalyst_data.get("orders") or []:
        orders_by_sym.setdefault(item["symbol"], []).append(item)

    results_by_sym: dict[str, list[dict[str, Any]]] = {}
    for item in catalyst_data.get("results") or []:
        results_by_sym.setdefault(item["symbol"], []).append(item)

    india_titles = [
        " ".join(str(item.get("title") or "").split())
        for item in (macro_news.get("india") or [])[:3]
        if item.get("title")
    ]
    global_titles = [
        " ".join(str(item.get("title") or "").split())
        for item in (macro_news.get("global") or [])[:2]
        if item.get("title")
    ]
    india_line = "; ".join(india_titles) if india_titles else "None"
    global_line = "; ".join(global_titles) if global_titles else "None"

    written: list[Path] = []
    for rank, cand in enumerate(sniper_candidates, start=1):
        sym = cand["symbol"]
        score = cand["score"]
        tech = tech_map.get(sym) or {}
        ev_flags = (shield_map.get(sym) or {}).get("flags") or []
        tags_full = cand["tags_and_catalysts"] + (f" {' '.join(ev_flags)}" if ev_flags else "")

        sector = str(cand.get("sector") or "Unknown")
        cluster = cluster_by_sector.get(sector)
        if cluster:
            sector_heat = f"{sector} ({cluster['count']} leaders in RADAR-RS: {', '.join(cluster['symbols'])})"
        else:
            sector_heat = f"{sector} (0 leaders in RADAR-RS; Top Sectors: {top_market_sectors})"

        band_raw = str(cand.get("band") or "N/A").strip()
        band_str = f"{band_raw}%" if band_raw.replace(".", "", 1).isdigit() else band_raw
        surv_raw = str(cand.get("surveillance") or "-").strip()
        surv_str = "Clean (-)" if surv_raw in ("-", "") else surv_raw

        sl_15 = tech.get("sl_1_5x_atr")
        sl_20 = tech.get("sl_2_0x_atr")
        qty, risk_rs = calculate_position_size(cand.get("close"), sl_15, regime_code, risk_cfg)

        catalyst_parts: list[str] = []
        for o in orders_by_sym.get(sym, []):
            urls = o.get("pdf_urls") or ([o["pdf_url"]] if o.get("pdf_url") else [])
            url_txt = ", ".join(urls) if urls else "No URL"
            summary = o.get("extracted_summary") or o.get("headline") or "-"
            catalyst_parts.append(f"ORDER: {summary} [{url_txt}]")
        for r in results_by_sym.get(sym, []):
            urls = r.get("pdf_urls") or ([r["pdf_url"]] if r.get("pdf_url") else [])
            url_txt = ", ".join(urls) if urls else "No URL"
            summary = r.get("extracted_summary") or r.get("headline") or "-"
            catalyst_parts.append(f"UPDATE: {summary} [{url_txt}]")
        catalyst_line = "; ".join(catalyst_parts) if catalyst_parts else "None"

        vol_ratio_val = tech.get("vol_20d_ratio")
        vol_ratio_s = f"{vol_ratio_val:.2f}x" if vol_ratio_val is not None else "N/A"
        close_rng_val = tech.get("close_range_pct")
        close_rng_s = f"{close_rng_val:.0f}%" if close_rng_val is not None else "N/A"
        rsi_val = tech.get("rsi14")
        rsi_s = f"{rsi_val:.1f}" if rsi_val is not None else "N/A"
        ma_str = "/".join(
            _fmt_num(tech.get(k)) for k in ("ema10", "ema20", "sma50", "sma150", "sma200")
        )
        dna_summary = (
            (sim_map.get(sym) or {}).get("dna_summary") if sim_map else cand.get("dna_summary")
        ) or "Not simulated (rank > 5)"

        prompt_text = "\n".join(
            [
                f"/swing-trading-engine Analyze {sym} for next-session GTT setup.",
                "",
                (
                    f"Market Regime: {regime_label} — Nifty 50: {nifty_summary}, "
                    f"Midcap 150: {midcap_summary}, Smallcap 250: {smallcap_summary}, "
                    f"India VIX: {vix_str}, Nifty 500 Breadth: {breadth_str}."
                ),
                "",
                f"Open Portfolio Exposure: {exposure_str}.",
                "",
                f"Sector Heat: {sector_heat}.",
                "",
                f"Sniper Data (Trading Date {trading_date:%Y-%m-%d}):",
                f"- Symbol: {sym} | Score: {score} | Tags: {tags_full}",
                (
                    f"- Close: ₹{_fmt_num(cand.get('close'))} | Turnover: ₹{_fmt_num(cand.get('turnover_cr'))} Cr | "
                    f"Delivery: {_fmt_pct(cand.get('deliv_pct'))} | Series: {cand.get('series', 'EQ')} | "
                    f"Band: {band_str} | Surveillance: {surv_str}"
                ),
                (
                    f"- Dist from 20 EMA: {_format_signed_pct(tech.get('dist_20ema_pct'))} | "
                    f"Dist from 50 SMA: {_format_signed_pct(tech.get('dist_50sma_pct'))} | "
                    f"60D Pivot: ₹{_fmt_num(tech.get('pivot_high_60d'))} ({_format_signed_pct(tech.get('dist_pivot_pct'))})"
                ),
                (
                    f"- ATR(14): ₹{_fmt_num(tech.get('atr_14'))} ({_fmt_num(tech.get('atr_14_pct'), 1)}%) | "
                    f"1.5x ATR SL: ₹{_fmt_num(sl_15)} | 2.0x ATR SL: ₹{_fmt_num(sl_20)} | "
                    f"Sized Qty: {qty} (Risk ₹{risk_rs:,.0f})"
                ),
                (
                    f"- HUD: Stage-2 {tech.get('stage2_ok', 'NO')} | "
                    f"From 52W Hi: {_format_signed_pct(tech.get('from_52w_hi_pct'))} | "
                    f"Vol/20D: {vol_ratio_s} | Close Range: {close_rng_s} | "
                    f"RSI(14): {rsi_s} | MAs(10E/20E/50S/150S/200S): {ma_str}"
                ),
                f"- Stock DNA (3Y Sim): {dna_summary}",
                f"- Catalyst Filing: {catalyst_line}",
                "",
                "Macro Context:",
                f"- India: {india_line}",
                f"- Global: {global_line}",
                "",
            ]
        )

        out_path = prompts_dir / f"{rank:02d}_{sym}_S{score}.txt"
        out_path.write_text(prompt_text, encoding="utf-8")
        written.append(out_path)

    return written


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Module 3A/3B: NSE Swing Trading Daily Digest & Gate-1 Filter"
    )
    parser.add_argument(
        "--days",
        type=int,
        default=3,
        help="Number of calendar days of corporate announcements to fetch (default: 3).",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=Path("config/scans.json"),
        help="Path to scan configuration JSON (default: config/scans.json).",
    )
    parser.add_argument(
        "--skip-fetch",
        action="store_true",
        help="Skip fetching Chartink and Screener.in scans; only audit existing CSVs in data/scans/.",
    )
    parser.add_argument(
        "--raw-dir",
        type=Path,
        default=Path("data/raw"),
        help="Directory for raw downloaded NSE files (default: data/raw).",
    )
    parser.add_argument(
        "--scans-dir",
        type=Path,
        default=Path("data/scans"),
        help="Directory containing Chartink/Screener CSV exports (default: data/scans).",
    )
    parser.add_argument(
        "--reports-dir",
        type=Path,
        default=Path("reports"),
        help="Directory for generated Markdown reports (default: reports).",
    )
    parser.add_argument(
        "--no-quote-enrich",
        action="store_true",
        help="Skip per-symbol quote/meta enrichment for Chartink scans (use bulk reports only).",
    )
    parser.add_argument(
        "--no-news",
        action="store_true",
        help="Skip fetching RSS macro/sector headlines.",
    )
    parser.add_argument(
        "--risk-config",
        type=Path,
        default=Path("config/risk.json"),
        help="Path to risk/position-sizing JSON (default: config/risk.json).",
    )
    parser.add_argument(
        "--positions",
        type=Path,
        default=Path("data/positions.csv"),
        help="Path to open positions CSV (default: data/positions.csv).",
    )
    parser.add_argument(
        "--ledger-db",
        type=Path,
        default=Path("data/signal_ledger.db"),
        help="Path to SQLite signal ledger database (default: data/signal_ledger.db).",
    )
    parser.add_argument(
        "--audit-ledger",
        action="store_true",
        help="Seed historical sniper reports, evaluate forward ledger, print audit summary, and exit.",
    )
    parser.add_argument(
        "--no-telegram",
        action="store_true",
        help="Skip sending Telegram evening heartbeat and chart preview.",
    )
    parser.add_argument(
        "--skip-charts",
        action="store_true",
        help="Skip generating Daily + Weekly PNG charts for Top-8 Sniper candidates.",
    )
    parser.add_argument(
        "--skip-ai",
        action="store_true",
        help="Skip multimodal AI chart grading (offline run).",
    )
    parser.add_argument(
        "--force-ai",
        action="store_true",
        help="Bypass same-day AI audit cache and force live Gemini re-grading.",
    )
    parser.add_argument(
        "--ai-config",
        type=Path,
        default=Path("config/ai_config.json"),
        help="Path to AI grader configuration JSON (default: config/ai_config.json).",
    )
    parser.add_argument(
        "--active-alerts",
        type=Path,
        default=Path("data/active_alerts.json"),
        help="Path to output active alerts JSON (default: data/active_alerts.json).",
    )
    parser.add_argument(
        "--native-scan",
        choices=("auto", "always", "off"),
        default="auto",
        help=(
            "Zero-touch native OHLCV scanner mode: 'auto' uses native_scanner when no fresh Chartink CSV "
            "was modified today (blending SW-EARNINGS/fresh CSVs), 'always' merges both, 'off' disables (default: auto)."
        ),
    )
    return parser.parse_args()


def _load_scans_config(config_path: Path) -> dict[str, Any]:
    if not config_path.exists():
        return {}
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception as exc:
        print(f"      -> Warning: Failed to parse {config_path}: {exc}")
        return {}


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

    args = parse_args()
    run_date = date.today()
    args.raw_dir.mkdir(parents=True, exist_ok=True)
    args.scans_dir.mkdir(parents=True, exist_ok=True)
    args.reports_dir.mkdir(parents=True, exist_ok=True)

    secrets = load_secrets()

    if args.audit_ledger:
        seeded = seed_existing_sniper_reports(db_path=args.ledger_db, reports_dir=args.reports_dir)
        evaluated = evaluate_ledger_performance(db_path=args.ledger_db, raw_dir=args.raw_dir)
        ledger_summary = get_ledger_summary(db_path=args.ledger_db, window_days=30)
        if seeded:
            print(f"Seeded {seeded} historical signal row(s) into {args.ledger_db}")
        print(f"Evaluated {evaluated} signal performance row(s) against local bhavcopies + yfinance.")
        print()
        print(format_ledger_audit_text(ledger_summary))
        return 0

    if not args.skip_fetch:
        scans_cfg = _load_scans_config(args.config)
        chartink_cfg = scans_cfg.get("chartink") or {}
        screener_cfg = scans_cfg.get("screener") or {}

        has_chartink = any(str(v or "").strip() for v in chartink_cfg.values())
        has_screener = any(str(v or "").strip() for v in screener_cfg.values())

        if has_chartink:
            print("[0/10] Fetching Chartink scans from config/scans.json...")
            for res in fetch_chartink_scans(chartink_cfg, scans_dir=args.scans_dir):
                status = f"{res['count']} rows" if not res["error"] else f"ERROR: {res['error']}"
                print(f"      -> {res['tag']}: {status}")

        if has_screener:
            print("[0/10] Fetching Screener.in screens from config/scans.json...")
            for res in fetch_screener_screens(screener_cfg, scans_dir=args.scans_dir):
                status = f"{res['count']} rows" if not res["error"] else f"ERROR: {res['error']}"
                print(f"      -> {res['tag']}: {status}")

    with NSEClient(raw_dir=args.raw_dir) as client:
        print(f"[1/10] Fetching delivery bhavcopy into {args.raw_dir}...")
        bhav_df, trading_date, bhav_path = client.fetch_delivery_bhavcopy(max_lookback_days=7)
        print(f"      -> Bhavcopy loaded: {bhav_path.name} (Trading Date: {trading_date:%Y-%m-%d}, {len(bhav_df)} rows)")

        print("[2/10] Fetching priceband, surveillance & ETF list...")
        pb_df, pb_date, pb_path = client.fetch_priceband_report(
            max_lookback_days=7, reference_date=trading_date
        )
        if pb_path:
            print(f"      -> Priceband report: {pb_path.name} ({len(pb_df)} rows)")
        else:
            print("      -> Priceband report unavailable; continuing with bhavcopy + quote metadata.")

        etf_symbols = client.fetch_etf_symbols()
        print(f"      -> ETF filter list: {len(etf_symbols)} NSE ETFs loaded")

        bhav_lookup = build_bhavcopy_lookup(bhav_df)
        pb_lookup = build_priceband_lookup(pb_df)

        print(f"[3/10] Auditing scans in {args.scans_dir} (--native-scan {args.native_scan})...")
        quote_fetcher = None if args.no_quote_enrich else client.fetch_quote_metadata

        fresh_chartink_files: set[str] = set()
        merge_csv_files: set[str] = set()
        if args.scans_dir.exists():
            for csv_p in args.scans_dir.glob("*.csv"):
                if csv_p.name.startswith("native_scan_"):
                    continue
                try:
                    mtime_date = date.fromtimestamp(csv_p.stat().st_mtime)
                except OSError:
                    mtime_date = date.min
                is_fresh = mtime_date in (run_date, trading_date)
                if csv_p.name.upper() == "SW-EARNINGS.CSV":
                    merge_csv_files.add(csv_p.name)
                elif is_fresh:
                    fresh_chartink_files.add(csv_p.name)
                    merge_csv_files.add(csv_p.name)

        use_native = (args.native_scan == "always") or (
            args.native_scan == "auto" and not fresh_chartink_files
        )

        if use_native:
            native_res = run_native_scan(
                bhav_df=bhav_df,
                trading_date=trading_date,
                pb_lookup=pb_lookup,
                etf_symbols=etf_symbols,
                quote_fetcher=quote_fetcher,
                raw_dir=args.raw_dir,
                scans_dir=args.scans_dir,
                save_csv=True,
            )
            scan_rows = list(native_res["scan_rows"])
            scan_summaries = list(native_res["scan_summaries"])

            if merge_csv_files:
                csv_rows, csv_summaries = audit_chartink_scans(
                    scans_dir=args.scans_dir,
                    bhav_lookup=bhav_lookup,
                    pb_lookup=pb_lookup,
                    quote_fetcher=quote_fetcher,
                    etf_symbols=etf_symbols,
                    include_files=merge_csv_files,
                )
                seen_pairs = {
                    (str(r.get("scan_tag") or "").upper(), str(r.get("symbol") or "").upper())
                    for r in scan_rows
                }
                for r in csv_rows:
                    key = (str(r.get("scan_tag") or "").upper(), str(r.get("symbol") or "").upper())
                    if key not in seen_pairs:
                        scan_rows.append(r)
                        seen_pairs.add(key)
                scan_summaries.extend(csv_summaries)
        else:
            scan_rows, scan_summaries = audit_chartink_scans(
                scans_dir=args.scans_dir,
                bhav_lookup=bhav_lookup,
                pb_lookup=pb_lookup,
                quote_fetcher=quote_fetcher,
                etf_symbols=etf_symbols,
            )

        radar_clusters = summarize_radar_sectors(scan_rows)
        etfs_removed = sum(s.get("etfs_excluded", 0) for s in scan_summaries)
        print(
            f"      -> Scans loaded: {len(scan_summaries)}, Tickers audited: {len(scan_rows)} "
            f"({etfs_removed} ETFs excluded)"
        )

        print(f"[4/10] Fetching NSE corporate announcements (last {args.days} days) & event-risk shield...")
        announcements, ann_from, ann_to, ann_path = client.fetch_announcements(days=args.days)
        print(f"      -> Saved {len(announcements)} announcements to {ann_path.name}")

        shield_map = fetch_event_risk_shield(client, reference_date=run_date)
        print(f"      -> Event-risk shield loaded for {len(shield_map)} symbols")

        print("[5/10] Computing Market Regime Traffic Light...")
        regime_data = compute_market_regime(bhav_df, nse_client=client)
        print(f"      -> Regime: {regime_data['status_label']}")

        open_positions = monitor_open_positions(args.positions, bhav_lookup=bhav_lookup)
        open_pos_sectors: dict[str, str] = {}
        for pos in open_positions:
            p_sym = pos["symbol"]
            q_meta = client.fetch_quote_metadata(p_sym)
            open_pos_sectors[p_sym] = str(q_meta.get("industry") or q_meta.get("sector") or "Unknown")

        catalyst_data = filter_catalysts(
            announcements=announcements,
            bhav_lookup=bhav_lookup,
            pb_lookup=pb_lookup,
        )
        shortlist = build_confluence_shortlist(
            scan_rows=scan_rows,
            radar_clusters=radar_clusters,
            catalyst_data=catalyst_data,
            top_n=20,
            quote_fetcher=quote_fetcher,
        )

    print("[6/10] Running 1Y technical extension filter, position monitor & PDF reader...")
    risk_cfg = load_risk_config(args.risk_config)
    tech_symbols = [c["symbol"] for c in shortlist] + [
        o["symbol"] for o in catalyst_data["orders"] if o.get("is_tier1")
    ]
    tech_map = evaluate_technical_extensions(tech_symbols)
    sniper_candidates = _select_sniper_candidates(shortlist, tech_map, shield_map, limit=8)
    sniper_syms = {c["symbol"] for c in sniper_candidates}
    sim_map: dict[str, dict[str, Any]] = {}
    top5_syms = [c["symbol"] for c in sniper_candidates[:5]]
    if top5_syms:
        try:
            sim_map = simulate_stocks(top5_syms)
            for cand in sniper_candidates:
                s_res = sim_map.get(cand["symbol"])
                if s_res:
                    cand["dna_tag"] = s_res.get("dna_tag")
                    cand["dna_summary"] = s_res.get("dna_summary")
        except Exception as exc:
            print(f"      -> Warning: 3Y Stock DNA simulator skipped ({exc})")
    pdfs_read = enrich_order_pdfs(catalyst_data["orders"], max_pdfs=15, delay_seconds=1.0)
    res_pdfs_read = enrich_sniper_result_pdfs(
        catalyst_data["results"], sniper_symbols=sniper_syms, max_pdfs=8, delay_seconds=1.0
    )
    print(
        f"      -> Technicals: {len(tech_map)} symbols | Open Positions: {len(open_positions)} | "
        f"PDFs parsed: {pdfs_read} orders, {res_pdfs_read} updates"
    )

    if args.no_news:
        macro_news: dict[str, list[dict[str, Any]]] = {"india": [], "global": []}
    else:
        print("[7/10] Fetching 48h India & Global macro/sector RSS headlines...")
        macro_news = fetch_macro_news(hours=48, india_limit=10, global_limit=8, timeout_per_feed=5)
        print(
            f"      -> Headlines retained: {len(macro_news['india'])} India, "
            f"{len(macro_news['global'])} Global"
        )

    chart_paths: dict[str, dict[str, Any]] = {}
    if not args.skip_charts and sniper_candidates:
        print("[8/10] Generating Daily + Weekly dark-mode charts for Top-8 Sniper candidates...")
        chart_paths = generate_sniper_charts(
            sniper_candidates=sniper_candidates,
            tech_map=tech_map,
            run_date=run_date,
            charts_root=args.reports_dir / "charts",
        )
        ok_charts = sum(1 for v in chart_paths.values() if v.get("daily"))
        print(f"      -> Charts rendered: {ok_charts}/{len(sniper_candidates)} symbols in {args.reports_dir / 'charts' / f'{run_date:%Y-%m-%d}'}")
    else:
        print("[8/10] Chart generation skipped.")

    print("[9/10] Updating SQLite Signal Ledger & Forward Backtester...")
    seed_existing_sniper_reports(db_path=args.ledger_db, reports_dir=args.reports_dir)
    recorded = record_sniper_signals(
        db_path=args.ledger_db,
        signal_date=run_date,
        regime=str(regime_data.get("regime") or "UNKNOWN"),
        sniper_candidates=sniper_candidates,
        tech_map=tech_map,
        shield_map=shield_map,
    )
    evaluate_ledger_performance(db_path=args.ledger_db, raw_dir=args.raw_dir)
    ledger_summary = get_ledger_summary(db_path=args.ledger_db, window_days=30)
    print(
        f"      -> Ledger updated ({recorded} today) | 30D Unique Eval: {ledger_summary['unique']['evaluated']} "
        f"| Raw Eval: {ledger_summary['raw']['evaluated']}"
    )

    report_md = render_markdown_report(
        run_date=run_date,
        trading_date=trading_date,
        pb_date=pb_date,
        ann_from=ann_from,
        ann_to=ann_to,
        days=args.days,
        regime_data=regime_data,
        open_positions=open_positions,
        scan_summaries=scan_summaries,
        scan_rows=scan_rows,
        radar_clusters=radar_clusters,
        shortlist=shortlist,
        catalyst_data=catalyst_data,
        macro_news=macro_news,
        tech_map=tech_map,
        shield_map=shield_map,
        ledger_summary=ledger_summary,
    )

    sniper_md = render_sniper_report(
        run_date=run_date,
        trading_date=trading_date,
        regime_data=regime_data,
        open_positions=open_positions,
        radar_clusters=radar_clusters,
        sniper_candidates=sniper_candidates,
        catalyst_data=catalyst_data,
        macro_news=macro_news,
        tech_map=tech_map,
        shield_map=shield_map,
        risk_cfg=risk_cfg,
        ledger_summary=ledger_summary,
    )

    report_path = args.reports_dir / f"{run_date:%Y-%m-%d}_digest.md"
    sniper_path = args.reports_dir / f"{run_date:%Y-%m-%d}_sniper.md"
    report_path.write_text(report_md, encoding="utf-8")
    sniper_path.write_text(sniper_md, encoding="utf-8")

    prompts_dir = args.reports_dir / "prompts" / f"{run_date:%Y-%m-%d}"
    prompt_files = write_sniper_prompts(
        prompts_dir=prompts_dir,
        trading_date=trading_date,
        regime_data=regime_data,
        open_positions=open_positions,
        open_pos_sectors=open_pos_sectors,
        radar_clusters=radar_clusters,
        sniper_candidates=sniper_candidates,
        catalyst_data=catalyst_data,
        macro_news=macro_news,
        tech_map=tech_map,
        shield_map=shield_map,
        risk_cfg=risk_cfg,
        sim_map=sim_map,
    )

    ai_audit_results: Optional[list[dict[str, Any]]] = None
    if args.skip_ai:
        print("[10/10] AI chart grading skipped (--skip-ai).")
    else:
        print("[10/10] Running Multimodal AI Chart Grader on Top Sniper candidates...")
        ai_cfg = load_ai_config(args.ai_config)
        max_cand = int(ai_cfg.get("max_candidates", 5))
        selected_prompts = select_ranked_prompts(
            sniper_candidates=sniper_candidates,
            prompt_files=prompt_files,
            max_candidates=max_cand,
        )
        target_symbols = [sym for _, sym, _ in selected_prompts]

        cached_hit = None
        if not args.force_ai:
            cached_hit = load_cached_ai_audit(
                alerts_path=args.active_alerts,
                reports_dir=args.reports_dir,
                run_date=run_date,
                trading_date=trading_date,
                target_symbols=target_symbols,
            )

        if cached_hit is not None:
            ai_audit_results, cached_audit_path = cached_hit
            approved_cnt = sum(
                1 for g in ai_audit_results if g["verdict"] in ("BUY_TRIGGER", "GTT_WATCHLIST")
            )
            print("      -> [CACHE] Reusing today's AI audit (pass --force-ai to re-grade).")
            print(
                f"      -> AI Audit loaded: {cached_audit_path} | Approved: {approved_cnt}/{len(ai_audit_results)}"
            )
        else:
            ai_audit_results = grade_sniper_candidates(
                sniper_candidates=sniper_candidates,
                prompt_files=prompt_files,
                chart_paths=chart_paths,
                tech_map=tech_map,
                regime_data=regime_data,
                risk_cfg=risk_cfg,
                secrets=secrets,
                ai_cfg=ai_cfg,
            )
            if ai_audit_results is not None:
                ai_audit_path = args.reports_dir / f"{run_date:%Y-%m-%d}_ai_audit.md"
                ai_audit_path.write_text(
                    render_ai_audit_markdown(run_date, trading_date, regime_data, ai_audit_results),
                    encoding="utf-8",
                )
                alerts_file = write_active_alerts(
                    alerts_path=args.active_alerts,
                    run_date=run_date,
                    trading_date=trading_date,
                    regime_code=str(regime_data.get("regime") or "UNKNOWN").upper(),
                    graded_results=ai_audit_results,
                )
                approved_cnt = sum(1 for g in ai_audit_results if g["verdict"] in ("BUY_TRIGGER", "GTT_WATCHLIST"))
                print(f"      -> AI Audit saved: {ai_audit_path} | Approved: {approved_cnt}/{len(ai_audit_results)} -> {alerts_file}")

    # POLISH_DIGEST_BREADTH_MACRO_PIT
    _extra_tg_lines: list[str] = []
    try:
        from web_swing.breadth_and_macro import compute_3tier_breadth, format_3tier_breadth_line, format_macro_warning_line, get_macro_events_for_date
        from web_swing.bse_client import fetch_nse_pit_insider_trades
        _b3 = compute_3tier_breadth(include_remote_indices=True)
        _b3_line = format_3tier_breadth_line(_b3)
        _mac_evs = get_macro_events_for_date(trading_date)
        _mac_line = format_macro_warning_line(_mac_evs)
        _pit_map = fetch_nse_pit_insider_trades(days=14)
        _cand_syms = []
        for _sc in (sniper_candidates or []):
            _s = str(_sc.get("symbol") or "").strip().upper() if isinstance(_sc, dict) else ""
            if _s and _s not in _cand_syms:
                _cand_syms.append(_s)
        _pit_hits = [
            f"{_s}: Net ₹{_pit_map[_s]['net_cr']:+.2f} Cr (Buy ₹{_pit_map[_s]['buy_cr']} / Sell ₹{_pit_map[_s]['sell_cr']})"
            for _s in _cand_syms[:15]
            if _s in _pit_map
        ]
        _md_lines = ["", "## 3-Tier Breadth, Macro & Promoter PIT Footprints"]
        if _b3_line:
            _md_lines.append(f"- **Breadth:** {_b3_line}")
            _extra_tg_lines.append(f"• {html_escape_safe}" if False else f"• {_b3_line}")
        if _mac_line:
            _md_lines.append(f"- **Macro / Expiry:** {_mac_line.replace('<b>', '**').replace('</b>', '**')}")
            _extra_tg_lines.append(_mac_line)
        for _ph in _pit_hits[:6]:
            _md_lines.append(f"- **Promoter PIT (14D):** {_ph}")
            _extra_tg_lines.append(f"• PIT {_ph}")
        if len(_md_lines) > 2 and report_path.exists():
            with report_path.open("a", encoding="utf-8") as _rf:
                _rf.write("\n".join(_md_lines) + "\n")
    except Exception as _exc:
        print(f"      -> [WARN] Breadth/Macro/PIT digest enrichment skipped: {_exc}")

    if not args.no_telegram:
        print("[TG] Sending evening heartbeat & approved chart alerts...")
        if _extra_tg_lines:
            try:
                import html as _html, requests as _req
                _tok = (secrets.get("telegram_bot_token") or "").strip()
                _cid = str(secrets.get("telegram_chat_id") or "").strip()
                if _tok and _cid:
                    _msg_lines = ["🧭 <b>Nightly Breadth, Macro &amp; PIT Footprints</b>"]
                    for _l in _extra_tg_lines:
                        _msg_lines.append(_l if "<b>" in _l else _html.escape(_l))
                    _req.post(
                        f"https://api.telegram.org/bot{_tok}/sendMessage",
                        json={"chat_id": _cid, "text": "\n".join(_msg_lines)[:3800], "parse_mode": "HTML"},
                        timeout=15,
                    )
            except Exception:
                pass
        send_evening_heartbeat(
            secrets=secrets,
            run_date=run_date,
            trading_date=trading_date,
            regime_data=regime_data,
            open_positions=open_positions,
            sniper_candidates=sniper_candidates,
            tech_map=tech_map,
            ledger_summary=ledger_summary,
            chart_paths=chart_paths,
            ai_audit_results=ai_audit_results,
        )

    stats = catalyst_data["stats"]
    print(
        f"Done! Digest: {report_path} | Sniper: {sniper_path} | Prompts: {len(prompt_files)} in {prompts_dir} | "
        f"Shortlist: {len(shortlist)} | Orders: {stats['orders_kept']} | Results/Updates: {stats['results_kept']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
