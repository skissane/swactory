import secrets
import threading
from datetime import timedelta
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.test import Client
from django.utils import timezone

from swactory import protocol
from swactory.core import jobs
from swactory.core.models import Job, LogLine, Portfolio, Worker
from swactory.protocol import LEASE_DURATION

# So that they can submit jobs for owner/repo.
pytestmark = pytest.mark.usefixtures("portfolio")

ISSUE = "https://github.com/owner/repo/issues/7"
PULL = "https://github.com/owner/repo/pull/9"
LEASE = "a lease"


def submit(**fields: Any) -> Job:
    return jobs.submit(**{"command": "plan-issue", "url": ISSUE, "harness": "claude", "requested_by": None, **fields})


@pytest.fixture
def worker(db: None) -> Worker:
    return Worker.objects.create(name="box")


def finish(job: Job, exit_code: int, lines: list[jobs.Line] | None = None) -> Job:
    assert job.worker is not None
    return jobs.update(job.pk, job.worker, job.lease, lines or [], jobs.Ending(exit_code, "A plan"))


def expire(job: Job) -> None:
    Job.objects.filter(pk=job.pk).update(lease_expires_at=timezone.now() - timedelta(seconds=1))
    assert jobs.expire_leases() == 1


def job_in(status: str, worker: Worker) -> Job:
    """A job that got to status by the changes that are allowed."""
    job = submit()
    if status == "queued":
        return job
    if status == "cancelled":
        return jobs.cancel(job.pk)
    claimed = jobs.claim(worker, LEASE)
    assert claimed == job
    match status:
        case "cancelling":
            return jobs.cancel(job.pk)
        case "succeeded" | "failed":
            return finish(claimed, int(status == "failed"))
        case "lost":
            expire(job)
    job.refresh_from_db()
    return job


def test_submit(user: User) -> None:
    job = submit(
        command="implement-issue",
        url=" https://www.github.com/Owner/Repo/issues/7/ ",
        model="Gemini 4 (High)",
        effort="high",
        plan=True,
        review=True,
        requested_by=user,
    )
    job.refresh_from_db()
    assert (job.url, job.repository) == ("https://github.com/Owner/Repo/issues/7", "owner/repo")
    assert (job.status, job.requested_by) == ("queued", user)
    assert str(job) == "implement-issue https://github.com/Owner/Repo/issues/7"
    assert submit(command="review-pr", url=PULL).url == PULL


@pytest.mark.parametrize(
    ("fields", "field"),
    [
        ({"command": "check"}, "command"),
        ({"harness": "other"}, "harness"),
        ({"effort": "extreme"}, "effort"),
        ({"harness": "codex", "effort": "max"}, "effort"),
        ({"model": "--dangerously-skip-permissions"}, "model"),
        ({"model": "opus\n"}, "model"),
        ({"plan": True}, "plan"),
        ({"command": "review-pr", "url": PULL, "review": True}, "review"),
        ({"url": PULL}, "url"),
        ({"command": "review-pr"}, "url"),
        ({"url": "https://example.com/owner/repo/issues/7"}, "url"),
        ({"url": "http://github.com/owner/repo/issues/7"}, "url"),
        ({"url": "https://github.com/owner/../issues/7"}, "url"),
        ({"url": "https://github.com/-owner/repo/issues/7"}, "url"),
        ({"url": f"{ISSUE} --force"}, "url"),
        ({"repoutils_source": "other"}, "repoutils_source"),
        ({"repoutils_source": "bundled", "repoutils_ref": "0.7.0"}, "repoutils_ref"),
        ({"repoutils_source": "latest", "repoutils_ref": "0.7.0"}, "repoutils_ref"),
        ({"repoutils_source": "version", "repoutils_ref": ""}, "repoutils_ref"),
        ({"repoutils_source": "version", "repoutils_ref": "--index-url=http://bad"}, "repoutils_ref"),
        ({"repoutils_source": "version", "repoutils_ref": "0.7.0+local"}, "repoutils_ref"),
        ({"repoutils_source": "git", "repoutils_ref": ""}, "repoutils_ref"),
        ({"repoutils_source": "git", "repoutils_ref": "-main"}, "repoutils_ref"),
        ({"repoutils_source": "git", "repoutils_ref": "a..b"}, "repoutils_ref"),
        ({"repoutils_source": "git", "repoutils_ref": "foo.lock"}, "repoutils_ref"),
        ({"repoutils_source": "git", "repoutils_ref": "https://github.com/other/repo"}, "repoutils_ref"),
    ],
)
@pytest.mark.django_db
def test_submit_refuses(fields: dict[str, Any], field: str) -> None:
    with pytest.raises(ValidationError) as error:
        submit(**fields)
    assert list(error.value.message_dict) == [field]
    assert not Job.objects.exists()


