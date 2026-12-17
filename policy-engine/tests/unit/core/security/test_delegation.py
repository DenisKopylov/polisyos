from __future__ import annotations

import pytest

pyjwt = pytest.importorskip("jwt")

from polisyos.core.security.access_scope import AccessScope
from polisyos.core.security.delegation import DelegationTokenManager
from polisyos.core.security.exceptions import DelegationVerificationError
from polisyos.core.security.identity import PIIAccessLevel, PolicyOSRole


def _user_scope() -> AccessScope:
    return AccessScope(
        tenant_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
        cell_id="cell-a",
        principal_type="user",
        user_sub="user-1",
        roles=frozenset({PolicyOSRole.ANALYST}),
        max_pii_tier=PIIAccessLevel.HIGH,
        mfa_verified=True,
        jwt_jti="jwt-1",
    )


def test_issue_and_verify_delegation_token() -> None:
    manager = DelegationTokenManager(signing_key="test-secret", ttl_seconds=60)
    scope = _user_scope()
    issuer = "spiffe://polisyos.io/cell/cell-a/svc/scientist"
    audience = "spiffe://polisyos.io/cell/cell-a/svc/fabric"

    token = manager.issue_token(scope=scope, issuer=issuer, audience=audience, trace_id="trace-1")
    claims = manager.verify_token(
        token,
        expected_audience=audience,
        trusted_issuers=frozenset({issuer}),
    )

    restored = claims.to_access_scope()
    assert restored.tenant_id == scope.tenant_id
    assert restored.user_sub == scope.user_sub
    assert restored.roles == scope.roles


def test_unscoped_tokens_preserve_legacy_claim_wire_shape() -> None:
    manager = DelegationTokenManager(signing_key="test-secret", ttl_seconds=60)
    scope = _user_scope()
    issuer = "spiffe://polisyos.io/cell/cell-a/svc/scientist"
    audience = "spiffe://polisyos.io/cell/cell-a/svc/fabric"

    token = manager.issue_token(scope=scope, issuer=issuer, audience=audience)
    payload = pyjwt.decode(
        token,
        options={
            "verify_signature": False,
            "verify_exp": False,
            "verify_iat": False,
            "verify_aud": False,
            "verify_iss": False,
        },
    )

    assert set(payload) == {
        "iss",
        "aud",
        "iat",
        "exp",
        "jti",
        "tenant_id",
        "cell_id",
        "principal_type",
        "user_sub",
        "roles",
        "max_pii_tier",
        "mfa_verified",
        "spiffe_id",
        "jwt_jti",
        "parent_delegation_jti",
        "trace_id",
    }


def test_scoped_bindings_round_trip_and_reissue_without_extending_expiry() -> None:
    issuer = "spiffe://polisyos.io/cell/cell-a/svc/scientist"
    audience = "spiffe://polisyos.io/cell/cell-a/svc/fabric"
    next_issuer = "spiffe://polisyos.io/cell/cell-a/svc/fabric"
    next_audience = "spiffe://polisyos.io/cell/cell-a/svc/runtime"
    manager = DelegationTokenManager(signing_key="test-secret", ttl_seconds=60)
    token = manager.issue_token(
        scope=_user_scope(),
        issuer=issuer,
        audience=audience,
        operation="POST /api/v1/runs/{run_id}/execute",
        resource_id="urn:polisyos:run:run-17",
        purpose="policy_execution",
        grant_id="private-source-grant-3",
    )
    claims = manager.verify_token(
        token,
        expected_audience=audience,
        trusted_issuers=frozenset({issuer}),
    )
    assert claims.operation == "POST /api/v1/runs/{run_id}/execute"
    assert claims.resource_id == "urn:polisyos:run:run-17"
    assert claims.purpose == "policy_execution"
    assert claims.grant_id == "private-source-grant-3"

    longer_lived_manager = DelegationTokenManager(signing_key="test-secret", ttl_seconds=3600)
    reissued = longer_lived_manager.reissue_for_hop(
        token=token,
        expected_audience=audience,
        trusted_issuers=frozenset({issuer}),
        new_issuer=next_issuer,
        new_audience=next_audience,
    )
    reissued_claims = longer_lived_manager.verify_token(
        reissued,
        expected_audience=next_audience,
        trusted_issuers=frozenset({next_issuer}),
    )
    assert reissued_claims.operation == claims.operation
    assert reissued_claims.resource_id == claims.resource_id
    assert reissued_claims.purpose == claims.purpose
    assert reissued_claims.grant_id == claims.grant_id
    assert reissued_claims.exp <= claims.exp
    assert reissued_claims.exp == claims.exp
    assert reissued_claims.parent_delegation_jti == claims.jti


