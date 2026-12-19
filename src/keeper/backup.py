"""Consistent SQLite backups. The live database is never replaced by a restore check."""

import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from keeper.db import connect

DAILY_KEEP = 7
WEEKLY_KEEP = 8


def backup_database(db_path: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    source = connect(db_path)
    target = sqlite3.connect(dest)
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()


def run_backup_cycle(db_path: Path, backup_dir: Path, now: datetime | None = None) -> dict:
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    backup_dir.mkdir(parents=True, exist_ok=True)
    daily = backup_dir / f"keeper-{moment.strftime('%Y%m%d')}.sqlite3"
    weekly = backup_dir / f"keeper-week-{moment.strftime('%G-W%V')}.sqlite3"
    backup_database(db_path, daily)
    backup_database(db_path, weekly)
    prune_backups(backup_dir)
    restore_ok = prove_restore(daily)
    status = {
        "last_backup_at": moment.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "last_backup_name": daily.name,
        "last_restore_check_at": moment.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "last_restore_ok": restore_ok,
        "daily_count": len(list(backup_dir.glob("keeper-????????.sqlite3"))),
        "weekly_count": len(list(backup_dir.glob("keeper-week-*.sqlite3"))),
    }
    (backup_dir / "status.json").write_text(json.dumps(status, indent=2) + "\n", encoding="utf-8")
    return status


def prove_restore(backup_path: Path) -> bool:
    """Copy the backup into a temporary database and run SQLite's integrity check."""
    temporary = backup_path.with_name(backup_path.stem + ".restore-check.sqlite3")
    try:
        backup_database(backup_path, temporary)
        checked = sqlite3.connect(temporary)
        try:
            row = checked.execute("PRAGMA integrity_check").fetchone()
            return bool(row and row[0] == "ok")
        finally:
            checked.close()
    except sqlite3.DatabaseError:
        return False
    finally:
        temporary.unlink(missing_ok=True)
        for suffix in ("-wal", "-shm"):
            extra = Path(str(temporary) + suffix)
            extra.unlink(missing_ok=True)


def prune_backups(backup_dir: Path) -> None:
    dailies = sorted(backup_dir.glob("keeper-????????.sqlite3"))
    for old in dailies[:-DAILY_KEEP]:
        old.unlink()
    weeklies = sorted(path for path in backup_dir.glob("keeper-week-*.sqlite3") if path.is_file())
    for old in weeklies[:-WEEKLY_KEEP]:
        old.unlink()


def read_backup_status(data_dir: Path) -> dict | None:
    path = data_dir / "backups" / "status.json"
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    return payload


def seconds_until_hour(hour: int = 3, now: datetime | None = None) -> float:
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    target = moment.replace(hour=hour, minute=0, second=0, microsecond=0)
    if target <= moment:
        target += timedelta(days=1)
    return (target - moment).total_seconds()


def main() -> None:
    from keeper.config import load_settings
    from keeper.timeutil import utcnow

    settings = load_settings()
    if len(sys.argv) > 1:
        dest = Path(sys.argv[1])
        backup_database(settings.database_path, dest)
        print(dest.name)
        return
    status = run_backup_cycle(settings.database_path, settings.data_dir / "backups")
    print(status["last_backup_name"])


if __name__ == "__main__":
    main()
