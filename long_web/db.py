"""SQLite schema and helper operations for the isolated Multibagger Engine."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

DEFAULT_MB_DB = Path("long_web/data/multibagger.db")

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS universe_meta (
    symbol TEXT PRIMARY KEY,
    company_name TEXT,
    isin TEXT,
    sector TEXT,
    basic_industry TEXT,
    is_bfsi INTEGER DEFAULT 0,
    market_cap_cr REAL,
    listing_date TEXT,
    adv_20d_cr REAL,
    avg_deliv_20d REAL,
    surveillance_stage TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS quarterly_financials (
    symbol TEXT NOT NULL,
    period_end TEXT NOT NULL,
    filing_date TEXT,
    revenue_cr REAL,
    ebitda_cr REAL,
    ebit_cr REAL,
    other_income_cr REAL,
    interest_cr REAL,
    pbt_cr REAL,
    tax_cr REAL,
    pat_cr REAL,
    core_pat_cr REAL,
    opm_pct REAL,
    exceptional_cr REAL,
    source TEXT,
    PRIMARY KEY (symbol, period_end)
);

CREATE TABLE IF NOT EXISTS annual_financials (
    symbol TEXT NOT NULL,
    fy_end TEXT NOT NULL,
    revenue_cr REAL,
    ebitda_cr REAL,
    ebit_cr REAL,
    pat_cr REAL,
    cfo_cr REAL,
    capex_cr REAL,
    fcf_cr REAL,
    total_debt_cr REAL,
    cash_cr REAL,
    net_block_cr REAL,
    cwip_cr REAL,
    receivables_cr REAL,
    inventory_cr REAL,
    equity_cr REAL,
    roce_pct REAL,
    roe_pct REAL,
    roa_pct REAL,
    shares_out REAL,
    source TEXT,
    PRIMARY KEY (symbol, fy_end)
);

CREATE TABLE IF NOT EXISTS shareholding_qtr (
    symbol TEXT NOT NULL,
    quarter_end TEXT NOT NULL,
    promoter_pct REAL,
    pledge_pct REAL,
    fii_pct REAL,
    dii_pct REAL,
    mf_pct REAL,
    public_pct REAL,
    retail_pct REAL,
    retail_folios INTEGER,
    marquee_entries_json TEXT,
    PRIMARY KEY (symbol, quarter_end)
);

CREATE TABLE IF NOT EXISTS deals_events (
    symbol TEXT NOT NULL,
    event_date TEXT NOT NULL,
    event_type TEXT NOT NULL,
    net_inst_value_cr REAL,
    detail_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_deals_symbol_date
    ON deals_events(symbol, event_date);

CREATE TABLE IF NOT EXISTS mb_scores (
    run_date TEXT NOT NULL,
    symbol TEXT NOT NULL,
    tracks_matched TEXT,
    horizon_bucket TEXT,
    kill_switch_reason TEXT,
    p1_quant REAL,
    p2_inst REAL,
    p3_forensic REAL,
    p4_val REAL,
    p5_macro REAL,
    p6_dossier REAL,
    total_score REAL,
    max_possible_score REAL,
    tier TEXT,
    weekly_stage2_pass INTEGER DEFAULT 0,
    climax_flag INTEGER DEFAULT 0,
    rr_pe REAL,
    rr_peg REAL,
    rr_ev_ebitda REAL,
    summary_json TEXT,
    PRIMARY KEY (run_date, symbol)
);

CREATE TABLE IF NOT EXISTS symbol_aux (
    symbol TEXT PRIMARY KEY,
    aux_json TEXT,
    last_yf_refresh TEXT,
    last_nse_fin_refresh TEXT,
    last_nse_shp_refresh TEXT,
    last_nse_meta_refresh TEXT,
    last_ann_refresh TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS engine_kv (
    key TEXT PRIMARY KEY,
    value_json TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS llm_dossiers (
    symbol TEXT NOT NULL,
    seq_id TEXT NOT NULL,
    filing_date TEXT,
    doc_type TEXT,
    pdf_url TEXT,
    extracted_json TEXT,
    p6_score REAL,
    say_do_score REAL,
    red_flags_json TEXT,
    model_used TEXT,
    created_at TEXT,
    PRIMARY KEY (symbol, seq_id)
);
"""


def init_db(db_path: Path | str = DEFAULT_MB_DB) -> sqlite3.Connection:
    """Open or create multibagger.db and ensure all tables exist."""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.executescript(SCHEMA_SQL)
    conn.commit()
    return conn


