"""The worker's calls to the controller (see `swactory.core.worker_api`)."""

import http.client
import json
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from typing import Any, NamedTuple, override

from swactory.protocol import WorkerSettings, WorkerVersion, is_full_sha

TIMEOUT = 30.0
# Cloudflare's Browser Integrity Check refuses urllib's own User-Agent, Python-urllib, with "error code: 1010".
USER_AGENT = "swactory-worker"


class CallError(Exception):
    """A call that failed, but that may work later."""


class TokenError(CallError):
    """The controller doesn't accept the worker's token, or its service token if it has no token."""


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


class ServiceToken(NamedTuple):
    """A Cloudflare Access service token, which Cloudflare Access lets through instead of a person who has logged in."""

    client_id: str
    client_secret: str


class HeartbeatReply(NamedTuple):
    """What the controller answered to a heartbeat."""

    name: str
    enabled: bool
    settings: WorkerSettings | None
    upgrade_target: str | None = None


class ClaimReply(NamedTuple):
    """What the controller answered to a claim."""

    job: dict[str, Any] | None
    settings: WorkerSettings | None
    upgrade_target: str | None = None


def _parse_settings(answer: dict[str, Any]) -> WorkerSettings | None:
    raw = answer.get("settings")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise CallError("The controller's settings aren't a JSON object.")
    max_jobs = raw.get("max_jobs")
    isolate = raw.get("isolate")
    if isinstance(max_jobs, bool) or not isinstance(max_jobs, int) or not isinstance(isolate, bool):
        raise CallError("The controller's settings are malformed.")
    return WorkerSettings(max_jobs=max_jobs, isolate=isolate)


def _parse_upgrade_target(answer: dict[str, Any]) -> str | None:
    raw = answer.get("upgrade_target")
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str) or not is_full_sha(raw):
        raise CallError("The controller's upgrade target isn't a full commit SHA.")
    return raw


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """Fails on a redirect, as following one would send the token to wherever it points."""

    @override
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


class Controller:
    """The controller at url, which knows the worker by its token or, with none, by its service token."""

    def __init__(
        self,
        url: str,
        token: str | None,
        service_token: ServiceToken | None = None,
        *,
        version: WorkerVersion | None = None,
        linger_off: Callable[[], bool] | None = None,
    ) -> None:
        self._version: WorkerVersion = version or {}
        # Checked at each report, so that the controller's warning goes once linger is on.
        self._linger_off = linger_off
        self._url = url.rstrip("/")
        self._headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
        if token is not None:
            self._headers["Authorization"] = f"Bearer {token}"
            self._refused = "The controller doesn't accept this worker's token."
        else:
            self._refused = (
                "The controller doesn't accept this worker's service token: check that the worker has its client ID,"
                " and that the controller has the AUD of the Access application for /api/worker/."
            )
        if service_token is not None:
            self._headers["CF-Access-Client-Id"] = service_token.client_id
            self._headers["CF-Access-Client-Secret"] = service_token.client_secret
        self._opener = urllib.request.build_opener(_NoRedirects)

    def _report_body(
        self,
        settings_error: str,
        initial_settings: WorkerSettings | None,
        upgrade_error: str = "",
    ) -> dict[str, Any]:
        body: dict[str, Any] = {**self._version}
        if self._linger_off is not None and self._linger_off():
            body["linger_off"] = True
        if settings_error:
            body["settings_error"] = settings_error
        if initial_settings is not None:
            body["initial_settings"] = {"max_jobs": initial_settings.max_jobs, "isolate": initial_settings.isolate}
        if upgrade_error:
            body["upgrade_error"] = upgrade_error
        return body

    def heartbeat(
        self,
        *,
        settings_error: str = "",
        initial_settings: WorkerSettings | None = None,
        upgrade_error: str = "",
    ) -> HeartbeatReply:
        """Report to the controller and return what it knows about this worker."""
        answer = self._post("heartbeat", self._report_body(settings_error, initial_settings, upgrade_error))
        return HeartbeatReply(
            name=str(answer["name"]),
            enabled=bool(answer.get("enabled", True)),
            settings=_parse_settings(answer),
            upgrade_target=_parse_upgrade_target(answer),
        )

    def claim(
        self,
        lease: str,
        *,
        settings_error: str = "",
        initial_settings: WorkerSettings | None = None,
        upgrade_error: str = "",
    ) -> ClaimReply:
        """Claim a job, if there is one, along with the worker's current settings."""
        body = {**self._report_body(settings_error, initial_settings, upgrade_error), "lease": lease}
        answer = self._post("claim", body)
        job: dict[str, Any] | None = answer["job"]
        return ClaimReply(job=job, settings=_parse_settings(answer), upgrade_target=_parse_upgrade_target(answer))

    def update(
        self,
        job_id: int,
        lease: str,
        lines: Sequence[Line],
        ending: Ending | None,
        repoutils_resolved: str | None = None,
    ) -> bool:
        """Report on a job, and return whether to stop it."""
        body: dict[str, Any] = {
            "lease": lease,
            "lines": [line._asdict() for line in lines],
            "ending": ending._asdict() if ending is not None else None,
        }
        if repoutils_resolved is not None:
            body["repoutils_resolved"] = repoutils_resolved
        return bool(self._post(f"jobs/{job_id}/update", body)["cancel"])

    def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        request = urllib.request.Request(
            f"{self._url}/api/worker/{path}",
            json.dumps(body).encode(),
            self._headers,
        )
        try:
            with self._opener.open(request, timeout=TIMEOUT) as response:
                answer = json.load(response)
        except urllib.error.HTTPError as e:
            with e:
                detail = f"HTTP {e.code}: {e.read(500).decode(errors='replace')}"
            if e.code == 401:
                raise TokenError(self._refused) from e
            if e.code in (302, 303) and "/cdn-cgi/access/login" in e.headers.get("Location", ""):
                # Cloudflare Access sends whatever it doesn't let through to its login page.
                raise CallError(
                    "Cloudflare Access didn't let this worker through: check its service token, and that a Service Auth"
                    " policy lets the token in."
                ) from e
            # Any other error may come from a proxy while the controller is down.
            if e.code in (409, 413, 422):
                raise RefusedError(detail) from e
            raise CallError(detail) from e
        except (OSError, http.client.HTTPException, ValueError) as e:
            raise CallError(f"{type(e).__name__}: {e}") from e
        if not isinstance(answer, dict):
            raise CallError("The answer isn't a JSON object.")
        return answer
