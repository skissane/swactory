"""Fetch and cache per-repository GitHub metadata for portfolio dashboards."""

import logging
import re
import tomllib
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from swactory.core import github
from swactory.core.models import RepositorySnapshot

logger = logging.getLogger(__name__)

DEFAULT_TTL = timedelta(minutes=5)
BATCH_SIZE = 12
REFRESH_LOCK_TIMEOUT = timedelta(seconds=60)

_REPOSITORY_RE = re.compile(r"\A([a-z0-9][a-z0-9-]*)/((?!\.{1,2}\Z)[a-z0-9._-]+)\Z")
_REPOUTILS_REQ_RE = re.compile(r"^\s*repoutils(?:\s*\[[^\]]*\])?\s*(?:$|(?=[@;=><~!]))(.*)$", re.IGNORECASE)
_VERSION_SPEC_RE = re.compile(r"(?:>=|==|~=)\s*([0-9A-Za-z._+!-]+)")

_FAILED_CHECK_CONCLUSIONS = frozenset({"FAILURE", "TIMED_OUT", "STARTUP_FAILURE", "ACTION_REQUIRED"})
_FAILED_STATUS_STATES = frozenset({"FAILURE", "ERROR"})
_PENDING_STATUS_STATES = frozenset({"PENDING", "EXPECTED"})

_REPO_FIELDS = """
    isArchived
    defaultBranchRef {
      name
      target {
        ... on Commit {
          oid
          url
          committedDate
          history(first: 0) { totalCount }
          statusCheckRollup {
            state
            contexts(first: 100) {
              totalCount
              nodes {
                __typename
                ... on CheckRun { name status conclusion detailsUrl }
                ... on StatusContext { context state targetUrl }
              }
            }
          }
        }
      }
    }
    openPRs: pullRequests(states: OPEN) { totalCount }
    openIssues: issues(states: OPEN) { totalCount }
    pyproject: object(expression: "HEAD:pyproject.toml") {
      ... on Blob { text byteSize isTruncated }
    }
"""


def _normalize(repositories: Iterable[str]) -> list[str]:
    """Normalize repository names to lower case and deduplicate while preserving order."""
    return list(dict.fromkeys(name.strip().lower() for name in repositories if name.strip()))


def _split_repository(repository: str) -> tuple[str, str] | None:
    """Split a normalized repository name into (owner, name), or None if malformed."""
    match = _REPOSITORY_RE.fullmatch(repository)
    if match is None:
        return None
    return match[1], match[2]


def get_snapshots(repositories: Iterable[str]) -> dict[str, RepositorySnapshot]:
    """Return cached snapshots for the requested repositories, keyed by lower-case owner/name."""
    normalized = _normalize(repositories)
    if not normalized:
        return {}
    return RepositorySnapshot.objects.in_bulk(normalized, field_name="repository")


def stale_repositories(repositories: Iterable[str], *, ttl: timedelta = DEFAULT_TTL) -> list[str]:
    """Return normalized repository names whose snapshots are missing or older than ttl."""
    normalized = _normalize(repositories)
    if not normalized:
        return []
    snapshots = RepositorySnapshot.objects.in_bulk(normalized, field_name="repository")
    return [repo for repo in normalized if repo not in snapshots or snapshots[repo].is_stale(ttl)]


def has_stale_snapshots(repositories: Iterable[str], *, ttl: timedelta = DEFAULT_TTL) -> bool:
    """Return whether any requested repository has a missing or stale snapshot."""
    return bool(stale_repositories(repositories, ttl=ttl))


