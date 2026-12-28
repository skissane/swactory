"""Management command: ensure_superuser.

Creates or repairs a superuser account non-interactively; the migrate service
runs it after every migration.

If the user (``--username``, default ``admin``) doesn't exist, it's created as
a superuser. Its password is ``$SWACTORY_INITIAL_ADMIN_PASSWORD`` (stripped) if
that's non-blank, else the contents (stripped) of
``$SWACTORY_INITIAL_ADMIN_PASSWORD_FILE`` if that's set and the file is
non-empty; neither is printed, as the operator already knows it. Otherwise a
random password is generated and printed.

If the user exists, ``is_active``, ``is_staff`` and ``is_superuser`` are set if
any is off. Its password is left alone.

Its email address is ``--email``, else ``$SWACTORY_ADMIN_EMAIL`` (stripped),
which install.py's ``--admin-email`` sets, so that Cloudflare Access can log
the user in. Either one also sets it on a user that exists already.
"""

import os
import secrets
from pathlib import Path
from typing import Any, override

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandParser

DEFAULT_USERNAME = "admin"


class Command(BaseCommand):
    help = "Ensure a superuser account exists. Creates or repairs the account non-interactively."

    @override
    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--username", default=DEFAULT_USERNAME, help=f"Username of the superuser (default: {DEFAULT_USERNAME})."
        )
        parser.add_argument("--email", default="", help="Email address (default: $SWACTORY_ADMIN_EMAIL).")

    @override
    def handle(self, *args: Any, **options: Any) -> None:
        User = get_user_model()
        username = options["username"]
        email = options["email"].strip() or os.environ.get("SWACTORY_ADMIN_EMAIL", "").strip()

        try:
            user = User.objects.get(**{User.USERNAME_FIELD: username})
        except User.DoesNotExist:
            initial = _initial_password()
            if initial is not None:
                password, source = initial
                User.objects.create_superuser(username=username, email=email, password=password)
                self.stdout.write(f"Created superuser '{username}' using the password from {source}.")
            else:
                password = secrets.token_hex(16)
                User.objects.create_superuser(username=username, email=email, password=password)
                self.stdout.write(f"Created superuser '{username}' with password: {password}")
                self.stdout.write("Change this password after first login.")
            return

        if not (user.is_active and user.is_staff and user.is_superuser):
            user.is_active = True
            user.is_staff = True
            user.is_superuser = True
            user.save()
            self.stdout.write(f"Repaired superuser '{username}'.")
        if email and user.email != email:
            user.email = email
            user.save(update_fields=["email"])
            self.stdout.write(f"Set the email address of '{username}' to {email}.")


def _initial_password() -> tuple[str, str] | None:
    """(password, description of where it came from), or None."""
    password = os.environ.get("SWACTORY_INITIAL_ADMIN_PASSWORD", "").strip()
    if password:
        return password, "$SWACTORY_INITIAL_ADMIN_PASSWORD"
    file_name = os.environ.get("SWACTORY_INITIAL_ADMIN_PASSWORD_FILE", "").strip()
    if not file_name:
        return None
    path = Path(file_name)
    password = path.read_text(encoding="utf-8").strip() if path.exists() else ""
    return (password, str(path)) if password else None
