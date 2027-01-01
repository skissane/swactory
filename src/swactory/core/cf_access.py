"""Logging in automatically through Cloudflare Access, as netrecon does.

Cloudflare Access sends a signed token in the ``Cf-Access-Jwt-Assertion``
header with each request that it lets through. When
``SWACTORY_CF_ACCESS_TEAM_DOMAIN`` and ``SWACTORY_CF_ACCESS_AUD`` are both set,
the token on a GET or HEAD request is checked against the team's public keys,
its audience and its issuer, and the active user with its email address is
logged in. No user is ever created, and on any error the person sees the login
page as usual. Workers' calls to ``/api/worker/`` never log anyone in.

When ``SWACTORY_CF_WORKER_AUD`` is set too, to the AUD of an Access application
for ``/api/worker/`` alone, a worker may call that API with its service token
alone: `verify_service_token` gives the token's client ID, which names the
worker (see `swactory.core.worker_api`).

Likewise, when ``SWACTORY_CF_API_AUD`` and ``SWACTORY_CF_API_CLIENT_IDS`` are
set, the REST API under ``/api/v1/`` lets in the service tokens with those
client IDs, to read it (see `swactory.api.v1`).
"""

import logging
import threading
from collections.abc import Callable
from typing import Any, override

import jwt
from django.conf import settings
from django.contrib.auth import authenticate, get_user_model, login
from django.contrib.auth.backends import BaseBackend
from django.contrib.auth.models import User
from django.http import HttpRequest, HttpResponseBase

logger = logging.getLogger(__name__)

HEADER_NAME = "Cf-Access-Jwt-Assertion"
# Where Cloudflare Access ends its own session, so that the next request doesn't log the person in again.
LOGOUT_URL = "/cdn-cgi/access/logout"
WORKER_API_PATH = "/api/worker/"
REST_API_PATH = "/api/v1/"
JWKS_TIMEOUT = 5
JWKS_CACHE_LIFESPAN = 3600
ALLOWED_ALGORITHMS = ["RS256"]

_client_lock = threading.Lock()
_jwk_client: tuple[str, jwt.PyJWKClient] | None = None


def is_enabled() -> bool:
    """Whether Cloudflare Access login is on: both the team domain and the AUD are set."""
    return bool(settings.SWACTORY_CF_ACCESS_TEAM_DOMAIN and settings.SWACTORY_CF_ACCESS_AUD)


def jwks_url(team_domain: str) -> str:
    """Where the team publishes the public keys that sign its tokens."""
    return f"{team_domain}/cdn-cgi/access/certs"


def _get_jwk_client(url: str) -> jwt.PyJWKClient:
    """A client for the keys at ``url``, which caches them, made the first time it's needed."""
    global _jwk_client
    with _client_lock:
        if _jwk_client is None or _jwk_client[0] != url:
            client = jwt.PyJWKClient(url, cache_jwk_set=True, lifespan=JWKS_CACHE_LIFESPAN, timeout=JWKS_TIMEOUT)
            _jwk_client = (url, client)
        return _jwk_client[1]


def reset_jwk_client() -> None:
    """Forget the client and its keys (for the tests)."""
    global _jwk_client
    with _client_lock:
        _jwk_client = None


def worker_login_is_enabled() -> bool:
    """Whether workers may log in with a service token alone: the team domain and the workers' AUD are set."""
    return bool(settings.SWACTORY_CF_ACCESS_TEAM_DOMAIN and settings.SWACTORY_CF_WORKER_AUD)


def _decode(token: str, *, aud: str, identity: str) -> str | None:
    """The non-empty ``identity`` claim of a valid token for the application ``aud``, or None if it isn't valid."""
    team_domain = settings.SWACTORY_CF_ACCESS_TEAM_DOMAIN
    try:
        signing_key = _get_jwk_client(jwks_url(team_domain)).get_signing_key_from_jwt(token)
        payload: dict[str, Any] = jwt.decode(
            token,
            key=signing_key.key,
            algorithms=ALLOWED_ALGORITHMS,
            audience=aud,
            issuer=team_domain,
            options={"require": ["exp", "iss", "aud", identity]},
        )
    except jwt.PyJWKClientConnectionError as error:
        logger.warning("cf-access: can't fetch the public keys: %s", error)
        return None
    except jwt.PyJWTError as error:
        logger.info("cf-access: %s", error)
        return None
    value = payload[identity]
    if not isinstance(value, str) or not value.strip():
        logger.info("cf-access: missing %s", identity)
        return None
    return value.strip()


def verify_token(token: str) -> str | None:
    """The email address that a valid token is for, or None if it isn't valid."""
    return _decode(token, aud=settings.SWACTORY_CF_ACCESS_AUD, identity="email")


def verify_service_token(token: str) -> str | None:
    """The client ID of the service token that a valid token for the workers' API is for, or None if it isn't valid.

    Only the Access application for ``/api/worker/`` issues tokens for its AUD,
    and a service token's names its client ID in ``common_name``, as netrecon's
    deploy endpoint relies on.
    """
    if not worker_login_is_enabled():
        return None
    return _decode(token, aud=settings.SWACTORY_CF_WORKER_AUD, identity="common_name")


def api_login_is_enabled() -> bool:
    """Whether service tokens may read the REST API: the team domain, the API's AUD and its client IDs are set."""
    return bool(
        settings.SWACTORY_CF_ACCESS_TEAM_DOMAIN and settings.SWACTORY_CF_API_AUD and settings.SWACTORY_CF_API_CLIENT_IDS
    )


def verify_api_token(token: str) -> str | None:
    """The client ID of the trusted service token that a valid token for the REST API is for, or None.

    Only the Access application for ``/api/v1/`` issues tokens for its AUD, so
    neither a worker's token nor a person's gets in, and of its tokens, only
    those of the client IDs in ``SWACTORY_CF_API_CLIENT_IDS`` do.
    """
    if not api_login_is_enabled():
        return None
    client_id = _decode(token, aud=settings.SWACTORY_CF_API_AUD, identity="common_name")
    if client_id is None:
        return None
    if client_id not in settings.SWACTORY_CF_API_CLIENT_IDS:
        logger.info("cf-access: untrusted service token for the REST API")
        return None
    return client_id


class CloudflareAccessBackend(BaseBackend):
    """Authenticates the existing active user whose email address a valid token is for."""

    @override
    def authenticate(
        self,
        request: HttpRequest | None,
        cf_access_token: str | None = None,
        **kwargs: Any,
    ) -> User | None:
        if not is_enabled() or not cf_access_token:
            return None
        email = verify_token(cf_access_token)
        if email is None:
            return None
        matches = list(get_user_model().objects.filter(email__iexact=email)[:2])
        if not matches:
            logger.info("cf-access: no user has that email address")
            return None
        if len(matches) > 1:
            logger.info("cf-access: more than one user has that email address")
            return None
        user = matches[0]
        if not user.is_active:
            logger.info("cf-access: the user with that email address is inactive")
            return None
        return user

    @override
    def get_user(self, user_id: Any) -> User | None:
        return get_user_model().objects.filter(pk=user_id, is_active=True).first()


class CloudflareAccessMiddleware:
    """Logs in from a valid token on GET and HEAD requests, other than workers'."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponseBase]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponseBase:
        if (
            is_enabled()
            and request.method in ("GET", "HEAD")
            and not request.path.startswith(WORKER_API_PATH)
            and not request.user.is_authenticated
            and (token := request.headers.get(HEADER_NAME))
        ):
            user = authenticate(request, cf_access_token=token)
            if user is not None:
                login(request, user)
        return self.get_response(request)
