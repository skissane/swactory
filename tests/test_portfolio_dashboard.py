"""Tests for the portfolio dashboard page, live job aggregation, and htmx refresh endpoint."""

from datetime import timedelta
from typing import Any

import pytest
from django.test import Client
from django.utils import timezone
from pytest_django import DjangoAssertNumQueries, Settings

from swactory.core import dashboard, github, jobs
from swactory.core.models import Job, Portfolio, RepositoryOpenItems, RepositorySnapshot, Worker

pytestmark = pytest.mark.django_db


def _make_portfolio(name: str = "Shop", repos: list[str] | None = None) -> Portfolio:
    portfolio = Portfolio.objects.create(name=name)
    for repo in repos if repos is not None else ["owner/website", "owner/tools"]:
        portfolio.repositories.create(name=repo)
    return portfolio


def test_dashboard_renders_cached_snapshots_without_calling_github(
    admin_client: Client, monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    settings.SWACTORY_GITHUB_TOKEN = "ghp_test"
    portfolio = _make_portfolio("Shop", ["owner/website"])
    now = timezone.now()
    RepositorySnapshot.objects.create(
        repository="owner/website",
        default_branch="main",
        commit_count=42,
        latest_commit_sha="abcdef1234567890" + "0" * 24,
        latest_commit_url="https://github.com/owner/website/commit/" + "abcdef1234567890" + "0" * 24,
        latest_commit_at=now - timedelta(hours=2),
        checks_state="SUCCESS",
        checks=[
            {
                "name": "ci / test",
                "kind": "check_run",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "bucket": "passed",
                "url": "https://github.com/owner/website/runs/1",
            }
        ],
        checks_total_count=1,
        open_prs=3,
        open_issues=7,
        has_repoutils=True,
        repoutils_version="0.7.0",
        fetched_at=now - timedelta(minutes=2),
    )

    def fail_graphql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        raise AssertionError("GET dashboard must not call GitHub")

    monkeypatch.setattr(github, "graphql", fail_graphql)

    response = admin_client.get(f"/portfolios/{portfolio.pk}/")
    assert response.status_code == 200
    html = response.content.decode()
    assert "Shop" in html
    assert 'href="https://github.com/owner/website"' in html
    assert 'aria-label="3 open pull requests in owner/website"' in html
    assert 'aria-label="7 open issues in owner/website"' in html
    assert "<code>main</code>" in html
    assert "42 commits" in html
    assert "<code>abcdef1</code>" in html
    assert "✓ 1" in html
    assert "ci / test" in html
    assert "<code>0.7.0</code>" in html
    assert "Last refreshed:" in html
    assert "Never" not in html
    assert f'href="/portfolios/{portfolio.pk}/edit/"' in html
    assert 'id="dashboard-auto-refresh"' not in html


def test_dashboard_requires_login_and_returns_404_for_missing_portfolio(client: Client, admin_client: Client) -> None:
    portfolio = _make_portfolio()
    anon = client.get(f"/portfolios/{portfolio.pk}/")
    assert anon.status_code == 302
    assert "/login/" in anon["Location"]

    htmx_anon = client.post(f"/portfolios/{portfolio.pk}/refresh/", headers={"HX-Request": "true"})
    assert htmx_anon.status_code == 204
    assert htmx_anon["HX-Refresh"] == "true"

    assert admin_client.get("/portfolios/999999/").status_code == 404
    assert admin_client.post("/portfolios/999999/refresh/").status_code == 404


@pytest.mark.usefixtures("user")
def test_non_staff_can_view_and_refresh_dashboard_and_sees_no_token_notice(
    client: Client, admin_client: Client, settings: Settings
) -> None:
    settings.SWACTORY_GITHUB_TOKEN = ""
    portfolio = _make_portfolio("Shop", ["owner/website"])
    client.login(username="simon", password="a password only for the tests")

    non_staff_html = client.get(f"/portfolios/{portfolio.pk}/").content.decode()
    assert "owner/website" in non_staff_html
    assert f"/portfolios/{portfolio.pk}/edit/" not in non_staff_html
    assert "Ask an administrator to configure GitHub access." in non_staff_html
    assert "/github/" not in non_staff_html
    assert "Refresh now" not in non_staff_html
    assert 'hx-trigger="load"' not in non_staff_html

    refresh = client.post(f"/portfolios/{portfolio.pk}/refresh/", headers={"HX-Request": "true"})
    assert refresh.status_code == 200
    assert 'id="dashboard-content"' in refresh.content.decode()

    staff_html = admin_client.get(f"/portfolios/{portfolio.pk}/").content.decode()
    assert 'href="/github/"' in staff_html
    assert "Configure GitHub access" in staff_html


def test_auto_refresh_trigger_conditions(admin_client: Client, settings: Settings) -> None:
    settings.SWACTORY_GITHUB_TOKEN = "ghp_test"
    empty_portfolio = _make_portfolio("Empty", [])
    empty_html = admin_client.get(f"/portfolios/{empty_portfolio.pk}/").content.decode()
    assert "This portfolio has no repositories yet." in empty_html
    assert 'id="dashboard-auto-refresh"' not in empty_html
    assert "Refresh now" not in empty_html

    portfolio = _make_portfolio("Shop", ["owner/a", "owner/b"])
    # Uncached repo triggers auto-refresh.
    uncached_html = admin_client.get(f"/portfolios/{portfolio.pk}/").content.decode()
    assert 'id="dashboard-auto-refresh"' in uncached_html
    assert 'hx-trigger="load"' in uncached_html
    assert f'hx-post="/portfolios/{portfolio.pk}/refresh/"' in uncached_html

    # Fresh snapshots do not trigger auto-refresh.
    now = timezone.now()
    RepositorySnapshot.objects.create(repository="owner/a", fetched_at=now - timedelta(minutes=1))
    RepositorySnapshot.objects.create(repository="owner/b", fetched_at=now - timedelta(minutes=1))
    fresh_html = admin_client.get(f"/portfolios/{portfolio.pk}/").content.decode()
    assert 'id="dashboard-auto-refresh"' not in fresh_html
    assert "Refresh now" in fresh_html

    # One stale snapshot (> 15 minutes) triggers auto-refresh.
    RepositorySnapshot.objects.filter(repository="owner/b").update(fetched_at=now - timedelta(minutes=20))
    stale_html = admin_client.get(f"/portfolios/{portfolio.pk}/").content.decode()
    assert 'id="dashboard-auto-refresh"' in stale_html

    # Without a token, stale snapshots do not trigger auto-refresh.
    settings.SWACTORY_GITHUB_TOKEN = ""
    no_token_html = admin_client.get(f"/portfolios/{portfolio.pk}/").content.decode()
    assert 'id="dashboard-auto-refresh"' not in no_token_html


def test_refresh_endpoint_methods_htmx_and_force(
    admin_client: Client, monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    settings.SWACTORY_GITHUB_TOKEN = "ghp_test"
    portfolio = _make_portfolio("Shop", ["owner/website"])
    url = f"/portfolios/{portfolio.pk}/refresh/"

    assert admin_client.get(url).status_code == 405

    calls: list[tuple[list[str], bool]] = []

    def fake_refresh(repositories: list[str], *, force: bool = False, **kwargs: Any) -> dict[str, RepositorySnapshot]:
        calls.append((list(repositories), force))
        return dashboard.get_snapshots(repositories)

    monkeypatch.setattr(dashboard, "refresh_snapshots", fake_refresh)

    # htmx auto-refresh (force=False) returns only the fragment without hx-trigger="load".
    resp = admin_client.post(url, headers={"HX-Request": "true"})
    assert resp.status_code == 200
    body = resp.content.decode()
    assert body.lstrip().startswith('<div id="dashboard-content">')
    assert 'hx-trigger="load"' not in body
    assert calls[-1] == (["owner/website"], False)

    # htmx manual Refresh now (force=1) passes force=True.
    resp_force = admin_client.post(url, {"force": "1"}, headers={"HX-Request": "true"})
    assert resp_force.status_code == 200
    assert calls[-1] == (["owner/website"], True)

    # Non-htmx POST redirects back to the dashboard.
    resp_redirect = admin_client.post(url, {"force": "1"})
    assert resp_redirect.status_code == 302
    assert resp_redirect["Location"] == f"/portfolios/{portfolio.pk}/"


def test_live_job_counts_window_expire_leases_and_links(
    admin_client: Client, django_assert_num_queries: DjangoAssertNumQueries
) -> None:
    portfolio = _make_portfolio("Shop", ["owner/website", "owner/idle"])
    now = timezone.now()
    worker = Worker.objects.create(name="mac-mini", last_seen_at=now)

    def submit(issue: int) -> Job:
        return jobs.submit(
            command="plan-issue",
            url=f"https://github.com/owner/website/issues/{issue}",
            harness="claude",
            requested_by=None,
        )

    # 1 running
    submit(1)
    running_job = jobs.claim(worker, "lease-1")
    assert running_job is not None

    # 1 cancelling (counted under running)
    submit(2)
    cancelling_job = jobs.claim(worker, "lease-2")
    assert cancelling_job is not None
    jobs.cancel(cancelling_job.pk)

    # 1 expired lease -> becomes lost via expire_leases()
    submit(3)
    expired_job = jobs.claim(worker, "lease-3")
    assert expired_job is not None
    Job.objects.filter(pk=expired_job.pk).update(lease_expires_at=now - timedelta(minutes=5))

    # 1 recent succeeded, 1 old succeeded (excluded from 7d window)
    submit(4)
    recent_ok = jobs.claim(worker, "lease-4")
    assert recent_ok is not None
    jobs.update(recent_ok.pk, worker, "lease-4", [], jobs.Ending(0, "ok"))

    submit(5)
    old_ok = jobs.claim(worker, "lease-5")
    assert old_ok is not None
    jobs.update(old_ok.pk, worker, "lease-5", [], jobs.Ending(0, "old"))
    Job.objects.filter(pk=old_ok.pk).update(finished_at=now - timedelta(days=8))

    # 1 recent failed, 1 old failed (excluded from 7d window)
    submit(6)
    recent_fail = jobs.claim(worker, "lease-6")
    assert recent_fail is not None
    jobs.update(recent_fail.pk, worker, "lease-6", [], jobs.Ending(1, "fail"))

    submit(7)
    old_fail = jobs.claim(worker, "lease-7")
    assert old_fail is not None
    jobs.update(old_fail.pk, worker, "lease-7", [], jobs.Ending(1, "old-fail"))
    Job.objects.filter(pk=old_fail.pk).update(finished_at=now - timedelta(days=10))

    # 1 queued
    submit(8)

    counts = dashboard.get_job_counts(["owner/website", "owner/idle"], window=timedelta(days=7))
    assert counts["owner/website"] == dashboard.JobCounts(running=2, queued=1, lost=1, succeeded=1, failed=1)
    assert "owner/idle" not in counts
    assert dashboard.get_job_counts([], window=timedelta(days=7)) == {}

    # Aggregate in a constant number of queries regardless of repository count (1 lease check + 1 GROUP BY SELECT).
    with django_assert_num_queries(2):
        dashboard.get_job_counts(["owner/website", "owner/idle", "owner/third"], window=timedelta(days=7))

    html = admin_client.get(f"/portfolios/{portfolio.pk}/").content.decode()
    assert 'class="badge badge-lost"' in html
    assert 'href="/?repository=owner%2Fwebsite&amp;status=lost">1 lost</a>' in html
    assert 'href="/?repository=owner%2Fwebsite&amp;status=running&amp;status=cancelling">2 running</a>' in html
    assert 'href="/?repository=owner%2Fwebsite&amp;status=queued">1 queued</a>' in html
    assert 'href="/?repository=owner%2Fwebsite&amp;status=succeeded">1 succeeded</a>' in html
    assert 'href="/?repository=owner%2Fwebsite&amp;status=failed">1 failed</a>' in html
    assert 'href="/?repository=owner%2Fidle">0</a>' in html


def test_repository_row_edge_cases_and_escaping(admin_client: Client) -> None:
    portfolio = _make_portfolio(
        "Edge",
        ["owner/archived", "owner/empty", "owner/uncached", "owner/xss"],
    )
    now = timezone.now()
    RepositorySnapshot.objects.create(
        repository="owner/archived",
        is_archived=True,
        default_branch="main",
        commit_count=1,
        latest_commit_sha="1234567890" + "0" * 30,
        latest_commit_url="https://github.com/owner/archived/commit/1234567",
        latest_commit_at=now - timedelta(days=5),
        checks=[
            {"name": "build", "status": "COMPLETED", "conclusion": "FAILURE", "bucket": "failed", "url": ""},
            {"name": "lint", "status": "IN_PROGRESS", "conclusion": "", "bucket": "pending", "url": ""},
            {"name": "skip", "status": "COMPLETED", "conclusion": "SKIPPED", "bucket": "neutral", "url": ""},
        ],
        checks_total_count=105,
        open_prs=0,
        open_issues=0,
        has_repoutils=True,
        repoutils_version="",
        fetched_at=now,
    )
    RepositorySnapshot.objects.create(
        repository="owner/empty",
        default_branch="",
        commit_count=0,
        open_prs=0,
        open_issues=0,
        has_repoutils=False,
        fetched_at=now,
    )
    RepositorySnapshot.objects.create(
        repository="owner/xss",
        default_branch="<script>alert(1)</script>",
        commit_count=5,
        latest_commit_sha="deadbeef" + "0" * 32,
        latest_commit_url="javascript:alert(2)",
        latest_commit_at=now,
        checks=[
            {
                "name": "<img src=x onerror=alert(3)>",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "bucket": "passed",
                "url": "javascript:alert(4)",
            },
            {
                "name": "http-only-check",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "bucket": "passed",
                "url": "http://insecure.example/run/1",
            },
            {
                "name": "https-check",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "bucket": "passed",
                "url": "https://github.com/owner/xss/runs/9",
            },
        ],
        checks_total_count=3,
        open_prs=1,
        open_issues=2,
        has_repoutils=True,
        repoutils_version="<b>0.7.0</b>",
        error="<svg onload=alert(5)>",
        fetched_at=now,
    )

    html = admin_client.get(f"/portfolios/{portfolio.pk}/").content.decode()
    assert "Archived" in html
    assert "1 commit)" in html
    assert "✗ 1" in html
    assert "⏳ 1" in html
    assert "○ 1" in html
    assert "Showing 3 of 105 checks." in html
    assert "<span>Yes</span>" in html
    assert ">Empty<" in html

    # All GitHub-sourced text is HTML-escaped.
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "<img src=x onerror=alert(3)>" not in html
    assert "&lt;img src=x onerror=alert(3)&gt;" in html
    assert "<b>0.7.0</b>" not in html
    assert "&lt;b&gt;0.7.0&lt;/b&gt;" in html
    assert "<svg onload=alert(5)>" not in html
    assert "&lt;svg onload=alert(5)&gt;" in html

    # Only https:// URLs are rendered as links.
    assert "javascript:alert" not in html
    assert 'href="http://insecure.example/run/1"' not in html
    assert 'href="https://github.com/owner/xss/runs/9"' in html


def test_failed_first_fetch_shows_no_branch_rather_than_empty(admin_client: Client) -> None:
    portfolio = _make_portfolio("Broken", ["owner/missing"])
    RepositorySnapshot.objects.create(repository="owner/missing", error="Not Found", fetched_at=timezone.now())

    html = admin_client.get(f"/portfolios/{portfolio.pk}/").content.decode()
    assert "Not Found" in html
    assert ">Empty<" not in html


def test_unknown_check_bucket_is_neutral(admin_client: Client) -> None:
    portfolio = _make_portfolio("Odd", ["owner/odd"])
    RepositorySnapshot.objects.create(
        repository="owner/odd",
        default_branch="main",
        commit_count=1,
        checks=[{"name": "odd", "status": "COMPLETED", "conclusion": "", "bucket": "x onclick", "url": ""}],
        checks_total_count=1,
        fetched_at=timezone.now(),
    )

    html = admin_client.get(f"/portfolios/{portfolio.pk}/").content.decode()
    assert 'class="check-item check-neutral"' in html
    assert "onclick" not in html


def test_open_items_fragment(admin_client: Client, monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    settings.SWACTORY_GITHUB_TOKEN = "test"
    portfolio = _make_portfolio(repos=["owner/repo"])
    repo = portfolio.repositories.get()
    url = f"/portfolios/{portfolio.pk}/repositories/{repo.pk}/open-items/"
    assert Client().post(url).status_code == 302
    assert admin_client.get(url).status_code == 405
    assert admin_client.post(url, {"section": "other"}).status_code == 400
    assert admin_client.post(url, {"show": "other"}).status_code == 400
    assert admin_client.post(f"/portfolios/999/repositories/{repo.pk}/open-items/").status_code == 404
    csrf_client = Client(enforce_csrf_checks=True)
    csrf_client.cookies = admin_client.cookies
    assert csrf_client.post(url).status_code == 403

    item = {"number": 4, "title": "<script>", "labels": {"nodes": [{"name": "<b>"}]}, "updatedAt": "today"}
    pull = {
        **item,
        "number": 5,
        "isDraft": True,
        "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS"}}}]},
    }
    data = {
        "pullRequests": {"nodes": [pull], "totalCount": 1, "pageInfo": {"hasNextPage": False}},
        "issues": {"nodes": [item], "totalCount": 21, "pageInfo": {"hasNextPage": True, "endCursor": "next"}},
    }
    monkeypatch.setattr(github, "graphql", lambda *args: {"data": {"repository": data}})
    html = admin_client.post(url).content.decode()
    assert "Draft" in html and "Success" in html
    assert "#4 &lt;script&gt;" in html and "&lt;b&gt;" in html
    assert "Showing 1 of 21" in html
    for command, path in [("review-pr", "pull/5"), ("plan-issue", "issues/4"), ("implement-issue", "issues/4")]:
        assert f'href="https://github.com/owner/repo/{path}"' in html
        assert (
            f"/jobs/new/?command={command}&amp;url=https%3A%2F%2Fgithub.com%2Fowner%2Frepo%2F{path.replace('/', '%2F')}"
            in html
        )
    assert not Job.objects.exists()

    # A failed next page keeps the pages already shown, and its button retries it.
    version = RepositoryOpenItems.objects.get().pages["issues"]["version"]
    monkeypatch.setattr(github, "graphql", lambda *args: {"errors": [{"message": "<limited>"}]})
    failed = admin_client.post(url, {"section": "issues", "version": version}).content.decode()
    assert "&lt;limited&gt;" in failed and "#4 &lt;script&gt;" in failed and "Load more open issues" in failed
    assert "Reload items" not in failed

    # While another request fetches, the list loads again by itself until that ends.
    RepositoryOpenItems.objects.update(refreshing_since=timezone.now())
    busy = admin_client.post(url, {"show": "issues"}).content.decode()
    assert "Refresh in progress…" in busy
    poll = f'hx-post="{url}"\n              hx-vals=\'{{"show": "issues"}}\'\n              hx-trigger="load delay:2s"'
    assert poll in busy


