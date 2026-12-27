"""Making jobs, and every change of a job's status.

Each change reads the job again inside its own transaction. SQLite's IMMEDIATE
transactions (see `settings.py`) run one at a time, so no other change can come
between the read and the write.
"""

import re
import secrets
from collections.abc import Collection, Mapping
from datetime import timedelta
from typing import Any

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from swactory.core.models import Job, Worker

# How long a worker has to report on a job before the job counts as lost.
LEASE_DURATION = timedelta(minutes=2)

_Status = Job.Status
# The statuses that a job can go to from each status. A status that isn't here is final.
TRANSITIONS: Mapping[str, frozenset[Job.Status]] = {
    _Status.QUEUED: frozenset({_Status.RUNNING, _Status.CANCELLED}),
    _Status.RUNNING: frozenset({_Status.SUCCEEDED, _Status.FAILED, _Status.CANCELLING, _Status.LOST}),
    _Status.CANCELLING: frozenset({_Status.CANCELLED, _Status.SUCCEEDED, _Status.FAILED, _Status.LOST}),
}

_TARGET = re.compile(
    r"https://(?:www\.)?github\.com/([a-z0-9][a-z0-9-]*/[a-z0-9._-]+)/(issues|pull)/([1-9][0-9]*)/?",
    re.IGNORECASE | re.ASCII,
)


class TransitionError(Exception):
    """A change of status that isn't allowed."""


def _parse_target(command: str, url: str) -> tuple[str, str]:
    """The plain form of the issue's or pull request's URL, and its repository in lower case."""
    is_pull = command == Job.Command.REVIEW_PR
    match = _TARGET.fullmatch(url.strip())
    if match is None or (match[2].lower() == "pull") != is_pull or match[1].endswith(("/.", "/..")):
        kind, example = ("a pull request", "pull/9") if is_pull else ("an issue", "issues/7")
        raise ValidationError({"url": f"Enter {kind}'s URL, such as https://github.com/owner/repo/{example}."})
    return f"https://github.com/{match[1]}/{match[2].lower()}/{match[3]}", match[1].lower()


def submit(
    *,
    command: str,
    url: str,
    harness: str,
    requested_by: User | None,
    model: str = "",
    effort: str = "",
    plan: bool = False,
    review: bool = False,
) -> Job:
    """Queue a job, or raise ValidationError, which names the fields at fault."""
    url, repository = _parse_target(command, url)
    job = Job(
        command=command,
        url=url,
        repository=repository,
        harness=harness,
        model=model,
        effort=effort,
        plan=plan,
        review=review,
        requested_by=requested_by,
    )
    job.full_clean()
    job.save()
    return job


def _change(job: Job, status: Job.Status, **fields: Any) -> Job:
    """Save job with its new status and fields. Call it in the transaction that read job."""
    if status not in TRANSITIONS.get(job.status, frozenset()):
        raise TransitionError(f"Job {job.pk} is {job.status}, so it can't become {status}.")
    job.status = status
    for name, value in fields.items():
        setattr(job, name, value)
    job.save(update_fields=["status", *fields])
    return job


def claim(worker: Worker, repositories: Collection[str]) -> Job | None:
    """Give worker the oldest queued job for one of repositories, if there is one and the worker is enabled."""
    names = [name.lower() for name in repositories]
    with transaction.atomic():
        if not Worker.objects.filter(pk=worker.pk, enabled=True).exists():
            return None
        job = Job.objects.filter(status=_Status.QUEUED, repository__in=names).order_by("pk").first()
        if job is None:
            return None
        now = timezone.now()
        return _change(
            job,
            _Status.RUNNING,
            worker=worker,
            lease=secrets.token_urlsafe(32),
            lease_expires_at=now + LEASE_DURATION,
            started_at=now,
        )


def cancel(job_id: int) -> Job:
    """Cancel a queued job at once, or ask a running job's worker to stop it."""
    with transaction.atomic():
        job = Job.objects.get(pk=job_id)
        if job.status == _Status.QUEUED:
            return _change(job, _Status.CANCELLED, finished_at=timezone.now())
        return _change(job, _Status.CANCELLING)


def finish(job_id: int, *, exit_code: int, result: str) -> Job:
    """Record how a job's command ended.

    A command that succeeded before the request to cancel it took effect did
    its work, so its job counts as succeeded.
    """
    with transaction.atomic():
        job = Job.objects.get(pk=job_id)
        if exit_code == 0:
            status = _Status.SUCCEEDED
        elif job.status == _Status.CANCELLING:
            status = _Status.CANCELLED
        else:
            status = _Status.FAILED
        return _change(job, status, exit_code=exit_code, result=result, finished_at=timezone.now())


def mark_lost(job_id: int) -> Job:
    """Give up on a job whose worker went quiet. It isn't retried, as it may have pushed a branch already."""
    with transaction.atomic():
        return _change(Job.objects.get(pk=job_id), _Status.LOST, finished_at=timezone.now())
