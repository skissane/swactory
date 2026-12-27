import importlib

import pytest
from django.contrib.auth.models import User
from django.core.handlers.wsgi import WSGIHandler
from django.core.management import call_command
from django.test import Client


def test_the_system_checks_pass() -> None:
    call_command("check", "--fail-level", "WARNING")


def test_the_health_endpoint(client: Client) -> None:
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


@pytest.mark.django_db
def test_the_migrations_match_the_models() -> None:
    call_command("makemigrations", "--check", "--dry-run")


def test_the_home_page(client: Client, user: User) -> None:
    client.force_login(user)
    response = client.get("/")
    assert response.status_code == 200
    assert "<h1>swactory</h1>" in response.content.decode()


def test_the_wsgi_application() -> None:
    # Imported here, where the tests' settings apply, as it loads the middleware.
    wsgi = importlib.import_module("swactory.wsgi")
    assert isinstance(wsgi.application, WSGIHandler)
