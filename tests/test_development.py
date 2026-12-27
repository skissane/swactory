from pathlib import Path

import pytest
from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import Client

from swactory.secret_key import read_or_create


def test_the_secret_key_is_made_once(tmp_path: Path) -> None:
    path = tmp_path / "secret_key"
    key = read_or_create(path)
    assert len(key) >= 50
    assert path.stat().st_mode & 0o777 == 0o600
    assert read_or_create(path) == key


@pytest.mark.django_db
def test_ensure_superuser(client: Client, capsys: pytest.CaptureFixture[str]) -> None:
    call_command("ensure_superuser")
    password = capsys.readouterr().out.split()[-1]
    assert client.login(username="admin", password=password)
    call_command("ensure_superuser")
    assert capsys.readouterr().out == ""
    assert User.objects.count() == 1


@pytest.mark.django_db
def test_worker_token_can_print_only_the_token(capsys: pytest.CaptureFixture[str]) -> None:
    call_command("worker_token", "mac", verbosity=0)
    output = capsys.readouterr()
    assert output.err == ""
    assert output.out.startswith("swactory_worker_")
