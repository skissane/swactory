import json
from collections.abc import Callable
from datetime import timedelta
from typing import Any, NamedTuple

import pytest
from django.contrib.auth.models import User
from django.core.management import CommandError, call_command
from django.test import Client
from django.utils import timezone

from swactory import protocol
from swactory.core import jobs, worker_tokens
from swactory.core.models import Job, Worker

# So that they can submit jobs for owner/repo.
pytestmark = pytest.mark.usefixtures("portfolio")

LEASE = "x" * protocol.MIN_LEASE_LENGTH
TIME = "2026-12-27T12:00:00+11:00"


class Reply(NamedTuple):
    status_code: int
    content: bytes


type Post = Callable[..., Reply]


@pytest.fixture
def worker(db: None) -> Worker:
    return Worker.objects.create(name="box")


@pytest.fixture
def post(worker: Worker) -> Post:
    """Calls the workers' API as worker, from a client that would fail a CSRF check."""
    token = worker_tokens.issue(worker)
    client = Client(enforce_csrf_checks=True)

    def call(path: str, body: dict[str, Any] | None = None, token: str = token) -> Reply:
        response = client.post(
            f"/api/worker/{path}",
            json.dumps(body or {}),
            content_type="application/json",
            headers={"Authorization": f"Bearer {token}"},
        )
        return Reply(response.status_code, response.content)

    return call


def submit(**fields: Any) -> Job:
    url = "https://github.com/Owner/Repo/issues/7"
    return jobs.submit(**{"command": "plan-issue", "url": url, "harness": "claude", "requested_by": None, **fields})


@pytest.fixture
def job(post: Post) -> Job:
    """A job that the worker is running."""
    job = submit()
    assert post("claim", {"lease": LEASE}).status_code == 200
    return job


def test_heartbeat(post: Post, worker: Worker) -> None:
    before = timezone.now()
    response = post("heartbeat")
    assert (response.status_code, json.loads(response.content)) == (
        200,
        {"name": "box", "enabled": True, "settings": {"max_jobs": 1, "isolate": True}, "upgrade_target": None},
    )
    worker.refresh_from_db()
    assert worker.last_seen_at is not None
    assert worker.last_seen_at >= before


def test_a_call_needs_a_current_token(post: Post, worker: Worker, client: Client, user: User) -> None:
    assert post("heartbeat", token="wrong").status_code == 401
    old = worker_tokens.issue(worker)
    new = worker_tokens.issue(worker)
    assert post("heartbeat", token=old).status_code == 401
    assert post("heartbeat", token=new).status_code == 200
    assert worker_tokens.revoke(worker)
    assert not worker_tokens.revoke(worker)
    assert post("heartbeat", token=new).status_code == 401
    # Nor does a user's session do.
    client.force_login(user)
    assert client.post("/api/worker/heartbeat").status_code == 401


def test_a_token_works_only_for_the_workers_api(worker: Worker, client: Client) -> None:
    headers = {"Authorization": f"Bearer {worker_tokens.issue(worker)}"}
    assert client.get("/", headers=headers).status_code == 302
    assert client.get("/api/openapi.json", headers=headers).status_code == 302


def test_claim(post: Post) -> None:
    body = {"lease": LEASE}
    default_settings = {"max_jobs": 1, "isolate": True}
    assert json.loads(post("claim", body).content) == {
        "job": None,
        "settings": default_settings,
        "upgrade_target": None,
    }
    job = submit(command="implement-issue", model="opus", effort="high", plan=True)
    expected = {
        "id": job.pk,
        "command": "implement-issue",
        "url": "https://github.com/Owner/Repo/issues/7",
        "harness": "claude",
        "model": "opus",
        "effort": "high",
        "plan": True,
        "review": False,
        "repoutils_source": "bundled",
        "repoutils_ref": "",
    }
    for _ in range(2):
        assert json.loads(post("claim", body).content) == {
            "job": expected,
            "settings": default_settings,
            "upgrade_target": None,
        }


def test_claim_latest_main(post: Post) -> None:
    job = submit(repoutils_source="main")
    claimed = json.loads(post("claim", {"lease": LEASE}).content)["job"]
    assert (claimed["id"], claimed["repoutils_source"], claimed["repoutils_ref"]) == (job.pk, "main", "")


