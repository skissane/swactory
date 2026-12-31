"""Tests for configurable portfolio dashboard settings (model, web UI, admin, and dashboard wiring)."""

from datetime import timedelta
from typing import Any

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.test import Client
from django.utils import timezone
from pytest_django import Settings

from swactory.core import dashboard, github, jobs
from swactory.core.forms import DashboardSettingsForm
from swactory.core.models import DashboardSettings, Job, Portfolio, RepositorySnapshot, Worker

pytestmark = pytest.mark.django_db


def test_model_load_defaults_without_db_write() -> None:
    assert DashboardSettings.objects.count() == 0
    loaded = DashboardSettings.load()
    assert loaded.pk == 1
    assert loaded.cache_ttl_minutes == 15
    assert loaded.job_history_days == 7
    assert loaded.cache_ttl == timedelta(minutes=15)
    assert loaded.job_history_window == timedelta(days=7)
    assert str(loaded) == "Dashboard settings"
    assert DashboardSettings.objects.count() == 0

    loaded.cache_ttl_minutes = 30
    loaded.job_history_days = 14
    loaded.save()
    assert DashboardSettings.objects.count() == 1

    reloaded = DashboardSettings.load()
    assert reloaded.cache_ttl_minutes == 30
    assert reloaded.job_history_days == 14
    assert reloaded.cache_ttl == timedelta(minutes=30)
    assert reloaded.job_history_window == timedelta(days=14)


def test_model_singleton_constraint_and_save_forces_pk_1() -> None:
    second = DashboardSettings(pk=2, cache_ttl_minutes=20, job_history_days=10)
    second.save()
    assert second.pk == 1
    assert DashboardSettings.objects.count() == 1

    with pytest.raises(IntegrityError):
        DashboardSettings.objects.bulk_create([DashboardSettings(pk=2, cache_ttl_minutes=15, job_history_days=7)])


@pytest.mark.parametrize(
    ("cache_ttl_minutes", "job_history_days", "valid"),
    [
        (1, 1, True),
        (1440, 365, True),
        (0, 7, False),
        (1441, 7, False),
        (15, 0, False),
        (15, 366, False),
    ],
)
def test_model_validation_bounds(cache_ttl_minutes: int, job_history_days: int, valid: bool) -> None:
    obj = DashboardSettings(cache_ttl_minutes=cache_ttl_minutes, job_history_days=job_history_days)
    if valid:
        obj.full_clean()
    else:
        with pytest.raises(ValidationError):
            obj.full_clean()


def test_form_save_commit_false_does_not_write() -> None:
    form = DashboardSettingsForm({"cache_ttl_minutes": "45", "job_history_days": "14"})
    assert form.is_valid()
    unsaved = form.save(commit=False)
    assert unsaved.pk == 1
    assert unsaved.cache_ttl_minutes == 45
    assert unsaved.job_history_days == 14
    assert DashboardSettings.objects.count() == 0


@pytest.mark.usefixtures("user")
def test_settings_page_permissions_and_links(client: Client, admin_client: Client) -> None:
    portfolio = Portfolio.objects.create(name="Shop")
    portfolio.repositories.create(name="owner/website")

    # Anonymous user redirected to login.
    anon_get = client.get("/portfolios/settings/")
    assert anon_get.status_code == 302
    assert "/login/" in anon_get["Location"]
    anon_post = client.post("/portfolios/settings/", {"cache_ttl_minutes": "30", "job_history_days": "14"})
    assert anon_post.status_code == 302
    assert "/login/" in anon_post["Location"]

    # Non-staff user gets 403 and sees no settings links.
    client.login(username="simon", password="a password only for the tests")
    assert client.get("/portfolios/settings/").status_code == 403
    assert (
        client.post("/portfolios/settings/", {"cache_ttl_minutes": "30", "job_history_days": "14"}).status_code == 403
    )
    assert "/portfolios/settings/" not in client.get("/portfolios/").content.decode()
    assert "/portfolios/settings/" not in client.get(f"/portfolios/{portfolio.pk}/").content.decode()

    # Staff user sees settings links on both portfolios list and dashboard.
    assert 'href="/portfolios/settings/"' in admin_client.get("/portfolios/").content.decode()
    assert 'href="/portfolios/settings/"' in admin_client.get(f"/portfolios/{portfolio.pk}/").content.decode()


