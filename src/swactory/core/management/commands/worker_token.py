"""Management command: worker_token."""

from typing import Any, override

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError, CommandParser

from swactory.core import worker_tokens
from swactory.core.models import Worker


class Command(BaseCommand):
    help = (
        "Print a new API token for a worker, adding the worker if need be, revoke the token it has,"
        " or set the client ID of its Cloudflare Access service token."
    )

    @override
    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("name", help="the worker's name")
        action = parser.add_mutually_exclusive_group()
        action.add_argument("--revoke", action="store_true", help="revoke the worker's token instead")
        action.add_argument(
            "--cf-client-id",
            metavar="ID",
            help=(
                "instead, set the client ID of the Cloudflare Access service token that the worker may call with"
                " ('' for none), adding the worker if need be"
            ),
        )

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
        client_id: str | None = options["cf_client_id"]
        if client_id is not None:
            self._set_client_id(name, client_id.strip())
            return
        worker, created = Worker.objects.get_or_create(name=name)
        if options["verbosity"] > 0:
            added = f"Added worker {name}. " if created else ""
            self.stderr.write(f"{added}This is its token, which replaces any it had and isn't shown again:")
        self.stdout.write(worker_tokens.issue(worker))

    def _set_client_id(self, name: str, client_id: str) -> None:
        worker = Worker.objects.filter(name=name).first() or Worker(name=name)
        worker.cf_access_client_id = client_id
        try:
            worker.full_clean(exclude=["token_hash"])
        except ValidationError as error:
            raise CommandError(" ".join(error.messages)) from error
        created = worker.pk is None
        worker.save()
        added = f"Added worker {name}. " if created else ""
        done = f"Set {name}'s service token client ID." if client_id else f"Cleared {name}'s service token client ID."
        self.stderr.write(added + done)
