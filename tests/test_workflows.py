"""Tests for repository-level workflow parsing, lazy run caching, disclosure view, and dispatch form."""

from datetime import timedelta
from typing import Any

import pytest
from django.db import connection
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from pytest_django import Settings

from swactory.core import github, workflows
from swactory.core.models import Portfolio, PortfolioRepository, RepositorySnapshot, RepositoryWorkflows

pytestmark = pytest.mark.django_db

TTL = timedelta(minutes=15)


def _blob_entry(name: str, text: str | None, *, entry_type: str = "blob", truncated: bool = False) -> dict[str, Any]:
    return {"name": name, "type": entry_type, "object": {"text": text, "isTruncated": truncated}}


def test_parse_tree_triggers_and_yaml11_on_key() -> None:
    tree = {
        "entries": [
            _blob_entry("schedule.yml", "name: Nightly\non:\n  schedule:\n    - cron: '0 0 * * *'\n"),
            _blob_entry("quoted.yaml", 'name: Quoted\n"on": workflow_dispatch\n'),
            _blob_entry("list.yml", "name: List\non: [push, workflow_dispatch]\n"),
            _blob_entry("mixed.yml", "name: Mixed\non:\n  push:\n  workflow_dispatch:\n"),
            _blob_entry("pr-only.yml", "name: PR\non: [pull_request, issues]\n"),
            _blob_entry("push-only.yml", "name: Push\non: push\n"),
            _blob_entry("noname.yml", "on: schedule\n"),
            _blob_entry("bad.yml", ": [unclosed\n"),
            _blob_entry("not-dict.yml", "- just\n- a list\n"),
            _blob_entry("truncated.yml", "on: schedule\n", truncated=True),
            _blob_entry("readme.md", "on: schedule\n"),
            _blob_entry("subdir.yml", "on: schedule\n", entry_type="tree"),
            _blob_entry("../escape.yml", "on: schedule\n"),
        ]
    }
    parsed = workflows.parse_tree(tree)
    by_file = {wf["file"]: wf for wf in parsed}
    assert set(by_file) == {"schedule.yml", "quoted.yaml", "list.yml", "mixed.yml", "noname.yml"}
    assert by_file["schedule.yml"]["has_schedule"] is True
    assert by_file["schedule.yml"]["has_dispatch"] is False
    assert by_file["quoted.yaml"]["has_dispatch"] is True
    assert by_file["list.yml"]["has_dispatch"] is True
    assert by_file["mixed.yml"]["has_dispatch"] is True
    assert by_file["noname.yml"]["name"] == "noname.yml"
    assert workflows.parse_tree(None) == []


def test_parse_tree_dispatch_inputs() -> None:
    yaml_text = """
name: Deploy
on:
  workflow_dispatch:
    inputs:
      ref:
        description: Target tag
        required: true
        default: v1.0
        type: string
      replicas:
        description: Pod count
        default: 3
        type: number
      dry_run:
        description: Dry run
        default: true
        type: boolean
      mode:
        description: Mode
        required: true
        default: canary
        type: choice
        options: [rolling, canary]
      env:
        description: Target environment
        required: true
        type: environment
"""
    parsed = workflows.parse_tree({"entries": [_blob_entry("deploy.yml", yaml_text)]})
    assert len(parsed) == 1
    inputs = {inp["name"]: inp for inp in parsed[0]["inputs"]}
    assert inputs["ref"] == {
        "name": "ref",
        "description": "Target tag",
        "required": True,
        "default": "v1.0",
        "type": "string",
        "options": [],
    }
    assert inputs["replicas"]["type"] == "number"
    assert inputs["replicas"]["default"] == "3"
    assert inputs["dry_run"]["type"] == "boolean"
    assert inputs["dry_run"]["default"] is True
    assert inputs["mode"]["options"] == ["rolling", "canary"]
    assert inputs["env"]["type"] == "environment"


