"""Canonical origin, exact signatures and owner impact meet at strict intake."""

from pathlib import Path

import pytest


def test_empty_production_owner_retains_verifier_and_reconciliation_refusals(
    tmp_path: Path,
) -> None:
    from polisyos.core import artifacts
    from polisyos.runtime.quality.epoch_transition_verification import (
        build_epoch_decision_validity_owner,
    )

    store = artifacts.FileSystemCAS(tmp_path / "cas")
    owner = build_epoch_decision_validity_owner(store=store)
    ref = store.put_bytes(
        b"marker", artifacts.ArtifactWriteOptions(kind="test.transition", media_type="text/plain")
    )
    with pytest.raises(ValueError, match=r"^verifier_not_configured$"):
        owner.admit_epoch_validity_batch(
            transition_artifact_ref=ref,
            requested_query_context_ref="sha256:" + "a" * 64,
        )
    with pytest.raises(ValueError, match=r"^epoch_denominator_reconciliation_unavailable$"):
        owner._epoch_denominator_reconciliation_reader.resolve_exact(handle=None)
    assert owner.state_generation() == 0


def test_canonical_transition_reaches_strict_batch_and_replays_frozen_impact(
    tmp_path: Path,
) -> None:
    from polisyos.runtime.quality.epoch_transition_verification import (
        build_epoch_decision_validity_owner,
    )
    from tests.unit.runtime.quality.test_epoch_transition_origin import _producer_fixture
    from tests.unit.scientist.validation.test_decision_validity_service import (
        _register_reconciliation_packet,
    )

    producer, origins, profiles, fixture, _repository, kwargs = _producer_fixture(
        tmp_path, authority_purpose="decision_validity_epoch_transition", disposition="invalidate"
    )
    produced = producer.produce_and_persist(**kwargs)
    target = producer._dependency_inventory.resolve_complete_epoch_dependencies(
        authority_purpose=kwargs["authority_purpose"],
        requested_query_context_ref=kwargs["requested_query_context_ref"],
    ).target_refs[0]
    owner = build_epoch_decision_validity_owner(store=fixture.store, origins=origins)
    packet = _register_reconciliation_packet(
        owner,
        fixture.store,
        dependency_key="epoch::canonical-target",
        dependency_artifact_id=str(target.artifact_id),
        lineage_key="canonical-packet",
    )
    receipt = owner.admit_epoch_validity_batch(
        transition_artifact_ref=produced.transition_artifact_ref,
        requested_query_context_ref=kwargs["requested_query_context_ref"],
    )
    assert receipt.affected_packet_refs == (packet,)
    assert receipt.targets[0].status.value == "stale"
    assert owner.read_current_projection(packet).status.value == "stale"
    _register_reconciliation_packet(
        owner,
        fixture.store,
        dependency_key="epoch::late-target",
        dependency_artifact_id=str(target.artifact_id),
        lineage_key="late-packet",
    )
    assert (
        owner.admit_epoch_validity_batch(
            transition_artifact_ref=produced.transition_artifact_ref,
            requested_query_context_ref=kwargs["requested_query_context_ref"],
        )
        == receipt
    )
    profiles.signature_valid = False
    with pytest.raises(ValueError, match=r"^signature_unverified$"):
        owner.admit_epoch_validity_batch(
            transition_artifact_ref=produced.transition_artifact_ref,
            requested_query_context_ref=kwargs["requested_query_context_ref"],
        )


def test_exact_signed_transition_without_canonical_origin_cannot_mutate_owner(
    tmp_path: Path,
) -> None:
    from polisyos.runtime.quality.epoch_transition_origin import FileEpochTransitionOriginOwner
    from polisyos.runtime.quality.epoch_transition_verification import (
        build_epoch_decision_validity_owner,
    )
    from tests.unit.runtime.quality.test_epoch_transition_origin import _producer_fixture

    producer, _, profiles, fixture, repository, kwargs = _producer_fixture(
        tmp_path, authority_purpose="decision_validity_epoch_transition", disposition="invalidate"
    )
    produced = producer.produce_and_persist(**kwargs)
    foreign = FileEpochTransitionOriginOwner(
        root=tmp_path / "foreign",
        artifacts=fixture.store,
        signed_artifacts=repository,
        signing_profiles=profiles,
    )
    owner = build_epoch_decision_validity_owner(store=fixture.store, origins=foreign)
    with pytest.raises(ValueError, match=r"^signature_unverified$"):
        owner.admit_epoch_validity_batch(
            transition_artifact_ref=produced.transition_artifact_ref,
            requested_query_context_ref=kwargs["requested_query_context_ref"],
        )
    assert owner.state_generation() == 0


