import http.server
import json
import shutil
import signal
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any, NamedTuple, override

import pytest

from swactory.cli import main as cli
from swactory.protocol import WorkerSettings
from swactory.worker import install, main
from swactory.worker.client import (
    CallError,
    ClaimReply,
    Controller,
    HeartbeatReply,
    RefusedError,
    ServiceToken,
    TokenError,
)
from swactory.worker.process import CF_ACCESS_CLIENT_ID_VARIABLE, CF_ACCESS_CLIENT_SECRET_VARIABLE, TOKEN_VARIABLE
from swactory.worker.repoutils import EnvironmentCache
from swactory.worker.runner import Backoff, Settings, Stop, Timing
from swactory.worker.store import Store

ARGS = ["worker", "--repoutils", "true"]


class Answer(NamedTuple):
    status: int
    body: bytes = b"{}"
    location: str | None = None


class Server:
    """A controller that gives the same answer to every call."""

    def __init__(self) -> None:
        self.answer = Answer(200)
        self.bodies: list[dict[str, Any]] = []
        self.paths: list[str] = []
        self.headers: list[dict[str, str]] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                outer.paths.append(self.path)
                outer.headers.append({name.lower(): value for name, value in self.headers.items()})
                outer.bodies.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(outer.answer.status)
                if outer.answer.location is not None:
                    self.send_header("Location", outer.answer.location)
                self.end_headers()
                self.wfile.write(outer.answer.body)

            do_GET = do_POST

            @override
            def log_message(self, *args: object) -> None:
                pass

        self.http = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_port}"


@pytest.fixture
def server() -> Iterator[Server]:
    server = Server()
    with server.http:
        thread = threading.Thread(target=server.http.serve_forever, args=(0.02,))
        thread.start()
        yield server
        server.http.shutdown()
        thread.join()


@pytest.fixture(autouse=True)
def _signals() -> Iterator[None]:
    """Puts back the signal handlers that the worker replaces."""
    before = {number: signal.getsignal(number) for number in (signal.SIGINT, signal.SIGTERM)}
    yield
    for number, handler in before.items():
        signal.signal(number, handler)


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        (Answer(401), TokenError),
        (Answer(409, b"no"), RefusedError),
        (Answer(422), RefusedError),
        (Answer(502), CallError),
        (Answer(200, b"<html>"), CallError),
        (Answer(200, b"[]"), CallError),
    ],
)
def test_a_failed_call(server: Server, answer: Answer, error: type[Exception]) -> None:
    server.answer = answer
    with pytest.raises(error):
        Controller(server.url, "token").heartbeat()


def test_a_redirect_isnt_followed(server: Server) -> None:
    server.answer = Answer(302, location=f"{server.url}/elsewhere")
    with pytest.raises(CallError):
        Controller(server.url, "token").heartbeat()
    assert server.paths == ["/api/worker/heartbeat"]


def test_a_service_token_is_sent(server: Server) -> None:
    server.answer = Answer(200, b'{"name": "w"}')
    Controller(server.url, "token", ServiceToken("id.access", "secret")).heartbeat()
    Controller(server.url, "token").heartbeat()
    with_token, without = server.headers
    assert with_token["authorization"] == "Bearer token"
    assert with_token["user-agent"] == "swactory-worker"
    assert with_token["cf-access-client-id"] == "id.access"
    assert with_token["cf-access-client-secret"] == "secret"
    assert "cf-access-client-id" not in without
    assert "cf-access-client-secret" not in without


def test_a_service_token_alone(server: Server) -> None:
    server.answer = Answer(200, b'{"name": "w"}')
    Controller(server.url, None, ServiceToken("id.access", "secret")).heartbeat()
    (headers,) = server.headers
    assert "authorization" not in headers
    assert headers["cf-access-client-id"] == "id.access"
    server.answer = Answer(401)
    with pytest.raises(TokenError, match="check that the worker has its client ID"):
        Controller(server.url, None, ServiceToken("id.access", "secret")).heartbeat()


