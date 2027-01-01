"""What the controller and its workers agree on, apart from the API itself.

It uses nothing from Django, as workers import it too.
"""

import re
from datetime import timedelta
from typing import NamedTuple, TypedDict

# How long a worker has to report on a job before the job counts as lost.
LEASE_DURATION = timedelta(minutes=2)

# The most characters in a log line, which a worker splits if it's longer, and in a result, which it cuts off.
MAX_LINE_LENGTH = 4_000
MAX_RESULT_LENGTH = 200_000
# The most log lines in one request.
MAX_LINES = 500
# A lease is a random secret that a worker makes up for each claim.
MIN_LEASE_LENGTH = 32
MAX_LEASE_LENGTH = 64
# The most bytes in a request, which allows for JSON writing a character as up to 6 bytes (12 for a pair).
MAX_REQUEST_BYTES = 32 * 1024 * 1024

# The repository that git-ref repoutils versions come from; no other is allowed.
REPOUTILS_REPOSITORY = "sjktools/repoutils"
REPOUTILS_SOURCES = frozenset({"bundled", "latest", "main", "version", "git"})
MAX_REPOUTILS_REF_LENGTH = 100
MAX_REPOUTILS_RESOLVED_LENGTH = 100

# Worker settings kept on the controller.
DEFAULT_WORKER_JOBS = 1
MIN_WORKER_JOBS = 1
MAX_WORKER_JOBS = 64
DEFAULT_WORKER_ISOLATE = True
MAX_SETTINGS_ERROR_LENGTH = 500
MAX_UPGRADE_ERROR_LENGTH = 1000

_TARGET = re.compile(
    r"https://(?:www\.)?github\.com/([a-z0-9][a-z0-9-]*/[a-z0-9._-]+)/(issues|pull)/([1-9][0-9]*)/?",
    re.IGNORECASE | re.ASCII,
)
# Strict PEP 440 public version (no local label, whitespace, or leading dash).
_PEP440_VERSION = re.compile(
    r"([1-9][0-9]*!)?(0|[1-9][0-9]*)(\.(0|[1-9][0-9]*))*((a|b|rc)(0|[1-9][0-9]*))?(\.post(0|[1-9][0-9]*))?(\.dev(0|[1-9][0-9]*))?",
    re.ASCII,
)
_GIT_REF = re.compile(r"[A-Za-z0-9._/-]+", re.ASCII)
SHA_LENGTH = 40
_FULL_SHA = re.compile(rf"[0-9a-f]{{{SHA_LENGTH}}}", re.ASCII)


class WorkerVersion(TypedDict, total=False):
    """The versions known to the worker when it starts."""

    sha: str
    repoutils_version: str
    # Whether it upgrades itself when the controller asks, which only a worker installed from a release can.
    upgrades: bool


class WorkerSettings(NamedTuple):
    """The settings that the controller keeps for a worker."""

    max_jobs: int
    isolate: bool


class Target(NamedTuple):
    """The GitHub issue or pull request that a job is for."""

    # In lower case, as GitHub ignores case in names.
    repository: str
    is_pull: bool
    # In its plain form.
    url: str


def parse_target(url: str) -> Target | None:
    """The issue or pull request at url, or None if it's anything else."""
    match = _TARGET.fullmatch(url)
    if match is None or match[1].endswith(("/.", "/..")):
        return None
    kind = match[2].lower()
    return Target(match[1].lower(), kind == "pull", f"https://github.com/{match[1]}/{kind}/{match[3]}")


def is_valid_version(value: str) -> bool:
    """Whether value is a PEP 440 PyPI version within the length limit."""
    return len(value) <= MAX_REPOUTILS_REF_LENGTH and _PEP440_VERSION.fullmatch(value) is not None


def is_valid_git_ref(value: str) -> bool:
    """Whether value is a safe git branch, tag, or commit ref."""
    if not value or len(value) > MAX_REPOUTILS_REF_LENGTH or _GIT_REF.fullmatch(value) is None:
        return False
    if value.startswith(("-", ".", "/")) or value.endswith((".", "/", ".lock")):
        return False
    return not any(bad in value for bad in ("..", "//", "/.", ".lock/"))


def is_full_sha(value: str) -> bool:
    """Whether value is a lowercase 40-character hexadecimal git commit SHA."""
    return _FULL_SHA.fullmatch(value) is not None


def validate_repoutils(source: str, ref: str) -> str | None:
    """Return an error message if (source, ref) is invalid, or None if valid."""
    if source not in REPOUTILS_SOURCES:
        return "Choose bundled, latest, main, version or git."
    if source in ("bundled", "latest", "main"):
        if ref:
            return "Leave this blank unless choosing a specific version or git ref."
        return None
    if source == "version":
        if not is_valid_version(ref):
            return "Enter a PyPI version, such as 0.7.0."
        return None
    if not is_valid_git_ref(ref):
        return f"Enter a branch, tag or commit of {REPOUTILS_REPOSITORY}."
    return None
