"""Position sizing calculator and open-trade trailing-stop monitor."""

from __future__ import annotations

import csv
import json
import math
from pathlib import Path
from typing import Any, Optional

import pandas as pd
import yfinance as yf

from .technical_filter import _compute_metrics_for_df, _extract_ticker_df

DEFAULT_RISK_CONFIG = {
    "trading_capital": 500000.0,
    "risk_per_trade_pct": 1.0,
    "max_position_pct": 20.0,
    "max_portfolio_heat_pct": 5.0,
    "max_per_sector": 2.0,
}


def load_risk_config(config_path: Path | str = Path("config/risk.json")) -> dict[str, Any]:
    """Load trading capital and risk parameters from config/risk.json."""
    cfg: dict[str, Any] = dict(DEFAULT_RISK_CONFIG)
    cfg["observation_mode"] = True
    path = Path(config_path)
    if not path.exists():
        return cfg
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for key in DEFAULT_RISK_CONFIG:
                if key in raw and raw[key] is not None:
                    cfg[key] = float(raw[key])
            if "observation_mode" in raw and raw["observation_mode"] is not None:
                cfg["observation_mode"] = bool(raw["observation_mode"])
    except Exception:
        pass
    return cfg


def calculate_position_size(
    close: Optional[float],
    stop_loss: Optional[float],
    regime: str,
    risk_cfg: dict[str, float],
) -> tuple[int, float]:
    """Return (qty, risk_rupees) scaled by Market Regime and capped by max_position_pct."""
    if close is None or stop_loss is None or close <= 0 or stop_loss <= 0:
        return 0, 0.0

    capital = float(risk_cfg.get("trading_capital", 500000.0))
    base_risk_pct = float(risk_cfg.get("risk_per_trade_pct", 1.0))
    max_pos_pct = float(risk_cfg.get("max_position_pct", 20.0))

    regime_upper = (regime or "YELLOW").upper()
    if regime_upper == "RED":
        return 0, 0.0
    scale = 0.5 if regime_upper == "YELLOW" else 1.0

    eff_risk_rs = capital * ((base_risk_pct * scale) / 100.0)
    risk_per_share = close - stop_loss
    if eff_risk_rs <= 0 or risk_per_share <= 0:
        return 0, 0.0

    raw_qty = math.floor(eff_risk_rs / risk_per_share)
    max_alloc_qty = math.floor((capital * (max_pos_pct / 100.0)) / close)
    qty = max(0, min(raw_qty, max_alloc_qty))
    return qty, round(qty * risk_per_share, 0)


def _to_float(val: Any) -> Optional[float]:
    s = str(val or "").strip()
    if not s or s.lower() in ("nan", "none", "-"):
        return None
    try:
        num = float(s)
        return num if math.isfinite(num) else None
    except ValueError:
        return None


