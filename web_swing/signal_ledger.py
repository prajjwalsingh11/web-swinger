"""SQLite signal ledger and strict forward-only backtester with friction/slippage."""

from __future__ import annotations

import math
import re
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional

import pandas as pd
import yfinance as yf

from .gate1_filter import build_bhavcopy_lookup
from .nse_client import _parse_bhavcopy_df
from .technical_filter import _extract_ticker_df

STATUTORY_COST_PCT = 0.30
SLIPPAGE_STRESS_PCT = 0.40
SANITY_JUMP_PCT = 25.0

SNIPER_REGIME_RE = re.compile(r"\*\*Regime:\*\*\s*\*\*(GREEN|YELLOW|RED)", re.IGNORECASE)
PROMPT_ATR_RE = re.compile(
    r"ATR\(14\):\s*₹([\d.]+).*?1\.5x ATR SL:\s*₹([\d.]+)\s*\|\s*2\.0x ATR SL:\s*₹([\d.]+)"
)
PROMPT_PIVOT_RE = re.compile(r"60D Pivot:\s*₹([\d.]+)")
PROMPT_DELIV_RE = re.compile(r"Delivery:\s*([\d.]+)%")

KNOWN_TAGS = (
    "SW-VCP",
    "SW-EARNINGS",
    "SW-POCKET",
    "SW-MAUR",
    "SW-NOSUPPLY",
    "SW-BREAKOUT",
    "RADAR-RS",
    "ORDER WIN",
    "RESULT/UPDATE",
    "3+ SECTOR",
)


