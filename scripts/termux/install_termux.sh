#!/data/data/com.termux/files/usr/bin/bash
set -e
REPO_DIR="$HOME/web-swinger"
mkdir -p "$HOME/.termux/boot" "$REPO_DIR/logs" "$REPO_DIR/data/raw" "$REPO_DIR/long_web/data"

cp "$REPO_DIR/scripts/termux/run_web.sh" "$HOME/run_web.sh"
cp "$REPO_DIR/scripts/termux/start-webswinger.sh" "$HOME/.termux/boot/start-webswinger.sh"
chmod +x "$HOME/run_web.sh" "$HOME/.termux/boot/start-webswinger.sh"

crontab "$REPO_DIR/scripts/termux/webswinger.cron"
termux-wake-lock || true
pgrep -x sshd >/dev/null || sshd
pgrep -x crond >/dev/null || crond
"$HOME/run_web.sh" tg_watchdog || true

echo "Installed WebSwinger Termux runner, boot script, 24/7 E.V. daemon, and IST crontab:"
crontab -l