def monitor_open_positions(
    positions_path: Path | str = Path("data/positions.csv"),
    bhav_lookup: Optional[dict[str, dict[str, Any]]] = None,
) -> list[dict[str, Any]]:
    """Load OPEN rows from data/positions.csv and evaluate SL / trail MA / Target 1 flags."""
    path = Path(positions_path)
    if not path.exists():
        return []

    try:
        df = pd.read_csv(path, dtype=str, comment="#", keep_default_na=False)
    except Exception:
        return []

    if df.empty:
        return []

    df.columns = [str(c).strip() for c in df.columns]
    if "symbol" not in df.columns or "status" not in df.columns:
        return []

    open_rows: list[dict[str, Any]] = []
    for rec in df.to_dict(orient="records"):
        status = str(rec.get("status") or "").strip().upper()
        sym = str(rec.get("symbol") or "").strip().upper()
        if status != "OPEN" or not sym or sym.startswith("#"):
            continue
        open_rows.append(rec)

    if not open_rows:
        return []

    symbols = sorted({str(r["symbol"]).strip().upper() for r in open_rows})
    yf_tickers = [f"{s}.NS" for s in symbols]
    try:
        raw_yf = yf.download(
            tickers=yf_tickers,
            period="6mo",
            interval="1d",
            group_by="ticker",
            auto_adjust=False,
            threads=True,
            progress=False,
        )
    except Exception:
        raw_yf = pd.DataFrame()

    tech_by_sym: dict[str, dict[str, Any]] = {}
    high_by_sym: dict[str, Optional[float]] = {}
    for sym, yf_t in zip(symbols, yf_tickers):
        sub_df = _extract_ticker_df(raw_yf, yf_t)
        tech_by_sym[sym] = _compute_metrics_for_df(sym, sub_df)
        if not sub_df.empty and "High" in sub_df.columns:
            high_s = pd.to_numeric(sub_df["High"], errors="coerce").dropna()
            high_by_sym[sym] = float(high_s.iloc[-1]) if not high_s.empty else None
        else:
            high_by_sym[sym] = None

    monitored: list[dict[str, Any]] = []
    for rec in open_rows:
        sym = str(rec["symbol"]).strip().upper()
        entry_price = _to_float(rec.get("entry_price"))
        qty_val = _to_float(rec.get("qty"))
        hard_sl = _to_float(rec.get("hard_sl"))
        target1 = _to_float(rec.get("target_1"))
        if target1 is None:
            target1 = _to_float(rec.get("target1"))
        trail_key = str(rec.get("trail_ma") or "10EMA").strip().upper() or "10EMA"
        if trail_key not in ("10EMA", "20EMA", "50SMA"):
            trail_key = "10EMA"

        tech = tech_by_sym.get(sym) or {}
        bhav = (bhav_lookup or {}).get(sym) or {}

        close = tech.get("close_yf")
        if close is None and bhav.get("CLOSE_PRICE") is not None:
            try:
                close = float(bhav["CLOSE_PRICE"])
            except Exception:
                close = None

        high = high_by_sym.get(sym)
        if high is None:
            high = close

        if trail_key == "20EMA":
            trail_price = tech.get("ema_20")
        elif trail_key == "50SMA":
            trail_price = tech.get("sma_50")
        else:
            trail_price = tech.get("ema_10")

        flags: list[str] = []
        if close is not None and hard_sl is not None and close <= hard_sl:
            flags.append("EXIT / SL BREACHED")
        if close is not None and trail_price is not None and close < trail_price:
            flags.append(f"TRAIL ALERT (BELOW {trail_key})")
        if (
            target1 is not None
            and hard_sl is not None
            and entry_price is not None
            and hard_sl < entry_price
            and ((high is not None and high >= target1) or (close is not None and close >= target1))
        ):
            flags.append("TARGET 1 HIT — MOVE SL TO COST")

        action_flag = "; ".join(flags) if flags else "HOLD"

        pnl_rs: Optional[float] = None
        pnl_pct: Optional[float] = None
        r_mult: Optional[float] = None
        if close is not None and entry_price is not None and entry_price > 0:
            pnl_pct = ((close - entry_price) / entry_price) * 100.0
            if qty_val is not None:
                pnl_rs = (close - entry_price) * qty_val
            if hard_sl is not None and entry_price > hard_sl:
                r_mult = (close - entry_price) / (entry_price - hard_sl)

        monitored.append(
            {
                "symbol": sym,
                "entry_date": str(rec.get("entry_date") or "").strip(),
                "entry_price": entry_price,
                "qty": int(qty_val) if qty_val is not None else None,
                "hard_sl": hard_sl,
                "target1": target1,
                "trail_ma": trail_key,
                "trail_ma_price": trail_price,
                "close": close,
                "ema_10": tech.get("ema_10"),
                "ema_20": tech.get("ema_20"),
                "sma_50": tech.get("sma_50"),
                "atr_14": tech.get("atr_14"),
                "pnl_rs": pnl_rs,
                "pnl_pct": pnl_pct,
                "r_multiple": r_mult,
                "action": action_flag,
                "notes": str(rec.get("notes") or "").strip(),
            }
        )

    return monitored


POSITION_CSV_FIELDS = [
    "symbol",
    "entry_date",
    "entry_price",
    "qty",
    "hard_sl",
    "trail_sl_eod",
    "target_1",
    "trail_ma",
    "sector",
    "status",
    "notes",
]


def load_active_alerts_file(alerts_path: Path | str) -> dict[str, Any]:
    """Load data/active_alerts.json safely."""
    path = Path(alerts_path)
    if not path.exists():
        return {"generated_date": "", "trading_date": "", "regime": "UNKNOWN", "alerts": []}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            raw.setdefault("alerts", [])
            return raw
    except Exception:
        pass
    return {"generated_date": "", "trading_date": "", "regime": "UNKNOWN", "alerts": []}


def save_observation_mode(risk_path: Path | str, enabled: bool) -> dict[str, Any]:
    """Toggle observation_mode in config/risk.json without dropping existing keys."""
    path = Path(risk_path)
    cfg = load_risk_config(path)
    data: dict[str, Any] = {}
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                data = raw
        except Exception:
            data = {}
    if not data:
        data = dict(cfg)
    data["observation_mode"] = bool(enabled)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return load_risk_config(path)


