"""Synthetic appointments exercise the real owner, CAS and signature boundary."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from pydantic import ValidationError

from polisyos.core.artifacts import ArtifactRef, ArtifactWriteOptions, SchemaInfo
from polisyos.core.artifacts.signing import Ed25519Signer
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.contracts.c4_persisted_profiles import c4_profile
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.scientist.evidence.claims.head_index import (
    ClaimLedgerRootVerificationReceipt,
    PersistedClaimLedgerHead,
    _persist_profiled_statement,
    _read_profiled_statement,
    project_claim_ledger_current_head,
)
from polisyos.scientist.governance.continuous.governed_public_record import (
    GovernedPublicRecordDimensions,
    GovernedPublicRecordError,
    GovernedPublicRecordOwner,
    GovernedPublicRecordVerificationResponse,
    PublicationMandateStatement,
    PublicationSigningSlot,
    PublicationTrustedKey,
    _PrivateAdmission,
    _PrivateDraft,
    publication_trust_epoch,
)
from polisyos.scientist.governance.continuous.governed_public_record_contracts import (
    PUBLICATION_RULE_V3,
    PublicationLegalApplicabilityEvidence,
)
from polisyos.scientist.validation.decision_validity import DecisionValidityService
from tests.unit.scientist.evidence.claims.test_head_index import _build_packet_bound_owner_case

NOW = datetime(2026, 9, 12, 12, tzinfo=UTC)


def synthetic_signer(issuer: str, purpose: str) -> tuple[Ed25519Signer, PublicationTrustedKey]:
    """Generate explicitly synthetic test keys, never production appointments."""
    private = Ed25519PrivateKey.generate()
    signer = Ed25519Signer(private)
    key = PublicationTrustedKey(
        public_key_pem=private.public_key().public_bytes(
            Encoding.PEM, PublicFormat.SubjectPublicKeyInfo
        ),
        issuer_id=issuer,
        purposes=frozenset({purpose}),
    )
    return signer, key


def build_governed_owner_case(
    *,
    store: FileSystemCAS,
    index_root: Path,
    completed_batches: DecisionValidityService,
    claim_metadata: dict[str, object] | None = None,
    evidence_refs: tuple[ArtifactRef, ...] | None = None,
) -> tuple[GovernedPublicRecordOwner, object, object, Ed25519Signer, PublicationSigningSlot]:
    """Share real source ownership with API tests; institutions are synthetic."""
    claim_owner, prepared, packet_ref, _ = _build_packet_bound_owner_case(
        store=store,
        head_index_root=index_root / "claim-heads",
        completed_batches=completed_batches,
        claim_metadata=claim_metadata,
        evidence_refs=evidence_refs,
    )
    publisher, publisher_key = synthetic_signer("synthetic-publisher", "governed_public_record")
    institution, institution_key = synthetic_signer(
        "synthetic-institution", "governed_public_record_mandate"
    )
    slot = PublicationSigningSlot(
        signer=publisher,
        issuer_id="synthetic-publisher",
        publisher_trusted_keys=(publisher_key,),
        mandate_trusted_keys=(institution_key,),
        verifier_epoch=publication_trust_epoch(
            "synthetic-publisher", (publisher_key,), (institution_key,)
        ),
    )
    owner = GovernedPublicRecordOwner(
        store=store, claim_owner=claim_owner, index_root=index_root / "publication", slot=slot
    )
    owner._synthetic_public_read_root_custody_for_tests = True
    return owner, prepared, packet_ref, institution, slot


def appoint_synthetic_publication(
    owner,
    packet_ref,
    institution,
    slot,
    *,
    digest=None,
    mandate_version: str | None = None,
    discoverable_alias: str | None = None,
):
    """Approve the independently prepared content under its selected schema version."""
    draft = owner.prepare(
        decision_id="packet-snapshot", decision_packet_ref=packet_ref, issued_at=NOW
    )
    snapshot = owner.claim_owner.resolve_current_for_packet(decision_packet_ref=packet_ref)
    document_version = draft.public_document["schema_version"].rsplit(".", maxsplit=1)[1]
    version = mandate_version or document_version
    mandate = PublicationMandateStatement(
        schema_version=f"polisyos.publication_mandate.{version}",
        profile=f"exact_owner_ledger_{version}",
        rule_version=f"governed-public-record.{version}",
        authority_issuer_id="synthetic-institution",
        authority_key_id=institution.key_id,
        issuer_id=slot.issuer_id,
        signing_key_id=slot.signer.key_id,
        public_document_digest=digest or draft.public_document_digest,
        discoverable_alias=discoverable_alias,
        decision_packet_ref=packet_ref,
        owner_scope_ref=snapshot.head.statement.owner_key.scope_ref,
        ledger_artifact_ref=snapshot.head.statement.ledger_artifact_ref,
        authority_basis="Explicitly synthetic institutional appointment for mechanism tests.",
        issued_at=NOW,
        valid_from=NOW,
        valid_until=NOW + timedelta(days=1),
        staleness_after_seconds=3600,
        verifier_epoch=slot.verifier_epoch,
    )
    mandate_ref = owner._put(mandate, "polisyos.publication_mandate")
    owner.store.sign_artifact(mandate_ref, institution, signer_identity="synthetic-institution")
    configured = GovernedPublicRecordOwner(
        store=owner.store,
        claim_owner=owner.claim_owner,
        index_root=owner.index_root,
        slot=replace(slot, mandate_ref=mandate_ref),
    )
    configured._synthetic_public_read_root_custody_for_tests = True
    return configured, draft


def issue_synthetic(owner, **kwargs):
    """Call the real owner with an explicitly synthetic authenticated intent."""
    kwargs.setdefault("idempotency_key", "synthetic-publication-key-0001")
    kwargs.setdefault("authenticated_subject", "synthetic-publication-admin")
    kwargs.setdefault("authenticated_tenant_id", "synthetic-publication-tenant")
    kwargs.setdefault("publication_class", "governed_public_record")
    kwargs.setdefault("observed_at", kwargs.get("issued_at"))
    return owner.issue(**kwargs)


@pytest.fixture
def case(tmp_path):
    store = FileSystemCAS(
        tmp_path / "cas",
        ownership_enforced=True,
        ownership_requires_scope=False,
    )
    return build_governed_owner_case(
        store=store, index_root=tmp_path, completed_batches=DecisionValidityService(store)
    )


@pytest.fixture
def scoped_case(tmp_path):
    """Build a source graph and publication under one synthetic tenant scope."""
    with tenant_scope(
        None,
        tenant_id="synthetic-publication-tenant",
        cell_id="synthetic-publication-cell",
    ):
        store = FileSystemCAS(
            tmp_path / "cas",
            ownership_enforced=True,
            ownership_requires_scope=False,
        )
        yield build_governed_owner_case(
            store=store,
            index_root=tmp_path,
            completed_batches=DecisionValidityService(store),
        )


def test_empty_slot_prepares_private_candidate_without_public_index(case):
    owner, _, packet_ref, _, _ = case
    empty = GovernedPublicRecordOwner(
        store=owner.store,
        claim_owner=owner.claim_owner,
        index_root=owner.index_root,
        slot=PublicationSigningSlot.empty(),
    )
    # Appoint this test-only owner root explicitly so the call reaches the
    # intended next gate: the empty signing slot, not unknown root custody.
    empty._synthetic_public_read_root_custody_for_tests = True
    with pytest.raises(GovernedPublicRecordError, match="publication_signer_not_configured"):
        issue_synthetic(
            empty, decision_id="packet-snapshot", decision_packet_ref=packet_ref, issued_at=NOW
        )
    assert empty.issued_record_ids() == ()
    assert len(list((empty.index_root / "drafts").iterdir())) == 1
    assert not (empty.index_root / "issued").exists()


def test_publication_operation_recovers_after_signature_before_transaction(case, monkeypatch):
    owner, _, packet_ref, institution, slot = case
    configured, _ = appoint_synthetic_publication(owner, packet_ref, institution, slot)
    persist = configured._persist_issuance_transaction

    def fail_before_transaction(_index_raw):
        raise OSError("injected interruption after signature")

    monkeypatch.setattr(configured, "_persist_issuance_transaction", fail_before_transaction)
    with pytest.raises(GovernedPublicRecordError, match="publication_issuance_invalid"):
        issue_synthetic(
            configured,
            decision_id="packet-snapshot",
            decision_packet_ref=packet_ref,
            issued_at=NOW,
        )
    (reservation_path,) = tuple((configured.index_root / "operations").glob("*.json"))
    reserved_record_id = json.loads(reservation_path.read_bytes())["record_id"]
    assert configured.issued_record_ids() == ()

    monkeypatch.setattr(configured, "_persist_issuance_transaction", persist)
    recovered = issue_synthetic(
        configured,
        decision_id="packet-snapshot",
        decision_packet_ref=packet_ref,
        issued_at=NOW + timedelta(minutes=1),
    )
    assert recovered == reserved_record_id
    assert configured.verify(recovered).report_authentication == "verified"


def test_publication_retry_binds_subject_and_requires_current_mandate(case):
    owner, _, packet_ref, institution, slot = case
    configured, _ = appoint_synthetic_publication(owner, packet_ref, institution, slot)
    record_id = issue_synthetic(
        configured,
        decision_id="packet-snapshot",
        decision_packet_ref=packet_ref,
        issued_at=NOW,
    )
    with pytest.raises(GovernedPublicRecordError, match="publication_idempotency_conflict"):
        issue_synthetic(
            configured,
            decision_id="packet-snapshot",
            decision_packet_ref=packet_ref,
            issued_at=NOW,
            authenticated_subject="different-synthetic-admin",
        )
    with pytest.raises(GovernedPublicRecordError, match="publication_idempotency_conflict"):
        issue_synthetic(
            configured,
            decision_id="packet-snapshot",
            decision_packet_ref=packet_ref,
            issued_at=NOW,
            authenticated_tenant_id="different-synthetic-tenant",
        )
    mandate = configured._signed(
        configured._capture(configured.slot.mandate_ref),
        PublicationMandateStatement,
        "polisyos.publication_mandate",
        mandate=True,
    )[0]
    with pytest.raises(GovernedPublicRecordError, match="publication_mandate_not_current"):
        issue_synthetic(
            configured,
            decision_id="packet-snapshot",
            decision_packet_ref=packet_ref,
            issued_at=NOW + timedelta(days=2),
            observed_at=mandate.valid_until,
        )
    assert configured.issued_record_ids() == (record_id,)


def test_retained_private_draft_selects_a_declared_view_only_after_content_replay(
    case, monkeypatch: pytest.MonkeyPatch
) -> None:
    from polisyos.common.canonical_profile import CanonicalProfileRefusalError
    from polisyos.scientist.governance.continuous.governed_public_record import (
        _bytes,
        _stored_schema_version,
    )

    owner, _, packet_ref, _, _ = case
    arguments = {
        "decision_id": "packet-snapshot",
        "decision_packet_ref": packet_ref,
        "issued_at": NOW,
    }

    def write_retained_draft(value: _PrivateDraft, name: str) -> ArtifactRef:
        return owner.store.put_bytes(
            _bytes(value),
            ArtifactWriteOptions(
                kind=name,
                media_type="application/json",
                schema=SchemaInfo(name=name, version=_stored_schema_version(value, name)),
            ),
        )

    with monkeypatch.context() as retained_writer:
        retained_writer.setattr(owner, "_put", write_retained_draft)
        retained = owner.prepare(**arguments)

    (cache_path,) = (owner.index_root / "drafts").glob("*.json")
    cache_bytes = cache_path.read_bytes()
    old_ref = retained.candidate_ref
    raw = owner.store.get_bytes(old_ref)
    assert old_ref.manifest_profile_sha256 is None
    assert owner.store.get_manifest(old_ref).canon is None

    store = FileSystemCAS(owner.store.root, ownership_enforced=True, ownership_requires_scope=False)
    fresh = GovernedPublicRecordOwner(
        store=store,
        claim_owner=owner.claim_owner,
        index_root=owner.index_root,
        slot=PublicationSigningSlot.empty(),
    )
    prior_ids = {str(artifact_id) for artifact_id in store.iter_artifact_ids()}
    current = fresh.prepare(**arguments)
    assert fresh.prepare(**arguments) == current
    assert current.candidate_ref.artifact_id == old_ref.artifact_id
    assert current.candidate_ref.manifest_profile_sha256 is not None
    assert current.public_document == retained.public_document
    assert current.public_document_digest == retained.public_document_digest
    assert store.get_bytes(current.candidate_ref) == raw
    assert store.get_manifest(current.candidate_ref).canon is not None
    assert store.get_signature(current.candidate_ref) is None
    assert {str(artifact_id) for artifact_id in store.iter_artifact_ids()} == prior_ids
    assert cache_path.read_bytes() == cache_bytes
    assert fresh.issued_record_ids() == ()
    assert not (owner.index_root / "issued").exists()
    with pytest.raises(CanonicalProfileRefusalError, match="canon_profile_absent"):
        fresh._read(old_ref, _PrivateDraft, old_ref.kind)

    draft = _PrivateDraft.model_validate_json(raw)
    forged = draft.model_copy(update={"public_document_digest": "sha256:" + "f" * 64})
    forged_ref = write_retained_draft(forged, old_ref.kind)
    cache_path.write_bytes(_bytes(forged_ref))
    with pytest.raises(GovernedPublicRecordError, match="projection_complete_transform_mismatch"):
        fresh.prepare(**arguments)
    assert store.get_manifest(forged_ref).canon is None
    assert fresh.issued_record_ids() == ()


def test_real_owner_signed_mandate_issuance_readback_and_custody(
    case, monkeypatch: pytest.MonkeyPatch
):
    owner, _, packet_ref, institution, slot = case
    configured, draft = appoint_synthetic_publication(owner, packet_ref, institution, slot)
    later = NOW + timedelta(minutes=1)
    assert (
        configured.prepare(
            decision_id="packet-snapshot", decision_packet_ref=packet_ref, issued_at=later
        )
        == draft
    )
    record_id = issue_synthetic(
        configured, decision_id="packet-snapshot", decision_packet_ref=packet_ref, issued_at=later
    )
    historical_owner = configured.claim_owner
    owner_type = type(historical_owner)
    original_verifier = owner_type.verify_historical_packet_snapshot

    def expose_typed_historical_result(self, *, snapshot):
        result = original_verifier(self, snapshot=snapshot)
        if self is historical_owner:
            assert type(result) is type(snapshot.ledger), (
                "historical source owner returned "
                f"{type(result).__module__}.{type(result).__qualname__} "
                f"status={getattr(result, 'status', None)!r} "
                f"code={getattr(result, 'code', None)!r}"
            )
        return result

    monkeypatch.setattr(
        owner_type,
        "verify_historical_packet_snapshot",
        expose_typed_historical_result,
    )
    configured._resolve_public_index(record_id)
    response = configured.verify(record_id)
    assert response.report_authentication == "verified", (
        f"reason_codes={response.reason_codes!r}; boundary_reads={configured.last_boundary_reads!r}"
    )
    assert response.public_document == draft.public_document
    assert response.dimensions.current_authority == "not_established"
    assert response.dimensions.issuer_issuance == "established"
    binding = configured.resolve_custody_binding(record_id)
    assert binding.affected_claim_ids == ("snapshot-claim",)
    assert binding.decision_packet_ref == packet_ref
    assert binding.published_at == later
    assert configured.issued_record_ids() == (record_id,)
    assert str(packet_ref.artifact_id) not in response.model_dump_json()
    assert "packet-snapshot" not in response.model_dump_json()
    restarted = GovernedPublicRecordOwner(
        store=owner.store,
        claim_owner=owner.claim_owner,
        index_root=owner.index_root,
        slot=configured.slot,
    )
    restarted._synthetic_public_read_root_custody_for_tests = True
    assert restarted.verify(record_id) == response
    assert restarted.resolve_custody_binding(record_id) == binding


def test_gpr_historical_replay_reads_the_pinned_receipt_without_issuing(
    case, monkeypatch: pytest.MonkeyPatch
):
    owner, _, packet_ref, institution, slot = case
    configured, _ = appoint_synthetic_publication(owner, packet_ref, institution, slot)
    record_id = issue_synthetic(
        configured, decision_id="packet-snapshot", decision_packet_ref=packet_ref, issued_at=NOW
    )
    receipt_kind = c4_profile("claim_ledger_root_verification").kind
    original_put = type(owner.store).put_bytes
    write_attempts: list[str] = []

    def forbid_retained_receipt_issue(self, data, options):
        if self is owner.store and options.kind == receipt_kind:
            write_attempts.append(options.kind)
            raise AssertionError("historical replay attempted receipt issuance")
        return original_put(self, data, options)

    monkeypatch.setattr(type(owner.store), "put_bytes", forbid_retained_receipt_issue)
    response = configured.verify(record_id)

    assert response.report_authentication == "verified", response.reason_codes
    assert write_attempts == []


@pytest.mark.parametrize("tamper", ["selected_ref", "receipt_digest", "provenance"])
def test_gpr_prepare_refuses_a_falsified_retained_receipt_pin(
    case, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tamper: str
):
    owner, _, packet_ref, institution, slot = case
    configured, _ = appoint_synthetic_publication(owner, packet_ref, institution, slot)
    claim_owner = owner.claim_owner
    owner_type = type(claim_owner)
    original_snapshot_resolver = owner_type.resolve_current_for_packet
    snapshot = claim_owner.resolve_current_for_packet(decision_packet_ref=packet_ref)
    head = snapshot.head
    receipt = _read_profiled_statement(
        store=owner.store,
        record="claim_ledger_root_verification",
        ref=head.statement.issuance_verifier_receipt_ref,
        model=ClaimLedgerRootVerificationReceipt,
    )
    assert isinstance(receipt, ClaimLedgerRootVerificationReceipt)
    pin_ref = head.statement.issuance_verifier_receipt_ref
    pin_hash = head.statement.issuance_verifier_receipt_content_hash
    if tamper == "selected_ref":
        forged_receipt = receipt.model_copy(update={"root_ref": packet_ref})
        pin_ref, pin_hash = _persist_profiled_statement(
            store=owner.store,
            record="claim_ledger_root_verification",
            value=forged_receipt,
        )
    elif tamper == "receipt_digest":
        pin_hash = "sha256:" + "0" * 64
    elif tamper == "provenance":
        forged_receipt = receipt.model_copy(update={"verifier_provenance_ref": packet_ref})
        pin_ref, pin_hash = _persist_profiled_statement(
            store=owner.store,
            record="claim_ledger_root_verification",
            value=forged_receipt,
        )
    else:  # pragma: no cover - closed parameter set
        raise AssertionError(f"unexpected tamper case: {tamper}")

    forged_statement = head.statement.model_copy(
        update={
            "issuance_verifier_receipt_ref": pin_ref,
            "issuance_verifier_receipt_content_hash": pin_hash,
        }
    )
    forged_ref, forged_hash = _persist_profiled_statement(
        store=owner.store,
        record="claim_ledger_head",
        value=forged_statement,
    )
    forged_head = PersistedClaimLedgerHead(
        head_ref=forged_ref,
        head_content_hash=forged_hash,
        statement=forged_statement,
    )
    falsified_snapshot = snapshot.model_copy(
        update={
            "head": forged_head,
            "current_head_projection": project_claim_ledger_current_head(
                head=forged_head,
                claim_export=snapshot.public_export,
            ),
        }
    )

    def resolve_falsified_retained_snapshot(self, *, decision_packet_ref):
        if self is claim_owner and decision_packet_ref == packet_ref:
            return falsified_snapshot
        return original_snapshot_resolver(
            self,
            decision_packet_ref=decision_packet_ref,
        )

    monkeypatch.setattr(
        owner_type,
        "resolve_current_for_packet",
        resolve_falsified_retained_snapshot,
    )
    publication_probe = GovernedPublicRecordOwner(
        store=owner.store,
        claim_owner=claim_owner,
        index_root=tmp_path / "publication-probe",
        slot=configured.slot,
    )
    publication_probe._synthetic_public_read_root_custody_for_tests = True

    with pytest.raises(
        GovernedPublicRecordError,
        match="historical_source_admission_not_established",
    ):
        publication_probe.prepare(
            decision_id="packet-snapshot",
            decision_packet_ref=packet_ref,
            issued_at=NOW,
        )


def test_public_reader_keeps_root_custody_unestablished_by_default(
    case: tuple[
        GovernedPublicRecordOwner,
        object,
        ArtifactRef,
        Ed25519Signer,
        PublicationSigningSlot,
    ],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A signed record does not establish anonymous CAS-root access by itself."""
    owner, _, packet_ref, institution, slot = case
    configured, _ = appoint_synthetic_publication(owner, packet_ref, institution, slot)
    record_id = issue_synthetic(
        configured, decision_id="packet-snapshot", decision_packet_ref=packet_ref, issued_at=NOW
    )
    default_owner = GovernedPublicRecordOwner(
        store=owner.store,
        claim_owner=owner.claim_owner,
        index_root=owner.index_root,
        slot=configured.slot,
    )

    def issuance_locator_must_not_be_read(_record_id: str) -> None:
        pytest.fail("issuance locator was read without root-custody evidence")

    monkeypatch.setattr(default_owner, "_index", issuance_locator_must_not_be_read)
    response = default_owner.verify(record_id)
    assert response.report_authentication == "not_established"
    assert response.cryptographic_signature == "not_established"
    assert response.reason_codes == ("public_read_root_custody_not_established",)
    assert response.public_document is None


