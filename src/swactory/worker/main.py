"""The `swactory worker` command."""

import argparse
import json
import logging
import os
import platform
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

from swactory.protocol import (
    DEFAULT_WORKER_ISOLATE,
    DEFAULT_WORKER_JOBS,
    MAX_UPGRADE_ERROR_LENGTH,
    MAX_WORKER_JOBS,
    MIN_WORKER_JOBS,
    WorkerSettings,
    WorkerVersion,
)
from swactory.worker import install, upgrade
from swactory.worker.client import CallError, Controller, RefusedError, ServiceToken, TokenError
from swactory.worker.process import CF_ACCESS_CLIENT_ID_VARIABLE, CF_ACCESS_CLIENT_SECRET_VARIABLE, TOKEN_VARIABLE
from swactory.worker.repoutils import EnvironmentCache
from swactory.worker.runner import Backoff, Runner, Settings, Stop
from swactory.worker.store import InUseError, Store, StoredJob

logger = logging.getLogger(__name__)

_LOOPBACK = ("localhost", "127.0.0.1", "::1")


def check_settings(settings: WorkerSettings, *, system: str | None = None, machine: str | None = None) -> str | None:
    """Return why this machine can't run with settings, or None if it can."""
    if settings.max_jobs < MIN_WORKER_JOBS or settings.max_jobs > MAX_WORKER_JOBS:
        return f"Max jobs must be between {MIN_WORKER_JOBS} and {MAX_WORKER_JOBS}, got {settings.max_jobs}."
    host_system = sys.platform if system is None else system
    host_machine = platform.machine() if machine is None else machine
    if settings.isolate and host_system == "darwin" and host_machine != "arm64":
        return "Isolated mode needs Apple silicon on macOS; switch this worker to on-host."
    return None


def _read_migrated_settings(path: Path) -> WorkerSettings | None:
    """Read one-shot settings migrated from worker.env, if present and valid."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        logger.warning("Ignoring unreadable %s: %s", path, e)
        return None
    if not isinstance(raw, dict):
        logger.warning("Ignoring malformed %s.", path)
        return None
    max_jobs = raw.get("max_jobs")
    isolate = raw.get("isolate")
    if (
        isinstance(max_jobs, bool)
        or not isinstance(max_jobs, int)
        or max_jobs < MIN_WORKER_JOBS
        or max_jobs > MAX_WORKER_JOBS
        or not isinstance(isolate, bool)
    ):
        logger.warning("Ignoring malformed %s.", path)
        return None
    return WorkerSettings(max_jobs=max_jobs, isolate=isolate)


def _remove_migrated_settings(path: Path) -> None:
    with suppress(OSError):
        path.unlink(missing_ok=True)


class _Threads:
    """The threads that the jobs run in."""

    def __init__(self) -> None:
        self._threads: list[threading.Thread] = []

    def start(self, name: str, target: Callable[[], None]) -> None:
        thread = threading.Thread(target=target, name=name)
        self._threads.append(thread)
        thread.start()

    def count(self) -> int:
        self._threads = [thread for thread in self._threads if thread.is_alive()]
        return len(self._threads)


class _SettingsState:
    """Tracks the worker's live controller settings, refusal error, and pending upgrade migration."""

    def __init__(
        self,
        store: Store,
        migrated: Path | None,
        *,
        initial: WorkerSettings | None = None,
        check: Callable[[WorkerSettings], str | None] = check_settings,
    ) -> None:
        self._store = store
        # The file that worker-install left the settings in, which goes once the controller has them.
        self._migrated = migrated
        self._check = check
        self.pending_initial = initial
        self.error = ""
        self.current: WorkerSettings | None = None
        cached = store.get_settings()
        if cached is not None:
            if (err := self._check(cached)) is None:
                self.current = cached
            else:
                self.error = err
                logger.error("Refusing cached settings %s: %s", cached, err)

    def apply(self, received: WorkerSettings | None) -> bool:
        """Apply settings from a controller reply. Return True if a refusal error was newly raised."""
        if received is None:
            # A controller from before #52, which ignores initial settings, so keep them for when it's upgraded.
            if self.current is None and not self.error:
                fallback = self.pending_initial or WorkerSettings(DEFAULT_WORKER_JOBS, DEFAULT_WORKER_ISOLATE)
                if (err := self._check(fallback)) is None:
                    self.current = fallback
                else:
                    self.error = err
                    return True
            return False
        if self.pending_initial is not None:
            # The controller has them now, and adopts them only if it has no settings of its own for this worker.
            self.pending_initial = None
            if self._migrated is not None:
                _remove_migrated_settings(self._migrated)
        previous_error = self.error
        if (err := self._check(received)) is not None:
            self.error = err
            if err != previous_error:
                logger.error("Refusing controller settings %s: %s", received, err)
                return True
            return False
        if previous_error:
            logger.info(
                "Accepted updated controller settings: max_jobs=%s, isolate=%s.",
                received.max_jobs,
                received.isolate,
            )
        elif self.current != received:
            logger.info("Using controller settings: max_jobs=%s, isolate=%s.", received.max_jobs, received.isolate)
        self.error = ""
        if self.current != received:
            self._store.set_settings(received)
            self.current = received
        return False


