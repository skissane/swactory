"""The app's pages, which any user who has logged in can use."""

import time
from contextlib import suppress
from typing import Any, override
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import views as auth_views
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Prefetch
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST, require_safe

from swactory import protocol
from swactory.core import cf_access, github, jobs, version
from swactory.core.forms import JobForm, PortfolioForm, WorkerSettingsForm
from swactory.core.models import GitHubLogin, Job, LogLine, Portfolio, Worker

JOBS_PER_PAGE = 50
# The most log lines in a job's page, which starts with the last ones, and in each update to it.
MAX_LOG_LINES = 1_000


class LogoutView(auth_views.LogoutView):
    """Logs out, and out of Cloudflare Access too if that logged the person in, as it otherwise would again."""

    @override
    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        response = super().post(request, *args, **kwargs)
        if cf_access.is_enabled() and request.headers.get(cf_access.HEADER_NAME):
            return redirect(cf_access.LOGOUT_URL)
        return response


_JOB_STATUSES = {choice.value: choice for choice in Job.Status}


def _parse_statuses(raw_values: list[str]) -> tuple[list[Job.Status], list[str]]:
    """Job statuses from repeated or comma-separated query values, and the unknown values ignored.

    Both are deduplicated in order, and blank values are dropped.
    """
    parts = dict.fromkeys(part.strip() for raw in raw_values for part in raw.split(","))
    parts.pop("", None)
    statuses = dict.fromkeys(_JOB_STATUSES[part.lower()] for part in parts if part.lower() in _JOB_STATUSES)
    return list(statuses), [part for part in parts if part.lower() not in _JOB_STATUSES]


def _jobs_query(repository: str, statuses: list[Job.Status], *, page: int) -> str:
    """Query string for the jobs list, preserving active filters and the page number."""
    params: list[tuple[str, str]] = []
    if repository:
        params.append(("repository", repository))
    params.extend(("status", status.value) for status in statuses)
    params.append(("page", str(page)))
    return f"?{urlencode(params)}"


@require_safe
def index(request: HttpRequest) -> HttpResponse:
    """The home page, which lists the jobs."""
    jobs.expire_leases()
    repository = request.GET.get("repository", "").strip().lower()
    statuses, ignored_statuses = _parse_statuses(request.GET.getlist("status"))
    found = Job.objects.select_related("worker", "requested_by").defer("result")
    if repository:
        found = found.filter(repository=repository)
    if statuses:
        found = found.filter(status__in=statuses)
    page = Paginator(found, JOBS_PER_PAGE).get_page(request.GET.get("page"))
    return render(
        request,
        "core/index.html",
        {
            "page": page,
            "repository": repository,
            "statuses": statuses,
            "ignored_statuses": ignored_statuses,
            "has_filters": bool(repository or statuses),
            "poll_url": _jobs_query(repository, statuses, page=page.number),
            "prev_url": _jobs_query(repository, statuses, page=page.previous_page_number())
            if page.has_previous()
            else "",
            "next_url": _jobs_query(repository, statuses, page=page.next_page_number()) if page.has_next() else "",
        },
    )


def _job_initial(request: HttpRequest) -> dict[str, str]:
    """Ignore malformed shortcuts and commands for the wrong kind of target."""
    command = request.GET.get("command", "")
    if command and command not in Job.Command.values:
        return {}
    initial = {"command": command} if command else {}
    if "url" in request.GET:
        target = protocol.parse_target(request.GET["url"])
        if not target or (command and target.is_pull != (command == Job.Command.REVIEW_PR)):
            return {}
        initial["url"] = target.url
    return initial