def test_a_job_needs_its_repository_in_a_portfolio() -> None:
    with pytest.raises(ValidationError, match="owner/other isn't in a portfolio") as error:
        submit(url="https://github.com/owner/other/issues/1")
    assert list(error.value.message_dict) == ["url"]


def test_claim_takes_the_oldest_job_in_a_portfolio(worker: Worker) -> None:
    other = Portfolio.objects.create(name="Other").repositories.create(name="another/repo")
    passed_over = submit(url="https://github.com/another/repo/issues/1")
    other.delete()
    first, second = submit(), submit()
    claimed = jobs.claim(worker, "first")
    assert claimed == first
    claimed.refresh_from_db()
    assert (claimed.status, claimed.worker) == ("running", worker)
    assert claimed.started_at is not None
    assert claimed.lease_expires_at == claimed.started_at + LEASE_DURATION
    assert jobs.claim(worker, "second") == second
    assert jobs.claim(worker, "third") is None
    # It can run once its repository is back.
    Portfolio.objects.get(name="Mine").repositories.create(name="another/repo")
    assert jobs.claim(worker, "third") == passed_over


def test_claiming_again_with_the_same_lease(worker: Worker) -> None:
    first, _second = submit(), submit()
    assert jobs.claim(worker, LEASE) == first
    assert jobs.claim(worker, LEASE) == first
    jobs.cancel(first.pk)
    # Even a job that's to be cancelled, as the worker has to say that it isn't running.
    assert jobs.claim(worker, LEASE) == first
    first.refresh_from_db()
    finish(first, 1)
    with pytest.raises(jobs.LeaseError, match="cancelled"):
        jobs.claim(worker, LEASE)


def test_a_disabled_worker_gets_no_job(worker: Worker) -> None:
    submit()
    Worker.objects.update(enabled=False)
    # The caller's worker, read earlier, still says that it's enabled.
    assert jobs.claim(worker, LEASE) is None


@pytest.mark.django_db(transaction=True)
def test_competing_claims_never_get_the_same_job() -> None:
    workers = [Worker.objects.create(name=f"worker {n}") for n in range(8)]
    expected = {submit().pk for _ in range(40)}
    claimed: list[int] = []
    start = threading.Barrier(len(workers))

    def run(worker: Worker) -> None:
        try:
            start.wait()
            while job := jobs.claim(worker, secrets.token_hex()):
                claimed.append(job.pk)
        finally:
            connection.close()

    threads = [threading.Thread(target=run, args=(worker,)) for worker in workers]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(claimed) == len(expected)
    assert set(claimed) == expected


@pytest.mark.parametrize(
    ("before", "exit_code", "after"),
    [
        ("running", 0, "succeeded"),
        ("running", 1, "failed"),
        ("cancelling", -2, "cancelled"),
        # It finished before the worker could stop it.
        ("cancelling", 0, "succeeded"),
    ],
)
def test_finish(worker: Worker, before: str, exit_code: int, after: str) -> None:
    job = finish(job_in(before, worker), exit_code)
    job.refresh_from_db()
    assert (job.status, job.exit_code, job.result) == (after, exit_code, "A plan")
    assert job.finished_at is not None


def test_cancel(worker: Worker) -> None:
    cancelled = job_in("cancelled", worker)
    assert (cancelled.status, cancelled.finished_at is None) == ("cancelled", False)
    cancelling = job_in("cancelling", worker)
    assert (cancelling.status, cancelling.finished_at) == ("cancelling", None)
    assert cancelling.cancel_requested_at is not None


