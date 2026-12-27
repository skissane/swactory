"""The API that workers use, under /api/worker/.

A worker calls the controller, never the other way round. Every call can be
repeated safely, so a worker that gets no answer sends it again.
"""

from typing import Annotated, override

from django.http import HttpRequest
from django.utils import timezone
from ninja import Field, Router, Schema
from ninja.errors import HttpError
from ninja.security import HttpBearer
from pydantic import AwareDatetime

from swactory import protocol
from swactory.core import jobs, worker_tokens
from swactory.core.models import Job, Worker

# The largest number that fits in the database's integer columns.
_MAX_INTEGER = 2**31 - 1


class WorkerRequest(HttpRequest):
    """A request that `WorkerAuth` let through."""

    auth: Worker


class WorkerAuth(HttpBearer):
    """Lets in a worker's token, making the worker `request.auth` and noting that it was seen.

    A disabled worker still gets in, so that it can report on the jobs it has.
    """

    @override
    def authenticate(self, request: HttpRequest, token: str) -> Worker | None:
        worker = worker_tokens.find(token)
        if worker is not None:
            worker.last_seen_at = timezone.now()
            worker.save(update_fields=["last_seen_at"])
            # No other process watches for workers that go quiet, so each call from one checks on the rest.
            jobs.expire_leases()
        return worker


router = Router(auth=WorkerAuth(), tags=["worker"])

Lease = Annotated[
    str,
    Field(
        min_length=protocol.MIN_LEASE_LENGTH,
        max_length=protocol.MAX_LEASE_LENGTH,
        description="A random secret that the worker makes up for each claim.",
    ),
]


class WorkerOut(Schema):
    """What the controller knows the worker as."""

    name: str
    enabled: bool = Field(description="Whether it may take new jobs.")


class ClaimIn(Schema):
    lease: Lease
    repositories: list[Annotated[str, Field(max_length=200)]] = Field(
        max_length=protocol.MAX_REPOSITORIES,
        description="The repositories that the worker allows, as owner/name in any case.",
    )


class JobOut(Schema):
    """A job to run: a repoutils command, and its options."""

    id: int
    command: str
    url: str
    harness: str
    model: str = Field(description="Blank for the agent's default.")
    effort: str = Field(description="Blank for the agent's default.")
    plan: bool
    review: bool


class ClaimOut(Schema):
    job: JobOut | None = Field(description="Null if there's nothing for the worker to do.")


class LineIn(Schema):
    sequence: int = Field(ge=0, le=_MAX_INTEGER, description="Its place in the job's log, from 0.")
    time: AwareDatetime
    text: str = Field(max_length=protocol.MAX_LINE_LENGTH)


class EndingIn(Schema):
    exit_code: int = Field(ge=-_MAX_INTEGER, le=_MAX_INTEGER, description="Negative if a signal ended the command.")
    result: str = Field(max_length=protocol.MAX_RESULT_LENGTH, description="What it printed to standard output.")


class UpdateIn(Schema):
    lease: Lease
    lines: list[LineIn] = Field(default=[], max_length=protocol.MAX_LINES)
    ending: EndingIn | None = Field(default=None, description="Given once the command has ended.")


class UpdateOut(Schema):
    status: str
    cancel: bool = Field(description="Whether the worker should stop the command.")


@router.post("/heartbeat", response=WorkerOut)
def heartbeat(request: WorkerRequest) -> Worker:
    """Say that the worker is up, when it has nothing else to say."""
    return request.auth


@router.post("/claim", response=ClaimOut)
def claim(request: WorkerRequest, body: ClaimIn) -> dict[str, Job | None]:
    """Take the oldest queued job for one of the worker's repositories.

    Claiming again with the same lease gives the same job.
    """
    try:
        return {"job": jobs.claim(request.auth, body.repositories, body.lease)}
    except jobs.LeaseError as e:
        raise HttpError(409, str(e)) from e


@router.post("/jobs/{job_id}/update", response=UpdateOut)
def update(request: WorkerRequest, job_id: int, body: UpdateIn) -> dict[str, str | bool]:
    """Send log lines, say that a job is still running, or say how it ended.

    A job that hears nothing for two minutes counts as lost, until its worker
    sends another update.
    """
    lines = [jobs.Line(line.sequence, line.time, line.text) for line in body.lines]
    ending = jobs.Ending(body.ending.exit_code, body.ending.result) if body.ending is not None else None
    try:
        job = jobs.update(job_id, request.auth, body.lease, lines, ending)
    except jobs.LeaseError as e:
        raise HttpError(409, str(e)) from e
    return {"status": job.status, "cancel": job.status == Job.Status.CANCELLING}
