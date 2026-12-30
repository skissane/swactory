"""Tests for install/install_worker.py, which uses only the standard library, so these don't use Django either."""

import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import override
from unittest import mock

import pytest

from install import install_worker


class FakeSystem(install_worker.System):
    """A host that records its commands, and answers the questions."""

    def __init__(
        self,
        *,
        root: bool = False,
        uv: str | None = "/usr/bin/uv",
        controller: str = "https://swactory.example.com",
        token: str = "swactory_worker_abc-1",
        client_id: str = "0123abcd.access",
        client_secret: str = "c0ffee",
    ) -> None:
        self.root = root
        self.uv = uv
        self.controller = controller
        self.token = token
        self.client_id = client_id
        self.client_secret = client_secret
        self.questions = 0
        self.commands: list[str] = []

    @override
    def is_root(self) -> bool:
        return self.root

    @override
    def which(self, command: str) -> str | None:
        return self.uv

    @override
    def run(self, args: Sequence[str]) -> None:
        self.commands.append(" ".join(args))

    @override
    def ask(self, prompt: str) -> str:
        self.questions += 1
        return f" {self.client_id if 'client ID' in prompt else self.controller} "

    @override
    def ask_secret(self, prompt: str) -> str:
        self.questions += 1
        return self.client_secret if "client secret" in prompt else self.token


def main(system: FakeSystem, home: Path, *args: str) -> int:
    return install_worker.main(list(args), system, install_worker.Paths(home))


def test_install_then_upgrade(tmp_path: Path) -> None:
    paths = install_worker.Paths(tmp_path)
    system = FakeSystem()
    assert main(system, tmp_path) == 0
    settings = paths.env_file.read_text()
    assert (
        "\nSWACTORY_CONTROLLER=https://swactory.example.com\nSWACTORY_WORKER_TOKEN=swactory_worker_abc-1\n" in settings
    )
    assert "\nSWACTORY_WORKER_OPTIONS=--isolate\n" in settings
    assert paths.env_file.stat().st_mode & 0o777 == 0o600
    assert paths.unit_file.read_text() == install_worker.render_unit(install_worker.REPO_DIR)
    commands = [
        f"/usr/bin/uv sync --project {install_worker.REPO_DIR} --frozen --no-dev",
        "systemctl --user daemon-reload",
        "systemctl --user enable --quiet swactory-worker",
        "systemctl --user restart swactory-worker",
    ]
    assert system.commands == commands

    paths.env_file.write_text("kept")
    system = FakeSystem()
    assert main(system, tmp_path) == 0
    assert system.questions == 0
    assert system.commands == commands
    assert paths.env_file.read_text() == "kept"


def test_install_with_a_service_token_alone(tmp_path: Path) -> None:
    paths = install_worker.Paths(tmp_path)
    system = FakeSystem(token=" ")
    assert main(system, tmp_path) == 0
    assert system.questions == 4
    values = dict(
        line.split("=", 1) for line in paths.env_file.read_text().splitlines() if line and not line.startswith("#")
    )
    assert values == {
        "SWACTORY_CONTROLLER": "https://swactory.example.com",
        "SWACTORY_WORKER_OPTIONS": "--isolate",
        "SWACTORY_CF_ACCESS_CLIENT_ID": "0123abcd.access",
        "SWACTORY_CF_ACCESS_CLIENT_SECRET": "c0ffee",
    }


def test_settings_need_a_token_or_a_service_token() -> None:
    with pytest.raises(install_worker.InstallError, match="needs a token or a service token"):
        install_worker.render_env_file("https://swactory.example.com", "")


def test_the_unit() -> None:
    unit = install_worker.render_unit(Path("/home/a user/100%/$x"))
    assert (
        'ExecStart="/home/a user/100%%/$$x/.venv/bin/swactory" worker'
        " --controller ${SWACTORY_CONTROLLER} $SWACTORY_WORKER_OPTIONS\n" in unit
    )
    # The default would send SIGTERM to repoutils, which leaves its agent running.
    assert "\nKillMode=mixed\n" in unit


@pytest.mark.parametrize(
    ("system", "args", "message"),
    [
        (FakeSystem(root=True), [], "not as root"),
        (FakeSystem(uv=None), [], "uv: command not found"),
        (FakeSystem(controller="swactory.example.com"), [], "swactory.example.com: not an http or https URL"),
        (FakeSystem(token="two\nlines"), [], "that isn't a worker's token"),
        (FakeSystem(token="", client_id=""), [], "that isn't a service token's client ID and secret"),
        (FakeSystem(token="", client_secret="a=b"), [], "that isn't a service token's client ID and secret"),
        (FakeSystem(), ["--purge"], "--purge requires --uninstall"),
    ],
)
def test_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], system: FakeSystem, args: list[str], message: str
) -> None:
    assert main(system, tmp_path, *args) == 1
    assert message in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []


def test_uninstall(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    paths = install_worker.Paths(tmp_path)
    main(FakeSystem(), tmp_path)
    system = FakeSystem()
    assert main(system, tmp_path, "--uninstall") == 0
    assert system.commands == [
        "systemctl --user disable --now --quiet swactory-worker",
        "systemctl --user daemon-reload",
    ]
    assert not paths.unit_file.exists()
    assert f"Kept {paths.env_file}" in capsys.readouterr().out

    system = FakeSystem()
    assert main(system, tmp_path, "--uninstall", "--purge") == 0
    assert system.commands == []
    assert not paths.env_file.exists()
    assert main(system, tmp_path, "--uninstall") == 0


def test_the_real_system() -> None:
    system = install_worker.System()
    system.run([sys.executable, "-c", ""])
    with pytest.raises(install_worker.InstallError, match="failed: exit status 3"):
        system.run([sys.executable, "-c", "import sys; sys.exit(3)"])
    with pytest.raises(install_worker.InstallError, match="no-such-command: command not found"):
        system.run(["no-such-command"])
    assert system.which("no-such-command") is None
    assert system.is_root() == (os.geteuid() == 0)
    with mock.patch("builtins.input", return_value="a"), mock.patch("getpass.getpass", return_value="b"):
        assert (system.ask("?"), system.ask_secret("?")) == ("a", "b")


def test_runs_on_the_hosts_python() -> None:
    """The script runs as a program, with no third-party imports."""
    script = Path(install_worker.__file__)
    assert os.access(script, os.X_OK)
    result = subprocess.run([sys.executable, "-I", str(script), "--help"], capture_output=True, text=True, check=True)
    assert "--uninstall" in result.stdout
