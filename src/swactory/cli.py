"""The command line entry point, which runs a worker or one of Django's management commands."""

import os
import sys

from django.core.management import execute_from_command_line

from swactory.worker import main as worker


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args[:1] == ["worker"]:
        # It needs none of the controller's settings, nor its database.
        return worker.main(args[1:])
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "swactory.settings")
    execute_from_command_line(["swactory", *args])
    return 0
