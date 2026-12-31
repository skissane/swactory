"""Fetch and cache per-repository GitHub metadata for portfolio dashboards."""

import logging
import re
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlencode

from django.db import transaction
from django.db.models import Count, Q
from django.urls import reverse
from django.utils import timezone

from swactory.core import github, jobs, workflows
from swactory.core.models import CheckCounts, Job, RepositorySnapshot

logger = logging.getLogger(__name__)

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
    workflows: object(expression: "HEAD:.github/workflows") {
      ... on Tree {
        entries {
          name
          type
          object {
            ... on Blob { text byteSize isTruncated }
          }
        }
      }
    }
"""


def _normalize(repositories: Iterable[str]) -> list[str]:
    """Normalize repository names to lower case and deduplicate while preserving order."""
    return list(dict.fromkeys(name.strip().lower() for name in repositories if name.strip()))


def split_repository(repository: str) -> tuple[str, str] | None:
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


def stale_repositories(repositories: Iterable[str], *, ttl: timedelta) -> list[str]:
    """Return normalized repository names whose snapshots are missing or older than ttl."""
    normalized = _normalize(repositories)
    if not normalized:
        return []
    snapshots = RepositorySnapshot.objects.in_bulk(normalized, field_name="repository")
    return [repo for repo in normalized if repo not in snapshots or snapshots[repo].is_stale(ttl)]


def has_stale_snapshots(repositories: Iterable[str], *, ttl: timedelta) -> bool:
    """Return whether any requested repository has a missing or stale snapshot."""
    return bool(stale_repositories(repositories, ttl=ttl))


def _claim_repositories(repositories: list[str], *, force: bool, ttl: timedelta) -> tuple[list[str], datetime]:
    """Atomically claim repositories for refresh, skipping any with an active in-flight lease.

    Returns the claimed repositories and the lease, the time written to their refreshing_since,
    which later writes must match so that they never touch rows another refresh has reclaimed.
    """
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
    return claimed, now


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
        fields.append(
            f"  {alias}: repository(owner: ${owner_var}, name: ${name_var}, followRenames: false) {{{_REPO_FIELDS}  }}"
        )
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


def _parse_check(ctx: dict[str, Any]) -> dict[str, str]:
    """Normalize one CheckRun or StatusContext from a statusCheckRollup."""
    if ctx["__typename"] == "CheckRun":
        status = str(ctx.get("status") or "")
        conclusion = str(ctx.get("conclusion") or "")
        return {
            "name": str(ctx.get("name") or ""),
            "kind": "check_run",
            "status": status,
            "conclusion": conclusion,
            "bucket": _bucket_check_run(status, conclusion),
            "url": _safe_url(ctx.get("detailsUrl")),
        }
    state = str(ctx.get("state") or "")
    return {
        "name": str(ctx.get("context") or ""),
        "kind": "status_context",
        "status": state,
        "conclusion": state,
        "bucket": _bucket_status_context(state),
        "url": _safe_url(ctx.get("targetUrl")),
    }


def _parse_checks(rollup: dict[str, Any] | None) -> tuple[str, list[dict[str, str]], int]:
    """Parse statusCheckRollup into (checks_state, normalized_entries, total_count)."""
    if rollup is None:
        return "", [], 0
    contexts = rollup["contexts"]
    entries = [_parse_check(ctx) for ctx in contexts["nodes"]]
    return str(rollup.get("state") or "")[:20], entries, int(contexts["totalCount"])


def _parse_repoutils(blob: dict[str, Any] | None) -> tuple[bool, str]:
    """Inspect a pyproject.toml GraphQL Blob for a repoutils dependency group and version."""
    if blob is None or blob.get("isTruncated") is True:
        return False, ""
    text = blob.get("text")
    if not isinstance(text, str):
        return False, ""
    try:
        doc = tomllib.loads(text)
    # TOMLDecodeError is a ValueError, as is an integer over Python's digit limit, and deep nesting recurses.
    except ValueError, RecursionError:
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

    # An empty repository has no default branch; a branch's target is always a Commit.
    branch_ref = node["defaultBranchRef"]
    if branch_ref is not None:
        default_branch = str(branch_ref["name"])[:255]
        target = branch_ref["target"]
        latest_commit_sha = str(target["oid"])[:40]
        latest_commit_url = _safe_url(target["url"])
        latest_commit_at = datetime.fromisoformat(target["committedDate"])
        commit_count = int(target["history"]["totalCount"])
        checks_state, checks, checks_total_count = _parse_checks(target["statusCheckRollup"])

    has_repoutils, repoutils_version = _parse_repoutils(node["pyproject"])
    return {
        "is_archived": bool(node["isArchived"]),
        "default_branch": default_branch,
        "commit_count": commit_count,
        "latest_commit_sha": latest_commit_sha,
        "latest_commit_url": latest_commit_url,
        "latest_commit_at": latest_commit_at,
        "checks_state": checks_state,
        "checks": checks,
        "checks_total_count": checks_total_count,
        "open_prs": int(node["openPRs"]["totalCount"]),
        "open_issues": int(node["openIssues"]["totalCount"]),
        "workflows": workflows.parse_tree(node.get("workflows")),
        "has_repoutils": has_repoutils,
        "repoutils_version": repoutils_version,
        "error": "",
    }


def _index_graphql_errors(errors: list[dict[str, Any]]) -> tuple[dict[str, str], list[str]]:
    """Separate per-alias GraphQL errors, whose path starts with the alias, from top-level errors."""
    alias_errors: dict[str, str] = {}
    top_level: list[str] = []
    for err in errors:
        message = str(err.get("message") or "GitHub returned an error.").strip()[:300]
        path = err.get("path")
        if path:
            alias_errors.setdefault(str(path[0]), message)
        else:
            top_level.append(message)
    return alias_errors, top_level


def _persist_updates(updates: dict[str, dict[str, Any]], errors: dict[str, str], *, lease: datetime) -> None:
    """Write a chunk's parsed snapshots and per-repo errors, but only to rows that still hold our lease.

    A refresh that outlives REFRESH_LOCK_TIMEOUT may have had its rows reclaimed by another
    refresh, whose newer results it must not overwrite.
    """
    now = timezone.now()
    with transaction.atomic():
        for repo, fields in updates.items():
            RepositorySnapshot.objects.filter(repository=repo, refreshing_since=lease).update(
                **fields,
                fetched_at=now,
                refreshing_since=None,
            )
        for repo, message in errors.items():
            RepositorySnapshot.objects.filter(repository=repo, refreshing_since=lease).update(
                error=message,
                fetched_at=now,
                refreshing_since=None,
            )


def _fetch_chunk(chunk: list[tuple[str, str, str]]) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """Query GitHub GraphQL for one chunk of repositories and parse the response."""
    query, variables, alias_to_repo = _build_query(chunk)
    response = github.graphql(query, variables)
    alias_errors, top_level_errors = _index_graphql_errors(response.get("errors") or [])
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
        # An error under a returned repository (such as an unreadable field) leaves that field null,
        # so keep the previous snapshot rather than overwrite it with partial data.
        if alias in alias_errors or not isinstance(node, dict):
            errors[repo] = alias_errors.get(alias) or "Repository not found or inaccessible."
        else:
            updates[repo] = _parse_repository_node(node)
    return updates, errors


def _refresh_chunk(chunk: list[str], *, force: bool, ttl: timedelta, error: str | None = None) -> None:
    """Claim one chunk, fetch what was claimed and write it under the claim's lease.

    With error, record it for the claimed repositories instead of calling GitHub.
    """
    claimed, lease = _claim_repositories(chunk, force=force, ttl=ttl)
    if not claimed:
        return
    pending = set(claimed)
    try:
        errors: dict[str, str] = {}
        valid: list[tuple[str, str, str]] = []
        for repo in claimed:
            parts = split_repository(repo)
            if error is not None:
                errors[repo] = error
            elif parts is None:
                errors[repo] = f"Invalid repository name: {repo}"
            else:
                valid.append((repo, parts[0], parts[1]))
        updates: dict[str, dict[str, Any]] = {}
        if valid:
            updates, fetch_errors = _fetch_chunk(valid)
            errors |= fetch_errors
        _persist_updates(updates, errors, lease=lease)
        pending.clear()
    finally:
        if pending:
            RepositorySnapshot.objects.filter(repository__in=pending, refreshing_since=lease).update(
                refreshing_since=None
            )


def refresh_snapshots(
    repositories: Iterable[str], *, force: bool = False, ttl: timedelta
) -> dict[str, RepositorySnapshot]:
    """Refresh stale (or all, when force=True) repository snapshots and return the latest cache.

    Never holds a database transaction open while calling GitHub, and deduplicates
    concurrent refreshes across threads and worker processes.
    Each batch is claimed just before it's fetched, so no lease has to outlast more than one call.
    """
    normalized = _normalize(repositories)
    if not normalized:
        return {}
    if not github.token():
        return get_snapshots(normalized)

    candidates = normalized if force else stale_repositories(normalized, ttl=ttl)
    for start in range(0, len(candidates), BATCH_SIZE):
        try:
            _refresh_chunk(candidates[start : start + BATCH_SIZE], force=force, ttl=ttl)
        except github.AccessError as exc:
            # Don't compound timeouts or refusals: record the error for the rest without calling GitHub.
            _refresh_chunk(candidates[start:], force=force, ttl=ttl, error=str(exc))
            break
    return get_snapshots(normalized)


@dataclass(frozen=True)
class JobCounts:
    """Live Swactory job counts for one repository."""

    running: int = 0
    queued: int = 0
    lost: int = 0
    succeeded: int = 0
    failed: int = 0

    @property
    def total(self) -> int:
        return self.running + self.queued + self.lost + self.succeeded + self.failed


@dataclass(frozen=True)
class CheckEntry:
    """One normalized commit check ready for template rendering."""

    name: str
    status: str
    conclusion: str
    bucket: str
    url: str


@dataclass(frozen=True)
class RepositoryRow:
    """View-ready data for one repository on a portfolio dashboard."""

    name: str
    github_url: str
    pulls_url: str
    issues_url: str
    actions_url: str
    workflow_count: int | None
    snapshot: RepositorySnapshot | None
    commit_url: str
    commit_sha_short: str
    check_counts: CheckCounts
    checks: list[CheckEntry]
    checks_truncated: bool
    job_counts: JobCounts
    jobs_url: str
    running_jobs_url: str
    queued_jobs_url: str
    lost_jobs_url: str
    succeeded_jobs_url: str
    failed_jobs_url: str


def _https_url(value: Any) -> str:
    """Return value if it is an https:// URL, otherwise empty string."""
    if isinstance(value, str) and value.startswith("https://"):
        return value
    return ""


