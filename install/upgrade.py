#!/usr/bin/env python3
"""Upgrade swactory on this host to main's head, or to another commit.

Installed as ``/usr/local/sbin/swactory-upgrade`` by ``install/install.py``, which
runs it from ``/opt/swactory/current``, the release installed.
It asks GitHub for main's head and checks that CI has published its image, or
takes ``--target``, and runs the current release's ``install.py`` with that
commit's image, passing it every other argument. That copies the commit's
release out of the image and runs it, so no checkout is involved.
With ``--service``, it does so for a request in the upgrade directory, recording ``status.json``.

It uses only the standard library and runs on the host's own Python, so it must
keep working on Python 3.12 (Ubuntu 24.04's): ruff checks it against 3.12.
"""

import argparse
import contextlib
import dataclasses
import fcntl
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# The release this script is part of (``/opt/swactory/releases/<commit>``, through the ``current`` link).
RELEASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_CURRENT = Path("/opt/swactory/current")
REPOSITORY = "skissane/swactory"
IMAGE_REPOSITORY = f"ghcr.io/{REPOSITORY}"
BRANCH = "main"
GITHUB_API = "https://api.github.com"
GHCR = "https://ghcr.io"
GHCR_MANIFEST_ACCEPT = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)
HTTP_TIMEOUT = 30
MAX_RESPONSE_BYTES = 64 * 1024
DEFAULT_UPGRADE_DIR = Path("/var/opt/swactory/upgrade")
DEFAULT_UPGRADE_SCRIPT = Path("/usr/local/sbin/swactory-upgrade")
STATUS_FILE = "status.json"
LOG_FILE = "upgrade.log"
LOCK_FILE = ".lock"
REQUEST_FILE = "request"
FULL_SHA = re.compile(r"[0-9a-f]{40}")
NON_RUNNING_STATES = ("idle", "ok", "failed")


class UpgradeError(Exception):
    """Something stops the upgrade; the message says what, for the user."""


@dataclasses.dataclass(frozen=True)
class Preflight:
    """Whether the host can upgrade, and the commit it runs, recorded in ``status.json``."""

    ok: bool
    head: str | None
    reason: str | None
    checked_at: str

    def to_dict(self) -> dict[str, object]:
        return {"ok": self.ok, "head": self.head, "reason": self.reason, "checked_at": self.checked_at}


def installed_commit(current: Path) -> str | None:
    """The commit of the release ``current`` links to, or None if there's none."""
    if not current.is_dir():
        return None
    name = current.resolve().name
    return name if FULL_SHA.fullmatch(name) else None


class System:
    """Everything upgrade.py reads from or does to the host, so tests can replace it."""

    def is_root(self) -> bool:
        return os.geteuid() == 0

    def http(self, method: str, url: str, headers: Mapping[str, str]) -> tuple[int, bytes]:
        """The status and (start of the) body of an HTTPS request, raising UpgradeError if there's no answer."""
        request = urllib.request.Request(url, headers={"User-Agent": "swactory-upgrade", **headers}, method=method)
        try:
            with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
                return response.status, response.read(MAX_RESPONSE_BYTES)
        except urllib.error.HTTPError as error:
            with error:
                return error.code, b""
        except OSError as error:
            host = urllib.parse.urlsplit(url).hostname
            raise UpgradeError(f"{host}: {getattr(error, 'reason', error)}") from None

    def run_installer(self, script: Path, args: Sequence[str]) -> int:
        """Run ``install.py`` in a fresh Python process and return its exit status."""
        return subprocess.run([sys.executable, str(script), *args]).returncode

    def now(self) -> datetime:
        return datetime.now(UTC)

    def read_text(self, path: Path) -> str | None:
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None

    def write_file(self, path: Path, text: str, mode: int) -> None:
        """Write ``text`` to ``path`` with ``mode`` atomically via a temporary file and rename."""
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.tmp")
        fd = os.open(temporary, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, mode)
        with os.fdopen(fd, "w") as file:
            file.write(text)
        os.chmod(temporary, mode)
        os.replace(temporary, path)

    @contextlib.contextmanager
    def try_lock(self, path: Path) -> Iterator[bool]:
        """Acquire a non-blocking exclusive lock on ``path``, yielding whether it was acquired."""
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            yield False
            return
        try:
            os.fchmod(fd, 0o600)
            yield True
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def run_logged(self, command: Sequence[str], log_path: Path, *, append: bool = False) -> int:
        """Run ``command`` with combined stdout/stderr streamed to ``log_path`` and return its exit status."""
        log_path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_CREAT | os.O_WRONLY | (os.O_APPEND if append else os.O_TRUNC)
        fd = os.open(log_path, flags, 0o644)
        os.fchmod(fd, 0o644)
        env = {**os.environ, "PYTHONUNBUFFERED": "1"}
        with os.fdopen(fd, "w") as log_file:
            try:
                result = subprocess.run(
                    list(command),
                    stdin=subprocess.DEVNULL,
                    stdout=log_file,
                    stderr=subprocess.STDOUT,
                    env=env,
                )
            except OSError as error:
                log_file.write(f"swactory-upgrade: error: {error}\n")
                log_file.flush()
                return 1
            return result.returncode

    def say(self, message: str) -> None:
        print(message, flush=True)


