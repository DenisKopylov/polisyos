"""Provide a verified synthetic session for the local Clerk journey."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from uuid import uuid4

import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from starlette.datastructures import MutableHeaders
from starlette.middleware import Middleware

from polisyos.core.security import SPIFFEIdentityProvider
from polisyos.runtime.http.dev_identity_middleware import DevelopmentFixtureIdentityMiddleware
from polisyos.runtime.http.jwt_auth_middleware import JWTAuthMiddleware
from polisyos.runtime.http.security import build_fixture_identity_claims

if TYPE_CHECKING:
    import pytest
    from fastapi import FastAPI
    from starlette.types import ASGIApp, Receive, Scope, Send

VERIFIED_CLERK_PREFIX = "/api/v1/_dashboard_fixture_clerk/"
_SESSION_SUBJECT = "fixture-clerk-analyst"


class _ClerkFixtureSessionMiddleware:
    """Choose the verified session by a path confined to the fixture server."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        identity_provider: SPIFFEIdentityProvider,
        expected_cell_id: str | None,
        bearer: str,
    ) -> None:
        self._default = DevelopmentFixtureIdentityMiddleware(app)
        self._verified = JWTAuthMiddleware(
            app, identity_provider=identity_provider, expected_cell_id=expected_cell_id
        )
        self._bearer = bearer

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith(VERIFIED_CLERK_PREFIX):
            await self._default(scope, receive, send)
            return

        path = "/api/v1/" + scope["path"].removeprefix(VERIFIED_CLERK_PREFIX)
        verified_scope = {**scope, "path": path}
        if raw_path := scope.get("raw_path"):
            verified_scope["raw_path"] = raw_path.replace(
                VERIFIED_CLERK_PREFIX.encode(), b"/api/v1/", 1
            )
        headers = MutableHeaders(scope=verified_scope)
        headers.setdefault("authorization", f"Bearer {self._bearer}")
        await self._verified(verified_scope, receive, send)


def install_verified_clerk_session(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    """Install a memory-only issuer before the local fixture handles requests."""
    fixture_indices = [
        index
        for index, middleware in enumerate(app.user_middleware)
        if middleware.cls is DevelopmentFixtureIdentityMiddleware
    ]
    if len(fixture_indices) != 1 or app.middleware_stack is not None:
        raise RuntimeError("A fresh Runtime development fixture is required for the Clerk session")

    session_id = uuid4().hex
    signing_key = Ed25519PrivateKey.generate()
    issuer = f"https://clerk-fixture.invalid/{session_id}"
    jwks_uri = f"{issuer}/jwks"
    public_key = jwt.algorithms.OKPAlgorithm.to_jwk(signing_key.public_key(), as_dict=True)
    public_key.update(alg="EdDSA", kid=session_id, use="sig")
    fetch_data = jwt.PyJWKClient.fetch_data

    def read_fixture_jwks(client: jwt.PyJWKClient) -> dict[str, object]:
        if client.uri == jwks_uri:
            return {"keys": [public_key]}
        return fetch_data(client)

    monkeypatch.setattr(jwt.PyJWKClient, "fetch_data", read_fixture_jwks)
    fixture = build_fixture_identity_claims()
    now = datetime.now(UTC)
    bearer = jwt.encode(
        {
            "iss": issuer,
            "aud": fixture.aud,
            "sub": _SESSION_SUBJECT,
            "tenant_id": fixture.tenant_id,
            "cell_id": fixture.cell_id,
            "realm_access": {"roles": ["polisyos_analyst"]},
            "amr": ["mfa"],
            "iat": now,
            "exp": now + timedelta(minutes=30),
            "jti": session_id,
        },
        signing_key,
        algorithm="EdDSA",
        headers={"kid": session_id},
    )
    app.user_middleware[fixture_indices[0]] = Middleware(
        _ClerkFixtureSessionMiddleware,
        identity_provider=SPIFFEIdentityProvider(
            keycloak_issuer_url=issuer,
            keycloak_jwks_uri=jwks_uri,
            expected_audience=fixture.aud,
        ),
        expected_cell_id=fixture.cell_id,
        bearer=bearer,
    )