def test_real_owner_publication_relocates_selected_manifest_views(tmp_path):
    """The served owner publishes selected view identity without exposing selectors."""
    store = FileSystemCAS(
        tmp_path / "cas",
        ownership_enforced=True,
        ownership_requires_scope=False,
    )
    raw = b"Explicitly synthetic evidence with two honest manifest profiles."

    def options(version: str) -> ArtifactWriteOptions:
        return ArtifactWriteOptions(
            kind="fixture.claim_evidence",
            media_type="text/plain",
            schema=SchemaInfo(name="fixture.claim_evidence", version=version),
        )

    default_ref = store.put_bytes(raw, options("1"))
    selected_refs = (store.put_bytes(raw, options("2")), store.put_bytes(raw, options("3")))
    assert all(ref.artifact_id == default_ref.artifact_id for ref in selected_refs)
    assert all(ref.manifest_profile_sha256 is not None for ref in selected_refs)
    assert selected_refs[0].manifest_profile_sha256 != selected_refs[1].manifest_profile_sha256

    owner, _, packet_ref, institution, slot = build_governed_owner_case(
        store=store,
        index_root=tmp_path,
        completed_batches=DecisionValidityService(store),
        evidence_refs=selected_refs,
    )
    configured, draft = appoint_synthetic_publication(owner, packet_ref, institution, slot)
    private = configured._read(
        draft.candidate_ref, _PrivateDraft, "scientist.publication.private_draft"
    )
    assert draft.public_document["schema_version"] == "polisyos.governed_public_document.v2"
    evidence = draft.public_document["ledger"]["current_claims"][0]["evidence_refs"]
    assert len(evidence) == 2
    assert evidence[0]["artifact_id"] == evidence[1]["artifact_id"]
    assert evidence[0]["manifest_profile_sha256"] != evidence[1]["manifest_profile_sha256"]
    assert all(
        ref.manifest_profile_sha256 not in json.dumps(draft.public_document)
        for ref in selected_refs
    )
    for index, source_ref in enumerate(selected_refs):
        assert evidence[index]["artifact_id"] == private.relocation[str(source_ref.artifact_id)]
        assert (
            evidence[index]["manifest_profile_sha256"]
            == private.relocation[source_ref.manifest_profile_sha256]
        )

    record_id = issue_synthetic(
        configured, decision_id="packet-snapshot", decision_packet_ref=packet_ref, issued_at=NOW
    )
    response = configured.verify(record_id)
    assert response.report_authentication == "verified"
    assert response.public_document == draft.public_document
    assert all(
        ref.manifest_profile_sha256 not in response.model_dump_json() for ref in selected_refs
    )


