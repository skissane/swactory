"""Detached self-upgrade launcher and runner for ``swactory worker``.

Uses nothing from Django or ``swactory.core``.
"""

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path
from typing import NamedTuple

from swactory.protocol import MAX_UPGRADE_ERROR_LENGTH, is_full_sha
from swactory.worker import install
from swactory.worker.process import clean_env

LOG_FILE = "upgrade.log"
RESULT_FILE = "upgrade-result.json"
# How often a still-running worker checks that a detached upgrade that hasn't restarted it is still running.
UPGRADE_TIMEOUT = 600.0
# The transient systemd unit that runs the upgrade on Linux, so that the worker can see whether it's still running.
UNIT = "swactory-worker-upgrade.service"


class UpgradeLaunchError(Exception):
    """Starting the detached upgrade process failed."""


class UpgradeResult(NamedTuple):
    """The outcome of a detached ``swactory worker-upgrade`` run."""

    target: str
    exit_code: int
    error: str


def log_path(directory: Path) -> Path:
    return directory / LOG_FILE


def result_path(directory: Path) -> Path:
    return directory / RESULT_FILE


def read_result(directory: Path) -> UpgradeResult | None:
    """Read the upgrade result from ``directory``, or None if absent or unreadable."""
    try:
        raw = json.loads(result_path(directory).read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    if not isinstance(raw, dict):
        return None
    target = raw.get("target")
    exit_code = raw.get("exit_code")
    error = raw.get("error")
    if (
        not isinstance(target, str)
        or not is_full_sha(target)
        or isinstance(exit_code, bool)
        or not isinstance(exit_code, int)
        or not isinstance(error, str)
    ):
        return None
    return UpgradeResult(target=target, exit_code=exit_code, error=error[:MAX_UPGRADE_ERROR_LENGTH])


def remove_result(directory: Path) -> None:
    """Remove any previous upgrade result file in ``directory``."""
    with suppress(OSError):
        result_path(directory).unlink(missing_ok=True)


def write_result(directory: Path, result: UpgradeResult) -> None:
    """Atomically write ``result`` to ``directory`` with owner-only permissions."""
    payload = json.dumps({"target": result.target, "exit_code": result.exit_code, "error": result.error}) + "\n"
    install.replace_private_file(result_path(directory), payload)


def format_error(path: Path, exit_code: int) -> str:
    """A concise error summary from the tail of ``path``, within ``MAX_UPGRADE_ERROR_LENGTH``."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return f"worker-install exited with status {exit_code}."
    summary = "\n".join(lines[-10:])
    if len(summary) > MAX_UPGRADE_ERROR_LENGTH:
        summary = "..." + summary[-(MAX_UPGRADE_ERROR_LENGTH - 3) :]
    return summary


def _swactory_executable() -> str:
    return str(Path(sys.executable).parent / "swactory")


def start_upgrade(target: str, directory: Path, *, system: str | None = None) -> subprocess.Popen[bytes] | None:
    """Launch ``swactory worker-upgrade`` detached from the worker service.

    On Linux, runs it in a transient user systemd unit, ``UNIT``, with ``systemd-run --user --collect`` so
    restarting ``swactory-worker.service`` doesn't kill it. On macOS, spawns it in a new session, and so a process
    group of its own, which launchd leaves running when it stops the agent. It returns the ``Popen`` handle there so
    the worker can reap it if it exits without restarting the worker.
    """
    if not is_full_sha(target):
        raise UpgradeLaunchError(f"Invalid upgrade target: {target!r}")
    remove_result(directory)
    cmd = [_swactory_executable(), "worker-upgrade", "--target", target, "--directory", str(directory)]
    env = clean_env()
    host_system = sys.platform if system is None else system
    if host_system == "darwin":
        try:
            return subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
                env=env,
            )
        except OSError as e:
            raise UpgradeLaunchError(f"Couldn't start worker-upgrade: {e}"[:MAX_UPGRADE_ERROR_LENGTH]) from e
    systemd_cmd = ["systemd-run", "--user", "--collect", f"--unit={UNIT}"]
    if path_var := env.get("PATH"):
        systemd_cmd.append(f"--setenv=PATH={path_var}")
    systemd_cmd.extend(["--", *cmd])
    try:
        completed = subprocess.run(
            systemd_cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
    except FileNotFoundError as e:
        raise UpgradeLaunchError("systemd-run: command not found") from e
    except OSError as e:
        raise UpgradeLaunchError(f"Couldn't run systemd-run: {e}"[:MAX_UPGRADE_ERROR_LENGTH]) from e
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        message = (
            f"systemd-run failed (exit {completed.returncode}): {detail}"
            if detail
            else f"systemd-run failed (exit {completed.returncode})."
        )
        raise UpgradeLaunchError(message[:MAX_UPGRADE_ERROR_LENGTH])
    return None


def is_running(process: subprocess.Popen[bytes] | None) -> bool:
    """Whether the upgrade that ``start_upgrade`` launched is still running.

    ``process`` is its handle on macOS, or None on Linux, where the transient unit is asked about instead.
    """
    if process is not None:
        return process.poll() is None
    try:
        completed = subprocess.run(
            ["systemctl", "--user", "is-active", "--quiet", UNIT],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env=clean_env(),
            check=False,
        )
    except OSError:
        return False
    return completed.returncode == 0


def _parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="swactory worker-upgrade",
        description="Run worker-install for a target commit and record its output and result.",
        allow_abbrev=False,
    )
    parser.add_argument("--target", required=True, metavar="SHA", help="the full commit SHA to install")
    parser.add_argument("--directory", required=True, type=Path, help="the worker's state directory")
    return parser.parse_args(argv)


def run_upgrade(argv: Sequence[str]) -> int:
    """``swactory worker-upgrade --target SHA --directory DIR``."""
    args = _parse_args(argv)
    target: str = args.target
    directory: Path = args.directory
    if not is_full_sha(target):
        print(f"swactory worker-upgrade: error: --target: {target}: not a full commit SHA", file=sys.stderr)
        return 2
    directory.mkdir(parents=True, exist_ok=True)
    log = log_path(directory)
    try:
        fd = os.open(log, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as output:
            completed = subprocess.run(
                [_swactory_executable(), "worker-install", "--target", target],
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                env=clean_env(),
                check=False,
            )
    except OSError as e:
        write_result(directory, UpgradeResult(target=target, exit_code=1, error=str(e)[:MAX_UPGRADE_ERROR_LENGTH]))
        return 1
    rc = completed.returncode
    error = "" if rc == 0 else format_error(log, rc)
    write_result(directory, UpgradeResult(target=target, exit_code=rc, error=error))
    return rc