def init_ledger_db(db_path: Path | str = Path("data/signal_ledger.db")) -> Path:
    """Create SQLite ledger tables if they do not exist."""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS signals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                signal_date TEXT NOT NULL,
                symbol TEXT NOT NULL,
                score INTEGER NOT NULL,
                tags TEXT,
                sector TEXT,
                regime TEXT,
                signal_close REAL NOT NULL,
                pivot_60d REAL,
                atr14 REAL,
                sl_15x REAL,
                sl_175x REAL,
                sl_20x REAL,
                deliv_pct REAL,
                UNIQUE(signal_date, symbol)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS signal_performance (
                signal_id INTEGER PRIMARY KEY,
                days_elapsed INTEGER NOT NULL,
                pivot_triggered INTEGER NOT NULL,
                trigger_date TEXT,
                entry_price_open REAL,
                mfe_pct REAL,
                mae_pct REAL,
                sl_15x_hit INTEGER NOT NULL,
                sl_175x_hit INTEGER NOT NULL,
                sl_20x_hit INTEGER NOT NULL,
                latest_close REAL,
                gross_open_pct REAL,
                net_open_pct REAL,
                net_open_slip_pct REAL,
                net_pivot_pct REAL,
                net_pivot_slip_pct REAL,
                sanity_flag TEXT,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(signal_id) REFERENCES signals(id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS closed_trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL,
                entry_date TEXT,
                exit_date TEXT NOT NULL,
                entry_price REAL NOT NULL,
                exit_price REAL NOT NULL,
                qty INTEGER NOT NULL,
                gross_pnl_rs REAL NOT NULL,
                gross_pnl_pct REAL NOT NULL,
                net_pnl_rs REAL NOT NULL,
                exit_type TEXT NOT NULL,
                sector TEXT,
                notes TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.commit()
    return path


def record_closed_trade(
    db_path: Path | str,
    symbol: str,
    entry_date: str,
    exit_date: str,
    entry_price: float,
    exit_price: float,
    qty: int,
    exit_type: str,
    sector: str = "Unknown",
    notes: str = "",
) -> dict[str, float]:
    """Insert a realized exit (partial or full) into closed_trades and return P&L metrics."""
    init_ledger_db(db_path)
    gross_pnl_rs = round((exit_price - entry_price) * qty, 2)
    gross_pnl_pct = round(((exit_price - entry_price) / entry_price) * 100.0, 2) if entry_price > 0 else 0.0
    stat_cost_rs = round(((entry_price + exit_price) * qty) * (STATUTORY_COST_PCT / 200.0), 2)
    net_pnl_rs = round(gross_pnl_rs - stat_cost_rs, 2)
    now_iso = datetime.now().isoformat(timespec="seconds")

    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO closed_trades (
                symbol, entry_date, exit_date, entry_price, exit_price, qty,
                gross_pnl_rs, gross_pnl_pct, net_pnl_rs, exit_type, sector, notes, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                symbol.strip().upper(),
                entry_date,
                exit_date,
                round(float(entry_price), 2),
                round(float(exit_price), 2),
                int(qty),
                gross_pnl_rs,
                gross_pnl_pct,
                net_pnl_rs,
                exit_type,
                sector,
                notes,
                now_iso,
            ),
        )
        conn.commit()

    return {
        "gross_pnl_rs": gross_pnl_rs,
        "gross_pnl_pct": gross_pnl_pct,
        "net_pnl_rs": net_pnl_rs,
        "stat_cost_rs": stat_cost_rs,
    }


def _parse_money(cell: str) -> Optional[float]:
    m = re.search(r"([\d,]+(?:\.\d+)?)", str(cell or ""))
    if not m:
        return None
    try:
        val = float(m.group(1).replace(",", ""))
        return val if math.isfinite(val) else None
    except ValueError:
        return None


def _load_prompt_details(reports_dir: Path, signal_date: str, symbol: str) -> dict[str, Optional[float]]:
    prompt_dir = reports_dir / "prompts" / signal_date
    out: dict[str, Optional[float]] = {"atr14": None, "sl_15x": None, "sl_20x": None, "pivot": None, "deliv": None}
    if not prompt_dir.exists():
        return out
    for pfile in prompt_dir.glob(f"*_{symbol}_S*.txt"):
        txt = pfile.read_text(encoding="utf-8", errors="ignore")
        m_atr = PROMPT_ATR_RE.search(txt)
        if m_atr:
            out["atr14"] = float(m_atr.group(1))
            out["sl_15x"] = float(m_atr.group(2))
            out["sl_20x"] = float(m_atr.group(3))
        m_piv = PROMPT_PIVOT_RE.search(txt)
        if m_piv:
            out["pivot"] = float(m_piv.group(1))
        m_del = PROMPT_DELIV_RE.search(txt)
        if m_del:
            out["deliv"] = float(m_del.group(1))
        break
    return out


def seed_existing_sniper_reports(
    db_path: Path | str = Path("data/signal_ledger.db"),
    reports_dir: Path | str = Path("reports"),
) -> int:
    """Idempotently seed historical YYYY-MM-DD_sniper.md files into signals table."""
    db_file = init_ledger_db(db_path)
    rep_dir = Path(reports_dir)
    if not rep_dir.exists():
        return 0

    inserted = 0
    sniper_files = sorted(rep_dir.glob("*_sniper.md"))
    with sqlite3.connect(db_file) as conn:
        for sfile in sniper_files:
            m_dt = re.match(r"^(\d{4}-\d{2}-\d{2})_sniper\.md$", sfile.name)
            if not m_dt:
                continue
            signal_date = m_dt.group(1)
            text = sfile.read_text(encoding="utf-8", errors="ignore")

            m_reg = SNIPER_REGIME_RE.search(text)
            regime = m_reg.group(1).upper() if m_reg else "UNKNOWN"

            in_section3 = False
            for line in text.splitlines():
                stripped = line.strip()
                if stripped.startswith("## 3. Final Sniper Candidates"):
                    in_section3 = True
                    continue
                if in_section3 and stripped.startswith("## "):
                    break
                if not in_section3 or not stripped.startswith("|"):
                    continue
                if stripped.startswith("| Symbol") or stripped.startswith("| :---"):
                    continue

                cells = [c.strip() for c in stripped.strip("|").split("|")]
                if len(cells) < 9:
                    continue

                sym = cells[0].upper()
                if not sym or sym == "SYMBOL":
                    continue
                try:
                    score = int(cells[1])
                except ValueError:
                    continue
                tags = cells[2]
                sector = cells[3]
                close_val = _parse_money(cells[4])
                pivot_val = _parse_money(cells[6])
                sl_15x = _parse_money(cells[7])
                # Handle both 9-column (Phase 4A) and 10-column (Phase 4B w/ Qty) tables
                deliv_cell = cells[9] if len(cells) >= 10 else cells[8]
                deliv_pct = _parse_money(deliv_cell)

                if close_val is None:
                    continue

                p_details = _load_prompt_details(rep_dir, signal_date, sym)
                atr14 = p_details["atr14"]
                if atr14 is None and sl_15x is not None and close_val > sl_15x:
                    atr14 = round((close_val - sl_15x) / 1.5, 4)

                sl_15x_final = p_details["sl_15x"] or sl_15x
                sl_20x_final = p_details["sl_20x"]
                if sl_20x_final is None and atr14 is not None:
                    sl_20x_final = round(close_val - 2.0 * atr14, 2)
                sl_175x_final = round(close_val - 1.75 * atr14, 2) if atr14 is not None else None
                pivot_final = p_details["pivot"] or pivot_val
                deliv_final = p_details["deliv"] if p_details["deliv"] is not None else deliv_pct

                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO signals (
                        signal_date, symbol, score, tags, sector, regime,
                        signal_close, pivot_60d, atr14, sl_15x, sl_175x, sl_20x, deliv_pct
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        signal_date,
                        sym,
                        score,
                        tags,
                        sector,
                        regime,
                        close_val,
                        pivot_final,
                        atr14,
                        sl_15x_final,
                        sl_175x_final,
                        sl_20x_final,
                        deliv_final,
                    ),
                )
                if cur.rowcount > 0:
                    inserted += 1
        conn.commit()
    return inserted


