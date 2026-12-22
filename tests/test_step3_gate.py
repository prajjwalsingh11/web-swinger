"""Step 3 automated verification gate (offline, deterministic, no mutations to data/ or config/secrets.json)."""
from __future__ import annotations

import json
import sqlite3
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

IST = timezone(timedelta(hours=5, minutes=30))


def _write_positions(path: Path, rows: list[str]) -> None:
    header = "symbol,entry_date,entry_price,qty,hard_sl,trail_sl_eod,target_1,trail_ma,sector,status,notes\n"
    path.write_text(header + "\n".join(rows) + ("\n" if rows else ""), encoding="utf-8")


def _make_ledger_db(path: Path, signals: list[tuple[str, str, str]]) -> None:
    conn = sqlite3.connect(str(path))
    conn.execute(
        "CREATE TABLE signals (id INTEGER PRIMARY KEY AUTOINCREMENT, signal_date TEXT, symbol TEXT, "
        "score INTEGER, tags TEXT, sector TEXT, regime TEXT, signal_close REAL)"
    )
    for dt_s, sym, sector in signals:
        conn.execute(
            "INSERT INTO signals (signal_date, symbol, score, tags, sector, regime, signal_close) "
            "VALUES (?, ?, 80, 'SW-VCP', ?, 'GREEN', 1800.0)",
            (dt_s, sym, sector),
        )
    conn.commit()
    conn.close()


def test_duplicate_buy_and_add_blocked_and_scale_in_allowed(tmp_path: Path) -> None:
    from web_swing.position_manager import read_positions_table
    from web_swing.telegram_commands import _handle_add, _handle_buy

    now_dt = datetime(2026, 12, 22, 10, 15, tzinfo=IST)
    alerts_json = tmp_path / "active_alerts.json"
    alerts_json.write_text(json.dumps({"alerts": []}), encoding="utf-8")
    positions_csv = tmp_path / "positions.csv"
    ledger_db = tmp_path / "signal_ledger.db"

    _write_positions(
        positions_csv,
        ["MCX,2026-12-22,4200.00,2,3948.00,4053.00,4704.00,10EMA,Capital Markets,OPEN,Initial buy"],
    )

    # 1. Duplicate /buy same day, same qty, price within 0.1% -> blocked
    dup_buy = _handle_buy(
        ["/buy", "MCX", "4203.00", "2"],
        now_dt=now_dt,
        alerts_path=alerts_json,
        positions_path=positions_csv,
        ledger_db=ledger_db,
    )
    assert "DUPLICATE FILL BLOCKED" in dup_buy
    assert "force" in dup_buy
    _, rows = read_positions_table(positions_csv)
    assert len(rows) == 1 and rows[0]["qty"] == "2"

    # 2. Duplicate /add same day, same qty, price within 0.1% -> blocked
    dup_add = _handle_add(["/add", "MCX", "4202.00", "2"], positions_path=positions_csv, now_dt=now_dt)
    assert "DUPLICATE ADD BLOCKED" in dup_add
    _, rows = read_positions_table(positions_csv)
    assert rows[0]["qty"] == "2"

    # 3. Legitimate scale-in with different qty -> succeeds
    ok_qty = _handle_add(["/add", "MCX", "4202.00", "1"], positions_path=positions_csv, now_dt=now_dt)
    assert "SHARES ADDED" in ok_qty
    _, rows = read_positions_table(positions_csv)
    assert rows[0]["qty"] == "3"

    # 4. Reset & test different price (>0.1%) -> succeeds
    _write_positions(
        positions_csv,
        ["MCX,2026-12-22,4200.00,2,3948.00,4053.00,4704.00,10EMA,Capital Markets,OPEN,Initial buy"],
    )
    ok_px = _handle_add(["/add", "MCX", "4300.00", "2"], positions_path=positions_csv, now_dt=now_dt)
    assert "SHARES ADDED" in ok_px
    _, rows = read_positions_table(positions_csv)
    assert rows[0]["qty"] == "4"

    # 5. Reset & test different date -> succeeds
    _write_positions(
        positions_csv,
        ["MCX,2026-12-21,4200.00,2,3948.00,4053.00,4704.00,10EMA,Capital Markets,OPEN,Prior day buy"],
    )
    ok_dt = _handle_add(["/add", "MCX", "4200.00", "2"], positions_path=positions_csv, now_dt=now_dt)
    assert "SHARES ADDED" in ok_dt
    _, rows = read_positions_table(positions_csv)
    assert rows[0]["qty"] == "4"

    # 6. Reset & test explicit trailing 'force' on exact duplicate -> succeeds
    _write_positions(
        positions_csv,
        ["MCX,2026-12-22,4200.00,2,3948.00,4053.00,4704.00,10EMA,Capital Markets,OPEN,Initial buy"],
    )
    ok_force = _handle_add(["/add", "MCX", "4200.00", "2", "force"], positions_path=positions_csv, now_dt=now_dt)
    assert "SHARES ADDED" in ok_force
    _, rows = read_positions_table(positions_csv)
    assert rows[0]["qty"] == "4"


