"""Check main and its public image without using staff GitHub credentials."""

import json
import re
import urllib.error
import urllib.request
from datetime import timedelta
from http.client import HTTPException

from django.conf import settings
from django.http import HttpRequest
from django.utils import timezone

from swactory.core import version
from swactory.core.models import UpdateCheck

TTL = timedelta(hours=1)
LIMIT = 65536
MANIFEST_TYPES = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)


def _fetch(url: str, headers: dict[str, str], method: str = "GET") -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "swactory", **headers}, method=method)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            body = bytes(response.read(LIMIT + 1))
    except urllib.error.HTTPError as error:
        error.close()
        raise
    # Cut short, the body would only fail to parse, with an error that doesn't say why.
    if len(body) > LIMIT:
        raise ValueError(f"{url} returned more than {LIMIT} bytes.")
    return body


def _published(repo: str, sha: str) -> bool:
    data = json.loads(
        _fetch(f"https://ghcr.io/token?service=ghcr.io&scope=repository:{repo}:pull", {"Accept": "application/json"})
    )
    token = data.get("token") if isinstance(data, dict) else None
    if not isinstance(token, str) or not token:
        raise ValueError("No GHCR pull token returned.")
    try:
        _fetch(
            f"https://ghcr.io/v2/{repo}/manifests/sha-{sha}",
            {"Authorization": f"Bearer {token}", "Accept": MANIFEST_TYPES},
            "HEAD",
        )
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return False
        raise
    return True


def _ahead_by(repo: str, base: str, head: str) -> int:
    """How many commits ``head`` is ahead of ``base``, or 0 if it's behind or has diverged from it."""
    # GitHub lists the changed files, with their patches, only on the first page, which can make it megabytes.
    data = json.loads(
        _fetch(
            f"https://api.github.com/repos/{repo}/compare/{base}...{head}?per_page=1&page=2",
            {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"},
        )
    )
    status = data.get("status") if isinstance(data, dict) else None
    ahead_by = data.get("ahead_by") if isinstance(data, dict) else None
    if not isinstance(status, str) or not isinstance(ahead_by, int):
        raise ValueError("GitHub returned an invalid comparison.")
    return ahead_by if status == "ahead" else 0


def check_for_update() -> None:
    """Check main against the running commit, which the result is kept for, so an upgrade makes it stale."""
    repo = settings.SWACTORY_GITHUB_REPO
    running = version.running_sha()
    latest = ""
    ahead_by = 0
    published = False
    problem = ""
    try:
        sha = (
            _fetch(
                f"https://api.github.com/repos/{repo}/commits/main",
                {"Accept": "application/vnd.github.sha", "X-GitHub-Api-Version": "2022-11-28"},
            )
            .decode()
            .strip()
        )
        if not re.fullmatch("[0-9a-f]{40}", sha):
            raise ValueError("GitHub returned an invalid commit.")
        latest = sha
        # Main may be behind the running commit, as when the host installed a newer one than this checked.
        if running and not _current(sha):
            ahead_by = _ahead_by(repo, running, sha)
        published = _current(sha) or (ahead_by > 0 and _published(repo, sha))
    except (OSError, ValueError, HTTPException) as error:
        problem = str(error) or "Update check failed."
    UpdateCheck.objects.update_or_create(
        pk=1,
        defaults={
            "checked_at": timezone.now(),
            "running_sha": running,
            "latest_sha": latest,
            "ahead_by": ahead_by,
            "image_published": published,
            "error": problem,
        },
    )


def latest_check() -> UpdateCheck | None:
    """The last check, if it was made for the running commit."""
    return UpdateCheck.objects.filter(running_sha=version.running_sha()).first()


def available_update() -> str:
    """The commit on main to upgrade to, or ``""`` if there's none."""
    check = latest_check()
    if check and check.latest_sha and check.ahead_by and check.image_published and version.running_sha():
        return check.latest_sha
    return ""


def _current(sha: str) -> bool:
    running = version.running_sha()
    return bool(running and sha.startswith(running))


def context(request: HttpRequest) -> dict[str, object]:
    if not request.user.is_staff:
        return {}
    check = latest_check()
    return {
        "check": check,
        "commit_base": settings.SWACTORY_COMMIT_URL_BASE,
        "update_available": bool(available_update()),
        "update_check_stale": not check or timezone.now() - check.checked_at >= TTL,
    }
