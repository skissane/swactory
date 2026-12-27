"""Management command: ensure_superuser."""

import secrets
from typing import Any, override

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand

USERNAME = "admin"


class Command(BaseCommand):
    help = f"Add a superuser named {USERNAME}, and print its password, unless there's a superuser already."

    @override
    def handle(self, *args: Any, **options: Any) -> None:
        if User.objects.filter(is_superuser=True).exists():
            return
        password = secrets.token_urlsafe(16)
        User.objects.create_superuser(USERNAME, password=password)
        self.stdout.write(f"Added the superuser {USERNAME}, with this password, which isn't shown again: {password}")
