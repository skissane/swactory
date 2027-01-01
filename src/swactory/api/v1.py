"""The read-only REST API, served at ``/api/v1/``, as netrecon's is.

It lets in a logged-in user, as the pages do, or a Cloudflare Access service
token whose client ID is in ``SWACTORY_CF_API_CLIENT_IDS``, which Access vouches
for in a JWT for the API's own application (see `swactory.core.cf_access`).
Neither a worker's token nor its service token gets in, and a request that has
an ``Authorization`` header gets in only with a session.

What it shows of each model is decided in `swactory.api.registry`.
Its OpenAPI schema is at ``/api/v1/openapi.json`` and its docs at
``/api/v1/docs``, for logged-in users only.
"""

from datetime import datetime
from typing import override

from django.contrib.auth.decorators import login_required
from django.http import HttpRequest
from django.shortcuts import get_object_or_404
from ninja import Field, NinjaAPI, Query, Schema
from ninja.security import APIKeyHeader, SessionAuth

from swactory.api.pagination import Page, PageParams, paginate
from swactory.core import cf_access
from swactory.core.models import Job, LogLine, Portfolio, PortfolioRepository, UpdateCheck, UpgradeRecord, Worker

# Methods that only read, the only ones a service token may use.
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


class ServiceTokenAuth(APIKeyHeader):
    """Lets in a trusted Cloudflare Access service token, making its client ID `request.auth`.

    Cloudflare Access adds the JWT itself, once the client has shown it the
    service token's ``CF-Access-Client-Id`` and ``CF-Access-Client-Secret``.
    """

    param_name = cf_access.HEADER_NAME

    @override
    def authenticate(self, request: HttpRequest, key: str | None) -> str | None:
        # A bearer token, such as a worker's, is never an API client's, so it doesn't get in beside a service token.
        if not key or request.headers.get("Authorization") or request.method not in SAFE_METHODS:
            return None
        return cf_access.verify_api_token(key)


api = NinjaAPI(
    title="swactory REST API",
    version="1",
    description=(
        "Read-only. Call it through Cloudflare Access with a service token that the controller trusts,"
        " or while logged in. The workers' API is documented at [/api/docs](/api/docs)."
    ),
    auth=[ServiceTokenAuth(), SessionAuth()],
    urls_namespace="api-v1",
    docs_decorator=login_required,
)


class WorkerOut(Schema):
    id: int
    name: str
    enabled: bool = Field(description="Whether it may take new jobs.")
    created_at: datetime
    last_seen_at: datetime | None
    sha: str
    repoutils_version: str
    version_reported_at: datetime | None
    max_jobs: int = Field(description="How many jobs this worker may run at once.")
    isolate: bool = Field(description="Whether agents run in microVMs instead of on the host.")
    settings_error: str = Field(description="Why the worker refused its settings, if it did.")
    settings_updated_at: datetime | None
    upgrade_target_sha: str
    upgrade_requested_at: datetime | None
    self_upgrades: bool = Field(description="Whether it upgrades itself when asked to, as workers from before can't.")
    linger_off: bool = Field(description="Whether systemd stops it when its user logs out, as linger is off.")
    is_connected: bool = Field(description="Whether it called lately, as a worker does every few seconds.")


@api.get("/workers", response=Page[WorkerOut], tags=["workers"])
def list_workers(request: HttpRequest, page: Query[PageParams], enabled: bool | None = None) -> Page[WorkerOut]:
    return paginate(Worker.objects.all(), page, WorkerOut, enabled=enabled)


@api.get("/workers/{worker_id}", response=WorkerOut, tags=["workers"])
def get_worker(request: HttpRequest, worker_id: int) -> WorkerOut:
    return WorkerOut.model_validate(get_object_or_404(Worker, pk=worker_id))


class PortfolioOut(Schema):
    id: int
    name: str


@api.get("/portfolios", response=Page[PortfolioOut], tags=["portfolios"])
def list_portfolios(request: HttpRequest, page: Query[PageParams], name: str | None = None) -> Page[PortfolioOut]:
    return paginate(Portfolio.objects.all(), page, PortfolioOut, name=name)


@api.get("/portfolios/{portfolio_id}", response=PortfolioOut, tags=["portfolios"])
def get_portfolio(request: HttpRequest, portfolio_id: int) -> PortfolioOut:
    return PortfolioOut.model_validate(get_object_or_404(Portfolio, pk=portfolio_id))


class PortfolioRepositoryOut(Schema):
    id: int
    portfolio_id: int
    name: str = Field(description="As owner/name, in lower case.")


@api.get("/portfolio-repositories", response=Page[PortfolioRepositoryOut], tags=["portfolios"])
def list_portfolio_repositories(
    request: HttpRequest, page: Query[PageParams], portfolio_id: int | None = None, name: str | None = None
) -> Page[PortfolioRepositoryOut]:
    rows = PortfolioRepository.objects.all()
    return paginate(rows, page, PortfolioRepositoryOut, portfolio_id=portfolio_id, name=name.lower() if name else None)


