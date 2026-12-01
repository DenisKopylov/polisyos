"""Candidate-only checks from admitted Catalog measurements to model ports.

Catalog search and alignment can identify candidates, but this module compares
selected typed representations against the exact model-owned input interface.
It never grants execution, scientific equivalence, or source authority.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from polisyos.core.artifacts import (
    ArtifactManifest,
    ArtifactRef,
    CanonInfo,
    CoreJSONArtifactStore,
    CoreJsonReadLimits,
    InputRef,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    artifact_manifest_profile_sha256,
    artifact_ref_identity_key,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
    read_core_json_artifact_bounded,
    validate_core_model_json_artifact,
)
from polisyos.core.contracts import (
    ENTITY_VECTOR_CANDIDATE_LIMITATIONS,
    DataSnapshot,
    DataSnapshotOwnerBound,
    DataSnapshotRef,
    EntityAxisMemberId,
    EntityVectorCorrespondenceBasis,
    EntityVectorCorrespondenceBasisRef,
    FabricBridgeDataSnapshotLineage,
    FixedUnitTransformWitness,
    FoundryInputBindings,
    MeasurementAxis,
    MeasurementBindingProfile,
    MeasurementBindingProfileRef,
    MeasurementCorrespondenceResult,
    MeasurementRootDataSnapshotLineage,
    ModelInputObligationSet,
    ModelInputPort,
    ModelInputScope,
    ModelInputStepSelectionResolution,
    ModelInputStepSubject,
    RegisteredSQLAdmissionBinding,
    RegisteredSQLCapture,
    RegisteredSQLMeasurementOccurrence,
    RegisteredSQLMeasurementSourceSelection,
    ResolvedEntityVectorInput,
    ResolvedEntityVectorInputAtStep,
    ResolvedInputBindingManifest,
    ResolvedInputBindingManifestRef,
    ScopedCorrespondenceBasis,
    ScopedCorrespondenceBasisRef,
    ScopedCorrespondenceEvaluation,
    ScopedMeasurementOccurrence,
    ScopedMeasurementOccurrenceRef,
    ScopedSourceSelection,
    SelectedEntityAxis,
    SelectedEntityVectorSourceMeaning,
    SelectedEntityVectorSourceMeaningRef,
    SelectedVariableBindingRef,
    VariableRepresentationRef,
    VariableSemanticDefinition,
    VariableSemanticDefinitionRef,
    data_snapshot_manifest_inputs_match,
    entity_axis_member_sort_key,
    entity_vector_correspondence_basis_manifest_inputs,
    epoch,
    evaluate_entity_vector_correspondence_basis,
    evaluate_scoped_correspondence_basis,
    load_entity_vector_correspondence_basis,
    load_program_graph_input_interface,
    load_resolved_input_binding_manifest,
    load_scoped_measurement_occurrence,
    load_selected_entity_vector_source_meaning,
    load_variable_representation,
    persist_resolved_input_binding_manifest,
    registered_sql_capture_input_refs,
    replay_registered_sql_measurement_occurrence,
    replay_scoped_measurement_occurrence,
    resolve_model_input_step_subjects,
    scoped_correspondence_basis_manifest_inputs,
    scoped_measurement_occurrence_manifest_inputs,
    scoped_source_selection_from_passport_mapping,
    selected_entity_vector_source_meaning_manifest_inputs,
)
from polisyos.core.contracts.variable_binding import (
    FabricMeasurementOccurrence,
    FabricMeasurementRow,
    FabricMeasurementSourceSelection,
    MeasurementOccurrence,
    MeasurementSourceSelection,
    replay_fabric_measurement_value,
)
from polisyos.core.registry import load_registry_bundle, load_registry_bundle_content
from polisyos.core.security import get_current_cell_id, get_current_tenant_id_or_none
from polisyos.data_forge.domains.catalog.knowledge.country_codes import normalize_country_code
from polisyos.data_forge.domains.catalog.knowledge.overlay import (
    ActivatedAcquisitionObservationProjection,
    ActivatedAcquisitionPassport,
    CanonicalAcquisitionObservation,
    CatalogAcquisitionOverlay,
    MetricFieldBinding,
    OverlayAdmissionError,
    _resolve_fixed_unit_transform,
)

if TYPE_CHECKING:
    from polisyos.core.artifacts import ArtifactReader, VerifiableCoreJSONArtifactProfileReader
    from polisyos.core.registry import RegistryBundleContent
    from polisyos.data_forge.domains.catalog.knowledge.acquisition_authority import (
        CanonicalAcquisitionAuthority,
        LiveSourceExecutionEvidence,
    )
    from polisyos.fabric import ConnectorSchemaContract
    from polisyos.fabric.connectors import ConnectorRegistry
    from polisyos.fabric.retrieval import CapturedFabricFetch
    from polisyos.ir.kernel import UnitSpecType


class _AssessmentRefusalError(ValueError):
    """Expected fail-closed result from a missing or mismatched selected input."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


_AssessmentRefusal = _AssessmentRefusalError

_FABRIC_MEASUREMENT_ROOT_SCHEMA = "policyos.gy.fabric_measurement_root.v2"

_REGISTERED_SQL_MEASUREMENT_READ_LIMITS = CoreJsonReadLimits(
    max_bytes=4 * 1024 * 1024,
    max_depth=32,
    max_elements=100_000,
    max_manifest_bytes=512 * 1024,
)


@dataclass(frozen=True, slots=True)
class ActivatedMeasurementScopeSelection:
    """One owner-verified source and the complete selected observation subset.

    The selection is a candidate read result, not a claim of source
    currentness, scientific identification, or publication authority.
    """

    requested_scope: ModelInputScope
    source_selection: ScopedSourceSelection
    projection_content_sha256: str
    selected_rows: tuple[tuple[str, str], ...]
    selection_content_sha256: str


def select_activated_measurement_scope(
    store: CoreJSONArtifactStore,
    overlay: CatalogAcquisitionOverlay,
    *,
    receipt_ref: ArtifactRef,
    passport: ActivatedAcquisitionPassport,
    authority: CanonicalAcquisitionAuthority,
    requested_scope: ModelInputScope,
    dataset_version: str,
) -> ActivatedMeasurementScopeSelection:
    """Reopen the whole active source before selecting an annual scope.

    Each row is decoded with the same source-owned scope rules used by
    occurrence replay. The returned identity binds the selected receipt,
    passport, boundary, source record and version, requested coordinates,
    and every selected row hash. Unknown or contradictory coordinates refuse
    the selection rather than silently falling back to a broader source.

    Args:
        store: Shared selected-artifact store.
        overlay: Active Catalog acquisition owner.
        receipt_ref: Selected active receipt to reopen.
        passport: Passport to verify against that receipt and source.
        authority: Canonical source-admission authority.
        requested_scope: Explicit observation-time, calendar-year scope.
        dataset_version: Explicit expected owner dataset version.

    Returns:
        ActivatedMeasurementScopeSelection: Verified source and selected rows.

    Raises:
        ValueError: If the owner, version, or any source scope is unresolved.
    """
    if not isinstance(requested_scope, ModelInputScope):
        raise _AssessmentRefusal("measurement_scope_untyped")
    try:
        requested_scope = ModelInputScope.model_validate(requested_scope.model_dump(mode="python"))
    except (TypeError, ValueError) as exc:
        raise _AssessmentRefusal("measurement_scope_invalid") from exc
    if (
        requested_scope.time_role != "observation_time"
        or requested_scope.period_basis != "calendar_year"
        or (requested_scope.period_start.month, requested_scope.period_start.day) != (1, 1)
        or (requested_scope.period_end.month, requested_scope.period_end.day) != (12, 31)
    ):
        raise _AssessmentRefusal("measurement_scope_time_not_supported")
    if not isinstance(dataset_version, str) or not dataset_version.strip():
        raise _AssessmentRefusal("measurement_scope_dataset_version_missing")
    projection = overlay.read_activated_semantic_epoch_observations(
        receipt_ref=receipt_ref,
        artifact_store=store,
        passport=passport,
        authority=authority,
    )
    projection = ActivatedAcquisitionObservationProjection.model_validate(
        projection.model_dump(mode="json")
    )
    _reopen_activation_evidence(store, projection, receipt_ref=receipt_ref, passport=passport)
    source = _source_selection_for_projection(
        store, projection=projection, receipt_ref=receipt_ref, passport=passport
    )
    if dataset_version != source.dataset_version:
        raise _AssessmentRefusal("measurement_scope_dataset_version_mismatch")

    selected_rows: list[tuple[str, str]] = []
    for row in projection.observations:
        observation = row.observation
        try:
            scope = source.scope_for_canonical_observation(
                country_code=observation.country_code,
                year=observation.year,
                survey_year=observation.survey_year,
                wave=observation.wave,
                condition_json=observation.condition_json,
            )
        except ValueError as exc:
            raise _AssessmentRefusal("measurement_scope_source_unresolved") from exc
        if (
            scope.population_ref == requested_scope.population_ref
            and scope.geography_ref == requested_scope.geography_ref
            and scope.jurisdiction_ref == requested_scope.jurisdiction_ref
            and scope.period_basis == requested_scope.period_basis
            and requested_scope.period_start <= scope.period_start
            and scope.period_end <= requested_scope.period_end
        ):
            selected_rows.append((observation.observation_id, row.row_content_sha256))
    if not selected_rows:
        raise _AssessmentRefusal("measurement_scope_no_matching_observations")
    canonical_rows = tuple(sorted(selected_rows))
    identity = {
        "requested_scope": requested_scope.model_dump(mode="json"),
        "source_selection": source.model_dump(mode="json"),
        "projection_content_sha256": projection.projection_content_sha256,
        "selected_rows": canonical_rows,
    }
    return ActivatedMeasurementScopeSelection(
        requested_scope=requested_scope,
        source_selection=source,
        projection_content_sha256=projection.projection_content_sha256,
        selected_rows=canonical_rows,
        selection_content_sha256=_sha256_mapping(identity),
    )


def materialize_activated_measurement_occurrence(
    store: CoreJSONArtifactStore,
    overlay: CatalogAcquisitionOverlay,
    *,
    receipt_ref: ArtifactRef,
    passport: ActivatedAcquisitionPassport,
    authority: CanonicalAcquisitionAuthority,
    observation_id: str,
) -> ScopedMeasurementOccurrenceRef:
    """Persist one exact row from the activation owner's current admitted view.

    The producer reopens the selected activation through the Catalog overlay,
    then replays and persists only the row occurrence and its source lineage.
    It does not select a model port or assert semantic correspondence,
    independence, source currentness, or publication authority.

    Args:
        store: Core JSON artifact store shared by the Catalog owner.
        overlay: Canonical reader for active Catalog acquisition epochs.
        receipt_ref: Exact selected activation receipt to reopen.
        passport: Structural view supplied by the Catalog's active passport owner.
        authority: Canonical source-admission authority used by that owner.
        observation_id: Exact row ID from the active projection.

    Returns:
        ScopedMeasurementOccurrenceRef: Persisted occurrence and exact source refs.

    Raises:
        ValueError: If the selected row, activation, or source replay is invalid.
        OverlayAdmissionError: If the activation owner cannot revalidate admission.
    """
    if not observation_id.strip():
        raise _AssessmentRefusal("selected_observation_missing")
    projection = overlay.read_activated_semantic_epoch_observations(
        receipt_ref=receipt_ref,
        artifact_store=store,
        passport=passport,
        authority=authority,
    )
    projection = ActivatedAcquisitionObservationProjection.model_validate(
        projection.model_dump(mode="json")
    )
    row_matches = tuple(
        row for row in projection.observations if row.observation.observation_id == observation_id
    )
    if len(row_matches) != 1:
        raise _AssessmentRefusal("selected_observation_not_unique")
    observation_row = row_matches[0]
    observation = observation_row.observation
    _reopen_activation_evidence(store, projection, receipt_ref=receipt_ref, passport=passport)

    binding = passport.registration.field_binding
    expected_transform = (
        None if binding.unit_transform == "identity" else _resolve_fixed_unit_transform(binding)
    )
    if observation.unit_transform_evidence != expected_transform:
        raise _AssessmentRefusal("observation_unit_transform_evidence_mismatch")
    _source_selection, replayed_occurrence = _materialize_occurrence(
        store,
        projection=projection,
        observation=observation,
        observation_content_sha256=observation_row.row_content_sha256,
        receipt_ref=receipt_ref,
        passport=passport,
        expected_transform=expected_transform,
        authority=authority,
    )
    return _persist_occurrence(store, replayed_occurrence)


