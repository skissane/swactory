"""Management command: worker_token."""

from typing import Any, override

from django.core.management.base import BaseCommand, CommandError, CommandParser

from swactory.core import worker_tokens
from swactory.core.models import Worker


class Command(BaseCommand):
    help = "Print a new API token for a worker, adding the worker if need be, or revoke the token it has."

    @override
    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("name", help="the worker's name")
        parser.add_argument("--revoke", action="store_true", help="revoke the worker's token instead")

    @override
    def handle(self, *args: Any, **options: Any) -> None:
        name: str = options["name"]
        if options["revoke"]:
            worker = Worker.objects.filter(name=name).first()
            if worker is None:
                raise CommandError(f"There is no worker named {name}.")
            had_one = worker_tokens.revoke(worker)
            self.stderr.write(f"Revoked {name}'s token." if had_one else f"{name} has no token.")
            return
        worker, created = Worker.objects.get_or_create(name=name)
        if options["verbosity"] > 0:
            added = f"Added worker {name}. " if created else ""
            self.stderr.write(f"{added}This is its token, which replaces any it had and isn't shown again:")
        self.stdout.write(worker_tokens.issue(worker))