def check_preflight(system: System, current: Path) -> Preflight:
    """Whether a release is installed for the upgrade to run from, and its commit."""
    head = installed_commit(current)
    return Preflight(
        ok=head is not None,
        head=head,
        reason=None if head is not None else f"{current}: no release installed",
        checked_at=system.now().isoformat(),
    )


def render_status(
    *,
    state: str,
    from_sha: str | None,
    to_sha: str | None,
    started_at: str | None,
    finished_at: str | None,
    exit_code: int | None,
    preflight: Preflight,
) -> str:
    """Render ``status.json`` as formatted JSON."""
    payload = {
        "state": state,
        "from_sha": from_sha,
        "to_sha": to_sha,
        "started_at": started_at,
        "finished_at": finished_at,
        "exit_code": exit_code,
        "preflight": preflight.to_dict(),
    }
    return json.dumps(payload, indent=2) + "\n"


def init_status(system: System, current: Path, upgrade_dir: Path) -> None:
    """Create or refresh ``status.json`` in ``upgrade_dir``, leaving a running upgrade untouched.

    A ``running`` status whose lock is free was left by an interrupted upgrade, so it becomes ``failed``.
    """
    with system.try_lock(upgrade_dir / LOCK_FILE) as acquired:
        if acquired:
            _write_init_status(system, current, upgrade_dir)


def _write_init_status(system: System, current: Path, upgrade_dir: Path) -> None:
    status_path = upgrade_dir / STATUS_FILE
    existing_text = system.read_text(status_path)
    existing: dict[str, Any] | None = None
    if existing_text is not None:
        try:
            parsed = json.loads(existing_text)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            existing = parsed
    preflight = check_preflight(system, current)
    if existing is not None and existing.get("state") in (*NON_RUNNING_STATES, "running"):
        text = render_status(
            state="failed" if existing["state"] == "running" else existing["state"],
            from_sha=existing.get("from_sha"),
            to_sha=existing.get("to_sha"),
            started_at=existing.get("started_at"),
            finished_at=existing.get("finished_at"),
            exit_code=existing.get("exit_code"),
            preflight=preflight,
        )
    else:
        text = render_status(
            state="idle",
            from_sha=None,
            to_sha=None,
            started_at=None,
            finished_at=None,
            exit_code=None,
            preflight=preflight,
        )
    system.write_file(status_path, text, 0o644)


def request_target(system: System, upgrade_dir: Path) -> str | None:
    """The commit the request names, or None if it names none."""
    text = system.read_text(upgrade_dir / REQUEST_FILE)
    try:
        data = json.loads(text or "")
    except ValueError:
        return None
    target = data.get("target_sha") if isinstance(data, dict) else None
    return target if isinstance(target, str) and FULL_SHA.fullmatch(target) else None


def run_service(system: System, current: Path, upgrade_dir: Path, upgrade_script: Path) -> int:
    """Run ``swactory-upgrade`` then ``install.py --check``, recording ``status.json`` and ``upgrade.log``."""
    if not system.is_root():
        raise UpgradeError("must be run as root (use sudo)")
    lock_path = upgrade_dir / LOCK_FILE
    status_path = upgrade_dir / STATUS_FILE
    log_path = upgrade_dir / LOG_FILE
    with system.try_lock(lock_path) as acquired:
        if not acquired:
            system.say("swactory-upgrade: upgrade already running; request ignored")
            return 0
        pre = check_preflight(system, current)
        from_sha = pre.head
        started_at = system.now().isoformat()
        system.write_file(
            status_path,
            render_status(
                state="running",
                from_sha=from_sha,
                to_sha=None,
                started_at=started_at,
                finished_at=None,
                exit_code=None,
                preflight=pre,
            ),
            0o644,
        )
        exit_code = 1
        target = request_target(system, upgrade_dir)
        try:
            command = [str(upgrade_script), *(["--target", target] if target else [])]
            step1 = system.run_logged(command, log_path, append=False)
            if step1 != 0:
                exit_code = step1
            else:
                exit_code = system.run_logged(
                    # The release the upgrade installed.
                    [sys.executable, str(current / "install" / "install.py"), "--check"],
                    log_path,
                    append=True,
                )
        finally:
            post = check_preflight(system, current)
            system.write_file(
                status_path,
                render_status(
                    state="ok" if exit_code == 0 else "failed",
                    from_sha=from_sha,
                    to_sha=post.head,
                    started_at=started_at,
                    finished_at=system.now().isoformat(),
                    exit_code=exit_code,
                    preflight=post,
                ),
                0o644,
            )
        return exit_code


