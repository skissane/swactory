"""The controller's calls to GitHub.

It calls the API with the token in the SWACTORY_GITHUB_TOKEN setting, or else
the one that staff signed it in with, by GitHub's device flow, with the OAuth
App that SWACTORY_GITHUB_CLIENT_ID names.
"""

import http.client
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import IO, Any, override

from django.conf import settings

API_URL = "https://api.github.com"
# Where the device flow's calls go, which isn't the API.
LOGIN_URL = "https://github.com"
TIMEOUT = 10.0
# Enough to see private repositories, which is as little as a classic OAuth scope allows.
SCOPE = "repo"
_DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
# The characters of GitHub's tokens, so that a token is never something else.
_TOKEN = re.compile(r"[A-Za-z0-9_]+")

_KINDS = {
    "ghp_": "Personal access token (classic)",
    "github_pat_": "Personal access token (fine-grained)",
    "gho_": "OAuth token, such as the one gh uses",
    "ghu_": "GitHub App token for a user",
    "ghs_": "GitHub App token for an installation",
}
_PREFIXES_WITH_SCOPES = ("ghp_", "gho_")


class AccessError(Exception):
    """GitHub couldn't be asked, or didn't answer the question."""


class NotFoundError(AccessError):
    """There's nothing there, or nothing that the token can see."""


@dataclass(frozen=True)
class TokenInfo:
    """What GitHub says about the controller's token."""

    login: str
    name: str
    # None for a kind of token that has permissions instead, which GitHub doesn't list.
    scopes: list[str] | None
    expires: datetime | None
    # The requests that GitHub allows in an hour, and how many are left until it resets the count.
    limit: str | None
    remaining: str | None
    resets: datetime | None


@dataclass(frozen=True)
class SignIn:
    """A sign-in that waits for someone to enter user_code at verification_uri."""

    # What the controller asks GitHub for the token with, which only it should know.
    device_code: str
    user_code: str
    verification_uri: str
    # Seconds until the codes expire, and to wait between asking GitHub whether someone entered user_code.
    expires_in: int
    interval: int


@dataclass(frozen=True)
class Wait:
    """Nobody has entered the code yet, so ask again after interval seconds."""

    interval: int


@dataclass(frozen=True)
class ConditionalResponse:
    """Result of a conditional GET request with an optional ETag."""

    not_modified: bool
    data: dict[str, Any] | None
    etag: str


class _RedirectsInApi(urllib.request.HTTPRedirectHandler):
    """Follows a redirect only within the API, as following one sends the token too."""

    @override
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: http.client.HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        if not newurl.startswith(f"{API_URL}/"):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _refusal(error: urllib.error.HTTPError) -> str:
    """What GitHub says about a request that it refused."""
    if error.code == 401:
        return "GitHub doesn't accept the controller's token."
    try:
        message = str(json.loads(error.read(10_000))["message"])[:300]
    except OSError, http.client.HTTPException, ValueError, KeyError, TypeError:
        message = ""
    return f"GitHub answered with HTTP {error.code}{f': {message}' if message else '.'}"


def _no_redirects() -> urllib.request.OpenerDirector:
    """An opener that follows no redirect, as the device flow's calls never need one."""

    class Refuse(urllib.request.HTTPRedirectHandler):
        @override
        def redirect_request(self, *args: Any, **kwargs: Any) -> None:
            return None

    return urllib.request.build_opener(Refuse)


def token() -> str:
    """The token that the controller calls the API with, or '' if it has none."""
    if settings.SWACTORY_GITHUB_TOKEN:
        return settings.SWACTORY_GITHUB_TOKEN
    # Imported here, as Django loads this module before the models are ready.
    from swactory.core.models import GitHubLogin  # noqa: PLC0415

    return next(iter(GitHubLogin.objects.values_list("token", flat=True)), "")


