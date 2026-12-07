"""Prepare a semantic epoch from an independently verified finite Fabric source."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts import (
    ArtifactRef,
    ArtifactWriteOptions,
    SchemaInfo,
    input_ref_from_artifact_ref,
    read_core_json_artifact_bytes,
)
from polisyos.core.canon import to_canonical_bytes
from polisyos.core.contracts import epoch as epoch_contract
from polisyos.core.security import (
    AccessScope,
    get_current_access_scope_or_none,
    reset_current_access_scope,
    set_current_access_scope,
)
from polisyos.fabric.data_plane.cursor_store import CursorStoreConflict
from polisyos.fabric.data_plane.epoch_source_progress import (
    SourceCutProgressMember,
    read_source_cut_frontier,
)
from polisyos.fabric.docs.epoch_source_basis import (
    DocumentSourceBasis,
    DocumentSourceObservation,
    SQLiteSourceRightsReader,
    read_document_source_observation,
    resolve_document_source_basis,
)
from polisyos.fabric.ingestion.finite_source_owner import (
    FiniteJsonlSourceOwner,
    FiniteSourceOwnerError,
)
from polisyos.fabric.ingestion.partition_capture import (
    read_verified_partition_capture,
    require_current_partition_capture,
)
from polisyos.fabric.ingestion.source_rights import (
    SourceAccessRefusal,
    SourceRecipient,
    SourceRightsJournal,
    SourceUseRequest,
)
from polisyos.runtime.quality.semantic_epoch import (
    BoundaryOwnerKind,
    Digest,
    EpochBoundaryAssessment,
    EpochBoundaryDenominatorReceipt,
    EpochBoundaryOwnerBatch,
    EpochBoundarySourceRegistration,
    EpochHistoryAppendReceipt,
    EpochOwnerEvidenceBinding,
    EpochOwnerQuery,
    EpochResolutionQuery,
    EpochScopeIdentity,
    PreparedBoundaryCandidateBinding,
    SemanticEpochManifest,
    SemanticEpochQualificationAdapter,
    SemanticEpochService,
    _model_hash,
    _owner_batch_hash,
    _read_prepared_epoch,
    build_boundary_registry,
    build_epoch_resolution_query_from_evidence,
    build_epoch_scope_identity,
)
from polisyos.runtime.quality.semantic_epoch_store import (
    FileSemanticEpochHistoryRepository,
    SemanticEpochEffectExpiredError,
)

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

    from polisyos.core.artifacts import (
        ArtifactReader,
        CoreJSONArtifactStore,
        FileSystemCAS,
        InputRef,
    )
    from polisyos.fabric.connectors.base import ConnectionConfig
    from polisyos.fabric.data_plane.cursor_store import CursorStore
    from polisyos.fabric.docs.epoch_source_basis import ReadOnlySourceRightsReader
    from polisyos.fabric.ingestion.source_rights import SourceRightsHead
    from polisyos.runtime.quality.epoch_deployment import EpochDeployment
    from polisyos.runtime.quality.epoch_transition_origin import (
        AdmittedEpochTransitionSigningProfile,
    )
    from polisyos.runtime.quality.semantic_epoch import SemanticFacetProvider, SemanticFacetRegistry

_SCOPE_PROFILE = "fabric.finite_source_fixture.epoch_input.v1"
_BINDING_KIND = "epoch.fabric_source_cut_binding"
_MEMBER_KIND = "epoch.fabric_source_cut_member"
_SNAPSHOT_KIND = "epoch.fabric_source_cut_snapshot"
_DENOMINATOR_KIND = "epoch.fabric_source_cut_denominator"
_DECISION_VALIDITY_PURPOSE = "decision_validity_epoch_transition"
_SOURCE_SIGNING_PROFILE_KIND = "epoch.fabric_source_signing_profile"


class _SourceCutModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class FabricSourceCutMemberBinding(_SourceCutModel):
    """Join one selected Fabric commit to its original document and grant."""

    frontier_commit_ref: ArtifactRef
    document_ref: ArtifactRef
    request: SourceUseRequest
    grant_event_sha256: Digest


class FabricSourceCutBinding(_SourceCutModel):
    """Installed owner selection for one bounded physical source."""

    scope_identity: EpochScopeIdentity
    plan_id: str
    partition_id: str
    capture_scope_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    connector_id: str
    dataset_id: str
    partition_key: str
    recipient: SourceRecipient
    document_source_id: str
    purpose: str
    audience: str
    members: tuple[FabricSourceCutMemberBinding, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _scope_is_bound(self) -> FabricSourceCutBinding:
        scope = build_epoch_scope_identity(
            schema_profile=_SCOPE_PROFILE,
            identity_bytes=to_canonical_bytes(
                {
                    "tenant_id": self.recipient.tenant_id,
                    "cell_id": self.recipient.cell_id,
                    "connector_id": self.connector_id,
                    "dataset_id": self.dataset_id,
                    "partition_key": self.partition_key,
                    "admission_scope": "finite_source_fixture",
                    "document_source_id": self.document_source_id,
                    "audience": self.audience,
                    "source_recipient": self.recipient.subject,
                    "physical_replay_scope_sha256": self.capture_scope_sha256,
                }
            ),
        )
        if self.scope_identity != scope:
            raise ValueError("fabric_source_cut_scope_identity_mismatch")
        if len({str(row.frontier_commit_ref.artifact_id) for row in self.members}) != len(
            self.members
        ):
            raise ValueError("fabric_source_cut_repeated_member")
        if any(
            row.request.source_id != self.document_source_id
            or row.request.purpose != self.purpose
            or row.request.audience != self.audience
            for row in self.members
        ):
            raise ValueError("fabric_source_cut_source_request_mismatch")
        return self


class _FabricSourceCutMember(_SourceCutModel):
    progress: SourceCutProgressMember
    document: DocumentSourceObservation


class _FabricSourceCutSnapshot(_SourceCutModel):
    binding_ref: ArtifactRef
    member_refs: tuple[ArtifactRef, ...]
    selected: DocumentSourceBasis


class _FabricSourceCutDenominator(_SourceCutModel):
    snapshot_ref: ArtifactRef
    query_context_ref: Digest
    assessments: tuple[EpochBoundaryAssessment, ...]


@dataclass(frozen=True, slots=True)
class _ReconciledSourceCut:
    binding_ref: ArtifactRef
    members: tuple[_FabricSourceCutMember, ...]
    selected_index: int
    basis: DocumentSourceBasis

    def assess(self, refs: tuple[ArtifactRef, ...]) -> tuple[EpochBoundaryAssessment, ...]:
        semantic_hash = _model_hash(
            b"polisyos.epoch.fabric-source-basis.v1\0",
            {
                "document_source_id": self.basis.document_source_id,
                "raw_sha256": self.basis.raw_sha256,
                "effect_date": self.basis.effect_date.isoformat(),
            },
        )
        return tuple(
            EpochBoundaryAssessment(
                native_member_ref=ref,
                native_member_content_hash=str(ref.artifact_id),
                semantic_value_hash=semantic_hash if index == self.selected_index else None,
                disposition="applicable" if index == self.selected_index else "not_applicable",
            )
            for index, ref in enumerate(refs)
        )


def _read_selected[Model: BaseModel](
    store: ArtifactReader, ref: ArtifactRef, *, kind: str, model: type[Model]
) -> Model:
    schema = SchemaInfo(name=kind, version="1.0")
    if (
        ref.kind != kind
        or ref.media_type != "application/json"
        or ref.manifest_profile_sha256 is None
    ):
        raise ValueError("fabric_source_cut_selected_profile_mismatch")
    manifest = store.get_manifest(ref)
    if manifest.artifact_schema != schema or (
        kind in {_BINDING_KIND, _MEMBER_KIND} and manifest.inputs
    ):
        raise ValueError("fabric_source_cut_selected_profile_mismatch")
    return model.model_validate_json(read_core_json_artifact_bytes(store, ref))


def _source_cut_snapshot_inputs(
    binding_ref: ArtifactRef, member_refs: tuple[ArtifactRef, ...]
) -> list[InputRef]:
    return [
        input_ref_from_artifact_ref(binding_ref, role="source_cut_binding"),
        *(input_ref_from_artifact_ref(ref, role="source_cut_member") for ref in member_refs),
    ]


def _read_source_cut_denominator(
    store: ArtifactReader, ref: ArtifactRef, *, query_context_ref: Digest
) -> tuple[_FabricSourceCutDenominator, _FabricSourceCutSnapshot]:
    denominator = _read_selected(
        store, ref, kind=_DENOMINATOR_KIND, model=_FabricSourceCutDenominator
    )
    snapshot = _read_selected(
        store, denominator.snapshot_ref, kind=_SNAPSHOT_KIND, model=_FabricSourceCutSnapshot
    )
    if (
        denominator.query_context_ref != query_context_ref
        or tuple(row.native_member_ref for row in denominator.assessments) != snapshot.member_refs
        or store.get_manifest(ref).inputs
        != [input_ref_from_artifact_ref(denominator.snapshot_ref, role="source_cut_snapshot")]
        or store.get_manifest(denominator.snapshot_ref).inputs
        != _source_cut_snapshot_inputs(snapshot.binding_ref, snapshot.member_refs)
    ):
        raise ValueError("fabric_source_cut_persisted_lineage_mismatch")
    return denominator, snapshot


def _persist_selected(
    store: CoreJSONArtifactStore,
    value: BaseModel,
    *,
    kind: str,
    inputs: list[InputRef] | None = None,
) -> ArtifactRef:
    ref = store.put_json(
        value.model_dump(mode="json"),
        ArtifactWriteOptions(
            kind=kind,
            media_type="application/json",
            schema=SchemaInfo(name=kind, version="1.0"),
            inputs=inputs or [],
        ),
        return_selected_profile=True,
    )
    if _read_selected(store, ref, kind=kind, model=type(value)) != value or store.get_manifest(
        ref
    ).inputs != (inputs or []):
        raise ValueError("fabric_source_cut_selected_readback_mismatch")
    return ref


def _source_signing_profile_inputs(
    profile: AdmittedEpochTransitionSigningProfile,
) -> list[InputRef]:
    return [
        input_ref_from_artifact_ref(profile.signing_profile_ref, role="signing_profile"),
        input_ref_from_artifact_ref(profile.admission_ref, role="profile_admission"),
    ]


def persist_fabric_source_cut_binding(
    store: CoreJSONArtifactStore, *, binding: FabricSourceCutBinding
) -> ArtifactRef:
    """Persist an exact owner selection for registration and independent verification."""
    return _persist_selected(store, binding, kind=_BINDING_KIND)


class FabricSourceCutEpochBoundaryAdapter:
    """Resolve a candidate boundary using separate document and frontier custody."""

    owner_kind: BoundaryOwnerKind = "fabric_source_cut"

    def __init__(
        self,
        *,
        artifacts: CoreJSONArtifactStore,
        documents: FileSystemCAS,
        rights_reader: ReadOnlySourceRightsReader,
        frontier_artifacts: CoreJSONArtifactStore,
        cursors: CursorStore,
        bindings: Mapping[Digest, ArtifactRef],
    ) -> None:
        self._artifacts = artifacts
        self._documents = documents
        self._rights_reader = rights_reader
        self._frontier_artifacts = frontier_artifacts
        self._cursors = cursors
        self._bindings = dict(bindings)

    def resolve_prepared_source_cut(
        self,
        *,
        registration: EpochBoundarySourceRegistration,
        query: EpochResolutionQuery,
        prepared_epoch_ref: ArtifactRef,
    ) -> EpochBoundaryOwnerBatch:
        """Read the exact prepared single-source boundary and reconcile it again.

        Args:
            registration: The boundary owner's installed source selection.
            query: The independently selected scope, purpose, and time coordinates.
            prepared_epoch_ref: The persisted candidate's exact manifest profile.

        Returns:
            The verified Fabric boundary batch for the candidate.

        Raises:
            ValueError: The candidate, registration or actual source basis differs.
        """
        if prepared_epoch_ref.manifest_profile_sha256 is None:
            raise ValueError("fabric_source_cut_prepared_profile_missing")
        prepared = _read_prepared_epoch(self._artifacts, prepared_epoch_ref)
        stamp = prepared.stamp
        if prepared.query != query or prepared.boundary_candidates_by_registration != (
            PreparedBoundaryCandidateBinding(
                registration_id=registration.registration_id,
                candidate_refs=(),
            ),
        ):
            raise ValueError("fabric_source_cut_prepared_query_or_registration_mismatch")
        if any(
            ref.manifest_profile_sha256 is None
            for ref in (stamp.semantic_manifest_ref, stamp.boundary_denominator_receipt_ref)
        ):
            raise ValueError("fabric_source_cut_prepared_profile_missing")
        denominator = EpochBoundaryDenominatorReceipt.model_validate(
            epoch_contract.load_verified_epoch_statement(
                store=self._artifacts,
                ref=stamp.boundary_denominator_receipt_ref,
                expected_kind="epoch.boundary_denominator_receipt",
            )
        )
        if (
            denominator.query != query
            or denominator.status != "resolved"
            or len(denominator.batches) != 1
            or denominator.boundary_registry_content_hash
            != build_boundary_registry((registration,)).registry_content_hash
            or stamp.boundary_denominator_receipt_hash
            != _model_hash(b"epoch.boundary_denominator_receipt\0", denominator)
        ):
            raise ValueError("fabric_source_cut_prepared_denominator_mismatch")
        [batch] = denominator.batches
        manifest = SemanticEpochManifest.model_validate(
            epoch_contract.load_verified_epoch_statement(
                store=self._artifacts,
                ref=stamp.semantic_manifest_ref,
                expected_kind="epoch.semantic_manifest",
            )
        )
        if (
            prepared.owner_denominator_receipt_refs != batch.all_owner_evidence_refs
            or manifest.epoch_ref != stamp.epoch_ref
            or manifest.manifest_content_hash != stamp.semantic_manifest_hash
            or manifest.scope_identity != query.scope_identity
            or manifest.authority_purpose != query.authority_purpose
            or manifest.requested_query_context_ref != query.requested_query_context_ref
            or manifest.valid_effect_coordinate_ref != query.valid_effect_coordinate_ref
            or manifest.visibility_knowledge_cutoff_ref != query.visibility_knowledge_cutoff_ref
            or manifest.purpose_admission_cutoff_ref != query.purpose_admission_cutoff_ref
            or manifest.boundary_registry_content_hash != denominator.boundary_registry_content_hash
            or manifest.boundary_denominator_hash != denominator.denominator_hash
            or manifest.boundary_semantic_hashes
            != tuple(
                sorted(
                    row.semantic_value_hash
                    for row in batch.assessments
                    if row.disposition == "applicable" and row.semantic_value_hash is not None
                )
            )
        ):
            raise ValueError("fabric_source_cut_prepared_manifest_mismatch")
        self.verify_complete_batch(registration=registration, owner_query=query, persisted=batch)
        return batch

    def resolve_complete_batch(
        self,
        *,
        registration: EpochBoundarySourceRegistration,
        owner_query: EpochOwnerQuery,
        candidate_refs: tuple[ArtifactRef, ...] = (),
    ) -> EpochBoundaryOwnerBatch:
        """Reconcile the complete native cut and select its visible, allowed revision."""
        if registration.owner_kind != self.owner_kind or not isinstance(
            owner_query, EpochResolutionQuery
        ):
            raise ValueError("fabric_source_cut_registration_or_query_mismatch")
        if candidate_refs:
            raise ValueError("fabric_source_cut_uses_registered_owner_selection")
        batch = self._persist_batch(
            registration, owner_query, self._reconcile(registration, owner_query)
        )
        self.verify_complete_batch(
            registration=registration, owner_query=owner_query, persisted=batch
        )
        return batch

    def verify_complete_batch(
        self,
        *,
        registration: EpochBoundarySourceRegistration,
        owner_query: EpochResolutionQuery,
        persisted: EpochBoundaryOwnerBatch,
    ) -> None:
        """Reopen a candidate's exact artifacts and independently recompute both owners."""
        if registration.owner_kind != self.owner_kind or persisted.owner_kind != self.owner_kind:
            raise ValueError("fabric_source_cut_registration_or_query_mismatch")
        resolved = self._reconcile(registration, owner_query)
        snapshot_ref = persisted.owner_source_snapshot_ref
        denominator, snapshot = _read_source_cut_denominator(
            self._artifacts,
            persisted.denominator_receipt_ref,
            query_context_ref=owner_query.requested_query_context_ref,
        )
        actual_members = tuple(
            _read_selected(self._artifacts, ref, kind=_MEMBER_KIND, model=_FabricSourceCutMember)
            for ref in snapshot.member_refs
        )
        if (
            actual_members != resolved.members
            or snapshot.binding_ref != resolved.binding_ref
            or snapshot.selected != resolved.basis
            or denominator.snapshot_ref != snapshot_ref
            or denominator.assessments != resolved.assess(snapshot.member_refs)
            or persisted
            != self._batch(
                registration,
                owner_query,
                resolved.binding_ref,
                snapshot_ref,
                persisted.denominator_receipt_ref,
                denominator.assessments,
            )
        ):
            raise ValueError("fabric_source_cut_persisted_denominator_mismatch")

    def _reconcile(
        self, registration: EpochBoundarySourceRegistration, owner_query: EpochResolutionQuery
    ) -> _ReconciledSourceCut:
        binding_ref = self._bindings[registration.owner_source_ref]
        if registration.owner_source_ref != str(binding_ref.artifact_id):
            raise ValueError("fabric_source_cut_registration_does_not_bind_selected_artifact")
        binding = _read_selected(
            self._artifacts, binding_ref, kind=_BINDING_KIND, model=FabricSourceCutBinding
        )
        if (
            binding.scope_identity != owner_query.scope_identity
            or binding.scope_identity.scope_identity_ref != registration.opaque_scope_binding_ref
            or binding.purpose != owner_query.authority_purpose
        ):
            raise ValueError("fabric_source_cut_query_outside_registered_scope")
        access_scope = get_current_access_scope_or_none()
        if access_scope is not None and not binding.recipient.matches(access_scope):
            raise ValueError("fabric_source_cut_authenticated_recipient_mismatch")
        day, visibility, admission = self._coordinates(owner_query)
        members = self._read_complete_members(binding)
        visible = [
            index
            for index, row in enumerate(members)
            if row.progress.committed_at is not None
            and max(row.document.retrieved_at, row.progress.committed_at) <= visibility
        ]
        if not visible:
            raise ValueError("fabric_source_cut_no_visible_observation")
        selected_index = visible[-1]
        selected = binding.members[selected_index]
        basis = resolve_document_source_basis(
            self._documents,
            selected.document_ref,
            rights_reader=self._rights_reader,
            request=selected.request,
            recipient=binding.recipient,
            effect_date=day,
            required_effects=("read", "derive", "store"),
            as_of=admission,
        )
        if basis.grant_event_sha256 != selected.grant_event_sha256:
            raise ValueError("fabric_source_cut_grant_event_mismatch")
        return _ReconciledSourceCut(
            binding_ref=binding_ref,
            members=members,
            selected_index=selected_index,
            basis=basis,
        )

    def _coordinates(self, query: EpochResolutionQuery) -> tuple[date, datetime, datetime]:
        refs = (
            query.valid_effect_coordinate_evidence_ref,
            query.visibility_knowledge_cutoff_evidence_ref,
            query.purpose_admission_cutoff_evidence_ref,
        )
        if (
            tuple(ref.kind for ref in refs)
            != (
                "epoch.coordinate.valid-date.v1",
                "epoch.coordinate.knowledge-time.v1",
                "epoch.coordinate.admission-time.v1",
            )
            or build_epoch_resolution_query_from_evidence(
                artifact_store=self._artifacts,
                scope_identity=query.scope_identity,
                authority_purpose=query.authority_purpose,
                valid_effect_coordinate_evidence_ref=refs[0],
                visibility_knowledge_cutoff_evidence_ref=refs[1],
                purpose_admission_cutoff_evidence_ref=refs[2],
            )
            != query
        ):
            raise ValueError("fabric_source_cut_coordinate_binding_mismatch")
        day, knowledge, purpose = (self._artifacts.get_bytes(ref).decode() for ref in refs)
        visibility = datetime.fromisoformat(knowledge)
        admission = datetime.fromisoformat(purpose)
        if visibility.utcoffset() is None or admission.utcoffset() is None:
            raise ValueError("fabric_source_cut_coordinate_requires_aware_time")
        return date.fromisoformat(day), visibility, admission

    def _read_complete_progress(
        self, binding: FabricSourceCutBinding
    ) -> tuple[SourceCutProgressMember, ...]:
        progress = read_source_cut_frontier(
            self._cursors,
            self._frontier_artifacts,
            plan_id=binding.plan_id,
            partition_id=binding.partition_id,
            expected_scope_sha256=binding.capture_scope_sha256,
        )
        if tuple(row.commit_ref for row in progress) != tuple(
            row.frontier_commit_ref for row in binding.members
        ):
            raise ValueError("fabric_source_cut_registered_denominator_mismatch")
        return progress

    def _read_complete_members(
        self, binding: FabricSourceCutBinding
    ) -> tuple[_FabricSourceCutMember, ...]:
        progress = self._read_complete_progress(binding)
        result: list[_FabricSourceCutMember] = []
        previous_raw: tuple[str, ...] = ()
        previous_commit: datetime | None = None
        for retained, selected in zip(progress, binding.members, strict=True):
            if retained.committed_at is None:
                raise ValueError("fabric_source_cut_owner_commit_time_unavailable")
            if previous_commit is not None and retained.committed_at < previous_commit:
                raise ValueError("fabric_source_cut_owner_commit_time_regressed")
            if (retained.connector_id, retained.dataset_id, retained.partition_key) != (
                binding.connector_id,
                binding.dataset_id,
                binding.partition_key,
            ) or (retained.tenant_id, retained.cell_id) != (
                binding.recipient.tenant_id,
                binding.recipient.cell_id,
            ):
                raise ValueError("fabric_source_cut_retained_scope_mismatch")
            document = read_document_source_observation(
                self._documents, selected.document_ref, source_id=binding.document_source_id
            )
            if retained.raw_representation_sha256s != (*previous_raw, document.raw_sha256):
                raise ValueError("fabric_source_cut_document_differs_from_the_capture")
            if result and result[-1].document.retrieved_at > document.retrieved_at:
                raise ValueError("fabric_source_cut_document_visibility_is_not_monotone")
            previous_raw = retained.raw_representation_sha256s
            previous_commit = retained.committed_at
            result.append(_FabricSourceCutMember(progress=retained, document=document))
        return tuple(result)

    def _persist_batch(
        self,
        registration: EpochBoundarySourceRegistration,
        query: EpochResolutionQuery,
        resolved: _ReconciledSourceCut,
    ) -> EpochBoundaryOwnerBatch:
        refs = tuple(
            _persist_selected(self._artifacts, row, kind=_MEMBER_KIND) for row in resolved.members
        )
        assessments = resolved.assess(refs)
        snapshot_ref = _persist_selected(
            self._artifacts,
            _FabricSourceCutSnapshot(
                binding_ref=resolved.binding_ref, member_refs=refs, selected=resolved.basis
            ),
            kind=_SNAPSHOT_KIND,
            inputs=_source_cut_snapshot_inputs(resolved.binding_ref, refs),
        )
        denominator_ref = _persist_selected(
            self._artifacts,
            _FabricSourceCutDenominator(
                snapshot_ref=snapshot_ref,
                query_context_ref=query.requested_query_context_ref,
                assessments=assessments,
            ),
            kind=_DENOMINATOR_KIND,
            inputs=[input_ref_from_artifact_ref(snapshot_ref, role="source_cut_snapshot")],
        )
        return self._batch(
            registration, query, resolved.binding_ref, snapshot_ref, denominator_ref, assessments
        )

    @staticmethod
    def _batch(
        registration: EpochBoundarySourceRegistration,
        query: EpochResolutionQuery,
        binding_ref: ArtifactRef,
        snapshot_ref: ArtifactRef,
        denominator_ref: ArtifactRef,
        assessments: tuple[EpochBoundaryAssessment, ...],
    ) -> EpochBoundaryOwnerBatch:
        denominator_hash = _owner_batch_hash(
            registration_id=registration.registration_id,
            owner_kind=registration.owner_kind,
            owner_source_ref=registration.owner_source_ref,
            opaque_scope_binding_ref=registration.opaque_scope_binding_ref,
            requested_query_context_ref=query.requested_query_context_ref,
            assessments=assessments,
        )
        return EpochBoundaryOwnerBatch(
            registration_id=registration.registration_id,
            owner_kind=registration.owner_kind,
            owner_source_ref=registration.owner_source_ref,
            opaque_scope_binding_ref=registration.opaque_scope_binding_ref,
            requested_query_context_ref=query.requested_query_context_ref,
            assessments=assessments,
            owner_source_snapshot_ref=snapshot_ref,
            owner_source_snapshot_content_hash=str(snapshot_ref.artifact_id),
            denominator_receipt_ref=denominator_ref,
            denominator_receipt_content_hash=str(denominator_ref.artifact_id),
            supporting_evidence=(
                EpochOwnerEvidenceBinding(
                    role="source_cut_binding",
                    artifact_ref=binding_ref,
                    content_hash=str(binding_ref.artifact_id),
                ),
            ),
            declared_member_count=len(assessments),
            denominator_hash=denominator_hash,
            status="resolved",
            failure_codes=(),
            predicate_class="independently_reconciled",
        )