def test_settings_page_get_and_valid_post(admin_client: Client) -> None:
    response = admin_client.get("/portfolios/settings/")
    assert response.status_code == 200
    html = response.content.decode()
    assert "Dashboard settings" in html
    assert 'value="15"' in html
    assert 'value="7"' in html
    assert 'href="/portfolios/"' in html
    assert 'aria-current="page">Portfolios</a>' in html
    # GET must not write to the database.
    assert DashboardSettings.objects.count() == 0

    post = admin_client.post("/portfolios/settings/", {"cache_ttl_minutes": "45", "job_history_days": "30"})
    assert post.status_code == 302
    assert post["Location"] == "/portfolios/settings/"

    after = admin_client.get("/portfolios/settings/").content.decode()
    assert "Dashboard settings saved." in after
    assert 'value="45"' in after
    assert 'value="30"' in after
    stored = DashboardSettings.objects.get(pk=1)
    assert stored.cache_ttl_minutes == 45
    assert stored.job_history_days == 30

    # Updating again overwrites the same singleton row.
    post2 = admin_client.post("/portfolios/settings/", {"cache_ttl_minutes": "10", "job_history_days": "3"})
    assert post2.status_code == 302
    assert DashboardSettings.objects.count() == 1
    stored.refresh_from_db()
    assert stored.cache_ttl_minutes == 10
    assert stored.job_history_days == 3


@pytest.mark.parametrize(
    "payload",
    [
        {"cache_ttl_minutes": "0", "job_history_days": "7"},
        {"cache_ttl_minutes": "-5", "job_history_days": "7"},
        {"cache_ttl_minutes": "1441", "job_history_days": "7"},
        {"cache_ttl_minutes": "15", "job_history_days": "0"},
        {"cache_ttl_minutes": "15", "job_history_days": "-1"},
        {"cache_ttl_minutes": "15", "job_history_days": "366"},
        {"cache_ttl_minutes": "abc", "job_history_days": "7"},
        {"cache_ttl_minutes": "", "job_history_days": ""},
        {},
    ],
)
def test_settings_page_invalid_post_shows_errors_and_preserves_values(
    admin_client: Client, payload: dict[str, str]
) -> None:
    DashboardSettings.objects.create(pk=1, cache_ttl_minutes=20, job_history_days=14)
    response = admin_client.post("/portfolios/settings/", payload)
    assert response.status_code == 200
    assert 'class="errorlist"' in response.content.decode()
    stored = DashboardSettings.objects.get(pk=1)
    assert stored.cache_ttl_minutes == 20
    assert stored.job_history_days == 14


def test_django_admin_singleton_management(admin_client: Client) -> None:
    assert "/admin/core/dashboardsettings/" in admin_client.get("/admin/").content.decode()
    assert admin_client.get("/admin/core/dashboardsettings/").status_code == 200

    # Adding the first singleton row works.
    add_page = admin_client.get("/admin/core/dashboardsettings/add/")
    assert add_page.status_code == 200
    add_post = admin_client.post(
        "/admin/core/dashboardsettings/add/",
        {"cache_ttl_minutes": "25", "job_history_days": "10"},
    )
    assert add_post.status_code == 302
    stored = DashboardSettings.objects.get(pk=1)
    assert stored.cache_ttl_minutes == 25
    assert stored.job_history_days == 10

    # Once a row exists, add is forbidden and delete is forbidden.
    assert admin_client.get("/admin/core/dashboardsettings/add/").status_code == 403
    assert admin_client.get("/admin/core/dashboardsettings/1/delete/").status_code == 403
    assert admin_client.post("/admin/core/dashboardsettings/1/delete/", {"post": "yes"}).status_code == 403

    # Change view validates bounds and updates values.
    bad_change = admin_client.post(
        "/admin/core/dashboardsettings/1/change/",
        {"cache_ttl_minutes": "9999", "job_history_days": "10"},
    )
    assert bad_change.status_code == 200
    assert 'class="errorlist"' in bad_change.content.decode()

    good_change = admin_client.post(
        "/admin/core/dashboardsettings/1/change/",
        {"cache_ttl_minutes": "60", "job_history_days": "14"},
    )
    assert good_change.status_code == 302
    stored.refresh_from_db()
    assert stored.cache_ttl_minutes == 60
    assert stored.job_history_days == 14


