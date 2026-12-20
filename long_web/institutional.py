"""Pillar 2: Smart-Money Footprint, HFT Bulk-Deal Netter & MSCI/Nifty Passive Filter."""

from __future__ import annotations

import json
from collections import defaultdict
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


def filter_hft_bulk_deals(deals: list[dict[str, Any]], min_imbalance: float = 0.25) -> dict[str, Any]:
    """Discard any (Symbol, Date, Client) row where abs(Buy-Sell)/(Buy+Sell) < min_imbalance."""
    grouped: dict[tuple[str, str, str], dict[str, float]] = defaultdict(lambda: {"buy": 0.0, "sell": 0.0})
    raw_count = 0
    for d in deals:
        raw_count += 1
        sym = str(d.get("symbol") or "").upper()
        dt = str(d.get("event_date") or "")
        detail = d.get("detail")
        if not isinstance(detail, dict):
            try:
                detail = json.loads(d.get("detail_json") or "{}")
            except Exception:
                detail = {}
        client = str(detail.get("client") or "UNKNOWN").upper()
        side = str(detail.get("side") or "").upper()
        val_cr = _sf(detail.get("value_cr"))
        if val_cr is None:
            val_cr = abs(_sf(d.get("net_inst_value_cr")) or 0.0)
        if side == "BUY":
            grouped[(sym, dt, client)]["buy"] += val_cr
        elif side == "SELL":
            grouped[(sym, dt, client)]["sell"] += val_cr

    clean_net_cr = 0.0
    kept_rows = 0
    discarded_hft = 0
    clean_clients: list[dict[str, Any]] = []
    for (sym, dt, client), agg in grouped.items():
        buy, sell = agg["buy"], agg["sell"]
        total = buy + sell
        if total <= 0:
            continue
        imbalance = abs(buy - sell) / total
        if imbalance < min_imbalance:
            discarded_hft += 1
            continue
        net = buy - sell
        clean_net_cr += net
        kept_rows += 1
        clean_clients.append({"date": dt, "client": client, "net_cr": round(net, 2), "imbalance": round(imbalance, 2)})

    return {
        "raw_count": raw_count,
        "kept_count": kept_rows,
        "discarded_hft": discarded_hft,
        "clean_net_cr": round(clean_net_cr, 2),
        "clean_deals": sorted(clean_clients, key=lambda x: abs(x["net_cr"]), reverse=True)[:8],
    }


def _detect_passive_rebalance_spike(
    ohlcv_df: Optional[pd.DataFrame], passive_months: list[int]
) -> bool:
    """Detect abnormal volume spike in final 2 sessions of Feb/May/Aug/Nov."""
    if ohlcv_df is None or len(ohlcv_df) < 30:
        return False
    tail = ohlcv_df.tail(140)
    med_vol = float(tail["volume"].median())
    if med_vol <= 0:
        return False
    # Check each month present in tail
    for (yr, mo), grp in tail.groupby([tail.index.year, tail.index.month]):
        if mo not in passive_months or len(grp) < 5:
            continue
        last2 = grp.tail(2)
        if (last2["volume"] >= 2.5 * med_vol).any():
            return True
    return False


