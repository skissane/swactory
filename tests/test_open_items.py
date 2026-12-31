"""The open pull requests and issues that a dashboard disclosure shows, a page at a time."""

from datetime import timedelta
from typing import Any

import pytest
from django.db import connection
from django.utils import timezone
from pytest_django import Settings

from swactory.core import github, open_items
from swactory.core.models import RepositoryOpenItems

pytestmark = pytest.mark.django_db

TTL = timedelta(minutes=15)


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


def _connection(numbers: list[int], cursor: str | None) -> dict[str, Any]:
    nodes = [{"number": n, "title": str(n), "updatedAt": "today"} for n in numbers]
    return {"totalCount": 9, "nodes": nodes, "pageInfo": {"hasNextPage": cursor is not None, "endCursor": cursor}}


def test_failed_page_keeps_fresh_pages(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    settings.SWACTORY_GITHUB_TOKEN = "test"
    calls: list[str | None] = []
    answers: list[Any] = [
        {"issues": _connection([1], "a"), "pullRequests": _connection([], None)},
        {"issues": _connection([2], "b")},
        github.AccessError("rate limit"),
        {"issues": _connection([3], None)},
    ]

    def fetch(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        calls.append(variables["cursor"])
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return {"data": {"repository": answer}}

    def numbers(cache: RepositoryOpenItems) -> list[int]:
        return [item["number"] for item in cache.pages["issues"]["items"]]

    def cool_down() -> None:
        RepositoryOpenItems.objects.update(attempted_at=timezone.now() - timedelta(minutes=2))

    monkeypatch.setattr(github, "graphql", fetch)
    first = open_items.load("owner/repo")
    second = open_items.load("owner/repo", "issues", first.pages["issues"]["version"])
    version = second.pages["issues"]["version"]
    failed = open_items.load("owner/repo", "issues", version)
    assert failed.pages["issues"]["error"] == "rate limit" and not failed.error
    assert numbers(failed) == [1, 2] and failed.pages["issues"]["version"] == version
    # The failed page waits out the cooldown before it's tried again.
    assert open_items.load("owner/repo", "issues", version).pages == failed.pages
    cool_down()
    # Reopening the disclosure, here or in another portfolio, serves the fresh pages as they are.
    assert open_items.load("owner/repo").pages == failed.pages
    assert calls == [None, "a", "b"]
    retried = open_items.load("owner/repo", "issues", version)
    assert calls == [None, "a", "b", "b"]
    assert numbers(retried) == [1, 2, 3] and "error" not in retried.pages["issues"]


@pytest.mark.parametrize(
    "issues",
    [
        {"nodes": [{"number": 0, "title": "zero", "updatedAt": "today"}]},
        {"nodes": [{"number": True, "title": "bool", "updatedAt": "today"}]},
        {"nodes": [{"number": 1, "title": None, "updatedAt": "today"}]},
        {"pageInfo": {"hasNextPage": "yes"}},
        {"nodes": {}},
        {"totalCount": -1},
        {"totalCount": "9"},
        {"pageInfo": {"hasNextPage": True, "endCursor": None}},
        {"pageInfo": {"hasNextPage": True, "endCursor": ""}},
    ],
)
def test_malformed_open_items(issues: dict[str, Any], monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    settings.SWACTORY_GITHUB_TOKEN = "test"
    data = {"issues": {**_connection([1], None), **issues}, "pullRequests": _connection([], None)}
    monkeypatch.setattr(github, "graphql", lambda *args: {"data": {"repository": data}})
    cache = open_items.load("owner/repo")
    assert cache.error == "Incomplete response from GitHub." and not cache.fetched_at


def test_repeated_cursor_is_malformed(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    settings.SWACTORY_GITHUB_TOKEN = "test"
    answers = [
        {"issues": _connection([1], "a"), "pullRequests": _connection([], None)},
        {"issues": _connection([2], "a")},
    ]
    monkeypatch.setattr(github, "graphql", lambda *args: {"data": {"repository": answers.pop(0)}})
    first = open_items.load("owner/repo")
    failed = open_items.load("owner/repo", "issues", first.pages["issues"]["version"])
    assert failed.pages["issues"]["error"] == "Incomplete response from GitHub."


def test_invalid_repository_name(settings: Settings) -> None:
    settings.SWACTORY_GITHUB_TOKEN = "test"
    assert open_items.load("not a repository").error == "Invalid repository name."


def test_lost_claim_returns_the_winner(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    settings.SWACTORY_GITHUB_TOKEN = "test"
    monkeypatch.setattr(github, "graphql", lambda *args: pytest.fail("the loser asked GitHub"))
    get_or_create = RepositoryOpenItems.objects.get_or_create

    def read_then_lose(**kwargs: Any) -> tuple[RepositoryOpenItems, bool]:
        result = get_or_create(**kwargs)
        RepositoryOpenItems.objects.update(attempted_at=timezone.now(), refreshing_since=timezone.now())
        return result

    monkeypatch.setattr(RepositoryOpenItems.objects, "get_or_create", read_then_lose)
    assert open_items.load("owner/repo").refreshing_since
