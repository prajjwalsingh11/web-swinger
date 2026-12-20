"""Corporate announcements catalyst classifier and liquidity filter."""

from __future__ import annotations

import html
import math
import re
from typing import Any, Optional

import pandas as pd
from dateutil import parser as date_parser

from .gate1_filter import normalize_symbol

NOISE_DESCS = {
    "trading window",
    "analysts/institutional investor meet/con. call updates",
    "copy of newspaper publication",
    "esop/esos/esps",
    "postal ballot",
    "shareholders meeting",
    "investor presentation",
    "clarification - financial results",
    "reply to clarification- financial results",
    "spurt in volume",
    "price movement",
    "action(s) taken or orders passed",
    "action(s) initiated or orders passed",
    "pendency of litigation(s)/dispute(s) or the outcome impacting the company",
    "corporate insolvency resolution process",
    "resignation",
    "resignation of director/kmp/smp",
    "appointment",
    "change in director(s)",
    "change in management",
    "change in auditors",
    "cessation",
    "certificate under sebi (depositories and participants) regulations, 2018",
    "statement of deviation(s) or variation(s)",
    "loss of share certificates",
    "issue of duplicate share certificate",
}

NOISE_TEXT_PATTERNS = (
    r"\btrading window\b",
    r"\bloss of share\b",
    r"\bduplicate share\b",
    r"\bpostal ballot\b",
    r"\banalyst(?:s)?\s*(?:meet|call|interaction)\b",
    r"\binvestor\s*(?:meet|presentation|grievance)\b",
    r"\bschedule of\s*(?:meet|analyst|investor)\b",
    r"\bnewspaper\s*publication\b",
    r"\besop\b|\besos\b|\besps\b|\bemployee\s+stock\s+option\b",
    r"\binvestor\s*grievance\b|\bgrievance\s*redressal\b",
    r"\breconciliation of share capital\b",
    r"\bclarification\s*(?:on|regarding)?\s*financial results\b",
    r"\bexchange\s+(?:had\s+)?sought\s+clarification\b",
    r"\bobserved\s+that\s+the\s+financial\s+results\b",
    r"\bin order to ensure\b",
)

REGULATORY_OR_FINANCE_NOISE = (
    r"\bgst\b",
    r"\bcgst\b",
    r"\bsgst\b",
    r"\bigst\b",
    r"\bincome\s*tax\b",
    r"\btax\s*authority\b",
    r"\bcustoms\b",
    r"\bexcise\b",
    r"\bnclt\b",
    r"\btribunal\b",
    r"\bshow\s*cause\b",
    r"\badjudication\b",
    r"\bpenalty\b",
    r"\bfine\s+imposed\b",
    r"\blitigation\b",
    r"\bcourt\s+order\b",
    r"\bloan\s+agreement\b",
    r"\bcredit\s+facilit(?:y|ies)\b",
    r"\bfacility\s+agreement\b",
    r"\bpledge\b",
    r"\bshareholders\s+agreement\b",
)

ORDER_DESCS = {
    "bagging/receiving of orders/contracts",
    "awarding of order(s)/contract(s)",
}

ORDER_PATTERNS = (
    r"\bwork\s+order(?:s)?\b",
    r"\bletter\s+of\s+award\b",
    r"\bloa\b",
    r"\bbagged\b",
    r"\bawarded\b",
    r"\bepc\b",
    r"\bsupply\s+agreement\b",
    r"\bpurchase\s+order(?:s)?\b",
    r"\bpower\s+purchase\s+agreement\b",
    r"\bservice\s+order(?:s)?\b",
    r"\breceipt\s+of\s+(?:an?\s+)?order(?:s)?\b",
    r"\breceived\s+(?:an?\s+)?(?:new\s+)?order(?:s)?\b",
    r"\bnew\s+order(?:s)?\b",
    r"\border(?:s)?\s+(?:worth|valued|amounting|from)\b",
    r"\bcontract(?:s)?\s+(?:worth|valued|amounting|awarded|for)\b",
    r"\bexecution\s+of\s+(?:a\s+)?contract\b",
)

RESULTS_DESCS = {
    "financial results",
    "outcome of board meeting",
    "commencement of commercial production/operations",
}

RESULTS_PATTERNS = (
    r"\bfinancial\s+results\b",
    r"\boutcome\s+of\s+board\s+meeting\b",
    r"\bmonthly\s+sales\b",
    r"\bbusiness\s+update\b",
    r"\boperational\s+update\b",
    r"\bproduction\b",
    r"\bcommissioning\b",
    r"\bcommercial\s+(?:production|operation)\b",
    r"\bcapex\b",
    r"\bcapacity\s+expansion\b",
    r"\bquarterly\s+results\b",
)

