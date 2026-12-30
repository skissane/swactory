"""Controller upgrades, from checking main to recording the service result."""

import json
from datetime import timedelta
from email.message import Message
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone
from pytest_django.fixtures import Settings

from swactory.core import updates, upgrade
from swactory.core.models import UpdateCheck, UpgradeRecord

SHA = "a" * 40


@pytest.fixture
def host(settings: Settings, tmp_path: Path) -> Path:
    settings.SWACTORY_UPGRADE_DIR = tmp_path
    settings.SWACTORY_COMMIT_ID = "b" * 40
    (tmp_path / "request").touch()
    write_status(tmp_path)
    return tmp_path


def write_status(directory: Path, state: str = "idle", **fields: object) -> None:
    (directory / "status.json").write_text(json.dumps({"state": state, "preflight": {"ok": True}, **fields}))


def offer_update(running: str = "b" * 40) -> None:
    """A check, made while ``running`` ran, that found SHA ahead of it with its image published."""
    UpdateCheck.objects.update_or_create(
        pk=1,
        defaults={
            "checked_at": timezone.now(),
            "running_sha": running,
            "latest_sha": SHA,
            "ahead_by": 2,
            "image_published": True,
        },
    )


def compare(status: str, ahead_by: int) -> bytes:
    return json.dumps({"status": status, "ahead_by": ahead_by}).encode()


def test_unavailable(settings: Settings, tmp_path: Path) -> None:
    assert upgrade.read_status().state == "unconfigured"
    assert upgrade.read_log() == ("", False)
    settings.SWACTORY_UPGRADE_DIR = tmp_path
    assert upgrade.read_status().state == "missing_status"
    for data in (
        "{",
        "[]",
        '{"state":"idle"}',
        '{"state":"bad","preflight":{"ok":true}}',
        '{"state":"idle","preflight":{"ok":"yes"}}',
    ):
        (tmp_path / "status.json").write_text(data)
        snapshot = upgrade.read_status()
        assert snapshot.state == "invalid_status"
        assert not snapshot.can_upgrade


@pytest.mark.parametrize(
    ("preflight", "reason"),
    [
        ({"ok": False, "reason": "no release"}, "no release"),
        ({"ok": False}, "preflight failed"),
    ],
)
def test_preflight(host: Path, admin_client: Client, preflight: dict[str, object], reason: str) -> None:
    offer_update()
    write_status(host, preflight=preflight)
    assert reason in upgrade.read_status().reason
    admin_client.post("/upgrade/start/")
    assert not (host / "request").read_bytes()


def test_request_file(host: Path) -> None:
    assert upgrade.read_status().state == "idle"
    with patch("os.access", return_value=False):
        assert not upgrade.read_status().can_upgrade
    (host / "request").unlink()
    assert "missing" in upgrade.read_status().reason


def test_request(host: Path, admin_client: Client, admin_user: User) -> None:
    path = host / "request"
    inode = path.stat().st_ino
    assert not upgrade.request_upgrade("nothing to upgrade to")
    assert not path.read_bytes()
    offer_update()
    # The page names the commit it offered, whatever the form says.
    assert admin_client.post("/upgrade/start/", {"target_sha": "c" * 40}).status_code == 302
    assert path.stat().st_ino == inode
    payload = json.loads(path.read_bytes())
    assert set(payload) == {"requested_by", "requested_at", "target_sha"}
    assert payload["requested_by"] == admin_user.username
    assert payload["target_sha"] == SHA
    assert admin_client.get("/upgrade/status/").json()["state"] == "requested"
    assert not upgrade.request_upgrade("other")
    payload["requested_at"] = (timezone.now() - upgrade.PICKUP_TIMEOUT).isoformat()
    path.write_text(json.dumps(payload))
    assert upgrade.read_status().state == "not_picked_up"
    assert b"did not pick up" in admin_client.get("/upgrade/").content
    assert upgrade.request_upgrade("retry")
    start = timezone.now()
    write_status(host, "running", started_at=start.isoformat())
    assert not upgrade.request_upgrade("other")
    assert b"upgrade.js" in admin_client.get("/upgrade/").content
    assert upgrade.expected_seconds() == 120
    write_status(
        host,
        "ok",
        started_at=start.isoformat(),
        finished_at=(start + timedelta(seconds=90)).isoformat(),
        exit_code=0,
        to_sha=SHA,
    )
    assert admin_client.get("/upgrade/status/").json()["elapsed_seconds"] == 90
    assert b"Succeeded" in admin_client.get("/upgrade/").content
    assert UpgradeRecord.objects.get().requested_by == "retry"
    assert upgrade.expected_seconds() == 180


