"""Lazy, paginated GitHub data for a single dashboard disclosure."""

from datetime import timedelta
from typing import Any

from django.urls import reverse
from django.utils import timezone

from swactory.core import github
from swactory.core.dashboard import REFRESH_LOCK_TIMEOUT, split_repository
from swactory.core.models import DashboardSettings, Job, RepositoryOpenItems

SECTIONS = {"pullRequests": "Open pull requests", "issues": "Open issues"}
_PR_FIELDS = "isDraft commits(last: 1) { nodes { commit { statusCheckRollup { state } } } }"


def _query(section: str) -> str:
    fields = [
        f"""
        {key}(first: 20, after: $cursor, states: [OPEN], orderBy: {{field: UPDATED_AT, direction: DESC}}) {{
            totalCount pageInfo {{ hasNextPage endCursor }}
            nodes {{
                number title updatedAt labels(first: 8) {{ nodes {{ name }} }}
                {_PR_FIELDS if key == "pullRequests" else ""}
            }}
        }}"""
        for key in ([section] if section else SECTIONS)
    ]
    return (
        """
    query($owner: String!, $name: String!, $cursor: String) {
        repository(owner: $owner, name: $name) {
    """
        + "".join(fields)
        + " } }"
    )


def _item(node: dict[str, Any], *, pull: bool) -> dict[str, Any]:
    number = node["number"]
    if type(number) is not int or number <= 0 or not isinstance(node["title"], str):
        raise ValueError
    item = {
        "number": number,
        "title": node["title"],
        "updated": node["updatedAt"],
        "labels": [label["name"] for label in (node.get("labels") or {}).get("nodes", []) if label],
    }
    if pull:
        item["draft"] = node["isDraft"]
        commits = (node.get("commits") or {}).get("nodes")
        rollup = commits[-1]["commit"].get("statusCheckRollup") if commits else None
        item["checks"] = rollup["state"] if rollup else ""
    return item


def _page(connection: dict[str, Any], previous: dict[str, Any], *, pull: bool) -> dict[str, Any]:
    info = connection["pageInfo"]
    if not isinstance(info["hasNextPage"], bool) or not isinstance(connection["nodes"], list):
        raise ValueError
    if type(connection["totalCount"]) is not int or connection["totalCount"] < 0:
        raise ValueError
    cursor = info["endCursor"] if info["hasNextPage"] else None
    if info["hasNextPage"] and (not isinstance(cursor, str) or not cursor or cursor == previous.get("cursor")):
        raise ValueError
    items = {item["number"]: item for item in previous.get("items", [])}
    for node in connection["nodes"]:
        item = _item(node, pull=pull)
        items[item["number"]] = item
    return {"items": list(items.values()), "total": connection["totalCount"], "cursor": cursor}


def _fetch(cache: RepositoryOpenItems, section: str, version: str) -> dict[str, Any]:
    parts = split_repository(cache.repository)
    if not parts:
        raise github.AccessError("Invalid repository name.")
    if not github.token():
        raise github.AccessError("GitHub access is not configured.")
    pages = cache.pages.copy() if section else {}
    cursor = pages[section]["cursor"] if section else None
    result = github.graphql(_query(section), {"owner": parts[0], "name": parts[1], "cursor": cursor})
    if result.get("errors"):
        raise github.AccessError(result["errors"][0]["message"] or "GitHub returned an error.")
    repository = result["data"]["repository"]
    if repository is None:
        raise github.AccessError("Repository unavailable.")
    for key in [section] if section else SECTIONS:
        pages[key] = _page(repository[key], pages.get(key, {}), pull=key == "pullRequests")
        pages[key]["version"] = version
    return pages


def load(name: str, section: str = "", version: str = "") -> RepositoryOpenItems:
    """Claim just one request per cache version, including retries and next pages."""
    ttl = DashboardSettings.load().cache_ttl
    cache, _ = RepositoryOpenItems.objects.get_or_create(repository=name.strip().lower())
    now = timezone.now()
    if cache.refreshing_since and cache.refreshing_since > now - REFRESH_LOCK_TIMEOUT:
        return cache
    page = cache.pages.get(section) if section else None
    failed = cache.error or (page or {}).get("error")
    if failed and cache.attempted_at and cache.attempted_at > now - timedelta(minutes=1):
        return cache
    if cache.fetched_at and cache.fetched_at > now - ttl and not cache.refreshing_since:
        # A failed next page is kept on its page, so fresh pages are served and the page can be retried.
        if not section and not cache.error:
            return cache
        if section and (not page or not page["cursor"] or page["version"] != version):
            return cache
    else:
        section = ""

    # Compare both timestamps so a completed refresh between read and claim also wins.
    rows = RepositoryOpenItems.objects.filter(pk=cache.pk)
    if not rows.filter(attempted_at=cache.attempted_at, refreshing_since=cache.refreshing_since).update(
        attempted_at=now, refreshing_since=now
    ):
        return rows.get()
    updates: dict[str, Any] = {"refreshing_since": None, "error": ""}
    error = ""
    try:
        updates["pages"] = _fetch(cache, section, now.isoformat())
        if not section:
            updates["fetched_at"] = timezone.now()
    except github.AccessError as exc:
        error = str(exc)
    except KeyError, TypeError, ValueError, IndexError, AttributeError:
        error = "Incomplete response from GitHub."
    if error and section:
        del updates["error"]
        updates["pages"] = {**cache.pages, section: {**cache.pages[section], "error": error}}
    elif error:
        updates["error"] = error
    rows.filter(refreshing_since=now).update(**updates)
    return rows.get()


def sections(cache: RepositoryOpenItems) -> list[dict[str, Any]]:
    """Add canonical links and editable job actions to the cached pages."""
    result = []
    for key, title in SECTIONS.items():
        page = cache.pages[key]
        pull = key == "pullRequests"
        commands = (
            [(Job.Command.REVIEW_PR, "Review PR")]
            if pull
            else [(Job.Command.PLAN_ISSUE, "Plan issue"), (Job.Command.IMPLEMENT_ISSUE, "Implement issue")]
        )
        items = []
        for item in page["items"]:
            url = f"https://github.com/{cache.repository}/{'pull' if pull else 'issues'}/{item['number']}"
            actions = [
                (label, reverse("new_job", query={"command": command, "url": url})) for command, label in commands
            ]
            items.append({**item, "url": url, "actions": actions})
        github_url = f"https://github.com/{cache.repository}/{'pulls' if pull else 'issues'}"
        result.append({**page, "key": key, "title": title, "pull": pull, "items": items, "github_url": github_url})
    return result