class _UpgradeState:
    """Tracks a controller-requested self-upgrade across draining, launching, and error reporting."""

    def __init__(
        self,
        own_sha: str | None,
        directory: Path | None,
        *,
        timeout: float = upgrade.UPGRADE_TIMEOUT,
        clock: Callable[[], float] = time.monotonic,
        running: Callable[[subprocess.Popen[bytes] | None], bool] = upgrade.is_running,
    ) -> None:
        self._own_sha = own_sha
        self._directory = directory
        self._timeout = timeout
        self._clock = clock
        self._running = running
        self.pending_target: str | None = None
        self.launched_target: str | None = None
        self._launched_at: float | None = None
        self._process: subprocess.Popen[bytes] | None = None
        self.pending_error: str = ""
        if directory is not None and (result := upgrade.read_result(directory)) is not None:
            if result.exit_code != 0 and result.target != own_sha:
                self.pending_error = result.error or f"worker-install exited with status {result.exit_code}."
                logger.error("Previous upgrade to %s failed: %s", result.target[:7], self.pending_error)
            else:
                upgrade.remove_result(directory)

    @property
    def is_upgrading(self) -> bool:
        """Whether the worker is draining for or running an upgrade and should not claim new jobs."""
        return self.pending_target is not None or self.launched_target is not None

    def apply(self, target: str | None) -> bool:
        """Record a successful controller reply. Return True if a new error should be sent immediately."""
        if self.pending_error:
            self.pending_error = ""
            if self._directory is not None:
                upgrade.remove_result(self._directory)
        if target is None or target == self._own_sha:
            if self.launched_target is None:
                self.pending_target = None
            return False
        if self.launched_target == target:
            return False
        if self._own_sha is None or self._directory is None:
            self.pending_error = "Worker is not running from an installed release, so it can't upgrade itself."
            logger.error("%s", self.pending_error)
            return True
        if self.pending_target != target:
            logger.info("Upgrade to %s requested; waiting for running jobs to finish.", target[:7])
            self.pending_target = target
        return False

    def tick(
        self,
        active_jobs: int,
        launch: Callable[[str, Path], subprocess.Popen[bytes] | None],
    ) -> bool:
        """Advance upgrade state. Return True if a failure should be reported to the controller immediately."""
        if self.launched_target is not None:
            return self._poll_launched()
        # An earlier upgrade's error goes to the controller first, as it clears whatever target is pending then.
        if self.pending_target is not None and active_jobs == 0 and not self.pending_error:
            assert self._directory is not None
            target = self.pending_target
            logger.info("Starting upgrade to %s.", target[:7])
            try:
                process = launch(target, self._directory)
            except upgrade.UpgradeLaunchError as e:
                logger.error("Couldn't start upgrade to %s: %s", target[:7], e)
                self.pending_target = None
                self.pending_error = str(e)[:MAX_UPGRADE_ERROR_LENGTH]
                return True
            self.pending_target = None
            self.launched_target = target
            self._launched_at = self._clock()
            self._process = process
        return False

    def _poll_launched(self) -> bool:
        assert self.launched_target is not None
        assert self._directory is not None
        code = self._process.poll() if self._process is not None else None
        result = upgrade.read_result(self._directory)
        finished = result is not None and result.target == self.launched_target
        error = ""
        if result is not None and finished and result.exit_code != 0:
            error = result.error or f"worker-install exited with status {result.exit_code}."
        elif not finished and code is not None and code != 0:
            error = f"worker-upgrade exited with status {code} without writing a result."
        elif self._launched_at is not None and self._clock() - self._launched_at >= self._timeout:
            if not finished and self._running(self._process):
                # Giving up now would let the worker take jobs that the upgrade's restart would then interrupt.
                logger.warning("Upgrade to %s is still running; waiting for it.", self.launched_target[:7])
                self._launched_at = self._clock()
                return False
            if finished:
                error = f"Upgrade to {self.launched_target[:7]} finished without restarting the worker."
            else:
                error = f"Upgrade to {self.launched_target[:7]} stopped without writing a result."
        if error:
            logger.error("Upgrade to %s failed: %s", self.launched_target[:7], error)
            self._clear_launched()
            self.pending_error = error
            return True
        return False

    def _clear_launched(self) -> None:
        self.launched_target = None
        self._launched_at = None
        self._process = None