def test_selector_free_v1_projection_preserves_legacy_wire_shape(case):
    """Preserve the v1 wire shape and reject selected source views it cannot encode."""
    from polisyos.scientist.governance.continuous.governed_public_record import _project
    from polisyos.scientist.governance.continuous.governed_public_record_contracts import (
        PUBLICATION_PROFILE_V1,
    )

    owner, _, packet_ref, _, _ = case
    source = owner.claim_owner.resolve_current_for_packet(decision_packet_ref=packet_ref).ledger
    with pytest.raises(GovernedPublicRecordError, match="source_schema_profile_unsupported"):
        _project(source, version="v1")

    # The owner snapshot now has a selected base-ledger view. A v1 public
    # document has no field for that selector, so use the actual legacy-shaped
    # source row to exercise the selector-free v1 projection contract.
    legacy_source = source.model_copy(update={"base_ledger_ref": None})
    document, _ = _project(legacy_source, version="v1")

    assert document["schema_version"] == "polisyos.governed_public_document.v1"
    assert document["profile"] == PUBLICATION_PROFILE_V1
    source_ref = source.current_claims[0].evidence_refs[0]
    assert source_ref.manifest_profile_sha256 is None
    assert (
        "manifest_profile_sha256" not in document["ledger"]["current_claims"][0]["evidence_refs"][0]
    )


