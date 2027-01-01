"""The `swactory worker-install` command, which installs this machine's worker from a release of swactory.

A release is one commit's source, from GitHub, with its own virtual environment
made from ``uv.lock``, in ``~/.local/share/swactory-worker/releases/<commit>``.
Nothing changes a release once it's made, as it's read-only, and the worker runs
from the one that ``current`` links to, so no checkout is involved.
The worker's service is a systemd user unit on Linux and a launchd agent on macOS.

Run from anywhere but the release it installs, it makes that release and runs
the release's own ``worker-install``, which does the rest. Run with no
``--target``, it installs ``main``'s head, which is the upgrade.
"""

import argparse
import dataclasses
import getpass
import json
import os
import platform
import plistlib
import pwd
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from swactory.protocol import (
    DEFAULT_WORKER_ISOLATE,
    DEFAULT_WORKER_JOBS,
    MAX_WORKER_JOBS,
    MIN_WORKER_JOBS,
    WorkerSettings,
    is_full_sha,
)

REPOSITORY = "skissane/swactory"
BRANCH = "main"
GITHUB_API = "https://api.github.com"
CODELOAD = "https://codeload.github.com"
HTTP_TIMEOUT = 60
# The most a source tarball may be; swactory's is well under 1 MB.
MAX_TARBALL_BYTES = 64 * 1024 * 1024
SERVICE = "swactory-worker"
LAUNCHD_LABEL = "io.github.skissane.swactory-worker"
CONTROLLER = re.compile(r"https?://[^\s\"'\\\\$]+")
TOKEN = re.compile(r"[A-Za-z0-9_-]+")
CLIENT_ID = re.compile(r"[A-Za-z0-9._-]+")
# How many releases to keep besides the current one, for rolling back.
RELEASES_KEPT = 2
# How long to wait for launchd to unload the worker, which gives its jobs about a minute to stop.
UNLOAD_WAIT = 120
# Written last into a release, so that one without it is half made.
MARKER = ".swactory-release"
# One-shot settings migrated from worker.env on upgrade, consumed on the worker's first contact with the controller.
MIGRATED_SETTINGS_FILE = "migrated-settings.json"
# Where the worker's own command and the agents' are, for its service.
SERVICE_PATH = {
    "linux": "%h/.local/bin:/usr/local/bin:/usr/bin:/bin",
    "darwin": "{home}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
}
# Where systemd-logind keeps an empty file for each user with linger on, and the directory that only systemd makes.
LINGER_DIR = Path("/var/lib/systemd/linger")
SYSTEMD_RUNTIME_DIR = Path("/run/systemd/system")
ENABLE_LINGER = 'sudo loginctl enable-linger "$USER"'


@dataclasses.dataclass(frozen=True)
class Paths:
    """Where worker-install puts things in the user's home directory; tests point it somewhere else."""

    home: Path = dataclasses.field(default_factory=Path.home)

    @property
    def env_file(self) -> Path:
        return self.home / ".config" / "swactory" / "worker.env"

    @property
    def unit_file(self) -> Path:
        return self.home / ".config" / "systemd" / "user" / f"{SERVICE}.service"

    @property
    def plist_file(self) -> Path:
        return self.home / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"

    @property
    def log_file(self) -> Path:
        """The worker's log on macOS, where launchd keeps none."""
        return self.home / "Library" / "Logs" / f"{SERVICE}.log"

    @property
    def data_dir(self) -> Path:
        return self.home / ".local" / "share" / SERVICE

    @property
    def releases_dir(self) -> Path:
        return self.data_dir / "releases"

    @property
    def current(self) -> Path:
        """The link to the release that the service runs."""
        return self.data_dir / "current"

    @property
    def python_dir(self) -> Path:
        """The Pythons that uv installs for the releases, which nothing else uses or removes."""
        return self.data_dir / "python"

    @property
    def migrated_settings_file(self) -> Path:
        """Beside worker.env, so the worker finds it whatever its --directory or XDG_STATE_HOME."""
        return self.env_file.with_name(MIGRATED_SETTINGS_FILE)


def linger_off(
    user: str | None = None, *, linger_dir: Path = LINGER_DIR, runtime_dir: Path = SYSTEMD_RUNTIME_DIR
) -> bool:
    """Whether systemd runs this machine but stops user's services when they log out, as it does without linger.

    ``user`` defaults to the one this process runs as.
    It says False when it can't tell, so that a warning is never wrong.
    """
    try:
        if not runtime_dir.is_dir():
            return False
        name = pwd.getpwuid(os.getuid()).pw_name if user is None else user
        return not (linger_dir / name).exists()
    except KeyError, OSError:
        return False