def utc_now_iso() -> str:
    return datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")


def upsert_universe_meta(conn: sqlite3.Connection, row: dict[str, Any]) -> None:
    conn.execute(
        """
        INSERT INTO universe_meta (
            symbol, company_name, isin, sector, basic_industry, is_bfsi,
            market_cap_cr, listing_date, adv_20d_cr, avg_deliv_20d,
            surveillance_stage, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(symbol) DO UPDATE SET
            company_name = COALESCE(excluded.company_name, universe_meta.company_name),
            isin = COALESCE(excluded.isin, universe_meta.isin),
            sector = COALESCE(excluded.sector, universe_meta.sector),
            basic_industry = COALESCE(excluded.basic_industry, universe_meta.basic_industry),
            is_bfsi = COALESCE(excluded.is_bfsi, universe_meta.is_bfsi),
            market_cap_cr = COALESCE(excluded.market_cap_cr, universe_meta.market_cap_cr),
            listing_date = COALESCE(excluded.listing_date, universe_meta.listing_date),
            adv_20d_cr = COALESCE(excluded.adv_20d_cr, universe_meta.adv_20d_cr),
            avg_deliv_20d = COALESCE(excluded.avg_deliv_20d, universe_meta.avg_deliv_20d),
            surveillance_stage = COALESCE(excluded.surveillance_stage, universe_meta.surveillance_stage),
            updated_at = excluded.updated_at
        """,
        (
            row["symbol"],
            row.get("company_name"),
            row.get("isin"),
            row.get("sector"),
            row.get("basic_industry"),
            1 if row.get("is_bfsi") else 0,
            row.get("market_cap_cr"),
            row.get("listing_date"),
            row.get("adv_20d_cr"),
            row.get("avg_deliv_20d"),
            row.get("surveillance_stage"),
            row.get("updated_at") or utc_now_iso(),
        ),
    )


