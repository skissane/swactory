"""The controller's calls to the GitHub API, with the token in the GITHUB_TOKEN setting."""

import http.client
import json
import urllib.error
import urllib.request
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import IO, Any, override

from django.conf import settings

API_URL = "https://api.github.com"
TIMEOUT = 10.0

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


def _get(path: str) -> tuple[dict[str, Any], http.client.HTTPMessage]:
    """The JSON object at path in the API, and the answer's headers."""
    request = urllib.request.Request(
        f"{API_URL}/{path}",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {settings.SWACTORY_GITHUB_TOKEN}",
            "User-Agent": "swactory",
        },
    )
    try:
        with urllib.request.build_opener(_RedirectsInApi).open(request, timeout=TIMEOUT) as response:
            answer: Any = json.load(response)
            headers: http.client.HTTPMessage = response.headers
    except urllib.error.HTTPError as e:
        with e:
            raise (NotFoundError if e.code == 404 else AccessError)(_refusal(e)) from e
    except (OSError, http.client.HTTPException) as e:
        raise AccessError(f"GitHub can't be reached: {e}") from e
    except ValueError as e:
        raise AccessError("GitHub's answer isn't JSON.") from e
    if not isinstance(answer, dict):
        raise AccessError("GitHub's answer isn't a JSON object.")
    return answer, headers


def token_kind() -> str:
    """What kind of token the controller has, which its prefix tells."""
    return next(
        (kind for prefix, kind in _KINDS.items() if settings.SWACTORY_GITHUB_TOKEN.startswith(prefix)),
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
            scopes=scopes if scopes or settings.SWACTORY_GITHUB_TOKEN.startswith(_PREFIXES_WITH_SCOPES) else None,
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
    if not settings.SWACTORY_GITHUB_TOKEN:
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
