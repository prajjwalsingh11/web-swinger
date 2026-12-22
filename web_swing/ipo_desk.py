"""Sprint 3A+: Mainboard IPO Intelligence, Auto-Enrichment, Expected Gains Chart, Opt-In Allotment & 09:45 IEP Engine."""
from __future__ import annotations

import argparse
import html
import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from typing import Any, Optional

import requests

from web_swing.bse_client import BSE_HEADERS, to_yf_ticker
from web_swing.notifier import load_secrets

ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_IPO_DB = ROOT_DIR / "data/ipo_tracker.db"
DEFAULT_CHART_DIR = ROOT_DIR / "data/charts/ipo"
DEFAULT_IPO_SOURCES = ROOT_DIR / "config/ipo_sources.json"
IST = timezone(timedelta(hours=5, minutes=30))

NSE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nseindia.com/market-data/all-upcoming-issues-ipo",
}

QIB_NAME_RE = re.compile(
    r"\b([A-Z][A-Za-z0-9&\.\-\s]{2,35}?(?:Mutual Fund|Asset Management|MF|FII|Capital|Investments?|Life Insurance|Insurance|Pension|Sovereign|Securities|Goldman Sachs|Morgan Stanley|BlackRock|Vanguard|Fidelity|Nomura|Abu Dhabi|GIC|ICICI Prudential|HDFC|SBI|Nippon|Axis|Kotak|DSP|Mirae|Quant|Parag Parikh))\b"
)


