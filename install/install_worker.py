#!/usr/bin/env python3
"""Move a swactory worker that was installed from a checkout to a release of the checkout's commit.

Workers used to run from the checkout that this script is in, so an edit there
changed what they ran. ``swactory worker-install`` now installs them from
releases, with no checkout, and this script is kept for workers that are
upgraded the old way (``git pull`` and this script): it runs the checkout's
``swactory worker-install`` once, for the checkout's commit, which must be on
GitHub. After that the checkout isn't used. ``--uninstall`` and ``--purge`` go
to ``worker-install`` as they are.

It uses only the standard library and runs on the host's own Python, so it must
keep working on Python 3.12 (Ubuntu 24.04's): ruff checks it against 3.12.
"""

import argparse
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
RELEASE_DIR = Path("~/.local/share/swactory-worker/current")


class InstallError(Exception):
    """Something stops the install; the message says what, for the user."""


class System:
    """What install_worker.py asks of the host, so tests can replace it."""

    def which(self, command: str) -> str | None:
        return shutil.which(command)

    def output(self, args: Sequence[str]) -> str:
        """A command's output, raising InstallError if it fails."""
        try:
            result = subprocess.run(list(args), capture_output=True, text=True)
        except FileNotFoundError:
            raise InstallError(f"{args[0]}: command not found") from None
        if result.returncode != 0:
            raise InstallError(f"`{' '.join(args)}` failed: {result.stderr.strip()}")
        return result.stdout

    def run(self, args: Sequence[str]) -> int:
        """Run a command, sharing the terminal, and return its exit status."""
        return subprocess.run(list(args)).returncode


def parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="install_worker.py",
        description="Install this checkout's commit as a release with swactory worker-install, or remove the worker.",
    )
    parser.add_argument("--uninstall", action="store_true", help="stop and remove the service and its releases")
    parser.add_argument("--purge", action="store_true", help="with --uninstall, also delete the worker's settings")
    return parser.parse_args(argv)


def run(args: argparse.Namespace, system: System) -> int:
    uv = system.which("uv")
    if uv is None:
        raise InstallError("uv: command not found")
    command = [uv, "run", "--project", str(REPO_DIR), "--frozen", "--no-dev", "swactory", "worker-install"]
    if args.uninstall:
        return system.run([*command, "--uninstall", *(["--purge"] if args.purge else [])])
    if args.purge:
        raise InstallError("--purge requires --uninstall")
    head = system.output(["git", "-C", str(REPO_DIR), "rev-parse", "HEAD"]).strip()
    status = system.run([*command, "--target", head])
    if status == 0:
        print(f"The worker no longer runs from {REPO_DIR}, which you can delete.")
        print(f"Upgrade it from now on with: {RELEASE_DIR}/.venv/bin/swactory worker-install")
    return status


def main(argv: Sequence[str] | None = None, system: System | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        return run(args, system or System())
    except InstallError as error:
        print(f"install_worker.py: error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
