"""Parse GitHub Actions workflows, cache recent default-branch runs, and build view data."""

import re
from collections import Counter
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from urllib.parse import quote

import yaml
from django.db.models import F
from django.urls import reverse
from django.utils import timezone

from swactory.core import github
from swactory.core.models import DashboardSettings, RepositorySnapshot, RepositoryWorkflows

REFRESH_LOCK_TIMEOUT = timedelta(seconds=60)
MAX_RECENT_RUNS = 20
RUN_EVENTS = frozenset({"schedule", "workflow_dispatch"})

_REPOSITORY_RE = re.compile(r"\A([a-z0-9][a-z0-9-]*)/((?!\.{1,2}\Z)[a-z0-9._-]+)\Z")
_WORKFLOW_FILE_RE = re.compile(r"\A[A-Za-z0-9._-]+\.(?:ya?ml)\Z")
_INPUT_TYPES = frozenset({"string", "number", "boolean", "choice", "environment"})
_BUCKETS = frozenset({"passed", "failed", "pending", "neutral"})
_FAILED_CONCLUSIONS = frozenset({"failure", "timed_out", "startup_failure", "action_required"})
_PENDING_STATUSES = frozenset({"queued", "in_progress", "waiting", "requested", "pending"})

_STATE_DISPLAY: dict[str, tuple[str, str]] = {
    "active": ("Active", ""),
    "disabled_inactivity": ("Disabled for inactivity", "badge-warn"),
    "disabled_manually": ("Disabled manually", "badge-archived"),
    "disabled_fork": ("Disabled (fork)", "badge-archived"),
    "deleted": ("Deleted", "badge-archived"),
    "unknown": ("Unknown", "badge-archived"),
}

_COUNT_ORDER = (
    "success",
    "failure",
    "timed_out",
    "startup_failure",
    "action_required",
    "cancelled",
    "skipped",
    "neutral",
    "in_progress",
    "queued",
    "waiting",
)


@dataclass(frozen=True)
class RunSummary:
    """Latest matching run for a workflow."""

    label: str
    bucket: str
    url: str
    created_at: str
    event: str


@dataclass(frozen=True)
class ConclusionCount:
    """One conclusion bucket count over recent workflow runs."""

    label: str
    count: int
    bucket: str


@dataclass(frozen=True)
class WorkflowEntry:
    """View-ready data for one repository-level workflow."""

    file: str
    name: str
    actions_url: str
    state: str
    state_label: str
    state_badge: str
    has_schedule: bool
    has_dispatch: bool
    latest: RunSummary | None
    counts: list[ConclusionCount]
    total_runs: int
    dispatch_url: str


def _scalar(value: Any) -> str | None:
    """Return a YAML scalar as text, or None for anything else.

    Only scalars are turned into text, as a few YAML anchors can make a list or mapping exponentially long.
    """
    return str(value) if isinstance(value, str | int | float | bool) else None


def _parse_inputs(raw_inputs: Any) -> list[dict[str, Any]]:
    """Normalize workflow_dispatch.inputs into a JSON-serializable list."""
    if not isinstance(raw_inputs, dict):
        return []
    parsed: list[dict[str, Any]] = []
    for raw_name, raw_spec in raw_inputs.items():
        if not isinstance(raw_name, str) or not raw_name.strip():
            continue
        spec = raw_spec if isinstance(raw_spec, dict) else {}
        raw_type = spec.get("type")
        input_type = raw_type if isinstance(raw_type, str) and raw_type in _INPUT_TYPES else "string"
        description = (_scalar(spec.get("description")) or "").strip()[:300]
        required = spec.get("required") is True
        raw_default = spec.get("default")
        default: str | bool | None
        if input_type == "boolean":
            if isinstance(raw_default, bool):
                default = raw_default
            elif isinstance(raw_default, str):
                default = raw_default.strip().lower() == "true"
            else:
                default = False
        else:
            default = _scalar(raw_default)
        options: list[str] = []
        if input_type == "choice" and isinstance(spec.get("options"), list):
            options = [opt for raw_opt in spec["options"] if (opt := _scalar(raw_opt)) is not None]
        parsed.append(
            {
                "name": raw_name,
                "description": description,
                "required": required,
                "default": default,
                "type": input_type,
                "options": options,
            }
        )
    return parsed