def _build_api_request(
    path: str,
    *,
    data: bytes | None = None,
    content_type: str | None = None,
    extra_headers: dict[str, str] | None = None,
) -> urllib.request.Request:
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token()}",
        "User-Agent": "swactory",
    }
    if content_type is not None:
        headers["Content-Type"] = content_type
    if extra_headers:
        headers.update(extra_headers)
    return urllib.request.Request(f"{API_URL}/{path}", data=data, headers=headers)


def _parse_json_object(raw: bytes) -> dict[str, Any]:
    try:
        answer: Any = json.loads(raw)
    except ValueError as e:
        raise AccessError("GitHub's answer isn't JSON.") from e
    if not isinstance(answer, dict):
        raise AccessError("GitHub's answer isn't a JSON object.")
    return answer


def _api_request(
    path: str,
    *,
    data: bytes | None = None,
    content_type: str | None = None,
    extra_headers: dict[str, str] | None = None,
) -> tuple[dict[str, Any], http.client.HTTPMessage]:
    """Send an authenticated API request and return the JSON object and response headers."""
    request = _build_api_request(path, data=data, content_type=content_type, extra_headers=extra_headers)
    try:
        with urllib.request.build_opener(_RedirectsInApi).open(request, timeout=TIMEOUT) as response:
            raw: bytes = response.read()
            response_headers: http.client.HTTPMessage = response.headers
    except urllib.error.HTTPError as e:
        with e:
            raise (NotFoundError if e.code == 404 else AccessError)(_refusal(e)) from e
    except (OSError, http.client.HTTPException) as e:
        raise AccessError(f"GitHub can't be reached: {e}") from e
    return _parse_json_object(raw), response_headers


def _get(path: str) -> tuple[dict[str, Any], http.client.HTTPMessage]:
    """The JSON object at path in the API, and the answer's headers."""
    return _api_request(path)


def get_conditional(path: str, *, etag: str = "") -> ConditionalResponse:
    """GET a JSON object from the API, sending If-None-Match when etag is given.

    Never call this inside a database transaction.
    """
    extra_headers = {"If-None-Match": etag} if etag else None
    request = _build_api_request(path, extra_headers=extra_headers)
    try:
        with urllib.request.build_opener(_RedirectsInApi).open(request, timeout=TIMEOUT) as response:
            raw: bytes = response.read()
            response_headers: http.client.HTTPMessage = response.headers
    except urllib.error.HTTPError as e:
        with e:
            if e.code == 304:
                return ConditionalResponse(not_modified=True, data=None, etag=e.headers.get("ETag") or etag)
            raise (NotFoundError if e.code == 404 else AccessError)(_refusal(e)) from e
    except (OSError, http.client.HTTPException) as e:
        raise AccessError(f"GitHub can't be reached: {e}") from e
    return ConditionalResponse(
        not_modified=False,
        data=_parse_json_object(raw),
        etag=response_headers.get("ETag") or "",
    )


def list_environments(repository: str) -> list[str]:
    """Return sorted environment names configured for repository.

    Never call this inside a database transaction.
    """
    answer, _ = _get(f"repos/{repository}/environments?per_page=100")
    raw_envs = answer.get("environments")
    if not isinstance(raw_envs, list):
        return []
    names = {
        env["name"] for env in raw_envs if isinstance(env, dict) and isinstance(env.get("name"), str) and env["name"]
    }
    return sorted(names)


def dispatch_workflow(
    repository: str,
    workflow_id: int | str,
    *,
    ref: str,
    inputs: dict[str, str] | None = None,
) -> str:
    """Start a workflow_dispatch run on GitHub and return the new run's HTML URL, or '' if not returned.

    Never call this inside a database transaction.
    """
    payload: dict[str, Any] = {"ref": ref, "return_run_details": True}
    if inputs:
        payload["inputs"] = inputs
    ident = str(workflow_id) if isinstance(workflow_id, int) else urllib.parse.quote(workflow_id, safe="")
    request = _build_api_request(
        f"repos/{repository}/actions/workflows/{ident}/dispatches",
        data=json.dumps(payload).encode(),
        content_type="application/json",
    )
    try:
        with urllib.request.build_opener(_RedirectsInApi).open(request, timeout=TIMEOUT) as response:
            status: int = response.status
            raw: bytes = response.read()
    except urllib.error.HTTPError as e:
        with e:
            raise (NotFoundError if e.code == 404 else AccessError)(_refusal(e)) from e
    except (OSError, http.client.HTTPException) as e:
        raise AccessError(f"GitHub can't be reached: {e}") from e
    if status == 204 or not raw.strip():
        return ""
    answer = _parse_json_object(raw)
    html_url = answer.get("html_url")
    if isinstance(html_url, str) and html_url.startswith(f"{LOGIN_URL}/"):
        return html_url
    return ""


