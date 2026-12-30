#!/usr/bin/env python3
"""Install a swactory worker as this user's systemd service, or upgrade it to what the checkout now holds.

Run it as ``./install/install_worker.py``, without sudo, from a checkout of the
repository: the worker uses the agents and the ``gh`` login of the user who runs
it. It asks for the controller's URL and the worker's token the first time, or,
with no token, for a Cloudflare Access service token that the controller knows
the worker by.
``--uninstall`` (with ``--purge``) removes the service again.

It uses only the standard library and runs on the host's own Python, so it must
keep working on Python 3.12 (Ubuntu 24.04's): ruff checks it against 3.12.
"""

import argparse
import dataclasses
import getpass
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
SERVICE = "swactory-worker"
CONTROLLER = re.compile(r"https?://[^\s\"'\\\\$]+")
TOKEN = re.compile(r"[A-Za-z0-9_-]+")
CLIENT_ID = re.compile(r"[A-Za-z0-9._-]+")


@dataclasses.dataclass(frozen=True)
class Paths:
    """Where install_worker.py puts things in the user's home directory; tests point it somewhere else."""

    home: Path = dataclasses.field(default_factory=Path.home)

    @property
    def env_file(self) -> Path:
        return self.home / ".config" / "swactory" / "worker.env"

    @property
    def unit_file(self) -> Path:
        return self.home / ".config" / "systemd" / "user" / f"{SERVICE}.service"


class InstallError(Exception):
    """Something stops the install; the message says what, for the user."""


class System:
    """Everything install_worker.py asks of or does to the host, apart from files, so tests can replace it."""

    def is_root(self) -> bool:
        return os.geteuid() == 0

    def which(self, command: str) -> str | None:
        return shutil.which(command)

    def run(self, args: Sequence[str]) -> None:
        """Run a command, whose output goes to the terminal, raising InstallError if it fails."""
        try:
            result = subprocess.run(list(args))
        except FileNotFoundError:
            raise InstallError(f"{args[0]}: command not found") from None
        if result.returncode != 0:
            raise InstallError(f"`{' '.join(args)}` failed: exit status {result.returncode}")

    def ask(self, prompt: str) -> str:
        return input(prompt)

    def ask_secret(self, prompt: str) -> str:
        return getpass.getpass(prompt)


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
    return f"""# The swactory worker's settings, written by install_worker.py, which keeps them on later runs.
SWACTORY_CONTROLLER={controller}
{token_line}
# --isolate runs agents in microVMs. --on-host runs them on this machine, with your credentials.
SWACTORY_WORKER_OPTIONS=--isolate
# Behind Cloudflare Access, the client ID and secret of a service token that it lets through to /api/worker/.
{access}"""


def quote(path: Path) -> str:
    """A path in a systemd unit's command line, where % and $ mean something."""
    text = str(path).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")
    return f'"{text}"'


def render_unit(repo_dir: Path) -> str:
    """The user's systemd unit that runs the worker from this checkout."""
    return f"""# Written by swactory's install_worker.py; it's replaced on every run.
[Unit]
Description=swactory worker

[Service]
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
# Sets SWACTORY_CONTROLLER, SWACTORY_WORKER_TOKEN and SWACTORY_WORKER_OPTIONS,
# and any service token for Cloudflare Access.
EnvironmentFile=%h/.config/swactory/worker.env
ExecStart={quote(repo_dir / ".venv/bin/swactory")} worker --controller ${{SWACTORY_CONTROLLER}} $SWACTORY_WORKER_OPTIONS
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


def write_private_file(path: Path, text: str) -> None:
    """Write a new file that only its owner can read."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        file.write(text)


def install(system: System, paths: Paths) -> None:
    """Install what the checkout needs, write the settings and the unit, and (re)start the worker."""
    uv = system.which("uv")
    if uv is None:
        raise InstallError("uv: command not found")
    system.run([uv, "sync", "--project", str(REPO_DIR), "--frozen", "--no-dev"])
    if not paths.env_file.exists():
        controller = system.ask("The controller's URL: ").strip()
        token = system.ask_secret("The worker's token (empty to use only a Cloudflare Access service token): ").strip()
        service_token = None
        if not token:
            client_id = system.ask("The service token's client ID: ").strip()
            client_secret = system.ask_secret("The service token's client secret: ").strip()
            service_token = (client_id, client_secret)
        write_private_file(paths.env_file, render_env_file(controller, token, service_token))
        print(f"Wrote {paths.env_file}")
    paths.unit_file.parent.mkdir(parents=True, exist_ok=True)
    paths.unit_file.write_text(render_unit(REPO_DIR), encoding="utf-8")
    system.run(["systemctl", "--user", "daemon-reload"])
    system.run(["systemctl", "--user", "enable", "--quiet", SERVICE])
    system.run(["systemctl", "--user", "restart", SERVICE])
    print(f"The worker has started. See its log with: journalctl --user -u {SERVICE} -f")


def uninstall(system: System, paths: Paths, *, purge: bool) -> None:
    """Stop and remove the service; with ``purge``, the settings too."""
    if paths.unit_file.exists():
        system.run(["systemctl", "--user", "disable", "--now", "--quiet", SERVICE])
        paths.unit_file.unlink()
        system.run(["systemctl", "--user", "daemon-reload"])
        print(f"Removed {paths.unit_file}")
    if purge:
        paths.env_file.unlink(missing_ok=True)
        print(f"Removed {paths.env_file}")
    elif paths.env_file.exists():
        print(f"Kept {paths.env_file} (use --purge to remove it)")


def parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="install_worker.py",
        description="Install or upgrade a swactory worker as this user's service, or with --uninstall remove it.",
    )
    parser.add_argument("--uninstall", action="store_true", help="stop and remove the service")
    parser.add_argument("--purge", action="store_true", help="with --uninstall, also delete the worker's settings")
    return parser.parse_args(argv)


def run(args: argparse.Namespace, system: System, paths: Paths) -> None:
    """Do what the arguments ask."""
    if args.purge and not args.uninstall:
        raise InstallError("--purge requires --uninstall")
    if system.is_root():
        raise InstallError("run this as the user whose agents and gh the worker should use, not as root")
    if args.uninstall:
        uninstall(system, paths, purge=args.purge)
    else:
        install(system, paths)


def main(argv: Sequence[str] | None = None, system: System | None = None, paths: Paths | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        run(args, system or System(), paths or Paths())
    except InstallError as error:
        print(f"install_worker.py: error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
