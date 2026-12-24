"""Exercise the authenticated institutional-intake route adapter."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from starlette.requests import Request

from polisyos.core.artifacts import ArtifactID, ArtifactRef
from polisyos.core.security.access_scope import AccessScope
from polisyos.runtime.http.errors import RuntimeHTTPError
from polisyos.runtime.http.routes.decision_validity_institutional_intake import (
    InstitutionalIntakeApplyRequest,
    InstitutionalIntakeSelection,
    apply_institutional_event_intake,
)


def _request(*, service: object, tenant_id: str = "tenant-a", cell_id: str = "cell-a") -> Request:
    app = SimpleNamespace(
        state=SimpleNamespace(runtime_container=SimpleNamespace(decision_validity_service=service))
    )
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/v1/control/decision-validity/packets/sha256:packet/institutional-intakes",
        "headers": [],
        "state": {
            "access_scope": AccessScope(
                tenant_id=tenant_id,
                cell_id=cell_id,
                principal_type="user",
                user_sub="reviewer-1",
                roles=frozenset(),
                max_pii_tier="none",
                mfa_verified=True,
            ),
            "cell_id": cell_id,
        },
        "app": app,
    }
    return Request(scope)


def _selection() -> InstitutionalIntakeSelection:
    return InstitutionalIntakeSelection(
        artifact_id="sha256:" + "a" * 64,
        kind="runtime.quality.institutional_event_intake",
        media_type="application/json",
        manifest_profile_sha256="sha256:" + "b" * 64,
    )


def test_route_binds_exact_packet_scope_and_reverified_intake() -> None:
    packet_ref = ArtifactID("sha256:" + "c" * 64)
    intake_ref = _selection()
    calls: list[tuple[str, object, str | None, str | None]] = []

    class _RunIndex:
        def get_artifact_tenants(self, artifact_id: str) -> frozenset[str]:
            assert artifact_id == str(packet_ref)
            return frozenset({"tenant-a"})

    class _Service:
        def apply_institutional_event_intake(
            self,
            packet: str,
            intake: object,
            *,
            expected_tenant_id: str | None = None,
            expected_cell_id: str | None = None,
        ) -> tuple[object, ...]:
            calls.append((packet, intake, expected_tenant_id, expected_cell_id))
            return ()

    service = _Service()
    request = _request(service=service)
    request.scope["state"]["authz_resource_frozen"] = False
    ctx = SimpleNamespace(run_index=_RunIndex())
    result = apply_institutional_event_intake(
        packet_ref=str(packet_ref),
        body=InstitutionalIntakeApplyRequest(
            packet_ref=packet_ref,
            intake_result_ref=intake_ref,
        ),
        request=request,
        ctx=ctx,
    )

    assert result == []
    assert calls[0][0] == str(packet_ref)
    assert calls[0][1] == ArtifactRef.model_validate(intake_ref.model_dump(mode="python"))
    assert calls[0][2:] == ("tenant-a", "cell-a")


def test_request_rejects_wrong_kind_and_extra_fields() -> None:
    with pytest.raises(ValueError):
        InstitutionalIntakeSelection(
            artifact_id="sha256:" + "a" * 64,
            kind="runtime.quality.other",
            media_type="application/json",
            manifest_profile_sha256="sha256:" + "b" * 64,
        )

    with pytest.raises(ValueError):
        InstitutionalIntakeApplyRequest.model_validate(
            {
                "packet_ref": "sha256:" + "c" * 64,
                "intake_result_ref": _selection().model_dump(mode="json"),
                "status": "requires_human_review",
            }
        )


def test_route_fails_closed_when_institutional_reader_is_not_configured() -> None:
    packet_ref = ArtifactID("sha256:" + "c" * 64)

    class _RunIndex:
        def get_artifact_tenants(self, artifact_id: str) -> frozenset[str]:
            assert artifact_id == str(packet_ref)
            return frozenset({"tenant-a"})

    class _Service:
        def apply_institutional_event_intake(
            self,
            packet: str,
            intake: object,
            *,
            expected_tenant_id: str | None = None,
            expected_cell_id: str | None = None,
        ) -> tuple[object, ...]:
            del packet, intake, expected_tenant_id, expected_cell_id
            raise ValueError("decision_institutional_intake_reader_not_configured")

    with pytest.raises(RuntimeHTTPError) as error:
        apply_institutional_event_intake(
            packet_ref=str(packet_ref),
            body=InstitutionalIntakeApplyRequest(
                packet_ref=packet_ref,
                intake_result_ref=_selection(),
            ),
            request=_request(service=_Service()),
            ctx=SimpleNamespace(run_index=_RunIndex()),
        )

    assert error.value.status_code == 503
    assert error.value.code == "decision_institutional_intake_reader_not_configured"
