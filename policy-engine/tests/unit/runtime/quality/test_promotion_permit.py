"""Exercise the appointed N9 producer and the actual durable Runtime writer."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

import pytest

from polisyos.core import artifacts
from polisyos.core.contracts.owned_attempt_anchor import SelectedArtifactRef
from polisyos.core.contracts.protected_promotion import (
    ProtectedPromotionRequest,
    ProtectedPromotionScope,
)
from polisyos.runtime.http.services import control_plane_store
from polisyos.runtime.http.services.control_plane_store import ControlPlaneStore
from polisyos.runtime.quality.promotion_permit import (
    SANDBOX_PROMOTION_SELECTION_KIND,
    ProtectedPromotionRefusalError,
    RuntimeProtectedPromotion,
)
from polisyos.runtime.quality.promotion_sequence import CanonicalN9PromotionPort
from tests._helpers.protected_promotion import AppointedSandboxN9, appoint_sandbox_n9


@dataclass(frozen=True)
class _Sandbox:
    db: Path
    store: ControlPlaneStore
    artifacts: artifacts.FileSystemCAS
    appointed: AppointedSandboxN9
    request: ProtectedPromotionRequest

    def reopen(self) -> ControlPlaneStore:
        return ControlPlaneStore(backend="sqlite", sqlite_path=self.db)

    def effect_count(self) -> int:
        with sqlite3.connect(self.db) as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM runtime_protected_promotion_effects"
            ).fetchone()[0]


def _candidate(cas: artifacts.FileSystemCAS, *, candidate_id: str) -> SelectedArtifactRef:
    ref = cas.put_json(
        {"candidate_id": candidate_id, "assessment_profile": "isolated-writer-rehearsal"},
        artifacts.ArtifactWriteOptions(
            kind="scientist.policy_candidate", media_type="application/json"
        ),
        return_selected_profile=True,
    )
    return SelectedArtifactRef.model_validate(ref.model_dump())


@pytest.fixture
def sandbox(tmp_path: Path) -> _Sandbox:
    db = tmp_path / "control.sqlite3"
    store = ControlPlaneStore(backend="sqlite", sqlite_path=db)
    cas = artifacts.FileSystemCAS(tmp_path / "cas")
    scope = ProtectedPromotionScope(
        tenant_id="sandbox-tenant",
        cell_id="isolated-cell",
        subject_id="fixture-policy",
        purpose="sandbox_internal_policy_status_promotion",
    )
    candidate = _candidate(cas, candidate_id="approved-candidate")
    requester = "spiffe://polisyos.test/isolated-funnel"
    bound = appoint_sandbox_n9(
        store=store,
        artifact_store=cas,
        scope=scope,
        candidate_ref=candidate,
        requester_identity=requester,
    )
    request = bound.port.prepare(
        scope=scope, requester_identity=requester, attempt_id="job-n9:1", candidate_ref=candidate
    )
    assert request is not None
    return _Sandbox(db, store, cas, bound, request)


def test_actual_n9_writes_one_effect_and_replays_after_reopen(sandbox: _Sandbox) -> None:
    request = sandbox.request
    assert sandbox.effect_count() == 0
    assert request.expected_predecessor_ref is None
    assert sandbox.appointed.port.get_receipt(request) is None

    outcome = sandbox.appointed.port(request)

    assert outcome.status == "committed", outcome.reason
    assert outcome.receipt is not None
    assert outcome.receipt.request == request
    assert outcome.receipt.authority_generation == 1
    assert outcome.receipt.status == "internally_promoted"
    assert sandbox.effect_count() == 1

    fresh_store = sandbox.reopen()
    reader = RuntimeProtectedPromotion(store=fresh_store, n9=CanonicalN9PromotionPort())
    assert reader.get_receipt(request) == outcome.receipt
    head = fresh_store.get_protected_promotion_head(request.scope)
    assert head is not None and head.current_effect_ref == outcome.receipt.receipt_ref
    reopened_request = reader.prepare(
        scope=request.scope,
        requester_identity=request.requester_identity,
        attempt_id=request.attempt_id,
        candidate_ref=request.candidate_ref,
    )
    assert reopened_request == request
    assert reader(request).status == "replayed"
    assert reader(request).receipt == outcome.receipt
    rebound = request.model_copy(update={"expected_predecessor_ref": outcome.receipt.receipt_ref})
    assert reader(rebound).reason == "protected_promotion_attempt_conflict"
    assert sandbox.effect_count() == 1

    fresh_store.revoke_protected_promotion_appointment(request.scope, expected_generation=1)
    rotated = appoint_sandbox_n9(
        store=fresh_store,
        artifact_store=sandbox.artifacts,
        scope=request.scope,
        candidate_ref=request.candidate_ref,
        requester_identity=request.requester_identity,
        expected_generation=2,
    )
    assert rotated.head.authority_generation == 3
    assert rotated.head.appointment.issuer_public_key_pem != head.appointment.issuer_public_key_pem
    assert reader.get_receipt(request) == outcome.receipt
    assert reader(request).status == "replayed"
    assert sandbox.effect_count() == 1


def test_revoke_after_actual_issuance_leaves_fresh_head_unpromoted(sandbox: _Sandbox) -> None:
    request = sandbox.request
    permit = sandbox.appointed.issuer.issue_protected_promotion_permit(
        request, head=sandbox.appointed.head
    )
    assert permit.claims.request == request
    other_connection = sandbox.reopen()
    other_connection.revoke_protected_promotion_appointment(request.scope, expected_generation=1)

    with pytest.raises(ProtectedPromotionRefusalError, match="appointment_revoked"):
        sandbox.store.commit_protected_promotion(
            request, permit=permit, source_store=sandbox.artifacts
        )

    fresh_store = sandbox.reopen()
    assert fresh_store.get_protected_promotion_receipt(request) is None
    head = fresh_store.get_protected_promotion_head(request.scope)
    assert head is not None and head.revoked and head.authority_generation == 2
    assert head.current_effect_ref is None
    assert sandbox.effect_count() == 0


def test_expiry_at_transaction_commit_rolls_back_both_rows(
    sandbox: _Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = sandbox.request
    permit = sandbox.appointed.issuer.issue_protected_promotion_permit(
        request, head=sandbox.appointed.head
    )
    live = permit.claims.issued_at
    clock = iter((live, live, permit.claims.expires_at))
    with monkeypatch.context() as timed:
        timed.setattr(control_plane_store, "_protected_promotion_now", lambda: next(clock))
        with pytest.raises(ProtectedPromotionRefusalError, match="permit_not_current"):
            sandbox.store.commit_protected_promotion(
                request, permit=permit, source_store=sandbox.artifacts
            )

    fresh_store = sandbox.reopen()
    assert fresh_store.get_protected_promotion_receipt(request) is None
    head = fresh_store.get_protected_promotion_head(request.scope)
    assert head is not None and head.current_effect_ref is None
    assert sandbox.effect_count() == 0


def test_old_issuer_generation_cannot_use_the_same_reselected_bytes(sandbox: _Sandbox) -> None:
    request = sandbox.request
    permit = sandbox.appointed.issuer.issue_protected_promotion_permit(
        request, head=sandbox.appointed.head
    )
    head = sandbox.reopen().install_protected_promotion_selection(
        appointment=sandbox.appointed.head.appointment,
        selected_source_ref=request.selected_source_ref,
        candidate_ref=request.candidate_ref,
        expected_generation=1,
    )
    assert head.authority_generation == 2

    with pytest.raises(ProtectedPromotionRefusalError, match="authority_generation_changed"):
        sandbox.store.commit_protected_promotion(
            request, permit=permit, source_store=sandbox.artifacts
        )
    assert sandbox.effect_count() == 0


def test_genuine_permit_cannot_overwrite_a_new_predecessor(sandbox: _Sandbox) -> None:
    request = sandbox.request
    racing = request.model_copy(update={"attempt_id": "job-n9:other-attempt"})
    permit = sandbox.appointed.issuer.issue_protected_promotion_permit(
        racing, head=sandbox.appointed.head
    )
    committed = sandbox.appointed.port(request)
    assert committed.status == "committed", committed.reason

    with pytest.raises(ProtectedPromotionRefusalError, match="predecessor_changed"):
        sandbox.store.commit_protected_promotion(
            racing, permit=permit, source_store=sandbox.artifacts
        )
    assert sandbox.reopen().get_protected_promotion_receipt(racing) is None
    assert sandbox.effect_count() == 1


@pytest.mark.parametrize(
    "binding", ["foreign_tenant", "foreign_subject", "wrong_purpose", "attempt"]
)
def test_issued_permit_is_never_portable(sandbox: _Sandbox, binding: str) -> None:
    request = sandbox.request
    fields = {
        "foreign_tenant": ("tenant_id", "foreign-tenant"),
        "foreign_subject": ("subject_id", "other-policy"),
        "wrong_purpose": ("purpose", "internal_policy_status_promotion"),
    }
    if binding == "attempt":
        foreign = request.model_copy(update={"attempt_id": "job-n9:2"})
    else:
        field, value = fields[binding]
        foreign = request.model_copy(
            update={"scope": request.scope.model_copy(update={field: value})}
        )
    permit = sandbox.appointed.issuer.issue_protected_promotion_permit(
        request, head=sandbox.appointed.head
    )

    with pytest.raises(ProtectedPromotionRefusalError, match="permit_request_mismatch"):
        sandbox.store.commit_protected_promotion(
            foreign, permit=permit, source_store=sandbox.artifacts
        )
    assert sandbox.effect_count() == 0


def test_matching_issuer_identity_under_an_unappointed_key_cannot_commit(sandbox: _Sandbox) -> None:
    request = sandbox.request
    other_store = ControlPlaneStore(
        backend="sqlite", sqlite_path=sandbox.db.with_name("other.sqlite")
    )
    other_n9 = appoint_sandbox_n9(
        store=other_store,
        artifact_store=sandbox.artifacts,
        scope=request.scope,
        candidate_ref=request.candidate_ref,
        requester_identity=request.requester_identity,
    )
    permit = other_n9.issuer.issue_protected_promotion_permit(request, head=other_n9.head)
    assert permit.claims.issuer_identity == sandbox.appointed.head.appointment.issuer_identity

    with pytest.raises(ProtectedPromotionRefusalError, match="signature_invalid"):
        sandbox.store.commit_protected_promotion(
            request, permit=permit, source_store=sandbox.artifacts
        )
    assert sandbox.effect_count() == 0


def test_exact_selected_manifest_is_reopened_before_effect(sandbox: _Sandbox) -> None:
    request = sandbox.request
    permit = sandbox.appointed.issuer.issue_protected_promotion_permit(
        request, head=sandbox.appointed.head
    )
    selected = request.selected_source_ref
    alias = sandbox.artifacts.put_json(
        artifacts.load_core_json_artifact(sandbox.artifacts, selected),
        artifacts.ArtifactWriteOptions(
            kind=SANDBOX_PROMOTION_SELECTION_KIND,
            media_type="application/json",
            producer=artifacts.ProducerInfo(component="foreign-candidate", version="1"),
        ),
        return_selected_profile=True,
    )
    assert alias.artifact_id == selected.artifact_id
    assert alias.manifest_profile_sha256 != selected.manifest_profile_sha256
    sandbox.artifacts._layout.view_manifest_path(
        selected.artifact_id, selected.manifest_profile_sha256
    ).unlink()
    assert sandbox.artifacts.get_bytes(alias)

    with pytest.raises(ProtectedPromotionRefusalError, match="source_unresolved"):
        sandbox.store.commit_protected_promotion(
            request, permit=permit, source_store=sandbox.artifacts
        )
    assert sandbox.reopen().get_protected_promotion_receipt(request) is None
    assert sandbox.effect_count() == 0


def test_source_only_or_wrong_actor_cannot_authorize_scoped_effect(sandbox: _Sandbox) -> None:
    request = sandbox.request
    foreign = request.model_copy(update={"requester_identity": "unappointed-actor"})
    assert sandbox.appointed.port(foreign).reason == "protected_promotion_requester_not_appointed"
    assert (
        sandbox.appointed.port.prepare(
            scope=foreign.scope,
            requester_identity=foreign.requester_identity,
            attempt_id=foreign.attempt_id,
            candidate_ref=foreign.candidate_ref,
        )
        is None
    )
    no_issuer = RuntimeProtectedPromotion(store=sandbox.store, n9=CanonicalN9PromotionPort())
    assert no_issuer(request).reason == "protected_promotion_n9_issuer_unavailable"
    with pytest.raises(ProtectedPromotionRefusalError, match="permit_request_mismatch"):
        sandbox.store.commit_protected_promotion(
            request,
            permit=True,
            source_store=sandbox.artifacts,  # type: ignore[arg-type]
        )
    assert sandbox.effect_count() == 0


def test_scope_appointment_cannot_relabel_sandbox_evidence_for_production(
    sandbox: _Sandbox,
) -> None:
    internal_scope = sandbox.request.scope.model_copy(
        update={"purpose": "internal_policy_status_promotion"}
    )
    request = sandbox.request.model_copy(update={"scope": internal_scope})
    sandbox.store.install_protected_promotion_selection(
        appointment=sandbox.appointed.head.appointment.model_copy(update={"scope": internal_scope}),
        selected_source_ref=request.selected_source_ref,
        candidate_ref=request.candidate_ref,
        expected_generation=None,
    )
    result = sandbox.appointed.port(request)
    assert result.status == "blocked"
    assert result.reason == "protected_promotion_source_kind_mismatch"
    assert sandbox.reopen().get_protected_promotion_receipt(request) is None
    assert sandbox.effect_count() == 0
