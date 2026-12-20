# WebSwinger â€” Android (Termux + Ubuntu proot-distro) Deployment

## Prerequisites (Android)
1. Install Termux and Termux:Boot from F-Droid (not Play Store).
2. Open Termux:Boot once, set Battery Optimization to No restrictions, and enable Autostart for both apps.
3. Lock Termux in Recent Apps (padlock icon) and keep Battery Saver OFF.
4. Disable Android 12/13 Phantom Process Killer via ADB:

    adb shell "/system/bin/device_config set_sync_disabled_for_tests persistent"
    adb shell "/system/bin/device_config put activity_manager max_phantom_processes 2147483647"

## First-Time Termux Setup

    termux-change-repo
    pkg update && pkg upgrade -y
    pkg install -y openssh proot-distro cronie git
    git clone https://github.com/prajjwalsingh11/web-swinger.git ~/web-swinger
    proot-distro install ubuntu

Copy private files (`config/secrets.json`, `data/active_alerts.json`, `data/positions.csv`, `data/ohlcv_cache.db`, `long_web/data/multibagger.db`) securely via `scp` â€” never commit them to Git.

## Build Linux `.venv_linux` Inside Ubuntu

    proot-distro login ubuntu --bind "$HOME/web-swinger:/opt/web-swinger" -- bash -lc '
      apt update && apt install -y python3 python3-venv python3-pip tzdata
      ln -sf /usr/share/zoneinfo/Asia/Kolkata /etc/localtime
      echo "Asia/Kolkata" > /etc/timezone
      cd /opt/web-swinger
      python3 -m venv .venv_linux
      .venv_linux/bin/pip install --upgrade pip
      grep -ivE "^(pywin32|wincertstore|colorama)" requirements.txt > /tmp/req_linux.txt
      .venv_linux/bin/pip install -r /tmp/req_linux.txt
    '

## Install Runner, Boot Hook & IST Crontab

    bash ~/web-swinger/scripts/termux/install_termux.sh

## Reboot Recovery (If `wake lock held` Notification Is Missing)

    termux-wake-lock
    sshd
    crond
    pgrep -a crond