def replay_selected_scoped_measurement_facts(
    store: VerifiableCoreJSONArtifactProfileReader,
    occurrence_ref: ScopedMeasurementOccurrenceRef,
    *,
    allow_fabric_capture: bool = False,
    authority: CanonicalAcquisitionAuthority | None = None,
) -> tuple[MeasurementOccurrence, MeasurementOccurrence, MeasurementSourceSelection]:
    """Reopen and replay selected CAS facts without claiming activation currentness.

    This read path verifies the stored occurrence, its exact manifest inputs,
    selected receipt/passport/boundary/source-record lineage, and the registered
    fixed-unit transform before replaying the source row. It reads only the
    selected CAS artifacts; it does not consult the mutable Catalog overlay or
    assert that the activation remains current.

    Args:
        store: Core JSON artifact store containing the selected artifacts.
        occurrence_ref: Exact selected occurrence to reconstruct from its sources.
        allow_fabric_capture: Admit retained Fabric facts only for candidate assessment
            and its direct Foundry replay. Native acquired-source callers keep their fence.
        authority: Optional canonical source owner for live-source replay. When supplied,
            it reopens the exact current authority and dual-carrier result. Omitting it
            preserves the bounded historical WDI reader.

    Returns:
        tuple: Stored occurrence, independently replayed occurrence, and
            passport-derived source selection.

    Raises:
        ValueError: If any selected occurrence or source fact cannot be reopened.
    """
    try:
        selected_occurrence_ref = _selected_exact_ref(store, occurrence_ref)
        occurrence = load_scoped_measurement_occurrence(store, selected_occurrence_ref)
        if tuple(store.get_manifest(selected_occurrence_ref).inputs) != (
            scoped_measurement_occurrence_manifest_inputs(occurrence)
        ):
            raise _AssessmentRefusal("occurrence_lineage_mismatch")

        if isinstance(occurrence, FabricMeasurementOccurrence):
            if not allow_fabric_capture:
                raise _AssessmentRefusal("fabric_measurement_capture_not_enabled")
            source = occurrence.source_selection
            from polisyos.fabric.retrieval import read_captured_schema_contract

            lineage, captured, schema_identity = _read_fabric_measurement_snapshot(
                store, snapshot_ref=source.snapshot_ref
            )
            contract = read_captured_schema_contract(
                store=store,
                captured=captured,
                measurement_root_ref=lineage.measurement_root_ref,
                schema_identity=schema_identity,
                schema_ref=source.schema_contract_ref,
            )
            if not _fabric_capture_matches_source(lineage, captured, source):
                raise _AssessmentRefusal("fabric_measurement_source_mismatch")
            return occurrence, _replay_fabric_cell(captured, contract, source), source

        if isinstance(occurrence, RegisteredSQLMeasurementOccurrence):
            source = occurrence.source_selection
            _binding, _snapshot, _capture, payload = _read_registered_sql_measurement_source(
                store,
                registered_sql_admission_ref=source.registered_sql_admission_ref,
                read_limits=_REGISTERED_SQL_MEASUREMENT_READ_LIMITS,
            )
            materialization = _binding.materialization
            if any(
                artifact_ref_identity_key(left) != artifact_ref_identity_key(right)
                for left, right in (
                    (source.snapshot_ref, materialization.snapshot_ref),
                    (source.capture_ref, materialization.producer_capture_ref),
                    (source.payload_ref, materialization.payload_ref),
                )
            ):
                raise _AssessmentRefusal("registered_sql_measurement_source_mismatch")
            replayed = _replay_registered_sql_cell(payload, source=source, capture=_capture)
            return occurrence, replayed, source

        receipt_mapping = epoch.load_verified_epoch_statement(
            store=store,
            ref=occurrence.source_receipt_ref,
            expected_kind="epoch.activated_overlay_admission_receipt",
        )
        receipt = epoch.ActivatedOverlayAdmissionStatement.model_validate(receipt_mapping)
        if receipt.admitted_boundary_evidence_ref.manifest_profile_sha256 is None:
            raise _AssessmentRefusal("source_profile_required")
        boundary_mapping = epoch.load_verified_epoch_statement(
            store=store,
            ref=receipt.admitted_boundary_evidence_ref,
            expected_kind="epoch.admitted_acquisition_boundary_evidence",
        )
        boundary = epoch.AdmittedAcquisitionBoundaryEvidence.model_validate(boundary_mapping)
        passport_mapping = epoch.load_verified_epoch_statement(
            store=store,
            ref=occurrence.source_passport_ref,
            expected_kind="epoch.acquisition_passport_snapshot",
        )
        candidate_mapping = epoch.load_verified_epoch_statement(
            store=store,
            ref=occurrence.source_boundary_candidate_ref,
            expected_kind="epoch.acquisition_semantic_boundary_candidate",
        )
        candidate = epoch.AcquisitionSemanticBoundaryCandidateStatement.model_validate(
            candidate_mapping
        )
        source_selection = scoped_source_selection_from_passport_mapping(
            passport_mapping,
            source_receipt_ref=occurrence.source_receipt_ref,
            source_passport_ref=occurrence.source_passport_ref,
            source_boundary_candidate_ref=occurrence.source_boundary_candidate_ref,
            source_record_ref=occurrence.source_record_ref,
        )
        if (
            receipt.epoch_id != source_selection.epoch_id
            or receipt.passport_id != source_selection.passport_id
            or receipt.observation_class != source_selection.observation_class
            or boundary.epoch_id != receipt.epoch_id
            or boundary.semantic_epoch_stamp != receipt.semantic_epoch_stamp
            or artifact_ref_identity_key(boundary.passport_ref)
            != artifact_ref_identity_key(source_selection.source_passport_ref)
            or boundary.passport_content_hash != _sha256_mapping(passport_mapping)
            or artifact_ref_identity_key(boundary.semantic_candidate_ref)
            != artifact_ref_identity_key(source_selection.source_boundary_candidate_ref)
            or boundary.semantic_candidate_content_hash
            != epoch.acquisition_semantic_candidate_content_hash(candidate)
            or artifact_ref_identity_key(candidate.source_record_ref)
            != artifact_ref_identity_key(source_selection.source_record_ref)
            or candidate.source_record_content_hash
            != str(source_selection.source_record_ref.artifact_id)
        ):
            raise _AssessmentRefusal("source_owner_mismatch")

        registration = passport_mapping.get("registration")
        if not isinstance(registration, Mapping):
            raise _AssessmentRefusal("source_registration_missing")
        binding_mapping = registration.get("field_binding")
        if not isinstance(binding_mapping, Mapping):
            raise _AssessmentRefusal("source_field_binding_missing")
        binding = MetricFieldBinding.model_validate(binding_mapping)
        expected_transform = (
            None if binding.unit_transform == "identity" else _resolve_fixed_unit_transform(binding)
        )
        witness = (
            None
            if expected_transform is None
            else FixedUnitTransformWitness.model_validate(
                expected_transform.model_dump(mode="json")
            )
        )
        if occurrence.unit_transform_evidence != witness:
            raise _AssessmentRefusal("occurrence_transform_mismatch")
        replayed = replay_scoped_measurement_occurrence(
            read_scoped_measurement_source_body(
                store,
                passport_mapping=passport_mapping,
                source_selection=source_selection,
                authority=authority,
            ),
            observation_id=occurrence.observation_id,
            source_selection=source_selection,
            unit_transform_evidence=witness,
        )
        return occurrence, replayed, source_selection
    except (_AssessmentRefusal, OverlayAdmissionError):
        raise
    except (FileNotFoundError, OSError, TypeError, ValueError) as exc:
        raise _AssessmentRefusal("selected_occurrence_source_replay_failed") from exc


def _read_registered_sql_measurement_source(
    store: VerifiableCoreJSONArtifactProfileReader,
    *,
    registered_sql_admission_ref: ArtifactRef,
    read_limits: CoreJsonReadLimits,
) -> tuple[RegisteredSQLAdmissionBinding, DataSnapshotOwnerBound, RegisteredSQLCapture, object]:
    """Read exact stored SQL facts, without performing a query or current admission."""
    if type(read_limits) is not CoreJsonReadLimits:
        raise _AssessmentRefusal("registered_sql_measurement_read_limits_required")
    limits = CoreJsonReadLimits(
        max_bytes=min(read_limits.max_bytes, _REGISTERED_SQL_MEASUREMENT_READ_LIMITS.max_bytes),
        max_depth=min(read_limits.max_depth, _REGISTERED_SQL_MEASUREMENT_READ_LIMITS.max_depth),
        max_elements=min(
            read_limits.max_elements, _REGISTERED_SQL_MEASUREMENT_READ_LIMITS.max_elements
        ),
        max_manifest_bytes=min(
            read_limits.max_manifest_bytes,
            _REGISTERED_SQL_MEASUREMENT_READ_LIMITS.max_manifest_bytes,
        ),
    )
    if registered_sql_admission_ref.manifest_profile_sha256 is None:
        raise _AssessmentRefusal("source_profile_required")
    selected = _selected_exact_ref(store, registered_sql_admission_ref)
    binding = validate_core_model_json_artifact(RegisteredSQLAdmissionBinding, store, selected)
    materialization = binding.materialization
    snapshot = validate_core_model_json_artifact(
        DataSnapshotOwnerBound, store, materialization.snapshot_ref
    )
    capture = validate_core_model_json_artifact(
        RegisteredSQLCapture, store, materialization.producer_capture_ref
    )
    if not isinstance(snapshot.source_lineage, FabricBridgeDataSnapshotLineage):
        raise _AssessmentRefusal("registered_sql_measurement_snapshot_owner_mismatch")
    if any(
        artifact_ref_identity_key(left) != artifact_ref_identity_key(right)
        for left, right in (
            (capture.snapshot_ref, materialization.snapshot_ref),
            (capture.payload_ref, materialization.payload_ref),
            (capture.schema_ref, materialization.schema_ref),
            (capture.quality_ref, materialization.quality_ref),
            (capture.request_ref, materialization.request_ref),
            (capture.view_ref, materialization.registration.effective_view_contract_ref),
            (capture.use_ref, materialization.registration.use_contract_ref),
            (snapshot.data_ref, materialization.payload_ref),
            (snapshot.source_lineage.data_view_request_ref, materialization.request_ref),
        )
    ) or (
        snapshot.data_schema_ref is None
        or snapshot.quality_report_ref is None
        or artifact_ref_identity_key(snapshot.data_schema_ref)
        != artifact_ref_identity_key(materialization.schema_ref)
        or artifact_ref_identity_key(snapshot.quality_report_ref)
        != artifact_ref_identity_key(materialization.quality_ref)
    ):
        raise _AssessmentRefusal("registered_sql_measurement_source_mismatch")
    snapshot_manifest = store.get_manifest(materialization.snapshot_ref)
    if not data_snapshot_manifest_inputs_match(
        snapshot,
        snapshot_manifest.inputs,
        schema_version=snapshot_manifest.artifact_schema.version
        if snapshot_manifest.artifact_schema
        else None,
    ):
        raise _AssessmentRefusal("registered_sql_measurement_snapshot_lineage_mismatch")
    capture_inputs = registered_sql_capture_input_refs(
        snapshot, materialization.snapshot_ref, materialization.registration
    )
    admission_inputs = [
        *capture_inputs,
        input_ref_from_artifact_ref(materialization.producer_capture_ref, role="source.capture"),
    ]

    def edge_key(edge: InputRef) -> tuple[str, str, str | None]:
        return (str(edge.artifact_id), edge.role, edge.manifest_profile_sha256)

    if Counter(
        map(edge_key, store.get_manifest(materialization.producer_capture_ref).inputs)
    ) != Counter(map(edge_key, capture_inputs)) or Counter(
        map(edge_key, store.get_manifest(selected).inputs)
    ) != Counter(map(edge_key, admission_inputs)):
        raise _AssessmentRefusal("registered_sql_measurement_transport_lineage_mismatch")
    for ref in (
        selected,
        materialization.producer_capture_ref,
        materialization.snapshot_ref,
        materialization.schema_ref,
        materialization.quality_ref,
        materialization.registration.effective_view_contract_ref,
        materialization.registration.use_contract_ref,
    ):
        if ref.manifest_profile_sha256 is None or not store.verify(ref).ok:
            raise _AssessmentRefusal("registered_sql_measurement_source_unverified")
    payload_ref = _selected_exact_ref(store, materialization.payload_ref)
    read = read_core_json_artifact_bounded(store, payload_ref, limits=limits)
    if artifact_ref_identity_key(read.effective_ref) != artifact_ref_identity_key(payload_ref):
        raise _AssessmentRefusal("registered_sql_measurement_payload_profile_mismatch")
    return binding, snapshot, capture, read.value


def _replay_registered_sql_cell(
    payload: object,
    *,
    source: RegisteredSQLMeasurementSourceSelection,
    capture: RegisteredSQLCapture,
) -> RegisteredSQLMeasurementOccurrence:
    """Apply the same captured-column and exact-cell law to production and replay."""
    if source.source_path.split(".")[1] not in capture.columns:
        raise _AssessmentRefusal("registered_sql_measurement_column_not_captured")
    return replay_registered_sql_measurement_occurrence(payload, source_selection=source)


def materialize_registered_sql_measurement_occurrence(
    store: CoreJSONArtifactStore,
    *,
    registered_sql_admission_ref: ArtifactRef,
    source_path: str,
    source_definition_ref: VariableSemanticDefinitionRef,
    source_representation_ref: VariableRepresentationRef,
    source_scope: ModelInputScope,
    declared_release: str,
    read_limits: CoreJsonReadLimits,
) -> ScopedMeasurementOccurrenceRef:
    """Persist a candidate declaration over one actual captured SQL cell.

    Snapshot, capture and payload identities are derived from the exact stored
    SQL admission. The declaration does not establish empirical meaning,
    release truth, source currentness, or current-use authority.
    Production and replay both cap each selected payload at 4 MiB, depth 32,
    100,000 lexical nodes, and a 512 KiB manifest. Stricter caller bounds apply;
    a payload outside this profile refuses before any occurrence is persisted.

    Args:
        store: Existing Core CAS containing the actual SQL capture and model facts.
        registered_sql_admission_ref: Selected immutable SQL transport binding.
        source_path: Explicit zero-based row and column, such as ``0.amount``.
        source_definition_ref: Selected consumer-declared source definition.
        source_representation_ref: Selected consumer-declared representation.
        source_scope: Explicit consumer-declared population, geography and time scope.
        declared_release: Consumer-declared release identifier, without issuer authority.
        read_limits: Explicit selected JSON payload and manifest resource bounds.

    Returns:
        The persisted candidate occurrence bound to its actual capture and cell.
    """
    binding, _snapshot, capture, payload = _read_registered_sql_measurement_source(
        store,
        registered_sql_admission_ref=registered_sql_admission_ref,
        read_limits=read_limits,
    )
    definition = validate_core_model_json_artifact(
        VariableSemanticDefinition, store, source_definition_ref
    )
    representation = load_variable_representation(store, source_representation_ref)
    _reopen_definition_evidence(store, definition)
    if (
        artifact_ref_identity_key(representation.semantic_definition_ref)
        != artifact_ref_identity_key(source_definition_ref)
        or representation.unit_id is None
    ):
        raise _AssessmentRefusal("registered_sql_measurement_representation_mismatch")
    source = RegisteredSQLMeasurementSourceSelection(
        registered_sql_admission_ref=SelectedVariableBindingRef.model_validate(
            _selected_exact_ref(store, registered_sql_admission_ref).model_dump(mode="python")
        ),
        capture_ref=SelectedVariableBindingRef.model_validate(
            binding.materialization.producer_capture_ref.model_dump(mode="python")
        ),
        snapshot_ref=SelectedVariableBindingRef.model_validate(
            binding.materialization.snapshot_ref.model_dump(mode="python")
        ),
        payload_ref=SelectedVariableBindingRef.model_validate(
            binding.materialization.payload_ref.model_dump(mode="python")
        ),
        source_path=source_path,
        declared_source_definition_ref=source_definition_ref,
        declared_source_representation_ref=source_representation_ref,
        declared_release=declared_release,
        source_scope=source_scope,
        canonical_variable=f"{definition.namespace}.{definition.stable_id}",
        canonical_unit=representation.unit_id,
    )
    occurrence = _replay_registered_sql_cell(payload, source=source, capture=capture)
    return _persist_occurrence(store, occurrence)