class InstallError(Exception):
    """Something stops the install; the message says what, for the user."""


class System:
    """Everything worker-install asks of or does to the host, apart from files, so tests can replace it."""

    def platform(self) -> str:
        return sys.platform

    def machine(self) -> str:
        return platform.machine()

    def uid(self) -> int:
        return os.getuid()

    def is_root(self) -> bool:
        return os.geteuid() == 0

    def which(self, command: str) -> str | None:
        return shutil.which(command)

    def run(self, args: Sequence[str], env: Mapping[str, str | None] | None = None) -> None:
        """Run a command, whose output goes to the terminal, raising InstallError if it fails.

        ``env`` changes the environment: a value of None removes the variable.
        """
        environment = dict(os.environ)
        for key, value in (env or {}).items():
            if value is None:
                environment.pop(key, None)
            else:
                environment[key] = value
        try:
            result = subprocess.run(list(args), env=environment)
        except FileNotFoundError:
            raise InstallError(f"{args[0]}: command not found") from None
        if result.returncode != 0:
            raise InstallError(f"`{' '.join(args)}` failed: exit status {result.returncode}")

    def succeeds(self, args: Sequence[str]) -> bool:
        """Whether a command runs and exits with status 0, with its output hidden."""
        try:
            return subprocess.run(list(args), capture_output=True).returncode == 0
        except OSError:
            return False

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def run_release(self, command: Path, args: Sequence[str]) -> int:
        """Run a release's ``swactory``, sharing the terminal, and return its exit status."""
        return subprocess.run([str(command), *args]).returncode

    def http_get(self, url: str, headers: Mapping[str, str], limit: int) -> bytes:
        """A GET's body, of at most ``limit`` bytes, raising InstallError unless the answer is 200."""
        request = urllib.request.Request(url, headers={"User-Agent": "swactory-worker-install", **headers})
        try:
            with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
                body: bytes = response.read(limit + 1)
        except urllib.error.HTTPError as error:
            with error:
                raise InstallError(f"{url}: HTTP {error.code}") from None
        except OSError as error:
            raise InstallError(f"{url}: {getattr(error, 'reason', error)}") from None
        if len(body) > limit:
            raise InstallError(f"{url}: more than {limit} bytes")
        return body

    def linger_off(self) -> bool:
        return linger_off()

    def ask(self, prompt: str) -> str:
        return input(prompt)

    def ask_secret(self, prompt: str) -> str:
        return getpass.getpass(prompt)

    def say(self, message: str) -> None:
        print(message, flush=True)


# --- The settings and the service ---------------------------------------------------------------------------------


def render_env_file(controller: str, token: str, service_token: tuple[str, str] | None = None) -> str:
    """The worker's settings, after checking the answers can't break the file.

    ``token`` may be empty if there's a ``service_token``, as its client ID and secret.
    """
    if not CONTROLLER.fullmatch(controller):
        raise InstallError(f"{controller}: not an http or https URL")
    if token and not TOKEN.fullmatch(token):
        raise InstallError("that isn't a worker's token")
    if service_token is None:
        if not token:
            raise InstallError("the worker needs a token or a service token")
        access = "#SWACTORY_CF_ACCESS_CLIENT_ID=\n#SWACTORY_CF_ACCESS_CLIENT_SECRET=\n"
    else:
        client_id, client_secret = service_token
        if not CLIENT_ID.fullmatch(client_id) or not CLIENT_ID.fullmatch(client_secret):
            raise InstallError("that isn't a service token's client ID and secret")
        access = f"SWACTORY_CF_ACCESS_CLIENT_ID={client_id}\nSWACTORY_CF_ACCESS_CLIENT_SECRET={client_secret}\n"
    token_line = (
        f"SWACTORY_WORKER_TOKEN={token}"
        if token
        else "# Its service token is enough, without a token.\n#SWACTORY_WORKER_TOKEN="
    )
    return f"""# The swactory worker's settings, written by swactory worker-install, which keeps them on later runs.
SWACTORY_CONTROLLER={controller}
{token_line}
# Isolation and max jobs are configured on the controller's Workers page.
# Put machine-specific options such as --directory or --repoutils-cache-dir here.
#SWACTORY_WORKER_OPTIONS=
# Behind Cloudflare Access, the client ID and secret of a service token that it lets through to /api/worker/.
{access}"""


