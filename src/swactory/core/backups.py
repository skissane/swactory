"""Copies of the database, which go in `backups` beside it."""

from datetime import UTC, datetime
from pathlib import Path

from django.db import connection

AUTOMATIC = "pre-migrate"
KEPT = 5


def directory() -> Path:
    return Path(connection.settings_dict["NAME"]).parent / "backups"


def back_up(reason: str) -> Path:
    """Copy the database, which can stay in use meanwhile, and return the copy's path."""
    directory().mkdir(mode=0o700, exist_ok=True)
    path = directory() / f"{reason}-{datetime.now(UTC):%Y%m%dT%H%M%S%fZ}.sqlite3"
    with connection.cursor() as cursor:
        cursor.execute("VACUUM INTO %s", [str(path)])
    # The database holds password hashes and private logs.
    path.chmod(0o600)
    return path


def prune() -> None:
    """Delete all but the newest automatic copies, leaving those that someone asked for."""
    for path in sorted(directory().glob(f"{AUTOMATIC}-*.sqlite3"))[:-KEPT]:
        path.unlink()