CHECK_BUCKETS = frozenset({"passed", "failed", "pending", "neutral"})


def _bucket(value: Any) -> str:
    """Return value if it is a known check bucket, so that nothing else reaches a class name."""
    return value if value in CHECK_BUCKETS else "neutral"


def _build_check_entries(snapshot: RepositorySnapshot) -> list[CheckEntry]:
    """Convert a snapshot's stored checks JSON into validated CheckEntry objects."""
    return [
        CheckEntry(
            name=str(raw.get("name") or ""),
            status=str(raw.get("status") or ""),
            conclusion=str(raw.get("conclusion") or ""),
            bucket=_bucket(raw.get("bucket")),
            url=_https_url(raw.get("url")),
        )
        for raw in snapshot.checks
    ]


def _filtered_jobs_url(base_url: str, repository: str, *statuses: str) -> str:
    """Build a Jobs list URL filtered by repository and optional statuses."""
    params: list[tuple[str, str]] = [("repository", repository)]
    params.extend(("status", status) for status in statuses)
    return f"{base_url}?{urlencode(params)}"


def get_job_counts(repositories: Iterable[str], *, window: timedelta) -> dict[str, JobCounts]:
    """Aggregate live Swactory job counts for the given repositories in a single query."""
    normalized = _normalize(repositories)
    if not normalized:
        return {}
    jobs.expire_leases()
    cutoff = timezone.now() - window
    rows = (
        Job.objects.filter(repository__in=normalized)
        .values("repository")
        .annotate(
            running=Count("id", filter=Q(status__in=[Job.Status.RUNNING, Job.Status.CANCELLING])),
            queued=Count("id", filter=Q(status=Job.Status.QUEUED)),
            lost=Count("id", filter=Q(status=Job.Status.LOST)),
            succeeded=Count("id", filter=Q(status=Job.Status.SUCCEEDED, finished_at__gte=cutoff)),
            failed=Count("id", filter=Q(status=Job.Status.FAILED, finished_at__gte=cutoff)),
        )
    )
    return {
        row["repository"]: JobCounts(
            running=row["running"],
            queued=row["queued"],
            lost=row["lost"],
            succeeded=row["succeeded"],
            failed=row["failed"],
        )
        for row in rows
    }