def test_buy_resolves_sector_from_signal_ledger(tmp_path: Path) -> None:
    from web_swing.position_manager import read_positions_table, resolve_position_sector
    from web_swing.telegram_commands import _handle_buy

    ledger_db = tmp_path / "signal_ledger.db"
    _make_ledger_db(
        ledger_db,
        [
            ("2026-12-10", "KOTAKBANK", "Unknown"),
            ("2026-12-20", "KOTAKBANK", "Banks"),
        ],
    )
    desk_json = tmp_path / "personal_desk.json"
    desk_json.write_text(json.dumps({"items": {}}), encoding="utf-8")
    assert resolve_position_sector("KOTAKBANK", ledger_db=ledger_db, desk_path=desk_json, allow_remote=False) == "Banks"

    alerts_json = tmp_path / "active_alerts.json"
    alerts_json.write_text(json.dumps({"alerts": []}), encoding="utf-8")
    positions_csv = tmp_path / "positions.csv"
    _write_positions(positions_csv, [])

    reply = _handle_buy(
        ["/buy", "KOTAKBANK", "1950", "5"],
        now_dt=datetime(2026, 12, 22, 10, 30, tzinfo=IST),
        alerts_path=alerts_json,
        positions_path=positions_csv,
        ledger_db=ledger_db,
    )
    assert "TRADE SAVED: KOTAKBANK" in reply
    assert "Sector: Banks" in reply
    _, rows = read_positions_table(positions_csv)
    assert len(rows) == 1
    assert rows[0]["sector"] == "Banks"


