"""The API that workers use, under /api/worker/.

A worker calls the controller, never the other way round. Every call can be
repeated safely, so a worker that gets no answer sends it again.
"""

import logging
from typing import Annotated, override

from django.http import HttpRequest
from django.utils import timezone
from ninja import Field, Router, Schema
from ninja.errors import HttpError
from ninja.security import HttpBearer
from pydantic import AwareDatetime, field_validator

from swactory import protocol
from swactory.core import cf_access, jobs, worker_tokens
from swactory.core.models import Job, Worker

logger = logging.getLogger(__name__)

# The largest number that fits in the database's integer columns.
_MAX_INTEGER = 2**31 - 1


class WorkerRequest(HttpRequest):
    """A request that `WorkerAuth` let through."""

    auth: Worker


class WorkerAuth(HttpBearer):
    """Lets in a worker, making it `request.auth` and noting that it was seen.

    A worker shows either its own token, as a bearer token, or, when Cloudflare
    Access login for workers is on, a service token whose client ID is the
    worker's, which Access vouches for in its JWT. A bearer token that isn't a
    worker's is refused, whatever else the request has.

    A disabled worker still gets in, so that it can report on the jobs it has.
    """

    @override
    def __call__(self, request: HttpRequest) -> Worker | None:
        if request.headers.get(self.header):
            worker: Worker | None = super().__call__(request)
        else:
            worker = _service_token_worker(request)
        if worker is not None:
            worker.last_seen_at = timezone.now()
            worker.save(update_fields=["last_seen_at"])
            # No other process watches for workers that go quiet, so each call from one checks on the rest.
            jobs.expire_leases()
        return worker

    @override
    def authenticate(self, request: HttpRequest, token: str) -> Worker | None:
        return worker_tokens.find(token)


def _service_token_worker(request: HttpRequest) -> Worker | None:
    """The worker whose service token Cloudflare Access let this request through with, if any."""
    token = request.headers.get(cf_access.HEADER_NAME)
    if not token:
        return None
    client_id = cf_access.verify_service_token(token)
    if client_id is None:
        return None
    worker = Worker.objects.filter(cf_access_client_id=client_id).first()
    if worker is None:
        logger.info("cf-access: no worker has the service token's client ID")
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


class WorkerSettingsSchema(Schema):
    """The worker settings managed by the controller."""

    max_jobs: int = Field(ge=protocol.MIN_WORKER_JOBS, le=protocol.MAX_WORKER_JOBS)
    isolate: bool


class WorkerOut(Schema):
    """What the controller knows the worker as."""

    name: str
    enabled: bool = Field(description="Whether it may take new jobs.")
    settings: WorkerSettingsSchema
    upgrade_target: str | None = Field(default=None, description="Commit SHA the worker should upgrade to, if any.")

    @staticmethod
    def resolve_settings(worker: Worker) -> dict[str, int | bool]:
        return {"max_jobs": worker.max_jobs, "isolate": worker.isolate}

    @staticmethod
    def resolve_upgrade_target(worker: Worker) -> str | None:
        return worker.upgrade_target_sha or None


class VersionIn(Schema):
    sha: str = Field(default="", max_length=protocol.SHA_LENGTH)
    repoutils_version: str = Field(default="", max_length=protocol.MAX_REPOUTILS_REF_LENGTH)
    settings_error: str = Field(default="", max_length=protocol.MAX_SETTINGS_ERROR_LENGTH)
    initial_settings: WorkerSettingsSchema | None = None
    upgrade_error: str = Field(default="", max_length=protocol.MAX_UPGRADE_ERROR_LENGTH)
    upgrades: bool = Field(default=False, description="Whether the worker upgrades itself when asked to.")
    linger_off: bool = Field(
        default=False, description="Whether systemd stops the worker when its user logs out, as linger is off."
    )

    @field_validator("sha")
    @classmethod
    def validate_sha(cls, value: str) -> str:
        if not protocol.is_full_sha(value):
            raise ValueError("Expected a full commit SHA.")
        return value

    @field_validator("repoutils_version")
    @classmethod
    def validate_version(cls, value: str) -> str:
        if not protocol.is_valid_version(value):
            raise ValueError("Expected a PyPI version.")
        return value


class ClaimIn(VersionIn):
    lease: Lease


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
    repoutils_source: str
    repoutils_ref: str


