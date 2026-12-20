"""In-memory PDF order/catalyst reader (pypdf) and NSE event-risk/deals shield."""

from __future__ import annotations

import io
import re
import time
from datetime import date, timedelta
from typing import Any, Optional

import requests
from dateutil import parser as date_parser
from pypdf import PdfReader

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/pdf,*/*",
    "Referer": "https://www.nseindia.com/",
}

CRORE_RE = re.compile(
    r"(?:rs\.?|inr|₹)\s*\.?\s*([\d,]+(?:\.\d+)?(?:\s*[-–to]+\s*[\d,]+(?:\.\d+)?)?)\s*(?:crore|crores|cr\.?)\b",
    re.IGNORECASE,
)
LAKH_RE = re.compile(
    r"(?:rs\.?|inr|₹)\s*\.?\s*([\d,]+(?:\.\d+)?(?:\s*[-–to]+\s*[\d,]+(?:\.\d+)?)?)\s*(?:lakh|lakhs|lac|lacs)\b",
    re.IGNORECASE,
)
RAW_INR_RE = re.compile(
    r"(?:rs\.?|inr|₹)\s*\.?\s*([\d,]{7,}(?:\.\d+)?)\b",
    re.IGNORECASE,
)
USD_EUR_RE = re.compile(
    r"\b(usd|us\$|eur|euro)\s*\.?\s*([\d,]+(?:\.\d+)?(?:\s*[-–to]+\s*[\d,]+(?:\.\d+)?)?)\s*(million|mn|m|billion|bn)?\b",
    re.IGNORECASE,
)
EXECUTION_DAYS_RE = re.compile(
    r"(?:execution|completion|delivery\s+period|time\s+period\s+by\s+which)[^.]{0,40}?\b(\d+(?:\s*[-–to]+\s*\d+)?\s*(?:day|days|week|weeks))\b",
    re.IGNORECASE,
)
MONTH_YEAR_RE = re.compile(
    r"(?:within|period\s+of|executed\s+in|execution\s+(?:period|timeline|schedule)\s*(?:of|is|:)?|"
    r"completion\s+(?:period|time|schedule)\s*(?:of|is|:)?|duration\s*(?:of|:)?|over|approx\.?)?\s*"
    r"\b(\d+(?:\s*[-–to]+\s*\d+)?\s*(?:month|months|year|years))\b"
    r"|\b(FY\s?\d{2,4}(?:\s*[-–]\s*\d{2,4})?)\b",
    re.IGNORECASE,
)
MOU_LOI_RE = re.compile(
    r"\bmemorandum\s+of\s+understanding\b|\bmou\b|\bletter\s+of\s+intent\b|\bloi\b",
    re.IGNORECASE,
)
ANNEXURE_BOILERPLATE_RE = re.compile(
    r"whether\s+order\(s\)\s*/?\s*contract\(s\)\s*(?:have\s+been|is)\s+awarded\s+by\s+domestic\s*/?\s*international\s+entity"
    r"|whether\s+domestic\s+or\s+international",
    re.IGNORECASE,
)
EXPORT_CUE_RE = re.compile(
    r"\b(international\s+entity|overseas|export|foreign|usd|us\$|eur|euro)\b",
    re.IGNORECASE,
)
RESULTS_MEETING_RE = re.compile(
    r"\b(result|results|financial|quarter|unaudited|audited|q[1-4]\s*fy)\b",
    re.IGNORECASE,
)


def _normalize_pdf_text(raw_text: str) -> str:
    # Normalize common PDF ligature glyphs (e.g., Ɵ -> ti) and whitespace/newlines
    text = (raw_text or "").replace("\u019f", "ti").replace("\ufb01", "fi").replace("\ufb02", "fl")
    return re.sub(r"\s+", " ", text).strip()


def _format_crore_match(raw_val: str) -> str:
    cleaned = re.sub(r"\s+", "", raw_val.replace(",", ""))
    if any(sep in cleaned for sep in ("-", "–", "to")):
        parts = re.split(r"[-–]|to", cleaned)
        formatted = []
        for p in parts:
            if not p:
                continue
            try:
                num = float(p)
                formatted.append(f"{num:,.1f}" if num % 1 else f"{num:,.0f}")
            except ValueError:
                formatted.append(p)
        return f"Rs {'-'.join(formatted)} Cr"

    try:
        num = float(cleaned)
        return f"Rs {num:,.1f} Cr" if num < 100 and (num % 1) else f"Rs {num:,.0f} Cr" if num >= 100 else f"Rs {num:,.1f} Cr"
    except ValueError:
        return f"Rs {raw_val} Cr"


