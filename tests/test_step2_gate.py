"""Step 2 automated verification gate (offline, deterministic, no mutations to data/ or config/secrets.json)."""
from __future__ import annotations

import json
import os
import py_compile
import sqlite3
import subprocess
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
IST = timezone(timedelta(hours=5, minutes=30))

CRON_SCRIPTS = [
    "web_swing/premarket_shield.py",
    "web_swing/live_watcher.py",
    "web_swing/portfolio_governor.py",
    "web_swing/ipo_desk.py",
    "web_swing/db_maintenance.py",
    "web_swing/tg_daemon.py",
    "web_digest.py",
]


@pytest.mark.parametrize("rel_script", CRON_SCRIPTS)
def test_cli_entrypoint_compiles_and_help_exits_zero(rel_script: str) -> None:
    script_path = ROOT_DIR / rel_script
    assert script_path.exists(), f"Missing script: {script_path}"

    py_compile.compile(str(script_path), doraise=True)

    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT_DIR)
    proc = subprocess.run(
        [sys.executable, str(script_path), "--help"],
        cwd=str(ROOT_DIR),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, (
        f"{rel_script} --help exited {proc.returncode}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )


def test_ai_config_model_chain_order() -> None:
    from web_swing.ev_agent import _load_model_chain

    cfg_path = ROOT_DIR / "config/ai_config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert cfg["primary_model"] == "gemini-4-hydrogen"
    assert cfg["fallback_models"] == [
        "gemini-3.8-flash",
        "gemini-3.6-flash",
        "gemini-3.5-flash-lite",
    ]
    assert cfg["ev_models"] == [
        "gemini-helium",
        "gemini-3.5-flash-lite",
        "gemini-4-hydrogen",
        "gemini-3.8-flash",
    ]
    chain = _load_model_chain(cfg_path)
    assert chain[0] == "gemini-helium"
    assert chain == cfg["ev_models"]


def test_ev_sanitize_telegram_html_lifo_and_entity_truncation() -> None:
    from web_swing.ev_agent import _sanitize_telegram_html

    # Nested unclosed tags close in LIFO order and orphan closing tags are dropped
    nested = _sanitize_telegram_html("<b><i>hello</b></i></b>", max_len=120)
    assert nested == "<b><i>hello</i></b>"

    unclosed_nested = _sanitize_telegram_html("<b><i>x", max_len=120)
    assert unclosed_nested == "<b><i>x</i></b>"

    # Truncating through "&amp;" never leaves a half-cut entity like "&am..."
    raw_entity = "<b><i>" + ("A" * 16) + " & " + ("B" * 20)
    # "<b><i>" (6) + 16 + " " (1) = 23; "&amp;" spans [23..28); max_len=28 -> cut at 25 ("... &a")
    cut_out = _sanitize_telegram_html(raw_entity, max_len=28)
    assert cut_out.endswith("...</i></b>")
    assert "&a..." not in cut_out
    assert "&am..." not in cut_out
    assert "&amp..." not in cut_out
    assert not cut_out.endswith("&...")


def test_ev_agent_fallback_iterates_all_models_and_logs_failures(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from web_swing import ev_agent

    secrets_path = tmp_path / "secrets.json"
    secrets_path.write_text(json.dumps({"gemini_api_key": "fake-test-key"}), encoding="utf-8")

    ai_cfg_path = tmp_path / "ai_config.json"
    ai_cfg_path.write_text(
        json.dumps(
            {
                "primary_model": "gemini-helium",
                "fallback_models": [
                    "gemini-3.5-flash-lite",
                    "gemini-4-hydrogen",
                    "gemini-3.8-flash",
                ],
            }
        ),
        encoding="utf-8",
    )

    attempted_models: list[str] = []
    captured_http_options: dict[str, object] = {}
    captured_configs: list[object] = []

    class FakeChat:
        def __init__(self, model: str, config: object):
            self.model = model
            self.config = config

        def send_message(self, message: str):
            attempted_models.append(self.model)
            captured_configs.append(self.config)
            if self.model == "gemini-helium":
                raise RuntimeError("503 Service Unavailable")
            if self.model == "gemini-3.5-flash-lite":
                raise TimeoutError("Read timed out after 15s")
            if self.model == "gemini-4-hydrogen":
                raise RuntimeError("503 overloaded")
            return types.SimpleNamespace(text="<b>OK from model 4</b>")

    class FakeChats:
        def create(self, model: str, config: object):
            return FakeChat(model, config)

    class FakeClient:
        def __init__(self, api_key: str, http_options: object = None):
            assert api_key == "fake-test-key"
            captured_http_options["value"] = http_options
            self.chats = FakeChats()

    dummy_tool = lambda: {"status": "ok"}  # noqa: E731

    with patch("google.genai.Client", FakeClient):
        reply = ev_agent._call_gemini_ev(
            user_text="Hello E.V.",
            context_summary="Mood=BULLISH",
            tools=[dummy_tool],
            secrets_path=secrets_path,
            ai_cfg_path=ai_cfg_path,
        )

    assert reply == "<b>OK from model 4</b>"
    assert attempted_models == [
        "gemini-helium",
        "gemini-3.5-flash-lite",
        "gemini-4-hydrogen",
        "gemini-3.8-flash",
    ]
    assert getattr(captured_http_options["value"], "timeout", None) == 15000
    afc = getattr(captured_configs[-1], "automatic_function_calling", None)
    assert getattr(afc, "maximum_remote_calls", None) == 4

    out = capsys.readouterr().out
    assert "[EV_AGENT] model=gemini-helium failed: RuntimeError: 503 Service Unavailable" in out
    assert "[EV_AGENT] model=gemini-3.5-flash-lite failed: TimeoutError: Read timed out after 15s" in out
    assert "[EV_AGENT] model=gemini-4-hydrogen failed: RuntimeError: 503 overloaded" in out


def test_ev_agent_should_i_sell_atomberg_calls_readonly_tools(tmp_path: Path) -> None:
    from web_swing import ev_agent

    positions_csv = tmp_path / "positions.csv"
    positions_csv.write_text(
        "symbol,entry_date,entry_price,qty,hard_sl,trail_sl_eod,target_1,trail_ma,sector,status,notes\n"
        "ATOMBERG,2026-12-19,420.00,10,395.00,400.00,470.00,10EMA,Consumer,OPEN,Post-IPO swing\n",
        encoding="utf-8",
    )
    alerts_json = tmp_path / "active_alerts.json"
    alerts_json.write_text(
        json.dumps(
            {
                "shield_checked_at": "2026-12-22 08:45 IST",
                "alerts": [
                    {
                        "symbol": "ATOMBERG",
                        "shield_blocked": False,
                        "shield_reason": "",
                        "shield_notes": ["Clean filing check"],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    (raw_dir / "announcements_2026-12-22_last1d.json").write_text(
        json.dumps(
            [
                {
                    "symbol": "ATOMBERG",
                    "desc": "Press Release",
                    "attchmntText": "Atomberg launches new BLDC fan series.",
                    "an_dt": "21-Dec-2026 18:10:00",
                    "attchmntFile": "https://nsearchives.nseindia.com/corporate/atomberg_pr.pdf",
                }
            ]
        ),
        encoding="utf-8",
    )
    ipo_db = tmp_path / "ipo_tracker.db"
    conn = sqlite3.connect(str(ipo_db))
    conn.execute(
        "CREATE TABLE ipos (ipo_key TEXT, name TEXT, symbol TEXT, status TEXT, price_low REAL, price_high REAL, "
        "open_date TEXT, close_date TEXT, listing_date TEXT, qib_sub REAL, nii_sub REAL, retail_sub REAL, "
        "total_sub REAL, expected_gain_rs REAL, expected_gain_pct REAL, expected_gains_fetched INTEGER, "
        "allotted INTEGER, allot_qty INTEGER, allot_price REAL, updated_at TEXT)"
    )
    conn.commit()
    conn.close()

    ledger_db = tmp_path / "signal_ledger.db"
    desk_json = tmp_path / "personal_desk.json"
    desk_json.write_text(json.dumps({"items": {}, "pending_question": None}), encoding="utf-8")

    # 3-bar Post-IPO DataFrame for ATOMBERG
    idx = pd.to_datetime(["2026-12-19", "2026-12-20", "2026-12-22"])
    df_atomberg = pd.DataFrame(
        {
            "Open": [400.0, 422.0, 430.0],
            "High": [432.0, 438.0, 445.0],
            "Low": [398.0, 418.0, 425.0],
            "Close": [425.0, 431.0, 440.0],
            "Volume": [1_500_000, 900_000, 1_200_000],
        },
        index=idx,
    )

    tool_results: dict[str, object] = {}

    def fake_call_gemini(user_text: str, context_summary: str, tools=None, **kwargs):
        assert tools is not None
        tool_map = {fn.__name__: fn for fn in tools}
        assert set(tool_map.keys()) == {
            "get_open_swing_positions",
            "get_personal_desk_holdings",
            "get_symbol_snapshot",
            "get_recent_filings",
            "get_market_mood_and_breadth",
            "get_active_mainboard_ipos",
        }
        pos_list = tool_map["get_open_swing_positions"]()
        snap = tool_map["get_symbol_snapshot"]("ATOMBERG")
        filings = tool_map["get_recent_filings"]("ATOMBERG")
        mood = tool_map["get_market_mood_and_breadth"]()
        tool_results["pos"] = pos_list
        tool_results["snap"] = snap
        tool_results["filings"] = filings
        tool_results["mood"] = mood
        p = pos_list[0]
        return (
            f"<b>ATOMBERG Rules Check</b>\n"
            f"Entry ₹{p['entry_price']:.2f} | Close ₹{snap['metrics']['ltp']:.2f} ({snap['pct_vs_entry']:+.1f}%)\n"
            f"Hard SL ₹{p['hard_sl']:.2f} | Target ₹{p['target_1']:.2f} | Mood: {mood['mood_state']}"
        )

    dispatcher = MagicMock(return_value="UNEXPECTED_DISPATCH")

    with (
        patch("web_swing.ev_agent._call_gemini_ev", side_effect=fake_call_gemini),
        patch("web_swing.ev_agent.load_personal_desk", return_value={"items": {}, "pending_question": None}),
        patch("web_swing.personal_desk._download_daily_ohlcv", return_value=df_atomberg),
        patch(
            "web_swing.ev_agent.resolve_symbol",
            return_value={"status": "resolved", "symbol": "ATOMBERG", "name": "Atomberg Tech", "exchange": "NSE", "exact": True},
        ),
        patch("web_swing.ev_agent.compute_3tier_breadth", return_value={"breadth_verdict": "HEALTHY"}),
        patch("web_swing.ev_agent.get_macro_events_for_date", return_value=[]),
    ):
        reply = ev_agent.handle_natural_message(
            text="Should I sell atomberg today?",
            now_dt=datetime(2026, 12, 22, 10, 15, tzinfo=IST),
            alerts_path=alerts_json,
            positions_path=positions_csv,
            risk_path=tmp_path / "risk.json",
            ledger_db=ledger_db,
            command_dispatcher=dispatcher,
            mood_data={"mood_state": "BULLISH", "nifty_chg_pct": 0.45},
            raw_dir=raw_dir,
        )

    dispatcher.assert_not_called()
    assert "Didn't quite catch that" not in reply
    assert "financial advisor" not in reply.lower()
    assert "ATOMBERG" in reply
    assert "420.00" in reply
    assert "440.00" in reply
    assert "395.00" in reply
    assert "470.00" in reply
    assert tool_results["snap"]["metrics"]["is_post_ipo"] is True  # type: ignore[index]
    assert tool_results["filings"]["filings_count"] == 1  # type: ignore[index]


def test_personal_desk_post_ipo_review_3_bars(tmp_path: Path) -> None:
    from web_swing.personal_desk import review_stock_html

    desk_path = tmp_path / "personal_desk.json"
    desk_path.write_text(json.dumps({"items": {}, "pending_question": None}), encoding="utf-8")

    positions_csv = tmp_path / "positions.csv"
    positions_csv.write_text(
        "symbol,entry_date,entry_price,qty,hard_sl,trail_sl_eod,target_1,trail_ma,sector,status,notes\n"
        "ATOMBERG,2026-12-19,420.00,10,395.00,400.00,470.00,10EMA,Consumer,OPEN,IPO play\n",
        encoding="utf-8",
    )

    idx = pd.to_datetime(["2026-12-19", "2026-12-20", "2026-12-22"])
    df_3bars = pd.DataFrame(
        {
            "Open": [400.0, 422.0, 430.0],
            "High": [432.0, 438.0, 445.0],
            "Low": [398.0, 418.0, 425.0],
            "Close": [425.0, 431.0, 440.0],
            "Volume": [1_500_000, 900_000, 1_300_000],
        },
        index=idx,
    )

    with patch("web_swing.personal_desk._download_daily_ohlcv", return_value=df_3bars):
        html_out = review_stock_html("ATOMBERG", desk_path=desk_path, positions_path=positions_csv)

    assert "Not enough historical price data" not in html_out
    assert "POST-IPO REVIEW: ATOMBERG" in html_out
    assert "400.00" in html_out  # listing open
    assert "432.00" in html_out  # Day-1 high
    assert "398.00" in html_out  # Day-1 low
    assert "440.00" in html_out  # latest close
    assert "+10.0%" in html_out  # vs listing open
    assert "+4.8%" in html_out   # vs entry 420
    assert "395.00" in html_out  # SL
    assert "470.00" in html_out  # T1
    assert "35+ trading sessions" in html_out


def test_premarket_shield_deduplicates_and_enriches_filings() -> None:
    from web_swing.premarket_shield import deduplicate_and_format_filings

    raw_anns = [
        {
            "symbol": "XYZ",
            "desc": "Resignation of Director/KMP/SMP",
            "attchmntText": "XYZ Limited has informed the Exchange regarding Resignation of Plant Head Mr. A. Kumar effective Dec 21, 2026.",
            "an_dt": "21-Dec-2026 19:15:00",
            "attchmntFile": "",
        },
        {
            "symbol": "XYZ",
            "desc": "Resignation of Director/KMP/SMP",
            "attchmntText": "XYZ Limited has informed the Exchange about Resignation of Plant Head Mr. A. Kumar (not CEO/CFO) effective Dec 21, 2026.",
            "an_dt": "21-Dec-2026 19:16:00",
            "attchmntFile": "https://nsearchives.nseindia.com/corporate/xyz_resig.pdf",
        },
    ]

    dedup = deduplicate_and_format_filings(raw_anns, max_items=8)
    assert len(dedup) == 1
    entry = dedup[0]
    assert entry["symbol"] == "XYZ"
    assert "Plant Head" in entry["headline"]
    assert len(entry["headline"]) <= 100
    assert entry["date"] == "21-Dec-2026 19:15:00"
    assert entry["attachment_url"] == "https://nsearchives.nseindia.com/corporate/xyz_resig.pdf"


def test_premarket_shield_url_trailing_punctuation_outside_href() -> None:
    from web_swing.premarket_shield import _format_filing_html

    s_paren = _format_filing_html("Note (PDF: https://nsearchives.nseindia.com/corporate/a.pdf)")
    assert '<a href="https://nsearchives.nseindia.com/corporate/a.pdf">PDF</a>)' in s_paren

    s_comma = _format_filing_html("PDF: https://nsearchives.nseindia.com/corporate/b.pdf, follow-up")
    assert '<a href="https://nsearchives.nseindia.com/corporate/b.pdf">PDF</a>,' in s_comma

    s_semi = _format_filing_html("PDF: https://nsearchives.nseindia.com/corporate/c.pdf?x=1&y=2; next")
    assert '<a href="https://nsearchives.nseindia.com/corporate/c.pdf?x=1&amp;y=2">PDF</a>;' in s_semi


def test_ipo_desk_filters_invit_and_handles_high_qib_without_eg() -> None:
    from web_swing.ipo_desk import evaluate_ipo_opinion, fetch_nse_mainboard_ipos, is_excluded_ipo_issue

    assert is_excluded_ipo_issue("", "NDR InvIT Trust") is True
    assert is_excluded_ipo_issue("EQ", "NDR InvIT Trust") is True
    assert is_excluded_ipo_issue("REIT", "Embassy Office") is True
    assert is_excluded_ipo_issue("", "Acme NCD Series II") is True
    assert is_excluded_ipo_issue("", "Good Mainboard Tech Ltd") is False

    fake_open = [
        {"companyName": "NDR InvIT Trust", "symbol": "NDRINVIT", "series": "EQ", "issuePrice": "100"},
        {"companyName": "Good Mainboard Tech Ltd", "symbol": "GOODTECH", "series": "EQ", "issuePrice": "200-210", "qib": "129.3"},
    ]

    fake_sess = MagicMock()
    r_open = MagicMock(ok=True)
    r_open.json.return_value = fake_open
    r_up = MagicMock(ok=True)
    r_up.json.return_value = []
    r_det = MagicMock(ok=False)
    fake_sess.get.side_effect = [MagicMock(ok=True), r_open, r_up, r_det]

    with (
        patch("web_swing.ipo_desk._scrape_public_expected_gains", return_value={}),
        patch("web_swing.ipo_desk._fetch_bse_ipo_fallback", return_value={}),
        patch("web_swing.ipo_desk.requests.Session", return_value=fake_sess),
    ):
        ipos = fetch_nse_mainboard_ipos()

    names = [i["name"] for i in ipos]
    assert "NDR InvIT Trust" not in names
    assert "Good Mainboard Tech Ltd" in names

    tag, why = evaluate_ipo_opinion(
        {
            "name": "Good Mainboard Tech Ltd",
            "symbol": "GOODTECH",
            "qib_sub": 129.3,
            "expected_gains_fetched": 0,
            "expected_gain_pct": 0.0,
        }
    )
    assert "STRONG QIB DEMAND (Expected Gains N/A)" in tag
    assert "/ipo set" in why
    assert "Need stronger institutional conviction" not in why