class ClaimOut(Schema):
    job: JobOut | None = Field(description="Null if there's nothing for the worker to do.")
    settings: WorkerSettingsSchema
    upgrade_target: str | None = Field(default=None, description="Commit SHA the worker should upgrade to, if any.")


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
    repoutils_resolved: str | None = Field(
        default=None,
        max_length=protocol.MAX_REPOUTILS_RESOLVED_LENGTH,
        description="The repoutils version or commit SHA that ran.",
    )


class UpdateOut(Schema):
    status: str
    cancel: bool = Field(description="Whether the worker should stop the command.")


def _record_report(worker: Worker, body: VersionIn) -> None:
    """Save any changes to the worker's reported versions, settings, or upgrade status.

    Only changed fields are written, so repeated heartbeats with the same values don't write to the database.
    """
    changed: list[str] = []
    sha_changed = worker.sha != body.sha
    if (worker.sha, worker.repoutils_version) != (body.sha, body.repoutils_version):
        worker.sha = body.sha
        worker.repoutils_version = body.repoutils_version
        worker.version_reported_at = timezone.now() if body.sha or body.repoutils_version else None
        changed.extend(["sha", "repoutils_version", "version_reported_at"])
    if body.initial_settings is not None and worker.settings_updated_at is None:
        worker.max_jobs = body.initial_settings.max_jobs
        worker.isolate = body.initial_settings.isolate
        worker.settings_updated_at = timezone.now()
        changed.extend(["max_jobs", "isolate", "settings_updated_at"])
    if worker.self_upgrades != body.upgrades:
        worker.self_upgrades = body.upgrades
        changed.append("self_upgrades")
    if worker.linger_off != body.linger_off:
        worker.linger_off = body.linger_off
        changed.append("linger_off")
    if worker.settings_error != body.settings_error:
        worker.settings_error = body.settings_error
        changed.append("settings_error")
    if worker.upgrade_target_sha and body.sha == worker.upgrade_target_sha:
        worker.upgrade_target_sha = ""
        worker.upgrade_requested_at = None
        worker.upgrade_error = ""
        changed.extend(["upgrade_target_sha", "upgrade_requested_at", "upgrade_error"])
    elif body.upgrade_error:
        if worker.upgrade_error != body.upgrade_error:
            worker.upgrade_error = body.upgrade_error
            changed.append("upgrade_error")
        if worker.upgrade_target_sha:
            worker.upgrade_target_sha = ""
            changed.append("upgrade_target_sha")
        if worker.upgrade_requested_at is not None:
            worker.upgrade_requested_at = None
            changed.append("upgrade_requested_at")
    elif sha_changed and worker.upgrade_error and not worker.is_out_of_date:
        worker.upgrade_error = ""
        changed.append("upgrade_error")
    if changed:
        worker.save(update_fields=list(dict.fromkeys(changed)))


@router.post("/heartbeat", response=WorkerOut)
def heartbeat(request: WorkerRequest, body: VersionIn | None = None) -> Worker:
    """Say that the worker is up, when it has nothing else to say."""
    _record_report(request.auth, body or VersionIn())
    return request.auth


@router.post("/claim", response=ClaimOut)
def claim(request: WorkerRequest, body: ClaimIn) -> dict[str, Job | dict[str, int | bool] | str | None]:
    """Take the oldest queued job for a repository in a portfolio.

    Claiming again with the same lease gives the same job.
    """
    _record_report(request.auth, body)
    try:
        claimed = jobs.claim(request.auth, body.lease)
    except jobs.LeaseError as e:
        raise HttpError(409, str(e)) from e
    request.auth.refresh_from_db(fields=["max_jobs", "isolate", "upgrade_target_sha"])
    return {
        "job": claimed,
        "settings": {"max_jobs": request.auth.max_jobs, "isolate": request.auth.isolate},
        "upgrade_target": request.auth.upgrade_target_sha or None,
    }


@router.post("/jobs/{job_id}/update", response=UpdateOut)
def update(request: WorkerRequest, job_id: int, body: UpdateIn) -> dict[str, str | bool]:
    """Send log lines, say that a job is still running, or say how it ended.

    A job that hears nothing for two minutes counts as lost, until its worker
    sends another update.
    """
    lines = [jobs.Line(line.sequence, line.time, line.text) for line in body.lines]
    ending = jobs.Ending(body.ending.exit_code, body.ending.result) if body.ending is not None else None
    try:
        job = jobs.update(job_id, request.auth, body.lease, lines, ending, repoutils_resolved=body.repoutils_resolved)
    except jobs.LeaseError as e:
        raise HttpError(409, str(e)) from e
    return {"status": job.status, "cancel": job.status == Job.Status.CANCELLING}
