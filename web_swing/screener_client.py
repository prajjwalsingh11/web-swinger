"""Screener.in public screen scraper with pagination and NSE symbol extraction."""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

import pandas as pd
import requests
from bs4 import BeautifulSoup

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

COMPANY_HREF_RE = re.compile(r"/company/([^/?#]+)", re.IGNORECASE)


def _with_page_param(url: str, page: int) -> str:
    parts = urlsplit(url.strip())
    query = parse_qs(parts.query, keep_blank_values=True)
    query["page"] = [str(page)]
    new_query = urlencode(query, doseq=True)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))


def _extract_rows_from_html(html_text: str) -> list[dict[str, str]]:
    """Extract (symbol, name) rows from Screener.in results table via company href."""
    soup = BeautifulSoup(html_text, "lxml")
    table = soup.find("table", class_=lambda c: c and "data-table" in c) or soup.find("table")
    if table is None:
        return []

    rows: list[dict[str, str]] = []
    for tr in table.find_all("tr"):
        link = tr.find("a", href=COMPANY_HREF_RE)
        if link is None:
            continue
        href = str(link.get("href") or "")
        match = COMPANY_HREF_RE.search(href)
        if not match:
            continue

        raw_symbol = match.group(1).strip().upper()
        # Skip purely numeric BSE-only codes unless mapped
        if not raw_symbol or raw_symbol.isdigit():
            continue

        company_name = link.get_text(" ", strip=True)
        rows.append({"symbol": raw_symbol, "name": company_name})

    return rows


def fetch_screener_screens(
    screener_config: dict[str, str],
    scans_dir: Path | str = Path("data/scans"),
    delay_seconds: float = 1.5,
    timeout: int = 25,
    max_pages: int = 50,
) -> list[dict[str, Any]]:
    """Fetch all populated Screener.in screen URLs and save each as data/scans/<TAG>.csv."""
    active_screens = [
        (str(tag).strip(), str(url).strip())
        for tag, url in (screener_config or {}).items()
        if str(url or "").strip()
    ]
    if not active_screens:
        return []

    scans_path = Path(scans_dir)
    scans_path.mkdir(parents=True, exist_ok=True)
    results: list[dict[str, Any]] = []

    with requests.Session() as session:
        session.headers.update(DEFAULT_HEADERS)

        for tag, base_url in active_screens:
            out_path = scans_path / f"{tag}.csv"
            collected: list[dict[str, str]] = []
            seen_symbols: set[str] = set()
            error_msg: str | None = None

            for page in range(1, max_pages + 1):
                if page > 1:
                    time.sleep(delay_seconds)

                page_url = _with_page_param(base_url, page)
                try:
                    resp = session.get(page_url, timeout=timeout)
                    if resp.status_code == 404:
                        break
                    resp.raise_for_status()
                except Exception as exc:
                    error_msg = str(exc)
                    break

                page_rows = _extract_rows_from_html(resp.text)
                if not page_rows:
                    break

                new_rows_added = 0
                for row in page_rows:
                    sym = row["symbol"]
                    if sym not in seen_symbols:
                        seen_symbols.add(sym)
                        collected.append(row)
                        new_rows_added += 1

                # Stop when Screener repeats prior page or yields no new symbols
                if new_rows_added == 0:
                    break

            if error_msg and not collected:
                results.append(
                    {
                        "tag": tag,
                        "count": 0,
                        "path": out_path if out_path.exists() else None,
                        "error": error_msg,
                    }
                )
                continue

            df = pd.DataFrame(collected, columns=["symbol", "name"])
            df.to_csv(out_path, index=False)
            results.append(
                {
                    "tag": tag,
                    "count": len(df),
                    "path": out_path,
                    "error": error_msg,
                }
            )

    return results
