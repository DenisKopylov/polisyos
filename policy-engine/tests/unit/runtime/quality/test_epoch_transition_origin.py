"""Canonical execution origin is separate from exact transition signature evidence."""

from __future__ import annotations

import importlib
import importlib.util
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from polisyos.common.canonical_profile import CanonicalProfileRefusalError
from polisyos.core import artifacts, contracts, security
from polisyos.core.artifacts.signed_evidence import FileSystemSignedArtifactEvidenceRepository

if TYPE_CHECKING:
    from polisyos.runtime.quality.semantic_epoch import EpochResolutionQuery


def _module():
    name = "polisyos.runtime.quality.epoch_transition_origin"
    assert importlib.util.find_spec(name) is not None, "canonical execution origin owner missing"
    return importlib.import_module(name)


def _producer_fixture(
    tmp_path: Path,
    *,
    with_owner: bool = True,
    authority_purpose: str = "decision_validity",
    disposition: str | None = None,
    store: artifacts.FileSystemCAS | None = None,
    trusted_signer: bool = True,
    with_chronology_projection: bool = False,
    targets: tuple[artifacts.ArtifactRef, ...] | None = None,
    incident_child_ref: artifacts.ArtifactRef | None = None,
    requested_query_context_ref: str | None = None,
    native_query: EpochResolutionQuery | None = None,
):
    module = _module()
    from polisyos.runtime.quality import epoch_validity_cascade as cascade
    from tests.unit.runtime.quality.test_epoch_validity_cascade import (
        _ref,
        _transition_history_adapter,
        _transition_history_fixture,
    )

    fixture = _transition_history_fixture(
        tmp_path,
        authority_purpose=authority_purpose,
        store=store,
        with_chronology_projection=with_chronology_projection,
        requested_query_context_ref=requested_query_context_ref,
        native_query=native_query,
    )
    if targets is None:
        targets = (
            fixture.store.put_bytes(
                b"isolated-test-target",
                artifacts.ArtifactWriteOptions(
                    kind="test.epoch_target", media_type="application/octet-stream"
                ),
            ),
        )
    coordinates = tuple((fixture.previous_ref, target) for target in targets)
    if incident_child_ref is not None:
        coordinates += ((targets[0], incident_child_ref),)
    edges = tuple(
        cascade.EpochDependencyEdge(
            source_ref=source,
            target_ref=target,
            relation="invalidates",
            authority_purpose=authority_purpose,
        )
        for source, target in coordinates
    )
    graph = cascade.EpochDependencyGraph(
        edges=edges,
        denominator_ref=cascade._semantic_hash(
            "polisyos.epoch.dependency-graph.v1", {"edges": edges}
        ),
    )
    dependencies = cascade.EpochDependencyDenominatorReceipt(
        denominator_ref=cascade.epoch_dependency_outer_denominator_ref(
            certificate_bindings=(), dependency_graph=graph
        ),
        certificate_bindings=(),
        dependency_graph=graph,
        target_refs=tuple(
            sorted(
                (target for _, target in coordinates),
                key=artifacts.artifact_ref_identity_key,
            )
        ),
        predicate_class="independently_reconciled",
    )
    events = ()
    owners = ()
    if disposition is not None:
        target = targets[0]
        if incident_child_ref is not None:
            from polisyos.scientist.governance.continuous.monitors import (
                GovernanceMonitorEvent,
                IncidentPerturbation,
                persist_governance_monitor_event,
            )

            report_ref = fixture.store.put_bytes(
                b"isolated incident report",
                artifacts.ArtifactWriteOptions(
                    kind="test.incident_report", media_type="application/octet-stream"
                ),
            )
            monitor = persist_governance_monitor_event(
                fixture.store,
                GovernanceMonitorEvent(
                    event_id="selected-profile-incident",
                    decision_packet_ref=target,
                    event_type="incident",
                    severity="warning",
                    reason="Incident on the selected profile.",
                    observed_epoch_ref=fixture.previous.epoch_ref,
                    perturbation=IncidentPerturbation(incident_report_ref=report_ref),
                ),
            )
            cascade.persist_advisory_perturbation_event(
                store=fixture.store, persisted_monitor_event=monitor
            )
            event = cascade.advisory_perturbation_from_monitor_event(monitor)
        else:
            event_ref = fixture.store.put_bytes(
                b"isolated-advisory-event",
                artifacts.ArtifactWriteOptions(
                    kind="test.monitor_event", media_type="application/octet-stream"
                ),
            )
            event = cascade.AdvisoryPerturbationEvent(
                event_ref=event_ref,
                target_ref=target,
                source_class="incident",
                scope="dependency_descendants",
                event_kind="invalidate",
                authority_purpose=authority_purpose,
                observed_epoch_ref=fixture.previous.epoch_ref,
            )
        owner_ref = fixture.store.put_bytes(
            b"isolated-owner-result",
            artifacts.ArtifactWriteOptions(
                kind="test.owner_disposition", media_type="application/octet-stream"
            ),
        )
        events = (event,)
        owners = (
            cascade.OwnerAdjudicatedTargetDisposition(
                target_ref=target,
                event_ref=event.event_ref,
                disposition=disposition,
                owner_evidence_ref=owner_ref,
                owner_evidence_content_hash=str(owner_ref.artifact_id),
                authority_purpose=authority_purpose,
                predicate_class="independently_reconciled",
            ),
        )
    adjudications = cascade.EpochPerturbationAdjudicationReceipt(
        denominator_ref=cascade._semantic_hash(
            "polisyos.epoch.perturbation-adjudication-denominator.v1",
            {"advisory_events": events, "owner_dispositions": owners},
        ),
        advisory_events=events,
        owner_dispositions=owners,
        predicate_class="independently_reconciled",
    )

    class IsolatedInputs:
        """Test-controlled denominator; not a production completeness witness."""

        def resolve_complete_epoch_dependencies(self, **kwargs):
            return dependencies

        def resolve_complete_owner_adjudications(self, **kwargs):
            return adjudications

    key = Ed25519PrivateKey.generate()
    signer = artifacts.Ed25519Signer(key)
    verifier = artifacts.Ed25519Verifier(strict_identity=True)
    verifier.add_trusted_key(
        key.public_key() if trusted_signer else Ed25519PrivateKey.generate().public_key(),
        identity="isolated-signature-owner",
    )
    repository = FileSystemSignedArtifactEvidenceRepository(fixture.store)
    profile = fixture.store.put_bytes(
        b"isolated admitted profile",
        artifacts.ArtifactWriteOptions(kind="test.profile", media_type="application/octet-stream"),
    )
    admission = fixture.store.put_bytes(
        b"isolated owner admission",
        artifacts.ArtifactWriteOptions(
            kind="test.admission", media_type="application/octet-stream"
        ),
    )
    query = fixture.current.requested_query_context_ref

    class Profiles:
        available = True
        signature_valid = True

        def resolve_admitted_signing_profile(
            self, *, signing_profile_ref, authority_purpose, requested_query_context_ref
        ):
            if (
                not self.available
                or signing_profile_ref != profile
                or authority_purpose != fixture.current.authority_purpose
                or requested_query_context_ref != query
            ):
                raise ValueError("profile not admitted")
            return module.AdmittedEpochTransitionSigningProfile(
                signing_profile_ref=profile,
                signing_profile_content_hash=str(profile.artifact_id),
                admission_ref=admission,
                admission_content_hash=str(admission.artifact_id),
                authority_purpose=authority_purpose,
                requested_query_context_ref=requested_query_context_ref,
            )

        def verify_transition_signature(self, *, evidence, **kwargs):
            return self.signature_valid and security.verify_signed_evidence(
                evidence, verifier=verifier
            )

    class Signing:
        retained = None

        def sign_transition(self, *, transition_bytes, write_options, **kwargs):
            if self.retained is not None:
                exact = repository.read_exact(evidence_record_ref=self.retained.evidence_record_ref)
                if exact.blob_bytes == transition_bytes:
                    return self.retained
            self.retained = repository.persist_signed(
                blob_bytes=transition_bytes,
                write_options=write_options,
                signer=signer,
                signing_profile_ref=profile,
                signer_provenance_ref=_ref("signer-origin"),
            )
            return self.retained

    profiles = Profiles()
    owner = module.FileEpochTransitionOriginOwner(
        root=tmp_path / "origins",
        artifacts=fixture.store,
        signed_artifacts=repository,
        signing_profiles=profiles,
    )
    producer = cascade.EpochValidityTransitionProducer(
        dependency_inventory=IsolatedInputs(),
        adjudications=IsolatedInputs(),
        epoch_history=_transition_history_adapter(fixture),
        signed_artifacts=repository,
        signing_authority=Signing(),
        origins=owner if with_owner else None,
    )
    kwargs = {
        "previous_epoch_ref": fixture.previous_ref,
        "current_epoch_receipt_ref": fixture.current_receipt.receipt_ref,
        "requested_query_context_ref": query,
        "authority_purpose": authority_purpose,
    }
    return producer, owner, profiles, fixture, repository, kwargs