def record_sniper_signals(
    db_path: Path | str,
    signal_date: date,
    regime: str,
    sniper_candidates: list[dict[str, Any]],
    tech_map: dict[str, dict[str, Any]],
    shield_map: dict[str, dict[str, Any]],
) -> int:
    """Upsert today's Top-8 Sniper candidates into the SQLite signals table."""
    db_file = init_ledger_db(db_path)
    sig_dt_str = f"{signal_date:%Y-%m-%d}"
    regime_code = (regime or "UNKNOWN").upper()

    count = 0
    with sqlite3.connect(db_file) as conn:
        for cand in sniper_candidates:
            sym = cand["symbol"]
            tech = tech_map.get(sym) or {}
            ev_flags = (shield_map.get(sym) or {}).get("flags") or []
            tags = cand["tags_and_catalysts"] + (f" {' '.join(ev_flags)}" if ev_flags else "")
            close_val = cand.get("close")
            if close_val is None:
                continue

            atr14 = tech.get("atr_14")
            sl_15x = tech.get("sl_1_5x_atr")
            sl_20x = tech.get("sl_2_0x_atr")
            sl_175x = (
                round(float(close_val) - 1.75 * float(atr14), 2)
                if atr14 is not None
                else None
            )

            conn.execute(
                """
                INSERT INTO signals (
                    signal_date, symbol, score, tags, sector, regime,
                    signal_close, pivot_60d, atr14, sl_15x, sl_175x, sl_20x, deliv_pct
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(signal_date, symbol) DO UPDATE SET
                    score = excluded.score,
                    tags = excluded.tags,
                    sector = excluded.sector,
                    regime = excluded.regime,
                    signal_close = excluded.signal_close,
                    pivot_60d = excluded.pivot_60d,
                    atr14 = excluded.atr14,
                    sl_15x = excluded.sl_15x,
                    sl_175x = excluded.sl_175x,
                    sl_20x = excluded.sl_20x,
                    deliv_pct = excluded.deliv_pct
                """,
                (
                    sig_dt_str,
                    sym,
                    int(cand["score"]),
                    tags,
                    str(cand.get("sector") or "Unknown"),
                    regime_code,
                    float(close_val),
                    tech.get("pivot_high_60d"),
                    atr14,
                    sl_15x,
                    sl_175x,
                    sl_20x,
                    cand.get("deliv_pct"),
                ),
            )
            count += 1
        conn.commit()
    return count


