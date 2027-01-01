"""Portfolio dashboard views, settings form, and htmx refresh endpoint."""

from typing import Any

from django.contrib import messages
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST, require_safe

from swactory.core import dashboard, github, open_items, workflows
from swactory.core.forms import DashboardSettingsForm, WorkflowDispatchForm
from swactory.core.models import (
    DashboardSettings,
    Portfolio,
    PortfolioRepository,
    RepositorySnapshot,
)
from swactory.core.views import check_staff


def _dashboard_context(
    portfolio: Portfolio,
    repo_names: list[str],
    snapshots: dict[str, RepositorySnapshot],
    settings_obj: DashboardSettings,
) -> dict[str, Any]:
    """Build template context shared by the full dashboard page and its htmx fragment."""
    job_counts = dashboard.get_job_counts(repo_names, window=settings_obj.job_history_window)
    rows, last_refreshed = dashboard.build_portfolio_rows(repo_names, snapshots, job_counts)
    return {
        "portfolio": portfolio,
        "rows": list(zip(rows, portfolio.repositories.all(), strict=True)),
        "last_refreshed": last_refreshed,
        "job_history_days": settings_obj.job_history_days,
    }


@require_safe
def portfolio_dashboard(request: HttpRequest, portfolio_id: int) -> HttpResponse:
    """Overview of every repository in a portfolio, backed by cached snapshots and live job counts."""
    portfolio = get_object_or_404(Portfolio.objects.prefetch_related("repositories"), pk=portfolio_id)
    repo_names = [repo.name for repo in portfolio.repositories.all()]
    snapshots = dashboard.get_snapshots(repo_names)
    settings_obj = DashboardSettings.load()
    has_token = bool(github.token())
    should_auto_refresh = has_token and any(
        (key := name.strip().lower()) not in snapshots or snapshots[key].is_stale(settings_obj.cache_ttl)
        for name in repo_names
    )
    context = _dashboard_context(portfolio, repo_names, snapshots, settings_obj)
    context["has_token"] = has_token
    context["should_auto_refresh"] = should_auto_refresh
    return render(request, "core/portfolio_dashboard.html", context)


@require_POST
def portfolio_dashboard_refresh(request: HttpRequest, portfolio_id: int) -> HttpResponse:
    """Refresh stale (or all, when force=1) snapshots for a portfolio and return the updated fragment."""
    portfolio = get_object_or_404(Portfolio.objects.prefetch_related("repositories"), pk=portfolio_id)
    repo_names = [repo.name for repo in portfolio.repositories.all()]
    force = request.POST.get("force") == "1"
    settings_obj = DashboardSettings.load()
    snapshots = dashboard.refresh_snapshots(repo_names, force=force, ttl=settings_obj.cache_ttl)
    if request.headers.get("HX-Request"):
        context = _dashboard_context(portfolio, repo_names, snapshots, settings_obj)
        return render(request, "core/_portfolio_dashboard_content.html", context)
    return redirect("portfolio_dashboard", portfolio.pk)


def dashboard_settings(request: HttpRequest) -> HttpResponse:
    """Staff-only form to view and update portfolio dashboard settings."""
    check_staff(request)
    instance = DashboardSettings.load()
    form = DashboardSettingsForm(request.POST if request.method == "POST" else None, instance=instance, label_suffix="")
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Dashboard settings saved.")
        return redirect("dashboard_settings")
    return render(request, "core/dashboard_settings.html", {"form": form})


@require_POST
def repository_open_items(request: HttpRequest, portfolio_id: int, repository_id: int) -> HttpResponse:
    """Expand a portfolio member or request one more page from its cache."""
    repository = get_object_or_404(PortfolioRepository, portfolio_id=portfolio_id, pk=repository_id)
    section = request.POST.get("section", "")
    show = request.POST.get("show", "")
    if (section and section not in open_items.SECTIONS) or (show and show not in open_items.SECTIONS):
        return HttpResponse(status=400)
    cache = open_items.load(repository.name, section, request.POST.get("version", ""))
    sections = open_items.sections(cache) if cache.fetched_at else []
    return render(
        request,
        "core/_repository_open_items.html",
        {
            "cache": cache,
            "show": show,
            "sections": [found for found in sections if not show or found["key"] == show],
        },
    )


@require_POST
def repository_workflows(request: HttpRequest, portfolio_id: int, repository_id: int) -> HttpResponse:
    """Lazily load and render a repository's workflows, fetching them again when refresh=1."""
    repository = get_object_or_404(PortfolioRepository, portfolio_id=portfolio_id, pk=repository_id)
    if request.POST.get("refresh") == "1":
        workflows.invalidate(repository.name)
    snapshot = RepositorySnapshot.objects.filter(repository=repository.name.strip().lower()).first()
    cache = workflows.load(repository.name, snapshot)
    entries = (
        workflows.build_entries(
            repository.name,
            snapshot,
            cache,
            portfolio_id=portfolio_id,
            repository_id=repository_id,
        )
        if cache.fetched_at
        else []
    )
    return render(
        request,
        "core/_repository_workflows.html",
        {
            "cache": cache,
            "entries": entries,
            "actions_url": f"{github.LOGIN_URL}/{repository.name.strip().lower()}/actions",
        },
    )


def workflow_dispatch(request: HttpRequest, portfolio_id: int, repository_id: int, workflow_file: str) -> HttpResponse:
    """Staff-only form to start a workflow_dispatch run on GitHub."""
    check_staff(request)
    repository = get_object_or_404(
        PortfolioRepository.objects.select_related("portfolio"),
        portfolio_id=portfolio_id,
        pk=repository_id,
    )
    repo_key = repository.name.strip().lower()
    snapshot = RepositorySnapshot.objects.filter(repository=repo_key).first()
    workflow = next(
        (
            wf
            for wf in (snapshot.workflows if snapshot is not None else None) or []
            if wf.get("file") == workflow_file and wf.get("has_dispatch")
        ),
        None,
    )
    if snapshot is None or workflow is None:
        raise Http404("Dispatchable workflow not found.")

    workflow_inputs: list[dict[str, Any]] = list(workflow.get("inputs") or [])
    needs_environments = any(spec.get("type") == "environment" for spec in workflow_inputs)
    environments: list[str] = []
    env_error = ""
    if needs_environments:
        if github.token():
            try:
                environments = github.list_environments(repo_key)
            except github.AccessError as exc:
                env_error = f"Couldn't load repository environments: {exc}"
        else:
            env_error = "GitHub access is not configured."

    form = WorkflowDispatchForm(
        request.POST if request.method == "POST" else None,
        default_branch=snapshot.default_branch,
        workflow_inputs=workflow_inputs,
        environments=environments,
        label_suffix="",
    )
    if request.method == "POST" and form.is_valid():
        if not github.token():
            form.add_error(None, "GitHub access is not configured.")
        else:
            ref, inputs = form.dispatch_payload()
            workflow_id = workflows.workflow_id_for(repo_key, workflow_file)
            try:
                run_url = github.dispatch_workflow(repo_key, workflow_id, ref=ref, inputs=inputs)
            except github.AccessError as exc:
                form.add_error(None, str(exc))
            else:
                workflows.invalidate(repo_key)
                return redirect(run_url or workflows.actions_workflow_url(repo_key, workflow_file))

    return render(
        request,
        "core/workflow_dispatch.html",
        {
            "portfolio": repository.portfolio,
            "repository": repository,
            "workflow": workflow,
            "actions_url": workflows.actions_workflow_url(repo_key, workflow_file),
            "env_error": env_error,
            "form": form,
        },
    )
