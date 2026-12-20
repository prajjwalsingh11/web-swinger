"""NSE data fetcher wrapping NseIndiaApi (nse v5.x) with archive fallbacks."""

from __future__ import annotations

import json
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional

import pandas as pd
import requests
from dateutil import parser as date_parser
from nse import NSE, NSEFileUnavailableError, RetryConfig

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/csv,application/json,*/*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nseindia.com/",
}

BHAVCOPY_NUMERIC_COLS = (
    "PREV_CLOSE",
    "OPEN_PRICE",
    "HIGH_PRICE",
    "LOW_PRICE",
    "LAST_PRICE",
    "CLOSE_PRICE",
    "AVG_PRICE",
    "TTL_TRD_QNTY",
    "TURNOVER_LACS",
    "NO_OF_TRADES",
    "DELIV_QTY",
    "DELIV_PER",
)


def _strip_dataframe(df: pd.DataFrame) -> pd.DataFrame:
    """Strip whitespace from all column names and string cell values."""
    df = df.copy()
    df.columns = [str(col).strip() for col in df.columns]
    for col in df.columns:
        df[col] = df[col].astype(str).str.strip()
    return df


def _is_valid_csv_file(path: Path, required_cols: tuple[str, ...]) -> bool:
    """Verify the saved file is a real CSV (not HTML/empty) with expected headers."""
    if not path.exists() or path.stat().st_size == 0:
        return False
    try:
        head = path.read_text(encoding="utf-8", errors="ignore")[:512].lstrip()
    except OSError:
        return False
    if head.startswith("<") or head.startswith("{"):
        return False
    try:
        sample = pd.read_csv(path, dtype=str, nrows=5, keep_default_na=False)
    except Exception:
        return False
    cols = {str(c).strip() for c in sample.columns}
    return all(req in cols for req in required_cols) and len(sample) > 0


def _download_archive_fallback(url: str, dest_path: Path, timeout: int = 20) -> Optional[Path]:
    """Download a raw archive CSV directly with browser headers and polite delay."""
    time.sleep(1.5)
    try:
        resp = requests.get(url, headers=BROWSER_HEADERS, timeout=timeout)
        if resp.status_code != 200 or not resp.content:
            return None
        dest_path.write_bytes(resp.content)
        return dest_path
    except requests.RequestException:
        return None


def _parse_bhavcopy_df(csv_path: Path) -> tuple[pd.DataFrame, date]:
    """Parse raw sec_bhavdata_full CSV as strings, strip whitespace, and cast numerics."""
    raw_df = pd.read_csv(csv_path, dtype=str, keep_default_na=False)
    df = _strip_dataframe(raw_df)

    if df.empty or "DATE1" not in df.columns or "SYMBOL" not in df.columns:
        raise ValueError(f"Invalid bhavcopy format in {csv_path}")

    parsed_dates = pd.to_datetime(df["DATE1"], format="%d-%b-%Y", errors="coerce")
    if parsed_dates.isna().all():
        # Fallback to flexible dateutil parsing if NSE changes date formatting.
        parsed_values = []
        for val in df["DATE1"]:
            if not val:
                parsed_values.append(pd.NaT)
                continue
            try:
                parsed_values.append(date_parser.parse(val, dayfirst=True))
            except Exception:
                parsed_values.append(pd.NaT)
        parsed_dates = pd.Series(parsed_values, index=df.index)

    valid_dates = parsed_dates.dropna()
    if valid_dates.empty:
        raise ValueError(f"Could not parse DATE1 values in {csv_path}")

    actual_trading_date = valid_dates.max().date()
    df["SYMBOL"] = df["SYMBOL"].str.upper()
    df["SERIES"] = df["SERIES"].str.upper()

    for col in BHAVCOPY_NUMERIC_COLS:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")

    if "TURNOVER_LACS" in df.columns:
        df["TURNOVER_CR"] = df["TURNOVER_LACS"] / 100.0
    else:
        df["TURNOVER_CR"] = float("nan")

    return df, actual_trading_date


class NSEClient:
    """Wrapper around NseIndiaApi NSE client with caching and raw file persistence."""

    def __init__(self, raw_dir: Path | str = Path("data/raw")) -> None:
        self.raw_dir = Path(raw_dir)
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        self._nse: Optional[NSE] = None
        self._quote_cache: dict[tuple[str, str], dict[str, Any]] = {}
        self._quote_cache_path = self.raw_dir / f"quote_cache_{date.today():%Y-%m-%d}.json"
        if self._quote_cache_path.exists():
            try:
                cached = json.loads(self._quote_cache_path.read_text(encoding="utf-8"))
                if isinstance(cached, dict):
                    for k, v in cached.items():
                        if "::" in k and isinstance(v, dict):
                            sym, ser = k.split("::", 1)
                            self._quote_cache[(sym, ser)] = v
            except Exception:
                pass

    def __enter__(self) -> NSEClient:
        self._nse = NSE(
            download_folder=self.raw_dir,
            retry_config=RetryConfig(total=2, max_backoff_wait=3),
            timeout=8,
        )
        self._nse.__enter__()
        return self

    def __exit__(self, *args: Any) -> None:
        if self._quote_cache:
            try:
                serialized = {f"{k[0]}::{k[1]}": v for k, v in self._quote_cache.items() if not v.get("error")}
                self._quote_cache_path.write_text(json.dumps(serialized, indent=2), encoding="utf-8")
            except Exception:
                pass
        if self._nse is not None:
            self._nse.__exit__(*args)
            self._nse = None

    @property
    def nse(self) -> NSE:
        if self._nse is None:
            raise RuntimeError("NSEClient must be used inside a 'with NSEClient(...) as client:' block.")
        return self._nse

    def fetch_delivery_bhavcopy(
        self, max_lookback_days: int = 7, reference_date: Optional[date] = None
    ) -> tuple[pd.DataFrame, date, Path]:
        """Download and parse latest sec_bhavdata_full CSV, walking back up to 7 days."""
        start_date = reference_date or date.today()
        required_cols = ("SYMBOL", "SERIES", "DATE1", "CLOSE_PRICE", "TURNOVER_LACS", "DELIV_PER")
        last_error: Optional[Exception] = None

        for offset in range(max_lookback_days + 1):
            candidate = start_date - timedelta(days=offset)
            expected_path = self.raw_dir / f"sec_bhavdata_full_{candidate:%d%m%Y}.csv"
            downloaded_path: Optional[Path] = None

            try:
                downloaded_path = self.nse.delivery_bhavcopy(candidate, folder=self.raw_dir)
            except (NSEFileUnavailableError, Exception) as exc:
                last_error = exc
                fallback_url = (
                    f"https://nsearchives.nseindia.com/products/content/"
                    f"sec_bhavdata_full_{candidate:%d%m%Y}.csv"
                )
                downloaded_path = _download_archive_fallback(fallback_url, expected_path)

            if downloaded_path is None or not _is_valid_csv_file(downloaded_path, required_cols):
                if downloaded_path and downloaded_path.exists():
                    downloaded_path.unlink(missing_ok=True)
                continue

            try:
                df, actual_date = _parse_bhavcopy_df(downloaded_path)
                return df, actual_date, downloaded_path
            except Exception as exc:
                last_error = exc
                continue

        raise RuntimeError(
            f"Unable to retrieve valid delivery bhavcopy within {max_lookback_days} days "
            f"from {start_date}: {last_error}"
        )

    def fetch_priceband_report(
        self, max_lookback_days: int = 7, reference_date: Optional[date] = None
    ) -> tuple[pd.DataFrame, Optional[date], Optional[Path]]:
        """Download and parse latest sec_list priceband & surveillance CSV."""
        start_date = reference_date or date.today()
        required_cols = ("Symbol", "Series", "Band", "Remarks")

        for offset in range(max_lookback_days + 1):
            candidate = start_date - timedelta(days=offset)
            expected_path = self.raw_dir / f"sec_list_{candidate:%d%m%Y}.csv"
            downloaded_path: Optional[Path] = None

            try:
                downloaded_path = self.nse.priceband_report(candidate, folder=self.raw_dir)
            except (NSEFileUnavailableError, Exception):
                fallback_url = (
                    f"https://nsearchives.nseindia.com/content/equities/"
                    f"sec_list_{candidate:%d%m%Y}.csv"
                )
                downloaded_path = _download_archive_fallback(fallback_url, expected_path)

            if downloaded_path is None or not _is_valid_csv_file(downloaded_path, required_cols):
                if downloaded_path and downloaded_path.exists():
                    downloaded_path.unlink(missing_ok=True)
                continue

            raw_df = pd.read_csv(downloaded_path, dtype=str, keep_default_na=False)
            df = _strip_dataframe(raw_df)
            df["Symbol"] = df["Symbol"].str.upper()
            df["Series"] = df["Series"].str.upper()
            return df, candidate, downloaded_path

        return pd.DataFrame(columns=list(required_cols)), None, None

    def fetch_announcements(
        self, days: int = 3, index: str = "equities", reference_date: Optional[date] = None
    ) -> tuple[list[dict[str, Any]], date, date, Path]:
        """Fetch corporate announcements for the last N calendar days and persist raw JSON."""
        to_date = reference_date or date.today()
        from_date = to_date - timedelta(days=max(days, 0))
        raw_path = self.raw_dir / f"announcements_{to_date:%Y-%m-%d}_last{days}d.json"

        data = self.nse.announcements(
            index=index,
            from_date=from_date,
            to_date=to_date,
        )
        if not isinstance(data, list):
            data = []

        raw_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        return data, from_date, to_date, raw_path

    def fetch_etf_symbols(self, max_age_hours: int = 24) -> set[str]:
        """Fetch and cache the NSE ETF symbol list via nse.list_etf()."""
        cache_path = self.raw_dir / "nse_etf_list.json"
        if cache_path.exists():
            try:
                age_seconds = time.time() - cache_path.stat().st_mtime
                if age_seconds <= max_age_hours * 3600:
                    cached = json.loads(cache_path.read_text(encoding="utf-8"))
                    if isinstance(cached, list) and cached:
                        return {str(sym).strip().upper() for sym in cached if str(sym).strip()}
            except Exception:
                pass

        try:
            payload = self.nse.list_etf() or {}
            rows = payload.get("data") or []
            symbols = sorted(
                {
                    str(item.get("symbol") or "").strip().upper()
                    for item in rows
                    if item.get("symbol")
                }
            )
            if symbols:
                cache_path.write_text(json.dumps(symbols, indent=2), encoding="utf-8")
                return set(symbols)
        except Exception:
            if cache_path.exists():
                try:
                    cached = json.loads(cache_path.read_text(encoding="utf-8"))
                    if isinstance(cached, list):
                        return {str(sym).strip().upper() for sym in cached if str(sym).strip()}
                except Exception:
                    pass

        return set()

    def fetch_quote_metadata(self, symbol: str, series: str = "EQ") -> dict[str, Any]:
        """Fetch price band and surveillance metadata for a symbol via quote/meta endpoints."""
        clean_symbol = symbol.strip().upper()
        clean_series = (series or "EQ").strip().upper()
        cache_key = (clean_symbol, clean_series)
        if cache_key in self._quote_cache:
            return self._quote_cache[cache_key]

        result: dict[str, Any] = {
            "symbol": clean_symbol,
            "series": clean_series,
            "price_band": None,
            "sec_status": None,
            "is_suspended": False,
            "is_delisted": False,
            "symbol_status": None,
            "board_status": None,
            "trading_segment": None,
            "industry": None,
            "sector": None,
            "surveillance_notes": [],
            "error": None,
        }

        market_type = "N"
        quote: dict[str, Any] = {}
        try:
            quote = self.nse.quote(clean_symbol, series=clean_series, market_type=market_type) or {}
        except Exception as exc:
            result["error"] = str(exc)

        if not quote or clean_series != "EQ":
            try:
                meta = self.nse.equity_meta_info(clean_symbol) or {}
                market_type = str(meta.get("marketType") or "N").upper()
                if str(meta.get("isSuspended", "")).lower() == "true":
                    result["is_suspended"] = True
                    result["surveillance_notes"].append("Suspended")
                if str(meta.get("isDelisted", "")).lower() == "true":
                    result["is_delisted"] = True
                    result["surveillance_notes"].append("Delisted")
                active_series = [str(s).upper() for s in (meta.get("activeSeries") or [])]
                if active_series and clean_series not in active_series and "EQ" in active_series:
                    clean_series = "EQ"
                if not quote:
                    quote = self.nse.quote(clean_symbol, series=clean_series, market_type=market_type) or {}
                    result["error"] = None
            except Exception as exc:
                if not result["error"]:
                    result["error"] = str(exc)

        try:
            price_info = quote.get("priceInfo") or {}
            sec_info = quote.get("secInfo") or {}
            meta_data = quote.get("metaData") or {}

            p_band = price_info.get("ppriceBand")
            if p_band is not None and str(p_band).strip():
                result["price_band"] = str(p_band).strip()

            sec_status = sec_info.get("secStatus")
            result["sec_status"] = str(sec_status).strip() if sec_status else None
            if sec_status and any(
                tag in str(sec_status).upper() for tag in ("SUSPEND", "DELIST", "ESM", "GSM", "ASM")
            ):
                result["surveillance_notes"].append(str(sec_status).strip())

            is_susp_val = str(sec_info.get("isSuspended") or "").strip()
            if is_susp_val and is_susp_val.lower() not in ("active", "false", "no"):
                result["is_suspended"] = True
                result["surveillance_notes"].append(f"isSuspended={is_susp_val}")

            sym_status = meta_data.get("symbolStatus")
            result["symbol_status"] = str(sym_status).strip() if sym_status else None

            board_status = sec_info.get("boardStatus")
            result["board_status"] = str(board_status).strip() if board_status else None

            trading_seg = sec_info.get("tradingSegment")
            result["trading_segment"] = str(trading_seg).strip() if trading_seg else None

            industry_val = (
                sec_info.get("industryInfo")
                or sec_info.get("basicIndustry")
                or sec_info.get("industry")
                or sec_info.get("sector")
            )
            result["industry"] = str(industry_val).strip() if industry_val else None

            sector_val = sec_info.get("sector") or sec_info.get("macro")
            result["sector"] = str(sector_val).strip() if sector_val else None
        except Exception as exc:
            if not result["error"]:
                result["error"] = str(exc)

        self._quote_cache[cache_key] = result
        return result
