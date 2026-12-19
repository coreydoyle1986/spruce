"""Nightly SQLite backup with an integrity check."""

import time
from pathlib import Path

from keeper.backup import run_backup_cycle, seconds_until_hour


def main() -> None:
    import os

    data = Path(os.environ.get("KEEPER_DATA_DIR", "/data/keeper"))
    database = data / "keeper.sqlite3"
    backups = data / "backups"
    if database.is_file():
        run_backup_cycle(database, backups)
    while True:
        time.sleep(seconds_until_hour(3))
        if database.is_file():
            run_backup_cycle(database, backups)


if __name__ == "__main__":
    main()
