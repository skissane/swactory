"""The `swactory worker` command."""

import argparse
import logging
import os
import shlex
import shutil
import signal
import sys
import threading
import time
import urllib.parse
from collections.abc import Callable
from pathlib import Path

from swactory.worker.client import CallError, Controller, RefusedError, ServiceToken, TokenError
from swactory.worker.process import CF_ACCESS_CLIENT_ID_VARIABLE, CF_ACCESS_CLIENT_SECRET_VARIABLE, TOKEN_VARIABLE
from swactory.worker.repoutils import EnvironmentCache
from swactory.worker.runner import Backoff, Runner, Settings, Stop
from swactory.worker.store import InUseError, Store, StoredJob

logger = logging.getLogger(__name__)

_LOOPBACK = ("localhost", "127.0.0.1", "::1")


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


def work(controller: Controller, store: Store, settings: Settings, stop: Stop, slots: int) -> None:
    """Run jobs, at most slots at once, until stop is requested and they've all stopped."""
    timing = settings.timing
    threads = _Threads()
    for left in store.jobs():
        logger.info("Job %s: finishing what the worker left when it last stopped.", left.id)
        threads.start(f"job {left.id}", Runner(controller, store, settings, stop, left).resume)
    backoff = Backoff(timing)
    while not stop.requested:
        if threads.count() < slots and backoff.is_due():
            _claim(controller, store, settings, stop, threads, backoff)
        else:
            time.sleep(timing.step)
    logger.info("Stopping.")
    while threads.count():
        time.sleep(timing.step)


def _claim(
    controller: Controller, store: Store, settings: Settings, stop: Stop, threads: _Threads, backoff: Backoff
) -> None:
    """Claim a job and start it, if there is one."""
    lease = store.next_lease()
    try:
        job = controller.claim(lease, allow_repoutils_versions=settings.allow_repoutils_versions)
    except RefusedError as e:
        logger.error("The controller refused a claim: %s", e)
        store.drop_lease()
        backoff.failed()
        return
    except CallError as e:
        logger.warning("Couldn't claim a job: %s", e)
        backoff.failed()
        return
    if job is None:
        backoff.succeeded(settings.timing.claim)
        return
    backoff.succeeded()
    job_id = int(job["id"])
    logger.info("Job %s: %s %s", job_id, job["command"], job["url"])
    store.add_job(job_id, lease)
    runner = Runner(controller, store, settings, stop, StoredJob(job_id, lease, None, ended=False))
    threads.start(f"job {job_id}", lambda: runner.run(job))


def _slots(value: str) -> int:
    if not value.isdecimal() or int(value) < 1:
        raise argparse.ArgumentTypeError(f"{value!r} isn't a number of at least 1")
    return int(value)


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
    where = parser.add_mutually_exclusive_group(required=True)
    where.add_argument("--isolate", action="store_true", help="run agents in microVMs, with repoutils' --isolate")
    where.add_argument("--on-host", action="store_true", help="run agents on this machine, with its credentials")
    parser.add_argument("--jobs", type=_slots, default=1, help="how many jobs to run at once (default: %(default)s)")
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
        "--allow-repoutils-versions",
        action="store_true",
        help="allow jobs to choose another repoutils version from PyPI or sjktools/repoutils",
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
    if args.allow_repoutils_versions and shutil.which("uv") is None:
        parser.error("--allow-repoutils-versions needs uv on PATH")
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
    controller = Controller(args.controller, token or None, service_token)
    try:
        logger.info("Connected to %s as %s.", args.controller, controller.heartbeat())
    except (TokenError, RefusedError) as e:
        logger.error("%s", e)
        return 1
    except CallError as e:
        logger.warning("Couldn't reach the controller, so trying again until it's up: %s", e)
    stop = Stop()
    # A handler here also undoes an ignored SIGINT, as a shell's background job inherits.
    # Otherwise repoutils would inherit that too, and there'd be no way to stop it cleanly.
    for number in (signal.SIGINT, signal.SIGTERM):
        signal.signal(number, stop.request)
    try:
        store = Store(args.directory)
    except (InUseError, OSError) as e:
        logger.error("%s", e)
        return 1
    cache = EnvironmentCache(args.repoutils_cache_dir, args.repoutils, allow_custom=args.allow_repoutils_versions)
    settings = Settings(
        args.repoutils,
        args.isolate,
        allow_repoutils_versions=args.allow_repoutils_versions,
        repoutils_cache=cache,
    )
    try:
        work(controller, store, settings, stop, args.jobs)
    finally:
        store.close()
    return 0