MOU_PATTERN = re.compile(r"\bmou\b|\bmemorandum\b", re.IGNORECASE)


def _matches_any(text: str, patterns: tuple[str, ...]) -> bool:
    return any(re.search(pat, text, re.IGNORECASE) for pat in patterns)


def _is_nan(val: Any) -> bool:
    if val is None:
        return True
    try:
        return bool(pd.isna(val))
    except Exception:
        return False


def classify_announcement(ann: dict[str, Any]) -> tuple[Optional[str], bool, bool]:
    """Classify a single NSE announcement into ('ORDERS' | 'RESULTS' | None, is_mou, is_upgrade)."""
    desc = str(ann.get("desc") or "").strip()
    body = str(ann.get("attchmntText") or "").strip()
    desc_lower = desc.lower()
    combined = f"{desc} {body}".strip()
    combined_lower = combined.lower()

    # Special handling for Credit Rating: keep only upgrades
    if desc_lower == "credit rating" or "credit rating" in desc_lower:
        if re.search(r"\bupgrade[ds]?\b", combined_lower):
            return "RESULTS", False, True
        return None, False, False

    if desc_lower in NOISE_DESCS:
        return None, False, False

    if _matches_any(combined_lower, NOISE_TEXT_PATTERNS):
        return None, False, False

    is_mou = bool(MOU_PATTERN.search(combined))

    # Category 1: Orders / Contracts
    if desc_lower in ORDER_DESCS:
        return "ORDERS", is_mou, False

    if not _matches_any(combined_lower, REGULATORY_OR_FINANCE_NOISE):
        if _matches_any(combined_lower, ORDER_PATTERNS):
            return "ORDERS", is_mou, False

    # Category 2: Financial Results / Business Updates / Capex / Production
    if desc_lower in RESULTS_DESCS or _matches_any(combined_lower, RESULTS_PATTERNS):
        return "RESULTS", is_mou, False

    return None, False, False


def _extract_event_date(ann: dict[str, Any]) -> str:
    """Extract YYYY-MM-DD filing date for same-day catalyst deduplication."""
    sort_dt = str(ann.get("sort_date") or "").strip()
    if len(sort_dt) >= 10 and sort_dt[4] == "-" and sort_dt[7] == "-":
        return sort_dt[:10]
    an_dt = str(ann.get("an_dt") or "").strip()
    if an_dt:
        try:
            return date_parser.parse(an_dt, dayfirst=True).strftime("%Y-%m-%d")
        except Exception:
            pass
    return an_dt[:10]


def _headline_richness_score(headline: str, desc: str) -> tuple[int, int]:
    """Rank descriptive press-release/detail headlines above generic NSE boilerplate."""
    lower = headline.lower()
    is_generic = (
        lower.endswith("has informed the exchange about bagging/receiving of orders/contracts")
        or lower.endswith("has informed the exchange about awarding of order(s)/contract(s)")
        or bool(re.search(r"outcome of board meeting held on [a-z]+ \d{1,2}, \d{4}\.?$", lower))
    )
    non_generic_score = 0 if is_generic else 1
    # Prefer press-release / detailed summaries over pure boilerplate
    return (non_generic_score, len(headline))