def build_portfolio_rows(
    repo_names: list[str],
    snapshots: dict[str, RepositorySnapshot],
    job_counts: dict[str, JobCounts],
) -> tuple[list[RepositoryRow], datetime | None]:
    """Assemble view-ready rows for a portfolio and the most recent snapshot timestamp."""
    jobs_base = reverse("index")
    rows: list[RepositoryRow] = []
    last_refreshed: datetime | None = None
    for name in repo_names:
        key = name.strip().lower()
        snapshot = snapshots.get(key)
        if (
            snapshot is not None
            and snapshot.fetched_at is not None
            and (last_refreshed is None or snapshot.fetched_at > last_refreshed)
        ):
            last_refreshed = snapshot.fetched_at
        checks = _build_check_entries(snapshot) if snapshot is not None else []
        check_counts = snapshot.check_counts if snapshot is not None else CheckCounts()
        checks_truncated = snapshot is not None and snapshot.checks_total_count > len(checks)
        commit_url = _https_url(snapshot.latest_commit_url) if snapshot is not None else ""
        commit_sha_short = snapshot.latest_commit_sha[:7] if snapshot is not None else ""
        counts = job_counts.get(key, JobCounts())
        github_url = f"https://github.com/{key}"
        workflow_count = len(snapshot.workflows) if snapshot is not None and snapshot.fetched_at is not None else None
        rows.append(
            RepositoryRow(
                name=key,
                github_url=github_url,
                pulls_url=f"{github_url}/pulls",
                issues_url=f"{github_url}/issues",
                actions_url=f"{github_url}/actions",
                workflow_count=workflow_count,
                snapshot=snapshot,
                commit_url=commit_url,
                commit_sha_short=commit_sha_short,
                check_counts=check_counts,
                checks=checks,
                checks_truncated=checks_truncated,
                job_counts=counts,
                jobs_url=_filtered_jobs_url(jobs_base, key),
                running_jobs_url=_filtered_jobs_url(jobs_base, key, Job.Status.RUNNING, Job.Status.CANCELLING),
                queued_jobs_url=_filtered_jobs_url(jobs_base, key, Job.Status.QUEUED),
                lost_jobs_url=_filtered_jobs_url(jobs_base, key, Job.Status.LOST),
                succeeded_jobs_url=_filtered_jobs_url(jobs_base, key, Job.Status.SUCCEEDED),
                failed_jobs_url=_filtered_jobs_url(jobs_base, key, Job.Status.FAILED),
            )
        )
    return rows, last_refreshed