class FabricSourceCandidateRefusalError(ValueError):
    """Refuse the live basis of a managed local candidate epoch."""


@dataclass(frozen=True, slots=True)
class _ManagedSourceUse:
    registration: EpochBoundarySourceRegistration
    query: EpochResolutionQuery
    recipient: AccessScope
    basis: _ReconciledSourceCut
    binding: FabricSourceCutBinding
    admitted: SourceRightsHead


class ManagedFabricSourceCutEpochBoundaryAdapter(FabricSourceCutEpochBoundaryAdapter):
    """Host-installed finite source owner for candidate and enrolled private epoch use."""

    def __init__(
        self,
        *,
        artifacts: CoreJSONArtifactStore,
        documents: FileSystemCAS,
        rights: SourceRightsJournal,
        frontier_artifacts: CoreJSONArtifactStore,
        cursors: CursorStore,
        bindings: Mapping[Digest, ArtifactRef],
        source: FiniteJsonlSourceOwner,
        capture_service: AccessScope,
        connection: ConnectionConfig,
        history: FileSemanticEpochHistoryRepository,
        audience: str,
        legal_profile: str,
        decision_validity_profile: tuple[EpochDeployment, ArtifactRef] | None = None,
    ) -> None:
        if (
            type(source) is not FiniteJsonlSourceOwner
            or type(rights) is not SourceRightsJournal
            or type(history) is not FileSemanticEpochHistoryRepository
            or history._artifacts is not artifacts
            or type(capture_service) is not AccessScope
            or not audience
            or not legal_profile
        ):
            raise ValueError("managed Fabric epoch requires its installed local owners")
        if (
            capture_service.principal_type,
            capture_service.tenant_id,
            capture_service.cell_id,
            capture_service.spiffe_id,
        ) != ("service", source.tenant_id, source.cell_id, source.capture_spiffe_id):
            raise ValueError("managed Fabric epoch requires the configured capture service")

        if decision_validity_profile is not None:
            from polisyos.runtime.quality.epoch_deployment import EpochDeployment

            deployment, signing_profile_ref = decision_validity_profile
            if (
                type(deployment) is not EpochDeployment
                or type(signing_profile_ref) is not ArtifactRef
            ):
                raise ValueError("managed Fabric epoch requires an exact deployed signing profile")

        # Historical and live verification use the same installed SQLite owner.
        super().__init__(
            artifacts=artifacts,
            documents=documents,
            rights_reader=SQLiteSourceRightsReader(
                rights._path,
                holder_public_keys={
                    holder: key.public_bytes_raw() for holder, key in rights._keys.items()
                },
            ),
            frontier_artifacts=frontier_artifacts,
            cursors=cursors,
            bindings=bindings,
        )
        self._source = source
        self._capture_service = capture_service
        self._connection = connection
        self._history = history
        self._rights = rights
        self._audience = audience
        self._legal_profile = legal_profile
        self._decision_validity_profile = decision_validity_profile
        self._source_use: ContextVar[_ManagedSourceUse | None] = ContextVar(
            "managed_fabric_epoch_source_use", default=None
        )

    @contextmanager
    def _as_capture_service(self) -> Iterator[None]:
        token = set_current_access_scope(self._capture_service)
        try:
            yield
        finally:
            reset_current_access_scope(token)

    def _supports_purpose(self, purpose: str) -> bool:
        return purpose == "candidate_simulation" or (
            purpose == _DECISION_VALIDITY_PURPOSE and self._decision_validity_profile is not None
        )

    def _require_source_signing_profile(
        self, query: EpochResolutionQuery
    ) -> AdmittedEpochTransitionSigningProfile | None:
        if query.authority_purpose != _DECISION_VALIDITY_PURPOSE:
            return None
        profile = self._decision_validity_profile
        if profile is None:
            raise FabricSourceCandidateRefusalError(
                "epoch_fabric_source_signing_profile_not_admitted"
            )
        deployment, signing_profile_ref = profile
        try:
            with deployment.composition_scope(runtime_artifact_store=self._artifacts):
                return deployment.resolve_admitted_signing_profile(
                    require_active_signer=True,
                    signing_profile_ref=signing_profile_ref,
                    authority_purpose=query.authority_purpose,
                    requested_query_context_ref=query.requested_query_context_ref,
                )
        except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
            raise FabricSourceCandidateRefusalError(
                "epoch_fabric_source_signing_profile_not_admitted"
            ) from exc

    @contextmanager
    def _hold_source_use(
        self,
        *,
        registration: EpochBoundarySourceRegistration,
        query: EpochResolutionQuery,
    ) -> Iterator[None]:
        recipient = get_current_access_scope_or_none()
        if (
            not self._supports_purpose(query.authority_purpose)
            or recipient is None
            or self._source_use.get() is not None
        ):
            raise FabricSourceCandidateRefusalError(
                "epoch_fabric_source_candidate_scope_unavailable"
            )

        self._require_source_signing_profile(query)

        # Read the registered CAP frontier before opening the document grant.
        binding_ref = self._bindings[registration.owner_source_ref]
        binding = _read_selected(
            self._artifacts, binding_ref, kind=_BINDING_KIND, model=FabricSourceCutBinding
        )
        if (
            not binding.recipient.matches(recipient)
            or binding.audience != self._audience
            or binding.scope_identity != query.scope_identity
            or binding.purpose != query.authority_purpose
        ):
            raise FabricSourceCandidateRefusalError(
                "epoch_fabric_source_candidate_scope_unavailable"
            )
        selected = binding.members[-1]
        latest = self._read_complete_progress(binding)[-1]

        # Stage only under the real source/read/derive/store lease. The CAP
        # terminal lock is reserved for final apply, after denominator reads.
        try:
            with ExitStack() as held:
                with self._as_capture_service():
                    live = held.enter_context(
                        self._source.hold_current_generation(
                            expected_history_sha256=latest.source_history_sha256,
                            connection=self._connection,
                        )
                    )
                admitted = held.enter_context(
                    self._rights.admit(recipient, selected.request, ("read", "derive", "store"))
                )
                resolved = self._reconcile(registration, query)
                if (
                    admitted.grant_event_sha256 != selected.grant_event_sha256
                    or admitted.grant.legal_profile != self._legal_profile
                    or not admitted.grant.window.start
                    <= resolved.basis.effect_date
                    <= admitted.grant.window.end
                    or live.current.rows[-1].get("representation_bytes_sha256")
                    != resolved.basis.raw_sha256
                ):
                    raise SourceAccessRefusal("source_grant_candidate_policy_mismatch")
                if (
                    resolved.selected_index != len(resolved.members) - 1
                    or resolved.basis.representation_ref != selected.document_ref
                    or resolved.basis.request != selected.request
                    or resolved.basis.grant_event_sha256 != selected.grant_event_sha256
                    or resolved.members[-1].progress != latest
                ):
                    raise SourceAccessRefusal("source_candidate_not_latest")
                token = self._source_use.set(
                    _ManagedSourceUse(registration, query, recipient, resolved, binding, admitted)
                )
                try:
                    yield
                finally:
                    self._source_use.reset(token)
        except SourceAccessRefusal as exc:
            raise FabricSourceCandidateRefusalError(f"epoch_fabric_{exc.reason}") from exc
        except FiniteSourceOwnerError as exc:
            raise FabricSourceCandidateRefusalError(
                "epoch_fabric_source_generation_not_current"
            ) from exc

    def _append_current_source(
        self,
        *,
        registration: EpochBoundarySourceRegistration,
        query: EpochResolutionQuery,
        batch: EpochBoundaryOwnerBatch,
        manifest: SemanticEpochManifest,
        manifest_ref: ArtifactRef,
        expected_history: str,
    ) -> tuple[EpochHistoryAppendReceipt, ArtifactRef | None]:
        held = self._source_use.get()
        if (
            held is None
            or held.registration != registration
            or held.query != query
            or held.recipient != get_current_access_scope_or_none()
        ):
            raise FabricSourceCandidateRefusalError("epoch_fabric_source_candidate_hold_missing")
        snapshot = _read_selected(
            self._artifacts,
            batch.owner_source_snapshot_ref,
            kind=_SNAPSHOT_KIND,
            model=_FabricSourceCutSnapshot,
        )
        if snapshot.binding_ref != held.basis.binding_ref or snapshot.selected != held.basis.basis:
            raise SourceAccessRefusal("source_candidate_prepared_cut_changed")

        binding = held.binding
        latest = held.basis.members[-1]
        try:
            with (
                self._as_capture_service(),
                self._cursors.hold_committed_partition_frontier(
                    plan_id=binding.plan_id,
                    partition_id=binding.partition_id,
                    expected_ref=latest.progress.commit_ref,
                    expected_scope_sha256=binding.capture_scope_sha256,
                ) as commit,
            ):
                capture = read_verified_partition_capture(
                    self._frontier_artifacts, commit.capture_ref
                )
                require_current_partition_capture(
                    capture, reader=self._source.reader, connection=self._connection
                )
                actual = read_document_source_observation(
                    self._documents,
                    held.basis.basis.representation_ref,
                    source_id=binding.document_source_id,
                )
                if (
                    actual != latest.document
                    or capture.source_history_sha256 != latest.progress.source_history_sha256
                ):
                    raise SourceAccessRefusal("source_candidate_live_cut_mismatch")
                profile = self._require_source_signing_profile(query)
                profile_ref = (
                    _persist_selected(
                        self._artifacts,
                        profile,
                        kind=_SOURCE_SIGNING_PROFILE_KIND,
                        inputs=_source_signing_profile_inputs(profile),
                    )
                    if profile is not None
                    else None
                )
                append = self._history.append_if_current(
                    expected_head_refs=manifest.predecessor_refs,
                    manifest_ref=manifest_ref,
                    native_member_ref=manifest_ref,
                    predecessor_refs=manifest.predecessor_refs,
                    expected_resulting_history_snapshot_hash=expected_history,
                    effect_expires_at=held.admitted.grant.expires_at,
                )
                return append, profile_ref
        except SemanticEpochEffectExpiredError as exc:
            raise SourceAccessRefusal("source_grant_expired_at_effect") from exc
        except CursorStoreConflict as exc:
            raise SourceAccessRefusal("source_candidate_frontier_changed") from exc

    def _require_staging_deadline(self) -> None:
        held = self._source_use.get()
        if held is None:
            raise FabricSourceCandidateRefusalError("epoch_fabric_source_candidate_hold_missing")
        if datetime.now(UTC) >= held.admitted.grant.expires_at:
            raise SourceAccessRefusal("source_grant_expired_during_preparation")

    def _persist_batch(
        self,
        registration: EpochBoundarySourceRegistration,
        query: EpochResolutionQuery,
        resolved: _ReconciledSourceCut,
    ) -> EpochBoundaryOwnerBatch:
        held = self._source_use.get()
        if (
            held is None
            or held.registration != registration
            or held.query != query
            or held.recipient != get_current_access_scope_or_none()
            or held.basis != resolved
        ):
            raise FabricSourceCandidateRefusalError("epoch_fabric_source_candidate_hold_missing")
        self._require_staging_deadline()
        return super()._persist_batch(registration, query, resolved)


