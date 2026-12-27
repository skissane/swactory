"""The worker's calls to the controller (see `swactory.core.worker_api`)."""

import http.client
import json
import urllib.error
import urllib.request
from collections.abc import Sequence
from typing import Any, NamedTuple, override

TIMEOUT = 30.0


class CallError(Exception):
    """A call that failed, but that may work later."""


class TokenError(CallError):
    """The controller doesn't accept the worker's token."""


class RefusedError(Exception):
    """A call that the controller understood and refused, so sending it again won't help."""


class Line(NamedTuple):
    """A log line, with its time in ISO 8601 format."""

    sequence: int
    time: str
    text: str


class Ending(NamedTuple):
    """How a job's command ended."""

    exit_code: int
    result: str


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """Fails on a redirect, as following one would send the token to wherever it points."""

    @override
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


class Controller:
    """The controller at url."""

    def __init__(self, url: str, token: str) -> None:
        self._url = url.rstrip("/")
        self._token = token
        self._opener = urllib.request.build_opener(_NoRedirects)

    def heartbeat(self) -> str:
        """The name that the controller knows this worker by."""
        return str(self._post("heartbeat", {})["name"])

    def claim(self, lease: str, repositories: Sequence[str]) -> dict[str, Any] | None:
        """A job to run, if there is one."""
        job: dict[str, Any] | None = self._post("claim", {"lease": lease, "repositories": list(repositories)})["job"]
        return job

    def update(self, job_id: int, lease: str, lines: Sequence[Line], ending: Ending | None) -> bool:
        """Report on a job, and return whether to stop it."""
        body = {
            "lease": lease,
            "lines": [line._asdict() for line in lines],
            "ending": ending._asdict() if ending is not None else None,
        }
        return bool(self._post(f"jobs/{job_id}/update", body)["cancel"])

    def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        request = urllib.request.Request(
            f"{self._url}/api/worker/{path}",
            json.dumps(body).encode(),
            {"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"},
        )
        try:
            with self._opener.open(request, timeout=TIMEOUT) as response:
                answer = json.load(response)
        except urllib.error.HTTPError as e:
            with e:
                detail = f"HTTP {e.code}: {e.read(500).decode(errors='replace')}"
            if e.code == 401:
                raise TokenError("The controller doesn't accept this worker's token.") from e
            # Any other error may come from a proxy while the controller is down.
            if e.code in (409, 413, 422):
                raise RefusedError(detail) from e
            raise CallError(detail) from e
        except (OSError, http.client.HTTPException, ValueError) as e:
            raise CallError(f"{type(e).__name__}: {e}") from e
        if not isinstance(answer, dict):
            raise CallError("The answer isn't a JSON object.")
        return answer