def _read(owner, result):
    return owner.resolve_admitted_origin(
        origin_ref=result.producer_identity_ref,
        transition_artifact_ref=result.transition_artifact_ref,
        signed_artifact_evidence_ref=result.signed_artifact_evidence_ref,
        signing_profile_ref=result.signing_profile_ref,
        authority_purpose=result.authority_purpose,
        requested_query_context_ref=result.requested_query_context_ref,
    )


def test_origin_replay_retains_verified_legacy_aliases_and_rejects_a_wrong_view(
    tmp_path: Path,
) -> None:
    from polisyos.runtime.quality import epoch_validity_cascade as cascade

    producer, owner, _, fixture, _, kwargs = _producer_fixture(tmp_path)
    original = producer.produce_and_persist(**kwargs)
    assert isinstance(original, cascade.PersistedEpochValidityTransition)
    origin = _read(owner, original)
    current = origin.current_epoch_production_receipt_ref
    assert current.manifest_profile_sha256 is not None
    scope_root = owner._scope_root()

    def install_legacy_index_row(receipt_ref):
        record = origin.model_copy(update={"current_epoch_production_receipt_ref": receipt_ref})
        ref = owner._persist_profiled_owner_model(
            value=record, kind="polisyos.epoch.transition_execution_origin"
        )
        owner._append_origin_index(scope_root, ref)

    default = current.model_copy(update={"manifest_profile_sha256": None})
    install_legacy_index_row(default)
    previous_index = {path.name: path.read_bytes() for path in scope_root.glob("*.json")}
    assert len(previous_index) == 2

    coordinates = {
        "transition_artifact_ref": original.transition_artifact_ref,
        "authority_purpose": original.authority_purpose,
        "requested_query_context_ref": original.requested_query_context_ref,
    }
    assert owner.resolve_admitted_origin_for_transition(**coordinates) == origin
    assert producer.produce_and_persist(**{**kwargs, "current_epoch_receipt_ref": default}) == (
        original
    )
    assert {path.name: path.read_bytes() for path in scope_root.glob("*.json")} == previous_index

    manifest = fixture.store.get_manifest(current)
    sibling = fixture.store.put_bytes(
        fixture.store.get_bytes(current),
        artifacts.ArtifactWriteOptions(
            kind=current.kind,
            media_type=current.media_type,
            canon=manifest.canon,
            schema=artifacts.SchemaInfo(name="unbound.epoch.receipt", version="1.0"),
            inputs=manifest.inputs,
        ),
        return_selected_profile=True,
    )
    assert sibling.artifact_id == current.artifact_id
    assert sibling.manifest_profile_sha256 != current.manifest_profile_sha256
    install_legacy_index_row(sibling)
    with pytest.raises(CanonicalProfileRefusalError):
        owner.resolve_admitted_origin_for_transition(**coordinates)


