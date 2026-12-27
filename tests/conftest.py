from collections.abc import Iterator

import pytest
from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import User
from django.db import connection
from django.test import override_settings


def pytest_configure() -> None:
    """Set the settings that come from the environment, which the tests set themselves."""
    settings.SECRET_KEY = "a key only for the tests"
    settings.DEBUG = False
    settings.ALLOWED_HOSTS = ["testserver"]
    settings.GITHUB_TOKEN = ""
    settings.GITHUB_TOKEN_FILE = ""


@pytest.fixture(scope="session", autouse=True)
def _static_root(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """A static files directory, which whitenoise warns is missing until `manage.py collectstatic` makes it."""
    with override_settings(STATIC_ROOT=tmp_path_factory.mktemp("static")):
        yield


@pytest.fixture(scope="session")
def django_db_modify_db_settings(tmp_path_factory: pytest.TempPathFactory) -> None:
    """Use a database file, as an in-memory one, the default, has neither WAL mode nor waits for locks."""
    connection.settings_dict["TEST"]["NAME"] = str(tmp_path_factory.mktemp("database") / "test.sqlite3")


@pytest.fixture
def user(db: None) -> User:
    return User.objects.create_user("simon", password="a password only for the tests")


@pytest.fixture
def portfolio(db: None) -> None:
    """A portfolio that has owner/repo, so that tests can submit jobs for it."""
    # The models can't be imported at the top, as pytest loads this file before it sets Django up.
    portfolio = apps.get_model("core", "Portfolio").objects.create(name="Mine")
    portfolio.repositories.create(name="owner/repo")
