"""Cognito JWT verification for Lambdas that sit outside AgentCore (diagram steps 1-3).

AgentCore Runtime and Gateway verify JWTs themselves. The WebSocket API cannot use a native
JWT authorizer, so the Agent API verifies the token in code:

* signature against the user pool JWKS (keys cached across warm invocations),
* ``iss`` = the user pool, ``token_use`` = ``access``, ``client_id`` in the allow-list,
* ``exp`` with 30 s clock skew.

Example: an Entra ID user signs in through Cognito federation; the web app receives a
Cognito access token with ``cognito:groups=["mx_controller"]`` and
``custom:tenant_id="example-air"`` (added by a pre-token-generation trigger from Entra
group membership).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

import jwt


class AuthError(Exception):
    pass


@dataclass(frozen=True)
class VerifiedUser:
    user_id: str
    tenant_id: str
    roles: tuple[str, ...]
    token: str


@lru_cache(maxsize=1)
def _jwks_client(issuer: str) -> jwt.PyJWKClient:
    return jwt.PyJWKClient(f"{issuer}/.well-known/jwks.json", cache_keys=True, lifespan=3600)


def verify_access_token(
    token: str, *, issuer: str | None = None, client_ids: set[str] | None = None
) -> VerifiedUser:
    issuer = issuer or os.environ["COGNITO_ISSUER"]
    client_ids = client_ids or set(os.environ["COGNITO_CLIENT_IDS"].split(","))
    try:
        key = _jwks_client(issuer).get_signing_key_from_jwt(token)
        claims: dict[str, Any] = jwt.decode(
            token,
            key.key,
            algorithms=["RS256"],
            issuer=issuer,
            leeway=30,
            options={"require": ["exp", "iat", "sub", "token_use"], "verify_aud": False},
        )
    except jwt.PyJWTError as exc:
        raise AuthError(f"invalid token: {exc}") from exc

    # Cognito access tokens carry client_id instead of aud.
    if claims.get("token_use") != "access" or claims.get("client_id") not in client_ids:
        raise AuthError("token not issued for this application")
    return VerifiedUser(
        user_id=claims["sub"],
        tenant_id=claims.get("custom:tenant_id", ""),
        roles=tuple(claims.get("cognito:groups", [])),
        token=token,
    )