def _claim_repositories(repositories: list[str], *, force: bool, ttl: timedelta) -> list[str]:
    """Atomically claim repositories for refresh, skipping any with an active in-flight lease."""
    now = timezone.now()
    lock_cutoff = now - REFRESH_LOCK_TIMEOUT
    stale_lock = Q(refreshing_since__isnull=True) | Q(refreshing_since__lte=lock_cutoff)
    claim_filter = stale_lock if force else stale_lock & (Q(fetched_at__isnull=True) | Q(fetched_at__lte=now - ttl))

    claimed: list[str] = []
    with transaction.atomic():
        # INSERT OR IGNORE acquires SQLite's write lock immediately, avoiding read-to-write lock upgrades.
        RepositorySnapshot.objects.bulk_create(
            [RepositorySnapshot(repository=repo) for repo in repositories],
            ignore_conflicts=True,
        )
        for repo in repositories:
            updated = (
                RepositorySnapshot.objects.filter(repository=repo).filter(claim_filter).update(refreshing_since=now)
            )
            if updated:
                claimed.append(repo)
    return claimed


def _build_query(chunk: list[tuple[str, str, str]]) -> tuple[str, dict[str, str], dict[str, str]]:
    """Build a batched GraphQL query using variables for every owner and repository name."""
    var_decls: list[str] = []
    fields: list[str] = []
    variables: dict[str, str] = {}
    alias_to_repo: dict[str, str] = {}
    for index, (repo, owner, name) in enumerate(chunk):
        alias = f"r{index}"
        owner_var = f"o{index}"
        name_var = f"n{index}"
        var_decls.append(f"${owner_var}: String!, ${name_var}: String!")
        fields.append(f"  {alias}: repository(owner: ${owner_var}, name: ${name_var}) {{{_REPO_FIELDS}  }}")
        variables[owner_var] = owner
        variables[name_var] = name
        alias_to_repo[alias] = repo
    query = (
        f"query ({', '.join(var_decls)}) {{\n" + "\n".join(fields) + "\n  rateLimit { limit cost remaining resetAt }\n}"
    )
    return query, variables, alias_to_repo


def _safe_url(value: Any) -> str:
    """Keep only http(s) URLs so untrusted schemes are never stored."""
    if isinstance(value, str) and value.startswith(("https://", "http://")):
        return value[:500]
    return ""


