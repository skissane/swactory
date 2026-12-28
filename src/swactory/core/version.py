"""The running version.

The running commit SHA comes from the container image tag (``sha-<commit>`` or
``local-<commit>`` in ``SWACTORY_IMAGE``) when present, falling back to the
build-time ``SWACTORY_COMMIT_ID``.
"""

import re

from django.conf import settings
from django.http import HttpRequest

# Git's default abbreviated object name length, also what GitHub displays.
SHORT_SHA_LENGTH = 7

_IMAGE_SHA_TAG = re.compile(r"^(?:sha|local)-([0-9a-fA-F]{7,40})$")


def parse_image_sha(image: str) -> str:
    """Extract the commit SHA from a ``sha-<hex>`` or ``local-<hex>`` image tag, or ``""``."""
    ref = image.strip()
    if not ref:
        return ""
    ref, _, _ = ref.partition("@")
    last_segment = ref.rsplit("/", 1)[-1]
    if ":" not in last_segment:
        return ""
    _, tag = last_segment.rsplit(":", 1)
    match = _IMAGE_SHA_TAG.fullmatch(tag)
    return match.group(1).lower() if match else ""


def running_sha() -> str:
    """The running commit SHA: from ``SWACTORY_IMAGE`` when tagged with one, else ``SWACTORY_COMMIT_ID``."""
    return parse_image_sha(settings.SWACTORY_IMAGE) or settings.SWACTORY_COMMIT_ID


def short_sha(sha: str) -> str:
    """Abbreviate ``sha`` to ``SHORT_SHA_LENGTH`` characters."""
    return sha[:SHORT_SHA_LENGTH]


def commit_url(sha: str) -> str:
    """GitHub commit URL for ``sha``, or ``""`` when ``sha`` is empty."""
    return f"{settings.SWACTORY_COMMIT_URL_BASE}{sha}" if sha else ""


def context(request: HttpRequest) -> dict[str, str]:
    """A context processor that gives every page the running commit, which the header shows."""
    sha = running_sha()
    return {"running_sha": sha, "running_sha_short": short_sha(sha), "running_sha_url": commit_url(sha)}
