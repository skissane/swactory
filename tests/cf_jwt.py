"""Signing Cloudflare Access tokens for the tests, with keys that a fake team publishes."""

import json
import time
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

TEAM_DOMAIN = "https://example.cloudflareaccess.com"
AUD = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
# The AUD of the Access application for /api/worker/ alone.
WORKER_AUD = "fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210"
# The AUD of the Access application for /api/v1/ alone.
API_AUD = "00112233445566778899aabbccddeeff00112233445566778899aabbccddeeff"
CLIENT_ID = "0123456789abcdef0123456789abcdef.access"
# The client ID of a service token that may read the REST API.
API_CLIENT_ID = "fedcba9876543210fedcba9876543210.access"


def make_rsa_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def public_jwk(private_key: rsa.RSAPrivateKey, kid: str) -> dict[str, Any]:
    jwk: dict[str, Any] = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key()))
    jwk.update(kid=kid, alg="RS256", use="sig")
    return jwk


def sign_jwt(
    private_key: rsa.RSAPrivateKey,
    *,
    kid: str = "kid-1",
    email: str | None = "simon@example.com",
    common_name: str | None = None,
    aud: str = AUD,
    iss: str = TEAM_DOMAIN,
    exp_offset: int = 300,
) -> str:
    payload: dict[str, Any] = {"aud": aud, "iss": iss, "exp": int(time.time()) + exp_offset}
    if email is not None:
        payload["email"] = email
    if common_name is not None:
        payload["common_name"] = common_name
    return jwt.encode(payload, private_key, algorithm="RS256", headers={"kid": kid})
