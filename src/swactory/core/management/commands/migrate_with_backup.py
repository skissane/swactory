"""Management command: migrate_with_backup."""

from typing import Any, override

from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from swactory.core import backups


class Command(BaseCommand):
    help = "Run migrate, first backing up the database if that would change it."

    @override
    def handle(self, *args: Any, **options: Any) -> None:
        executor = MigrationExecutor(connection)
        is_new = not executor.loader.applied_migrations
        if not is_new and executor.migration_plan(executor.loader.graph.leaf_nodes()):
            self.stdout.write(f"Backed up the database to {backups.back_up(backups.AUTOMATIC)}.")
            backups.prune()
        call_command("migrate", interactive=False, stdout=self.stdout, stderr=self.stderr)
