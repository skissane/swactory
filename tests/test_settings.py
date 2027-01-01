import stat
from pathlib import Path

import pytest
from django.core.exceptions import ImproperlyConfigured

from swactory import settings


def test_secret_key_created_then_reused(tmp_path: Path) -> None:
    path = tmp_path / "sub" / "secret_key"
    key = settings._secret_key(path)
    assert len(key) == 100
    assert stat.S_IMODE(path.stat().st_mode) & 0o007 == 0
    assert settings._secret_key(path) == key


def test_secret_key_unreadable(tmp_path: Path) -> None:
    # A directory where the file should be can't be read as one.
    path = tmp_path / "secret_key"
    path.mkdir()
    with pytest.raises(ImproperlyConfigured, match="Could not read"):
        settings._secret_key(path)


def test_secret_key_unwritable(tmp_path: Path) -> None:
    parent = tmp_path / "file"
    parent.write_text("")
    with pytest.raises(ImproperlyConfigured, match="Could not write"):
        settings._secret_key(parent / "secret_key")


def test_secret_key_created_by_another_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "secret_key"

    def lose_race(target: Path, text: str) -> None:
        target.write_text("theirs\n", encoding="utf-8")
        raise FileExistsError(target)

    monkeypatch.setattr(settings, "_write_new_file_private", lose_race)
    assert settings._secret_key(path) == "theirs"


@pytest.mark.parametrize(("value", "expected"), [("1", True), ("true", True), ("0", False), ("FALSE", False)])
def test_env_bool(monkeypatch: pytest.MonkeyPatch, value: str, expected: bool) -> None:
    monkeypatch.setenv("SWACTORY_TEST_BOOL", value)
    assert settings._env_bool("SWACTORY_TEST_BOOL", not expected) is expected


def test_env_bool_default_and_invalid(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SWACTORY_TEST_BOOL", raising=False)
    assert settings._env_bool("SWACTORY_TEST_BOOL", True) is True
    monkeypatch.setenv("SWACTORY_TEST_BOOL", " ")
    assert settings._env_bool("SWACTORY_TEST_BOOL", True) is True
    monkeypatch.setenv("SWACTORY_TEST_BOOL", "yes")
    with pytest.raises(ImproperlyConfigured):
        settings._env_bool("SWACTORY_TEST_BOOL", True)


@pytest.mark.parametrize(
    ("value", "expected"),
    [("1", "{asctime} {levelname} {name}: {message}"), ("0", "{levelname} {name}: {message}")],
)
def test_log_format(monkeypatch: pytest.MonkeyPatch, value: str, expected: str) -> None:
    monkeypatch.setenv("SWACTORY_LOG_TIMESTAMPS", value)
    assert settings._log_format() == expected


def test_env_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SWACTORY_TEST_LIST", " a, ,b ")
    assert settings._env_list("SWACTORY_TEST_LIST") == ["a", "b"]


def test_env_hostnames(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SWACTORY_TEST_HOSTS", "Swactory.Example.com, localhost,")
    assert settings._env_hostnames("SWACTORY_TEST_HOSTS") == ["swactory.example.com", "localhost"]


@pytest.mark.parametrize(
    "value", ["https://swactory.example.com", "swactory.example.com:443", "-bad.example.com", "a..b"]
)
def test_env_hostnames_invalid(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("SWACTORY_TEST_HOSTS", value)
    with pytest.raises(ImproperlyConfigured, match="must be hostnames"):
        settings._env_hostnames("SWACTORY_TEST_HOSTS")


def test_secret_key_write_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(target: Path, text: str) -> None:
        raise PermissionError(target)

    monkeypatch.setattr(settings, "_write_new_file_private", fail)
    with pytest.raises(ImproperlyConfigured, match="Could not write"):
        settings._secret_key(tmp_path / "secret_key")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("", ""),
        ("https://Team.cloudflareaccess.com/", "https://team.cloudflareaccess.com"),
        ("team.cloudflareaccess.com", "https://team.cloudflareaccess.com"),
    ],
)
def test_cf_access_team_domain(monkeypatch: pytest.MonkeyPatch, value: str, expected: str) -> None:
    monkeypatch.setenv("SWACTORY_TEST_TEAM", value)
    assert settings._env_cf_access_team_domain("SWACTORY_TEST_TEAM") == expected


@pytest.mark.parametrize("value", ["http://team.cloudflareaccess.com", "https://team.cloudflareaccess.com/path"])
def test_cf_access_team_domain_invalid(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("SWACTORY_TEST_TEAM", value)
    with pytest.raises(ImproperlyConfigured, match="Cloudflare Access team domain"):
        settings._env_cf_access_team_domain("SWACTORY_TEST_TEAM")


def test_cf_access_aud(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SWACTORY_TEST_AUD", " abc123 ")
    assert settings._env_cf_access_aud("SWACTORY_TEST_AUD") == "abc123"
    monkeypatch.setenv("SWACTORY_TEST_AUD", "abc 123")
    with pytest.raises(ImproperlyConfigured, match="whitespace"):
        settings._env_cf_access_aud("SWACTORY_TEST_AUD")


def test_storages_hash_collected_files_only() -> None:
    assert settings._storages("/app/staticfiles")["staticfiles"]["BACKEND"].endswith(
        "CompressedManifestStaticFilesStorage"
    )
    assert settings._storages(None)["staticfiles"]["BACKEND"] == "django.contrib.staticfiles.storage.StaticFilesStorage"


def test_client_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SWACTORY_TEST_IDS", " one.access, ,two.access")
    assert settings._env_client_ids("SWACTORY_TEST_IDS") == {"one.access", "two.access"}
    monkeypatch.setenv("SWACTORY_TEST_IDS", "one.access,a=b")
    with pytest.raises(ImproperlyConfigured, match="must be service token client IDs, not 'a=b'"):
        settings._env_client_ids("SWACTORY_TEST_IDS")