def upsert_quarterly_financials(conn: sqlite3.Connection, rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    conn.executemany(
        """
        INSERT INTO quarterly_financials (
            symbol, period_end, filing_date, revenue_cr, ebitda_cr, ebit_cr,
            other_income_cr, interest_cr, pbt_cr, tax_cr, pat_cr, core_pat_cr,
            opm_pct, exceptional_cr, source
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(symbol, period_end) DO UPDATE SET
            filing_date = COALESCE(excluded.filing_date, quarterly_financials.filing_date),
            revenue_cr = COALESCE(excluded.revenue_cr, quarterly_financials.revenue_cr),
            ebitda_cr = COALESCE(excluded.ebitda_cr, quarterly_financials.ebitda_cr),
            ebit_cr = COALESCE(excluded.ebit_cr, quarterly_financials.ebit_cr),
            other_income_cr = COALESCE(excluded.other_income_cr, quarterly_financials.other_income_cr),
            interest_cr = COALESCE(excluded.interest_cr, quarterly_financials.interest_cr),
            pbt_cr = COALESCE(excluded.pbt_cr, quarterly_financials.pbt_cr),
            tax_cr = COALESCE(excluded.tax_cr, quarterly_financials.tax_cr),
            pat_cr = COALESCE(excluded.pat_cr, quarterly_financials.pat_cr),
            core_pat_cr = COALESCE(excluded.core_pat_cr, quarterly_financials.core_pat_cr),
            opm_pct = COALESCE(excluded.opm_pct, quarterly_financials.opm_pct),
            exceptional_cr = COALESCE(excluded.exceptional_cr, quarterly_financials.exceptional_cr),
            source = excluded.source
        """,
        [
            (
                r["symbol"],
                r["period_end"],
                r.get("filing_date"),
                r.get("revenue_cr"),
                r.get("ebitda_cr"),
                r.get("ebit_cr"),
                r.get("other_income_cr"),
                r.get("interest_cr"),
                r.get("pbt_cr"),
                r.get("tax_cr"),
                r.get("pat_cr"),
                r.get("core_pat_cr"),
                r.get("opm_pct"),
                r.get("exceptional_cr"),
                r.get("source"),
            )
            for r in rows
        ],
    )


def upsert_annual_financials(conn: sqlite3.Connection, rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    conn.executemany(
        """
        INSERT INTO annual_financials (
            symbol, fy_end, revenue_cr, ebitda_cr, ebit_cr, pat_cr,
            cfo_cr, capex_cr, fcf_cr, total_debt_cr, cash_cr,
            net_block_cr, cwip_cr, receivables_cr, inventory_cr, equity_cr,
            roce_pct, roe_pct, roa_pct, shares_out, source
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(symbol, fy_end) DO UPDATE SET
            revenue_cr = COALESCE(excluded.revenue_cr, annual_financials.revenue_cr),
            ebitda_cr = COALESCE(excluded.ebitda_cr, annual_financials.ebitda_cr),
            ebit_cr = COALESCE(excluded.ebit_cr, annual_financials.ebit_cr),
            pat_cr = COALESCE(excluded.pat_cr, annual_financials.pat_cr),
            cfo_cr = COALESCE(excluded.cfo_cr, annual_financials.cfo_cr),
            capex_cr = COALESCE(excluded.capex_cr, annual_financials.capex_cr),
            fcf_cr = COALESCE(excluded.fcf_cr, annual_financials.fcf_cr),
            total_debt_cr = COALESCE(excluded.total_debt_cr, annual_financials.total_debt_cr),
            cash_cr = COALESCE(excluded.cash_cr, annual_financials.cash_cr),
            net_block_cr = COALESCE(excluded.net_block_cr, annual_financials.net_block_cr),
            cwip_cr = COALESCE(excluded.cwip_cr, annual_financials.cwip_cr),
            receivables_cr = COALESCE(excluded.receivables_cr, annual_financials.receivables_cr),
            inventory_cr = COALESCE(excluded.inventory_cr, annual_financials.inventory_cr),
            equity_cr = COALESCE(excluded.equity_cr, annual_financials.equity_cr),
            roce_pct = COALESCE(excluded.roce_pct, annual_financials.roce_pct),
            roe_pct = COALESCE(excluded.roe_pct, annual_financials.roe_pct),
            roa_pct = COALESCE(excluded.roa_pct, annual_financials.roa_pct),
            shares_out = COALESCE(excluded.shares_out, annual_financials.shares_out),
            source = excluded.source
        """,
        [
            (
                r["symbol"],
                r["fy_end"],
                r.get("revenue_cr"),
                r.get("ebitda_cr"),
                r.get("ebit_cr"),
                r.get("pat_cr"),
                r.get("cfo_cr"),
                r.get("capex_cr"),
                r.get("fcf_cr"),
                r.get("total_debt_cr"),
                r.get("cash_cr"),
                r.get("net_block_cr"),
                r.get("cwip_cr"),
                r.get("receivables_cr"),
                r.get("inventory_cr"),
                r.get("equity_cr"),
                r.get("roce_pct"),
                r.get("roe_pct"),
                r.get("roa_pct"),
                r.get("shares_out"),
                r.get("source"),
            )
            for r in rows
        ],
    )


def upsert_shareholding_qtr(conn: sqlite3.Connection, rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    conn.executemany(
        """
        INSERT INTO shareholding_qtr (
            symbol, quarter_end, promoter_pct, pledge_pct, fii_pct, dii_pct,
            mf_pct, public_pct, retail_pct, retail_folios, marquee_entries_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(symbol, quarter_end) DO UPDATE SET
            promoter_pct = COALESCE(excluded.promoter_pct, shareholding_qtr.promoter_pct),
            pledge_pct = COALESCE(excluded.pledge_pct, shareholding_qtr.pledge_pct),
            fii_pct = COALESCE(excluded.fii_pct, shareholding_qtr.fii_pct),
            dii_pct = COALESCE(excluded.dii_pct, shareholding_qtr.dii_pct),
            mf_pct = COALESCE(excluded.mf_pct, shareholding_qtr.mf_pct),
            public_pct = COALESCE(excluded.public_pct, shareholding_qtr.public_pct),
            retail_pct = COALESCE(excluded.retail_pct, shareholding_qtr.retail_pct),
            retail_folios = COALESCE(excluded.retail_folios, shareholding_qtr.retail_folios),
            marquee_entries_json = COALESCE(excluded.marquee_entries_json, shareholding_qtr.marquee_entries_json)
        """,
        [
            (
                r["symbol"],
                r["quarter_end"],
                r.get("promoter_pct"),
                r.get("pledge_pct"),
                r.get("fii_pct"),
                r.get("dii_pct"),
                r.get("mf_pct"),
                r.get("public_pct"),
                r.get("retail_pct"),
                r.get("retail_folios"),
                json.dumps(r.get("marquee_entries") or [])
                if not isinstance(r.get("marquee_entries_json"), str)
                else r.get("marquee_entries_json"),
            )
            for r in rows
        ],
    )


def replace_deals_for_date_range(
    conn: sqlite3.Connection,
    from_date: str,
    to_date: str,
    event_types: tuple[str, ...],
    rows: list[dict[str, Any]],
) -> None:
    ph = ",".join("?" * len(event_types))
    conn.execute(
        f"DELETE FROM deals_events WHERE event_date >= ? AND event_date <= ? AND event_type IN ({ph})",
        (from_date, to_date, *event_types),
    )
    if rows:
        conn.executemany(
            """
            INSERT INTO deals_events (symbol, event_date, event_type, net_inst_value_cr, detail_json)
            VALUES (?, ?, ?, ?, ?)
            """,
            [
                (
                    r["symbol"],
                    r["event_date"],
                    r["event_type"],
                    r.get("net_inst_value_cr"),
                    r.get("detail_json")
                    if isinstance(r.get("detail_json"), str)
                    else json.dumps(r.get("detail") or {}),
                )
                for r in rows
            ],
        )


def upsert_mb_score(conn: sqlite3.Connection, row: dict[str, Any]) -> None:
    conn.execute(
        """
        INSERT INTO mb_scores (
            run_date, symbol, tracks_matched, horizon_bucket, kill_switch_reason,
            p1_quant, p2_inst, p3_forensic, p4_val, p5_macro, p6_dossier,
            total_score, max_possible_score, tier, weekly_stage2_pass, climax_flag,
            rr_pe, rr_peg, rr_ev_ebitda, summary_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(run_date, symbol) DO UPDATE SET
            tracks_matched = excluded.tracks_matched,
            horizon_bucket = excluded.horizon_bucket,
            kill_switch_reason = excluded.kill_switch_reason,
            p1_quant = excluded.p1_quant,
            p2_inst = excluded.p2_inst,
            p3_forensic = excluded.p3_forensic,
            p4_val = excluded.p4_val,
            p5_macro = excluded.p5_macro,
            p6_dossier = excluded.p6_dossier,
            total_score = excluded.total_score,
            max_possible_score = excluded.max_possible_score,
            tier = excluded.tier,
            weekly_stage2_pass = excluded.weekly_stage2_pass,
            climax_flag = excluded.climax_flag,
            rr_pe = excluded.rr_pe,
            rr_peg = excluded.rr_peg,
            rr_ev_ebitda = excluded.rr_ev_ebitda,
            summary_json = excluded.summary_json
        """,
        (
            row["run_date"],
            row["symbol"],
            row.get("tracks_matched"),
            row.get("horizon_bucket"),
            row.get("kill_switch_reason"),
            row.get("p1_quant"),
            row.get("p2_inst"),
            row.get("p3_forensic"),
            row.get("p4_val"),
            row.get("p5_macro"),
            row.get("p6_dossier"),
            row.get("total_score"),
            row.get("max_possible_score"),
            row.get("tier"),
            1 if row.get("weekly_stage2_pass") else 0,
            1 if row.get("climax_flag") else 0,
            row.get("rr_pe"),
            row.get("rr_peg"),
            row.get("rr_ev_ebitda"),
            row.get("summary_json")
            if isinstance(row.get("summary_json"), str)
            else json.dumps(row.get("summary") or {}),
        ),
    )


def get_aux(conn: sqlite3.Connection, symbol: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM symbol_aux WHERE symbol = ?", (symbol,)
    ).fetchone()
    if not row:
        return {"symbol": symbol, "aux": {}}
    try:
        aux = json.loads(row["aux_json"] or "{}")
    except Exception:
        aux = {}
    return {
        "symbol": symbol,
        "aux": aux,
        "last_yf_refresh": row["last_yf_refresh"],
        "last_nse_fin_refresh": row["last_nse_fin_refresh"],
        "last_nse_shp_refresh": row["last_nse_shp_refresh"],
        "last_nse_meta_refresh": row["last_nse_meta_refresh"],
        "last_ann_refresh": row["last_ann_refresh"],
    }


def upsert_aux(
    conn: sqlite3.Connection,
    symbol: str,
    aux_updates: Optional[dict[str, Any]] = None,
    **timestamps: Optional[str],
) -> None:
    cur = get_aux(conn, symbol)
    aux = cur["aux"]
    if aux_updates:
        aux.update(aux_updates)
    conn.execute(
        """
        INSERT INTO symbol_aux (
            symbol, aux_json, last_yf_refresh, last_nse_fin_refresh,
            last_nse_shp_refresh, last_nse_meta_refresh, last_ann_refresh, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(symbol) DO UPDATE SET
            aux_json = excluded.aux_json,
            last_yf_refresh = COALESCE(excluded.last_yf_refresh, symbol_aux.last_yf_refresh),
            last_nse_fin_refresh = COALESCE(excluded.last_nse_fin_refresh, symbol_aux.last_nse_fin_refresh),
            last_nse_shp_refresh = COALESCE(excluded.last_nse_shp_refresh, symbol_aux.last_nse_shp_refresh),
            last_nse_meta_refresh = COALESCE(excluded.last_nse_meta_refresh, symbol_aux.last_nse_meta_refresh),
            last_ann_refresh = COALESCE(excluded.last_ann_refresh, symbol_aux.last_ann_refresh),
            updated_at = excluded.updated_at
        """,
        (
            symbol,
            json.dumps(aux),
            timestamps.get("last_yf_refresh") or cur.get("last_yf_refresh"),
            timestamps.get("last_nse_fin_refresh") or cur.get("last_nse_fin_refresh"),
            timestamps.get("last_nse_shp_refresh") or cur.get("last_nse_shp_refresh"),
            timestamps.get("last_nse_meta_refresh") or cur.get("last_nse_meta_refresh"),
            timestamps.get("last_ann_refresh") or cur.get("last_ann_refresh"),
            utc_now_iso(),
        ),
    )


def get_kv(conn: sqlite3.Connection, key: str) -> Optional[dict[str, Any]]:
    row = conn.execute(
        "SELECT value_json, updated_at FROM engine_kv WHERE key = ?", (key,)
    ).fetchone()
    if not row:
        return None
    try:
        return {"value": json.loads(row["value_json"]), "updated_at": row["updated_at"]}
    except Exception:
        return None


def set_kv(conn: sqlite3.Connection, key: str, value: Any) -> None:
    conn.execute(
        """
        INSERT INTO engine_kv (key, value_json, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET
            value_json = excluded.value_json,
            updated_at = excluded.updated_at
        """,
        (key, json.dumps(value), utc_now_iso()),
    )


def get_llm_dossier(conn: sqlite3.Connection, symbol: str, seq_id: str) -> Optional[dict[str, Any]]:
    row = conn.execute(
        "SELECT * FROM llm_dossiers WHERE symbol = ? AND seq_id = ?",
        (symbol, str(seq_id)),
    ).fetchone()
    return dict(row) if row else None


def get_latest_llm_dossiers(
    conn: sqlite3.Connection, symbol: str, limit: int = 2
) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM llm_dossiers WHERE symbol = ? ORDER BY filing_date DESC, created_at DESC LIMIT ?",
        (symbol, limit),
    ).fetchall()
    return [dict(r) for r in rows]


def upsert_llm_dossier(conn: sqlite3.Connection, row: dict[str, Any]) -> None:
    conn.execute(
        """
        INSERT INTO llm_dossiers (
            symbol, seq_id, filing_date, doc_type, pdf_url,
            extracted_json, p6_score, say_do_score, red_flags_json,
            model_used, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(symbol, seq_id) DO UPDATE SET
            filing_date = COALESCE(excluded.filing_date, llm_dossiers.filing_date),
            doc_type = COALESCE(excluded.doc_type, llm_dossiers.doc_type),
            pdf_url = COALESCE(excluded.pdf_url, llm_dossiers.pdf_url),
            extracted_json = excluded.extracted_json,
            p6_score = excluded.p6_score,
            say_do_score = excluded.say_do_score,
            red_flags_json = excluded.red_flags_json,
            model_used = excluded.model_used,
            created_at = excluded.created_at
        """,
        (
            row["symbol"],
            str(row["seq_id"]),
            row.get("filing_date"),
            row.get("doc_type"),
            row.get("pdf_url"),
            row.get("extracted_json")
            if isinstance(row.get("extracted_json"), str)
            else json.dumps(row.get("extracted") or {}),
            row.get("p6_score"),
            row.get("say_do_score"),
            row.get("red_flags_json")
            if isinstance(row.get("red_flags_json"), str)
            else json.dumps(row.get("red_flags") or []),
            row.get("model_used"),
            row.get("created_at") or utc_now_iso(),
        ),
    )