def _load_local_bhavcopies(raw_dir: Path) -> dict[str, dict[str, dict[str, Any]]]:
    """Load all local sec_bhavdata_full_*.csv keyed by actual DATE1 YYYY-MM-DD."""
    by_date: dict[str, dict[str, dict[str, Any]]] = {}
    if not raw_dir.exists():
        return by_date

    for csv_path in sorted(raw_dir.glob("sec_bhavdata_full_*.csv")):
        try:
            df, actual_dt = _parse_bhavcopy_df(csv_path)
            dt_str = f"{actual_dt:%Y-%m-%d}"
            by_date[dt_str] = build_bhavcopy_lookup(df)
        except Exception:
            continue
    return by_date


def _fetch_yfinance_bars(symbols: list[str], start_dt_str: str) -> dict[str, dict[str, dict[str, float]]]:
    """Fallback OHLC bars from yfinance for dates missing from local bhavcopy CSVs."""
    if not symbols:
        return {}
    yf_tickers = [f"{s}.NS" for s in symbols]
    try:
        raw = yf.download(
            tickers=yf_tickers,
            start=start_dt_str,
            interval="1d",
            group_by="ticker",
            auto_adjust=False,
            threads=True,
            progress=False,
            multi_level_index=False if len(yf_tickers) == 1 else True,
        )
    except Exception:
        return {}

    out: dict[str, dict[str, dict[str, float]]] = {}
    for sym, yf_t in zip(symbols, yf_tickers):
        sub = _extract_ticker_df(raw, yf_t) if isinstance(raw.columns, pd.MultiIndex) else raw.copy()
        if sub.empty:
            continue
        sub.columns = [str(c).strip() for c in sub.columns]
        if not {"Open", "High", "Low", "Close"}.issubset(sub.columns):
            continue
        sub.index = pd.to_datetime(sub.index, errors="coerce")
        sub = sub[sub.index.notna()]
        sym_map: dict[str, dict[str, float]] = {}
        for idx, row in sub.iterrows():
            dt_str = idx.strftime("%Y-%m-%d")
            try:
                o = float(row["Open"])
                h = float(row["High"])
                l = float(row["Low"])
                c = float(row["Close"])
                if all(math.isfinite(x) and x > 0 for x in (o, h, l, c)):
                    sym_map[dt_str] = {"OPEN_PRICE": o, "HIGH_PRICE": h, "LOW_PRICE": l, "CLOSE_PRICE": c}
            except Exception:
                continue
        if sym_map:
            out[sym] = sym_map
    return out