def _read_fabric_measurement_snapshot(
    store: VerifiableCoreJSONArtifactProfileReader,
    *,
    snapshot_ref: ArtifactRef,
) -> tuple[MeasurementRootDataSnapshotLineage, CapturedFabricFetch, tuple[str, str, str]]:
    """Reopen the exact owner snapshot and its retained producer chain."""
    from polisyos.fabric.retrieval import read_captured_fetch

    if snapshot_ref.manifest_profile_sha256 is None:
        raise _AssessmentRefusal("source_profile_required")
    selected = _selected_exact_ref(store, snapshot_ref)
    snapshot = validate_core_model_json_artifact(DataSnapshot, store, selected)
    manifest = store.get_manifest(selected)
    lineage = snapshot.source_lineage
    if (
        type(lineage) is not MeasurementRootDataSnapshotLineage
        or manifest.artifact_schema
        != SchemaInfo(name=DataSnapshotOwnerBound.ARTIFACT_SCHEMA_NAME, version="0.3.0")
        or not data_snapshot_manifest_inputs_match(
            snapshot, manifest.inputs, schema_version="0.3.0"
        )
    ):
        raise _AssessmentRefusal("fabric_measurement_snapshot_owner_mismatch")
    refs = (
        lineage.measurement_root_ref,
        lineage.fetch_receipt_ref,
        lineage.catalog_binding_ref,
        snapshot.data_ref,
    )
    if any(ref.manifest_profile_sha256 is None for ref in refs):
        raise _AssessmentRefusal("source_profile_required")

    root_ref = _selected_exact_ref(store, lineage.measurement_root_ref)
    root_manifest = store.get_manifest(root_ref)
    root = load_core_json_artifact(store, root_ref)
    authority = root_manifest.authority
    closure = root_manifest.same_input_closure
    owner = root_manifest.tenant_context
    if (
        root_ref.kind != "policyos.gy.measurement_root_payload"
        or root_ref.media_type != "application/json"
        or root_manifest.artifact_schema
        != SchemaInfo(name=_FABRIC_MEASUREMENT_ROOT_SCHEMA, version="v2")
        or root_manifest.canon != CanonInfo(forbid_floats=False)
        or root_manifest.producer
        != ProducerInfo(
            component="polisyos.runtime.quality.data_forge_binding.MeasurementRootProducer",
            version="2.0.0",
        )
        or owner is None
        or not owner.cell_id
        or owner.tenant_id != get_current_tenant_id_or_none()
        or owner.cell_id != get_current_cell_id()
        or (manifest.tenant_context is not None and manifest.tenant_context != owner)
        or authority is None
        or authority.payload_sha256 != root_ref.artifact_id.hex
        or authority.manifest_ref != f"cas-manifest://{root_ref.artifact_id}"
        or root_manifest.inputs
        != [input_ref_from_artifact_ref(lineage.fetch_receipt_ref, role="fabric_fetch")]
        or closure is None
        or closure.status != "closed"
        or closure.tenant_id != owner.tenant_id
        or closure.cell_id != owner.cell_id
        or not closure.run_id
        or not closure.job_id
        or closure.evidence_input_refs != (str(lineage.fetch_receipt_ref.artifact_id),)
        or not isinstance(root, Mapping)
        or root.get("schema_version") != _FABRIC_MEASUREMENT_ROOT_SCHEMA
        or root.get("authority_scope") != "returned_observations_custody_only"
        or root.get("payload_ref") != snapshot.data_ref.model_dump(mode="json")
        or root.get("fetch_receipt_ref") != lineage.fetch_receipt_ref.model_dump(mode="json")
        or root.get("catalog_binding_ref") != lineage.catalog_binding_ref.model_dump(mode="json")
    ):
        raise _AssessmentRefusal("fabric_measurement_root_owner_mismatch")
    captured = read_captured_fetch(
        store=store,
        fetch_receipt_ref=lineage.fetch_receipt_ref,
        catalog=None,
        max_payload_bytes=4 * 1024 * 1024,
        max_rows=4096,
    )
    if (
        captured.payload_ref != snapshot.data_ref
        or captured.catalog_binding_ref != lineage.catalog_binding_ref
        or type(root.get("observed_row_count")) is not int
        or root["observed_row_count"] != captured.result.row_count
        or captured.result.has_more
        or captured.result.next_page_token is not None
    ):
        raise _AssessmentRefusal("fabric_measurement_capture_mismatch")
    contract_id = root.get("connector_contract_id")
    contract_version = root.get("connector_contract_version")
    contract_hash = root.get("connector_contract_content_hash")
    if not (
        isinstance(contract_id, str)
        and isinstance(contract_version, str)
        and isinstance(contract_hash, str)
        and contract_id
        and contract_version
        and len(contract_hash) == 71
        and contract_hash.startswith("sha256:")
    ):
        raise _AssessmentRefusal("fabric_measurement_schema_identity_missing")
    return lineage, captured, (contract_id, contract_version, contract_hash)


def _fabric_capture_layout(captured: CapturedFabricFetch) -> Literal["records", "columns"]:
    """Match the physical data layout used by the Foundry payload decoder."""
    if captured.receipt.payload_encoding == "canonical_json":
        return "records"
    return "columns"


def _fabric_capture_matches_source(
    lineage: MeasurementRootDataSnapshotLineage,
    captured: CapturedFabricFetch,
    source: FabricMeasurementSourceSelection,
) -> bool:
    return (
        artifact_ref_identity_key(lineage.measurement_root_ref)
        == artifact_ref_identity_key(source.measurement_root_ref)
        and artifact_ref_identity_key(captured.payload_ref)
        == artifact_ref_identity_key(source.payload_ref)
        and artifact_ref_identity_key(captured.fetch_receipt_ref)
        == artifact_ref_identity_key(source.fetch_receipt_ref)
        and artifact_ref_identity_key(captured.catalog_binding_ref)
        == artifact_ref_identity_key(source.catalog_binding_ref)
        and captured.receipt.used_plan.metric_id == source.canonical_variable
        and _fabric_capture_layout(captured) == source.payload_layout
    )


def _fabric_contract_row(
    contract: ConnectorSchemaContract,
    *,
    index: int,
) -> FabricMeasurementRow:
    """Derive all selected paths from the exact Fabric schema rather than a caller."""
    roles = contract.measurement_observation_roles
    schema = contract.connector_schema
    geography_field = schema.geo_dimension
    year_field = schema.time_dimension
    if (
        roles is None
        or not roles.unit_field
        or not roles.population_field
        or not geography_field
        or not year_field
        or roles.period_basis != "calendar_year"
        or roles.time_role != "observation_time"
        or schema.time_granularity is None
        or schema.time_granularity.value != "annual"
    ):
        raise _AssessmentRefusal("fabric_measurement_schema_scope_not_established")
    return FabricMeasurementRow(
        index=index,
        value_field=roles.value_field,
        metric_field=roles.metric_field,
        unit_field=roles.unit_field,
        population_field=roles.population_field,
        geography_field=geography_field,
        year_field=year_field,
    )


def _fabric_provider_metric(
    captured: CapturedFabricFetch, contract: ConnectorSchemaContract
) -> str:
    roles = contract.measurement_observation_roles
    if roles is None:
        raise _AssessmentRefusal("fabric_measurement_schema_scope_not_established")
    plan = captured.receipt.used_plan
    if roles.metric_value_source == "catalog_metric_id":
        return plan.metric_id
    return plan.dataset_id


def _replay_fabric_cell(
    captured: CapturedFabricFetch,
    contract: ConnectorSchemaContract,
    source: FabricMeasurementSourceSelection,
) -> FabricMeasurementOccurrence:
    from polisyos.fabric.connectors import normalize_unit_id

    index = source.row.index
    if source.row != _fabric_contract_row(
        contract, index=index
    ) or source.provider_metric != _fabric_provider_metric(captured, contract):
        raise _AssessmentRefusal("fabric_measurement_selected_roles_mismatch")
    data = captured.result.data
    if index >= captured.result.row_count:
        raise _AssessmentRefusal("fabric_measurement_source_row_missing")
    if captured.receipt.payload_encoding == "canonical_json":
        if not isinstance(data, list) or index >= len(data):
            raise _AssessmentRefusal("fabric_measurement_source_layout_invalid")
        row = data[index]
    elif captured.receipt.payload_encoding == "pandas_arrow_ipc":
        if not data.columns.is_unique:
            raise _AssessmentRefusal("fabric_measurement_source_layout_invalid")
        row = data.iloc[index].to_dict()
    else:
        if len(set(data.column_names)) != len(data.column_names):
            raise _AssessmentRefusal("fabric_measurement_source_layout_invalid")
        row = data.slice(index, 1).to_pylist()[0]
    if not isinstance(row, Mapping):
        raise _AssessmentRefusal("fabric_measurement_source_layout_invalid")
    roles = contract.measurement_observation_roles
    raw_geography = row.get(source.row.geography_field)
    raw_unit = row.get(source.row.unit_field)
    if roles is None or not isinstance(raw_geography, str) or not isinstance(raw_unit, str):
        raise _AssessmentRefusal("fabric_measurement_row_scope_mismatch")
    country_width = 2 if roles.geography_code_system == "iso3166_alpha2" else 3
    normalized_geography = raw_geography.strip().upper()
    normalized_unit = normalize_unit_id(raw_unit)
    declared_value_field = contract.connector_schema.get_field(roles.value_field)
    if declared_value_field is None:
        raise _AssessmentRefusal("fabric_measurement_schema_scope_not_established")
    declared_unit = declared_value_field.unit
    if (
        len(normalized_geography) != country_width
        or not normalized_unit
        or (
            declared_unit is not None
            and normalize_unit_id(declared_unit.unit_id) != normalized_unit
        )
    ):
        raise _AssessmentRefusal("fabric_measurement_row_scope_mismatch")
    normalized = dict(row)
    normalized[source.row.geography_field] = normalize_country_code(normalized_geography)
    normalized[source.row.unit_field] = normalized_unit
    raw_year = row.get(source.row.year_field)
    if (
        isinstance(raw_year, str)
        and len(raw_year) == 4
        and raw_year.isascii()
        and raw_year.isdecimal()
    ):
        normalized[source.row.year_field] = int(raw_year)
    try:
        return replay_fabric_measurement_value(normalized, source=source)
    except ValueError as exc:
        raise _AssessmentRefusal(str(exc)) from exc


def materialize_fabric_measurement_occurrence(
    store: CoreJSONArtifactStore,
    *,
    data_snapshot_ref: DataSnapshotRef,
    row_index: int,
    source_definition_ref: VariableSemanticDefinitionRef,
    source_representation_ref: VariableRepresentationRef,
    source_scope: ModelInputScope,
    registry: ConnectorRegistry | None = None,
) -> ScopedMeasurementOccurrenceRef:
    """Persist one scalar from selected retained Fabric custody for candidate use.

    The current Fabric schema must match the verified source producer's digest.
    Its exact bytes are retained for historical replay without contacting a
    supplier or granting current permission to reuse the recorded data.
    """
    from polisyos.fabric.connectors import ConnectorRegistry
    from polisyos.fabric.retrieval import (
        persist_captured_schema_contract,
        read_captured_schema_contract,
    )

    lineage, captured, schema_identity = _read_fabric_measurement_snapshot(
        store, snapshot_ref=data_snapshot_ref
    )
    definition = validate_core_model_json_artifact(
        VariableSemanticDefinition, store, source_definition_ref
    )
    representation = load_variable_representation(store, source_representation_ref)
    _reopen_definition_evidence(store, definition)
    if (
        artifact_ref_identity_key(representation.semantic_definition_ref)
        != artifact_ref_identity_key(source_definition_ref)
        or representation.unit_id is None
    ):
        raise _AssessmentRefusal("fabric_measurement_representation_mismatch")

    def selected(ref: ArtifactRef) -> SelectedVariableBindingRef:
        return SelectedVariableBindingRef.model_validate(ref.model_dump(mode="python"))

    schema_ref = persist_captured_schema_contract(
        store=store,
        captured=captured,
        measurement_root_ref=lineage.measurement_root_ref,
        schema_identity=schema_identity,
        registry=registry if registry is not None else ConnectorRegistry.get_instance(),
    )
    contract = read_captured_schema_contract(
        store=store,
        captured=captured,
        measurement_root_ref=lineage.measurement_root_ref,
        schema_identity=schema_identity,
        schema_ref=schema_ref,
    )
    source = FabricMeasurementSourceSelection(
        snapshot_ref=selected(data_snapshot_ref),
        measurement_root_ref=selected(lineage.measurement_root_ref),
        fetch_receipt_ref=selected(captured.fetch_receipt_ref),
        catalog_binding_ref=selected(captured.catalog_binding_ref),
        schema_contract_ref=selected(schema_ref),
        payload_ref=selected(captured.payload_ref),
        payload_layout=_fabric_capture_layout(captured),
        row=_fabric_contract_row(contract, index=row_index),
        declared_source_definition_ref=source_definition_ref,
        declared_source_representation_ref=source_representation_ref,
        source_scope=source_scope,
        canonical_variable=f"{definition.namespace}.{definition.stable_id}",
        provider_metric=_fabric_provider_metric(captured, contract),
        canonical_unit=representation.unit_id,
    )
    if not _fabric_capture_matches_source(lineage, captured, source):
        raise _AssessmentRefusal("fabric_measurement_source_mismatch")
    return _persist_occurrence(store, _replay_fabric_cell(captured, contract, source))


def assess_selected_measurement_to_model_candidate(
    store: CoreJSONArtifactStore,
    *,
    occurrence_ref: ScopedMeasurementOccurrenceRef,
    source_definition_ref: VariableSemanticDefinitionRef,
    source_representation_ref: VariableRepresentationRef,
    model_interface_ref: SelectedVariableBindingRef,
    port_id: str,
) -> MeasurementCorrespondenceResult:
    """Assess a replayed source occurrence through the shared candidate predicate.

    Args:
        store: Existing selected Core CAS reader and candidate artifact writer.
        occurrence_ref: Exact versioned occurrence from a supported source owner.
        source_definition_ref: Explicit source semantic declaration.
        source_representation_ref: Explicit source measurement representation.
        model_interface_ref: Exact model-owned input interface.
        port_id: Unique selected port in that interface.

    Returns:
        Candidate/refusal and its selected correspondence basis. No current
        source permission or empirical semantic authority follows.
    """
    try:
        occurrence, replayed, source = replay_selected_scoped_measurement_facts(
            store, occurrence_ref, allow_fabric_capture=True
        )
        return _assess_measurement_occurrence(
            store,
            occurrence_ref=occurrence_ref,
            occurrence=occurrence,
            replayed_occurrence=replayed,
            source_selection=source,
            source_definition_ref=source_definition_ref,
            source_representation_ref=source_representation_ref,
            model_interface_ref=model_interface_ref,
            port_id=port_id,
        )
    except (_AssessmentRefusal, OverlayAdmissionError, OSError, TypeError, ValueError) as exc:
        return _result(
            source_observation_id="unknown",
            source_definition_ref=source_definition_ref,
            source_representation_ref=source_representation_ref,
            model_interface_ref=model_interface_ref,
            model_port_id=port_id,
            status="refused",
            refusal_codes=(getattr(exc, "code", "selected_owner_input_invalid"),),
        )