def test_shared_empty_items_and_stale_warning(
    admin_client: Client, monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    def endpoint(portfolio: Portfolio) -> str:
        return f"/portfolios/{portfolio.pk}/repositories/{portfolio.repositories.get().pk}/open-items/"

    first = endpoint(_make_portfolio(repos=["owner/repo"]))
    second = endpoint(_make_portfolio("Other", ["owner/repo"]))
    assert "GitHub access is not configured" in admin_client.post(first).content.decode()
    settings.SWACTORY_GITHUB_TOKEN = "test"
    RepositoryOpenItems.objects.update(attempted_at=timezone.now() - timedelta(minutes=2))
    empty = {"totalCount": 0, "pageInfo": {"hasNextPage": False}, "nodes": []}
    data = {"repository": {"pullRequests": empty, "issues": empty}}
    monkeypatch.setattr(github, "graphql", lambda *args: {"data": data})
    html = admin_client.post(first).content.decode()
    assert "No open pull requests." in html and "No open issues." in html
    monkeypatch.setattr(github, "graphql", lambda *args: {"errors": [{"message": "<limited>"}]})
    assert admin_client.post(second).content.decode() == html
    RepositoryOpenItems.objects.update(fetched_at=timezone.now() - timedelta(days=1))
    stale = admin_client.post(second).content.decode()
    assert "&lt;limited&gt;" in stale and "Showing cached results" in stale and "No open issues." in stale


def test_open_counts_toggle_one_list(admin_client: Client, monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    settings.SWACTORY_GITHUB_TOKEN = "test"
    portfolio = _make_portfolio(repos=["owner/repo", "owner/empty", "owner/unknown"])
    for name, count in [("owner/repo", 3), ("owner/empty", 0)]:
        RepositorySnapshot.objects.create(repository=name, open_prs=count, open_issues=count, fetched_at=timezone.now())
    html = admin_client.get(f"/portfolios/{portfolio.pk}/").content.decode()
    # Only a count above 0 opens a list, in a row that's hidden until then.
    assert 'aria-label="3 open pull requests in owner/repo"' in html
    assert 'aria-label="3 open issues in owner/repo"' in html
    assert html.count('class="count-toggle"') == 2
    assert html.count('class="open-items-row" hidden') == 3
    assert '<a href="https://github.com/owner/empty/pulls">0</a>' in html
    assert '<a class="muted" href="https://github.com/owner/unknown/issues">—</a>' in html
    assert "<details hx-post" not in html

    item = {"number": 4, "title": "Item", "labels": {"nodes": []}, "updatedAt": "today"}
    pull = {**item, "number": 5, "isDraft": False, "commits": {"nodes": []}}
    page = {"totalCount": 1, "pageInfo": {"hasNextPage": False}}
    data = {"pullRequests": {**page, "nodes": [pull]}, "issues": {**page, "nodes": [item]}}
    monkeypatch.setattr(github, "graphql", lambda *args: {"data": {"repository": data}})
    url = f"/portfolios/{portfolio.pk}/repositories/{portfolio.repositories.get(name='owner/repo').pk}/open-items/"
    pulls = admin_client.post(url, {"show": "pullRequests"}).content.decode()
    assert "#5 Item" in pulls and "#4 Item" not in pulls
    assert 'href="https://github.com/owner/repo/pulls">View on GitHub' in pulls
    issues = admin_client.post(url, {"show": "issues"}).content.decode()
    assert "#4 Item" in issues and "#5 Item" not in issues and "Open pull requests" not in issues