def test_whole_raw_tree_is_preserved_modulo_injective_reference_relocation(case):
    owner, _, packet_ref, _, _ = case
    draft = owner.prepare(
        decision_id="packet-snapshot", decision_packet_ref=packet_ref, issued_at=NOW
    )
    private = owner._read(draft.candidate_ref, _PrivateDraft, "scientist.publication.private_draft")
    source_ref = private.snapshot.head.statement.ledger_artifact_ref
    original = json.loads(owner.store.get_bytes(source_ref.artifact_id))
    inverse = {value: key for key, value in private.relocation.items()}

    def restore(value):
        if isinstance(value, dict):
            return {key: restore(child) for key, child in value.items()}
        if isinstance(value, list):
            return [restore(child) for child in value]
        return inverse.get(value, value) if isinstance(value, str) else value

    assert restore(draft.public_document["ledger"]) == original
    assert all(value.startswith("gph_") for value in private.relocation.values())
    assert len(set(private.relocation.values())) == len(private.relocation)
    assert (
        draft.public_document["ledger"]["events"][0]["metadata"]
        == original["events"][0]["metadata"]
    )


@pytest.mark.parametrize(
    "change",
    [
        "missing_claim",
        "changed_status",
        "changed_event_time",
        "changed_basis",
        "changed_container_order",
    ],
)
def test_full_transform_detects_material_changes(case, change):
    owner, _, packet_ref, _, _ = case
    candidate = owner.prepare(
        decision_id="packet-snapshot", decision_packet_ref=packet_ref, issued_at=NOW
    )
    draft = owner._read(
        candidate.candidate_ref, _PrivateDraft, "scientist.publication.private_draft"
    )
    document = json.loads(json.dumps(draft.public_document))
    ledger = document["ledger"]
    if change == "missing_claim":
        ledger["current_claims"] = []
    elif change == "changed_status":
        ledger["current_claims"][0]["publishability"] = "blocked"
    elif change == "changed_event_time":
        ledger["events"][0]["occurred_at"] = "2099-01-01"
    elif change == "changed_basis":
        ledger["current_claims"][0]["evidence_refs"] = []
    else:
        document["denied_uses"] = list(reversed(document["denied_uses"]))
    corrupt = draft.model_copy(update={"public_document": document})
    with pytest.raises(GovernedPublicRecordError, match="projection_complete_transform_mismatch"):
        owner._validate_draft(corrupt)


def test_signed_profileless_mandate_is_not_substituted_for_the_selected_view(case) -> None:
    from polisyos.common.canonical_profile import CanonicalProfileRefusalError

    owner, _, packet_ref, institution, slot = case
    configured, _ = appoint_synthetic_publication(owner, packet_ref, institution, slot)
    selected = configured.slot.mandate_ref
    assert selected is not None and selected.manifest_profile_sha256 is not None
    manifest = owner.store.get_manifest(selected)
    assert manifest.canon is not None and manifest.artifact_schema is not None
    raw = owner.store.get_bytes(selected)
    unprofiled = owner.store.put_bytes(
        raw,
        ArtifactWriteOptions(
            kind=selected.kind, media_type=selected.media_type, schema=manifest.artifact_schema
        ),
        return_selected_profile=True,
    )
    assert unprofiled.artifact_id == selected.artifact_id
    assert unprofiled.manifest_profile_sha256 != selected.manifest_profile_sha256
    assert owner.store.get_manifest(unprofiled).canon is None
    owner.store.sign_artifact(unprofiled, institution, signer_identity="synthetic-institution")
    assert owner.store.get_signature(unprofiled) is not None
    rejected = GovernedPublicRecordOwner(
        store=owner.store,
        claim_owner=owner.claim_owner,
        index_root=owner.index_root,
        slot=replace(configured.slot, mandate_ref=unprofiled),
    )
    rejected._synthetic_public_read_root_custody_for_tests = True

    with pytest.raises(GovernedPublicRecordError, match="publication_issuance_invalid") as failure:
        issue_synthetic(
            rejected, decision_id="packet-snapshot", decision_packet_ref=packet_ref, issued_at=NOW
        )
    cause = failure.value.__cause__
    assert isinstance(cause, CanonicalProfileRefusalError) and cause.code == "canon_profile_absent"
    assert rejected.issued_record_ids() == ()
    assert not (owner.index_root / "issued").exists()