def _assess_measurement_occurrence(
    store: CoreJSONArtifactStore,
    *,
    occurrence_ref: ScopedMeasurementOccurrenceRef,
    occurrence: MeasurementOccurrence,
    replayed_occurrence: MeasurementOccurrence,
    source_selection: MeasurementSourceSelection,
    source_definition_ref: VariableSemanticDefinitionRef,
    source_representation_ref: VariableRepresentationRef,
    model_interface_ref: SelectedVariableBindingRef,
    port_id: str,
) -> MeasurementCorrespondenceResult:
    """Use one selected model/basis/evaluator path across source owners."""
    source_definition = validate_core_model_json_artifact(
        VariableSemanticDefinition, store, source_definition_ref
    )
    source_representation = load_variable_representation(store, source_representation_ref)
    _reopen_definition_evidence(store, source_definition)
    interface = load_program_graph_input_interface(store, model_interface_ref)
    ports = tuple(port for port in interface.ports if port.port_id == port_id)
    if len(ports) != 1:
        raise _AssessmentRefusal("selected_model_port_not_unique")
    (port,) = ports
    target_definition_ref = port.semantic_definition_ref
    target_representation_ref = port.representation_ref
    profile_ref = port.binding_profile_ref
    target_definition = validate_core_model_json_artifact(
        VariableSemanticDefinition, store, target_definition_ref
    )
    target_representation = load_variable_representation(store, target_representation_ref)
    profile = validate_core_model_json_artifact(MeasurementBindingProfile, store, profile_ref)
    basis = ScopedCorrespondenceBasis(
        occurrence_ref=occurrence_ref,
        source_definition_ref=source_definition_ref,
        source_representation_ref=source_representation_ref,
        source_definition_evidence_refs=source_definition.definition_evidence_refs,
        model_interface_ref=SelectedVariableBindingRef.model_validate(
            _selected_exact_ref(store, model_interface_ref).model_dump(mode="python")
        ),
        model_port_id=port_id,
        target_definition_ref=target_definition_ref,
        target_representation_ref=target_representation_ref,
        binding_profile_ref=profile_ref,
        scope=port.scope,
    )
    evaluation = evaluate_scoped_correspondence_basis(
        basis=basis,
        occurrence_ref=occurrence_ref,
        occurrence=occurrence,
        replayed_occurrence=replayed_occurrence,
        source_selection=source_selection,
        source_definition_ref=source_definition_ref,
        source_definition=source_definition,
        source_representation_ref=source_representation_ref,
        source_representation=source_representation,
        target_definition_ref=target_definition_ref,
        target_definition=target_definition,
        target_representation_ref=target_representation_ref,
        target_representation=target_representation,
        binding_profile_ref=profile_ref,
        profile=profile,
        model_interface_ref=basis.model_interface_ref,
        model_port=port,
    )
    basis_ref = (
        _persist_correspondence_basis(store, basis) if evaluation.status == "candidate" else None
    )
    return _result(
        source_observation_id=occurrence.observation_id,
        source_definition_ref=source_definition_ref,
        source_representation_ref=source_representation_ref,
        model_interface_ref=model_interface_ref,
        model_port_id=port_id,
        status=evaluation.status,
        target_definition_ref=target_definition_ref,
        target_representation_ref=target_representation_ref,
        binding_profile_ref=profile_ref,
        occurrence_ref=occurrence_ref,
        correspondence_basis_ref=basis_ref,
        recomputed_axes=evaluation.recomputed_axes,
        optional_unknown_axes=evaluation.optional_unknown_axes,
        limitation_codes=evaluation.limitation_codes,
        refusal_codes=evaluation.refusal_codes,
        semantic_correspondence=evaluation.semantic_correspondence,
    )


def assess_measurement_to_model_candidate(
    store: CoreJSONArtifactStore,
    overlay: CatalogAcquisitionOverlay,
    *,
    receipt_ref: ArtifactRef,
    passport: ActivatedAcquisitionPassport,
    authority: CanonicalAcquisitionAuthority,
    observation_id: str,
    source_definition_ref: VariableSemanticDefinitionRef,
    source_representation_ref: VariableRepresentationRef,
    model_interface_ref: SelectedVariableBindingRef,
    port_id: str,
) -> MeasurementCorrespondenceResult:
    """Reopen admitted source and selected model artifacts, then assess one candidate.

    The function re-reads the Catalog activation through its current owner,
    verifies the selected receipt/passport bytes and source identities, and
    reopens the selected model input interface through its owner. A positive
    result means only that the bounded typed predicates agree; independent
    empirical correspondence and source currentness remain unestablished.

    Args:
        store: Existing Core JSON artifact store shared with Catalog and Runtime.
        overlay: Existing read owner for the admitted Catalog acquisition overlay.
        receipt_ref: Exact selected activation receipt for the source acquisition.
        passport: The Catalog passport supplied by its existing owner.
        authority: The source-admission authority supplied by its existing owner.
        observation_id: Exact active observation row to assess.
        source_definition_ref: Selected semantic definition for that Catalog row.
        source_representation_ref: Selected representation for that Catalog row.
        model_interface_ref: Exact selected ProgramGraph input-interface reference.
        port_id: Unique model-owned port inside that selected interface.
    Returns:
        MeasurementCorrespondenceResult: Candidate or refusal with explicit limitations.
    """
    source_observation_id = observation_id or "unknown"
    model_port_id = port_id or "unknown"
    target_definition_ref: VariableSemanticDefinitionRef | None = None
    target_representation_ref: VariableRepresentationRef | None = None
    profile_ref: MeasurementBindingProfileRef | None = None
    try:
        if not observation_id.strip() or not port_id.strip():
            raise _AssessmentRefusal("selected_observation_or_port_missing")

        projection = overlay.read_activated_semantic_epoch_observations(
            receipt_ref=receipt_ref,
            artifact_store=store,
            passport=passport,
            authority=authority,
        )
        projection = ActivatedAcquisitionObservationProjection.model_validate(
            projection.model_dump(mode="json")
        )
        row_matches = tuple(
            row
            for row in projection.observations
            if row.observation.observation_id == observation_id
        )
        if len(row_matches) != 1:
            raise _AssessmentRefusal("selected_observation_not_unique")
        observation_row = row_matches[0]
        observation = observation_row.observation

        _reopen_activation_evidence(store, projection, receipt_ref=receipt_ref, passport=passport)
        binding = passport.registration.field_binding
        expected_transform = (
            None if binding.unit_transform == "identity" else _resolve_fixed_unit_transform(binding)
        )
        if observation.unit_transform_evidence != expected_transform:
            raise _AssessmentRefusal("observation_unit_transform_evidence_mismatch")
        source_selection, replayed_occurrence = _materialize_occurrence(
            store,
            projection=projection,
            observation=observation,
            observation_content_sha256=observation_row.row_content_sha256,
            receipt_ref=receipt_ref,
            passport=passport,
            expected_transform=expected_transform,
            authority=authority,
        )
        occurrence_ref = _persist_occurrence(store, replayed_occurrence)
        return _assess_measurement_occurrence(
            store,
            occurrence_ref=occurrence_ref,
            occurrence=replayed_occurrence,
            replayed_occurrence=replayed_occurrence,
            source_selection=source_selection,
            source_definition_ref=source_definition_ref,
            source_representation_ref=source_representation_ref,
            model_interface_ref=model_interface_ref,
            port_id=port_id,
        )
    except (_AssessmentRefusal, OverlayAdmissionError) as exc:
        refusal_code = (
            f"source_activation_{exc.code}" if isinstance(exc, OverlayAdmissionError) else exc.code
        )
        return _result(
            source_observation_id=source_observation_id,
            source_definition_ref=source_definition_ref,
            source_representation_ref=source_representation_ref,
            model_interface_ref=model_interface_ref,
            model_port_id=model_port_id,
            status="refused",
            target_definition_ref=target_definition_ref,
            target_representation_ref=target_representation_ref,
            binding_profile_ref=profile_ref,
            refusal_codes=(refusal_code,),
        )
    except (OSError, TypeError, ValueError):
        return _result(
            source_observation_id=source_observation_id,
            source_definition_ref=source_definition_ref,
            source_representation_ref=source_representation_ref,
            model_interface_ref=model_interface_ref,
            model_port_id=model_port_id,
            status="refused",
            target_definition_ref=target_definition_ref,
            target_representation_ref=target_representation_ref,
            binding_profile_ref=profile_ref,
            refusal_codes=("selected_owner_input_invalid",),
        )


def _reopen_activation_evidence(
    store: CoreJSONArtifactStore,
    projection: ActivatedAcquisitionObservationProjection,
    *,
    receipt_ref: ArtifactRef,
    passport: ActivatedAcquisitionPassport,
) -> None:
    """Reopen selected receipt/passport bytes and reconcile their exact owner identities."""

    selected_receipt_ref = _selected_exact_ref(store, receipt_ref)
    projected_receipt_ref = _selected_exact_ref(store, projection.receipt_ref)
    if artifact_ref_identity_key(selected_receipt_ref) != artifact_ref_identity_key(
        projected_receipt_ref
    ):
        raise _AssessmentRefusal("activation_receipt_input_mismatch")

    receipt_mapping = epoch.load_verified_epoch_statement(
        store=store,
        ref=selected_receipt_ref,
        expected_kind="epoch.activated_overlay_admission_receipt",
    )
    receipt = epoch.ActivatedOverlayAdmissionStatement.model_validate(receipt_mapping)
    if (
        _sha256_mapping(receipt_mapping) != projection.receipt_content_sha256
        or receipt.epoch_id != projection.epoch_id
        or receipt.passport_id != projection.passport_id
        or receipt.admission_content_sha256 != projection.admission_content_sha256
        or receipt.admitted_observation_count != len(projection.observations)
        or receipt.activation_state != "active"
    ):
        raise _AssessmentRefusal("activation_receipt_identity_mismatch")

    boundary_ref = _selected_exact_ref(store, receipt.admitted_boundary_evidence_ref)
    boundary_mapping = epoch.load_verified_epoch_statement(
        store=store,
        ref=boundary_ref,
        expected_kind="epoch.admitted_acquisition_boundary_evidence",
    )
    boundary = epoch.AdmittedAcquisitionBoundaryEvidence.model_validate(boundary_mapping)
    if artifact_ref_identity_key(_selected_exact_ref(store, boundary.passport_ref)) != (
        artifact_ref_identity_key(_selected_exact_ref(store, projection.passport_ref))
    ):
        raise _AssessmentRefusal("activation_passport_reference_mismatch")
    passport_mapping = epoch.load_verified_epoch_statement(
        store=store,
        ref=_selected_exact_ref(store, projection.passport_ref),
        expected_kind="epoch.acquisition_passport_snapshot",
    )
    if (
        _sha256_mapping(passport_mapping) != projection.passport_content_sha256
        or boundary.passport_content_hash != projection.passport_content_sha256
        or passport_mapping.get("passport_id") != projection.passport_id
        or passport_mapping.get("epoch_id") != projection.epoch_id
        or passport_mapping.get("variable_id") != projection.variable_id
        or passport.model_dump(mode="json") != passport_mapping
    ):
        raise _AssessmentRefusal("activation_passport_identity_mismatch")


def _reopen_definition_evidence(
    store: CoreJSONArtifactStore,
    source: VariableSemanticDefinition,
) -> None:
    """Resolve exact source documentation refs bound by the shared definition."""

    if not source.definition_evidence_refs:
        raise _AssessmentRefusal("source_definition_documentation_missing")
    for ref in source.definition_evidence_refs:
        _read_exact_selected_bytes(store, ref)


def _read_exact_selected_bytes(store: ArtifactReader, ref: ArtifactRef) -> bytes:
    selected_ref = _selected_exact_ref(store, ref)
    try:
        manifest = store.get_manifest(selected_ref)
        raw = store.get_bytes(selected_ref)
    except (FileNotFoundError, OSError, ValueError) as exc:
        raise _AssessmentRefusal("evidence_bytes_unavailable") from exc
    manifest_ref = _manifest_selected_ref(manifest)
    if (
        artifact_ref_identity_key(manifest_ref) != artifact_ref_identity_key(selected_ref)
        or hashlib.sha256(raw).hexdigest() != selected_ref.artifact_id.hex
    ):
        raise _AssessmentRefusal("evidence_bytes_identity_mismatch")
    return raw


def _selected_exact_ref(store: ArtifactReader, ref: ArtifactRef) -> ArtifactRef:
    """Bind a ref to the exact manifest profile returned by its current CAS owner."""

    try:
        manifest = store.get_manifest(ref)
    except (FileNotFoundError, OSError, ValueError) as exc:
        raise _AssessmentRefusal("selected_manifest_unavailable") from exc
    manifest_ref = _manifest_selected_ref(manifest)
    actual_profile_sha256 = manifest_ref.manifest_profile_sha256
    if (
        str(manifest_ref.artifact_id) != str(ref.artifact_id)
        or manifest_ref.kind != ref.kind
        or manifest_ref.media_type != ref.media_type
        or (
            ref.manifest_profile_sha256 is not None
            and ref.manifest_profile_sha256 != actual_profile_sha256
        )
    ):
        raise _AssessmentRefusal("selected_manifest_identity_mismatch")
    return manifest_ref


