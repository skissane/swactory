"""Tests for detached worker self-upgrades (`swactory.worker.upgrade`)."""

import json
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

from swactory.protocol import MAX_UPGRADE_ERROR_LENGTH
from swactory.worker import process, upgrade

TARGET = "0123456789abcdef0123456789abcdef01234567"


def test_start_upgrade_linux(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", "/custom/bin:/usr/bin")
    monkeypatch.setenv(process.TOKEN_VARIABLE, "secret-token")
    monkeypatch.setenv(process.CF_ACCESS_CLIENT_SECRET_VARIABLE, "secret-cf")
    upgrade.write_result(tmp_path, upgrade.UpgradeResult(TARGET, 1, "stale"))

    completed = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
    with mock.patch.object(subprocess, "run", return_value=completed) as run:
        assert upgrade.start_upgrade(TARGET, tmp_path, system="linux") is None

    assert not upgrade.result_path(tmp_path).exists()
    cmd = run.call_args.args[0]
    assert cmd[:5] == [
        "systemd-run",
        "--user",
        "--collect",
        f"--unit={upgrade.UNIT}",
        "--setenv=PATH=/custom/bin:/usr/bin",
    ]
    assert cmd[5] == "--"
    assert cmd[6:] == [
        str(Path(sys.executable).parent / "swactory"),
        "worker-upgrade",
        "--target",
        TARGET,
        "--directory",
        str(tmp_path),
    ]
    env = run.call_args.kwargs["env"]
    assert process.TOKEN_VARIABLE not in env
    assert process.CF_ACCESS_CLIENT_SECRET_VARIABLE not in env


def test_start_upgrade_linux_without_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PATH", raising=False)
    completed = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
    with mock.patch.object(subprocess, "run", return_value=completed) as run:
        assert upgrade.start_upgrade(TARGET, tmp_path, system="linux") is None
    assert run.call_args.args[0][4] == "--"


def test_start_upgrade_linux_errors(tmp_path: Path) -> None:
    with (
        mock.patch.object(subprocess, "run", side_effect=FileNotFoundError),
        pytest.raises(upgrade.UpgradeLaunchError, match="systemd-run: command not found"),
    ):
        upgrade.start_upgrade(TARGET, tmp_path, system="linux")

    with (
        mock.patch.object(subprocess, "run", side_effect=OSError("boom")),
        pytest.raises(upgrade.UpgradeLaunchError, match="Couldn't run systemd-run: boom"),
    ):
        upgrade.start_upgrade(TARGET, tmp_path, system="linux")

    failed = subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="Failed to connect to bus")
    with (
        mock.patch.object(subprocess, "run", return_value=failed),
        pytest.raises(upgrade.UpgradeLaunchError, match="Failed to connect to bus"),
    ):
        upgrade.start_upgrade(TARGET, tmp_path, system="linux")