def new_job(request: HttpRequest) -> HttpResponse:
    """The form that submits a job."""
    can_choose_repoutils_version = isinstance(request.user, User) and request.user.is_staff
    form = JobForm(
        request.POST if request.method == "POST" else None,
        initial=_job_initial(request) if request.method == "GET" else None,
        can_choose_repoutils_version=can_choose_repoutils_version,
        label_suffix="",
    )
    if request.method == "POST":
        # LoginRequiredMiddleware lets nobody else through.
        assert isinstance(request.user, User)
        if (job := form.submit(request.user)) is not None:
            return redirect("job", job.pk)
    return render(request, "core/new_job.html", {"form": form, "has_portfolio": Portfolio.objects.exists()})


def _job_context(job: Job, lines: list[LogLine], start: int, *, is_behind: bool) -> dict[str, Any]:
    """What the templates need to show job and lines, and to ask for the lines after them."""
    return {
        "job": job,
        "lines": lines,
        "next": lines[-1].sequence + 1 if lines else start,
        # The last update has a final status and every line, as a job's last lines are stored with its ending.
        "is_live": is_behind or not job.is_final,
        "interval": "200ms" if is_behind else "2s",
    }


@require_safe
def job(request: HttpRequest, job_id: int) -> HttpResponse:
    """A job's page, with the end of its log. It then asks for `job_updates`."""
    jobs.expire_leases()
    found = get_object_or_404(Job.objects.select_related("worker", "requested_by"), pk=job_id)
    lines = list(found.log_lines.order_by("-sequence")[:MAX_LOG_LINES])[::-1]
    context = _job_context(found, lines, 0, is_behind=False)
    return render(request, "core/job.html", {**context, "is_cut": bool(lines) and lines[0].sequence > 0})


@require_safe
def job_updates(request: HttpRequest, job_id: int, status: str, start: int) -> HttpResponse:
    """What has changed since a page showed the job with status, and its log up to line number start."""
    jobs.expire_leases()
    # Read before the lines, so that a job that has ended has them all.
    found = get_object_or_404(Job.objects.select_related("worker", "requested_by"), pk=job_id)
    lines = list(found.log_lines.filter(sequence__gte=start).order_by("sequence")[: MAX_LOG_LINES + 1])
    is_behind = len(lines) > MAX_LOG_LINES
    context = _job_context(found, lines[:MAX_LOG_LINES], start, is_behind=is_behind)
    return render(request, "core/job_updates.html", {**context, "has_new_status": found.status != status})


@require_safe
def log(request: HttpRequest, job_id: int) -> HttpResponse:
    """A job's whole log, as plain text."""
    found = get_object_or_404(Job.objects.defer("result"), pk=job_id)
    lines = found.log_lines.order_by("sequence").values_list("time", "text")
    text = "".join(f"{time:%Y-%m-%dT%H:%M:%SZ} {text}\n" for time, text in lines.iterator())
    return HttpResponse(text, content_type="text/plain; charset=utf-8")


@require_POST
def cancel(request: HttpRequest, job_id: int) -> HttpResponse:
    """Cancel a job, and go back to its page."""
    found = get_object_or_404(Job.objects.defer("result"), pk=job_id)
    # Refused if it ended, or someone else cancelled it, since the page showed it. The page now says so.
    with suppress(jobs.TransitionError):
        jobs.cancel(found.pk)
    return redirect("job", found.pk)


@require_safe
def workers(request: HttpRequest) -> HttpResponse:
    """The list of workers."""
    jobs.expire_leases()
    running = Job.objects.filter(status__in=[Job.Status.RUNNING, Job.Status.CANCELLING]).defer("result")
    found = list(Worker.objects.prefetch_related(Prefetch("jobs", queryset=running, to_attr="running")))
    return render(
        request,
        "core/workers.html",
        {
            "workers": found,
            "commit_base": settings.SWACTORY_COMMIT_URL_BASE,
            "can_upgrade_any": any(w.can_upgrade for w in found),
        },
    )


