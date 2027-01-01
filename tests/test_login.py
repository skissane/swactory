import pytest
from django.contrib.auth.models import User
from django.test import Client


@pytest.mark.parametrize("path", ["/", "/api/docs", "/api/openapi.json"])
def test_an_anonymous_request_goes_to_the_login_page(client: Client, path: str) -> None:
    response = client.get(path)
    assert response.status_code == 302
    assert response["Location"] == f"/login/?next={path}"


def test_the_admin_has_its_own_login_page(client: Client) -> None:
    assert client.get("/admin/")["Location"] == "/admin/login/?next=/admin/"


def test_an_anonymous_request_for_an_unknown_page_finds_nothing(client: Client) -> None:
    assert client.get("/nowhere").status_code == 404


def test_logging_in_and_out(client: Client, user: User) -> None:
    assert "<h1>Log in</h1>" in client.get("/login/").content.decode()
    details = {"username": "simon", "password": "a password only for the tests", "next": "/api/docs"}
    assert client.post("/login/", details)["Location"] == "/api/docs"
    assert client.get("/api/openapi.json").status_code == 200
    page = client.get("/").content.decode()
    assert "Log out" in page
    assert "/admin/" not in page
    assert client.post("/logout/")["Location"] == "/login/"
    assert client.get("/").status_code == 302


def test_a_wrong_password(client: Client, user: User) -> None:
    response = client.post("/login/", {"username": "simon", "password": "wrong"})
    assert response.status_code == 200
    assert "Please enter a correct username and password" in response.content.decode()


def test_staff_see_a_link_to_the_admin(admin_client: Client) -> None:
    assert 'href="/admin/"' in admin_client.get("/").content.decode()


@pytest.mark.usefixtures("user")
def test_the_pages_link_to_the_api_docs(client: Client) -> None:
    client.login(username="simon", password="a password only for the tests")
    # The REST API's docs, which link to the workers' API's.
    assert 'href="/api/v1/docs"' in client.get("/").content.decode()
    for url in ("/api/v1/docs", "/api/docs"):
        docs = client.get(url).content.decode()
        assert "static/ninja/swagger-ui-bundle.js" in docs
        # Nothing comes from another site.
        assert "https://" not in docs
