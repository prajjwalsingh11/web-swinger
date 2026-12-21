"""10 Forensic Accounting & Operator Kill-Switches + BFSI Exemption Branch."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

import numpy as np
import pandas as pd

HARD_SURVEILLANCE = {"GSM-I", "GSM-II", "GSM-III", "GSM-IV", "ESM-I", "ESM-II", "ASM-IBC", "LTASM-III", "LTASM-IV", "STASM-II"}
SOFT_SURVEILLANCE = {"STASM-I", "LTASM-I", "LTASM-II"}


def _listing_age_years(listing_date: Optional[str]) -> Optional[float]:
    if not listing_date:
        return None
    try:
        dt = datetime.strptime(listing_date[:10], "%Y-%m-%d")
        return max(0.0, (datetime.utcnow() - dt).days / 365.25)
    except Exception:
        return None


def _safe_num(val: Any) -> Optional[float]:
    if val is None:
        return None
    try:
        f = float(val)
        return None if (np.isnan(f) or np.isinf(f)) else f
    except Exception:
        return None


def evaluate_forensics(
    meta: dict[str, Any],
    quarterly: list[dict[str, Any]],
    annual: list[dict[str, Any]],
    shareholding: list[dict[str, Any]],
    deals: list[dict[str, Any]],
    aux: dict[str, Any],
    ohlcv_df: pd.DataFrame,
    cfg: dict[str, Any],
) -> dict[str, Any]:
    """Run all 10 forensic checks, soft penalties, and compute Pillar 3 score (max 15)."""
    fcfg = cfg.get("forensics", {})
    pen_cfg = fcfg.get("soft_penalties", {})
    is_bfsi = bool(meta.get("is_bfsi"))
    mcap_cr = _safe_num(meta.get("market_cap_cr"))
    avg_deliv_20d = _safe_num(meta.get("avg_deliv_20d"))
    stage = (meta.get("surveillance_stage") or "NONE").upper()
    listing_age_y = _listing_age_years(meta.get("listing_date"))
    is_young = listing_age_y is not None and listing_age_y < 3.0

    # Sort descending by date (newest first)
    q_desc = sorted(quarterly, key=lambda r: r.get("period_end") or "", reverse=True)
    a_desc = sorted(annual, key=lambda r: r.get("fy_end") or "", reverse=True)
    sh_desc = sorted(shareholding, key=lambda r: r.get("quarter_end") or "", reverse=True)
    a_extra = aux.get("a_extra") or {}
    q_cfo = aux.get("q_cfo") or {}
    reg30 = aux.get("reg30") or {}
    yf_info = aux.get("yf_info") or {}

    kill_reasons: list[str] = []
    soft_penalties: list[dict[str, Any]] = []
    checks: dict[str, Any] = {}
    score = 15.0

    # Helper for annual cash
    latest_a = a_desc[0] if a_desc else {}
    latest_cash = _safe_num(latest_a.get("cash_cr"))
    if latest_cash is None:
        latest_cash = _safe_num(yf_info.get("total_cash_cr"))
    latest_debt = _safe_num(latest_a.get("total_debt_cr"))
    if latest_debt is None:
        latest_debt = _safe_num(yf_info.get("total_debt_cr"))

    # ------------------------------------------------------------------
    # 1. Cash Conversion: 3Y Cum CFO / PAT (BFSI Exempt; Track B Young Exempt if improving)
    # ------------------------------------------------------------------
    cfo_pat_3y: Optional[float] = None
    if is_bfsi:
        checks["1_cfo_pat"] = "EXEMPT_BFSI"
    else:
        a3 = [r for r in a_desc[:3] if _safe_num(r.get("cfo_cr")) is not None and _safe_num(r.get("pat_cr")) is not None]
        if a3:
            sum_cfo = sum(float(r["cfo_cr"]) for r in a3)
            sum_pat = sum(float(r["pat_cr"]) for r in a3)
            if sum_pat > 0:
                cfo_pat_3y = round(sum_cfo / sum_pat, 2)
            # Check Track B exemption
            cfo_improving = False
            if len(a_desc) >= 2:
                c0 = _safe_num(a_desc[0].get("cfo_cr"))
                c1 = _safe_num(a_desc[1].get("cfo_cr"))
                if c0 is not None and c1 is not None and c0 > c1:
                    cfo_improving = True
            if not cfo_improving and len(q_cfo) >= 2:
                q_cfo_sorted = sorted(q_cfo.items(), key=lambda x: x[0], reverse=True)
                if q_cfo_sorted[0][1] > q_cfo_sorted[1][1]:
                    cfo_improving = True

            exempt_young = is_young and cfo_improving
            consec_neg_cfo_prof = (
                len(a3) >= 2
                and float(a3[0]["pat_cr"]) > 0
                and float(a3[1]["pat_cr"]) > 0
                and float(a3[0]["cfo_cr"]) < 0
                and float(a3[1]["cfo_cr"]) < 0
            )
            if not exempt_young:
                if (
                    sum_pat > float(fcfg.get("min_3y_pat_for_cfo_check_cr", 30.0))
                    and cfo_pat_3y is not None
                    and cfo_pat_3y < float(fcfg.get("min_cfo_pat_3y_hard", 0.55))
                ):
                    kill_reasons.append(f"KS1:3Y_CFO/PAT={cfo_pat_3y:.2f}<0.55")
                elif consec_neg_cfo_prof:
                    kill_reasons.append("KS1:2Y_PROFITABLE_NEG_CFO")
                elif (
                    cfo_pat_3y is not None
                    and float(fcfg.get("min_cfo_pat_3y_hard", 0.55))
                    <= cfo_pat_3y
                    < float(fcfg.get("min_cfo_pat_3y_soft", 0.70))
                ):
                    p = int(pen_cfg.get("cfo_pat_band", -4))
                    score += p
                    soft_penalties.append({"code": "CFO_PAT_BAND", "pts": p, "detail": f"3Y CFO/PAT={cfo_pat_3y:.2f}"})
            checks["1_cfo_pat"] = f"RATIO={cfo_pat_3y}" + (" (YOUNG_EXEMPT)" if exempt_young else "")
        else:
            checks["1_cfo_pat"] = "NO_DATA"

    # ------------------------------------------------------------------
    # 2. Receivables Bloat (BFSI Exempt)
    # ------------------------------------------------------------------
    debtor_days: Optional[float] = None
    rec_minus_rev: Optional[float] = None
    if is_bfsi:
        checks["2_receivables"] = "EXEMPT_BFSI"
    elif len(a_desc) >= 2:
        r0, r1 = a_desc[0], a_desc[1]
        rec0, rec1 = _safe_num(r0.get("receivables_cr")), _safe_num(r1.get("receivables_cr"))
        rev0, rev1 = _safe_num(r0.get("revenue_cr")), _safe_num(r1.get("revenue_cr"))
        if rec0 is not None and rev0 and rev0 > 0:
            debtor_days = round((rec0 / rev0) * 365.0, 1)
        if rec0 is not None and rec1 and rec1 > 0 and rev0 is not None and rev1 and rev1 > 0:
            rec_yoy = ((rec0 - rec1) / rec1) * 100.0
            rev_yoy = ((rev0 - rev1) / rev1) * 100.0
            rec_minus_rev = round(rec_yoy - rev_yoy, 1)
            if rec_minus_rev > float(fcfg.get("max_rec_minus_rev_yoy_pct", 35.0)) and (debtor_days or 0.0) > float(fcfg.get("max_debtor_days", 120.0)):
                kill_reasons.append(f"KS2:REC_REV_GAP=+{rec_minus_rev:.1f}%&DAYS={debtor_days:.0f}")
            elif rec_minus_rev > 20.0 or (debtor_days or 0.0) > 120.0:
                p = int(pen_cfg.get("wc_rec_stretch", -3))
                score += p
                soft_penalties.append({"code": "WC_REC_STRETCH", "pts": p, "detail": f"Rec-Rev={rec_minus_rev:+.1f}%, Days={debtor_days}"})
        checks["2_receivables"] = f"GAP={rec_minus_rev},DAYS={debtor_days}"
    else:
        checks["2_receivables"] = "NO_DATA"

    # ------------------------------------------------------------------
    # 3. Other Income / PBT > 35% (2 consec FYs or 2 consec Qs), unless Cash > 40% Mcap
    # ------------------------------------------------------------------
    cash_high = bool(mcap_cr and mcap_cr > 0 and latest_cash is not None and (latest_cash / mcap_cr) * 100.0 > float(fcfg.get("cash_mcap_oi_exempt_pct", 40.0)))
    oi_max_pct = float(fcfg.get("max_oi_pbt_hard_pct", 35.0))
    oi_soft_pct = float(fcfg.get("max_oi_pbt_soft_pct", 20.0))

    fy_oi_ratios: list[float] = []
    for r in a_desc[:2]:
        ae = a_extra.get(r.get("fy_end") or "") or {}
        oi = _safe_num(ae.get("other_income_cr"))
        pbt = _safe_num(ae.get("pbt_cr"))
        if oi is not None and pbt is not None and pbt > 0:
            fy_oi_ratios.append(round((oi / pbt) * 100.0, 1))

    q_oi_ratios: list[float] = []
    for r in q_desc[:4]:
        oi = _safe_num(r.get("other_income_cr"))
        pbt = _safe_num(r.get("pbt_cr"))
        if oi is not None and pbt is not None and pbt > 0:
            q_oi_ratios.append(round((oi / pbt) * 100.0, 1))

    ttm_oi_pct: Optional[float] = None
    if len(q_desc) >= 4:
        oi_ttm = sum(float(_safe_num(r.get("other_income_cr")) or 0.0) for r in q_desc[:4])
        pbt_ttm = sum(float(_safe_num(r.get("pbt_cr")) or 0.0) for r in q_desc[:4])
        if pbt_ttm > 0:
            ttm_oi_pct = round((oi_ttm / pbt_ttm) * 100.0, 1)

    if not cash_high:
        two_fy_bad = len(fy_oi_ratios) >= 2 and fy_oi_ratios[0] > oi_max_pct and fy_oi_ratios[1] > oi_max_pct
        two_q_bad = len(q_oi_ratios) >= 2 and q_oi_ratios[0] > oi_max_pct and q_oi_ratios[1] > oi_max_pct
        if two_fy_bad or two_q_bad:
            kill_reasons.append(f"KS3:HIGH_OTHER_INCOME_PBT(FY={fy_oi_ratios},Q={q_oi_ratios[:2]})")
        elif ttm_oi_pct is not None and oi_soft_pct <= ttm_oi_pct <= oi_max_pct:
            p = int(pen_cfg.get("oi_band", -3))
            score += p
            soft_penalties.append({"code": "OI_PBT_BAND", "pts": p, "detail": f"TTM OI/PBT={ttm_oi_pct:.1f}%"})
    checks["3_other_income"] = f"TTM={ttm_oi_pct}%,CASH_EXEMPT={cash_high}"

    # ------------------------------------------------------------------
    # 4. Effective Tax Rate < 12% (3Y PBT > 50 Cr) OR YoY ETR drop > 10 pp
    # ------------------------------------------------------------------
    etr_3y: Optional[float] = None
    pbt_tax_rows = []
    for r in a_desc[:3]:
        ae = a_extra.get(r.get("fy_end") or "") or {}
        pbt = _safe_num(ae.get("pbt_cr"))
        tax = _safe_num(ae.get("tax_cr"))
        if pbt is not None and tax is not None:
            pbt_tax_rows.append((r.get("fy_end"), pbt, tax))
    if pbt_tax_rows:
        sum_pbt = sum(x[1] for x in pbt_tax_rows)
        sum_tax = sum(x[2] for x in pbt_tax_rows)
        if sum_pbt > 0:
            etr_3y = round((sum_tax / sum_pbt) * 100.0, 1)
        if sum_pbt > float(fcfg.get("min_3y_pbt_for_etr_cr", 50.0)) and etr_3y is not None and etr_3y < float(fcfg.get("min_etr_3y_pct", 12.0)):
            kill_reasons.append(f"KS4:3Y_ETR={etr_3y:.1f}%<12%")
        elif len(pbt_tax_rows) >= 2 and pbt_tax_rows[0][1] > 10.0 and pbt_tax_rows[1][1] > 10.0:
            etr0 = (pbt_tax_rows[0][2] / pbt_tax_rows[0][1]) * 100.0
            etr1 = (pbt_tax_rows[1][2] / pbt_tax_rows[1][1]) * 100.0
            if (etr1 - etr0) > float(fcfg.get("max_etr_yoy_drop_pp", 10.0)) and etr0 >= 0 and etr1 <= 60:
                kill_reasons.append(f"KS4:ETR_DROP={etr1:.1f}%->{etr0:.1f}%")
    checks["4_etr"] = f"3Y_ETR={etr_3y}%"

    # ------------------------------------------------------------------
    # 5. Material Exceptional Items (>10% PBT) in >=3 of last 8 quarters
    # ------------------------------------------------------------------
    exc_hits = 0
    for r in q_desc[:8]:
        exc = abs(_safe_num(r.get("exceptional_cr")) or 0.0)
        pbt = abs(_safe_num(r.get("pbt_cr")) or 0.0)
        if pbt > 1.0 and (exc / pbt) * 100.0 > float(fcfg.get("max_exceptional_pbt_pct", 10.0)):
            exc_hits += 1
    if exc_hits >= int(fcfg.get("max_exceptional_quarters_in_8", 3)):
        kill_reasons.append(f"KS5:EXCEPTIONAL_ITEMS={exc_hits}/8Q")
    checks["5_exceptional"] = f"HITS={exc_hits}/8Q"

    # ------------------------------------------------------------------
    # 6. Promoter Pledge > 20%, QoQ Jump >= +5%, or Promoter Drop 4Q > 5%
    # ------------------------------------------------------------------
    pledge0 = _safe_num(sh_desc[0].get("pledge_pct")) if sh_desc else None
    pledge1 = _safe_num(sh_desc[1].get("pledge_pct")) if len(sh_desc) >= 2 else None
    prom0 = _safe_num(sh_desc[0].get("promoter_pct")) if sh_desc else None
    prom4 = _safe_num(sh_desc[4].get("promoter_pct")) if len(sh_desc) >= 5 else (_safe_num(sh_desc[-1].get("promoter_pct")) if len(sh_desc) >= 3 else None)

    if pledge0 is not None:
        if pledge0 > float(fcfg.get("max_pledge_hard_pct", 20.0)):
            kill_reasons.append(f"KS6:PLEDGE={pledge0:.1f}%>20%")
        elif pledge1 is not None and (pledge0 - pledge1) >= float(fcfg.get("max_pledge_qoq_jump_pp", 5.0)):
            kill_reasons.append(f"KS6:PLEDGE_JUMP=+{pledge0 - pledge1:.1f}pp")
        elif float(fcfg.get("max_pledge_soft_pct", 5.0)) <= pledge0 <= float(fcfg.get("max_pledge_hard_pct", 20.0)):
            p = int(pen_cfg.get("pledge_band", -4))
            score += p
            soft_penalties.append({"code": "PLEDGE_BAND", "pts": p, "detail": f"Pledge={pledge0:.1f}%"})

    prom_drop_4q: Optional[float] = None
    if prom0 is not None and prom4 is not None:
        prom_drop_4q = round(prom4 - prom0, 2)
        if prom_drop_4q > float(fcfg.get("max_promoter_drop_4q_pp", 5.0)):
            kill_reasons.append(f"KS6:PROM_DROP_4Q=-{prom_drop_4q:.2f}pp")
    checks["6_promoter_pledge"] = f"PLEDGE={pledge0}%,DROP4Q={prom_drop_4q}"

    # ------------------------------------------------------------------
    # 7. Dilution >25% (no ROCE exp) OR Net Debt/EBITDA >4x OR Int Cov <2x
    # ------------------------------------------------------------------
    dilution_3y: Optional[float] = None
    if len(a_desc) >= 2:
        sh_latest = _safe_num(a_desc[0].get("shares_out"))
        sh_old_idx = min(3, len(a_desc) - 1)
        sh_old = _safe_num(a_desc[sh_old_idx].get("shares_out"))
        roce_latest = _safe_num(a_desc[0].get("roce_pct"))
        roce_old = _safe_num(a_desc[sh_old_idx].get("roce_pct"))
        if sh_latest and sh_old and sh_old > 0:
            dilution_3y = round(((sh_latest - sh_old) / sh_old) * 100.0, 1)
            roce_expanded = (roce_latest is not None and roce_old is not None and roce_latest > roce_old)
            qip_repair = False
            latest_ebitda = _safe_num(latest_a.get("ebitda_cr"))
            net_debt = (latest_debt or 0.0) - (latest_cash or 0.0)
            nd_ebitda_now = (net_debt / latest_ebitda) if (latest_ebitda and latest_ebitda > 0) else None
            if reg30.get("qip_hits") and nd_ebitda_now is not None and nd_ebitda_now <= float(fcfg.get("qip_repair_net_debt_ebitda", 1.0)):
                qip_repair = True
            if dilution_3y > float(fcfg.get("max_3y_dilution_pct", 25.0)) and not roce_expanded and not qip_repair:
                kill_reasons.append(f"KS7:DILUTION_3Y=+{dilution_3y:.1f}%_NO_ROCE_EXP")

    nd_ebitda: Optional[float] = None
    int_cov: Optional[float] = None
    if is_bfsi:
        checks["7_leverage_dilution"] = f"BFSI_DEBT_EXEMPT,DIL={dilution_3y}%"
    else:
        latest_ebitda = _safe_num(latest_a.get("ebitda_cr"))
        latest_ebit = _safe_num(latest_a.get("ebit_cr"))
        ae0 = a_extra.get(latest_a.get("fy_end") or "") or {}
        latest_int = _safe_num(ae0.get("interest_cr"))
        if latest_debt is not None and latest_ebitda and latest_ebitda > 0:
            nd_ebitda = round(((latest_debt - (latest_cash or 0.0)) / latest_ebitda), 2)
            if nd_ebitda > float(fcfg.get("max_net_debt_ebitda_hard", 4.0)):
                kill_reasons.append(f"KS7:NET_DEBT/EBITDA={nd_ebitda:.2f}x>4x")
        if latest_ebit is not None and latest_int is not None and latest_int > 0.5:
            int_cov = round(latest_ebit / latest_int, 2)
            eq0 = _safe_num(latest_a.get("equity_cr"))
            de_now = (latest_debt / eq0) if (latest_debt is not None and eq0 and eq0 > 0) else 0.0
            net_cash_or_low_debt = (latest_debt or 0.0) <= (latest_cash or 0.0) or de_now <= 0.40
            if int_cov < float(fcfg.get("min_interest_coverage_hard", 2.0)):
                if is_young and net_cash_or_low_debt:
                    p = -3
                    score += p
                    soft_penalties.append({"code": "YOUNG_NEG_IC", "pts": p, "detail": f"Young scaling IC={int_cov:.2f}x, D/E={de_now:.2f}"})
                else:
                    kill_reasons.append(f"KS7:INT_COV={int_cov:.2f}x<2x")
        checks["7_leverage_dilution"] = f"ND/EB={nd_ebitda}x,IC={int_cov}x,DIL={dilution_3y}%"

    # ------------------------------------------------------------------
    # 8. Reg 30 Auditor Resignation / Forensic Audit / Fraud / CIRP-IBC
    #    (Downgrade CIRP_IBC if the newest CIRP notice records NCLAT setting aside)
    # ------------------------------------------------------------------
    red_flags = reg30.get("red_flags") or []
    ibc_flags = sorted([rf for rf in red_flags if str(rf.get("type", "")).startswith("CIRP_IBC")], key=lambda x: x.get("date") or "", reverse=True)
    non_ibc_flags = [rf for rf in red_flags if not str(rf.get("type", "")).startswith("CIRP_IBC")]
    active_red_flags = list(non_ibc_flags)
    if ibc_flags:
        if ibc_flags[0].get("type") == "CIRP_IBC_RESOLVED":
            p = -3
            score += p
            soft_penalties.append({"code": "CIRP_SET_ASIDE", "pts": p, "detail": f"Resolved {ibc_flags[0].get('date')}"})
        else:
            active_red_flags.append(ibc_flags[0])
    if active_red_flags:
        types = sorted({rf.get("type", "RED_FLAG") for rf in active_red_flags})
        kill_reasons.append(f"KS8:REG30_RED_FLAG({','.join(types)})")
    checks["8_reg30"] = f"FLAGS={len(active_red_flags)}" + (f" (RESOLVED_IBC={len(ibc_flags)})" if (ibc_flags and not any(rf.get('type')=='CIRP_IBC' for rf in active_red_flags)) else "")

    # ------------------------------------------------------------------
    # 9. Surveillance Hard Reject vs Soft Penalty
    # ------------------------------------------------------------------
    if stage in HARD_SURVEILLANCE:
        kill_reasons.append(f"KS9:SURVEILLANCE_{stage}")
    elif stage in SOFT_SURVEILLANCE:
        p = int(pen_cfg.get("mild_surveillance", -3))
        score += p
        soft_penalties.append({"code": f"SURV_{stage}", "pts": p, "detail": f"Stage {stage}"})
    checks["9_surveillance"] = stage

    # ------------------------------------------------------------------
    # 10. Operator Trap: 20D > +40% w/ Avg Deliv < 25% & Vol Spike > 4x & 0 inst deals
    # ------------------------------------------------------------------
    op_flag = False
    if ohlcv_df is not None and len(ohlcv_df) >= 25:
        c = ohlcv_df["close"]
        v = ohlcv_df["volume"]
        surge_20d = ((float(c.iloc[-1]) / float(c.iloc[-21])) - 1.0) * 100.0 if float(c.iloc[-21]) > 0 else 0.0
        vol_base = float(v.iloc[-40:-5].median()) if len(v) >= 40 else float(v.iloc[:-5].median())
        vol_max_20 = float(v.iloc[-20:].max())
        vol_spike = (vol_max_20 / vol_base) if vol_base > 0 else 1.0
        inst_deals_pos = any((_safe_num(d.get("net_inst_value_cr")) or 0.0) > 0 for d in deals)
        if (
            surge_20d > float(fcfg.get("operator_20d_surge_pct", 40.0))
            and avg_deliv_20d is not None
            and avg_deliv_20d < float(fcfg.get("operator_max_deliv_20d_pct", 25.0))
            and vol_spike > float(fcfg.get("operator_min_vol_spike", 4.0))
            and not inst_deals_pos
        ):
            op_flag = True
            kill_reasons.append(f"KS10:OPERATOR_TRAP(+{surge_20d:.1f}%,DELIV={avg_deliv_20d:.1f}%,VOL={vol_spike:.1f}x)")
        checks["10_operator"] = f"20D={surge_20d:+.1f}%,DELIV={avg_deliv_20d}%,VOL={vol_spike:.1f}x"
    else:
        checks["10_operator"] = "NO_OHLCV"

    # WAVE2_CYCLICAL_AND_PIT: Cyclical Margin-Peak Trap + Open-Market Promoter Insider Signal
    try:
        is_bfsi_local = bool((meta or {}).get("is_bfsi"))
        opms = []
        for qr in (q_rows or [])[:20]:
            rev_q = _safe_num(qr.get("revenue"))
            eb_q = _safe_num(qr.get("ebitda")) or _safe_num(qr.get("operating_profit"))
            if rev_q and rev_q > 0 and eb_q is not None:
                opms.append((eb_q / rev_q) * 100.0)
        if not is_bfsi_local and len(opms) >= 6:
            recent_opm = sum(opms[:4]) / min(4, len(opms))
            sorted_hist = sorted(opms[2:])
            med_opm = sorted_hist[len(sorted_hist) // 2]
            if med_opm > 3.0 and recent_opm > (1.5 * med_opm):
                soft_penalties.append(f"CYCLICAL_MARGIN_PEAK(OPM={recent_opm:.1f}% vs med {med_opm:.1f}%)")
                score -= 1.0
                checks["11_cyclical_peak"] = f"WARN:{recent_opm:.1f}%>{1.5*med_opm:.1f}%"
            else:
                checks["11_cyclical_peak"] = f"OK:{recent_opm:.1f}%/med{med_opm:.1f}%"
        sym_for_pit = str((meta or {}).get("symbol") or "").strip().upper()
        if sym_for_pit:
            from web_swing.bse_client import fetch_nse_pit_insider_trades
            pit_row = fetch_nse_pit_insider_trades(days=30).get(sym_for_pit)
            if pit_row:
                checks["12_pit_insider"] = f"NET={pit_row['net_cr']:+.2f}Cr"
                if pit_row["net_cr"] <= -10.0:
                    soft_penalties.append(f"PROMOTER_OPEN_MKT_SELL(Rs {pit_row['net_cr']:.1f}Cr)")
                    score -= 1.0
    except Exception:
        pass

    final_score = max(0.0, round(score, 1)) if not kill_reasons else 0.0
    return {
        "killed": bool(kill_reasons),
        "kill_reasons": kill_reasons,
        "soft_penalties": soft_penalties,
        "p3_forensic": final_score,
        "checks": checks,
        "metrics": {
            "cfo_pat_3y": cfo_pat_3y,
            "debtor_days": debtor_days,
            "rec_minus_rev_yoy": rec_minus_rev,
            "ttm_oi_pbt_pct": ttm_oi_pct,
            "etr_3y_pct": etr_3y,
            "pledge_pct": pledge0,
            "prom_drop_4q": prom_drop_4q,
            "dilution_3y_pct": dilution_3y,
            "nd_ebitda": nd_ebitda,
            "int_cov": int_cov,
            "surveillance_stage": stage,
            "operator_flag": op_flag,
        },
    }
