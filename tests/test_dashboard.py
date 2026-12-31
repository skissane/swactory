"""Tests for fetching and caching GitHub repository snapshots for portfolio dashboards."""

import threading
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from django.db import connection
from django.test import Client
from django.utils import timezone
from pytest_django import Settings

from swactory.core import dashboard, github, open_items
from swactory.core.models import CheckCounts, RepositoryOpenItems, RepositorySnapshot

pytestmark = pytest.mark.django_db

TTL = timedelta(minutes=15)


def _repo_node(
    *,
    branch: str = "main",
    commits: int = 42,
    sha: str = "a" * 40,
    commit_url: str = "https://github.com/owner/repo/commit/" + "a" * 40,
    committed_date: str = "2026-12-30T12:00:00Z",
    rollup: dict[str, Any] | None = None,
    open_prs: int = 3,
    open_issues: int = 7,
    is_archived: bool = False,
    pyproject: dict[str, Any] | None = None,
    empty: bool = False,
) -> dict[str, Any]:
    default_branch_ref: dict[str, Any] | None
    if empty:
        default_branch_ref = None
    else:
        default_branch_ref = {
            "name": branch,
            "target": {
                "oid": sha,
                "url": commit_url,
                "committedDate": committed_date,
                "history": {"totalCount": commits},
                "statusCheckRollup": rollup,
            },
        }
    return {
        "isArchived": is_archived,
        "defaultBranchRef": default_branch_ref,
        "openPRs": {"totalCount": open_prs},
        "openIssues": {"totalCount": open_issues},
        "pyproject": pyproject,
    }


def test_refresh_fetches_batches_and_persists_all_fields(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    settings.SWACTORY_GITHUB_TOKEN = "ghp_test"
    calls: list[tuple[str, dict[str, Any] | None]] = []

    def fake_graphql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        calls.append((query, variables))
        assert variables is not None
        data: dict[str, Any] = {
            "rateLimit": {"limit": 5000, "cost": 2, "remaining": 4998, "resetAt": "2026-12-31T01:00:00Z"}
        }
        count = len(variables) // 2
        for i in range(count):
            owner = variables[f"o{i}"]
            name = variables[f"n{i}"]
            data[f"r{i}"] = _repo_node(
                branch="main",
                commits=10 + i,
                sha=f"{i:040x}",
                commit_url=f"https://github.com/{owner}/{name}/commit/{i:040x}",
                rollup={
                    "state": "SUCCESS",
                    "contexts": {
                        "totalCount": 2,
                        "nodes": [
                            {
                                "__typename": "CheckRun",
                                "name": "ci / test",
                                "status": "COMPLETED",
                                "conclusion": "SUCCESS",
                                "detailsUrl": "https://github.com/owner/repo/runs/1",
                            },
                            {
                                "__typename": "StatusContext",
                                "context": "codecov",
                                "state": "SUCCESS",
                                "targetUrl": "https://codecov.io/gh/owner/repo",
                            },
                        ],
                    },
                },
                open_prs=2,
                open_issues=5,
                is_archived=(name == "repo-0"),
                pyproject={"text": '[dependency-groups]\nrepoutils = ["repoutils>=0.7.0"]\n', "isTruncated": False},
            )
        return {"data": data}

    monkeypatch.setattr(github, "graphql", fake_graphql)

    repos = [f"Owner/Repo-{i}" for i in range(dashboard.BATCH_SIZE + 3)]
    snapshots = dashboard.refresh_snapshots(repos, ttl=TTL)

    assert len(calls) == 2
    assert len(snapshots) == dashboard.BATCH_SIZE + 3
    first = snapshots["owner/repo-0"]
    assert str(first) == "owner/repo-0"
    assert first.is_archived is True
    assert first.default_branch == "main"
    assert first.commit_count == 10
    assert first.latest_commit_sha == "0" * 40
    assert first.latest_commit_url == f"https://github.com/owner/repo-0/commit/{'0' * 40}"
    assert first.latest_commit_at == datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)
    assert first.checks_state == "SUCCESS"
    assert first.checks_total_count == 2
    assert first.check_counts == CheckCounts(passed=2)
    assert first.open_prs == 2
    assert first.open_issues == 5
    assert first.has_repoutils is True
    assert first.repoutils_version == "0.7.0"
    assert first.fetched_at is not None
    assert first.refreshing_since is None
    assert first.error == ""