@pytest.mark.parametrize("interrupted", [True, False])
def test_failed(host: Path, admin_client: Client, interrupted: bool) -> None:
    now = timezone.now()
    write_status(
        host,
        "failed",
        started_at=(now - timedelta(seconds=300)).isoformat(),
        finished_at=None if interrupted else now.isoformat(),
        exit_code=None if interrupted else 2,
    )
    assert b"Failed" in admin_client.get("/upgrade/").content
    record = UpgradeRecord.objects.get()
    assert record.duration_seconds == (None if interrupted else 300)
    assert record.exit_code == (None if interrupted else 2)
    assert upgrade.expected_seconds() == 120


def test_log(host: Path, admin_client: Client) -> None:
    assert upgrade.read_log() == ("", False)
    path = host / "upgrade.log"
    path.write_bytes(b"x" * upgrade.MAX_LOG_BYTES + b"\xff")
    log, truncated = upgrade.read_log()
    assert truncated and len(log) == upgrade.MAX_LOG_BYTES and log.endswith("\ufffd")
    script = "<script>alert(1)</script>"
    path.write_text(script)
    write_status(host, preflight={"ok": False, "reason": script})
    UpdateCheck.objects.create(pk=1, checked_at=timezone.now(), running_sha="b" * 40, error=script)
    html = admin_client.get("/upgrade/").content
    assert script.encode() not in html
    assert html.count(b"&lt;script&gt;") == 3


def test_staff_only(client: Client, user: User) -> None:
    for url in ("/upgrade/", "/upgrade/status/", "/upgrade/start/", "/upgrade/check/"):
        method = client.post if url.endswith(("start/", "check/")) else client.get
        assert method(url).status_code == 302
        client.force_login(user)
        assert method(url).status_code == 403
        assert b"/upgrade/" not in client.get("/").content
        client.logout()


def test_post_only(admin_user: User) -> None:
    client = Client(enforce_csrf_checks=True)
    client.force_login(admin_user)
    for url in ("/upgrade/check/", "/upgrade/start/"):
        assert client.get(url).status_code == 405
        assert client.post(url).status_code == 403


def test_update(host: Path, admin_client: Client, settings: Settings) -> None:
    assert b'hx-post="/upgrade/check/"' in admin_client.get("/").content
    answers = [SHA.encode(), compare("ahead", 2), b'{"token":"anonymous"}', b""]
    with patch.object(updates, "_fetch", side_effect=answers) as fetch:
        response = admin_client.post("/upgrade/check/", headers={"HX-Request": "true"})
        assert b"Update available" in response.content
        assert fetch.call_args_list[1].args[0].endswith(f"/compare/{'b' * 40}...{SHA}?per_page=1&page=2")
        assert fetch.call_args.args[0].endswith("/manifests/sha-" + SHA)
        assert fetch.call_args.args[2] == "HEAD"
    html = admin_client.get("/upgrade/").content
    assert b'hx-post="/upgrade/check/"' not in html
    assert b"Upgrade controller" in html
    assert b"/commit/" + SHA.encode() in html
    settings.SWACTORY_COMMIT_ID = SHA[:7]
    with patch.object(updates, "_fetch", return_value=SHA.encode()) as fetch:
        assert admin_client.post("/upgrade/check/").status_code == 302
        assert fetch.call_count == 1
    assert b"Up to date" in admin_client.get("/upgrade/").content
    assert b"Update available" not in admin_client.get("/").content


