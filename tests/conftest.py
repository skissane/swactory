from pathlib import Path

import pytest
from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import User
from django.db import connection
from pytest_django.fixtures import Settings


def pytest_configure() -> None:
    """Set the settings that come from the environment, which the tests set themselves."""
    settings.SECRET_KEY = "a key only for the tests"
    settings.DEBUG = False
    settings.ALLOWED_HOSTS = ["testserver"]
    settings.SWACTORY_GITHUB_TOKEN = settings.SWACTORY_GITHUB_CLIENT_ID = ""
    settings.SWACTORY_CF_ACCESS_TEAM_DOMAIN = settings.SWACTORY_CF_ACCESS_AUD = settings.SWACTORY_CF_WORKER_AUD = ""
    settings.SWACTORY_CF_API_AUD = ""
    settings.SWACTORY_CF_API_CLIENT_IDS = frozenset()
    settings.SWACTORY_GITHUB_TOKEN_FILE = None
    settings.SWACTORY_UPGRADE_DIR = None
    settings.SWACTORY_IMAGE = settings.SWACTORY_COMMIT_ID = ""


@pytest.fixture(autouse=True)
def _data_dir(settings: Settings, tmp_path: Path) -> None:
    """Keep anything a test writes to the data directory out of the source tree."""
    settings.SWACTORY_DATA_DIR = tmp_path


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
