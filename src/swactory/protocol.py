"""What the controller and its workers agree on, apart from the API itself.

It uses nothing from Django, as workers import it too.
"""

from datetime import timedelta

# How long a worker has to report on a job before the job counts as lost.
LEASE_DURATION = timedelta(minutes=2)

# The most characters in a log line and in a result. A worker cuts off the rest.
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