def read_scoped_measurement_source_body(
    store: VerifiableCoreJSONArtifactProfileReader,
    *,
    passport_mapping: Mapping[str, object],
    source_selection: ScopedSourceSelection,
    authority: CanonicalAcquisitionAuthority | None = None,
) -> bytes:
    """Reopen the source carriers and replay the exact measurement-row bytes.

    Local sources use their selected raw JSON directly. A live source binds a
    selected raw HTTP carrier and a separate selected Fabric cached result.
    With the canonical authority supplied, the live result is reopened by its
    owner and reconciled to the selected passport and source record. Without
    it, the bounded historical WDI decoder remains available for old readers.
    This establishes source-content identity, not model-port or publication
    authority.
    """
    source_ref = source_selection.source_record_ref
    selected_body = _read_exact_selected_bytes(store, source_ref)
    live_mapping = passport_mapping.get("live_source_execution")
    if live_mapping is None:
        if (
            source_selection.measured_source_body_sha256 is not None
            or "sha256:" + hashlib.sha256(selected_body).hexdigest()
            != source_selection.source_watermark
        ):
            raise ValueError("scoped_source_local_carrier_mismatch")
        source_entry = passport_mapping.get("source_authority_entry")
        if source_entry is not None:
            if not isinstance(source_entry, Mapping):
                raise ValueError("scoped_source_declaration_carrier_invalid")
            from polisyos.data_forge.domains.catalog.knowledge.acquisition_authority import (
                AcquisitionAuthorityEntry,
                verify_declared_source_geography,
            )

            registration = passport_mapping.get("registration")
            if not isinstance(registration, Mapping) or not isinstance(
                registration.get("connector_id"), str
            ):
                raise ValueError("scoped_source_registration_missing")
            verify_declared_source_geography(
                AcquisitionAuthorityEntry.model_validate(dict(source_entry)),
                connector_id=registration["connector_id"],
                raw_body=selected_body,
            )
        return selected_body
    if not isinstance(live_mapping, Mapping):
        raise ValueError("scoped_source_live_carrier_untyped")

    import pandas as pd

    from polisyos.core.canon import from_canonical_bytes
    from polisyos.core.contracts import DataSnapshot, EvidenceBundle
    from polisyos.data_forge.domains.catalog.knowledge.acquisition_authority import (
        AcquisitionAuthorityEntry,
        LiveSourceExecutionEvidence,
        normalized_acquisition_source_body,
        read_selected_live_raw_source,
        verify_declared_source_geography,
    )
    from polisyos.fabric.connectors import (
        ResultSerializer,
        get_registry,
        normalize_worldbank_records,
        verify_selected_cache_payload_writer_profile,
    )
    from polisyos.fabric.data_plane import verify_live_ingestion_snapshot_profile
    from polisyos.fabric.ingestion import verify_live_ingestion_evidence_profile

    proof = LiveSourceExecutionEvidence.model_validate(dict(live_mapping))
    raw_ref = proof.raw_artifact_ref
    registration = passport_mapping.get("registration")
    if (
        raw_ref is None
        or not isinstance(registration, Mapping)
        or registration.get("connector_id") != proof.authorization.connector_id
        or str(proof.raw_artifact_id) != source_selection.source_watermark
        or proof.raw_body_sha256 != source_selection.source_watermark
        or str(proof.normalized_data_artifact_id) != str(source_ref.artifact_id)
        or source_ref.kind != "connector_cache.payload"
        or source_ref.media_type
        not in {
            "application/vnd.polisyos.cached-result+application/json",
            "application/vnd.polisyos.cached-result+application/parquet",
        }
        or (
            authority is None
            and (
                proof.authorization.connector_id != "worldbank.wdi"
                or proof.authorization.request_variables
                != (registration.get("request_dataset_id"),)
            )
        )
    ):
        raise ValueError("scoped_source_live_carrier_mismatch")
    if authority is not None:
        return _read_authority_bound_live_source_body(
            store,
            authority=authority,
            passport_mapping=passport_mapping,
            source_selection=source_selection,
            proof=proof,
        )

    raw_body = read_selected_live_raw_source(store, raw_ref)
    if "sha256:" + hashlib.sha256(raw_body).hexdigest() != source_selection.source_watermark:
        raise ValueError("scoped_source_live_raw_content_mismatch")
    snapshot_bytes = _read_exact_selected_bytes(store, proof.data_snapshot_ref)
    snapshot = validate_core_model_json_artifact(
        DataSnapshot,
        store,
        proof.data_snapshot_ref,
        raw_payload_bytes=snapshot_bytes,
    )
    bundle = EvidenceBundle.model_validate(
        from_canonical_bytes(_read_exact_selected_bytes(store, proof.evidence_bundle_ref))
    )
    if (
        artifact_ref_identity_key(snapshot.data_ref) != artifact_ref_identity_key(source_ref)
        or snapshot.evidence_ref is None
        or artifact_ref_identity_key(snapshot.evidence_ref)
        != artifact_ref_identity_key(proof.evidence_bundle_ref)
        or len(bundle.sources) != 1
        or artifact_ref_identity_key(bundle.sources[0]) != artifact_ref_identity_key(source_ref)
    ):
        raise ValueError("scoped_source_live_snapshot_mismatch")
    verify_live_ingestion_snapshot_profile(store, proof.data_snapshot_ref, snapshot)
    verify_live_ingestion_evidence_profile(store, proof.evidence_bundle_ref, bundle)
    try:
        metadata = get_registry().get_metadata(proof.authorization.connector_id)
        cache_profile_matches = verify_selected_cache_payload_writer_profile(
            store,
            source_ref,
            connector_id=proof.authorization.connector_id,
            dataset_id=str(registration["request_dataset_id"]),
            classification=metadata.data_classification,
            column_classification=metadata.column_classification,
        )
    except Exception as exc:
        raise ValueError("scoped_source_live_normalized_writer_profile_unavailable") from exc
    if not cache_profile_matches:
        raise ValueError("scoped_source_live_normalized_writer_profile_mismatch")

    # Reject unsupported envelopes before the shared decoder can reach its
    # separate pickle fallback, regardless of the outer manifest's media type.
    if len(selected_body) < 4:
        raise ValueError("scoped_source_live_envelope_invalid")
    envelope_length = int.from_bytes(selected_body[:4], "big")
    if envelope_length <= 0 or envelope_length > len(selected_body) - 4:
        raise ValueError("scoped_source_live_envelope_invalid")
    envelope = from_canonical_bytes(selected_body[4 : 4 + envelope_length])
    if (
        not isinstance(envelope, Mapping)
        or envelope.get("data_media_type") not in {"application/json", "application/parquet"}
        or source_ref.media_type
        != "application/vnd.polisyos.cached-result+" + str(envelope.get("data_media_type"))
    ):
        raise ValueError("scoped_source_live_envelope_unsupported")
    result = ResultSerializer.deserialize(selected_body)
    replay_bytes, replay_media = ResultSerializer.serialize(result)
    if (
        replay_bytes != selected_body
        or replay_media != source_ref.media_type
        or result.version.content_hash != source_selection.source_watermark
    ):
        raise ValueError("scoped_source_live_result_identity_mismatch")

    raw_payload = json.loads(raw_body)
    if (
        not isinstance(raw_payload, list)
        or len(raw_payload) < 2
        or not isinstance(raw_payload[1], list)
        or any(not isinstance(row, Mapping) for row in raw_payload[1])
    ):
        raise ValueError("scoped_source_live_raw_rows_invalid")
    source_entry = passport_mapping.get("source_authority_entry")
    if source_entry is not None:
        if not isinstance(source_entry, Mapping):
            raise ValueError("scoped_source_declaration_carrier_invalid")
        verify_declared_source_geography(
            AcquisitionAuthorityEntry.model_validate(dict(source_entry)),
            connector_id=proof.authorization.connector_id,
            raw_body=raw_body,
        )
    expected = normalize_worldbank_records(raw_payload[1], str(registration["request_dataset_id"]))
    registered_countries = registration.get("country_codes")
    if (
        not isinstance(registered_countries, Sequence)
        or isinstance(registered_countries, (str, bytes, bytearray))
        or any(not isinstance(value, str) for value in registered_countries)
        or not _legacy_wdi_normalized_coordinates_match(
            expected.to_dict(orient="records"),
            indicator_id=str(registration["request_dataset_id"]),
            country_codes=registered_countries,
        )
    ):
        raise ValueError("scoped_source_live_coordinate_mismatch")
    actual = result.data
    if isinstance(actual, pd.DataFrame):
        actual_frame = actual
    elif isinstance(actual, Sequence) and not isinstance(actual, (str, bytes, bytearray)):
        actual_frame = pd.DataFrame(actual)
    else:
        raise ValueError("scoped_source_live_result_unsupported")
    if (
        list(actual_frame.columns) != list(expected.columns)
        or not actual_frame.reset_index(drop=True).equals(expected.reset_index(drop=True))
        or result.row_count != len(expected)
    ):
        raise ValueError("scoped_source_live_normalized_projection_mismatch")
    rows_body = normalized_acquisition_source_body(result)
    if (
        source_selection.measured_source_body_sha256 is None
        or "sha256:" + hashlib.sha256(rows_body).hexdigest()
        != source_selection.measured_source_body_sha256
    ):
        raise ValueError("scoped_source_live_measured_content_mismatch")
    return rows_body


def _legacy_wdi_normalized_coordinates_match(
    rows: Sequence[Mapping[str, object]],
    *,
    indicator_id: str,
    country_codes: Sequence[str],
) -> bool:
    """Retain the bounded historical WDI coordinate check for old readers.

    Explicit authority replay uses the registered live transport owner's
    complete response validator instead of this compatibility predicate.
    """
    if not indicator_id or not country_codes or any(not code for code in country_codes):
        return False
    return all(
        row.get("indicator_id") == indicator_id and row.get("country_code") in country_codes
        for row in rows
    )


def _read_authority_bound_live_source_body(
    store: VerifiableCoreJSONArtifactProfileReader,
    *,
    authority: CanonicalAcquisitionAuthority,
    passport_mapping: Mapping[str, object],
    source_selection: ScopedSourceSelection,
    proof: LiveSourceExecutionEvidence,
) -> bytes:
    """Reopen one live body through the exact authority selected by its passport."""
    from polisyos.core.contracts import DataSnapshot
    from polisyos.data_forge.domains.catalog.knowledge.acquisition_authority import (
        AcquisitionAuthorityEntry,
    )
    from polisyos.data_forge.domains.catalog.knowledge.acquisition_authority import (
        CanonicalAcquisitionAuthority as CanonicalAuthorityType,
    )

    if type(authority) is not CanonicalAuthorityType:
        raise ValueError("scoped_source_live_canonical_authority_required")
    passport_version = passport_mapping.get("schema_version")
    if passport_version not in {
        "polisyos.runtime.acquisition_admission_passport.v2",
        "polisyos.runtime.acquisition_admission_passport.v3",
    }:
        raise ValueError("scoped_source_live_selected_passport_required")
    entry_mapping = passport_mapping.get("source_authority_entry")
    registration = passport_mapping.get("registration")
    if not isinstance(registration, Mapping):
        raise ValueError("scoped_source_live_authority_projection_missing")
    if passport_version == "polisyos.runtime.acquisition_admission_passport.v3":
        if not isinstance(entry_mapping, Mapping):
            raise ValueError("scoped_source_live_authority_projection_missing")
    elif entry_mapping is not None:
        raise ValueError("scoped_source_live_authority_projection_invalid")
    try:
        declared_entry = (
            AcquisitionAuthorityEntry.model_validate(dict(entry_mapping))
            if isinstance(entry_mapping, Mapping)
            else None
        )
        reselected = scoped_source_selection_from_passport_mapping(
            passport_mapping,
            source_receipt_ref=source_selection.source_receipt_ref,
            source_passport_ref=source_selection.source_passport_ref,
            source_boundary_candidate_ref=source_selection.source_boundary_candidate_ref,
            source_record_ref=source_selection.source_record_ref,
        )
    except (TypeError, ValueError) as exc:
        raise ValueError("scoped_source_live_authority_projection_invalid") from exc

    entry_id = passport_mapping.get("authority_entry_id")
    if not isinstance(entry_id, str):
        raise ValueError("scoped_source_live_authority_projection_missing")
    try:
        resolved = authority.resolve(entry_id)
    except Exception as exc:
        raise ValueError("scoped_source_live_authority_unresolved") from exc
    entry = resolved.entry

    if (
        entry.source_lane != "live_fetch"
        or entry.entry_id != entry_id
        or (declared_entry is not None and declared_entry != entry)
        or (declared_entry is not None and entry.model_dump(mode="json") != dict(entry_mapping))
        or entry.target_variable != passport_mapping.get("variable_id")
        or entry.source_lane != passport_mapping.get("source_lane")
        or entry.landing_dataset_id != registration.get("catalog_dataset_id")
        or entry.landing_distribution_id != registration.get("distribution_id")
        or proof.authorization.connector_id != registration.get("connector_id")
        or proof.raw_artifact_ref is None
        or proof.raw_body_sha256 != source_selection.source_watermark
        or str(proof.raw_artifact_id) != source_selection.source_watermark
        or str(proof.normalized_data_artifact_id)
        != str(source_selection.source_record_ref.artifact_id)
        or reselected != source_selection
    ):
        raise ValueError("scoped_source_live_authority_source_mismatch")

    expected_registration = resolved.registration.model_dump(mode="json")
    expected_binding = resolved.field_binding.model_dump(mode="json")
    passport_binding = registration.get("field_binding")
    if (
        resolved.registry_content_sha256
        != passport_mapping.get("authority_registry_content_sha256")
        or resolved.authority_provision_id != passport_mapping.get("authority_provision_id")
        or resolved.authority_provision_content_sha256
        != passport_mapping.get("authority_provision_content_sha256")
        or resolved.baseline_content_sha256 != passport_mapping.get("baseline_content_sha256")
        or resolved.upstream_catalog_projection_sha256
        != passport_mapping.get("upstream_catalog_projection_sha256")
        or expected_registration != dict(registration)
        or expected_binding != passport_binding
        or expected_binding != passport_mapping.get("field_binding")
        or resolved.field_binding.binding_id != source_selection.binding_id
    ):
        raise ValueError("scoped_source_live_authority_projection_mismatch")

    try:
        selected_snapshot_bytes = _read_exact_selected_bytes(store, proof.data_snapshot_ref)
        snapshot = validate_core_model_json_artifact(
            DataSnapshot,
            store,
            proof.data_snapshot_ref,
            raw_payload_bytes=selected_snapshot_bytes,
        )
    except (FileNotFoundError, OSError, TypeError, ValueError) as exc:
        raise ValueError("scoped_source_live_selected_snapshot_unavailable") from exc
    if (
        artifact_ref_identity_key(snapshot.data_ref)
        != artifact_ref_identity_key(source_selection.source_record_ref)
        or source_selection.source_record_ref.manifest_profile_sha256 is None
        or snapshot.data_ref.manifest_profile_sha256 is None
        or proof.data_snapshot_ref.manifest_profile_sha256 is None
    ):
        raise ValueError("scoped_source_live_selected_record_mismatch")

    try:
        body = authority.resolve_live_source_body(entry.entry_id, proof, store)
    except Exception as exc:
        raise ValueError("scoped_source_live_authority_replay_failed") from exc
    if (
        source_selection.measured_source_body_sha256 is None
        or "sha256:" + hashlib.sha256(body).hexdigest()
        != source_selection.measured_source_body_sha256
    ):
        raise ValueError("scoped_source_live_measured_content_mismatch")
    return body