def test_canonical_producer_persists_independently_readable_execution_origin(
    tmp_path: Path,
) -> None:
    producer, owner, profiles, fixture, repository, kwargs = _producer_fixture(tmp_path)
    from polisyos.runtime.quality import epoch_validity_cascade as cascade

    result = producer.produce_and_persist(**kwargs)
    assert isinstance(result, cascade.PersistedEpochValidityTransition)
    assert result.producer_identity_ref != result.signer_provenance_ref
    assert result.transition_artifact_ref.manifest_profile_sha256 is None
    transition_manifest = fixture.store.get_manifest(result.transition_artifact_ref)
    assert transition_manifest.canon == cascade._TRANSITION_CANON_INFO
    origin = _read(owner, result)
    for ref in (
        result.producer_identity_ref,
        origin.dependency_receipt_ref,
        origin.adjudication_receipt_ref,
    ):
        assert ref.manifest_profile_sha256 is not None
        assert ref.manifest_profile_sha256 == artifacts.artifact_manifest_profile_sha256(
            fixture.store.get_manifest(ref)
        )
    assert origin.previous_epoch_manifest_ref == fixture.previous_ref
    assert origin.current_epoch_production_receipt_ref == fixture.current_receipt.receipt_ref
    assert fixture.store.get_manifest(origin.previous_epoch_manifest_ref).canon == (
        contracts.epoch.epoch_canon_info()
    )
    receipt_manifest = fixture.store.get_manifest(origin.current_epoch_production_receipt_ref)
    assert receipt_manifest.canon == contracts.epoch.epoch_canon_info()
    assert receipt_manifest.artifact_schema is None
    assert origin.transition_artifact_ref == result.transition_artifact_ref

    dependencies = cascade._read_model(
        store=fixture.store,
        ref=origin.dependency_receipt_ref,
        model=cascade.EpochDependencyDenominatorReceipt,
        kind="polisyos.epoch.transition_dependency_receipt",
    )
    legacy_store = artifacts.FileSystemCAS(tmp_path / "legacy-cas")
    legacy_ref, _, legacy_bytes = cascade._persist_model(
        store=legacy_store,
        value=dependencies,
        kind="polisyos.epoch.transition_dependency_receipt",
        selected_profile=False,
    )
    assert legacy_ref.manifest_profile_sha256 is None
    with pytest.raises(ValueError, match=r"^chronology_artifact_profile_mismatch$"):
        cascade._read_model(
            store=legacy_store,
            ref=legacy_ref,
            model=cascade.EpochDependencyDenominatorReceipt,
            kind=legacy_ref.kind,
        )

    selected_legacy_ref = legacy_store.put_bytes(
        legacy_bytes,
        artifacts.ArtifactWriteOptions(kind=legacy_ref.kind, media_type=legacy_ref.media_type),
        return_selected_profile=True,
    )
    assert selected_legacy_ref.artifact_id == legacy_ref.artifact_id
    assert selected_legacy_ref.manifest_profile_sha256 is not None
    assert legacy_store.get_manifest(selected_legacy_ref).canon is None
    with pytest.raises(CanonicalProfileRefusalError, match="canon_profile_absent"):
        cascade._read_model(
            store=legacy_store,
            ref=selected_legacy_ref,
            model=cascade.EpochDependencyDenominatorReceipt,
            kind=legacy_ref.kind,
        )

    restarted = _module().FileEpochTransitionOriginOwner(
        root=tmp_path / "origins",
        artifacts=fixture.store,
        signed_artifacts=repository,
        signing_profiles=profiles,
    )
    assert _read(restarted, result) == origin