def filter_catalysts(
    announcements: list[dict[str, Any]],
    bhav_lookup: dict[str, dict[str, Any]],
    pb_lookup: dict[str, dict[str, str]],
    min_close: float = 100.0,
    min_turnover_cr: float = 5.0,
    tier1_turnover_cr: float = 10.0,
) -> dict[str, Any]:
    """Filter corporate announcements into liquid ORDERS and RESULTS/UPDATES buckets."""
    merged_entries: dict[tuple[str, str, str], dict[str, Any]] = {}

    stats = {
        "total_scanned": len(announcements),
        "noise_or_other": 0,
        "dropped_illiquid": 0,
        "duplicates_merged": 0,
        "orders_kept": 0,
        "results_kept": 0,
    }

    for ann in announcements:
        category, is_mou, is_upgrade = classify_announcement(ann)
        if category is None:
            stats["noise_or_other"] += 1
            continue

        symbol = normalize_symbol(ann.get("symbol"))
        if not symbol:
            stats["noise_or_other"] += 1
            continue

        bhav = bhav_lookup.get(symbol)
        if bhav is None:
            stats["dropped_illiquid"] += 1
            continue

        raw_close = bhav.get("CLOSE_PRICE")
        raw_turn = bhav.get("TURNOVER_CR")
        raw_deliv = bhav.get("DELIV_PER")
        series = str(bhav.get("SERIES") or "N/A").strip().upper()

        close = None if _is_nan(raw_close) else float(raw_close)
        turnover_cr = None if _is_nan(raw_turn) else float(raw_turn)
        deliv_pct = None if _is_nan(raw_deliv) else float(raw_deliv)

        if close is None or close < min_close or turnover_cr is None or turnover_cr < min_turnover_cr:
            stats["dropped_illiquid"] += 1
            continue

        desc = html.unescape(str(ann.get("desc") or "")).strip()
        att_text = html.unescape(str(ann.get("attchmntText") or "")).strip()
        att_file = str(ann.get("attchmntFile") or "").strip()
        ann_dt = str(ann.get("an_dt") or ann.get("sort_date") or "").strip()
        event_date = _extract_event_date(ann)

        # Build concise single-line headline for markdown tables
        headline = att_text if att_text else desc
        headline = re.sub(r"\s+", " ", headline).strip()
        if desc and desc.lower() not in headline.lower():
            headline = f"{desc}: {headline}"
        if is_mou and not headline.startswith("[MoU WARNING]"):
            headline = f"[MoU WARNING] {headline}"
        if is_upgrade and not headline.startswith("[CREDIT UPGRADE]"):
            headline = f"[CREDIT UPGRADE] {headline}"

        dedup_key = (symbol, category)
        richness = _headline_richness_score(headline, desc)

        if dedup_key in merged_entries:
            existing = merged_entries[dedup_key]
            stats["duplicates_merged"] += 1
            if att_file and att_file not in existing["pdf_urls"]:
                existing["pdf_urls"].append(att_file)
                if not existing["pdf_url"]:
                    existing["pdf_url"] = att_file
            if is_mou and not existing["is_mou"]:
                existing["is_mou"] = True
                if not existing["headline"].startswith("[MoU WARNING]"):
                    existing["headline"] = f"[MoU WARNING] {existing['headline']}"
            if richness > existing["_richness"]:
                updated_headline = headline
                if existing["is_mou"] and not updated_headline.startswith("[MoU WARNING]"):
                    updated_headline = f"[MoU WARNING] {updated_headline}"
                existing["headline"] = updated_headline
                existing["desc"] = desc
                existing["_richness"] = richness
            continue

        pb = pb_lookup.get(symbol) or {}
        band = pb.get("band") or "N/A"
        remarks = pb.get("remarks") or "-"

        tier = "Tier-1 Liquid" if turnover_cr >= tier1_turnover_cr else "Tier-2 (5-10Cr)"
        flags: list[str] = []
        if series != "EQ":
            flags.append(series)
        if remarks and remarks != "-":
            flags.append(remarks)
        try:
            if band not in ("N/A", "No Band", "-") and math.isfinite(float(band)) and float(band) <= 5.0:
                flags.append(f"{band}% Band")
        except ValueError:
            pass

        merged_entries[dedup_key] = {
            "symbol": symbol,
            "company": str(ann.get("sm_name") or "").strip(),
            "category": category,
            "tier": tier,
            "is_tier1": turnover_cr >= tier1_turnover_cr,
            "is_mou": is_mou,
            "ann_dt": ann_dt,
            "event_date": event_date,
            "desc": desc,
            "headline": headline,
            "pdf_url": att_file,
            "pdf_urls": [att_file] if att_file else [],
            "close": close,
            "turnover_cr": turnover_cr,
            "deliv_pct": deliv_pct,
            "series": series,
            "band": band,
            "flags": ", ".join(flags) if flags else "-",
            "_richness": richness,
        }

    orders: list[dict[str, Any]] = []
    results: list[dict[str, Any]] = []
    for entry in merged_entries.values():
        entry.pop("_richness", None)
        if entry["category"] == "ORDERS":
            orders.append(entry)
            stats["orders_kept"] += 1
        else:
            results.append(entry)
            stats["results_kept"] += 1

    # Sort Tier-1 Liquid & highest turnover first
    orders.sort(key=lambda x: (not x["is_tier1"], -(x["turnover_cr"] or 0.0), x["symbol"]))
    results.sort(key=lambda x: (not x["is_tier1"], -(x["turnover_cr"] or 0.0), x["symbol"]))

    return {
        "orders": orders,
        "results": results,
        "stats": stats,
    }
