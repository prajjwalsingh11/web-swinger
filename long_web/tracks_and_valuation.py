"""4-Track Classifier (A/B/C/D) + Run-Rate Valuation & Blow-Off Bubble Ceilings."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

import numpy as np
import pandas as pd


def _sf(val: Any) -> Optional[float]:
    if val is None:
        return None
    try:
        f = float(val)
        return None if (np.isnan(f) or np.isinf(f)) else f
    except Exception:
        return None


def _yoy_pct(cur: Optional[float], prev: Optional[float]) -> Optional[float]:
    if cur is None or prev is None or prev <= 0:
        return None
    return ((cur - prev) / prev) * 100.0


def _qoq_pct(cur: Optional[float], prev: Optional[float]) -> Optional[float]:
    if cur is None or prev is None or prev <= 0:
        return None
    return ((cur - prev) / prev) * 100.0


def _cagr_pct(end_val: Optional[float], start_val: Optional[float], years: float) -> Optional[float]:
    if end_val is None or start_val is None or start_val <= 0 or end_val <= 0 or years <= 0:
        return None
    return (((end_val / start_val) ** (1.0 / years)) - 1.0) * 100.0


def _match_yoy_quarter(q_desc: list[dict[str, Any]], idx: int) -> Optional[dict[str, Any]]:
    """Find the quarter roughly 1 year (330-400 days) before q_desc[idx]."""
    if idx >= len(q_desc):
        return None
    target_str = q_desc[idx].get("period_end")
    if not target_str:
        return None
    try:
        tdt = datetime.strptime(target_str[:10], "%Y-%m-%d")
    except Exception:
        return None
    for q in q_desc[idx + 1 :]:
        ps = q.get("period_end")
        if not ps:
            continue
        try:
            qdt = datetime.strptime(ps[:10], "%Y-%m-%d")
        except Exception:
            continue
        diff = (tdt - qdt).days
        if 330 <= diff <= 400:
            return q
    # Fallback positional offset if clean consecutive quarters exist
    if idx + 4 < len(q_desc):
        return q_desc[idx + 4]
    return None


def _core_pat(row: dict[str, Any], tax_rate: float) -> Optional[float]:
    cp = _sf(row.get("core_pat_cr"))
    if cp is not None:
        return cp
    pat = _sf(row.get("pat_cr"))
    pbt = _sf(row.get("pbt_cr"))
    oi = _sf(row.get("other_income_cr")) or 0.0
    ebit = _sf(row.get("ebit_cr"))
    interest = _sf(row.get("interest_cr")) or 0.0
    if pbt is not None and pbt > 0 and oi > 0.15 * pbt and ebit is not None:
        return (ebit - interest) * (1.0 - tax_rate)
    return pat


def _listing_age_months(listing_date: Optional[str]) -> Optional[float]:
    if not listing_date:
        return None
    try:
        dt = datetime.strptime(listing_date[:10], "%Y-%m-%d")
        return max(0.0, (datetime.utcnow() - dt).days / 30.4375)
    except Exception:
        return None


def evaluate_tracks_and_valuation(
    meta: dict[str, Any],
    quarterly: list[dict[str, Any]],
    annual: list[dict[str, Any]],
    shareholding: list[dict[str, Any]],
    aux: dict[str, Any],
    ohlcv_df: pd.DataFrame,
    cfg: dict[str, Any],
) -> dict[str, Any]:
    """Classify Tracks A/B/C/D, compute Pillar 1 (max 30) and Pillar 4 Valuation (max 10)."""
    tax_rate = float(cfg.get("core_tax_rate", 0.2517))
    tcfg = cfg.get("tracks", {})
    vcfg = cfg.get("valuation", {})
    is_bfsi = bool(meta.get("is_bfsi"))
    mcap_cr = _sf(meta.get("market_cap_cr"))
    yf_info = aux.get("yf_info") or {}
    a_extra = aux.get("a_extra") or {}
    q_extra = aux.get("q_extra") or {}
    q_cfo = aux.get("q_cfo") or {}
    reg30 = aux.get("reg30") or {}

    q_desc = sorted(quarterly, key=lambda r: r.get("period_end") or "", reverse=True)
    a_desc = sorted(annual, key=lambda r: r.get("fy_end") or "", reverse=True)
    sh_desc = sorted(shareholding, key=lambda r: r.get("quarter_end") or "", reverse=True)

    # Enrich core_pat & YoY metrics for q0..q3
    q0 = q_desc[0] if len(q_desc) >= 1 else None
    q1 = q_desc[1] if len(q_desc) >= 2 else None
    q2 = q_desc[2] if len(q_desc) >= 3 else None
    q0_yoy = _match_yoy_quarter(q_desc, 0) if q0 else None
    q1_yoy = _match_yoy_quarter(q_desc, 1) if q1 else None

    rev_q0_yoy = _yoy_pct(_sf(q0.get("revenue_cr")), _sf(q0_yoy.get("revenue_cr"))) if (q0 and q0_yoy) else None
    rev_q1_yoy = _yoy_pct(_sf(q1.get("revenue_cr")), _sf(q1_yoy.get("revenue_cr"))) if (q1 and q1_yoy) else None
    ebitda_q0_yoy = _yoy_pct(_sf(q0.get("ebitda_cr")), _sf(q0_yoy.get("ebitda_cr"))) if (q0 and q0_yoy) else None

    cp0 = _core_pat(q0, tax_rate) if q0 else None
    cp1 = _core_pat(q1, tax_rate) if q1 else None
    cp0_yoy_base = _core_pat(q0_yoy, tax_rate) if q0_yoy else None
    cp1_yoy_base = _core_pat(q1_yoy, tax_rate) if q1_yoy else None
    cp0_yoy = _yoy_pct(cp0, cp0_yoy_base)
    cp1_yoy = _yoy_pct(cp1, cp1_yoy_base)

    opm0 = _sf(q0.get("opm_pct")) if q0 else None
    opm1 = _sf(q1.get("opm_pct")) if q1 else None
    opm0_yoy_base = _sf(q0_yoy.get("opm_pct")) if q0_yoy else None
    opm1_yoy_base = _sf(q1_yoy.get("opm_pct")) if q1_yoy else None

    opm_yoy_bps = ((opm0 - opm0_yoy_base) * 100.0) if (opm0 is not None and opm0_yoy_base is not None) else None
    opm_qoq_bps = ((opm0 - opm1) * 100.0) if (opm0 is not None and opm1 is not None) else None
    opm1_yoy_bps = ((opm1 - opm1_yoy_base) * 100.0) if (opm1 is not None and opm1_yoy_base is not None) else None

    opm_2q_vs_4q_bps = None
    if len(q_desc) >= 6:
        recent2 = [_sf(r.get("opm_pct")) for r in q_desc[:2] if _sf(r.get("opm_pct")) is not None]
        prior4 = [_sf(r.get("opm_pct")) for r in q_desc[2:6] if _sf(r.get("opm_pct")) is not None]
        if recent2 and prior4:
            opm_2q_vs_4q_bps = (float(np.mean(recent2)) - float(np.mean(prior4))) * 100.0

    # Annual TTM / historical aggregates
    latest_a = a_desc[0] if a_desc else {}
    prev_a = a_desc[1] if len(a_desc) >= 2 else {}
    ttm_rev = sum(_sf(r.get("revenue_cr")) or 0.0 for r in q_desc[:4]) if len(q_desc) >= 4 else _sf(latest_a.get("revenue_cr"))
    ttm_pat = sum(_sf(r.get("pat_cr")) or 0.0 for r in q_desc[:4]) if len(q_desc) >= 4 else _sf(latest_a.get("pat_cr"))
    ttm_core_pat = sum(_core_pat(r, tax_rate) or 0.0 for r in q_desc[:4]) if len(q_desc) >= 4 else _sf(latest_a.get("pat_cr"))
    ttm_ebitda = sum(_sf(r.get("ebitda_cr")) or 0.0 for r in q_desc[:4]) if len(q_desc) >= 4 else _sf(latest_a.get("ebitda_cr"))

    debt = _sf(latest_a.get("total_debt_cr"))
    if debt is None:
        debt = _sf(yf_info.get("total_debt_cr")) or 0.0
    cash = _sf(latest_a.get("cash_cr"))
    if cash is None:
        cash = _sf(yf_info.get("total_cash_cr")) or 0.0
    ev_cr = _sf(yf_info.get("enterprise_value_cr"))
    if ev_cr is None and mcap_cr is not None:
        ev_cr = mcap_cr + debt - cash

    # Operating Leverage Ratio
    olr: Optional[float] = None
    if cp0_yoy is not None and rev_q0_yoy is not None and rev_q0_yoy > 0:
        olr = round(cp0_yoy / rev_q0_yoy, 2)

    tracks_matched: list[str] = []
    track_scores: dict[str, float] = {}
    track_details: dict[str, Any] = {}

    # ------------------------------------------------------------------
    # TRACK A: 6–18M Earnings / Margin Inflection
    # ------------------------------------------------------------------
    ta = tcfg.get("track_a", {})
    cond_opm = (
        (opm_yoy_bps is not None and opm_yoy_bps >= float(ta.get("opm_yoy_bps", 300)) and (opm_qoq_bps or 0) >= float(ta.get("opm_qoq_bps", 50)))
        or (opm_2q_vs_4q_bps is not None and opm_2q_vs_4q_bps >= float(ta.get("opm_2q_vs_4q_bps", 350)))
    )
    turnaround = (
        cp0 is not None
        and cp0 >= float(ta.get("turnaround_pat_cr", 15.0))
        and (cp0_yoy_base is not None and cp0_yoy_base <= 0)
    )
    pat_2q_strong = (
        cp0_yoy is not None
        and cp0_yoy >= float(ta.get("core_pat_yoy_pct", 35.0))
        and (cp1_yoy is None or cp1_yoy >= float(ta.get("core_pat_yoy_pct", 35.0)))
    )
    seq_mom = (cp0 is not None and cp1 is not None and cp0 >= cp1 * 0.98)
    cond_pat = (pat_2q_strong or turnaround) and (seq_mom or turnaround)
    cond_rev_a = rev_q0_yoy is not None and rev_q0_yoy >= float(ta.get("rev_yoy_pct", 15.0))
    cond_olr = turnaround or (olr is not None and olr >= float(ta.get("min_olr", 1.5)))

    if cond_opm and cond_pat and cond_rev_a and cond_olr:
        tracks_matched.append("A")
        sc = 22.0
        if opm_yoy_bps and opm_yoy_bps >= 500:
            sc += 3.0
        if cp0_yoy and cp0_yoy >= 60:
            sc += 3.0
        if rev_q0_yoy and rev_q0_yoy >= 25:
            sc += 2.0
        track_scores["A"] = min(30.0, sc)
    track_details["A"] = {
        "opm_yoy_bps": round(opm_yoy_bps, 0) if opm_yoy_bps is not None else None,
        "opm_qoq_bps": round(opm_qoq_bps, 0) if opm_qoq_bps is not None else None,
        "opm_2q_vs_4q_bps": round(opm_2q_vs_4q_bps, 0) if opm_2q_vs_4q_bps is not None else None,
        "core_pat_q0_yoy": round(cp0_yoy, 1) if cp0_yoy is not None else None,
        "core_pat_q1_yoy": round(cp1_yoy, 1) if cp1_yoy is not None else None,
        "rev_q0_yoy": round(rev_q0_yoy, 1) if rev_q0_yoy is not None else None,
        "olr": olr,
        "turnaround": turnaround,
        "passed": "A" in tracks_matched,
    }

    # ------------------------------------------------------------------
    # TRACK B: 6–18M Young Growth / Institutional Discovery
    # ------------------------------------------------------------------
    tb = tcfg.get("track_b", {})
    age_months = _listing_age_months(meta.get("listing_date"))
    trading_days = len(ohlcv_df) if ohlcv_df is not None else 0
    is_young_age = (
        trading_days >= int(tb.get("min_trading_days", 30))
        and age_months is not None
        and age_months <= float(tb.get("max_listing_months", 36))
    )
    ann_rev_yoy = _yoy_pct(_sf(latest_a.get("revenue_cr")), _sf(prev_a.get("revenue_cr"))) if prev_a else None
    cond_rev_b = (
        (rev_q0_yoy is not None and rev_q0_yoy >= float(tb.get("rev_2q_yoy_pct", 30.0)) and (rev_q1_yoy is None or rev_q1_yoy >= float(tb.get("rev_2q_yoy_pct", 30.0))))
        or (ann_rev_yoy is not None and ann_rev_yoy >= float(tb.get("rev_ttm_yoy_pct", 35.0)))
    )
    qoq_pos_cnt = 0
    for i in range(min(3, len(q_desc) - 1)):
        c_r, p_r = _sf(q_desc[i].get("revenue_cr")), _sf(q_desc[i + 1].get("revenue_cr"))
        if c_r is not None and p_r is not None and c_r > p_r:
            qoq_pos_cnt += 1
    cond_qoq_b = qoq_pos_cnt >= 2 if len(q_desc) >= 4 else (qoq_pos_cnt >= 1)

    gm_pct = (q_extra.get(q0.get("period_end") or "") or {}).get("gross_margin_pct") if q0 else None
    cfo_improving = False
    if len(a_desc) >= 2 and _sf(a_desc[0].get("cfo_cr")) is not None and _sf(a_desc[1].get("cfo_cr")) is not None:
        cfo_improving = float(a_desc[0]["cfo_cr"]) > float(a_desc[1]["cfo_cr"])
    elif len(q_cfo) >= 2:
        qs = sorted(q_cfo.items(), key=lambda x: x[0], reverse=True)
        cfo_improving = qs[0][1] > qs[1][1]

    pos_expanding_ebitda = (
        (_sf(q0.get("ebitda_cr")) or -1) > 0
        and (opm_yoy_bps is None or opm_yoy_bps >= float(tb.get("ebitda_margin_expand_bps", 150)))
    ) if q0 else False
    unit_econ = (
        opm_yoy_bps is not None and opm_yoy_bps >= float(tb.get("unit_econ_expand_bps", 500))
        and (opm1_yoy_bps is None or opm1_yoy_bps >= float(tb.get("unit_econ_expand_bps", 500)))
        and (gm_pct is None or gm_pct >= float(tb.get("min_gross_margin_pct", 20.0)))
        and cfo_improving
    )
    cond_econ_b = pos_expanding_ebitda or unit_econ

    inst0 = ((_sf(sh_desc[0].get("fii_pct")) or 0.0) + (_sf(sh_desc[0].get("dii_pct")) or 0.0)) if sh_desc else (_sf(yf_info.get("held_inst_pct")) or 0.0)
    inst1 = ((_sf(sh_desc[1].get("fii_pct")) or 0.0) + (_sf(sh_desc[1].get("dii_pct")) or 0.0)) if len(sh_desc) >= 2 else inst0
    inst_qoq_bps = (inst0 - inst1) * 100.0
    mf0 = _sf(sh_desc[0].get("mf_pct")) if sh_desc else None
    mf1 = _sf(sh_desc[1].get("mf_pct")) if len(sh_desc) >= 2 else None
    mf_qoq_bps = ((mf0 - mf1) * 100.0) if (mf0 is not None and mf1 is not None) else 0.0
    cond_inst_b = (
        inst0 >= float(tb.get("min_inst_pct", 15.0))
        and (
            len(sh_desc) < 2
            or inst_qoq_bps >= float(tb.get("min_inst_qoq_bps", 100))
            or mf_qoq_bps >= 50.0
        )
    )

    if is_young_age and cond_rev_b and cond_qoq_b and cond_econ_b and cond_inst_b:
        tracks_matched.append("B")
        sc = 23.0
        if (rev_q0_yoy or ann_rev_yoy or 0) >= 45:
            sc += 3.0
        if inst0 >= 25:
            sc += 2.0
        if opm_yoy_bps and opm_yoy_bps >= 300:
            sc += 2.0
        track_scores["B"] = min(30.0, sc)
    track_details["B"] = {
        "age_months": round(age_months, 1) if age_months is not None else None,
        "rev_q0_yoy": round(rev_q0_yoy, 1) if rev_q0_yoy is not None else None,
        "ann_rev_yoy": round(ann_rev_yoy, 1) if ann_rev_yoy is not None else None,
        "qoq_pos_cnt": qoq_pos_cnt,
        "opm_yoy_bps": round(opm_yoy_bps, 0) if opm_yoy_bps is not None else None,
        "gross_margin_pct": gm_pct,
        "cfo_improving": cfo_improving,
        "inst_pct": round(inst0, 2),
        "inst_qoq_bps": round(inst_qoq_bps, 0),
        "mf_qoq_bps": round(mf_qoq_bps, 0),
        "unit_econ_inflection": unit_econ,
        "passed": "B" in tracks_matched,
    }

    # ------------------------------------------------------------------
    # TRACK C: 6–18M Capex / Order Book / Tailwind
    # ------------------------------------------------------------------
    tc = tcfg.get("track_c", {})
    gb0 = _sf((a_extra.get(latest_a.get("fy_end") or "") or {}).get("gross_block_cr")) or _sf(latest_a.get("net_block_cr"))
    gb1 = _sf((a_extra.get(prev_a.get("fy_end") or "") or {}).get("gross_block_cr")) or _sf(prev_a.get("net_block_cr"))
    nb0 = _sf(latest_a.get("net_block_cr"))
    nb1 = _sf(prev_a.get("net_block_cr"))
    cwip0 = _sf(latest_a.get("cwip_cr")) or 0.0
    cwip1 = _sf(prev_a.get("cwip_cr")) or 0.0
    capex0 = abs(_sf(latest_a.get("capex_cr")) or 0.0)
    orders_6m = _sf(reg30.get("order_wins_6m_cr")) or 0.0
    order_rev_pct = (orders_6m / ttm_rev) * 100.0 if (ttm_rev and ttm_rev > 0) else 0.0

    gb_yoy = _yoy_pct(gb0, gb1)
    prior_cwip_ratio = (cwip1 / nb1) if (nb1 and nb1 > 0) else 0.0
    fwd_capex_ratio = ((cwip0 + capex0) / nb0) if (nb0 and nb0 > 0) else 0.0

    capex_trigger_1 = gb_yoy is not None and gb_yoy >= float(tc.get("gross_block_yoy_pct", 20.0)) and prior_cwip_ratio >= float(tc.get("prior_cwip_net_block_ratio", 0.15))
    capex_trigger_2 = fwd_capex_ratio >= float(tc.get("cwip_capex_net_block_ratio", 0.25)) and (rev_q0_yoy is not None and rev_q0_yoy >= float(tc.get("rev_yoy_pct", 20.0)))
    order_trigger = order_rev_pct >= float(tc.get("order_win_6m_ttm_rev_pct", 35.0))

    ann_ebitda = (ttm_ebitda if (ttm_ebitda and ttm_ebitda > 0) else _sf(latest_a.get("ebitda_cr")))
    nd_ann_ebitda = ((debt - cash) / ann_ebitda) if (ann_ebitda and ann_ebitda > 0) else None
    debt_ok_c = is_bfsi or nd_ann_ebitda is None or nd_ann_ebitda <= float(tc.get("max_net_debt_ann_ebitda", 2.5))
    rev_ok_c = rev_q0_yoy is not None and rev_q0_yoy >= float(tc.get("rev_yoy_pct", 20.0))
    eb_ok_c = ebitda_q0_yoy is not None and ebitda_q0_yoy >= float(tc.get("ebitda_yoy_pct", 25.0))

    if (capex_trigger_1 or capex_trigger_2 or order_trigger) and rev_ok_c and eb_ok_c and debt_ok_c:
        tracks_matched.append("C")
        sc = 22.0
        if order_trigger:
            sc += 3.0
        if gb_yoy and gb_yoy >= 30:
            sc += 2.0
        if rev_q0_yoy and rev_q0_yoy >= 30:
            sc += 3.0
        track_scores["C"] = min(30.0, sc)
    track_details["C"] = {
        "gb_yoy_pct": round(gb_yoy, 1) if gb_yoy is not None else None,
        "prior_cwip_nb": round(prior_cwip_ratio, 2),
        "cwip_capex_nb": round(fwd_capex_ratio, 2),
        "orders_6m_cr": orders_6m,
        "order_rev_pct": round(order_rev_pct, 1),
        "rev_q0_yoy": round(rev_q0_yoy, 1) if rev_q0_yoy is not None else None,
        "ebitda_q0_yoy": round(ebitda_q0_yoy, 1) if ebitda_q0_yoy is not None else None,
        "nd_ann_ebitda": round(nd_ann_ebitda, 2) if nd_ann_ebitda is not None else None,
        "passed": "C" in tracks_matched,
    }

    # ------------------------------------------------------------------
    # TRACK D: 3–5Y Core QGLP Compounder
    # ------------------------------------------------------------------
    td = tcfg.get("track_d", {})
    roces = [_sf(r.get("roce_pct")) for r in a_desc[:5] if _sf(r.get("roce_pct")) is not None]
    roes = [_sf(r.get("roe_pct")) for r in a_desc[:5] if _sf(r.get("roe_pct")) is not None]
    roas = [_sf(r.get("roa_pct")) for r in a_desc[:5] if _sf(r.get("roa_pct")) is not None]
    avg_roce = float(np.mean(roces)) if roces else None
    latest_roce = roces[0] if roces else None
    roce_non_declining = (len(roces) >= 2 and roces[0] >= roces[1] - 1.5) if len(roces) >= 2 else True
    avg_roe = float(np.mean(roes)) if roes else None
    avg_roa = float(np.mean(roas)) if roas else None

    yrs = max(1, min(len(a_desc) - 1, 3)) if len(a_desc) >= 2 else 0
    rev_cagr_3y = _cagr_pct(_sf(a_desc[0].get("revenue_cr")), _sf(a_desc[yrs].get("revenue_cr")), yrs) if yrs >= 2 else None
    pat_cagr_3y = _cagr_pct(_sf(a_desc[0].get("pat_cr")), _sf(a_desc[yrs].get("pat_cr")), yrs) if yrs >= 2 else None

    a3 = [r for r in a_desc[:3] if _sf(r.get("cfo_cr")) is not None and _sf(r.get("pat_cr")) is not None]
    cfo_pat_3y = (sum(float(r["cfo_cr"]) for r in a3) / sum(float(r["pat_cr"]) for r in a3)) if (a3 and sum(float(r["pat_cr"]) for r in a3) > 0) else None
    eq0 = _sf(latest_a.get("equity_cr"))
    de_ratio = (debt / eq0) if (eq0 and eq0 > 0) else None
    int0 = _sf((a_extra.get(latest_a.get("fy_end") or "") or {}).get("interest_cr"))
    ebit0 = _sf(latest_a.get("ebit_cr"))
    int_cov = (ebit0 / int0) if (ebit0 is not None and int0 is not None and int0 > 0.1) else 99.0

    if is_bfsi:
        eff_ok = (avg_roe is not None and avg_roe >= float(td.get("bfsi_min_roe_pct", 15.0)) and avg_roa is not None and avg_roa >= float(td.get("bfsi_min_roa_pct", 1.5)))
        bs_ok = True
    else:
        eff_ok = (avg_roce is not None and avg_roce >= float(td.get("min_avg_roce_pct", 20.0)) and latest_roce is not None and latest_roce >= float(td.get("min_latest_roce_pct", 18.0)) and roce_non_declining)
        bs_ok = (
            (cfo_pat_3y is None or cfo_pat_3y >= float(td.get("min_cfo_pat_3y", 0.80)))
            and (de_ratio is None or de_ratio <= float(td.get("max_de", 0.40)))
            and int_cov >= float(td.get("min_interest_coverage", 8.0))
        )
    growth_ok_d = (rev_cagr_3y is not None and rev_cagr_3y >= float(td.get("min_rev_cagr_pct", 15.0)) and pat_cagr_3y is not None and pat_cagr_3y >= float(td.get("min_pat_cagr_pct", 18.0)))

    if eff_ok and growth_ok_d and bs_ok:
        tracks_matched.append("D")
        sc = 23.0
        if (avg_roce or 0) >= 28 or (avg_roe or 0) >= 22:
            sc += 3.0
        if (pat_cagr_3y or 0) >= 28:
            sc += 2.0
        if cfo_pat_3y and cfo_pat_3y >= 1.0:
            sc += 2.0
        track_scores["D"] = min(30.0, sc)
    track_details["D"] = {
        "avg_roce": round(avg_roce, 1) if avg_roce is not None else None,
        "latest_roce": round(latest_roce, 1) if latest_roce is not None else None,
        "avg_roe": round(avg_roe, 1) if avg_roe is not None else None,
        "avg_roa": round(avg_roa, 2) if avg_roa is not None else None,
        "rev_cagr_3y": round(rev_cagr_3y, 1) if rev_cagr_3y is not None else None,
        "pat_cagr_3y": round(pat_cagr_3y, 1) if pat_cagr_3y is not None else None,
        "cfo_pat_3y": round(cfo_pat_3y, 2) if cfo_pat_3y is not None else None,
        "de_ratio": round(de_ratio, 2) if de_ratio is not None else None,
        "int_cov": round(int_cov, 1) if int_cov < 90 else None,
        "passed": "D" in tracks_matched,
    }

    # Pillar 1 Quant Score (Max 30) + Track A+C synergy bonus (+3, capped at 30)
    if tracks_matched:
        p1_quant = max(track_scores.values())
        if "A" in tracks_matched and "C" in tracks_matched:
            p1_quant = min(30.0, p1_quant + 3.0)
    else:
        # Partial credit for near-misses so reports are informative
        near = 0.0
        if rev_q0_yoy is not None and rev_q0_yoy >= 15:
            near += 4.0
        if cp0_yoy is not None and cp0_yoy >= 20:
            near += 4.0
        if opm_yoy_bps is not None and opm_yoy_bps >= 150:
            near += 3.0
        if avg_roce is not None and avg_roce >= 15:
            near += 3.0
        p1_quant = min(14.0, near)

    # Horizon Bucket
    if any(t in tracks_matched for t in ("A", "B", "C")) and "D" in tracks_matched:
        horizon_bucket = "DUAL (6-18M + 3-5Y)"
    elif any(t in tracks_matched for t in ("A", "B", "C")):
        horizon_bucket = "6-18M"
    elif "D" in tracks_matched:
        horizon_bucket = "3-5Y"
    else:
        horizon_bucket = "UNMATCHED"

    # ------------------------------------------------------------------
    # Valuation Engine (Pillar 4, Max 10)
    # ------------------------------------------------------------------
    q4_share = 0.0
    if len(q_desc) >= 4:
        q4_candidates = [r for r in q_desc[:4] if str(r.get("period_end") or "")[5:7] == "03"]
        if q4_candidates and ttm_rev and ttm_rev > 0:
            q4_share = ((_sf(q4_candidates[0].get("revenue_cr")) or 0.0) / ttm_rev) * 100.0
    is_q4_seasonal = q4_share > float(vcfg.get("q4_seasonality_share_pct", 35.0))

    rr_pat: Optional[float] = None
    rr_rev: Optional[float] = None
    rr_ebitda: Optional[float] = None
    if cp0 is not None and cp1 is not None:
        raw_rr_pat = 2.0 * (cp0 + cp1)
        if is_q4_seasonal and ttm_core_pat and ttm_core_pat > 0:
            rr_pat = 0.5 * raw_rr_pat + 0.5 * ttm_core_pat
        else:
            rr_pat = raw_rr_pat
    if q0 and q1 and _sf(q0.get("revenue_cr")) is not None and _sf(q1.get("revenue_cr")) is not None:
        raw_rr_rev = 2.0 * (float(q0["revenue_cr"]) + float(q1["revenue_cr"]))
        rr_rev = (0.5 * raw_rr_rev + 0.5 * (ttm_rev or raw_rr_rev)) if is_q4_seasonal else raw_rr_rev
    if q0 and q1 and _sf(q0.get("ebitda_cr")) is not None and _sf(q1.get("ebitda_cr")) is not None:
        raw_rr_eb = 2.0 * (float(q0["ebitda_cr"]) + float(q1["ebitda_cr"]))
        rr_ebitda = (0.5 * raw_rr_eb + 0.5 * (ttm_ebitda or raw_rr_eb)) if is_q4_seasonal else raw_rr_eb

    rr_pe = round(mcap_cr / rr_pat, 2) if (mcap_cr and rr_pat and rr_pat > 0) else None
    ttm_pe = round(mcap_cr / ttm_pat, 2) if (mcap_cr and ttm_pat and ttm_pat > 0) else _sf(yf_info.get("trailing_pe"))
    rr_ev_ebitda = round(ev_cr / rr_ebitda, 2) if (ev_cr and rr_ebitda and rr_ebitda > 0) else None
    ev_rr_sales = round(ev_cr / rr_rev, 2) if (ev_cr and rr_rev and rr_rev > 0) else None

    # Forward growth proxy capped at 60%
    g_candidates = [g for g in (cp0_yoy, cp1_yoy, rev_q0_yoy, pat_cagr_3y) if g is not None and g > 0]
    g_fwd = min(float(vcfg.get("peg_growth_cap_pct", 60.0)), float(np.median(g_candidates))) if g_candidates else None
    rr_peg = round(rr_pe / g_fwd, 2) if (rr_pe and g_fwd and g_fwd > 0) else None
    fwd_pe = _sf(yf_info.get("forward_pe"))
    fwd_peg = round(fwd_pe / g_fwd, 2) if (fwd_pe and g_fwd and g_fwd > 0) else rr_peg
    rule_of_scale = round((rev_q0_yoy or 0.0) + (opm0 or 0.0), 1) if (rev_q0_yoy is not None or opm0 is not None) else None

    # Deceleration check for Track D
    rev_2q_decel = (rev_q0_yoy is not None and rev_q1_yoy is not None and rev_q0_yoy < rev_q1_yoy)

    # Track-adjusted valuation grading
    bubble_block = False
    val_note = "NO_TRACK"
    p4_val = 0.0

    # Pick primary track for valuation gate
    primary_track = tracks_matched[0] if tracks_matched else ("B" if (age_months is not None and age_months <= 36) else "A")

    if primary_track == "A":
        va = vcfg["track_a"]
        if (rr_pe is not None and rr_pe > va["bubble_rr_pe"]) or (
            ttm_pe is not None and ttm_pe > va["bubble_ttm_pe"] and (rr_pe or 0) > va["bubble_ttm_confirm_rr_pe"]
        ):
            bubble_block = True
            p4_val = 0.0
            val_note = f"BUBBLE_A(RR_PE={rr_pe},TTM_PE={ttm_pe})"
        elif rr_pe is not None and (rr_pe <= va["sweet_pe_max"] or (rr_peg is not None and rr_peg <= va["sweet_peg_max"])):
            p4_val = 10.0
            val_note = f"SWEET_A(RR_PE={rr_pe},PEG={rr_peg})"
        elif rr_pe is not None and (rr_pe <= va["accept_pe_max"] or (rr_peg is not None and rr_peg <= va["accept_peg_max"])):
            p4_val = 6.5
            val_note = f"ACCEPT_A(RR_PE={rr_pe},PEG={rr_peg})"
        elif rr_pe is not None:
            p4_val = 3.0
            val_note = f"RICH_A(RR_PE={rr_pe})"
    elif primary_track == "B":
        vb = vcfg["track_b"]
        if ev_rr_sales is not None and ev_rr_sales > vb["bubble_ev_sales"]:
            bubble_block = True
            p4_val = 0.0
            val_note = f"BUBBLE_B(EV/S={ev_rr_sales}x)"
        elif ev_rr_sales is not None and ev_rr_sales <= vb["sweet_ev_sales_max"]:
            p4_val = 10.0
            val_note = f"SWEET_B(EV/S={ev_rr_sales}x,RoS={rule_of_scale})"
        elif ev_rr_sales is not None and ev_rr_sales <= vb["accept_ev_sales_max"]:
            p4_val = 6.5
            val_note = f"ACCEPT_B(EV/S={ev_rr_sales}x,RoS={rule_of_scale})"
        elif ev_rr_sales is not None:
            p4_val = 3.0
            val_note = f"RICH_B(EV/S={ev_rr_sales}x)"
    elif primary_track == "C":
        vc = vcfg["track_c"]
        if rr_ev_ebitda is not None and rr_ev_ebitda > vc["bubble_ev_ebitda"]:
            bubble_block = True
            p4_val = 0.0
            val_note = f"BUBBLE_C(EV/EB={rr_ev_ebitda}x)"
        elif rr_ev_ebitda is not None and rr_ev_ebitda <= vc["sweet_ev_ebitda_max"]:
            p4_val = 10.0
            val_note = f"SWEET_C(EV/EB={rr_ev_ebitda}x)"
        elif rr_ev_ebitda is not None and rr_ev_ebitda <= vc["accept_ev_ebitda_max"]:
            p4_val = 6.5
            val_note = f"ACCEPT_C(EV/EB={rr_ev_ebitda}x)"
        elif rr_ev_ebitda is not None:
            p4_val = 3.0
            val_note = f"RICH_C(EV/EB={rr_ev_ebitda}x)"
    elif primary_track == "D":
        vd = vcfg["track_d"]
        if (
            (ttm_pe is not None and ttm_pe > vd["bubble_ttm_pe"])
            or (fwd_peg is not None and fwd_peg > vd["bubble_fwd_peg"])
            or (ttm_pe is not None and ttm_pe > vd["decel_ttm_pe"] and rev_2q_decel)
        ):
            bubble_block = True
            p4_val = 0.0
            val_note = f"BUBBLE_D(TTM_PE={ttm_pe},FPEG={fwd_peg})"
        elif ttm_pe is not None and (ttm_pe <= vd["sweet_pe_max"] or (fwd_peg is not None and fwd_peg <= vd["sweet_peg_max"])):
            p4_val = 10.0
            val_note = f"SWEET_D(TTM_PE={ttm_pe},FPEG={fwd_peg})"
        elif ttm_pe is not None and (ttm_pe <= vd["accept_pe_max"] or (fwd_peg is not None and fwd_peg <= vd["accept_peg_max"])):
            p4_val = 6.5
            val_note = f"ACCEPT_D(TTM_PE={ttm_pe},FPEG={fwd_peg})"
        elif ttm_pe is not None:
            p4_val = 3.0
            val_note = f"RICH_D(TTM_PE={ttm_pe})"

    return {
        "tracks_matched": tracks_matched,
        "horizon_bucket": horizon_bucket,
        "primary_track": primary_track,
        "p1_quant": round(p1_quant, 1),
        "p4_val": round(p4_val, 1),
        "bubble_block": bubble_block,
        "val_note": val_note,
        "track_details": track_details,
        "valuation": {
            "rr_pat_cr": round(rr_pat, 2) if rr_pat is not None else None,
            "rr_pe": rr_pe,
            "ttm_pe": ttm_pe,
            "fwd_pe": round(fwd_pe, 2) if fwd_pe is not None else None,
            "rr_peg": rr_peg,
            "fwd_peg": fwd_peg,
            "rr_ev_ebitda": rr_ev_ebitda,
            "ev_rr_sales": ev_rr_sales,
            "rule_of_scale": rule_of_scale,
            "q4_seasonal_blend": is_q4_seasonal,
            "g_fwd_pct": round(g_fwd, 1) if g_fwd is not None else None,
        },
    }