@pytest.mark.parametrize(
    ("node", "expected_bucket", "expected_kind"),
    [
        ({"__typename": "CheckRun", "name": "t", "status": "IN_PROGRESS", "conclusion": None}, "pending", "check_run"),
        ({"__typename": "CheckRun", "name": "t", "status": "QUEUED", "conclusion": None}, "pending", "check_run"),
        (
            {"__typename": "CheckRun", "name": "t", "status": "COMPLETED", "conclusion": "SUCCESS"},
            "passed",
            "check_run",
        ),
        (
            {"__typename": "CheckRun", "name": "t", "status": "COMPLETED", "conclusion": "FAILURE"},
            "failed",
            "check_run",
        ),
        (
            {"__typename": "CheckRun", "name": "t", "status": "COMPLETED", "conclusion": "TIMED_OUT"},
            "failed",
            "check_run",
        ),
        (
            {"__typename": "CheckRun", "name": "t", "status": "COMPLETED", "conclusion": "STARTUP_FAILURE"},
            "failed",
            "check_run",
        ),
        (
            {"__typename": "CheckRun", "name": "t", "status": "COMPLETED", "conclusion": "ACTION_REQUIRED"},
            "failed",
            "check_run",
        ),
        (
            {"__typename": "CheckRun", "name": "t", "status": "COMPLETED", "conclusion": "SKIPPED"},
            "neutral",
            "check_run",
        ),
        (
            {"__typename": "CheckRun", "name": "t", "status": "COMPLETED", "conclusion": "NEUTRAL"},
            "neutral",
            "check_run",
        ),
        (
            {"__typename": "CheckRun", "name": "t", "status": "COMPLETED", "conclusion": "CANCELLED"},
            "neutral",
            "check_run",
        ),
        ({"__typename": "CheckRun", "name": "t", "status": "COMPLETED", "conclusion": "STALE"}, "neutral", "check_run"),
        ({"__typename": "CheckRun", "name": "t", "status": "COMPLETED", "conclusion": None}, "neutral", "check_run"),
        ({"__typename": "StatusContext", "context": "s", "state": "SUCCESS"}, "passed", "status_context"),
        ({"__typename": "StatusContext", "context": "s", "state": "FAILURE"}, "failed", "status_context"),
        ({"__typename": "StatusContext", "context": "s", "state": "ERROR"}, "failed", "status_context"),
        ({"__typename": "StatusContext", "context": "s", "state": "PENDING"}, "pending", "status_context"),
        ({"__typename": "StatusContext", "context": "s", "state": "EXPECTED"}, "pending", "status_context"),
        ({"__typename": "StatusContext", "context": "s", "state": "UNKNOWN"}, "neutral", "status_context"),
    ],
)
def test_check_bucketing(
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    node: dict[str, Any],
    expected_bucket: str,
    expected_kind: str,
) -> None:
    settings.SWACTORY_GITHUB_TOKEN = "ghp_test"
    rollup = {"state": "FAILURE", "contexts": {"totalCount": 1, "nodes": [node]}}
    monkeypatch.setattr(github, "graphql", lambda q, v=None: {"data": {"r0": _repo_node(rollup=rollup)}})

    snap = dashboard.refresh_snapshots(["owner/repo"], ttl=TTL)["owner/repo"]
    assert len(snap.checks) == 1
    assert snap.checks[0]["bucket"] == expected_bucket
    assert snap.checks[0]["kind"] == expected_kind
    assert getattr(snap.check_counts, expected_bucket) == 1