def parse_env_file(text: str) -> dict[str, str]:
    """``KEY=value`` lines, as systemd reads them: blank lines and comments skipped, and quotes taken off."""
    values = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith(("#", ";")) or "=" not in line:
            continue
        key, value = (part.strip() for part in line.split("=", 1))
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key] = value
    return values


def quote(path: Path) -> str:
    """A path in a systemd unit's command line, where % and $ mean something."""
    text = str(path).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")
    return f'"{text}"'


def render_unit(current: Path) -> str:
    """The user's systemd unit that runs the worker from the current release."""
    return f"""# Written by swactory worker-install; it's replaced on every run.
[Unit]
Description=swactory worker

[Service]
Environment=PATH={SERVICE_PATH["linux"]}
# Sets SWACTORY_CONTROLLER, SWACTORY_WORKER_TOKEN and SWACTORY_WORKER_OPTIONS,
# and any service token for Cloudflare Access.
EnvironmentFile=%h/.config/swactory/worker.env
ExecStart={quote(current / ".venv/bin/swactory")} worker --controller ${{SWACTORY_CONTROLLER}} $SWACTORY_WORKER_OPTIONS
# Signals only the worker, which stops repoutils with SIGINT. SIGTERM would
# leave repoutils' agent running, and is what the default sends to both.
KillMode=mixed
# The worker gives its jobs about a minute to stop, and reports them.
TimeoutStopSec=90
Restart=on-failure
RestartSec=10

[Install]
WantedBy=default.target
"""


def render_plist(paths: Paths) -> bytes:
    """The user's launchd agent that runs the worker from the current release, with the settings file."""
    agent = {
        "Label": LAUNCHD_LABEL,
        # launchd reads no env file, so worker-service reads it, as systemd's EnvironmentFile does.
        "ProgramArguments": [str(paths.current / ".venv/bin/swactory"), "worker-service", str(paths.env_file)],
        "EnvironmentVariables": {"PATH": SERVICE_PATH["darwin"].format(home=paths.home)},
        "RunAtLoad": True,
        # Started again if it fails, but not after it stops cleanly.
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 10,
        # launchd sends only the worker SIGTERM, and the worker stops repoutils with SIGINT, giving its jobs about
        # a minute to stop and report.
        "ExitTimeOut": 90,
        "StandardOutPath": str(paths.log_file),
        "StandardErrorPath": str(paths.log_file),
    }
    return plistlib.dumps(agent)


def write_private_file(path: Path, text: str) -> None:
    """Write a new file that only its owner can read."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        file.write(text)


def replace_private_file(path: Path, text: str) -> None:
    """Write or replace a file atomically, readable only by its owner."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.unlink(missing_ok=True)
    fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(text)
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def link(path: Path, target: Path) -> None:
    """Point the symbolic link ``path`` at ``target``, atomically, by renaming."""
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.unlink(missing_ok=True)
    temporary.symlink_to(target)
    os.replace(temporary, path)


# --- Releases -----------------------------------------------------------------------------------------------------


def main_head(system: System) -> str:
    """``main``'s head commit, from GitHub."""
    url = f"{GITHUB_API}/repos/{REPOSITORY}/commits/{BRANCH}"
    body = system.http_get(url, {"Accept": "application/vnd.github.sha", "X-GitHub-Api-Version": "2022-11-28"}, 1024)
    sha = body.decode(errors="replace").strip()
    if not is_full_sha(sha):
        raise InstallError(f"{url}: not a commit")
    return sha


def own_release(paths: Paths, source: Path) -> str | None:
    """The commit of the release that ``source`` (a file of this package) is in, or None if it's in none."""
    releases = paths.releases_dir.resolve()
    for parent in source.resolve().parents:
        if parent.parent == releases and is_full_sha(parent.name):
            return parent.name
    return None


def is_complete(release: Path) -> bool:
    return (release / MARKER).is_file()


def make_writable(path: Path) -> None:
    """Let the owner change everything under ``path`` again, so that it can be removed."""
    for directory, subdirectories, files in os.walk(path):
        os.chmod(directory, stat.S_IMODE(os.lstat(directory).st_mode) | stat.S_IWUSR)
        for name in [*subdirectories, *files]:
            entry = Path(directory, name)
            if not entry.is_symlink():
                entry.chmod(stat.S_IMODE(entry.lstat().st_mode) | stat.S_IWUSR)


