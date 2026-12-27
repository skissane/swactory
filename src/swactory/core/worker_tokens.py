"""The tokens that workers use for their API.

Each worker has at most one token, which works only for the workers' API. The
controller shows it once and stores only its hash. A plain SHA-256 is enough,
as a token is random and too long to guess.
"""

import hashlib
import secrets

from swactory.core.models import Worker

_PREFIX = "swactory_worker_"


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def issue(worker: Worker) -> str:
    """Give worker a new token, which replaces any it had, and return it."""
    token = _PREFIX + secrets.token_urlsafe(32)
    worker.token_hash = _hash(token)
    worker.save(update_fields=["token_hash"])
    return token


def revoke(worker: Worker) -> bool:
    """Take away worker's token, and return whether it had one."""
    if worker.token_hash is None:
        return False
    worker.token_hash = None
    worker.save(update_fields=["token_hash"])
    return True


def find(token: str) -> Worker | None:
    """The worker that token belongs to, if any."""
    return Worker.objects.filter(token_hash=_hash(token)).first()