def test_wrong_exact_content_mandate_cannot_issue(case):
    owner, _, packet_ref, institution, slot = case
    configured, _ = appoint_synthetic_publication(
        owner, packet_ref, institution, slot, digest="sha256:" + "a" * 64
    )
    with pytest.raises(GovernedPublicRecordError, match="publication_mandate_binding_invalid"):
        issue_synthetic(
            configured, decision_id="packet-snapshot", decision_packet_ref=packet_ref, issued_at=NOW
        )
    assert configured.issued_record_ids() == ()


def test_version_mismatched_mandate_cannot_issue(case):
    owner, _, packet_ref, institution, slot = case
    configured, draft = appoint_synthetic_publication(
        owner, packet_ref, institution, slot, mandate_version="v1"
    )
    assert draft.public_document["schema_version"].endswith(".v2")
    with pytest.raises(GovernedPublicRecordError, match="publication_mandate_binding_invalid"):
        issue_synthetic(
            configured, decision_id="packet-snapshot", decision_packet_ref=packet_ref, issued_at=NOW
        )
    assert configured.issued_record_ids() == ()


def test_v3_mandate_consumer_refuses_without_currentness_replay():
    def exact_ref(seed: str, kind: str) -> ArtifactRef:
        return ArtifactRef(
            artifact_id="sha256:" + seed * 64,
            kind=kind,
            media_type="application/json",
            manifest_profile_sha256="sha256:" + "f" * 64,
        )

    packet_ref = exact_ref("1", "scientist.decision_packet")
    evidence = PublicationLegalApplicabilityEvidence(
        assessment_ref=exact_ref("2", "runtime.quality.legal_action_applicability"),
        corpus_ref=exact_ref("3", "lex.legal_corpus_review"),
        docket_ref=exact_ref("4", "runtime.quality.legal_action_docket"),
        source_relation_ref=exact_ref("5", "data_forge.legal_source_relation"),
        target_digest="sha256:" + "b" * 64,
        rule_version="legal-action-applicability.v1",
    )
    mandate = PublicationMandateStatement.model_validate(
        {
            "schema_version": "polisyos.publication_mandate.v3",
            "profile": "exact_owner_ledger_v2",
            "rule_version": PUBLICATION_RULE_V3,
            "authority_issuer_id": "synthetic-institution",
            "authority_key_id": "sha256:" + "a" * 64,
            "issuer_id": "synthetic-publisher",
            "signing_key_id": "sha256:" + "b" * 64,
            "public_document_digest": "sha256:" + "c" * 64,
            "decision_packet_ref": packet_ref,
            "owner_scope_ref": "synthetic-scope",
            "ledger_artifact_ref": exact_ref("6", "scientist.claim_ledger"),
            "authority_basis": "Synthetic evidence binding for a refusal-path test.",
            "issued_at": NOW,
            "valid_from": NOW,
            "valid_until": NOW + timedelta(days=1),
            "staleness_after_seconds": 3600,
            "verifier_epoch": "synthetic-epoch",
            "legal_applicability_evidence": evidence,
        }
    )
    consumer = object.__new__(GovernedPublicRecordOwner)
    consumer.slot = PublicationSigningSlot.empty()
    with pytest.raises(ValidationError, match="publication_mandate_applicability_binding_missing"):
        PublicationMandateStatement.model_validate(
            mandate.model_dump(exclude={"legal_applicability_evidence"})
        )

    with pytest.raises(
        GovernedPublicRecordError,
        match="publication_legal_applicability_replay_not_established",
    ):
        consumer._replay_publication_legal_applicability(
            mandate,
            decision_packet_ref=packet_ref,
            issued_at=NOW,
        )


def test_historical_revocation_does_not_erase_issuance_or_custody(case):
    owner, _, packet_ref, institution, slot = case
    configured, _ = appoint_synthetic_publication(owner, packet_ref, institution, slot)
    record_id = issue_synthetic(
        configured, decision_id="packet-snapshot", decision_packet_ref=packet_ref, issued_at=NOW
    )
    revoked_slot = replace(
        configured.slot,
        publisher_trusted_keys=(replace(slot.publisher_trusted_keys[0], revoked=True),),
    )
    revoked = GovernedPublicRecordOwner(
        store=owner.store,
        claim_owner=owner.claim_owner,
        index_root=owner.index_root,
        slot=revoked_slot,
    )
    revoked._synthetic_public_read_root_custody_for_tests = True
    response = revoked.verify(record_id)
    assert response.report_authentication == "verified"
    assert response.cryptographic_signature == "valid"
    assert response.report_key_status == "revoked"
    assert revoked.resolve_custody_binding(record_id) == configured.resolve_custody_binding(
        record_id
    )


def test_public_alias_withdraws_stale_head_but_keeps_signature_as_history(scoped_case, monkeypatch):
    owner, _, packet_ref, institution, slot = scoped_case
    alias = "current-policy-record"
    configured, _ = appoint_synthetic_publication(
        owner,
        packet_ref,
        institution,
        slot,
        discoverable_alias=alias,
    )
    record_id = issue_synthetic(
        configured,
        decision_id="packet-snapshot",
        decision_packet_ref=packet_ref,
        issued_at=NOW,
    )
    observed_at = NOW + timedelta(minutes=1)
    historical = configured.verify(record_id)
    assert (
        configured.resolve_public_alias(alias, observed_at=observed_at)
        == historical.promoted_record
    )

    index_reader = configured._index
    index = index_reader(record_id)
    for changed_scope in (
        {"authenticated_tenant_id": "foreign-tenant"},
        {"authenticated_cell_id": "foreign-cell"},
    ):
        tampered_index = index.model_copy(update=changed_scope)
        monkeypatch.setattr(
            configured,
            "_index",
            lambda _record_id, tampered=tampered_index: tampered,
        )
        assert configured.resolve_public_alias(alias, observed_at=observed_at) is None
    monkeypatch.setattr(configured, "_index", index_reader)

    assert configured.resolve_public_alias(alias, observed_at=NOW + timedelta(seconds=3600)) is None

    monkeypatch.setattr(
        type(configured.claim_owner),
        "resolve_current_for_packet",
        lambda _self, **_kwargs: None,
    )
    assert configured.resolve_public_alias(alias, observed_at=observed_at) is None
    assert configured.verify(record_id).report_authentication == "verified"