def work(
    controller: Controller,
    store: Store,
    settings: Settings,
    stop: Stop,
    *,
    migrated: Path | None = None,
    check: Callable[[WorkerSettings], str | None] = check_settings,
    state: _SettingsState | None = None,
    upgrade_state: _UpgradeState | None = None,
    launch_upgrade: Callable[[str, Path], subprocess.Popen[bytes] | None] = upgrade.start_upgrade,
) -> None:
    """Run jobs according to the controller's settings until stop is requested and they've all stopped."""
    timing = settings.timing
    threads = _Threads()
    live = state if state is not None else _SettingsState(store, migrated, check=check)
    upg = upgrade_state if upgrade_state is not None else _UpgradeState(None, None)
    for left in store.jobs():
        logger.info("Job %s: finishing what the worker left when it last stopped.", left.id)
        threads.start(f"job {left.id}", Runner(controller, store, settings, stop, left).resume)
    backoff = Backoff(timing)
    while not stop.requested:
        if upg.tick(threads.count(), launch_upgrade):
            backoff.succeeded()
        if backoff.is_due():
            if (
                upg.is_upgrading
                or upg.pending_error
                or live.current is None
                or live.error
                or threads.count() >= live.current.max_jobs
            ):
                _heartbeat(controller, live, upg, settings, threads, backoff)
            else:
                _claim(controller, store, settings, stop, threads, backoff, live, upg)
        else:
            time.sleep(timing.step)
    logger.info("Stopping.")
    while threads.count():
        time.sleep(timing.step)


def _heartbeat(
    controller: Controller,
    state: _SettingsState,
    upg: _UpgradeState,
    settings: Settings,
    threads: _Threads,
    backoff: Backoff,
) -> None:
    """Report settings or upgrade status and pick up updated settings while idle, refused, upgrading, or at capacity."""
    try:
        reply = controller.heartbeat(
            settings_error=state.error,
            initial_settings=state.pending_initial,
            upgrade_error=upg.pending_error,
        )
    except RefusedError as e:
        logger.error("The controller refused a heartbeat: %s", e)
        backoff.failed()
        return
    except CallError as e:
        logger.warning("Couldn't reach the controller: %s", e)
        backoff.failed()
        return
    newly_refused = state.apply(reply.settings)
    new_upgrade_error = upg.apply(reply.upgrade_target)
    if (
        newly_refused
        or new_upgrade_error
        or (
            not upg.is_upgrading
            and not upg.pending_error
            and state.current is not None
            and not state.error
            and threads.count() < state.current.max_jobs
        )
    ):
        backoff.succeeded()
    else:
        backoff.succeeded(settings.timing.claim)


