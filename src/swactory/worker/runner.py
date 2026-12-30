"""Seeing a job through: running its command, and telling the controller about it."""

import logging
import threading
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, NamedTuple

from swactory.worker import process
from swactory.worker.client import CallError, Controller, Ending, RefusedError
from swactory.worker.repoutils import EnvironmentCache, PreparedRepoutils, PrepareError
from swactory.worker.store import Batch, Store, StoredJob

logger = logging.getLogger(__name__)

# The exit code of a job whose command didn't end by itself, or never started.
NO_EXIT_CODE = 1


class Timing(NamedTuple):
    """How long the worker waits for things, in seconds."""

    # Between looks at a running command, and between sending what it printed.
    step: float = 0.5
    # Between updates when there's nothing to send, which is how soon it learns of a cancellation.
    keepalive: float = 5.0
    # Between claims when there's nothing to do.
    claim: float = 5.0
    # The longest between tries while the controller can't be reached.
    max_backoff: float = 30.0
    # For repoutils to stop its agent, and remove its microVM, before it's killed.
    interrupt: float = 60.0
    # To send what's left when the worker stops. The rest waits for its next start.
    farewell: float = 10.0


class Stop:
    """Whether the worker is to stop. A signal handler sets it, so it's no more than a flag."""

    def __init__(self) -> None:
        self.requested = False

    def request(self, *_: object) -> None:
        self.requested = True


class Backoff:
    """When to call the controller next, waiting longer after each failure in a row."""

    def __init__(self, timing: Timing) -> None:
        self._timing = timing
        self._failures = 0
        self._next = 0.0

    def is_due(self) -> bool:
        return time.monotonic() >= self._next

    def succeeded(self, wait: float = 0.0) -> None:
        self._failures = 0
        self._next = time.monotonic() + wait

    def failed(self) -> None:
        self._next = time.monotonic() + min(self._timing.max_backoff, self._timing.step * 2**self._failures)
        # Bounded, as the power would otherwise grow without end.
        self._failures = min(self._failures + 1, 16)


class Settings(NamedTuple):
    """What the worker's owner decides, whatever the controller asks for."""

    repoutils: Sequence[str]
    isolate: bool
    timing: Timing = Timing()
    allow_repoutils_versions: bool = False
    repoutils_cache: EnvironmentCache | None = None


