"""The running version.

The running commit SHA comes from the container image tag (``sha-<commit>`` or
``local-<commit>`` in ``SWACTORY_IMAGE``) when present, falling back to the
build-time ``SWACTORY_COMMIT_ID``.
"""

import re

from django.conf import settings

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
