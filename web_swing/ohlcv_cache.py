"""Incremental SQLite daily OHLCV cache for the liquid NSE equity universe."""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any, Optional

import pandas as pd
import yfinance as yf

from .gate1_filter import (
    SURVEILLANCE_KEYWORDS,
    _parse_numeric_band,
    build_priceband_lookup,
    is_etf_symbol,
    normalize_symbol,
)
from .nse_client import _parse_bhavcopy_df, _strip_dataframe

DEFAULT_CACHE_DB = Path("data/ohlcv_cache.db")
NIFTY_TICKER = "^NSEI"


def init_cache_db(db_path: Path | str = DEFAULT_CACHE_DB) -> sqlite3.Connection:
    """Open SQLite OHLCV cache and ensure schema/indexes exist."""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ohlcv (
            symbol TEXT NOT NULL,
            date TEXT NOT NULL,
            open REAL NOT NULL,
            high REAL NOT NULL,
            low REAL NOT NULL,
            close REAL NOT NULL,
            volume REAL NOT NULL,
            PRIMARY KEY (symbol, date)
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ohlcv_date ON ohlcv(date)")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS cache_meta (
            symbol TEXT PRIMARY KEY,
            last_seeded TEXT,
            bar_count INTEGER DEFAULT 0
        )
        """
    )
    conn.commit()
    return conn


def _parse_ddmmyyyy_from_name(filename: str, prefix: str) -> Optional[date]:
    stem = Path(filename).stem
    if not stem.startswith(prefix):
        return None
    suffix = stem[len(prefix) :]
    if len(suffix) == 8 and suffix.isdigit():
        try:
            return datetime.strptime(suffix, "%d%m%Y").date()
        except ValueError:
            return None
    return None


def find_latest_local_bhavcopy(
    raw_dir: Path | str = Path("data/raw"),
) -> tuple[pd.DataFrame, date, Path]:
    """Load the newest sec_bhavdata_full_*.csv in raw_dir sorted by actual trading date."""
    rdir = Path(raw_dir)
    candidates: list[tuple[date, Path]] = []
    for p in rdir.glob("sec_bhavdata_full_*.csv"):
        dt = _parse_ddmmyyyy_from_name(p.name, "sec_bhavdata_full_")
        candidates.append((dt or date.min, p))
    if not candidates:
        raise FileNotFoundError(f"No sec_bhavdata_full_*.csv found in {rdir}")

    candidates.sort(key=lambda item: (item[0], item[1].stat().st_mtime), reverse=True)
    for _, path in candidates:
        try:
            df, actual_date = _parse_bhavcopy_df(path)
            return df, actual_date, path
        except Exception:
            continue
    raise RuntimeError(f"No valid sec_bhavdata_full_*.csv could be parsed in {rdir}")


def find_latest_local_priceband(raw_dir: Path | str = Path("data/raw")) -> pd.DataFrame:
    """Load the newest sec_list_*.csv in raw_dir if available."""
    rdir = Path(raw_dir)
    candidates: list[tuple[date, Path]] = []
    for p in rdir.glob("sec_list_*.csv"):
        dt = _parse_ddmmyyyy_from_name(p.name, "sec_list_")
        candidates.append((dt or date.min, p))
    if not candidates:
        return pd.DataFrame(columns=["Symbol", "Series", "Band", "Remarks"])

    candidates.sort(key=lambda item: (item[0], item[1].stat().st_mtime), reverse=True)
    for _, path in candidates:
        try:
            raw_df = pd.read_csv(path, dtype=str, keep_default_na=False)
            df = _strip_dataframe(raw_df)
            if {"Symbol", "Series", "Band", "Remarks"}.issubset(df.columns):
                df["Symbol"] = df["Symbol"].str.upper()
                df["Series"] = df["Series"].str.upper()
                return df
        except Exception:
            continue
    return pd.DataFrame(columns=["Symbol", "Series", "Band", "Remarks"])


def load_local_etf_symbols(raw_dir: Path | str = Path("data/raw")) -> set[str]:
    """Load cached NSE ETF symbol set from data/raw/nse_etf_list.json."""
    cache_path = Path(raw_dir) / "nse_etf_list.json"
    if not cache_path.exists():
        return set()
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return {normalize_symbol(s) for s in data if str(s).strip()}
    except Exception:
        pass
    return set()


def _is_restricted_pb(pb_entry: Optional[dict[str, str]]) -> bool:
    if not pb_entry:
        return False
    band_num = _parse_numeric_band(pb_entry.get("band"))
    if band_num is not None and band_num <= 5.0:
        return True
    remarks = str(pb_entry.get("remarks") or "").strip()
    if remarks and remarks not in ("-", ""):
        return True
    rem_upper = remarks.upper()
    return any(kw in rem_upper for kw in SURVEILLANCE_KEYWORDS)


def filter_liquid_universe(
    bhav_df: pd.DataFrame,
    pb_lookup: Optional[dict[str, dict[str, str]]] = None,
    etf_symbols: Optional[set[str]] = None,
    min_close: float = 100.0,
    min_turnover_lacs: float = 1000.0,
) -> pd.DataFrame:
    """Filter bhavcopy to institutional liquid NSE EQ universe (Close>=100, Turnover>=10Cr, no ETF/<=5%/surv)."""
    if bhav_df.empty:
        return bhav_df.copy()

    df = bhav_df.copy()
    df["SYMBOL"] = df["SYMBOL"].astype(str).str.strip().str.upper()
    df["SERIES"] = df["SERIES"].astype(str).str.strip().str.upper()
    df["CLOSE_PRICE"] = pd.to_numeric(df["CLOSE_PRICE"], errors="coerce")
    df["TURNOVER_LACS"] = pd.to_numeric(df["TURNOVER_LACS"], errors="coerce")

    liq = df[
        (df["SERIES"] == "EQ")
        & (df["CLOSE_PRICE"] >= min_close)
        & (df["TURNOVER_LACS"] >= min_turnover_lacs)
    ].copy()

    pb = pb_lookup or {}
    keep_mask = []
    for sym in liq["SYMBOL"]:
        if is_etf_symbol(sym, etf_symbols=etf_symbols):
            keep_mask.append(False)
        elif _is_restricted_pb(pb.get(sym)):
            keep_mask.append(False)
        else:
            keep_mask.append(True)

    liq = liq[keep_mask].drop_duplicates(subset=["SYMBOL"], keep="first")
    return liq.sort_values("TURNOVER_LACS", ascending=False).reset_index(drop=True)


def _extract_yf_ticker_ohlcv(raw: pd.DataFrame, yf_ticker: str) -> pd.DataFrame:
    """Extract normalized (Date, Open, High, Low, Close, Volume) DataFrame from yfinance output."""
    if raw is None or raw.empty:
        return pd.DataFrame()

    if isinstance(raw.columns, pd.MultiIndex):
        lvl0 = raw.columns.get_level_values(0)
        lvl1 = raw.columns.get_level_values(1)
        if yf_ticker in lvl0:
            sub = raw[yf_ticker].copy()
        elif yf_ticker in lvl1:
            sub = raw.xs(yf_ticker, axis=1, level=1).copy()
        else:
            return pd.DataFrame()
    else:
        sub = raw.copy()

    sub.columns = [str(c).strip() for c in sub.columns]
    needed = {"Open", "High", "Low", "Close"}
    if not needed.issubset(sub.columns):
        return pd.DataFrame()

    for col in ("Open", "High", "Low", "Close"):
        sub[col] = pd.to_numeric(sub[col], errors="coerce")
    if "Volume" in sub.columns:
        sub["Volume"] = pd.to_numeric(sub["Volume"], errors="coerce").fillna(0.0)
    else:
        sub["Volume"] = 0.0

    sub = sub.dropna(subset=["Open", "High", "Low", "Close"])
    sub = sub[sub["Close"] > 0]
    if sub.empty:
        return pd.DataFrame()

    idx = pd.to_datetime(sub.index, errors="coerce")
    valid = idx.notna()
    sub = sub.loc[valid].copy()
    sub["Date"] = idx[valid].strftime("%Y-%m-%d")
    sub = sub.drop_duplicates(subset=["Date"], keep="last")
    return sub[["Date", "Open", "High", "Low", "Close", "Volume"]].reset_index(drop=True)


def _upsert_ohlcv_rows(conn: sqlite3.Connection, symbol: str, df: pd.DataFrame) -> int:
    if df.empty:
        return 0
    rows = [
        (
            symbol,
            str(r.Date),
            float(r.Open),
            float(r.High),
            float(r.Low),
            float(r.Close),
            float(r.Volume),
        )
        for r in df.itertuples(index=False)
    ]
    conn.executemany(
        """
        INSERT OR REPLACE INTO ohlcv (symbol, date, open, high, low, close, volume)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )
    return len(rows)


