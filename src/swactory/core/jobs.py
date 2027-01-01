"""Making jobs, and every change of a job's status.

Each change reads the job again inside its own transaction. SQLite's IMMEDIATE
transactions (see `settings.py`) run one at a time, so no other change can come
between the read and the write.
"""

import secrets
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any, NamedTuple

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from swactory.core.models import Job, LogLine, PortfolioRepository, Worker
from swactory.protocol import LEASE_DURATION, Target, parse_target

_Status = Job.Status
# The statuses that a job can go to from each status. A status that isn't here is final.
TRANSITIONS: Mapping[str, frozenset[Job.Status]] = {
    _Status.QUEUED: frozenset({_Status.RUNNING, _Status.CANCELLED}),
    _Status.RUNNING: frozenset({_Status.SUCCEEDED, _Status.FAILED, _Status.CANCELLING, _Status.LOST}),
    _Status.CANCELLING: frozenset({_Status.CANCELLED, _Status.SUCCEEDED, _Status.FAILED, _Status.LOST}),
    # Only when its worker comes back with the same lease.
    _Status.LOST: frozenset({_Status.RUNNING, _Status.CANCELLING}),
}
_ACTIVE = (_Status.RUNNING, _Status.CANCELLING)


class TransitionError(Exception):
    """A change of status that isn't allowed."""


class LeaseError(Exception):
    """A lease that doesn't hold the job."""


class Line(NamedTuple):
    """A log line from a worker."""

    sequence: int
    time: datetime
    text: str


class Ending(NamedTuple):
    """How a job's command ended."""

    exit_code: int
    result: str


def _parse_target(command: str, url: str) -> Target:
    is_pull = command == Job.Command.REVIEW_PR
    target = parse_target(url.strip())
    if target is None or target.is_pull != is_pull:
        kind, example = ("a pull request", "pull/9") if is_pull else ("an issue", "issues/7")
        raise ValidationError({"url": f"Enter {kind}'s URL, such as https://github.com/owner/repo/{example}."})
    return target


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
    repoutils_source: str = Job.RepoutilsSource.BUNDLED,
    repoutils_ref: str = "",
) -> Job:
    """Queue a job, or raise ValidationError, which names the fields at fault."""
    if repoutils_source != Job.RepoutilsSource.BUNDLED and requested_by is not None and not requested_by.is_staff:
        raise ValidationError({"repoutils_source": "Only staff may choose another repoutils version."})
    target = _parse_target(command, url)
    job = Job(
        command=command,
        url=target.url,
        repository=target.repository,
        harness=harness,
        model=model,
        effort=effort,
        plan=plan,
        review=review,
        repoutils_source=repoutils_source,
        repoutils_ref=repoutils_ref.strip(),
        requested_by=requested_by,
    )
    job.full_clean()
    if not job.is_in_portfolio:
        raise ValidationError({"url": f"{job.repository} isn't in a portfolio, so add it to one first."})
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


def claim(worker: Worker, lease: str, *, upgrades: bool = False) -> Job | None:
    """Give worker the oldest queued job, if there is one and the worker is enabled.

    It passes over a job whose repository has left every portfolio since someone submitted it.
    A worker that upgrades itself gets no job while staff have asked it to upgrade, so that it can finish its jobs
    and upgrade; one too old to say that it upgrades itself goes on taking jobs, as it would never upgrade.

    The worker makes up lease, a new secret for each claim. If it never gets
    the answer, it claims again with the same lease, and gets the same job.
    """
    with transaction.atomic():
        if (earlier := Job.objects.filter(worker=worker, lease=lease).first()) is not None:
            if earlier.status not in _ACTIVE:
                raise LeaseError(f"This lease was for job {earlier.pk}, which is {earlier.status}.")
            return earlier
        takes = Worker.objects.filter(pk=worker.pk, enabled=True)
        if upgrades:
            takes = takes.filter(upgrade_target_sha="")
        if not takes.exists():
            return None
        allowed = PortfolioRepository.objects.values("name")
        queued = Job.objects.filter(status=_Status.QUEUED, repository__in=allowed)
        job = queued.order_by("pk").first()
        if job is None:
            return None
        now = timezone.now()
        return _change(
            job,
            _Status.RUNNING,
            worker=worker,
            lease=lease,
            lease_expires_at=now + LEASE_DURATION,
            started_at=now,
        )


def cancel(job_id: int) -> Job:
    """Cancel a queued job at once, or ask a running job's worker to stop it.

    A lost job stays lost, but its worker is asked to stop it if it comes back.
    """
    with transaction.atomic():
        job = Job.objects.get(pk=job_id)
        now = timezone.now()
        if job.status == _Status.QUEUED:
            return _change(job, _Status.CANCELLED, finished_at=now)
        if job.status == _Status.LOST:
            job.cancel_requested_at = now
            job.save(update_fields=["cancel_requested_at"])
            return job
        return _change(job, _Status.CANCELLING, cancel_requested_at=now)


def update(
    job_id: int,
    worker: Worker,
    lease: str,
    lines: Iterable[Line],
    ending: Ending | None = None,
    repoutils_resolved: str | None = None,
) -> Job:
    """Store what worker says about a job, renew its lease, and finish it if its command ended.

    Sending the same thing again changes nothing, so a worker can repeat an
    update whose answer it didn't get. An update for a lost job brings it back,
    as nothing else has run it since.
    """
    with transaction.atomic():
        job = Job.objects.filter(pk=job_id, worker=worker).first()
        if job is None or not secrets.compare_digest(job.lease.encode(), lease.encode()):
            raise LeaseError(f"This lease doesn't hold job {job_id}.")
        if job.status == _Status.LOST:
            back = _Status.RUNNING if job.cancel_requested_at is None else _Status.CANCELLING
            _change(job, back, finished_at=None)
        if job.status not in _ACTIVE:
            return job
        LogLine.objects.bulk_create((LogLine(job=job, **line._asdict()) for line in lines), ignore_conflicts=True)
        now = timezone.now()
        extra: dict[str, Any] = {}
        if repoutils_resolved and not job.repoutils_resolved:
            extra["repoutils_resolved"] = repoutils_resolved
        if ending is not None:
            return _change(job, _final_status(job, ending.exit_code), **ending._asdict(), **extra, finished_at=now)
        job.lease_expires_at = now + LEASE_DURATION
        for name, value in extra.items():
            setattr(job, name, value)
        job.save(update_fields=["lease_expires_at", *extra])
        return job


def _final_status(job: Job, exit_code: int) -> Job.Status:
    if exit_code == 0:
        # Even if someone asked to cancel it, as it did its work first.
        return _Status.SUCCEEDED
    return _Status.CANCELLED if job.status == _Status.CANCELLING else _Status.FAILED


def expire_leases() -> int:
    """Mark as lost each job whose worker went quiet, and return how many.

    None is retried, as its command may have pushed a branch already.
    """
    now = timezone.now()
    expired = Job.objects.filter(status__in=_ACTIVE, lease_expires_at__lt=now)
    # Most calls find nothing, so look before taking the write lock.
    if not expired.exists():
        return 0
    with transaction.atomic():
        lost = list(expired)
        for job in lost:
            _change(job, _Status.LOST, finished_at=now)
    return len(lost)