def test_staleness_reader_reopens_signed_scoped_batch_and_refuses_another_view(
    tmp_path: Path,
) -> None:
    from polisyos.core import artifacts, canon, security
    from polisyos.core.contracts.decision_validity import (
        DecisionBasisSection,
        DecisionDependencyKind,
        DecisionDependencyRef,
        DecisionValidityEnvelope,
        DecisionValidityEvaluation,
        DecisionValidityStatus,
        EpochDenominatorReconciliationAdmissionBinding,
    )
    from polisyos.runtime.quality.epoch_transition_verification import (
        build_epoch_decision_validity_owner,
    )
    from polisyos.scientist.validation.decision_validity import _EPOCH_IMPACT_SNAPSHOT_CANON
    from tests.unit.runtime.quality.test_epoch_transition_origin import _producer_fixture

    tenant_id = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    cell_id = "018f47a0-0000-7000-8000-000000000001"
    store = artifacts.FileSystemCAS(tmp_path / "cas").for_tenant(tenant_id, cell_id)
    with security.tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        producer, origins, profiles, _history, _signed, kwargs = _producer_fixture(
            tmp_path,
            store=store,
            authority_purpose="decision_validity_epoch_transition",
            disposition="invalidate",
        )
        produced = producer.produce_and_persist(**kwargs)
        target = producer._dependency_inventory.resolve_complete_epoch_dependencies(
            authority_purpose=kwargs["authority_purpose"],
            requested_query_context_ref=kwargs["requested_query_context_ref"],
        ).target_refs[0]
        envelope = DecisionValidityEnvelope(
            decision_lineage_key="source-epoch-staleness-read",
            policy_fingerprint="metered-run-boundary",
            knowledge_basis=DecisionBasisSection(
                dependencies=[
                    DecisionDependencyRef(
                        key=str(target.artifact_id),
                        kind=DecisionDependencyKind.SEMANTIC_EPOCH,
                        artifact_id=str(target.artifact_id),
                    )
                ],
            ),
        )
        baseline = DecisionValidityEvaluation(
            decision_lineage_key=envelope.decision_lineage_key,
            status=DecisionValidityStatus.ACTIVE,
        )
        payload = {
            "schema_version": "3.4",
            "decision_validity_envelope": envelope.model_dump(mode="json"),
            "decision_validity_baseline": baseline.model_dump(mode="json"),
        }
        packet = store.put_json(
            payload,
            artifacts.ArtifactWriteOptions(
                kind="scientist.decision_packet", media_type="application/json"
            ),
            return_selected_profile=True,
        )
        same_bytes_other_profile = store.put_json(
            payload,
            artifacts.ArtifactWriteOptions(
                kind=packet.kind,
                media_type=packet.media_type,
                schema=artifacts.SchemaInfo(
                    name="unbound.scientist.decision_packet", version="1.0"
                ),
            ),
            return_selected_profile=True,
        )
        assert packet.artifact_id == same_bytes_other_profile.artifact_id
        assert packet.manifest_profile_sha256 != same_bytes_other_profile.manifest_profile_sha256

        owner = build_epoch_decision_validity_owner(store=store, origins=origins)
        owner.register_decision_packet(
            packet_ref=str(packet.artifact_id),
            envelope=envelope,
            baseline=baseline,
            selected_packet_ref=packet,
        )
        receipt = owner.admit_epoch_validity_batch(
            transition_artifact_ref=produced.transition_artifact_ref,
            requested_query_context_ref=kwargs["requested_query_context_ref"],
        )
        assert receipt.affected_packet_refs == (str(packet.artifact_id),)
        generation = owner.state_generation()
        reader = owner._epoch_transition_verifier
        selected = reader.read_staleness_transition(
            decision_packet_ref=packet,
            transition_artifact_ref=produced.transition_artifact_ref,
            requested_query_context_ref=kwargs["requested_query_context_ref"],
        )
        assert selected.status is DecisionValidityStatus.STALE
        assert (
            selected.dependencies.denominator_ref == selected.transition.dependency_denominator_ref
        )
        assert selected.transition.current_epoch_ref == _history.current.epoch_ref
        assert (
            reader.read_staleness_transition(
                decision_packet_ref=same_bytes_other_profile,
                transition_artifact_ref=produced.transition_artifact_ref,
                requested_query_context_ref=kwargs["requested_query_context_ref"],
            )
            is None
        )
        profiles.signature_valid = False
        assert (
            reader.read_staleness_transition(
                decision_packet_ref=packet,
                transition_artifact_ref=produced.transition_artifact_ref,
                requested_query_context_ref=kwargs["requested_query_context_ref"],
            )
            is None
        )

        profiles.signature_valid = True
        (binding,) = owner._state.list_epoch_reconciliation_admission_bindings()
        wrong_denominator = EpochDenominatorReconciliationAdmissionBinding.build(
            batch_id=binding.batch_id,
            transition_artifact_ref=binding.transition_artifact_ref,
            transition_content_hash=binding.transition_content_hash,
            requested_query_context_ref=binding.requested_query_context_ref,
            decision_impact_denominator_ref="sha256:" + "0" * 64,
            scientist_snapshot_ref=binding.scientist_snapshot_ref,
            scientist_snapshot_content_hash=binding.scientist_snapshot_content_hash,
            verifier_provenance_ref=binding.verifier_provenance_ref,
            reconciliation_receipt_ref=binding.reconciliation_receipt_ref,
            reconciliation_receipt_content_hash=binding.reconciliation_receipt_content_hash,
        )
        path = owner._state._epoch_reconciliation_admissions / (
            f"{owner._state.make_key(binding.batch_id)}.json"
        )
        path.write_bytes(
            canon.to_canonical_bytes(
                wrong_denominator.model_dump(mode="json"),
                _EPOCH_IMPACT_SNAPSHOT_CANON,
            )
        )
        assert owner._state.load_epoch_reconciliation_admission_binding(binding.batch_id) == (
            wrong_denominator
        )
        assert (
            reader.read_staleness_transition(
                decision_packet_ref=packet,
                transition_artifact_ref=produced.transition_artifact_ref,
                requested_query_context_ref=kwargs["requested_query_context_ref"],
            )
            is None
        )
        assert owner.state_generation() == generation