def make_read_only(path: Path) -> None:
    """Take write permission off everything under ``path``, deepest first, leaving symbolic links alone."""
    for directory, subdirectories, files in os.walk(path, topdown=False):
        for name in [*subdirectories, *files]:
            entry = Path(directory, name)
            if not entry.is_symlink():
                entry.chmod(stat.S_IMODE(entry.lstat().st_mode) & ~0o222)
        os.chmod(directory, stat.S_IMODE(os.lstat(directory).st_mode) & ~0o222)


def remove(path: Path) -> bool:
    """Remove a file, link or directory, even a read-only release, returning whether there was one."""
    if path.is_dir() and not path.is_symlink():
        make_writable(path)
        shutil.rmtree(path)
        return True
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True


def unpack(tarball: Path, commit: str, destination: Path) -> None:
    """Unpack GitHub's tarball of ``commit``, whose files are all in ``swactory-<commit>/``, as ``destination``."""
    staging = destination.with_name(f".{commit}.unpack")
    remove(staging)
    staging.mkdir()
    try:
        with tarfile.open(tarball) as archive:
            archive.extractall(staging, filter="data")
        top = staging / f"{REPOSITORY.partition('/')[2]}-{commit}"
        if [entry.name for entry in staging.iterdir()] != [top.name]:
            raise InstallError(f"{commit[:7]}: the tarball isn't one commit's source")
        top.rename(destination)
    finally:
        remove(staging)


def make_release(system: System, paths: Paths, commit: str) -> Path:
    """The release of ``commit``, made from its source unless it's complete already."""
    release = paths.releases_dir / commit
    if is_complete(release):
        return release
    uv = system.which("uv")
    if uv is None:
        raise InstallError("uv: command not found")
    remove(release)
    paths.releases_dir.mkdir(parents=True, exist_ok=True)
    tarball = paths.releases_dir / f".{commit}.tar.gz"
    system.say(f"Downloading {REPOSITORY} at {commit}")
    tarball.write_bytes(system.http_get(f"{CODELOAD}/{REPOSITORY}/tar.gz/{commit}", {}, MAX_TARBALL_BYTES))
    try:
        unpack(tarball, commit, release)
    finally:
        remove(tarball)
    system.say(f"Installing its dependencies in {release}")
    system.run(
        [
            uv,
            "sync",
            "--project",
            str(release),
            "--frozen",
            "--no-dev",
            # The worker runs the repoutils of the release, the version in uv.lock, which nothing else changes.
            "--group",
            "repoutils",
            "--no-editable",
            "--managed-python",
            "--compile-bytecode",
        ],
        # In the release, and with a Python of its own that `uv python` commands don't change.
        env={"UV_PROJECT_ENVIRONMENT": None, "UV_PYTHON_INSTALL_DIR": str(paths.python_dir)},
    )
    (release / MARKER).write_text(f"{commit}\n", encoding="utf-8")
    make_read_only(release)
    return release


def prune_releases(system: System, paths: Paths, current: str) -> None:
    """Remove all but the current release and the newest few others, and anything half made."""
    entries = sorted(paths.releases_dir.iterdir()) if paths.releases_dir.is_dir() else []
    others = [entry for entry in entries if entry.name != current and is_complete(entry)]
    others.sort(key=lambda entry: (entry / MARKER).stat().st_mtime, reverse=True)
    kept = {current, *(entry.name for entry in others[:RELEASES_KEPT])}
    for entry in entries:
        if entry.name not in kept and remove(entry):
            system.say(f"Removed old release {entry.name}")


# --- Installing and uninstalling ----------------------------------------------------------------------------------


def _extract_moved_options(options: Sequence[str]) -> tuple[list[str], WorkerSettings | None]:
    """Strip --isolate, --on-host and --jobs, returning the remaining options and the settings they gave, if any."""
    remaining: list[str] = []
    isolate = DEFAULT_WORKER_ISOLATE
    max_jobs = DEFAULT_WORKER_JOBS
    found_moved = False
    index = 0
    while index < len(options):
        token = options[index]
        if token == "--isolate":
            isolate = True
            found_moved = True
        elif token == "--on-host":
            isolate = False
            found_moved = True
        elif token == "--jobs":
            found_moved = True
            if index + 1 < len(options):
                index += 1
                raw_jobs = options[index]
                if raw_jobs.isdecimal():
                    max_jobs = max(MIN_WORKER_JOBS, min(MAX_WORKER_JOBS, int(raw_jobs)))
        elif token.startswith("--jobs="):
            found_moved = True
            raw_jobs = token.partition("=")[2]
            if raw_jobs.isdecimal():
                max_jobs = max(MIN_WORKER_JOBS, min(MAX_WORKER_JOBS, int(raw_jobs)))
        else:
            remaining.append(token)
        index += 1
    migrated = WorkerSettings(max_jobs=max_jobs, isolate=isolate) if found_moved else None
    return remaining, migrated


