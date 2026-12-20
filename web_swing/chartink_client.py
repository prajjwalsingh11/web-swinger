"""Chartink screener fetcher using CSRF token session."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Optional

import pandas as pd
import requests
from bs4 import BeautifulSoup

CHARTINK_SCREENER_URL = "https://chartink.com/screener/"
CHARTINK_PROCESS_URL = "https://chartink.com/screener/process"

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Accept-Language": "en-US,en;q=0.9",
}

SCAN_COLUMNS = ["symbol", "name", "close", "per_chg", "volume"]


def _extract_csrf_token(html_text: str) -> str:
    soup = BeautifulSoup(html_text, "lxml")
    meta = soup.find("meta", attrs={"name": "csrf-token"})
    if meta is None or not meta.get("content"):
        raise RuntimeError("Could not find <meta name='csrf-token'> on Chartink screener page.")
    return str(meta["content"]).strip()


def _rows_to_dataframe(rows: list[dict[str, Any]]) -> pd.DataFrame:
    if not rows:
        return pd.DataFrame(columns=SCAN_COLUMNS)

    normalized: list[dict[str, Any]] = []
    for row in rows:
        sym = str(row.get("nsecode") or row.get("symbol") or "").strip().upper()
        if not sym:
            continue
        normalized.append(
            {
                "symbol": sym,
                "name": str(row.get("name") or "").strip(),
                "close": row.get("close"),
                "per_chg": row.get("per_chg"),
                "volume": row.get("volume"),
            }
        )
    if not normalized:
        return pd.DataFrame(columns=SCAN_COLUMNS)
    return pd.DataFrame(normalized, columns=SCAN_COLUMNS)


def fetch_chartink_scans(
    chartink_config: dict[str, str],
    scans_dir: Path | str = Path("data/scans"),
    delay_seconds: float = 1.5,
    timeout: int = 25,
) -> list[dict[str, Any]]:
    """Fetch all populated Chartink scans and save each as data/scans/<TAG>.csv."""
    active_scans = [
        (str(tag).strip(), str(clause).strip())
        for tag, clause in (chartink_config or {}).items()
        if str(clause or "").strip()
    ]
    if not active_scans:
        return []

    scans_path = Path(scans_dir)
    scans_path.mkdir(parents=True, exist_ok=True)
    results: list[dict[str, Any]] = []

    with requests.Session() as session:
        session.headers.update(DEFAULT_HEADERS)
        try:
            init_resp = session.get(CHARTINK_SCREENER_URL, timeout=timeout)
            init_resp.raise_for_status()
            csrf_token = _extract_csrf_token(init_resp.text)
        except Exception as exc:
            return [
                {
                    "tag": tag,
                    "count": 0,
                    "path": None,
                    "error": f"Chartink session init failed: {exc}",
                }
                for tag, _ in active_scans
            ]

        for idx, (tag, clause) in enumerate(active_scans):
            if idx > 0:
                time.sleep(delay_seconds)

            out_path = scans_path / f"{tag}.csv"
            post_headers = {
                "x-csrf-token": csrf_token,
                "Referer": CHARTINK_SCREENER_URL,
                "X-Requested-With": "XMLHttpRequest",
            }
            try:
                resp = session.post(
                    CHARTINK_PROCESS_URL,
                    data={"scan_clause": clause},
                    headers=post_headers,
                    timeout=timeout,
                )
                resp.raise_for_status()
                payload = resp.json()
                rows = payload.get("data") or []
                df = _rows_to_dataframe(rows)
                df.to_csv(out_path, index=False)
                results.append(
                    {
                        "tag": tag,
                        "count": len(df),
                        "path": out_path,
                        "error": None,
                    }
                )
            except Exception as exc:
                results.append(
                    {
                        "tag": tag,
                        "count": 0,
                        "path": out_path if out_path.exists() else None,
                        "error": str(exc),
                    }
                )

    return results
