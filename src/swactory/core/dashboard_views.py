"""Portfolio dashboard views and htmx refresh endpoint."""

from typing import Any

from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST, require_safe

from swactory.core import dashboard, github
from swactory.core.models import Portfolio, RepositorySnapshot


def _dashboard_context(
    portfolio: Portfolio,
    repo_names: list[str],
    snapshots: dict[str, RepositorySnapshot],
    *,
    has_token: bool,
) -> dict[str, Any]:
    """Build template context shared by the full dashboard page and its htmx fragment."""
    job_counts = dashboard.get_job_counts(repo_names)
    rows, last_refreshed = dashboard.build_portfolio_rows(repo_names, snapshots, job_counts)
    return {
        "portfolio": portfolio,
        "rows": rows,
        "last_refreshed": last_refreshed,
        "has_token": has_token,
    }


@require_safe
def portfolio_dashboard(request: HttpRequest, portfolio_id: int) -> HttpResponse:
    """Overview of every repository in a portfolio, backed by cached snapshots and live job counts."""
    portfolio = get_object_or_404(Portfolio.objects.prefetch_related("repositories"), pk=portfolio_id)
    repo_names = [repo.name for repo in portfolio.repositories.all()]
    snapshots = dashboard.get_snapshots(repo_names)
    has_token = bool(github.token())
    should_auto_refresh = has_token and any(
        (key := name.strip().lower()) not in snapshots or snapshots[key].is_stale(dashboard.DEFAULT_TTL)
        for name in repo_names
    )
    context = _dashboard_context(portfolio, repo_names, snapshots, has_token=has_token)
    context["should_auto_refresh"] = should_auto_refresh
    return render(request, "core/portfolio_dashboard.html", context)


@require_POST
def portfolio_dashboard_refresh(request: HttpRequest, portfolio_id: int) -> HttpResponse:
    """Refresh stale (or all, when force=1) snapshots for a portfolio and return the updated fragment."""
    portfolio = get_object_or_404(Portfolio.objects.prefetch_related("repositories"), pk=portfolio_id)
    repo_names = [repo.name for repo in portfolio.repositories.all()]
    force = request.POST.get("force") == "1"
    snapshots = dashboard.refresh_snapshots(repo_names, force=force)
    if request.headers.get("HX-Request"):
        context = _dashboard_context(portfolio, repo_names, snapshots, has_token=bool(github.token()))
        return render(request, "core/_portfolio_dashboard_content.html", context)
    return redirect("portfolio_dashboard", portfolio.pk)
