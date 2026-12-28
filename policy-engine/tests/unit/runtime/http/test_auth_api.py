from __future__ import annotations

from datetime import UTC, datetime, timedelta

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI
from fastapi.testclient import TestClient

from polisyos.core.security import (
    AccessScope,
    PolicyOSRole,
    SPIFFEIdentityProvider,
    UserIdentityClaims,
)
from polisyos.runtime.http.jwt_auth_middleware import JWTAuthMiddleware
from polisyos.runtime.http.routes.auth import _control_actor_ref, router
from polisyos.runtime.http.services.organization_authority import (
    MembershipGroupBinding,
    OrganizationAuthorityLedger,
    OrganizationMembershipEvent,
    OrganizationMembershipSource,
    OrganizationPrincipal,
    SignedOrganizationMembership,
)


class TestAuthMe:
    def test_get_auth_me_returns_frontend_principal(self, runtime_api_env):
        client = runtime_api_env["client"]

        resp = client.get("/api/v1/auth/me")

        assert resp.status_code == 200
        body = resp.json()
        assert body["user_id"] == "fixture-analyst"
        assert len(body["control_actor_ref"]) == 71
        assert body["control_actor_ref"].startswith("sha256:")
        assert body["tenant_id"] == "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        assert body["roles"] == ["analyst"]
        assert "mode.analyst" in body["permissions"]
        assert "runs.launch" in body["permissions"]
        assert "evidence.promotions.approve" in body["permissions"]
        assert body["feature_overrides"]["enableReviewCollaboration"] is True


def test_control_actor_ref_is_absent_without_a_matching_verified_issuer() -> None:
    now = datetime.now(UTC)
    claims = UserIdentityClaims(
        sub="actor",
        tenant_id="tenant",
        cell_id="cell",
        roles=frozenset({PolicyOSRole.ANALYST}),
        iss="https://identity.example.invalid",
        aud="polisyos-web",
        exp=int((now + timedelta(minutes=5)).timestamp()),
        iat=int(now.timestamp()),
        jti="verified-jti",
    )

    class State:
        user_claims = claims
        access_scope = AccessScope.from_user_claims(claims)

    class Request:
        state = State()

    actor = _control_actor_ref(
        Request(), principal_type="user", user_id="actor", tenant_id="tenant", cell_id="cell"
    )
    assert actor is not None and actor.startswith("sha256:") and len(actor) == 71

    Request.state = State()
    Request.state.access_scope = AccessScope(
        tenant_id="tenant",
        cell_id="cell",
        principal_type="user",
        user_sub="actor",
        roles=frozenset({PolicyOSRole.ANALYST}),
        max_pii_tier=claims.max_pii_access,
        mfa_verified=False,
        jwt_jti="different-jti",
    )
    assert (
        _control_actor_ref(
            Request(), principal_type="user", user_id="actor", tenant_id="tenant", cell_id="cell"
        )
        is None
    )

    Request.state = State()
    Request.state.user_claims = claims.model_copy(update={"iss": ""})
    assert (
        _control_actor_ref(
            Request(), principal_type="user", user_id="actor", tenant_id="tenant", cell_id="cell"
        )
        is None
    )