def test_unsafe_urls_are_rejected(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    settings.SWACTORY_GITHUB_TOKEN = "ghp_test"
    rollup = {
        "state": "SUCCESS",
        "contexts": {
            "totalCount": 2,
            "nodes": [
                {
                    "__typename": "CheckRun",
                    "name": "xss",
                    "status": "COMPLETED",
                    "conclusion": "SUCCESS",
                    "detailsUrl": "javascript:alert(1)",
                },
                {
                    "__typename": "StatusContext",
                    "context": "ftp",
                    "state": "SUCCESS",
                    "targetUrl": "ftp://example.com/report",
                },
            ],
        },
    }
    monkeypatch.setattr(
        github,
        "graphql",
        lambda q, v=None: {"data": {"r0": _repo_node(commit_url="javascript:void(0)", rollup=rollup)}},
    )

    snap = dashboard.refresh_snapshots(["owner/repo"], ttl=TTL)["owner/repo"]
    assert snap.latest_commit_url == ""
    assert [entry["url"] for entry in snap.checks] == ["", ""]


@pytest.mark.parametrize(
    ("blob", "expected"),
    [
        (None, (False, "")),
        ({"text": '[dependency-groups]\nrepoutils = ["repoutils>=0.7.0"]', "isTruncated": True}, (False, "")),
        ({"text": None, "isTruncated": False}, (False, "")),
        ({"text": "not valid toml [[[", "isTruncated": False}, (False, "")),
        ({"text": "[project]\nname = 'demo'\n", "isTruncated": False}, (False, "")),
        ({"text": "[dependency-groups]\ndev = ['pytest']\n", "isTruncated": False}, (False, "")),
        ({"text": "[dependency-groups]\nrepoutils = []\n", "isTruncated": False}, (False, "")),
        ({"text": '[dependency-groups]\nrepoutils = ["repoutils>=0.7.0"]\n', "isTruncated": False}, (True, "0.7.0")),
        (
            {"text": '[dependency-groups]\nrepoutils = ["repoutils[extra]>=0.7.0,<1.0"]\n', "isTruncated": False},
            (True, "0.7.0"),
        ),
        ({"text": '[dependency-groups]\nrepoutils = ["repoutils==0.7.1"]\n', "isTruncated": False}, (True, "0.7.1")),
        ({"text": '[dependency-groups]\nrepoutils = ["repoutils~=0.8.0"]\n', "isTruncated": False}, (True, "0.8.0")),
        ({"text": '[dependency-groups]\nrepoutils = ["repoutils"]\n', "isTruncated": False}, (True, "")),
        (
            {
                "text": '[dependency-groups]\nrepoutils = ["repoutils @ git+https://github.com/sjktools/repoutils.git"]\n',
                "isTruncated": False,
            },
            (True, ""),
        ),
        (
            {"text": '[dependency-groups]\nrepoutils = [{ include-group = "base" }]\n', "isTruncated": False},
            (True, ""),
        ),
        (
            {
                "text": '[dependency-groups]\nrepoutils = [{ include-group = "base" }, "repoutils>=0.9.0"]\n',
                "isTruncated": False,
            },
            (True, "0.9.0"),
        ),
        (
            {"text": '[dependency-groups]\nrepoutils = ["repoutils-other>=1.0.0"]\n', "isTruncated": False},
            (True, ""),
        ),
    ],
)
def test_repoutils_parsing(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, blob: dict[str, Any] | None, expected: tuple[bool, str]
) -> None:
    settings.SWACTORY_GITHUB_TOKEN = "ghp_test"
    monkeypatch.setattr(github, "graphql", lambda q, v=None: {"data": {"r0": _repo_node(pyproject=blob)}})

    snap = dashboard.refresh_snapshots(["owner/repo"], ttl=TTL)["owner/repo"]
    assert (snap.has_repoutils, snap.repoutils_version) == expected


def test_empty_repo_and_no_checks(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    settings.SWACTORY_GITHUB_TOKEN = "ghp_test"
    monkeypatch.setattr(
        github,
        "graphql",
        lambda q, v=None: {
            "data": {
                "r0": _repo_node(empty=True, open_prs=0, open_issues=0),
                "r1": _repo_node(rollup=None, commits=1),
            }
        },
    )

    snaps = dashboard.refresh_snapshots(["owner/empty", "owner/nochecks"], ttl=TTL)
    empty = snaps["owner/empty"]
    assert empty.default_branch == ""
    assert empty.commit_count == 0
    assert empty.latest_commit_sha == ""
    assert empty.latest_commit_url == ""
    assert empty.latest_commit_at is None
    assert empty.checks_state == ""
    assert empty.checks == []
    assert empty.checks_total_count == 0
    assert empty.error == ""

    no_checks = snaps["owner/nochecks"]
    assert no_checks.default_branch == "main"
    assert no_checks.commit_count == 1
    assert no_checks.checks_state == ""
    assert no_checks.checks == []
    assert no_checks.checks_total_count == 0


def test_partial_failure_records_error_without_losing_siblings(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    settings.SWACTORY_GITHUB_TOKEN = "ghp_test"
    monkeypatch.setattr(
        github,
        "graphql",
        lambda q, v=None: {
            "data": {"r0": _repo_node(commits=5), "r1": None},
            "errors": [{"path": ["r1"], "message": "Could not resolve to a Repository with the name 'owner/missing'."}],
        },
    )

    snaps = dashboard.refresh_snapshots(["owner/good", "owner/missing", "not-a-valid-repo"], ttl=TTL)
    assert snaps["owner/good"].commit_count == 5
    assert snaps["owner/good"].error == ""
    assert "Could not resolve to a Repository" in snaps["owner/missing"].error
    assert snaps["owner/missing"].fetched_at is not None
    assert "Invalid repository name" in snaps["not-a-valid-repo"].error


def test_top_level_graphql_error_and_access_error_preserve_cached_data(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    settings.SWACTORY_GITHUB_TOKEN = "ghp_test"
    old_time = timezone.now() - timedelta(hours=1)
    RepositorySnapshot.objects.create(
        repository="owner/a",
        default_branch="main",
        commit_count=99,
        fetched_at=old_time,
    )

    monkeypatch.setattr(
        github,
        "graphql",
        lambda q, v=None: {"data": None, "errors": [{"message": "API rate limit exceeded"}]},
    )
    snaps = dashboard.refresh_snapshots(["owner/a"], ttl=TTL)
    assert snaps["owner/a"].commit_count == 99
    assert snaps["owner/a"].error == "API rate limit exceeded"
    assert snaps["owner/a"].fetched_at is not None
    assert snaps["owner/a"].fetched_at > old_time

    calls = 0

    def failing_graphql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        raise github.AccessError("GitHub doesn't accept the controller's token.")

    monkeypatch.setattr(github, "graphql", failing_graphql)
    repos = ["owner/a"] + [f"owner/r{i}" for i in range(dashboard.BATCH_SIZE + 1)]
    snaps = dashboard.refresh_snapshots(repos, force=True, ttl=TTL)
    # Stops after the first chunk fails instead of compounding timeouts.
    assert calls == 1
    assert snaps["owner/a"].commit_count == 99
    assert snaps["owner/a"].error == "GitHub doesn't accept the controller's token."
    assert snaps[f"owner/r{dashboard.BATCH_SIZE}"].error == "GitHub doesn't accept the controller's token."
    assert snaps[f"owner/r{dashboard.BATCH_SIZE}"].refreshing_since is None


def test_staleness_ttl_and_force_refresh(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    settings.SWACTORY_GITHUB_TOKEN = "ghp_test"
    now = timezone.now()
    RepositorySnapshot.objects.create(repository="owner/fresh", default_branch="main", commit_count=1, fetched_at=now)
    RepositorySnapshot.objects.create(
        repository="owner/stale",
        default_branch="main",
        commit_count=1,
        fetched_at=now - timedelta(minutes=20),
    )

    assert dashboard.get_snapshots([]) == {}
    assert dashboard.stale_repositories([], ttl=TTL) == []
    assert dashboard.has_stale_snapshots(["Owner/Fresh"], ttl=TTL) is False
    assert dashboard.stale_repositories(["Owner/Fresh", "owner/stale", "owner/missing"], ttl=TTL) == [
        "owner/stale",
        "owner/missing",
    ]
    assert dashboard.has_stale_snapshots(["owner/fresh", "owner/stale"], ttl=TTL) is True

    queried_repos: list[list[str]] = []

    def fake_graphql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        assert variables is not None
        names = [f"{variables[f'o{i}']}/{variables[f'n{i}']}" for i in range(len(variables) // 2)]
        queried_repos.append(names)
        return {"data": {f"r{i}": _repo_node(commits=50) for i in range(len(names))}}

    monkeypatch.setattr(github, "graphql", fake_graphql)

    # force=False refreshes only stale and missing repos.
    snaps = dashboard.refresh_snapshots(["owner/fresh", "owner/stale", "owner/missing"], ttl=TTL)
    assert queried_repos == [["owner/stale", "owner/missing"]]
    assert snaps["owner/fresh"].commit_count == 1
    assert snaps["owner/stale"].commit_count == 50
    assert snaps["owner/missing"].commit_count == 50

    # Calling again with force=False makes zero calls.
    dashboard.refresh_snapshots(["owner/fresh", "owner/stale", "owner/missing"], ttl=TTL)
    assert len(queried_repos) == 1

    # force=True refreshes all requested repos.
    snaps = dashboard.refresh_snapshots(["owner/fresh", "owner/stale"], force=True, ttl=TTL)
    assert queried_repos[-1] == ["owner/fresh", "owner/stale"]
    assert snaps["owner/fresh"].commit_count == 50


def test_no_github_token_skips_network_and_preserves_cache(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    settings.SWACTORY_GITHUB_TOKEN = ""
    RepositorySnapshot.objects.create(
        repository="owner/cached",
        default_branch="main",
        commit_count=7,
        fetched_at=timezone.now() - timedelta(days=1),
    )

    def should_not_call(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        raise AssertionError("github.graphql should not be called without a token")

    monkeypatch.setattr(github, "graphql", should_not_call)

    assert dashboard.refresh_snapshots([], ttl=TTL) == {}
    snaps = dashboard.refresh_snapshots(["Owner/Cached", "owner/uncached"], force=True, ttl=TTL)
    assert list(snaps) == ["owner/cached"]
    assert snaps["owner/cached"].commit_count == 7


@pytest.mark.django_db(transaction=True)
def test_no_transaction_open_during_github_call(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    settings.SWACTORY_GITHUB_TOKEN = "ghp_test"
    in_atomic: list[bool] = []

    def fake_graphql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        in_atomic.append(connection.in_atomic_block)
        return {"data": {"r0": _repo_node()}}

    monkeypatch.setattr(github, "graphql", fake_graphql)
    dashboard.refresh_snapshots(["owner/repo"], ttl=TTL)
    assert in_atomic == [False]


@pytest.mark.django_db(transaction=True)
def test_concurrent_refresh_deduplicates_and_recovers_locks(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    settings.SWACTORY_GITHUB_TOKEN = "ghp_test"
    entered = threading.Event()
    release = threading.Event()
    calls = 0

    def slow_graphql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        entered.set()
        release.wait(timeout=5)
        return {"data": {"r0": _repo_node(commits=123)}}

    monkeypatch.setattr(github, "graphql", slow_graphql)

    results: list[dict[str, RepositorySnapshot]] = []

    def worker() -> None:
        results.append(dashboard.refresh_snapshots(["owner/shared"], ttl=TTL))
        connection.close()

    t1 = threading.Thread(target=worker)
    t1.start()
    assert entered.wait(timeout=5)

    # Second concurrent refresh sees the active lease and returns immediately without calling GitHub.
    second = dashboard.refresh_snapshots(["owner/shared"], ttl=TTL)
    assert "owner/shared" in second
    assert calls == 1

    release.set()
    t1.join(timeout=5)
    assert calls == 1
    assert results[0]["owner/shared"].commit_count == 123
    assert results[0]["owner/shared"].refreshing_since is None

    # A stale lease older than REFRESH_LOCK_TIMEOUT is reclaimed.
    RepositorySnapshot.objects.filter(repository="owner/shared").update(
        fetched_at=timezone.now() - timedelta(hours=1),
        refreshing_since=timezone.now() - dashboard.REFRESH_LOCK_TIMEOUT - timedelta(seconds=5),
    )
    release.set()
    snaps = dashboard.refresh_snapshots(["owner/shared"], ttl=TTL)
    assert calls == 2
    assert snaps["owner/shared"].refreshing_since is None

    # An unexpected exception still clears refreshing_since.
    def boom(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        raise RuntimeError("boom")

    monkeypatch.setattr(github, "graphql", boom)
    with pytest.raises(RuntimeError, match="boom"):
        dashboard.refresh_snapshots(["owner/shared"], force=True, ttl=TTL)
    assert RepositorySnapshot.objects.get(repository="owner/shared").refreshing_since is None


def test_repository_snapshot_admin_is_read_only(admin_client: Client) -> None:
    snap = RepositorySnapshot.objects.create(repository="owner/repo", default_branch="main", fetched_at=timezone.now())
    assert admin_client.get("/admin/core/repositorysnapshot/").status_code == 200
    assert admin_client.get("/admin/core/repositorysnapshot/add/").status_code == 403
    assert admin_client.get(f"/admin/core/repositorysnapshot/{snap.pk}/change/").status_code == 200
    assert (
        admin_client.post(f"/admin/core/repositorysnapshot/{snap.pk}/change/", {"repository": "x/y"}).status_code == 403
    )
    assert admin_client.post(f"/admin/core/repositorysnapshot/{snap.pk}/delete/").status_code == 403


def test_query_does_not_follow_renames(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    settings.SWACTORY_GITHUB_TOKEN = "ghp_test"
    queries: list[str] = []

    def fake_graphql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        queries.append(query)
        return {
            "data": {"r0": None},
            "errors": [{"path": ["r0"], "message": "Could not resolve to a Repository with the name 'owner/old'."}],
        }

    monkeypatch.setattr(github, "graphql", fake_graphql)
    snap = dashboard.refresh_snapshots(["owner/old"], ttl=TTL)["owner/old"]
    assert "repository(owner: $o0, name: $n0, followRenames: false)" in queries[0]
    assert "Could not resolve to a Repository" in snap.error


def test_nested_error_keeps_the_previous_snapshot(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    settings.SWACTORY_GITHUB_TOKEN = "ghp_test"
    old_checks = [
        {"name": "ci", "kind": "check_run", "status": "COMPLETED", "conclusion": "SUCCESS", "bucket": "passed"}
    ]
    RepositorySnapshot.objects.create(
        repository="owner/restricted",
        commit_count=9,
        checks_state="SUCCESS",
        checks=old_checks,
        checks_total_count=1,
        fetched_at=timezone.now() - timedelta(hours=1),
    )
    monkeypatch.setattr(
        github,
        "graphql",
        lambda q, v=None: {
            "data": {"r0": _repo_node(commits=5), "r1": _repo_node(commits=10, rollup=None)},
            "errors": [
                {
                    "path": ["r1", "defaultBranchRef", "target", "statusCheckRollup"],
                    "message": "Resource not accessible by integration",
                }
            ],
        },
    )

    snaps = dashboard.refresh_snapshots(["owner/good", "owner/restricted"], ttl=TTL)
    assert snaps["owner/good"].commit_count == 5
    assert snaps["owner/good"].error == ""
    restricted = snaps["owner/restricted"]
    assert restricted.error == "Resource not accessible by integration"
    assert restricted.commit_count == 9
    assert restricted.checks == old_checks
    assert restricted.checks_state == "SUCCESS"


@pytest.mark.parametrize("text", ["x = " + "1" * 5000, "x = " + "[" * 5000 + "]" * 5000])
def test_pyproject_beyond_parser_limits_affects_only_its_repository(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, text: str
) -> None:
    settings.SWACTORY_GITHUB_TOKEN = "ghp_test"
    monkeypatch.setattr(
        github,
        "graphql",
        lambda q, v=None: {
            "data": {
                "r0": _repo_node(pyproject={"text": text, "isTruncated": False}),
                "r1": _repo_node(
                    pyproject={"text": '[dependency-groups]\nrepoutils = ["repoutils>=0.7.0"]\n', "isTruncated": False}
                ),
            }
        },
    )

    snaps = dashboard.refresh_snapshots(["owner/odd", "owner/good"], ttl=TTL)
    assert (snaps["owner/odd"].has_repoutils, snaps["owner/odd"].error) == (False, "")
    assert snaps["owner/odd"].fetched_at is not None
    assert snaps["owner/good"].repoutils_version == "0.7.0"


def test_each_batch_is_claimed_just_before_its_fetch(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    settings.SWACTORY_GITHUB_TOKEN = "ghp_test"
    repos = [f"owner/r{i}" for i in range(dashboard.BATCH_SIZE + 1)]
    leased: list[list[str]] = []

    def fake_graphql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        assert variables is not None
        leased.append(
            sorted(
                RepositorySnapshot.objects.filter(refreshing_since__isnull=False).values_list("repository", flat=True)
            )
        )
        return {"data": {f"r{i}": _repo_node() for i in range(len(variables) // 2)}}

    monkeypatch.setattr(github, "graphql", fake_graphql)
    dashboard.refresh_snapshots(repos, ttl=TTL)
    assert leased == [sorted(repos[: dashboard.BATCH_SIZE]), [repos[-1]]]


def test_a_refresh_whose_lease_was_reclaimed_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    settings.SWACTORY_GITHUB_TOKEN = "ghp_test"
    newer = timezone.now() + timedelta(seconds=1)

    def slow_graphql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        # While this call ran past REFRESH_LOCK_TIMEOUT, another refresh reclaimed the row and wrote newer data.
        RepositorySnapshot.objects.filter(repository="owner/shared").update(refreshing_since=newer, commit_count=200)
        return {"data": {"r0": _repo_node(commits=100)}}

    monkeypatch.setattr(github, "graphql", slow_graphql)
    snap = dashboard.refresh_snapshots(["owner/shared"], ttl=TTL)["owner/shared"]
    assert snap.commit_count == 200
    assert snap.refreshing_since == newer
    assert snap.fetched_at is None

    def failing_graphql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        RepositorySnapshot.objects.filter(repository="owner/other").update(refreshing_since=newer)
        raise RuntimeError("boom")

    monkeypatch.setattr(github, "graphql", failing_graphql)
    with pytest.raises(RuntimeError, match="boom"):
        dashboard.refresh_snapshots(["owner/other"], ttl=TTL)
    # The cleanup leaves the other refresh's lease alone.
    assert RepositorySnapshot.objects.get(repository="owner/other").refreshing_since == newer


@pytest.mark.django_db(transaction=True)
def test_open_pages(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    settings.SWACTORY_GITHUB_TOKEN = "test"
    calls = []

    def fetch(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        assert not connection.in_atomic_block
        assert variables["owner"] == "owner" and variables["name"] == "repo"
        assert "first: 20" in query
        calls.append(variables["cursor"])
        assert open_items.load("owner/repo").refreshing_since
        if variables["cursor"]:
            assert "pullRequests" not in query
        nodes = [{"number": n, "title": str(n), "updatedAt": "today"} for n in range(1, len(calls) + 1)]
        issues = {"totalCount": 3, "nodes": nodes, "pageInfo": {"hasNextPage": True, "endCursor": str(len(calls))}}
        pulls = {"totalCount": 0, "nodes": [], "pageInfo": {"hasNextPage": False}}
        return {"data": {"repository": {"issues": issues, "pullRequests": pulls}}}

    monkeypatch.setattr(github, "graphql", fetch)
    first = open_items.load("Owner/Repo")
    version = first.pages["issues"]["version"]
    assert open_items.load("owner/repo").pages == first.pages
    second = open_items.load("owner/repo", "issues", version)
    assert [item["number"] for item in second.pages["issues"]["items"]] == [1, 2]
    assert open_items.load("owner/repo", "issues", version).pages == second.pages
    assert calls == [None, "1"]
    RepositoryOpenItems.objects.update(fetched_at=timezone.now() - TTL)
    assert open_items.load("owner/repo").pages["issues"]["version"] != version
    assert calls == [None, "1", None]


@pytest.mark.parametrize(
    "answer", [{"errors": [{"message": "rate limit"}]}, {"data": {"repository": None}}, {"data": {}}]
)
def test_open_items_failure(answer: dict[str, Any], monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    settings.SWACTORY_GITHUB_TOKEN = "test"
    old = timezone.now() - TTL
    cache = RepositoryOpenItems.objects.create(
        repository="owner/repo", pages={"old": True}, fetched_at=old, refreshing_since=old
    )
    monkeypatch.setattr(github, "graphql", lambda *args: answer)
    updated = open_items.load(cache.pk)
    assert updated.error and not updated.refreshing_since
    assert updated.pages == cache.pages and updated.fetched_at == old
    assert open_items.load(cache.pk).attempted_at == updated.attempted_at


def test_late_open_items_failure(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    settings.SWACTORY_GITHUB_TOKEN = "test"

    def fetch(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        RepositoryOpenItems.objects.update(refreshing_since=None, error="newer result")
        raise github.AccessError("late error")

    monkeypatch.setattr(github, "graphql", fetch)
    assert open_items.load("owner/repo").error == "newer result"