def _batch_download_and_store(
    conn: sqlite3.Connection,
    db_symbols: list[str],
    period: str,
    seed_date_str: str,
    chunk_size: int = 50,
    log_prefix: str = "[CACHE]",
) -> dict[str, int]:
    """Download OHLCV via yfinance in chunks and upsert into SQLite."""
    stored_counts: dict[str, int] = {}
    if not db_symbols:
        return stored_counts

    total_chunks = (len(db_symbols) + chunk_size - 1) // chunk_size
    for idx in range(0, len(db_symbols), chunk_size):
        chunk = db_symbols[idx : idx + chunk_size]
        chunk_num = (idx // chunk_size) + 1
        yf_map = {
            (NIFTY_TICKER if sym == NIFTY_TICKER else f"{sym}.NS"): sym
            for sym in chunk
        }
        yf_tickers = list(yf_map.keys())
        print(f"      {log_prefix} Downloading {period} chunk {chunk_num}/{total_chunks} ({len(chunk)} symbols)...")
        try:
            raw = yf.download(
                tickers=yf_tickers if len(yf_tickers) > 1 else yf_tickers[0],
                period=period,
                interval="1d",
                group_by="ticker",
                auto_adjust=True,
                threads=True,
                progress=False,
            )
        except Exception as exc:
            print(f"      {log_prefix} Chunk {chunk_num} download error: {exc}")
            raw = pd.DataFrame()

        for yf_t, db_sym in yf_map.items():
            sub_df = _extract_yf_ticker_ohlcv(raw, yf_t)
            cnt = _upsert_ohlcv_rows(conn, db_sym, sub_df)
            stored_counts[db_sym] = cnt
            if period == "2y":
                conn.execute(
                    """
                    INSERT OR REPLACE INTO cache_meta (symbol, last_seeded, bar_count)
                    VALUES (?, ?, ?)
                    """,
                    (db_sym, seed_date_str, cnt),
                )
        conn.commit()
        if chunk_num < total_chunks:
            time.sleep(0.4)

    return stored_counts


def sync_ohlcv_cache(
    bhav_df: pd.DataFrame,
    trading_date: date,
    pb_lookup: Optional[dict[str, dict[str, str]]] = None,
    etf_symbols: Optional[set[str]] = None,
    db_path: Path | str = DEFAULT_CACHE_DB,
    chunk_size: int = 50,
    min_bars: int = 260,
) -> dict[str, Any]:
    """Ensure liquid NSE universe + ^NSEI are seeded/updated in data/ohlcv_cache.db."""
    liq_df = filter_liquid_universe(bhav_df, pb_lookup=pb_lookup, etf_symbols=etf_symbols)
    universe_syms = liq_df["SYMBOL"].tolist()
    trading_date_str = f"{trading_date:%Y-%m-%d}"

    conn = init_cache_db(db_path)
    try:
        cur = conn.execute(
            "SELECT symbol, COUNT(*), MAX(date) FROM ohlcv GROUP BY symbol"
        )
        stats_map: dict[str, tuple[int, Optional[str]]] = {
            row[0]: (int(row[1]), row[2]) for row in cur.fetchall()
        }
        meta_cur = conn.execute("SELECT symbol, last_seeded FROM cache_meta")
        meta_map: dict[str, str] = {
            row[0]: str(row[1]) for row in meta_cur.fetchall() if row[1]
        }

        to_seed: list[str] = []
        to_append: list[Any] = []
        split_resync: list[str] = []

        # Check ^NSEI first
        nifty_cnt, nifty_max = stats_map.get(NIFTY_TICKER, (0, None))
        nifty_need_2y = nifty_cnt < min_bars
        nifty_need_1mo = (not nifty_need_2y) and (nifty_max is None or nifty_max < trading_date_str)
        if nifty_need_2y:
            to_seed.append(NIFTY_TICKER)

        for row in liq_df.itertuples(index=False):
            sym = str(row.SYMBOL)
            cnt, max_d = stats_map.get(sym, (0, None))
            last_seeded = meta_map.get(sym)

            recently_seeded_ipo = False
            if cnt < min_bars and last_seeded:
                try:
                    days_since_seed = (trading_date - date.fromisoformat(last_seeded)).days
                    recently_seeded_ipo = days_since_seed < 14
                except ValueError:
                    recently_seeded_ipo = False

            if cnt < min_bars and not recently_seeded_ipo:
                to_seed.append(sym)
                continue

            # Incremental daily append + >25% split/bonus sanity check
            bhav_close = float(row.CLOSE_PRICE)
            prev_row = conn.execute(
                "SELECT close FROM ohlcv WHERE symbol = ? AND date < ? ORDER BY date DESC LIMIT 1",
                (sym, trading_date_str),
            ).fetchone()
            same_day_row = (
                conn.execute(
                    "SELECT close FROM ohlcv WHERE symbol = ? AND date = ?",
                    (sym, trading_date_str),
                ).fetchone()
                if max_d == trading_date_str
                else None
            )

            jump_detected = False
            if prev_row and prev_row[0] and float(prev_row[0]) > 0:
                if abs(bhav_close - float(prev_row[0])) / float(prev_row[0]) > 0.25:
                    jump_detected = True
            if same_day_row and same_day_row[0] and float(same_day_row[0]) > 0:
                if abs(bhav_close - float(same_day_row[0])) / float(same_day_row[0]) > 0.25:
                    jump_detected = True

            if jump_detected:
                split_resync.append(sym)
                conn.execute("DELETE FROM ohlcv WHERE symbol = ?", (sym,))
                to_seed.append(sym)
            else:
                to_append.append(row)

        if split_resync:
            conn.commit()
            print(
                f"      [CACHE] Split/bonus jump (>25%) detected on {len(split_resync)} ticker(s): "
                f"{', '.join(split_resync[:10])} — re-fetching 2y history cleanly."
            )

        if to_seed:
            _batch_download_and_store(
                conn=conn,
                db_symbols=to_seed,
                period="2y",
                seed_date_str=trading_date_str,
                chunk_size=chunk_size,
            )

        if nifty_need_1mo:
            _batch_download_and_store(
                conn=conn,
                db_symbols=[NIFTY_TICKER],
                period="1mo",
                seed_date_str=trading_date_str,
                chunk_size=1,
            )

        # Upsert today's bhavcopy row for all liquid universe symbols (exact NSE cash OHLCV)
        append_rows = []
        for row in liq_df.itertuples(index=False):
            sym = str(row.SYMBOL)
            o = getattr(row, "OPEN_PRICE", None)
            h = getattr(row, "HIGH_PRICE", None)
            l = getattr(row, "LOW_PRICE", None)
            c = getattr(row, "CLOSE_PRICE", None)
            v = getattr(row, "TTL_TRD_QNTY", 0.0)
            if any(pd.isna(x) for x in (o, h, l, c)) or float(c) <= 0:
                continue
            vol_val = 0.0 if pd.isna(v) else float(v)
            append_rows.append((sym, trading_date_str, float(o), float(h), float(l), float(c), vol_val))

        if append_rows:
            conn.executemany(
                """
                INSERT OR REPLACE INTO ohlcv (symbol, date, open, high, low, close, volume)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                append_rows,
            )
            conn.commit()

        return {
            "db_path": str(db_path),
            "trading_date": trading_date_str,
            "universe_count": len(universe_syms),
            "seeded_count": len(to_seed),
            "appended_count": len(append_rows),
            "split_resynced": split_resync,
            "universe_df": liq_df,
        }
    finally:
        conn.close()


def load_cached_ohlcv(
    symbols: Optional[list[str]] = None,
    lookback_bars: int = 300,
    db_path: Path | str = DEFAULT_CACHE_DB,
) -> dict[str, pd.DataFrame]:
    """Load cached OHLCV DataFrames ordered by date ascending."""
    path = Path(db_path)
    if not path.exists():
        return {}

    conn = sqlite3.connect(str(path))
    try:
        if symbols:
            clean_syms = sorted({str(s).strip().upper() for s in symbols if str(s).strip()})
            if not clean_syms:
                return {}
            placeholders = ",".join("?" for _ in clean_syms)
            query = (
                f"SELECT symbol, date, open, high, low, close, volume FROM ohlcv "
                f"WHERE symbol IN ({placeholders}) ORDER BY symbol ASC, date ASC"
            )
            df = pd.read_sql_query(query, conn, params=clean_syms)
        else:
            df = pd.read_sql_query(
                "SELECT symbol, date, open, high, low, close, volume FROM ohlcv ORDER BY symbol ASC, date ASC",
                conn,
            )
    finally:
        conn.close()

    if df.empty:
        return {}

    out: dict[str, pd.DataFrame] = {}
    for sym, grp in df.groupby("symbol", sort=False):
        sub = grp[["date", "open", "high", "low", "close", "volume"]].copy()
        if lookback_bars and len(sub) > lookback_bars:
            sub = sub.iloc[-lookback_bars:]
        sub = sub.rename(
            columns={
                "date": "Date",
                "open": "Open",
                "high": "High",
                "low": "Low",
                "close": "Close",
                "volume": "Volume",
            }
        ).reset_index(drop=True)
        out[str(sym)] = sub
    return out