def _make_snapshot(
    repo: str = "owner/repo",
    *,
    branch: str = "main",
    wf_list: list[dict[str, Any]] | None = None,
) -> RepositorySnapshot:
    default_wfs = (
        wf_list
        if wf_list is not None
        else [
            {"file": "deploy.yml", "name": "Deploy", "has_schedule": True, "has_dispatch": True, "inputs": []},
            {"file": "pr-fixes.yml", "name": "PR Fixes", "has_schedule": False, "has_dispatch": True, "inputs": []},
        ]
    )
    return RepositorySnapshot.objects.create(
        repository=repo,
        default_branch=branch,
        workflows=default_wfs,
        fetched_at=timezone.now(),
    )


@pytest.mark.django_db(transaction=True)
def test_load_filters_runs_uses_etags_and_runs_outside_transaction(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    settings.SWACTORY_GITHUB_TOKEN = "ghp_test"
    snapshot = _make_snapshot()
    calls: list[tuple[str, str]] = []

    def fake_get_conditional(path: str, *, etag: str = "") -> github.ConditionalResponse:
        assert not connection.in_atomic_block
        calls.append((path, etag))
        if path.endswith("/actions/workflows?per_page=100"):
            if etag == '"wf-etag"':
                return github.ConditionalResponse(not_modified=True, data=None, etag=etag)
            return github.ConditionalResponse(
                not_modified=False,
                etag='"wf-etag"',
                data={
                    "workflows": [
                        {"id": 11, "path": ".github/workflows/deploy.yml", "state": "disabled_inactivity"},
                        {"id": 12, "path": ".github/workflows/pr-fixes.yml", "state": "active"},
                    ]
                },
            )
        if "/workflows/11/runs" in path:
            if etag == '"runs-11"':
                return github.ConditionalResponse(not_modified=True, data=None, etag=etag)
            runs: list[dict[str, Any]] = [
                # Ignored: wrong event on default branch
                {"event": "push", "head_branch": "main", "status": "completed", "conclusion": "failure"},
                # Ignored: wrong branch
                {
                    "event": "workflow_dispatch",
                    "head_branch": "feature",
                    "status": "completed",
                    "conclusion": "failure",
                },
            ]
            # 25 matching runs -> capped at 20 (1 in_progress, 15 success, 4 failure in first 20)
            runs.append(
                {
                    "event": "workflow_dispatch",
                    "head_branch": "main",
                    "status": "in_progress",
                    "conclusion": None,
                    "html_url": "https://github.com/owner/repo/actions/runs/900",
                    "created_at": "2026-01-01T00:00:00Z",
                }
            )
            runs.extend(
                {
                    "event": "schedule",
                    "head_branch": "main",
                    "status": "completed",
                    "conclusion": "success",
                    "html_url": f"https://github.com/owner/repo/actions/runs/{idx}",
                }
                for idx in range(15)
            )
            runs.extend(
                {
                    "event": "schedule",
                    "head_branch": "main",
                    "status": "completed",
                    "conclusion": "failure",
                    "html_url": f"https://github.com/owner/repo/actions/runs/{100 + idx}",
                }
                for idx in range(9)
            )
            return github.ConditionalResponse(not_modified=False, etag='"runs-11"', data={"workflow_runs": runs})
        if "/workflows/12/runs" in path:
            # Dispatch-only workflow with only PR-branch runs -> no runs on default branch.
            return github.ConditionalResponse(
                not_modified=False,
                etag='"runs-12"',
                data={
                    "workflow_runs": [
                        {
                            "event": "workflow_dispatch",
                            "head_branch": "pr-42",
                            "status": "completed",
                            "conclusion": "success",
                        }
                    ]
                },
            )
        raise AssertionError(f"Unexpected path: {path}")

    monkeypatch.setattr(github, "get_conditional", fake_get_conditional)
    first = workflows.load("Owner/Repo", snapshot)
    assert first.error == ""
    assert first.workflows_meta[".github/workflows/deploy.yml"]["state"] == "disabled_inactivity"
    assert first.runs["deploy.yml"]["total"] == 20
    assert first.runs["deploy.yml"]["counts"] == {"in_progress": 1, "success": 15, "failure": 4}
    assert first.runs["deploy.yml"]["latest"]["label"] == "In progress"
    assert first.runs["deploy.yml"]["latest"]["url"] == "https://github.com/owner/repo/actions/runs/900"
    assert first.runs["pr-fixes.yml"]["latest"] is None
    assert first.runs["pr-fixes.yml"]["total"] == 0
    assert len(calls) == 3

    # Fresh cache returns immediately with no extra API calls.
    workflows.load("owner/repo", snapshot)
    assert len(calls) == 3

    # Expired cache revalidates with ETags (304 Not Modified preserves cached runs).
    RepositoryWorkflows.objects.filter(pk="owner/repo").update(fetched_at=timezone.now() - TTL)
    second = workflows.load("owner/repo", snapshot)
    assert second.runs["deploy.yml"]["counts"] == {"in_progress": 1, "success": 15, "failure": 4}
    assert calls[3][1] == '"wf-etag"'
    assert calls[4][1] == '"runs-11"'

    # Default branch change invalidates stored run ETags.
    snapshot.default_branch = "master"
    snapshot.save()
    RepositoryWorkflows.objects.filter(pk="owner/repo").update(fetched_at=timezone.now() - TTL)
    workflows.load("owner/repo", snapshot)
    assert calls[-2][1] == ""
    assert "branch=master" in calls[-2][0]


def test_load_error_cooldown_and_in_flight_lease(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    settings.SWACTORY_GITHUB_TOKEN = "ghp_test"
    snapshot = _make_snapshot()
    attempts = 0

    def failing(*args: Any, **kwargs: Any) -> github.ConditionalResponse:
        nonlocal attempts
        attempts += 1
        raise github.AccessError("rate limited")

    monkeypatch.setattr(github, "get_conditional", failing)
    failed = workflows.load("owner/repo", snapshot)
    assert failed.error == "rate limited"
    assert attempts == 1
    # Within 1-minute cooldown, no second call is made.
    workflows.load("owner/repo", snapshot)
    assert attempts == 1

    # Active lease skips fetching.
    RepositoryWorkflows.objects.filter(pk="owner/repo").update(
        error="", refreshing_since=timezone.now(), attempted_at=timezone.now() - timedelta(minutes=5)
    )
    assert workflows.load("owner/repo", snapshot).refreshing_since is not None
    assert attempts == 1


def test_dashboard_and_workflows_disclosure_view(
    admin_client: Client, client: Client, user: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    portfolio = Portfolio.objects.create(name="Shop")
    repo = PortfolioRepository.objects.create(portfolio=portfolio, name="owner/repo")
    _make_snapshot()
    now = timezone.now()
    RepositoryWorkflows.objects.create(
        repository="owner/repo",
        fetched_at=now,
        workflows_meta={
            ".github/workflows/deploy.yml": {"id": 11, "state": "disabled_inactivity", "name": "Deploy"},
            ".github/workflows/pr-fixes.yml": {"id": 12, "state": "active", "name": "PR Fixes"},
        },
        runs={
            "deploy.yml": {
                "etag": "",
                "branch": "main",
                "latest": {
                    "status": "completed",
                    "conclusion": "success",
                    "bucket": "passed",
                    "label": "Success",
                    "url": "https://github.com/owner/repo/actions/runs/501",
                    "created_at": now.isoformat(),
                    "event": "schedule",
                },
                "counts": {"success": 18, "failure": 2},
                "total": 20,
            },
            "pr-fixes.yml": {"etag": "", "branch": "main", "latest": None, "counts": {}, "total": 0},
        },
    )

    dash = admin_client.get(reverse("portfolio_dashboard", args=[portfolio.pk])).content.decode()
    assert "2 workflows in owner/repo" in dash

    url = reverse("repository_workflows", args=[portfolio.pk, repo.pk])
    staff_html = admin_client.post(url).content.decode()
    assert "https://github.com/owner/repo/actions/workflows/deploy.yml" in staff_html
    assert "Disabled for inactivity" in staff_html
    assert "https://github.com/owner/repo/actions/runs/501" in staff_html
    assert "18 success" in staff_html
    assert "2 failure" in staff_html
    assert "No runs" in staff_html
    assert "Run workflow" in staff_html

    # Non-staff users see workflow status but cannot see the Run workflow button.
    client.force_login(user)
    user_html = client.post(url).content.decode()
    assert "Deploy" in user_html
    assert "Run workflow" not in user_html


def test_workflow_dispatch_permissions_and_form_flow(
    admin_client: Client, client: Client, user: Any, monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    settings.SWACTORY_GITHUB_TOKEN = "ghp_test"
    portfolio = Portfolio.objects.create(name="Shop")
    repo = PortfolioRepository.objects.create(portfolio=portfolio, name="owner/repo")
    _make_snapshot(
        wf_list=[
            {
                "file": "deploy.yml",
                "name": "Deploy",
                "has_schedule": False,
                "has_dispatch": True,
                "inputs": [
                    {
                        "name": "ref",
                        "description": "Input literally named ref",
                        "required": True,
                        "default": "v1",
                        "type": "string",
                        "options": [],
                    },
                    {
                        "name": "count",
                        "description": "Count",
                        "required": False,
                        "default": "2",
                        "type": "number",
                        "options": [],
                    },
                    {
                        "name": "dry_run",
                        "description": "Dry run",
                        "required": False,
                        "default": True,
                        "type": "boolean",
                        "options": [],
                    },
                    {
                        "name": "mode",
                        "description": "Mode",
                        "required": True,
                        "default": "canary",
                        "type": "choice",
                        "options": ["rolling", "canary"],
                    },
                    {
                        "name": "env",
                        "description": "Env",
                        "required": True,
                        "default": "staging",
                        "type": "environment",
                        "options": [],
                    },
                ],
            },
            {"file": "cron.yml", "name": "Cron only", "has_schedule": True, "has_dispatch": False, "inputs": []},
        ]
    )
    RepositoryWorkflows.objects.create(
        repository="owner/repo",
        fetched_at=timezone.now(),
        workflows_meta={".github/workflows/deploy.yml": {"id": 77, "state": "active", "name": "Deploy"}},
    )

    dispatch_url = reverse("workflow_dispatch", args=[portfolio.pk, repo.pk, "deploy.yml"])
    cron_url = reverse("workflow_dispatch", args=[portfolio.pk, repo.pk, "cron.yml"])

    # Non-staff gets 403.
    client.force_login(user)
    assert client.get(dispatch_url).status_code == 403

    # Non-dispatchable or missing workflow gets 404.
    assert admin_client.get(cron_url).status_code == 404
    assert (
        admin_client.get(reverse("workflow_dispatch", args=[portfolio.pk, repo.pk, "missing.yml"])).status_code == 404
    )

    monkeypatch.setattr(github, "list_environments", lambda r: ["production", "staging"])
    page = admin_client.get(dispatch_url)
    assert page.status_code == 200
    html = page.content.decode()
    assert "production" in html and "staging" in html
    assert "Input literally named ref" in html

    # GitHub refusal is shown on the form.
    def refuse(*args: Any, **kwargs: Any) -> str:
        raise github.AccessError("GitHub answered with HTTP 403: Resource not accessible")

    monkeypatch.setattr(github, "dispatch_workflow", refuse)
    failed_resp = admin_client.post(
        dispatch_url,
        {"ref": "", "input_0": "v2", "input_1": "5", "input_2": "", "input_3": "rolling", "input_4": "production"},
    )
    assert failed_resp.status_code == 200
    assert "Resource not accessible" in failed_resp.content.decode()

    # Successful dispatch posts to GitHub outside a transaction, invalidates cache fetched_at, and redirects.
    dispatched: list[tuple[str, int | str, str, dict[str, str] | None]] = []

    def succeed(repository: str, wf_id: int | str, *, ref: str, inputs: dict[str, str] | None = None) -> str:
        dispatched.append((repository, wf_id, ref, inputs))
        return "https://github.com/owner/repo/actions/runs/12345"

    monkeypatch.setattr(github, "dispatch_workflow", succeed)
    ok_resp = admin_client.post(
        dispatch_url,
        {
            "ref": "release",
            "input_0": "v2",
            "input_1": "5",
            "input_2": "on",
            "input_3": "rolling",
            "input_4": "production",
        },
    )
    assert ok_resp.status_code == 302
    assert ok_resp["Location"] == "https://github.com/owner/repo/actions/runs/12345"
    assert dispatched == [
        (
            "owner/repo",
            77,
            "release",
            {"ref": "v2", "count": "5", "dry_run": "true", "mode": "rolling", "env": "production"},
        )
    ]
    assert RepositoryWorkflows.objects.get(pk="owner/repo").fetched_at is None


def test_load_handles_not_found_and_no_token_and_empty_snapshot(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    # Empty snapshot does not call GitHub.
    monkeypatch.setattr(github, "get_conditional", lambda *a, **kw: pytest.fail("should not call GitHub"))
    empty_cache = workflows.load("owner/empty", None)
    assert empty_cache.fetched_at is not None and empty_cache.runs == {}

    # Missing token records an error.
    settings.SWACTORY_GITHUB_TOKEN = ""
    snapshot = _make_snapshot(repo="owner/notoken")
    no_token_cache = workflows.load("owner/notoken", snapshot)
    assert no_token_cache.error == "GitHub access is not configured."

    # NotFoundError for a single workflow's runs records empty runs without failing the whole repo.
    settings.SWACTORY_GITHUB_TOKEN = "ghp_test"
    snapshot2 = _make_snapshot(repo="owner/partial")

    def fake_get(path: str, *, etag: str = "") -> github.ConditionalResponse:
        if path.endswith("/actions/workflows?per_page=100"):
            return github.ConditionalResponse(not_modified=False, etag="", data={"workflows": []})
        raise github.NotFoundError("not found")

    monkeypatch.setattr(github, "get_conditional", fake_get)
    partial = workflows.load("owner/partial", snapshot2)
    assert partial.error == ""
    assert partial.runs["deploy.yml"]["latest"] is None
    assert workflows.workflow_id_for("owner/partial", "deploy.yml") == "deploy.yml"


def test_workflow_dispatch_environment_error_and_missing_token(
    admin_client: Client, monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    portfolio = Portfolio.objects.create(name="EnvShop")
    repo = PortfolioRepository.objects.create(portfolio=portfolio, name="owner/envrepo")
    _make_snapshot(
        repo="owner/envrepo",
        wf_list=[
            {
                "file": "deploy.yml",
                "name": "Deploy",
                "has_schedule": False,
                "has_dispatch": True,
                "inputs": [
                    {
                        "name": "env",
                        "description": "Env",
                        "required": False,
                        "default": None,
                        "type": "environment",
                        "options": [],
                    }
                ],
            }
        ],
    )
    dispatch_url = reverse("workflow_dispatch", args=[portfolio.pk, repo.pk, "deploy.yml"])

    # No token: GET shows environment load error, POST shows missing token error.
    settings.SWACTORY_GITHUB_TOKEN = ""
    get_resp = admin_client.get(dispatch_url)
    assert "GitHub access is not configured." in get_resp.content.decode()
    post_resp = admin_client.post(dispatch_url, {"ref": "main"})
    assert "GitHub access is not configured." in post_resp.content.decode()

    # Token set, list_environments fails: error is shown on the form.
    settings.SWACTORY_GITHUB_TOKEN = "ghp_test"
    monkeypatch.setattr(github, "list_environments", lambda r: (_ for _ in ()).throw(github.AccessError("env denied")))
    err_resp = admin_client.get(dispatch_url)
    assert "env denied" in err_resp.content.decode()