@pytest.mark.parametrize("code", [404, 503])
def test_manifest(host: Path, admin_client: Client, code: int) -> None:
    error = HTTPError("https://ghcr.io", code, "unavailable", Message(), None)
    answers = [BytesIO(SHA.encode()), BytesIO(compare("ahead", 1)), BytesIO(b'{"token":"test"}'), error]
    with patch("urllib.request.urlopen", side_effect=answers):
        updates.check_for_update()
    html = admin_client.get("/upgrade/").content
    assert (b"Image not published" if code == 404 else b"Check failed") in html
    assert b"Upgrade controller" not in html


@pytest.mark.django_db
def test_response_too_large(settings: Settings) -> None:
    """A response past the limit fails the check, saying so, rather than being cut short."""
    with patch("urllib.request.urlopen", return_value=BytesIO(b"a" * (updates.LIMIT + 1))):
        updates.check_for_update()
    assert UpdateCheck.objects.get().error.endswith(f"/commits/main returned more than {updates.LIMIT} bytes.")


@pytest.mark.django_db
@pytest.mark.parametrize(
    "answers", [[TimeoutError()], [b"bad"], [SHA.encode(), b"[]"], [SHA.encode(), compare("ahead", 1), b"{}"]]
)
def test_check_failed(answers: list[object], settings: Settings) -> None:
    settings.SWACTORY_COMMIT_ID = "b" * 40
    with patch.object(updates, "_fetch", side_effect=answers):
        updates.check_for_update()
    assert UpdateCheck.objects.get().error


@pytest.mark.parametrize(("status", "ahead_by"), [("behind", 0), ("diverged", 3), ("identical", 0)])
def test_main_not_ahead(host: Path, admin_client: Client, status: str, ahead_by: int) -> None:
    with patch.object(updates, "_fetch", side_effect=[SHA.encode(), compare(status, ahead_by)]) as fetch:
        updates.check_for_update()
    # Not even the image is checked.
    assert fetch.call_count == 2
    html = admin_client.get("/upgrade/").content
    assert b"Main isn't ahead of the running commit" in html
    assert b"Upgrade controller" not in html


def test_check_kept_for_running_commit(host: Path, admin_client: Client, settings: Settings) -> None:
    """Running A, a check finds B; the host then installs a newer C, which mustn't be offered B."""
    offer_update("b" * 40)
    assert b"Update available" in admin_client.get("/").content
    settings.SWACTORY_COMMIT_ID = "c" * 40
    html = admin_client.get("/").content
    assert b"Update available" not in html
    # Checked afresh for C, which main (B) is behind.
    assert b'hx-post="/upgrade/check/"' in html
    assert not upgrade.request_upgrade("staff")
    with patch.object(updates, "_fetch", side_effect=[SHA.encode(), compare("behind", 0)]):
        updates.check_for_update()
    check = UpdateCheck.objects.get()
    assert (check.running_sha, check.ahead_by, check.image_published) == ("c" * 40, 0, False)
    assert b"Update available" not in admin_client.get("/upgrade/").content


def test_request_not_written(host: Path, admin_client: Client) -> None:
    offer_update()
    with patch.object(Path, "write_text", side_effect=PermissionError):
        response = admin_client.post("/upgrade/start/")
    assert response.status_code == 503
    assert b"request file mount" in response.content


def test_check_refreshes_upgrade_page(host: Path, admin_client: Client) -> None:
    """On the Upgrade page itself, a check reloads the page, whose button depends on it."""
    with patch.object(updates, "_fetch", side_effect=TimeoutError):
        response = admin_client.post("/upgrade/check/", {"refresh": "1"}, headers={"HX-Request": "true"})
    assert response.headers["HX-Refresh"] == "true"