class Runner:
    """Sees one job through, in a thread of its own."""

    def __init__(self, controller: Controller, store: Store, settings: Settings, stop: Stop, job: StoredJob) -> None:
        self._controller = controller
        self._store = store
        self._settings = settings
        self._timing = settings.timing
        self._stop = stop
        self._job = job
        self._backoff = Backoff(self._timing)
        self._last_sent = time.monotonic()
        self._cancelled = False
        # Whether the controller refused an update, so that the job is no longer this worker's.
        self._refused = False

    def log(self, text: str) -> None:
        """Add a line to the job's log."""
        self._store.add_line(self._job.id, datetime.now(UTC).isoformat(), text)

    def run(self, job: Mapping[str, Any]) -> None:
        """Run a job that was just claimed."""
        settings = self._settings
        try:
            # Validate command and URL before resolving or installing a custom repoutils.
            process.build_command(settings.repoutils, job, isolate=settings.isolate)
            prepared = self._prepare(job)
        except (process.JobError, PrepareError) as e:
            self.log(f"swactory: {e}")
            self._store.end_job(self._job.id, Ending(NO_EXIT_CODE, ""))
        else:
            with prepared:
                if prepared.resolved:
                    self._store.set_repoutils_resolved(self._job.id, prepared.resolved)
                if reason := self._why_stop():
                    self.log(f"swactory: Stopping, as {reason}.")
                    self._store.end_job(self._job.id, Ending(NO_EXIT_CODE, ""))
                else:
                    try:
                        args = process.build_command(prepared.command, job, isolate=settings.isolate)
                        command = process.Command(args, self.log)
                    except (process.JobError, OSError) as e:
                        self.log(f"swactory: {e}")
                        self._store.end_job(self._job.id, Ending(NO_EXIT_CODE, ""))
                    else:
                        self._store.set_process(self._job.id, command.identity)
                        try:
                            self._watch(command)
                        except BaseException:
                            # Such as a full disk. The job is reported when the worker restarts, or else becomes lost.
                            command.stop(self._timing.interrupt)
                            raise
        self._send_rest()

    def _prepare(self, job: Mapping[str, Any]) -> PreparedRepoutils:
        """Resolve and prepare repoutils while keeping the lease alive and watching for cancellation."""
        settings = self._settings
        source = str(job.get("repoutils_source", "bundled"))
        ref = str(job.get("repoutils_ref", ""))
        cache = settings.repoutils_cache
        if cache is None:
            # With no cache directory, there's nowhere to install another version, nor to fall back on.
            if source != "bundled":
                raise process.JobError("This worker only runs its bundled repoutils.")
            return PreparedRepoutils(list(settings.repoutils), "")
        if source == "bundled":
            return cache.prepare(source, ref, self.log, lambda: self._why_stop() is not None)
        result: list[PreparedRepoutils] = []
        error: list[BaseException] = []

        def worker() -> None:
            try:
                result.append(cache.prepare(source, ref, self.log, lambda: self._why_stop() is not None))
            except BaseException as e:
                error.append(e)

        thread = threading.Thread(target=worker, name=f"job {self._job.id} prepare", daemon=True)
        thread.start()
        while thread.is_alive():
            self._send()
            thread.join(self._timing.step)
        if error:
            raise error[0]
        return result[0]

    def resume(self) -> None:
        """Finish a job that the worker had when it last stopped."""
        if not self._job.ended:
            if (left := self._job.process) is not None and process.is_running(left):
                # The worker died without stopping it.
                process.interrupt(left.pid)
                deadline = time.monotonic() + self._timing.interrupt
                while process.is_running(left):
                    if time.monotonic() >= deadline:
                        process.kill_group(left.pid)
                        break
                    time.sleep(self._timing.step)
            self.log("swactory: The worker restarted, which ended this job.")
            self._store.end_job(self._job.id, Ending(NO_EXIT_CODE, ""))
        self._send_rest()

    def _watch(self, command: process.Command) -> None:
        """Send what command prints until it ends, stopping it if need be, and store how it ended."""
        interrupted_at: float | None = None
        killed = False
        while (exit_code := command.poll()) is None:
            self._send()
            if interrupted_at is None:
                if reason := self._why_stop():
                    self.log(f"swactory: Stopping, as {reason}.")
                    command.interrupt()
                    interrupted_at = time.monotonic()
            elif not killed and time.monotonic() >= interrupted_at + self._timing.interrupt:
                self.log("swactory: It didn't stop, so killing it. Check for a microVM that it left behind.")
                command.kill()
                killed = True
            time.sleep(self._timing.step)
        self._store.end_job(self._job.id, Ending(exit_code, command.finish()))

    def _why_stop(self) -> str | None:
        if self._cancelled:
            return "someone cancelled the job"
        if self._refused:
            return "the controller no longer accepts updates for the job"
        if self._stop.requested:
            return "the worker is stopping"
        return None

    def _send_rest(self) -> None:
        """Send everything that's left, for as long as it takes, unless the worker is stopping."""
        deadline: float | None = None
        while not self._refused:
            if self._send():
                return
            if deadline is None and self._stop.requested:
                deadline = time.monotonic() + self._timing.farewell
            if deadline is not None and time.monotonic() >= deadline:
                logger.warning("Job %s: couldn't send the rest, so keeping it for the next start.", self._job.id)
                return
            if not self._backoff.is_due():
                time.sleep(self._timing.step)
        self._store.drop_job(self._job.id)

    def _send(self) -> bool:
        """Send one update, if one is due, and return whether the controller now has the job's ending."""
        if self._refused or not self._backoff.is_due():
            return False
        batch = self._store.batch(self._job.id)
        is_idle = batch == Batch([], None, None)
        if is_idle and time.monotonic() < self._last_sent + self._timing.keepalive:
            return False
        try:
            self._cancelled |= self._controller.update(
                self._job.id, self._job.lease, batch.lines, batch.ending, batch.repoutils_resolved
            )
        except RefusedError as e:
            logger.error("Job %s: the controller refused an update: %s", self._job.id, e)
            self._refused = True
            return False
        except CallError as e:
            logger.warning("Job %s: couldn't reach the controller: %s", self._job.id, e)
            self._backoff.failed()
            return False
        self._backoff.succeeded()
        self._last_sent = time.monotonic()
        self._store.confirm(self._job.id, batch)
        return batch.ending is not None