def parse_args(argv: Sequence[str]) -> tuple[argparse.Namespace, list[str]]:
    """Return upgrade.py's own options and the rest, which go to ``install.py`` unchanged."""
    parser = argparse.ArgumentParser(
        prog="swactory-upgrade",
        usage="%(prog)s [--dry-run] [--target SHA] [install.py options]",
        description=f"Install {BRANCH}'s head, or --target, with install.py. Other options go to install.py.",
        allow_abbrev=False,
    )
    parser.add_argument("--dry-run", action="store_true", help="run install.py --dry-run")
    parser.add_argument(
        "--target",
        metavar="SHA",
        help=f"install this commit, such as an earlier one, instead of {BRANCH}'s head",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--service",
        action="store_true",
        help="run as the systemd upgrade service, recording status.json and upgrade.log",
    )
    mode.add_argument(
        "--init-status",
        action="store_true",
        help="create or refresh status.json in --upgrade-dir",
    )
    parser.add_argument(
        "--upgrade-dir",
        type=Path,
        help=f"directory for status.json, upgrade.log and .lock (default: {DEFAULT_UPGRADE_DIR})",
    )
    parser.add_argument(
        "--upgrade-script",
        type=Path,
        help=f"path to the swactory-upgrade wrapper, with --service (default: {DEFAULT_UPGRADE_SCRIPT})",
    )
    return parser.parse_known_args(argv)


def main_head(system: System) -> str:
    """Master's head commit, from GitHub."""
    status, body = system.http(
        "GET",
        f"{GITHUB_API}/repos/{REPOSITORY}/commits/{BRANCH}",
        {"Accept": "application/vnd.github.sha", "X-GitHub-Api-Version": "2022-11-28"},
    )
    sha = body.decode(errors="replace").strip()
    if status != 200 or not FULL_SHA.fullmatch(sha):
        raise UpgradeError(f"api.github.com: {BRANCH}'s head: HTTP {status}")
    return sha


def image_published(system: System, commit: str) -> bool:
    """Whether GHCR has ``sha-<commit>``, asked with an anonymous pull token as the update check does."""
    query = urllib.parse.urlencode({"service": "ghcr.io", "scope": f"repository:{REPOSITORY}:pull"})
    status, body = system.http("GET", f"{GHCR}/token?{query}", {"Accept": "application/json"})
    try:
        token = json.loads(body).get("token") if status == 200 else None
    except (ValueError, AttributeError):
        token = None
    if not isinstance(token, str) or not token:
        raise UpgradeError(f"ghcr.io: pull token: HTTP {status}")
    status, _ = system.http(
        "HEAD",
        f"{GHCR}/v2/{REPOSITORY}/manifests/sha-{commit}",
        {"Authorization": f"Bearer {token}", "Accept": GHCR_MANIFEST_ACCEPT},
    )
    if status not in (200, 404):
        raise UpgradeError(f"ghcr.io: sha-{commit[:7]}: HTTP {status}")
    return status == 200


def choose_target(args: argparse.Namespace, system: System) -> str:
    """``--target``, else main's head once its image is published."""
    if args.target is not None:
        if not FULL_SHA.fullmatch(args.target):
            raise UpgradeError(f"--target: {args.target}: not a full commit SHA")
        return str(args.target)
    target = main_head(system)
    if not image_published(system, target):
        raise UpgradeError(f"sha-{target[:7]}: image not published yet")
    return target


def upgrade(args: argparse.Namespace, rest: Sequence[str], system: System, release_dir: Path) -> int:
    """Run this release's ``install.py`` with the target's image, which installs the target's release."""
    if not args.dry_run and not system.is_root():
        raise UpgradeError("must be run as root (use sudo)")
    image_flags = sorted({arg.partition("=")[0] for arg in rest if arg.partition("=")[0] in ("--image", "--build")})
    if image_flags:
        raise UpgradeError(f"{', '.join(image_flags)}: use --target")
    target = choose_target(args, system)
    installer_args = [f"--image={IMAGE_REPOSITORY}:sha-{target}", *(["--dry-run"] if args.dry_run else []), *rest]
    return system.run_installer(release_dir / "install" / "install.py", installer_args)


def main(
    argv: Sequence[str] | None = None,
    system: System | None = None,
    release_dir: Path | None = None,
    current: Path | None = None,
) -> int:
    args, rest = parse_args(sys.argv[1:] if argv is None else argv)
    host = system or System()
    upgrade_dir = args.upgrade_dir or DEFAULT_UPGRADE_DIR
    upgrade_script = args.upgrade_script or DEFAULT_UPGRADE_SCRIPT
    current_link = current or DEFAULT_CURRENT
    try:
        if args.init_status:
            if args.dry_run or rest or args.upgrade_script is not None or args.target is not None:
                raise UpgradeError("--init-status takes only --upgrade-dir")
            init_status(host, current_link, upgrade_dir)
            return 0
        if args.service:
            if args.dry_run or rest or args.target is not None:
                raise UpgradeError("--service takes only --upgrade-dir and --upgrade-script")
            return run_service(host, current_link, upgrade_dir, upgrade_script)
        if args.upgrade_dir is not None or args.upgrade_script is not None:
            raise UpgradeError("--upgrade-dir and --upgrade-script need --service or --init-status")
        return upgrade(args, rest, host, release_dir or RELEASE_DIR)
    except UpgradeError as error:
        print(f"swactory-upgrade: error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
