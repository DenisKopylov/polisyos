"""Verify the exact policy edition and recipient through the mounted Runtime API."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from polisyos.core.artifacts import (
    ArtifactRef,
    FileSystemCAS,
    ProducerInfo,
    PutOptions,
    artifact_ref_identity_key,
    load_core_json_artifact,
)
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts.decision_validity import (
    DecisionDependencyEvent,
    DecisionDependencyKind,
    DecisionTriggerRecord,
    DecisionTriggerType,
    DecisionValidityEnvelope,
    DecisionValidityStatus,
)
from polisyos.core.security import (
    CellRegistry,
    CellSpec,
    CellTier,
    PolicyOSRole,
    SPIFFEIdentityProvider,
    TenantSpec,
    tenant_scope,
)
from polisyos.runtime.http.app import create_runtime_api_app
from polisyos.runtime.http.response_policies import build_artifact_etag
from polisyos.runtime.http.services.organization_authority import (
    MembershipGroupBinding,
    OrganizationAuthorityLedger,
    OrganizationMembershipEvent,
    OrganizationMembershipSource,
    OrganizationPrincipal,
    SignedOrganizationMembership,
)
from polisyos.runtime.http.services.source_retirement import SourceDeliveryMarker
from polisyos.scientist import DecisionValidityService
from polisyos.scientist.policy_design import load_policy_artifact_bundle
from tests._helpers.candidate_cycle_source_profile import build_isolated_candidate_catalog
from tests._helpers.policy_bundle_views import (
    EXPERT_ASSUMPTION,
    LIMITED_UNCERTAINTY,
    REVIEWER_CONSTRAINT,
    issue_policy_edition,
)
from tests.unit.runtime.http.test_temporary_artifact_grants import _LocalPolicy

_TENANT = "420d647c-a2fa-41e6-8d67-5ff451657ab4"
_FOREIGN = "fed52a62-f19c-46dc-a7e4-4cb86761427c"
_ISSUER = "https://local-policy.test/issuer"
_AUDIENCE = "polisyos-web"
_KEY_ID = "policy-bundle-reader-fixture"
_ROLES = {
    "reader": PolicyOSRole.VIEWER,
    "reviewer": PolicyOSRole.ANALYST,
    "expert": PolicyOSRole.ADMIN,
    "machine": PolicyOSRole.SERVICE,
}


@pytest.fixture
def editions(tmp_path, monkeypatch):
    """Mount production routes with synthetic, signed OIDC and directory inputs."""
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
    monkeypatch.setenv("POLISYOS_ENABLE_DEV_FIXTURE_IDENTITY", "0")
    identity_key, directory_key = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    provider = SPIFFEIdentityProvider(
        keycloak_issuer_url=_ISSUER,
        keycloak_jwks_uri=f"{_ISSUER}/jwks",
        expected_audience=_AUDIENCE,
        allowed_jwt_kids=frozenset({_KEY_ID}),
    )
    keys = SimpleNamespace(
        get_signing_key_from_jwt=lambda _: SimpleNamespace(key=identity_key.public_key())
    )
    monkeypatch.setattr(provider, "_get_jwks_client", lambda _: keys)
    registry = CellRegistry()
    cell = CellSpec(tier=CellTier.SHARED, region="us-gov-west-1", max_tenants=50)
    registry.register_cell(cell)
    for tenant in (_TENANT, _FOREIGN):
        registry.register_tenant(
            TenantSpec(tenant_id=tenant, name=tenant, region=cell.region), cell.cell_id
        )
    principal = OrganizationPrincipal(
        issuer=_ISSUER,
        audience=_AUDIENCE,
        subject="duty-manager",
        tenant_id=_TENANT,
        cell_id=cell.cell_id,
    )
    directory = OrganizationAuthorityLedger(
        tmp_path / "members.sqlite",
        membership_sources=(
            OrganizationMembershipSource(
                tenant_id=_TENANT,
                cell_id=cell.cell_id,
                issuer=_ISSUER,
                audience=_AUDIENCE,
                verification_key=directory_key.public_key().public_bytes_raw().hex(),
                group_bindings=tuple(
                    MembershipGroupBinding(group_id=group, role=role)
                    for group, role in _ROLES.items()
                ),
            ),
        ),
    )
    directory.create_organization(principal)
    now = datetime.now(UTC)

    def change(subject: str, group: str, *, revision: int = 1) -> None:
        event = OrganizationMembershipEvent(
            principal=principal.model_copy(update={"subject": subject}),
            revision=revision,
            state="active",
            group_ids=frozenset({group}),
            event_at=now + timedelta(microseconds=revision),
        )
        directory.apply_membership(
            SignedOrganizationMembership(
                event=event, signature=directory_key.sign(event.signature_payload()).hex()
            )
        )

    def headers(subject: str, *, tenant: str = _TENANT) -> dict[str, str]:
        token = jwt.encode(
            {
                "iss": _ISSUER,
                "aud": _AUDIENCE,
                "sub": subject,
                "tenant_id": tenant,
                "cell_id": cell.cell_id,
                "realm_access": {"roles": ["admin"]},
                "amr": ["pwd", "otp"],
                "jti": f"local-policy-view-{subject}",
                "iat": now - timedelta(seconds=1),
                "exp": now + timedelta(hours=1),
            },
            identity_key,
            algorithm="EdDSA",
            headers={"kid": _KEY_ID},
        )
        return {"Authorization": f"Bearer {token}", "X-Tenant-ID": tenant}

    for group in _ROLES:
        change(group, group)
    writer = FileSystemCAS(tmp_path / "cas").for_tenant(_TENANT, cell.cell_id)
    all_cases = [
        issue_policy_edition(
            writer,
            tenant_id=_TENANT,
            cell_id=cell.cell_id,
            run_id=f"fiscal-pilot-{suffix}",
            limited=limited,
        )
        for suffix, limited in (("first", False), ("limited", True))
    ]
    repo = Path(__file__).resolve().parents[4]
    catalog_selection = build_isolated_candidate_catalog(tmp_path)

    app = create_runtime_api_app(
        cas_root=writer.root,
        core_runs_root=writer.root / "runs",
        enable_security_middlewares=True,
        identity_provider=provider,
        cell_registry=registry,
        opa_client=_LocalPolicy(),
        organization_authority=directory,
        repo_root=repo,
        catalog_source_selection=catalog_selection,
    )
    app.state.test_runtime_process_configuration = {
        "identity_public_key": identity_key.public_key().public_bytes_raw().hex(),
        "directory_path": str(directory._path),
        "membership_sources": [
            source.model_dump(mode="json") for source in directory._sources.values()
        ],
        "cell": cell.model_dump(mode="json"),
        "tenants": [_TENANT, _FOREIGN],
        "cas_root": str(writer.root),
        "repo_root": str(repo),
        "catalog_source_selection": catalog_selection.model_dump(mode="json"),
    }
    with TestClient(app) as client:
        yield client, writer, cell.cell_id, headers, change, all_cases


def _artifact_url(ref: ArtifactRef, rendition: str) -> str:
    return f"/api/v1/artifacts/{ref.artifact_id}{rendition}"


def _selection(ref: ArtifactRef) -> dict[str, str]:
    assert ref.manifest_profile_sha256 is not None
    return {"manifest_profile_sha256": ref.manifest_profile_sha256}


def _expect_hidden(response, *markers: str) -> None:
    for marker in markers:
        assert marker not in response.text
        assert marker not in str(response.headers)
    assert "etag" not in response.headers


def test_four_private_readers_share_exact_bundle_with_distinct_statuses(editions) -> None:
    client, writer, cell_id, headers, _, (positive, limited) = editions

    for audience in _ROLES:
        first = client.get(
            _artifact_url(positive.packet, "/policy-view"),
            params=_selection(positive.packet),
            headers=headers(audience),
        )
        assert first.status_code == 200, first.text
        assert first.json()["audience"] == audience
        assert first.json()["selected_bundle"] == positive.bundle.model_dump(mode="json")
        assert first.json()["validity"]["issue_status"] == "active"
        assert first.json()["validity"]["current_status"] == "superseded"
        assert first.json()["next_action"] == "review_basis"

        current = client.get(
            _artifact_url(limited.packet, "/policy-view"),
            params=_selection(limited.packet),
            headers=headers(audience),
        )
        assert current.status_code == 200, current.text
        assert current.json()["audience"] == audience
        assert current.json()["validity"]["current_status"] == "active"
        assert current.json()["selected_bundle"] == limited.bundle.model_dump(mode="json")

    with tenant_scope(None, tenant_id=_TENANT, cell_id=cell_id):
        packet = load_core_json_artifact(writer, limited.packet)
        envelope = DecisionValidityEnvelope.model_validate(packet["decision_validity_envelope"])
        data_key = next(
            dep.key
            for dep in envelope.data_basis.dependencies
            if dep.kind is DecisionDependencyKind.DATA_SNAPSHOT
        )
        revisions = DecisionValidityService(writer).record_dependency_event(
            event=DecisionDependencyEvent(
                event_id="fiscal-pilot-quarter-revised",
                dedupe_key="fiscal-pilot-quarter-revised:1",
                trigger_type=DecisionTriggerType.DATASET_SUPERSEDED,
                status=DecisionValidityStatus.STALE,
                reason="The selected local data snapshot was superseded.",
                dependency_keys=[data_key],
            )
        )
        assert len(revisions) == 1, revisions

    for audience in _ROLES:
        response = client.get(
            _artifact_url(limited.packet, "/policy-view"),
            params={**_selection(limited.packet), "audience": "expert"},
            headers=headers(audience),
        )
        assert response.status_code == 200, response.text
        view = response.json()
        assert view["audience"] == audience
        assert view["selected_packet"] == limited.packet.model_dump(mode="json")
        assert view["selected_bundle"] == limited.bundle.model_dump(mode="json")
        assert view["validity"]["issue_status"] == "active"
        assert view["validity"]["current_status"] == "stale"
        assert view["validity"]["issue_evaluated_at"] != view["validity"]["current_evaluated_at"]
        assert view["candidate_readiness"] == "research_artifact"
        assert view["next_action"] == "review_basis"
        assert view["uncertainty"] == [LIMITED_UNCERTAINTY]
        assert response.headers["cache-control"] == "no-store"
        if audience == "reader":
            assert "constraint_notes" not in view
            _expect_hidden(response, REVIEWER_CONSTRAINT)
        else:
            assert view["constraint_notes"] == [REVIEWER_CONSTRAINT]
        if audience == "expert":
            assert view["assumptions"] == [EXPERT_ASSUMPTION]
        else:
            assert "assumptions" not in view
            _expect_hidden(response, EXPERT_ASSUMPTION)
        if audience in {"expert", "machine"}:
            assert view["selected_brief"]["manifest_profile_sha256"]
        else:
            assert "selected_brief" not in view

    with tenant_scope(None, tenant_id=_TENANT, cell_id=cell_id):
        manifest = writer.get_manifest(limited.packet)
        alternate = writer.put_json(
            packet,
            PutOptions(
                kind=limited.packet.kind,
                media_type=limited.packet.media_type,
                schema=manifest.artifact_schema,
                producer=ProducerInfo(component="synthetic.alternate", version="1.0"),
                inputs=manifest.inputs,
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
    assert alternate.artifact_id == limited.packet.artifact_id
    assert _selection(alternate) != _selection(limited.packet)
    for recipient in _ROLES:
        for tenant, ref in (
            (_TENANT, alternate),
            (_FOREIGN, limited.packet),
        ):
            refused = client.get(
                _artifact_url(ref, "/policy-view"),
                params={**_selection(ref), "audience": "expert"},
                headers=headers(recipient, tenant=tenant),
            )
            assert refused.status_code in {403, 404, 409}, refused.text
            _expect_hidden(refused, EXPERT_ASSUMPTION, REVIEWER_CONSTRAINT)


def test_queued_response_checks_current_recipient_before_releasing_bytes(
    editions, monkeypatch
) -> None:
    client, writer, cell_id, headers, change, (_, edition) = editions
    url = _artifact_url(edition.packet, "/policy-view")
    expert = headers("expert")
    positive = client.get(url, params=_selection(edition.packet), headers=expert)
    assert positive.status_code == 200, positive.text
    assert EXPERT_ASSUMPTION in positive.text
    assert positive.headers["cache-control"] == "no-store"
    assert "etag" not in positive.headers
    brief = ArtifactRef.model_validate(positive.json()["selected_brief"])
    with tenant_scope(None, tenant_id=_TENANT, cell_id=cell_id):
        manifest = writer.get_manifest(brief)
    old_file_key = build_artifact_etag(
        str(brief.artifact_id),
        manifest.integrity.sha256,
        "download",
        _selection(brief)["manifest_profile_sha256"],
    )
    raw_candidate = client.get(
        _artifact_url(brief, "/download"), params=_selection(brief), headers=expert
    )
    assert raw_candidate.status_code == 409, raw_candidate.text
    assert raw_candidate.json()["code"] == "authority_surface_admission_blocked"
    _expect_hidden(raw_candidate, EXPERT_ASSUMPTION, REVIEWER_CONSTRAINT)

    ready, resume = Event(), Event()
    native_admit = SourceDeliveryMarker.admit_egress
    selected_key = artifact_ref_identity_key(edition.packet)

    def await_recipient_change(marker, stack):
        if selected_key in {artifact_ref_identity_key(ref) for ref in marker.selected_refs}:
            ready.set()
            assert resume.wait(10)
        return native_admit(marker, stack)

    monkeypatch.setattr(SourceDeliveryMarker, "admit_egress", await_recipient_change)
    with ThreadPoolExecutor(max_workers=1) as worker:
        pending = worker.submit(
            client.get,
            url,
            params=_selection(edition.packet),
            headers={**expert, "If-None-Match": '"previous-policy-representation"'},
        )
        try:
            assert ready.wait(10), pending.result(timeout=1).text
            change("expert", "reader", revision=2)
        finally:
            resume.set()
        refused = pending.result(timeout=15)
    assert refused.status_code == 403, refused.text
    assert refused.headers["cache-control"] == "no-store"
    assert "content-disposition" not in refused.headers
    _expect_hidden(refused, EXPERT_ASSUMPTION, REVIEWER_CONSTRAINT, str(brief.artifact_id))
    lower = client.get(url, params=_selection(edition.packet), headers=expert)
    assert lower.status_code == 200, lower.text
    assert lower.json()["audience"] == "reader"
    _expect_hidden(lower, EXPERT_ASSUMPTION, REVIEWER_CONSTRAINT, str(brief.artifact_id))

    # Revoking one recipient must not revoke or elevate a different member.
    reviewer = client.get(url, params=_selection(edition.packet), headers=headers("reviewer"))
    assert reviewer.status_code == 200, reviewer.text
    assert reviewer.json()["audience"] == "reviewer"
    assert reviewer.json()["constraint_notes"] == [REVIEWER_CONSTRAINT]
    assert "assumptions" not in reviewer.json()
    assert "selected_brief" not in reviewer.json()
    assert reviewer.headers["cache-control"] == "no-store"
    assert "etag" not in reviewer.headers
    _expect_hidden(reviewer, EXPERT_ASSUMPTION, str(brief.artifact_id))

    for endpoint in ("", "/content", "/lineage", "/schema", "/download"):
        bypass = client.get(
            _artifact_url(brief, endpoint),
            params=_selection(brief),
            headers={**expert, "If-None-Match": old_file_key},
        )
        assert bypass.status_code == 403, bypass.text
        assert bypass.json()["code"] in {
            "authorization_denied",
            "policy_bundle_raw_basis_forbidden",
        }
        _expect_hidden(bypass, EXPERT_ASSUMPTION, REVIEWER_CONSTRAINT)


def test_policy_view_egress_rechecks_actual_packet_withdrawal_for_each_audience(
    editions, monkeypatch
) -> None:
    client, writer, cell_id, headers, _, (_, edition) = editions
    url = _artifact_url(edition.packet, "/policy-view")
    selection = _selection(edition.packet)
    with tenant_scope(None, tenant_id=_TENANT, cell_id=cell_id):
        brief = load_policy_artifact_bundle(writer, edition.bundle).policy_brief_ref
    assert brief.manifest_profile_sha256

    def check_current_views(expected_status: str, params: dict[str, str]) -> None:
        for audience in _ROLES:
            current = client.get(
                url,
                params=params,
                headers=headers(audience),
            )
            assert current.status_code == 200, current.text
            assert current.headers["cache-control"] == "no-store"
            view = current.json()
            assert view["audience"] == audience
            assert view["selected_packet"] == edition.packet.model_dump(mode="json")
            assert view["selected_bundle"] == edition.bundle.model_dump(mode="json")
            assert view["validity"]["issue_status"] == "active"
            assert view["validity"]["current_status"] == expected_status
            assert view["next_action"] == "review_basis"
            if audience == "reader":
                assert "constraint_notes" not in view
                assert "assumptions" not in view
                assert "selected_brief" not in view
                _expect_hidden(current, REVIEWER_CONSTRAINT, EXPERT_ASSUMPTION)
            else:
                assert view["constraint_notes"] == [REVIEWER_CONSTRAINT]
            if audience == "expert":
                assert view["assumptions"] == [EXPERT_ASSUMPTION]
            else:
                assert "assumptions" not in view
                _expect_hidden(current, EXPERT_ASSUMPTION)
            if audience in {"expert", "machine"}:
                assert view["selected_brief"] == brief.model_dump(mode="json")
            else:
                assert "selected_brief" not in view
                _expect_hidden(current, str(brief.artifact_id))

    check_current_views("active", selection)

    ready, resume = Event(), Event()
    native_admit = SourceDeliveryMarker.admit_egress
    selected_bundle_key = artifact_ref_identity_key(edition.bundle)

    def withdraw_before_last_byte(marker, stack):
        if selected_bundle_key in {artifact_ref_identity_key(ref) for ref in marker.selected_refs}:
            ready.set()
            assert resume.wait(10)
        return native_admit(marker, stack)

    monkeypatch.setattr(SourceDeliveryMarker, "admit_egress", withdraw_before_last_byte)
    with ThreadPoolExecutor(max_workers=1) as worker:
        pending = worker.submit(
            client.get,
            url,
            params=selection,
            headers={**headers("expert"), "If-None-Match": '"old-policy-view"'},
        )
        try:
            assert ready.wait(10), pending.result(timeout=1).text
            with tenant_scope(None, tenant_id=_TENANT, cell_id=cell_id):
                DecisionValidityService(writer).mark_packet_trigger(
                    packet_ref=str(edition.packet.artifact_id),
                    trigger=DecisionTriggerRecord(
                        trigger_type=DecisionTriggerType.SOURCE_INVALIDATION,
                        status=DecisionValidityStatus.WITHDRAWN,
                        reason="The packet owner withdrew this issued decision.",
                    ),
                )
        finally:
            resume.set()
        refused = pending.result(timeout=15)

    assert refused.status_code == 409, refused.text
    assert refused.json()["code"] == "policy_bundle_validity_changed_during_delivery"
    assert refused.headers["cache-control"] == "no-store"
    assert "etag" not in refused.headers
    _expect_hidden(refused, EXPERT_ASSUMPTION, REVIEWER_CONSTRAINT, str(edition.bundle.artifact_id))

    check_current_views("withdrawn", {**selection, "audience": "expert"})


def test_policy_view_egress_drops_body_if_packet_withdrawn_after_headers(
    editions, monkeypatch
) -> None:
    client, writer, cell_id, headers, _, (_, edition) = editions
    url = _artifact_url(edition.packet, "/policy-view")
    selection = _selection(edition.packet)
    native_admit = SourceDeliveryMarker.admit_egress
    selected_bundle_key = artifact_ref_identity_key(edition.bundle)

    def withdraw_after_headers(marker, stack):
        check_delivery = native_admit(marker, stack)
        if selected_bundle_key not in {
            artifact_ref_identity_key(ref) for ref in marker.selected_refs
        }:
            return check_delivery

        def check_after_headers() -> None:
            with tenant_scope(None, tenant_id=_TENANT, cell_id=cell_id):
                DecisionValidityService(writer).mark_packet_trigger(
                    packet_ref=str(edition.packet.artifact_id),
                    trigger=DecisionTriggerRecord(
                        trigger_type=DecisionTriggerType.SOURCE_INVALIDATION,
                        status=DecisionValidityStatus.WITHDRAWN,
                        reason="The packet owner withdrew this issued decision.",
                    ),
                )
            check_delivery()

        return check_after_headers

    monkeypatch.setattr(SourceDeliveryMarker, "admit_egress", withdraw_after_headers)
    refused = client.get(url, params=selection, headers=headers("expert"))
    assert refused.status_code == 200
    assert refused.content == b""
    assert refused.headers["cache-control"] == "no-store"
    assert "etag" not in refused.headers
    _expect_hidden(refused, EXPERT_ASSUMPTION, REVIEWER_CONSTRAINT)

    current = client.get(url, params=selection, headers=headers("expert"))
    assert current.status_code == 200, current.text
    assert current.json()["validity"]["issue_status"] == "active"
    assert current.json()["validity"]["current_status"] == "withdrawn"