@pytest.mark.parametrize("status", ["cancelling", "succeeded", "failed", "cancelled"])
def test_cancel_refuses(worker: Worker, status: str) -> None:
    job = job_in(status, worker)
    before = Job.objects.filter(pk=job.pk).values().get()
    with pytest.raises(jobs.TransitionError, match=f"is {status}"):
        jobs.cancel(job.pk)
    assert Job.objects.filter(pk=job.pk).values().get() == before


def test_an_update_renews_the_lease(worker: Worker) -> None:
    job = job_in("running", worker)
    Job.objects.update(lease_expires_at=timezone.now() - timedelta(seconds=1))
    before = timezone.now()
    assert jobs.update(job.pk, worker, LEASE, []).status == "running"
    job.refresh_from_db()
    assert job.lease_expires_at is not None
    assert job.lease_expires_at >= before + LEASE_DURATION
    assert jobs.expire_leases() == 0


def test_repeated_updates_change_nothing(worker: Worker) -> None:
    job = job_in("running", worker)
    lines = [jobs.Line(n, timezone.now(), f"line {n}") for n in range(3)]
    jobs.update(job.pk, worker, LEASE, lines[:2])
    jobs.update(job.pk, worker, LEASE, lines)
    finish(job, 0, lines)
    before = Job.objects.values().get()
    assert finish(job, 1, [jobs.Line(3, timezone.now(), "late")]).status == "succeeded"
    assert Job.objects.values().get() == before
    assert [line.text for line in job.log_lines.all()] == ["line 0", "line 1", "line 2"]


def test_an_update_needs_the_lease_and_its_worker(worker: Worker) -> None:
    job = job_in("running", worker)
    other = Worker.objects.create(name="other")
    for job_id, sender, lease in [(job.pk, worker, "wrong é"), (job.pk, other, LEASE), (job.pk + 1, worker, LEASE)]:
        with pytest.raises(jobs.LeaseError):
            jobs.update(job_id, sender, lease, [jobs.Line(0, timezone.now(), "forged")])
    assert not LogLine.objects.exists()


@pytest.mark.parametrize("before", ["running", "cancelling"])
def test_a_lost_job_comes_back_with_its_worker(worker: Worker, before: str) -> None:
    job = job_in(before, worker)
    expire(job)
    job.refresh_from_db()
    assert job.status == "lost"
    assert job.finished_at is not None
    # It isn't queued again.
    assert jobs.claim(worker, "another lease") is None
    back = jobs.update(job.pk, worker, LEASE, [])
    assert (back.status, back.finished_at) == (before, None)


def test_cancelling_a_lost_job_stops_it_if_it_comes_back(worker: Worker) -> None:
    job = jobs.cancel(job_in("lost", worker).pk)
    assert job.status == "lost"
    assert jobs.update(job.pk, worker, LEASE, []).status == "cancelling"


def test_a_lost_job_can_finish(worker: Worker) -> None:
    assert finish(job_in("lost", worker), 0).status == "succeeded"
    # It remembers that someone asked to cancel it.
    cancelling = job_in("queued", worker)
    jobs.claim(worker, "another lease")
    jobs.cancel(cancelling.pk)
    expire(cancelling)
    cancelling.refresh_from_db()
    assert finish(cancelling, -2).status == "cancelled"


@pytest.mark.django_db
def test_a_log_line_is_stored_once() -> None:
    job = submit()
    line = LogLine.objects.create(job=job, sequence=0, time=timezone.now(), text="Cloning...")
    assert str(line) == "Cloning..."
    with pytest.raises(IntegrityError), transaction.atomic():
        LogLine.objects.create(job=job, sequence=0, time=timezone.now(), text="Cloning...")


def test_the_admin_shows_a_job_but_cannot_change_it(admin_client: Client, worker: Worker) -> None:
    job = job_in("running", worker)
    assert ISSUE in admin_client.get("/admin/core/job/").content.decode()
    page = admin_client.get(f"/admin/core/job/{job.pk}/change/").content.decode()
    assert ISSUE in page
    assert job.lease not in page
    assert admin_client.get("/admin/core/job/add/").status_code == 403
    assert admin_client.post(f"/admin/core/job/{job.pk}/delete/", {"post": "yes"}).status_code == 403
    assert "box" in admin_client.get("/admin/core/worker/").content.decode()


@pytest.mark.django_db
def test_the_database_is_in_wal_mode() -> None:
    with connection.cursor() as cursor:
        assert cursor.execute("PRAGMA journal_mode").fetchone() == ("wal",)


