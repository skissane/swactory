"""Runs Django's management commands, such as `uv run python manage.py runserver`."""

import sys

from swactory.cli import main

if __name__ == "__main__":
    sys.exit(main())
