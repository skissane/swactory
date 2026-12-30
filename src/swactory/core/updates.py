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
            return bytes(response.read(65536))
    except urllib.error.HTTPError as error:
        error.close()
        raise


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


def check_for_update() -> None:
    repo = settings.SWACTORY_GITHUB_REPO
    latest = ""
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
        published = _current(sha) or _published(repo, sha)
    except (OSError, ValueError, HTTPException) as error:
        problem = str(error) or "Update check failed."
    UpdateCheck.objects.update_or_create(
        pk=1,
        defaults={"checked_at": timezone.now(), "latest_sha": latest, "image_published": published, "error": problem},
    )


def _current(sha: str) -> bool:
    running = version.running_sha()
    return bool(running and sha.startswith(running))


def context(request: HttpRequest) -> dict[str, object]:
    if not request.user.is_staff:
        return {}
    check = UpdateCheck.objects.first()
    return {
        "check": check,
        "commit_base": settings.SWACTORY_COMMIT_URL_BASE,
        "update_available": bool(
            check
            and check.latest_sha
            and check.image_published
            and version.running_sha()
            and not _current(check.latest_sha)
        ),
        "update_check_stale": not check or timezone.now() - check.checked_at >= TTL,
    }