@api.get("/portfolio-repositories/{portfolio_repository_id}", response=PortfolioRepositoryOut, tags=["portfolios"])
def get_portfolio_repository(request: HttpRequest, portfolio_repository_id: int) -> PortfolioRepositoryOut:
    return PortfolioRepositoryOut.model_validate(get_object_or_404(PortfolioRepository, pk=portfolio_repository_id))


class JobOut(Schema):
    id: int
    command: str
    url: str = Field(description="The GitHub issue or pull request.")
    repository: str = Field(description="As owner/name, in lower case.")
    harness: str
    model: str = Field(description="Blank for the agent's default.")
    effort: str = Field(description="Blank for the agent's default.")
    plan: bool
    review: bool
    repoutils_source: str
    repoutils_ref: str
    repoutils_resolved: str = Field(description="The repoutils version or commit SHA that ran.")
    created_at: datetime
    status: str
    worker_id: int | None
    cancel_requested_at: datetime | None
    lease_expires_at: datetime | None
    started_at: datetime | None
    finished_at: datetime | None
    exit_code: int | None = Field(description="Negative if a signal ended the command.")
    result: str = Field(description="What the command printed to standard output.")


@api.get("/jobs", response=Page[JobOut], tags=["jobs"])
def list_jobs(
    request: HttpRequest,
    page: Query[PageParams],
    command: Job.Command | None = None,
    repository: str | None = None,
    status: Job.Status | None = None,
    worker_id: int | None = None,
) -> Page[JobOut]:
    return paginate(
        Job.objects.all(),
        page,
        JobOut,
        command=command,
        repository=repository.lower() if repository else None,
        status=status,
        worker_id=worker_id,
    )


@api.get("/jobs/{job_id}", response=JobOut, tags=["jobs"])
def get_job(request: HttpRequest, job_id: int) -> JobOut:
    return JobOut.model_validate(get_object_or_404(Job, pk=job_id))


class LogLineOut(Schema):
    id: int
    job_id: int
    sequence: int = Field(description="Its place in the job's log, from 0.")
    time: datetime = Field(description="When the worker read it.")
    text: str


@api.get("/log-lines", response=Page[LogLineOut], tags=["jobs"])
def list_log_lines(request: HttpRequest, page: Query[PageParams], job_id: int | None = None) -> Page[LogLineOut]:
    """A job's lines come in the order of their place in its log."""
    return paginate(LogLine.objects.all(), page, LogLineOut, order=("job_id", "sequence"), job_id=job_id)


@api.get("/log-lines/{log_line_id}", response=LogLineOut, tags=["jobs"])
def get_log_line(request: HttpRequest, log_line_id: int) -> LogLineOut:
    return LogLineOut.model_validate(get_object_or_404(LogLine, pk=log_line_id))


class UpdateCheckOut(Schema):
    id: int
    checked_at: datetime
    running_sha: str
    latest_sha: str
    ahead_by: int = Field(
        description="Commits main is ahead of running_sha by: 0 if it's the same, behind or diverged."
    )
    image_published: bool


@api.get("/update-checks", response=Page[UpdateCheckOut], tags=["upgrades"])
def list_update_checks(request: HttpRequest, page: Query[PageParams]) -> Page[UpdateCheckOut]:
    """There's only ever the last check, if any."""
    return paginate(UpdateCheck.objects.all(), page, UpdateCheckOut)


@api.get("/update-checks/{update_check_id}", response=UpdateCheckOut, tags=["upgrades"])
def get_update_check(request: HttpRequest, update_check_id: int) -> UpdateCheckOut:
    return UpdateCheckOut.model_validate(get_object_or_404(UpdateCheck, pk=update_check_id))


class UpgradeRecordOut(Schema):
    id: int
    started_at: datetime
    finished_at: datetime | None
    outcome: str
    from_sha: str
    to_sha: str
    exit_code: int | None
    duration_seconds: int | None


@api.get("/upgrade-records", response=Page[UpgradeRecordOut], tags=["upgrades"])
def list_upgrade_records(
    request: HttpRequest, page: Query[PageParams], outcome: UpgradeRecord.Outcome | None = None
) -> Page[UpgradeRecordOut]:
    return paginate(UpgradeRecord.objects.all(), page, UpgradeRecordOut, outcome=outcome)


@api.get("/upgrade-records/{upgrade_record_id}", response=UpgradeRecordOut, tags=["upgrades"])
def get_upgrade_record(request: HttpRequest, upgrade_record_id: int) -> UpgradeRecordOut:
    return UpgradeRecordOut.model_validate(get_object_or_404(UpgradeRecord, pk=upgrade_record_id))