def _extract_all_values(text: str) -> list[str]:
    found: list[str] = []
    for m in CRORE_RE.finditer(text):
        val = _format_crore_match(m.group(1))
        if val not in found:
            found.append(val)

    for m_usd in USD_EUR_RE.finditer(text):
        curr = m_usd.group(1).upper()
        curr = "EUR" if curr.startswith("EUR") else "USD"
        val_str = m_usd.group(2).strip()
        unit = (m_usd.group(3) or "").strip().lower()
        if unit in ("million", "mn", "m"):
            label = f"{curr} {val_str} Mn"
        elif unit in ("billion", "bn"):
            label = f"{curr} {val_str} Bn"
        else:
            label = f"{curr} {val_str}"
        if label not in found:
            found.append(label)

    if not found:
        m_lakh = LAKH_RE.search(text)
        if m_lakh:
            try:
                num = float(m_lakh.group(1).replace(",", ""))
                found.append(f"Rs {num / 100.0:.1f} Cr" if num >= 100 else f"Rs {num:.1f} L")
            except ValueError:
                found.append(f"Rs {m_lakh.group(1)} L")

    if not found:
        m_raw = RAW_INR_RE.search(text)
        if m_raw:
            try:
                num = float(m_raw.group(1).replace(",", ""))
                if num >= 1e7:
                    found.append(f"Rs {num / 1e7:.1f} Cr")
            except ValueError:
                pass

    return found


def _extract_order_value(text: str) -> str:
    vals = _extract_all_values(text)
    return vals[0] if vals else "Value Undisclosed"


def _extract_timeline(text: str) -> Optional[str]:
    for match in MONTH_YEAR_RE.finditer(text):
        val = match.group(1) or match.group(2)
        if not val:
            continue
        cleaned = re.sub(r"\s+", " ", val).strip()
        # Ignore unrelated multi-decade lease/historical durations > 15 years
        yr_m = re.match(r"^(\d+)\s*year", cleaned, re.IGNORECASE)
        if yr_m and int(yr_m.group(1)) > 15:
            continue
        return cleaned

    m_exec = EXECUTION_DAYS_RE.search(text)
    if m_exec:
        return re.sub(r"\s+", " ", m_exec.group(1)).strip()

    return None


def _summarize_order_pdf_text(text: str) -> str:
    cleaned = _normalize_pdf_text(text)
    if len(cleaned) < 40:
        return "[SCANNED PDF — OPEN MANUALLY]"

    order_type = "[MoU / LoI]" if MOU_LOI_RE.search(cleaned) else "[Firm Order]"
    value_str = _extract_order_value(cleaned)
    timeline = _extract_timeline(cleaned)

    stripped_for_scope = ANNEXURE_BOILERPLATE_RE.sub(" ", cleaned)
    scope = "Export" if EXPORT_CUE_RE.search(stripped_for_scope) else "Domestic"

    parts = [order_type, value_str]
    if timeline:
        parts.append(timeline)
    parts.append(scope)
    return " | ".join(parts)


def _summarize_result_pdf_text(text: str) -> str:
    cleaned = _normalize_pdf_text(text)
    if len(cleaned) < 40:
        return "[SCANNED PDF — OPEN MANUALLY]"

    topics: list[str] = []
    checks = [
        (r"\bmanufacturing\s+facilit(?:y|ies)|new\s+plant|greenfield|brownfield\b", "New Facility"),
        (r"\bcapex|capital\s+expenditure|project\s+expenditure\b", "Capex"),
        (r"\bjoint\s+venture|additional\s+investment|acquisition\b", "JV / Investment"),
        (r"\bbuyback\b", "Buyback"),
        (r"\bbonus\b", "Bonus"),
        (r"\bdividend\b", "Dividend"),
        (r"\bfinancial\s+results|revenue|ebitda|profit\s+after\s+tax\b", "Results"),
        (r"\bcommercial\s+(?:production|operation)\b", "Commercial Ops"),
    ]
    for pat, label in checks:
        if re.search(pat, cleaned, re.IGNORECASE) and label not in topics:
            topics.append(label)

    vals = _extract_all_values(cleaned)[:4]
    topic_str = ", ".join(topics[:3]) if topics else "Board / Business Update"
    if vals:
        return f"[{topic_str}] " + " + ".join(vals)
    return f"[{topic_str}] Details in PDF"


def _read_pdf_first_pages(url: str, max_pages: int = 5, timeout: int = 10) -> Optional[str]:
    try:
        resp = requests.get(url, headers=BROWSER_HEADERS, timeout=timeout)
        if resp.status_code != 200 or not resp.content:
            return None
        reader = PdfReader(io.BytesIO(resp.content))
        chunks: list[str] = []
        for page in reader.pages[:max_pages]:
            chunks.append(page.extract_text() or "")
        return "\n".join(chunks)
    except Exception:
        return None