@pytest.mark.parametrize(
    ("version", "valid"),
    [
        ("0.7.0", True),
        ("0.8.0rc1", True),
        ("0.7.0.post1", True),
        ("0.8.0.dev0", True),
        ("1!2.0.0a1", True),
        ("", False),
        ("-0.7.0", False),
        ("0.7.0+local", False),
        ("0.7.0[extra]", False),
        ("https://example.com/pkg.whl", False),
        ("0." + "1" * 100, False),
    ],
)
def test_is_valid_version(version: str, valid: bool) -> None:
    assert protocol.is_valid_version(version) is valid


@pytest.mark.parametrize(
    ("ref", "valid"),
    [
        ("main", True),
        ("v0.7.0", True),
        ("feature/my-branch_1", True),
        ("a" * 40, True),
        ("", False),
        ("-flag", False),
        (".hidden", False),
        ("/leading", False),
        ("trailing/", False),
        ("trailing.", False),
        ("branch.lock", False),
        ("dir.lock/name", False),
        ("a..b", False),
        ("a//b", False),
        ("a/.b", False),
        ("main@{0}", False),
        ("two words", False),
        ("a" * 101, False),
    ],
)
def test_is_valid_git_ref(ref: str, valid: bool) -> None:
    assert protocol.is_valid_git_ref(ref) is valid


def test_is_full_sha() -> None:
    assert protocol.is_full_sha("0123456789abcdef" * 2 + "01234567")
    assert not protocol.is_full_sha("0123456789abcdef")
    assert not protocol.is_full_sha("A" * 40)
    assert not protocol.is_full_sha("g" * 40)


def test_non_bundled_repoutils_requires_staff(user: User) -> None:
    with pytest.raises(ValidationError, match="Only staff") as error:
        submit(requested_by=user, repoutils_source="latest")
    assert list(error.value.message_dict) == ["repoutils_source"]
    user.is_staff = True
    user.save()
    latest = submit(requested_by=user, repoutils_source="latest")
    version = submit(requested_by=user, repoutils_source="version", repoutils_ref=" 0.7.0 ")
    git = submit(requested_by=user, repoutils_source="git", repoutils_ref=" main ")
    assert (latest.repoutils_source, latest.repoutils_ref) == ("latest", "")
    assert (version.repoutils_source, version.repoutils_ref) == ("version", "0.7.0")
    assert (git.repoutils_source, git.repoutils_ref) == ("git", "main")


def test_claim_skips_non_bundled_unless_allowed(worker: Worker) -> None:
    custom = submit(repoutils_source="version", repoutils_ref="0.7.0")
    bundled = submit()
    assert jobs.claim(worker, "first") == bundled
    assert jobs.claim(worker, "second") is None
    assert jobs.claim(worker, "third", allow_repoutils_versions=True) == custom


def test_update_records_repoutils_resolved_idempotently(worker: Worker) -> None:
    sha = "a1b2c3d4e5f6" + "0" * 28
    job = submit(repoutils_source="git", repoutils_ref="main")
    claimed = jobs.claim(worker, LEASE, allow_repoutils_versions=True)
    assert claimed == job
    jobs.update(job.pk, worker, LEASE, [], repoutils_resolved=sha)
    jobs.update(job.pk, worker, LEASE, [], repoutils_resolved="f" * 40)
    job.refresh_from_db()
    assert job.repoutils_resolved == sha
    assert job.repoutils_short_resolved == "a1b2c3d4e5f6"
    assert job.repoutils_commit_url == f"https://github.com/sjktools/repoutils/commit/{sha}"


def test_a_pypi_version_has_no_commit_url(worker: Worker) -> None:
    job = submit(repoutils_source="version", repoutils_ref="0.7.0")
    jobs.claim(worker, LEASE, allow_repoutils_versions=True)
    jobs.update(job.pk, worker, LEASE, [], repoutils_resolved="0.7.0")
    job.refresh_from_db()
    assert job.repoutils_commit_url is None
    assert job.repoutils_short_resolved == "0.7.0"


def test_an_unknown_repoutils_source_is_invalid() -> None:
    assert protocol.validate_repoutils("nightly", "") == "Choose bundled, latest, version or git."
