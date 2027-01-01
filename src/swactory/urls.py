"""The project's URLs."""

from django.contrib import admin
from django.contrib.auth.views import LoginView
from django.urls import URLPattern, URLResolver, path

from swactory.api import api
from swactory.api import v1 as api_v1
from swactory.core import dashboard_views, upgrade_views, views
from swactory.core.health import healthz

urlpatterns: list[URLPattern | URLResolver] = [
    path("", views.index, name="index"),
    path("jobs/new/", views.new_job, name="new_job"),
    path("jobs/<int:job_id>/", views.job, name="job"),
    path("jobs/<int:job_id>/cancel/", views.cancel, name="cancel"),
    path("jobs/<int:job_id>/log/", views.log, name="log"),
    path("jobs/<int:job_id>/updates/<str:status>/<int:start>/", views.job_updates, name="job_updates"),
    path("portfolios/", views.portfolios, name="portfolios"),
    path("portfolios/new/", views.edit_portfolio, name="new_portfolio"),
    path("portfolios/settings/", dashboard_views.dashboard_settings, name="dashboard_settings"),
    path("portfolios/<int:portfolio_id>/", dashboard_views.portfolio_dashboard, name="portfolio_dashboard"),
    path("portfolios/<int:portfolio_id>/edit/", views.edit_portfolio, name="edit_portfolio"),
    path(
        "portfolios/<int:portfolio_id>/refresh/",
        dashboard_views.portfolio_dashboard_refresh,
        name="portfolio_dashboard_refresh",
    ),
    path(
        "portfolios/<int:portfolio_id>/repositories/<int:repository_id>/open-items/",
        dashboard_views.repository_open_items,
        name="repository_open_items",
    ),
    path(
        "portfolios/<int:portfolio_id>/repositories/<int:repository_id>/workflows/",
        dashboard_views.repository_workflows,
        name="repository_workflows",
    ),
    path(
        "portfolios/<int:portfolio_id>/repositories/<int:repository_id>/workflows/<str:workflow_file>/dispatch/",
        dashboard_views.workflow_dispatch,
        name="workflow_dispatch",
    ),
    path("portfolios/<int:portfolio_id>/delete/", views.delete_portfolio, name="delete_portfolio"),
    path("github/", views.github_token, name="github_token"),
    path("github/sign-in/", views.github_sign_in, name="github_sign_in"),
    path("github/sign-in/check/", views.github_sign_in_check, name="github_sign_in_check"),
    path("github/sign-in/cancel/", views.github_sign_in_cancel, name="github_sign_in_cancel"),
    path("github/sign-out/", views.github_sign_out, name="github_sign_out"),
    path("workers/", views.workers, name="workers"),
    path("workers/upgrade/", views.upgrade_all_workers, name="upgrade_all_workers"),
    path("workers/<int:worker_id>/settings/", views.edit_worker, name="edit_worker"),
    path("workers/<int:worker_id>/upgrade/", views.upgrade_worker, name="upgrade_worker"),
    path("workers/<int:worker_id>/upgrade/cancel/", views.cancel_worker_upgrade, name="cancel_worker_upgrade"),
    path("upgrade/", upgrade_views.page, name="upgrade"),
    path("upgrade/status/", upgrade_views.status, name="upgrade_status"),
    path("upgrade/start/", upgrade_views.start, name="upgrade_start"),
    path("upgrade/check/", upgrade_views.check, name="upgrade_check"),
    path("healthz/", healthz, name="healthz"),
    path("login/", LoginView.as_view(redirect_authenticated_user=True), name="login"),
    path("logout/", views.LogoutView.as_view(), name="logout"),
    # The admin's own logout would leave Cloudflare Access to log the person straight back in.
    path("admin/logout/", views.LogoutView.as_view()),
    path("admin/", admin.site.urls),
    # Before the workers' API, whose own paths are under /api/ too.
    path("api/v1/", api_v1.api.urls),
    path("api/", api.urls),
]