def read_positions_table(positions_path: Path | str) -> tuple[list[str], list[dict[str, str]]]:
    """Read comment lines and normalized dicts from positions.csv."""
    path = Path(positions_path)
    if not path.exists():
        return [], []
    comments: list[str] = []
    data_lines: list[str] = []
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        if not line.strip():
            continue
        if line.lstrip().startswith("#"):
            comments.append(line)
        else:
            data_lines.append(line)
    if not data_lines:
        return comments, []
    reader = csv.DictReader(data_lines)
    rows: list[dict[str, str]] = []
    for raw in reader:
        rec = {str(k).strip(): str(v or "").strip() for k, v in raw.items() if k is not None}
        if not rec.get("target_1") and rec.get("target1"):
            rec["target_1"] = rec["target1"]
        rows.append(rec)
    return comments, rows


def write_positions_table(
    positions_path: Path | str, comments: list[str], rows: list[dict[str, str]]
) -> None:
    """Persist positions.csv using unified column order while keeping comments."""
    path = Path(positions_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=POSITION_CSV_FIELDS, extrasaction="ignore")
        writer.writeheader()
        for c in comments:
            fh.write(c.rstrip("\r\n") + "\n")
        for r in rows:
            clean = {col: str(r.get(col) or "") for col in POSITION_CSV_FIELDS}
            writer.writerow(clean)


def load_open_positions_rows(positions_path: Path | str) -> list[dict[str, Any]]:
    """Load active open rows from positions.csv (status OPEN or blank) with numeric parsing."""
    _, rows = read_positions_table(positions_path)
    out: list[dict[str, Any]] = []
    for rec in rows:
        sym = str(rec.get("symbol") or "").strip().upper()
        status = str(rec.get("status") or "").strip().upper()
        if not sym or sym.startswith("#") or status not in ("OPEN", ""):
            continue
        entry_price = _to_float(rec.get("entry_price"))
        qty_f = _to_float(rec.get("qty"))
        qty = int(round(qty_f)) if (qty_f is not None and qty_f >= 0) else 0
        hard_sl = _to_float(rec.get("hard_sl"))
        trail_sl_eod = _to_float(rec.get("trail_sl_eod"))
        target_1 = _to_float(rec.get("target_1"))
        if target_1 is None:
            target_1 = _to_float(rec.get("target1"))
        out.append(
            {
                "symbol": sym,
                "entry_date": str(rec.get("entry_date") or "").strip(),
                "entry_price": entry_price,
                "qty": qty,
                "hard_sl": hard_sl,
                "trail_sl_eod": trail_sl_eod,
                "target_1": target_1,
                "sector": str(rec.get("sector") or "Unknown").strip() or "Unknown",
                "status": "OPEN",
                "notes": str(rec.get("notes") or "").strip(),
            }
        )
    return out


def resolve_position_sector(
    symbol: str,
    ledger_db: Optional[Path | str] = Path("data/signal_ledger.db"),
    desk_path: Path | str = Path("data/personal_desk.json"),
    allow_remote: bool = True,
) -> str:
    """
    Resolve a stock's sector cleanly using:
      1. Latest non-empty, non-'Unknown' row in signal_ledger.db (signals table),
      2. Existing repo metadata (personal_desk.json sector, then personal_desk._fetch_yf_fundamentals),
      3. 'Unknown' only if no source resolves it.
    """
    import sqlite3

    sym = (symbol or "").strip().upper()
    if not sym:
        return "Unknown"

    def _clean_sector(val: Any) -> str:
        s = str(val or "").strip()
        if not s or s.lower() in ("unknown", "n/a", "none", "-"):
            return ""
        return s

    # 1. signal_ledger.db latest signal sector
    if ledger_db is not None:
        db_path = Path(ledger_db)
        if db_path.exists():
            try:
                conn = sqlite3.connect(str(db_path), timeout=5)
                try:
                    row = conn.execute(
                        "SELECT sector FROM signals "
                        "WHERE UPPER(symbol) = ? AND sector IS NOT NULL "
                        "AND TRIM(sector) != '' AND LOWER(TRIM(sector)) != 'unknown' "
                        "ORDER BY signal_date DESC, id DESC LIMIT 1",
                        (sym,),
                    ).fetchone()
                    if row:
                        found = _clean_sector(row[0])
                        if found:
                            return found
                finally:
                    conn.close()
            except Exception:
                pass

    # 2a. Reuse stored sector from personal_desk.json if already fetched
    try:
        dp = Path(desk_path)
        if dp.exists():
            raw_desk = json.loads(dp.read_text(encoding="utf-8")) or {}
            it = (raw_desk.get("items") or {}).get(sym)
            if isinstance(it, dict):
                found = _clean_sector(it.get("sector"))
                if found:
                    return found
    except Exception:
        pass

    # 2b. Reuse existing yfinance metadata helper in personal_desk.py
    if allow_remote:
        try:
            from web_swing.personal_desk import _fetch_yf_fundamentals

            fund = _fetch_yf_fundamentals(sym) or {}
            found = _clean_sector(fund.get("sector"))
            if found:
                return found
        except Exception:
            pass

    return "Unknown"