def _rewrite_env_options(text: str, remaining: Sequence[str]) -> str:
    """Update SWACTORY_WORKER_OPTIONS in worker.env text while keeping all other lines intact."""
    # In double quotes, which parse_env_file and systemd take off, so a lone quoted option keeps its own quotes.
    replacement = f'SWACTORY_WORKER_OPTIONS="{shlex.join(remaining)}"\n' if remaining else "#SWACTORY_WORKER_OPTIONS=\n"
    out: list[str] = []
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if stripped and not stripped.startswith(("#", ";")) and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key == "SWACTORY_WORKER_OPTIONS":
                out.append(replacement)
                continue
        out.append(line)
    return "".join(out)


def migrate_env_file(system: System, paths: Paths) -> None:
    """Drop --isolate, --on-host and --jobs from an existing worker.env and stage their values for the controller."""
    text = paths.env_file.read_text(encoding="utf-8")
    raw_options = parse_env_file(text).get("SWACTORY_WORKER_OPTIONS", "")
    if not raw_options:
        return
    try:
        tokens = shlex.split(raw_options)
    except ValueError as e:
        raise InstallError(f"{paths.env_file}: invalid SWACTORY_WORKER_OPTIONS: {e}") from None
    remaining, migrated = _extract_moved_options(tokens)
    if migrated is None:
        return
    replace_private_file(paths.env_file, _rewrite_env_options(text, remaining))
    payload = json.dumps({"max_jobs": migrated.max_jobs, "isolate": migrated.isolate}) + "\n"
    replace_private_file(paths.migrated_settings_file, payload)
    system.say(
        f"Removed --isolate/--on-host/--jobs from {paths.env_file};"
        " the worker will report those settings to the controller on startup."
    )


def start_systemd(system: System, paths: Paths) -> None:
    paths.unit_file.parent.mkdir(parents=True, exist_ok=True)
    paths.unit_file.write_text(render_unit(paths.current), encoding="utf-8")
    system.run(["systemctl", "--user", "daemon-reload"])
    system.run(["systemctl", "--user", "enable", "--quiet", SERVICE])
    system.run(["systemctl", "--user", "restart", SERVICE])
    system.say(f"The worker has started. See its log with: journalctl --user -u {SERVICE} -f")
    if system.linger_off():
        system.say(
            "Warning: linger is off, so systemd stops the worker whenever you log out."
            f" Keep it running with: {ENABLE_LINGER}"
        )


def stop_launchd(system: System) -> bool:
    """Stop and unload the launchd agent, waiting until it's gone, and return whether it was loaded."""
    target = f"gui/{system.uid()}/{LAUNCHD_LABEL}"
    if not system.succeeds(["launchctl", "print", target]):
        return False
    system.run(["launchctl", "bootout", target])
    for _ in range(UNLOAD_WAIT):
        if not system.succeeds(["launchctl", "print", target]):
            return True
        system.sleep(1)
    raise InstallError(f"launchd hasn't unloaded {LAUNCHD_LABEL} after {UNLOAD_WAIT} seconds")


def start_launchd(system: System, paths: Paths) -> None:
    paths.plist_file.parent.mkdir(parents=True, exist_ok=True)
    paths.plist_file.write_bytes(render_plist(paths))
    paths.log_file.parent.mkdir(parents=True, exist_ok=True)
    # Reloaded, as launchd reads the agent only when it's loaded.
    stop_launchd(system)
    system.run(["launchctl", "bootstrap", f"gui/{system.uid()}", str(paths.plist_file)])
    system.say(f"The worker has started. See its log with: tail -f {shlex.quote(str(paths.log_file))}")


