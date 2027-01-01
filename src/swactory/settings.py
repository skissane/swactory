"""Django settings for swactory.

Everything that varies per install comes from ``SWACTORY_*`` environment
variables; in a deployment, ``install.py`` writes them to
``/etc/opt/swactory/swactory.env`` and Compose passes them to the containers.
"""

import os
import re
import secrets
from pathlib import Path

import django_stubs_ext
from django.core.exceptions import ImproperlyConfigured

from swactory.protocol import MAX_REQUEST_BYTES

# Lets the classes that django-stubs makes generic, such as QuerySet, take type arguments at run time.
django_stubs_ext.monkeypatch()

# The repository root (src/swactory/settings.py is three levels down).
BASE_DIR = Path(__file__).resolve().parent.parent.parent


def _env_path(name: str) -> Path | None:
    value = os.environ.get(name)
    return Path(value) if value else None


def _env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None or not value.strip():
        return default
    normalized = value.strip().lower()
    if normalized in ("1", "true"):
        return True
    if normalized in ("0", "false"):
        return False
    raise ImproperlyConfigured(f"{name} must be 1/true or 0/false, not {value!r}.")


def _env_list(name: str) -> list[str]:
    items = (item.strip() for item in os.environ.get(name, "").split(","))
    return [item for item in items if item]


# The directory for the database and the secret key: /data in the containers
# (the Dockerfile sets it), else the repository root, for local development.
SWACTORY_DATA_DIR = _env_path("SWACTORY_DATA_DIR") or BASE_DIR
SWACTORY_UPGRADE_DIR = _env_path("SWACTORY_UPGRADE_DIR")


def _write_new_file_private(path: Path, text: str) -> None:
    """Create and write a text file readable only by its owner and group."""
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o640)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)


def _secret_key(path: Path) -> str:
    """The key stored at ``path``, created there first if it's missing or empty."""
    try:
        stored = path.read_text(encoding="utf-8").strip() if path.exists() else ""
    except OSError as e:
        raise ImproperlyConfigured(f"Could not read secret key file {path}: {e}.") from e
    if stored:
        return stored
    key = secrets.token_hex(50)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise ImproperlyConfigured(f"Could not write secret key file {path}: {e}.") from e
    try:
        _write_new_file_private(path, key + "\n")
    except FileExistsError:
        # Another container created it first: use theirs.
        return path.read_text(encoding="utf-8").strip()
    except OSError as e:
        raise ImproperlyConfigured(f"Could not write secret key file {path}: {e}.") from e
    return key


SECRET_KEY = _secret_key(_env_path("SWACTORY_SECRET_KEY_FILE") or SWACTORY_DATA_DIR / "secret_key")

# On for local development; the Docker image turns it off.
DEBUG = _env_bool("SWACTORY_DEBUG", True)

# Hostnames such as swactory.example.com at which an HTTPS reverse proxy (such
# as Cloudflare Tunnel) also serves the UI. Bare names: no scheme, port or path.
_HOSTNAME = re.compile(r"[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)*")


def _env_hostnames(name: str) -> list[str]:
    hosts = _env_list(name)
    for host in hosts:
        if not _HOSTNAME.fullmatch(host):
            raise ImproperlyConfigured(f"{name} must be hostnames such as swactory.example.com, not {host!r}.")
    return [host.lower() for host in hosts]


SWACTORY_PUBLIC_HOSTS = _env_hostnames("SWACTORY_PUBLIC_HOSTS")