@require_POST
def upgrade_worker(request: HttpRequest, worker_id: int) -> HttpResponse:
    """Ask one out-of-date worker to upgrade to the controller's running commit."""
    check_staff(request)
    worker = get_object_or_404(Worker, pk=worker_id)
    target = version.running_sha().lower()
    if not worker.self_upgrades:
        messages.error(
            request,
            f"{worker} can't upgrade itself, as it's from before workers could. Run worker-install on it instead.",
        )
    elif protocol.is_full_sha(target) and worker.is_out_of_date:
        worker.upgrade_target_sha = target
        worker.upgrade_requested_at = timezone.now()
        worker.upgrade_error = ""
        worker.save(update_fields=["upgrade_target_sha", "upgrade_requested_at", "upgrade_error"])
    return redirect("workers")


@require_POST
def cancel_worker_upgrade(request: HttpRequest, worker_id: int) -> HttpResponse:
    """Withdraw a worker's pending upgrade, such as for a worker too old to act on it, or one that's offline.

    A worker that has already started its upgrade finishes it.
    """
    check_staff(request)
    Worker.objects.filter(pk=worker_id).update(upgrade_target_sha="", upgrade_requested_at=None)
    return redirect("workers")


@require_POST
def upgrade_all_workers(request: HttpRequest) -> HttpResponse:
    """Ask every out-of-date worker to upgrade to the controller's running commit."""
    check_staff(request)
    target = version.running_sha().lower()
    if protocol.is_full_sha(target):
        Worker.objects.filter(self_upgrades=True).exclude(sha="").exclude(sha=target).exclude(
            upgrade_target_sha=target
        ).update(
            upgrade_target_sha=target,
            upgrade_requested_at=timezone.now(),
            upgrade_error="",
        )
    return redirect("workers")


def edit_worker(request: HttpRequest, worker_id: int) -> HttpResponse:
    """The form that changes a worker's settings."""
    check_staff(request)
    worker = get_object_or_404(Worker, pk=worker_id)
    form = WorkerSettingsForm(request.POST or None, instance=worker, label_suffix="")
    if request.method == "POST" and form.is_valid():
        form.save()
        return redirect("workers")
    return render(request, "core/edit_worker.html", {"form": form, "worker": worker})


@require_safe
def portfolios(request: HttpRequest) -> HttpResponse:
    """The list of portfolios, with their repositories."""
    return render(request, "core/portfolios.html", {"portfolios": Portfolio.objects.prefetch_related("repositories")})


def check_staff(request: HttpRequest) -> None:
    """Refuse anyone but staff.

    A portfolio decides which repositories agents work on, and the controller's token isn't other users' business.
    """
    if not (isinstance(request.user, User) and request.user.is_staff):
        raise PermissionDenied


def edit_portfolio(request: HttpRequest, portfolio_id: int | None = None) -> HttpResponse:
    """The form that adds a portfolio, or changes one."""
    check_staff(request)
    portfolio = get_object_or_404(Portfolio, pk=portfolio_id) if portfolio_id is not None else None
    form = PortfolioForm(request.POST or None, instance=portfolio, label_suffix="")
    if request.method == "POST" and form.is_valid():
        form.save()
        return redirect("portfolios")
    return render(request, "core/edit_portfolio.html", {"form": form, "portfolio": portfolio})


@require_POST
def delete_portfolio(request: HttpRequest, portfolio_id: int) -> HttpResponse:
    """Delete a portfolio, though not the jobs for its repositories."""
    check_staff(request)
    get_object_or_404(Portfolio, pk=portfolio_id).delete()
    return redirect("portfolios")


# Where a staff member's session keeps the sign-in to GitHub that they started, until it ends.
_SIGN_IN = "github_sign_in"


def _pending_sign_in(request: HttpRequest) -> dict[str, Any] | None:
    """The sign-in that this session started, unless it expired."""
    pending: dict[str, Any] | None = request.session.get(_SIGN_IN)
    if pending is not None and pending["expires_at"] <= time.time():
        del request.session[_SIGN_IN]
        return None
    return pending