def enrich_order_pdfs(
    orders: list[dict[str, Any]],
    max_pdfs: int = 15,
    delay_seconds: float = 1.0,
) -> int:
    """Download top N order-win PDFs in-memory and attach 1-line extracted_summary."""
    fetched = 0
    for order in orders:
        if fetched >= max_pdfs:
            order.setdefault("extracted_summary", "-")
            continue

        urls = order.get("pdf_urls") or ([order["pdf_url"]] if order.get("pdf_url") else [])
        if not urls:
            order["extracted_summary"] = "-"
            continue

        if fetched > 0:
            time.sleep(delay_seconds)

        summary: Optional[str] = None
        for pdf_url in urls:
            text = _read_pdf_first_pages(pdf_url, max_pages=5, timeout=10)
            if text is not None:
                summary = _summarize_order_pdf_text(text)
                break

        order["extracted_summary"] = summary or "[PDF FETCH FAILED]"
        fetched += 1

    return fetched


def enrich_sniper_result_pdfs(
    results: list[dict[str, Any]],
    sniper_symbols: set[str],
    max_pdfs: int = 8,
    delay_seconds: float = 1.0,
) -> int:
    """Download RESULT/UPDATE PDFs in-memory for Top-8 Sniper candidates."""
    fetched = 0
    for item in results:
        if item["symbol"] not in sniper_symbols:
            continue
        if fetched >= max_pdfs:
            break

        urls = item.get("pdf_urls") or ([item["pdf_url"]] if item.get("pdf_url") else [])
        if not urls:
            continue

        if fetched > 0:
            time.sleep(delay_seconds)

        summary: Optional[str] = None
        for pdf_url in urls:
            text = _read_pdf_first_pages(pdf_url, max_pages=5, timeout=10)
            if text is not None:
                summary = _summarize_result_pdf_text(text)
                break

        item["extracted_summary"] = summary or "[PDF FETCH FAILED]"
        fetched += 1

    return fetched


def _parse_nse_date(raw: Optional[str]) -> Optional[date]:
    if not raw or str(raw).strip() in ("-", ""):
        return None
    try:
        return date_parser.parse(str(raw).strip(), dayfirst=True).date()
    except Exception:
        return None


def fetch_event_risk_shield(
    nse_client: Any,
    reference_date: Optional[date] = None,
) -> dict[str, dict[str, Any]]:
    """Fetch upcoming board meetings, corporate actions, and recent bulk/block deals."""
    today = reference_date or date.today()
    shield: dict[str, dict[str, Any]] = {}

    def _ensure(sym: str) -> dict[str, Any]:
        return shield.setdefault(
            sym,
            {
                "flags": [],
                "has_earnings_risk": False,
                "earnings_date": None,
            },
        )

    # 1. Upcoming Board Meetings (next 7 calendar days; earnings within 5 calendar days)
    try:
        meetings = nse_client.nse.board_meetings(
            index="equities",
            from_date=today,
            to_date=today + timedelta(days=7),
        ) or []
        for bm in meetings:
            sym = str(bm.get("bm_symbol") or "").strip().upper()
            if not sym:
                continue
            purpose = f"{bm.get('bm_purpose') or ''} {bm.get('bm_desc') or ''}"
            if not RESULTS_MEETING_RE.search(purpose):
                continue
            bm_dt = _parse_nse_date(bm.get("bm_date"))
            if bm_dt is None:
                continue
            delta_days = (bm_dt - today).days
            if 0 <= delta_days <= 5:
                entry = _ensure(sym)
                flag = f"[EARNINGS RISK: {bm_dt:%Y-%m-%d}]"
                if flag not in entry["flags"]:
                    entry["flags"].append(flag)
                entry["has_earnings_risk"] = True
                entry["earnings_date"] = f"{bm_dt:%Y-%m-%d}"
    except Exception:
        pass

    # 2. Upcoming Corporate Actions (next 7 calendar days)
    try:
        actions = nse_client.nse.actions(
            segment="equities",
            from_date=today,
            to_date=today + timedelta(days=7),
        ) or []
        for act in actions:
            sym = str(act.get("symbol") or "").strip().upper()
            if not sym:
                continue
            ex_dt = str(act.get("exDate") or "").strip()
            subj = str(act.get("subject") or "Action").strip()
            short_subj = subj.split("-")[0].strip()[:24]
            flag = f"[ACTION: {short_subj} {ex_dt}]"
            entry = _ensure(sym)
            if flag not in entry["flags"]:
                entry["flags"].append(flag)
    except Exception:
        pass

    # 3. Recent Bulk & Block Deals (last 5 days)
    for opt, label in (("bulk_deals", "[BULK DEAL]"), ("block_deals", "[BLOCK DEAL]")):
        try:
            deals = nse_client.nse.bulk_deals(
                opt,
                from_date=today - timedelta(days=5),
                to_date=today,
            ) or []
            for row in deals:
                sym = str(row.get("BD_SYMBOL") or "").strip().upper()
                if not sym:
                    continue
                entry = _ensure(sym)
                if label not in entry["flags"]:
                    entry["flags"].append(label)
        except Exception:
            pass

    return shield
