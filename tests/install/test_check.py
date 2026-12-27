"""Tests for install.py --check."""

import contextlib
import io
import json
import threading
from collections.abc import Sequence
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, override

import pytest

from install import install

VALUES = {
    "SWACTORY_WEB_PORT": "8387",
}


def container(service: str, state: str = "running", health: str = "", exit_code: int = 0) -> dict[str, Any]:
    return {
        "Service": service,
        "Name": f"swactory-{service}-1",
        "State": state,
        "Health": health,
        "ExitCode": exit_code,
    }


HEALTHY = [container("migrate", "exited"), container("web", health="healthy")]
STARTING = [container("migrate", "exited"), container("web", health="starting")]


def ps(containers: Sequence[dict[str, Any]]) -> str:
    return "".join(json.dumps(c) + "\n" for c in containers)


SS = """LISTEN 0      4096       127.0.0.1:8387       0.0.0.0:*
LISTEN 0      4096         0.0.0.0:22         0.0.0.0:*
LISTEN 0      4096       127.0.0.53%lo:53     0.0.0.0:*
"""


class CheckSystem(install.System):
    """A host with an installed stack, whose commands give canned output."""

    def __init__(
        self,
        *,
        values: dict[str, str] | None = VALUES,
        containers: Sequence[Sequence[dict[str, Any]]] = (HEALTHY,),
        ss: str = SS,
        http: tuple[int, str] = (200, '{"status": "ok"}'),
        active: bool = True,
        failing: Sequence[str] = (),
    ) -> None:
        self.values = values
        self.containers = list(containers)
        self.ss = ss
        self.http = http
        self.active = active
        self.failing = failing
        self.clock = 0.0
        self.commands: list[str] = []

    def _next(self, outputs: list[Any]) -> Any:
        """Each round takes the next output, and the last repeats."""
        return outputs.pop(0) if len(outputs) > 1 else outputs[0]

    @override
    def run(self, args: Sequence[str], *, timeout: float = 60, show_output: bool = False) -> str:
        command = " ".join(args).removeprefix("/usr/bin/")
        self.commands.append(command)
        if any(part in command for part in self.failing):
            raise install.InstallError(f"`{command}` failed")
        match command.split():
            case ["docker", "compose", *_, "ps", "--all", "--format", "json"]:
                return ps(self._next(self.containers))
            case ["ss", "-Hltn"]:
                return self.ss
            case _:
                raise AssertionError(command)

    @override
    def succeeds(self, args: Sequence[str]) -> bool:
        assert list(args) == ["systemctl", "is-active", "--quiet", "swactory"]
        return self.active

    @override
    def which(self, command: str) -> str | None:
        return f"/usr/bin/{command}"

    @override
    def is_root(self) -> bool:
        return True

    @override
    def read_env_file(self, path: Path) -> dict[str, str] | None:
        return self.values

    @override
    def now(self) -> float:
        return self.clock

    @override
    def sleep(self, seconds: float) -> None:
        self.clock += seconds

    @override
    def http_get(self, url: str) -> tuple[int, str]:
        assert url == "http://127.0.0.1:8387/healthz/"
        return self.http


def run_check(system: CheckSystem, *args: str) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        status = install.main(["--check", *args], system, install.Paths())
    return status, stdout.getvalue(), stderr.getvalue()


def test_check_passes() -> None:
    status, stdout, stderr = run_check(CheckSystem())
    assert status == 0, stderr
    assert stdout.splitlines() == [
        "OK       Service: active",
        "OK       Containers: migrate exited 0, web healthy",
        "OK       Web port: port 8387 listening on loopback only",
        "OK       Web UI: http://127.0.0.1:8387/healthz/: 200 OK",
        "All 4 checks passed",
    ]


def test_check_waits_for_pending_checks() -> None:
    migrating = [container("migrate", "running"), container("web", health="starting")]
    starting = [container("migrate", "exited"), container("web", health="starting")]
    system = CheckSystem(containers=[migrating, starting, starting, HEALTHY])
    status, stdout, stderr = run_check(system)
    assert status == 0, stderr
    assert stdout.splitlines()[:3] == [
        "Waiting: Containers (migrate running; web starting)",
        "Waiting: Containers (web starting)",
        "OK       Service: active",
    ]
    assert system.clock == 3 * install.CHECK_POLL


class StartingWebSystem(CheckSystem):
    """/healthz/ times out the first time, as it does while gunicorn starts."""

    timed_out = False

    @override
    def http_get(self, url: str) -> tuple[int, str]:
        if not self.timed_out:
            self.timed_out = True
            return 0, "timed out"
        return super().http_get(url)