def test_auth_me_publishes_auth_session_revision(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Bind actual bearer verification and current organizational authority to the reply."""
    signing_key = Ed25519PrivateKey.generate()
    membership_key = Ed25519PrivateKey.generate()
    public_jwk = jwt.algorithms.OKPAlgorithm.to_jwk(signing_key.public_key(), as_dict=True)
    public_jwk["kid"] = "auth-revision-test"
    second_signing_key = Ed25519PrivateKey.generate()
    second_public_jwk = jwt.algorithms.OKPAlgorithm.to_jwk(
        second_signing_key.public_key(), as_dict=True
    )
    second_public_jwk["kid"] = "auth-other-issuer-test"

    def read_key_set(_client: jwt.PyJWKClient) -> dict:
        return {"keys": [public_jwk, second_public_jwk]}

    monkeypatch.setattr(jwt.PyJWKClient, "fetch_data", read_key_set)
    monkeypatch.delenv("POLISYOS_CELL_ID", raising=False)
    now = datetime.now(UTC)
    issuer = "https://identity.auth-revision.test"
    audience = "polisyos-web"
    tenant_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    cell_id = "cell-a"
    subject = "scope-reader"
    signer = SPIFFEIdentityProvider(
        keycloak_issuer_url=issuer,
        keycloak_jwks_uri=f"{issuer}/jwks",
        expected_audience=audience,
    )
    principal = OrganizationPrincipal(
        issuer=issuer, audience=audience, subject=subject, tenant_id=tenant_id, cell_id=cell_id
    )
    ledger = OrganizationAuthorityLedger(
        tmp_path / "organizations.sqlite3",
        membership_sources=tuple(
            OrganizationMembershipSource(
                tenant_id=tenant_id,
                cell_id=managed_cell,
                issuer=issuer,
                audience=audience,
                verification_key=membership_key.public_key().public_bytes_raw().hex(),
                group_bindings=(
                    MembershipGroupBinding(group_id="reviewers", role=PolicyOSRole.ANALYST),
                    MembershipGroupBinding(group_id="readers", role=PolicyOSRole.VIEWER),
                ),
            )
            for managed_cell in (cell_id, "another-cell")
        ),
    )

    def change_membership(revision: int, group_id: str, *, cell: str = cell_id) -> None:
        event = OrganizationMembershipEvent(
            principal=principal.model_copy(update={"cell_id": cell}),
            revision=revision,
            state="active",
            group_ids=frozenset({group_id}),
            event_at=now + timedelta(seconds=revision - 2),
        )
        ledger.apply_membership(
            SignedOrganizationMembership(
                event=event, signature=membership_key.sign(event.signature_payload()).hex()
            )
        )

    def issue_bearer(**overrides: object) -> str:
        payload = {
            "iss": issuer,
            "aud": audience,
            "sub": subject,
            "tenant_id": tenant_id,
            "cell_id": cell_id,
            "iat": now - timedelta(seconds=2),
            "exp": now + timedelta(minutes=30),
            "amr": ["mfa"],
            **overrides,
        }
        return jwt.encode(
            payload, signing_key, algorithm="EdDSA", headers={"kid": "auth-revision-test"}
        )

    app = FastAPI()
    app.include_router(router)
    app.state.runtime_organization_authority = ledger
    app.add_middleware(JWTAuthMiddleware, identity_provider=signer, organization_authority=ledger)
    change_membership(1, "reviewers")
    change_membership(1, "readers", cell="another-cell")
    with TestClient(app) as client:

        def read_identity(bearer: str, request_id: str = "first-request") -> dict:
            response = client.get(
                "/api/v1/auth/me",
                headers={"Authorization": f"Bearer {bearer}", "X-Request-ID": request_id},
            )
            assert response.status_code == 200
            assert response.headers["Cache-Control"] == "no-store"
            assert bearer not in response.text
            return response.json()

        first_bearer = issue_bearer(jti="test-generation-one")
        before = read_identity(first_bearer)
        revision = before["auth_session_revision"]
        actor_ref = before["control_actor_ref"]
        assert revision.startswith("sha256:") and len(revision) == 71
        assert actor_ref.startswith("sha256:") and len(actor_ref) == 71
        assert issuer not in actor_ref
        assert "runs.review" in before["permissions"]
        repeated = read_identity(first_bearer, "different-request")
        assert repeated["auth_session_revision"] == revision
        assert repeated["control_actor_ref"] == actor_ref
        rotated = read_identity(issue_bearer(jti="test-generation-two"))
        assert rotated["user_id"] == before["user_id"]
        assert rotated["auth_session_revision"] != revision
        assert rotated["control_actor_ref"] == actor_ref

        change_membership(2, "readers")
        reduced = read_identity(first_bearer)
        assert reduced["user_id"] == before["user_id"]
        assert reduced["tenant_id"] == before["tenant_id"]
        assert reduced["organization_authority"]["membership_revision"] == 2
        assert "runs.review" not in reduced["permissions"]
        assert reduced["auth_session_revision"] != revision
        assert reduced["control_actor_ref"] == actor_ref

        forged_profile = {
            "groups": ["reviewers"],
            "realm_access": {"roles": ["polisyos_admin"]},
        }
        current = read_identity(issue_bearer(**forged_profile))
        assert current["roles"] == ["viewer"]
        assert "runs.review" not in current["permissions"]
        unknown = issue_bearer(cell_id="not-enrolled", **forged_profile)
        wrong_cell = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {unknown}"})
        assert wrong_cell.status_code == 403
        assert wrong_cell.json()["code"] == "organization_membership_inactive"
        assert "permissions" not in wrong_cell.json()

        no_jti = read_identity(issue_bearer())
        different_no_jti = read_identity(issue_bearer(email="changed@example.invalid"))
        assert no_jti["auth_session_revision"] != different_no_jti["auth_session_revision"]
        assert no_jti["control_actor_ref"] == different_no_jti["control_actor_ref"] == actor_ref

        for other in (
            {"tenant_id": "another-tenant"},
            {"cell_id": "another-cell"},
            {"tenant_id": "another-tenant", "sub": "another-actor"},
        ):
            result = read_identity(issue_bearer(jti="test-generation-one", **other))
            assert result["auth_session_revision"] != reduced["auth_session_revision"]
            assert result["control_actor_ref"] != actor_ref

        other_issuer = "https://identity.other-issuer.test"
        other_provider = SPIFFEIdentityProvider(
            keycloak_issuer_url=other_issuer,
            keycloak_jwks_uri=f"{other_issuer}/jwks",
            expected_audience=audience,
        )
        other_app = FastAPI()
        other_app.include_router(router)
        other_app.add_middleware(JWTAuthMiddleware, identity_provider=other_provider)
        other_claims = {
            "iss": other_issuer,
            "aud": audience,
            "sub": principal.effective_subject,
            "tenant_id": tenant_id,
            "cell_id": cell_id,
            "iat": now - timedelta(seconds=2),
            "exp": now + timedelta(minutes=30),
            "amr": ["mfa"],
        }
        other_bearer = jwt.encode(
            other_claims,
            second_signing_key,
            algorithm="EdDSA",
            headers={"kid": "auth-other-issuer-test"},
        )
        with TestClient(other_app) as other_client:
            other_response = other_client.get(
                "/api/v1/auth/me", headers={"Authorization": f"Bearer {other_bearer}"}
            )
        assert other_response.status_code == 200
        other_identity = other_response.json()
        assert (
            other_identity["user_id"],
            other_identity["tenant_id"],
            other_identity["cell_id"],
        ) == (
            principal.effective_subject,
            tenant_id,
            cell_id,
        )
        assert other_identity["control_actor_ref"] != actor_ref
        assert other_issuer not in other_response.text
        assert other_bearer not in other_response.text

        missing = client.get("/api/v1/auth/me")
        assert missing.status_code == 401
        assert "auth_session_revision" not in missing.json()

        expired = issue_bearer(jti="test-generation-one", exp=now - timedelta(seconds=1))
        expired_reply = client.get(
            "/api/v1/auth/me", headers={"Authorization": f"Bearer {expired}"}
        )
        assert expired_reply.status_code == 401
        assert "auth_session_revision" not in expired_reply.json()