def evaluate_institutional(
    shareholding: list[dict[str, Any]],
    deals: list[dict[str, Any]],
    aux: dict[str, Any],
    ohlcv_df: Optional[pd.DataFrame],
    cfg: dict[str, Any],
) -> dict[str, Any]:
    """Compute Pillar 2 Smart-Money Score (max 20) with de-noising rules."""
    icfg = cfg.get("institutional", {})
    max_score = float(icfg.get("max_pillar2_score", 20))
    marquee_kws = [k.upper() for k in icfg.get("marquee_dii_keywords", [])]
    passive_months = icfg.get("passive_index_months", [2, 5, 8, 11])
    reg30 = aux.get("reg30") or {}

    sh_desc = sorted(shareholding, key=lambda r: r.get("quarter_end") or "", reverse=True)
    score = 0.0
    notes: list[str] = []

    fii0 = _sf(sh_desc[0].get("fii_pct")) if sh_desc else 0.0
    dii0 = _sf(sh_desc[0].get("dii_pct")) if sh_desc else 0.0
    mf0 = _sf(sh_desc[0].get("mf_pct")) if sh_desc else 0.0
    prom0 = _sf(sh_desc[0].get("promoter_pct")) if sh_desc else 0.0
    ret0 = _sf(sh_desc[0].get("retail_pct")) if sh_desc else None

    fii0 = fii0 or 0.0
    dii0 = dii0 or 0.0
    mf0 = mf0 or 0.0
    prom0 = prom0 or 0.0

    fii1 = _sf(sh_desc[1].get("fii_pct")) or 0.0 if len(sh_desc) >= 2 else fii0
    dii1 = _sf(sh_desc[1].get("dii_pct")) or 0.0 if len(sh_desc) >= 2 else dii0
    mf1 = _sf(sh_desc[1].get("mf_pct")) or 0.0 if len(sh_desc) >= 2 else mf0
    ret2 = _sf(sh_desc[2].get("retail_pct")) if len(sh_desc) >= 3 else (_sf(sh_desc[-1].get("retail_pct")) if len(sh_desc) >= 2 else None)

    inst0 = fii0 + dii0
    inst1 = fii1 + dii1
    inst_1q_delta = round(inst0 - inst1, 2)
    fii_1q_delta = round(fii0 - fii1, 2)
    mf_1q_delta = round(mf0 - mf1, 2)

    inst4 = ((_sf(sh_desc[4].get("fii_pct")) or 0.0) + (_sf(sh_desc[4].get("dii_pct")) or 0.0)) if len(sh_desc) >= 5 else None
    inst_4q_delta = round(inst0 - inst4, 2) if inst4 is not None else None

    # 2Q rising streak check
    streak_2q = False
    if len(sh_desc) >= 3:
        inst2 = (_sf(sh_desc[2].get("fii_pct")) or 0.0) + (_sf(sh_desc[2].get("dii_pct")) or 0.0)
        streak_2q = inst0 > inst1 and inst1 >= inst2 - 0.05

    # Passive MSCI/Nifty filter
    passive_spike = _detect_passive_rebalance_spike(ohlcv_df, passive_months)
    passive_discounted = bool(passive_spike and fii_1q_delta > 0.3 and mf_1q_delta < 0.50)

    # 1. Active FII+DII delta (+6)
    fii_dii_pts = 0.0
    if len(sh_desc) >= 2 and (inst_1q_delta >= 1.0 or (inst_4q_delta is not None and inst_4q_delta >= 3.0 and streak_2q)):
        fii_dii_pts = 6.0
        if passive_discounted:
            # Discount FII component by 50% when passive rebalance spike without concurrent MF buying
            fii_share = max(0.0, min(1.0, fii_1q_delta / max(inst_1q_delta, 0.1))) if inst_1q_delta > 0 else 0.5
            fii_dii_pts = round(6.0 * (1.0 - 0.5 * fii_share), 1)
            notes.append(f"PASSIVE_FILTER_50%_DISC(FII_1Q={fii_1q_delta:+.2f}%)")
        else:
            notes.append(f"FII+DII_ACCUM(1Q={inst_1q_delta:+.2f}%,4Q={inst_4q_delta})")
    elif len(sh_desc) >= 2 and inst_1q_delta >= 0.4:
        fii_dii_pts = 3.0
        notes.append(f"MILD_INST_ADD(1Q={inst_1q_delta:+.2f}%)")
    score += fii_dii_pts

    # 2. Retail Contraction (+4): Retail_Pct_2Q <= -1%
    retail_2q_delta = round(ret0 - ret2, 2) if (ret0 is not None and ret2 is not None) else None
    if retail_2q_delta is not None and retail_2q_delta <= -1.0:
        score += 4.0
        notes.append(f"RETAIL_CONTRACTION({retail_2q_delta:+.2f}%)")
    elif retail_2q_delta is not None and retail_2q_delta <= -0.4:
        score += 2.0
        notes.append(f"RETAIL_EASING({retail_2q_delta:+.2f}%)")

    # 3. Marquee MF/DII Entry (+4)
    def _parse_marquee(row: dict[str, Any]) -> list[dict[str, Any]]:
        raw = row.get("marquee_entries_json")
        if not raw:
            return []
        try:
            data = json.loads(raw) if isinstance(raw, str) else raw
            return data if isinstance(data, list) else []
        except Exception:
            return []

    mq_now = _parse_marquee(sh_desc[0]) if sh_desc else []
    mq_prev_names = {str(x.get("name") or "").upper() for r in sh_desc[1:3] for x in _parse_marquee(r)}
    marquee_hits: list[str] = []
    for h in mq_now:
        nm = str(h.get("name") or "").upper()
        if any(kw in nm for kw in marquee_kws):
            marquee_hits.append(f"{h.get('name')} ({h.get('pct')}%)")
    new_marquee = [h for h in mq_now if str(h.get("name") or "").upper() not in mq_prev_names and any(kw in str(h.get("name") or "").upper() for kw in marquee_kws)]
    if new_marquee or marquee_hits:
        score += 4.0 if new_marquee else 2.5
        notes.append(f"MARQUEE_HOLDERS({len(marquee_hits)},NEW={len(new_marquee)})")

    # 4. Promoter Open-Market Buying (+3)
    if reg30.get("promoter_buy_hits"):
        score += 3.0
        notes.append(f"PROM_BUY({len(reg30['promoter_buy_hits'])})")

    # 5. Clean Pref/Warrants (+3)
    if reg30.get("pref_hits"):
        score += 3.0
        notes.append(f"PREF_WARRANT({len(reg30['pref_hits'])})")

    # 6. Net Bulk/Block Deal accumulation (+2 bonus) with HFT netter
    deal_audit = filter_hft_bulk_deals(deals, float(icfg.get("hft_min_imbalance_ratio", 0.25)))
    if deal_audit["clean_net_cr"] > 5.0:
        score += 2.0
        notes.append(f"NET_DEALS(+{deal_audit['clean_net_cr']:.1f}Cr)")

    # Cap at 20 and apply Institutional Saturation Cap
    score = min(max_score, score)
    total_locked_pct = round(prom0 + fii0 + dii0, 2)
    saturated = total_locked_pct > float(icfg.get("saturation_cap_pct", 88.0))
    if saturated:
        cap_val = float(icfg.get("saturation_max_score", 10))
        if score > cap_val:
            score = cap_val
        notes.append(f"SATURATION_CAP({total_locked_pct:.1f}%>88%)")

    return {
        "p2_inst": round(score, 1),
        "inst_pct": round(inst0, 2),
        "fii_pct": round(fii0, 2),
        "dii_pct": round(dii0, 2),
        "mf_pct": round(mf0, 2),
        "promoter_pct": round(prom0, 2),
        "retail_pct": ret0,
        "inst_1q_delta": inst_1q_delta,
        "inst_4q_delta": inst_4q_delta,
        "retail_2q_delta": retail_2q_delta,
        "total_locked_pct": total_locked_pct,
        "saturated": saturated,
        "passive_discounted": passive_discounted,
        "marquee_holders": marquee_hits[:5],
        "deals_audit": deal_audit,
        "notes": notes,
    }
