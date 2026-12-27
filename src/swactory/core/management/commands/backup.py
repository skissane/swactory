"""Management command: backup."""

from typing import Any, override

from django.core.management.base import BaseCommand

from swactory.core import backups


class Command(BaseCommand):
    help = "Copy the database, which can stay in use, into the backups directory beside it."

    @override
    def handle(self, *args: Any, **options: Any) -> None:
        self.stdout.write(f"Backed up the database to {backups.back_up('manual')}.")
