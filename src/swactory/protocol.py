"""What the controller and its workers agree on, apart from the API itself.

It uses nothing from Django, as workers import it too.
"""

import re
from datetime import timedelta
from typing import NamedTuple

# How long a worker has to report on a job before the job counts as lost.
LEASE_DURATION = timedelta(minutes=2)

# The most characters in a log line, which a worker splits if it's longer, and in a result, which it cuts off.
MAX_LINE_LENGTH = 4_000
MAX_RESULT_LENGTH = 200_000
# The most log lines in one request.
MAX_LINES = 500
# The most repositories a worker can ask for jobs from.
MAX_REPOSITORIES = 1_000
# A lease is a random secret that a worker makes up for each claim.
MIN_LEASE_LENGTH = 32
MAX_LEASE_LENGTH = 64
# The most bytes in a request, which allows for JSON writing a character as up to 6 bytes (12 for a pair).
MAX_REQUEST_BYTES = 32 * 1024 * 1024

_TARGET = re.compile(
    r"https://(?:www\.)?github\.com/([a-z0-9][a-z0-9-]*/[a-z0-9._-]+)/(issues|pull)/([1-9][0-9]*)/?",
    re.IGNORECASE | re.ASCII,
)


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