def test_origin_reader_replays_current_receipt_projection_input(tmp_path: Path) -> None:
    producer, owner, _, fixture, _, kwargs = _producer_fixture(
        tmp_path, with_chronology_projection=True
    )
    receipt = fixture.current_receipt
    projection_ref = receipt.chronology_projection_ref
    assert projection_ref is not None
    manifest = fixture.store.get_manifest(receipt.receipt_ref.artifact_id)
    assert any(
        item.artifact_id == projection_ref.artifact_id and item.role == "epoch_production_input"
        for item in manifest.inputs
    )

    from polisyos.runtime.quality import epoch_validity_cascade as cascade

    result = producer.produce_and_persist(**kwargs)
    assert isinstance(result, cascade.PersistedEpochValidityTransition)
    origin = _read(owner, result)
    assert origin.current_epoch_production_receipt_ref == receipt.receipt_ref


def test_cas_origin_copy_cannot_substitute_for_owner_execution_membership(tmp_path: Path) -> None:
    producer, owner, profiles, fixture, repository, kwargs = _producer_fixture(tmp_path)
    from polisyos.runtime.quality import epoch_validity_cascade as cascade

    result = producer.produce_and_persist(**kwargs)
    assert isinstance(result, cascade.PersistedEpochValidityTransition)
    # Exact same artifact/signature/profile/origin bytes, different empty owner index.
    foreign_owner = _module().FileEpochTransitionOriginOwner(
        root=tmp_path / "foreign-origins",
        artifacts=fixture.store,
        signed_artifacts=repository,
        signing_profiles=profiles,
    )
    with pytest.raises(ValueError, match="origin_not_admitted"):
        _read(foreign_owner, result)
    assert _read(owner, result)


@pytest.mark.parametrize("missing", ["owner", "profile", "signature"])
def test_exact_signed_bytes_do_not_replace_origin_or_profile_admission(
    tmp_path: Path, missing: str
) -> None:
    producer, _, profiles, _, _, kwargs = _producer_fixture(
        tmp_path, with_owner=missing != "owner", trusted_signer=missing != "signature"
    )
    from polisyos.runtime.quality import epoch_validity_cascade as cascade

    profiles.available = missing != "profile"
    result = producer.produce_and_persist(**kwargs)
    assert isinstance(result, cascade.EpochTransitionSigningNonReceipt)
    assert result.code == "epoch_transition_exact_evidence_unavailable"


