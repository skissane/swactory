import logging
import time
from collections.abc import Iterator
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from django.contrib.auth.models import User
from django.test import Client
from pytest_django.fixtures import Settings

from swactory.core import cf_access
from tests.cf_jwt import AUD, TEAM_DOMAIN, make_rsa_key, public_jwk, sign_jwt

BACKEND = "swactory.core.cf_access.CloudflareAccessBackend"


@pytest.fixture(scope="module")
def keys() -> tuple[rsa.RSAPrivateKey, rsa.RSAPrivateKey]:
    """The key that the team publishes, and another."""
    return make_rsa_key(), make_rsa_key()


@pytest.fixture(autouse=True)
def _reset_jwk_client() -> Iterator[None]:
    cf_access.reset_jwk_client()
    yield
    cf_access.reset_jwk_client()


@pytest.fixture
def jwks(monkeypatch: pytest.MonkeyPatch, keys: tuple[rsa.RSAPrivateKey, rsa.RSAPrivateKey]) -> dict[str, Any]:
    """The team's published keys, which the tests can count fetches of, or make unreachable."""
    state: dict[str, Any] = {"jwks": {"keys": [public_jwk(keys[0], "kid-1")]}, "fetches": 0, "error": None}

    def fetch_data(self: jwt.PyJWKClient) -> dict[str, Any]:
        state["fetches"] += 1
        if state["error"] is not None:
            raise state["error"]
        return dict(state["jwks"])

    monkeypatch.setattr(jwt.PyJWKClient, "fetch_data", fetch_data)
    return state


@pytest.fixture
def enabled(settings: Settings, jwks: dict[str, Any]) -> None:
    settings.SWACTORY_CF_ACCESS_TEAM_DOMAIN = TEAM_DOMAIN
    settings.SWACTORY_CF_ACCESS_AUD = AUD


@pytest.fixture
def simon(db: None) -> User:
    return User.objects.create_user("simon", email="simon@example.com", password="a password only for the tests")


def get(path: str, token: str, *, client: Client | None = None) -> tuple[Client, int]:
    client = client or Client()
    return client, client.get(path, headers={cf_access.HEADER_NAME: token}).status_code


@pytest.mark.usefixtures("enabled", "simon")
def test_a_valid_token_logs_in(keys: tuple[rsa.RSAPrivateKey, rsa.RSAPrivateKey], jwks: dict[str, Any]) -> None:
    # The email address matches whatever its case.
    token = sign_jwt(keys[0], email="Simon@Example.COM")
    client, status = get("/", token)
    assert status == 200
    assert client.session["_auth_user_backend"] == BACKEND
    # The session keeps the person logged in, without checking again.
    assert client.get("/").status_code == 200
    head = Client()
    assert head.head("/", headers={cf_access.HEADER_NAME: token}).status_code == 200
    assert "_auth_user_id" in head.session
    # The keys are fetched once.
    assert jwks["fetches"] == 1


@pytest.mark.usefixtures("enabled", "simon")
@pytest.mark.parametrize(
    ("claims", "message"),
    [
        ({"exp_offset": -60}, "Signature has expired"),
        ({"aud": "another-aud"}, "Audience doesn't match"),
        ({"iss": "https://other.cloudflareaccess.com"}, "Invalid issuer"),
        ({"email": None}, 'Token is missing the "email" claim'),
        ({"email": "  "}, "missing email"),
        ({"email": "someone@example.com"}, "no user has that email address"),
        ({"kid": "kid-2"}, "Unable to find a signing key"),
    ],
)
def test_a_token_that_doesnt_log_in(
    keys: tuple[rsa.RSAPrivateKey, rsa.RSAPrivateKey],
    caplog: pytest.LogCaptureFixture,
    claims: dict[str, Any],
    message: str,
) -> None:
    token = sign_jwt(keys[0], **claims)
    with caplog.at_level(logging.INFO, logger="swactory.core.cf_access"):
        client, status = get("/", token)
    assert status == 302
    assert "_auth_user_id" not in client.session
    assert message in caplog.text
    assert token not in caplog.text


@pytest.mark.usefixtures("enabled", "simon")
def test_a_badly_signed_token(
    keys: tuple[rsa.RSAPrivateKey, rsa.RSAPrivateKey], caplog: pytest.LogCaptureFixture
) -> None:
    # Signed with the other key, but naming the published one.
    with caplog.at_level(logging.INFO, logger="swactory.core.cf_access"):
        assert get("/", sign_jwt(keys[1]))[1] == 302
    assert "Signature verification failed" in caplog.text


