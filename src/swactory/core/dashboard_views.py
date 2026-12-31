"""Portfolio dashboard views, settings form, and htmx refresh endpoint."""

from typing import Any

from django.contrib import messages
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST, require_safe

from swactory.core import dashboard, github
from swactory.core.forms import DashboardSettingsForm
from swactory.core.models import DashboardSettings, Portfolio, RepositorySnapshot
from swactory.core.views import check_staff


def _dashboard_context(
    portfolio: Portfolio,
    repo_names: list[str],
    snapshots: dict[str, RepositorySnapshot],
    *,
    settings_obj: DashboardSettings | None = None,
) -> dict[str, Any]:
    """Build template context shared by the full dashboard page and its htmx fragment."""
    settings_obj = settings_obj or DashboardSettings.load()
    job_counts = dashboard.get_job_counts(repo_names, window=settings_obj.job_history_window)
    rows, last_refreshed = dashboard.build_portfolio_rows(repo_names, snapshots, job_counts)
    return {
        "portfolio": portfolio,
        "rows": rows,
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
    context = _dashboard_context(portfolio, repo_names, snapshots, settings_obj=settings_obj)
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
        context = _dashboard_context(portfolio, repo_names, snapshots, settings_obj=settings_obj)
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