def test_cloudflare_access_sends_the_worker_to_its_login_page(server: Server) -> None:
    server.answer = Answer(302, location="https://team.cloudflareaccess.com/cdn-cgi/access/login/swactory.example.com")
    with pytest.raises(CallError, match="Cloudflare Access didn't let this worker through"):
        Controller(server.url, "token").heartbeat()


def test_an_unreachable_controller() -> None:
    with pytest.raises(CallError):
        # Nothing can listen on port 0.
        Controller("http://127.0.0.1:0", "token").heartbeat()


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--controller", "ftp://example.com"], "must be an http or https URL"),
        (["--controller", "http://example.com"], "must use https"),
        (["--controller", "https://example.com", "--jobs", "2"], "unrecognized arguments"),
        (["--controller", "https://example.com", "--isolate"], "unrecognized arguments"),
        (["--controller", "https://example.com", "--on-host"], "unrecognized arguments"),
        (["--controller", "https://example.com", "--repoutils", "no-such-command"], "can't find repoutils"),
    ],
)
def test_bad_options(args: list[str], message: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        cli([*ARGS, *args])
    assert message in capsys.readouterr().err


def test_no_token(server: Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(TOKEN_VARIABLE, raising=False)
    monkeypatch.delenv(CF_ACCESS_CLIENT_ID_VARIABLE, raising=False)
    monkeypatch.delenv(CF_ACCESS_CLIENT_SECRET_VARIABLE, raising=False)
    args = [*ARGS, "--controller", server.url]
    assert cli(args) == 1
    assert cli([*args, "--token-file", str(tmp_path / "missing")]) == 1
    assert server.paths == []


@pytest.mark.parametrize("variable", [CF_ACCESS_CLIENT_ID_VARIABLE, CF_ACCESS_CLIENT_SECRET_VARIABLE])
def test_half_a_service_token(
    server: Server, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, variable: str
) -> None:
    monkeypatch.setenv(TOKEN_VARIABLE, "token")
    monkeypatch.delenv(CF_ACCESS_CLIENT_ID_VARIABLE, raising=False)
    monkeypatch.delenv(CF_ACCESS_CLIENT_SECRET_VARIABLE, raising=False)
    monkeypatch.setenv(variable, "value")
    assert cli([*ARGS, "--controller", server.url]) == 1
    assert "or neither" in caplog.text
    assert server.paths == []


def test_a_service_token_without_a_token(
    server: Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.delenv(TOKEN_VARIABLE, raising=False)
    monkeypatch.setenv(CF_ACCESS_CLIENT_ID_VARIABLE, "id.access")
    monkeypatch.setenv(CF_ACCESS_CLIENT_SECRET_VARIABLE, "secret")
    server.answer = Answer(401)
    assert cli([*ARGS, "--controller", server.url, "--directory", str(tmp_path)]) == 1
    assert "doesn't accept this worker's service token" in caplog.text
    assert "authorization" not in server.headers[0]


def test_a_refused_token(server: Server, tmp_path: Path) -> None:
    (tmp_path / "token").write_text("token\n")
    server.answer = Answer(401)
    assert (
        cli([*ARGS, "--controller", server.url, "--token-file", str(tmp_path / "token"), "--directory", str(tmp_path)])
        == 1
    )


def test_running(server: Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The worker starts though the controller is down, and stops on a signal. Only one can use a directory."""
    monkeypatch.setenv(TOKEN_VARIABLE, "token")
    monkeypatch.setenv(CF_ACCESS_CLIENT_ID_VARIABLE, "id.access")
    monkeypatch.setenv(CF_ACCESS_CLIENT_SECRET_VARIABLE, "secret")
    server.answer = Answer(502)
    args = [*ARGS, "--controller", server.url, "--directory", str(tmp_path)]
    called = 0

    def work(*_args: object, **_kwargs: object) -> None:
        nonlocal called
        assert signal.getsignal(signal.SIGINT) not in (signal.SIG_IGN, signal.default_int_handler)
        called += 1

    monkeypatch.setattr(EnvironmentCache, "_detect_bundled_version", lambda self: "")
    monkeypatch.setattr(main, "work", work)
    assert cli(args) == 0
    store = Store(tmp_path)
    assert cli(args) == 1
    store.close()
    assert cli(args) == 0
    assert server.bodies[0] == {}
    assert called == 2
    assert server.headers[0]["cf-access-client-id"] == "id.access"


def test_the_bundled_repoutils_by_default(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The worker runs the repoutils next to its own Python, which uv.lock pins, not whatever is on PATH."""
    bin_dir = tmp_path / "a venv" / "bin"
    bin_dir.mkdir(parents=True)
    repoutils = bin_dir / "repoutils"
    repoutils.write_text("#!/bin/sh\n")
    repoutils.chmod(0o755)
    monkeypatch.setattr(sys, "executable", str(bin_dir / "python"))
    args = main._parse_args(["--controller", "https://example.com"])
    assert args.repoutils == [str(repoutils)]
    repoutils.unlink()
    with pytest.raises(SystemExit):
        main._parse_args(["--controller", "https://example.com"])


def test_cache_directory_and_required_uv(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cache_dir = tmp_path / "repoutils-cache"
    args = main._parse_args(
        [
            "--controller",
            "https://example.com",
            "--repoutils",
            "true",
            "--repoutils-cache-dir",
            str(cache_dir),
        ]
    )
    assert args.repoutils_cache_dir == cache_dir

    real_which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name: None if name == "uv" else real_which(name))
    with pytest.raises(SystemExit):
        main._parse_args(["--controller", "https://example.com", "--repoutils", "true"])
    assert "needs uv on PATH" in capsys.readouterr().err


def test_version_on_heartbeat_and_claim(server: Server) -> None:
    target = "b" * 40
    server.answer = Answer(
        200,
        json.dumps(
            {
                "name": "box",
                "enabled": True,
                "job": None,
                "settings": {"max_jobs": 2, "isolate": False},
                "upgrade_target": target,
            }
        ).encode(),
    )
    controller = Controller(server.url, "token", version={"sha": "a" * 40, "repoutils_version": "0.7.1"})
    hb = controller.heartbeat(settings_error="err", initial_settings=WorkerSettings(3, True), upgrade_error="boom")
    cl = controller.claim("lease")
    assert (hb.name, hb.enabled, hb.settings, hb.upgrade_target) == ("box", True, WorkerSettings(2, False), target)
    assert (cl.job, cl.settings, cl.upgrade_target) == (None, WorkerSettings(2, False), target)
    report = {"sha": "a" * 40, "repoutils_version": "0.7.1"}
    assert server.bodies == [
        {
            **report,
            "settings_error": "err",
            "initial_settings": {"max_jobs": 3, "isolate": True},
            "upgrade_error": "boom",
        },
        {**report, "lease": "lease"},
    ]


def test_linger_off_on_each_report(server: Server) -> None:
    server.answer = Answer(200, b'{"name":"box","job":null,"settings":{"max_jobs":1,"isolate":true}}')
    off = [True, False]
    controller = Controller(server.url, "token", linger_off=lambda: off.pop(0))
    controller.heartbeat()
    controller.claim("lease")
    assert server.bodies == [{"linger_off": True}, {"lease": "lease"}]


@pytest.mark.parametrize(
    "body",
    [
        b'{"name":"box","settings":"bad"}',
        b'{"name":"box","settings":{"max_jobs":true,"isolate":true}}',
        b'{"name":"box","settings":{"max_jobs":1,"isolate":"yes"}}',
        b'{"name":"box","upgrade_target":"short"}',
        b'{"name":"box","upgrade_target":123}',
    ],
)
def test_malformed_settings_reply(server: Server, body: bytes) -> None:
    server.answer = Answer(200, body)
    with pytest.raises(CallError):
        Controller(server.url, "token").heartbeat()


def test_older_controller_without_settings(server: Server) -> None:
    server.answer = Answer(200, b'{"name":"box","job":null}')
    controller = Controller(server.url, "token")
    hb = controller.heartbeat()
    cl = controller.claim("lease")
    assert (hb.settings, hb.upgrade_target) == (None, None)
    assert (cl.settings, cl.upgrade_target) == (None, None)


def test_check_settings() -> None:
    assert main.check_settings(WorkerSettings(1, True), system="linux", machine="x86_64") is None
    assert main.check_settings(WorkerSettings(1, True), system="darwin", machine="arm64") is None
    assert main.check_settings(WorkerSettings(1, False), system="darwin", machine="x86_64") is None
    assert "Apple silicon" in (main.check_settings(WorkerSettings(1, True), system="darwin", machine="x86_64") or "")
    assert "Max jobs" in (main.check_settings(WorkerSettings(0, False), system="linux", machine="x86_64") or "")
    assert "Max jobs" in (main.check_settings(WorkerSettings(99, False), system="linux", machine="x86_64") or "")


def _installed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Run the worker as if from an installed release in tmp_path, returning its migrated settings file."""
    monkeypatch.setenv(TOKEN_VARIABLE, "token")
    monkeypatch.setenv("HOME", str(tmp_path))
    release = install.Paths().releases_dir / ("a" * 40)
    monkeypatch.setattr(main, "__file__", str(release / "src/swactory/worker/main.py"))
    monkeypatch.setattr(EnvironmentCache, "_detect_bundled_version", lambda self: "")
    monkeypatch.setattr(main, "work", lambda *_args, **_kwargs: None)
    migrated = install.Paths().migrated_settings_file
    migrated.parent.mkdir(parents=True)
    migrated.write_text(json.dumps({"max_jobs": 2, "isolate": False}))
    return migrated


def test_migrated_settings_sent_and_removed(server: Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    migrated = _installed(monkeypatch, tmp_path)
    server.answer = Answer(200, b'{"name":"box","enabled":true,"settings":{"max_jobs":2,"isolate":false}}')
    state = tmp_path / "state"
    assert cli([*ARGS, "--controller", server.url, "--directory", str(state)]) == 0
    assert server.bodies == [{"sha": "a" * 40, "upgrades": True, "initial_settings": {"max_jobs": 2, "isolate": False}}]
    assert not migrated.exists()
    store = Store(state)
    try:
        assert store.get_settings() == WorkerSettings(2, False)
    finally:
        store.close()


def test_migrated_settings_kept_for_an_older_controller(
    server: Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    migrated = _installed(monkeypatch, tmp_path)
    used: list[WorkerSettings | None] = []
    monkeypatch.setattr(main, "work", lambda *_args, state, **_kwargs: used.append(state.current))
    # A controller from before #52 sends no settings, and ignores initial ones.
    server.answer = Answer(200, b'{"name":"box"}')
    assert cli([*ARGS, "--controller", server.url, "--directory", str(tmp_path / "state")]) == 0
    assert migrated.exists()
    assert used == [WorkerSettings(2, False)]


def test_a_worker_from_a_checkout_ignores_migrated_settings(
    server: Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    migrated = _installed(monkeypatch, tmp_path)
    monkeypatch.setattr(main, "__file__", str(tmp_path / "checkout/src/swactory/worker/main.py"))
    server.answer = Answer(200, b'{"name":"box","settings":{"max_jobs":1,"isolate":true}}')
    assert cli([*ARGS, "--controller", server.url, "--directory", str(tmp_path / "state")]) == 0
    assert server.bodies == [{}]
    assert migrated.exists()


def test_refused_cached_settings(tmp_path: Path) -> None:
    store = Store(tmp_path)
    try:
        store.set_settings(WorkerSettings(1, True))
        state = main._SettingsState(store, None, check=lambda _s: "No microVMs here.")
        assert (state.current, state.error) == (None, "No microVMs here.")
    finally:
        store.close()


def test_refused_default_settings_from_an_older_controller(tmp_path: Path) -> None:
    store = Store(tmp_path)
    try:
        state = main._SettingsState(store, None, check=lambda _s: "No microVMs here.")
        assert state.apply(None) is True
        assert (state.current, state.error) == (None, "No microVMs here.")
        # Still refused, so nothing new to report.
        assert state.apply(None) is False
    finally:
        store.close()


class _RefusingController(Controller):
    def __init__(self) -> None:
        super().__init__("http://127.0.0.1:1", "token")

    @override
    def heartbeat(
        self,
        *,
        settings_error: str = "",
        initial_settings: WorkerSettings | None = None,
        upgrade_error: str = "",
    ) -> HeartbeatReply:
        raise RefusedError("HTTP 403")


class _UnreachableController(Controller):
    def __init__(self) -> None:
        super().__init__("http://127.0.0.1:1", "token")

    @override
    def claim(
        self,
        lease: str,
        *,
        settings_error: str = "",
        initial_settings: WorkerSettings | None = None,
        upgrade_error: str = "",
    ) -> ClaimReply:
        raise CallError("connection refused")


def test_an_unreachable_claim_backs_off(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    store = Store(tmp_path)
    try:
        state = main._SettingsState(store, None)
        state.apply(WorkerSettings(1, False))
        upg = main._UpgradeState(None, None)
        backoff = Backoff(Timing())
        settings = Settings(["true"], False, EnvironmentCache(tmp_path / "cache", ["true"]))
        main._claim(_UnreachableController(), store, settings, Stop(), main._Threads(), backoff, state, upg)
        assert not backoff.is_due()
        assert "Couldn't claim a job: connection refused" in caplog.text
    finally:
        store.close()


def test_initial_settings_without_a_file(tmp_path: Path) -> None:
    store = Store(tmp_path)
    try:
        state = main._SettingsState(store, None, initial=WorkerSettings(2, False))
        state.apply(WorkerSettings(2, False))
        assert state.pending_initial is None
    finally:
        store.close()


def test_a_refused_heartbeat_backs_off(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    store = Store(tmp_path)
    try:
        state = main._SettingsState(store, None)
        upg = main._UpgradeState(None, None)
        backoff = Backoff(Timing())
        settings = Settings(["true"], True, EnvironmentCache(tmp_path / "cache", ["true"]))
        main._heartbeat(_RefusingController(), state, upg, settings, main._Threads(), backoff)
        assert not backoff.is_due()
        assert "The controller refused a heartbeat: HTTP 403" in caplog.text
    finally:
        store.close()


@pytest.mark.parametrize("content", ["not-json", "[]", '{"max_jobs": 0, "isolate": true}'])
def test_malformed_migrated_settings_ignored(tmp_path: Path, content: str) -> None:
    path = tmp_path / install.MIGRATED_SETTINGS_FILE
    path.write_text(content)
    assert main._read_migrated_settings(path) is None


@pytest.mark.parametrize("linger_off", [False, True])
def test_installed_worker_report(
    server: Server,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    linger_off: bool,
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(install, "linger_off", lambda: linger_off)
    monkeypatch.setenv(TOKEN_VARIABLE, "token")
    monkeypatch.setenv("HOME", str(tmp_path))
    release = install.Paths().releases_dir / ("a" * 40)
    monkeypatch.setattr(main, "__file__", str(release / "src/swactory/worker/main.py"))
    monkeypatch.setattr(EnvironmentCache, "_detect_bundled_version", lambda self: "1.2.3")
    server.answer = Answer(401)
    assert cli([*ARGS, "--controller", server.url, "--directory", str(tmp_path / "state")]) == 1
    report = {"sha": "a" * 40, "upgrades": True, "repoutils_version": "1.2.3"}
    assert server.bodies == [report | {"linger_off": True} if linger_off else report]
    assert ("Linger is off" in caplog.text) is linger_off
