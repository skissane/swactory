"""Tests for install/install_worker.py, which uses only the standard library, so these don't use Django either."""

import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import override

import pytest

from install import install_worker

HEAD = "0123456789abcdef0123456789abcdef01234567"
WORKER_INSTALL = f"/usr/bin/uv run --project {install_worker.REPO_DIR} --frozen --no-dev swactory worker-install"


class FakeSystem(install_worker.System):
    """A host that records its commands."""

    def __init__(self, *, uv: str | None = "/usr/bin/uv", status: int = 0) -> None:
        self.uv = uv
        self.status = status
        self.commands: list[str] = []

    @override
    def which(self, command: str) -> str | None:
        return self.uv

    @override
    def output(self, args: Sequence[str]) -> str:
        self.commands.append(" ".join(args))
        return f"{HEAD}\n"

    @override
    def run(self, args: Sequence[str]) -> int:
        self.commands.append(" ".join(args))
        return self.status


def test_installs_the_checkouts_commit_as_a_release(capsys: pytest.CaptureFixture[str]) -> None:
    system = FakeSystem()
    assert install_worker.main([], system) == 0
    assert system.commands == [
        f"git -C {install_worker.REPO_DIR} rev-parse HEAD",
        f"{WORKER_INSTALL} --target {HEAD}",
    ]
    out = capsys.readouterr().out
    assert f"The worker no longer runs from {install_worker.REPO_DIR}, which you can delete." in out
    assert "~/.local/share/swactory-worker/current/.venv/bin/swactory worker-install" in out

    system = FakeSystem(status=3)
    assert install_worker.main([], system) == 3
    assert "no longer runs" not in capsys.readouterr().out


def test_uninstall() -> None:
    system = FakeSystem()
    assert install_worker.main(["--uninstall"], system) == 0
    assert install_worker.main(["--uninstall", "--purge"], system) == 0
    assert system.commands == [f"{WORKER_INSTALL} --uninstall", f"{WORKER_INSTALL} --uninstall --purge"]


@pytest.mark.parametrize(
    ("system", "args", "message"),
    [
        (FakeSystem(uv=None), [], "uv: command not found"),
        (FakeSystem(), ["--purge"], "--purge requires --uninstall"),
    ],
)
def test_errors(capsys: pytest.CaptureFixture[str], system: FakeSystem, args: list[str], message: str) -> None:
    assert install_worker.main(args, system) == 1
    assert message in capsys.readouterr().err
    assert system.commands == []


def test_the_real_system() -> None:
    system = install_worker.System()
    assert system.output([sys.executable, "-c", "print('a')"]) == "a\n"
    with pytest.raises(install_worker.InstallError, match="failed: no"):
        system.output([sys.executable, "-c", "import sys; sys.exit('no')"])
    with pytest.raises(install_worker.InstallError, match="no-such-command: command not found"):
        system.output(["no-such-command"])
    assert system.run([sys.executable, "-c", "import sys; sys.exit(3)"]) == 3
    assert system.which("no-such-command") is None


def test_runs_on_the_hosts_python() -> None:
    """The script runs as a program, with no third-party imports."""
    script = Path(install_worker.__file__)
    assert os.access(script, os.X_OK)
    result = subprocess.run([sys.executable, "-I", str(script), "--help"], capture_output=True, text=True, check=True)
    assert "--uninstall" in result.stdout