def _github_page(request: HttpRequest, **context: Any) -> HttpResponse:
    """The GitHub page, with context added."""
    has_setting = bool(settings.SWACTORY_GITHUB_TOKEN)
    token = github.token()
    context = {
        "has_token": bool(token),
        "has_setting": has_setting,
        "file": settings.SWACTORY_GITHUB_TOKEN_FILE,
        "login": None if has_setting else GitHubLogin.objects.select_related("signed_in_by").first(),
        "can_sign_in": bool(settings.SWACTORY_GITHUB_CLIENT_ID) and not has_setting,
        "pending": _pending_sign_in(request),
        **context,
    }
    if token:
        context["kind"] = github.token_kind()
        try:
            context["info"] = github.token_info()
        except github.AccessError as e:
            context["error"] = e
    return render(request, "core/github_token.html", context)


@require_safe
def github_token(request: HttpRequest) -> HttpResponse:
    """What the controller's GitHub token is, and what GitHub says about it, but never the token itself."""
    check_staff(request)
    return _github_page(request)


def _check_can_sign_in(request: HttpRequest) -> None:
    """Refuse anyone but staff, and refuse to sign in when there's no OAuth App or the setting has a token."""
    check_staff(request)
    if not settings.SWACTORY_GITHUB_CLIENT_ID or settings.SWACTORY_GITHUB_TOKEN:
        raise PermissionDenied


@require_POST
def github_sign_in(request: HttpRequest) -> HttpResponse:
    """Start signing the controller in to GitHub, and show the code to enter there."""
    _check_can_sign_in(request)
    try:
        sign_in = github.start_sign_in()
    except github.AccessError as e:
        return _github_page(request, sign_in_error=e)
    request.session[_SIGN_IN] = {
        "device_code": sign_in.device_code,
        "user_code": sign_in.user_code,
        "verification_uri": sign_in.verification_uri,
        "expires_at": time.time() + sign_in.expires_in,
        "interval": sign_in.interval,
    }
    return redirect("github_token")


@require_POST
def github_sign_in_check(request: HttpRequest) -> HttpResponse:
    """Ask GitHub whether someone has entered the code yet, for the GitHub page, which asks every few seconds."""
    _check_can_sign_in(request)
    if (pending := _pending_sign_in(request)) is None:
        return _sign_in_ended(request, "The code expired before anyone entered it on GitHub.")
    try:
        answer = github.finish_sign_in(pending["device_code"], pending["interval"])
    except github.AccessError as e:
        del request.session[_SIGN_IN]
        return _sign_in_ended(request, str(e))
    if isinstance(answer, github.Wait):
        pending["interval"] = answer.interval
        request.session[_SIGN_IN] = pending
        return render(request, "core/_github_sign_in.html", {"pending": pending})
    # LoginRequiredMiddleware lets nobody else through.
    assert isinstance(request.user, User)
    GitHubLogin.objects.update_or_create(pk=1, defaults={"token": answer, "signed_in_by": request.user})
    del request.session[_SIGN_IN]
    response = HttpResponse()
    # Has htmx load the whole page, which now shows the token.
    response["HX-Redirect"] = reverse("github_token")
    return response


def _sign_in_ended(request: HttpRequest, error: str) -> HttpResponse:
    """The part of the GitHub page that says why the sign-in ended without a token."""
    return render(request, "core/_github_sign_in.html", {"sign_in_error": error})


@require_POST
def github_sign_in_cancel(request: HttpRequest) -> HttpResponse:
    """Stop waiting for someone to enter the code, which works on GitHub until it expires, but goes unused."""
    check_staff(request)
    request.session.pop(_SIGN_IN, None)
    return redirect("github_token")


@require_POST
def github_sign_out(request: HttpRequest) -> HttpResponse:
    """Forget the token that the controller signed in with. GitHub still has it until someone revokes it there."""
    check_staff(request)
    GitHubLogin.objects.all().delete()
    return redirect("github_token")
