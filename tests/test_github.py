"""Tests of the controller's calls to GitHub, which a server on this machine stands in for."""

import json
import os
import subprocess
import sys
import threading
import time
import urllib.parse
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import override

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client
from django.utils.html import strip_tags
from pytest_django import Settings

from swactory.core import github
from swactory.core.models import GitHubLogin, Portfolio

pytestmark = pytest.mark.django_db


DEVICE_CODE = {"device_code": "the-device-code", "user_code": "ABCD-1234", "expires_in": 900, "interval": 5}


class FakeGitHub(ThreadingHTTPServer):
    """Answers for each path with a status and a body, or a redirect to a URL."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self.server_port}"
        self.requests: list[tuple[str, str | None]] = []
        self.if_none_match: list[str | None] = []
        self.headers: dict[str, str] = {}
        self.answers: dict[str, tuple[int, str]] = {
            "/repos/owner/repo": (200, json.dumps({"full_name": "Owner/Repo"})),
            "/repos/owner/old": (301, f"{self.url}/repositories/1"),
            "/repositories/1": (200, json.dumps({"full_name": "Owner/New"})),
            "/login/device/code": (200, json.dumps(DEVICE_CODE | {"verification_uri": f"{self.url}/login/device"})),
        }
        # The device flow's answers about the token, in turn.
        self.token_answers: list[tuple[int, str]] = []
        self.posts: list[tuple[str, dict[str, list[str]]]] = []
        self.raw_posts: list[tuple[str, str | None, str]] = []


class _Handler(BaseHTTPRequestHandler):
    server: FakeGitHub

    def do_GET(self) -> None:
        self.server.requests.append((self.path, self.headers["Authorization"]))
        self.server.if_none_match.append(self.headers.get("If-None-Match"))
        status, body = self.server.answers.get(self.path, (404, '{"message": "Not Found"}'))
        self.send_response(status)
        if status == 301:
            self.send_header("Location", body)
            body = ""
        for name, value in self.server.headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body.encode())

    def do_POST(self) -> None:
        raw_body = self.rfile.read(int(self.headers["Content-Length"])).decode()
        self.server.raw_posts.append((self.path, self.headers["Authorization"], raw_body))
        fields = urllib.parse.parse_qs(raw_body)
        self.server.posts.append((self.path, fields))
        if self.path == "/login/oauth/access_token":
            status, body = self.server.token_answers.pop(0)
        else:
            status, body = self.server.answers.get(self.path, (404, "Not Found"))
        self.send_response(status)
        if status in (301, 302):
            self.send_header("Location", body)
            body = ""
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body.encode())

    @override
    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> Iterator[FakeGitHub]:
    settings.SWACTORY_GITHUB_TOKEN = "a-token"
    with FakeGitHub() as server:
        monkeypatch.setattr(github, "API_URL", server.url)
        monkeypatch.setattr(github, "LOGIN_URL", server.url)
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        yield server
        server.shutdown()
        thread.join()


def add(client: Client, *names: str) -> str:
    """Add a portfolio of names, and return the page that shows what was wrong, if anything was."""
    return client.post("/portfolios/new/", {"name": "Shop", "add": "\n".join(names)}).content.decode()


def add_in_admin(client: Client, *names: str) -> str:
    fields = {f"repositories-{i}-name": name for i, name in enumerate(names)}
    counts = {"repositories-TOTAL_FORMS": str(len(names)), "repositories-INITIAL_FORMS": "0"}
    return client.post("/admin/core/portfolio/add/", {"name": "Shop", **counts, **fields}).content.decode()


def test_a_repository_that_exists(admin_client: Client, fake: FakeGitHub) -> None:
    add(admin_client, "Owner/Repo", "owner/repo")
    assert Portfolio.objects.get().repositories.get().name == "owner/repo"
    assert fake.requests == [("/repos/owner/repo", "Bearer a-token")]


def test_repositories_that_dont_exist_or_were_renamed(admin_client: Client, fake: FakeGitHub) -> None:
    for page in (
        add(admin_client, "owner/repo", "owner/rpeo", "owner/old"),
        add_in_admin(admin_client, "owner/repo", "owner/rpeo", "owner/old"),
    ):
        assert "owner/rpeo doesn&#x27;t exist on GitHub, or the controller&#x27;s token can&#x27;t see it." in page
        assert "owner/old is now owner/new on GitHub, so add that instead." in page
        assert "owner/repo doesn" not in page
    assert not Portfolio.objects.exists()


def test_the_admin_adds_a_repository_that_exists(admin_client: Client, fake: FakeGitHub) -> None:
    assert "nonsense isn&#x27;t a GitHub repository" in add_in_admin(admin_client, "nonsense")
    assert fake.requests == []
    add_in_admin(admin_client, " https://github.com/Owner/Repo ")
    assert Portfolio.objects.get().repositories.get().name == "owner/repo"


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("fake")
def test_no_transaction_waits_for_github(admin_client: Client, monkeypatch: pytest.MonkeyPatch) -> None:
    """A transaction locks the database, so workers couldn't report while GitHub was slow to answer."""
    in_transaction = []
    ask = github.full_name

    def full_name(repository: str) -> str | None:
        in_transaction.append(connection.in_atomic_block)
        return ask(repository)

    monkeypatch.setattr(github, "full_name", full_name)
    add(admin_client, "owner/repo")
    Portfolio.objects.all().delete()
    add_in_admin(admin_client, "owner/repo")
    assert Portfolio.objects.exists()
    assert in_transaction == [False, False]


