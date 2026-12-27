from unittest import mock

import pytest
from django.db import DatabaseError
from django.test import Client
from pytest_django.fixtures import Settings

from swactory.core import version


@pytest.mark.django_db
def test_healthz_ok(client: Client, settings: Settings) -> None:
    settings.SWACTORY_IMAGE = ""
    settings.SWACTORY_COMMIT_ID = "abc123"
    response = client.get("/healthz/")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "commit": "abc123"}


@pytest.mark.django_db
def test_healthz_prefers_image_sha(client: Client, settings: Settings) -> None:
    sha = "0123456789abcdef0123456789abcdef01234567"
    settings.SWACTORY_IMAGE = f"ghcr.io/skissane/swactory:sha-{sha}"
    settings.SWACTORY_COMMIT_ID = "fallback"
    response = client.get("/healthz/")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "commit": sha}

    settings.SWACTORY_IMAGE = "ghcr.io/skissane/swactory:latest"
    response = client.get("/healthz/")
    assert response.json() == {"status": "ok", "commit": "fallback"}


@pytest.mark.django_db
def test_healthz_database_error(client: Client) -> None:
    with mock.patch("swactory.core.health.connection.cursor", side_effect=DatabaseError("boom")):
        response = client.get("/healthz/")
    assert response.status_code == 503
    assert response.json()["problem"] == "database error"


@pytest.mark.django_db
def test_healthz_unexpected_error(client: Client) -> None:
    with mock.patch("swactory.core.health.MigrationExecutor", side_effect=RuntimeError("boom")):
        response = client.get("/healthz/")
    assert response.status_code == 503
    assert response.json()["problem"] == "unhealthy"


@pytest.mark.django_db
def test_healthz_unapplied_migrations(client: Client) -> None:
    migration = mock.Mock(app_label="core", name="0001_initial")
    with mock.patch("swactory.core.health.MigrationExecutor") as executor:
        executor.return_value.migration_plan.return_value = [(migration, False)]
        response = client.get("/healthz/")
    assert response.status_code == 503
    assert response.json()["problem"] == "unapplied migrations"


def test_healthz_rejects_post(client: Client) -> None:
    assert client.post("/healthz/").status_code == 405


@pytest.mark.parametrize(
    ("image", "sha"),
    [("swactory:local-ABCDEF0", "abcdef0"), ("localhost:5000/swactory", ""), ("swactory:sha-zzzzzzz", ""), (" ", "")],
)
def test_parse_image_sha(image: str, sha: str) -> None:
    assert version.parse_image_sha(image) == sha