@pytest.mark.usefixtures("enabled", "simon")
def test_a_malformed_token_or_another_algorithm(caplog: pytest.LogCaptureFixture) -> None:
    hs256 = jwt.encode(
        {"email": "simon@example.com", "aud": AUD, "iss": TEAM_DOMAIN, "exp": int(time.time()) + 300},
        "a symmetric key that's long enough for HS256",
        algorithm="HS256",
        headers={"kid": "kid-1"},
    )
    with caplog.at_level(logging.INFO, logger="swactory.core.cf_access"):
        assert get("/", "not-a-token")[1] == 302
        assert get("/", hs256)[1] == 302
    assert "Not enough segments" in caplog.text
    assert "The specified alg value is not allowed" in caplog.text


@pytest.mark.usefixtures("enabled")
def test_an_inactive_or_ambiguous_user(
    simon: User, keys: tuple[rsa.RSAPrivateKey, rsa.RSAPrivateKey], caplog: pytest.LogCaptureFixture
) -> None:
    token = sign_jwt(keys[0])
    simon.is_active = False
    simon.save()
    with caplog.at_level(logging.INFO, logger="swactory.core.cf_access"):
        assert get("/", token)[1] == 302
    assert "inactive" in caplog.text
    simon.is_active = True
    simon.save()
    User.objects.create_user("other", email="SIMON@example.com")
    with caplog.at_level(logging.INFO, logger="swactory.core.cf_access"):
        assert get("/", token)[1] == 302
    assert "more than one user" in caplog.text


@pytest.mark.usefixtures("enabled", "simon")
def test_the_keys_unreachable(
    keys: tuple[rsa.RSAPrivateKey, rsa.RSAPrivateKey], jwks: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    jwks["error"] = jwt.PyJWKClientConnectionError("Fail to fetch data from the url, err: timed out")
    with caplog.at_level(logging.WARNING, logger="swactory.core.cf_access"):
        client, status = get("/", sign_jwt(keys[0]))
    assert status == 302
    assert "can't fetch the public keys" in caplog.text
    # The login page still works.
    assert client.get("/login/").status_code == 200


@pytest.mark.usefixtures("enabled", "simon")
def test_only_get_and_head_log_in(keys: tuple[rsa.RSAPrivateKey, rsa.RSAPrivateKey]) -> None:
    client = Client()
    client.post("/jobs/new/", headers={cf_access.HEADER_NAME: sign_jwt(keys[0])})
    assert "_auth_user_id" not in client.session


@pytest.mark.usefixtures("enabled", "simon")
def test_workers_calls_never_log_in(keys: tuple[rsa.RSAPrivateKey, rsa.RSAPrivateKey], jwks: dict[str, Any]) -> None:
    client, status = get("/api/worker/heartbeat", sign_jwt(keys[0]))
    assert status in (401, 405)
    assert "_auth_user_id" not in client.session
    assert jwks["fetches"] == 0


@pytest.mark.parametrize(("team_domain", "aud"), [("", ""), (TEAM_DOMAIN, ""), ("", AUD)])
@pytest.mark.usefixtures("simon")
def test_off_unless_both_are_set(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    keys: tuple[rsa.RSAPrivateKey, rsa.RSAPrivateKey],
    team_domain: str,
    aud: str,
) -> None:
    settings.SWACTORY_CF_ACCESS_TEAM_DOMAIN = team_domain
    settings.SWACTORY_CF_ACCESS_AUD = aud

    def fail(*args: object, **kwargs: object) -> object:
        raise AssertionError("The keys were fetched while Cloudflare Access login is off.")

    monkeypatch.setattr(jwt, "PyJWKClient", fail)
    assert get("/", sign_jwt(keys[0]))[1] == 302


@pytest.mark.usefixtures("enabled")
@pytest.mark.parametrize("path", ["/logout/", "/admin/logout/"])
def test_logging_out_of_cloudflare_access_too(
    simon: User, keys: tuple[rsa.RSAPrivateKey, rsa.RSAPrivateKey], path: str
) -> None:
    client = Client()
    client.force_login(simon)
    response = client.post(path, headers={cf_access.HEADER_NAME: sign_jwt(keys[0])})
    assert response["Location"] == cf_access.LOGOUT_URL
    assert "_auth_user_id" not in client.session
    # Without the header, it didn't come through Cloudflare Access, so the login page follows as usual.
    client.force_login(simon)
    assert client.post(path)["Location"] == "/login/"
    assert "_auth_user_id" not in client.session
