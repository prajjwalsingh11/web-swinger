"""Orchestrator CLI & Markdown Report Generator for the isolated Multibagger Engine (MB-1)."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

# Allow running directly as: .\.venv\Scripts\python.exe long_web\mb_scanner.py
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from long_web import data_collector as dc
from long_web import db
from long_web import forensics
from long_web import institutional
from long_web import mb_telegram
from long_web import pdf_dossier
from long_web import sector_macro
from long_web import tracks_and_valuation as tv
from long_web import weekly_tech


def _determine_tier(
    killed: bool,
    bubble_block: bool,
    climax_flag: bool,
    tracks_matched: list[str],
    p3_forensic: float,
    total_score: float,
    cfg: dict[str, Any],
) -> str:
    """0-100 Composite Tiering: Tier 1 >= 78 (with pillar floors), Tier 2 65-77, Tier 3 < 65."""
    f_floor = float(cfg.get("forensics", {}).get("tier1_forensic_floor", 10))
    if killed:
        return "REJECT (KS)"
    if bubble_block:
        return "REJECT (BUBBLE)"
    if climax_flag:
        return "CLIMAX WARNING"
    if total_score >= 78.0 and p3_forensic >= f_floor and tracks_matched:
        return "TIER 1"
    if total_score >= 65.0 and tracks_matched:
        return "TIER 2"
    return "TIER 3"


def _fmt(val: Any, suffix: str = "") -> str:
    if val is None or val == "":
        return "-"
    return f"{val}{suffix}"


def _write_markdown_report(
    results: list[dict[str, Any]],
    macro_ctx: dict[str, Any],
    run_date: str,
    report_path: Path,
) -> None:
    report_path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    lines.append(f"# 🕸️ Long-Web Multibagger Radar — {run_date}")
    lines.append("")
    lines.append(f"- **Benchmark Regime (`{macro_ctx.get('bench_name')}` > 40W SMA):** `{'BULLISH' if macro_ctx.get('regime_bullish') else 'DEFENSIVE'}`")
    comms = macro_ctx.get("commodities") or {}
    comm_str = ", ".join(f"{k}: {v.get('last')} ({v.get('chg_3m_pct'):+.1f}% 3M)" for k, v in comms.items()) or "unavailable"
    lines.append(f"- **Macro Commodity Pulse:** {comm_str}")
    pib = macro_ctx.get("pib") or {}
    lines.append(f"- **PIB Policy RSS Hits:** {pib.get('hit_count', 0)} matching items")
    lines.append(f"- **Universe Evaluated:** {len(results)} symbols (Full Composite Score: `100 pts` including Pillar 6 PDF Deep-Dossier)")
    lines.append("")
    lines.append("## Summary Calibration Table")
    lines.append("")
    lines.append("| Symbol | BFSI | MCap (Cr) | Tracks | Horizon | Kill-Switch / Penalties | RR_PE | RR_PEG | EV/EB | EV/S | P1 (30) | P2 (20) | P3 (15) | P4 (10) | P5 (10) | P6 (15) | Total (/100) | Tier | Weekly S2 | Climax |")
    lines.append("|---|---|---:|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---|---|")

    for r in results:
        ks_pen = "; ".join(r["kill_reasons"]) if r["kill_reasons"] else (
            "; ".join(f"{p['code']}({p['pts']})" for p in r["soft_penalties"]) if r["soft_penalties"] else "CLEAN"
        )
        if r.get("bubble_block"):
            ks_pen = (ks_pen + " | " if ks_pen != "CLEAN" else "") + r["val_note"]
        val = r["valuation"]
        wt = r["weekly_tech"]
        s2_lbl = f"PASS ({wt['gates_passed']}/7)" if wt["weekly_stage2_pass"] else f"WAIT ({wt['gates_passed']}/7)"
        clx_lbl = "YES!" if wt["climax"]["climax_flag"] else "NO"
        lines.append(
            f"| **{r['symbol']}** | {'Y' if r['is_bfsi'] else 'N'} | {_fmt(r['market_cap_cr'])} "
            f"| {','.join(r['tracks_matched']) or '-'} | {r['horizon_bucket']} | {ks_pen} "
            f"| {_fmt(val.get('rr_pe'))} | {_fmt(val.get('rr_peg'))} | {_fmt(val.get('rr_ev_ebitda'))} | {_fmt(val.get('ev_rr_sales'))} "
            f"| {r['p1_quant']:.1f} | {r['p2_inst']:.1f} | {r['p3_forensic']:.1f} | {r['p4_val']:.1f} | {r['p5_macro']:.1f} | {r['p6_dossier']:.1f} "
            f"| **{r['total_score']:.1f}** | **{r['tier']}** | {s2_lbl} | {clx_lbl} |"
        )

    lines.append("")
    lines.append("## Per-Symbol Diagnostic Breakdown")
    lines.append("")
    for r in results:
        wt = r["weekly_tech"]
        val = r["valuation"]
        inst = r["inst"]
        forn = r["forensics"]
        sm = r["sector_macro"]
        lines.append(f"### {r['symbol']} — {r['tier']} ({r['total_score']:.1f}/100)")
        lines.append(f"- **Sector / Basic Industry:** {r.get('sector') or '-'} / {r.get('basic_industry') or '-'} | **BFSI:** {r['is_bfsi']} | **Listing:** {r.get('listing_date') or '-'} | **ADV20:** ₹{_fmt(r.get('adv_20d_cr'))} Cr | **Deliv20:** {_fmt(r.get('avg_deliv_20d'), '%')}")
        lines.append(f"- **Tracks:** `{','.join(r['tracks_matched']) or 'NONE'}` | **Horizon:** `{r['horizon_bucket']}` | **Valuation Note:** `{r['val_note']}` | **TTM P/E:** `{_fmt(val.get('ttm_pe'))}` | **RR P/E:** `{_fmt(val.get('rr_pe'))}` | **RR PEG:** `{_fmt(val.get('rr_peg'))}`")
        lines.append(f"- **Track Details:** A={json.dumps(r['track_details']['A'])} | B={json.dumps(r['track_details']['B'])}")
        lines.append(f"  - C={json.dumps(r['track_details']['C'])} | D={json.dumps(r['track_details']['D'])}")
        lines.append(f"- **Forensic Audit (P3={r['p3_forensic']:.1f}/15):** {json.dumps(forn['checks'])}")
        if r["kill_reasons"]:
            lines.append(f"  - **KILL-SWITCHES:** {', '.join(r['kill_reasons'])}")
        if r["soft_penalties"]:
            lines.append(f"  - **Soft Penalties:** {json.dumps(r['soft_penalties'])}")
        lines.append(f"- **Smart Money (P2={r['p2_inst']:.1f}/20):** FII={inst['fii_pct']}%, DII={inst['dii_pct']}%, MF={inst['mf_pct']}%, Prom={inst['promoter_pct']}%, Locked={inst['total_locked_pct']}%, Inst1QΔ={inst['inst_1q_delta']:+.2f}%, Ret2QΔ={inst['retail_2q_delta']} | Notes: {', '.join(inst['notes']) or '-'}")
        lines.append(f"  - **HFT Deal Audit:** raw={inst['deals_audit']['raw_count']}, kept={inst['deals_audit']['kept_count']}, hft_dropped={inst['deals_audit']['discarded_hft']}, net=₹{inst['deals_audit']['clean_net_cr']} Cr")
        lines.append(f"- **Sector & Macro (P5={r['p5_macro']:.1f}/10):** Index={sm.get('sector_index')} (MRS={sm.get('sector_mrs')}) | Notes: {', '.join(sm['notes']) or '-'}")
        failed_gates = [k for k, v in wt["gates"].items() if not v]
        lines.append(f"- **Weekly Stage-2:** {wt['gates_passed']}/7 gates passed | Close=₹{_fmt(wt.get('last_close'))}, 10W=₹{_fmt(wt.get('sma_10w'))}, 30W=₹{_fmt(wt.get('sma_30w'))}, 40W=₹{_fmt(wt.get('sma_40w'))}, MRS={_fmt(wt.get('mrs'))}, RS_Pct={_fmt(wt.get('rs_pct'))}, Base={wt.get('base_count')}, Exit={wt.get('exit_signal')}")
        if failed_gates:
            lines.append(f"  - Failed Gates: `{', '.join(failed_gates)}`")
        if wt["climax"]["climax_flag"] or wt["climax"].get("triggers"):
            lines.append(f"  - Climax Check: flag={wt['climax']['climax_flag']}, run={wt['climax'].get('run_weeks')}W, ext40W={wt['climax'].get('ext_40w')}x, triggers={wt['climax'].get('triggers')}")
        doss = r.get("dossier") or {}
        if doss.get("docs_graded"):
            lines.append(f"- **PDF Deep-Dossier (P6={r['p6_dossier']:.1f}/15):** docs={doss['docs_graded']}, cache_hits={doss.get('cache_hits', 0)}, say_do={doss.get('say_do_score')}")
            for b in (doss.get("thesis_bullets") or [])[:2]:
                lines.append(f"  - Thesis: {b}")
            if doss.get("key_risk"):
                lines.append(f"  - Key Risk: {doss['key_risk']}")
        if r.get("collect_errors"):
            lines.append(f"  - *Data Fetch Warnings:* `{', '.join(r['collect_errors'])}`")
        lines.append("")

    report_path.write_text("\n".join(lines), encoding="utf-8")


def print_console_table(results: list[dict[str, Any]], report_path: Path) -> None:
    header = (
        f"{'SYMBOL':<11} {'BFSI':<4} {'MCAP':>8} {'TRACKS':<7} {'KS/PEN':<28} "
        f"{'RR_PE':>6} {'P1':>4} {'P2':>4} {'P3':>4} {'P4':>4} {'P5':>4} {'P6':>4} {'TOT':>5} "
        f"{'TIER':<15} {'WK_S2':<10} {'CLIMAX':<6}"
    )
    print("\n" + header)
    print("-" * len(header))
    for r in results:
        if r["kill_reasons"]:
            kp = r["kill_reasons"][0][:27]
        elif r["bubble_block"]:
            kp = r["val_note"][:27]
        elif r["soft_penalties"]:
            kp = ",".join(f"{p['code']}({p['pts']})" for p in r["soft_penalties"])[:27]
        else:
            kp = "CLEAN"
        mc = f"{r['market_cap_cr']:.0f}" if r["market_cap_cr"] else "-"
        rr_pe = f"{r['valuation']['rr_pe']:.1f}" if r["valuation"].get("rr_pe") is not None else "-"
        wk = f"{'PASS' if r['weekly_tech']['weekly_stage2_pass'] else 'WAIT'}({r['weekly_tech']['gates_passed']}/7)"
        clx = "YES" if r["weekly_tech"]["climax"]["climax_flag"] else "NO"
        print(
            f"{r['symbol']:<11} {'Y' if r['is_bfsi'] else 'N':<4} {mc:>8} "
            f"{','.join(r['tracks_matched']) or '-':<7} {kp:<28} "
            f"{rr_pe:>6} {r['p1_quant']:>4.1f} {r['p2_inst']:>4.1f} {r['p3_forensic']:>4.1f} "
            f"{r['p4_val']:>4.1f} {r['p5_macro']:>4.1f} {r['p6_dossier']:>4.1f} {r['total_score']:>5.1f} "
            f"{r['tier']:<15} {wk:<10} {clx:<6}"
        )
    print(f"\nReport saved to: {report_path}\n")


def run_scanner(args: argparse.Namespace) -> list[dict[str, Any]]:
    cfg = dc.load_config(args.config)
    conn = db.init_db(cfg["paths"]["mb_db"])
    run_date = date.today().isoformat()

    print(f"[MB-1] Loading local read-only bhavcopy & surveillance maps...")
    bhav_stats = dc.load_bhavcopy_delivery_stats(cfg["paths"]["raw_dir"], max_files=20)
    surv_local = dc.load_local_surveillance_map(cfg["paths"]["raw_dir"])
    universe = dc.build_liquid_universe(cfg, bhav_stats, surv_local)
    adv_map = {u["symbol"]: u["adv_20d_cr"] for u in universe}
    print(f"[MB-1] Liquid EQ universe (ADV >= Rs {cfg['universe']['min_adv_20d_cr']} Cr): {len(universe)} symbols")

    if args.symbols:
        target_syms = [s.strip().upper() for s in args.symbols if s.strip()]
    else:
        # WAVE2_PRIORITY_QUEUE: Jump-the-queue for 48h NSE filers & Personal Desk LONG_TERM holdings
        batch_size = int(args.batch_size or cfg["universe"].get("default_batch_size", 40))
        uni_syms = {u["symbol"] for u in universe}
        priority_syms: list[str] = []
        try:
            from web_swing.personal_desk import load_personal_desk
            for s, it in (load_personal_desk().get("items") or {}).items():
                if it.get("horizon") == "LONG_TERM" and s in uni_syms and s not in priority_syms:
                    priority_syms.append(s)
        except Exception:
            pass
        if not args.skip_live_nse:
            try:
                from datetime import timedelta as _td
                with dc.create_nse_session(cfg) as _nse_pq:
                    recent_anns = _nse_pq.announcements(
                        index="equities",
                        from_date=date.today() - _td(days=2),
                        to_date=date.today(),
                    ) or []
                for ann in recent_anns:
                    asym = str(ann.get("symbol") or "").strip().upper()
                    blob = f"{ann.get('desc') or ''} {ann.get('attchmntText') or ''}".lower()
                    if asym in uni_syms and asym not in priority_syms and any(
                        kw in blob for kw in ("result", "presentation", "transcript", "order", "capex", "resign", "rating", "acqui")
                    ):
                        priority_syms.append(asym)
                        if len(priority_syms) >= max(10, batch_size // 2):
                            break
            except Exception as exc:
                print(f"[MB-1] Priority-queue announcement scan skipped: {exc}")

        ref_rows = {
            r["symbol"]: (r["last_yf_refresh"] or "")
            for r in conn.execute("SELECT symbol, last_yf_refresh FROM symbol_aux").fetchall()
        }
        ranked = sorted(universe, key=lambda u: ref_rows.get(u["symbol"], ""))
        backfill = [u["symbol"] for u in ranked if u["symbol"] not in priority_syms]
        target_syms = (priority_syms + backfill)[:batch_size]
        if priority_syms:
            print(f"[MB-1] Event-Driven Priority Queue: {len(priority_syms)} symbol(s) jumped queue -> {priority_syms[:8]}")

    surv_live: dict[str, str] = {}
    collect_errors: dict[str, list[str]] = {}

    if not args.skip_live_nse:
        print("[MB-1] Fetching daily NSE surveillance lists & bulk/block deals...")
        surv_live = dc.fetch_live_surveillance(conn, cfg)
        with dc.create_nse_session(cfg) as nse:
            try:
                deal_cnt = dc.refresh_bulk_block_deals(nse, conn, cfg, days_back=90)
                print(f"[MB-1] Bulk/Block deals refreshed: {deal_cnt} rows (or cached)")
            except Exception as exc:
                print(f"[MB-1] Bulk/Block deals warning: {exc}")

            for idx, sym in enumerate(target_syms, 1):
                print(f"  [{idx}/{len(target_syms)}] Collecting {sym}...")
                res = dc.collect_symbol(
                    sym, conn, cfg, nse, bhav_stats, surv_local, surv_live, adv_map, force=args.force
                )
                if res["errors"]:
                    collect_errors[sym] = res["errors"]
                    print(f"    warnings for {sym}: {res['errors']}")
    else:
        print("[MB-1] --skip-live-nse set: scoring from cached SQLite data only.")

    print("[MB-1] Building macro/sector context & cross-sectional RS percentiles...")
    macro_ctx = sector_macro.build_macro_context(conn, cfg)
    rs_ranks = weekly_tech.compute_rs_percentiles(cfg["paths"]["ohlcv_db"], macro_ctx["bench_weekly"])

    min_mcap = float(cfg["universe"].get("min_market_cap_cr", 1000.0))
    results: list[dict[str, Any]] = []

    for sym in target_syms:
        meta_row = conn.execute("SELECT * FROM universe_meta WHERE symbol = ?", (sym,)).fetchone()
        if not meta_row:
            continue
        meta = dict(meta_row)
        mcap = meta.get("market_cap_cr")
        if not args.symbols and mcap is not None and mcap < min_mcap:
            continue

        q_rows = [dict(r) for r in conn.execute("SELECT * FROM quarterly_financials WHERE symbol = ? ORDER BY period_end DESC", (sym,)).fetchall()]
        a_rows = [dict(r) for r in conn.execute("SELECT * FROM annual_financials WHERE symbol = ? ORDER BY fy_end DESC", (sym,)).fetchall()]
        sh_rows = [dict(r) for r in conn.execute("SELECT * FROM shareholding_qtr WHERE symbol = ? ORDER BY quarter_end DESC", (sym,)).fetchall()]
        deal_rows = [dict(r) for r in conn.execute("SELECT * FROM deals_events WHERE symbol = ? ORDER BY event_date DESC", (sym,)).fetchall()]
        aux_rec = db.get_aux(conn, sym)
        aux = aux_rec["aux"]
        ohlcv_df = dc.load_ohlcv_df(cfg["paths"]["ohlcv_db"], sym)

        forn = forensics.evaluate_forensics(meta, q_rows, a_rows, sh_rows, deal_rows, aux, ohlcv_df, cfg)
        tv_res = tv.evaluate_tracks_and_valuation(meta, q_rows, a_rows, sh_rows, aux, ohlcv_df, cfg)
        inst_res = institutional.evaluate_institutional(sh_rows, deal_rows, aux, ohlcv_df, cfg)
        sm_res = sector_macro.evaluate_sector_macro(meta, macro_ctx, cfg)
        wt_res = weekly_tech.evaluate_weekly_tech(
            ohlcv_df,
            meta,
            aux,
            macro_ctx["bench_weekly"],
            rs_ranks.get(sym),
            macro_ctx["regime_bullish"],
            tv_res["primary_track"],
            cfg,
        )

        # Microcap hard gate flag when explicitly requested via --symbols
        kill_reasons = list(forn["kill_reasons"])
        if mcap is not None and mcap < min_mcap:
            kill_reasons.append(f"KS0:MCAP={mcap:.0f}Cr<{min_mcap:.0f}Cr")

        killed = bool(kill_reasons)
        p1 = tv_res["p1_quant"]
        p2 = inst_res["p2_inst"]
        p3 = 0.0 if killed else forn["p3_forensic"]
        p4 = tv_res["p4_val"]
        p5 = sm_res["p5_macro"]
        phase1_score = round(p1 + p2 + p3 + p4 + p5, 1)

        rec = {
            "run_date": run_date,
            "symbol": sym,
            "sector": meta.get("sector"),
            "basic_industry": meta.get("basic_industry"),
            "is_bfsi": bool(meta.get("is_bfsi")),
            "market_cap_cr": round(mcap, 1) if mcap is not None else None,
            "listing_date": meta.get("listing_date"),
            "adv_20d_cr": meta.get("adv_20d_cr"),
            "avg_deliv_20d": meta.get("avg_deliv_20d"),
            "tracks_matched": tv_res["tracks_matched"],
            "horizon_bucket": tv_res["horizon_bucket"],
            "kill_reasons": kill_reasons,
            "soft_penalties": forn["soft_penalties"],
            "p1_quant": p1,
            "p2_inst": p2,
            "p3_forensic": p3,
            "p4_val": p4,
            "p5_macro": p5,
            "phase1_score": phase1_score,
            "p6_dossier": 0.0,
            "total_score": phase1_score,
            "max_possible_score": 100.0,
            "tier": "PENDING",
            "bubble_block": tv_res["bubble_block"],
            "val_note": tv_res["val_note"],
            "valuation": tv_res["valuation"],
            "track_details": tv_res["track_details"],
            "forensics": forn,
            "inst": inst_res,
            "sector_macro": sm_res,
            "weekly_tech": wt_res,
            "dossier": {},
            "collect_errors": collect_errors.get(sym, []),
        }
        results.append(rec)

    # Pillar 6: Automated NSE PDF Deep-Dossier (Top 5 forensic-clean by Phase-1 score, strict SQLite cache)
    dossiers: dict[str, dict[str, Any]] = {}
    if not args.skip_pdf_dossier:
        print("[MB-2] Running Pillar 6 PDF Deep-Dossiers on Top 5 forensic-clean candidates...")
        dossiers = pdf_dossier.run_pillar6_dossiers(conn, results, cfg, max_candidates=5, max_docs_per_sym=2)
    else:
        print("[MB-2] --skip-pdf-dossier set: skipping Pillar 6 PDF grading.")

    # Finalize 0-100 composite score, tiering & persist to mb_scores
    for rec in results:
        sym = rec["symbol"]
        doss = dossiers.get(sym) or {}
        p6 = float(doss.get("p6_score") or 0.0)
        total_score = round(rec["phase1_score"] + p6, 1)
        rec["p6_dossier"] = p6
        rec["total_score"] = total_score
        rec["dossier"] = doss
        rec["tier"] = _determine_tier(
            killed=bool(rec["kill_reasons"]),
            bubble_block=rec["bubble_block"],
            climax_flag=rec["weekly_tech"]["climax"]["climax_flag"],
            tracks_matched=rec["tracks_matched"],
            p3_forensic=rec["p3_forensic"],
            total_score=total_score,
            cfg=cfg,
        )

        db.upsert_mb_score(
            conn,
            {
                "run_date": run_date,
                "symbol": sym,
                "tracks_matched": ",".join(rec["tracks_matched"]),
                "horizon_bucket": rec["horizon_bucket"],
                "kill_switch_reason": "; ".join(rec["kill_reasons"]) if rec["kill_reasons"] else None,
                "p1_quant": rec["p1_quant"],
                "p2_inst": rec["p2_inst"],
                "p3_forensic": rec["p3_forensic"],
                "p4_val": rec["p4_val"],
                "p5_macro": rec["p5_macro"],
                "p6_dossier": p6,
                "total_score": total_score,
                "max_possible_score": 100.0,
                "tier": rec["tier"],
                "weekly_stage2_pass": rec["weekly_tech"]["weekly_stage2_pass"],
                "climax_flag": rec["weekly_tech"]["climax"]["climax_flag"],
                "rr_pe": rec["valuation"].get("rr_pe"),
                "rr_peg": rec["valuation"].get("rr_peg"),
                "rr_ev_ebitda": rec["valuation"].get("rr_ev_ebitda"),
                "summary": {
                    "val_note": rec["val_note"],
                    "soft_penalties": rec["soft_penalties"],
                    "gates_passed": rec["weekly_tech"]["gates_passed"],
                    "climax_triggers": rec["weekly_tech"]["climax"]["triggers"],
                    "exit_signal": rec["weekly_tech"]["exit_signal"],
                    "p6_docs_graded": doss.get("docs_graded", 0),
                    "p6_cache_hits": doss.get("cache_hits", 0),
                },
            },
        )
    refreshed_count = conn.execute("SELECT COUNT(*) FROM symbol_aux WHERE last_yf_refresh IS NOT NULL").fetchone()[0]
    conn.commit()
    conn.close()

    # Sort: clean ranked highest first, then rejected
    results.sort(key=lambda r: (0 if not r["kill_reasons"] and not r["bubble_block"] else 1, -r["total_score"]))

    report_path = Path(args.report_path) if args.report_path else Path(cfg["paths"]["mb_reports_dir"]) / f"{run_date}_mb_radar.md"
    _write_markdown_report(results, macro_ctx, run_date, report_path)
    print_console_table(results, report_path)

    if args.dry_run_telegram or args.send_weekly_digest:
        tg_html = mb_telegram.build_weekly_digest_html(
            run_date=run_date,
            results=results,
            macro_ctx=macro_ctx,
            refreshed_count=refreshed_count,
            liquid_total=len(universe),
        )
        if args.dry_run_telegram:
            print("=" * 64)
            print("DRY-RUN TELEGRAM WEEKLY DIGEST PAYLOAD (HTML):")
            print("=" * 64)
            print(tg_html)
            print("=" * 64)
        if args.send_weekly_digest:
            mb_telegram.send_telegram_html(tg_html, cfg["paths"]["secrets_json"])
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="WebSwinger Long-Web Multibagger & Positional Inflection Engine")
    parser.add_argument("--config", default="long_web/config/mb_config.json", help="Path to mb_config.json")
    parser.add_argument("--symbols", nargs="+", help="Explicit list of NSE symbols to evaluate")
    parser.add_argument("--batch-size", type=int, default=40, help="Daily rotating batch size")
    parser.add_argument("--force", action="store_true", help="Force refresh cached NSE/yfinance data")
    parser.add_argument("--skip-live-nse", action="store_true", help="Score strictly from existing cache")
    parser.add_argument("--skip-pdf-dossier", action="store_true", help="Skip Pillar 6 PDF/Gemini grading")
    parser.add_argument("--send-weekly-digest", action="store_true", help="Send Sunday Weekly Telegram Dossier")
    parser.add_argument("--dry-run-telegram", action="store_true", help="Print formatted Telegram digest to console")
    parser.add_argument("--report-path", default="", help="Optional output markdown report path")
    args = parser.parse_args()
    run_scanner(args)


if __name__ == "__main__":
    main()
