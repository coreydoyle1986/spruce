"""Nightly backup loop for the Compose stack. No host cron, and no published port."""

import time

from keeper.backup import run_backup_cycle, seconds_until_hour
from keeper.config import load_settings
from keeper.logging_setup import log_event, setup_logging
import logging

log = logging.getLogger("keeper.backup")


def main() -> None:
    settings = load_settings()
    setup_logging(settings.log_level)
    backup_dir = settings.data_dir / "backups"
    while True:
        try:
            if settings.database_path.is_file():
                status = run_backup_cycle(settings.database_path, backup_dir)
                log_event(
                    log,
                    logging.INFO,
                    "Backup finished",
                    "backup.completed",
                    restore_ok=status["last_restore_ok"],
                    daily_count=status["daily_count"],
                )
            else:
                log_event(log, logging.INFO, "Waiting for the database", "backup.waiting")
        except Exception as exc:
            log_event(log, logging.ERROR, "Backup failed", "backup.failed", error=exc.__class__.__name__)
        time.sleep(max(60.0, seconds_until_hour(3)))


if __name__ == "__main__":
    main()