def test_dashboard_uses_persisted_cache_ttl(
    admin_client: Client, monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    settings.SWACTORY_GITHUB_TOKEN = "ghp_test"
    portfolio = Portfolio.objects.create(name="Shop")
    portfolio.repositories.create(name="owner/website")
    now = timezone.now()
    RepositorySnapshot.objects.create(repository="owner/website", fetched_at=now - timedelta(minutes=10))

    # With TTL=5m, a 10-minute-old snapshot is stale.
    DashboardSettings.objects.update_or_create(pk=1, defaults={"cache_ttl_minutes": 5, "job_history_days": 7})
    assert dashboard.stale_repositories(["owner/website"]) == ["owner/website"]
    assert dashboard.has_stale_snapshots(["owner/website"]) is True
    html_stale = admin_client.get(f"/portfolios/{portfolio.pk}/").content.decode()
    assert 'id="dashboard-auto-refresh"' in html_stale

    # With TTL=60m, the same 10-minute-old snapshot is fresh.
    DashboardSettings.objects.update_or_create(pk=1, defaults={"cache_ttl_minutes": 60, "job_history_days": 7})
    assert dashboard.stale_repositories(["owner/website"]) == []
    assert dashboard.has_stale_snapshots(["owner/website"]) is False
    html_fresh = admin_client.get(f"/portfolios/{portfolio.pk}/").content.decode()
    assert 'id="dashboard-auto-refresh"' not in html_fresh

    # refresh_snapshots(..., force=False) respects persisted TTL and skips fresh snapshots.
    graphql_calls = 0

    def fake_graphql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        nonlocal graphql_calls
        graphql_calls += 1
        return {
            "data": {
                "r0": {
                    "isArchived": False,
                    "defaultBranchRef": None,
                    "openPRs": {"totalCount": 0},
                    "openIssues": {"totalCount": 0},
                    "pyproject": None,
                }
            }
        }

    monkeypatch.setattr(github, "graphql", fake_graphql)

    dashboard.refresh_snapshots(["owner/website"], force=False)
    assert graphql_calls == 0

    # Lowering TTL to 5m causes refresh_snapshots(..., force=False) to call GitHub.
    DashboardSettings.objects.update_or_create(pk=1, defaults={"cache_ttl_minutes": 5, "job_history_days": 7})
    dashboard.refresh_snapshots(["owner/website"], force=False)
    assert graphql_calls == 1


def test_dashboard_uses_persisted_job_history_days(admin_client: Client) -> None:
    portfolio = Portfolio.objects.create(name="Shop")
    portfolio.repositories.create(name="owner/website")
    now = timezone.now()
    worker = Worker.objects.create(name="mac-mini", last_seen_at=now)

    def finish_job(issue: int, *, days_ago: int, exit_code: int) -> None:
        jobs.submit(
            command="plan-issue",
            url=f"https://github.com/owner/website/issues/{issue}",
            harness="claude",
            requested_by=None,
        )
        lease = f"lease-{issue}"
        claimed = jobs.claim(worker, lease)
        assert claimed is not None
        jobs.update(claimed.pk, worker, lease, [], jobs.Ending(exit_code, "done"))
        Job.objects.filter(pk=claimed.pk).update(finished_at=now - timedelta(days=days_ago))

    finish_job(1, days_ago=1, exit_code=0)
    finish_job(2, days_ago=5, exit_code=0)
    finish_job(3, days_ago=15, exit_code=1)

    # Window of 2 days includes only job 1 (1 succeeded, 0 failed).
    DashboardSettings.objects.update_or_create(pk=1, defaults={"cache_ttl_minutes": 15, "job_history_days": 2})
    counts_2d = dashboard.get_job_counts(["owner/website"])
    assert counts_2d["owner/website"] == dashboard.JobCounts(succeeded=1, failed=0)
    html_2d = admin_client.get(f"/portfolios/{portfolio.pk}/").content.decode()
    assert "<th>Jobs (2d)</th>" in html_2d
    assert ">1 succeeded</a>" in html_2d
    assert "failed</a>" not in html_2d

    # Window of 30 days includes all 3 jobs (2 succeeded, 1 failed) on both full page and htmx fragment.
    DashboardSettings.objects.update_or_create(pk=1, defaults={"cache_ttl_minutes": 15, "job_history_days": 30})
    counts_30d = dashboard.get_job_counts(["owner/website"])
    assert counts_30d["owner/website"] == dashboard.JobCounts(succeeded=2, failed=1)

    html_30d = admin_client.get(f"/portfolios/{portfolio.pk}/").content.decode()
    assert "<th>Jobs (30d)</th>" in html_30d
    assert ">2 succeeded</a>" in html_30d
    assert ">1 failed</a>" in html_30d

    fragment = admin_client.post(f"/portfolios/{portfolio.pk}/refresh/", headers={"HX-Request": "true"})
    assert fragment.status_code == 200
    fragment_html = fragment.content.decode()
    assert "<th>Jobs (30d)</th>" in fragment_html
    assert ">2 succeeded</a>" in fragment_html
    assert ">1 failed</a>" in fragment_html