def _parse_triggers(raw_on: Any) -> tuple[bool, bool, list[dict[str, Any]]]:
    """Return (has_schedule, has_dispatch, dispatch_inputs) from a workflow's `on` section."""
    if isinstance(raw_on, str):
        return raw_on == "schedule", raw_on == "workflow_dispatch", []
    if isinstance(raw_on, list):
        return "schedule" in raw_on, "workflow_dispatch" in raw_on, []
    if isinstance(raw_on, dict):
        has_schedule = "schedule" in raw_on
        has_dispatch = "workflow_dispatch" in raw_on
        inputs: list[dict[str, Any]] = []
        if has_dispatch:
            dispatch_cfg = raw_on["workflow_dispatch"]
            if isinstance(dispatch_cfg, dict):
                inputs = _parse_inputs(dispatch_cfg.get("inputs"))
        return has_schedule, has_dispatch, inputs
    return False, False, []


def parse_tree(tree: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Parse a GraphQL Tree of `.github/workflows` into repository-level workflow definitions."""
    if not isinstance(tree, dict):
        return []
    entries = tree.get("entries")
    if not isinstance(entries, list):
        return []
    workflows: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("type") != "blob":
            continue
        file_name = entry.get("name")
        if not isinstance(file_name, str) or not _WORKFLOW_FILE_RE.fullmatch(file_name):
            continue
        blob = entry.get("object")
        if not isinstance(blob, dict) or blob.get("isTruncated") is True:
            continue
        text = blob.get("text")
        if not isinstance(text, str):
            continue
        try:
            doc = yaml.safe_load(text)
        except yaml.YAMLError, ValueError, RecursionError:
            continue
        if not isinstance(doc, dict):
            continue
        # YAML 1.1 reads an unquoted `on:` key as boolean True.
        if "on" in doc:
            raw_on = doc["on"]
        elif True in doc:
            raw_on = doc[True]
        else:
            continue
        has_schedule, has_dispatch, inputs = _parse_triggers(raw_on)
        if not has_schedule and not has_dispatch:
            continue
        raw_name = doc.get("name")
        name = raw_name.strip()[:200] if isinstance(raw_name, str) and raw_name.strip() else file_name
        workflows.append(
            {
                "file": file_name,
                "name": name,
                "has_schedule": has_schedule,
                "has_dispatch": has_dispatch,
                "inputs": inputs,
            }
        )
    workflows.sort(key=lambda wf: (wf["name"].lower(), wf["file"].lower()))
    return workflows


def _bucket_run(status: str, conclusion: str) -> str:
    if status != "completed":
        return "pending" if status in _PENDING_STATUSES else "neutral"
    if conclusion == "success":
        return "passed"
    if conclusion in _FAILED_CONCLUSIONS:
        return "failed"
    return "neutral"


def _bucket_count_key(key: str) -> str:
    if key == "success":
        return "passed"
    if key in _FAILED_CONCLUSIONS:
        return "failed"
    if key in _PENDING_STATUSES:
        return "pending"
    return "neutral"


def _human_label(value: str) -> str:
    return value.replace("_", " ").capitalize() if value else "Unknown"


def _parse_workflows_meta(data: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    raw_list = (data or {}).get("workflows")
    if not isinstance(raw_list, list):
        return {}
    meta: dict[str, dict[str, Any]] = {}
    for wf in raw_list:
        if not isinstance(wf, dict):
            continue
        path = wf.get("path")
        wf_id = wf.get("id")
        if not isinstance(path, str) or type(wf_id) is not int:
            continue
        meta[path] = {
            "id": wf_id,
            "state": str(wf.get("state") or ""),
            "name": str(wf.get("name") or ""),
        }
    return meta


def _summarize_runs(
    data: dict[str, Any] | None, *, default_branch: str
) -> tuple[dict[str, str] | None, dict[str, int], int]:
    raw_runs = (data or {}).get("workflow_runs")
    if not isinstance(raw_runs, list):
        return None, {}, 0
    matching = [
        run
        for run in raw_runs
        if isinstance(run, dict) and run.get("event") in RUN_EVENTS and run.get("head_branch") == default_branch
    ][:MAX_RECENT_RUNS]
    if not matching:
        return None, {}, 0
    first = matching[0]
    status = str(first.get("status") or "").lower()
    conclusion = str(first.get("conclusion") or "").lower()
    raw_url = first.get("html_url")
    url = raw_url if isinstance(raw_url, str) and raw_url.startswith(f"{github.LOGIN_URL}/") else ""
    latest = {
        "status": status,
        "conclusion": conclusion,
        "bucket": _bucket_run(status, conclusion),
        "label": _human_label(conclusion if status == "completed" and conclusion else status),
        "url": url,
        "created_at": str(first.get("created_at") or ""),
        "event": str(first.get("event") or ""),
    }
    counts: Counter[str] = Counter()
    for run in matching:
        r_status = str(run.get("status") or "").lower()
        r_conclusion = str(run.get("conclusion") or "").lower()
        key = r_conclusion if r_status == "completed" and r_conclusion else (r_status or "unknown")
        counts[key] += 1
    return latest, dict(counts), len(matching)


def _fetch_workflows(
    repo: str, snapshot: RepositorySnapshot | None, cache: RepositoryWorkflows
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    if snapshot is None or not snapshot.workflows or not snapshot.default_branch:
        return cache.workflows_etag, dict(cache.workflows_meta), {}
    match = _REPOSITORY_RE.fullmatch(repo)
    if match is None:
        raise github.AccessError("Invalid repository name.")
    if not github.token():
        raise github.AccessError("GitHub access is not configured.")
    owner, name = match[1], match[2]
    default_branch = snapshot.default_branch

    wf_resp = github.get_conditional(
        f"repos/{owner}/{name}/actions/workflows?per_page=100",
        etag=cache.workflows_etag,
    )
    workflows_etag = wf_resp.etag
    workflows_meta = dict(cache.workflows_meta) if wf_resp.not_modified else _parse_workflows_meta(wf_resp.data)

    new_runs: dict[str, Any] = {}
    branch_param = quote(default_branch, safe="")
    for wf in snapshot.workflows:
        file_name = wf["file"]
        meta = workflows_meta.get(f".github/workflows/{file_name}")
        ident = str(meta["id"]) if meta is not None else quote(file_name, safe="")
        prev = cache.runs.get(file_name)
        prev_etag = prev["etag"] if prev is not None and prev["branch"] == default_branch else ""
        try:
            runs_resp = github.get_conditional(
                f"repos/{owner}/{name}/actions/workflows/{ident}/runs?branch={branch_param}&per_page=100",
                etag=prev_etag,
            )
        except github.NotFoundError:
            new_runs[file_name] = {"etag": "", "branch": default_branch, "latest": None, "counts": {}, "total": 0}
            continue
        if runs_resp.not_modified and prev is not None:
            new_runs[file_name] = {**prev, "etag": runs_resp.etag}
        else:
            latest, counts, total = _summarize_runs(runs_resp.data, default_branch=default_branch)
            new_runs[file_name] = {
                "etag": runs_resp.etag,
                "branch": default_branch,
                "latest": latest,
                "counts": counts,
                "total": total,
            }
    return workflows_etag, workflows_meta, new_runs


def load(repository_name: str, snapshot: RepositorySnapshot | None) -> RepositoryWorkflows:
    """Return fresh cached workflow run data, fetching from GitHub outside any transaction when stale."""
    repo = repository_name.strip().lower()
    ttl = DashboardSettings.load().cache_ttl
    cache, _ = RepositoryWorkflows.objects.get_or_create(repository=repo)
    now = timezone.now()
    if cache.refreshing_since and cache.refreshing_since > now - REFRESH_LOCK_TIMEOUT:
        return cache
    if cache.error and cache.attempted_at and cache.attempted_at > now - timedelta(minutes=1):
        return cache
    if cache.fetched_at and cache.fetched_at > now - ttl and not cache.refreshing_since and not cache.error:
        return cache

    rows = RepositoryWorkflows.objects.filter(pk=cache.pk)
    if not rows.filter(attempted_at=cache.attempted_at, refreshing_since=cache.refreshing_since).update(
        attempted_at=now, refreshing_since=now
    ):
        return rows.get()

    updates: dict[str, Any] = {"refreshing_since": None, "error": ""}
    try:
        workflows_etag, workflows_meta, runs = _fetch_workflows(repo, snapshot, cache)
        updates["workflows_etag"] = workflows_etag
        updates["workflows_meta"] = workflows_meta
        updates["runs"] = runs
        updates["fetched_at"] = timezone.now()
    except github.AccessError as exc:
        updates["error"] = str(exc)
    except KeyError, TypeError, ValueError, AttributeError:
        updates["error"] = "Incomplete response from GitHub."
    rows.filter(refreshing_since=now).update(**updates)
    return rows.get()


def invalidate(repository: str) -> None:
    """Make the next load fetch from GitHub again, while still showing what was cached until then."""
    rows = RepositoryWorkflows.objects.filter(repository=repository.strip().lower())
    rows.update(error="", attempted_at=None)
    rows.filter(fetched_at__isnull=False).update(
        fetched_at=F("fetched_at") - DashboardSettings.load().cache_ttl - timedelta(seconds=1)
    )


def actions_workflow_url(repository: str, workflow_file: str) -> str:
    """Return the GitHub Actions page URL for a workflow file."""
    return f"{github.LOGIN_URL}/{repository}/actions/workflows/{quote(workflow_file, safe='')}"


def workflow_id_for(repository: str, workflow_file: str) -> int | str:
    """Return the cached numeric GitHub workflow ID if known, otherwise the filename."""
    cache = RepositoryWorkflows.objects.filter(repository=repository.strip().lower()).first()
    meta = cache.workflows_meta.get(f".github/workflows/{workflow_file}") if cache is not None else None
    return int(meta["id"]) if meta is not None else workflow_file


def build_entries(
    repository: str,
    snapshot: RepositorySnapshot | None,
    cache: RepositoryWorkflows,
    *,
    portfolio_id: int,
    repository_id: int,
) -> list[WorkflowEntry]:
    """Combine snapshot workflow definitions with cached GitHub state and run summaries."""
    if snapshot is None or not snapshot.workflows:
        return []
    repo = repository.strip().lower()
    entries: list[WorkflowEntry] = []
    # The cache holds only what _fetch_workflows wrote, which _parse_workflows_meta and _summarize_runs checked.
    for wf in snapshot.workflows:
        file_name = str(wf["file"])
        meta = cache.workflows_meta.get(f".github/workflows/{file_name}")
        state = meta["state"] if meta is not None else ""
        state_label, state_badge = _STATE_DISPLAY.get(
            state, (_human_label(state), "badge-archived") if state else ("", "")
        )

        run_info = cache.runs.get(file_name) or {"latest": None, "counts": {}, "total": 0}
        latest_raw = run_info["latest"]
        latest = (
            RunSummary(
                label=latest_raw["label"],
                # The bucket becomes part of a class name.
                bucket=latest_raw["bucket"] if latest_raw["bucket"] in _BUCKETS else "neutral",
                url=latest_raw["url"],
                created_at=latest_raw["created_at"],
                event=latest_raw["event"],
            )
            if latest_raw is not None
            else None
        )
        raw_counts: dict[str, int] = run_info["counts"]
        ordered_keys = [k for k in _COUNT_ORDER if k in raw_counts] + sorted(
            k for k in raw_counts if k not in _COUNT_ORDER
        )
        counts = [
            ConclusionCount(label=_human_label(key), count=raw_counts[key], bucket=_bucket_count_key(key))
            for key in ordered_keys
        ]
        total_runs = int(run_info["total"])
        has_dispatch = bool(wf.get("has_dispatch"))
        dispatch_url = (
            reverse("workflow_dispatch", args=[portfolio_id, repository_id, file_name]) if has_dispatch else ""
        )
        entries.append(
            WorkflowEntry(
                file=file_name,
                name=str(wf.get("name") or file_name),
                actions_url=actions_workflow_url(repo, file_name),
                state=state,
                state_label=state_label,
                state_badge=state_badge,
                has_schedule=bool(wf.get("has_schedule")),
                has_dispatch=has_dispatch,
                latest=latest,
                counts=counts,
                total_runs=total_runs,
                dispatch_url=dispatch_url,
            )
        )
    return entries