def test_update_records_repoutils_resolved(post: Post, job: Job) -> None:
    path = f"jobs/{job.pk}/update"
    assert post(path, {"lease": LEASE, "repoutils_resolved": "0.7.0"}).status_code == 200
    assert post(path, {"lease": LEASE, "repoutils_resolved": "0.8.0"}).status_code == 200
    job.refresh_from_db()
    assert job.repoutils_resolved == "0.7.0"
    assert post(path, {"lease": LEASE, "repoutils_resolved": "x" * 101}).status_code == 422


def test_running_a_job(post: Post, job: Job) -> None:
    path = f"jobs/{job.pk}/update"
    lines = [{"sequence": n, "time": TIME, "text": f"line {n}"} for n in range(2)]
    response = post(path, {"lease": LEASE, "lines": lines})
    assert json.loads(response.content) == {"status": "running", "cancel": False}
    jobs.cancel(job.pk)
    assert json.loads(post(path, {"lease": LEASE}).content) == {"status": "cancelling", "cancel": True}
    ending = {"exit_code": -2, "result": "Stopped"}
    for _ in range(2):
        response = post(path, {"lease": LEASE, "lines": lines, "ending": ending})
        assert json.loads(response.content) == {"status": "cancelled", "cancel": False}
    job.refresh_from_db()
    assert (job.exit_code, job.result) == (-2, "Stopped")
    assert [line.text for line in job.log_lines.all()] == ["line 0", "line 1"]


def test_a_wrong_lease_or_worker(post: Post, job: Job) -> None:
    path = f"jobs/{job.pk}/update"
    assert post(path, {"lease": LEASE + "y"}).status_code == 409
    other = worker_tokens.issue(Worker.objects.create(name="other"))
    assert post(path, {"lease": LEASE}, token=other).status_code == 409


def test_a_lease_works_for_one_job(post: Post, job: Job) -> None:
    post(f"jobs/{job.pk}/update", {"lease": LEASE, "ending": {"exit_code": 0, "result": ""}})
    submit()
    assert post("claim", {"lease": LEASE}).status_code == 409


def test_a_disabled_worker_can_finish_its_job(post: Post, job: Job) -> None:
    Worker.objects.update(enabled=False)
    submit()
    body = {"lease": LEASE.upper()}
    assert json.loads(post("claim", body).content) == {
        "job": None,
        "settings": {"max_jobs": 1, "isolate": True},
        "upgrade_target": None,
    }
    ending = {"exit_code": 0, "result": ""}
    response = post(f"jobs/{job.pk}/update", {"lease": LEASE, "ending": ending})
    assert json.loads(response.content)["status"] == "succeeded"


def test_a_call_from_one_worker_finds_the_lost_jobs_of_another(post: Post, job: Job) -> None:
    Job.objects.update(lease_expires_at=timezone.now() - timedelta(seconds=1))
    post("heartbeat", token=worker_tokens.issue(Worker.objects.create(name="other")))
    job.refresh_from_db()
    assert job.status == "lost"


LINE = {"sequence": 0, "time": TIME, "text": ""}


@pytest.mark.parametrize(
    "fields",
    [
        {"lease": "short"},
        {"lines": [LINE] * (protocol.MAX_LINES + 1)},
        {"lines": [LINE | {"text": "x" * (protocol.MAX_LINE_LENGTH + 1)}]},
        {"lines": [LINE | {"text": "\ud800"}]},
        {"lines": [LINE | {"sequence": -1}]},
        {"lines": [LINE | {"time": "2026-12-27T12:00:00"}]},
        {"ending": {"exit_code": 0, "result": "x" * (protocol.MAX_RESULT_LENGTH + 1)}},
        {"ending": {"exit_code": 2**40, "result": ""}},
    ],
)
def test_an_update_refuses(post: Post, job: Job, fields: dict[str, Any]) -> None:
    assert post(f"jobs/{job.pk}/update", {"lease": LEASE, **fields}).status_code == 422
    job.refresh_from_db()
    assert job.status == "running"
    assert not job.log_lines.exists()


