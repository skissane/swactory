from io import StringIO
from pathlib import Path

import pytest
from django.contrib.auth.models import User
from django.core.management import call_command


def _run() -> str:
    out = StringIO()
    call_command("ensure_superuser", stdout=out)
    return out.getvalue()


@pytest.fixture(autouse=True)
def _no_initial_password(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SWACTORY_INITIAL_ADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("SWACTORY_INITIAL_ADMIN_PASSWORD_FILE", raising=False)
    monkeypatch.delenv("SWACTORY_ADMIN_EMAIL", raising=False)


@pytest.mark.django_db
def test_creates_with_random_password() -> None:
    output = _run()
    password = output.split("with password: ")[1].split()[0]
    user = User.objects.get(username="admin")
    assert user.is_superuser
    assert user.check_password(password)


@pytest.mark.django_db
def test_creates_with_password_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SWACTORY_INITIAL_ADMIN_PASSWORD", " from-env ")
    output = _run()
    assert "from-env" not in output
    assert User.objects.get(username="admin").check_password("from-env")


@pytest.mark.django_db
def test_creates_with_password_from_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = tmp_path / "password"
    path.write_text("from-file\n")
    monkeypatch.setenv("SWACTORY_INITIAL_ADMIN_PASSWORD_FILE", str(path))
    assert str(path) in _run()
    assert User.objects.get(username="admin").check_password("from-file")


@pytest.mark.django_db
def test_empty_or_missing_file_means_random_password(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SWACTORY_INITIAL_ADMIN_PASSWORD_FILE", str(tmp_path / "missing"))
    assert "with password: " in _run()


@pytest.mark.django_db
def test_repairs_existing_user_and_keeps_password() -> None:
    User.objects.create_user(username="admin", password="kept", is_active=False)
    assert "Repaired" in _run()
    user = User.objects.get(username="admin")
    assert user.is_active
    assert user.is_staff
    assert user.is_superuser
    assert user.check_password("kept")


@pytest.mark.django_db
def test_leaves_healthy_superuser_alone() -> None:
    User.objects.create_superuser(username="admin", password="kept")
    assert _run() == ""


@pytest.mark.django_db
def test_sets_the_email_address(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SWACTORY_ADMIN_EMAIL", " you@example.com ")
    _run()
    assert User.objects.get(username="admin").email == "you@example.com"
    # Kept as it is when the variable isn't set, and changed on an existing user when it is.
    monkeypatch.delenv("SWACTORY_ADMIN_EMAIL")
    assert "email" not in _run()
    assert User.objects.get(username="admin").email == "you@example.com"
    monkeypatch.setenv("SWACTORY_ADMIN_EMAIL", "other@example.com")
    assert "Set the email address of 'admin' to other@example.com." in _run()
    assert User.objects.get(username="admin").email == "other@example.com"