def test_ev_agent_uses_chats_create_and_send_message_not_generate_content(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from web_swing import ev_agent

    secrets_path = tmp_path / "secrets.json"
    secrets_path.write_text(json.dumps({"gemini_api_key": "fake-key"}), encoding="utf-8")
    ai_cfg_path = tmp_path / "ai_config.json"
    ai_cfg_path.write_text(
        json.dumps(
            {
                "primary_model": "gemini-4-hydrogen",
                "fallback_models": ["gemini-3.8-flash"],
                "ev_models": ["gemini-helium", "gemini-3.5-flash-lite", "gemini-4-hydrogen", "gemini-3.8-flash"],
            }
        ),
        encoding="utf-8",
    )

    chat_calls: list[tuple[str, str]] = []
    generate_content_called = False

    class ForbiddenModels:
        def generate_content(self, *args, **kwargs):
            nonlocal generate_content_called
            generate_content_called = True
            raise AssertionError("generate_content must NOT be called; use chats.create().send_message()")

    class FakeChat:
        def __init__(self, model: str, config: object):
            self.model = model
            self.config = config

        def send_message(self, text: str):
            chat_calls.append((self.model, text))
            if self.model != "gemini-3.8-flash":
                raise RuntimeError(f"503 from {self.model}")
            return types.SimpleNamespace(text="<b>Chat API OK</b>")

    class FakeChats:
        def create(self, model: str, config: object):
            assert getattr(getattr(config, "automatic_function_calling", None), "maximum_remote_calls", None) == 4
            return FakeChat(model, config)

    class FakeClient:
        def __init__(self, api_key: str, http_options: object = None):
            assert getattr(http_options, "timeout", None) == 15000
            self.models = ForbiddenModels()
            self.chats = FakeChats()

    with patch("google.genai.Client", FakeClient):
        reply = ev_agent._call_gemini_ev(
            user_text="Status?",
            context_summary="Mood=BULLISH",
            tools=[lambda: {"ok": True}],
            secrets_path=secrets_path,
            ai_cfg_path=ai_cfg_path,
        )

    assert generate_content_called is False
    assert reply == "<b>Chat API OK</b>"
    assert [m for m, _ in chat_calls] == [
        "gemini-helium",
        "gemini-3.5-flash-lite",
        "gemini-4-hydrogen",
        "gemini-3.8-flash",
    ]
    out = capsys.readouterr().out
    assert "[EV_AGENT] model=gemini-helium failed: RuntimeError: 503 from gemini-helium" in out
    assert "[EV_AGENT] model=gemini-3.5-flash-lite failed: RuntimeError: 503 from gemini-3.5-flash-lite" in out
    assert "[EV_AGENT] model=gemini-4-hydrogen failed: RuntimeError: 503 from gemini-4-hydrogen" in out


def test_ipo_desk_closed_ipo_transitions_to_allotment_pending() -> None:
    from web_swing.ipo_desk import evaluate_ipo_opinion, format_ipo_card_html, resolve_effective_ipo_status

    ipo = {
        "name": "Anjali Labtech Ltd",
        "symbol": "ANJALILAB",
        "status": "ACTIVE",
        "close_date": "2026-12-22",
        "listing_date": "2026-12-26",
        "qib_sub": 14.2,
        "total_sub": 22.8,
        "expected_gains_fetched": 0,
        "expected_gain_pct": 0.0,
    }

    assert resolve_effective_ipo_status(ipo, ref_date="2026-12-23") == "ALLOTMENT_PENDING"
    assert resolve_effective_ipo_status(ipo, ref_date="2026-12-22") == "ACTIVE"

    tag, why = evaluate_ipo_opinion(ipo, ref_date="2026-12-23")
    assert "ALLOTMENT PENDING" in tag
    assert "Bidding closed — awaiting allotment" in why
    assert "QIB 14.2x" in why
    assert "Total 22.8x" in why
    assert "WAIT FOR DAY-3 QIB" not in tag
    assert "WAIT FOR DAY-3 QIB" not in why

    card = format_ipo_card_html(ipo, ref_date="2026-12-23")
    assert "(ALLOTMENT_PENDING)" in card
    assert "WAIT FOR DAY-3 QIB" not in card


def test_smart_trail_prompts_cover_all_rules_and_profit_locked_atomberg() -> None:
    from web_swing.portfolio_governor import evaluate_smart_trail_prompt

    # (a) +1R breakeven guard
    s_1r = evaluate_smart_trail_prompt(
        position={"symbol": "MCX", "entry_price": 100.0, "hard_sl": 94.0, "trail_sl_eod": 95.0},
        ltp=107.0,
    )
    assert s_1r is not None
    assert s_1r["rule"] == "BREAKEVEN_1R"
    assert s_1r["recommended_sl"] == pytest.approx(100.20, abs=0.01)
    assert s_1r["suggested_cmd"] == "/sl MCX 100.20 100.20"

    # (b) +2R profit lock (picks tightest valid lock <= ltp * 0.98)
    s_2r = evaluate_smart_trail_prompt(
        position={"symbol": "BEL", "entry_price": 100.0, "hard_sl": 94.0, "trail_sl_eod": 95.0},
        ltp=114.0,
        swing_low_5d=108.50,
    )
    assert s_2r is not None
    assert s_2r["rule"] == "PROFIT_LOCK_2R"
    assert s_2r["recommended_sl"] == pytest.approx(108.50, abs=0.01)
    assert s_2r["suggested_cmd"] == "/sl BEL 108.50 108.50"

    # (c) EMA10 trail (raises trail_sl_eod while preserving hard_sl)
    s_ema = evaluate_smart_trail_prompt(
        position={"symbol": "INFY", "entry_price": 100.0, "hard_sl": 96.0, "trail_sl_eod": 97.0},
        ltp=105.0,
        ema10=101.50,
    )
    assert s_ema is not None
    assert s_ema["rule"] == "EMA10_TRAIL"
    assert s_ema["new_hard_sl"] == pytest.approx(96.00, abs=0.01)
    assert s_ema["new_trail_sl"] == pytest.approx(101.50, abs=0.01)
    assert s_ema["suggested_cmd"] == "/sl INFY 96.00 101.50"

    # (d) Never lowers an existing higher SL and ignores <0.5% bumps
    s_none = evaluate_smart_trail_prompt(
        position={"symbol": "COFORGE", "entry_price": 100.0, "hard_sl": 110.0, "trail_sl_eod": 110.0},
        ltp=114.0,
        ema10=105.0,
        swing_low_5d=110.30,  # +0.27% < 0.5% noise threshold
    )
    assert s_none is None

    # (e) Profit-locked ATOMBERG (entry=127, hard_sl=164, trail=166, ltp=178) — no negative/zero R math
    s_atom = evaluate_smart_trail_prompt(
        position={"symbol": "ATOMBERG", "entry_price": 127.0, "hard_sl": 164.0, "trail_sl_eod": 166.0},
        ltp=178.0,
        ema10=170.50,
    )
    assert s_atom is not None
    assert s_atom["profit_locked"] is True
    assert s_atom["r_unit"] > 0
    assert s_atom["new_hard_sl"] >= 164.0
    assert s_atom["new_trail_sl"] == pytest.approx(170.50, abs=0.01)
    assert s_atom["suggested_cmd"] == "/sl ATOMBERG 164.00 170.50"


def test_live_watcher_trail_prompt_deduped_per_milestone() -> None:
    from web_swing.live_watcher import evaluate_open_positions

    emitted: list[str] = []
    pos = [{"symbol": "MCX", "entry_price": 100.0, "hard_sl": 94.0, "trail_sl_eod": 95.0, "target_1": 130.0}]
    quotes = {"MCX": {"ltp": 107.0}}
    day_state: dict = {}

    with patch("web_swing.live_watcher._emit_alert", side_effect=lambda msg, *a, **kw: emitted.append(msg)):
        evaluate_open_positions(
            open_positions=pos,
            quotes=quotes,
            day_state=day_state,
            now_dt=datetime(2026, 12, 22, 11, 0, tzinfo=IST),
            secrets={},
            dry_run=True,
            no_telegram=True,
        )
        evaluate_open_positions(
            open_positions=pos,
            quotes=quotes,
            day_state=day_state,
            now_dt=datetime(2026, 12, 22, 11, 5, tzinfo=IST),
            secrets={},
            dry_run=True,
            no_telegram=True,
        )

    assert len(emitted) == 1
    assert "SMART TRAIL PROMPT: MCX" in emitted[0]
    assert "/sl MCX 100.20 100.20" in emitted[0]