def _claim(
    controller: Controller,
    store: Store,
    settings: Settings,
    stop: Stop,
    threads: _Threads,
    backoff: Backoff,
    state: _SettingsState,
    upg: _UpgradeState,
) -> None:
    """Claim a job and start it, if there is one."""
    assert state.current is not None
    lease = store.next_lease()
    try:
        reply = controller.claim(
            lease,
            settings_error="",
            initial_settings=state.pending_initial,
            upgrade_error=upg.pending_error,
        )
    except RefusedError as e:
        logger.error("The controller refused a claim: %s", e)
        store.drop_lease()
        backoff.failed()
        return
    except CallError as e:
        logger.warning("Couldn't claim a job: %s", e)
        backoff.failed()
        return
    previous_isolate = state.current.isolate
    newly_refused = state.apply(reply.settings)
    new_upgrade_error = upg.apply(reply.upgrade_target)
    job = reply.job
    if job is None:
        backoff.succeeded(0.0 if (newly_refused or new_upgrade_error) else settings.timing.claim)
        return
    backoff.succeeded()
    job_id = int(job["id"])
    logger.info("Job %s: %s %s", job_id, job["command"], job["url"])
    store.add_job(job_id, lease)
    job_isolate = state.current.isolate if not state.error else previous_isolate
    job_settings = settings._replace(isolate=job_isolate)
    runner = Runner(controller, store, job_settings, stop, StoredJob(job_id, lease, None, ended=False))
    threads.start(f"job {job_id}", lambda: runner.run(job))


def _default_directory() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    return Path(base) / "swactory-worker"


def _bundled_repoutils() -> str:
    """The repoutils of the worker's own environment, which uv.lock pins, so that nothing else changes it."""
    return str(Path(sys.executable).parent / "repoutils")


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="swactory worker",
        description="Run the controller's jobs on this machine, with repoutils.",
        epilog=(
            f"The worker's token comes from --token-file, or else from ${TOKEN_VARIABLE}."
            f" Behind Cloudflare Access, set ${CF_ACCESS_CLIENT_ID_VARIABLE} and ${CF_ACCESS_CLIENT_SECRET_VARIABLE}"
            " to a service token's, which is enough without a token if the controller knows its client ID."
        ),
    )
    parser.add_argument("--controller", metavar="URL", required=True, help="the controller's URL")
    parser.add_argument("--token-file", metavar="FILE", type=Path, help="a file that holds the worker's token")
    parser.add_argument(
        "--directory",
        type=Path,
        default=_default_directory(),
        help="where to keep the worker's own database (default: %(default)s)",
    )
    parser.add_argument(
        "--repoutils",
        default=shlex.quote(_bundled_repoutils()),
        metavar="COMMAND",
        help="how to run repoutils (default: the one installed with the worker, %(default)s)",
    )
    parser.add_argument(
        "--repoutils-cache-dir",
        type=Path,
        help="where to cache environments for other repoutils versions, which only this worker may use"
        " (default: repoutils in --directory)",
    )
    parser.add_argument(
        "--allow-http",
        action="store_true",
        help="allow a controller on another machine without HTTPS, which shows the token to the network between them",
    )
    args = parser.parse_args(argv)
    url = urllib.parse.urlsplit(args.controller)
    if url.scheme not in ("http", "https") or not url.hostname:
        parser.error("--controller must be an http or https URL")
    if url.scheme == "http" and url.hostname not in _LOOPBACK and not args.allow_http:
        parser.error("--controller must use https, unless it's on this machine or you pass --allow-http")
    args.repoutils = shlex.split(args.repoutils)
    if not args.repoutils or shutil.which(args.repoutils[0]) is None:
        parser.error("can't find repoutils: install the worker with its repoutils group, or pass --repoutils")
    if shutil.which("uv") is None:
        parser.error("The worker needs uv on PATH")
    if args.repoutils_cache_dir is None:
        # In the worker's own directory, which no other worker can use at the same time,
        # as another worker would remove the environments that this one is building or using.
        args.repoutils_cache_dir = args.directory / "repoutils"
    return args


