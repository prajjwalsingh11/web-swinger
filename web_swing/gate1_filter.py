"""Gate 1 kill-switch audit and Chartink CSV enrichment per AGENTS.md."""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any, Callable, Optional

import pandas as pd

SERIES_PRIORITY = {"EQ": 0, "BE": 1, "BZ": 2, "SM": 3, "ST": 4}
SYMBOL_COL_CANDIDATES = (
    "symbol",
    "nse code",
    "nse_code",
    "nse symbol",
    "nse_symbol",
    "stock symbol",
    "ticker",
    "code",
    "scrip",
    "company symbol",
)
SYMBOL_PATTERN = re.compile(r"^[A-Z0-9][A-Z0-9&-]{0,19}$")
ETF_SUFFIX_RE = re.compile(r"(BEES|IETF|ETF)$", re.IGNORECASE)

SURVEILLANCE_KEYWORDS = ("ESM", "GSM", "ASM", "T2T", "SUSPEND", "DELIST", "RESTRICT", "IRP", "CIRP")
EXPANSION_TRIGGER_TAGS = ("SW-BREAKOUT", "BREAKOUT", "SW-POCKET", "POCKET", "SW-MAUR", "MAUR", "SW-EP")
TRIGGER_WATCHLIST_TAGS = {
    "SW-BREAKOUT",
    "SW-POCKET",
    "SW-MAUR",
    "SW-VCP",
    "SW-NOSUPPLY",
    "SW-DARVAS",
    "SW-EP",
}
BOOSTER_TAGS = {"RSNHBP", "TIGHT3"}


def normalize_symbol(raw_symbol: Any) -> str:
    """Normalize a stock ticker symbol from Chartink or NSE inputs."""
    sym = str(raw_symbol or "").strip().upper()
    if sym.endswith(".NS") or sym.endswith(".BO"):
        sym = sym[:-3]
    return sym


def is_etf_symbol(symbol: str, etf_symbols: Optional[set[str]] = None) -> bool:
    """Return True if symbol belongs to NSE ETF list or matches common ETF ticker suffixes."""
    clean_sym = normalize_symbol(symbol)
    if not clean_sym:
        return False
    if etf_symbols and clean_sym in etf_symbols:
        return True
    return bool(ETF_SUFFIX_RE.search(clean_sym))


def build_bhavcopy_lookup(bhav_df: pd.DataFrame) -> dict[str, dict[str, Any]]:
    """Index bhavcopy rows by SYMBOL, prioritizing EQ and equity series over debt."""
    if bhav_df.empty:
        return {}

    df = bhav_df.copy()
    df["_priority"] = df["SERIES"].map(lambda s: SERIES_PRIORITY.get(str(s).upper(), 99))
    df["_turnover_sort"] = df["TURNOVER_CR"].fillna(-1.0)
    df = df.sort_values(by=["SYMBOL", "_priority", "_turnover_sort"], ascending=[True, True, False])
    df = df.drop_duplicates(subset=["SYMBOL"], keep="first")

    lookup: dict[str, dict[str, Any]] = {}
    for record in df.to_dict(orient="records"):
        sym = str(record["SYMBOL"]).strip().upper()
        lookup[sym] = record
    return lookup


def build_priceband_lookup(pb_df: pd.DataFrame) -> dict[str, dict[str, str]]:
    """Index priceband_report rows by SYMBOL (prioritizing EQ if duplicates exist)."""
    if pb_df.empty:
        return {}

    df = pb_df.copy()
    df["_priority"] = df["Series"].map(lambda s: SERIES_PRIORITY.get(str(s).upper(), 99))
    df = df.sort_values(by=["Symbol", "_priority"], ascending=[True, True])
    df = df.drop_duplicates(subset=["Symbol"], keep="first")

    lookup: dict[str, dict[str, str]] = {}
    for record in df.to_dict(orient="records"):
        sym = str(record["Symbol"]).strip().upper()
        lookup[sym] = {
            "symbol": sym,
            "series": str(record.get("Series") or "").strip().upper(),
            "band": str(record.get("Band") or "").strip(),
            "remarks": str(record.get("Remarks") or "").strip(),
        }
    return lookup


def _parse_numeric_band(band_str: Optional[str]) -> Optional[float]:
    if not band_str:
        return None
    cleaned = str(band_str).strip().replace("%", "")
    if cleaned.lower() in ("no band", "none", "-", "na", "nan"):
        return None
    try:
        val = float(cleaned)
        return val if math.isfinite(val) else None
    except ValueError:
        return None


def _is_nan(val: Any) -> bool:
    if val is None:
        return True
    try:
        return bool(pd.isna(val))
    except Exception:
        return False


