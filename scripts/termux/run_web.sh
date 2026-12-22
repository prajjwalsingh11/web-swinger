#!/data/data/com.termux/files/usr/bin/bash
export HOME="/data/data/com.termux/files/home"
export PATH="/data/data/com.termux/files/usr/bin:$PATH"
JOB="$1"
TODAY=$(TZ=Asia/Kolkata date +%F)
LOG="$HOME/web-swinger/logs/${JOB}_${TODAY}.log"

if [ "$JOB" = "tg_watchdog" ]; then
  if pgrep -f "web_swing/tg_daemon.py" >/dev/null 2>&1; then
    exit 0
  fi
  nohup proot-distro login ubuntu --bind "$HOME/web-swinger:/opt/web-swinger" -- bash -lc "cd /opt/web-swinger && PYTHONPATH=/opt/web-swinger TZ=Asia/Kolkata .venv_linux/bin/python -u web_swing/tg_daemon.py" >> "$HOME/web-swinger/logs/tg_daemon_${TODAY}.log" 2>&1 </dev/null &
  exit 0
fi

case "$JOB" in
  premarket)   CMD=".venv_linux/bin/python -u web_swing/premarket_shield.py" ;;
  watcher)     CMD=".venv_linux/bin/python -u web_swing/live_watcher.py" ;;
  cas_check)   CMD=".venv_linux/bin/python -u web_swing/portfolio_governor.py --cas-check" ;;
  ipo_brief)   CMD=".venv_linux/bin/python -u web_swing/ipo_desk.py" ;;
  digest)      CMD=".venv_linux/bin/python -u web_digest.py" ;;
  mb_night)    CMD=".venv_linux/bin/python -u long_web/mb_scanner.py --batch-size 40" ;;
  mb_sun)      CMD=".venv_linux/bin/python -u long_web/mb_scanner.py --batch-size 20 --send-weekly-digest" ;;
  postmortem)  CMD=".venv_linux/bin/python -u web_swing/portfolio_governor.py --postmortem" ;;
  desk_review) CMD=".venv_linux/bin/python -u web_swing/portfolio_governor.py --desk-review" ;;
  maint)       CMD=".venv_linux/bin/python -u web_swing/db_maintenance.py" ;;
  *) echo "Usage: $0 {premarket|watcher|cas_check|ipo_brief|digest|mb_night|mb_sun|postmortem|desk_review|maint|tg_watchdog}" >&2; exit 1 ;;
esac

proot-distro login ubuntu --bind "$HOME/web-swinger:/opt/web-swinger" -- bash -lc "cd /opt/web-swinger && PYTHONPATH=/opt/web-swinger TZ=Asia/Kolkata $CMD" >> "$LOG" 2>&1
RC=$?

if [ "$RC" -ne 0 ]; then
  proot-distro login ubuntu --bind "$HOME/web-swinger:/opt/web-swinger" -- bash -lc "cd /opt/web-swinger && .venv_linux/bin/python -c '
import html, json, pathlib, requests
sec = json.loads(pathlib.Path(\"config/secrets.json\").read_text(encoding=\"utf-8\"))
tok, cid = sec.get(\"telegram_bot_token\", \"\").strip(), str(sec.get(\"telegram_chat_id\", \"\")).strip()
tail = \"\".join(pathlib.Path(\"logs/${JOB}_${TODAY}.log\").read_text(encoding=\"utf-8\", errors=\"replace\").splitlines(True)[-10:])
if tok and cid:
    requests.post(
        f\"https://api.telegram.org/bot{tok}/sendMessage\",
        json={\"chat_id\": cid, \"parse_mode\": \"HTML\", \"text\": f\"🚨 <b>WEBSWINGER JOB FAILED: ${JOB} (exit ${RC})</b>\\n<pre>{html.escape(tail[-1200:])}</pre>\"},
        timeout=15,
    )
'" >/dev/null 2>&1 || true
fi

exit "$RC"