def build_deployed_managed_source_epoch_service(
    *,
    deployment: EpochDeployment,
    owner: ManagedFabricSourceCutEpochBoundaryAdapter,
    registration: EpochBoundarySourceRegistration,
    facet_registry: SemanticFacetRegistry,
    facet_provider: SemanticFacetProvider,
) -> SemanticEpochService:
    """Bind one configured native source owner to the deployment's epoch executor.

    A host passes its existing finite source, rights, capture-frontier and file
    history owners through the managed adapter. This composition reads exact
    deployment evidence and never appoints a source, verifier or signer from
    request data. Callers pass the native query for a committed source cut to
    the returned service. The unconfigured deployment stays fail-closed.
    """
    from polisyos.runtime.quality.chronology_qualification import QualificationConsumer
    from polisyos.runtime.quality.epoch_deployment import EpochDeployment

    if type(deployment) is not EpochDeployment:
        raise TypeError("managed source epoch requires a registered deployment")
    if (
        type(owner) is not ManagedFabricSourceCutEpochBoundaryAdapter
        or registration.owner_kind != owner.owner_kind
        or registration.owner_source_ref not in owner._bindings
    ):
        raise ValueError("managed source epoch requires the exact installed source registration")

    profile = owner._decision_validity_profile
    if profile is not None and profile[0] is not deployment:
        raise ValueError("managed source signing profile belongs to a different deployment")
    with deployment.composition_scope(runtime_artifact_store=owner._artifacts):
        policy_owner = deployment._state().chronology_policy_owner
    if policy_owner is None:
        raise ValueError("managed source epoch has no appointed native chronology owner")
    service = SemanticEpochService(
        boundary_registry=build_boundary_registry((registration,)),
        boundary_adapters={owner.owner_kind: owner},
        facet_registry=facet_registry,
        facet_provider=facet_provider,
        history=owner._history,
        artifact_store=owner._artifacts,
        qualification_consumer=QualificationConsumer.from_deployment(
            deployment, runtime_artifact_store=owner._artifacts
        ),
        chronology_adapter=SemanticEpochQualificationAdapter(
            history=owner._history,
            artifacts=owner._artifacts,
            policy_owner=policy_owner,
        ),
    )
    service._managed_source_deployment = deployment
    return service
