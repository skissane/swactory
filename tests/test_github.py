"""Tests of the controller's calls to GitHub, which a server on this machine stands in for."""

import json
import os
import subprocess
import sys
import threading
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
from swactory.core.models import Portfolio

pytestmark = pytest.mark.django_db


class FakeGitHub(ThreadingHTTPServer):
    """Answers for each path with a status and a body, or a redirect to a URL."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self.server_port}"
        self.requests: list[tuple[str, str | None]] = []
        self.headers: dict[str, str] = {}
        self.answers: dict[str, tuple[int, str]] = {
            "/repos/owner/repo": (200, json.dumps({"full_name": "Owner/Repo"})),
            "/repos/owner/old": (301, f"{self.url}/repositories/1"),
            "/repositories/1": (200, json.dumps({"full_name": "Owner/New"})),
        }


class _Handler(BaseHTTPRequestHandler):
    server: FakeGitHub

    def do_GET(self) -> None:
        self.server.requests.append((self.path, self.headers["Authorization"]))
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

    @override
    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> Iterator[FakeGitHub]:
    settings.SWACTORY_GITHUB_TOKEN = "a-token"
    with FakeGitHub() as server:
        monkeypatch.setattr(github, "API_URL", server.url)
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
    assert "The controller has no token" in token_page(admin_client)


@pytest.mark.usefixtures("user")
def test_only_staff_can_see_the_token_page(client: Client) -> None:
    client.login(username="simon", password="a password only for the tests")
    assert client.get("/github/").status_code == 403
    assert 'href="/github/"' not in client.get("/").content.decode()