def _manifest_selected_ref(manifest: ArtifactManifest) -> ArtifactRef:
    """Reconstruct a manifest's exact selected ref using the canonical profile digest."""

    return ArtifactRef(
        artifact_id=manifest.artifact_id,
        kind=manifest.kind,
        media_type=manifest.media_type,
        manifest_profile_sha256=artifact_manifest_profile_sha256(manifest),
    )


def _source_selection_for_projection(
    store: CoreJSONArtifactStore,
    *,
    projection: ActivatedAcquisitionObservationProjection,
    receipt_ref: ArtifactRef,
    passport: ActivatedAcquisitionPassport,
) -> ScopedSourceSelection:
    """Rebuild the shared selected source mapping from its owner evidence."""
    selected_receipt = _selected_exact_ref(store, receipt_ref)
    selected_passport = _selected_exact_ref(store, projection.passport_ref)
    boundary_ref = _selected_exact_ref(store, passport.semantic_boundary_candidate_ref)
    boundary_mapping = epoch.load_verified_epoch_statement(
        store=store,
        ref=boundary_ref,
        expected_kind="epoch.acquisition_semantic_boundary_candidate",
    )
    boundary_statement = epoch.AcquisitionSemanticBoundaryCandidateStatement.model_validate(
        boundary_mapping
    )
    source_record_ref = _selected_exact_ref(store, boundary_statement.source_record_ref)
    if boundary_statement.source_record_content_hash != str(source_record_ref.artifact_id):
        raise _AssessmentRefusal("source_boundary_record_watermark_mismatch")
    try:
        return scoped_source_selection_from_passport_mapping(
            passport.model_dump(mode="json"),
            source_receipt_ref=SelectedVariableBindingRef.model_validate(
                selected_receipt.model_dump(mode="json")
            ),
            source_passport_ref=SelectedVariableBindingRef.model_validate(
                selected_passport.model_dump(mode="json")
            ),
            source_boundary_candidate_ref=SelectedVariableBindingRef.model_validate(
                boundary_ref.model_dump(mode="json")
            ),
            source_record_ref=SelectedVariableBindingRef.model_validate(
                source_record_ref.model_dump(mode="json")
            ),
        )
    except (TypeError, ValueError) as exc:
        raise _AssessmentRefusal("source_occurrence_replay_failed") from exc


def _materialize_occurrence(
    store: CoreJSONArtifactStore,
    *,
    projection: ActivatedAcquisitionObservationProjection,
    observation: CanonicalAcquisitionObservation,
    observation_content_sha256: str,
    receipt_ref: ArtifactRef,
    passport: ActivatedAcquisitionPassport,
    expected_transform: object,
    authority: CanonicalAcquisitionAuthority | None = None,
) -> tuple[ScopedSourceSelection, ScopedMeasurementOccurrence]:
    """Build the occurrence only after replaying its exact admitted source bytes."""

    source_selection = _source_selection_for_projection(
        store, projection=projection, receipt_ref=receipt_ref, passport=passport
    )
    try:
        passport_mapping = passport.model_dump(mode="json")
        witness = (
            None
            if expected_transform is None
            else FixedUnitTransformWitness.model_validate(
                expected_transform.model_dump(mode="json")
            )
        )
        replayed = replay_scoped_measurement_occurrence(
            read_scoped_measurement_source_body(
                store,
                passport_mapping=passport_mapping,
                source_selection=source_selection,
                authority=authority,
            ),
            observation_id=observation.observation_id,
            source_selection=source_selection,
            unit_transform_evidence=witness,
        )
    except (TypeError, ValueError) as exc:
        raise _AssessmentRefusal("source_occurrence_replay_failed") from exc
    if (
        replayed.observation_content_sha256 != observation_content_sha256
        or replayed.observation_id != observation.observation_id
        or replayed.canonical_value != str(observation.value)
    ):
        raise _AssessmentRefusal("source_occurrence_replay_mismatch")
    return source_selection, replayed


def _persist_occurrence(
    store: CoreJSONArtifactStore,
    occurrence: MeasurementOccurrence,
) -> ScopedMeasurementOccurrenceRef:
    """Persist and immediately reopen the exact source occurrence and lineage."""

    inputs = list(scoped_measurement_occurrence_manifest_inputs(occurrence))
    raw_ref = store.put_json(
        occurrence,
        PutOptions(
            kind=occurrence.ARTIFACT_KIND,
            media_type=occurrence.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=occurrence.ARTIFACT_SCHEMA_NAME,
                version=occurrence.ARTIFACT_SCHEMA_VERSION,
            ),
            inputs=inputs,
        ),
        return_selected_profile=True,
    )
    selected_ref = ScopedMeasurementOccurrenceRef.model_validate(raw_ref.model_dump(mode="json"))
    loaded = load_scoped_measurement_occurrence(store, selected_ref)
    if loaded != occurrence or store.get_manifest(selected_ref).inputs != inputs:
        raise _AssessmentRefusal("measurement_occurrence_readback_mismatch")
    return selected_ref


def _persist_correspondence_basis(
    store: CoreJSONArtifactStore,
    basis: ScopedCorrespondenceBasis,
) -> ScopedCorrespondenceBasisRef:
    """Persist the exact selected same-definition relation and direct lineage."""

    inputs = list(scoped_correspondence_basis_manifest_inputs(basis))
    raw_ref = store.put_json(
        basis,
        PutOptions(
            kind=basis.ARTIFACT_KIND,
            media_type=basis.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=basis.ARTIFACT_SCHEMA_NAME,
                version=basis.ARTIFACT_SCHEMA_VERSION,
            ),
            inputs=inputs,
        ),
        return_selected_profile=True,
    )
    selected_ref = ScopedCorrespondenceBasisRef.model_validate(raw_ref.model_dump(mode="json"))
    loaded = validate_core_model_json_artifact(ScopedCorrespondenceBasis, store, selected_ref)
    if loaded != basis or store.get_manifest(selected_ref).inputs != inputs:
        raise _AssessmentRefusal("correspondence_basis_readback_mismatch")
    return selected_ref


def _sha256_mapping(value: Mapping[str, object]) -> str:
    from polisyos.fabric.data_plane import content_sha256

    return content_sha256(value)


def _result(
    *,
    source_observation_id: str,
    source_definition_ref: VariableSemanticDefinitionRef,
    source_representation_ref: VariableRepresentationRef,
    model_interface_ref: ArtifactRef,
    model_port_id: str,
    status: str,
    target_definition_ref: VariableSemanticDefinitionRef | None = None,
    target_representation_ref: VariableRepresentationRef | None = None,
    binding_profile_ref: MeasurementBindingProfileRef | None = None,
    occurrence_ref: ScopedMeasurementOccurrenceRef | None = None,
    correspondence_basis_ref: ScopedCorrespondenceBasisRef | None = None,
    recomputed_axes: tuple[MeasurementAxis, ...] = (),
    optional_unknown_axes: tuple[MeasurementAxis, ...] = (),
    limitation_codes: tuple[str, ...] = (),
    refusal_codes: tuple[str, ...] = (),
    semantic_correspondence: str = "not_established",
) -> MeasurementCorrespondenceResult:
    return MeasurementCorrespondenceResult(
        status=status,
        source_observation_id=source_observation_id,
        source_definition_ref=source_definition_ref,
        source_representation_ref=source_representation_ref,
        model_interface_ref=model_interface_ref,
        model_port_id=model_port_id,
        target_definition_ref=target_definition_ref,
        target_representation_ref=target_representation_ref,
        binding_profile_ref=binding_profile_ref,
        occurrence_ref=occurrence_ref,
        correspondence_basis_ref=correspondence_basis_ref,
        recomputed_axes=recomputed_axes,
        optional_unknown_axes=optional_unknown_axes,
        limitation_codes=limitation_codes,
        refusal_codes=refusal_codes,
        semantic_correspondence=semantic_correspondence,
    )


def assess_entity_vector_to_model_candidate(
    store: CoreJSONArtifactStore,
    *,
    source_meaning_ref: SelectedEntityVectorSourceMeaningRef,
    obligation_set_ref: ArtifactRef,
    step_subject: ModelInputStepSubject,
    read_limits: CoreJsonReadLimits,
) -> tuple[ScopedCorrespondenceEvaluation, EntityVectorCorrespondenceBasisRef | None]:
    """Replay one selected entity-vector declaration against a model port.

    The result is candidate-only. A successful comparison recomputes equality
    between selected semantic definitions and representation axes; it does not
    establish empirical meaning, source currentness, representativeness, or
    permission for a current method call. Source JSON is reopened with bounded
    Core readers and its generic parallel-array layout, membership, cardinality,
    and finite numeric values are checked before a basis is persisted. The
    original obligation set resolves the exact interface and step scope; a
    caller-supplied scope cannot turn a declaration into a positive predicate.

    Args:
        store: Core JSON artifact store shared by the Catalog owner.
        source_meaning_ref: Exact persisted declaration for one selected source
            view, member pointer, value pointer, and consumer-declared scope.
        obligation_set_ref: Exact original full-horizon model-input preflight.
        step_subject: One original obligation and port-step coordinate whose
            scope is resolved against the selected model clock.
        read_limits: Explicit byte, depth, and element limits for the selected
            source JSON read.

    Returns:
        tuple[ScopedCorrespondenceEvaluation, EntityVectorCorrespondenceBasisRef | None]:
        Recomputed candidate/refusal and its persisted basis reference when
        candidate predicates pass. Refusals never carry a basis reference.
    """
    if type(step_subject) is not ModelInputStepSubject:
        return _entity_vector_refusal("entity_vector_step_subject_untyped"), None
    try:
        resolution = resolve_model_input_step_subjects(
            store,
            obligation_set_ref=obligation_set_ref,
            subjects=(step_subject,),
        )
    except (FileNotFoundError, OSError, TypeError, ValueError) as exc:
        return _entity_vector_refusal(_entity_vector_refusal_code(exc)), None
    return _assess_entity_vector_to_model_candidate_from_resolution(
        store,
        source_meaning_ref=source_meaning_ref,
        step_subject=step_subject,
        resolution=resolution,
        read_limits=read_limits,
    )