@pytest.mark.parametrize(
    ("status", "body", "problem"),
    [
        (401, '{"message": "Bad credentials"}', "GitHub doesn't accept the controller's token."),
        (403, '{"message": "API rate limit exceeded"}', "GitHub answered with HTTP 403: API rate limit exceeded"),
        (502, "<html>", "GitHub answered with HTTP 502."),
        (200, "[]", "GitHub's answer isn't a JSON object."),
        (200, "{}", "GitHub's answer isn't about a repository."),
        (200, "<html>", "GitHub's answer isn't JSON."),
        # The token mustn't go to another server.
        (301, "http://127.0.0.1:1/", "GitHub answered with HTTP 301."),
    ],
)
def test_no_answer_about_a_repository(fake: FakeGitHub, status: int, body: str, problem: str) -> None:
    fake.answers["/repos/owner/repo"] = (status, body)
    assert github.find_problems(["owner/repo", "owner/other"]) == {
        "owner/repo": f"owner/repo couldn't be checked. {problem}",
        "owner/other": f"owner/other couldn't be checked. {problem}",
    }
    assert len(fake.requests) == 1


def test_github_is_unreachable(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    settings.SWACTORY_GITHUB_TOKEN = "a-token"
    monkeypatch.setattr(github, "API_URL", "http://127.0.0.1:1")
    assert "couldn't be checked. GitHub can't be reached:" in github.find_problems(["owner/repo"])["owner/repo"]


def test_without_a_token_only_the_name_is_checked(admin_client: Client, fake: FakeGitHub, settings: Settings) -> None:
    settings.SWACTORY_GITHUB_TOKEN = ""
    add(admin_client, "owner/rpeo")
    assert Portfolio.objects.get().repositories.get().name == "owner/rpeo"
    assert fake.requests == []


def test_the_settings_from_the_environment(tmp_path: Path) -> None:
    """The settings are read in another process, as this one's are already made."""
    file = tmp_path / "token"
    file.write_text("from-a-file\n")
    code = "from swactory import settings; print(settings.SWACTORY_GITHUB_TOKEN)"
    environ = {k: v for k, v in os.environ.items() if not k.startswith("SWACTORY_")}
    environ["SWACTORY_DATA_DIR"] = str(tmp_path)

    def read(**variables: str) -> str:
        return subprocess.run(
            [sys.executable, "-c", code],
            env=environ | variables,
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        ).stdout.strip()

    assert read() == ""
    assert read(SWACTORY_GITHUB_TOKEN="from-a-variable") == "from-a-variable"
    assert read(SWACTORY_GITHUB_TOKEN="x", SWACTORY_GITHUB_TOKEN_FILE=str(file)) == "from-a-file"
    code = "from swactory import settings; print(settings.SWACTORY_GITHUB_CLIENT_ID)"
    assert read() == ""
    assert read(SWACTORY_GITHUB_CLIENT_ID=" Ov23liExample ") == "Ov23liExample"


def test_an_https_proxy(settings: Settings, user: User) -> None:
    """A login form that came through the proxy passes the CSRF check, which compares the origin's scheme."""
    settings.ALLOWED_HOSTS = ["swactory.example.com"]
    settings.CSRF_TRUSTED_ORIGINS = ["https://swactory.example.com"]
    settings.SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    browser = Client(enforce_csrf_checks=True, headers={"host": "swactory.example.com", "x-forwarded-proto": "https"})
    browser.get("/login/")
    data = {
        "username": "simon",
        "password": "a password only for the tests",
        "csrfmiddlewaretoken": browser.cookies["csrftoken"].value,
    }
    assert browser.post("/login/", data, headers={"origin": "https://swactory.example.com"}).status_code == 302


def token_page(client: Client) -> str:
    """The text of the page about the token, on one line."""
    return " ".join(strip_tags(client.get("/github/").content.decode()).split())


def test_the_token_page(admin_client: Client, fake: FakeGitHub, settings: Settings) -> None:
    settings.SWACTORY_GITHUB_TOKEN = "ghp_secret"
    fake.answers["/user"] = (200, json.dumps({"login": "simon", "name": "<b>Simon</b>"}))
    fake.headers = {
        "X-OAuth-Scopes": "read:org, repo",
        "GitHub-Authentication-Token-Expiration": "2030-01-31 09:30:00 UTC",
        "X-RateLimit-Limit": "5000",
        "X-RateLimit-Remaining": "4988",
        "X-RateLimit-Reset": "1893501900",
    }
    page = token_page(admin_client)
    for text in (
        "Status Working",
        "simon (&lt;b&gt;Simon&lt;/b&gt;)",
        "Kind Personal access token (classic)",
        "variable SWACTORY_GITHUB_TOKEN",
        "Expires 31 Jan 2030 09:30 UTC",
        "4988 of 5000 an hour Count resets 1 Jan 2030 12:45 UTC",
    ):
        assert text in page
    assert "Scopes read:org, repo Expires" in page
    assert "ghp_secret" not in admin_client.get("/github/").content.decode()

    fake.headers = {"GitHub-Authentication-Token-Expiration": "2030-01-31 09:30:00 -0800"}
    settings.SWACTORY_GITHUB_TOKEN_FILE = "/etc/token"
    page = token_page(admin_client)
    assert "Scopes None Without the repo scope, it can&#x27;t see private repositories." in page.replace("'", "&#x27;")
    assert "Expires 31 Jan 2030 17:30 UTC" in page
    assert "The file /etc/token" in page
    assert "Requests left" not in page

    fake.headers = {"X-OAuth-Scopes": "", "X-RateLimit-Limit": "5000", "X-RateLimit-Remaining": "1"}
    settings.SWACTORY_GITHUB_TOKEN = "github_pat_secret"
    page = token_page(admin_client)
    assert "list what this kind of token can do" in page
    assert "GitHub gives no expiry date" in page
    assert "1 of 5000 an hour" in page


def test_the_token_page_when_the_token_doesnt_work(admin_client: Client, fake: FakeGitHub) -> None:
    fake.answers["/user"] = (401, "{}")
    page = token_page(admin_client)
    assert "Not working GitHub doesn&#x27;t accept the controller&#x27;s token. Kind Unknown kind of token" in page
    fake.answers["/user"] = (200, "{}")
    assert "Not working GitHub&#x27;s answer about the token isn&#x27;t as expected" in token_page(admin_client)


def test_the_token_page_without_a_token(admin_client: Client) -> None:
    page = token_page(admin_client)
    assert "The controller has no token" in page
    assert "--github-client-id" in page
    assert "Sign in to GitHub" not in page


@pytest.fixture
def signing_in(fake: FakeGitHub, settings: Settings) -> FakeGitHub:
    """GitHub, with an OAuth App to sign in with, and no token in the setting."""
    settings.SWACTORY_GITHUB_TOKEN = ""
    settings.SWACTORY_GITHUB_CLIENT_ID = "the-client-id"
    return fake


def check(client: Client) -> tuple[str, str | None]:
    """The text of the answer to the page's question whether the sign-in has ended, and where it sends the page."""
    response = client.post("/github/sign-in/check/")
    assert response.status_code == 200
    return " ".join(strip_tags(response.content.decode()).split()), response.headers.get("HX-Redirect")


def test_signing_in(admin_client: Client, signing_in: FakeGitHub) -> None:
    assert "Sign in to GitHub" in token_page(admin_client)
    assert admin_client.post("/github/sign-in/").headers["Location"] == "/github/"
    grant = "urn:ietf:params:oauth:grant-type:device_code"
    assert signing_in.posts == [("/login/device/code", {"client_id": ["the-client-id"], "scope": ["repo"]})]
    html = admin_client.get("/github/").content.decode()
    assert "ABCD-1234" in html
    assert f'href="{signing_in.url}/login/device"' in html
    assert 'hx-trigger="every 5s"' in html
    assert "the-device-code" not in html

    signing_in.token_answers = [
        (200, '{"error": "authorization_pending"}'),
        (200, '{"error": "slow_down", "interval": 10}'),
        (200, '{"access_token": "gho_signed", "token_type": "bearer", "scope": "repo"}'),
    ]
    text, redirect = check(admin_client)
    assert "ABCD-1234" in text
    assert redirect is None
    response = admin_client.post("/github/sign-in/check/")
    assert 'hx-trigger="every 10s"' in response.content.decode()
    assert check(admin_client) == ("", "/github/")
    assert signing_in.posts[-1] == (
        "/login/oauth/access_token",
        {"client_id": ["the-client-id"], "device_code": ["the-device-code"], "grant_type": [grant]},
    )
    login = GitHubLogin.objects.get()
    assert (login.token, login.signed_in_by.username if login.signed_in_by else None) == ("gho_signed", "admin")

    signing_in.answers["/user"] = (200, json.dumps({"login": "simon"}))
    signing_in.headers = {"X-OAuth-Scopes": "repo"}
    page = token_page(admin_client)
    for text in ("Status Working", "Kind OAuth token", "Read from Signed in here by admin,", "Sign out"):
        assert text in page
    assert "ABCD-1234" not in page
    assert "gho_signed" not in admin_client.get("/github/").content.decode()
    github.find_problems(["owner/repo"])
    assert signing_in.requests[-1] == ("/repos/owner/repo", "Bearer gho_signed")

    assert admin_client.post("/github/sign-out/").headers["Location"] == "/github/"
    assert not GitHubLogin.objects.exists()
    assert "Sign in to GitHub" in token_page(admin_client)


@pytest.mark.parametrize(
    ("answer", "problem"),
    [
        ((200, '{"error": "expired_token"}'), "The code expired before anyone entered it on GitHub."),
        ((200, '{"error": "access_denied"}'), "Someone cancelled the sign-in on GitHub."),
        (
            (400, '{"error": "unsupported_grant_type", "error_description": "<b>No</b>"}'),
            "refused the sign-in: <b>No</b>",
        ),
        ((200, '{"access_token": "not a token"}'), "GitHub's answer has no token."),
        ((502, "<html>"), "GitHub answered with HTTP 502."),
        ((200, "[]"), "GitHub's answer isn't a JSON object."),
    ],
)
def test_a_sign_in_that_fails(
    admin_client: Client, signing_in: FakeGitHub, answer: tuple[int, str], problem: str
) -> None:
    admin_client.post("/github/sign-in/")
    signing_in.token_answers = [answer]
    response = admin_client.post("/github/sign-in/check/")
    assert problem.replace("<", "&lt;").replace(">", "&gt;").replace("'", "&#x27;") in response.content.decode()
    assert "Sign in to GitHub" in response.content.decode()
    assert not GitHubLogin.objects.exists()
    # The session forgot the sign-in, so the page offers to start again.
    assert "ABCD-1234" not in token_page(admin_client)


def test_a_sign_in_that_expired(admin_client: Client, signing_in: FakeGitHub) -> None:
    admin_client.post("/github/sign-in/")
    session = admin_client.session
    session["github_sign_in"]["expires_at"] = time.time() - 1
    session.save()
    text, redirect = check(admin_client)
    assert "The code expired before anyone entered it on GitHub." in text
    assert redirect is None
    assert [path for path, _ in signing_in.posts] == ["/login/device/code"]


def test_cancelling_a_sign_in(admin_client: Client, signing_in: FakeGitHub) -> None:
    admin_client.post("/github/sign-in/")
    assert admin_client.post("/github/sign-in/cancel/").headers["Location"] == "/github/"
    assert "ABCD-1234" not in token_page(admin_client)


@pytest.mark.parametrize(
    ("answer", "problem"),
    [
        ((200, '{"error": "device_flow_disabled"}'), "doesn't have Enable Device Flow ticked"),
        ((401, '{"error": "incorrect_client_credentials"}'), "GitHub doesn't know the OAuth App"),
        ((404, "Not Found"), "GitHub answered with HTTP 404."),
        ((200, "{}"), "GitHub's answer about the sign-in isn't as expected"),
        ((200, "<html>"), "GitHub's answer isn't JSON."),
        # Nothing in the device flow redirects.
        ((302, "http://127.0.0.1:1/"), "GitHub answered with HTTP 302."),
        ((200, json.dumps(DEVICE_CODE | {"verification_uri": "javascript:alert(1)"})), "it links to another site"),
    ],
)
def test_a_sign_in_that_cant_start(
    admin_client: Client, signing_in: FakeGitHub, answer: tuple[int, str], problem: str
) -> None:
    signing_in.answers["/login/device/code"] = answer
    page = " ".join(strip_tags(admin_client.post("/github/sign-in/").content.decode()).split())
    assert problem.replace("'", "&#x27;") in page
    assert "Sign in to GitHub" in page
    assert "github_sign_in" not in admin_client.session


def test_github_is_unreachable_for_a_sign_in(
    admin_client: Client, signing_in: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(github, "LOGIN_URL", "http://127.0.0.1:1")
    assert "GitHub can&#x27;t be reached:" in admin_client.post("/github/sign-in/").content.decode()


def test_slowing_down_without_saying_how_much(admin_client: Client, signing_in: FakeGitHub) -> None:
    admin_client.post("/github/sign-in/")
    signing_in.token_answers = [(200, '{"error": "slow_down", "interval": "soon"}')]
    assert 'hx-trigger="every 10s"' in admin_client.post("/github/sign-in/check/").content.decode()


def test_the_setting_comes_before_a_sign_in(admin_client: Client, signing_in: FakeGitHub, settings: Settings) -> None:
    login = GitHubLogin.objects.create(token="gho_signed")
    assert str(login) == "The controller's GitHub login"
    assert github.token() == "gho_signed"
    settings.SWACTORY_GITHUB_TOKEN = "ghp_setting"
    assert github.token() == "ghp_setting"
    page = token_page(admin_client)
    assert "variable SWACTORY_GITHUB_TOKEN" in page
    assert "Sign out" not in page
    assert admin_client.post("/github/sign-in/").status_code == 403


def test_signing_in_needs_an_oauth_app(admin_client: Client, fake: FakeGitHub, settings: Settings) -> None:
    settings.SWACTORY_GITHUB_TOKEN = ""
    for path in ("/github/sign-in/", "/github/sign-in/check/"):
        assert admin_client.post(path).status_code == 403
    assert fake.posts == []


@pytest.mark.usefixtures("user")
def test_only_staff_can_see_the_token_page(client: Client, settings: Settings) -> None:
    settings.SWACTORY_GITHUB_CLIENT_ID = "the-client-id"
    client.login(username="simon", password="a password only for the tests")
    assert client.get("/github/").status_code == 403
    for path in ("/github/sign-in/", "/github/sign-in/check/", "/github/sign-in/cancel/", "/github/sign-out/"):
        assert client.post(path).status_code == 403
    assert 'href="/github/"' not in client.get("/").content.decode()


def test_graphql_sends_query_and_variables(fake: FakeGitHub) -> None:
    fake.answers["/graphql"] = (200, json.dumps({"data": {"viewer": {"login": "simon"}}}))
    result = github.graphql("query ($x: Int!) { viewer { login } }", {"x": 1})
    assert result == {"data": {"viewer": {"login": "simon"}}}
    assert len(fake.raw_posts) == 1
    path, auth, raw_body = fake.raw_posts[0]
    assert path == "/graphql"
    assert auth == "Bearer a-token"
    assert json.loads(raw_body) == {"query": "query ($x: Int!) { viewer { login } }", "variables": {"x": 1}}

    # Without variables, the key is omitted.
    github.graphql("query { viewer { login } }")
    assert json.loads(fake.raw_posts[1][2]) == {"query": "query { viewer { login } }"}


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (401, '{"message": "Bad credentials"}', "GitHub doesn't accept the controller's token."),
        (403, '{"message": "API rate limit exceeded"}', "GitHub answered with HTTP 403: API rate limit exceeded"),
        (502, "<html>", "GitHub answered with HTTP 502."),
        (200, "<html>", "GitHub's answer isn't JSON."),
        (200, "[]", "GitHub's answer isn't a JSON object."),
        (200, "{}", "GitHub's GraphQL answer has neither data nor errors."),
        (302, "http://127.0.0.1:1/", "GitHub answered with HTTP 302."),
    ],
)
def test_graphql_errors(fake: FakeGitHub, status: int, body: str, expected: str) -> None:
    fake.answers["/graphql"] = (status, body)
    with pytest.raises(github.AccessError, match=expected):
        github.graphql("query { viewer { login } }")


