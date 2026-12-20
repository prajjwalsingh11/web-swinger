"""Macro, policy, and sector news fetcher from free India & Global RSS feeds."""

from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Optional

import requests
from dateutil import parser as date_parser

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/rss+xml, application/xml, text/xml, */*",
}

INDIA_FEEDS: list[tuple[str, str]] = [
    ("ET Economy", "https://economictimes.indiatimes.com/news/economy/rssfeeds/1373380680.cms"),
    ("Livemint Economy", "https://www.livemint.com/rss/economy"),
    ("ET Markets", "https://economictimes.indiatimes.com/markets/rssfeeds/1977021501.cms"),
    ("Livemint Markets", "https://www.livemint.com/rss/markets"),
    ("ET Industry", "https://economictimes.indiatimes.com/industry/rssfeeds/13352306.cms"),
]

GLOBAL_FEEDS: list[tuple[str, str]] = [
    ("CNBC World", "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=100727362"),
    ("CNBC Finance", "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=10000664"),
]

FLUFF_PATTERNS = (
    r"\bi work full time\b",
    r"\bhoroscope\b",
    r"\bquiz\b",
    r"\bmortgage\b",
    r"\b401\(k\)\b",
    r"\bsocial security\b",
    r"\bcredit card\b",
    r"\bretirement savings\b",
    r"\bmy husband\b|\bmy wife\b|\bmy fiance\b",
    r"\bwebinar\b",
    r"\bshould you buy\b",
    r"\bcheck target price\b",
    r"\bwhat market experts say\b",
    r"\bdo you own it\b",
    r"\bmultibagger\b",
    r"\bwealth creators\b",
    r"\bupside potential\b",
)

STOPWORDS = {
    "a", "an", "the", "and", "or", "in", "on", "at", "to", "for", "of", "with", "by", "from",
    "as", "is", "are", "was", "were", "be", "has", "have", "had", "will", "amid", "over", "after",
}


def _parse_pub_date(raw_date: Optional[str]) -> Optional[datetime]:
    if not raw_date or not raw_date.strip():
        return None
    text = raw_date.strip()
    try:
        dt = parsedate_to_datetime(text)
    except Exception:
        try:
            dt = date_parser.parse(text)
        except Exception:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _clean_title(raw_title: Optional[str]) -> str:
    text = html.unescape(str(raw_title or ""))
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _is_fluff(title: str) -> bool:
    lower = title.lower()
    return any(re.search(pat, lower) for pat in FLUFF_PATTERNS)


def _title_tokens(title: str) -> set[str]:
    words = re.findall(r"[a-z0-9]+", title.lower())
    return {w for w in words if len(w) > 2 and w not in STOPWORDS}


def _is_duplicate_headline(title: str, existing_titles: list[tuple[str, set[str]]]) -> bool:
    norm = re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()
    tokens = _title_tokens(title)
    if not tokens:
        return True
    for prev_norm, prev_tokens in existing_titles:
        if norm == prev_norm or norm in prev_norm or prev_norm in norm:
            return True
        union = tokens | prev_tokens
        if union and (len(tokens & prev_tokens) / len(union)) >= 0.55:
            return True
    return False


def _fetch_feed_items(
    source_name: str,
    url: str,
    cutoff_utc: datetime,
    timeout: int = 5,
) -> list[dict[str, Any]]:
    try:
        resp = requests.get(url, headers=DEFAULT_HEADERS, timeout=timeout)
        if resp.status_code != 200 or not resp.content:
            return []
        root = ET.fromstring(resp.content)
    except Exception:
        return []

    items: list[dict[str, Any]] = []
    for item in root.findall(".//item"):
        title = _clean_title(item.findtext("title"))
        link = str(item.findtext("link") or "").strip()
        pub_dt = _parse_pub_date(item.findtext("pubDate"))
        if not title or pub_dt is None or pub_dt < cutoff_utc:
            continue
        if _is_fluff(title):
            continue
        items.append(
            {
                "source": source_name,
                "title": title,
                "link": link,
                "pub_dt": pub_dt,
                "pub_str": pub_dt.astimezone(timezone(timedelta(hours=5, minutes=30))).strftime("%d-%b %H:%M IST"),
            }
        )
    return items


def _collect_bucket(
    feeds: list[tuple[str, str]],
    cutoff_utc: datetime,
    limit: int,
    timeout_per_feed: int,
) -> list[dict[str, Any]]:
    raw_items: list[dict[str, Any]] = []
    for source_name, url in feeds:
        raw_items.extend(_fetch_feed_items(source_name, url, cutoff_utc, timeout=timeout_per_feed))

    raw_items.sort(key=lambda x: x["pub_dt"], reverse=True)

    deduped: list[dict[str, Any]] = []
    seen_titles: list[tuple[str, set[str]]] = []
    for item in raw_items:
        title = item["title"]
        if _is_duplicate_headline(title, seen_titles):
            continue
        norm = re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()
        seen_titles.append((norm, _title_tokens(title)))
        deduped.append(item)
        if len(deduped) >= limit:
            break
    return deduped


def fetch_macro_news(
    hours: int = 48,
    india_limit: int = 10,
    global_limit: int = 8,
    timeout_per_feed: int = 5,
) -> dict[str, list[dict[str, Any]]]:
    """Fetch recent India and Global macro/sector RSS headlines within the last N hours."""
    cutoff_utc = datetime.now(timezone.utc) - timedelta(hours=hours)
    return {
        "india": _collect_bucket(INDIA_FEEDS, cutoff_utc, india_limit, timeout_per_feed),
        "global": _collect_bucket(GLOBAL_FEEDS, cutoff_utc, global_limit, timeout_per_feed),
    }
