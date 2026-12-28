"""The project's URLs."""

from django.contrib import admin
from django.contrib.auth.views import LoginView
from django.urls import URLPattern, URLResolver, path

from swactory.api import api
from swactory.core import views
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
    path("portfolios/<int:portfolio_id>/", views.edit_portfolio, name="edit_portfolio"),
    path("portfolios/<int:portfolio_id>/delete/", views.delete_portfolio, name="delete_portfolio"),
    path("github/", views.github_token, name="github_token"),
    path("workers/", views.workers, name="workers"),
    path("healthz/", healthz, name="healthz"),
    path("login/", LoginView.as_view(redirect_authenticated_user=True), name="login"),
    path("logout/", views.LogoutView.as_view(), name="logout"),
    # The admin's own logout would leave Cloudflare Access to log the person straight back in.
    path("admin/logout/", views.LogoutView.as_view()),
    path("admin/", admin.site.urls),
    path("api/", api.urls),
]
