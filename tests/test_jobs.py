import threading
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.test import Client
from django.utils import timezone

from swactory.core import jobs
from swactory.core.models import Job, LogLine, Worker

ISSUE = "https://github.com/owner/repo/issues/7"
PULL = "https://github.com/owner/repo/pull/9"
REPOSITORIES = ["owner/repo"]


def submit(**fields: Any) -> Job:
    return jobs.submit(**{"command": "plan-issue", "url": ISSUE, "harness": "claude", "requested_by": None, **fields})


@pytest.fixture
def worker(db: None) -> Worker:
    return Worker.objects.create(name="box")


def job_in(status: str, worker: Worker) -> Job:
    """A job that got to status by the changes that are allowed."""
    job = submit()
    if status == "queued":
        return job
    if status == "cancelled":
        return jobs.cancel(job.pk)
    jobs.claim(worker, REPOSITORIES)
    match status:
        case "cancelling":
            return jobs.cancel(job.pk)
        case "succeeded" | "failed":
            return jobs.finish(job.pk, exit_code=int(status == "failed"), result="")
        case "lost":
            return jobs.mark_lost(job.pk)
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
    ],
)
@pytest.mark.django_db
def test_submit_refuses(fields: dict[str, Any], field: str) -> None:
    with pytest.raises(ValidationError) as error:
        submit(**fields)
    assert list(error.value.message_dict) == [field]
    assert not Job.objects.exists()


def test_claim_takes_the_oldest_job_for_the_repositories(worker: Worker) -> None:
    submit(url="https://github.com/owner/other/issues/1")
    first, second = submit(), submit()
    claimed = jobs.claim(worker, ["Owner/Repo"])
    assert claimed == first
    claimed.refresh_from_db()
    assert (claimed.status, claimed.worker) == ("running", worker)
    assert claimed.started_at is not None
    assert claimed.lease_expires_at == claimed.started_at + jobs.LEASE_DURATION
    other = jobs.claim(worker, REPOSITORIES)
    assert other == second
    assert other.lease != claimed.lease
    assert jobs.claim(worker, REPOSITORIES) is None


def test_a_disabled_worker_gets_no_job(worker: Worker) -> None:
    submit()
    Worker.objects.update(enabled=False)
    # The caller's worker, read earlier, still says that it's enabled.
    assert jobs.claim(worker, REPOSITORIES) is None


@pytest.mark.django_db(transaction=True)
def test_competing_claims_never_get_the_same_job() -> None:
    workers = [Worker.objects.create(name=f"worker {n}") for n in range(8)]
    expected = {submit().pk for _ in range(40)}
    claimed: list[int] = []
    start = threading.Barrier(len(workers))

    def run(worker: Worker) -> None:
        try:
            start.wait()
            while job := jobs.claim(worker, REPOSITORIES):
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
    job = jobs.finish(job_in(before, worker).pk, exit_code=exit_code, result="A plan")
    job.refresh_from_db()
    assert (job.status, job.exit_code, job.result) == (after, exit_code, "A plan")
    assert job.finished_at is not None


def test_cancel_and_mark_lost(worker: Worker) -> None:
    assert job_in("cancelled", worker).finished_at is not None
    cancelling = job_in("cancelling", worker)
    assert (cancelling.status, cancelling.finished_at) == ("cancelling", None)
    lost = jobs.mark_lost(cancelling.pk)
    assert lost.status == "lost"
    assert lost.finished_at is not None


FINAL = ["succeeded", "failed", "cancelled", "lost"]


@pytest.mark.parametrize(
    ("status", "action"),
    [
        *((status, "cancel") for status in ["cancelling", *FINAL]),
        *((status, "finish") for status in ["queued", *FINAL]),
        *((status, "mark_lost") for status in ["queued", *FINAL]),
    ],
)
def test_changes_that_are_not_allowed(worker: Worker, status: str, action: str) -> None:
    job = job_in(status, worker)
    before = Job.objects.filter(pk=job.pk).values().get()
    with pytest.raises(jobs.TransitionError, match=f"is {status}"):
        match action:
            case "cancel":
                jobs.cancel(job.pk)
            case "finish":
                jobs.finish(job.pk, exit_code=0, result="late")
            case _:
                jobs.mark_lost(job.pk)
    assert Job.objects.filter(pk=job.pk).values().get() == before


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