def test_the_largest_update_fits(post: Post, job: Job) -> None:
    # JSON writes this character as 12 bytes.
    text = "\U0001f3ed" * protocol.MAX_LINE_LENGTH
    lines = [{"sequence": n, "time": TIME, "text": text} for n in range(protocol.MAX_LINES)]
    ending = {"exit_code": 0, "result": "\U0001f3ed" * protocol.MAX_RESULT_LENGTH}
    response = post(f"jobs/{job.pk}/update", {"lease": LEASE, "lines": lines, "ending": ending})
    assert response.status_code == 200
    assert job.log_lines.count() == protocol.MAX_LINES


def test_the_worker_token_command(post: Post, capsys: pytest.CaptureFixture[str]) -> None:
    call_command("worker_token", "new")
    output = capsys.readouterr()
    assert "Added worker new." in output.err
    token = output.out.strip()
    assert json.loads(post("heartbeat", token=token).content)["name"] == "new"
    call_command("worker_token", "new")
    assert "Added" not in capsys.readouterr().err
    assert post("heartbeat", token=token).status_code == 401
    for expected in ("Revoked new's token.", "new has no token."):
        call_command("worker_token", "new", "--revoke")
        assert expected in capsys.readouterr().err
    with pytest.raises(CommandError, match="no worker named nobody"):
        call_command("worker_token", "nobody", "--revoke")


def test_the_admin_issues_and_revokes_tokens(post: Post, worker: Worker, admin_client: Client) -> None:
    path = "/admin/core/worker/"
    chosen = {"action": "issue_token", "_selected_action": [worker.pk]}
    response = admin_client.post(path, chosen)
    assert "no-store" in response["Cache-Control"]
    token = response.context["token"]
    assert token in response.content.decode()
    assert post("heartbeat", token=token).status_code == 200
    page = admin_client.get(f"{path}{worker.pk}/change/").content.decode()
    worker.refresh_from_db()
    assert worker.token_hash is not None
    assert worker.token_hash not in page
    other = Worker.objects.create(name="other")
    both = [worker.pk, other.pk]
    response = admin_client.post(path, {**chosen, "_selected_action": both}, follow=True)
    assert "Select one worker" in response.content.decode()
    response = admin_client.post(path, {"action": "revoke_tokens", "_selected_action": both}, follow=True)
    assert "Tokens revoked: 1." in response.content.decode()
    assert post("heartbeat", token=token).status_code == 401


def test_the_worker_token_command_sets_a_client_id(capsys: pytest.CaptureFixture[str], worker: Worker) -> None:
    call_command("worker_token", "new", "--cf-client-id", " abc.access ")
    assert "Added worker new. Set new's service token client ID." in capsys.readouterr().err
    assert Worker.objects.get(name="new").cf_access_client_id == "abc.access"
    with pytest.raises(CommandError, match="Another worker has this client ID"):
        call_command("worker_token", "box", "--cf-client-id", "abc.access")
    with pytest.raises(CommandError, match="Enter a service token's client ID"):
        call_command("worker_token", "box", "--cf-client-id", "a b")
    call_command("worker_token", "new", "--cf-client-id", "")
    assert "Cleared new's service token client ID." in capsys.readouterr().err
    # Any number of workers may have none.
    assert Worker.objects.filter(cf_access_client_id="").count() == 2
    assert capsys.readouterr().out == ""


def test_the_admin_sets_a_client_id(worker: Worker, admin_client: Client) -> None:
    Worker.objects.create(name="other", cf_access_client_id="abc.access")
    path = f"/admin/core/worker/{worker.pk}/change/"
    form = {"name": "box", "enabled": "on", "max_jobs": "1", "isolate": "on"}
    response = admin_client.post(path, {**form, "cf_access_client_id": "abc.access"})
    assert "Another worker has this client ID." in response.content.decode()
    response = admin_client.post(path, {**form, "cf_access_client_id": " def.access "})
    assert response.status_code == 302
    worker.refresh_from_db()
    assert worker.cf_access_client_id == "def.access"
    assert "Has a service token" in admin_client.get("/admin/core/worker/").content.decode()


