"""The controller's calls to the GitHub API, with the token in the GITHUB_TOKEN setting."""

import http.client
import json
import urllib.error
import urllib.request
from collections.abc import Iterable
from typing import IO, Any, override

from django.conf import settings

API_URL = "https://api.github.com"
TIMEOUT = 10.0


class AccessError(Exception):
    """GitHub couldn't be asked, or didn't answer the question."""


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


def full_name(repository: str) -> str | None:
    """The name, in lower case, that GitHub now knows repository by, or None if the token can't see it."""
    request = urllib.request.Request(
        f"{API_URL}/repos/{repository}",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {settings.GITHUB_TOKEN}",
            "User-Agent": "swactory",
        },
    )
    try:
        with urllib.request.build_opener(_RedirectsInApi).open(request, timeout=TIMEOUT) as response:
            answer: Any = json.load(response)
            return str(answer["full_name"]).lower()
    except urllib.error.HTTPError as e:
        with e:
            if e.code == 404:
                return None
            raise AccessError(_refusal(e)) from e
    except (OSError, http.client.HTTPException) as e:
        raise AccessError(f"GitHub can't be reached: {e}") from e
    except (ValueError, KeyError, TypeError) as e:
        raise AccessError("GitHub's answer isn't about a repository.") from e


def find_problems(repositories: Iterable[str]) -> dict[str, str]:
    """Why each of the repositories that can't be added to a portfolio can't be.

    Without a token there are none, as nothing is checked. This can take a
    while, so don't call it in a transaction, which would stop every worker
    and browser from writing meanwhile.
    """
    problems: dict[str, str] = {}
    if not settings.GITHUB_TOKEN:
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