def set_up(system: System, paths: Paths, commit: str) -> None:
    """Point ``current`` at this release, write the settings and the service, and (re)start the worker."""
    if not paths.env_file.exists():
        controller = system.ask("The controller's URL: ").strip()
        token = system.ask_secret("The worker's token (empty to use only a Cloudflare Access service token): ").strip()
        service_token = None
        if not token:
            client_id = system.ask("The service token's client ID: ").strip()
            client_secret = system.ask_secret("The service token's client secret: ").strip()
            service_token = (client_id, client_secret)
        write_private_file(paths.env_file, render_env_file(controller, token, service_token))
        system.say(f"Wrote {paths.env_file}")
    else:
        migrate_env_file(system, paths)
    link(paths.current, paths.releases_dir / commit)
    if system.platform() == "darwin":
        start_launchd(system, paths)
    else:
        start_systemd(system, paths)
    system.say(f"Installed {commit} in {paths.releases_dir / commit}")
    prune_releases(system, paths, commit)


def install(args: argparse.Namespace, system: System, paths: Paths, source: Path) -> int:
    """Install ``--target`` or ``main``'s head, handing over to its release unless this is it."""
    if args.target is not None and not is_full_sha(args.target):
        raise InstallError(f"--target: {args.target}: not a full commit SHA")
    commit = args.target or main_head(system)
    if own_release(paths, source) == commit:
        set_up(system, paths, commit)
        return 0
    release = make_release(system, paths, commit)
    system.say(f"Running {commit[:7]}'s worker-install")
    return system.run_release(release / ".venv/bin/swactory", ["worker-install", "--target", commit])


def uninstall(system: System, paths: Paths, *, purge: bool) -> None:
    """Stop and remove the service and the releases; with ``purge``, the settings too."""
    if paths.unit_file.exists():
        system.run(["systemctl", "--user", "disable", "--now", "--quiet", SERVICE])
        paths.unit_file.unlink()
        system.run(["systemctl", "--user", "daemon-reload"])
        system.say(f"Removed {paths.unit_file}")
    if paths.plist_file.exists():
        stop_launchd(system)
        paths.plist_file.unlink()
        system.say(f"Removed {paths.plist_file}")
    if remove(paths.data_dir):
        system.say(f"Removed {paths.data_dir}")
    if purge:
        paths.env_file.unlink(missing_ok=True)
        system.say(f"Removed {paths.env_file}")
    elif paths.env_file.exists():
        system.say(f"Kept {paths.env_file} (use --purge to remove it)")


def parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="swactory worker-install",
        description=(
            f"Install or upgrade this machine's swactory worker to {BRANCH}'s head, or to --target,"
            " as this user's service, or with --uninstall remove it."
        ),
        allow_abbrev=False,
    )
    parser.add_argument(
        "--target", metavar="SHA", help=f"install this commit, such as an earlier one, instead of {BRANCH}'s head"
    )
    parser.add_argument("--uninstall", action="store_true", help="stop and remove the service and its releases")
    parser.add_argument("--purge", action="store_true", help="with --uninstall, also delete the worker's settings")
    return parser.parse_args(argv)


def main(
    argv: Sequence[str], system: System | None = None, paths: Paths | None = None, source: Path | None = None
) -> int:
    args = parse_args(argv)
    host = system or System()
    where = paths or Paths()
    try:
        if args.purge and not args.uninstall:
            raise InstallError("--purge requires --uninstall")
        if args.uninstall and args.target is not None:
            raise InstallError("--target can't be used with --uninstall")
        if host.is_root():
            raise InstallError("run this as the user whose agents and gh the worker should use, not as root")
        if args.uninstall:
            uninstall(host, where, purge=args.purge)
            return 0
        return install(args, host, where, source or Path(__file__))
    except InstallError as error:
        print(f"swactory worker-install: error: {error}", file=sys.stderr)
        return 1


# --- worker-service -----------------------------------------------------------------------------------------------


def service_main(argv: Sequence[str], run_worker: Callable[[list[str]], int]) -> int:
    """``swactory worker-service ENV_FILE``: run the worker with the settings in ``ENV_FILE``, as launchd does."""
    if len(argv) != 1 or argv[0].startswith("-"):
        print("usage: swactory worker-service ENV_FILE", file=sys.stderr)
        return 2
    try:
        values = parse_env_file(Path(argv[0]).read_text(encoding="utf-8"))
    except OSError as error:
        print(f"swactory worker-service: error: {error}", file=sys.stderr)
        return 1
    os.environ.update(values)
    options = shlex.split(values.get("SWACTORY_WORKER_OPTIONS", ""))
    return run_worker(["--controller", values.get("SWACTORY_CONTROLLER", ""), *options])