def test_scoped_bindings_allow_omitting_grant_id() -> None:
    manager = DelegationTokenManager(signing_key="test-secret", ttl_seconds=60)
    issuer = "spiffe://polisyos.io/cell/cell-a/svc/scientist"
    audience = "spiffe://polisyos.io/cell/cell-a/svc/fabric"
    token = manager.issue_token(
        scope=_user_scope(),
        issuer=issuer,
        audience=audience,
        operation="POST /api/v1/runs/{run_id}/execute",
        resource_id="urn:polisyos:run:run-17",
        purpose="policy_execution",
    )
    claims = manager.verify_token(
        token,
        expected_audience=audience,
        trusted_issuers=frozenset({issuer}),
    )
    assert claims.grant_id == ""


@pytest.mark.parametrize(
    "binding",
    [
        {"operation": "POST /api/v1/runs/{run_id}/execute"},
        {"resource_id": "urn:polisyos:run:run-17"},
        {"purpose": "policy_execution"},
        {
            "operation": "POST /api/v1/runs/{run_id}/execute",
            "resource_id": "urn:polisyos:run:run-17",
        },
        {"grant_id": "private-source-grant-3"},
    ],
)
def test_partial_scoped_bindings_are_rejected(binding: dict[str, str]) -> None:
    manager = DelegationTokenManager(signing_key="test-secret", ttl_seconds=60)
    with pytest.raises(ValueError):
        manager.issue_token(
            scope=_user_scope(),
            issuer="spiffe://polisyos.io/cell/cell-a/svc/scientist",
            audience="spiffe://polisyos.io/cell/cell-a/svc/fabric",
            **binding,
        )


@pytest.mark.parametrize(
    ("operation", "resource_id", "purpose", "grant_id"),
    [
        ("post /api/v1/runs/{run_id}/execute", "resource", "policy_execution", ""),
        ("POST  /api/v1/runs/{run_id}/execute", "resource", "policy_execution", ""),
        ("POST /api/v1/runs/{run_id}/execute?x=1", "resource", "policy_execution", ""),
        ("POST /api/v1/runs/{run_id}/execute", " resource", "policy_execution", ""),
        ("POST /api/v1/runs/{run_id}/execute", "resource", " ", ""),
        ("POST /api/v1/runs/{run_id}/execute", "resource", "policy_execution", " grant-1"),
    ],
)
def test_noncanonical_scoped_binding_values_are_rejected(
    operation: str,
    resource_id: str,
    purpose: str,
    grant_id: str,
) -> None:
    manager = DelegationTokenManager(signing_key="test-secret", ttl_seconds=60)
    with pytest.raises(ValueError):
        manager.issue_token(
            scope=_user_scope(),
            issuer="spiffe://polisyos.io/cell/cell-a/svc/scientist",
            audience="spiffe://polisyos.io/cell/cell-a/svc/fabric",
            operation=operation,
            resource_id=resource_id,
            purpose=purpose,
            grant_id=grant_id,
        )


def test_untrusted_issuer_is_rejected() -> None:
    manager = DelegationTokenManager(signing_key="test-secret", ttl_seconds=60)
    scope = _user_scope()
    issuer = "spiffe://polisyos.io/cell/cell-a/svc/scientist"
    audience = "spiffe://polisyos.io/cell/cell-a/svc/fabric"

    token = manager.issue_token(scope=scope, issuer=issuer, audience=audience)

    with pytest.raises(DelegationVerificationError):
        manager.verify_token(
            token,
            expected_audience=audience,
            trusted_issuers=frozenset({"spiffe://polisyos.io/cell/cell-a/svc/runtime"}),
        )