def detect_symbol_column(df: pd.DataFrame) -> str:
    """Auto-detect the ticker symbol column from a Chartink CSV export."""
    if df.empty or len(df.columns) == 0:
        raise ValueError("Scan CSV has no columns.")

    cleaned_map = {str(col).strip().lower(): col for col in df.columns}
    for candidate in SYMBOL_COL_CANDIDATES:
        if candidate in cleaned_map:
            return cleaned_map[candidate]

    # Partial header match fallback (e.g., "NSE Symbol / Name")
    for lower_name, orig_col in cleaned_map.items():
        if "symbol" in lower_name or "nse" in lower_name or "ticker" in lower_name:
            return orig_col

    # Content-based fallback on first 25 non-empty rows
    best_col = None
    best_score = -1
    for col in df.columns:
        vals = [normalize_symbol(v) for v in df[col].head(25) if str(v).strip()]
        if not vals:
            continue
        score = sum(1 for v in vals if SYMBOL_PATTERN.match(v) and not v.isdigit())
        if score > best_score:
            best_score = score
            best_col = col

    if best_col is not None and best_score > 0:
        return best_col

    raise ValueError(f"Could not detect symbol column from headers: {list(df.columns)}")


def evaluate_gate1(
    symbol: str,
    scan_tag: Optional[str],
    bhav_lookup: dict[str, dict[str, Any]],
    pb_lookup: dict[str, dict[str, str]],
    quote_meta: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Apply AGENTS.md Gate 1 kill-switches to a single symbol."""
    clean_sym = normalize_symbol(symbol)
    bhav = bhav_lookup.get(clean_sym)
    pb = pb_lookup.get(clean_sym)

    reasons: list[str] = []

    close: Optional[float] = None
    turnover_cr: Optional[float] = None
    deliv_pct: Optional[float] = None
    series = "N/A"

    if bhav is None:
        reasons.append("Not in Bhavcopy")
    else:
        raw_close = bhav.get("CLOSE_PRICE")
        raw_turn = bhav.get("TURNOVER_CR")
        raw_deliv = bhav.get("DELIV_PER")
        series = str(bhav.get("SERIES") or "N/A").strip().upper()

        close = None if _is_nan(raw_close) else float(raw_close)
        turnover_cr = None if _is_nan(raw_turn) else float(raw_turn)
        deliv_pct = None if _is_nan(raw_deliv) else float(raw_deliv)

        if close is None or close < 100.0:
            c_txt = "N/A" if close is None else f"₹{close:.2f}"
            reasons.append(f"Close < ₹100 ({c_txt})")

        if turnover_cr is None or turnover_cr < 10.0:
            t_txt = "N/A" if turnover_cr is None else f"₹{turnover_cr:.2f} Cr"
            reasons.append(f"Turnover < ₹10 Cr ({t_txt})")

        if series != "EQ":
            reasons.append(f"Non-EQ / T2T Series ({series})")

    # Resolve Price Band (prefer quote metadata if available, else bulk priceband report)
    band_display = "N/A"
    if quote_meta and quote_meta.get("price_band"):
        band_display = str(quote_meta["price_band"]).strip()
    elif pb and pb.get("band"):
        band_display = str(pb["band"]).strip()

    band_num = _parse_numeric_band(band_display)
    if band_num is not None and band_num <= 5.0:
        reasons.append(f"Circuit <= 5% ({band_display}%)")

    # Surveillance / GSM / ASM / ESM / Suspended checks
    surv_flags: list[str] = []
    if pb and pb.get("remarks") and pb["remarks"] not in ("-", ""):
        surv_flags.append(pb["remarks"])
    if quote_meta:
        for note in quote_meta.get("surveillance_notes") or []:
            if note not in surv_flags:
                surv_flags.append(note)
        sec_status = str(quote_meta.get("sec_status") or "").strip()
        if sec_status and any(k in sec_status.upper() for k in SURVEILLANCE_KEYWORDS):
            if sec_status not in surv_flags:
                surv_flags.append(sec_status)
        if quote_meta.get("is_suspended") and "Suspended" not in surv_flags:
            surv_flags.append("Suspended")
        if quote_meta.get("is_delisted") and "Delisted" not in surv_flags:
            surv_flags.append("Delisted")

    if surv_flags:
        reasons.append(f"Surveillance ({', '.join(surv_flags)})")

    # Delivery % Gate:
    # - Reject < 25% on all expansion triggers (SW-BREAKOUT, SW-POCKET, SW-MAUR)
    # - Keep PASS on non-trigger scans, but flag [LOW DELIV WARNING] if < 20%
    tag_upper = (scan_tag or "").upper()
    is_expansion_trigger = any(trig in tag_upper for trig in EXPANSION_TRIGGER_TAGS)
    if is_expansion_trigger:
        if deliv_pct is None or deliv_pct < 25.0:
            d_txt = "N/A" if deliv_pct is None else f"{deliv_pct:.1f}%"
            reasons.append(f"Delivery < 25% ({d_txt})")

    passed = len(reasons) == 0
    low_deliv_warning = (not is_expansion_trigger) and (deliv_pct is not None and deliv_pct < 20.0)
    if passed:
        status = "PASS [LOW DELIV WARNING]" if low_deliv_warning else "PASS"
    else:
        status = f"REJECT ({'; '.join(reasons)})"

    industry = (quote_meta or {}).get("industry") or (quote_meta or {}).get("sector") or "Unknown"
    sector = (quote_meta or {}).get("sector") or "Unknown"

    return {
        "scan_tag": scan_tag or "-",
        "symbol": clean_sym,
        "close": close,
        "turnover_cr": turnover_cr,
        "deliv_pct": deliv_pct,
        "series": series,
        "band": band_display,
        "surveillance": ", ".join(surv_flags) if surv_flags else "-",
        "industry": industry,
        "sector": sector,
        "passed": passed,
        "low_deliv_warning": low_deliv_warning,
        "reasons": reasons,
        "gate1_status": status,
    }


def summarize_radar_sectors(scan_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Cluster passing RADAR-RS stocks by NSE industry/sector to spot 3+ leader themes."""
    buckets: dict[str, list[str]] = {}
    for row in scan_rows:
        if str(row.get("scan_tag") or "").upper() != "RADAR-RS" or not row.get("passed"):
            continue
        label = str(row.get("industry") or row.get("sector") or "Unknown").strip()
        if not label:
            label = "Unknown"
        buckets.setdefault(label, []).append(str(row["symbol"]))

    clusters = [
        {
            "industry": label,
            "count": len(symbols),
            "symbols": symbols,
            "is_hot_cluster": len(symbols) >= 3,
        }
        for label, symbols in buckets.items()
    ]
    clusters.sort(key=lambda c: (-c["count"], c["industry"]))
    return clusters


def build_confluence_shortlist(
    scan_rows: list[dict[str, Any]],
    radar_clusters: list[dict[str, Any]],
    catalyst_data: dict[str, Any],
    top_n: int = 20,
    quote_fetcher: Optional[Callable[[str, str], dict[str, Any]]] = None,
) -> list[dict[str, Any]]:
    """Score passing candidates across setups, earnings, catalysts, and RADAR-RS clusters."""
    hot_industries = {c["industry"] for c in radar_clusters if c.get("is_hot_cluster")}
    orders_map = {item["symbol"]: item for item in catalyst_data.get("orders", [])}
    results_map = {item["symbol"]: item for item in catalyst_data.get("results", [])}

    by_symbol: dict[str, list[dict[str, Any]]] = {}
    for row in scan_rows:
        by_symbol.setdefault(row["symbol"], []).append(row)

    shortlist: list[dict[str, Any]] = []
    for sym, rows in by_symbol.items():
        pass_rows = [r for r in rows if r["passed"]]
        if not pass_rows:
            continue

        passing_tags = {str(r["scan_tag"]).upper(): r["scan_tag"] for r in pass_rows}
        setup_tags = [orig for upper, orig in passing_tags.items() if upper in TRIGGER_WATCHLIST_TAGS]
        has_earnings = "SW-EARNINGS" in passing_tags
        has_radar = "RADAR-RS" in passing_tags
        has_order = sym in orders_map
        has_result = sym in results_map
        has_catalyst = has_order or has_result

        # Exclude standalone RADAR-RS / SW-EARNINGS hits with neither technical setup nor catalyst
        if not setup_tags and not has_catalyst:
            continue

        rep = next((r for r in pass_rows if r.get("industry") not in (None, "", "Unknown")), pass_rows[0])
        industry = str(rep.get("industry") or rep.get("sector") or "Unknown")
        if industry == "Unknown" and quote_fetcher is not None:
            q_meta = quote_fetcher(sym, str(rep.get("series") or "EQ"))
            industry = str(q_meta.get("industry") or q_meta.get("sector") or "Unknown")
        in_hot_sector = industry in hot_industries

        score = 0
        badges: list[str] = []

        for tag_upper, orig_tag in passing_tags.items():
            if tag_upper in TRIGGER_WATCHLIST_TAGS:
                score += 2
                badges.append(orig_tag)

        if has_earnings:
            score += 2
            badges.append("SW-EARNINGS")

        if has_catalyst:
            score += 2
            if has_order:
                badges.append("ORDER WIN")
            if has_result:
                badges.append("RESULT/UPDATE")

        if has_radar:
            score += 1
            badges.append("RADAR-RS")

        if in_hot_sector:
            score += 1
            badges.append("3+ SECTOR")

        for tag_upper, orig_tag in passing_tags.items():
            if tag_upper in BOOSTER_TAGS:
                score += 1
                badges.append(orig_tag)

        if "SW-EP" in passing_tags and not has_catalyst:
            badges.append("CATALYST-CONFIRM-REQ")

        shortlist.append(
            {
                "symbol": sym,
                "score": score,
                "tags_and_catalysts": ", ".join(badges),
                "sector": industry,
                "close": rep.get("close"),
                "turnover_cr": rep.get("turnover_cr"),
                "deliv_pct": rep.get("deliv_pct"),
                "series": rep.get("series", "EQ"),
                "band": rep.get("band", "N/A"),
                "surveillance": rep.get("surveillance", "-"),
            }
        )

    shortlist.sort(
        key=lambda x: (
            -x["score"],
            -(x["deliv_pct"] if x["deliv_pct"] is not None else -1.0),
            -(x["turnover_cr"] if x["turnover_cr"] is not None else -1.0),
            x["symbol"],
        )
    )
    return shortlist[:top_n]


def audit_chartink_scans(
    scans_dir: Path | str,
    bhav_lookup: dict[str, dict[str, Any]],
    pb_lookup: dict[str, dict[str, str]],
    quote_fetcher: Optional[Callable[[str, str], dict[str, Any]]] = None,
    etf_symbols: Optional[set[str]] = None,
    include_files: Optional[set[str]] = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Load all Chartink CSVs from scans_dir and apply Gate 1 kill-switches."""
    scans_path = Path(scans_dir)
    if not scans_path.exists():
        return [], []

    csv_files = sorted(scans_path.glob("*.csv"))
    audited_rows: list[dict[str, Any]] = []
    scan_summaries: list[dict[str, Any]] = []

    for csv_file in csv_files:
        if csv_file.name.startswith("native_scan_"):
            continue
        if include_files is not None and csv_file.name not in include_files:
            continue
        scan_tag = csv_file.stem.strip()
        try:
            df = pd.read_csv(csv_file, dtype=str, keep_default_na=False)
        except Exception as exc:
            scan_summaries.append({"scan_tag": scan_tag, "file": csv_file.name, "count": 0, "etfs_excluded": 0, "error": str(exc)})
            continue

        df.columns = [str(c).strip() for c in df.columns]
        if df.empty:
            scan_summaries.append({"scan_tag": scan_tag, "file": csv_file.name, "count": 0, "etfs_excluded": 0, "error": None})
            continue

        try:
            sym_col = detect_symbol_column(df)
        except ValueError as exc:
            scan_summaries.append({"scan_tag": scan_tag, "file": csv_file.name, "count": 0, "etfs_excluded": 0, "error": str(exc)})
            continue

        seen_symbols: set[str] = set()
        loaded_count = 0
        etfs_excluded = 0
        for raw_sym in df[sym_col]:
            sym = normalize_symbol(raw_sym)
            if not sym or sym in seen_symbols:
                continue
            seen_symbols.add(sym)

            if is_etf_symbol(sym, etf_symbols=etf_symbols):
                etfs_excluded += 1
                continue

            loaded_count += 1

            bhav = bhav_lookup.get(sym)
            series = str(bhav.get("SERIES") or "EQ").strip().upper() if bhav else "EQ"

            pre_eval = evaluate_gate1(
                symbol=sym,
                scan_tag=scan_tag,
                bhav_lookup=bhav_lookup,
                pb_lookup=pb_lookup,
                quote_meta=None,
            )

            need_quote = (
                quote_fetcher is not None
                and bhav is not None
                and pre_eval["passed"]
                and (scan_tag.upper() != "SW-EARNINGS" or sym not in pb_lookup)
            )

            if need_quote:
                quote_meta = quote_fetcher(sym, series)
                audited_rows.append(
                    evaluate_gate1(
                        symbol=sym,
                        scan_tag=scan_tag,
                        bhav_lookup=bhav_lookup,
                        pb_lookup=pb_lookup,
                        quote_meta=quote_meta,
                    )
                )
            else:
                audited_rows.append(pre_eval)

        scan_summaries.append(
            {
                "scan_tag": scan_tag,
                "file": csv_file.name,
                "count": loaded_count,
                "etfs_excluded": etfs_excluded,
                "error": None,
            }
        )

    return audited_rows, scan_summaries