def graphql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
    """Run a GraphQL query against GitHub's API, returning the parsed JSON response.

    Callers should inspect both ``data`` and ``errors`` to handle partial failures,
    and must never call this inside a database transaction.
    """
    payload: dict[str, Any] = {"query": query}
    if variables is not None:
        payload["variables"] = variables
    answer, _ = _api_request("graphql", data=json.dumps(payload).encode(), content_type="application/json")
    if "data" not in answer and "errors" not in answer:
        raise AccessError("GitHub's GraphQL answer has neither data nor errors.")
    return answer


def token_kind() -> str:
    """What kind of token the controller has, which its prefix tells."""
    return next(
        (kind for prefix, kind in _KINDS.items() if token().startswith(prefix)),
        "Unknown kind of token",
    )


def token_info() -> TokenInfo:
    """What GitHub says about the controller's token."""
    user, headers = _get("user")
    scopes = [scope.strip() for scope in headers.get("X-OAuth-Scopes", "").split(",") if scope.strip()]
    expires = headers.get("GitHub-Authentication-Token-Expiration")
    resets = headers.get("X-RateLimit-Reset")
    try:
        return TokenInfo(
            login=str(user["login"]),
            name=str(user.get("name") or ""),
            # An empty list says nothing about the kinds of token that have permissions instead.
            scopes=scopes if scopes or token().startswith(_PREFIXES_WITH_SCOPES) else None,
            # GitHub ends the time with UTC or an offset.
            expires=datetime.strptime(expires.replace("UTC", "+0000"), "%Y-%m-%d %H:%M:%S %z") if expires else None,
            limit=headers.get("X-RateLimit-Limit"),
            remaining=headers.get("X-RateLimit-Remaining"),
            resets=datetime.fromtimestamp(int(resets), UTC) if resets else None,
        )
    except (KeyError, ValueError) as e:
        raise AccessError(f"GitHub's answer about the token isn't as expected: {e}") from e


def full_name(repository: str) -> str | None:
    """The name, in lower case, that GitHub now knows repository by, or None if the token can't see it."""
    try:
        answer, _ = _get(f"repos/{repository}")
    except NotFoundError:
        return None
    if not isinstance(name := answer.get("full_name"), str):
        raise AccessError("GitHub's answer isn't about a repository.")
    return name.lower()


def find_problems(repositories: Iterable[str]) -> dict[str, str]:
    """Why each of the repositories that can't be added to a portfolio can't be.

    Without a token there are none, as nothing is checked. This can take a
    while, so don't call it in a transaction, which would stop every worker
    and browser from writing meanwhile.
    """
    problems: dict[str, str] = {}
    if not token():
        return problems
    failure: AccessError | None = None
    for repository in dict.fromkeys(repositories):
        if failure is None:
            try:
                name = full_name(repository)
            except AccessError as e:
                # Not asked about the rest, as each could take as long to fail.
                failure = e
        if failure is not None:
            problems[repository] = f"{repository} couldn't be checked. {failure}"
        elif name is None:
            problems[repository] = f"{repository} doesn't exist on GitHub, or the controller's token can't see it."
        elif name != repository:
            problems[repository] = f"{repository} is now {name} on GitHub, so add that instead."
    return problems