def evaluate_ledger_performance(
    db_path: Path | str = Path("data/signal_ledger.db"),
    raw_dir: Path | str = Path("data/raw"),
    use_yf_fallback: bool = True,
) -> int:
    """Evaluate strict forward-only performance for all signals in SQLite ledger."""
    db_file = init_ledger_db(db_path)
    bhav_by_date = _load_local_bhavcopies(Path(raw_dir))

    with sqlite3.connect(db_file) as conn:
        conn.row_factory = sqlite3.Row
        sig_rows = conn.execute("SELECT * FROM signals ORDER BY signal_date ASC, id ASC").fetchall()

    if not sig_rows:
        return 0

    min_sig_dt = min(r["signal_date"] for r in sig_rows)
    all_syms = sorted({r["symbol"] for r in sig_rows})

    yf_bars: dict[str, dict[str, dict[str, float]]] = {}
    if use_yf_fallback:
        yf_bars = _fetch_yfinance_bars(all_syms, min_sig_dt)

    # Collect union of known trading dates across bhavcopies + yfinance
    all_dates_set = set(bhav_by_date.keys())
    for sym_map in yf_bars.values():
        all_dates_set.update(sym_map.keys())
    all_dates = sorted(all_dates_set)

    now_iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    updated = 0

    with sqlite3.connect(db_file) as conn:
        for sig in sig_rows:
            sig_id = sig["id"]
            sig_dt = sig["signal_date"]
            sym = sig["symbol"]
            sig_close = float(sig["signal_close"])
            pivot_60d = sig["pivot_60d"]
            sl_15x = sig["sl_15x"]
            sl_175x = sig["sl_175x"]
            sl_20x = sig["sl_20x"]

            # Strict forward-only sessions (no look-ahead)
            fwd_bars: list[tuple[str, dict[str, float]]] = []
            for d in all_dates:
                if d <= sig_dt:
                    continue
                bar = (bhav_by_date.get(d) or {}).get(sym) or (yf_bars.get(sym) or {}).get(d)
                if not bar:
                    continue
                o = bar.get("OPEN_PRICE")
                h = bar.get("HIGH_PRICE")
                l = bar.get("LOW_PRICE")
                c = bar.get("CLOSE_PRICE")
                if any(x is None or pd.isna(x) or float(x) <= 0 for x in (o, h, l, c)):
                    continue
                fwd_bars.append(
                    (
                        d,
                        {
                            "open": float(o),
                            "high": float(h),
                            "low": float(l),
                            "close": float(c),
                        },
                    )
                )

            if not fwd_bars:
                continue

            days_elapsed = len(fwd_bars)
            entry_open = fwd_bars[0][1]["open"]
            latest_close = fwd_bars[-1][1]["close"]

            max_high = max(b["high"] for _, b in fwd_bars)
            min_low = min(b["low"] for _, b in fwd_bars)
            mfe_pct = ((max_high - entry_open) / entry_open) * 100.0
            mae_pct = ((min_low - entry_open) / entry_open) * 100.0

            sl_15x_hit = 1 if (sl_15x is not None and min_low <= float(sl_15x)) else 0
            sl_175x_hit = 1 if (sl_175x is not None and min_low <= float(sl_175x)) else 0
            sl_20x_hit = 1 if (sl_20x is not None and min_low <= float(sl_20x)) else 0

            gross_open_pct = ((latest_close - entry_open) / entry_open) * 100.0
            net_open_pct = gross_open_pct - STATUTORY_COST_PCT
            net_open_slip_pct = gross_open_pct - STATUTORY_COST_PCT - SLIPPAGE_STRESS_PCT

            pivot_triggered = 0
            trigger_date: Optional[str] = None
            net_pivot_pct: Optional[float] = None
            net_pivot_slip_pct: Optional[float] = None

            if pivot_60d is not None and float(pivot_60d) > 0:
                piv = float(pivot_60d)
                for d, b in fwd_bars:
                    if b["high"] >= piv:
                        pivot_triggered = 1
                        trigger_date = d
                        piv_entry = b["open"] if b["open"] >= piv else piv
                        gross_piv = ((latest_close - piv_entry) / piv_entry) * 100.0
                        net_pivot_pct = gross_piv - STATUTORY_COST_PCT
                        net_pivot_slip_pct = gross_piv - STATUTORY_COST_PCT - SLIPPAGE_STRESS_PCT
                        break

            # Sanity flag for single-day >25% move (possible split/bonus)
            sanity_flag: Optional[str] = None
            prev_c = sig_close
            for d, b in fwd_bars:
                jump_pct = abs((b["close"] - prev_c) / prev_c) * 100.0
                if jump_pct > SANITY_JUMP_PCT:
                    sanity_flag = f"JUMP_{jump_pct:.1f}PCT_{d}"
                    break
                prev_c = b["close"]

            conn.execute(
                """
                INSERT INTO signal_performance (
                    signal_id, days_elapsed, pivot_triggered, trigger_date,
                    entry_price_open, mfe_pct, mae_pct,
                    sl_15x_hit, sl_175x_hit, sl_20x_hit,
                    latest_close, gross_open_pct, net_open_pct, net_open_slip_pct,
                    net_pivot_pct, net_pivot_slip_pct, sanity_flag, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(signal_id) DO UPDATE SET
                    days_elapsed = excluded.days_elapsed,
                    pivot_triggered = excluded.pivot_triggered,
                    trigger_date = excluded.trigger_date,
                    entry_price_open = excluded.entry_price_open,
                    mfe_pct = excluded.mfe_pct,
                    mae_pct = excluded.mae_pct,
                    sl_15x_hit = excluded.sl_15x_hit,
                    sl_175x_hit = excluded.sl_175x_hit,
                    sl_20x_hit = excluded.sl_20x_hit,
                    latest_close = excluded.latest_close,
                    gross_open_pct = excluded.gross_open_pct,
                    net_open_pct = excluded.net_open_pct,
                    net_open_slip_pct = excluded.net_open_slip_pct,
                    net_pivot_pct = excluded.net_pivot_pct,
                    net_pivot_slip_pct = excluded.net_pivot_slip_pct,
                    sanity_flag = excluded.sanity_flag,
                    updated_at = excluded.updated_at
                """,
                (
                    sig_id,
                    days_elapsed,
                    pivot_triggered,
                    trigger_date,
                    round(entry_open, 2),
                    round(mfe_pct, 2),
                    round(mae_pct, 2),
                    sl_15x_hit,
                    sl_175x_hit,
                    sl_20x_hit,
                    round(latest_close, 2),
                    round(gross_open_pct, 2),
                    round(net_open_pct, 2),
                    round(net_open_slip_pct, 2),
                    round(net_pivot_pct, 2) if net_pivot_pct is not None else None,
                    round(net_pivot_slip_pct, 2) if net_pivot_slip_pct is not None else None,
                    sanity_flag,
                    now_iso,
                ),
            )
            updated += 1
        conn.commit()
    return updated


