"""The secret key that a development server makes for itself."""

import os
import secrets
from pathlib import Path


def read_or_create(path: Path) -> str:
    """The key in the file at path, which is made with a new random key if it's missing."""
    try:
        with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w", encoding="utf-8") as file:
            file.write(secrets.token_urlsafe(50))
    except FileExistsError:
        pass
    return path.read_text(encoding="utf-8")
