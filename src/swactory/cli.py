"""The command line entry point, which runs Django's management commands."""

import os
import sys

from django.core.management import execute_from_command_line


def main(argv: list[str] | None = None) -> int:
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "swactory.settings")
    execute_from_command_line(["swactory", *(sys.argv[1:] if argv is None else argv)])
    return 0
