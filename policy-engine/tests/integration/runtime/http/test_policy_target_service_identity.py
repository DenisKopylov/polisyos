"""Exercise service-bound local target reads through the Runtime auth stack."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from polisyos.core.artifacts import FileSystemCAS
from polisyos.core.security import AccessScope, DelegationTokenManager, PolicyOSRole
from polisyos.core.security.identity import SPIFFEIdentityProvider
from polisyos.fabric.ingestion.source_rights import SourceRightsJournal
from polisyos.runtime.http.app import create_runtime_api_app
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.routes.context_candidates import ContextCandidateProfile
from polisyos.runtime.http.services.control.context_policy_target import pin_policy_target_context
from polisyos.runtime.quality import policy_target_reachability as target
from tests._helpers.candidate_cycle_source_profile import build_isolated_candidate_catalog
from tests._helpers.organization_mandates import collection_action
from tests._helpers.service_identity import client_certificate, with_client_certificate
from tests.unit.runtime.http import test_evidence_context_routes
from tests.unit.runtime.http.services.control.test_context_policy_target import (
    _case,
    _policy_read,
    _ref,
)

authenticated_runtime = test_evidence_context_routes.authenticated_runtime


def test_service_assignment_reads_only_its_local_policy_target(
    authenticated_runtime: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Require the scoped service assignment and refuse identity collisions."""
    local = authenticated_runtime
    service_id = f"spiffe://polisyos.io/cell/{local.cell}/svc/target-reader"
    runtime_id = f"spiffe://polisyos.io/cell/{local.cell}/svc/runtime-api"
    certificate = client_certificate(service_id)
    monkeypatch.setenv("POLISYOS_SERVICE_SPIFFE_ID", runtime_id)
    identity = SPIFFEIdentityProvider(
        keycloak_issuer_url="https://service-reader.test/oidc",
        keycloak_jwks_uri="https://service-reader.test/oidc/jwks",
        expected_audience="polisyos-web",
        trusted_peer_certificates={service_id: certificate},
    )
    user_identity = local.app_args["identity_provider"]
    monkeypatch.setattr(identity, "extract_user_claims", user_identity.extract_user_claims)
    manager = DelegationTokenManager(signing_key="local-policy-target-service-secret-32bytes")
    cas = FileSystemCAS(tmp_path / "target-library")
    result_ref = _ref("service-policy-target-result")
    result = _policy_read(result_ref)
    scope = AccessScope.for_service(
        tenant_id=local.tenant, cell_id=local.cell, spiffe_id=service_id
    )

    with patch.object(target, "read_policy_target", return_value=result):
        binding = pin_policy_target_context(
            cas=cas,
            result_ref=result_ref,
            program_id="evening-clinic",
            tenant_id=local.tenant,
            cell_id=local.cell,
            subject=service_id,
            principal_type="service",
        )
        case = replace(
            _case(binding), tenant_id=local.tenant, cell_id=local.cell, subject=service_id
        )
        profile = ContextCandidateProfile(
            cas=cas,
            rights=SourceRightsJournal(tmp_path / "target-rights.sqlite", holder_keys={}),
            cases=(case,),
        )
        app = create_runtime_api_app(
            cas_root=tmp_path / "runtime-cas",
            catalog_source_selection=build_isolated_candidate_catalog(tmp_path),
            context_candidates=profile,
            **{
                **local.app_args,
                "identity_provider": identity,
                "delegation_manager": manager,
                "trusted_delegators": frozenset({service_id}),
                "service_spiffe_id": runtime_id,
            },
        )
        path = "/api/v1/evidence/context-candidates/policy-case/policy-target"
        route_template = "/api/v1/evidence/context-candidates/{case_id}/policy-target"
        resource = collection_action(
            permission=RuntimePermission.RUNS_REVIEW,
            tenant_id=local.tenant,
            resource_kind="runtime.evidence.policy_target.local_read",
            body=b"",
        )

        def assignment(selected: AccessScope) -> str:
            return manager.issue_token(
                scope=selected,
                issuer=service_id,
                audience=runtime_id,
                operation=f"GET {route_template}",
                resource_id=resource.resource_id,
                purpose="runtime",
            )

        headers = {**local.headers(), "l5d-client-id": service_id}
        with TestClient(
            with_client_certificate(app, certificate), base_url="https://testserver"
        ) as client:
            missing_assignment = client.get(path, headers=headers)
            assert missing_assignment.status_code == 403
            allowed = client.get(path, headers={**headers, "X-PolicyOS-Context": assignment(scope)})
            assert allowed.status_code == 200, allowed.text
            payload = allowed.json()
            assert payload["program_id"] == "evening-clinic"
            assert payload["authority"] == "finite_candidate_comparison_only"
            assert payload["event_equivalence"] == "not_established"
            assert "result_ref" not in payload and "coverage_ref" not in payload["window"]

            other = replace(scope, spiffe_id=f"spiffe://polisyos.io/cell/{local.cell}/svc/other")
            denied = client.get(path, headers={**headers, "X-PolicyOS-Context": assignment(other)})
            assert denied.status_code == 404
            no_role = replace(scope, roles=frozenset({PolicyOSRole.VIEWER}))
            forbidden = client.get(
                path, headers={**headers, "X-PolicyOS-Context": assignment(no_role)}
            )
            assert forbidden.status_code == 403
            plain = TestClient(app)
            try:
                collision = plain.get(path, headers=local.headers(service_id))
            finally:
                plain.close()
            assert collision.status_code == 404