def test_version_snapshots(worker: Worker, post: Post) -> None:
    sha = "a" * 40
    assert post("heartbeat", {"sha": sha, "repoutils_version": "1.2.3"}).status_code == 200
    worker.refresh_from_db()
    assert (worker.sha, worker.repoutils_version) == (sha, "1.2.3")
    reported_at = worker.version_reported_at
    assert reported_at
    # The same report again leaves it as it was.
    assert post("heartbeat", {"sha": sha, "repoutils_version": "1.2.3"}).status_code == 200
    worker.refresh_from_db()
    assert worker.version_reported_at == reported_at
    worker.enabled = False
    worker.save()
    assert post("claim", {"lease": LEASE, "repoutils_version": "1.3"}).status_code == 200
    worker.refresh_from_db()
    assert (worker.sha, worker.repoutils_version) == ("", "1.3")
    assert worker.version_reported_at
    assert post("heartbeat").status_code == 200
    worker = Worker.objects.get(pk=worker.pk)
    assert (worker.sha, worker.repoutils_version, worker.version_reported_at) == ("", "", None)


@pytest.mark.parametrize(
    "report", [{"sha": "a" * 7}, {"sha": "z" * 40}, {"repoutils_version": "<bad>"}, {"repoutils_version": "1" * 101}]
)
def test_invalid_report(post: Post, report: dict[str, str]) -> None:
    assert post("heartbeat", report).status_code == 422
    assert post("claim", {"lease": LEASE, **report}).status_code == 422


def test_empty_heartbeat(worker: Worker, client: Client) -> None:
    token = worker_tokens.issue(worker)
    response = client.post(
        "/api/worker/heartbeat", b"", content_type="application/json", headers={"Authorization": f"Bearer {token}"}
    )
    assert response.status_code == 200


def test_linger_off(worker: Worker, post: Post) -> None:
    assert post("heartbeat", {"linger_off": True}).status_code == 200
    worker.refresh_from_db()
    assert worker.linger_off
    # A report without it, as from a worker whose linger is now on, or an older one, clears it.
    assert post("claim", {"lease": LEASE}).status_code == 200
    worker.refresh_from_db()
    assert not worker.linger_off


def test_settings_error_and_initial_settings(worker: Worker, post: Post) -> None:
    response = post(
        "heartbeat",
        {"initial_settings": {"max_jobs": 3, "isolate": False}, "settings_error": "Needs Apple silicon."},
    )
    assert (response.status_code, json.loads(response.content)["settings"]) == (200, {"max_jobs": 3, "isolate": False})
    worker.refresh_from_db()
    assert (worker.max_jobs, worker.isolate, worker.settings_error) == (3, False, "Needs Apple silicon.")
    assert worker.settings_updated_at is not None

    # A second initial_settings is ignored once settings_updated_at is set, and empty settings_error clears the error.
    response = post("claim", {"lease": LEASE, "initial_settings": {"max_jobs": 5, "isolate": True}})
    assert (response.status_code, json.loads(response.content)["settings"]) == (200, {"max_jobs": 3, "isolate": False})
    worker.refresh_from_db()
    assert (worker.max_jobs, worker.isolate, worker.settings_error) == (3, False, "")


@pytest.mark.parametrize(
    "report",
    [
        {"settings_error": "x" * (protocol.MAX_SETTINGS_ERROR_LENGTH + 1)},
        {"initial_settings": {"max_jobs": 0, "isolate": True}},
        {"initial_settings": {"max_jobs": protocol.MAX_WORKER_JOBS + 1, "isolate": True}},
    ],
)
def test_invalid_settings_report(post: Post, report: dict[str, Any]) -> None:
    assert post("heartbeat", report).status_code == 422
    assert post("claim", {"lease": LEASE, **report}).status_code == 422


def test_admin_clears_settings_error_on_change(worker: Worker, admin_client: Client) -> None:
    worker.settings_error = "Isolated mode needs Apple silicon."
    worker.save(update_fields=["settings_error"])
    path = f"/admin/core/worker/{worker.pk}/change/"
    response = admin_client.post(path, {"name": "box", "enabled": "on", "max_jobs": "2"})
    assert response.status_code == 302
    worker.refresh_from_db()
    assert (worker.max_jobs, worker.isolate, worker.settings_error) == (2, False, "")
    assert worker.settings_updated_at is not None