def test_check_waits_for_the_web_ui_while_web_is_starting() -> None:
    starting = [container("migrate", "exited"), container("web", health="starting")]
    system = StartingWebSystem(containers=[starting, HEALTHY])
    status, stdout, stderr = run_check(system)
    assert status == 0, stderr
    assert stdout.splitlines()[0] == (
        "Waiting: Containers (web starting); Web UI (http://127.0.0.1:8387/healthz/: timed out)"
    )
    assert system.clock == install.CHECK_POLL


def test_check_web_ui_fails_once_web_has_started() -> None:
    system = CheckSystem(http=(0, "timed out"))
    status, stdout, _ = run_check(system)
    assert status == 1
    assert "FAILED   Web UI: http://127.0.0.1:8387/healthz/: timed out" in stdout
    assert system.clock == 0


def test_check_gives_up_waiting() -> None:
    system = CheckSystem(containers=[STARTING])
    status, stdout, stderr = run_check(system, "--wait", "40")
    assert status == 1
    assert stdout.count("Waiting:") == 1
    assert "PENDING  Containers: web starting" in stdout
    assert stderr == "install.py: error: 1 of 4 checks failed\n"
    assert system.clock == 40


def test_check_stops_waiting_at_a_failure() -> None:
    system = CheckSystem(containers=[STARTING], active=False)
    status, stdout, _ = run_check(system)
    assert status == 1
    assert "FAILED   Service: not active" in stdout
    assert system.clock == 0


def test_check_with_the_stack_down() -> None:
    down = [container("migrate", "exited", exit_code=1)]
    system = CheckSystem(containers=[down], http=(0, "Connection refused"))
    status, stdout, _ = run_check(system)
    assert status == 1
    assert "FAILED   Containers: migrate exited (exit status 1); web missing" in stdout
    assert "FAILED   Web UI: http://127.0.0.1:8387/healthz/: Connection refused" in stdout


def test_check_when_commands_fail() -> None:
    system = CheckSystem(failing=["ps --all", "ss -Hltn"])
    status, stdout, _ = run_check(system)
    assert status == 1
    assert "FAILED   Containers: docker compose ps failed:" in stdout
    assert "FAILED   Web port: ss failed:" in stdout


def test_check_needs_an_install() -> None:
    status, _, stderr = run_check(CheckSystem(values=None))
    assert status == 1
    assert "not installed" in stderr


@pytest.mark.parametrize("flag", ["--uninstall", "--dry-run"])
def test_check_alone(flag: str) -> None:
    status, _, stderr = run_check(CheckSystem(), flag)
    assert status == 1
    assert "--check can't be used with --uninstall or --dry-run" in stderr


def test_parse_compose_ps_list() -> None:
    assert install.parse_compose_ps(json.dumps(HEALTHY)).keys() == {"migrate", "web"}


@pytest.mark.parametrize(
    ("containers", "status", "detail"),
    [
        (HEALTHY, install.OK, "migrate exited 0, web healthy"),
        ([], install.FAILED, "migrate missing; web missing"),
        (
            [
                container("migrate", "exited"),
                container("web", health="unhealthy"),
            ],
            install.FAILED,
            "web unhealthy",
        ),
        (
            [container("migrate", "exited"), container("web")],
            install.FAILED,
            "web has no health status",
        ),
        (
            [container("migrate", "running"), container("web", "created")],
            install.FAILED,
            "web created",
        ),
    ],
)
def test_check_containers(containers: list[dict[str, Any]], status: str, detail: str) -> None:
    result = install.check_containers({c["Service"]: c for c in containers})
    assert (result.status, result.detail) == (status, detail)


def test_web_port() -> None:
    assert install.listening_hosts(SS, 8387) == ["127.0.0.1"]
    assert install.listening_hosts("LISTEN 0 4096 [::1]:8387 [::]:*\nLISTEN 0 4096 *:8387 *:*\nshort\n", 8387) == [
        "::1",
        "*",
    ]
    assert install.check_web_port(["127.0.0.1", "::1"], 8387).status == install.OK
    assert install.check_web_port([], 8387).status == install.OK
    result = install.check_web_port(["127.0.0.1", "0.0.0.0", "*"], 8387)
    assert result.detail == "port 8387 listening on non-loopback 0.0.0.0, *"


def test_check_web() -> None:
    assert install.check_web(503, '{"status": "error"}', "url").detail == 'url: HTTP 503: {"status": "error"}'


def test_system_http_get() -> None:
    system = install.System()
    status, reason = system.http_get("http://127.0.0.1:9/")
    assert status == 0
    assert reason


@pytest.mark.parametrize("status", [200, 503])
def test_system_http_get_answers(status: int) -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(status)
            self.end_headers()
            self.wfile.write(b"body")

        @override
        def log_message(self, format: str, *args: Any) -> None:
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.handle_request)
        thread.start()
        assert install.System().http_get(f"http://127.0.0.1:{server.server_port}/") == (status, "body")
        thread.join()


def test_system_clock() -> None:
    system = install.System()
    before = system.now()
    system.sleep(0.01)
    assert system.now() > before
