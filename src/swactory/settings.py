"""Django's settings.

The secret key, DEBUG and the allowed hosts come from the environment, so that
no secret is committed:

- DJANGO_SECRET_KEY is the secret key. Django refuses to sign anything with an
  empty key, so a server needs it set, except that with DEBUG on it's made
  once and kept in `secret_key` in the current directory.
- DJANGO_DEBUG set to `true`, in any case, turns DEBUG on.
- DJANGO_ALLOWED_HOSTS is a comma-separated list of the host names to serve.
- DJANGO_HTTPS set to `true`, in any case, makes browsers send cookies only over
  HTTPS, for a server that's behind an HTTPS proxy.
- SWACTORY_GITHUB_TOKEN is the token that the controller calls the GitHub API
  with, and SWACTORY_GITHUB_TOKEN_FILE is a file to read it from instead.
  Without one, it doesn't check that repositories exist.
"""

import os
from pathlib import Path

import django_stubs_ext

from swactory.protocol import MAX_REQUEST_BYTES
from swactory.secret_key import read_or_create

# Lets the classes that django-stubs makes generic, such as QuerySet, take type arguments at run time.
django_stubs_ext.monkeypatch()

DEBUG = os.environ.get("DJANGO_DEBUG", "").lower() == "true"
SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "") or (read_or_create(Path("secret_key")) if DEBUG else "")
ALLOWED_HOSTS = [host.strip() for host in os.environ.get("DJANGO_ALLOWED_HOSTS", "").split(",") if host.strip()]

# gunicorn turns a proxy's X-Forwarded-Proto into the request's scheme, so Django needs no setting for that.
SESSION_COOKIE_SECURE = CSRF_COOKIE_SECURE = os.environ.get("DJANGO_HTTPS", "").lower() == "true"

GITHUB_TOKEN_FILE = os.environ.get("SWACTORY_GITHUB_TOKEN_FILE", "")
GITHUB_TOKEN = (
    Path(GITHUB_TOKEN_FILE).read_text(encoding="utf-8")
    if GITHUB_TOKEN_FILE
    else os.environ.get("SWACTORY_GITHUB_TOKEN", "")
).strip()

INSTALLED_APPS = [
    "django.contrib.admin",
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
    "swactory.core.middleware.LoginRequiredMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

# Room for a worker's largest update: a full batch of log lines, and a result.
DATA_UPLOAD_MAX_MEMORY_SIZE = MAX_REQUEST_BYTES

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
            ],
        },
    },
]

# DJANGO_DATABASE is the SQLite database's path (default: db.sqlite3 in the current directory).
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": Path(os.environ.get("DJANGO_DATABASE", "db.sqlite3")),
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

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
# Where `manage.py collectstatic` puts the static files that whitenoise serves
# (DJANGO_STATIC_ROOT, default: staticfiles in the current directory).
STATIC_ROOT = Path(os.environ.get("DJANGO_STATIC_ROOT", "staticfiles"))
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedStaticFilesStorage"},
}