def _aggregate_cohort(rows: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(rows)
    evaluated = [r for r in rows if (r.get("days_elapsed") or 0) > 0]
    n_eval = len(evaluated)
    if n_eval == 0:
        return {
            "total": total,
            "evaluated": 0,
            "pivot_triggers": 0,
            "pivot_trigger_rate_pct": None,
            "sl_15x_rate_pct": None,
            "sl_175x_rate_pct": None,
            "sl_20x_rate_pct": None,
            "avg_mfe_pct": None,
            "avg_mae_pct": None,
            "avg_gross_open_pct": None,
            "avg_net_open_pct": None,
            "avg_net_open_slip_pct": None,
            "avg_net_pivot_pct": None,
            "avg_net_pivot_slip_pct": None,
            "win_rate_net_open_pct": None,
            "win_rate_net_pivot_pct": None,
            "sanity_flags": 0,
        }

    piv_rows = [r for r in evaluated if r.get("pivot_triggered") == 1]
    n_piv = len(piv_rows)

    def _mean(vals: list[Optional[float]]) -> Optional[float]:
        clean = [float(v) for v in vals if v is not None]
        return round(sum(clean) / len(clean), 2) if clean else None

    return {
        "total": total,
        "evaluated": n_eval,
        "pivot_triggers": n_piv,
        "pivot_trigger_rate_pct": round((n_piv / n_eval) * 100.0, 1),
        "sl_15x_rate_pct": round((sum(r["sl_15x_hit"] for r in evaluated) / n_eval) * 100.0, 1),
        "sl_175x_rate_pct": round((sum(r["sl_175x_hit"] for r in evaluated) / n_eval) * 100.0, 1),
        "sl_20x_rate_pct": round((sum(r["sl_20x_hit"] for r in evaluated) / n_eval) * 100.0, 1),
        "avg_mfe_pct": _mean([r["mfe_pct"] for r in evaluated]),
        "avg_mae_pct": _mean([r["mae_pct"] for r in evaluated]),
        "avg_gross_open_pct": _mean([r["gross_open_pct"] for r in evaluated]),
        "avg_net_open_pct": _mean([r["net_open_pct"] for r in evaluated]),
        "avg_net_open_slip_pct": _mean([r["net_open_slip_pct"] for r in evaluated]),
        "avg_net_pivot_pct": _mean([r["net_pivot_pct"] for r in piv_rows]),
        "avg_net_pivot_slip_pct": _mean([r["net_pivot_slip_pct"] for r in piv_rows]),
        "win_rate_net_open_pct": round(
            (sum(1 for r in evaluated if (r["net_open_pct"] or -999) > 0) / n_eval) * 100.0, 1
        ),
        "win_rate_net_pivot_pct": (
            round((sum(1 for r in piv_rows if (r["net_pivot_pct"] or -999) > 0) / n_piv) * 100.0, 1)
            if n_piv > 0
            else None
        ),
        "sanity_flags": sum(1 for r in evaluated if r.get("sanity_flag")),
    }


def get_ledger_summary(
    db_path: Path | str = Path("data/signal_ledger.db"),
    window_days: int = 30,
) -> dict[str, Any]:
    """Return Raw, Deduplicated Unique-Symbol, and per-tag summaries for rolling 30D window."""
    db_file = init_ledger_db(db_path)
    cutoff_str = f"{(date.today() - timedelta(days=window_days)):%Y-%m-%d}"

    with sqlite3.connect(db_file) as conn:
        conn.row_factory = sqlite3.Row
        rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT s.*, p.days_elapsed, p.pivot_triggered, p.trigger_date,
                       p.entry_price_open, p.mfe_pct, p.mae_pct,
                       p.sl_15x_hit, p.sl_175x_hit, p.sl_20x_hit,
                       p.latest_close, p.gross_open_pct, p.net_open_pct, p.net_open_slip_pct,
                       p.net_pivot_pct, p.net_pivot_slip_pct, p.sanity_flag
                FROM signals s
                LEFT JOIN signal_performance p ON s.id = p.signal_id
                WHERE s.signal_date >= ?
                ORDER BY s.signal_date ASC, s.score DESC, s.symbol ASC
                """,
                (cutoff_str,),
            ).fetchall()
        ]

    # Deduplicated Unique Symbols: first appearance per symbol in the rolling 30D window
    unique_rows: list[dict[str, Any]] = []
    seen_syms: set[str] = set()
    for r in rows:
        if r["symbol"] not in seen_syms:
            seen_syms.add(r["symbol"])
            unique_rows.append(r)

    per_tag: dict[str, dict[str, Any]] = {}
    for tag in KNOWN_TAGS:
        matched_raw = [r for r in rows if tag in (r.get("tags") or "").upper()]
        matched_uniq = [r for r in unique_rows if tag in (r.get("tags") or "").upper()]
        if matched_raw:
            per_tag[tag] = {
                "raw": _aggregate_cohort(matched_raw),
                "unique": _aggregate_cohort(matched_uniq),
            }

    return {
        "window_days": window_days,
        "statutory_cost_pct": STATUTORY_COST_PCT,
        "slippage_stress_pct": SLIPPAGE_STRESS_PCT,
        "raw": _aggregate_cohort(rows),
        "unique": _aggregate_cohort(unique_rows),
        "per_tag": per_tag,
        "rows": rows,
        "unique_rows": unique_rows,
    }


def format_ledger_audit_text(summary: dict[str, Any]) -> str:
    """Format full --audit-ledger terminal breakdown."""
    raw = summary["raw"]
    uniq = summary["unique"]
    cost = summary["statutory_cost_pct"]
    stress = cost + summary["slippage_stress_pct"]

    def _fmt(v: Optional[float], suffix: str = "%", signed: bool = False) -> str:
        if v is None:
            return "N/A"
        return f"{v:+.2f}{suffix}" if signed else f"{v:.1f}{suffix}" if suffix == "%" else f"{v:.2f}"

    lines = [
        f"=== FORWARD SIGNAL LEDGER AUDIT (Last {summary['window_days']}D | Statutory -{cost:.2f}% | Stress -{stress:.2f}%) ===",
        "",
        "1) COHORT SUMMARY (Strict Forward-Only, trading_date > signal_date)",
        (
            f"   ALL RAW SIGNALS : Total={raw['total']} | Eval={raw['evaluated']} | "
            f"PivotTrig={raw['pivot_triggers']} ({_fmt(raw['pivot_trigger_rate_pct'])}) | "
            f"SL(1.5/1.75/2.0x)={_fmt(raw['sl_15x_rate_pct'])} / {_fmt(raw['sl_175x_rate_pct'])} / {_fmt(raw['sl_20x_rate_pct'])}"
        ),
        (
            f"                     AvgMFE={_fmt(raw['avg_mfe_pct'], signed=True)} | AvgMAE={_fmt(raw['avg_mae_pct'], signed=True)} | "
            f"NetOpen={_fmt(raw['avg_net_open_pct'], signed=True)} (Stress {_fmt(raw['avg_net_open_slip_pct'], signed=True)}) | "
            f"NetPivot={_fmt(raw['avg_net_pivot_pct'], signed=True)} (Stress {_fmt(raw['avg_net_pivot_slip_pct'], signed=True)}) | "
            f"WinRate(Open/Piv)={_fmt(raw['win_rate_net_open_pct'])} / {_fmt(raw['win_rate_net_pivot_pct'])}"
        ),
        (
            f"   UNIQUE SYMBOLS  : Total={uniq['total']} | Eval={uniq['evaluated']} | "
            f"PivotTrig={uniq['pivot_triggers']} ({_fmt(uniq['pivot_trigger_rate_pct'])}) | "
            f"SL(1.5/1.75/2.0x)={_fmt(uniq['sl_15x_rate_pct'])} / {_fmt(uniq['sl_175x_rate_pct'])} / {_fmt(uniq['sl_20x_rate_pct'])}"
        ),
        (
            f"                     AvgMFE={_fmt(uniq['avg_mfe_pct'], signed=True)} | AvgMAE={_fmt(uniq['avg_mae_pct'], signed=True)} | "
            f"NetOpen={_fmt(uniq['avg_net_open_pct'], signed=True)} (Stress {_fmt(uniq['avg_net_open_slip_pct'], signed=True)}) | "
            f"NetPivot={_fmt(uniq['avg_net_pivot_pct'], signed=True)} (Stress {_fmt(uniq['avg_net_pivot_slip_pct'], signed=True)}) | "
            f"WinRate(Open/Piv)={_fmt(uniq['win_rate_net_open_pct'])} / {_fmt(uniq['win_rate_net_pivot_pct'])}"
        ),
        f"   Sanity Flags (>25% single-day jump): Raw={raw['sanity_flags']}, Unique={uniq['sanity_flags']}",
        "",
        "2) PER-TAG BREAKDOWN (Unique Symbols / Raw Signals)",
    ]

    for tag, cohorts in summary.get("per_tag", {}).items():
        u = cohorts["unique"]
        r = cohorts["raw"]
        lines.append(
            f"   {tag:<14} | Uniq={u['evaluated']:2d}/{u['total']:2d} (Raw={r['evaluated']:2d}) | "
            f"WinOpen={_fmt(u['win_rate_net_open_pct']):>5} | "
            f"NetOpen={_fmt(u['avg_net_open_pct'], signed=True):>7} (Stress {_fmt(u['avg_net_open_slip_pct'], signed=True):>7}) | "
            f"MFE={_fmt(u['avg_mfe_pct'], signed=True):>7} | MAE={_fmt(u['avg_mae_pct'], signed=True):>7} | "
            f"SL2.0x={_fmt(u['sl_20x_rate_pct']):>5}"
        )

    return "\n".join(lines)