def test_v1_private_admission_keeps_history_but_alias_fails_closed_without_scope(
    scoped_case, monkeypatch: pytest.MonkeyPatch
):
    owner, _, packet_ref, institution, slot = scoped_case
    alias = "legacy-policy-record"
    configured, _ = appoint_synthetic_publication(
        owner,
        packet_ref,
        institution,
        slot,
        discoverable_alias=alias,
    )
    record_id = issue_synthetic(
        configured,
        decision_id="packet-snapshot",
        decision_packet_ref=packet_ref,
        issued_at=NOW,
    )
    record, _, _, _, admission = configured._resolve_public_index(record_id)
    legacy_admission = admission.model_copy(
        update={
            "schema_version": "polisyos.governed_public_admission.v1",
            "authenticated_tenant_id": None,
            "authenticated_cell_id": None,
        }
    )
    legacy_ref = configured._put(legacy_admission, "scientist.publication.private_admission")
    configured.store.sign_artifact(
        legacy_ref,
        configured.slot.signer,
        signer_identity=configured.slot.issuer_id,
    )
    expected_legacy_payload = legacy_admission.model_dump(mode="json", exclude_none=False)
    expected_legacy_payload.pop("authenticated_tenant_id", None)
    expected_legacy_payload.pop("authenticated_cell_id", None)
    expected_legacy_raw = json.dumps(
        expected_legacy_payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode()
    assert configured.store.get_bytes(legacy_ref) == expected_legacy_raw
    assert configured.store.verify(legacy_ref).ok
    assert configured.store.get_manifest(legacy_ref).artifact_schema.version == "1"
    legacy_exact = configured._capture(legacy_ref)
    loaded_legacy_admission, _ = configured._signed(
        legacy_exact,
        _PrivateAdmission,
        "scientist.publication.private_admission",
        historical=True,
    )
    assert loaded_legacy_admission == legacy_admission
    index = configured._index(record_id)
    legacy_index = index.model_copy(
        update={
            "admission": legacy_exact,
            "authenticated_tenant_id": None,
            "authenticated_cell_id": None,
        }
    )
    historical_record, *_ = configured._resolve_index(legacy_index)
    assert historical_record == record
    monkeypatch.setattr(configured, "_index", lambda _record_id: legacy_index)

    assert configured.resolve_public_alias(alias, observed_at=NOW + timedelta(minutes=1)) is None


def test_exact_unsigned_sidecar_fields_cannot_change_after_issuance(case):
    owner, _, packet_ref, institution, slot = case
    configured, _ = appoint_synthetic_publication(owner, packet_ref, institution, slot)
    record_id = issue_synthetic(
        configured, decision_id="packet-snapshot", decision_packet_ref=packet_ref, issued_at=NOW
    )
    binding = configured.resolve_custody_binding(record_id)
    signature_path = configured.store._sig_path(
        binding.signature_ref.artifact_id, binding.signature_ref.manifest_profile_sha256
    )
    assert signature_path.read_bytes() == configured.store.get_signature_bytes(
        binding.signature_ref
    )
    sidecar = json.loads(signature_path.read_bytes())
    sidecar["signer_identity"] = "an unsigned substitution"
    signature_path.write_text(json.dumps(sidecar))
    response = configured.verify(record_id)
    assert response.report_authentication == "invalid"
    assert response.public_document is None
    assert response.reason_codes == ("record_exact_signature_evidence_changed",)


def test_arbitrary_metadata_is_refused_without_lossy_projection(tmp_path):
    store = FileSystemCAS(
        tmp_path / "cas",
        ownership_enforced=True,
        ownership_requires_scope=False,
    )
    owner, _, packet_ref, _, _ = build_governed_owner_case(
        store=store,
        index_root=tmp_path,
        completed_batches=DecisionValidityService(store),
        claim_metadata={"protected": "secret"},
    )
    with pytest.raises(GovernedPublicRecordError, match="source_metadata_profile_unsupported"):
        owner.prepare(decision_id="packet-snapshot", decision_packet_ref=packet_ref, issued_at=NOW)
    assert owner.issued_record_ids() == ()


def test_unclosed_record_is_not_a_receipt_and_does_not_disclose_owner_path(
    case, monkeypatch: pytest.MonkeyPatch
):
    owner, _, _, _, _ = case
    record_id = "gpr_" + "x" * 32

    def locator_must_not_be_read(_record_id: str):
        pytest.fail("an unclosed record must not authorize a locator read")

    monkeypatch.setattr(owner, "_index", locator_must_not_be_read)
    with pytest.raises(GovernedPublicRecordError) as error:
        owner.resolve_custody_binding(record_id)
    assert error.value.code == "public_read_closure_not_established"
    assert error.value.reads == ()

    response = owner.verify(record_id)
    assert response.report_authentication == "not_established"
    assert response.reason_codes == ("public_read_closure_not_established",)
    assert response.public_document is None
    assert str(owner.index_root) not in response.model_dump_json()


def test_fabricated_positive_envelope_and_projection_flags_are_not_authority():
    with pytest.raises(ValidationError):
        GovernedPublicRecordVerificationResponse(
            record_id="gpr_" + "x" * 32,
            report_authentication="verified",
            cryptographic_signature="valid",
            report_key_status="trusted",
            dimensions=GovernedPublicRecordDimensions(
                issuer_issuance="established", projection_faithfulness="established"
            ),
        )


def test_candidate_ledger_cannot_borrow_an_issued_root_for_historical_admission(case):
    from polisyos.scientist.evidence.claims.audit import _persist_append_only_claim_ledger
    from polisyos.scientist.evidence.claims.head_index import (
        PacketBoundClaimLedgerSnapshot,
        PersistedClaimLedgerHead,
        _persist_profiled_statement,
        project_claim_ledger_current_head,
    )
    from polisyos.scientist.governance.continuous.governed_public_record import (
        _bytes,
        _digest,
        _project,
    )

    owner, _, packet_ref, _, _ = case
    candidate = owner.prepare(
        decision_id="packet-snapshot", decision_packet_ref=packet_ref, issued_at=NOW
    )
    draft = owner._read(
        candidate.candidate_ref, _PrivateDraft, "scientist.publication.private_draft"
    )
    candidate_ledger = draft.snapshot.ledger.model_copy(
        update={
            "current_claims": [
                draft.snapshot.ledger.current_claims[0].model_copy(
                    update={"text": "A candidate never admitted by the Claim root issuer."}
                )
            ],
        }
    )
    ledger_ref = _persist_append_only_claim_ledger(owner.store, candidate_ledger)
    head_statement = draft.snapshot.head.statement.model_copy(
        update={
            "ledger_artifact_ref": ledger_ref,
            "ledger_raw_cas_hash": str(ledger_ref.artifact_id),
        }
    )
    head_ref, head_hash = _persist_profiled_statement(
        store=owner.store, record="claim_ledger_head", value=head_statement
    )
    head = PersistedClaimLedgerHead(
        head_ref=head_ref, head_content_hash=head_hash, statement=head_statement
    )
    projected, relocation = _project(candidate_ledger, mapping=draft.relocation)
    # Every shape, hash, PUBLIC marker and projection binding remains valid.
    # Only the independent immutable-root issuance replay distinguishes this
    # candidate from an admitted source; removing it makes this test fail.
    forged_snapshot = PacketBoundClaimLedgerSnapshot.model_validate_json(
        draft.snapshot.model_copy(
            update={
                "ledger": candidate_ledger,
                "head": head,
                "current_head_projection": project_claim_ledger_current_head(
                    head=head,
                    claim_export=draft.snapshot.public_export,
                ),
            }
        ).model_dump_json()
    )
    forged = draft.model_copy(
        update={
            "snapshot": forged_snapshot,
            "public_document": projected,
            "public_document_digest": _digest(_bytes(projected)),
            "relocation": relocation,
        }
    )
    with pytest.raises(
        GovernedPublicRecordError, match="historical_source_admission_not_established"
    ):
        owner._validate_draft(forged)


def test_private_reference_in_material_is_a_bounded_refusal(case):
    from polisyos.scientist.governance.continuous.governed_public_record import _project

    owner, _, packet_ref, _, _ = case
    source = owner.claim_owner.resolve_current_for_packet(decision_packet_ref=packet_ref).ledger
    changed = source.model_copy(
        update={
            "current_claims": [
                source.current_claims[0].model_copy(
                    update={
                        "text": "Read the protected evidence at "
                        + str(source.current_claims[0].evidence_refs[0].artifact_id),
                    }
                )
            ]
        }
    )
    with pytest.raises(GovernedPublicRecordError, match="source_reference_embedded_in_material"):
        _project(changed)


@pytest.mark.parametrize("kind", ["malformed_name", "malformed_content", "symlink"])
def test_controlled_inventory_never_silently_discards_malformed_members(case, kind):
    owner, _, _, _, _ = case
    directory = owner.index_root / "issued"
    directory.mkdir(parents=True)
    if kind == "malformed_name":
        (directory / "unissued.json").write_text("{}")
    elif kind == "malformed_content":
        (directory / ("gpr_" + "x" * 32 + ".json")).write_text("{")
    else:
        (directory / ("gpr_" + "x" * 32 + ".json")).symlink_to(directory / "missing")
    with pytest.raises(GovernedPublicRecordError, match="issuance_index_invalid") as error:
        owner.issued_record_ids()
    assert error.value.reads[-1].outcome == "invalid"


def test_index_emission_is_atomic_and_never_overwrites(tmp_path, monkeypatch):
    import os

    path = tmp_path / "issued" / "index.json"
    original_link = os.link
    observations = []

    def observe_complete_before_link(source, destination):
        observations.append((path.exists(), Path(source).read_bytes()))
        original_link(source, destination)

    monkeypatch.setattr(os, "link", observe_complete_before_link)
    GovernedPublicRecordOwner._atomic_new(path, b'{"complete":true}')
    assert observations == [(False, b'{"complete":true}')]
    with pytest.raises(FileExistsError):
        GovernedPublicRecordOwner._atomic_new(path, b"overwrite")
    assert path.read_bytes() == b'{"complete":true}'


def _epoch_snapshots(owner, packet_ref):
    """Build a real active-epoch reduction and the measured writable-graph forgery."""
    from polisyos.scientist.evidence.claims.audit import _persist_append_only_claim_ledger
    from polisyos.scientist.evidence.claims.head_index import (
        ClaimLifecycleBridgeAdvanced,
        PacketBoundClaimLedgerSnapshot,
        PersistedClaimLedgerHead,
        _persist_profiled_statement,
        project_claim_ledger_current_head,
    )
    from polisyos.scientist.governance.continuous.lifecycle_bridge import (
        load_lifecycle_bridge_result,
        persist_lifecycle_bridge_result,
    )
    from tests.unit.scientist.evidence.claims.test_head_index import _verified_batch_for_packet

    source_owner = owner.claim_owner
    genesis = source_owner.resolve_current_for_packet(decision_packet_ref=packet_ref)
    dependency = str(genesis.ledger.current_claims[0].evidence_refs[0].artifact_id)
    batch = _verified_batch_for_packet(
        store=owner.store,
        ledger_ref=genesis.head.statement.ledger_artifact_ref,
        packet_ref=packet_ref,
        batch_seed="a",
        targets=((dependency, "active", "Synthetic verified no-change epoch"),),
    )
    advanced = source_owner.advance_verified_batch(
        verified_batch=batch, decision_packet_ref=packet_ref
    )
    assert isinstance(advanced, ClaimLifecycleBridgeAdvanced)
    genuine = source_owner.resolve_current_for_packet(decision_packet_ref=packet_ref)
    assert isinstance(genuine, PacketBoundClaimLedgerSnapshot)
    altered = genesis.ledger.model_copy(
        update={
            "current_claims": [
                genesis.ledger.current_claims[0].model_copy(
                    update={"text": "Injected claim never produced by the epoch reducer."}
                ),
            ]
        }
    )
    altered_ref = _persist_append_only_claim_ledger(owner.store, altered)
    bridge = advanced.bridge_result.statement
    lifecycle = load_lifecycle_bridge_result(owner.store, bridge.lifecycle_result_ref)
    lifecycle_ref = persist_lifecycle_bridge_result(
        owner.store, lifecycle.model_copy(update={"updated_ledger": altered})
    )
    forged_bridge = bridge.model_copy(
        update={
            "next_ledger_ref": altered_ref,
            "next_ledger_content_hash": str(altered_ref.artifact_id),
            "lifecycle_result_ref": lifecycle_ref,
            "lifecycle_result_content_hash": str(lifecycle_ref.artifact_id),
        }
    )
    bridge_ref, _ = _persist_profiled_statement(
        store=owner.store, record="claim_bridge_result", value=forged_bridge
    )
    statement = genuine.head.statement.model_copy(
        update={
            "bridge_result_refs": (bridge_ref,),
            "ledger_artifact_ref": altered_ref,
            "ledger_raw_cas_hash": str(altered_ref.artifact_id),
        }
    )
    head_ref, head_hash = _persist_profiled_statement(
        store=owner.store, record="claim_ledger_head", value=statement
    )
    head = PersistedClaimLedgerHead(
        head_ref=head_ref, head_content_hash=head_hash, statement=statement
    )
    forged = PacketBoundClaimLedgerSnapshot.model_validate_json(
        genuine.model_copy(
            update={
                "head": head,
                "ledger": altered,
                "current_head_projection": project_claim_ledger_current_head(
                    head=head, claim_export=genuine.public_export
                ),
            }
        ).model_dump_json()
    )
    # The old epoch closure still accepts this exact graph; no consumer was
    # weakened or silently repaired. This is the measured unsupported profile.
    assert source_owner._verify_closed_head(forged.head) is None
    return genuine, forged


@pytest.mark.parametrize("source_kind", ["genuine_epoch", "forged_epoch"])
def test_historical_source_profile_refuses_all_transition_heads(case, source_kind):
    from polisyos.scientist.evidence.claims.head_index import ClaimLedgerHeadResolutionNonReceipt

    owner, _, packet_ref, _, _ = case
    candidate = owner.prepare(
        decision_id="packet-snapshot", decision_packet_ref=packet_ref, issued_at=NOW
    )
    draft = owner._read(
        candidate.candidate_ref, _PrivateDraft, "scientist.publication.private_draft"
    )
    genuine, forged = _epoch_snapshots(owner, packet_ref)
    source = genuine if source_kind == "genuine_epoch" else forged
    refused = owner.claim_owner.verify_historical_packet_snapshot(snapshot=source)
    assert isinstance(refused, ClaimLedgerHeadResolutionNonReceipt)
    assert refused.code == "claim_historical_transition_profile_unsupported"
    with pytest.raises(
        GovernedPublicRecordError, match="claim_historical_transition_profile_unsupported"
    ):
        owner._validate_draft(draft.model_copy(update={"snapshot": source}))
    with pytest.raises(
        GovernedPublicRecordError, match="claim_historical_transition_profile_unsupported"
    ):
        owner.prepare(decision_id="packet-snapshot", decision_packet_ref=packet_ref, issued_at=NOW)
    assert owner.issued_record_ids() == ()


def test_initial_publication_remains_verifiable_after_actual_epoch_advance(case):
    owner, _, packet_ref, institution, slot = case
    configured, _ = appoint_synthetic_publication(owner, packet_ref, institution, slot)
    record_id = issue_synthetic(
        configured, decision_id="packet-snapshot", decision_packet_ref=packet_ref, issued_at=NOW
    )
    original = configured.verify(record_id)
    original_binding = configured.resolve_custody_binding(record_id)
    _epoch_snapshots(configured, packet_ref)
    assert configured.verify(record_id) == original
    assert configured.resolve_custody_binding(record_id) == original_binding
    with pytest.raises(
        GovernedPublicRecordError, match="claim_historical_transition_profile_unsupported"
    ):
        issue_synthetic(
            configured, decision_id="packet-snapshot", decision_packet_ref=packet_ref, issued_at=NOW
        )


def test_signed_claim_supersession_does_not_issue_a_public_replacement(case) -> None:
    """Read the original issuance after a real signed append on the same packet."""
    from polisyos.core.artifacts.signing import Ed25519Verifier
    from polisyos.scientist.evidence.claims.head_index import (
        ClaimLedgerHeadAdvanced,
        PacketBoundClaimLedgerSnapshot,
        _RepositoryClaimLedgerOwner,
    )
    from polisyos.scientist.evidence.claims.lifecycle import ClaimLifecycleAction
    from polisyos.scientist.evidence.claims.owner_events import (
        ClaimSupersessionAppointment,
        ClaimSupersessionAuthority,
        persist_claim_supersession_appointment,
        persist_claim_supersession_successor,
        produce_claim_supersession_owner_event,
    )
    from polisyos.scientist.governance.continuous.monitors import (
        GovernanceMonitorEvent,
        LegalChangePerturbation,
        persist_governance_monitor_event,
    )

    owner, _, packet_ref, institution, slot = case
    configured, draft = appoint_synthetic_publication(owner, packet_ref, institution, slot)
    decision = {"decision_id": "packet-snapshot", "decision_packet_ref": packet_ref}
    record_id = issue_synthetic(configured, **decision, issued_at=NOW)
    original = configured.verify(record_id)
    assert original.report_authentication == "verified"
    assert original.public_document == draft.public_document
    original_binding = configured.resolve_custody_binding(record_id)

    store = configured.store
    claim_owner = configured.claim_owner
    assert isinstance(claim_owner, _RepositoryClaimLedgerOwner)
    genesis = claim_owner.resolve_current_for_packet(decision_packet_ref=packet_ref)
    assert isinstance(genesis, PacketBoundClaimLedgerSnapshot)
    (predecessor,) = genesis.ledger.current_claims
    assert original_binding.decision_packet_ref == genesis.decision_packet_ref
    assert original_binding.affected_claim_ids == (predecessor.claim_id,)
    assert genesis.head.statement.generation == 0

    legal_ref = store.put_bytes(
        b"Synthetic legal change reported for the previously published claim.",
        ArtifactWriteOptions(kind="fixture.legal_change", media_type="text/plain"),
    )
    monitor = persist_governance_monitor_event(
        store,
        GovernanceMonitorEvent(
            event_id="public-source-supersession",
            decision_packet_ref=packet_ref,
            event_type="policy_context_drift",
            severity="block",
            affected_claim_ids=[predecessor.claim_id],
            reason="A later legal change calls for a different claim.",
            perturbation=LegalChangePerturbation(legal_change_evidence_ref=legal_ref),
        ),
    )
    successor = predecessor.model_copy(
        update={"claim_id": "successor-candidate", "text": "The proposed replacement claim."}
    )
    successor_ref = persist_claim_supersession_successor(store=store, claim=successor)

    grant_identity = "synthetic-claims-institution"
    event_identity = "synthetic-claim-supersession-owner"
    grant_key, event_key = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    grant_verifier, event_verifier = Ed25519Verifier(), Ed25519Verifier()
    grant_verifier.add_trusted_key(grant_key.public_key(), identity=grant_identity)
    event_verifier.add_trusted_key(event_key.public_key(), identity=event_identity)
    event_signer = Ed25519Signer(event_key)
    owner_key = genesis.head.statement.owner_key
    effective_at = max(datetime.now(UTC), monitor.event.occurred_at + timedelta(microseconds=1))
    appointment_ref = persist_claim_supersession_appointment(
        store=store,
        appointment=ClaimSupersessionAppointment(
            owner_key=owner_key,
            signer_key_id=event_signer.key_id,
            signer_identity=event_identity,
            valid_from=effective_at - timedelta(minutes=1),
            valid_until=effective_at + timedelta(days=1),
        ),
        signer=Ed25519Signer(grant_key),
        signer_identity=grant_identity,
    )
    appointed = replace(
        claim_owner,
        owner_event_authority=ClaimSupersessionAuthority(
            appointment_ref=appointment_ref,
            appointment_verifier=grant_verifier,
            event_verifier=event_verifier,
        ),
    )
    event_ref = produce_claim_supersession_owner_event(
        store=store,
        owner_key=owner_key,
        monitor_event_ref=monitor.event_ref,
        prior_ledger_ref=genesis.head.statement.ledger_artifact_ref,
        predecessor_claim_id=predecessor.claim_id,
        successor_claim_ref=successor_ref,
        effective_at=effective_at,
        signer=event_signer,
        signer_identity=event_identity,
    )
    advanced = appointed.append_verified_owner_event(owner_key=owner_key, owner_event_ref=event_ref)
    assert isinstance(advanced, ClaimLedgerHeadAdvanced), advanced
    snapshot = appointed.resolve_current_for_packet(decision_packet_ref=packet_ref)
    assert isinstance(snapshot, PacketBoundClaimLedgerSnapshot), snapshot
    assert snapshot.head == advanced.new_head
    assert snapshot.head.statement.generation == 1
    assert snapshot.head.statement.predecessor_head_ref == genesis.head.head_ref
    replacement = snapshot.ledger.events[-1]
    assert replacement.action is ClaimLifecycleAction.SUPERSEDED
    assert replacement.claim_id == predecessor.claim_id
    assert replacement.next_claim_ref == successor_ref
    assert replacement.occurred_at == monitor.event.occurred_at
    assert replacement.effective_at == effective_at
    assert replacement.occurred_at < replacement.effective_at
    assert event_ref in replacement.evidence_refs
    assert snapshot.public_export.superseded_claim_ids == [predecessor.claim_id]
    (projected_predecessor,) = snapshot.public_export.claims
    assert projected_predecessor.claim_id == predecessor.claim_id
    assert projected_predecessor.visible is False

    restarted = GovernedPublicRecordOwner(
        store=store, claim_owner=appointed, index_root=configured.index_root, slot=configured.slot
    )
    restarted._synthetic_public_read_root_custody_for_tests = True
    historical = restarted.verify(record_id)
    assert historical == original
    assert historical.dimensions.current_authority == "not_established"
    assert historical.dimensions.status_snapshot_selection == "not_established"
    assert restarted.resolve_custody_binding(record_id) == original_binding
    with pytest.raises(GovernedPublicRecordError) as refusal:
        issue_synthetic(restarted, **decision, issued_at=effective_at)
    assert refusal.value.code == "claim_historical_transition_profile_unsupported"
    (read,) = refusal.value.reads
    assert read.operation == "claim_owner.verify_historical_packet_snapshot"
    assert read.selector == str(snapshot.head.head_ref.artifact_id)
    assert restarted.issued_record_ids() == (record_id,)