def test_origin_readback_rechecks_admission_and_query(tmp_path: Path) -> None:
    producer, owner, profiles, _, _, kwargs = _producer_fixture(tmp_path)
    from polisyos.runtime.quality import epoch_validity_cascade as cascade
    from tests.unit.runtime.quality.test_epoch_validity_cascade import _digest

    result = producer.produce_and_persist(**kwargs)
    assert isinstance(result, cascade.PersistedEpochValidityTransition)
    with pytest.raises(ValueError):
        _read(
            owner, result.model_copy(update={"requested_query_context_ref": _digest("wrong-query")})
        )
    profiles.available = False
    with pytest.raises(ValueError):
        _read(owner, result)


def test_origin_index_is_scoped_at_operation_time_and_survives_restart(tmp_path: Path) -> None:
    """A valid origin in another tenant/cell is not a member of this owner scope."""

    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.runtime.quality import epoch_validity_cascade as cascade

    store = artifacts.FileSystemCAS(
        tmp_path / "cas", ownership_enforced=True, ownership_requires_scope=False
    )
    root = tmp_path / "shared-origins"
    retained = []
    for tenant, cell in (("tenant-a", "cell-a"), ("tenant-b", "cell-a"), ("tenant-a", "cell-b")):
        with tenant_scope(None, tenant_id=tenant, cell_id=cell):
            producer, _, profiles, _fixture, repository, kwargs = _producer_fixture(
                tmp_path / f"{tenant}-{cell}",
                store=store,
                authority_purpose=f"origin-scope:{tenant}:{cell}",
            )
            receipt = _fixture.current_receipt
            bundle_ref = receipt.chronology_bundle_ref
            assert bundle_ref is not None
            receipt_manifest = store.get_manifest(receipt.receipt_ref)
            bundle_edge = next(
                edge
                for edge in receipt_manifest.inputs
                if edge.artifact_id == bundle_ref.artifact_id
                and edge.role == "epoch_production_input"
            )
            if (tenant, cell) == ("tenant-a", "cell-a"):
                # The originating owner still writes and reads the default view.
                assert bundle_ref.manifest_profile_sha256 is None
                assert bundle_edge.manifest_profile_sha256 is None
            if (tenant, cell) == ("tenant-b", "cell-a"):
                # Reused bytes get a tenant-owned selected view, and the receipt
                # manifest must bind that exact view rather than only the blob ID.
                assert bundle_ref.manifest_profile_sha256 is not None
                assert bundle_edge.manifest_profile_sha256 == bundle_ref.manifest_profile_sha256
                with pytest.raises(
                    artifacts.ArtifactOwnershipError,
                    match=r"write input manifest:epoch_production_input",
                ):
                    store.put_bytes(
                        b"r9-selector-removal-probe",
                        artifacts.ArtifactWriteOptions(
                            kind="test.epoch_input_binding",
                            media_type="application/octet-stream",
                            inputs=[
                                artifacts.InputRef(
                                    artifact_id=bundle_ref.artifact_id,
                                    role="epoch_production_input",
                                )
                            ],
                        ),
                    )
                selected_control = store.put_bytes(
                    b"r9-selector-preserving-control",
                    artifacts.ArtifactWriteOptions(
                        kind="test.epoch_input_binding",
                        media_type="application/octet-stream",
                        inputs=[
                            artifacts.input_ref_from_artifact_ref(
                                bundle_ref, role="epoch_production_input"
                            )
                        ],
                    ),
                )
                assert store.verify(selected_control).ok
            owner = _module().FileEpochTransitionOriginOwner(
                root=root, artifacts=store, signed_artifacts=repository, signing_profiles=profiles
            )
            producer._origins = owner
            result = producer.produce_and_persist(**kwargs)
            assert isinstance(result, cascade.PersistedEpochValidityTransition), (tenant, cell)
            assert _read(owner, result)
            retained.append((tenant, cell, profiles, repository, result))

    # The same object follows the active scope after restart, not its construction context.
    for tenant, cell, profiles, repository, result in retained:
        owner = _module().FileEpochTransitionOriginOwner(
            root=root, artifacts=store, signed_artifacts=repository, signing_profiles=profiles
        )
        with tenant_scope(None, tenant_id=tenant, cell_id=cell):
            assert _read(owner, result)
            for other_tenant, other_cell, _, _, other in retained:
                if (other_tenant, other_cell) != (tenant, cell):
                    with pytest.raises(ValueError, match=r"^epoch_transition_origin_not_admitted$"):
                        _read(owner, other)
    # CLI's unscoped index is separate and cannot discover tenant origins.
    with pytest.raises(ValueError, match=r"^epoch_transition_origin_not_admitted$"):
        _read(owner, retained[0][-1])
