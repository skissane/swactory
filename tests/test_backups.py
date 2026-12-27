import sqlite3
from pathlib import Path

import pytest
from django.core.management import call_command
from django.db import connection
from django.db.migrations.recorder import MigrationRecorder

from swactory.core import backups
from swactory.core.models import Portfolio

# VACUUM can't run in a transaction, which the tests otherwise do.
pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def _directory(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(backups, "directory", lambda: tmp_path / "backups")


def copies() -> list[Path]:
    return sorted(backups.directory().glob("*"))


def test_a_backup_has_the_data(capsys: pytest.CaptureFixture[str]) -> None:
    Portfolio.objects.create(name="Shop")
    call_command("backup")
    [copy] = copies()
    assert str(copy) in capsys.readouterr().out
    assert copy.stat().st_mode & 0o777 == 0o600
    with sqlite3.connect(copy) as database:
        assert database.execute("SELECT name FROM core_portfolio").fetchall() == [("Shop",)]
    database.close()


def test_only_pending_migrations_need_a_backup() -> None:
    call_command("migrate_with_backup", verbosity=0)
    assert copies() == []


def test_pending_migrations(monkeypatch: pytest.MonkeyPatch) -> None:
    """The oldest automatic copies go, and one that someone asked for stays."""
    applied = MigrationRecorder.applied_migrations
    monkeypatch.setattr("swactory.core.management.commands.migrate_with_backup.call_command", lambda *_, **__: None)
    call_command("backup")
    for _ in range(backups.KEPT + 1):
        with monkeypatch.context() as patch:
            patch.setattr(
                MigrationRecorder,
                "applied_migrations",
                lambda self: {k: v for k, v in applied(self).items() if k != ("core", "0003_portfolios")},
            )
            call_command("migrate_with_backup")
    names = [path.name for path in copies()]
    assert len(names) == backups.KEPT + 1
    assert sum(name.startswith("manual-") for name in names) == 1


def test_a_new_database_needs_no_backup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("swactory.core.management.commands.migrate_with_backup.call_command", lambda *_, **__: None)
    monkeypatch.setattr(MigrationRecorder, "applied_migrations", lambda _: {})
    call_command("migrate_with_backup")
    assert not backups.directory().exists()


def test_the_backups_are_beside_the_database(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.undo()
    assert backups.directory() == Path(connection.settings_dict["NAME"]).parent / "backups"
