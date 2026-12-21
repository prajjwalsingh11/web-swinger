"""Nightly WAL-safe SQLite backups (7-day zip retention) and 14-day log pruning."""
from __future__ import annotations

import argparse
import sqlite3
import tempfile
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
IST = timezone(timedelta(hours=5, minutes=30))

TARGET_DBS = [
    Path("data/ohlcv_cache.db"),
    Path("data/signal_ledger.db"),
    Path("long_web/data/multibagger.db"),
    Path("data/ipo_tracker.db"),
]

TARGET_FILES = [
    Path("data/personal_desk.json"),
    Path("data/positions.csv"),
    Path("data/long_holdings.csv"),
]


def backup_sqlite_dbs(
    root: Path = ROOT_DIR,
    backup_dir: Path = ROOT_DIR / "data/backups",
    keep_days: int = 7,
) -> Path | None:
    backup_dir.mkdir(parents=True, exist_ok=True)
    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    zip_path = backup_dir / f"webswinger_dbs_{today_str}.zip"

    backed_up: list[str] = []
    with tempfile.TemporaryDirectory(prefix="ws_db_bak_") as tmp_dir:
        tmp_root = Path(tmp_dir)
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for rel_db in TARGET_DBS:
                src_path = root / rel_db
                if not src_path.exists():
                    continue
                dst_tmp = tmp_root / rel_db.name
                src_conn = sqlite3.connect(str(src_path), timeout=30)
                try:
                    try:
                        src_conn.execute("PRAGMA journal_mode=WAL;")
                    except Exception:
                        pass
                    dst_conn = sqlite3.connect(str(dst_tmp))
                    try:
                        src_conn.backup(dst_conn)
                    finally:
                        dst_conn.close()
                finally:
                    src_conn.close()
                zf.write(dst_tmp, arcname=str(rel_db).replace("\\", "/"))
                backed_up.append(str(rel_db))
            for rel_file in TARGET_FILES:
                f_path = root / rel_file
                if f_path.exists():
                    zf.write(f_path, arcname=str(rel_file).replace("\\", "/"))
                    backed_up.append(str(rel_file))

    if not backed_up:
        zip_path.unlink(missing_ok=True)
        print("[MAINT] No SQLite databases found to back up.")
        return None

    # Prune old backup zips
    cutoff = time.time() - (keep_days * 86400)
    removed_zips = 0
    for old_zip in backup_dir.glob("webswinger_dbs_*.zip"):
        if old_zip != zip_path and old_zip.stat().st_mtime < cutoff:
            old_zip.unlink(missing_ok=True)
            removed_zips += 1

    size_mb = zip_path.stat().st_size / (1024 * 1024)
    print(f"[MAINT] Backed up {len(backed_up)} DB(s) -> {zip_path.name} ({size_mb:.2f} MB) | Pruned {removed_zips} old backup(s).")
    return zip_path


def prune_old_logs(logs_dir: Path = ROOT_DIR / "logs", keep_days: int = 14) -> int:
    if not logs_dir.exists():
        return 0
    cutoff = time.time() - (keep_days * 86400)
    removed = 0
    for log_file in logs_dir.glob("*.log"):
        if log_file.stat().st_mtime < cutoff:
            log_file.unlink(missing_ok=True)
            removed += 1
    print(f"[MAINT] Pruned {removed} log file(s) older than {keep_days} days.")
    return removed


def main() -> int:
    parser = argparse.ArgumentParser(description="WebSwinger DB backup and log rotation")
    parser.add_argument("--keep-backups", type=int, default=7)
    parser.add_argument("--keep-logs", type=int, default=14)
    args = parser.parse_args()

    backup_sqlite_dbs(keep_days=args.keep_backups)
    prune_old_logs(keep_days=args.keep_logs)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