@pytest.mark.usefixtures("portfolio")
def test_upgrade_target_and_claiming(worker: Worker, post: Post) -> None:
    old_sha = "a" * 40
    new_sha = "b" * 40
    worker.sha = old_sha
    worker.upgrade_target_sha = new_sha
    worker.upgrade_requested_at = timezone.now()
    worker.save(update_fields=["sha", "upgrade_target_sha", "upgrade_requested_at"])

    job = jobs.submit(
        command="plan-issue", url="https://github.com/owner/repo/issues/1", harness="agy", requested_by=None
    )

    # Heartbeat includes upgrade_target.
    hb = post("heartbeat", {"sha": old_sha})
    assert hb.status_code == 200
    assert json.loads(hb.content)["upgrade_target"] == new_sha

    # Claim holds back queued jobs from a worker that upgrades itself while its upgrade is pending.
    cl = post("claim", {"lease": LEASE, "sha": old_sha, "upgrades": True})
    assert cl.status_code == 200
    assert json.loads(cl.content)["job"] is None
    assert json.loads(cl.content)["upgrade_target"] == new_sha

    # Once the worker reports the target SHA, pending state clears and it can claim immediately.
    cl = post("claim", {"lease": LEASE, "sha": new_sha, "upgrades": True})
    assert cl.status_code == 200
    body = json.loads(cl.content)
    assert body["job"]["id"] == job.pk
    assert body["upgrade_target"] is None
    worker = Worker.objects.get(pk=worker.pk)
    assert (worker.sha, worker.upgrade_target_sha, worker.upgrade_requested_at, worker.upgrade_error) == (
        new_sha,
        "",
        None,
        "",
    )


@pytest.mark.usefixtures("portfolio")
def test_a_worker_too_old_to_upgrade_itself_keeps_claiming(worker: Worker, post: Post) -> None:
    worker.upgrade_target_sha = "b" * 40
    worker.save(update_fields=["upgrade_target_sha"])
    job = jobs.submit(
        command="plan-issue", url="https://github.com/owner/repo/issues/1", harness="agy", requested_by=None
    )
    cl = post("claim", {"lease": LEASE, "sha": "a" * 40})
    assert cl.status_code == 200
    assert json.loads(cl.content)["job"]["id"] == job.pk
    assert not Worker.objects.get(pk=worker.pk).self_upgrades


def test_a_worker_says_whether_it_upgrades_itself(worker: Worker, post: Post) -> None:
    assert post("heartbeat", {"sha": "a" * 40, "upgrades": True}).status_code == 200
    assert Worker.objects.get(pk=worker.pk).self_upgrades
    # A worker that no longer says so, such as one moved back to an older release, can't.
    assert post("heartbeat", {"sha": "a" * 40}).status_code == 200
    assert not Worker.objects.get(pk=worker.pk).self_upgrades


def test_upgrade_error_reporting_and_preservation(worker: Worker, post: Post) -> None:
    old_sha = "a" * 40
    new_sha = "b" * 40
    worker.sha = old_sha
    worker.upgrade_target_sha = new_sha
    worker.upgrade_requested_at = timezone.now()
    worker.save(update_fields=["sha", "upgrade_target_sha", "upgrade_requested_at"])

    # Reporting upgrade_error stores it and clears the pending target so the worker won't loop.
    hb = post("heartbeat", {"sha": old_sha, "upgrade_error": "uv sync failed"})
    assert hb.status_code == 200
    assert json.loads(hb.content)["upgrade_target"] is None
    worker = Worker.objects.get(pk=worker.pk)
    assert (worker.upgrade_target_sha, worker.upgrade_requested_at, worker.upgrade_error) == (
        "",
        None,
        "uv sync failed",
    )

    # The same error again changes nothing.
    assert post("heartbeat", {"sha": old_sha, "upgrade_error": "uv sync failed"}).status_code == 200
    worker.refresh_from_db()
    assert worker.upgrade_error == "uv sync failed"

    # Subsequent heartbeats with empty upgrade_error keep the error visible on the Workers page.
    assert post("heartbeat", {"sha": old_sha}).status_code == 200
    worker.refresh_from_db()
    assert worker.upgrade_error == "uv sync failed"

    # A manual upgrade to the controller's running commit clears the stale error.
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("swactory.core.version.running_sha", lambda: new_sha)
        assert post("heartbeat", {"sha": new_sha}).status_code == 200
    worker.refresh_from_db()
    assert worker.upgrade_error == ""


def test_oversized_upgrade_error_rejected(post: Post) -> None:
    too_long = {"upgrade_error": "x" * (protocol.MAX_UPGRADE_ERROR_LENGTH + 1)}
    assert post("heartbeat", too_long).status_code == 422
    assert post("claim", {"lease": LEASE, **too_long}).status_code == 422
