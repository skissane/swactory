"""Running repoutils as a subprocess, and stopping it."""

import contextlib
import io
import os
import signal
import subprocess
import threading
from collections.abc import Callable, Mapping, Sequence
from typing import IO, Any

from swactory.protocol import MAX_LINE_LENGTH, MAX_RESULT_LENGTH, parse_target
from swactory.worker.store import Process

# Not for repoutils, nor for the agent it runs.
TOKEN_VARIABLE = "SWACTORY_WORKER_TOKEN"
# The Cloudflare Access service token that gets the worker through to a controller behind Cloudflare Access.
CF_ACCESS_CLIENT_ID_VARIABLE = "SWACTORY_CF_ACCESS_CLIENT_ID"
CF_ACCESS_CLIENT_SECRET_VARIABLE = "SWACTORY_CF_ACCESS_CLIENT_SECRET"
_SECRET_VARIABLES = frozenset({TOKEN_VARIABLE, CF_ACCESS_CLIENT_SECRET_VARIABLE})

# The commands that a worker runs, and whether each takes a pull request. repoutils has others, which it won't.
_COMMANDS = {"plan-issue": False, "implement-issue": False, "review-pr": True}
_CUT = "\n[The rest is cut off.]"
# How long to wait for the output to end once repoutils has.
_OUTPUT_GRACE = 5.0


class JobError(Exception):
    """A job that this worker won't run."""


def clean_env() -> dict[str, str]:
    """The process environment without the worker's own secrets."""
    return {name: value for name, value in os.environ.items() if name not in _SECRET_VARIABLES}


def build_command(repoutils: Sequence[str], job: Mapping[str, Any], *, isolate: bool) -> list[str]:
    """The command line for a job, or JobError.

    It checks the job again, although the controller has too, so that the
    controller can only make this machine run repoutils. The controller's
    portfolios say which repositories it runs for.
    """
    command = str(job["command"])
    target = parse_target(str(job["url"]))
    if command not in _COMMANDS:
        raise JobError(f"This worker doesn't run {command}.")
    if target is None or target.is_pull != _COMMANDS[command]:
        raise JobError(f"{command} can't take {job['url']}.")
    # Each value is joined to its option, so that it can't be taken for another option.
    args = [*repoutils, command, target.url, f"--harness={job['harness']}"]
    if isolate:
        args.append("--isolate")
    elif command != "plan-issue":
        # plan-issue runs on the host unless told otherwise, and has no option for it.
        args.append("--on-host")
    args += [f"--{name}={job[name]}" for name in ("model", "effort") if job[name]]
    args += [f"--{name}" for name in ("plan", "review") if job[name]]
    return args


def start_time(pid: int) -> str:
    """When process pid started, or an empty string if it has ended or there's no telling."""
    try:
        result = subprocess.run(
            ["ps", "-o", "stat=,lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            check=False,
            env={"LC_ALL": "C"},
        )
    except FileNotFoundError:
        # A minimal container may have no ps.
        return ""
    state, _, started = result.stdout.strip().partition(" ")
    # A zombie has ended, but nothing has collected its exit code.
    return "" if state.startswith("Z") else started.strip()


def interrupt(pid: int) -> None:
    """Ask repoutils to stop as Ctrl-C does, so that it stops its agent and cleans up.

    SIGTERM would end repoutils at once, and leave the agent running.
    """
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, signal.SIGINT)


def kill_group(pid: int) -> None:
    """Kill what's left of the process group that pid led."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, signal.SIGKILL)


def is_running(process: Process) -> bool:
    return bool(process.started) and start_time(process.pid) == process.started


class Command:
    """A running repoutils command, which gives each line of its standard error to on_line."""

    def __init__(self, args: Sequence[str], on_line: Callable[[str], None]) -> None:
        # In a session of its own, so that Ctrl-C in the worker's terminal reaches only the worker.
        self._process = subprocess.Popen(
            args,
            env=clean_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        assert self._process.stdout is not None
        assert self._process.stderr is not None
        self._result = ""
        self._readers = [
            threading.Thread(target=self._read_lines, args=(self._process.stderr, on_line), daemon=True),
            threading.Thread(target=self._read_result, args=(self._process.stdout,), daemon=True),
        ]
        for reader in self._readers:
            reader.start()
        self.identity = Process(self._process.pid, start_time(self._process.pid))

    @staticmethod
    def _read_lines(stream: IO[bytes], on_line: Callable[[str], None]) -> None:
        with io.TextIOWrapper(stream, encoding="utf-8", errors="replace") as text:
            while line := text.readline(MAX_LINE_LENGTH):
                on_line(line.rstrip("\r\n"))

    def _read_result(self, stream: IO[bytes]) -> None:
        with io.TextIOWrapper(stream, encoding="utf-8", errors="replace") as text:
            limit = MAX_RESULT_LENGTH - len(_CUT)
            while chunk := text.read(8192):
                # It reads on past the limit, as the command would otherwise block.
                if len(self._result) <= limit:
                    self._result += chunk
            if len(self._result) > limit:
                self._result = self._result[:limit] + _CUT

    def interrupt(self) -> None:
        interrupt(self._process.pid)

    def kill(self) -> None:
        kill_group(self._process.pid)

    def stop(self, timeout: float) -> None:
        """Interrupt it, wait up to timeout seconds for it to end, and then kill it."""
        self.interrupt()
        with contextlib.suppress(subprocess.TimeoutExpired):
            self._process.wait(timeout)
        self.kill()
        self._process.wait()

    def poll(self) -> int | None:
        return self._process.poll()

    def finish(self) -> str:
        """What a command that has ended printed to its standard output."""
        for reader in self._readers:
            reader.join(_OUTPUT_GRACE)
            if reader.is_alive():
                # Something that the command started still has its output open.
                self.kill()
                reader.join(_OUTPUT_GRACE)
        return self._result