def _parse_datetime(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp into a timezone-aware UTC datetime."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _parse_non_negative_int(value: Any, *, default: int = 0) -> int:
    """Return value as a non-negative int, or default if missing/invalid."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return default
    return value


def _parse_total_count(container: Any, *, default: int = 0) -> int:
    """Extract totalCount from a GraphQL connection object."""
    if not isinstance(container, dict):
        return default
    return _parse_non_negative_int(container.get("totalCount"), default=default)


def _bucket_check_run(status: str, conclusion: str) -> str:
    if status != "COMPLETED":
        return "pending"
    if conclusion == "SUCCESS":
        return "passed"
    if conclusion in _FAILED_CHECK_CONCLUSIONS:
        return "failed"
    return "neutral"


def _bucket_status_context(state: str) -> str:
    if state == "SUCCESS":
        return "passed"
    if state in _FAILED_STATUS_STATES:
        return "failed"
    if state in _PENDING_STATUS_STATES:
        return "pending"
    return "neutral"


def _parse_checks(rollup: Any) -> tuple[str, list[dict[str, str]], int]:
    """Parse statusCheckRollup into (checks_state, normalized_entries, total_count)."""
    if not isinstance(rollup, dict):
        return "", [], 0
    state = str(rollup.get("state") or "")[:20]
    contexts = rollup.get("contexts")
    if not isinstance(contexts, dict):
        return state, [], 0
    total_count = _parse_non_negative_int(contexts.get("totalCount"), default=0)
    nodes = contexts.get("nodes")
    entries: list[dict[str, str]] = []
    if isinstance(nodes, list):
        for ctx in nodes:
            if not isinstance(ctx, dict):
                continue
            typename = ctx.get("__typename")
            if typename == "CheckRun" or (typename is None and "name" in ctx):
                status = str(ctx.get("status") or "")
                conclusion = str(ctx.get("conclusion") or "")
                entries.append(
                    {
                        "name": str(ctx.get("name") or ""),
                        "kind": "check_run",
                        "status": status,
                        "conclusion": conclusion,
                        "bucket": _bucket_check_run(status, conclusion),
                        "url": _safe_url(ctx.get("detailsUrl")),
                    }
                )
            elif typename == "StatusContext" or (typename is None and "context" in ctx):
                ctx_state = str(ctx.get("state") or "")
                entries.append(
                    {
                        "name": str(ctx.get("context") or ""),
                        "kind": "status_context",
                        "status": ctx_state,
                        "conclusion": ctx_state,
                        "bucket": _bucket_status_context(ctx_state),
                        "url": _safe_url(ctx.get("targetUrl")),
                    }
                )
    return state, entries, total_count


def _parse_repoutils(blob: Any) -> tuple[bool, str]:
    """Inspect a pyproject.toml GraphQL Blob for a repoutils dependency group and version."""
    if not isinstance(blob, dict) or blob.get("isTruncated") is True:
        return False, ""
    text = blob.get("text")
    if not isinstance(text, str):
        return False, ""
    try:
        doc = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return False, ""
    groups = doc.get("dependency-groups")
    if not isinstance(groups, dict):
        return False, ""
    group = groups.get("repoutils")
    if not isinstance(group, list) or not group:
        return False, ""
    for item in group:
        if not isinstance(item, str):
            continue
        match = _REPOUTILS_REQ_RE.match(item)
        if match is None:
            continue
        rest = match[1].strip()
        version_match = _VERSION_SPEC_RE.search(rest)
        return True, version_match[1][:100] if version_match else ""
    return True, ""


def _parse_repository_node(node: dict[str, Any]) -> dict[str, Any]:
    """Convert one GraphQL repository object into RepositorySnapshot field values."""
    default_branch = ""
    commit_count = 0
    latest_commit_sha = ""
    latest_commit_url = ""
    latest_commit_at: datetime | None = None
    checks_state = ""
    checks: list[dict[str, str]] = []
    checks_total_count = 0

    branch_ref = node.get("defaultBranchRef")
    if isinstance(branch_ref, dict):
        default_branch = str(branch_ref.get("name") or "")[:255]
        target = branch_ref.get("target")
        if isinstance(target, dict):
            latest_commit_sha = str(target.get("oid") or "")[:40]
            latest_commit_url = _safe_url(target.get("url"))
            latest_commit_at = _parse_datetime(target.get("committedDate"))
            commit_count = _parse_total_count(target.get("history"), default=0)
            checks_state, checks, checks_total_count = _parse_checks(target.get("statusCheckRollup"))

    has_repoutils, repoutils_version = _parse_repoutils(node.get("pyproject"))
    return {
        "is_archived": bool(node.get("isArchived", False)),
        "default_branch": default_branch,
        "commit_count": commit_count,
        "latest_commit_sha": latest_commit_sha,
        "latest_commit_url": latest_commit_url,
        "latest_commit_at": latest_commit_at,
        "checks_state": checks_state,
        "checks": checks,
        "checks_total_count": checks_total_count,
        "open_prs": _parse_total_count(node.get("openPRs"), default=0),
        "open_issues": _parse_total_count(node.get("openIssues"), default=0),
        "has_repoutils": has_repoutils,
        "repoutils_version": repoutils_version,
        "error": "",
    }


def _index_graphql_errors(errors: Any) -> tuple[dict[str, str], list[str]]:
    """Separate per-alias GraphQL errors from top-level errors."""
    alias_errors: dict[str, str] = {}
    top_level: list[str] = []
    if not isinstance(errors, list):
        return alias_errors, top_level
    for err in errors:
        if not isinstance(err, dict):
            continue
        message = str(err.get("message") or "").strip()[:300]
        if not message:
            continue
        path = err.get("path")
        if isinstance(path, list) and path and isinstance(path[0], str):
            alias_errors.setdefault(path[0], message)
        else:
            top_level.append(message)
    return alias_errors, top_level


def _persist_updates(updates: dict[str, dict[str, Any]], errors: dict[str, str]) -> None:
    """Write a chunk's parsed snapshots and per-repo errors in a brief transaction."""
    now = timezone.now()
    with transaction.atomic():
        for repo, fields in updates.items():
            RepositorySnapshot.objects.filter(repository=repo).update(
                **fields,
                fetched_at=now,
                refreshing_since=None,
            )
        for repo, message in errors.items():
            RepositorySnapshot.objects.filter(repository=repo).update(
                error=message,
                fetched_at=now,
                refreshing_since=None,
            )


def _fetch_chunk(chunk: list[tuple[str, str, str]]) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """Query GitHub GraphQL for one chunk of repositories and parse the response."""
    query, variables, alias_to_repo = _build_query(chunk)
    response = github.graphql(query, variables)
    alias_errors, top_level_errors = _index_graphql_errors(response.get("errors"))
    data = response.get("data")
    if not isinstance(data, dict):
        message = "; ".join(top_level_errors)[:300] or "GitHub returned an invalid GraphQL response."
        return {}, dict.fromkeys(alias_to_repo.values(), message)

    if isinstance(rate_limit := data.get("rateLimit"), dict):
        logger.debug(
            "GitHub GraphQL rate limit: cost=%s remaining=%s/%s resetAt=%s",
            rate_limit.get("cost"),
            rate_limit.get("remaining"),
            rate_limit.get("limit"),
            rate_limit.get("resetAt"),
        )

    updates: dict[str, dict[str, Any]] = {}
    errors: dict[str, str] = {}
    for alias, repo in alias_to_repo.items():
        node = data.get(alias)
        if isinstance(node, dict):
            updates[repo] = _parse_repository_node(node)
        else:
            errors[repo] = alias_errors.get(alias) or "Repository not found or inaccessible."
    return updates, errors


def refresh_snapshots(
    repositories: Iterable[str], *, force: bool = False, ttl: timedelta = DEFAULT_TTL
) -> dict[str, RepositorySnapshot]:
    """Refresh stale (or all, when force=True) repository snapshots and return the latest cache.

    Never holds a database transaction open while calling GitHub, and deduplicates
    concurrent refreshes across threads and worker processes.
    """
    normalized = _normalize(repositories)
    if not normalized:
        return {}
    if not github.token():
        return get_snapshots(normalized)

    candidates = normalized if force else stale_repositories(normalized, ttl=ttl)
    if not candidates:
        return get_snapshots(normalized)

    claimed = _claim_repositories(candidates, force=force, ttl=ttl)
    if not claimed:
        return get_snapshots(normalized)

    pending = set(claimed)
    try:
        valid: list[tuple[str, str, str]] = []
        malformed_errors: dict[str, str] = {}
        for repo in claimed:
            parts = _split_repository(repo)
            if parts is None:
                malformed_errors[repo] = f"Invalid repository name: {repo}"
            else:
                valid.append((repo, parts[0], parts[1]))

        if malformed_errors:
            _persist_updates({}, malformed_errors)
            pending.difference_update(malformed_errors)

        for start in range(0, len(valid), BATCH_SIZE):
            chunk = valid[start : start + BATCH_SIZE]
            try:
                updates, chunk_errors = _fetch_chunk(chunk)
            except github.AccessError as exc:
                remaining = [repo for repo, _, _ in valid[start:]]
                _persist_updates({}, dict.fromkeys(remaining, str(exc)))
                pending.difference_update(remaining)
                break
            _persist_updates(updates, chunk_errors)
            pending.difference_update(updates)
            pending.difference_update(chunk_errors)
    finally:
        if pending:
            RepositorySnapshot.objects.filter(repository__in=pending).update(refreshing_since=None)

    return get_snapshots(normalized)
