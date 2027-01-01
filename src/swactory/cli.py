"""The command line entry point, which runs or installs a worker, or runs one of Django's management commands."""

import os
import sys

from django.core.management import execute_from_command_line

from swactory.worker import install as worker_install
from swactory.worker import main as worker
from swactory.worker import upgrade as worker_upgrade


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args[:1] == ["worker"]:
        # It needs none of the controller's settings, nor its database.
        return worker.main(args[1:])
    if args[:1] == ["worker-install"]:
        return worker_install.main(args[1:])
    if args[:1] == ["worker-service"]:
        return worker_install.service_main(args[1:], worker.main)
    if args[:1] == ["worker-upgrade"]:
        return worker_upgrade.run_upgrade(args[1:])
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "swactory.settings")
    execute_from_command_line(["swactory", *args])
    return 0