def init_ipo_db(db_path: Path = DEFAULT_IPO_DB) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS ipos (
            ipo_key TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            symbol TEXT DEFAULT '',
            segment TEXT DEFAULT 'MAINBOARD',
            status TEXT DEFAULT 'UPCOMING',
            price_low REAL DEFAULT 0,
            price_high REAL DEFAULT 0,
            open_date TEXT DEFAULT '',
            close_date TEXT DEFAULT '',
            listing_date TEXT DEFAULT '',
            qib_sub REAL DEFAULT 0,
            nii_sub REAL DEFAULT 0,
            retail_sub REAL DEFAULT 0,
            total_sub REAL DEFAULT 0,
            expected_gain_rs REAL DEFAULT 0,
            expected_gain_pct REAL DEFAULT 0,
            expected_gains_fetched INTEGER DEFAULT 0,
            anchor_qibs_json TEXT DEFAULT '[]',
            fundamentals_json TEXT DEFAULT '{}',
            allotted INTEGER DEFAULT 0,
            allot_qty INTEGER DEFAULT 0,
            allot_price REAL DEFAULT 0,
            updated_at TEXT DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS expected_gains_history (
            ipo_key TEXT NOT NULL,
            record_date TEXT NOT NULL,
            gain_rs REAL NOT NULL,
            gain_pct REAL NOT NULL,
            qib_sub REAL DEFAULT 0,
            PRIMARY KEY (ipo_key, record_date)
        );
        """
    )
    # Safe migration for existing ipo_tracker.db
    cols = {r[1] for r in conn.execute("PRAGMA table_info(ipos)").fetchall()}
    if "expected_gains_fetched" not in cols:
        conn.execute("ALTER TABLE ipos ADD COLUMN expected_gains_fetched INTEGER DEFAULT 0")
    conn.commit()
    return conn


EXCLUDED_IPO_TERMS_RE = re.compile(r"\b(INVIT|REIT|NCD|BOND|BONDS|SME|DEBT)\b", re.IGNORECASE)


def is_excluded_ipo_issue(series_or_type: str, name: str) -> bool:
    """Return True if an issue is an InvIT, REIT, NCD, Bond, Debt, or SME issue (by series/type OR name)."""
    series_u = str(series_or_type or "").upper()
    name_u = str(name or "").upper()
    if any(k in series_u for k in ("SME", "DEBT", "NCD", "BOND", "INVIT", "REIT")):
        return True
    return bool(EXCLUDED_IPO_TERMS_RE.search(f"{series_u} {name_u}"))


def _slug_key(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", (name or "").lower()).strip("_")
    return s[:48] or "unknown_ipo"


def _parse_float(val: Any) -> float:
    if val is None:
        return 0.0
    m = re.search(r"-?\d+(?:\.\d+)?", str(val).replace(",", ""))
    return float(m.group(0)) if m else 0.0


def _parse_price_band(raw: str) -> tuple[float, float]:
    nums = [float(x.replace(",", "")) for x in re.findall(r"\d+(?:,\d+)*(?:\.\d+)?", str(raw or ""))]
    if len(nums) >= 2:
        return min(nums[0], nums[1]), max(nums[0], nums[1])
    if len(nums) == 1:
        return nums[0], nums[0]
    return 0.0, 0.0


def _parse_nse_date_iso(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s or s == "-":
        return ""
    for fmt in ("%d-%b-%Y", "%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%b %d, %Y"):
        try:
            return datetime.strptime(s[:11].strip(), fmt).strftime("%Y-%m-%d")
        except Exception:
            continue
    return s[:10]


def _extract_anchor_qibs_from_pdf(pdf_url: str, max_pages: int = 6) -> list[str]:
    if not pdf_url or not pdf_url.lower().endswith(".pdf"):
        return []
    try:
        from pypdf import PdfReader
        resp = requests.get(pdf_url, headers=NSE_HEADERS, timeout=20)
        if not resp.ok or len(resp.content) < 5000 or resp.content[:4] != b"%PDF":
            return []
        reader = PdfReader(BytesIO(resp.content))
        names: list[str] = []
        seen: set[str] = set()
        for page in reader.pages[:max_pages]:
            txt = page.extract_text() or ""
            for m in QIB_NAME_RE.finditer(txt):
                cand = re.sub(r"\s+", " ", m.group(1)).strip(" ,.-")
                k = cand.lower()
                if len(cand) >= 5 and k not in seen and "anchor" not in k:
                    seen.add(k)
                    names.append(cand)
                if len(names) >= 12:
                    return names
        return names
    except Exception:
        return []


def _enrich_nse_ipo_detail(sess: requests.Session, symbol: str) -> dict[str, Any]:
    """Pull category-wise subscription and any exposed Anchor PDF URL from NSE ipo-detail API."""
    out: dict[str, Any] = {"qib_sub": 0.0, "nii_sub": 0.0, "retail_sub": 0.0, "total_sub": 0.0, "anchor_qibs": []}
    if not symbol:
        return out
    try:
        r = sess.get("https://www.nseindia.com/api/ipo-detail", params={"symbol": symbol}, timeout=12)
        if not r.ok:
            return out
        payload = r.json() or {}
        bid_rows = payload.get("bidDetails") or payload.get("activeCat") or []
        if isinstance(bid_rows, list):
            for br in bid_rows:
                cat = str(br.get("category") or br.get("srNo") or "").upper()
                sub = _parse_float(br.get("noOfTime") or br.get("subscription"))
                if "QIB" in cat and "TOTAL" not in cat:
                    out["qib_sub"] = max(out["qib_sub"], sub)
                elif "NII" in cat or "NON INSTITUTIONAL" in cat or "HNI" in cat:
                    out["nii_sub"] = max(out["nii_sub"], sub)
                elif "RETAIL" in cat or "RII" in cat:
                    out["retail_sub"] = max(out["retail_sub"], sub)
                elif "TOTAL" in cat:
                    out["total_sub"] = max(out["total_sub"], sub)
        blob = json.dumps(payload)
        m_pdf = re.search(r"(https?://[^\"']+(?:anchor|allocation)[^\"']*\.pdf)", blob, re.IGNORECASE)
        if m_pdf:
            out["anchor_qibs"] = _extract_anchor_qibs_from_pdf(m_pdf.group(1))
    except Exception:
        pass
    return out


def _scrape_public_expected_gains(sources_path: Path = DEFAULT_IPO_SOURCES) -> dict[str, dict[str, float]]:
    """
    Best-effort parser over public HTML Expected Gains tables configured in config/ipo_sources.json.
    Returns {slug_or_clean_name: {"gain_rs": float, "gain_pct": float}}.
    """
    results: dict[str, dict[str, float]] = {}
    if not sources_path.exists():
        return results
    try:
        urls = list((json.loads(sources_path.read_text(encoding="utf-8")) or {}).get("expected_gains_urls") or [])
    except Exception:
        urls = []

    hdr = {"User-Agent": NSE_HEADERS["User-Agent"], "Accept": "text/html,*/*"}
    for url in urls:
        if not url:
            continue
        try:
            resp = requests.get(url, headers=hdr, timeout=12)
            if not resp.ok or len(resp.text) < 500:
                continue
            for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", resp.text, re.DOTALL | re.IGNORECASE):
                cells = [re.sub(r"<[^>]+>", " ", c) for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, re.DOTALL | re.IGNORECASE)]
                cells = [re.sub(r"\s+", " ", html.unescape(c)).strip() for c in cells]
                if len(cells) < 3:
                    continue
                name_cell = cells[0]
                if not name_cell or ("IPO" in name_cell.upper() and len(name_cell) <= 10):
                    continue
                if is_excluded_ipo_issue("", name_cell):
                    continue
                row_txt = " | ".join(cells[1:5])
                m_pct = re.search(r"(-?\d+(?:\.\d+)?)\s*%", row_txt)
                m_rs = re.search(r"(?:₹|Rs\.?)\s*(-?\d+(?:\.\d+)?)", row_txt)
                if m_pct or m_rs:
                    key = _slug_key(re.sub(r"\b(IPO|Mainboard|NSE|BSE)\b", "", name_cell, flags=re.IGNORECASE))
                    if key and key not in results:
                        results[key] = {
                            "gain_rs": float(m_rs.group(1)) if m_rs else 0.0,
                            "gain_pct": float(m_pct.group(1)) if m_pct else 0.0,
                        }
        except Exception:
            continue
    return results


def _fetch_bse_ipo_fallback() -> dict[str, dict[str, float]]:
    """Best-effort BSE IPO subscription fallback (may return empty if API requires session/changes)."""
    out: dict[str, dict[str, float]] = {}
    try:
        r = requests.get("https://api.bseindia.com/BseIndiaAPI/api/IPO/w", headers=BSE_HEADERS, timeout=10)
        if not r.ok:
            return out
        rows = r.json()
        if isinstance(rows, dict):
            rows = rows.get("Table") or rows.get("data") or []
        if not isinstance(rows, list):
            return out
        for row in rows:
            name = str(row.get("ScripName") or row.get("CompanyName") or "").strip()
            series = str(row.get("Series") or row.get("IssueType") or "").strip()
            if not name or is_excluded_ipo_issue(series, name):
                continue
            out[_slug_key(name)] = {
                "total_sub": _parse_float(row.get("Subscription") or row.get("TotalSub")),
                "qib_sub": _parse_float(row.get("QIB")),
                "nii_sub": _parse_float(row.get("NII")),
                "retail_sub": _parse_float(row.get("RII") or row.get("Retail")),
            }
    except Exception:
        pass
    return out


def fetch_nse_mainboard_ipos(timeout: int = 15) -> list[dict[str, Any]]:
    """Fetch active & upcoming Mainboard IPOs from official NSE public endpoints + category detail."""
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    gmp_map = _scrape_public_expected_gains()
    bse_map = _fetch_bse_ipo_fallback()

    try:
        sess = requests.Session()
        sess.headers.update(NSE_HEADERS)
        sess.get("https://www.nseindia.com/market-data/all-upcoming-issues-ipo", timeout=timeout)

        for ep, default_status in (
            ("https://www.nseindia.com/api/ipo-current-issue", "OPEN"),
            ("https://www.nseindia.com/api/ipo-upcoming-issue", "UPCOMING"),
        ):
            try:
                r = sess.get(ep, timeout=timeout)
                if not r.ok:
                    continue
                payload = r.json()
                rows = payload if isinstance(payload, list) else (payload.get("data") or [])
                for row in rows:
                    series = str(row.get("series") or row.get("issueType") or "").upper()
                    name = str(row.get("companyName") or row.get("name") or row.get("symbol") or "").strip()
                    sym = str(row.get("symbol") or "").strip().upper()
                    if not name or is_excluded_ipo_issue(series, name):
                        continue
                    key = _slug_key(sym or name)
                    if key in seen:
                        continue
                    seen.add(key)
                    p_lo, p_hi = _parse_price_band(row.get("issuePrice") or row.get("priceBand") or "")
                    qib = _parse_float(row.get("qib"))
                    nii = _parse_float(row.get("nii"))
                    rii = _parse_float(row.get("retail"))
                    tot = _parse_float(row.get("noOfTime") or row.get("totalSubscription"))
                    anchors: list[str] = []

                    # Enrich category breakdown & Anchor PDF on active issues
                    if default_status == "OPEN" and sym:
                        det = _enrich_nse_ipo_detail(sess, sym)
                        qib = max(qib, det["qib_sub"])
                        nii = max(nii, det["nii_sub"])
                        rii = max(rii, det["retail_sub"])
                        tot = max(tot, det["total_sub"])
                        anchors = det["anchor_qibs"]

                    # Merge BSE fallback by fuzzy slug prefix if available
                    name_slug = _slug_key(name)
                    bse_hit = next((v for bk, v in bse_map.items() if bk and (bk in name_slug or name_slug in bk)), None)
                    if bse_hit:
                        qib = max(qib, bse_hit.get("qib_sub", 0.0))
                        nii = max(nii, bse_hit.get("nii_sub", 0.0))
                        rii = max(rii, bse_hit.get("retail_sub", 0.0))
                        tot = max(tot, bse_hit.get("total_sub", 0.0))

                    # Match best-effort Expected Gains (GMP)
                    gmp_hit = next((v for gk, v in gmp_map.items() if gk and (gk in name_slug or name_slug in gk)), None)
                    g_rs = gmp_hit["gain_rs"] if gmp_hit else 0.0
                    g_pct = gmp_hit["gain_pct"] if gmp_hit else 0.0
                    if g_rs > 0 and g_pct == 0 and p_hi > 0:
                        g_pct = round((g_rs / p_hi) * 100.0, 2)
                    elif g_pct > 0 and g_rs == 0 and p_hi > 0:
                        g_rs = round((g_pct / 100.0) * p_hi, 2)

                    items.append(
                        {
                            "ipo_key": key,
                            "name": name,
                            "symbol": sym,
                            "segment": "MAINBOARD",
                            "status": str(row.get("status") or default_status).upper(),
                            "price_low": p_lo,
                            "price_high": p_hi,
                            "open_date": _parse_nse_date_iso(row.get("issueStartDate")),
                            "close_date": _parse_nse_date_iso(row.get("issueEndDate")),
                            "listing_date": _parse_nse_date_iso(row.get("listingDate")),
                            "total_sub": tot,
                            "qib_sub": qib,
                            "nii_sub": nii,
                            "retail_sub": rii,
                            "expected_gain_rs": g_rs,
                            "expected_gain_pct": g_pct,
                            "expected_gains_fetched": 1 if gmp_hit is not None else 0,
                            "anchor_qibs": anchors,
                        }
                    )
            except Exception:
                continue
    except Exception:
        pass
    return items


def resolve_effective_ipo_status(
    ipo: dict[str, Any],
    ref_date: Optional[Any] = None,
) -> str:
    """
    Transition IPO lifecycle cleanly based on IST dates:
      - listing_date < today_ist -> LISTED
      - close_date < today_ist (not yet listed) -> ALLOTMENT_PENDING
      - otherwise preserve stored status (e.g., OPEN / UPCOMING / ACTIVE).
    """
    if ref_date is None:
        today_str = datetime.now(IST).strftime("%Y-%m-%d")
    elif hasattr(ref_date, "strftime"):
        today_str = ref_date.strftime("%Y-%m-%d")
    else:
        today_str = str(ref_date).strip()[:10]

    raw_status = str(ipo.get("status") or "OPEN").strip().upper()
    close_dt = str(ipo.get("close_date") or "").strip()[:10]
    list_dt = str(ipo.get("listing_date") or "").strip()[:10]

    if list_dt and re.fullmatch(r"\d{4}-\d{2}-\d{2}", list_dt) and list_dt < today_str:
        return "LISTED"
    if close_dt and re.fullmatch(r"\d{4}-\d{2}-\d{2}", close_dt) and close_dt < today_str:
        if raw_status != "LISTED":
            return "ALLOTMENT_PENDING"
    return raw_status


def sync_ipos_to_db(db_path: Path = DEFAULT_IPO_DB) -> int:
    """Sync live NSE Mainboard IPOs into SQLite and record daily Expected Gains snapshots up to T-1."""
    conn = init_ipo_db(db_path)
    fetched = fetch_nse_mainboard_ipos()
    now_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M IST")
    today_str = datetime.now(IST).strftime("%Y-%m-%d")

    try:
        for it in fetched:
            existing = conn.execute("SELECT * FROM ipos WHERE ipo_key = ?", (it["ipo_key"],)).fetchone()
            if existing:
                old_anc = json.loads(existing["anchor_qibs_json"] or "[]")
                merged_anc = list(dict.fromkeys(old_anc + list(it.get("anchor_qibs") or [])))
                has_new_eg = bool(it.get("expected_gains_fetched"))
                conn.execute(
                    """
                    UPDATE ipos
                    SET name = ?, symbol = COALESCE(NULLIF(?, ''), symbol), status = ?,
                        price_low = CASE WHEN ? > 0 THEN ? ELSE price_low END,
                        price_high = CASE WHEN ? > 0 THEN ? ELSE price_high END,
                        open_date = COALESCE(NULLIF(?, ''), open_date),
                        close_date = COALESCE(NULLIF(?, ''), close_date),
                        listing_date = COALESCE(NULLIF(?, ''), listing_date),
                        qib_sub = CASE WHEN ? > 0 THEN ? ELSE qib_sub END,
                        nii_sub = CASE WHEN ? > 0 THEN ? ELSE nii_sub END,
                        retail_sub = CASE WHEN ? > 0 THEN ? ELSE retail_sub END,
                        total_sub = CASE WHEN ? > 0 THEN ? ELSE total_sub END,
                        expected_gain_rs = CASE WHEN ? = 1 THEN ? ELSE expected_gain_rs END,
                        expected_gain_pct = CASE WHEN ? = 1 THEN ? ELSE expected_gain_pct END,
                        expected_gains_fetched = CASE WHEN ? = 1 THEN 1 ELSE expected_gains_fetched END,
                        anchor_qibs_json = ?, updated_at = ?
                    WHERE ipo_key = ?
                    """,
                    (
                        it["name"], it["symbol"], it["status"],
                        it["price_low"], it["price_low"], it["price_high"], it["price_high"],
                        it["open_date"], it["close_date"], it["listing_date"],
                        it["qib_sub"], it["qib_sub"], it["nii_sub"], it["nii_sub"],
                        it["retail_sub"], it["retail_sub"], it["total_sub"], it["total_sub"],
                        1 if has_new_eg else 0, it["expected_gain_rs"],
                        1 if has_new_eg else 0, it["expected_gain_pct"],
                        1 if has_new_eg else 0,
                        json.dumps(merged_anc), now_str, it["ipo_key"],
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO ipos (
                        ipo_key, name, symbol, segment, status, price_low, price_high,
                        open_date, close_date, listing_date, qib_sub, nii_sub, retail_sub, total_sub,
                        expected_gain_rs, expected_gain_pct, expected_gains_fetched, anchor_qibs_json, updated_at
                    ) VALUES (?, ?, ?, 'MAINBOARD', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        it["ipo_key"], it["name"], it["symbol"], it["status"],
                        it["price_low"], it["price_high"], it["open_date"], it["close_date"],
                        it["listing_date"], it["qib_sub"], it["nii_sub"], it["retail_sub"],
                        it["total_sub"], it["expected_gain_rs"], it["expected_gain_pct"],
                        int(it.get("expected_gains_fetched") or 0),
                        json.dumps(list(it.get("anchor_qibs") or [])), now_str,
                    ),
                )
            row = conn.execute(
                "SELECT expected_gain_rs, expected_gain_pct, expected_gains_fetched, qib_sub, listing_date FROM ipos WHERE ipo_key = ?",
                (it["ipo_key"],),
            ).fetchone()
            if row and int(row["expected_gains_fetched"] or 0) == 1:
                if not row["listing_date"] or today_str < row["listing_date"]:
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO expected_gains_history (ipo_key, record_date, gain_rs, gain_pct, qib_sub)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (it["ipo_key"], today_str, float(row["expected_gain_rs"]), float(row["expected_gain_pct"]), float(row["qib_sub"])),
                    )
        # Reconcile lifecycle status for any closed/listed rows already in DB
        all_rows = [dict(r) for r in conn.execute("SELECT ipo_key, status, close_date, listing_date FROM ipos").fetchall()]
        for r in all_rows:
            eff_status = resolve_effective_ipo_status(r, ref_date=today_str)
            if eff_status != str(r.get("status") or "").strip().upper():
                conn.execute(
                    "UPDATE ipos SET status = ?, updated_at = ? WHERE ipo_key = ?",
                    (eff_status, now_str, r["ipo_key"]),
                )
        conn.commit()
        return len(fetched)
    finally:
        conn.close()


def evaluate_ipo_opinion(
    ipo: dict[str, Any],
    ref_date: Optional[Any] = None,
) -> tuple[str, str]:
    """
    Core Apply / Avoid opinion engine:
      - Closed IPO (close_date < today_ist, not yet listed) -> ALLOTMENT_PENDING summary
      - Expected Gains fetched & < 10% -> HIGH RISK / AVOID
      - Strong QIB (>= 25x) + Expected Gains >= 20% -> APPLY (even if trailing sales look laggy)
      - Moderate Expected Gains (10-20%) -> SELECTIVE / WATCH QIB ON DAY 3
    """
    eff_status = resolve_effective_ipo_status(ipo, ref_date=ref_date)
    fetched_eg = bool(ipo.get("expected_gains_fetched")) or float(ipo.get("expected_gain_pct") or 0.0) != 0.0
    exp_pct = float(ipo.get("expected_gain_pct") or 0.0)
    qib = float(ipo.get("qib_sub") or 0.0)
    tot = float(ipo.get("total_sub") or 0.0)
    anchors = json.loads(ipo.get("anchor_qibs_json") or "[]")
    fund = json.loads(ipo.get("fundamentals_json") or "{}")
    rev_g = fund.get("rev_growth_pct")

    if eff_status == "ALLOTMENT_PENDING":
        list_dt = str(ipo.get("listing_date") or "").strip()
        list_note = f" (listing {list_dt})" if list_dt else ""
        eg_note = f" | Expected Gains {exp_pct:.1f}%" if fetched_eg else ""
        return (
            "⏳ ALLOTMENT PENDING (Bidding Closed)",
            f"Bidding closed — awaiting allotment{list_note}. Final subscription: QIB {qib:.1f}x | Total {tot:.1f}x{eg_note}.",
        )

    if fetched_eg and exp_pct < 10.0:
        return (
            "🔴 AVOID / HIGH RISK (<10% Expected Gains)",
            f"Expected listing gain is only {exp_pct:.1f}% (<10% safety floor). Risk/reward is poor for listing or swing.",
        )

    if exp_pct >= 25.0 and (qib >= 20.0 or len(anchors) >= 3):
        lag_note = (
            " Trailing sales look slightly laggy, but marquee QIB backing + strong expected gains support applying."
            if (rev_g is not None and float(rev_g) < 12.0)
            else ""
        )
        return (
            "🟢 STRONG APPLY (Listing + Swing Candidate)",
            f"Healthy {exp_pct:.1f}% expected gains backed by {qib:.1f}x QIB demand & {len(anchors)} named anchor(s).{lag_note}",
        )

    if exp_pct >= 12.0 and qib >= 8.0:
        return (
            "🟡 APPLY FOR LISTING GAINS (Selective)",
            f"Decent {exp_pct:.1f}% expected gains with {qib:.1f}x QIB participation. Watch final-day QIB surge.",
        )

    if not fetched_eg and qib >= 50.0:
        hint = html.escape(str(ipo.get("symbol") or ipo.get("name") or "NAME").strip())
        return (
            "🟡 STRONG QIB DEMAND (Expected Gains N/A)",
            f"Heavy institutional appetite ({qib:.1f}x QIB), but Expected Gains feed is N/A. "
            f"Check live expected gains and set via <code>/ipo set {hint} gain=XX%</code>.",
        )

    if not fetched_eg and qib == 0.0:
        return (
            "⏳ TRACKING (Awaiting QIB & Expected Gains Data)",
            "Auto-feed hasn't published Expected Gains/QIB yet. Update anytime via <code>/ipo set NAME gain=25% qib=30x</code>.",
        )

    return (
        "🟠 NEUTRAL / WAIT FOR DAY-3 QIB",
        f"Expected gains {f'{exp_pct:.1f}%' if fetched_eg else 'N/A'} | QIB {qib:.1f}x. Need stronger institutional conviction.",
    )


def _find_ipo_row(conn: sqlite3.Connection, query: str) -> Optional[sqlite3.Row]:
    q = (query or "").strip()
    if not q:
        return None
    slug = _slug_key(q)
    row = conn.execute("SELECT * FROM ipos WHERE ipo_key = ? OR UPPER(symbol) = UPPER(?)", (slug, q)).fetchone()
    if row:
        return row
    return conn.execute(
        "SELECT * FROM ipos WHERE LOWER(name) LIKE ? OR LOWER(ipo_key) LIKE ? ORDER BY updated_at DESC LIMIT 1",
        (f"%{q.lower()}%", f"%{slug}%"),
    ).fetchone()


def update_ipo_metrics(
    query: str,
    expected_gain_rs: Optional[float] = None,
    expected_gain_pct: Optional[float] = None,
    qib_sub: Optional[float] = None,
    anchor_qibs: Optional[list[str]] = None,
    price_high: Optional[float] = None,
    listing_date: Optional[str] = None,
    symbol: Optional[str] = None,
    fundamentals: Optional[dict[str, Any]] = None,
    db_path: Path = DEFAULT_IPO_DB,
) -> dict[str, Any]:
    """Upsert Expected Gains, QIBs, Anchor backers, or fundamentals and append to T-1 trend history."""
    conn = init_ipo_db(db_path)
    now_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M IST")
    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    try:
        row = _find_ipo_row(conn, query)
        if row is None:
            key = _slug_key(query)
            conn.execute(
                "INSERT INTO ipos (ipo_key, name, symbol, status, updated_at) VALUES (?, ?, ?, 'OPEN', ?)",
                (key, query.strip(), (symbol or "").upper(), now_str),
            )
            row = conn.execute("SELECT * FROM ipos WHERE ipo_key = ?", (key,)).fetchone()
        ipo = dict(row)
        key = ipo["ipo_key"]

        p_hi = float(price_high) if price_high else float(ipo.get("price_high") or 0.0)
        g_rs = float(expected_gain_rs) if expected_gain_rs is not None else float(ipo.get("expected_gain_rs") or 0.0)
        g_pct = float(expected_gain_pct) if expected_gain_pct is not None else float(ipo.get("expected_gain_pct") or 0.0)
        eg_fetched = 1 if (expected_gain_rs is not None or expected_gain_pct is not None) else int(ipo.get("expected_gains_fetched") or 0)
        if g_rs != 0 and expected_gain_pct is None and p_hi > 0:
            g_pct = round((g_rs / p_hi) * 100.0, 2)
        elif g_pct != 0 and expected_gain_rs is None and p_hi > 0:
            g_rs = round((g_pct / 100.0) * p_hi, 2)

        qib_val = float(qib_sub) if qib_sub is not None else float(ipo.get("qib_sub") or 0.0)
        anchors_cur = json.loads(ipo.get("anchor_qibs_json") or "[]")
        if anchor_qibs:
            for a in anchor_qibs:
                if a.strip() and a.strip() not in anchors_cur:
                    anchors_cur.append(a.strip())

        fund_cur = json.loads(ipo.get("fundamentals_json") or "{}")
        if fundamentals:
            fund_cur.update({k: v for k, v in fundamentals.items() if v is not None})

        conn.execute(
            """
            UPDATE ipos
            SET price_high = ?, expected_gain_rs = ?, expected_gain_pct = ?, expected_gains_fetched = ?,
                qib_sub = ?, anchor_qibs_json = ?, fundamentals_json = ?,
                listing_date = COALESCE(NULLIF(?, ''), listing_date),
                symbol = COALESCE(NULLIF(?, ''), symbol), updated_at = ?
            WHERE ipo_key = ?
            """,
            (
                p_hi, g_rs, g_pct, eg_fetched, qib_val,
                json.dumps(anchors_cur), json.dumps(fund_cur),
                listing_date or "", (symbol or "").upper(), now_str, key,
            ),
        )
        ld = listing_date or ipo.get("listing_date") or ""
        if eg_fetched and (not ld or today_str < ld):
            conn.execute(
                "INSERT OR REPLACE INTO expected_gains_history (ipo_key, record_date, gain_rs, gain_pct, qib_sub) VALUES (?, ?, ?, ?, ?)",
                (key, today_str, g_rs, g_pct, qib_val),
            )
        conn.commit()
        return dict(conn.execute("SELECT * FROM ipos WHERE ipo_key = ?", (key,)).fetchone())
    finally:
        conn.close()


def parse_ipo_set_command(raw_args: str, db_path: Path = DEFAULT_IPO_DB) -> str:
    """Parse '/ipo set NAME gain=25% qib=32x band=400 list=2026-12-28 anchors=SBI MF,HDFC MF sales=18% pat=24% pe=22'."""
    kv_matches = list(re.finditer(r"(\w+)=([^\s]+(?:\s+(?!\w+=)[^\s]+)*)", raw_args))
    if not kv_matches:
        return (
            "Usage: <code>/ipo set NAME gain=25% qib=32x band=400 list=2026-12-28 anchors=SBI MF,HDFC MF sales=18% pat=24% pe=22</code>"
        )
    name_part = raw_args[:kv_matches[0].start()].strip()
    if not name_part:
        return "Missing IPO name before key=value fields."

    gain_pct = None
    gain_rs = None
    qib = None
    band = None
    ld = None
    sym = None
    anchors: list[str] = []
    fund: dict[str, Any] = {}

    for m in kv_matches:
        k = m.group(1).lower()
        v = m.group(2).strip()
        if k in ("gain", "gmp", "eg"):
            if "%" in v:
                gain_pct = _parse_float(v)
            else:
                gain_rs = _parse_float(v)
        elif k in ("gain_pct", "gmp_pct"):
            gain_pct = _parse_float(v)
        elif k in ("gain_rs", "gmp_rs"):
            gain_rs = _parse_float(v)
        elif k == "qib":
            qib = _parse_float(v)
        elif k in ("band", "price"):
            band = _parse_float(v)
        elif k in ("list", "listing"):
            ld = _parse_nse_date_iso(v)
        elif k in ("sym", "symbol"):
            sym = v.upper()
        elif k in ("anchors", "anchor", "qibs"):
            anchors = [a.strip() for a in v.split(",") if a.strip()]
        elif k in ("sales", "rev"):
            fund["rev_growth_pct"] = _parse_float(v)
        elif k in ("pat", "eps"):
            fund["pat_growth_pct"] = _parse_float(v)
        elif k == "pe":
            fund["pe"] = _parse_float(v)

    ipo = update_ipo_metrics(
        query=name_part,
        expected_gain_rs=gain_rs,
        expected_gain_pct=gain_pct,
        qib_sub=qib,
        anchor_qibs=anchors or None,
        price_high=band,
        listing_date=ld,
        symbol=sym,
        fundamentals=fund or None,
        db_path=db_path,
    )
    return format_ipo_card_html(ipo)


def mark_ipo_allotment(
    query: str,
    qty: int = 0,
    price: float = 0.0,
    db_path: Path = DEFAULT_IPO_DB,
) -> str:
    """Opt-in allotment memory: stores allotted=1 so listing-day engine gives tailored hold/sell/swing calls."""
    conn = init_ipo_db(db_path)
    now_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M IST")
    try:
        row = _find_ipo_row(conn, query)
        if row is None:
            key = _slug_key(query)
            conn.execute(
                "INSERT INTO ipos (ipo_key, name, status, allotted, allot_qty, allot_price, updated_at) VALUES (?, ?, 'LISTING_SOON', 1, ?, ?, ?)",
                (key, query.strip(), qty, price, now_str),
            )
            name = query.strip()
        else:
            key = row["ipo_key"]
            name = row["name"]
            use_px = price if price > 0 else float(row["price_high"] or 0.0)
            conn.execute(
                "UPDATE ipos SET allotted = 1, allot_qty = ?, allot_price = ?, updated_at = ? WHERE ipo_key = ?",
                (qty, use_px, now_str, key),
            )
            price = use_px
        conn.commit()
        extra = f" ({qty} sh @ ₹{price:,.2f})" if qty and price else (f" (@ ₹{price:,.2f})" if price else "")
        return (
            f"🎉 <b>Allotment Saved: {html.escape(name)}</b>{extra}\n"
            f"On listing day from <b>09:45 AM IST</b> onward, I'll track NSE pre-open IEP + live price action, market mood, "
            f"and send tailored <b>Book Gains / Short Swing / Long-Term Hold</b> calls."
        )
    finally:
        conn.close()


def generate_expected_gains_chart(
    ipo_key: str,
    db_path: Path = DEFAULT_IPO_DB,
    chart_dir: Path = DEFAULT_CHART_DIR,
) -> Optional[Path]:
    """Plot Expected Gains (% and Rs) trend up to T-1 (day before listing) as a PNG."""
    conn = init_ipo_db(db_path)
    try:
        ipo = conn.execute("SELECT * FROM ipos WHERE ipo_key = ?", (ipo_key,)).fetchone()
        if not ipo:
            return None
        hist = conn.execute(
            "SELECT record_date, gain_rs, gain_pct FROM expected_gains_history WHERE ipo_key = ? ORDER BY record_date ASC",
            (ipo_key,),
        ).fetchall()
    finally:
        conn.close()

    if not hist:
        return None

    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    dates = [r["record_date"][5:] for r in hist]
    pcts = [float(r["gain_pct"]) for r in hist]
    rs_vals = [float(r["gain_rs"]) for r in hist]

    chart_dir.mkdir(parents=True, exist_ok=True)
    out_path = chart_dir / f"ipo_{ipo_key}_gains.png"

    fig, ax1 = plt.subplots(figsize=(7.5, 4.0), dpi=130)
    ax1.plot(dates, pcts, marker="o", linewidth=2.2, color="#16a34a", label="Expected Gains (%)")
    ax1.axhline(10.0, linestyle="--", linewidth=1.2, color="#dc2626", label="10% Risk Floor")
    ax1.set_ylabel("Expected Gains (%)", color="#16a34a", fontweight="bold")
    ax1.set_xlabel("Date (Updated till T-1 Listing)")
    ax1.grid(True, alpha=0.25)

    ax2 = ax1.twinx()
    ax2.bar(dates, rs_vals, alpha=0.22, color="#2563eb", label="Expected Gain (₹)")
    ax2.set_ylabel("Expected Gain (₹)", color="#2563eb")

    title_list = f" | Listing: {ipo['listing_date']}" if ipo["listing_date"] else ""
    plt.title(f"{ipo['name']} — Expected Gains Trend{title_list}", fontsize=11, fontweight="bold")
    fig.tight_layout()
    fig.savefig(out_path)
    plt.close(fig)
    return out_path


def format_ipo_card_html(ipo: dict[str, Any], ref_date: Optional[Any] = None) -> str:
    eff_status = resolve_effective_ipo_status(ipo, ref_date=ref_date)
    opinion_tag, opinion_why = evaluate_ipo_opinion(ipo, ref_date=ref_date)
    anchors = json.loads(ipo.get("anchor_qibs_json") or "[]")
    fund = json.loads(ipo.get("fundamentals_json") or "{}")
    fetched_eg = bool(ipo.get("expected_gains_fetched")) or float(ipo.get("expected_gain_pct") or 0.0) != 0.0
    eg_line = (
        f"<b>{float(ipo.get('expected_gain_pct') or 0):.1f}%</b> (₹{float(ipo.get('expected_gain_rs') or 0):+.0f})"
        if fetched_eg
        else "<i>N/A (unfetched — use /ipo set)</i>"
    )
    allot_s = "🎉 <b>ALLOTTED</b>" if ipo.get("allotted") else "Not allotted (opt-in)"
    band_s = (
        f"₹{float(ipo['price_low']):,.0f}–₹{float(ipo['price_high']):,.0f}"
        if float(ipo.get("price_high") or 0) > 0
        else "TBA"
    )
    lines = [
        f"🏛️ <b>MAINBOARD IPO: {html.escape(str(ipo['name']))}</b> ({html.escape(eff_status)})",
        f"<b>Verdict:</b> {opinion_tag}",
        opinion_why,
        "",
        f"• <b>Price Band:</b> {band_s} | <b>Dates:</b> {ipo.get('open_date') or '?'} → {ipo.get('close_date') or '?'} | <b>Listing:</b> {ipo.get('listing_date') or 'TBA'}",
        f"• <b>Expected Gains:</b> {eg_line}",
        f"• <b>Subscription:</b> QIB <b>{float(ipo.get('qib_sub') or 0):.1f}x</b> | NII {float(ipo.get('nii_sub') or 0):.1f}x | Retail {float(ipo.get('retail_sub') or 0):.1f}x | Total {float(ipo.get('total_sub') or 0):.1f}x",
        f"• <b>Allotment Status:</b> {allot_s}",
    ]
    f_bits = []
    if fund.get("rev_growth_pct") is not None:
        f_bits.append(f"Sales YoY {float(fund['rev_growth_pct']):+.1f}%")
    if fund.get("pat_growth_pct") is not None:
        f_bits.append(f"PAT YoY {float(fund['pat_growth_pct']):+.1f}%")
    if fund.get("pe") is not None:
        f_bits.append(f"PE {float(fund['pe']):.1f}x")
    if f_bits:
        lines.append("• <b>Fundamentals:</b> " + " | ".join(f_bits))
    if anchors:
        lines.append(f"• <b>Anchor / QIB Backers:</b> {html.escape(', '.join(anchors[:10]))}")
    return "\n".join(lines)


def list_active_ipos_html(db_path: Path = DEFAULT_IPO_DB, sync_first: bool = True) -> str:
    if sync_first:
        sync_ipos_to_db(db_path)
    conn = init_ipo_db(db_path)
    try:
        rows = [dict(r) for r in conn.execute("SELECT * FROM ipos ORDER BY allotted DESC, expected_gain_pct DESC, updated_at DESC LIMIT 10").fetchall()]
    finally:
        conn.close()

    if not rows:
        return (
            "🏛️ <b>Mainboard IPO Desk:</b> No active Mainboard IPOs returned by NSE right now.\n"
            "Log an allotment anytime via <code>/ipo allot XYZ 15</code> or seed metrics via <code>/ipo set XYZ gain=25% qib=30x</code>."
        )
    return "\n\n".join(format_ipo_card_html(r) for r in rows[:4])


def _fetch_nse_preopen_iep(symbol: str, timeout: int = 10) -> tuple[Optional[float], Optional[float]]:
    """
    Fetch true 09:45-09:59 AM IST discovered listing price (IEP) from NSE pre-open / equity quote APIs.
    Returns (ltp_or_iep, open_px).
    """
    try:
        sess = requests.Session()
        sess.headers.update(NSE_HEADERS)
        sess.get("https://www.nseindia.com/market-data/pre-open-market-cm-and-emerge-market", timeout=timeout)

        # 1. Pre-open ALL feed (contains Special Pre-Open Session IEP for new listings)
        r_po = sess.get("https://www.nseindia.com/api/market-data-pre-open", params={"key": "ALL"}, timeout=timeout)
        if r_po.ok:
            for item in (r_po.json() or {}).get("data") or []:
                meta = item.get("metadata") or {}
                if str(meta.get("symbol") or "").strip().upper() == symbol:
                    iep = _parse_float(meta.get("iep") or meta.get("lastPrice"))
                    if iep > 0:
                        return iep, iep

        # 2. Fallback: equity quote endpoint (includes preOpenMarket.IEP & priceInfo.lastPrice)
        r_q = sess.get("https://www.nseindia.com/api/quote-equity", params={"symbol": symbol}, timeout=timeout)
        if r_q.ok:
            payload = r_q.json() or {}
            pi = payload.get("priceInfo") or {}
            po = payload.get("preOpenMarket") or {}
            ltp = _parse_float(po.get("IEP") or pi.get("lastPrice") or pi.get("open"))
            opn = _parse_float(pi.get("open") or po.get("IEP") or ltp)
            if ltp > 0:
                return ltp, (opn or ltp)
    except Exception:
        pass
    return None, None


def evaluate_listing_day_ipos(
    now_dt: datetime,
    mood_data: dict[str, Any],
    day_state: dict[str, Any],
    db_path: Path = DEFAULT_IPO_DB,
) -> list[str]:
    """
    Listing-day live engine (09:45 AM IST onward):
      - 09:45-09:59 AM: True NSE Pre-Open IEP discovery verdict
      - 10:00 AM+: Live Buy / Sell / Short-Swing / Long-Term guidance (tailored if allotted=1)
    """
    if now_dt.hour < 9 or (now_dt.hour == 9 and now_dt.minute < 45):
        return []
    if not db_path.exists():
        return []

    today_str = now_dt.strftime("%Y-%m-%d")
    conn = init_ipo_db(db_path)
    try:
        listing_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM ipos WHERE listing_date = ? AND symbol != ''",
                (today_str,),
            ).fetchall()
        ]
    finally:
        conn.close()

    if not listing_rows:
        return []

    import yfinance as yf

    ipo_state = day_state.setdefault("ipo_listing_alerts", {})
    mood_state = str((mood_data or {}).get("mood_state") or "BULLISH").upper()
    alerts_out: list[str] = []

    for ipo in listing_rows:
        sym = str(ipo["symbol"]).strip().upper()
        issue_px = float(ipo.get("allot_price") or ipo.get("price_high") or 0.0)
        allotted = bool(ipo.get("allotted"))
        if not sym or issue_px <= 0:
            continue

        ltp: Optional[float] = None
        open_px: Optional[float] = None

        # Prefer NSE Pre-Open IEP during 09:45-10:05 IST
        if now_dt.hour == 9 or (now_dt.hour == 10 and now_dt.minute <= 5):
            ltp, open_px = _fetch_nse_preopen_iep(sym)

        if not ltp:
            try:
                df = yf.download(to_yf_ticker(sym), period="1d", interval="5m", progress=False, auto_adjust=False)
                if df is not None and not df.empty:
                    close_s = df["Close"].iloc[:, 0] if hasattr(df["Close"], "iloc") and getattr(df["Close"], "ndim", 1) > 1 else df["Close"]
                    open_px = float(df["Open"].iloc[0].iloc[0] if hasattr(df["Open"].iloc[0], "iloc") else df["Open"].iloc[0])
                    ltp = float(close_s.iloc[-1])
            except Exception:
                continue

        if not ltp:
            continue
        open_px = open_px or ltp

        gain_pct = ((ltp - issue_px) / issue_px) * 100.0
        vs_open_pct = ((ltp - open_px) / open_px) * 100.0 if open_px > 0 else 0.0

        if now_dt.hour == 9 and not ipo_state.get(f"{sym}:IEP"):
            ipo_state[f"{sym}:IEP"] = True
            role_note = (
                "🎉 <b>You hold allotment:</b> Prepare to trail or book partial gains at 10:00 AM open."
                if allotted
                else "👀 <b>No allotment logged:</b> Wait for 10:05–10:15 AM opening range before any fresh entry."
            )
            alerts_out.append(
                f"🔔 <b>IPO LISTING PRE-OPEN (09:45+ IEP): {html.escape(sym)}</b>\n"
                f"Issue Price: ₹{issue_px:,.2f} | Discovered IEP: <b>₹{ltp:,.2f} ({gain_pct:+.1f}%)</b> | Mood: {mood_state}\n"
                f"{role_note}"
            )
        elif now_dt.hour >= 10 and not ipo_state.get(f"{sym}:LIVE_CALL"):
            ipo_state[f"{sym}:LIVE_CALL"] = True
            if allotted:
                if gain_pct >= 25.0 and vs_open_pct >= 0 and mood_state != "RISK_OFF":
                    call = "🟢 <b>HOLD / RIDE SHORT SWING (or Book 50% + Trail SL at Opening Low)</b> — Strong listing + post-open strength."
                elif gain_pct >= 10.0 and vs_open_pct < -2.0:
                    call = "🟠 <b>BOOK LISTING GAINS</b> — Slipping below listing open; protect your allotment profit."
                elif gain_pct < 0:
                    call = "🔴 <b>WEAK LISTING — STRICT SL AT DAY LOW</b> — Avoid averaging down on Day 1."
                else:
                    call = "🟡 <b>HOLD WITH TIGHT TRAIL SL</b> — Watch 15-min VWAP; consider long-term hold only if QIB/fundamentals are strong."
            else:
                if vs_open_pct >= 1.5 and mood_state == "BULLISH":
                    call = "🟢 <b>FRESH SWING WATCH</b> — Holding above listing open in a bullish market; wait for 15-min high break."
                else:
                    call = "⛔ <b>SKIP FRESH BUY FOR NOW</b> — Let Day-1 supply settle before considering a swing entry."

            alerts_out.append(
                f"🏛️ <b>IPO LIVE CALL (10:00+): {html.escape(sym)}</b>\n"
                f"LTP: <b>₹{ltp:,.2f}</b> ({gain_pct:+.1f}% vs issue ₹{issue_px:,.2f} | {vs_open_pct:+.1f}% vs open ₹{open_px:,.2f}) | Mood: {mood_state}\n"
                f"{call}"
            )

    return alerts_out


def send_ipo_brief_telegram(
    db_path: Path = DEFAULT_IPO_DB,
    dry_run: bool = False,
    no_telegram: bool = False,
) -> str:
    msg = list_active_ipos_html(db_path=db_path, sync_first=True)
    if dry_run or no_telegram:
        print(msg)
        return msg

    sec = load_secrets()
    tok, cid = (sec.get("telegram_bot_token") or "").strip(), str(sec.get("telegram_chat_id") or "").strip()
    if tok and cid:
        requests.post(
            f"https://api.telegram.org/bot{tok}/sendMessage",
            json={"chat_id": cid, "text": msg[:4000], "parse_mode": "HTML", "disable_web_page_preview": True},
            timeout=15,
        )
        conn = init_ipo_db(db_path)
        try:
            keys = [r["ipo_key"] for r in conn.execute("SELECT DISTINCT ipo_key FROM expected_gains_history").fetchall()]
        finally:
            conn.close()
        for k in keys[:3]:
            chart_p = generate_expected_gains_chart(k, db_path=db_path)
            if chart_p and chart_p.exists():
                with chart_p.open("rb") as f:
                    requests.post(
                        f"https://api.telegram.org/bot{tok}/sendPhoto",
                        data={"chat_id": cid, "caption": f"📈 Expected Gains Trend: {k}"},
                        files={"photo": f},
                        timeout=20,
                    )
    return msg


def main() -> int:
    parser = argparse.ArgumentParser(description="WebSwinger Mainboard IPO Desk")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-telegram", action="store_true")
    args = parser.parse_args()
    send_ipo_brief_telegram(dry_run=args.dry_run, no_telegram=args.no_telegram)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