def test_start_upgrade_macos(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(process.TOKEN_VARIABLE, "secret-token")
    fake_proc = mock.MagicMock(spec=subprocess.Popen)
    with mock.patch.object(subprocess, "Popen", return_value=fake_proc) as popen:
        assert upgrade.start_upgrade(TARGET, tmp_path, system="darwin") is fake_proc
    assert popen.call_args.args[0] == [
        str(Path(sys.executable).parent / "swactory"),
        "worker-upgrade",
        "--target",
        TARGET,
        "--directory",
        str(tmp_path),
    ]
    assert popen.call_args.kwargs["start_new_session"] is True
    assert popen.call_args.kwargs["close_fds"] is True
    assert process.TOKEN_VARIABLE not in popen.call_args.kwargs["env"]

    with (
        mock.patch.object(subprocess, "Popen", side_effect=OSError("no exec")),
        pytest.raises(upgrade.UpgradeLaunchError, match="Couldn't start worker-upgrade: no exec"),
    ):
        upgrade.start_upgrade(TARGET, tmp_path, system="darwin")


def test_start_upgrade_rejects_bad_sha(tmp_path: Path) -> None:
    with pytest.raises(upgrade.UpgradeLaunchError, match="Invalid upgrade target"):
        upgrade.start_upgrade("short", tmp_path, system="linux")


def test_run_upgrade_success_and_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(process.TOKEN_VARIABLE, "secret-token")

    def fake_ok(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        assert args[1:] == ["worker-install", "--target", TARGET]
        assert process.TOKEN_VARIABLE not in kwargs["env"]
        kwargs["stdout"].write(b"Installed release.\n")
        return subprocess.CompletedProcess(args=args, returncode=0)

    with mock.patch.object(subprocess, "run", side_effect=fake_ok):
        assert upgrade.run_upgrade(["--target", TARGET, "--directory", str(tmp_path)]) == 0
    assert stat.S_IMODE(upgrade.log_path(tmp_path).stat().st_mode) == 0o600
    assert stat.S_IMODE(upgrade.result_path(tmp_path).stat().st_mode) == 0o600
    assert upgrade.read_result(tmp_path) == upgrade.UpgradeResult(TARGET, 0, "")

    def fake_fail(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        kwargs["stdout"].write(b"Downloading...\nswactory worker-install: error: HTTP 404\n")
        return subprocess.CompletedProcess(args=args, returncode=1)

    with mock.patch.object(subprocess, "run", side_effect=fake_fail):
        assert upgrade.run_upgrade(["--target", TARGET, "--directory", str(tmp_path)]) == 1
    result = upgrade.read_result(tmp_path)
    assert result is not None
    assert (result.target, result.exit_code) == (TARGET, 1)
    assert "HTTP 404" in result.error


def test_run_upgrade_bad_sha_and_oserror(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert upgrade.run_upgrade(["--target", "bad", "--directory", str(tmp_path)]) == 2
    assert "not a full commit SHA" in capsys.readouterr().err

    with mock.patch.object(subprocess, "run", side_effect=OSError("missing binary")):
        assert upgrade.run_upgrade(["--target", TARGET, "--directory", str(tmp_path)]) == 1
    result = upgrade.read_result(tmp_path)
    assert result == upgrade.UpgradeResult(TARGET, 1, "missing binary")


def test_format_error_and_read_result(tmp_path: Path) -> None:
    missing = tmp_path / "missing.log"
    assert upgrade.format_error(missing, 2) == "worker-install exited with status 2."

    empty = tmp_path / "empty.log"
    empty.write_text("\n   \n")
    assert upgrade.format_error(empty, 3) == "worker-install exited with status 3."

    long_log = tmp_path / "long.log"
    long_log.write_text("x" * (MAX_UPGRADE_ERROR_LENGTH + 200) + "\n")
    formatted = upgrade.format_error(long_log, 1)
    assert len(formatted) == MAX_UPGRADE_ERROR_LENGTH
    assert formatted.startswith("...")

    assert upgrade.read_result(tmp_path) is None
    upgrade.result_path(tmp_path).write_text("not-json")
    assert upgrade.read_result(tmp_path) is None
    upgrade.result_path(tmp_path).write_text(json.dumps(["wrong"]))
    assert upgrade.read_result(tmp_path) is None
    upgrade.result_path(tmp_path).write_text(json.dumps({"target": "bad", "exit_code": 1, "error": "x"}))
    assert upgrade.read_result(tmp_path) is None


def test_upgrade_state_edge_cases(tmp_path: Path) -> None:
    from swactory.worker.main import _UpgradeState  # noqa: PLC0415

    # Startup result matching own_sha (succeeded upgrade) is cleaned up without setting pending_error.
    upgrade.write_result(tmp_path, upgrade.UpgradeResult(TARGET, 0, ""))
    upg = _UpgradeState(TARGET, tmp_path)
    assert upg.pending_error == ""
    assert not upgrade.result_path(tmp_path).exists()

    # macOS process exits non-zero without writing a result file.
    fake_proc = mock.MagicMock(spec=subprocess.Popen)
    fake_proc.poll.return_value = 9
    now = [100.0]
    upg = _UpgradeState("a" * 40, tmp_path, timeout=10.0, clock=lambda: now[0])
    upg.apply(TARGET)
    assert upg.tick(0, lambda _t, _d: fake_proc) is False
    assert upg.tick(0, lambda _t, _d: fake_proc) is True
    assert "exited with status 9 without writing a result" in upg.pending_error
    assert upg.launched_target is None


def test_upgrade_state_waits_for_a_slow_upgrade(tmp_path: Path) -> None:
    from swactory.worker.main import _UpgradeState  # noqa: PLC0415

    now = [100.0]
    running = [True]
    upg = _UpgradeState("a" * 40, tmp_path, timeout=10.0, clock=lambda: now[0], running=lambda _p: running[0])
    upg.apply(TARGET)
    assert upg.tick(0, lambda _t, _d: None) is False
    # Still running after the timeout, so it keeps waiting instead of taking jobs that its restart would interrupt.
    now[0] = 111.0
    assert upg.tick(0, lambda _t, _d: None) is False
    assert (upg.launched_target, upg.is_upgrading, upg.pending_error) == (TARGET, True, "")
    # Gone without a result, once another timeout has passed.
    running[0] = False
    now[0] = 115.0
    assert upg.tick(0, lambda _t, _d: None) is False
    now[0] = 122.0
    assert upg.tick(0, lambda _t, _d: None) is True
    assert "stopped without writing a result" in upg.pending_error
    assert upg.launched_target is None


def test_upgrade_state_finished_without_restart(tmp_path: Path) -> None:
    from swactory.worker.main import _UpgradeState  # noqa: PLC0415

    now = [100.0]
    fake_proc = mock.MagicMock(spec=subprocess.Popen)
    fake_proc.poll.return_value = 0
    upg = _UpgradeState("a" * 40, tmp_path, timeout=10.0, clock=lambda: now[0], running=upgrade.is_running)
    upg.apply(TARGET)
    assert upg.tick(0, lambda _t, _d: fake_proc) is False
    upgrade.write_result(tmp_path, upgrade.UpgradeResult(TARGET, 0, ""))
    assert upg.tick(0, lambda _t, _d: fake_proc) is False
    now[0] = 111.0
    assert upg.tick(0, lambda _t, _d: fake_proc) is True
    assert "finished without restarting the worker" in upg.pending_error


def test_is_running() -> None:
    fake_proc = mock.MagicMock(spec=subprocess.Popen)
    fake_proc.poll.return_value = None
    assert upgrade.is_running(fake_proc)
    fake_proc.poll.return_value = 1
    assert not upgrade.is_running(fake_proc)
    for code, expected in ((0, True), (3, False)):
        completed: subprocess.CompletedProcess[bytes] = subprocess.CompletedProcess(args=[], returncode=code)
        with mock.patch.object(subprocess, "run", return_value=completed) as run:
            assert upgrade.is_running(None) is expected
        assert run.call_args.args[0] == ["systemctl", "--user", "is-active", "--quiet", upgrade.UNIT]
    with mock.patch.object(subprocess, "run", side_effect=FileNotFoundError):
        assert not upgrade.is_running(None)


def test_upgrade_state_apply_edge_cases(tmp_path: Path) -> None:
    from swactory.worker.main import _UpgradeState  # noqa: PLC0415

    # A checkout worker, with no directory, clears its error once the controller has it.
    upg = _UpgradeState(None, None)
    assert upg.apply(TARGET) is True
    assert upg.pending_error
    assert upg.apply(None) is False
    assert upg.pending_error == ""

    # Once launched, a cancelled request leaves the upgrade to finish.
    upg = _UpgradeState("a" * 40, tmp_path, running=lambda _p: True)
    upg.apply(TARGET)
    upg.tick(0, lambda _t, _d: None)
    assert upg.apply(None) is False
    assert upg.launched_target == TARGET


def test_a_newer_target_waits_for_the_older_error(tmp_path: Path) -> None:
    from swactory.worker.main import _UpgradeState  # noqa: PLC0415

    newer = "f" * 40
    launched: list[str] = []

    def launch(target: str, _directory: Path) -> None:
        launched.append(target)

    upg = _UpgradeState("a" * 40, tmp_path, running=lambda _p: True)
    upg.apply(TARGET)
    upg.tick(0, launch)
    # The controller retargets while the first upgrade runs, and then the first fails.
    upg.apply(newer)
    upgrade.write_result(tmp_path, upgrade.UpgradeResult(TARGET, 1, "uv sync failed"))
    assert upg.tick(0, launch) is True
    # The newer one doesn't start until the error has gone to the controller, which then clears the target.
    assert upg.tick(0, launch) is False
    assert launched == [TARGET]
    assert upg.apply(None) is False
    assert upg.tick(0, launch) is False
    assert launched == [TARGET]