def _assess_entity_vector_to_model_candidate_from_resolution(
    store: CoreJSONArtifactStore,
    *,
    source_meaning_ref: SelectedEntityVectorSourceMeaningRef,
    step_subject: ModelInputStepSubject,
    resolution: ModelInputStepSelectionResolution,
    read_limits: CoreJsonReadLimits,
) -> tuple[ScopedCorrespondenceEvaluation, EntityVectorCorrespondenceBasisRef | None]:
    """Evaluate and persist one candidate using an existing Core step replay."""
    try:
        if (
            type(read_limits) is not CoreJsonReadLimits
            or type(resolution) is not ModelInputStepSelectionResolution
            or type(step_subject) is not ModelInputStepSubject
        ):
            raise _AssessmentRefusal("entity_vector_bounded_step_inputs_required")
        resolved_scopes = tuple(
            scope
            for scope in resolution.coverage.supplied_step_scopes
            if (scope.port_id, scope.step)
            == (step_subject.step_scope.port_id, step_subject.step_scope.step)
        )
        if len(resolved_scopes) != 1 or resolved_scopes[0] != step_subject.step_scope:
            raise _AssessmentRefusal("entity_vector_step_scope_not_recomputed")
        expected_scope = resolved_scopes[0].scope
        selected_source_meaning_ref = SelectedEntityVectorSourceMeaningRef.model_validate(
            _selected_exact_ref(store, source_meaning_ref).model_dump(mode="json")
        )
        source_meaning = load_selected_entity_vector_source_meaning(
            store, selected_source_meaning_ref
        )
        selected_set = resolution.obligation_set
        selected_interface_ref = SelectedVariableBindingRef.model_validate(
            _selected_exact_ref(store, selected_set.invocation.interface_ref).model_dump(
                mode="json"
            )
        )
        model_port_id = step_subject.step_scope.port_id
        interface = load_program_graph_input_interface(store, selected_interface_ref)
        if artifact_ref_identity_key(interface.registry_bundle_ref) != artifact_ref_identity_key(
            source_meaning.source_registry_bundle_ref
        ):
            raise _AssessmentRefusal("entity_vector_registry_bundle_mismatch")
        selected_ports = tuple(port for port in interface.ports if port.port_id == model_port_id)
        if len(selected_ports) != 1:
            raise _AssessmentRefusal("entity_vector_model_port_not_unique")
        model_port = selected_ports[0]
        if type(model_port) is not ModelInputPort or model_port.entity_axis_ref is None:
            raise _AssessmentRefusal("entity_vector_model_port_axis_required")
        selected_obligation_refs = tuple(
            (ref, member)
            for ref, member in zip(
                selected_set.obligation_refs, resolution.obligations, strict=True
            )
            if artifact_ref_identity_key(ref)
            == artifact_ref_identity_key(step_subject.model_input_obligation_ref)
        )
        if len(selected_obligation_refs) != 1 or selected_obligation_refs[0][1].port != model_port:
            raise _AssessmentRefusal("entity_vector_step_origin_port_mismatch")

        selected_axis_ref = _selected_exact_ref(store, model_port.entity_axis_ref)
        _replay_entity_vector_source_layout(
            store,
            source_meaning=source_meaning,
            model_port=model_port,
            axis_ref=selected_axis_ref,
            read_limits=read_limits,
        )

        source_definition_ref = VariableSemanticDefinitionRef.model_validate(
            _selected_exact_ref(store, source_meaning.source_definition_ref).model_dump(mode="json")
        )
        source_representation_ref = VariableRepresentationRef.model_validate(
            _selected_exact_ref(store, source_meaning.source_representation_ref).model_dump(
                mode="json"
            )
        )
        source_definition = validate_core_model_json_artifact(
            VariableSemanticDefinition, store, source_definition_ref
        )
        source_representation = load_variable_representation(store, source_representation_ref)
        _reopen_definition_evidence(store, source_definition)

        target_definition_ref = VariableSemanticDefinitionRef.model_validate(
            _selected_exact_ref(store, model_port.semantic_definition_ref).model_dump(mode="json")
        )
        target_representation_ref = VariableRepresentationRef.model_validate(
            _selected_exact_ref(store, model_port.representation_ref).model_dump(mode="json")
        )
        binding_profile_ref = MeasurementBindingProfileRef.model_validate(
            _selected_exact_ref(store, model_port.binding_profile_ref).model_dump(mode="json")
        )
        target_definition = validate_core_model_json_artifact(
            VariableSemanticDefinition, store, target_definition_ref
        )
        target_representation = load_variable_representation(store, target_representation_ref)
        profile = validate_core_model_json_artifact(
            MeasurementBindingProfile, store, binding_profile_ref
        )
        _reopen_definition_evidence(store, target_definition)

        registry_content = _load_reconciled_registry_bundle_content(
            store, source_meaning.source_registry_bundle_ref
        )
        units = registry_content.units_registry
        source_unit: UnitSpecType | None = (
            None if units is None else units.units.get(source_representation.unit_id)
        )
        target_unit: UnitSpecType | None = (
            None if units is None else units.units.get(target_representation.unit_id)
        )
        basis = EntityVectorCorrespondenceBasis(
            source_meaning_ref=selected_source_meaning_ref,
            model_interface_ref=selected_interface_ref,
            model_port_id=model_port_id,
            target_definition_ref=target_definition_ref,
            target_representation_ref=target_representation_ref,
            binding_profile_ref=binding_profile_ref,
            scope=expected_scope,
        )
        evaluation = evaluate_entity_vector_correspondence_basis(
            basis=basis,
            source_meaning_ref=selected_source_meaning_ref,
            source_meaning=source_meaning,
            source_definition_ref=source_definition_ref,
            source_definition=source_definition,
            source_representation_ref=source_representation_ref,
            source_representation=source_representation,
            source_registry_bundle_ref=source_meaning.source_registry_bundle_ref,
            source_unit=source_unit,
            target_unit=target_unit,
            target_definition_ref=target_definition_ref,
            target_definition=target_definition,
            target_representation_ref=target_representation_ref,
            target_representation=target_representation,
            binding_profile_ref=binding_profile_ref,
            profile=profile,
            model_interface_ref=selected_interface_ref,
            model_port=model_port,
            expected_scope=expected_scope,
        )
        if evaluation.status == "refused":
            return evaluation, None

        basis_ref = _persist_entity_vector_correspondence_basis(store, basis)
        reopened_basis = load_entity_vector_correspondence_basis(store, basis_ref)
        if reopened_basis != basis:
            raise _AssessmentRefusal("entity_vector_correspondence_basis_readback_mismatch")
        reopened_meaning = load_selected_entity_vector_source_meaning(
            store, selected_source_meaning_ref
        )
        reopened_interface = load_program_graph_input_interface(store, selected_interface_ref)
        reopened_ports = tuple(
            port for port in reopened_interface.ports if port.port_id == model_port_id
        )
        if len(reopened_ports) != 1:
            raise _AssessmentRefusal("entity_vector_model_port_not_unique")
        reopened_source_definition = validate_core_model_json_artifact(
            VariableSemanticDefinition, store, source_definition_ref
        )
        reopened_target_definition = validate_core_model_json_artifact(
            VariableSemanticDefinition, store, target_definition_ref
        )
        _reopen_definition_evidence(store, reopened_source_definition)
        _reopen_definition_evidence(store, reopened_target_definition)
        reopened_registry_content = _load_reconciled_registry_bundle_content(
            store, reopened_meaning.source_registry_bundle_ref
        )
        reopened_units = reopened_registry_content.units_registry
        reopened_source_representation = load_variable_representation(
            store, source_representation_ref
        )
        reopened_target_representation = load_variable_representation(
            store, target_representation_ref
        )
        reopened_source_unit: UnitSpecType | None = (
            None
            if reopened_units is None
            else reopened_units.units.get(reopened_source_representation.unit_id)
        )
        reopened_target_unit: UnitSpecType | None = (
            None
            if reopened_units is None
            else reopened_units.units.get(reopened_target_representation.unit_id)
        )
        replayed = evaluate_entity_vector_correspondence_basis(
            basis=reopened_basis,
            source_meaning_ref=selected_source_meaning_ref,
            source_meaning=reopened_meaning,
            source_definition_ref=source_definition_ref,
            source_definition=reopened_source_definition,
            source_representation_ref=source_representation_ref,
            source_representation=reopened_source_representation,
            source_registry_bundle_ref=reopened_meaning.source_registry_bundle_ref,
            source_unit=reopened_source_unit,
            target_unit=reopened_target_unit,
            target_definition_ref=target_definition_ref,
            target_definition=reopened_target_definition,
            target_representation_ref=target_representation_ref,
            target_representation=reopened_target_representation,
            binding_profile_ref=binding_profile_ref,
            profile=validate_core_model_json_artifact(
                MeasurementBindingProfile, store, binding_profile_ref
            ),
            model_interface_ref=selected_interface_ref,
            model_port=reopened_ports[0],
            expected_scope=expected_scope,
        )
        if replayed != evaluation or replayed.status != "candidate":
            raise _AssessmentRefusal("entity_vector_correspondence_replay_mismatch")
        return replayed, basis_ref
    except (_AssessmentRefusal, OverlayAdmissionError) as exc:
        return _entity_vector_refusal(exc.code), None
    except (FileNotFoundError, OSError, TypeError, ValueError) as exc:
        return _entity_vector_refusal(_entity_vector_refusal_code(exc)), None


def prepare_registered_entity_vector_input_steps(
    store: CoreJSONArtifactStore,
    *,
    data_snapshot_ref: ArtifactRef,
    obligation_set_ref: ArtifactRef,
    source_inputs: tuple[tuple[ModelInputStepSubject, SelectedEntityVectorSourceMeaning], ...],
    read_limits: CoreJsonReadLimits,
) -> ResolvedInputBindingManifestRef:
    """Persist a complete candidate vector selection for registered method ports.

    The source inputs pair one selected meaning declaration with each original
    model-owned `(port, step)` subject. Core reopens the full obligation set and
    computes the coverage denominator. Each target port and entity axis is
    derived from that selected interface; callers cannot substitute a free
    axis. The original DataSnapshot predecessor is checked against the input
    bindings selected by the same invocation and is recorded unchanged in
    manifest 4.0. This only stages candidate inputs for Foundry's independent
    source replay and typed vector alignment.

    Args:
        store: Core JSON artifact store shared by Catalog and Foundry.
        data_snapshot_ref: Exact original predecessor from the invocation's
            selected `FoundryInputBindings` artifact.
        obligation_set_ref: Exact selected original full-horizon preflight set.
        source_inputs: Nonempty, canonical `(step subject, source meaning)` rows.
        read_limits: Explicit bounds for each selected generic JSON source view.

    Returns:
        ResolvedInputBindingManifestRef: Selected direct vector manifest v4.

    Raises:
        ValueError: If a step, source declaration, full predecessor, coverage,
            or candidate correspondence fails replay.
    """
    if (
        type(read_limits) is not CoreJsonReadLimits
        or type(source_inputs) is not tuple
        or not source_inputs
        or len(source_inputs) > 32
        or any(type(row) is not tuple or len(row) != 2 for row in source_inputs)
    ):
        raise _AssessmentRefusal("entity_vector_step_input_inventory_invalid")
    subjects: tuple[ModelInputStepSubject, ...] = tuple(row[0] for row in source_inputs)
    meanings: tuple[SelectedEntityVectorSourceMeaning, ...] = tuple(row[1] for row in source_inputs)
    if any(
        type(subject) is not ModelInputStepSubject
        or type(meaning) is not SelectedEntityVectorSourceMeaning
        for subject, meaning in zip(subjects, meanings, strict=True)
    ):
        raise _AssessmentRefusal("entity_vector_step_input_inventory_invalid")
    step_keys = tuple((row.step_scope.port_id, row.step_scope.step) for row in subjects)
    if step_keys != tuple(sorted(set(step_keys))):
        raise _AssessmentRefusal("entity_vector_step_input_inventory_noncanonical")

    selected_obligation_set_ref = _selected_exact_ref(store, obligation_set_ref)
    selected_obligation_set = validate_core_model_json_artifact(
        ModelInputObligationSet, store, selected_obligation_set_ref
    )
    predecessor_input_bindings_ref = _selected_exact_ref(
        store, selected_obligation_set.invocation.input_bindings_ref
    )
    original_input_bindings = validate_core_model_json_artifact(
        FoundryInputBindings, store, predecessor_input_bindings_ref
    )
    if (
        original_input_bindings.selected_method_inputs is not None
        or original_input_bindings.selected_method_input_steps is not None
    ):
        raise _AssessmentRefusal("foundry_selected_method_input_step_original_prestate_required")

    resolution = resolve_model_input_step_subjects(
        store,
        obligation_set_ref=selected_obligation_set_ref,
        subjects=subjects,
    )
    if artifact_ref_identity_key(
        resolution.obligation_set.invocation.input_bindings_ref
    ) != artifact_ref_identity_key(predecessor_input_bindings_ref):
        raise _AssessmentRefusal("entity_vector_original_predecessor_context_mismatch")
    coverage = resolution.coverage
    try:
        coverage.require_complete()
    except ValueError as exc:
        raise _AssessmentRefusal("entity_vector_step_coverage_incomplete") from exc

    invocation = resolution.obligation_set.invocation
    selected_interface_ref = SelectedVariableBindingRef.model_validate(
        _selected_exact_ref(store, invocation.interface_ref).model_dump(mode="json")
    )
    interface = load_program_graph_input_interface(store, selected_interface_ref)
    selected_registry_ref = _selected_exact_ref(store, invocation.registry_bundle_ref)
    original_input_bindings_ref = predecessor_input_bindings_ref
    original_input_bindings_manifest = store.get_manifest(original_input_bindings_ref)
    _require_exact_input_role(
        original_input_bindings_manifest,
        "input.data_snapshot_ref",
        original_input_bindings.data_snapshot_ref,
        refusal_code="entity_vector_original_snapshot_lineage_mismatch",
    )
    _require_exact_input_role(
        original_input_bindings_manifest,
        "input.registry_bundle_ref",
        original_input_bindings.registry_bundle_ref,
        refusal_code="entity_vector_original_registry_lineage_mismatch",
    )
    _require_exact_input_role(
        original_input_bindings_manifest,
        "artifact.bound_state_snapshot_ref",
        original_input_bindings.bound_state_snapshot_ref,
        refusal_code="entity_vector_original_prestate_lineage_mismatch",
    )
    original_data_snapshot_ref = _selected_exact_ref(
        store, original_input_bindings.data_snapshot_ref
    )
    supplied_data_snapshot_ref = _selected_exact_ref(store, data_snapshot_ref)
    if artifact_ref_identity_key(supplied_data_snapshot_ref) != artifact_ref_identity_key(
        original_data_snapshot_ref
    ):
        raise _AssessmentRefusal("entity_vector_original_predecessor_mismatch")
    if artifact_ref_identity_key(original_input_bindings.registry_bundle_ref) != (
        artifact_ref_identity_key(selected_registry_ref)
    ):
        raise _AssessmentRefusal("entity_vector_invocation_registry_mismatch")
    if artifact_ref_identity_key(original_input_bindings.bound_state_snapshot_ref) != (
        artifact_ref_identity_key(resolution.obligation_set.prestate_ref)
    ):
        raise _AssessmentRefusal("entity_vector_original_prestate_mismatch")

    obligations_by_ref = {
        artifact_ref_identity_key(ref): obligation
        for ref, obligation in zip(
            resolution.obligation_set.obligation_refs, resolution.obligations, strict=True
        )
    }
    entity_vector_steps: list[ResolvedEntityVectorInputAtStep] = []
    binding_ids: set[str] = set()
    for subject, source_meaning in zip(subjects, meanings, strict=True):
        obligation_ref = _selected_exact_ref(store, subject.model_input_obligation_ref)
        obligation = obligations_by_ref.get(artifact_ref_identity_key(obligation_ref))
        if obligation is None:
            raise _AssessmentRefusal("entity_vector_step_origin_not_selected")
        model_port = obligation.port
        if (
            model_port.carrier != "method_input"
            or model_port.port_id != subject.step_scope.port_id
            or model_port.entity_axis_ref is None
            or model_port.physical_encoding is None
            or len(model_port.physical_encoding.shape) != 1
        ):
            raise _AssessmentRefusal("entity_vector_method_vector_port_required")
        interface_ports = tuple(
            port for port in interface.ports if port.port_id == model_port.port_id
        )
        if len(interface_ports) != 1 or interface_ports[0] != model_port:
            raise _AssessmentRefusal("entity_vector_interface_port_mismatch")
        if source_meaning.source_scope != subject.step_scope.scope or artifact_ref_identity_key(
            source_meaning.source_registry_bundle_ref
        ) != artifact_ref_identity_key(selected_registry_ref):
            raise _AssessmentRefusal("entity_vector_candidate_scope_or_registry_mismatch")

        source_meaning_ref = _persist_entity_vector_source_meaning(store, source_meaning)
        evaluation, correspondence_ref = _assess_entity_vector_to_model_candidate_from_resolution(
            store,
            source_meaning_ref=source_meaning_ref,
            step_subject=subject,
            resolution=resolution,
            read_limits=read_limits,
        )
        if evaluation.status != "candidate" or correspondence_ref is None:
            code = (
                evaluation.refusal_codes[0]
                if evaluation.refusal_codes
                else "entity_vector_candidate_refused"
            )
            raise _AssessmentRefusal(code)

        axis_ref = _selected_exact_ref(store, model_port.entity_axis_ref)
        selection = ResolvedEntityVectorInput(
            binding_id=_entity_vector_binding_id(
                model_port.port_id, subject.step_scope.step, source_meaning_ref
            ),
            model_input_obligation_ref=SelectedVariableBindingRef.model_validate(
                obligation_ref.model_dump(mode="json")
            ),
            model_interface_ref=selected_interface_ref,
            model_port_id=model_port.port_id,
            entity_axis_ref=SelectedVariableBindingRef.model_validate(
                axis_ref.model_dump(mode="json")
            ),
            source_descriptor=source_meaning.source_descriptor,
            source_meaning_ref=source_meaning_ref,
            correspondence_ref=correspondence_ref,
        )
        if selection.binding_id in binding_ids:
            raise _AssessmentRefusal("entity_vector_binding_id_duplicate")
        binding_ids.add(selection.binding_id)
        entity_vector_steps.append(
            ResolvedEntityVectorInputAtStep(
                step_scope=subject.step_scope,
                selection=selection,
            )
        )

    retained_binding_ids = tuple(
        sorted(
            rule.binding_id
            for rule in original_input_bindings.rules
            if rule.target_slot_id in resolution.obligation_set.supplied_initial_slots
        )
    )
    manifest = ResolvedInputBindingManifest(
        schema_version="4.0",
        data_snapshot_ref=SelectedVariableBindingRef.model_validate(
            original_data_snapshot_ref.model_dump(mode="json")
        ),
        model_input_obligation_set_ref=SelectedVariableBindingRef.model_validate(
            selected_obligation_set_ref.model_dump(mode="json")
        ),
        entity_vector_steps=tuple(entity_vector_steps),
        retained_binding_ids=retained_binding_ids,
    )
    manifest_ref = persist_resolved_input_binding_manifest(store, manifest)
    reopened_manifest = load_resolved_input_binding_manifest(store, manifest_ref)
    if reopened_manifest != manifest:
        raise _AssessmentRefusal("entity_vector_manifest_readback_mismatch")
    return manifest_ref


