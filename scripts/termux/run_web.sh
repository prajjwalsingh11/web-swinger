#!/data/data/com.termux/files/usr/bin/bash
export HOME="/data/data/com.termux/files/home"
export PATH="/data/data/com.termux/files/usr/bin:$PATH"
JOB="$1"
TODAY=$(TZ=Asia/Kolkata date +%F)
LOG="$HOME/web-swinger/logs/${JOB}_${TODAY}.log"

case "$JOB" in
  watcher)  CMD=".venv_linux/bin/python -u web_swing/live_watcher.py" ;;
  digest)   CMD=".venv_linux/bin/python -u web_digest.py" ;;
  mb_night) CMD=".venv_linux/bin/python -u long_web/mb_scanner.py --batch-size 40" ;;
  mb_sun)   CMD=".venv_linux/bin/python -u long_web/mb_scanner.py --batch-size 20 --send-weekly-digest" ;;
  *) echo "Usage: $0 {watcher|digest|mb_night|mb_sun}" >&2; exit 1 ;;
esac

proot-distro login ubuntu --bind "$HOME/web-swinger:/opt/web-swinger" -- bash -lc "cd /opt/web-swinger && TZ=Asia/Kolkata $CMD" >> "$LOG" 2>&1