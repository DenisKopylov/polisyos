from __future__ import annotations

import ast
import hashlib
import json
import multiprocessing as mp
import os
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import Field, ValidationError, create_model
from pydantic_core import PydanticSerializationError

from polisyos.core.artifacts import (
    ArtifactID,
    ArtifactRef,
    ArtifactWriteOptions,
    CanonInfo,
    SchemaInfo,
    profile_bound_ref,
)
from polisyos.core.artifacts.store import (
    ArtifactOwnershipError,
    CASManifestInventorySnapshot,
    FileSystemCAS,
)
from polisyos.core.canon import CanonSpec, from_canonical_bytes, to_canonical_bytes
from polisyos.core.contracts.c4_persisted_profiles import (
    C4_PERSISTED_PROFILE_SPECS,
    c4_canonical_bytes,
    c4_canonical_mapping,
    c4_semantic_digest,
)
from polisyos.core.contracts.chronology import CHRONOLOGY_CANON_SPEC
from polisyos.core.contracts.decision_validity import (
    EpochValidityBatchReceipt,
    EpochValidityBatchTarget,
    PersistedEpochValidityBatchEvidence,
)
from polisyos.core.security import tenant_scope
from polisyos.scientist.evidence.claims import head_index as head_index_module
from polisyos.scientist.evidence.claims import lifecycle as claim_lifecycle_module
from polisyos.scientist.evidence.claims import models as claim_models_module
from polisyos.scientist.evidence.claims.audit import (
    _load_append_only_claim_ledger,
    _persist_append_only_claim_ledger,
)
from polisyos.scientist.evidence.claims.export import (
    ClaimExportAudience,
    ClaimLedgerExport,
)
from polisyos.scientist.evidence.claims.head_index import (
    _CLAIM_LEDGER_MUTATION_PERMIT,
    CLAIM_LEDGER_AUTHORITY_PURPOSE,
    ArtifactStoreDecisionPacketRootRepository,
    ClaimBridgePendingStatement,
    ClaimDependencyDenominatorReceipt,
    ClaimDependencyDenominatorResolver,
    ClaimDependencyFieldRegistry,
    ClaimLedgerCurrentHeadProjection,
    ClaimLedgerHeadAdvanceConflict,
    ClaimLedgerHeadAdvanced,
    ClaimLedgerHeadResolutionNonReceipt,
    ClaimLedgerHeadStatement,
    ClaimLedgerIssuanceNonReceipt,
    ClaimLedgerOwnerKey,
    ClaimLedgerOwnerKeyDerivationInput,
    ClaimLedgerPreparationStatement,
    ClaimLedgerRootAssessment,
    ClaimLedgerRootBasisStatement,
    ClaimLedgerRootDenominatorReceipt,
    ClaimLedgerRootIssuanceEvidence,
    ClaimLedgerRootStatement,
    ClaimLedgerRootVerificationReceipt,
    ClaimLifecycleBridgeAdvanced,
    ClaimLifecycleBridgeNonReceipt,
    ClaimLifecycleBridgeResultStatement,
    DecisionPacketRootSnapshot,
    DecisionPacketRootSnapshotStatement,
    FilesystemArtifactStoreClaimRootWalk,
    PacketBoundClaimLedgerSnapshot,
    PersistedClaimLedgerHead,
    PersistedClaimLedgerRoot,
    PreparedClaimLedgerInitialization,
    RepositoryClaimLedgerRootInventory,
    UnappointedClaimLedgerOwner,
    VerifiedClaimLedgerIssuance,
    _LockedClaimLedgerHeadCAS,
    _persist_claim_bridge_pending,
    _persist_profiled_statement,
    _read_exact_artifact,
    _read_profiled_statement,
    _RepositoryClaimLedgerOwner,
    _VerifiedClaimLedgerInitializationPolicy,
    _VerifiedCompletedEpochValidityBatch,
    derive_claim_ledger_owner_scope_ref,
    project_claim_ledger_current_head,
)
from polisyos.scientist.evidence.claims.lifecycle import (
    AppendOnlyClaimLedger,
    ClaimLifecycleAction,
)
from polisyos.scientist.evidence.claims.models import (
    ClaimLedger,
    ClaimPublishability,
    ClaimRecord,
    ClaimSupportStatus,
    ClaimType,
    MethodNeedPrecondition,
)
from polisyos.scientist.methods.search.readiness import DecisionReadiness


def _ref(seed: str, *, kind: str = "scientist.test") -> ArtifactRef:
    return ArtifactRef(
        artifact_id="sha256:" + seed * 64,
        kind=kind,
        media_type="application/octet-stream",
    )


def _persist_successor_head(
    store: FileSystemCAS,
    prior: PersistedClaimLedgerHead,
    *,
    seed: str,
) -> PersistedClaimLedgerHead:
    statement = prior.statement.model_copy(
        update={
            "ledger_artifact_ref": _ref(seed, kind="scientist.claim_ledger_v2"),
            "ledger_raw_cas_hash": "sha256:" + seed * 64,
            "generation": prior.statement.generation + 1,
            "predecessor_head_ref": prior.head_ref,
        }
    )
    head_ref, head_content_hash = _persist_profiled_statement(
        store=store,
        record="claim_ledger_head",
        value=statement,
    )
    return PersistedClaimLedgerHead(
        head_ref=head_ref,
        head_content_hash=head_content_hash,
        statement=statement,
    )


def _advance_worker(
    cas_root: str,
    head_root: str,
    owner_payload: dict[str, object],
    expected_payload: dict[str, object] | None,
    head_payload: dict[str, object],
    barrier: object,
    results: object,
) -> None:
    store = FileSystemCAS(Path(cas_root))
    index = _LockedClaimLedgerHeadCAS(
        store=store,
        root=Path(head_root),
        closure_verifier=lambda _head: None,
    )
    owner_key = ClaimLedgerOwnerKey.model_validate(owner_payload)
    expected = None if expected_payload is None else ArtifactRef.model_validate(expected_payload)
    head = PersistedClaimLedgerHead.model_validate(head_payload)
    barrier.wait()  # type: ignore[attr-defined]
    result = index.advance(
        owner_key=owner_key,
        expected_prior_head_ref=expected,
        new_head=head,
        permit=_CLAIM_LEDGER_MUTATION_PERMIT,
    )
    results.put(result.model_dump(mode="json"))  # type: ignore[attr-defined]


def _kill_advance_worker(
    cas_root: str,
    head_root: str,
    owner_payload: dict[str, object],
    expected_payload: dict[str, object],
    head_payload: dict[str, object],
    boundary: str,
) -> None:
    store = FileSystemCAS(Path(cas_root))
    index = _LockedClaimLedgerHeadCAS(
        store=store,
        root=Path(head_root),
        closure_verifier=lambda _head: None,
    )
    real_write = head_index_module.os.write
    real_fsync = head_index_module.os.fsync
    real_replace = head_index_module.os.replace
    fsync_count = 0

    if boundary == "prewrite":

        def killed_write(fd: int, raw: object) -> int:
            del fd, raw
            os._exit(81)

        head_index_module.os.write = killed_write
    elif boundary in {"post_file_fsync", "post_dir_fsync"}:

        def killed_fsync(fd: int) -> None:
            nonlocal fsync_count
            real_fsync(fd)
            fsync_count += 1
            if (boundary == "post_file_fsync" and fsync_count == 1) or (
                boundary == "post_dir_fsync" and fsync_count == 2
            ):
                os._exit(82 if fsync_count == 1 else 84)

        head_index_module.os.fsync = killed_fsync
    elif boundary == "post_replace":

        def killed_replace(source: object, target: object) -> None:
            real_replace(source, target)
            os._exit(83)

        head_index_module.os.replace = killed_replace
    else:
        os._exit(89)

    index.advance(
        owner_key=ClaimLedgerOwnerKey.model_validate(owner_payload),
        expected_prior_head_ref=ArtifactRef.model_validate(expected_payload),
        new_head=PersistedClaimLedgerHead.model_validate(head_payload),
        permit=_CLAIM_LEDGER_MUTATION_PERMIT,
    )
    real_write(2, b"kill boundary returned unexpectedly\n")
    os._exit(90)