def _env_cf_access_team_domain(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        return ""
    scheme, sep, rest = value.partition("://")
    host = (rest if sep else value).removesuffix("/")
    if (sep and scheme.lower() != "https") or not _HOSTNAME.fullmatch(host):
        raise ImproperlyConfigured(
            f"{name} must be a Cloudflare Access team domain such as https://example.cloudflareaccess.com,"
            f" not {value!r}."
        )
    return f"https://{host.lower()}"


def _env_cf_access_aud(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if any(char.isspace() for char in value):
        raise ImproperlyConfigured(f"{name} must not contain whitespace, not {value!r}.")
    return value


_CLIENT_ID = re.compile(r"[A-Za-z0-9._-]+")


def _env_client_ids(name: str) -> frozenset[str]:
    ids = _env_list(name)
    for value in ids:
        if not _CLIENT_ID.fullmatch(value):
            raise ImproperlyConfigured(f"{name} must be service token client IDs, not {value!r}.")
    return frozenset(ids)


# Logging in automatically through Cloudflare Access (see swactory.core.cf_access), on only when both are set.
SWACTORY_CF_ACCESS_TEAM_DOMAIN = _env_cf_access_team_domain("SWACTORY_CF_ACCESS_TEAM_DOMAIN")
SWACTORY_CF_ACCESS_AUD = _env_cf_access_aud("SWACTORY_CF_ACCESS_AUD")
# The AUD of the Access application for /api/worker/ alone, whose tokens name a worker's service token.
SWACTORY_CF_WORKER_AUD = _env_cf_access_aud("SWACTORY_CF_WORKER_AUD")
# The AUD of the Access application for /api/v1/ alone, and the client IDs of the service tokens it lets read the API.
SWACTORY_CF_API_AUD = _env_cf_access_aud("SWACTORY_CF_API_AUD")
SWACTORY_CF_API_CLIENT_IDS = _env_client_ids("SWACTORY_CF_API_CLIENT_IDS")


# The UI is published on the host's loopback address only, so it's reached
# there (directly or through an SSH tunnel) or through the proxy.
ALLOWED_HOSTS = ["localhost", "127.0.0.1", "[::1]", *SWACTORY_PUBLIC_HOSTS]
# The proxy terminates HTTPS, so a login form posted through it has an https
# origin, which doesn't match the plain-HTTP request Django sees unless the
# proxy's X-Forwarded-Proto header says it came over HTTPS. Only the proxy (or
# something else on the host) can reach the published port to send it.
CSRF_TRUSTED_ORIGINS = [f"https://{host}" for host in SWACTORY_PUBLIC_HOSTS]
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https") if SWACTORY_PUBLIC_HOSTS else None

# The container image this stack runs and the commit it was built from.
SWACTORY_IMAGE = os.environ.get("SWACTORY_IMAGE", "").strip()
SWACTORY_COMMIT_ID = os.environ.get("SWACTORY_COMMIT_ID", "").strip()
SWACTORY_GITHUB_REPO = "skissane/swactory"
SWACTORY_COMMIT_URL_BASE = f"https://github.com/{SWACTORY_GITHUB_REPO}/commit/"

# The token that the controller calls the GitHub API with, or a file to read it
# from instead. Without one, it doesn't check that repositories exist.
SWACTORY_GITHUB_TOKEN_FILE = _env_path("SWACTORY_GITHUB_TOKEN_FILE")
SWACTORY_GITHUB_TOKEN = (
    SWACTORY_GITHUB_TOKEN_FILE.read_text(encoding="utf-8")
    if SWACTORY_GITHUB_TOKEN_FILE
    else os.environ.get("SWACTORY_GITHUB_TOKEN", "")
).strip()

# The client ID of the OAuth App that staff sign the controller in to GitHub
# with, on its GitHub page, when there's no token above. The App must have
# Enable Device Flow ticked, and needs no client secret.
SWACTORY_GITHUB_CLIENT_ID = os.environ.get("SWACTORY_GITHUB_CLIENT_ID", "").strip()

INSTALLED_APPS = [
    "swactory.apps.SwactoryAdminConfig",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    # Has whitenoise serve the static files for runserver too. Django's own way
    # sends no Cache-Control, so a browser may go on using an old stylesheet.
    # It must come before staticfiles, whose runserver it replaces.
    "whitenoise.runserver_nostatic",
    "django.contrib.staticfiles",
    # For the API docs' scripts and styles, which otherwise come from another site.
    "ninja",
    "swactory.core",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    # whitenoise serves the static files, and must come straight after SecurityMiddleware.
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "swactory.core.cf_access.CloudflareAccessMiddleware",
    "swactory.core.middleware.LoginRequiredMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

# Room for a worker's largest update: a full batch of log lines, and a result.
DATA_UPLOAD_MAX_MEMORY_SIZE = MAX_REQUEST_BYTES

AUTHENTICATION_BACKENDS = [
    "swactory.core.cf_access.CloudflareAccessBackend",
    "django.contrib.auth.backends.ModelBackend",
]

ROOT_URLCONF = "swactory.urls"
WSGI_APPLICATION = "swactory.wsgi.application"

LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "index"
LOGOUT_REDIRECT_URL = "login"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "swactory.core.version.context",
                "swactory.core.updates.context",
            ],
        },
    },
]

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": _env_path("SWACTORY_DB_PATH") or SWACTORY_DATA_DIR / "swactory.sqlite3",
        # Several workers and browsers write at once. IMMEDIATE takes the write
        # lock when a transaction starts, so one that reads and then writes
        # waits for the other writer, up to the timeout, rather than failing
        # with "database is locked". WAL lets readers carry on meanwhile.
        "OPTIONS": {
            "init_command": "PRAGMA journal_mode=WAL",
            "transaction_mode": "IMMEDIATE",
            "timeout": 30,
        },
    },
}
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

LANGUAGE_CODE = "en-au"
# Times are stored in UTC; this is only how they're shown. install.py sets it
# from the host's time zone.
TIME_ZONE = os.environ.get("SWACTORY_TIME_ZONE", "").strip() or "UTC"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
# Gunicorn doesn't serve static files, so WhiteNoise does. The Docker image
# sets SWACTORY_STATIC_ROOT and runs collectstatic into it at build time;
# elsewhere WhiteNoise serves from the apps' static directories while DEBUG is on.
STATIC_ROOT = os.environ.get("SWACTORY_STATIC_ROOT")


def _storages(static_root: str | None) -> dict[str, dict[str, str]]:
    """Name collected static files by their contents' hash, so a new release's files have new URLs.

    Otherwise a browser goes on using an old script for as long as a cache in front, such as
    Cloudflare's Browser Cache TTL, tells it to, whatever whitenoise's own Cache-Control says.
    Without collectstatic there's no manifest to name them from, so Django's default stays.
    """
    static = (
        "whitenoise.storage.CompressedManifestStaticFilesStorage"
        if static_root
        else "django.contrib.staticfiles.storage.StaticFilesStorage"
    )
    return {
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": static},
    }


STORAGES = _storages(STATIC_ROOT)


def _log_format() -> str:
    """The format of a log line, which starts with the time unless ``SWACTORY_LOG_TIMESTAMPS`` is off.

    Docker's journald driver timestamps every line, so the containers turn it off.
    """
    log_format = "{levelname} {name}: {message}"
    if _env_bool("SWACTORY_LOG_TIMESTAMPS", True):
        return "{asctime} " + log_format
    return log_format


# Send Django's and the app's logs to stderr, where Docker (and so journald)
# collects them.
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"stderr": {"format": _log_format(), "style": "{"}},
    "handlers": {"stderr": {"class": "logging.StreamHandler", "formatter": "stderr"}},
    "loggers": {
        "django": {"handlers": ["stderr"], "level": "INFO"},
        "swactory": {"handlers": ["stderr"], "level": "INFO"},
    },
}
