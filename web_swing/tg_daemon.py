"""24/7 E.V. Telegram Listener Daemon (auto-yields during live_watcher market hours)."""
from __future__ import annotations

import argparse
try:
    import fcntl
except ImportError:
    fcntl = None
import json
import signal
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from web_swing.notifier import load_secrets
from web_swing.telegram_commands import poll_telegram_commands

IST = timezone(timedelta(hours=5, minutes=30))
OFFSET_PATH = ROOT_DIR / "data/telegram_offset.json"
LOCK_PATH = ROOT_DIR / "data/tg_daemon.lock"
WATCHER_STATE_PATH = ROOT_DIR / "data/watcher_state.json"
HOLIDAYS_PATH = ROOT_DIR / "config/nse_holidays.json"

_RUNNING = True


def _handle_stop(signum: int, frame: Any) -> None:
    global _RUNNING
    _RUNNING = False


def _load_holidays_set() -> set[str]:
    if not HOLIDAYS_PATH.exists():
        return set()
    try:
        raw = json.loads(HOLIDAYS_PATH.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            if isinstance(raw.get("holidays"), list):
                return {str(x.get("date") if isinstance(x, dict) else x)[:10] for x in raw["holidays"]}
            return {str(k)[:10] for k in raw.keys()}
        if isinstance(raw, list):
            return {str(x.get("date") if isinstance(x, dict) else x)[:10] for x in raw}
    except Exception:
        pass
    return set()


def _watcher_should_own_polling(now_dt: datetime, holidays: set[str]) -> bool:
    """Yield to live_watcher.py during NSE market polling hours (Mon-Fri non-holiday 09:08-15:28 IST)."""
    if now_dt.weekday() >= 5:
        return False
    if now_dt.strftime("%Y-%m-%d") in holidays:
        return False
    mins = now_dt.hour * 60 + now_dt.minute
    if (9 * 60 + 8) <= mins <= (15 * 60 + 28):
        return True
    return False


def _load_latest_state() -> dict[str, Any]:
    if not WATCHER_STATE_PATH.exists():
        return {}
    try:
        return json.loads(WATCHER_STATE_PATH.read_text(encoding="utf-8")) or {}
    except Exception:
        return {}


def main() -> int:
    parser = argparse.ArgumentParser(description="WebSwinger 24/7 E.V. Telegram Listener Daemon")
    parser.parse_args()

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    lock_fh = LOCK_PATH.open("w", encoding="utf-8")
    if fcntl is not None:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("[TG_DAEMON] Another instance is already running; exiting cleanly.")
            return 0
        except Exception:
            pass

    lock_fh.write(f"{datetime.now(IST).isoformat()}\n")
    lock_fh.flush()

    holidays = _load_holidays_set()
    secrets = load_secrets()
    token = (secrets.get("telegram_bot_token") or "").strip()
    chat_id = str(secrets.get("telegram_chat_id") or "").strip()
    if not token or not chat_id:
        print("[TG_DAEMON] Missing Telegram credentials in config/secrets.json.")
        return 0

    print(f"[TG_DAEMON] Started 24/7 E.V. listener (offset={OFFSET_PATH.name})")
    last_yield_log = ""
    while _RUNNING:
        now_dt = datetime.now(IST)
        if _watcher_should_own_polling(now_dt, holidays):
            day_tag = now_dt.strftime("%Y-%m-%d")
            if last_yield_log != day_tag:
                print(f"[{now_dt:%Y-%m-%d %H:%M IST}] Yielding Telegram polling to live_watcher.py.")
                last_yield_log = day_tag
            time.sleep(20)
            continue

        try:
            state_data = _load_latest_state()
            handled = poll_telegram_commands(
                secrets=secrets,
                offset_path=OFFSET_PATH,
                now_dt=now_dt,
                alerts_path=ROOT_DIR / "data/active_alerts.json",
                positions_path=ROOT_DIR / "data/positions.csv",
                risk_path=ROOT_DIR / "config/risk.json",
                ledger_db=ROOT_DIR / "data/signal_ledger.db",
                state_data=state_data,
                mood_data=state_data.get("last_mood") if isinstance(state_data, dict) else None,
                raw_dir=ROOT_DIR / "data/raw",
                long_poll_timeout=15,
                dry_run=False,
            )
            if handled:
                print(f"[{now_dt:%Y-%m-%d %H:%M IST}] Handled {handled} Telegram message(s).")
            time.sleep(1.5)
        except Exception as exc:
            msg = str(exc)
            sleep_s = 45 if "409" in msg else 10
            print(f"[{now_dt:%Y-%m-%d %H:%M IST}] Poll warning: {msg[:160]} (sleeping {sleep_s}s)")
            time.sleep(sleep_s)

    print("[TG_DAEMON] Stopped cleanly.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