def _post_login(path: str, fields: dict[str, str]) -> dict[str, Any]:
    """GitHub's JSON answer to a device-flow call, which may be an error that the caller must look at."""
    request = urllib.request.Request(
        f"{LOGIN_URL}/{path}",
        data=urllib.parse.urlencode(fields).encode(),
        headers={"Accept": "application/json", "User-Agent": "swactory"},
    )
    try:
        with _no_redirects().open(request, timeout=TIMEOUT) as response:
            answer: Any = json.load(response)
    except urllib.error.HTTPError as e:
        with e:
            # GitHub describes some refusals in JSON, with an HTTP error.
            try:
                answer = json.loads(e.read(10_000))
            except OSError, http.client.HTTPException, ValueError:
                answer = None
            if not isinstance(answer, dict) or "error" not in answer:
                raise AccessError(f"GitHub answered with HTTP {e.code}.") from e
    except (OSError, http.client.HTTPException) as e:
        raise AccessError(f"GitHub can't be reached: {e}") from e
    except ValueError as e:
        raise AccessError("GitHub's answer isn't JSON.") from e
    if not isinstance(answer, dict):
        raise AccessError("GitHub's answer isn't a JSON object.")
    return answer


def _sign_in_refusal(answer: dict[str, Any]) -> str:
    """What went wrong, from the error in GitHub's answer to a device-flow call."""
    match answer.get("error"):
        case "expired_token":
            return "The code expired before anyone entered it on GitHub."
        case "access_denied":
            return "Someone cancelled the sign-in on GitHub."
        case "incorrect_client_credentials" | "unauthorized_client":
            return "GitHub doesn't know the OAuth App that SWACTORY_GITHUB_CLIENT_ID names."
        case "device_flow_disabled":
            return "The OAuth App that SWACTORY_GITHUB_CLIENT_ID names doesn't have Enable Device Flow ticked."
        case error:
            description = str(answer.get("error_description") or error)[:300]
            return f"GitHub refused the sign-in: {description}"


def start_sign_in() -> SignIn:
    """Ask GitHub for the codes that sign the controller in.

    This and `finish_sign_in` can take a while, so don't call them in a transaction.
    """
    answer = _post_login("login/device/code", {"client_id": settings.SWACTORY_GITHUB_CLIENT_ID, "scope": SCOPE})
    if "error" in answer:
        raise AccessError(_sign_in_refusal(answer))
    try:
        sign_in = SignIn(
            device_code=str(answer["device_code"]),
            user_code=str(answer["user_code"]),
            verification_uri=str(answer["verification_uri"]),
            expires_in=int(answer["expires_in"]),
            interval=int(answer.get("interval", 5)),
        )
    except (KeyError, ValueError, TypeError) as e:
        raise AccessError(f"GitHub's answer about the sign-in isn't as expected: {e}") from e
    # The page links to it, so it mustn't be a javascript: URL, say.
    if not sign_in.verification_uri.startswith(f"{LOGIN_URL}/"):
        raise AccessError("GitHub's answer about the sign-in isn't as expected: it links to another site.")
    return sign_in


def finish_sign_in(device_code: str, interval: int) -> str | Wait:
    """The token, once someone has entered the user code that came with device_code, or how long to wait."""
    answer = _post_login(
        "login/oauth/access_token",
        {"client_id": settings.SWACTORY_GITHUB_CLIENT_ID, "device_code": device_code, "grant_type": _DEVICE_GRANT},
    )
    match answer.get("error"):
        case None:
            found = answer.get("access_token")
            if not isinstance(found, str) or not _TOKEN.fullmatch(found):
                raise AccessError("GitHub's answer has no token.")
            return found
        case "authorization_pending":
            return Wait(interval)
        case "slow_down":
            # GitHub adds 5 seconds each time, and says what the interval is now.
            try:
                return Wait(int(answer.get("interval", interval + 5)))
            except ValueError, TypeError:
                return Wait(interval + 5)
        case _:
            raise AccessError(_sign_in_refusal(answer))
