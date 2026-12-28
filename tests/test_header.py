from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse
from pytest_django.fixtures import Settings

from swactory.core.admin_site import build_site_header

SHA = "0123456789abcdef0123456789abcdef01234567"
LINK = f'href="https://github.com/skissane/swactory/commit/{SHA}"'


def header(client: Client, name: str) -> str:
    response = client.get(reverse(name))
    assert response.status_code == 200
    html = response.content.decode()
    return html[html.index("<header") : html.index("</header>")]


def test_shows_the_commit_linked_to_github_once_logged_in(client: Client, user: User, settings: Settings) -> None:
    settings.SWACTORY_COMMIT_ID = SHA
    client.force_login(user)
    html = header(client, "index")
    assert LINK in html
    assert f'title="{SHA}"><code>0123456</code></a>' in html


def test_shows_the_commit_from_the_image_tag(client: Client, user: User, settings: Settings) -> None:
    settings.SWACTORY_IMAGE = f"ghcr.io/skissane/swactory:sha-{SHA}"
    settings.SWACTORY_COMMIT_ID = "fallback"
    client.force_login(user)
    assert LINK in header(client, "index")


def test_shows_the_commit_without_a_link_before_login(client: Client, db: None, settings: Settings) -> None:
    settings.SWACTORY_COMMIT_ID = SHA
    html = header(client, "login")
    assert f'<code class="commit" title="{SHA}">0123456</code>' in html
    assert "github.com" not in html


def test_shows_no_commit_when_it_isnt_known(client: Client, user: User) -> None:
    client.force_login(user)
    html = header(client, "index")
    assert "commit" not in html


def test_admin_shows_the_commit_linked_to_github(client: Client, db: None, settings: Settings) -> None:
    settings.SWACTORY_COMMIT_ID = SHA
    client.force_login(User.objects.create_superuser("admin", password="a password only for the tests"))
    html = header(client, "admin:index")
    assert LINK in html
    assert ">0123456</a></code>" in html


def test_admin_shows_no_commit_when_it_isnt_known(client: Client, db: None) -> None:
    client.force_login(User.objects.create_superuser("admin", password="a password only for the tests"))
    html = header(client, "admin:index")
    assert "swactory</a>" in html
    assert "<code" not in html


def test_admin_header_without_a_link() -> None:
    assert build_site_header(sha=SHA, link=False) == (
        f'swactory <code style="color: var(--header-branding-color);" title="{SHA}">0123456</code>'
    )