def _read_token(file: Path | None) -> str:
    token = file.read_text(encoding="utf-8") if file is not None else os.environ.get(TOKEN_VARIABLE, "")
    return token.strip()


def _service_token() -> ServiceToken | None:
    """The Cloudflare Access service token in the environment, if any; ValueError if it's only half there."""
    client_id = os.environ.get(CF_ACCESS_CLIENT_ID_VARIABLE, "").strip()
    client_secret = os.environ.get(CF_ACCESS_CLIENT_SECRET_VARIABLE, "").strip()
    if bool(client_id) != bool(client_secret):
        raise ValueError(f"Set both {CF_ACCESS_CLIENT_ID_VARIABLE} and {CF_ACCESS_CLIENT_SECRET_VARIABLE}, or neither.")
    return ServiceToken(client_id, client_secret) if client_id else None


def main(argv: list[str]) -> int:
    args = _parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stderr)
    try:
        token = _read_token(args.token_file)
    except OSError as e:
        logger.error("Couldn't read the token: %s", e)
        return 1
    try:
        service_token = _service_token()
    except ValueError as e:
        logger.error("%s", e)
        return 1
    if not token and service_token is None:
        logger.error(
            "There's no token: give --token-file, or set %s, or a service token's %s and %s.",
            TOKEN_VARIABLE,
            CF_ACCESS_CLIENT_ID_VARIABLE,
            CF_ACCESS_CLIENT_SECRET_VARIABLE,
        )
        return 1
    cache = EnvironmentCache(args.repoutils_cache_dir, args.repoutils)
    version: WorkerVersion = {}
    # Only an installed worker has settings that worker-install moved out of its worker.env.
    migrated: Path | None = None
    own_sha = install.own_release(install.Paths(), Path(__file__))
    if own_sha:
        version["sha"] = own_sha
        version["upgrades"] = True
        migrated = install.Paths().migrated_settings_file
    if bundled := cache.bundled_version():
        version["repoutils_version"] = bundled
    # Only an installed worker runs as a systemd user service, which linger keeps running while its user is logged out.
    linger_off = install.linger_off if own_sha and sys.platform == "linux" else None
    if linger_off is not None and linger_off():
        logger.warning("Linger is off, so systemd stops the worker whenever you log out: %s", install.ENABLE_LINGER)
    controller = Controller(args.controller, token or None, service_token, version=version, linger_off=linger_off)
    try:
        store = Store(args.directory)
    except (InUseError, OSError) as e:
        logger.error("%s", e)
        return 1
    try:
        initial = _read_migrated_settings(migrated) if migrated is not None else None
        state = _SettingsState(store, migrated, initial=initial)
        upg = _UpgradeState(own_sha, args.directory)
        try:
            reply = controller.heartbeat(
                settings_error=state.error,
                initial_settings=state.pending_initial,
                upgrade_error=upg.pending_error,
            )
        except (TokenError, RefusedError) as e:
            logger.error("%s", e)
            return 1
        except CallError as e:
            logger.warning("Couldn't reach the controller, so trying again until it's up: %s", e)
        else:
            logger.info("Connected to %s as %s.", args.controller, reply.name)
            state.apply(reply.settings)
            upg.apply(reply.upgrade_target)
        stop = Stop()
        # A handler here also undoes an ignored SIGINT, as a shell's background job inherits.
        # Otherwise repoutils would inherit that too, and there'd be no way to stop it cleanly.
        for number in (signal.SIGINT, signal.SIGTERM):
            signal.signal(number, stop.request)
        settings = Settings(
            args.repoutils,
            DEFAULT_WORKER_ISOLATE,
            repoutils_cache=cache,
        )
        work(controller, store, settings, stop, state=state, upgrade_state=upg)
    finally:
        store.close()
    return 0