def test_unappointed_owner_fails_closed_without_persisting_authority(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    owner = UnappointedClaimLedgerOwner(store=store)

    preparation = owner.prepare_initial_ledger(
        base_claims_ref=_ref("1", kind="scientist.claim_ledger"),
        source_artifact_refs=(),
    )
    export = owner.export_current(
        owner_key=_owner_key("2"),
        audience=ClaimExportAudience.PUBLIC,
    )

    assert isinstance(preparation, ClaimLedgerIssuanceNonReceipt)
    assert preparation.status == "not_established"
    assert preparation.code == "claim_root_issuance_not_established"
    assert isinstance(export, ClaimLedgerHeadResolutionNonReceipt)
    assert export.status == "not_established"
    assert export.code == "claim_head_absent"
    assert store.iter_artifact_ids() == []


def test_unappointed_candidate_producer_returns_selected_manifest_without_root_authority(
    tmp_path: Path,
) -> None:
    from polisyos.scientist.evidence.claims.ledger import _load_claim_ledger

    store = FileSystemCAS(tmp_path / "cas")
    ledger = _claim_ledger()
    owner = UnappointedClaimLedgerOwner(store=store)

    ref = owner.persist_candidate_ledger(ledger=ledger)
    current = owner.resolve_current(owner_key=_owner_key("8"))

    assert ref.manifest_profile_sha256 is not None
    assert _load_claim_ledger(store, ref) == ledger
    assert isinstance(current, ClaimLedgerHeadResolutionNonReceipt)
    assert current.status == "not_established"


def test_repository_owner_candidate_and_initial_ledger_refs_are_profile_selected(
    packet_bound_owner_case,
) -> None:
    from polisyos.scientist.evidence.claims.ledger import _load_claim_ledger

    store, owner, _, _, _ = packet_bound_owner_case
    ledger = _claim_ledger()

    candidate_ref = owner.persist_candidate_ledger(ledger=ledger)
    preparation = owner.prepare_initial_ledger(
        base_claims_ref=candidate_ref,
        source_artifact_refs=(),
    )

    assert candidate_ref.manifest_profile_sha256 is not None
    assert _load_claim_ledger(store, candidate_ref) == ledger
    assert isinstance(preparation, PreparedClaimLedgerInitialization)
    assert preparation.initial_ledger_ref.manifest_profile_sha256 is not None
    assert _load_append_only_claim_ledger(
        store, preparation.initial_ledger_ref
    ).base_ledger_ref == (candidate_ref)


def test_profiled_helper_calls_use_only_registered_record_literals() -> None:
    source_path = Path(head_index_module.__file__)
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    helper_names = {"_persist_profiled_statement", "_read_profiled_statement"}
    observed: set[str] = set()
    for call in (node for node in ast.walk(tree) if isinstance(node, ast.Call)):
        if not isinstance(call.func, ast.Name) or call.func.id not in helper_names:
            continue
        record = next(
            (keyword.value for keyword in call.keywords if keyword.arg == "record"),
            None,
        )
        assert isinstance(record, ast.Constant) and isinstance(record.value, str)
        observed.add(record.value)

    assert observed
    assert observed <= set(C4_PERSISTED_PROFILE_SPECS)


@pytest.mark.parametrize("repository_owner", [False, True])
def test_owner_event_append_requires_an_explicit_authority(
    tmp_path: Path,
    repository_owner: bool,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    owner = (
        _RepositoryClaimLedgerOwner(
            store=store,
            policy_resolver=head_index_module.NoClaimLedgerInitializationPolicyResolver(),
        )
        if repository_owner
        else UnappointedClaimLedgerOwner(store=store)
    )

    result = owner.append_verified_owner_event(
        owner_key=_owner_key(),
        owner_event_ref=_ref("3", kind="scientist.claims.supersession_owner_event"),
    )

    assert isinstance(result, ClaimLedgerHeadResolutionNonReceipt)
    assert result.status == "not_established"
    assert result.code == "claim_owner_event_authority_unappointed"
    assert store.iter_artifact_ids() == []


def test_unappointed_owner_cannot_invent_a_candidate_root(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    result = UnappointedClaimLedgerOwner(store=store).produce_owner_event_candidate(
        monitor_event_ref=_ref("1"),
        predecessor_claim_id="predecessor",
        successor_claim_ref=_ref("2"),
        effective_at=datetime(2026, 9, 7, tzinfo=UTC),
    )

    assert isinstance(result, ClaimLedgerHeadResolutionNonReceipt)
    assert result.status == "not_established"
    assert result.code == "claim_head_absent"
    assert store.iter_artifact_ids() == []


def test_owner_scope_is_content_bound_to_base_claims_and_purpose() -> None:
    value = ClaimLedgerOwnerKeyDerivationInput(
        base_claims_ref=_ref("3", kind="scientist.claim_ledger"),
        base_claims_content_hash="sha256:" + "3" * 64,
        requested_authority_purpose=CLAIM_LEDGER_AUTHORITY_PURPOSE,
    )

    first = derive_claim_ledger_owner_scope_ref(value)
    assert first == derive_claim_ledger_owner_scope_ref(value)
    assert first != derive_claim_ledger_owner_scope_ref(
        value.model_copy(update={"base_claims_content_hash": "sha256:" + "4" * 64})
    )
    assert first != derive_claim_ledger_owner_scope_ref(
        value.model_copy(update={"requested_authority_purpose": "claim-review-only"})
    )


def test_owner_scope_rejects_a_caller_supplied_scope() -> None:
    value = ClaimLedgerOwnerKeyDerivationInput(
        base_claims_ref=_ref("5", kind="scientist.claim_ledger"),
        base_claims_content_hash="sha256:" + "5" * 64,
        requested_authority_purpose=CLAIM_LEDGER_AUTHORITY_PURPOSE,
    )
    expected = derive_claim_ledger_owner_scope_ref(value)

    with pytest.raises(ValueError, match="claim_owner_scope_mismatch"):
        ClaimLedgerOwnerKey.model_validate(
            {
                "scope_ref": "sha256:" + "6" * 64,
                "claim_owner_ref": "fixture-owner",
                "authority_purpose": CLAIM_LEDGER_AUTHORITY_PURPOSE,
                "derivation_input": value.model_dump(mode="json"),
            }
        )

    owner_key = ClaimLedgerOwnerKey(
        scope_ref=expected,
        claim_owner_ref="fixture-owner",
        authority_purpose=CLAIM_LEDGER_AUTHORITY_PURPOSE,
        derivation_input=value,
    )
    assert owner_key.scope_ref == expected

    with pytest.raises(ValueError, match="claim_owner_derivation_missing"):
        ClaimLedgerOwnerKey(
            scope_ref=expected,
            claim_owner_ref="fixture-owner",
            authority_purpose=CLAIM_LEDGER_AUTHORITY_PURPOSE,
        )


def _owner_key(seed: str = "7") -> ClaimLedgerOwnerKey:
    derivation = ClaimLedgerOwnerKeyDerivationInput(
        base_claims_ref=_ref(seed, kind="scientist.claim_ledger"),
        base_claims_content_hash="sha256:" + seed * 64,
        requested_authority_purpose=CLAIM_LEDGER_AUTHORITY_PURPOSE,
    )
    return ClaimLedgerOwnerKey(
        scope_ref=derive_claim_ledger_owner_scope_ref(derivation),
        claim_owner_ref="fixture-owner",
        authority_purpose=CLAIM_LEDGER_AUTHORITY_PURPOSE,
        derivation_input=derivation,
    )


def test_preparation_statement_has_no_wrapper_self_reference() -> None:
    statement = ClaimLedgerPreparationStatement(
        owner_key=_owner_key(),
        base_claims_ref=_ref("7", kind="scientist.claim_ledger"),
        base_claims_content_hash="sha256:" + "7" * 64,
        source_artifact_refs=(_ref("8"),),
        source_artifact_content_hashes=("sha256:" + "8" * 64,),
        initialization_policy_ref=_ref("9", kind="scientist.claims.initialization_policy"),
        initialization_policy_content_hash="sha256:" + "9" * 64,
        initialization_policy_verifier_provenance_ref=_ref(
            "a", kind="scientist.claims.policy_verifier"
        ),
        initial_ledger_ref=_ref("b", kind="scientist.claim_ledger_v2"),
        initial_ledger_content_hash="sha256:" + "b" * 64,
    )
    mapping = c4_canonical_mapping("claim_ledger_preparation", statement)

    assert set(mapping) == set(ClaimLedgerPreparationStatement.model_fields)
    assert "preparation_ref" not in mapping
    with pytest.raises(ValueError, match="c4_persisted_profile_field_mismatch"):
        c4_canonical_mapping(
            "claim_ledger_preparation",
            {**statement.model_dump(mode="json"), "preparation_ref": _ref("c")},
        )

    prepared = PreparedClaimLedgerInitialization(
        preparation_ref=_ref("d", kind="scientist.claims.ledger_preparation"),
        preparation_content_hash="sha256:" + "d" * 64,
        owner_key=statement.owner_key,
        initial_ledger_ref=statement.initial_ledger_ref,
        initial_ledger_content_hash=statement.initial_ledger_content_hash,
    )
    assert prepared.preparation_ref not in statement.source_artifact_refs

    with pytest.raises(ValueError, match="claim_preparation_owner_derivation_mismatch"):
        ClaimLedgerPreparationStatement(
            **statement.model_dump(
                mode="python",
                exclude={"base_claims_content_hash"},
            ),
            base_claims_content_hash="sha256:" + "f" * 64,
        )


def test_head_statement_enforces_genesis_and_entry_predecessor_shape() -> None:
    common = {
        "root_identity": "sha256:" + "1" * 64,
        "root_receipt_ref": _ref("2", kind="scientist.claims.ledger_root"),
        "root_receipt_content_hash": "sha256:" + "2" * 64,
        "owner_key": _owner_key("3"),
        "ledger_artifact_ref": _ref("4", kind="scientist.claim_ledger_v2"),
        "ledger_raw_cas_hash": "sha256:" + "4" * 64,
        "bridge_result_refs": (),
        "issuance_verifier_receipt_ref": _ref(
            "5", kind="scientist.claims.ledger_root_verification"
        ),
        "issuance_verifier_receipt_content_hash": "sha256:" + "5" * 64,
    }
    genesis = ClaimLedgerHeadStatement(generation=0, predecessor_head_ref=None, **common)
    entry = ClaimLedgerHeadStatement(
        generation=1,
        predecessor_head_ref=_ref("6", kind="scientist.claims.ledger_head"),
        **common,
    )

    assert genesis.predecessor_head_ref is None
    assert entry.generation == 1
    with pytest.raises(ValueError, match="claim_head_genesis_has_predecessor"):
        ClaimLedgerHeadStatement(
            generation=0,
            predecessor_head_ref=_ref("6", kind="scientist.claims.ledger_head"),
            **common,
        )

    with pytest.raises(ValueError, match="claim_head_entry_predecessor_missing"):
        ClaimLedgerHeadStatement(generation=1, predecessor_head_ref=None, **common)

    with pytest.raises(ValueError, match="claim_root_identity_basis_mismatch"):
        ClaimLedgerRootStatement(
            root_identity="sha256:" + "1" * 64,
            basis_ref=_ref("2", kind="scientist.claims.ledger_root_basis"),
            basis_content_hash="sha256:" + "2" * 64,
            issuance_evidence_ref=_ref("3", kind="scientist.claims.root_issuance_evidence"),
            issuance_evidence_content_hash="sha256:" + "3" * 64,
            issuance_verifier_provenance_ref=_ref("4", kind="scientist.claims.issuance_verifier"),
        )


def test_current_head_projection_is_derived_from_exact_head_and_owner_export(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    head = _persisted_head(store, owner_key=_owner_key("4"), seed="5")
    export = ClaimLedgerExport(
        run_id="run-current-head-projection",
        audience=ClaimExportAudience.PUBLIC,
        lifecycle_status="available",
        metadata={
            "claim_bridge_pending": False,
            "claim_currentness": "current",
            "completed_batch_denominator_established": True,
            "pending_receipt_refs": [],
            "pending_batch_receipt_refs": [],
            "pending_affected_claim_ids": [],
            "pending_mapping_unresolved": False,
            "lifecycle_limitation_by_claim": {},
        },
    )

    projection = project_claim_ledger_current_head(head=head, claim_export=export)

    assert isinstance(projection, ClaimLedgerCurrentHeadProjection)
    assert projection.head_ref == head.head_ref
    assert projection.ledger_artifact_ref == head.statement.ledger_artifact_ref
    assert projection.claim_currentness == "current"
    assert projection.predicate_class == "independently_reconciled"

    inconsistent = export.model_copy(
        update={
            "metadata": {
                **export.metadata,
                "completed_batch_denominator_established": False,
            }
        }
    )
    with pytest.raises(ValueError, match="claim_owner_pending_projection_invalid"):
        project_claim_ledger_current_head(head=head, claim_export=inconsistent)


def _persisted_head(
    store: FileSystemCAS,
    *,
    owner_key: ClaimLedgerOwnerKey,
    seed: str,
    generation: int = 0,
    predecessor: ArtifactRef | None = None,
) -> PersistedClaimLedgerHead:
    statement = ClaimLedgerHeadStatement(
        root_identity="sha256:" + seed * 64,
        root_receipt_ref=_ref(seed, kind="scientist.claims.ledger_root"),
        root_receipt_content_hash="sha256:" + seed * 64,
        owner_key=owner_key,
        ledger_artifact_ref=_ref(seed, kind="scientist.claim_ledger_v2"),
        ledger_raw_cas_hash="sha256:" + seed * 64,
        generation=generation,
        predecessor_head_ref=predecessor,
        bridge_result_refs=(),
        issuance_verifier_receipt_ref=_ref(seed, kind="scientist.claims.ledger_root_verification"),
        issuance_verifier_receipt_content_hash="sha256:" + seed * 64,
    )
    head_ref, head_content_hash = _persist_profiled_statement(
        store=store,
        record="claim_ledger_head",
        value=statement,
    )
    return PersistedClaimLedgerHead(
        head_ref=head_ref,
        head_content_hash=head_content_hash,
        statement=statement,
    )


def test_corrupt_pointer_cannot_be_laundered_into_genesis(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    owner_key = _owner_key("c")
    head = _persisted_head(store, owner_key=owner_key, seed="d")
    index = _LockedClaimLedgerHeadCAS(
        store=store,
        root=tmp_path / "heads",
        closure_verifier=lambda _head: None,
    )
    pointer = index._pointer_path(owner_key)
    pointer.parent.mkdir(parents=True)
    corrupt = b'{"head_ref":"not-an-artifact-ref"}'
    pointer.write_bytes(corrupt)

    result = index.advance(
        owner_key=owner_key,
        expected_prior_head_ref=None,
        new_head=head,
        permit=_CLAIM_LEDGER_MUTATION_PERMIT,
    )

    assert isinstance(result, ClaimLedgerHeadResolutionNonReceipt)
    assert result.code == "claim_head_content_mismatch"
    assert pointer.read_bytes() == corrupt


def test_unpersisted_head_cannot_poison_the_current_pointer(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    owner_key = _owner_key("d")
    statement = _persisted_head(store, owner_key=owner_key, seed="e").statement
    missing = PersistedClaimLedgerHead(
        head_ref=_ref("f", kind="scientist.claims.ledger_head"),
        head_content_hash=c4_semantic_digest("claim_ledger_head", statement),
        statement=statement,
    )
    index = _LockedClaimLedgerHeadCAS(
        store=store,
        root=tmp_path / "heads",
        closure_verifier=lambda _head: None,
    )

    result = index.advance(
        owner_key=owner_key,
        expected_prior_head_ref=None,
        new_head=missing,
        permit=_CLAIM_LEDGER_MUTATION_PERMIT,
    )

    assert isinstance(result, ClaimLedgerHeadResolutionNonReceipt)
    assert result.code == "claim_head_content_mismatch"
    assert not index._pointer_path(owner_key).exists()


def test_closure_nonreceipt_blocks_pointer_and_preserves_typed_reason(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    owner_key = _owner_key("7")
    head = _persisted_head(store, owner_key=owner_key, seed="8")
    expected = ClaimLedgerHeadResolutionNonReceipt(
        status="rejected",
        code="claim_head_issuance_unverified",
    )
    index = _LockedClaimLedgerHeadCAS(
        store=store,
        root=tmp_path / "heads",
        closure_verifier=lambda _head: expected,
    )

    result = index.advance(
        owner_key=owner_key,
        expected_prior_head_ref=None,
        new_head=head,
        permit=_CLAIM_LEDGER_MUTATION_PERMIT,
    )

    assert result == expected
    assert not index._pointer_path(owner_key).exists()


def test_persisted_head_rejects_a_caller_supplied_statement_hash(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    owner_key = _owner_key("9")
    persisted = _persisted_head(store, owner_key=owner_key, seed="a")

    with pytest.raises(ValueError, match="claim_persisted_head_content_hash_mismatch"):
        persisted.model_copy(
            update={"head_content_hash": "sha256:" + "b" * 64},
        ).__class__.model_validate(
            {
                **persisted.model_dump(mode="python"),
                "head_content_hash": "sha256:" + "b" * 64,
            }
        )


def test_root_denominator_rejects_an_arbitrary_self_hash() -> None:
    assessment = ClaimLedgerRootAssessment(
        decision_packet_ref=None,
        ledger_artifact_ref=_ref("1", kind="scientist.claim_ledger_v2"),
        ledger_raw_cas_hash="sha256:" + "1" * 64,
        root_identity=None,
        root_receipt_ref=None,
        root_receipt_content_hash=None,
        root_issuance_evidence_ref=None,
        owner_key=None,
        disposition="not_established",
        failure_code="claim_root_pending_issuance",
    )
    draft = {
        "owner_snapshot_ref": _ref("2", kind="scientist.claims.decision_packet_root_snapshot"),
        "owner_snapshot_content_hash": "sha256:" + "2" * 64,
        "independent_walk_content_hash": "sha256:" + "3" * 64,
        "owner_snapshot_row_count": 1,
        "independent_walk_row_count": 1,
        "declared_root_count": 1,
        "assessments": (assessment,),
        "denominator_hash": "sha256:" + "4" * 64,
        "predicate_class": "independently_reconciled",
    }

    with pytest.raises(ValueError, match="claim_root_denominator_hash_mismatch"):
        ClaimLedgerRootDenominatorReceipt.model_validate(draft)


def test_idempotent_retry_with_wrong_predecessor_is_a_conflict(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    owner_key = _owner_key("e")
    head = _persisted_head(store, owner_key=owner_key, seed="f")
    index = _LockedClaimLedgerHeadCAS(
        store=store,
        root=tmp_path / "heads",
        closure_verifier=lambda _head: None,
    )
    first = index.advance(
        owner_key=owner_key,
        expected_prior_head_ref=None,
        new_head=head,
        permit=_CLAIM_LEDGER_MUTATION_PERMIT,
    )
    assert isinstance(first, ClaimLedgerHeadAdvanced)

    retried = index.advance(
        owner_key=owner_key,
        expected_prior_head_ref=_ref("1", kind="scientist.claims.ledger_head"),
        new_head=head,
        permit=_CLAIM_LEDGER_MUTATION_PERMIT,
    )

    assert retried.result_kind == "conflict"
    assert retried.observed_head_ref == head.head_ref


def test_concurrent_initial_head_creation_accepts_only_identical_bytes(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    owner_key = _owner_key("2")
    identical = _persisted_head(store, owner_key=owner_key, seed="3")
    context = mp.get_context("fork")

    identical_results = context.Queue()
    identical_barrier = context.Barrier(2)
    identical_processes = [
        context.Process(
            target=_advance_worker,
            args=(
                str(store.root),
                str(tmp_path / "heads-identical"),
                owner_key.model_dump(mode="json"),
                None,
                identical.model_dump(mode="json"),
                identical_barrier,
                identical_results,
            ),
        )
        for _ in range(2)
    ]
    for process in identical_processes:
        process.start()
    for process in identical_processes:
        process.join(20)
        assert process.exitcode == 0
    identical_payloads = [identical_results.get(timeout=2) for _ in range(2)]
    assert {row["result_kind"] for row in identical_payloads} == {"advanced"}
    assert {row["new_head"]["head_ref"]["artifact_id"] for row in identical_payloads} == {
        str(identical.head_ref.artifact_id)
    }

    distinct_heads = (
        _persisted_head(store, owner_key=owner_key, seed="4"),
        _persisted_head(store, owner_key=owner_key, seed="5"),
    )
    distinct_results = context.Queue()
    distinct_barrier = context.Barrier(2)
    distinct_processes = [
        context.Process(
            target=_advance_worker,
            args=(
                str(store.root),
                str(tmp_path / "heads-distinct"),
                owner_key.model_dump(mode="json"),
                None,
                head.model_dump(mode="json"),
                distinct_barrier,
                distinct_results,
            ),
        )
        for head in distinct_heads
    ]
    for process in distinct_processes:
        process.start()
    for process in distinct_processes:
        process.join(20)
        assert process.exitcode == 0
    distinct_payloads = [distinct_results.get(timeout=2) for _ in range(2)]
    assert sorted(row["result_kind"] for row in distinct_payloads) == [
        "advanced",
        "conflict",
    ]
    resolved = _LockedClaimLedgerHeadCAS(
        store=store,
        root=tmp_path / "heads-distinct",
        closure_verifier=lambda _head: None,
    ).resolve(owner_key=owner_key)
    assert isinstance(resolved, PersistedClaimLedgerHead)
    assert resolved.head_ref in tuple(head.head_ref for head in distinct_heads)


def test_two_distinct_process_advances_from_one_predecessor_yield_one_conflict(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    owner_key = _owner_key("6")
    initial = _persisted_head(store, owner_key=owner_key, seed="7")
    head_root = tmp_path / "heads"
    index = _LockedClaimLedgerHeadCAS(
        store=store,
        root=head_root,
        closure_verifier=lambda _head: None,
    )
    assert (
        index.advance(
            owner_key=owner_key,
            expected_prior_head_ref=None,
            new_head=initial,
            permit=_CLAIM_LEDGER_MUTATION_PERMIT,
        ).result_kind
        == "advanced"
    )
    candidates = (
        _persist_successor_head(store, initial, seed="8"),
        _persist_successor_head(store, initial, seed="9"),
    )
    context = mp.get_context("fork")
    results = context.Queue()
    barrier = context.Barrier(2)
    processes = [
        context.Process(
            target=_advance_worker,
            args=(
                str(store.root),
                str(head_root),
                owner_key.model_dump(mode="json"),
                initial.head_ref.model_dump(mode="json"),
                candidate.model_dump(mode="json"),
                barrier,
                results,
            ),
        )
        for candidate in candidates
    ]
    for process in processes:
        process.start()
    for process in processes:
        process.join(20)
        assert process.exitcode == 0
    payloads = [results.get(timeout=2) for _ in range(2)]
    assert sorted(row["result_kind"] for row in payloads) == ["advanced", "conflict"]
    winner = next(row for row in payloads if row["result_kind"] == "advanced")
    conflict = next(row for row in payloads if row["result_kind"] == "conflict")
    assert conflict["expected_head_ref"] == initial.head_ref.model_dump(mode="json")
    assert conflict["observed_head_ref"] == winner["new_head"]["head_ref"]
    resolved = index.resolve(owner_key=owner_key)
    assert isinstance(resolved, PersistedClaimLedgerHead)
    assert resolved.head_ref.model_dump(mode="json") == winner["new_head"]["head_ref"]


@pytest.mark.parametrize(
    "boundary",
    ["prewrite", "post_file_fsync", "post_replace", "post_dir_fsync"],
)
def test_kill_at_each_pointer_durability_boundary_recovers_one_complete_head(
    tmp_path: Path,
    boundary: str,
) -> None:
    store = FileSystemCAS(tmp_path / f"cas-{boundary}")
    owner_key = _owner_key("a")
    initial = _persisted_head(store, owner_key=owner_key, seed="b")
    successor = _persist_successor_head(store, initial, seed="c")
    head_root = tmp_path / f"heads-{boundary}"
    index = _LockedClaimLedgerHeadCAS(
        store=store,
        root=head_root,
        closure_verifier=lambda _head: None,
    )
    assert (
        index.advance(
            owner_key=owner_key,
            expected_prior_head_ref=None,
            new_head=initial,
            permit=_CLAIM_LEDGER_MUTATION_PERMIT,
        ).result_kind
        == "advanced"
    )
    context = mp.get_context("fork")
    process = context.Process(
        target=_kill_advance_worker,
        args=(
            str(store.root),
            str(head_root),
            owner_key.model_dump(mode="json"),
            initial.head_ref.model_dump(mode="json"),
            successor.model_dump(mode="json"),
            boundary,
        ),
    )

    process.start()
    process.join(20)

    assert process.exitcode in {81, 82, 83, 84}
    resolved = index.resolve(owner_key=owner_key)
    assert isinstance(resolved, PersistedClaimLedgerHead)
    assert resolved in (initial, successor)
    retry = index.advance(
        owner_key=owner_key,
        expected_prior_head_ref=(
            initial.head_ref if resolved == initial else successor.statement.predecessor_head_ref
        ),
        new_head=successor,
        permit=_CLAIM_LEDGER_MUTATION_PERMIT,
    )
    assert retry.result_kind == "advanced"
    assert index.resolve(owner_key=owner_key) == successor


def test_head_statement_round_trips_without_prefilled_self_ref(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    persisted = _persisted_head(store, owner_key=_owner_key("d"), seed="e")

    raw_mapping = from_canonical_bytes(store.get_bytes(persisted.head_ref.artifact_id))
    assert isinstance(raw_mapping, dict)
    assert set(raw_mapping) == set(ClaimLedgerHeadStatement.model_fields)
    assert "head_ref" not in raw_mapping
    assert "head_content_hash" not in raw_mapping
    assert (
        _read_profiled_statement(
            store=store,
            record="claim_ledger_head",
            ref=persisted.head_ref,
            model=ClaimLedgerHeadStatement,
        )
        == persisted.statement
    )
    assert c4_semantic_digest("claim_ledger_head", persisted.statement) == (
        persisted.head_content_hash
    )
    with pytest.raises(ValueError, match="c4_persisted_profile_field_mismatch"):
        c4_canonical_mapping(
            "claim_ledger_head",
            {
                **persisted.statement.model_dump(mode="json"),
                "head_ref": persisted.head_ref.model_dump(mode="json"),
            },
        )


def test_head_digest_uses_the_stored_root_receipt_artifact_id(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    statement = _persisted_head(store, owner_key=_owner_key("d"), seed="e").statement
    root_ref = statement.root_receipt_ref.model_copy(
        update={"manifest_profile_sha256": "sha256:" + "6" * 64}
    )
    statement = statement.model_copy(update={"root_receipt_ref": root_ref})
    persisted_ref, expected_hash = _persist_profiled_statement(
        store=store,
        record="claim_ledger_head",
        value=statement,
    )
    expected_bytes = store.get_bytes(persisted_ref)
    displays: list[str] = []

    class DisplayId(ArtifactID):
        def __str__(self) -> str:
            displays.append("display")
            return "sha256:" + "f" * 64

    selected_ref = root_ref.model_copy(
        update={"artifact_id": DisplayId.model_construct(root_ref.artifact_id.root)}
    )
    selected = statement.model_copy(update={"root_receipt_ref": selected_ref})
    assert c4_canonical_bytes("claim_ledger_head", selected) == expected_bytes
    assert c4_semantic_digest("claim_ledger_head", selected) == expected_hash
    assert displays == []

    corrupted_ref = root_ref.model_copy(
        update={"artifact_id": DisplayId.model_construct("invalid id")}
    )
    corrupted = statement.model_copy(update={"root_receipt_ref": corrupted_ref})
    with pytest.raises(PydanticSerializationError, match="ArtifactID"):
        c4_semantic_digest("claim_ledger_head", corrupted)
    assert displays == []


def test_mutated_head_statement_under_old_pointer_fails(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    owner_key = _owner_key("f")
    head = _persisted_head(store, owner_key=owner_key, seed="1")
    index = _LockedClaimLedgerHeadCAS(
        store=store,
        root=tmp_path / "heads",
        closure_verifier=lambda _head: None,
    )
    assert (
        index.advance(
            owner_key=owner_key,
            expected_prior_head_ref=None,
            new_head=head,
            permit=_CLAIM_LEDGER_MUTATION_PERMIT,
        ).result_kind
        == "advanced"
    )
    pointer_raw = index._pointer_path(owner_key).read_bytes()
    blob_path, _ = store._paths(head.head_ref.artifact_id)
    blob_path.write_bytes(blob_path.read_bytes() + b" ")

    resolved = index.resolve(owner_key=owner_key)

    assert isinstance(resolved, ClaimLedgerHeadResolutionNonReceipt)
    assert resolved.code == "claim_head_content_mismatch"
    assert index._pointer_path(owner_key).read_bytes() == pointer_raw


@pytest.mark.parametrize(
    ("field_name", "replacement"),
    [
        ("root_identity", "sha256:" + "2" * 64),
        ("root_receipt_ref", _ref("2", kind="scientist.claims.ledger_root")),
        ("root_receipt_content_hash", "sha256:" + "2" * 64),
        (
            "issuance_verifier_receipt_ref",
            _ref("2", kind="scientist.claims.ledger_root_verification"),
        ),
        ("issuance_verifier_receipt_content_hash", "sha256:" + "2" * 64),
    ],
)
def test_head_advance_cannot_change_root_identity_or_issuance_verifier(
    tmp_path: Path,
    field_name: str,
    replacement: object,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    owner_key = _owner_key("3")
    initial = _persisted_head(store, owner_key=owner_key, seed="4")
    index = _LockedClaimLedgerHeadCAS(
        store=store,
        root=tmp_path / "heads",
        closure_verifier=lambda _head: None,
    )
    assert (
        index.advance(
            owner_key=owner_key,
            expected_prior_head_ref=None,
            new_head=initial,
            permit=_CLAIM_LEDGER_MUTATION_PERMIT,
        ).result_kind
        == "advanced"
    )
    candidate = _persist_successor_head(store, initial, seed="5")
    changed_statement = candidate.statement.model_copy(update={field_name: replacement})
    changed_ref, changed_hash = _persist_profiled_statement(
        store=store,
        record="claim_ledger_head",
        value=changed_statement,
    )

    rejected = index.advance(
        owner_key=owner_key,
        expected_prior_head_ref=initial.head_ref,
        new_head=PersistedClaimLedgerHead(
            head_ref=changed_ref,
            head_content_hash=changed_hash,
            statement=changed_statement,
        ),
        permit=_CLAIM_LEDGER_MUTATION_PERMIT,
    )

    assert isinstance(rejected, ClaimLedgerHeadResolutionNonReceipt)
    assert rejected.code == "claim_head_content_mismatch"
    assert index.resolve(owner_key=owner_key) == initial


def test_unreferenced_head_blob_is_not_current_without_pointer_advance(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    owner_key = _owner_key("6")
    initial = _persisted_head(store, owner_key=owner_key, seed="7")
    index = _LockedClaimLedgerHeadCAS(
        store=store,
        root=tmp_path / "heads",
        closure_verifier=lambda _head: None,
    )
    assert (
        index.advance(
            owner_key=owner_key,
            expected_prior_head_ref=None,
            new_head=initial,
            permit=_CLAIM_LEDGER_MUTATION_PERMIT,
        ).result_kind
        == "advanced"
    )

    orphan_candidate = _persist_successor_head(store, initial, seed="8")

    assert store.verify(orphan_candidate.head_ref.artifact_id).ok
    assert index.resolve(owner_key=owner_key) == initial


def test_pending_mapping_rejects_every_inverse_combination() -> None:
    common = {
        "batch_receipt_ref": _ref("1", kind="scientist.decision_validity.epoch_batch_receipt"),
        "batch_receipt_content_hash": "sha256:" + "1" * 64,
        "decision_packet_ref": _ref("2", kind="scientist.decision_packet"),
        "decision_packet_content_hash": "sha256:" + "2" * 64,
        "requested_query_context_ref": "sha256:" + "3" * 64,
        "target_mapping_ref": _ref("4", kind="scientist.claims.dependency_denominator"),
        "target_mapping_content_hash": "sha256:" + "4" * 64,
        "expected_head_ref": None,
    }
    resolved = ClaimBridgePendingStatement(
        ordered_affected_claim_ids=("claim-a",),
        mapping_status="resolved",
        limitation_code=None,
        **common,
    )
    unresolved = ClaimBridgePendingStatement(
        ordered_affected_claim_ids=(),
        mapping_status="unresolved",
        limitation_code="claim_target_denominator_unresolved",
        **common,
    )
    assert resolved.mapping_status == "resolved"
    assert unresolved.mapping_status == "unresolved"

    with pytest.raises(ValueError, match="claim_pending_resolved_limitation_present"):
        ClaimBridgePendingStatement(
            ordered_affected_claim_ids=("claim-a",),
            mapping_status="resolved",
            limitation_code="claim_target_denominator_unresolved",
            **common,
        )
    with pytest.raises(ValueError, match="claim_pending_unresolved_limitation_missing"):
        ClaimBridgePendingStatement(
            ordered_affected_claim_ids=(),
            mapping_status="unresolved",
            limitation_code=None,
            **common,
        )
    with pytest.raises(ValueError, match="claim_pending_unresolved_has_targets"):
        ClaimBridgePendingStatement(
            ordered_affected_claim_ids=("claim-a",),
            mapping_status="unresolved",
            limitation_code="claim_target_denominator_unresolved",
            **common,
        )


def test_dependency_registry_is_bijective_with_claim_record_schema() -> None:
    registry = ClaimDependencyFieldRegistry.from_path(
        Path("architecture/policy_design_case/layer3_gy_claim_dependency_field_registry.json")
    )

    assert registry.declared_paths == registry.derive_model_paths()
    assert len(registry.declared_paths) == 15


def test_dependency_denominator_maps_real_fields_and_missing_row_fails_closed(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    evidence_ref = store.put_bytes(
        b"epoch dependency",
        ArtifactWriteOptions(
            kind="fixture.epoch-dependency",
            media_type="application/octet-stream",
        ),
    )
    ledger = ClaimLedger(
        run_id="run-dependency-denominator",
        claims=[
            ClaimRecord(
                claim_id="claim-affected",
                run_id="run-dependency-denominator",
                claim_type=ClaimType.FACTUAL,
                text="This claim depends on the transitioned epoch member.",
                support_status=ClaimSupportStatus.SUPPORTED,
                publishability=ClaimPublishability.INTERNAL_ONLY,
                readiness_level=DecisionReadiness.RESEARCH_ARTIFACT,
                evidence_refs=[evidence_ref],
            )
        ],
    )
    owner = UnappointedClaimLedgerOwner(store=store)
    ledger_ref = owner.persist_candidate_ledger(ledger=ledger)
    registry_path = Path(
        "architecture/policy_design_case/layer3_gy_claim_dependency_field_registry.json"
    )
    resolved = ClaimDependencyDenominatorResolver(
        store=store,
        registry_path=registry_path,
    ).resolve(
        ledger_artifact_ref=ledger_ref,
        batch_dependency_denominator_ref="sha256:" + "2" * 64,
        requested_dependency_keys=(str(evidence_ref.artifact_id),),
    )

    assert isinstance(resolved, tuple)
    receipt, receipt_ref, receipt_content_hash = resolved
    assert isinstance(receipt, ClaimDependencyDenominatorReceipt)
    assert receipt.ordered_affected_claim_ids == ("claim-affected",)
    assert receipt.declared_path_count == 15
    assert receipt.observed_path_count == 15
    assert receipt_ref.kind == "scientist.claims.dependency_denominator"
    assert receipt_content_hash == c4_semantic_digest("claim_dependency_denominator", receipt)

    incomplete_payload = json.loads(registry_path.read_text(encoding="utf-8"))
    incomplete_payload["fields"] = [
        row
        for row in incomplete_payload["fields"]
        if row["field_path"] != "evidence_refs[].artifact_id"
    ]
    incomplete_registry = tmp_path / "incomplete-registry.json"
    incomplete_registry.write_text(json.dumps(incomplete_payload), encoding="utf-8")
    rejected = ClaimDependencyDenominatorResolver(
        store=store,
        registry_path=incomplete_registry,
    ).resolve(
        ledger_artifact_ref=ledger_ref,
        batch_dependency_denominator_ref="sha256:" + "2" * 64,
        requested_dependency_keys=(str(evidence_ref.artifact_id),),
    )

    assert rejected.result_kind == "non_receipt"
    assert rejected.code == "claim_target_denominator_unresolved"


def _all_dependency_paths_claim() -> tuple[ClaimRecord, dict[str, str]]:
    values = {
        "alternative_refs[]": "dep-alternative",
        "authority_profile_refs[]": "dep-authority-profile",
        "baseline_refs[]": "dep-baseline",
        "comparison_refs[]": "dep-comparison",
        "concept_spine_refs[]": "dep-concept-spine",
        "counterevidence_refs[].artifact_id": str(_ref("1").artifact_id),
        "evidence_refs[].artifact_id": str(_ref("2").artifact_id),
        "facet_refs[]": "dep-facet",
        "method_need_preconditions[].facet_refs[]": "dep-method-facet",
        "method_need_preconditions[].obligation_refs[]": "dep-method-obligation",
        "obligation_refs[]": "dep-obligation",
        "provenance_ref.artifact_id": str(_ref("3").artifact_id),
        "reviewer_refs[].artifact_id": str(_ref("4").artifact_id),
        "source_attribution[]": "dep-source-attribution",
        "uncertainty_profile_ref.artifact_id": str(_ref("5").artifact_id),
    }
    claim = ClaimRecord(
        claim_id="claim-all-dependency-paths",
        run_id="run-all-dependency-paths",
        claim_type=ClaimType.FACTUAL,
        text="Every registered dependency path participates in owner mapping.",
        support_status=ClaimSupportStatus.CONTESTED,
        publishability=ClaimPublishability.INTERNAL_ONLY,
        readiness_level=DecisionReadiness.RESEARCH_ARTIFACT,
        alternative_refs=[values["alternative_refs[]"]],
        authority_profile_refs=[values["authority_profile_refs[]"]],
        baseline_refs=[values["baseline_refs[]"]],
        comparison_refs=[values["comparison_refs[]"]],
        concept_spine_refs=[values["concept_spine_refs[]"]],
        counterevidence_refs=[_ref("1")],
        evidence_refs=[_ref("2")],
        facet_refs=[values["facet_refs[]"]],
        method_need_preconditions=[
            MethodNeedPrecondition(
                precondition_id="method-precondition-all-paths",
                claim_id="claim-all-dependency-paths",
                claim_type=ClaimType.FACTUAL,
                method_need="recompute every registered path",
                reason="The denominator must remain data-owned.",
                facet_refs=[values["method_need_preconditions[].facet_refs[]"]],
                obligation_refs=[values["method_need_preconditions[].obligation_refs[]"]],
            )
        ],
        obligation_refs=[values["obligation_refs[]"]],
        provenance_ref=_ref("3"),
        reviewer_refs=[_ref("4")],
        source_attribution=[values["source_attribution[]"]],
        uncertainty_profile_ref=_ref("5"),
    )
    return claim, values


def _claim_without_dependency_path(claim: ClaimRecord, field_path: str) -> ClaimRecord:
    if field_path.startswith("method_need_preconditions[]."):
        nested_field = field_path.removeprefix("method_need_preconditions[].").removesuffix("[]")
        return claim.model_copy(
            update={
                "method_need_preconditions": [
                    item.model_copy(update={nested_field: []})
                    for item in claim.method_need_preconditions
                ]
            }
        )
    direct_field = field_path.split(".", maxsplit=1)[0].removesuffix("[]")
    current = getattr(claim, direct_field)
    return claim.model_copy(update={direct_field: [] if isinstance(current, list) else None})


def test_dependency_denominator_uses_the_stored_artifact_id() -> None:
    claim, declared = _all_dependency_paths_claim()
    field_path = "evidence_refs[].artifact_id"
    wire = declared[field_path]
    observed: list[str] = []

    class DisplayId(ArtifactID):
        def __str__(self) -> str:
            observed.append("display")
            return "sha256:" + "f" * 64

    def dependencies(artifact_id: ArtifactID) -> tuple[str, ...]:
        ref = claim.evidence_refs[0].model_copy(update={"artifact_id": artifact_id})
        selected = claim.model_copy(update={"evidence_refs": [ref]})
        return head_index_module._extract_dependency_values(
            selected, field_path, value_kind="artifact_id"
        )

    assert dependencies(DisplayId.model_construct(wire)) == (wire,)
    with pytest.raises(ValidationError):
        dependencies(DisplayId.model_construct("invalid id"))
    assert observed == []


def test_every_registered_claim_dependency_path_participates_in_denominator(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    claim, values = _all_dependency_paths_claim()
    ledger_ref = _persist_append_only_claim_ledger(
        store,
        AppendOnlyClaimLedger(
            run_id=claim.run_id,
            current_claims=[claim],
        ),
    )
    registry_path = Path(
        "architecture/policy_design_case/layer3_gy_claim_dependency_field_registry.json"
    )
    registry = ClaimDependencyFieldRegistry.from_path(registry_path)
    assert set(values) == set(registry.declared_paths)

    resolved = ClaimDependencyDenominatorResolver(
        store=store,
        registry_path=registry_path,
    ).resolve(
        ledger_artifact_ref=ledger_ref,
        batch_dependency_denominator_ref="sha256:" + "6" * 64,
        requested_dependency_keys=tuple(values[path] for path in registry.declared_paths),
    )

    assert isinstance(resolved, tuple)
    receipt, _, _ = resolved
    assert receipt.declared_path_count == receipt.observed_path_count == 15
    rows = {row.field_path: row for row in receipt.ordered_dependency_rows}
    assert tuple(rows) == registry.declared_paths
    assert receipt.ordered_affected_claim_ids == (claim.claim_id,)
    for field_path, dependency in values.items():
        assert rows[field_path].ordered_dependency_refs == (dependency,)
        assert rows[field_path].ordered_claim_ids == (claim.claim_id,)
        assert [
            (
                association.dependency_ref,
                association.ordered_claim_ids,
            )
            for association in rows[field_path].ordered_dependency_claim_associations
        ] == [(dependency, (claim.claim_id,))]

    requested = tuple(values[path] for path in registry.declared_paths)
    for missing_path in registry.declared_paths:
        missing_claim = _claim_without_dependency_path(claim, missing_path)
        missing_ref = _persist_append_only_claim_ledger(
            store,
            AppendOnlyClaimLedger(
                run_id=missing_claim.run_id,
                current_claims=[missing_claim],
            ),
        )
        missing = ClaimDependencyDenominatorResolver(
            store=store,
            registry_path=registry_path,
        ).resolve(
            ledger_artifact_ref=missing_ref,
            batch_dependency_denominator_ref="sha256:" + "6" * 64,
            requested_dependency_keys=requested,
        )
        assert isinstance(missing, tuple), missing_path
        missing_receipt, _, _ = missing
        missing_rows = {row.field_path: row for row in missing_receipt.ordered_dependency_rows}
        assert missing_receipt.declared_path_count == 15
        assert missing_receipt.observed_path_count == 15
        assert tuple(missing_rows) == registry.declared_paths
        assert missing_rows[missing_path].ordered_dependency_refs == ()
        assert missing_rows[missing_path].ordered_claim_ids == ()
        assert missing_rows[missing_path].ordered_dependency_claim_associations == ()
        assert missing_receipt.unresolved_requested_dependency_keys() == (values[missing_path],)


def test_novel_registered_dependency_path_requires_no_bridge_code(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    novel_claim_type = create_model(
        "NovelClaimRecord",
        __base__=ClaimRecord,
        novel_dependency_refs=(list[str], Field(default_factory=list)),
    )
    novel_ledger_type = create_model(
        "NovelClaimLedger",
        __base__=ClaimLedger,
        claims=(list[novel_claim_type], Field(default_factory=list)),
    )
    monkeypatch.setattr(claim_models_module, "ClaimRecord", novel_claim_type)
    monkeypatch.setattr(claim_models_module, "ClaimLedger", novel_ledger_type)
    monkeypatch.setattr(claim_lifecycle_module, "ClaimRecord", novel_claim_type)
    novel_claim = novel_claim_type(
        claim_id="claim-novel-dependency",
        run_id="run-novel-dependency",
        claim_type=ClaimType.FACTUAL,
        text="A registry-only path maps a genuinely novel dependency.",
        support_status=ClaimSupportStatus.SUPPORTED,
        publishability=ClaimPublishability.INTERNAL_ONLY,
        readiness_level=DecisionReadiness.RESEARCH_ARTIFACT,
        novel_dependency_refs=["dep-novel"],
    )
    ledger_ref = UnappointedClaimLedgerOwner(store=store).persist_candidate_ledger(
        ledger=novel_ledger_type(
            run_id="run-novel-dependency",
            claims=[novel_claim],
        )
    )
    canonical_path = Path(
        "architecture/policy_design_case/layer3_gy_claim_dependency_field_registry.json"
    )
    payload = json.loads(canonical_path.read_text(encoding="utf-8"))
    canonical_resolver = ClaimDependencyDenominatorResolver(
        store=store,
        registry_path=canonical_path,
    )

    unregistered = canonical_resolver.resolve(
        ledger_artifact_ref=ledger_ref,
        batch_dependency_denominator_ref="sha256:" + "7" * 64,
        requested_dependency_keys=("dep-novel",),
    )
    assert isinstance(unregistered, ClaimLifecycleBridgeNonReceipt)
    assert unregistered.code == "claim_target_denominator_unresolved"

    payload["fields"].append(
        {
            "field_path": "novel_dependency_refs[]",
            "dependency_kind": "novel_test_dependency",
            "value_kind": "string",
        }
    )
    payload["fields"].sort(key=lambda row: row["field_path"])
    candidate_path = tmp_path / "candidate-registry.json"
    candidate_path.write_text(json.dumps(payload), encoding="utf-8")
    resolver = ClaimDependencyDenominatorResolver(
        store=store,
        registry_path=candidate_path,
    )
    candidate_registry = ClaimDependencyFieldRegistry.from_path(candidate_path)
    assert candidate_registry.declared_paths == candidate_registry.derive_model_paths()

    resolved = resolver.resolve(
        ledger_artifact_ref=ledger_ref,
        batch_dependency_denominator_ref="sha256:" + "7" * 64,
        requested_dependency_keys=("dep-novel",),
    )
    assert isinstance(resolved, tuple)
    receipt, _, _ = resolved
    assert receipt.declared_path_count == receipt.observed_path_count == 16
    assert receipt.ordered_affected_claim_ids == (novel_claim.claim_id,)
    novel_row = next(
        row
        for row in receipt.ordered_dependency_rows
        if row.field_path == "novel_dependency_refs[]"
    )
    assert novel_row.ordered_dependency_refs == ("dep-novel",)
    assert novel_row.ordered_claim_ids == (novel_claim.claim_id,)
    assert novel_row.ordered_dependency_claim_associations[0].dependency_ref == ("dep-novel")

    absent_ref = UnappointedClaimLedgerOwner(store=store).persist_candidate_ledger(
        ledger=novel_ledger_type(
            run_id="run-novel-dependency-absent",
            claims=[
                novel_claim.model_copy(
                    update={
                        "claim_id": "claim-novel-dependency-absent",
                        "run_id": "run-novel-dependency-absent",
                        "novel_dependency_refs": [],
                    }
                )
            ],
        )
    )
    absent = resolver.resolve(
        ledger_artifact_ref=absent_ref,
        batch_dependency_denominator_ref="sha256:" + "8" * 64,
        requested_dependency_keys=("dep-novel",),
    )
    assert isinstance(absent, tuple)
    absent_receipt, _, _ = absent
    assert absent_receipt.declared_path_count == 16
    assert absent_receipt.observed_path_count == 16
    assert absent_receipt.unresolved_requested_dependency_keys() == ("dep-novel",)
    absent_row = next(
        row
        for row in absent_receipt.ordered_dependency_rows
        if row.field_path == "novel_dependency_refs[]"
    )
    assert absent_row.ordered_dependency_refs == ()
    assert absent_row.ordered_claim_ids == ()
    assert absent_row.ordered_dependency_claim_associations == ()


@dataclass(frozen=True, slots=True)
class _FixturePolicyResolver:
    policy: _VerifiedClaimLedgerInitializationPolicy

    def resolve_for(
        self,
        *,
        derivation_input: ClaimLedgerOwnerKeyDerivationInput,
    ) -> _VerifiedClaimLedgerInitializationPolicy:
        assert derivation_input.requested_authority_purpose == CLAIM_LEDGER_AUTHORITY_PURPOSE
        return self.policy


def _fixture_policy(store: FileSystemCAS) -> _VerifiedClaimLedgerInitializationPolicy:
    policy_ref = store.put_bytes(
        b"fixture Claim initialization policy bound outside production composition",
        ArtifactWriteOptions(
            kind="fixture.claims.initialization_policy",
            media_type="application/octet-stream",
        ),
    )
    provenance_ref = store.put_bytes(
        b"fixture verifier provenance",
        ArtifactWriteOptions(
            kind="fixture.claims.policy_verifier",
            media_type="application/octet-stream",
        ),
    )
    return _VerifiedClaimLedgerInitializationPolicy(
        policy_ref=policy_ref,
        policy_content_hash=str(policy_ref.artifact_id),
        claim_owner_ref="fixture-claim-owner",
        authority_purpose=CLAIM_LEDGER_AUTHORITY_PURPOSE,
        verifier_provenance_ref=provenance_ref,
    )


def test_test_only_policy_prepares_candidate_ledger_but_does_not_make_it_current(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    policy = _fixture_policy(store)
    owner = _RepositoryClaimLedgerOwner(
        store=store,
        policy_resolver=_FixturePolicyResolver(policy),
    )
    source_ref = store.put_bytes(
        b"source",
        ArtifactWriteOptions(kind="fixture.source", media_type="application/octet-stream"),
    )
    base_ref = owner.persist_candidate_ledger(
        ledger=ClaimLedger(run_id="run-claim-owner"),
    )

    prepared = owner.prepare_initial_ledger(
        base_claims_ref=base_ref,
        source_artifact_refs=(source_ref,),
    )

    assert isinstance(prepared, PreparedClaimLedgerInitialization)
    statement = _read_profiled_statement(
        store=store,
        record="claim_ledger_preparation",
        ref=prepared.preparation_ref,
        model=ClaimLedgerPreparationStatement,
    )
    assert isinstance(statement, ClaimLedgerPreparationStatement)
    assert statement.owner_key == prepared.owner_key
    assert statement.source_artifact_refs == (source_ref,)
    assert statement.source_artifact_content_hashes == (str(source_ref.artifact_id),)
    assert owner.resolve_current(owner_key=prepared.owner_key).code == "claim_head_absent"


def test_mutated_policy_content_hash_cannot_prepare_candidate_ledger(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    policy = _fixture_policy(store).model_copy(update={"policy_content_hash": "sha256:" + "f" * 64})
    owner = _RepositoryClaimLedgerOwner(
        store=store,
        policy_resolver=_FixturePolicyResolver(policy),
    )
    base_ref = owner.persist_candidate_ledger(ledger=ClaimLedger(run_id="run-mutated-policy"))

    result = owner.prepare_initial_ledger(
        base_claims_ref=base_ref,
        source_artifact_refs=(),
    )

    assert isinstance(result, ClaimLedgerIssuanceNonReceipt)
    assert result.code == "claim_root_provenance_untrusted"


@pytest.mark.parametrize(
    "profile_field",
    ["kind", "media_type", "schema_name", "schema_version"],
)
def test_initial_root_refuses_reprofiled_base_claim_content(
    tmp_path: Path,
    profile_field: str,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    owner = _RepositoryClaimLedgerOwner(
        store=store,
        policy_resolver=_FixturePolicyResolver(_fixture_policy(store)),
    )
    base_ref = owner.persist_candidate_ledger(ledger=_claim_ledger())
    raw = store.get_bytes(base_ref)
    manifest = store.get_manifest(base_ref)
    schema = manifest.artifact_schema
    assert schema is not None
    kind = base_ref.kind
    media_type = base_ref.media_type
    replacement_schema = schema
    if profile_field == "kind":
        kind = "fixture.other_claim_content"
    elif profile_field == "media_type":
        media_type = "application/octet-stream"
    elif profile_field == "schema_name":
        replacement_schema = schema.model_copy(update={"name": "fixture.other_claim_schema"})
    else:
        replacement_schema = schema.model_copy(update={"version": "9.0"})
    altered_ref = store.put_bytes(
        raw,
        ArtifactWriteOptions(kind=kind, media_type=media_type, schema=replacement_schema),
        return_selected_profile=True,
    )
    assert altered_ref.artifact_id == base_ref.artifact_id
    assert altered_ref != base_ref
    before = {str(artifact_id) for artifact_id in store.iter_artifact_ids()}

    result = owner.prepare_initial_ledger(
        base_claims_ref=altered_ref,
        source_artifact_refs=(),
    )

    assert isinstance(result, ClaimLedgerIssuanceNonReceipt)
    assert result.code == "claim_root_issuance_content_mismatch"
    assert {str(artifact_id) for artifact_id in store.iter_artifact_ids()} == before
    assert "scientist.claims.ledger_root" not in {
        store.get_manifest(artifact_id).kind for artifact_id in before
    }


def test_initial_root_refuses_corrupt_base_claim_bytes(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    owner = _RepositoryClaimLedgerOwner(
        store=store,
        policy_resolver=_FixturePolicyResolver(_fixture_policy(store)),
    )
    base_ref = owner.persist_candidate_ledger(ledger=_claim_ledger())
    before_ids = tuple(str(artifact_id) for artifact_id in store.iter_artifact_ids())
    manifest_root = store.root / "artifacts" / "sha256"
    before_manifest_paths = tuple(
        sorted(
            path.relative_to(store.root).as_posix()
            for path in manifest_root.rglob("*.manifest.json")
        )
    )
    blob_path, _ = store._paths(base_ref.artifact_id)
    blob_path.write_bytes(b"corrupt Claim ledger bytes")
    assert not store.verify(base_ref).ok

    result = owner.prepare_initial_ledger(
        base_claims_ref=base_ref,
        source_artifact_refs=(),
    )

    assert isinstance(result, ClaimLedgerIssuanceNonReceipt)
    assert result.code == "claim_root_issuance_content_mismatch"
    after_manifest_paths = tuple(
        sorted(
            path.relative_to(store.root).as_posix()
            for path in manifest_root.rglob("*.manifest.json")
        )
    )
    assert after_manifest_paths == before_manifest_paths
    assert all(
        store.get_manifest(artifact_id).kind != "scientist.claims.ledger_root"
        for artifact_id in before_ids
    )


@dataclass(frozen=True, slots=True)
class _PolicySwappingRootIssuer:
    store: FileSystemCAS

    def issue_exact(
        self,
        *,
        basis_ref: ArtifactRef,
        basis_content_hash: str,
        policy: _VerifiedClaimLedgerInitializationPolicy,
    ) -> ClaimLedgerRootIssuanceEvidence:
        swapped_policy_ref = self.store.put_bytes(
            b"different owner policy",
            ArtifactWriteOptions(
                kind="fixture.claims.initialization_policy",
                media_type="application/octet-stream",
            ),
        )
        raw = to_canonical_bytes(
            {
                "basis_ref": basis_ref.model_dump(mode="json"),
                "basis_content_hash": basis_content_hash,
                "policy_ref": swapped_policy_ref.model_dump(mode="json"),
                "policy_content_hash": str(swapped_policy_ref.artifact_id),
                "verifier_provenance_ref": policy.verifier_provenance_ref.model_dump(mode="json"),
            },
            CHRONOLOGY_CANON_SPEC,
        )
        evidence_ref = self.store.put_bytes(
            raw,
            ArtifactWriteOptions(
                kind="fixture.claims.root_issuance_evidence",
                media_type="application/octet-stream",
            ),
        )
        return ClaimLedgerRootIssuanceEvidence(
            evidence_ref=evidence_ref,
            evidence_content_hash=str(evidence_ref.artifact_id),
            basis_ref=basis_ref,
            basis_content_hash=basis_content_hash,
            initialization_policy_ref=policy.policy_ref,
            initialization_policy_content_hash=policy.policy_content_hash,
            verifier_provenance_ref=policy.verifier_provenance_ref,
        )


@dataclass(frozen=True, slots=True)
class _FixtureRootIssuer:
    store: FileSystemCAS

    def issue_exact(
        self,
        *,
        basis_ref: ArtifactRef,
        basis_content_hash: str,
        policy: _VerifiedClaimLedgerInitializationPolicy,
    ) -> ClaimLedgerRootIssuanceEvidence:
        raw = to_canonical_bytes(
            {
                "basis_ref": basis_ref.model_dump(mode="json"),
                "basis_content_hash": basis_content_hash,
                "policy_ref": policy.policy_ref.model_dump(mode="json"),
                "policy_content_hash": policy.policy_content_hash,
                "verifier_provenance_ref": policy.verifier_provenance_ref.model_dump(mode="json"),
            },
            CHRONOLOGY_CANON_SPEC,
        )
        evidence_ref = self.store.put_bytes(
            raw,
            ArtifactWriteOptions(
                kind="fixture.claims.root_issuance_evidence",
                media_type="application/octet-stream",
            ),
        )
        return ClaimLedgerRootIssuanceEvidence(
            evidence_ref=evidence_ref,
            evidence_content_hash=str(evidence_ref.artifact_id),
            basis_ref=basis_ref,
            basis_content_hash=basis_content_hash,
            initialization_policy_ref=policy.policy_ref,
            initialization_policy_content_hash=policy.policy_content_hash,
            verifier_provenance_ref=policy.verifier_provenance_ref,
        )


@dataclass(frozen=True, slots=True)
class _FixtureIssuanceVerifier:
    store: FileSystemCAS

    def _verify_root_exact(
        self,
        *,
        root_receipt_ref: ArtifactRef,
        expected_owner_key: ClaimLedgerOwnerKey | None = None,
    ) -> PersistedClaimLedgerRoot | ClaimLedgerIssuanceNonReceipt:
        try:
            root = _read_profiled_statement(
                store=self.store,
                record="claim_ledger_root",
                ref=root_receipt_ref,
                model=ClaimLedgerRootStatement,
            )
            assert isinstance(root, ClaimLedgerRootStatement)
            basis = _read_profiled_statement(
                store=self.store,
                record="claim_ledger_root_basis",
                ref=root.basis_ref,
                model=ClaimLedgerRootBasisStatement,
            )
            assert isinstance(basis, ClaimLedgerRootBasisStatement)
            preparation = _read_profiled_statement(
                store=self.store,
                record="claim_ledger_preparation",
                ref=basis.preparation_ref,
                model=ClaimLedgerPreparationStatement,
            )
            assert isinstance(preparation, ClaimLedgerPreparationStatement)
            if expected_owner_key is not None and basis.owner_key != expected_owner_key:
                raise ValueError("wrong owner")
            denominator = _read_profiled_statement(
                store=self.store,
                record="claim_ledger_root_denominator",
                ref=basis.denominator_receipt_ref,
                model=ClaimLedgerRootDenominatorReceipt,
            )
            assert isinstance(denominator, ClaimLedgerRootDenominatorReceipt)
            packet_raw = self.store.get_bytes(basis.decision_packet_ref)
            packet = from_canonical_bytes(packet_raw)
            initial_raw = self.store.get_bytes(basis.initial_ledger_ref)
            _load_append_only_claim_ledger(self.store, basis.initial_ledger_ref)
            policy_raw = self.store.get_bytes(preparation.initialization_policy_ref)
            verifier_raw = self.store.get_bytes(root.issuance_verifier_provenance_ref)
            if (
                c4_semantic_digest("claim_ledger_root_basis", basis) != root.basis_content_hash
                or c4_semantic_digest("claim_ledger_preparation", preparation)
                != basis.preparation_content_hash
                or basis.owner_key != preparation.owner_key
                or basis.initial_ledger_ref != preparation.initial_ledger_ref
                or basis.initial_ledger_content_hash != preparation.initial_ledger_content_hash
                or "sha256:" + hashlib.sha256(packet_raw).hexdigest()
                != basis.decision_packet_content_hash
                or not isinstance(packet, dict)
                or ArtifactRef.model_validate(packet.get("claim_ledger_v2_ref"))
                != basis.initial_ledger_ref
                or "sha256:" + hashlib.sha256(initial_raw).hexdigest()
                != basis.initial_ledger_content_hash
                or c4_semantic_digest("claim_ledger_root_denominator", denominator)
                != basis.denominator_receipt_content_hash
                or not any(
                    row.decision_packet_ref == basis.decision_packet_ref
                    and row.ledger_artifact_ref == basis.initial_ledger_ref
                    and row.ledger_raw_cas_hash == basis.initial_ledger_content_hash
                    for row in denominator.assessments
                )
                or "sha256:" + hashlib.sha256(policy_raw).hexdigest()
                != preparation.initialization_policy_content_hash
                or "sha256:" + hashlib.sha256(verifier_raw).hexdigest()
                != str(root.issuance_verifier_provenance_ref.artifact_id)
            ):
                raise ValueError("root closure mismatch")
            evidence_raw = self.store.get_bytes(root.issuance_evidence_ref)
            evidence = from_canonical_bytes(evidence_raw)
            if not isinstance(evidence, dict):
                raise ValueError("bad evidence")
            if (
                evidence["basis_ref"] != root.basis_ref.model_dump(mode="json")
                or evidence["basis_content_hash"] != root.basis_content_hash
                or "sha256:" + hashlib.sha256(evidence_raw).hexdigest()
                != root.issuance_evidence_content_hash
                or evidence["policy_ref"]
                != preparation.initialization_policy_ref.model_dump(mode="json")
                or evidence["policy_content_hash"] != preparation.initialization_policy_content_hash
                or evidence["verifier_provenance_ref"]
                != root.issuance_verifier_provenance_ref.model_dump(mode="json")
            ):
                raise ValueError("issuance binding mismatch")
            return PersistedClaimLedgerRoot(
                root_receipt_ref=root_receipt_ref,
                root_receipt_content_hash=c4_semantic_digest("claim_ledger_root", root),
                statement=root,
            )
        except (AssertionError, KeyError, OSError, TypeError, ValueError):
            return ClaimLedgerIssuanceNonReceipt(
                status="rejected",
                code="claim_root_provenance_untrusted",
            )

    def verify_and_persist_exact(
        self,
        *,
        root_receipt_ref: ArtifactRef,
        expected_owner_key: ClaimLedgerOwnerKey | None = None,
    ) -> VerifiedClaimLedgerIssuance | ClaimLedgerIssuanceNonReceipt:
        root = self._verify_root_exact(
            root_receipt_ref=root_receipt_ref,
            expected_owner_key=expected_owner_key,
        )
        if isinstance(root, ClaimLedgerIssuanceNonReceipt):
            return root
        verification = ClaimLedgerRootVerificationReceipt(
            root_ref=root.root_receipt_ref,
            root_content_hash=root.root_receipt_content_hash,
            verifier_provenance_ref=root.statement.issuance_verifier_provenance_ref,
        )
        verifier_ref, verifier_hash = _persist_profiled_statement(
            store=self.store,
            record="claim_ledger_root_verification",
            value=verification,
        )
        return VerifiedClaimLedgerIssuance(
            root=root,
            verifier_receipt_ref=verifier_ref,
            verifier_receipt_content_hash=verifier_hash,
        )

    def verify_retained_exact(
        self,
        *,
        store: FileSystemCAS,
        root_receipt_ref: ArtifactRef,
        root_receipt_content_hash: str,
        expected_owner_key: ClaimLedgerOwnerKey,
        verifier_receipt_ref: ArtifactRef,
        verifier_receipt_content_hash: str,
    ) -> VerifiedClaimLedgerIssuance | ClaimLedgerIssuanceNonReceipt:
        if store is not self.store:
            return ClaimLedgerIssuanceNonReceipt(
                status="not_established",
                code="claim_root_issuance_not_established",
            )
        root = self._verify_root_exact(
            root_receipt_ref=root_receipt_ref,
            expected_owner_key=expected_owner_key,
        )
        if isinstance(root, ClaimLedgerIssuanceNonReceipt):
            return root
        try:
            retained = _read_profiled_statement(
                store=store,
                record="claim_ledger_root_verification",
                ref=verifier_receipt_ref,
                model=ClaimLedgerRootVerificationReceipt,
            )
            if not isinstance(retained, ClaimLedgerRootVerificationReceipt):
                raise ValueError("claim_root_verification_receipt_type_mismatch")
            if (
                root.root_receipt_content_hash != root_receipt_content_hash
                or retained.root_ref != root_receipt_ref
                or retained.root_content_hash != root_receipt_content_hash
                or retained.verifier_provenance_ref
                != root.statement.issuance_verifier_provenance_ref
                or c4_semantic_digest("claim_ledger_root_verification", retained)
                != verifier_receipt_content_hash
            ):
                raise ValueError("claim_root_verification_receipt_binding_mismatch")
            return VerifiedClaimLedgerIssuance(
                root=root,
                verifier_receipt_ref=verifier_receipt_ref,
                verifier_receipt_content_hash=verifier_receipt_content_hash,
            )
        except (AssertionError, KeyError, OSError, TypeError, ValueError):
            return ClaimLedgerIssuanceNonReceipt(
                status="rejected",
                code="claim_root_provenance_untrusted",
            )


def test_well_shaped_fake_root_issuance_cannot_be_registered_or_exported(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    policy = _fixture_policy(store)
    owner = _RepositoryClaimLedgerOwner(
        store=store,
        policy_resolver=_FixturePolicyResolver(policy),
        root_issuer=_PolicySwappingRootIssuer(store),
        issuance_verifier=_FixtureIssuanceVerifier(store),
        head_index_root=tmp_path / "heads",
        decision_packets=ArtifactStoreDecisionPacketRootRepository(
            store=store,
            verifier_provenance_ref=policy.verifier_provenance_ref,
        ),
        independent_walk=FilesystemArtifactStoreClaimRootWalk(
            store=store,
            artifact_root=store.root,
        ),
    )
    base_ref = owner.persist_candidate_ledger(ledger=_claim_ledger())
    prepared = owner.prepare_initial_ledger(
        base_claims_ref=base_ref,
        source_artifact_refs=(),
    )
    assert isinstance(prepared, PreparedClaimLedgerInitialization)
    packet_ref = store.put_json(
        {
            "schema_version": "fixture.decision-packet.v1",
            "claim_ledger_v2_ref": prepared.initial_ledger_ref.model_dump(mode="json"),
        },
        ArtifactWriteOptions(
            kind="scientist.decision_packet",
            media_type="application/json",
            schema=SchemaInfo(name="fixture.decision-packet", version="1"),
        ),
    )

    result = owner.finalize_initial_root(
        preparation_ref=prepared.preparation_ref,
        decision_packet_ref=packet_ref,
    )

    assert isinstance(result, ClaimLedgerIssuanceNonReceipt)
    assert result.code == "claim_root_provenance_untrusted"
    current = owner.resolve_current(owner_key=prepared.owner_key)
    assert isinstance(current, ClaimLedgerHeadResolutionNonReceipt)
    assert current.code == "claim_head_absent"
    public = owner.export_current(
        owner_key=prepared.owner_key,
        audience=ClaimExportAudience.PUBLIC,
    )
    assert isinstance(public, ClaimLedgerHeadResolutionNonReceipt)
    assert public.code == "claim_head_absent"


@dataclass(frozen=True, slots=True)
class _OmittingOwnerSnapshot:
    store: FileSystemCAS
    verifier_provenance_ref: ArtifactRef

    def resolve_owner_snapshot(self) -> DecisionPacketRootSnapshot:
        statement = DecisionPacketRootSnapshotStatement(
            row_count=0,
            ordered_rows=(),
            verifier_provenance_ref=self.verifier_provenance_ref,
        )
        ref, content_hash = _persist_profiled_statement(
            store=self.store,
            record="decision_packet_root_snapshot",
            value=statement,
        )
        return DecisionPacketRootSnapshot(
            snapshot_ref=ref,
            snapshot_content_hash=content_hash,
            statement=statement,
        )


def test_root_inventory_omission_fails_against_independent_owner_snapshot(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    ledger_ref = UnappointedClaimLedgerOwner(store=store).persist_candidate_ledger(
        ledger=_claim_ledger()
    )
    store.put_json(
        {
            "schema_version": "fixture.decision-packet.v1",
            "claims_ref": ledger_ref.model_dump(mode="json"),
        },
        ArtifactWriteOptions(
            kind="scientist.decision_packet",
            media_type="application/json",
        ),
    )
    verifier_ref = store.put_bytes(
        b"owner snapshot verifier",
        ArtifactWriteOptions(
            kind="fixture.claims.snapshot_verifier",
            media_type="application/octet-stream",
        ),
    )
    inventory = RepositoryClaimLedgerRootInventory(
        store=store,
        decision_packets=_OmittingOwnerSnapshot(
            store=store,
            verifier_provenance_ref=verifier_ref,
        ),
        independent_walk=FilesystemArtifactStoreClaimRootWalk(
            store=store,
            artifact_root=store.root,
        ),
    )

    with pytest.raises(ValueError, match="claim_root_denominator_mismatch"):
        inventory.resolve_complete_roots()

    assert "scientist.claims.ledger_root_denominator" not in {
        store.get_manifest(artifact_id).kind for artifact_id in store.iter_artifact_ids()
    }


def _claim_ledger(
    *, publishability: ClaimPublishability = ClaimPublishability.INTERNAL_ONLY
) -> ClaimLedger:
    return ClaimLedger(
        run_id="run-root",
        claims=[
            ClaimRecord(
                claim_id="claim-root",
                run_id="run-root",
                claim_type=ClaimType.FACTUAL,
                text="The current Claim root is verified.",
                support_status=ClaimSupportStatus.SUPPORTED,
                publishability=publishability,
                readiness_level=DecisionReadiness.RESEARCH_ARTIFACT,
            )
        ],
    )


def _initialize_owner_ledger(
    *,
    owner: _RepositoryClaimLedgerOwner,
    store: FileSystemCAS,
    run_id: str,
    claim_id: str,
) -> tuple[PreparedClaimLedgerInitialization, ArtifactRef, ClaimLedgerHeadAdvanced]:
    ledger = ClaimLedger(
        run_id=run_id,
        claims=[
            ClaimRecord(
                claim_id=claim_id,
                run_id=run_id,
                claim_type=ClaimType.FACTUAL,
                text=f"Current owner claim {claim_id}.",
                support_status=ClaimSupportStatus.SUPPORTED,
                publishability=ClaimPublishability.PUBLISHABLE,
                readiness_level=DecisionReadiness.RESEARCH_ARTIFACT,
            )
        ],
    )
    return _initialize_owner_from_ledger(owner=owner, store=store, ledger=ledger)


def _initialize_owner_from_ledger(
    *,
    owner: _RepositoryClaimLedgerOwner,
    store: FileSystemCAS,
    ledger: ClaimLedger,
    selected_packet: bool = False,
) -> tuple[PreparedClaimLedgerInitialization, ArtifactRef, ClaimLedgerHeadAdvanced]:
    base_ref = owner.persist_candidate_ledger(ledger=ledger)
    prepared = owner.prepare_initial_ledger(
        base_claims_ref=base_ref,
        source_artifact_refs=(),
    )
    assert isinstance(prepared, PreparedClaimLedgerInitialization)
    packet_ref = store.put_json(
        {
            "schema_version": "fixture.decision-packet.v1",
            "claim_ledger_v2_ref": prepared.initial_ledger_ref.model_dump(mode="json"),
        },
        ArtifactWriteOptions(
            kind="scientist.decision_packet",
            media_type="application/json",
            schema=SchemaInfo(name="fixture.decision-packet", version="1"),
        ),
        return_selected_profile=selected_packet,
    )
    advanced = owner.finalize_initial_root(
        preparation_ref=prepared.preparation_ref,
        decision_packet_ref=packet_ref,
    )
    assert isinstance(advanced, ClaimLedgerHeadAdvanced)
    return prepared, packet_ref, advanced


def _static_completed_batches(
    store: FileSystemCAS,
    rows: tuple[PersistedEpochValidityBatchEvidence, ...],
):
    """Use the real epoch owner's lock with fixed synthetic test evidence."""
    from polisyos.scientist.validation import DecisionValidityService

    service = DecisionValidityService(store)
    snapshot = head_index_module.EpochValidityOwnerSnapshot(completed=rows, pending=())
    reads: list[head_index_module.EpochValidityOwnerSnapshot] = []

    def read_owner_snapshot() -> head_index_module.EpochValidityOwnerSnapshot:
        reads.append(snapshot)
        return snapshot

    service._enumerate_epoch_owner_snapshot_locked = read_owner_snapshot
    service._test_owner_snapshot_reads = reads
    return service


def _assert_inventory_scratch_reusable(directory: Path) -> None:
    """Keep only each stable slot's permanent lock after an inventory attempt."""
    slots = tuple(directory.iterdir())
    assert slots
    for slot in slots:
        assert slot.is_dir()
        assert slot.name.startswith("polisyos-cas-inventory-slot-")
        entries = tuple(slot.iterdir())
        assert len(entries) == 1
        assert entries[0].name == ".policyos-inventory-lock"
        assert entries[0].is_file()


def _verified_batch_for_packet(
    *,
    store: FileSystemCAS,
    ledger_ref: ArtifactRef,
    packet_ref: ArtifactRef,
    batch_seed: str,
    targets: tuple[tuple[str, str, str], ...],
) -> _VerifiedCompletedEpochValidityBatch:
    requested_keys = tuple(dict.fromkeys(key for key, _, _ in targets))
    mapping = ClaimDependencyDenominatorResolver(
        store=store,
        registry_path=Path(
            "architecture/policy_design_case/layer3_gy_claim_dependency_field_registry.json"
        ),
    ).resolve(
        ledger_artifact_ref=ledger_ref,
        batch_dependency_denominator_ref="sha256:" + batch_seed * 64,
        requested_dependency_keys=requested_keys,
    )
    assert isinstance(mapping, tuple)
    denominator, denominator_ref, denominator_content_hash = mapping
    transition_ref = store.put_bytes(
        f"verified transition {batch_seed}".encode(),
        ArtifactWriteOptions(
            kind="chronology.epoch_transition",
            media_type="application/octet-stream",
        ),
    )
    completion_ref = store.put_bytes(
        f"verified completion {batch_seed}".encode(),
        ArtifactWriteOptions(
            kind="scientist.decision_validity_epoch_batch_completion",
            media_type="application/octet-stream",
        ),
    )
    verifier_ref = store.put_bytes(
        f"verified provenance {batch_seed}".encode(),
        ArtifactWriteOptions(
            kind="chronology.epoch_transition_verifier",
            media_type="application/octet-stream",
        ),
    )
    query_ref = "sha256:" + hashlib.sha256(f"query {batch_seed}".encode()).hexdigest()
    packet_id = str(packet_ref.artifact_id)
    receipt = EpochValidityBatchReceipt(
        batch_id=f"epoch-batch-{batch_seed}",
        transition_artifact_ref=transition_ref,
        transition_content_hash=str(transition_ref.artifact_id),
        requested_query_context_ref=query_ref,
        dependency_denominator_ref="sha256:" + batch_seed * 64,
        adjudication_denominator_ref=(
            "sha256:" + hashlib.sha256(f"adjudication {batch_seed}".encode()).hexdigest()
        ),
        verifier_provenance_ref=verifier_ref,
        completion_receipt_ref=completion_ref,
        affected_packet_refs=(packet_id,),
        targets=tuple(
            EpochValidityBatchTarget(
                packet_ref=packet_id,
                decision_lineage_key=f"lineage-{batch_seed}",
                dependency_key=dependency_key,
                status=status,
                reason=reason,
            )
            for dependency_key, status, reason in targets
        ),
    )
    receipt_ref = store.put_json(
        receipt.model_dump(mode="json"),
        ArtifactWriteOptions(
            kind="scientist.decision_validity_epoch_batch_receipt",
            media_type="application/json",
        ),
    )
    receipt_raw = store.get_bytes(receipt_ref.artifact_id)
    return _VerifiedCompletedEpochValidityBatch(
        evidence=PersistedEpochValidityBatchEvidence(
            batch_receipt_ref=receipt_ref,
            batch_receipt_content_hash=("sha256:" + hashlib.sha256(receipt_raw).hexdigest()),
            receipt_bytes=receipt_raw,
            receipt=receipt,
        ),
        targets=receipt.targets,
        dependency_denominator=denominator,
        target_mapping_ref=denominator_ref,
        target_mapping_content_hash=denominator_content_hash,
        mapping_status="resolved",
    )


def test_fixture_authority_finalizes_generation_zero_and_exports_current(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    policy = _fixture_policy(store)
    owner = _RepositoryClaimLedgerOwner(
        store=store,
        policy_resolver=_FixturePolicyResolver(policy),
        root_issuer=_FixtureRootIssuer(store),
        issuance_verifier=_FixtureIssuanceVerifier(store),
        head_index_root=tmp_path / "heads",
        decision_packets=ArtifactStoreDecisionPacketRootRepository(
            store=store,
            verifier_provenance_ref=policy.verifier_provenance_ref,
        ),
        independent_walk=FilesystemArtifactStoreClaimRootWalk(
            store=store,
            artifact_root=store.root,
        ),
    )
    base_ref = owner.persist_candidate_ledger(ledger=_claim_ledger())
    prepared = owner.prepare_initial_ledger(base_claims_ref=base_ref, source_artifact_refs=())
    assert isinstance(prepared, PreparedClaimLedgerInitialization)
    packet_ref = store.put_json(
        {
            "schema_version": "fixture.decision-packet.v1",
            "claim_ledger_v2_ref": prepared.initial_ledger_ref.model_dump(mode="json"),
        },
        ArtifactWriteOptions(
            kind="scientist.decision_packet",
            media_type="application/json",
            schema=SchemaInfo(name="fixture.decision-packet", version="1"),
        ),
    )

    advanced = owner.finalize_initial_root(
        preparation_ref=prepared.preparation_ref,
        decision_packet_ref=packet_ref,
    )

    assert isinstance(advanced, ClaimLedgerHeadAdvanced)
    assert advanced.new_head.statement.generation == 0
    assert advanced.new_head.statement.predecessor_head_ref is None
    assert advanced.new_head.statement.ledger_artifact_ref == prepared.initial_ledger_ref
    assert owner.resolve_current(owner_key=prepared.owner_key) == advanced.new_head
    exported = owner.export_current(
        owner_key=prepared.owner_key,
        audience=ClaimExportAudience.REVIEWER,
    )
    assert not isinstance(exported, ClaimLedgerHeadResolutionNonReceipt)
    assert [claim.claim_id for claim in exported.claims] == ["claim-root"]


@pytest.fixture
def packet_bound_owner_case(tmp_path: Path):
    """Initialize the real owner with explicitly synthetic root prerequisites."""
    from polisyos.scientist.validation.decision_validity import DecisionValidityService

    store = FileSystemCAS(tmp_path / "cas")
    owner, prepared, packet_ref, initial = _build_packet_bound_owner_case(
        store=store,
        head_index_root=tmp_path / "heads",
        completed_batches=DecisionValidityService(store),
        claim_metadata={"retained_context": ["first", {"second": False}]},
    )
    return store, owner, prepared, packet_ref, initial


def _build_packet_bound_owner_case(
    *,
    store: FileSystemCAS,
    head_index_root: Path,
    completed_batches: head_index_module.EpochValidityCompletedBatchEvidenceDenominator,
    claim_metadata: dict[str, object] | None = None,
    evidence_refs: tuple[ArtifactRef, ...] | None = None,
    selected_packet: bool = False,
    additional_claims: tuple[ClaimRecord, ...] = (),
    packet_census_store: FileSystemCAS | None = None,
) -> tuple[
    _RepositoryClaimLedgerOwner,
    PreparedClaimLedgerInitialization,
    ArtifactRef,
    ClaimLedgerHeadAdvanced,
]:
    """Build a configured synthetic owner using the caller's CAS and real denominator."""
    census = store if packet_census_store is None else packet_census_store
    if packet_census_store is not None:
        assert census.root.samefile(store.root)
        assert census.ownership_scope_evidence() == store.ownership_scope_evidence()
    policy = _fixture_policy(store)
    owner = _RepositoryClaimLedgerOwner(
        store=store,
        policy_resolver=_FixturePolicyResolver(policy),
        root_issuer=_FixtureRootIssuer(store),
        issuance_verifier=_FixtureIssuanceVerifier(store),
        head_index_root=head_index_root,
        decision_packets=ArtifactStoreDecisionPacketRootRepository(
            store=census,
            verifier_provenance_ref=policy.verifier_provenance_ref,
        ),
        independent_walk=FilesystemArtifactStoreClaimRootWalk(
            store=census,
            artifact_root=store.root,
        ),
        completed_batches=completed_batches,
    )
    if evidence_refs is None:
        evidence_refs = (
            store.put_bytes(
                b"Explicitly synthetic evidence for the owner snapshot witness.",
                ArtifactWriteOptions(kind="fixture.claim_evidence", media_type="text/plain"),
            ),
        )
    ledger = ClaimLedger(
        run_id="packet-snapshot",
        claims=[
            ClaimRecord(
                claim_id="snapshot-claim",
                run_id="packet-snapshot",
                claim_type=ClaimType.FACTUAL,
                text="The synthetic source contains this assertion.",
                support_status=ClaimSupportStatus.SUPPORTED,
                publishability=ClaimPublishability.PUBLISHABLE,
                readiness_level=DecisionReadiness.RESEARCH_ARTIFACT,
                evidence_refs=list(evidence_refs),
                source_attribution=["explicitly synthetic source"],
                metadata=claim_metadata or {},
            ),
            *additional_claims,
        ],
    )
    prepared, packet_ref, initial = _initialize_owner_from_ledger(
        owner=owner, store=store, ledger=ledger, selected_packet=selected_packet
    )
    return owner, prepared, packet_ref, initial


def _unfinalized_packet_owner_case(
    tmp_path: Path,
    *,
    publishability: ClaimPublishability = ClaimPublishability.INTERNAL_ONLY,
    store: FileSystemCAS | None = None,
) -> tuple[
    FileSystemCAS,
    _RepositoryClaimLedgerOwner,
    PreparedClaimLedgerInitialization,
    ArtifactRef,
]:
    if store is None:
        store = FileSystemCAS(tmp_path / "cas")
    policy = _fixture_policy(store)
    owner = _RepositoryClaimLedgerOwner(
        store=store,
        policy_resolver=_FixturePolicyResolver(policy),
        root_issuer=_FixtureRootIssuer(store),
        issuance_verifier=_FixtureIssuanceVerifier(store),
        head_index_root=tmp_path / "heads",
        decision_packets=ArtifactStoreDecisionPacketRootRepository(
            store=store,
            verifier_provenance_ref=policy.verifier_provenance_ref,
        ),
        independent_walk=FilesystemArtifactStoreClaimRootWalk(
            store=store,
            artifact_root=store.root,
        ),
    )
    base_ref = owner.persist_candidate_ledger(ledger=_claim_ledger(publishability=publishability))
    prepared = owner.prepare_initial_ledger(
        base_claims_ref=base_ref,
        source_artifact_refs=(),
    )
    assert isinstance(prepared, PreparedClaimLedgerInitialization)
    packet_ref = store.put_json(
        {
            "schema_version": "fixture.decision-packet.v1",
            "claim_ledger_v2_ref": prepared.initial_ledger_ref.model_dump(mode="json"),
        },
        ArtifactWriteOptions(
            kind="scientist.decision_packet",
            media_type="application/json",
            schema=SchemaInfo(name="fixture.decision-packet", version="1"),
        ),
    )
    return store, owner, prepared, packet_ref


def test_root_inventory_counts_one_default_packet_across_verified_manifest_views(
    tmp_path: Path,
) -> None:
    store, owner, prepared, packet_ref = _unfinalized_packet_owner_case(tmp_path)
    packet_raw = store.get_bytes(packet_ref.artifact_id)
    selected_packet_ref = store.put_bytes(
        packet_raw,
        ArtifactWriteOptions(
            kind="scientist.decision_packet",
            media_type="application/json",
            schema=SchemaInfo(name="fixture.decision-packet", version="2"),
        ),
    )

    assert selected_packet_ref.artifact_id == packet_ref.artifact_id
    assert selected_packet_ref.manifest_profile_sha256 is not None
    assert store.get_manifest(selected_packet_ref).artifact_schema == SchemaInfo(
        name="fixture.decision-packet",
        version="2",
    )
    assert store.get_bytes(selected_packet_ref) == packet_raw
    assert store.verify(selected_packet_ref).ok
    result = owner.finalize_initial_root(
        preparation_ref=prepared.preparation_ref,
        decision_packet_ref=packet_ref,
    )
    assert isinstance(result, ClaimLedgerHeadAdvanced)
    assert result.new_head.statement.generation == 0


@dataclass(frozen=True, slots=True)
class _RetainedRootEvidenceIndex:
    ledger_ref: ArtifactRef
    evidence_ref: ArtifactRef

    def resolve_for_ledger(self, *, ledger_artifact_ref: ArtifactRef) -> ArtifactRef:
        assert ledger_artifact_ref == self.ledger_ref
        return self.evidence_ref


def test_selected_default_packet_keeps_exact_root_and_legacy_census(
    tmp_path: Path,
) -> None:
    store, owner, prepared, legacy_ref = _unfinalized_packet_owner_case(
        tmp_path, publishability=ClaimPublishability.PUBLISHABLE
    )
    repository = owner.decision_packets
    walk = owner.independent_walk
    assert isinstance(repository, ArtifactStoreDecisionPacketRootRepository)
    assert isinstance(walk, FilesystemArtifactStoreClaimRootWalk)
    legacy_snapshot = repository.resolve_owner_snapshot()
    selected_ref = profile_bound_ref(store, legacy_ref)
    assert legacy_snapshot.statement.ordered_rows[0].decision_packet_ref == legacy_ref
    assert selected_ref != legacy_ref
    assert selected_ref.manifest_profile_sha256 is not None

    advanced = owner.finalize_initial_root(
        preparation_ref=prepared.preparation_ref,
        decision_packet_ref=selected_ref,
    )

    assert isinstance(advanced, ClaimLedgerHeadAdvanced)
    assert repository.resolve_owner_snapshot() == legacy_snapshot
    snapshot = owner.resolve_current_for_packet(decision_packet_ref=selected_ref)
    assert isinstance(snapshot, PacketBoundClaimLedgerSnapshot)
    assert owner.verify_historical_packet_snapshot(snapshot=snapshot) == snapshot.ledger
    root = _read_profiled_statement(
        store=store,
        record="claim_ledger_root",
        ref=advanced.new_head.statement.root_receipt_ref,
        model=ClaimLedgerRootStatement,
    )
    assert isinstance(root, ClaimLedgerRootStatement)
    basis = _read_profiled_statement(
        store=store,
        record="claim_ledger_root_basis",
        ref=root.basis_ref,
        model=ClaimLedgerRootBasisStatement,
    )
    assert isinstance(basis, ClaimLedgerRootBasisStatement)
    assert basis.decision_packet_ref == selected_ref
    denominator = _read_profiled_statement(
        store=store,
        record="claim_ledger_root_denominator",
        ref=basis.denominator_receipt_ref,
        model=ClaimLedgerRootDenominatorReceipt,
    )
    assert isinstance(denominator, ClaimLedgerRootDenominatorReceipt)
    selected_snapshot = _read_profiled_statement(
        store=store,
        record="decision_packet_root_snapshot",
        ref=denominator.owner_snapshot_ref,
        model=DecisionPacketRootSnapshotStatement,
    )
    assert isinstance(selected_snapshot, DecisionPacketRootSnapshotStatement)
    independent_rows = walk.enumerate_independently(selected_packet_ref=selected_ref)
    assert selected_snapshot.ordered_rows == independent_rows
    assert [row.decision_packet_ref for row in independent_rows] == [selected_ref]
    independent_raw = to_canonical_bytes(
        [row.model_dump(mode="json", exclude_none=False) for row in independent_rows],
        CHRONOLOGY_CANON_SPEC,
    )
    assert denominator.independent_walk_content_hash == (
        "sha256:" + hashlib.sha256(independent_raw).hexdigest()
    )
    assert denominator.assessments[0].decision_packet_ref == selected_ref

    migrated_owner = replace(
        owner,
        head_index_root=tmp_path / "restored-heads",
        issuance_evidence=_RetainedRootEvidenceIndex(
            prepared.initial_ledger_ref, root.issuance_evidence_ref
        ),
    )
    (recovered,) = migrated_owner.migrate_legacy_roots()
    assert isinstance(recovered, ClaimLedgerHeadAdvanced)
    assert (
        recovered.new_head.statement.root_receipt_ref
        == advanced.new_head.statement.root_receipt_ref
    )
    assert migrated_owner.verify_historical_packet_snapshot(snapshot=snapshot) == snapshot.ledger
    assert isinstance(
        migrated_owner.resolve_current_for_packet(decision_packet_ref=legacy_ref),
        ClaimLedgerHeadResolutionNonReceipt,
    )

    selected_path = store._manifest_path_for_ref(
        selected_ref.artifact_id, selected_ref.manifest_profile_sha256
    )
    selected_path.unlink()
    assert store.verify(legacy_ref).ok
    denied = owner.verify_historical_packet_snapshot(snapshot=snapshot)
    assert isinstance(denied, ClaimLedgerHeadResolutionNonReceipt)
    assert denied.status == "rejected"
    assert denied.code == "claim_head_content_mismatch"


def test_scoped_initial_root_ignores_packets_outside_tenant_and_cell_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shared_store = FileSystemCAS(tmp_path / "shared-cas")
    store_a = shared_store.for_tenant("tenant-a", "cell-a")
    _store, owner, prepared, packet_ref = _unfinalized_packet_owner_case(
        tmp_path,
        publishability=ClaimPublishability.PUBLISHABLE,
        store=store_a,
    )
    store_b = shared_store.for_tenant("tenant-b", "cell-b")
    store_a_other_cell = shared_store.for_tenant("tenant-a", "cell-other")
    foreign_payload = {
        "schema_version": "fixture.decision-packet.v1",
        "claim_ledger_v2_ref": prepared.initial_ledger_ref.model_dump(mode="json"),
    }
    foreign_b_ref = store_b.put_json(
        {**foreign_payload, "owner": "tenant-b"},
        ArtifactWriteOptions(
            kind="scientist.decision_packet",
            media_type="application/json",
            schema=SchemaInfo(name="fixture.decision-packet", version="1"),
        ),
    )
    foreign_cell_ref = store_a_other_cell.put_json(
        {**foreign_payload, "owner": "tenant-a-cell-other"},
        ArtifactWriteOptions(
            kind="scientist.decision_packet",
            media_type="application/json",
            schema=SchemaInfo(name="fixture.decision-packet", version="1"),
        ),
    )
    repository = owner.decision_packets
    walk = owner.independent_walk
    assert isinstance(repository, ArtifactStoreDecisionPacketRootRepository)
    assert isinstance(walk, FilesystemArtifactStoreClaimRootWalk)
    selected_ref = profile_bound_ref(store_a, packet_ref)
    assert selected_ref.manifest_profile_sha256 is not None
    owner_snapshot = repository.resolve_owner_snapshot()
    assert [row.decision_packet_ref for row in owner_snapshot.statement.ordered_rows] == [
        packet_ref
    ]

    inventory_calls: list[str] = []
    original_inventory = store_a.manifest_inventory_snapshot

    def observed_inventory(*, kind: str) -> CASManifestInventorySnapshot:
        inventory_calls.append(kind)
        return original_inventory(kind=kind)

    monkeypatch.setattr(store_a, "manifest_inventory_snapshot", observed_inventory)
    payload_reads: list[str] = []
    original_get_bytes = store_a.get_bytes

    def observed_get_bytes(artifact_id: ArtifactID | ArtifactRef | str) -> bytes:
        ref = artifact_id.artifact_id if isinstance(artifact_id, ArtifactRef) else artifact_id
        payload_reads.append(str(ref))
        return original_get_bytes(artifact_id)

    monkeypatch.setattr(store_a, "get_bytes", observed_get_bytes)
    independent_rows = walk.enumerate_independently(selected_packet_ref=selected_ref)

    assert [row.decision_packet_ref for row in independent_rows] == [selected_ref]
    assert str(foreign_b_ref.artifact_id) not in payload_reads
    assert str(foreign_cell_ref.artifact_id) not in payload_reads
    assert inventory_calls == ["scientist.decision_packet"] * 2

    advanced = owner.finalize_initial_root(
        preparation_ref=prepared.preparation_ref,
        decision_packet_ref=selected_ref,
    )

    assert isinstance(advanced, ClaimLedgerHeadAdvanced)
    assert advanced.new_head.statement.generation == 0
    assert advanced.new_head.statement.root_receipt_ref is not None
    root = _read_profiled_statement(
        store=store_a,
        record="claim_ledger_root",
        ref=advanced.new_head.statement.root_receipt_ref,
        model=ClaimLedgerRootStatement,
    )
    assert isinstance(root, ClaimLedgerRootStatement)
    basis = _read_profiled_statement(
        store=store_a,
        record="claim_ledger_root_basis",
        ref=root.basis_ref,
        model=ClaimLedgerRootBasisStatement,
    )
    assert isinstance(basis, ClaimLedgerRootBasisStatement)
    assert basis.decision_packet_ref == selected_ref
    assert repository.resolve_owner_snapshot() == owner_snapshot

    def deny_unscoped_packet_read(*args, **kwargs):
        pytest.fail("shared packet bytes were opened before scope admission")

    monkeypatch.setattr(shared_store, "get_bytes", deny_unscoped_packet_read)
    with pytest.raises(ValueError, match="claim_root_independent_scope_not_established"):
        replace(walk, store=shared_store).enumerate_independently()
    with pytest.raises(ValueError, match="claim_root_independent_scope_not_established"):
        replace(repository, store=shared_store).resolve_owner_snapshot()


@pytest.mark.parametrize("scope_state", ["unavailable", "changed"])
def test_scoped_packet_walk_refuses_unavailable_or_changed_inventory_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scope_state: str,
) -> None:
    store = FileSystemCAS(tmp_path / "cas").for_tenant("tenant-a", "cell-a")
    _store, owner, _prepared, packet_ref = _unfinalized_packet_owner_case(
        tmp_path,
        store=store,
    )
    walk = owner.independent_walk
    assert isinstance(walk, FilesystemArtifactStoreClaimRootWalk)
    original_inventory = store.manifest_inventory_snapshot
    initial = original_inventory(kind="scientist.decision_packet")
    assert initial.verdict == "pass"
    calls = 0

    def controlled_inventory(*, kind: str) -> CASManifestInventorySnapshot:
        nonlocal calls
        calls += 1
        snapshot = original_inventory(kind=kind)
        if scope_state == "unavailable":
            return replace(snapshot, verdict="UNRUN", reason="fixture_scope_unavailable")
        if calls == 2:
            return replace(
                snapshot,
                owner_generation_sha256="sha256:" + "0" * 64,
                reason="fixture_scope_changed",
            )
        return snapshot

    monkeypatch.setattr(store, "manifest_inventory_snapshot", controlled_inventory)

    with pytest.raises(ValueError, match="claim_root_independent_scope_not_established"):
        walk.enumerate_independently(selected_packet_ref=profile_bound_ref(store, packet_ref))

    assert calls == (1 if scope_state == "unavailable" else 2)


def test_scoped_packet_walk_refuses_ownerless_packet_manifest(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas").for_tenant("tenant-a", "cell-a")
    _store, owner, prepared, packet_ref = _unfinalized_packet_owner_case(
        tmp_path,
        store=store,
    )
    unscoped_store = FileSystemCAS(store.root)
    ownerless_ref = unscoped_store.put_json(
        {
            "schema_version": "fixture.decision-packet.v1",
            "claim_ledger_v2_ref": prepared.initial_ledger_ref.model_dump(mode="json"),
            "owner": "unscoped-writer",
        },
        ArtifactWriteOptions(
            kind="scientist.decision_packet",
            media_type="application/json",
            schema=SchemaInfo(name="fixture.decision-packet", version="1"),
        ),
    )

    walk = owner.independent_walk
    assert isinstance(walk, FilesystemArtifactStoreClaimRootWalk)
    with pytest.raises(ValueError, match="claim_root_independent_scope_not_established"):
        walk.enumerate_independently(selected_packet_ref=profile_bound_ref(store, packet_ref))

    with pytest.raises(ArtifactOwnershipError):
        store.get_bytes(ownerless_ref)


@pytest.mark.parametrize("selected", ["alternate", "missing"])
def test_selected_packet_root_refuses_unestablished_default_profile(
    tmp_path: Path,
    selected: str,
) -> None:
    store, owner, prepared, legacy_ref = _unfinalized_packet_owner_case(tmp_path)
    default_ref = profile_bound_ref(store, legacy_ref)
    alternate_ref = store.put_bytes(
        store.get_bytes(legacy_ref),
        ArtifactWriteOptions(
            kind=legacy_ref.kind,
            media_type=legacy_ref.media_type,
            schema=SchemaInfo(name="fixture.decision-packet", version="2"),
        ),
        return_selected_profile=True,
    )
    assert alternate_ref.artifact_id == default_ref.artifact_id
    assert alternate_ref != default_ref
    assert store.verify(alternate_ref).ok
    requested = alternate_ref
    if selected == "missing":
        requested = default_ref.model_copy(update={"manifest_profile_sha256": "sha256:" + "0" * 64})
        assert not store.has(requested)

    refused = owner.finalize_initial_root(
        preparation_ref=prepared.preparation_ref,
        decision_packet_ref=requested,
    )

    assert isinstance(refused, ClaimLedgerIssuanceNonReceipt)
    assert refused.code == (
        "claim_root_selected_packet_view_not_established"
        if selected == "alternate"
        else "claim_root_issuance_content_mismatch"
    )
    assert store.verify(default_ref).ok
    assert isinstance(
        owner.resolve_current_for_packet(decision_packet_ref=requested),
        ClaimLedgerHeadResolutionNonReceipt,
    )


def test_stock_packet_producer_issues_the_exact_claim_root(tmp_path: Path) -> None:
    from tests._helpers.policy_bundle_views import issue_policy_edition

    owner: _RepositoryClaimLedgerOwner | None = None

    def configured_fixture_owner(store: FileSystemCAS) -> _RepositoryClaimLedgerOwner:
        nonlocal owner
        policy = _fixture_policy(store)
        owner = _RepositoryClaimLedgerOwner(
            store=store,
            policy_resolver=_FixturePolicyResolver(policy),
            root_issuer=_FixtureRootIssuer(store),
            issuance_verifier=_FixtureIssuanceVerifier(store),
            head_index_root=tmp_path / "heads",
            decision_packets=ArtifactStoreDecisionPacketRootRepository(
                store=store, verifier_provenance_ref=policy.verifier_provenance_ref
            ),
            independent_walk=FilesystemArtifactStoreClaimRootWalk(
                store=store, artifact_root=store.root
            ),
        )
        return owner

    tenant_id, cell_id = "fixture-tenant", "fixture-cell"
    edition = issue_policy_edition(
        FileSystemCAS(tmp_path / "cas"),
        tenant_id=tenant_id,
        cell_id=cell_id,
        run_id="native-exact-claim-root",
        limited=True,
        claim_owner_factory=configured_fixture_owner,
    )
    packet_ref = ArtifactRef.model_validate(edition.packet.model_dump(mode="python"))
    assert packet_ref.manifest_profile_sha256 is not None
    assert owner is not None
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        snapshot = owner.resolve_current_for_packet(decision_packet_ref=packet_ref)
        assert isinstance(snapshot, PacketBoundClaimLedgerSnapshot), snapshot
        raw_packet = owner.store.get_bytes(packet_ref)
        packet = from_canonical_bytes(raw_packet)
        historical = owner.verify_historical_packet_snapshot(snapshot=snapshot)

    assert snapshot.decision_packet_ref == packet_ref
    assert (
        snapshot.decision_packet_content_hash == "sha256:" + hashlib.sha256(raw_packet).hexdigest()
    )
    assert ArtifactRef.model_validate(packet["claim_ledger_v2_ref"]) == (
        snapshot.head.statement.ledger_artifact_ref
    )
    assert snapshot.ledger.current_claims
    assert isinstance(historical, ClaimLedgerHeadResolutionNonReceipt), historical
    assert historical.status == "rejected"
    assert historical.code == "claim_head_content_mismatch"
    assert any(
        claim.publishability is ClaimPublishability.INTERNAL_ONLY
        for claim in snapshot.ledger.current_claims
    )


@dataclass(frozen=True, slots=True)
class _MismatchedBasisEvidenceIssuer:
    store: FileSystemCAS

    def issue_exact(
        self,
        *,
        basis_ref: ArtifactRef,
        basis_content_hash: str,
        policy: _VerifiedClaimLedgerInitializationPolicy,
    ) -> ClaimLedgerRootIssuanceEvidence:
        valid = _FixtureRootIssuer(self.store).issue_exact(
            basis_ref=basis_ref,
            basis_content_hash=basis_content_hash,
            policy=policy,
        )
        payload = from_canonical_bytes(self.store.get_bytes(valid.evidence_ref))
        payload["basis_content_hash"] = "sha256:" + "0" * 64
        wrong_ref = self.store.put_bytes(
            to_canonical_bytes(payload, CHRONOLOGY_CANON_SPEC),
            ArtifactWriteOptions(
                kind=valid.evidence_ref.kind, media_type=valid.evidence_ref.media_type
            ),
        )
        return valid.model_copy(
            update={"evidence_ref": wrong_ref, "evidence_content_hash": str(wrong_ref.artifact_id)}
        )


def test_independent_verifier_rejects_exact_packet_root_with_mismatched_evidence(
    tmp_path: Path,
) -> None:
    store, owner, prepared, legacy_ref = _unfinalized_packet_owner_case(tmp_path)
    owner = replace(owner, root_issuer=_MismatchedBasisEvidenceIssuer(store))
    selected_ref = profile_bound_ref(store, legacy_ref)

    refused = owner.finalize_initial_root(
        preparation_ref=prepared.preparation_ref,
        decision_packet_ref=selected_ref,
    )

    # The owner persisted the root before the actual independent verifier refused it.
    assert any(
        store.get_manifest(artifact_id).kind
        == head_index_module.c4_profile("claim_ledger_root").kind
        for artifact_id in store.iter_artifact_ids()
    )
    assert isinstance(refused, ClaimLedgerIssuanceNonReceipt)
    assert refused.code == "claim_root_provenance_untrusted"
    assert owner.resolve_current(owner_key=prepared.owner_key).code == "claim_head_absent"


def test_selected_packet_view_without_default_packet_refuses_root_issuance(
    tmp_path: Path,
) -> None:
    store, owner, prepared, packet_ref = _unfinalized_packet_owner_case(tmp_path)
    secondary_packet_raw = to_canonical_bytes(
        {
            "schema_version": "fixture.decision-packet.v1",
            "claim_ledger_v2_ref": prepared.initial_ledger_ref.model_dump(mode="json"),
            "view_probe": "selected-packet-view-only",
        },
        CHRONOLOGY_CANON_SPEC,
    )
    default_ref = store.put_bytes(
        secondary_packet_raw,
        ArtifactWriteOptions(
            kind="fixture.non_decision_packet",
            media_type="application/json",
            schema=SchemaInfo(name="fixture.non-packet", version="1"),
        ),
    )
    selected_packet_ref = store.put_bytes(
        secondary_packet_raw,
        ArtifactWriteOptions(
            kind="scientist.decision_packet",
            media_type="application/json",
            schema=SchemaInfo(name="fixture.decision-packet", version="2"),
        ),
    )
    assert selected_packet_ref.artifact_id == default_ref.artifact_id
    assert selected_packet_ref.manifest_profile_sha256 is not None
    assert store.get_manifest(default_ref).kind == "fixture.non_decision_packet"
    assert store.get_manifest(selected_packet_ref).kind == "scientist.decision_packet"
    assert store.get_bytes(selected_packet_ref) == secondary_packet_raw
    assert store.verify(selected_packet_ref).ok

    result = owner.finalize_initial_root(
        preparation_ref=prepared.preparation_ref,
        decision_packet_ref=packet_ref,
    )

    assert isinstance(result, ClaimLedgerIssuanceNonReceipt)
    assert result.status == "not_established"
    assert result.code == "claim_root_selected_packet_view_not_established"


def test_root_inventory_refuses_wrong_filesystem_root_hiding_selected_packet_view(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    policy = _fixture_policy(store)
    packet_raw = to_canonical_bytes(
        {
            "schema_version": "fixture.decision-packet.v1",
            "claim_ledger_v2_ref": str(_ref("b", kind="scientist.claim_ledger_v2").artifact_id),
        },
        CHRONOLOGY_CANON_SPEC,
    )
    default_ref = store.put_bytes(
        packet_raw,
        ArtifactWriteOptions(
            kind="fixture.non_decision_packet",
            media_type="application/json",
            schema=SchemaInfo(name="fixture.non-packet", version="1"),
        ),
    )
    selected_packet_ref = store.put_bytes(
        packet_raw,
        ArtifactWriteOptions(
            kind="scientist.decision_packet",
            media_type="application/json",
            schema=SchemaInfo(name="fixture.decision-packet", version="1"),
        ),
    )
    assert selected_packet_ref.artifact_id == default_ref.artifact_id
    assert selected_packet_ref.manifest_profile_sha256 is not None
    wrong_root = tmp_path / "empty-unrelated-cas"
    wrong_root.mkdir()
    inventory = RepositoryClaimLedgerRootInventory(
        store=store,
        decision_packets=ArtifactStoreDecisionPacketRootRepository(
            store=store,
            verifier_provenance_ref=policy.verifier_provenance_ref,
        ),
        independent_walk=FilesystemArtifactStoreClaimRootWalk(
            store=store,
            artifact_root=wrong_root,
        ),
    )

    with pytest.raises(
        ValueError,
        match="claim_root_filesystem_identity_not_established",
    ):
        inventory.resolve_complete_roots()


def test_initial_root_issuance_returns_not_established_for_wrong_filesystem_root(
    tmp_path: Path,
) -> None:
    store, owner, prepared, packet_ref = _unfinalized_packet_owner_case(tmp_path)
    owner = replace(
        owner,
        independent_walk=FilesystemArtifactStoreClaimRootWalk(
            store=store,
            artifact_root=tmp_path / "empty-unrelated-cas",
        ),
    )

    result = owner.finalize_initial_root(
        preparation_ref=prepared.preparation_ref,
        decision_packet_ref=packet_ref,
    )

    assert isinstance(result, ClaimLedgerIssuanceNonReceipt)
    assert result.status == "not_established"
    assert result.code == "claim_root_filesystem_identity_not_established"


def test_packet_bound_snapshot_preserves_raw_ledger_and_public_eligibility(
    packet_bound_owner_case,
) -> None:
    store, owner, prepared, packet_ref, initial = packet_bound_owner_case

    snapshot = owner.resolve_current_for_packet(decision_packet_ref=packet_ref)

    assert isinstance(snapshot, head_index_module.PacketBoundClaimLedgerSnapshot)
    assert snapshot.decision_packet_ref == packet_ref
    assert snapshot.decision_packet_content_hash == str(packet_ref.artifact_id)
    assert snapshot.head == initial.new_head
    assert snapshot.ledger == _load_append_only_claim_ledger(store, prepared.initial_ledger_ref)
    assert to_canonical_bytes(snapshot.ledger, CanonSpec(forbid_floats=False)) == store.get_bytes(
        snapshot.head.statement.ledger_artifact_ref.artifact_id
    )
    assert snapshot.ledger.current_claims[0].metadata == {
        "retained_context": ["first", {"second": False}]
    }
    assert snapshot.ledger.events[0].action is ClaimLifecycleAction.CREATED
    assert snapshot.ledger.events[0].reason
    assert snapshot.ledger.events[0].metadata["publishability"] == "publishable"
    assert snapshot.public_export.audience is ClaimExportAudience.PUBLIC
    assert snapshot.public_export.claims[0].visible
    assert snapshot.public_export.metadata["lifecycle_events"] == []
    assert snapshot.current_head_projection.head_ref == snapshot.head.head_ref
    assert snapshot.current_head_projection.claim_currentness == "current"


@pytest.mark.parametrize("source", ["candidate", "prepared", "unbound_packet", "wrong_profile"])
def test_packet_bound_snapshot_rejects_sources_without_an_exact_root(
    packet_bound_owner_case, source: str
) -> None:
    store, owner, _, packet_ref, initial = packet_bound_owner_case
    if source == "wrong_profile":
        requested = packet_ref.model_copy(update={"kind": "fixture.foreign_profile"})
    else:
        if source == "unbound_packet":
            ledger_ref = initial.new_head.statement.ledger_artifact_ref
        else:
            candidate_ref = owner.persist_candidate_ledger(ledger=_claim_ledger())
            if source == "candidate":
                ledger_ref = candidate_ref
            else:
                preparation = owner.prepare_initial_ledger(
                    base_claims_ref=candidate_ref, source_artifact_refs=()
                )
                assert isinstance(preparation, PreparedClaimLedgerInitialization)
                ledger_ref = preparation.initial_ledger_ref
        requested = store.put_json(
            {"claim_ledger_v2_ref": ledger_ref.model_dump(mode="json"), "unbound": source},
            ArtifactWriteOptions(kind="scientist.decision_packet", media_type="application/json"),
        )

    result = owner.resolve_current_for_packet(decision_packet_ref=requested)

    assert isinstance(result, ClaimLedgerHeadResolutionNonReceipt)
    assert result.code == "claim_head_absent"


def test_packet_bound_snapshot_unappointed_owner_rejects_a_real_root(
    packet_bound_owner_case,
) -> None:
    store, _, _, packet_ref, _ = packet_bound_owner_case

    result = UnappointedClaimLedgerOwner(store=store).resolve_current_for_packet(
        decision_packet_ref=packet_ref
    )

    assert isinstance(result, ClaimLedgerHeadResolutionNonReceipt)
    assert result.code == "claim_head_absent"


@pytest.mark.parametrize("loss", ["missing", "substituted", "lost_view", "absent_artifact"])
def test_packet_owner_reopens_only_claims_with_lost_source_bytes(tmp_path: Path, loss: str) -> None:
    """Keep the exact ledger and packet while removing the substance of one claim."""
    from polisyos.scientist.validation.decision_validity import DecisionValidityService

    store = FileSystemCAS(tmp_path / "cas")
    options = ArtifactWriteOptions(kind="fixture.claim_evidence", media_type="text/plain")
    raw_source = b"First district: 210 on time."
    default = store.put_bytes(raw_source, options)
    target = default
    if loss == "lost_view":
        target = store.put_bytes(
            raw_source,
            ArtifactWriteOptions(
                kind=options.kind,
                media_type=options.media_type,
                schema=SchemaInfo(name="fixture.district", version="2"),
            ),
        )
        assert target.manifest_profile_sha256 and target != default
    independent = store.put_bytes(b"Other district: 190 on time.", options)
    sibling = ClaimRecord(
        claim_id="independent",
        run_id="packet-snapshot",
        claim_type=ClaimType.FACTUAL,
        text="Other district: 190 on time.",
        support_status=ClaimSupportStatus.SUPPORTED,
        publishability=ClaimPublishability.PUBLISHABLE,
        readiness_level=DecisionReadiness.RESEARCH_ARTIFACT,
        evidence_refs=[independent],
        source_attribution=["synthetic district ledger"],
    )
    owner, _, packet, first = _build_packet_bound_owner_case(
        store=store,
        head_index_root=tmp_path / "heads",
        completed_batches=DecisionValidityService(store),
        evidence_refs=(target,),
        additional_claims=(sibling,),
    )

    def current():
        snapshot = owner.resolve_current_for_packet(decision_packet_ref=packet)
        assert isinstance(snapshot, head_index_module.PacketBoundClaimLedgerSnapshot)
        assert snapshot.head == first.new_head
        return snapshot

    before = current()
    assert all(c.visible for c in before.public_export.claims)
    raw = store.get_bytes(before.head.statement.ledger_artifact_ref)
    blob, manifest = store._paths(target.artifact_id)
    member = (
        store._manifest_path_for_ref(target.artifact_id, target.manifest_profile_sha256)
        if loss == "lost_view"
        else blob
    )
    assert blob.resolve().is_relative_to(tmp_path.resolve()) and blob.stat().st_nlink == 1
    assert member.resolve().is_relative_to(tmp_path.resolve()) and member.stat().st_nlink == 1
    original = member.rename(tmp_path / "held-source")
    extra = None
    try:
        if loss == "substituted":
            blob.write_bytes(store.get_bytes(independent))
        if loss == "absent_artifact":
            extra = manifest.rename(tmp_path / "held-manifest")
        if loss != "lost_view":
            # The inventory owner cannot verify the damaged store as a whole.
            with pytest.raises(ValueError, match="bulk_cas_inventory_not_established"):
                store.iter_artifact_ids()
            refusal = owner.resolve_current_for_packet(decision_packet_ref=packet)
            assert isinstance(refusal, ClaimLedgerHeadResolutionNonReceipt)
            assert refusal.code == "claim_head_content_mismatch"
            return
        assert store.get_bytes(default) == raw_source
        assert store.verify(default).ok
        assert target.artifact_id in store.iter_artifact_ids()
        after = current()
        assert store.get_bytes(after.head.statement.ledger_artifact_ref) == raw
        assert after.ledger == before.ledger
        # Intrinsic replay is about the frozen ledger, never a present release.
        replay = owner.verify_historical_packet_snapshot(snapshot=before)
        assert replay == before.ledger
        assert after.public_export.omitted_claim_ids == ["snapshot-claim"]
        rows = {row.claim_id: row for row in after.public_export.claims}
        hidden = rows["snapshot-claim"]
        assert not hidden.visible and not hidden.text
        assert hidden.omission_reason == "claim_evidence_not_resolved"
        assert hidden.support_status == "not_evaluable"
        assert hidden.publishability == "review_required"
        assert rows["independent"] == next(
            c for c in before.public_export.claims if c.claim_id == "independent"
        )
        audience_exports: dict[str, ClaimLedgerExport] = {}
        for audience in ClaimExportAudience:
            export_before = current()
            assert export_before.head == after.head
            export = owner.export_current(
                owner_key=before.head.statement.owner_key,
                audience=audience,
            )
            assert isinstance(export, ClaimLedgerExport)
            export_after = current()
            assert export_after.head == export_before.head
            assert export_after.ledger == before.ledger
            assert store.get_bytes(export_after.head.statement.ledger_artifact_ref) == raw
            assert export.run_id == before.ledger.run_id
            assert export.audience is audience
            assert export.metadata["claim_currentness"] == "current"
            audience_exports[audience.value] = export

        assert set(audience_exports) == {audience.value for audience in ClaimExportAudience}
        assert audience_exports[ClaimExportAudience.PUBLIC.value] == after.public_export
        for audience in (
            ClaimExportAudience.REVIEWER,
            ClaimExportAudience.EXPERT,
            ClaimExportAudience.MACHINE,
        ):
            export = audience_exports[audience.value]
            rows = {row.claim_id: row for row in export.claims}
            limited = rows["snapshot-claim"]
            assert limited.visible and limited.text
            assert limited.omission_reason is None
            assert limited.support_status == "not_evaluable"
            assert limited.publishability == "review_required"
            assert "claim_evidence_not_resolved" in limited.blocked_reasons
            assert export.omitted_claim_ids == []
            assert rows["independent"] == next(
                c for c in before.public_export.claims if c.claim_id == "independent"
            )
    finally:
        original.replace(member)
        if extra is not None:
            extra.replace(manifest)
    assert current() == before


def test_packet_source_attribution_alone_cannot_keep_a_factual_release(tmp_path: Path) -> None:
    """A signed head and a source label still need exact factual evidence."""
    from polisyos.scientist.validation.decision_validity import DecisionValidityService

    store = FileSystemCAS(tmp_path / "cas")
    owner, _, packet, initial = _build_packet_bound_owner_case(
        store=store,
        head_index_root=tmp_path / "heads",
        completed_batches=DecisionValidityService(store),
        evidence_refs=(),
    )
    current = owner.resolve_current_for_packet(decision_packet_ref=packet)
    assert isinstance(current, head_index_module.PacketBoundClaimLedgerSnapshot)
    assert current.head == initial.new_head
    (record,) = current.ledger.current_claims
    assert record.source_attribution and not record.evidence_refs
    assert record.publishability == ClaimPublishability.PUBLISHABLE
    (row,) = current.public_export.claims
    assert not row.visible and row.publishability == "review_required"
    assert row.omission_reason == "claim_evidence_not_resolved"


def test_packet_bound_snapshot_reverifies_source_bytes(packet_bound_owner_case) -> None:
    store, owner, _, packet_ref, _ = packet_bound_owner_case
    blob_path, _ = store._paths(packet_ref.artifact_id)
    blob_path.write_bytes(blob_path.read_bytes() + b" ")

    result = owner.resolve_current_for_packet(decision_packet_ref=packet_ref)

    assert isinstance(result, ClaimLedgerHeadResolutionNonReceipt)
    assert result.code == "claim_head_content_mismatch"


def test_packet_bound_snapshot_rejects_a_borrowed_owner_key(packet_bound_owner_case) -> None:
    store, owner, _, packet_ref, initial = packet_bound_owner_case
    other_packet = store.put_json(
        {**json.loads(store.get_bytes(packet_ref.artifact_id)), "unissued_packet": True},
        ArtifactWriteOptions(kind="scientist.decision_packet", media_type="application/json"),
    )
    root = _read_profiled_statement(
        store=store,
        record="claim_ledger_root",
        ref=initial.new_head.statement.root_receipt_ref,
        model=ClaimLedgerRootStatement,
    )
    basis = _read_profiled_statement(
        store=store,
        record="claim_ledger_root_basis",
        ref=root.basis_ref,
        model=ClaimLedgerRootBasisStatement,
    )
    _persist_profiled_statement(
        store=store,
        record="claim_ledger_root_basis",
        value=basis.model_copy(
            update={
                "decision_packet_ref": other_packet,
                "decision_packet_content_hash": str(other_packet.artifact_id),
            }
        ),
    )

    result = owner.resolve_current_for_packet(decision_packet_ref=other_packet)

    assert isinstance(result, ClaimLedgerHeadResolutionNonReceipt)
    assert result.code == "claim_head_content_mismatch"
    assert isinstance(
        owner.resolve_current_for_packet(decision_packet_ref=packet_ref),
        head_index_module.PacketBoundClaimLedgerSnapshot,
    )


def test_historical_packet_snapshot_replays_the_real_owner(packet_bound_owner_case) -> None:
    store, owner, _, packet_ref, _ = packet_bound_owner_case
    snapshot = owner.resolve_current_for_packet(decision_packet_ref=packet_ref)

    verified = owner.verify_historical_packet_snapshot(snapshot=snapshot)

    assert verified == _load_append_only_claim_ledger(
        store, snapshot.head.statement.ledger_artifact_ref
    )
    assert isinstance(
        UnappointedClaimLedgerOwner(store=store).verify_historical_packet_snapshot(
            snapshot=snapshot
        ),
        ClaimLedgerHeadResolutionNonReceipt,
    )


def test_retained_root_replay_refuses_a_foreign_runtime_store(
    packet_bound_owner_case, tmp_path: Path
) -> None:
    store, owner, _, packet_ref, _ = packet_bound_owner_case
    snapshot = owner.resolve_current_for_packet(decision_packet_ref=packet_ref)
    assert isinstance(snapshot, PacketBoundClaimLedgerSnapshot)
    assert owner.issuance_verifier is not None

    result = owner.issuance_verifier.verify_retained_exact(
        store=FileSystemCAS(tmp_path / "foreign-cas"),
        root_receipt_ref=snapshot.head.statement.root_receipt_ref,
        root_receipt_content_hash=snapshot.head.statement.root_receipt_content_hash,
        expected_owner_key=snapshot.head.statement.owner_key,
        verifier_receipt_ref=snapshot.head.statement.issuance_verifier_receipt_ref,
        verifier_receipt_content_hash=(
            snapshot.head.statement.issuance_verifier_receipt_content_hash
        ),
    )

    assert isinstance(result, ClaimLedgerIssuanceNonReceipt)
    assert result.status == "not_established"
    assert result.code == "claim_root_issuance_not_established"


def test_historical_packet_snapshot_rejects_removed_selected_head_view(
    packet_bound_owner_case,
) -> None:
    """The real history owner refuses a missing view instead of using the default."""
    store, owner, _, packet_ref, _ = packet_bound_owner_case
    snapshot = owner.resolve_current_for_packet(decision_packet_ref=packet_ref)
    assert isinstance(snapshot, PacketBoundClaimLedgerSnapshot)
    head_ref = snapshot.head.head_ref
    # The owner-issued default remains valid if a caller strips the selector.
    # Therefore the absent explicit view below distinguishes exact-ref reads.
    assert store.get_bytes(head_ref.artifact_id) == store.get_bytes(head_ref)
    assert store.get_manifest(head_ref.artifact_id) == store.get_manifest(head_ref)
    absent_profile = next(
        f"sha256:{digit * 64}"
        for digit in "0123456789abcdef"
        if f"sha256:{digit * 64}" != head_ref.manifest_profile_sha256
        and not store.has_manifest_view(head_ref.artifact_id, f"sha256:{digit * 64}")
    )
    assert not store.has_manifest_view(head_ref.artifact_id, absent_profile)
    missing_view = head_ref.model_copy(update={"manifest_profile_sha256": absent_profile})
    assert missing_view.artifact_id == head_ref.artifact_id
    assert missing_view.kind == head_ref.kind
    assert missing_view.media_type == head_ref.media_type
    altered_head = snapshot.head.model_copy(update={"head_ref": missing_view})
    altered_snapshot = snapshot.model_copy(update={"head": altered_head})

    refused = owner.verify_historical_packet_snapshot(snapshot=altered_snapshot)

    assert isinstance(refused, ClaimLedgerHeadResolutionNonReceipt)
    assert refused.status == "rejected"
    assert refused.code == "claim_head_content_mismatch"


def test_exact_artifact_reader_rejects_removed_same_blob_view(tmp_path: Path) -> None:
    """Removing only the requested selector cannot expose the default view."""
    store = FileSystemCAS(tmp_path)
    raw = b"same content, different manifest profiles"
    default_ref = store.put_bytes(
        raw,
        ArtifactWriteOptions(
            kind="fixture.claim_profile",
            media_type="application/json",
            schema=SchemaInfo(name="fixture.claim_profile", version="1"),
        ),
    )
    selected_ref = store.put_bytes(
        raw,
        ArtifactWriteOptions(
            kind="fixture.claim_profile",
            media_type="application/json",
            schema=SchemaInfo(name="fixture.claim_profile", version="2"),
        ),
    )
    assert default_ref.artifact_id == selected_ref.artifact_id
    assert default_ref.manifest_profile_sha256 != selected_ref.manifest_profile_sha256
    assert (
        _read_exact_artifact(
            store=store,
            ref=selected_ref,
            expected_kind="fixture.claim_profile",
            expected_media_type="application/json",
        )
        == raw
    )

    present_profiles = {
        default_ref.manifest_profile_sha256,
        selected_ref.manifest_profile_sha256,
    }
    absent_profile = next(
        f"sha256:{digit * 64}"
        for digit in "0123456789abcdef"
        if f"sha256:{digit * 64}" not in present_profiles
        and not store.has_manifest_view(selected_ref.artifact_id, f"sha256:{digit * 64}")
    )
    assert not store.has_manifest_view(selected_ref.artifact_id, absent_profile)
    missing_view = selected_ref.model_copy(update={"manifest_profile_sha256": absent_profile})
    assert missing_view.artifact_id == selected_ref.artifact_id
    assert missing_view.kind == selected_ref.kind
    assert missing_view.media_type == selected_ref.media_type
    with pytest.raises((KeyError, OSError, ValueError)):
        _read_exact_artifact(
            store=store,
            ref=missing_view,
            expected_kind="fixture.claim_profile",
            expected_media_type="application/json",
        )


@pytest.mark.parametrize("forgery", ["packet", "head", "ledger", "public_eligibility"])
def test_historical_packet_snapshot_cannot_borrow_authority(
    packet_bound_owner_case, forgery: str
) -> None:
    store, owner, _, packet_ref, _ = packet_bound_owner_case
    if forgery == "public_eligibility":
        _, packet_ref, _ = _initialize_owner_from_ledger(
            owner=owner, store=store, ledger=_claim_ledger()
        )
    snapshot = owner.resolve_current_for_packet(decision_packet_ref=packet_ref)
    if forgery == "packet":
        other_packet = store.put_json(
            {"borrowed": True},
            ArtifactWriteOptions(kind="scientist.decision_packet", media_type="application/json"),
        )
        snapshot = snapshot.model_copy(
            update={
                "decision_packet_ref": other_packet,
                "decision_packet_content_hash": str(other_packet.artifact_id),
            }
        )
    elif forgery == "head":
        snapshot = snapshot.model_copy(
            update={
                "head": snapshot.head.model_copy(
                    update={
                        "head_ref": _ref("a", kind="scientist.claims.ledger_head"),
                    }
                )
            }
        )
    elif forgery == "ledger":
        ledger = snapshot.ledger.model_copy(update={"current_claims": []})
        snapshot = snapshot.model_copy(update={"ledger": ledger})
    else:
        published = snapshot.public_export.claims[0].model_copy(
            update={
                "visible": True,
                "text": snapshot.ledger.current_claims[0].text,
                "publishability": "publishable",
                "omission_reason": None,
            }
        )
        export = snapshot.public_export.model_copy(
            update={
                "claims": [published],
                "omitted_claim_ids": [],
            }
        )
        snapshot = snapshot.model_copy(update={"public_export": export})

    refused = owner.verify_historical_packet_snapshot(snapshot=snapshot)

    assert isinstance(refused, ClaimLedgerHeadResolutionNonReceipt)
    assert refused.status == "rejected"


def test_crash_after_dv_completion_keeps_claim_bridge_pending_public_freeze(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    policy = _fixture_policy(store)
    owner = _RepositoryClaimLedgerOwner(
        store=store,
        policy_resolver=_FixturePolicyResolver(policy),
        root_issuer=_FixtureRootIssuer(store),
        issuance_verifier=_FixtureIssuanceVerifier(store),
        head_index_root=tmp_path / "heads",
        decision_packets=ArtifactStoreDecisionPacketRootRepository(
            store=store,
            verifier_provenance_ref=policy.verifier_provenance_ref,
        ),
        independent_walk=FilesystemArtifactStoreClaimRootWalk(
            store=store,
            artifact_root=store.root,
        ),
    )
    _, packet_a, head_a = _initialize_owner_ledger(
        owner=owner,
        store=store,
        run_id="run-pending-a",
        claim_id="claim-pending-a",
    )
    _, packet_b, head_b = _initialize_owner_ledger(
        owner=owner,
        store=store,
        run_id="run-pending-b",
        claim_id="claim-pending-b",
    )
    transition_ref = store.put_bytes(
        b"shared completed transition",
        ArtifactWriteOptions(
            kind="chronology.epoch_transition",
            media_type="application/octet-stream",
        ),
    )
    completion_ref = store.put_bytes(
        b"shared completed transition receipt",
        ArtifactWriteOptions(
            kind="scientist.decision_validity_epoch_batch_completion",
            media_type="application/octet-stream",
        ),
    )
    verifier_ref = store.put_bytes(
        b"shared completed transition verifier",
        ArtifactWriteOptions(
            kind="chronology.epoch_transition_verifier",
            media_type="application/octet-stream",
        ),
    )
    query_ref = "sha256:" + "a" * 64
    receipt = EpochValidityBatchReceipt(
        batch_id="epoch-batch-two-owner-pending",
        transition_artifact_ref=transition_ref,
        transition_content_hash=str(transition_ref.artifact_id),
        requested_query_context_ref=query_ref,
        dependency_denominator_ref="sha256:" + "b" * 64,
        adjudication_denominator_ref="sha256:" + "c" * 64,
        verifier_provenance_ref=verifier_ref,
        completion_receipt_ref=completion_ref,
        affected_packet_refs=(
            str(packet_a.artifact_id),
            str(packet_b.artifact_id),
        ),
        targets=(
            EpochValidityBatchTarget(
                packet_ref=str(packet_a.artifact_id),
                decision_lineage_key="lineage-a",
                dependency_key="dependency-a",
                status="stale",
                reason="epoch transition affects packet A",
            ),
            EpochValidityBatchTarget(
                packet_ref=str(packet_b.artifact_id),
                decision_lineage_key="lineage-b",
                dependency_key="dependency-b",
                status="stale",
                reason="epoch transition affects packet B",
            ),
        ),
    )
    receipt_ref = store.put_json(
        receipt.model_dump(mode="json"),
        ArtifactWriteOptions(
            kind="scientist.decision_validity_epoch_batch_receipt",
            media_type="application/json",
        ),
    )
    receipt_raw = store.get_bytes(receipt_ref.artifact_id)
    evidence = PersistedEpochValidityBatchEvidence(
        batch_receipt_ref=receipt_ref,
        batch_receipt_content_hash="sha256:" + hashlib.sha256(receipt_raw).hexdigest(),
        receipt_bytes=receipt_raw,
        receipt=receipt,
    )
    mapping_ref = store.put_bytes(
        b"packet A target mapping",
        ArtifactWriteOptions(
            kind="scientist.claims.dependency_denominator",
            media_type="application/octet-stream",
        ),
    )
    _persist_claim_bridge_pending(
        store=store,
        statement=ClaimBridgePendingStatement(
            batch_receipt_ref=receipt_ref,
            batch_receipt_content_hash=evidence.batch_receipt_content_hash,
            decision_packet_ref=packet_a,
            decision_packet_content_hash=str(packet_a.artifact_id),
            requested_query_context_ref=query_ref,
            target_mapping_ref=mapping_ref,
            target_mapping_content_hash=str(mapping_ref.artifact_id),
            ordered_affected_claim_ids=("claim-pending-a",),
            expected_head_ref=head_a.new_head.head_ref,
            mapping_status="resolved",
            limitation_code=None,
        ),
    )
    owner_with_completed = replace(
        owner,
        completed_batches=_static_completed_batches(store, (evidence,)),
    )

    public_b = owner_with_completed.export_current(
        owner_key=head_b.owner_key,
        audience=ClaimExportAudience.PUBLIC,
    )

    assert isinstance(public_b, ClaimLedgerExport)
    assert public_b.metadata["claim_currentness"] == "not_established"
    assert public_b.metadata["claim_bridge_pending"] is True
    assert public_b.metadata["pending_receipt_refs"] == []
    assert public_b.metadata["pending_batch_receipt_refs"] == [str(receipt_ref.artifact_id)]
    assert public_b.metadata["pending_mapping_unresolved"] is True
    assert public_b.omitted_claim_ids == ["claim-pending-b"]
    assert public_b.claims[0].visible is False
    assert public_b.claims[0].omission_reason == "claim_target_denominator_unresolved"


def test_verified_epoch_batch_advances_one_closed_head_with_stale_event(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    dependency_ref = store.put_bytes(
        b"epoch dependency",
        ArtifactWriteOptions(
            kind="fixture.epoch-dependency",
            media_type="application/octet-stream",
        ),
    )
    policy = _fixture_policy(store)
    owner = _RepositoryClaimLedgerOwner(
        store=store,
        policy_resolver=_FixturePolicyResolver(policy),
        root_issuer=_FixtureRootIssuer(store),
        issuance_verifier=_FixtureIssuanceVerifier(store),
        head_index_root=tmp_path / "heads",
        decision_packets=ArtifactStoreDecisionPacketRootRepository(
            store=store,
            verifier_provenance_ref=policy.verifier_provenance_ref,
        ),
        independent_walk=FilesystemArtifactStoreClaimRootWalk(
            store=store,
            artifact_root=store.root,
        ),
    )
    base_ledger = _claim_ledger().model_copy(
        update={
            "claims": [
                _claim_ledger()
                .claims[0]
                .model_copy(
                    update={
                        "publishability": ClaimPublishability.PUBLISHABLE,
                        "evidence_refs": [dependency_ref],
                    }
                )
            ]
        }
    )
    base_ref = owner.persist_candidate_ledger(ledger=base_ledger)
    prepared = owner.prepare_initial_ledger(base_claims_ref=base_ref, source_artifact_refs=())
    assert isinstance(prepared, PreparedClaimLedgerInitialization)
    assert base_ref.manifest_profile_sha256 is not None
    assert prepared.initial_ledger_ref.manifest_profile_sha256 is not None
    packet_ref = store.put_json(
        {
            "schema_version": "fixture.decision-packet.v1",
            "claim_ledger_v2_ref": prepared.initial_ledger_ref.model_dump(mode="json"),
        },
        ArtifactWriteOptions(
            kind="scientist.decision_packet",
            media_type="application/json",
            schema=SchemaInfo(name="fixture.decision-packet", version="1"),
        ),
    )
    initial = owner.finalize_initial_root(
        preparation_ref=prepared.preparation_ref,
        decision_packet_ref=packet_ref,
    )
    assert isinstance(initial, ClaimLedgerHeadAdvanced)
    mapping = ClaimDependencyDenominatorResolver(
        store=store,
        registry_path=Path(
            "architecture/policy_design_case/layer3_gy_claim_dependency_field_registry.json"
        ),
    ).resolve(
        ledger_artifact_ref=prepared.initial_ledger_ref,
        batch_dependency_denominator_ref="sha256:" + "6" * 64,
        requested_dependency_keys=(str(dependency_ref.artifact_id),),
    )
    assert isinstance(mapping, tuple)
    denominator, denominator_ref, denominator_content_hash = mapping
    transition_ref = store.put_bytes(
        b"verified transition",
        ArtifactWriteOptions(
            kind="chronology.epoch_transition",
            media_type="application/octet-stream",
        ),
    )
    completion_ref = store.put_bytes(
        b"verified completion",
        ArtifactWriteOptions(
            kind="scientist.decision_validity_epoch_batch_completion",
            media_type="application/octet-stream",
        ),
    )
    verifier_ref = store.put_bytes(
        b"verified provenance",
        ArtifactWriteOptions(
            kind="chronology.epoch_transition_verifier",
            media_type="application/octet-stream",
        ),
    )
    query_ref = "sha256:" + "7" * 64
    receipt = EpochValidityBatchReceipt(
        batch_id="epoch-batch-positive-claim-owner",
        transition_artifact_ref=transition_ref,
        transition_content_hash=str(transition_ref.artifact_id),
        requested_query_context_ref=query_ref,
        dependency_denominator_ref="sha256:" + "6" * 64,
        adjudication_denominator_ref="sha256:" + "5" * 64,
        verifier_provenance_ref=verifier_ref,
        completion_receipt_ref=completion_ref,
        affected_packet_refs=(str(packet_ref.artifact_id),),
        targets=(
            EpochValidityBatchTarget(
                packet_ref=str(packet_ref.artifact_id),
                decision_lineage_key="fixture-lineage",
                dependency_key=str(dependency_ref.artifact_id),
                status="stale",
                reason="epoch advanced beyond the packet basis",
            ),
        ),
    )
    receipt_ref = store.put_json(
        receipt.model_dump(mode="json"),
        ArtifactWriteOptions(
            kind="scientist.decision_validity_epoch_batch_receipt",
            media_type="application/json",
        ),
    )
    receipt_raw = store.get_bytes(receipt_ref.artifact_id)
    verified_batch = _VerifiedCompletedEpochValidityBatch(
        evidence=PersistedEpochValidityBatchEvidence(
            batch_receipt_ref=receipt_ref,
            batch_receipt_content_hash=("sha256:" + hashlib.sha256(receipt_raw).hexdigest()),
            receipt_bytes=receipt_raw,
            receipt=receipt,
        ),
        targets=receipt.targets,
        dependency_denominator=denominator,
        target_mapping_ref=denominator_ref,
        target_mapping_content_hash=denominator_content_hash,
        mapping_status="resolved",
    )

    foreign_target_batch = replace(
        verified_batch,
        targets=(receipt.targets[0].model_copy(update={"packet_ref": "sha256:" + "8" * 64}),),
    )
    rejected = owner.advance_verified_batch(
        verified_batch=foreign_target_batch,
        decision_packet_ref=packet_ref,
    )

    assert isinstance(rejected, ClaimLifecycleBridgeNonReceipt)
    assert rejected.code == "claim_batch_evidence_rejected"
    assert owner.resolve_current(owner_key=prepared.owner_key) == initial.new_head

    prior_snapshot = owner.resolve_current_for_packet(decision_packet_ref=packet_ref)
    assert isinstance(prior_snapshot, head_index_module.PacketBoundClaimLedgerSnapshot)

    advanced = owner.advance_verified_batch(
        verified_batch=verified_batch,
        decision_packet_ref=packet_ref,
    )

    assert isinstance(advanced, ClaimLifecycleBridgeAdvanced)
    assert advanced.head_advance.prior_head_ref == initial.new_head.head_ref
    assert advanced.head_advance.new_head.statement.generation == 1
    assert (
        advanced.head_advance.new_head.statement.ledger_artifact_ref.manifest_profile_sha256
        is not None
    )
    assert advanced.bridge_result.statement.pending_ref.kind == ("scientist.claims.bridge_pending")
    assert denominator.batch_dependency_denominator_ref == receipt.dependency_denominator_ref
    assert denominator.batch_dependency_denominator_ref == "sha256:" + "6" * 64
    assert advanced.bridge_result.statement.dependency_denominator_ref == denominator_ref
    assert (
        advanced.bridge_result.statement.dependency_denominator_content_hash
        == denominator_content_hash
    )
    assert advanced.bridge_result.statement.dependency_denominator_ref.kind == (
        "scientist.claims.dependency_denominator"
    )

    dependency_profile = C4_PERSISTED_PROFILE_SPECS["claim_dependency_denominator"]
    assert dependency_profile.record == "claim_dependency_denominator"
    assert dependency_profile.kind == "scientist.claims.dependency_denominator"
    assert dependency_profile.schema_name == ("polisyos.claim-ledger.dependency-denominator.v1")
    assert dependency_profile.schema_version == "1"
    assert dependency_profile.media_type == "application/octet-stream"
    assert dependency_profile.semantic_prefix == (
        b"polisyos.claim-ledger-dependency-denominator.v1\0"
    )
    assert dependency_profile.raw_mapping_fields == (
        "schema_version",
        "registry_ref",
        "registry_content_hash",
        "claim_schema_content_hash",
        "ledger_artifact_ref",
        "ledger_raw_cas_hash",
        "batch_dependency_denominator_ref",
        "requested_dependency_keys",
        "declared_path_count",
        "observed_path_count",
        "ordered_dependency_rows",
        "ordered_affected_claim_ids",
        "denominator_hash",
        "predicate_class",
    )
    assert dependency_profile.self_field_exclusions == ("denominator_hash",)
    assert dependency_profile.binary64_decimal_paths == ()
    assert dependency_profile.canon_spec == CHRONOLOGY_CANON_SPEC

    bridge_profile = C4_PERSISTED_PROFILE_SPECS["claim_bridge_result"]
    assert bridge_profile.record == "claim_bridge_result"
    assert bridge_profile.kind == "scientist.claims.bridge_result"
    assert bridge_profile.schema_name == "polisyos.claim-ledger.bridge-result.v1"
    assert bridge_profile.schema_version == "1"
    assert bridge_profile.media_type == "application/octet-stream"
    assert bridge_profile.semantic_prefix == b"polisyos.claim-ledger-bridge-result.v1\0"
    assert bridge_profile.raw_mapping_fields == (
        "schema_version",
        "owner_key",
        "batch_receipt_ref",
        "batch_receipt_content_hash",
        "decision_packet_ref",
        "decision_packet_content_hash",
        "requested_query_context_ref",
        "pending_ref",
        "pending_content_hash",
        "dependency_denominator_ref",
        "dependency_denominator_content_hash",
        "lifecycle_result_ref",
        "lifecycle_result_content_hash",
        "prior_ledger_ref",
        "prior_ledger_content_hash",
        "next_ledger_ref",
        "next_ledger_content_hash",
        "ordered_affected_claim_ids",
        "predicate_class",
    )
    assert bridge_profile.self_field_exclusions == ()
    assert bridge_profile.binary64_decimal_paths == ()
    assert bridge_profile.canon_spec == CHRONOLOGY_CANON_SPEC

    denominator_raw = store.get_bytes(denominator_ref.artifact_id)
    assert store.verify(denominator_ref.artifact_id).ok
    assert "sha256:" + hashlib.sha256(denominator_raw).hexdigest() == str(
        denominator_ref.artifact_id
    )
    assert denominator_raw == c4_canonical_bytes("claim_dependency_denominator", denominator)
    assert (
        _read_profiled_statement(
            store=store,
            record="claim_dependency_denominator",
            ref=denominator_ref,
            model=ClaimDependencyDenominatorReceipt,
        )
        == denominator
    )
    assert denominator_content_hash == c4_semantic_digest(
        "claim_dependency_denominator",
        denominator,
    )

    bridge_ref = advanced.bridge_result.bridge_result_ref
    bridge_statement = advanced.bridge_result.statement
    bridge_raw = store.get_bytes(bridge_ref.artifact_id)
    assert store.verify(bridge_ref.artifact_id).ok
    assert "sha256:" + hashlib.sha256(bridge_raw).hexdigest() == str(bridge_ref.artifact_id)
    assert bridge_raw == c4_canonical_bytes("claim_bridge_result", bridge_statement)
    assert (
        _read_profiled_statement(
            store=store,
            record="claim_bridge_result",
            ref=bridge_ref,
            model=ClaimLifecycleBridgeResultStatement,
        )
        == bridge_statement
    )
    assert advanced.bridge_result.bridge_result_content_hash == c4_semantic_digest(
        "claim_bridge_result",
        bridge_statement,
    )

    # This is a profile-correct wrong-family ref, not reconciliation authority evidence.
    reconciliation_ref = store.put_bytes(
        b'{"profile_substitution":"runtime-reconciliation"}',
        ArtifactWriteOptions(
            kind="polisyos.epoch.transition_denominator_reconciliation_receipt",
            media_type="application/vnd.polisyos.chronology+json",
            schema=SchemaInfo(
                name="polisyos.epoch-transition-denominator-reconciliation.v1",
                version="1.0",
            ),
            canon=CanonInfo.from_spec(CanonSpec()),
        ),
    )
    assert store.verify(reconciliation_ref.artifact_id).ok
    assert reconciliation_ref.kind == (
        "polisyos.epoch.transition_denominator_reconciliation_receipt"
    )
    assert reconciliation_ref.media_type == "application/vnd.polisyos.chronology+json"
    reconciliation_manifest = store.get_manifest(reconciliation_ref.artifact_id)
    assert reconciliation_manifest.kind == reconciliation_ref.kind
    assert reconciliation_manifest.media_type == reconciliation_ref.media_type
    assert reconciliation_manifest.artifact_schema == SchemaInfo(
        name="polisyos.epoch-transition-denominator-reconciliation.v1",
        version="1.0",
    )
    assert reconciliation_manifest.canon == CanonInfo.from_spec(CanonSpec())
    assert bridge_statement.dependency_denominator_ref != reconciliation_ref
    with pytest.raises(
        ValueError,
        match="claim_profiled_statement_profile_mismatch",
    ):
        _read_profiled_statement(
            store=store,
            record="claim_dependency_denominator",
            ref=reconciliation_ref,
            model=ClaimDependencyDenominatorReceipt,
        )

    assert owner.resolve_current(owner_key=prepared.owner_key) == (advanced.head_advance.new_head)
    next_ledger = _load_append_only_claim_ledger(
        store,
        advanced.bridge_result.statement.next_ledger_ref,
    )
    assert next_ledger.events[-1].claim_id == "claim-root"
    assert next_ledger.events[-1].action is ClaimLifecycleAction.MARKED_STALE
    current_snapshot = owner.resolve_current_for_packet(decision_packet_ref=packet_ref)
    assert isinstance(current_snapshot, head_index_module.PacketBoundClaimLedgerSnapshot)
    assert current_snapshot.head == advanced.head_advance.new_head
    assert current_snapshot.head != prior_snapshot.head
    assert current_snapshot.ledger == next_ledger
    assert current_snapshot.ledger.events[:-1] == prior_snapshot.ledger.events
    assert current_snapshot.current_head_projection.head_ref == current_snapshot.head.head_ref
    assert not current_snapshot.public_export.claims[0].visible
    assert owner.verify_historical_packet_snapshot(snapshot=prior_snapshot) == prior_snapshot.ledger


def test_mixed_target_outcomes_stay_distinct_append_only(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    dependencies = tuple(
        store.put_bytes(
            f"mixed dependency {index}".encode(),
            ArtifactWriteOptions(
                kind="fixture.epoch-dependency",
                media_type="application/octet-stream",
            ),
        )
        for index in range(2)
    )
    policy = _fixture_policy(store)
    owner = _RepositoryClaimLedgerOwner(
        store=store,
        policy_resolver=_FixturePolicyResolver(policy),
        root_issuer=_FixtureRootIssuer(store),
        issuance_verifier=_FixtureIssuanceVerifier(store),
        head_index_root=tmp_path / "heads",
        decision_packets=ArtifactStoreDecisionPacketRootRepository(
            store=store,
            verifier_provenance_ref=policy.verifier_provenance_ref,
        ),
        independent_walk=FilesystemArtifactStoreClaimRootWalk(
            store=store,
            artifact_root=store.root,
        ),
    )
    ledger = ClaimLedger(
        run_id="run-mixed-targets",
        claims=[
            ClaimRecord(
                claim_id=f"claim-mixed-{index}",
                run_id="run-mixed-targets",
                claim_type=ClaimType.FACTUAL,
                text=f"Mixed target claim {index}.",
                support_status=ClaimSupportStatus.SUPPORTED,
                publishability=ClaimPublishability.PUBLISHABLE,
                readiness_level=DecisionReadiness.RESEARCH_ARTIFACT,
                evidence_refs=[dependency],
            )
            for index, dependency in enumerate(dependencies)
        ],
    )
    prepared, packet_ref, initial = _initialize_owner_from_ledger(
        owner=owner,
        store=store,
        ledger=ledger,
    )
    initial_ledger = _load_append_only_claim_ledger(store, prepared.initial_ledger_ref)
    batch = _verified_batch_for_packet(
        store=store,
        ledger_ref=prepared.initial_ledger_ref,
        packet_ref=packet_ref,
        batch_seed="d",
        targets=(
            (str(dependencies[0].artifact_id), "stale", "epoch made claim zero stale"),
            (str(dependencies[1].artifact_id), "revoked", "epoch revoked claim one"),
        ),
    )

    result = owner.advance_verified_batch(
        verified_batch=batch,
        decision_packet_ref=packet_ref,
    )

    assert isinstance(result, ClaimLifecycleBridgeAdvanced)
    assert result.head_advance.prior_head_ref == initial.new_head.head_ref
    next_ledger = _load_append_only_claim_ledger(
        store,
        result.head_advance.new_head.statement.ledger_artifact_ref,
    )
    assert next_ledger.events[: len(initial_ledger.events)] == initial_ledger.events
    appended = next_ledger.events[len(initial_ledger.events) :]
    assert [(row.claim_id, row.action) for row in appended] == [
        ("claim-mixed-0", ClaimLifecycleAction.MARKED_STALE),
        ("claim-mixed-1", ClaimLifecycleAction.INVALIDATED),
    ]
    assert [row.metadata["source_targets"][0]["status"] for row in appended] == [
        "stale",
        "revoked",
    ]
    assert [row.evidence_refs[0] for row in appended] == [
        batch.evidence.batch_receipt_ref,
        batch.evidence.batch_receipt_ref,
    ]


def test_two_sequential_batches_advance_one_claim_ledger_head_without_fork(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    dependency = store.put_bytes(
        b"sequential dependency",
        ArtifactWriteOptions(
            kind="fixture.epoch-dependency",
            media_type="application/octet-stream",
        ),
    )
    policy = _fixture_policy(store)
    owner = _RepositoryClaimLedgerOwner(
        store=store,
        policy_resolver=_FixturePolicyResolver(policy),
        root_issuer=_FixtureRootIssuer(store),
        issuance_verifier=_FixtureIssuanceVerifier(store),
        head_index_root=tmp_path / "heads",
        decision_packets=ArtifactStoreDecisionPacketRootRepository(
            store=store,
            verifier_provenance_ref=policy.verifier_provenance_ref,
        ),
        independent_walk=FilesystemArtifactStoreClaimRootWalk(
            store=store,
            artifact_root=store.root,
        ),
    )
    ledger = ClaimLedger(
        run_id="run-sequential-batches",
        claims=[
            ClaimRecord(
                claim_id="claim-sequential",
                run_id="run-sequential-batches",
                claim_type=ClaimType.FACTUAL,
                text="Sequential batches share one owner head.",
                support_status=ClaimSupportStatus.SUPPORTED,
                publishability=ClaimPublishability.PUBLISHABLE,
                readiness_level=DecisionReadiness.RESEARCH_ARTIFACT,
                evidence_refs=[dependency],
            )
        ],
    )
    prepared, packet_ref, initial = _initialize_owner_from_ledger(
        owner=owner,
        store=store,
        ledger=ledger,
    )
    gen0 = _load_append_only_claim_ledger(store, prepared.initial_ledger_ref)
    first_batch = _verified_batch_for_packet(
        store=store,
        ledger_ref=prepared.initial_ledger_ref,
        packet_ref=packet_ref,
        batch_seed="e",
        targets=((str(dependency.artifact_id), "stale", "first epoch batch"),),
    )
    first = owner.advance_verified_batch(
        verified_batch=first_batch,
        decision_packet_ref=packet_ref,
    )
    assert isinstance(first, ClaimLifecycleBridgeAdvanced)
    gen1 = _load_append_only_claim_ledger(
        store,
        first.head_advance.new_head.statement.ledger_artifact_ref,
    )
    second_batch = _verified_batch_for_packet(
        store=store,
        ledger_ref=first.head_advance.new_head.statement.ledger_artifact_ref,
        packet_ref=packet_ref,
        batch_seed="f",
        targets=((str(dependency.artifact_id), "revoked", "second epoch batch"),),
    )

    second = owner.advance_verified_batch(
        verified_batch=second_batch,
        decision_packet_ref=packet_ref,
    )

    assert isinstance(second, ClaimLifecycleBridgeAdvanced)
    assert first.head_advance.new_head.statement.generation == 1
    assert second.head_advance.new_head.statement.generation == 2
    assert first.head_advance.prior_head_ref == initial.new_head.head_ref
    assert second.head_advance.prior_head_ref == first.head_advance.new_head.head_ref
    assert second.head_advance.new_head.statement.bridge_result_refs == (
        first.bridge_result.bridge_result_ref,
        second.bridge_result.bridge_result_ref,
    )
    gen2 = _load_append_only_claim_ledger(
        store,
        second.head_advance.new_head.statement.ledger_artifact_ref,
    )
    assert gen1.events[: len(gen0.events)] == gen0.events
    assert gen2.events[: len(gen1.events)] == gen1.events
    assert [row.action for row in gen2.events[len(gen0.events) :]] == [
        ClaimLifecycleAction.MARKED_STALE,
        ClaimLifecycleAction.INVALIDATED,
    ]


def test_empty_store_first_batch_requires_verified_initial_head(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    dependency = store.put_bytes(
        b"unregistered initial dependency",
        ArtifactWriteOptions(
            kind="fixture.epoch-dependency",
            media_type="application/octet-stream",
        ),
    )
    policy = _fixture_policy(store)
    owner = _RepositoryClaimLedgerOwner(
        store=store,
        policy_resolver=_FixturePolicyResolver(policy),
        root_issuer=_FixtureRootIssuer(store),
        issuance_verifier=_FixtureIssuanceVerifier(store),
        head_index_root=tmp_path / "heads",
        decision_packets=ArtifactStoreDecisionPacketRootRepository(
            store=store,
            verifier_provenance_ref=policy.verifier_provenance_ref,
        ),
        independent_walk=FilesystemArtifactStoreClaimRootWalk(
            store=store,
            artifact_root=store.root,
        ),
    )
    ledger = ClaimLedger(
        run_id="run-head-absent",
        claims=[
            ClaimRecord(
                claim_id="claim-head-absent",
                run_id="run-head-absent",
                claim_type=ClaimType.FACTUAL,
                text="A batch cannot appoint the initial head.",
                support_status=ClaimSupportStatus.SUPPORTED,
                publishability=ClaimPublishability.PUBLISHABLE,
                readiness_level=DecisionReadiness.RESEARCH_ARTIFACT,
                evidence_refs=[dependency],
            )
        ],
    )
    base_ref = owner.persist_candidate_ledger(ledger=ledger)
    prepared = owner.prepare_initial_ledger(
        base_claims_ref=base_ref,
        source_artifact_refs=(),
    )
    assert isinstance(prepared, PreparedClaimLedgerInitialization)
    packet_ref = store.put_json(
        {
            "schema_version": "fixture.decision-packet.v1",
            "claim_ledger_v2_ref": prepared.initial_ledger_ref.model_dump(mode="json"),
        },
        ArtifactWriteOptions(
            kind="scientist.decision_packet",
            media_type="application/json",
            schema=SchemaInfo(name="fixture.decision-packet", version="1"),
        ),
    )
    batch = _verified_batch_for_packet(
        store=store,
        ledger_ref=prepared.initial_ledger_ref,
        packet_ref=packet_ref,
        batch_seed="1",
        targets=((str(dependency.artifact_id), "stale", "head is absent"),),
    )

    result = owner.advance_verified_batch(
        verified_batch=batch,
        decision_packet_ref=packet_ref,
    )

    assert isinstance(result, ClaimLifecycleBridgeNonReceipt)
    assert result.code == "claim_head_absent"
    kinds = {store.get_manifest(artifact_id).kind for artifact_id in store.iter_artifact_ids()}
    assert "scientist.claims.bridge_pending" not in kinds
    assert "scientist.claims.bridge_result" not in kinds
    assert "scientist.claims.ledger_head" not in kinds


def test_crash_after_cas_write_before_head_advance_keeps_old_head_current(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    dependency = store.put_bytes(
        b"crash-window dependency",
        ArtifactWriteOptions(
            kind="fixture.epoch-dependency",
            media_type="application/octet-stream",
        ),
    )
    policy = _fixture_policy(store)
    owner = _RepositoryClaimLedgerOwner(
        store=store,
        policy_resolver=_FixturePolicyResolver(policy),
        root_issuer=_FixtureRootIssuer(store),
        issuance_verifier=_FixtureIssuanceVerifier(store),
        head_index_root=tmp_path / "heads",
        decision_packets=ArtifactStoreDecisionPacketRootRepository(
            store=store,
            verifier_provenance_ref=policy.verifier_provenance_ref,
        ),
        independent_walk=FilesystemArtifactStoreClaimRootWalk(
            store=store,
            artifact_root=store.root,
        ),
    )
    ledger = ClaimLedger(
        run_id="run-cas-crash",
        claims=[
            ClaimRecord(
                claim_id="claim-cas-crash",
                run_id="run-cas-crash",
                claim_type=ClaimType.FACTUAL,
                text="Unreferenced CAS bytes are never current.",
                support_status=ClaimSupportStatus.SUPPORTED,
                publishability=ClaimPublishability.PUBLISHABLE,
                readiness_level=DecisionReadiness.RESEARCH_ARTIFACT,
                evidence_refs=[dependency],
            ),
            ClaimRecord(
                claim_id="claim-cas-crash-peer",
                run_id="run-cas-crash",
                claim_type=ClaimType.FACTUAL,
                text="Every sibling affected claim is restricted after interruption.",
                support_status=ClaimSupportStatus.SUPPORTED,
                publishability=ClaimPublishability.PUBLISHABLE,
                readiness_level=DecisionReadiness.RESEARCH_ARTIFACT,
                evidence_refs=[dependency],
            ),
        ],
    )
    prepared, packet_ref, initial = _initialize_owner_from_ledger(
        owner=owner,
        store=store,
        ledger=ledger,
    )
    batch = _verified_batch_for_packet(
        store=store,
        ledger_ref=prepared.initial_ledger_ref,
        packet_ref=packet_ref,
        batch_seed="2",
        targets=((str(dependency.artifact_id), "stale", "crash before pointer CAS"),),
    )
    completed_batch_owner = _static_completed_batches(store, (batch.evidence,))
    owner = replace(owner, completed_batches=completed_batch_owner)
    before_ids = {str(artifact_id) for artifact_id in store.iter_artifact_ids()}

    def _conflict_after_candidate_bytes(
        self,
        *,
        owner_key,
        expected_prior_head_ref,
        new_head,
        permit,
    ):
        del self, new_head, permit
        return ClaimLedgerHeadAdvanceConflict(
            owner_key=owner_key,
            expected_head_ref=expected_prior_head_ref,
            observed_head_ref=expected_prior_head_ref,
        )

    monkeypatch.setattr(
        _LockedClaimLedgerHeadCAS,
        "advance",
        _conflict_after_candidate_bytes,
    )

    result = owner.advance_verified_batch(
        verified_batch=batch,
        decision_packet_ref=packet_ref,
    )

    assert isinstance(result, ClaimLifecycleBridgeNonReceipt)
    assert result.code == "claim_head_conflict"
    assert owner.resolve_current(owner_key=prepared.owner_key) == initial.new_head
    new_kinds = {
        store.get_manifest(artifact_id).kind
        for artifact_id in store.iter_artifact_ids()
        if str(artifact_id) not in before_ids
    }
    assert {
        "scientist.claim_ledger_v2",
        "scientist.claims.bridge_pending",
        "scientist.claims.bridge_result",
        "scientist.claims.ledger_head",
    } <= new_kinds
    public = owner.export_current(
        owner_key=prepared.owner_key,
        audience=ClaimExportAudience.PUBLIC,
    )
    assert isinstance(public, ClaimLedgerExport)
    assert public.metadata["claim_currentness"] == "not_established"
    assert public.metadata["claim_bridge_pending"] is True
    assert public.omitted_claim_ids == ["claim-cas-crash", "claim-cas-crash-peer"]
    assert {claim.claim_id for claim in public.claims if not claim.visible} == set(
        public.omitted_claim_ids
    )
    assert all(claim.omission_reason == "claim_bridge_pending" for claim in public.claims)
    assert completed_batch_owner._test_owner_snapshot_reads
    assert all(
        snapshot.completed == (batch.evidence,)
        for snapshot in completed_batch_owner._test_owner_snapshot_reads
    )


def test_pending_batch_reconciles_new_generation_and_releases_old_freeze(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An intervening owner advance cannot leave a new generation exposed."""
    store = FileSystemCAS(tmp_path / "cas")
    dep_a = store.put_bytes(
        b"shared upstream evidence",
        ArtifactWriteOptions(
            kind="fixture.epoch-dependency", media_type="application/octet-stream"
        ),
    )
    dep_b = store.put_bytes(
        b"other upstream evidence",
        ArtifactWriteOptions(
            kind="fixture.epoch-dependency", media_type="application/octet-stream"
        ),
    )
    dep_c = store.put_bytes(
        b"independent retained evidence",
        ArtifactWriteOptions(
            kind="fixture.epoch-dependency", media_type="application/octet-stream"
        ),
    )
    dep_d = store.put_bytes(
        b"second independent retained evidence",
        ArtifactWriteOptions(
            kind="fixture.epoch-dependency", media_type="application/octet-stream"
        ),
    )
    policy = _fixture_policy(store)
    owner = _RepositoryClaimLedgerOwner(
        store=store,
        policy_resolver=_FixturePolicyResolver(policy),
        root_issuer=_FixtureRootIssuer(store),
        issuance_verifier=_FixtureIssuanceVerifier(store),
        head_index_root=tmp_path / "heads",
        decision_packets=ArtifactStoreDecisionPacketRootRepository(
            store=store, verifier_provenance_ref=policy.verifier_provenance_ref
        ),
        independent_walk=FilesystemArtifactStoreClaimRootWalk(
            store=store, artifact_root=store.root
        ),
    )
    claims = [
        ClaimRecord(
            claim_id=claim_id,
            run_id="run-generation-race",
            claim_type=ClaimType.FACTUAL,
            text=f"Claim {claim_id}",
            support_status=ClaimSupportStatus.SUPPORTED,
            publishability=ClaimPublishability.PUBLISHABLE,
            readiness_level=DecisionReadiness.RESEARCH_ARTIFACT,
            evidence_refs=refs,
        )
        for claim_id, refs in (
            ("claim-a", [dep_a]),
            ("claim-b", [dep_a]),
            ("claim-c", [dep_b]),
            ("claim-unrelated", [dep_c]),
            ("claim-still-unrelated", [dep_d]),
        )
    ]
    prepared, packet_ref, initial = _initialize_owner_from_ledger(
        owner=owner, store=store, ledger=ClaimLedger(run_id="run-generation-race", claims=claims)
    )
    batch_a = _verified_batch_for_packet(
        store=store,
        ledger_ref=prepared.initial_ledger_ref,
        packet_ref=packet_ref,
        batch_seed="a",
        targets=((str(dep_a.artifact_id), "revoked", "source revoked"),),
    )
    batch_b = _verified_batch_for_packet(
        store=store,
        ledger_ref=prepared.initial_ledger_ref,
        packet_ref=packet_ref,
        batch_seed="b",
        targets=((str(dep_b.artifact_id), "stale", "unrelated source changed"),),
    )
    owner = replace(
        owner,
        completed_batches=_static_completed_batches(store, (batch_a.evidence, batch_b.evidence)),
    )
    original_freeze = _LockedClaimLedgerHeadCAS.freeze_pending
    captured: list[ClaimLedgerExport] = []
    raced = False

    def _freeze_then_advance_other(self, *, owner_key, permit, persist_pending):
        nonlocal raced
        frozen = original_freeze(
            self, owner_key=owner_key, permit=permit, persist_pending=persist_pending
        )
        if not raced:
            raced = True
            assert isinstance(frozen, tuple)
            advanced = owner.advance_verified_batch(
                verified_batch=batch_b, decision_packet_ref=packet_ref
            )
            assert isinstance(advanced, ClaimLifecycleBridgeAdvanced)
            interim = owner.export_current(
                owner_key=prepared.owner_key, audience=ClaimExportAudience.PUBLIC
            )
            assert isinstance(interim, ClaimLedgerExport)
            captured.append(interim)
        return frozen

    monkeypatch.setattr(_LockedClaimLedgerHeadCAS, "freeze_pending", _freeze_then_advance_other)
    conflict = owner.advance_verified_batch(verified_batch=batch_a, decision_packet_ref=packet_ref)
    assert isinstance(conflict, ClaimLifecycleBridgeNonReceipt)
    assert conflict.code == "claim_head_conflict"
    assert conflict.pending is not None
    assert captured[0].metadata["pending_mapping_unresolved"] is True
    assert set(captured[0].omitted_claim_ids) == {claim.claim_id for claim in claims}
    assert all(not claim.visible for claim in captured[0].claims)

    resolver = ClaimDependencyDenominatorResolver.resolve

    def _missing_mapping(self, **kwargs):
        del self, kwargs
        return ClaimLifecycleBridgeNonReceipt(code="claim_target_denominator_unresolved")

    monkeypatch.setattr(ClaimDependencyDenominatorResolver, "resolve", _missing_mapping)
    incomplete = owner.advance_verified_batch(
        verified_batch=batch_a, decision_packet_ref=packet_ref
    )
    assert isinstance(incomplete, ClaimLifecycleBridgeNonReceipt)
    assert incomplete.code == "claim_target_denominator_unresolved"
    assert incomplete.pending is not None
    assert incomplete.pending.statement.mapping_status == "unresolved"
    limited = owner.export_current(
        owner_key=prepared.owner_key, audience=ClaimExportAudience.PUBLIC
    )
    assert isinstance(limited, ClaimLedgerExport)
    assert limited.metadata["pending_mapping_unresolved"] is True
    assert all(not claim.visible for claim in limited.claims)
    monkeypatch.setattr(ClaimDependencyDenominatorResolver, "resolve", resolver)

    assert batch_a.dependency_denominator is not None
    foreign_registry = replace(
        batch_a,
        dependency_denominator=batch_a.dependency_denominator.model_copy(
            update={"registry_content_hash": "sha256:" + "0" * 64}
        ),
    )
    refused_registry = owner.advance_verified_batch(
        verified_batch=foreign_registry, decision_packet_ref=packet_ref
    )
    assert isinstance(refused_registry, ClaimLifecycleBridgeNonReceipt)
    assert refused_registry.code == "claim_target_denominator_unresolved"
    assert refused_registry.pending is not None
    assert refused_registry.pending.statement.mapping_status == "unresolved"

    retried = owner.advance_verified_batch(verified_batch=batch_a, decision_packet_ref=packet_ref)
    assert isinstance(retried, ClaimLifecycleBridgeAdvanced)
    assert retried.head_advance.prior_head_ref != initial.new_head.head_ref
    assert retried.bridge_result.statement.ordered_affected_claim_ids == ("claim-a", "claim-b")
    assert retried.bridge_result.statement.prior_ledger_ref != prepared.initial_ledger_ref
    public = owner.export_current(owner_key=prepared.owner_key, audience=ClaimExportAudience.PUBLIC)
    assert isinstance(public, ClaimLedgerExport)
    assert public.metadata["claim_bridge_pending"] is False
    assert public.metadata["claim_currentness"] == "current"
    visible = {claim.claim_id: claim.visible for claim in public.claims}
    assert visible == {
        "claim-a": False,
        "claim-b": False,
        "claim-c": False,
        "claim-unrelated": True,
        "claim-still-unrelated": True,
    }
    ledger = _load_append_only_claim_ledger(store, retried.bridge_result.statement.next_ledger_ref)
    changed = [
        event.claim_id
        for event in ledger.events
        if event.action is not ClaimLifecycleAction.CREATED
    ]
    assert changed.count("claim-a") == 1
    assert changed.count("claim-b") == 1
    assert changed.count("claim-c") == 1
    assert "claim-unrelated" not in changed

    owner_scratch = tmp_path / "owner-scratch"
    owner_scratch.mkdir()
    small_owner = replace(
        owner, inventory_scratch_directory=owner_scratch, inventory_scratch_max_bytes=0
    )
    unavailable = small_owner.export_current(
        owner_key=prepared.owner_key, audience=ClaimExportAudience.PUBLIC
    )
    assert isinstance(unavailable, ClaimLedgerHeadResolutionNonReceipt)
    _assert_inventory_scratch_reusable(owner_scratch)
    larger_owner = replace(
        owner, inventory_scratch_directory=owner_scratch, inventory_scratch_max_bytes=8_388_608
    )
    resumed = larger_owner.export_current(
        owner_key=prepared.owner_key, audience=ClaimExportAudience.PUBLIC
    )
    assert isinstance(resumed, ClaimLedgerExport)
    assert resumed.metadata["claim_currentness"] == "current"
    _assert_inventory_scratch_reusable(owner_scratch)

    # Exercise the production service as a separate reader after two advances.
    # Its lookup must target the current ledger rather than the packet genesis.
    from polisyos.scientist.governance.continuous.lifecycle_bridge import (
        EpochClaimLifecycleBridgeService,
    )

    batch_c = _verified_batch_for_packet(
        store=store,
        ledger_ref=prepared.initial_ledger_ref,
        packet_ref=packet_ref,
        batch_seed="c",
        targets=((str(dep_c.artifact_id), "stale", "later source changed"),),
    )

    @dataclass(frozen=True)
    class _OneBatch:
        def resolve_completed_epoch_batch_evidence(self, *, batch_receipt_ref):
            assert batch_receipt_ref == batch_c.evidence.batch_receipt_ref
            return batch_c.evidence

    owner = replace(
        owner,
        completed_batches=_static_completed_batches(
            store, (batch_a.evidence, batch_b.evidence, batch_c.evidence)
        ),
    )
    assert batch_c.dependency_denominator is not None
    _persist_claim_bridge_pending(
        store=store,
        statement=ClaimBridgePendingStatement(
            batch_receipt_ref=batch_c.evidence.batch_receipt_ref,
            batch_receipt_content_hash=batch_c.evidence.batch_receipt_content_hash,
            decision_packet_ref=packet_ref,
            decision_packet_content_hash=str(packet_ref.artifact_id),
            requested_query_context_ref=batch_c.evidence.receipt.requested_query_context_ref,
            target_mapping_ref=batch_c.target_mapping_ref,
            target_mapping_content_hash=batch_c.target_mapping_content_hash,
            ordered_affected_claim_ids=batch_c.dependency_denominator.ordered_affected_claim_ids,
            expected_head_ref=retried.head_advance.new_head.head_ref,
            mapping_status="resolved",
            limitation_code=None,
        ),
    )
    legacy_pending = owner.export_current(
        owner_key=prepared.owner_key, audience=ClaimExportAudience.PUBLIC
    )
    assert isinstance(legacy_pending, ClaimLedgerExport)
    assert legacy_pending.metadata["pending_mapping_unresolved"] is True
    assert all(not claim.visible for claim in legacy_pending.claims)
    observed_sources: list[ArtifactRef] = []

    def _record_resolution(self, **kwargs):
        if kwargs["requested_dependency_keys"] == (str(dep_c.artifact_id),):
            observed_sources.append(kwargs["ledger_artifact_ref"])
        return resolver(self, **kwargs)

    monkeypatch.setattr(ClaimDependencyDenominatorResolver, "resolve", _record_resolution)
    service = EpochClaimLifecycleBridgeService(
        completed_batches=_OneBatch(),
        claim_owner=owner,
        artifacts=store,
        dependency_registry_path=Path(
            "architecture/policy_design_case/layer3_gy_claim_dependency_field_registry.json"
        ),
    )
    service_result = service.bridge_completed_batch(
        batch_receipt_ref=batch_c.evidence.batch_receipt_ref,
        decision_packet_ref=packet_ref,
        requested_query_context_ref=batch_c.evidence.receipt.requested_query_context_ref,
    )
    assert isinstance(service_result, ClaimLifecycleBridgeAdvanced)
    assert observed_sources
    assert all(
        ref == retried.head_advance.new_head.statement.ledger_artifact_ref
        for ref in observed_sources
    )
    assert service_result.bridge_result.statement.ordered_affected_claim_ids == ("claim-unrelated",)
    after_service = owner.export_current(
        owner_key=prepared.owner_key, audience=ClaimExportAudience.PUBLIC
    )
    assert isinstance(after_service, ClaimLedgerExport)
    assert after_service.metadata["claim_bridge_pending"] is False
    assert {claim.claim_id: claim.visible for claim in after_service.claims} == {
        "claim-a": False,
        "claim-b": False,
        "claim-c": False,
        "claim-unrelated": False,
        "claim-still-unrelated": True,
    }

    # An earlier execution of the same batch cannot settle a newly created
    # pending against a later head: the intervening generation may introduce
    # further dependencies and must be re-evaluated.
    later_pending = _persist_claim_bridge_pending(
        store=store,
        statement=ClaimBridgePendingStatement(
            batch_receipt_ref=batch_a.evidence.batch_receipt_ref,
            batch_receipt_content_hash=batch_a.evidence.batch_receipt_content_hash,
            decision_packet_ref=packet_ref,
            decision_packet_content_hash=str(packet_ref.artifact_id),
            requested_query_context_ref=batch_a.evidence.receipt.requested_query_context_ref,
            target_mapping_ref=batch_a.target_mapping_ref,
            target_mapping_content_hash=batch_a.target_mapping_content_hash,
            ordered_affected_claim_ids=(),
            expected_head_ref=service_result.head_advance.new_head.head_ref,
            mapping_status="unresolved",
            limitation_code="claim_target_denominator_unresolved",
        ),
    )
    refrozen = owner.export_current(
        owner_key=prepared.owner_key, audience=ClaimExportAudience.PUBLIC
    )
    assert isinstance(refrozen, ClaimLedgerExport)
    assert refrozen.metadata["pending_mapping_unresolved"] is True
    assert str(later_pending.pending_ref.artifact_id) in refrozen.metadata["pending_receipt_refs"]
    assert all(not claim.visible for claim in refrozen.claims)


def test_claim_inventory_cursor_retains_integrity_and_custom_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Use bounded stock inventory and preserve explicitly overridden stores."""
    from polisyos.core.artifacts import ArtifactIntegrityError

    store = FileSystemCAS(tmp_path / "cas")
    refs = [
        store.put_bytes(
            f"claim dependency {i}".encode(),
            ArtifactWriteOptions(kind="fixture.claim-dependency", media_type="text/plain"),
        )
        for i in range(3)
    ]
    assert (
        list(head_index_module._iter_complete_claim_store_ids(store)) == store.iter_artifact_ids()
    )
    scratch = tmp_path / "bounded-scratch"
    scratch.mkdir()
    assert (
        list(
            head_index_module._iter_complete_claim_store_ids(
                store, scratch_directory=scratch, scratch_max_bytes=1_048_576
            )
        )
        == store.iter_artifact_ids()
    )
    assert list(scratch.iterdir()) == []
    with pytest.raises(ArtifactIntegrityError):
        next(
            head_index_module._iter_complete_claim_store_ids(
                store, scratch_directory=scratch, scratch_max_bytes=0
            )
        )
    assert list(scratch.iterdir()) == []
    original = store.iter_artifact_ids
    calls: list[str] = []

    def overridden_ids():
        calls.append("legacy")
        return original()

    def forbidden_cursor(**kwargs):
        del kwargs
        raise AssertionError("custom inventory must keep its own dispatch")

    with monkeypatch.context() as custom:
        custom.setattr(store, "iter_artifact_ids", overridden_ids)
        custom.setattr(store, "_iter_verified_artifact_ids", forbidden_cursor)
        assert list(head_index_module._iter_complete_claim_store_ids(store)) == original()
        with pytest.raises(ValueError, match="claim_inventory_scratch_policy_not_supported"):
            list(head_index_module._iter_complete_claim_store_ids(store, scratch_max_bytes=4096))
    assert calls == ["legacy"]

    blob_path = store._member_path(refs[-1].artifact_id, "blob", None)
    blob_path.write_bytes(b"corrupted blob")
    cursor = head_index_module._iter_complete_claim_store_ids(store)
    with pytest.raises(ArtifactIntegrityError):
        next(cursor)


def test_claim_current_head_reads_stock_inventory_through_registered_runtime_guard(
    packet_bound_owner_case, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Resolve the live packet head through the runtime's registered stock CAS binding."""
    import polisyos.runtime.http.resilience as resilience_module
    from polisyos.runtime.http.resilience import (
        GuardedDependencyProxy,
        build_runtime_cas_guard,
        guard_runtime_cas,
    )

    store, owner, prepared, packet_ref, _ = packet_bound_owner_case
    guarded_store = guard_runtime_cas(store)
    guarded_owner = replace(owner, store=guarded_store)
    resolved_owner_key = guarded_owner._resolve_owner_key_for_packet(decision_packet_ref=packet_ref)
    assert resolved_owner_key == prepared.owner_key
    current = owner.resolve_current(owner_key=prepared.owner_key)
    assert isinstance(current, PersistedClaimLedgerHead)
    projection = head_index_module._resolve_claim_pending_projection(
        store=guarded_store,
        current=current,
        observed_batches=None,
    )
    assert projection.active_pendings == ()
    assert projection.unresolved_mapping is True

    # If the backend changes after the first provisional item, the runtime
    # cursor must refuse exhaustion and the Claim consumer must publish no head.
    original_consume = resilience_module._consume_guarded_verified_inventory_cursor
    mutations: list[ArtifactRef] = []

    def mutate_during_consumption(proxy, request):
        first = True
        consume_artifact_id = request.consume_artifact_id

        def consume_then_mutate(artifact_id):
            nonlocal first
            consume_artifact_id(artifact_id)
            if first:
                first = False
                mutations.append(
                    store.put_bytes(
                        b"concurrent inventory mutation",
                        ArtifactWriteOptions(
                            kind="fixture.concurrent-claim-inventory", media_type="text/plain"
                        ),
                    )
                )

        return original_consume(
            proxy,
            replace(request, consume_artifact_id=consume_then_mutate),
        )

    with monkeypatch.context() as mutation_patch:
        mutation_patch.setattr(
            resilience_module,
            "_consume_guarded_verified_inventory_cursor",
            mutate_during_consumption,
        )
        incomplete = guarded_owner._resolve_owner_key_for_packet(decision_packet_ref=packet_ref)
    assert isinstance(incomplete, ClaimLedgerHeadResolutionNonReceipt)
    assert incomplete.status == "rejected"
    assert len(mutations) == 1

    # A merely guarded proxy is insufficient. It must be the proxy registered
    # against this exact stock FileSystemCAS and guard by runtime composition.
    unregistered = GuardedDependencyProxy(target=store, guard=build_runtime_cas_guard())
    unregistered_owner = replace(owner, store=unregistered)
    refused = unregistered_owner._resolve_owner_key_for_packet(decision_packet_ref=packet_ref)
    assert isinstance(refused, ClaimLedgerHeadResolutionNonReceipt)
    assert refused.status == "rejected"


def test_claim_root_rejects_same_named_local_guard_adapter(packet_bound_owner_case) -> None:
    """A matching display name cannot qualify a local adapter as the runtime guard."""
    from polisyos.runtime.http.resilience import guard_runtime_cas

    store, owner, _prepared, _packet_ref, _initial = packet_bound_owner_case
    guarded_store = guard_runtime_cas(store)

    class ShadowProxy:
        def __init__(self, delegate: object) -> None:
            self._delegate = delegate

        def __getattr__(self, name: str) -> object:
            return getattr(self._delegate, name)

    ShadowProxy.__name__ = "GuardedDependencyProxy"
    ShadowProxy.__module__ = "polisyos.runtime.http.resilience"
    shadow = ShadowProxy(guarded_store)
    assert type(shadow).__name__ == "GuardedDependencyProxy"
    assert type(shadow).__module__ == "polisyos.runtime.http.resilience"

    with pytest.raises(ValueError, match="claim_root_independent_scope_not_established"):
        replace(owner.independent_walk, store=shadow).enumerate_independently()
    guarded_store.close()


def test_guarded_claim_root_walk_can_verify_foreign_only_packet_omission(
    tmp_path: Path,
) -> None:
    """The registered guard retains tenant context for omitted-view checks."""
    from polisyos.runtime.http.resilience import guard_runtime_cas

    backend = FileSystemCAS(tmp_path / "cas").with_ambient_ownership_enforcement()
    with tenant_scope(None, tenant_id="tenant-b", cell_id="cell-b"):
        backend.put_bytes(
            b"{}",
            ArtifactWriteOptions(
                kind="scientist.decision_packet",
                media_type="application/json",
            ),
        )
    guarded = guard_runtime_cas(backend)
    walk = FilesystemArtifactStoreClaimRootWalk(store=guarded, artifact_root=backend.root)
    try:
        with tenant_scope(None, tenant_id="tenant-a", cell_id="cell-a"):
            assert walk.enumerate_independently() == ()
    finally:
        guarded.close()


def test_claim_root_censuses_honor_verified_inventory_budget(
    packet_bound_owner_case, tmp_path: Path
) -> None:
    """All three root scans use the complete cursor and fail closed on scratch exhaustion."""
    from polisyos.core.artifacts import ArtifactIntegrityError

    store, owner, prepared, packet_ref, initial = packet_bound_owner_case
    repository = owner.decision_packets
    independent = owner.independent_walk
    assert isinstance(repository, ArtifactStoreDecisionPacketRootRepository)
    assert independent is not None
    scratch = tmp_path / "root-inventory-scratch"
    scratch.mkdir()
    small_repository = replace(
        repository, inventory_scratch_directory=scratch, inventory_scratch_max_bytes=0
    )
    with pytest.raises(ArtifactIntegrityError):
        small_repository.resolve_owner_snapshot()

    root = _read_profiled_statement(
        store=store,
        record="claim_ledger_root",
        ref=initial.new_head.statement.root_receipt_ref,
        model=ClaimLedgerRootStatement,
    )
    assert isinstance(root, ClaimLedgerRootStatement)
    rows = repository.resolve_owner_snapshot().statement.ordered_rows
    row = next(row for row in rows if row.ledger_artifact_ref == prepared.initial_ledger_ref)
    inventory = RepositoryClaimLedgerRootInventory(
        store=store,
        decision_packets=repository,
        independent_walk=independent,
        issuance_evidence=_RetainedRootEvidenceIndex(
            prepared.initial_ledger_ref, root.issuance_evidence_ref
        ),
        inventory_scratch_directory=scratch,
        inventory_scratch_max_bytes=0,
    )
    with pytest.raises(ArtifactIntegrityError):
        inventory._assessment_for(row)

    small_owner = replace(owner, inventory_scratch_directory=scratch, inventory_scratch_max_bytes=0)
    refused = small_owner.resolve_current_for_packet(decision_packet_ref=packet_ref)
    assert isinstance(refused, ClaimLedgerHeadResolutionNonReceipt)
    large_owner = replace(small_owner, inventory_scratch_max_bytes=8_388_608)
    snapshot = large_owner.resolve_current_for_packet(decision_packet_ref=packet_ref)
    assert isinstance(snapshot, PacketBoundClaimLedgerSnapshot)
    _assert_inventory_scratch_reusable(scratch)


def test_claim_pending_checkpoint_rechecks_restored_consumer_state(
    packet_bound_owner_case, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from polisyos.scientist.evidence.claims._pending_checkpoint import ClaimPendingCheckpointStore

    store, owner, prepared, packet_ref, initial = packet_bound_owner_case
    ledger = _load_append_only_claim_ledger(store, prepared.initial_ledger_ref)
    dependency = ledger.current_claims[0].evidence_refs[0]
    batch = _verified_batch_for_packet(
        store=store,
        ledger_ref=prepared.initial_ledger_ref,
        packet_ref=packet_ref,
        batch_seed="d",
        targets=((str(dependency.artifact_id), "stale", "checkpoint source changed"),),
    )
    assert batch.dependency_denominator is not None
    _persist_claim_bridge_pending(
        store=store,
        statement=ClaimBridgePendingStatement(
            batch_receipt_ref=batch.evidence.batch_receipt_ref,
            batch_receipt_content_hash=batch.evidence.batch_receipt_content_hash,
            decision_packet_ref=packet_ref,
            decision_packet_content_hash=str(packet_ref.artifact_id),
            requested_query_context_ref=batch.evidence.receipt.requested_query_context_ref,
            target_mapping_ref=batch.target_mapping_ref,
            target_mapping_content_hash=batch.target_mapping_content_hash,
            ordered_affected_claim_ids=batch.dependency_denominator.ordered_affected_claim_ids,
            expected_head_ref=initial.new_head.head_ref,
            mapping_status="resolved",
            limitation_code=None,
        ),
    )
    owner = replace(owner, completed_batches=_static_completed_batches(store, (batch.evidence,)))
    baseline = owner.export_current(
        owner_key=prepared.owner_key, audience=ClaimExportAudience.PUBLIC
    )
    assert isinstance(baseline, ClaimLedgerExport)
    directory = tmp_path / "pending-checkpoints"
    directory.mkdir(mode=0o700)
    checkpoint_owner = replace(
        owner,
        inventory_scratch_directory=directory,
        inventory_scratch_max_bytes=8_388_608,
        pending_checkpoint_policy=head_index_module.ClaimPendingCheckpointPolicy(
            directory=directory,
            max_bytes=1_048_576,
            minimum_free_bytes=3 * 1024**3,
            checkpoint_interval=1,
        ),
    )
    original_commit = ClaimPendingCheckpointStore.commit

    def crash_after_saved_pending(self, *args, **kwargs):
        state = original_commit(self, *args, **kwargs)
        if state.pending_count:
            raise RuntimeError("injected checkpoint crash")
        return state

    with monkeypatch.context() as patch:
        patch.setattr(ClaimPendingCheckpointStore, "commit", crash_after_saved_pending)
        interrupted = checkpoint_owner.export_current(
            owner_key=prepared.owner_key, audience=ClaimExportAudience.PUBLIC
        )
    assert isinstance(interrupted, ClaimLedgerHeadResolutionNonReceipt)
    resumed = checkpoint_owner.export_current(
        owner_key=prepared.owner_key, audience=ClaimExportAudience.PUBLIC
    )
    assert resumed == baseline

    slot = "claim-" + hashlib.sha256(prepared.owner_key.model_dump_json().encode()).hexdigest()
    database = directory / slot / "checkpoint.sqlite3"
    import sqlite3

    with sqlite3.connect(database) as db:
        removed = db.execute(
            "SELECT artifact_id, payload_bytes FROM pending_entries ORDER BY artifact_id LIMIT 1"
        ).fetchone()
        assert removed is not None
        db.execute("DELETE FROM pending_entries WHERE artifact_id = ?", (removed[0],))
        db.execute(
            "UPDATE checkpoint_state SET pending_count = pending_count - 1, "
            "pending_payload_bytes = pending_payload_bytes - ?",
            (removed[1],),
        )
    corrupt = checkpoint_owner.export_current(
        owner_key=prepared.owner_key, audience=ClaimExportAudience.PUBLIC
    )
    assert isinstance(corrupt, ClaimLedgerHeadResolutionNonReceipt)