def test_graphql_unreachable(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    settings.SWACTORY_GITHUB_TOKEN = "a-token"
    monkeypatch.setattr(github, "API_URL", "http://127.0.0.1:1")
    with pytest.raises(github.AccessError, match="GitHub can't be reached:"):
        github.graphql("query { viewer { login } }")


def test_get_conditional_etag_and_304(fake: FakeGitHub) -> None:
    fake.headers["ETag"] = 'W/"abc123"'
    fake.answers["/repos/owner/repo/actions/workflows?per_page=100"] = (200, json.dumps({"workflows": []}))
    first = github.get_conditional("repos/owner/repo/actions/workflows?per_page=100")
    assert first == github.ConditionalResponse(not_modified=False, data={"workflows": []}, etag='W/"abc123"')
    assert fake.if_none_match == [None]

    fake.answers["/repos/owner/repo/actions/workflows?per_page=100"] = (304, "")
    second = github.get_conditional("repos/owner/repo/actions/workflows?per_page=100", etag=first.etag)
    assert second == github.ConditionalResponse(not_modified=True, data=None, etag='W/"abc123"')
    assert fake.if_none_match == [None, 'W/"abc123"']


def test_get_conditional_errors(fake: FakeGitHub) -> None:
    with pytest.raises(github.NotFoundError):
        github.get_conditional("repos/owner/missing/actions/workflows")
    fake.answers["/repos/owner/repo/actions/workflows"] = (403, '{"message": "Forbidden"}')
    with pytest.raises(github.AccessError, match="HTTP 403: Forbidden"):
        github.get_conditional("repos/owner/repo/actions/workflows")


def test_list_environments(fake: FakeGitHub) -> None:
    fake.answers["/repos/owner/repo/environments?per_page=100"] = (
        200,
        json.dumps({"environments": [{"name": "staging"}, {"name": "production"}, {"name": "staging"}]}),
    )
    assert github.list_environments("owner/repo") == ["production", "staging"]
    fake.answers["/repos/owner/empty/environments?per_page=100"] = (200, json.dumps({}))
    assert github.list_environments("owner/empty") == []


def test_dispatch_workflow(fake: FakeGitHub) -> None:
    run_url = f"{fake.url}/owner/repo/actions/runs/999"
    fake.answers["/repos/owner/repo/actions/workflows/42/dispatches"] = (200, json.dumps({"html_url": run_url}))
    returned = github.dispatch_workflow("owner/repo", 42, ref="main", inputs={"env": "staging"})
    assert returned == run_url
    path, auth, raw_body = fake.raw_posts[0]
    assert path == "/repos/owner/repo/actions/workflows/42/dispatches"
    assert auth == "Bearer a-token"
    assert json.loads(raw_body) == {"ref": "main", "return_run_details": True, "inputs": {"env": "staging"}}

    # 204 No Content and non-GitHub html_url both fall back to "".
    fake.answers["/repos/owner/repo/actions/workflows/deploy.yml/dispatches"] = (204, "")
    assert github.dispatch_workflow("owner/repo", "deploy.yml", ref="main") == ""
    assert json.loads(fake.raw_posts[1][2]) == {"ref": "main", "return_run_details": True}

    fake.answers["/repos/owner/repo/actions/workflows/42/dispatches"] = (
        200,
        json.dumps({"html_url": "https://evil.example/run"}),
    )
    assert github.dispatch_workflow("owner/repo", 42, ref="main") == ""

    fake.answers["/repos/owner/repo/actions/workflows/42/dispatches"] = (
        403,
        json.dumps({"message": "Resource not accessible by personal access token"}),
    )
    with pytest.raises(github.AccessError, match="Resource not accessible by personal access token"):
        github.dispatch_workflow("owner/repo", 42, ref="main")


def test_workflow_calls_when_github_is_unreachable(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    settings.SWACTORY_GITHUB_TOKEN = "a-token"
    monkeypatch.setattr(github, "API_URL", "http://127.0.0.1:1")
    with pytest.raises(github.AccessError, match="GitHub can't be reached:"):
        github.get_conditional("repos/owner/repo/actions/workflows")
    with pytest.raises(github.AccessError, match="GitHub can't be reached:"):
        github.dispatch_workflow("owner/repo", 42, ref="main")