def _persist_entity_vector_source_meaning(
    store: CoreJSONArtifactStore,
    source_meaning: SelectedEntityVectorSourceMeaning,
) -> SelectedEntityVectorSourceMeaningRef:
    """Persist and reopen one exact consumer-declared vector source view."""
    if type(source_meaning) is not SelectedEntityVectorSourceMeaning:
        raise _AssessmentRefusal("entity_vector_source_meaning_untyped")
    try:
        checked = SelectedEntityVectorSourceMeaning.model_validate(
            source_meaning.model_dump(mode="python")
        )
        raw_ref = store.put_json(
            checked,
            PutOptions(
                kind=checked.ARTIFACT_KIND,
                media_type=checked.ARTIFACT_MEDIA_TYPE,
                schema=SchemaInfo(
                    name=checked.ARTIFACT_SCHEMA_NAME,
                    version=checked.ARTIFACT_SCHEMA_VERSION,
                ),
                inputs=list(selected_entity_vector_source_meaning_manifest_inputs(checked)),
            ),
            return_selected_profile=True,
        )
        selected_ref = SelectedEntityVectorSourceMeaningRef.model_validate(
            raw_ref.model_dump(mode="json")
        )
        reopened = load_selected_entity_vector_source_meaning(store, selected_ref)
        if reopened != checked:
            raise _AssessmentRefusal("entity_vector_source_meaning_readback_mismatch")
        return selected_ref
    except _AssessmentRefusal:
        raise
    except (FileNotFoundError, OSError, TypeError, ValueError) as exc:
        raise _AssessmentRefusal(_entity_vector_refusal_code(exc)) from exc


def _persist_entity_vector_correspondence_basis(
    store: CoreJSONArtifactStore,
    basis: EntityVectorCorrespondenceBasis,
) -> EntityVectorCorrespondenceBasisRef:
    """Persist and reopen one exact candidate vector-to-port relation."""
    try:
        if type(basis) is not EntityVectorCorrespondenceBasis:
            raise _AssessmentRefusal("entity_vector_correspondence_basis_untyped")
        checked = EntityVectorCorrespondenceBasis.model_validate(basis.model_dump(mode="python"))
        inputs = list(entity_vector_correspondence_basis_manifest_inputs(checked))
        raw_ref = store.put_json(
            checked,
            PutOptions(
                kind=checked.ARTIFACT_KIND,
                media_type=checked.ARTIFACT_MEDIA_TYPE,
                schema=SchemaInfo(
                    name=checked.ARTIFACT_SCHEMA_NAME,
                    version=checked.ARTIFACT_SCHEMA_VERSION,
                ),
                inputs=inputs,
            ),
            return_selected_profile=True,
        )
        selected_ref = EntityVectorCorrespondenceBasisRef.model_validate(
            raw_ref.model_dump(mode="json")
        )
        reopened = load_entity_vector_correspondence_basis(store, selected_ref)
        if reopened != checked or store.get_manifest(selected_ref).inputs != inputs:
            raise _AssessmentRefusal("entity_vector_correspondence_basis_readback_mismatch")
        return selected_ref
    except _AssessmentRefusal:
        raise
    except (FileNotFoundError, OSError, TypeError, ValueError) as exc:
        raise _AssessmentRefusal(_entity_vector_refusal_code(exc)) from exc


def _load_reconciled_registry_bundle_content(
    store: CoreJSONArtifactStore,
    registry_bundle_ref: ArtifactRef,
) -> RegistryBundleContent:
    """Load selected registries only after the bundle and member edges reconcile."""
    selected_bundle_ref = _selected_exact_ref(store, registry_bundle_ref)
    try:
        bundle = load_registry_bundle(store, selected_bundle_ref)
        if artifact_ref_identity_key(bundle.bundle_ref) != artifact_ref_identity_key(
            selected_bundle_ref
        ):
            raise _AssessmentRefusal("entity_vector_registry_bundle_ref_mismatch")
        required = (
            (bundle.slot_registry, "slot_registry"),
            (bundle.merge_registry, "merge_registry"),
            (bundle.constraint_registry, "constraint_registry"),
            (bundle.mechanism_registry, "mechanism_registry"),
        )
        optional = (
            (bundle.selector_field_registry, "selector_field_registry"),
            (bundle.metric_registry, "metric_registry"),
            (bundle.units_registry, "units_registry"),
            (bundle.trust_registry, "trust_registry"),
            (bundle.predicate_registry, "predicate_registry"),
            (bundle.privacy_registry, "privacy_registry"),
        )
        registry_inputs = []
        for ref, role in required:
            if ref.manifest_profile_sha256 is None:
                raise _AssessmentRefusal("entity_vector_registry_member_profile_required")
            selected_ref = _selected_exact_ref(store, ref)
            if artifact_ref_identity_key(selected_ref) != artifact_ref_identity_key(ref):
                raise _AssessmentRefusal("entity_vector_registry_member_profile_mismatch")
            registry_inputs.append(input_ref_from_artifact_ref(selected_ref, role=role))
        for ref, role in optional:
            if ref is None:
                continue
            if ref.manifest_profile_sha256 is None:
                raise _AssessmentRefusal("entity_vector_registry_member_profile_required")
            selected_ref = _selected_exact_ref(store, ref)
            if artifact_ref_identity_key(selected_ref) != artifact_ref_identity_key(ref):
                raise _AssessmentRefusal("entity_vector_registry_member_profile_mismatch")
            registry_inputs.append(input_ref_from_artifact_ref(selected_ref, role=role))
        if tuple(store.get_manifest(selected_bundle_ref).inputs) != tuple(registry_inputs):
            raise _AssessmentRefusal("entity_vector_registry_bundle_lineage_mismatch")
        return load_registry_bundle_content(store, selected_bundle_ref)
    except _AssessmentRefusal:
        raise
    except (FileNotFoundError, OSError, TypeError, ValueError) as exc:
        raise _AssessmentRefusal(_entity_vector_refusal_code(exc)) from exc


def _require_exact_input_role(
    manifest: ArtifactManifest,
    role: str,
    ref: ArtifactRef,
    *,
    refusal_code: str,
) -> None:
    """Require one original selected input edge with exact identity/profile."""
    expected = input_ref_from_artifact_ref(ref, role=role)
    actual = tuple(edge for edge in manifest.inputs if edge.role == role)
    if actual != (expected,):
        raise _AssessmentRefusal(refusal_code)


def _replay_entity_vector_source_layout(
    store: CoreJSONArtifactStore,
    *,
    source_meaning: SelectedEntityVectorSourceMeaning,
    model_port: ModelInputPort,
    axis_ref: ArtifactRef,
    read_limits: CoreJsonReadLimits,
) -> SelectedEntityAxis:
    """Reopen generic JSON arrays and recompute their exact selected membership."""
    descriptor = source_meaning.source_descriptor
    try:
        source_view_ref = _selected_exact_ref(store, descriptor.source_view_ref)
        axis = validate_core_model_json_artifact(SelectedEntityAxis, store, axis_ref)
        if (
            axis.identity_basis != "selected_source_view"
            or axis.source_view_ref is None
            or artifact_ref_identity_key(axis.source_view_ref)
            != artifact_ref_identity_key(source_view_ref)
            or axis.member_values_pointer != descriptor.member_ids_pointer
            or model_port.entity_axis_ref is None
            or artifact_ref_identity_key(model_port.entity_axis_ref)
            != artifact_ref_identity_key(axis_ref)
            or model_port.physical_encoding is None
            or model_port.physical_encoding.shape != (axis.cardinality,)
            or axis.cardinality > read_limits.max_elements
        ):
            raise _AssessmentRefusal("entity_vector_source_axis_or_port_mismatch")
        if tuple(store.get_manifest(axis_ref).inputs) != (
            input_ref_from_artifact_ref(axis.source_view_ref, role="selected_source_view"),
        ):
            raise _AssessmentRefusal("entity_vector_axis_lineage_mismatch")

        source_read = read_core_json_artifact_bounded(store, source_view_ref, limits=read_limits)
        if artifact_ref_identity_key(source_read.effective_ref) != artifact_ref_identity_key(
            source_view_ref
        ):
            raise _AssessmentRefusal("entity_vector_source_view_profile_mismatch")
        payload = source_read.value
        if not isinstance(payload, Mapping):
            raise _AssessmentRefusal("entity_vector_source_json_container_invalid")
        member_values = _entity_vector_json_pointer(payload, descriptor.member_ids_pointer)
        numeric_values = _entity_vector_json_pointer(payload, descriptor.values_pointer)
        if (
            type(member_values) is not list
            or type(numeric_values) is not list
            or not member_values
            or len(member_values) != len(numeric_values)
            or len(member_values) != axis.cardinality
            or len(member_values) > read_limits.max_elements
        ):
            raise _AssessmentRefusal("entity_vector_source_parallel_array_layout_invalid")

        members: list[EntityAxisMemberId] = []
        for raw_member in member_values:
            if type(raw_member) is str and raw_member:
                members.append(EntityAxisMemberId(kind="string", value=raw_member))
            elif type(raw_member) is int:
                members.append(EntityAxisMemberId(kind="integer", value=raw_member))
            else:
                raise _AssessmentRefusal("entity_vector_source_member_id_invalid")
        member_tuple = tuple(members)
        member_keys = tuple(entity_axis_member_sort_key(member) for member in member_tuple)
        if (
            len(set(member_keys)) != len(member_keys)
            or tuple(sorted(member_tuple, key=entity_axis_member_sort_key)) != axis.members
        ):
            raise _AssessmentRefusal("entity_vector_source_axis_membership_mismatch")
        for value in numeric_values:
            if type(value) not in {int, float}:
                raise _AssessmentRefusal("entity_vector_source_numeric_value_invalid")
            try:
                finite = math.isfinite(value)
            except (OverflowError, TypeError, ValueError):
                finite = False
            if not finite:
                raise _AssessmentRefusal("entity_vector_source_numeric_value_invalid")
        return axis
    except _AssessmentRefusal:
        raise
    except (FileNotFoundError, OSError, TypeError, ValueError) as exc:
        raise _AssessmentRefusal(_entity_vector_refusal_code(exc)) from exc


def _entity_vector_json_pointer(payload: object, pointer: str) -> object:
    """Resolve the bounded RFC 6901 subset shared with the physical reader."""
    if not pointer.startswith("/") or pointer.endswith("/") or "//" in pointer:
        raise _AssessmentRefusal("entity_vector_source_pointer_invalid")
    current = payload
    for raw_token in pointer[1:].split("/"):
        if any(
            raw_token[index] == "~"
            and (index + 1 == len(raw_token) or raw_token[index + 1] not in "01")
            for index in range(len(raw_token))
        ):
            raise _AssessmentRefusal("entity_vector_source_pointer_invalid")
        token = raw_token.replace("~1", "/").replace("~0", "~")
        if isinstance(current, Mapping):
            if token not in current:
                raise _AssessmentRefusal("entity_vector_source_pointer_missing")
            current = current[token]
        elif type(current) is list and token.isdecimal():
            index = int(token)
            if index >= len(current):
                raise _AssessmentRefusal("entity_vector_source_pointer_missing")
            current = current[index]
        else:
            raise _AssessmentRefusal("entity_vector_source_pointer_missing")
    return current


def _entity_vector_refusal(code: str) -> ScopedCorrespondenceEvaluation:
    """Return one explicit candidate-only refusal with the mandatory limits."""
    return ScopedCorrespondenceEvaluation(
        status="refused",
        semantic_correspondence="not_established",
        limitation_codes=ENTITY_VECTOR_CANDIDATE_LIMITATIONS,
        refusal_codes=(code,),
    )


def _entity_vector_refusal_code(exc: BaseException) -> str:
    """Keep stable typed refusal codes and collapse unstructured errors safely."""
    value = getattr(exc, "code", None)
    if not isinstance(value, str):
        value = str(exc).strip()
    if (
        value
        and len(value) <= 128
        and all(
            character.islower() or character.isdigit() or character == "_" for character in value
        )
    ):
        return value
    return "entity_vector_selected_source_replay_failed"


def _entity_vector_binding_id(
    port_id: str,
    step: int,
    source_meaning_ref: SelectedEntityVectorSourceMeaningRef,
) -> str:
    """Derive a stable collision-resistant ID from the complete selected input identity."""
    canonical = json.dumps(
        [port_id, step, list(artifact_ref_identity_key(source_meaning_ref))],
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return "entity-vector-" + hashlib.sha256(canonical).hexdigest()[:32]


__all__ = [
    "assess_entity_vector_to_model_candidate",
    "assess_measurement_to_model_candidate",
    "materialize_activated_measurement_occurrence",
    "materialize_fabric_measurement_occurrence",
    "prepare_registered_entity_vector_input_steps",
    "read_scoped_measurement_source_body",
    "replay_selected_scoped_measurement_facts",
]
