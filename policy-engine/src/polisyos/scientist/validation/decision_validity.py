"""Public scientist decision validity module API."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import wraps
from pathlib import Path
from typing import TYPE_CHECKING, Any, Concatenate, Literal, Protocol, TypeVar, cast

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

from polisyos.common.timestamps import to_iso_utc, utc_now
from polisyos.core.artifacts import (
    ArtifactOwnershipError,
    FileSystemCAS,
    InventoryResourceProfile,
    artifact_ref_for_manifest,
    read_core_json_artifact,
)
from polisyos.core.artifacts.ids import ArtifactID
from polisyos.core.artifacts.manifest import (
    ArtifactRef,
    CanonInfo,
    InputRef,
    SchemaInfo,
    artifact_ref_identity_key,
    input_ref_from_artifact_ref,
)
from polisyos.core.artifacts.write_contract import ArtifactWriteOptions
from polisyos.core.canon import (
    CanonSpec,
    content_hash,
    from_canonical_bytes,
    to_canonical_bytes,
)
from polisyos.core.contracts.decision_validity import (
    DecisionDependencyEvent,
    DecisionDependencyKind,
    DecisionLifecycleJob,
    DecisionMonitoringConsentTerms,
    DecisionMonitoringCostAssessment,
    DecisionTriggerRecord,
    DecisionTriggerType,
    DecisionValidityEnvelope,
    DecisionValidityEpochImpactOwnerRow,
    DecisionValidityEpochImpactSnapshot,
    DecisionValidityEpochImpactSnapshotHandle,
    DecisionValidityEpochImpactTarget,
    DecisionValidityEvaluation,
    DecisionValidityStatus,
    DecisionValidityTransition,
    EpochDenominatorReconciliationAdmissionBinding,
    EpochTransitionDenominatorReconciliationHandle,
    EpochTransitionDenominatorReconciliationReader,
    EpochTransitionVerificationReceipt,
    EpochTransitionVerifier,
    EpochValidityBatchCompletionStatement,
    EpochValidityBatchReceipt,
    EpochValidityBatchTarget,
    EpochValidityOwnerSnapshot,
    EpochValidityPendingBatch,
    PersistedDecisionValidityEpochImpactSnapshot,
    PersistedEpochTransitionDenominatorReconciliation,
    PersistedEpochValidityBatchEvidence,
    RegisteredMaterialization,
    SourceAdmissionCarrier,
    SourceAdmissionReceipt,
    SourceCurrentUseProjection,
    SourceRegistrationReceipt,
)
from polisyos.core.contracts.feedback import DecisionMonitoringContract
from polisyos.core.security import (
    assert_not_owner_delivery_reentry,
    get_current_access_scope_or_none,
    get_current_cell_id,
    get_current_tenant_id_or_none,
    hold_action_commit,
)
from polisyos.scientist.orchestration.engine.operational_monitoring import (
    get_operational_monitor,
)
from polisyos.scientist.validation.local_decision_custody import (
    LocalDecisionCustodyAssignment,
    read_local_decision_custody_assignment,
)
from polisyos.scientist.validation.source_admission_owner import (
    _RegisteredSourceAdmissionOwner,
)
from polisyos.scientist.validation.source_admission_port import (
    SourceAdmissionAuthority,
    SourceAdmissionReadBudget,
    VerifiedRegisteredMaterialization,
)

if TYPE_CHECKING:
    from polisyos.core.artifacts.protocol import ArtifactStore

_StateModel = TypeVar("_StateModel", bound=BaseModel)
type _DecisionOwnerScope = tuple[str, str | None]


@dataclass(frozen=True, slots=True)
class PendingDecisionMonitoringJob:
    """Expose one owner-scoped pending lifecycle request to Runtime's job queue."""

    packet_ref: ArtifactRef
    tenant_id: str
    cell_id: str | None
    run_id: str
    job: DecisionLifecycleJob
    monitoring_contract_ref: ArtifactRef


_DECISION_VALIDITY_JSON_LOAD_ERRORS = (OSError, ValueError, json.JSONDecodeError)
_DECISION_VALIDITY_MODEL_ERRORS = (TypeError, ValueError, ValidationError)
_DECISION_VALIDITY_ARTIFACT_LOAD_ERRORS = (
    OSError,
    RuntimeError,
    TypeError,
    ValueError,
    ValidationError,
)
_DECISION_VALIDITY_EVALUATION_SCHEMA = "polisyos.scientist.DecisionValidityEvaluation"
_DECISION_VALIDITY_EVALUATION_SCHEMA_VERSION = "1.0"
_EPOCH_IMPACT_SNAPSHOT_KIND = "scientist.decision_validity_epoch_impact_snapshot"
_EPOCH_IMPACT_SNAPSHOT_MEDIA_TYPE = "application/json"
_EPOCH_IMPACT_SNAPSHOT_SCHEMA = "polisyos.decision-validity.epoch-impact-snapshot.v1"
_EPOCH_IMPACT_SNAPSHOT_CANON = CanonSpec()


def _serialize_datetime(value: datetime | None) -> str | None:
    return to_iso_utc(value) if value is not None else None


class _DecisionValidityScopeMismatch(ValueError):
    """The active CAS owner does not match the selected packet owner."""


class _DecisionPacketOwner(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    scope: _DecisionOwnerScope
    selected_packet_ref: ArtifactRef


class _HumanDecisionFiveRightsView(Protocol):
    def all_pass(self) -> bool: ...


class _HumanDecisionResponsibilityView(Protocol):
    status: str


class CustodiedMonitoringDecision(Protocol):
    """The minimum verified HumanDecisionRecord shape needed by monitoring."""

    schema_version: str
    case_id: str
    human_decision_request_ref: str
    tenant_id: str | None
    run_id: str | None
    decision_request_digest: str | None
    actor_role: str
    decision_action_exercised: str
    active_choice: bool
    five_rights_check: _HumanDecisionFiveRightsView
    responsibility_integrity: _HumanDecisionResponsibilityView
    authority_boundary: object
    decision_mode: str | None
    blocking_reason: str | None
    custody_signer_identity: str | None
    custody_key_id: str | None
    valid_from: datetime | None
    valid_until: datetime | None


class MonitoringConsentRequest(Protocol):
    """Typed request shape signed by HumanDecisionService for monitoring consent."""

    request_ref: str
    case_id: str
    decision_class_id: str
    required_role: str
    available_actions: list[str]
    source_seed_refs: list[str]
    requested_at: datetime
    monitoring_consent_terms: DecisionMonitoringConsentTerms | None

    def model_dump(self, *, mode: Literal["json"]) -> dict[str, Any]: ...


class MonitoringConsentRecordReader(Protocol):
    """Resolve a HumanDecisionRecord only after verifying its PolicyOS custody."""

    def read_record(
        self,
        record_ref: str | ArtifactRef,
        *,
        tenant_id: str,
        run_id: str,
    ) -> CustodiedMonitoringDecision: ...


class DecisionMonitoringCostAssessmentReader(Protocol):
    """Resolve a separately verified, exact-scope monitoring cost assessment."""

    def read_verified_cost_assessment(
        self,
        assessment_ref: ArtifactRef,
        *,
        tenant_id: str,
        run_id: str,
    ) -> DecisionMonitoringCostAssessment: ...


class InstitutionalWithdrawalFact(Protocol):
    """An exact revision target from an independently replayed source cut."""

    kind: Literal["withdrawal"]
    target_event_ref: ArtifactRef


class InstitutionalHarmSignalFact(Protocol):
    kind: Literal["harm_signal"]
    signal_id: str
    severity: str
    concern_code: str
    response_owner_id: str
    review_by: datetime


class InstitutionalEventScopeView(Protocol):
    tenant_id: str
    cell_id: str
    policy_ref: ArtifactRef


class InstitutionalEventEnvelopeView(Protocol):
    scope: InstitutionalEventScopeView
    source_id: str
    sequence: int
    issued_at: datetime
    received_at: datetime
    effective_at: datetime


class AdmittedInstitutionalEventView(Protocol):
    event_ref: ArtifactRef
    event: InstitutionalEventEnvelopeView
    fact: InstitutionalHarmSignalFact | InstitutionalWithdrawalFact


class InstitutionalRefusalView(Protocol):
    event_ref: ArtifactRef
    source_id: str
    sequence: int
    reason: str
    received_at: datetime | None
    candidate_kind: str | None
    declared_response_owner_id: str | None
    declared_review_by: datetime | None


class InstitutionalIntakeRequestView(Protocol):
    scope: InstitutionalEventScopeView


class VerifiedInstitutionalEventIntake(Protocol):
    result_ref: ArtifactRef
    request: InstitutionalIntakeRequestView
    events: tuple[AdmittedInstitutionalEventView, ...]
    active_events: tuple[AdmittedInstitutionalEventView, ...]
    refused: tuple[InstitutionalRefusalView, ...]


class InstitutionalEventIntakeReader(Protocol):
    """Read and replay an intake result against its configured institutional trust."""

    def read_verified_intake(
        self,
        result_ref: ArtifactRef,
    ) -> VerifiedInstitutionalEventIntake: ...


class _MonitoringConsentBinding(BaseModel):
    """Persist exact human consent and its separately admitted cost check."""

    model_config = ConfigDict(extra="forbid")

    terms: DecisionMonitoringConsentTerms
    consent_record_ref: ArtifactRef
    request_ref: str
    request_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    tenant_id: str
    run_id: str
    approved_at: AwareDatetime
    monitoring_contract_ref: ArtifactRef | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    cost_assessment_ref: ArtifactRef | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    revoked_at: AwareDatetime | None = Field(default=None, exclude_if=lambda value: value is None)
    revocation_record_ref: ArtifactRef | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )


class _DecisionPacketState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    packet_ref: str
    decision_lineage_key: str
    owner: _DecisionPacketOwner | None = Field(default=None, exclude_if=lambda value: value is None)
    current_status: DecisionValidityStatus = DecisionValidityStatus.WARNING
    last_checked_at: datetime | None = None
    evaluation_ref: str | None = None
    reasons: list[str] = Field(default_factory=list)
    active_triggers: list[DecisionTriggerRecord] = Field(default_factory=list)
    sticky_triggers: list[DecisionTriggerRecord] = Field(default_factory=list)
    dependency_keys: list[str] = Field(default_factory=list)
    review_required: bool = False
    supersedes_decision_ref: str | None = None
    superseded_by_ref: str | None = None
    monitoring_contract_ref: str | None = None
    monitoring_consent_binding: _MonitoringConsentBinding | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    latest_monitoring_report_ref: str | None = None
    latest_compare_report_ref: str | None = None
    latest_reissue_plan_ref: str | None = None
    lifecycle_events: list[DecisionDependencyEvent] = Field(default_factory=list)
    transition_history: list[DecisionValidityTransition] = Field(default_factory=list)
    lifecycle_jobs: list[DecisionLifecycleJob] = Field(default_factory=list)
    last_transition_at: datetime | None = None
    hte_transition_evaluations: dict[str, ArtifactRef] = Field(
        default_factory=dict, exclude_if=lambda value: not value
    )
    hte_pending_transitions: dict[str, DecisionValidityTransition] = Field(
        default_factory=dict, exclude_if=lambda value: not value
    )


def _world_model_correction_event_basis(
    event: DecisionDependencyEvent,
) -> tuple[ArtifactRef, ArtifactRef]:
    """Validate a persisted correction event's references without verifying its worlds.

    Returns the request's selected predecessor packet and the selected previous
    data snapshot. Runtime remains responsible for replaying the world-model
    correction against its typed source artifacts.
    """
    from polisyos.core.contracts import WorldModelCorrectionRequest

    payload = event.payload
    expected_keys = {
        "world_model_correction",
        "previous_snapshot_ref",
        "corrected_snapshot_ref",
        "previous_certificate_ref",
        "corrected_certificate_ref",
        "slot_id",
        "previous_value",
        "corrected_value",
        "source_known_at",
        "world_retained_at",
    }
    if (
        event.schema_version != "1.0"
        or not event.event_id
        or not event.dedupe_key
        or event.event_id != f"decision_world_correction_{event.dedupe_key}"
        or event.trigger_type is not DecisionTriggerType.DATA_INVALIDATION
        or event.status is not DecisionValidityStatus.STALE
        or not event.reason
        or not event.source_ref
        or set(payload) != expected_keys
    ):
        raise ValueError("world_model_correction_event_not_established")
    try:
        correction = WorldModelCorrectionRequest.model_validate(payload["world_model_correction"])
        previous_snapshot_ref = ArtifactRef.model_validate(payload["previous_snapshot_ref"])
        corrected_snapshot_ref = ArtifactRef.model_validate(payload["corrected_snapshot_ref"])
        previous_certificate_ref = ArtifactRef.model_validate(payload["previous_certificate_ref"])
        corrected_certificate_ref = ArtifactRef.model_validate(payload["corrected_certificate_ref"])
    except (TypeError, ValueError, ValidationError) as exc:
        raise ValueError("world_model_correction_event_references_not_established") from exc

    selected_refs = (
        correction.predecessor_packet_ref,
        correction.previous_world_ref,
        correction.corrected_world_ref,
        previous_snapshot_ref,
        corrected_snapshot_ref,
        previous_certificate_ref,
        corrected_certificate_ref,
    )
    if (
        correction.predecessor_packet_ref.kind != "scientist.decision_packet"
        or correction.predecessor_packet_ref.media_type != "application/json"
        or any(ref.manifest_profile_sha256 is None for ref in selected_refs)
        or previous_snapshot_ref.kind != "fabric.data_snapshot"
        or previous_snapshot_ref.media_type != "application/json"
        or corrected_snapshot_ref.kind != "fabric.data_snapshot"
        or corrected_snapshot_ref.media_type != "application/json"
        or previous_snapshot_ref == corrected_snapshot_ref
        or correction.previous_world_ref == correction.corrected_world_ref
        or previous_certificate_ref == corrected_certificate_ref
        or event.source_ref != str(correction.corrected_world_ref.artifact_id)
        or type(payload["slot_id"]) is not str
        or not payload["slot_id"].strip()
        or any(
            type(payload[key]) is not str or not payload[key].strip()
            for key in ("previous_value", "corrected_value", "source_known_at", "world_retained_at")
        )
    ):
        raise ValueError("world_model_correction_event_references_not_established")
    try:
        for key in ("source_known_at", "world_retained_at"):
            timestamp = datetime.fromisoformat(payload[key].replace("Z", "+00:00"))
            if timestamp.tzinfo is None or timestamp.utcoffset() is None:
                raise ValueError
    except (TypeError, ValueError) as exc:
        raise ValueError("world_model_correction_event_references_not_established") from exc
    return correction.predecessor_packet_ref, previous_snapshot_ref


@dataclass(frozen=True)
class _CompletedHteTarget:
    """Carry the original packet status and its staged event into the evaluation write."""

    packet: _DecisionPacketState
    event: DecisionDependencyEvent


class _DecisionLineageState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision_lineage_key: str
    head_packet_ref: str
    selected_head_packet_ref: ArtifactRef | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    evaluation_ref: str | None = None
    updated_at: datetime = Field(default_factory=utc_now)
    custody_revision: int | None = Field(default=None, exclude_if=lambda value: value is None)
    custody_effective_at: datetime | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class _SnapshotInvalidation(BaseModel):
    """A continuing restriction on an immutable snapshot in this owner's index."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    event: DecisionDependencyEvent
    generated_occurrence: bool = False
    # Only the verified correction entry point may narrow to a selected view.
    selected_input: InputRef | None = None


class _DecisionDependencyIndex(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dependency_key: str
    dependency_kind: DecisionDependencyKind
    artifact_id: str | None = None
    packet_refs: list[str] = Field(default_factory=list)
    invalidations: tuple[_SnapshotInvalidation, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    lineage_keys: list[str] = Field(default_factory=list)
    updated_at: datetime = Field(default_factory=utc_now)


class _CompletedHteValidityApplication(BaseModel):
    """Freeze the admitted HTE event and its ordered packet denominator."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["1.0"] = "1.0"
    event: DecisionDependencyEvent
    packet_refs: tuple[str, ...]


class _PersistedEpochBatchReceiptState(BaseModel):
    """Local index binding a batch id to exact CAS receipt bytes."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    receipt: EpochValidityBatchReceipt
    receipt_artifact_ref: ArtifactRef
    receipt_content_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    completion_recorded_at: AwareDatetime | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


@dataclass(frozen=True)
class _EpochImpactProjection:
    """Private nullable projection shared by legacy and strict owner reads."""

    owner_rows: tuple[dict[str, object], ...]
    targets: tuple[tuple[str, str, str], ...]
    decision_impact_denominator_ref: str


def _completed_hte_basis_warning_trigger(
    *,
    basis: dict[str, Any],
    reason: str,
) -> DecisionTriggerRecord:
    """Build the shared warning record for an unestablished completed-HTE basis."""

    return DecisionTriggerRecord(
        trigger_type=DecisionTriggerType.METRIC_INVALIDATION,
        status=DecisionValidityStatus.WARNING,
        reason=reason,
        details={
            "request_status": basis.get("completed_hte_request_status"),
            "selection_status": basis.get("completed_hte_source_status"),
            "requested_source_run_id": basis.get("completed_hte_requested_source_run_id"),
            "source_run_id": basis.get("completed_hte_source_run_id")
            or basis.get("completed_hte_requested_source_run_id"),
            "source_job_id": basis.get("completed_hte_source_job_id"),
            "source_attempt": basis.get("completed_hte_source_attempt"),
            "authority_purpose": basis.get("completed_hte_authority_purpose"),
            "publication_authorization": basis.get("completed_hte_publication_authorization"),
        },
    )


def _completed_hte_request_selection_trigger(
    *,
    packet_payload: dict[str, Any],
    envelope: DecisionValidityEnvelope,
) -> DecisionTriggerRecord | None:
    """Evaluate the typed completed-HTE request and selected-source basis."""

    basis = envelope.data_basis.summary
    hte_value = packet_payload.get("hte")
    source_status = basis.get("completed_hte_source_status")
    request_status = basis.get("completed_hte_request_status")
    requested_source_run_id = basis.get("completed_hte_requested_source_run_id")
    source_run_id = basis.get("completed_hte_source_run_id")

    if source_status is None:
        # Missing selection state is legacy only when the typed basis contains no
        # completed-HTE request or selection evidence at all. A partial typed basis
        # cannot erase an outstanding request by dropping its status field.
        if any(isinstance(key, str) and key.startswith("completed_hte_") for key in basis):
            return _completed_hte_basis_warning_trigger(
                basis=basis,
                reason="completed_hte_selection_status_not_established",
            )
        # Legacy projections remain read-limited: raw marker dictionaries do not
        # establish a completed-source request or selection.
        if hte_value is None or not isinstance(hte_value, dict):
            return None
        try:
            from polisyos.core.contracts.runtime import DirectMethodExecutionHTESummary

            DirectMethodExecutionHTESummary.model_validate_json(
                json.dumps(hte_value),
                strict=True,
            )
        except (ImportError, TypeError, ValueError):
            return None
        return _completed_hte_basis_warning_trigger(
            basis=basis,
            reason="completed_hte_dependency_basis_not_established",
        )

    if source_status == "verification_missing":
        limitation = basis.get("completed_hte_limitation_code")
        return _completed_hte_basis_warning_trigger(
            basis=basis,
            reason=(
                limitation
                if type(limitation) is str and limitation
                else "completed_hte_source_not_established"
            ),
        )
    if source_status != "selected":
        return _completed_hte_basis_warning_trigger(
            basis=basis,
            reason="completed_hte_selection_status_not_established",
        )

    if (
        request_status != "requested"
        or type(requested_source_run_id) is not str
        or not requested_source_run_id
    ):
        return _completed_hte_basis_warning_trigger(
            basis=basis,
            reason="completed_hte_selection_status_not_established",
        )
    if (
        type(source_run_id) is not str
        or not source_run_id
        or requested_source_run_id != source_run_id
    ):
        return _completed_hte_basis_warning_trigger(
            basis=basis,
            reason="completed_hte_dependency_basis_not_established",
        )

    # Publication authorization is a separate authority boundary. A valid
    # candidate selection remains candidate-grade when publication is unknown.
    return None


class _DecisionValidityStateStore:
    """Persist decision validity packets, lineage heads, dependencies, and dedupe state."""

    def __init__(self, cas: ArtifactStore | Path) -> None:
        self._artifact_store = None if isinstance(cas, Path) else cas
        root_value = cas if isinstance(cas, Path) else getattr(cas, "root", cas)
        if isinstance(root_value, str):
            root_path = Path(root_value)
        elif isinstance(root_value, Path):
            root_path = root_value
        else:
            raise TypeError("DecisionValidityStateStore requires a local store root or Path")
        self._base = root_path / "decision_validity"
        self._packets = self._base / "packets"
        self._lineages = self._base / "lineages"
        self._dependencies = self._base / "dependencies"
        self._dedupes = self._base / "dedupes"
        self._epoch_pending = self._base / "epoch_pending"
        self._epoch_receipts = self._base / "epoch_receipts"
        self._epoch_reconciliation_admissions = self._base / "epoch_reconciliation_admissions"
        self._epoch_lock_path = self._base / "epoch_batch.lock"
        self._owner_process_lock = threading.RLock()
        self._owner_transaction_state = threading.local()
        self._packets.mkdir(parents=True, exist_ok=True)
        self._lineages.mkdir(parents=True, exist_ok=True)
        self._dependencies.mkdir(parents=True, exist_ok=True)
        self._dedupes.mkdir(parents=True, exist_ok=True)
        self._epoch_pending.mkdir(parents=True, exist_ok=True)
        self._epoch_receipts.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def make_key(value: str) -> str:
        normalized = value.strip()
        return content_hash(normalized) if normalized else "global"

    def _packet_path(self, packet_ref: str) -> Path:
        return self._packets / f"{self.make_key(packet_ref)}.json"

    def _lineage_path(self, lineage_key: str, owner_scope: _DecisionOwnerScope | None) -> Path:
        if owner_scope is None:
            return self._lineages / f"{self.make_key(lineage_key)}.json"
        digest = content_hash(to_canonical_bytes([*owner_scope, lineage_key]))
        return self._lineages / f"owner-v1-{digest}.json"

    @staticmethod
    def _owner_index(root: Path, owner_scope: _DecisionOwnerScope | None) -> Path:
        if owner_scope is None:
            return root
        digest = content_hash(to_canonical_bytes(list(owner_scope)))
        return root / f"owner-v1-{digest}"

    def _dependency_path(
        self, dependency_key: str, owner_scope: _DecisionOwnerScope | None = None
    ) -> Path:
        return self._owner_index(self._dependencies, owner_scope) / (
            f"{self.make_key(dependency_key)}.json"
        )

    def _dedupe_path(self, dedupe_key: str) -> Path:
        directory = self._owner_index(self._dedupes, self.artifact_owner_scope())
        return directory / f"{self.make_key(dedupe_key)}.json"

    def artifact_owner_scope(self) -> _DecisionOwnerScope | None:
        """Resolve the actual CAS scope, checking any active request or run scope."""
        store = self._artifact_store
        read_scope = getattr(store, "ownership_scope_evidence", None)
        if not callable(read_scope):
            return None
        owner_scope = read_scope()
        if not isinstance(owner_scope, dict):
            raise ValueError("decision_validity_packet_scope_not_established")
        if not owner_scope:
            return None
        tenant_id, cell_id = owner_scope.get("tenant_id"), owner_scope.get("cell_id")
        enforces_scope = getattr(store, "has_scoped_read_owner", None)
        if (
            not isinstance(tenant_id, str)
            or not tenant_id
            or (cell_id is not None and not isinstance(cell_id, str))
            or not callable(enforces_scope)
            or not enforces_scope(tenant_id=tenant_id, cell_id=cell_id)
        ):
            raise ValueError("decision_validity_packet_scope_not_established")
        scope = (tenant_id, cell_id)
        access = get_current_access_scope_or_none()
        active_tenant = get_current_tenant_id_or_none()
        if (access is not None and (access.tenant_id, access.cell_id) != scope) or (
            active_tenant is not None and (active_tenant, get_current_cell_id()) != scope
        ):
            raise _DecisionValidityScopeMismatch("decision_validity_packet_scope_mismatch")
        return scope

    def load_packet(self, packet_ref: str) -> _DecisionPacketState | None:
        state = self._load_model_strict(self._packet_path(packet_ref), _DecisionPacketState)
        if state is None or state.owner is None:
            return state
        if state.owner.scope != self.artifact_owner_scope():
            raise _DecisionValidityScopeMismatch("decision_validity_packet_scope_mismatch")
        selection = state.owner.selected_packet_ref
        store = self._artifact_store
        if (
            store is None
            or state.packet_ref != packet_ref
            or str(selection.artifact_id) != packet_ref
            or selection.kind != "scientist.decision_packet"
            or selection.media_type != "application/json"
            or selection.manifest_profile_sha256 is None
        ):
            raise ValueError("decision_validity_selected_packet_ref_invalid")
        store.get_manifest(selection)
        return state

    def save_packet(self, state: _DecisionPacketState) -> None:
        self._save_model(self._packet_path(state.packet_ref), state)

    def load_lineage(
        self, lineage_key: str, *, owner_scope: _DecisionOwnerScope | None = None
    ) -> _DecisionLineageState | None:
        return self._load_model_strict(
            self._lineage_path(lineage_key, owner_scope), _DecisionLineageState
        )

    def save_lineage(
        self, state: _DecisionLineageState, *, owner_scope: _DecisionOwnerScope | None = None
    ) -> None:
        self._save_model(self._lineage_path(state.decision_lineage_key, owner_scope), state)

    def load_dependency(self, dependency_key: str) -> _DecisionDependencyIndex | None:
        scope = self.artifact_owner_scope()
        current = self.load_dependency_index(dependency_key, owner_scope=scope)
        if scope is None:
            return current
        legacy = self.load_dependency_index(dependency_key, owner_scope=None)
        if legacy is None:
            return current

        packets: list[_DecisionPacketState] = []
        for packet_ref in legacy.packet_refs:
            packet = self._load_model_strict(self._packet_path(packet_ref), _DecisionPacketState)
            if packet is None or packet.packet_ref != packet_ref:
                raise ValueError("decision_validity_dependency_packet_unresolved")
            if packet.owner is None and self.legacy_packet_owned(packet_ref):
                packets.append(packet)
        if not packets:
            return current
        if current is not None and (
            current.dependency_kind != legacy.dependency_kind
            or current.artifact_id != legacy.artifact_id
        ):
            raise ValueError("decision_dependency_owner_identity_mismatch")
        packet_refs = set(current.packet_refs if current is not None else ())
        lineage_keys = set(current.lineage_keys if current is not None else ())
        packet_refs.update(packet.packet_ref for packet in packets)
        lineage_keys.update(packet.decision_lineage_key for packet in packets)
        return (current or legacy).model_copy(
            update={"packet_refs": sorted(packet_refs), "lineage_keys": sorted(lineage_keys)}
        )

    def legacy_packet_owned(self, packet_ref: str) -> bool:
        """Admit a historical default manifest through the active CAS owner."""
        store = self._artifact_store
        assert store is not None
        artifact_id = ArtifactID.model_validate(packet_ref)
        try:
            manifest = store.get_manifest(artifact_id)
            verified = store.verify(artifact_ref_for_manifest(manifest)).ok
        except ArtifactOwnershipError:
            return False
        if (
            manifest.kind != "scientist.decision_packet"
            or manifest.media_type != "application/json"
            or not verified
        ):
            raise ValueError("decision_validity_dependency_packet_unresolved")
        return True

    def load_dependency_index(
        self, dependency_key: str, *, owner_scope: _DecisionOwnerScope | None
    ) -> _DecisionDependencyIndex | None:
        owner = self._load_model_strict(
            self._dependency_path(dependency_key, owner_scope), _DecisionDependencyIndex
        )
        if owner is not None and owner.dependency_key != dependency_key:
            raise ValueError("decision_dependency_owner_identity_mismatch")
        return owner

    def save_dependency(
        self, state: _DecisionDependencyIndex, *, owner_scope: _DecisionOwnerScope | None = None
    ) -> None:
        self._save_model(self._dependency_path(state.dependency_key, owner_scope), state)

    def _dedupe_payload(self, dedupe_key: str) -> dict[str, Any] | None:
        path = self._dedupe_path(dedupe_key)
        if not path.exists():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            raise RuntimeError("decision_validity_owner_state_corrupt") from exc
        if not isinstance(payload, dict):
            raise RuntimeError("decision_validity_owner_state_corrupt")
        value = payload.get("event_id")
        if not isinstance(value, str) or not value:
            raise RuntimeError("decision_validity_owner_state_corrupt")
        return payload

    def load_dedupe_event_id(self, dedupe_key: str) -> str | None:
        payload = self._dedupe_payload(dedupe_key)
        return str(payload["event_id"]) if payload is not None else None

    def _pending_snapshot_path(self, dedupe_key: str) -> Path:
        path = self._dedupe_path(dedupe_key)
        return path.parent / "pending_snapshots" / path.name

    def list_pending_snapshots(self) -> tuple[_SnapshotInvalidation, ...]:
        """Recover the whole dependency set while its individual indexes are being updated."""
        folder = self._pending_snapshot_path("").parent
        pending: list[_SnapshotInvalidation] = []
        for path in sorted(folder.glob("*.json")):
            item = self._load_model_strict(path, _SnapshotInvalidation)
            if item is None:
                # Completion writes every index before clearing the pending file.
                continue
            if path != self._pending_snapshot_path(item.event.dedupe_key):
                raise RuntimeError("decision_validity_owner_state_corrupt")
            pending.append(item)
        return tuple(pending)

    def snapshot_delivery(self, dedupe_key: str) -> _SnapshotInvalidation | None:
        """Resolve the original intent before interpreting a retried request's fields."""
        pending = self._load_model_strict(
            self._pending_snapshot_path(dedupe_key), _SnapshotInvalidation
        )
        if pending is not None:
            if pending.event.dedupe_key != dedupe_key:
                raise RuntimeError("decision_validity_owner_state_corrupt")
            return pending
        payload = self._dedupe_payload(dedupe_key)
        if payload is None or "snapshot_key" not in payload:
            return None
        key = payload["snapshot_key"]
        if not isinstance(key, str) or _immutable_snapshot_id(key) is None:
            raise RuntimeError("decision_validity_owner_state_corrupt")
        row = self.load_dependency_index(key, owner_scope=self.artifact_owner_scope())
        if row is not None:
            for item in row.invalidations:
                if (
                    item.event.dedupe_key == dedupe_key
                    and item.event.event_id == payload["event_id"]
                    and key in item.event.dependency_keys
                ):
                    return item
        raise RuntimeError("decision_validity_owner_state_corrupt")

    def begin_snapshot_delivery(self, item: _SnapshotInvalidation) -> None:
        """Bind every target before the first dependency or consumer changes."""
        self._save_model(self._pending_snapshot_path(item.event.dedupe_key), item)

    def finish_snapshot_delivery(self, item: _SnapshotInvalidation) -> None:
        """Keep a pointer to the original event even for a delivery with no readers."""
        event = item.event
        key = next(key for key in event.dependency_keys if _immutable_snapshot_id(key) is not None)
        self._write_bytes_atomic(
            self._dedupe_path(event.dedupe_key),
            json.dumps(
                {"event_id": event.event_id, "snapshot_key": key},
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8"),
        )
        self.clear_pending_snapshot(event.dedupe_key)

    def clear_pending_snapshot(self, dedupe_key: str) -> None:
        """Retire a pending record only after the complete acknowledgement is durable."""
        pending = self._pending_snapshot_path(dedupe_key)
        if pending.exists():
            pending.unlink()
            self._fsync_directory(pending.parent)

    def save_dedupe_event_id(self, dedupe_key: str, event_id: str) -> None:
        path = self._dedupe_path(dedupe_key)
        self._write_bytes_atomic(
            path,
            json.dumps({"event_id": event_id}, sort_keys=True, separators=(",", ":")).encode(
                "utf-8"
            ),
        )

    def load_completed_hte_application(
        self, dedupe_key: str
    ) -> _CompletedHteValidityApplication | None:
        path = self._dedupe_path(dedupe_key)
        if not path.exists():
            # The earlier application has a frozen target denominator. A new
            # scoped application cannot infer that denominator from a legacy key.
            if path.parent != self._dedupes and (self._dedupes / path.name).exists():
                raise ValueError("completed_hte_validity_legacy_scope_not_established")
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if (
                isinstance(payload, dict)
                and set(payload) == {"event_id"}
                and isinstance(payload["event_id"], str)
                and payload["event_id"]
            ):
                raise RuntimeError("completed_hte_validity_historical_denominator_not_established")
            application = _CompletedHteValidityApplication.model_validate(payload)
        except _DECISION_VALIDITY_JSON_LOAD_ERRORS + _DECISION_VALIDITY_MODEL_ERRORS as exc:
            raise RuntimeError("decision_validity_owner_state_corrupt") from exc
        if application.event.dedupe_key != dedupe_key or len(set(application.packet_refs)) != len(
            application.packet_refs
        ):
            raise RuntimeError("decision_validity_owner_state_corrupt")
        return application

    def save_completed_hte_application(self, application: _CompletedHteValidityApplication) -> None:
        self._save_model(self._dedupe_path(application.event.dedupe_key), application)

    def load_epoch_pending(self, batch_id: str) -> EpochValidityPendingBatch | None:
        """Load one durable phase-one freeze."""

        return self._load_model_strict(
            self._epoch_pending / f"{self.make_key(batch_id)}.json",
            EpochValidityPendingBatch,
        )

    def save_epoch_pending(self, batch: EpochValidityPendingBatch) -> None:
        """Atomically publish the complete target denominator before mutation."""

        self._save_model(
            self._epoch_pending / f"{self.make_key(batch.batch_id)}.json",
            batch,
        )

    def list_epoch_pending(self) -> tuple[EpochValidityPendingBatch, ...]:
        """Enumerate every durable freeze for restart-safe owner reads."""

        batches: list[EpochValidityPendingBatch] = []
        for item in sorted(self._epoch_pending.glob("*.json")):
            batch = self._load_model_strict(item, EpochValidityPendingBatch)
            if batch is None:  # pragma: no cover - glob established existence
                raise RuntimeError("decision_validity_epoch_pending_disappeared")
            batches.append(batch)
        return tuple(batches)

    def clear_epoch_pending(self, batch_id: str) -> None:
        """Clear phase one only after a completed receipt is durable."""

        target = self._epoch_pending / f"{self.make_key(batch_id)}.json"
        try:
            target.unlink()
        except FileNotFoundError:
            pass
        else:
            self._fsync_directory(target.parent)

    def load_epoch_receipt(self, batch_id: str) -> EpochValidityBatchReceipt | None:
        evidence = self.load_epoch_receipt_evidence(batch_id)
        return evidence.receipt if evidence is not None else None

    def load_epoch_receipt_evidence(self, batch_id: str) -> _PersistedEpochBatchReceiptState | None:
        return self._load_model_strict(
            self._epoch_receipts / f"{self.make_key(batch_id)}.json",
            _PersistedEpochBatchReceiptState,
        )

    def save_epoch_receipt(
        self,
        receipt: EpochValidityBatchReceipt,
        *,
        receipt_artifact_ref: ArtifactRef,
        receipt_content_hash: str,
    ) -> None:
        self._save_model(
            self._epoch_receipts / f"{self.make_key(receipt.batch_id)}.json",
            _PersistedEpochBatchReceiptState(
                receipt=receipt,
                receipt_artifact_ref=receipt_artifact_ref,
                receipt_content_hash=receipt_content_hash,
                completion_recorded_at=utc_now(),
            ),
        )

    def load_epoch_reconciliation_admission_binding(
        self,
        batch_id: str,
    ) -> EpochDenominatorReconciliationAdmissionBinding | None:
        """Load one exact write-once reconciliation binding by batch address."""

        path = self._epoch_reconciliation_admissions / f"{self.make_key(batch_id)}.json"
        if not path.exists():
            return None
        return self._load_epoch_reconciliation_admission_binding_path(path)

    def save_epoch_reconciliation_admission_binding(
        self,
        binding: EpochDenominatorReconciliationAdmissionBinding,
    ) -> EpochDenominatorReconciliationAdmissionBinding:
        """Write once and strictly reread the winning admission binding."""

        path = self._epoch_reconciliation_admissions / (f"{self.make_key(binding.batch_id)}.json")
        candidate_bytes = to_canonical_bytes(
            binding.model_dump(mode="json"),
            _EPOCH_IMPACT_SNAPSHOT_CANON,
        )
        self._write_bytes_once(path, candidate_bytes)
        winner = self._load_epoch_reconciliation_admission_binding_path(path)
        if winner == binding:
            return winner
        raise ValueError("epoch_denominator_reconciliation_admission_conflict")

    def list_epoch_reconciliation_admission_bindings(
        self,
    ) -> tuple[EpochDenominatorReconciliationAdmissionBinding, ...]:
        """Enumerate every exact binding without creating its lazy directory."""

        if not self._epoch_reconciliation_admissions.exists():
            return ()
        return tuple(
            self._load_epoch_reconciliation_admission_binding_path(item)
            for item in sorted(self._epoch_reconciliation_admissions.glob("*.json"))
        )

    def _load_epoch_reconciliation_admission_binding_path(
        self,
        path: Path,
    ) -> EpochDenominatorReconciliationAdmissionBinding:
        try:
            raw = path.read_bytes()
            binding = EpochDenominatorReconciliationAdmissionBinding.model_validate(
                from_canonical_bytes(raw)
            )
            if raw != to_canonical_bytes(
                binding.model_dump(mode="json"),
                _EPOCH_IMPACT_SNAPSHOT_CANON,
            ):
                raise ValueError("binding_bytes_noncanonical")
            if path.name != f"{self.make_key(binding.batch_id)}.json":
                raise ValueError("binding_address_mismatch")
            return binding
        except (OSError, TypeError, ValueError, ValidationError) as exc:
            raise RuntimeError("decision_validity_owner_state_corrupt") from exc

    @contextmanager
    def owner_transaction(self, *, blocking: bool = True):
        """Serialize every mutation that can change an owner denominator.

        The process-local lock makes the critical section thread-safe.  The
        outermost entry also takes the shared file lock, so independent
        service instances and processes use the same owner boundary.  Nested
        service calls reuse the outer transaction instead of re-locking it.
        """

        assert_not_owner_delivery_reentry()
        if not self._owner_process_lock.acquire(blocking=blocking):
            raise BlockingIOError("decision_validity_owner_busy")
        try:
            depth = int(getattr(self._owner_transaction_state, "depth", 0))
            descriptor: int | None = None
            if depth == 0:
                descriptor = os.open(self._epoch_lock_path, os.O_CREAT | os.O_RDWR, 0o600)
                try:
                    flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
                    fcntl.flock(descriptor, flags)
                except BaseException:
                    os.close(descriptor)
                    raise
                self._owner_transaction_state.descriptor = descriptor
            self._owner_transaction_state.depth = depth + 1
            try:
                yield
            finally:
                next_depth = int(self._owner_transaction_state.depth) - 1
                self._owner_transaction_state.depth = next_depth
                if next_depth == 0:
                    outer_descriptor = int(self._owner_transaction_state.descriptor)
                    fcntl.flock(outer_descriptor, fcntl.LOCK_UN)
                    os.close(outer_descriptor)
                    del self._owner_transaction_state.descriptor
        finally:
            self._owner_process_lock.release()

    epoch_batch_transaction = owner_transaction

    def current_projection_generation_ref(self) -> str:
        """Content-bind every file that can change the owner validity projection."""

        digest = hashlib.sha256()
        roots = (
            self._packets,
            self._epoch_pending,
            self._epoch_receipts,
            self._epoch_reconciliation_admissions,
        )
        for root in roots:
            for item in sorted(root.glob("*.json")):
                relative = item.relative_to(self._base).as_posix().encode("utf-8")
                payload = item.read_bytes()
                digest.update(len(relative).to_bytes(8, "big"))
                digest.update(relative)
                digest.update(len(payload).to_bytes(8, "big"))
                digest.update(payload)
        source_root = self._base / "committed_source_root.json"
        if source_root.exists():
            payload = source_root.read_bytes()
            digest.update(b"committed_source_root.json")
            digest.update(len(payload).to_bytes(8, "big"))
            digest.update(payload)
        return "sha256:" + digest.hexdigest()

    @staticmethod
    def _load_model(path: Path, model_type: type[_StateModel]) -> _StateModel | None:
        if not path.exists():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except _DECISION_VALIDITY_JSON_LOAD_ERRORS:
            return None
        try:
            return cast("_StateModel", model_type.model_validate(payload))
        except _DECISION_VALIDITY_MODEL_ERRORS:
            return None

    @staticmethod
    def _load_model_strict(path: Path, model_type: type[_StateModel]) -> _StateModel | None:
        if not path.exists():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            return cast("_StateModel", model_type.model_validate(payload))
        except _DECISION_VALIDITY_JSON_LOAD_ERRORS + _DECISION_VALIDITY_MODEL_ERRORS as exc:
            raise RuntimeError("decision_validity_owner_state_corrupt") from exc

    @staticmethod
    def _save_model(path: Path, model: BaseModel) -> None:
        payload = json.dumps(
            model.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        _DecisionValidityStateStore._write_bytes_atomic(path, payload)

    @staticmethod
    def _write_bytes_atomic(path: Path, payload: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        descriptor = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                descriptor = -1
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            temp.replace(path)
            _DecisionValidityStateStore._fsync_directory(path.parent)
        except BaseException:
            try:
                temp.unlink()
            except FileNotFoundError:
                pass
            raise
        finally:
            if descriptor >= 0:
                os.close(descriptor)

    @staticmethod
    def _write_bytes_once(path: Path, payload: bytes) -> bool:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        descriptor = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                descriptor = -1
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.link(temp, path)
            except FileExistsError:
                return False
            _DecisionValidityStateStore._fsync_directory(path.parent)
            return True
        finally:
            if descriptor >= 0:
                os.close(descriptor)
            try:
                temp.unlink()
            except FileNotFoundError:
                pass

    @staticmethod
    def _fsync_directory(directory: Path) -> None:
        descriptor = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


class UnconfiguredEpochTransitionVerifier:
    """Production default: no transition verifier has been configured."""

    verifier_provenance_ref = None

    def verify(
        self,
        *,
        transition_artifact_ref: ArtifactRef,
        requested_query_context_ref: str,
        expected_authority_purpose: str,
    ) -> EpochTransitionVerificationReceipt:
        del (
            transition_artifact_ref,
            requested_query_context_ref,
            expected_authority_purpose,
        )
        raise ValueError("verifier_not_configured")


class UnconfiguredEpochDenominatorReconciliationReader:
    """Typed empty production slot; a missing reader never admits a relation."""

    verifier_provenance_ref = None

    def resolve_for_first_admission(
        self,
        *,
        transition_artifact_ref: ArtifactRef,
        transition_content_hash: str,
        requested_query_context_ref: str,
        authority_purpose: str,
        scientist_snapshot_handle: DecisionValidityEpochImpactSnapshotHandle,
    ) -> PersistedEpochTransitionDenominatorReconciliation:
        """Refuse while the production reconciliation owner is absent."""

        raise ValueError("epoch_denominator_reconciliation_unavailable")

    def resolve_exact(
        self,
        *,
        handle: EpochTransitionDenominatorReconciliationHandle,
    ) -> PersistedEpochTransitionDenominatorReconciliation:
        """Refuse replay without the configured exact owner reader."""

        raise ValueError("epoch_denominator_reconciliation_unavailable")


def _owner_transactional[**P, R](
    method: Callable[Concatenate[Any, P], R],
) -> Callable[Concatenate[Any, P], R]:
    """Run one public owner mutation under the shared re-entrant transaction."""

    @wraps(method)
    def wrapped(self: Any, *args: P.args, **kwargs: P.kwargs) -> R:
        assert_not_owner_delivery_reentry()
        with hold_action_commit(), self._state.owner_transaction():
            return method(self, *args, **kwargs)

    return wrapped


class DecisionValidityService:
    """Coordinate decision packet registration, dependency tracking, and re-evaluation."""

    def __init__(
        self,
        store: ArtifactStore,
        *,
        reevaluate_ttl_seconds: int = 300,
        epoch_index_resource_profile: InventoryResourceProfile | None = None,
        epoch_index_scratch_directory: Path | None = None,
        epoch_index_scratch_max_bytes: int | None = None,
        epoch_transition_verifier: EpochTransitionVerifier | None = None,
        epoch_denominator_reconciliation_reader: EpochTransitionDenominatorReconciliationReader
        | None = None,
        monitoring_consent_record_reader: MonitoringConsentRecordReader | None = None,
        monitoring_cost_assessment_reader: DecisionMonitoringCostAssessmentReader | None = None,
        institutional_event_intake_reader: InstitutionalEventIntakeReader | None = None,
    ) -> None:
        """Initialize one Decision Validity owner.

        Args:
            store: Artifact store used for owner evidence.
            reevaluate_ttl_seconds: Cache lifetime for derived evaluations.
            epoch_index_resource_profile: Optional bounded scan profile for the
                owner receipt and pending indexes. When omitted, the existing
                complete owner-lock scan remains active.
            epoch_index_scratch_directory: Filesystem selected for the scan's
                reserved SQLite index when a profile is configured.
            epoch_index_scratch_max_bytes: Optional ceiling that narrows the
                profile's index allocation.
            epoch_transition_verifier: Independent producer of epoch transition
                verification evidence.
            epoch_denominator_reconciliation_reader: Reader for exact denominator
                reconciliation evidence.
            monitoring_consent_record_reader: Reader for monitoring consent.
            monitoring_cost_assessment_reader: Reader for monitoring cost.
            institutional_event_intake_reader: Reader for institutionally signed
                event intake.

        Raises:
            ValueError: The optional epoch index scan settings are incomplete or
                malformed.
        """
        self._store = store
        self._state = _DecisionValidityStateStore(store)
        if (
            (epoch_index_resource_profile is None) != (epoch_index_scratch_directory is None)
            or (epoch_index_resource_profile is None and epoch_index_scratch_max_bytes is not None)
            or (
                epoch_index_resource_profile is not None
                and (
                    type(epoch_index_resource_profile) is not InventoryResourceProfile
                    or not isinstance(epoch_index_scratch_directory, Path)
                    or (
                        epoch_index_scratch_max_bytes is not None
                        and (
                            type(epoch_index_scratch_max_bytes) is not int
                            or epoch_index_scratch_max_bytes < 1
                        )
                    )
                )
            )
        ):
            raise ValueError("decision_validity_epoch_index_profile_invalid")
        self._epoch_index_resource_profile = epoch_index_resource_profile
        self._epoch_index_scratch_directory = epoch_index_scratch_directory
        self._epoch_index_scratch_max_bytes = epoch_index_scratch_max_bytes
        self._source_admission = _RegisteredSourceAdmissionOwner(
            store, self._state._base, self._state.owner_transaction
        )
        self._ttl = max(0, int(reevaluate_ttl_seconds))
        self._epoch_transition_verifier = (
            epoch_transition_verifier or UnconfiguredEpochTransitionVerifier()
        )
        self._epoch_denominator_reconciliation_reader = epoch_denominator_reconciliation_reader
        self._monitoring_consent_record_reader = monitoring_consent_record_reader
        self._monitoring_cost_assessment_reader = monitoring_cost_assessment_reader
        self._institutional_event_intake_reader = institutional_event_intake_reader
        if epoch_transition_verifier is None and epoch_denominator_reconciliation_reader is None:
            self._epoch_denominator_reconciliation_reader = (
                UnconfiguredEpochDenominatorReconciliationReader()
            )

    @property
    def store(self) -> ArtifactStore:
        """Return the exact artifact store bound to this validity owner."""
        return self._store

    def bind_monitoring_consent_authorities(
        self,
        *,
        record_reader: MonitoringConsentRecordReader,
        cost_assessment_reader: DecisionMonitoringCostAssessmentReader | None = None,
    ) -> None:
        """Bind Runtime custody readers once without providing a permissive fallback."""
        if (
            self._monitoring_consent_record_reader is not None
            and self._monitoring_consent_record_reader is not record_reader
        ):
            raise ValueError("decision_monitoring_record_reader_already_pinned")
        if (
            self._monitoring_cost_assessment_reader is not None
            and cost_assessment_reader is not None
            and cost_assessment_reader is not self._monitoring_cost_assessment_reader
        ):
            raise ValueError("decision_monitoring_cost_reader_already_pinned")
        self._monitoring_consent_record_reader = record_reader
        if cost_assessment_reader is not None:
            self._monitoring_cost_assessment_reader = cost_assessment_reader

    def bind_institutional_event_intake_reader(
        self,
        reader: InstitutionalEventIntakeReader,
    ) -> None:
        """Bind the Runtime reader that replays institution-signed intake evidence."""
        if (
            self._institutional_event_intake_reader is not None
            and self._institutional_event_intake_reader is not reader
        ):
            raise ValueError("decision_institutional_intake_reader_already_pinned")
        self._institutional_event_intake_reader = reader

    def _install_registered_sql_issuer_verifier(self, verifier: object) -> None:
        """Install once via the already bound Runtime composition root."""
        if getattr(self, "_registered_sql_issuer_verifier", None) is not None:
            raise ValueError("source_admission_issuer_already_pinned")
        self._source_admission.install_issuer_verifier(owner=self, verifier=verifier)
        self._registered_sql_issuer_verifier = verifier

    def _require_registered_sql_issuer_verifier(self, verifier: object) -> None:
        """Reconcile the owner and guarded source-owner copies of the pin."""
        if getattr(self, "_registered_sql_issuer_verifier", None) is not verifier:
            raise ValueError("source_admission_issuer_not_pinned")
        self._source_admission.require_issuer_verifier(owner=self, verifier=verifier)

    def register_materialization_source(
        self,
        authority: SourceAdmissionAuthority,
        *,
        event_id: str,
        registration_key: str,
        effective_view_contract_ref: ArtifactRef,
        use_contract_ref: ArtifactRef,
    ) -> SourceRegistrationReceipt:
        """Commit an owner-issued source incarnation for exact protected view/use."""
        return self._source_admission.register(
            authority,
            event_id=event_id,
            registration_key=registration_key,
            effective_view_contract_ref=effective_view_contract_ref,
            use_contract_ref=use_contract_ref,
        )

    def admit_materialization(
        self,
        proof: VerifiedRegisteredMaterialization,
        *,
        event_id: str,
        expected_predecessor: str,
    ) -> SourceAdmissionReceipt:
        """Admit one actual captured occurrence, without selecting it by default."""
        return self._source_admission.admit(
            proof, event_id=event_id, expected_predecessor=expected_predecessor
        )

    def transition_materialization(
        self,
        authority: SourceAdmissionAuthority,
        *,
        event_id: str,
        expected_predecessor: str,
        operation: Literal["withdraw", "readmit", "supersede"],
        target: SourceAdmissionCarrier,
    ) -> SourceAdmissionReceipt:
        """Commit exact withdrawal, new-epoch readmission, or explicit selection."""
        return self._source_admission.transition(
            authority,
            event_id=event_id,
            expected_predecessor=expected_predecessor,
            operation=operation,
            target=target,
        )

    def resolve_source_admission_event(
        self,
        authority: SourceAdmissionAuthority,
        *,
        event_id: str,
    ) -> SourceAdmissionReceipt | None:
        """Read a protected original receipt after uncertain delivery; never re-admit."""
        return self._source_admission.event_receipt(authority, event_id=event_id)

    def _run_source_acquisition_serialized[T](
        self,
        authority: SourceAdmissionAuthority,
        *,
        event_id: str,
        action: Callable[[], T],
    ) -> T:
        """Coordinate duplicate acquisition, never mint source authority."""
        return self._source_admission.run_serialized_acquisition(
            authority, event_id=event_id, action=action
        )

    def current_source_admission_head(
        self, authority: SourceAdmissionAuthority, registration: SourceRegistrationReceipt
    ) -> str:
        """Read the scoped committed predecessor for an optimistic owner command."""
        return self._source_admission.scope_head(authority, registration)

    def resolve_source_materialization_event(
        self,
        authority: SourceAdmissionAuthority,
        *,
        event_id: str,
    ) -> tuple[SourceAdmissionReceipt, RegisteredMaterialization, str] | None:
        """Recover a committed original receipt and materialization as history.

        The returned value does not establish current use: consumers must query
        this owner's fresh admission projection for the exact carrier vector.
        """
        return self._source_admission.materialization_event(authority, event_id=event_id)

    def resolve_source_materialization_history(
        self, carrier: SourceAdmissionCarrier, *, event_id: str
    ) -> tuple[SourceAdmissionReceipt, RegisteredMaterialization, str]:
        """Resolve one exact original event; this is not current-use authority."""
        return self._source_admission.carrier_history(carrier, event_id=event_id)

    def read_source_current_use(
        self,
        carriers: tuple[SourceAdmissionCarrier, ...],
        *,
        require_selected: bool = False,
        read_budget: SourceAdmissionReadBudget | None = None,
    ) -> SourceCurrentUseProjection:
        """Read source admission at one fresh common-owner fence.

        An optional caller-owned budget covers selected CAS transfers only.
        """
        return self._source_admission.read(
            carriers, require_selected=require_selected, read_budget=read_budget
        )

    def state_generation(self) -> int:
        """Return the number of persisted owner-projection records (test diagnostic)."""

        return sum(
            1
            for root in (
                self._state._packets,
                self._state._epoch_pending,
                self._state._epoch_receipts,
                self._state._epoch_reconciliation_admissions,
            )
            for _ in root.glob("*.json")
        )

    def current_projection_generation_ref(self) -> str:
        """Return the content-bound cache identity for all current validity facts."""

        return self._state.current_projection_generation_ref()

    @staticmethod
    def _epoch_verification_target_coordinates(
        receipt: EpochTransitionVerificationReceipt,
    ) -> tuple[tuple[str, str, str], ...]:
        return tuple(
            sorted(
                (
                    row.packet_ref,
                    row.dependency_key,
                    row.decision_lineage_key,
                )
                for row in receipt.targets
            )
        )

    @staticmethod
    def _epoch_reconciliation_target_coordinates(
        persisted: PersistedEpochTransitionDenominatorReconciliation,
    ) -> tuple[tuple[str, str, str], ...]:
        return tuple(
            sorted(
                (
                    row.packet_ref,
                    row.dependency_key,
                    row.decision_lineage_key,
                )
                for row in persisted.receipt.scientist_targets
            )
        )

    @classmethod
    def _require_reconciliation_matches_verification(
        cls,
        *,
        persisted: PersistedEpochTransitionDenominatorReconciliation,
        receipt: EpochTransitionVerificationReceipt,
        mismatch_code: str,
    ) -> None:
        sidecar = persisted.receipt
        if (
            sidecar.transition_artifact_ref != receipt.transition_artifact_ref
            or sidecar.transition_content_hash != receipt.transition_content_hash
            or sidecar.requested_query_context_ref != receipt.requested_query_context_ref
            or sidecar.authority_purpose != receipt.authority_purpose
            or sidecar.verifier_provenance_ref != receipt.verifier_provenance_ref
            or sidecar.decision_impact_denominator_ref != receipt.dependency_denominator_ref
            or sidecar.requested_dependency_keys != tuple(sorted(receipt.dependency_keys))
            or cls._epoch_reconciliation_target_coordinates(persisted)
            != cls._epoch_verification_target_coordinates(receipt)
        ):
            raise ValueError(mismatch_code)

    @classmethod
    def _require_binding_matches_reconciliation(
        cls,
        *,
        binding: EpochDenominatorReconciliationAdmissionBinding,
        persisted: PersistedEpochTransitionDenominatorReconciliation,
        receipt: EpochTransitionVerificationReceipt,
        batch_id: str,
    ) -> None:
        sidecar = persisted.receipt
        if (
            binding.batch_id != batch_id
            or binding.transition_artifact_ref != receipt.transition_artifact_ref
            or binding.transition_content_hash != receipt.transition_content_hash
            or binding.requested_query_context_ref != receipt.requested_query_context_ref
            or binding.authority_purpose != receipt.authority_purpose
            or binding.decision_impact_denominator_ref != receipt.dependency_denominator_ref
            or binding.scientist_snapshot_ref != sidecar.scientist_snapshot_ref
            or binding.scientist_snapshot_content_hash != sidecar.scientist_snapshot_content_hash
            or binding.verifier_provenance_ref != receipt.verifier_provenance_ref
            or binding.reconciliation_receipt_ref != persisted.handle.reconciliation_receipt_ref
            or binding.reconciliation_receipt_content_hash
            != persisted.handle.reconciliation_receipt_content_hash
            or binding.reconciliation_rule_version != sidecar.reconciliation_rule_version
            or binding.canonicalization_profile != sidecar.canonicalization_profile
        ):
            raise ValueError("epoch_denominator_reconciliation_admission_conflict")
        cls._require_reconciliation_matches_verification(
            persisted=persisted,
            receipt=receipt,
            mismatch_code="epoch_denominator_reconciliation_admission_conflict",
        )

    @staticmethod
    def _epoch_pending_from_verification(
        *,
        batch_id: str,
        receipt: EpochTransitionVerificationReceipt,
    ) -> EpochValidityPendingBatch:
        return EpochValidityPendingBatch(
            batch_id=batch_id,
            transition_artifact_ref=receipt.transition_artifact_ref,
            transition_content_hash=receipt.transition_content_hash,
            requested_query_context_ref=receipt.requested_query_context_ref,
            verifier_provenance_ref=receipt.verifier_provenance_ref,
            dependency_denominator_ref=receipt.dependency_denominator_ref,
            adjudication_denominator_ref=receipt.adjudication_denominator_ref,
            targets=receipt.targets,
        )

    @_owner_transactional
    def admit_epoch_validity_batch(
        self,
        *,
        transition_artifact_ref: ArtifactRef,
        requested_query_context_ref: str,
    ) -> EpochValidityBatchReceipt:
        """Verify and apply one complete owner-indexed epoch transition batch."""

        verifier = self._epoch_transition_verifier
        receipt = verifier.verify(
            transition_artifact_ref=transition_artifact_ref,
            requested_query_context_ref=requested_query_context_ref,
            expected_authority_purpose="decision_validity_epoch_transition",
        )
        self._validate_epoch_transition_receipt(
            receipt=receipt,
            transition_artifact_ref=transition_artifact_ref,
            requested_query_context_ref=requested_query_context_ref,
        )
        batch_id = _epoch_batch_id(
            transition_artifact_ref=transition_artifact_ref,
            requested_query_context_ref=requested_query_context_ref,
        )
        with hold_action_commit(), self._state.epoch_batch_transaction():
            completed = self._load_completed_epoch_receipt(batch_id)
            pending = self._state.load_epoch_pending(batch_id)
            reconciliation_reader = self._epoch_denominator_reconciliation_reader
            if reconciliation_reader is None:
                if completed is not None:
                    self._require_completed_matches_verification(
                        completed=completed,
                        receipt=receipt,
                    )
                    if pending is not None:
                        self._require_pending_matches_verification(
                            pending=pending,
                            receipt=receipt,
                        )
                        self._state.clear_epoch_pending(batch_id)
                    return completed

                if pending is None:
                    active = self._state.list_epoch_pending()
                    if active:
                        raise ValueError("batch_pending")
                    expected_targets, expected_denominator = self._resolve_epoch_target_denominator(
                        dependency_keys=receipt.dependency_keys
                    )
                    observed_targets = {
                        (row.packet_ref, row.dependency_key, row.decision_lineage_key)
                        for row in receipt.targets
                    }
                    if observed_targets != expected_targets:
                        raise ValueError("target_denominator_mismatch")
                    if receipt.dependency_denominator_ref != expected_denominator:
                        raise ValueError("dependency_denominator_unresolved")
                    pending = EpochValidityPendingBatch(
                        batch_id=batch_id,
                        transition_artifact_ref=receipt.transition_artifact_ref,
                        transition_content_hash=receipt.transition_content_hash,
                        requested_query_context_ref=receipt.requested_query_context_ref,
                        verifier_provenance_ref=receipt.verifier_provenance_ref,
                        dependency_denominator_ref=receipt.dependency_denominator_ref,
                        adjudication_denominator_ref=receipt.adjudication_denominator_ref,
                        targets=receipt.targets,
                    )
                    # Phase one is the authoritative freeze and precedes every packet write.
                    self._state.save_epoch_pending(pending)
                else:
                    # Resume the exact frozen denominator; later owner-index changes do
                    # not rewrite a batch that was already admitted.
                    self._require_pending_matches_verification(
                        pending=pending,
                        receipt=receipt,
                    )
            else:
                binding = self._state.load_epoch_reconciliation_admission_binding(batch_id)
                if binding is not None:
                    if (
                        reconciliation_reader.verifier_provenance_ref
                        != binding.verifier_provenance_ref
                    ):
                        raise ValueError("epoch_denominator_reconciliation_admission_conflict")
                    persisted_reconciliation = reconciliation_reader.resolve_exact(
                        handle=binding.handle
                    )
                    self._require_binding_matches_reconciliation(
                        binding=binding,
                        persisted=persisted_reconciliation,
                        receipt=receipt,
                        batch_id=batch_id,
                    )
                    if completed is not None:
                        self._require_completed_matches_verification(
                            completed=completed,
                            receipt=receipt,
                        )
                        if pending is not None:
                            self._require_pending_matches_verification(
                                pending=pending,
                                receipt=receipt,
                            )
                            self._state.clear_epoch_pending(batch_id)
                        return completed
                    if pending is None:
                        pending = self._epoch_pending_from_verification(
                            batch_id=batch_id,
                            receipt=receipt,
                        )
                        self._state.save_epoch_pending(pending)
                    else:
                        self._require_pending_matches_verification(
                            pending=pending,
                            receipt=receipt,
                        )
                else:
                    if completed is not None or pending is not None:
                        raise ValueError("epoch_denominator_reconciliation_unavailable")
                    active = self._state.list_epoch_pending()
                    if active:
                        raise ValueError("batch_pending")
                    snapshot = self.persist_epoch_impact_snapshot(
                        dependency_keys=tuple(sorted(receipt.dependency_keys)),
                        requested_query_context_ref=requested_query_context_ref,
                    )
                    observed_targets = {
                        (row.packet_ref, row.dependency_key, row.decision_lineage_key)
                        for row in receipt.targets
                    }
                    snapshot_targets = {
                        (row.packet_ref, row.dependency_key, row.decision_lineage_key)
                        for row in snapshot.snapshot.targets
                    }
                    if observed_targets != snapshot_targets:
                        raise ValueError("target_denominator_mismatch")
                    if (
                        receipt.dependency_denominator_ref
                        != snapshot.snapshot.decision_impact_denominator_ref
                    ):
                        raise ValueError("dependency_denominator_unresolved")
                    persisted_reconciliation = reconciliation_reader.resolve_for_first_admission(
                        transition_artifact_ref=transition_artifact_ref,
                        transition_content_hash=receipt.transition_content_hash,
                        requested_query_context_ref=requested_query_context_ref,
                        authority_purpose="decision_validity_epoch_transition",
                        scientist_snapshot_handle=snapshot.handle,
                    )
                    self._require_reconciliation_matches_verification(
                        persisted=persisted_reconciliation,
                        receipt=receipt,
                        mismatch_code="epoch_denominator_reconciliation_unresolved",
                    )
                    sidecar = persisted_reconciliation.receipt
                    binding = EpochDenominatorReconciliationAdmissionBinding.build(
                        batch_id=batch_id,
                        transition_artifact_ref=receipt.transition_artifact_ref,
                        transition_content_hash=receipt.transition_content_hash,
                        requested_query_context_ref=receipt.requested_query_context_ref,
                        decision_impact_denominator_ref=receipt.dependency_denominator_ref,
                        scientist_snapshot_ref=sidecar.scientist_snapshot_ref,
                        scientist_snapshot_content_hash=(sidecar.scientist_snapshot_content_hash),
                        verifier_provenance_ref=receipt.verifier_provenance_ref,
                        reconciliation_receipt_ref=(
                            persisted_reconciliation.handle.reconciliation_receipt_ref
                        ),
                        reconciliation_receipt_content_hash=(
                            persisted_reconciliation.handle.reconciliation_receipt_content_hash
                        ),
                    )
                    self._state.save_epoch_reconciliation_admission_binding(binding)
                    pending = self._epoch_pending_from_verification(
                        batch_id=batch_id,
                        receipt=receipt,
                    )
                    self._state.save_epoch_pending(pending)

            applied = list(pending.applied_packet_refs)
            targets_by_packet: dict[str, list[EpochValidityBatchTarget]] = {}
            for target in pending.targets:
                targets_by_packet.setdefault(target.packet_ref, []).append(target)
            for packet_ref, packet_targets in targets_by_packet.items():
                if packet_ref in applied:
                    continue
                statuses = [row.status for row in packet_targets]
                status = statuses[0]
                for candidate_status in statuses[1:]:
                    status = _max_status(status, candidate_status)
                reasons = _dedupe_strings([row.reason for row in packet_targets])
                reason = (
                    reasons[0] if len(reasons) == 1 else "epoch_batch_targets:" + "|".join(reasons)
                )
                event = DecisionDependencyEvent(
                    event_id=(f"{batch_id}:{_DecisionValidityStateStore.make_key(packet_ref)}"),
                    dedupe_key=(f"{batch_id}:{_DecisionValidityStateStore.make_key(packet_ref)}"),
                    trigger_type=DecisionTriggerType.HISTORICAL_SEMANTIC_REVISION,
                    status=status,
                    reason=reason,
                    dependency_keys=[row.dependency_key for row in packet_targets],
                    source_ref=str(receipt.transition_artifact_ref.artifact_id),
                    payload={
                        "epoch_batch_id": batch_id,
                        "requested_query_context_ref": requested_query_context_ref,
                        "dependency_denominator_ref": receipt.dependency_denominator_ref,
                        "adjudication_denominator_ref": receipt.adjudication_denominator_ref,
                        "target_dispositions": [
                            row.model_dump(mode="json") for row in packet_targets
                        ],
                    },
                )
                self._apply_event_to_packet(packet_ref=packet_ref, event=event)
                applied.append(packet_ref)
                pending = pending.model_copy(update={"applied_packet_refs": tuple(applied)})
                self._state.save_epoch_pending(pending)

            affected_packet_refs = tuple(dict.fromkeys(row.packet_ref for row in pending.targets))
            completion = EpochValidityBatchCompletionStatement(
                batch_id=batch_id,
                transition_artifact_ref=receipt.transition_artifact_ref,
                transition_content_hash=receipt.transition_content_hash,
                requested_query_context_ref=receipt.requested_query_context_ref,
                dependency_denominator_ref=receipt.dependency_denominator_ref,
                adjudication_denominator_ref=receipt.adjudication_denominator_ref,
                verifier_provenance_ref=receipt.verifier_provenance_ref,
                affected_packet_refs=affected_packet_refs,
                targets=pending.targets,
                predicate_class="independently_reconciled",
            )
            completion_ref = self._store.put_json(
                completion.model_dump(mode="json"),
                ArtifactWriteOptions(
                    kind="scientist.decision_validity_epoch_batch_completion",
                    media_type="application/json",
                    schema=SchemaInfo(
                        name=("polisyos.decision-validity.epoch-batch-completion.v1"),
                        version="1.0",
                    ),
                    inputs=[
                        InputRef(
                            artifact_id=transition_artifact_ref.artifact_id,
                            role="epoch_transition",
                        )
                    ],
                ),
            )
            result = EpochValidityBatchReceipt(
                batch_id=batch_id,
                transition_artifact_ref=receipt.transition_artifact_ref,
                transition_content_hash=receipt.transition_content_hash,
                requested_query_context_ref=receipt.requested_query_context_ref,
                dependency_denominator_ref=receipt.dependency_denominator_ref,
                adjudication_denominator_ref=receipt.adjudication_denominator_ref,
                verifier_provenance_ref=receipt.verifier_provenance_ref,
                completion_receipt_ref=completion_ref,
                affected_packet_refs=affected_packet_refs,
                targets=pending.targets,
            )
            result_ref = self._store.put_json(
                result.model_dump(mode="json"),
                ArtifactWriteOptions(
                    kind="scientist.decision_validity_epoch_batch_receipt",
                    media_type="application/json",
                    schema=SchemaInfo(
                        name="polisyos.decision-validity.epoch-batch-receipt.v1",
                        version="1.0",
                    ),
                    inputs=[
                        InputRef(
                            artifact_id=transition_artifact_ref.artifact_id,
                            role="epoch_transition",
                        ),
                        InputRef(
                            artifact_id=completion_ref.artifact_id,
                            role="completion_statement",
                        ),
                    ],
                ),
            )
            result_raw = self._store.get_bytes(result_ref)
            result_hash = "sha256:" + hashlib.sha256(result_raw).hexdigest()
            self._state.save_epoch_receipt(
                result,
                receipt_artifact_ref=result_ref,
                receipt_content_hash=result_hash,
            )
            self._state.clear_epoch_pending(batch_id)
            return result

    @staticmethod
    def _require_pending_matches_verification(
        *,
        pending: EpochValidityPendingBatch,
        receipt: EpochTransitionVerificationReceipt,
    ) -> None:
        expected = (
            receipt.transition_artifact_ref,
            receipt.transition_content_hash,
            receipt.requested_query_context_ref,
            receipt.verifier_provenance_ref,
            receipt.dependency_denominator_ref,
            receipt.adjudication_denominator_ref,
            receipt.targets,
        )
        observed = (
            pending.transition_artifact_ref,
            pending.transition_content_hash,
            pending.requested_query_context_ref,
            pending.verifier_provenance_ref,
            pending.dependency_denominator_ref,
            pending.adjudication_denominator_ref,
            pending.targets,
        )
        if observed != expected:
            raise ValueError("epoch_pending_verification_binding_mismatch")

    @staticmethod
    def _require_completed_matches_verification(
        *,
        completed: EpochValidityBatchReceipt,
        receipt: EpochTransitionVerificationReceipt,
    ) -> None:
        expected_packets = tuple(dict.fromkeys(row.packet_ref for row in receipt.targets))
        if (
            completed.transition_artifact_ref != receipt.transition_artifact_ref
            or completed.transition_content_hash != receipt.transition_content_hash
            or completed.requested_query_context_ref != receipt.requested_query_context_ref
            or completed.dependency_denominator_ref != receipt.dependency_denominator_ref
            or completed.adjudication_denominator_ref != receipt.adjudication_denominator_ref
            or completed.verifier_provenance_ref != receipt.verifier_provenance_ref
            or completed.affected_packet_refs != expected_packets
            or completed.targets != receipt.targets
        ):
            raise ValueError("epoch_completed_verification_binding_mismatch")

    def _load_completed_epoch_receipt(self, batch_id: str) -> EpochValidityBatchReceipt | None:
        evidence = self._state.load_epoch_receipt_evidence(batch_id)
        if evidence is None:
            return None
        try:
            report = self._store.verify(evidence.receipt_artifact_ref)
            raw = self._store.get_bytes(evidence.receipt_artifact_ref)
            parsed = EpochValidityBatchReceipt.model_validate(
                read_core_json_artifact(
                    self._store,
                    evidence.receipt_artifact_ref,
                    raw_payload_bytes=raw,
                ).value
            )
            completion_report = self._store.verify(parsed.completion_receipt_ref)
            completion_raw = self._store.get_bytes(parsed.completion_receipt_ref)
            completion = EpochValidityBatchCompletionStatement.model_validate(
                read_core_json_artifact(
                    self._store,
                    parsed.completion_receipt_ref,
                    raw_payload_bytes=completion_raw,
                ).value
            )
            transition_report = self._store.verify(parsed.transition_artifact_ref)
            transition_raw = self._store.get_bytes(parsed.transition_artifact_ref)
        except _DECISION_VALIDITY_ARTIFACT_LOAD_ERRORS as exc:
            raise RuntimeError("decision_validity_epoch_receipt_unresolved") from exc
        observed_hash = "sha256:" + hashlib.sha256(raw).hexdigest()
        observed_transition_hash = "sha256:" + hashlib.sha256(transition_raw).hexdigest()
        if (
            not report.ok
            or not completion_report.ok
            or not transition_report.ok
            or observed_hash != evidence.receipt_content_hash
            or observed_transition_hash != parsed.transition_content_hash
            or parsed != evidence.receipt
            or completion.batch_id != parsed.batch_id
            or completion.transition_artifact_ref != parsed.transition_artifact_ref
            or completion.transition_content_hash != parsed.transition_content_hash
            or completion.requested_query_context_ref != parsed.requested_query_context_ref
            or completion.dependency_denominator_ref != parsed.dependency_denominator_ref
            or completion.adjudication_denominator_ref != parsed.adjudication_denominator_ref
            or completion.verifier_provenance_ref != parsed.verifier_provenance_ref
            or completion.affected_packet_refs != parsed.affected_packet_refs
            or completion.targets != parsed.targets
        ):
            raise RuntimeError("decision_validity_epoch_receipt_unresolved")
        return parsed

    @_owner_transactional
    def resolve_completed_epoch_batch_evidence(
        self,
        *,
        batch_receipt_ref: ArtifactRef,
    ) -> PersistedEpochValidityBatchEvidence:
        """Resolve exact completed bytes by ref under the current owner index."""

        for evidence in self._enumerate_completed_epoch_batch_evidence_locked():
            if evidence.batch_receipt_ref == batch_receipt_ref:
                return evidence
        raise ValueError("decision_validity_epoch_receipt_unresolved")

    def resolve_completed_epoch_batch_evidence_by_id(
        self,
        *,
        batch_id: str,
    ) -> PersistedEpochValidityBatchEvidence:
        """Resolve the exact artifact handle produced for one admitted batch."""

        state = self._state.load_epoch_receipt_evidence(batch_id)
        if state is None:
            raise ValueError("decision_validity_epoch_receipt_unresolved")
        return self.resolve_completed_epoch_batch_evidence(
            batch_receipt_ref=state.receipt_artifact_ref
        )

    @_owner_transactional
    def enumerate_completed_epoch_batch_evidence(
        self,
    ) -> tuple[PersistedEpochValidityBatchEvidence, ...]:
        """Walk the complete owner receipt index under its transaction lock."""

        return self._enumerate_completed_epoch_batch_evidence_locked()

    def _enumerate_completed_epoch_batch_evidence_locked(
        self,
    ) -> tuple[PersistedEpochValidityBatchEvidence, ...]:
        """Read the denominator while the caller already holds the owner lock."""

        return self._enumerate_epoch_owner_snapshot_locked().completed

    def _enumerate_epoch_owner_snapshot_locked(self) -> EpochValidityOwnerSnapshot:
        """Read both epoch phases from one owner-locked index snapshot."""

        if self._epoch_index_resource_profile is not None:
            return self._scan_epoch_owner_index_locked()

        evidence: list[PersistedEpochValidityBatchEvidence] = []
        for item in sorted(self._state._epoch_receipts.glob("*.json")):
            state = self._state._load_model_strict(
                item,
                _PersistedEpochBatchReceiptState,
            )
            if state is None:
                raise ValueError("decision_validity_epoch_receipt_index_unresolved")
            parsed = self._load_completed_epoch_receipt(state.receipt.batch_id)
            if parsed is None or parsed != state.receipt:
                raise ValueError("decision_validity_epoch_receipt_index_unresolved")
            raw = self._store.get_bytes(state.receipt_artifact_ref)
            evidence.append(
                PersistedEpochValidityBatchEvidence(
                    batch_receipt_ref=state.receipt_artifact_ref,
                    batch_receipt_content_hash=state.receipt_content_hash,
                    receipt_bytes=raw,
                    receipt=parsed,
                )
            )
        return EpochValidityOwnerSnapshot(
            completed=tuple(evidence),
            pending=self._state.list_epoch_pending(),
        )

    def _scan_epoch_owner_index_locked(self) -> EpochValidityOwnerSnapshot:
        """Use the bounded scanner under the canonical owner transaction lock."""

        profile = self._epoch_index_resource_profile
        scratch_directory = self._epoch_index_scratch_directory
        if profile is None or scratch_directory is None:
            raise ValueError("decision_validity_epoch_index_owner_not_established")

        from polisyos.scientist.validation._epoch_index_scan import (
            EpochIndexOwnerToken,
            EpochIndexRecordBytes,
            EpochIndexScanRequest,
            scan_epoch_owner_index,
        )

        completed: list[PersistedEpochValidityBatchEvidence] = []
        pending: list[EpochValidityPendingBatch] = []
        owner_identity = os.path.abspath(self._state._base)

        def capture_owner_token() -> EpochIndexOwnerToken:
            # This method is called only inside owner_transaction. The count is
            # a generation hint, not an authority receipt; the scanner separately
            # checks every member name and byte in both epoch indexes.
            return EpochIndexOwnerToken(
                owner_identity=owner_identity,
                generation=str(self.state_generation()),
            )

        def process_record(record: EpochIndexRecordBytes) -> None:
            try:
                payload = json.loads(record.raw_bytes)
                if record.phase == "pending":
                    batch = EpochValidityPendingBatch.model_validate(payload)
                    if self._state.make_key(batch.batch_id) + ".json" != record.name:
                        raise ValueError("decision_validity_epoch_pending_address_mismatch")
                    pending.append(batch)
                    return

                state = _PersistedEpochBatchReceiptState.model_validate(payload)
                if self._state.make_key(state.receipt.batch_id) + ".json" != record.name:
                    raise ValueError("decision_validity_epoch_receipt_address_mismatch")
                parsed = self._load_completed_epoch_receipt(state.receipt.batch_id)
                if parsed is None or parsed != state.receipt:
                    raise ValueError("decision_validity_epoch_receipt_index_unresolved")
                raw = self._store.get_bytes(state.receipt_artifact_ref)
                completed.append(
                    PersistedEpochValidityBatchEvidence(
                        batch_receipt_ref=state.receipt_artifact_ref,
                        batch_receipt_content_hash=state.receipt_content_hash,
                        receipt_bytes=raw,
                        receipt=parsed,
                    )
                )
            except _DECISION_VALIDITY_JSON_LOAD_ERRORS + _DECISION_VALIDITY_MODEL_ERRORS as error:
                raise ValueError("decision_validity_epoch_index_record_unresolved") from error

        request = EpochIndexScanRequest(
            owner_root=self._state._base,
            scratch_directory=scratch_directory,
            scratch_slot_id=(
                "decision-validity-epoch-"
                + hashlib.sha256(owner_identity.encode("utf-8")).hexdigest()
            ),
            scratch_max_bytes=self._epoch_index_scratch_max_bytes,
            resource_profile=profile,
            max_record_bytes=profile.max_manifest_bytes,
            capture_owner_token=capture_owner_token,
            process_record=process_record,
        )
        if type(self._store) is FileSystemCAS:
            scan_epoch_owner_index(
                owner_root=request.owner_root,
                scratch_owner=self._store,
                scratch_directory=request.scratch_directory,
                scratch_slot_id=request.scratch_slot_id,
                scratch_max_bytes=request.scratch_max_bytes,
                resource_profile=request.resource_profile,
                max_record_bytes=request.max_record_bytes,
                capture_owner_token=request.capture_owner_token,
                process_record=request.process_record,
                stop_probe=request.stop_probe,
            )
        else:
            guarded_scan = getattr(self._store, "scan_epoch_owner_index", None)
            if (
                type(self._store).__name__ != "GuardedDependencyProxy"
                or type(self._store).__module__ != "polisyos.runtime.http.resilience"
                or "scan_epoch_owner_index" in vars(self._store)
                or not callable(vars(type(self._store)).get("scan_epoch_owner_index"))
                or not callable(guarded_scan)
            ):
                raise ValueError("decision_validity_epoch_index_owner_not_established")
            guarded_scan(request)
        return EpochValidityOwnerSnapshot(completed=tuple(completed), pending=tuple(pending))

    @contextmanager
    def hold_completed_epoch_snapshot(
        self,
    ) -> Iterator[EpochValidityOwnerSnapshot]:
        """Pin both durable batch phases without waiting under a Claim lock."""

        with self._state.owner_transaction(blocking=False):
            yield self._enumerate_epoch_owner_snapshot_locked()

    def _validate_epoch_transition_receipt(
        self,
        *,
        receipt: EpochTransitionVerificationReceipt,
        transition_artifact_ref: ArtifactRef,
        requested_query_context_ref: str,
    ) -> None:
        if receipt.predicate_class != "independently_reconciled":
            raise ValueError("verifier_provenance_untrusted")
        expected_provenance = getattr(
            self._epoch_transition_verifier,
            "verifier_provenance_ref",
            None,
        )
        if expected_provenance is None or receipt.verifier_provenance_ref != expected_provenance:
            raise ValueError("verifier_provenance_untrusted")
        try:
            self._store.get_bytes(expected_provenance)
            provenance_report = self._store.verify(expected_provenance)
            provenance_manifest = self._store.get_manifest(expected_provenance)
        except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
            raise ValueError("verifier_provenance_untrusted") from exc
        if (
            not provenance_report.ok
            or expected_provenance.kind != "chronology.epoch_transition_verifier"
            or provenance_manifest.kind != "chronology.epoch_transition_verifier"
        ):
            raise ValueError("verifier_provenance_untrusted")
        if receipt.transition_artifact_ref != transition_artifact_ref:
            raise ValueError("ref_unresolved")
        if receipt.requested_query_context_ref != requested_query_context_ref:
            raise ValueError("query_context_mismatch")
        if receipt.authority_purpose != "decision_validity_epoch_transition":
            raise ValueError("authority_purpose_mismatch")
        try:
            raw = self._store.get_bytes(transition_artifact_ref)
            report = self._store.verify(transition_artifact_ref)
        except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
            raise ValueError("ref_unresolved") from exc
        observed_hash = "sha256:" + hashlib.sha256(raw).hexdigest()
        if not report.ok or receipt.transition_content_hash != observed_hash:
            raise ValueError("content_hash_mismatch")

    def _resolve_epoch_impact_projection(
        self,
        *,
        dependency_keys: tuple[str, ...],
    ) -> _EpochImpactProjection:
        """Walk the nullable owner projection once without strengthening legacy behavior."""

        rows: list[dict[str, object]] = []
        targets: set[tuple[str, str, str]] = set()
        for key in sorted(dependency_keys):
            owner = self._state.load_dependency(key)
            if owner is None or owner.dependency_kind != DecisionDependencyKind.SEMANTIC_EPOCH:
                raise ValueError("dependency_denominator_unresolved")
            rows.append(
                {
                    "dependency_key": owner.dependency_key,
                    "dependency_kind": owner.dependency_kind.value,
                    "artifact_id": owner.artifact_id,
                    "packet_refs": sorted(owner.packet_refs),
                    "lineage_keys": sorted(owner.lineage_keys),
                }
            )
            for packet_ref in owner.packet_refs:
                packet = self._state.load_packet(packet_ref)
                if packet is None:
                    raise ValueError("dependency_denominator_unresolved")
                targets.add((packet_ref, key, packet.decision_lineage_key))
        raw = json.dumps(rows, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return _EpochImpactProjection(
            owner_rows=tuple(rows),
            targets=tuple(sorted(targets, key=lambda row: (row[1], row[0], row[2]))),
            decision_impact_denominator_ref="sha256:" + hashlib.sha256(raw).hexdigest(),
        )

    def _resolve_epoch_target_denominator(
        self,
        *,
        dependency_keys: tuple[str, ...],
    ) -> tuple[set[tuple[str, str, str]], str]:
        projection = self._resolve_epoch_impact_projection(dependency_keys=dependency_keys)
        return set(projection.targets), projection.decision_impact_denominator_ref

    @_owner_transactional
    def resolve_epoch_admitted_impact_snapshot(
        self,
        *,
        transition_artifact_ref: ArtifactRef,
        requested_query_context_ref: str,
    ) -> PersistedDecisionValidityEpochImpactSnapshot | None:
        """Read the frozen first-admission basis before verifying a replay.

        A completed or pending strict batch without its owner binding is corrupt
        admission evidence, not an invitation to rescan the live dependency set.
        """

        batch_id = _epoch_batch_id(
            transition_artifact_ref=transition_artifact_ref,
            requested_query_context_ref=requested_query_context_ref,
        )
        binding = self._state.load_epoch_reconciliation_admission_binding(batch_id)
        if binding is None:
            if (
                self._state.load_epoch_pending(batch_id) is not None
                or self._state.load_epoch_receipt(batch_id) is not None
            ):
                raise ValueError("epoch_denominator_reconciliation_unavailable")
            return None
        if (
            binding.transition_artifact_ref != transition_artifact_ref
            or binding.requested_query_context_ref != requested_query_context_ref
        ):
            raise ValueError("epoch_denominator_reconciliation_admission_conflict")
        return self.resolve_epoch_impact_snapshot(
            handle=DecisionValidityEpochImpactSnapshotHandle(
                snapshot_ref=binding.scientist_snapshot_ref,
                snapshot_content_hash=binding.scientist_snapshot_content_hash,
            )
        )

    @_owner_transactional
    def persist_epoch_impact_snapshot_for_targets(
        self,
        *,
        target_refs: tuple[ArtifactRef, ...],
        requested_query_context_ref: str,
    ) -> PersistedDecisionValidityEpochImpactSnapshot:
        """Freeze all owner dependencies of exact Runtime targets.

        The caller selects artifacts, never dependency keys. Both complete local
        owner indexes are read under the registration lock and reconciled before
        selection; an unreadable or missing member cannot become zero impact.
        """

        target_ids: set[str] = set()
        try:
            for ref in target_refs:
                raw = self._store.get_bytes(ref)
                manifest = self._store.get_manifest(ref)
                if (
                    not self._store.verify(ref).ok
                    or manifest.artifact_id != ref.artifact_id
                    or manifest.kind != ref.kind
                    or manifest.media_type != ref.media_type
                    or "sha256:" + hashlib.sha256(raw).hexdigest() != str(ref.artifact_id)
                ):
                    raise ValueError("target profile mismatch")
                target_ids.add(str(ref.artifact_id))
        except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
            raise ValueError("dependency_denominator_unresolved") from exc

        try:
            owner_scope = self._state.artifact_owner_scope()
            owners: dict[str, _DecisionDependencyIndex] = {}
            scopes = (None,) if owner_scope is None else (None, owner_scope)
            dependency_keys: set[str] = set()
            for scope in scopes:
                root = self._state._owner_index(self._state._dependencies, scope)
                for path in sorted(root.glob("*.json")):
                    owner = self._state._load_model_strict(path, _DecisionDependencyIndex)
                    if owner is None or path != self._state._dependency_path(
                        owner.dependency_key, scope
                    ):
                        raise ValueError("dependency index address mismatch")
                    dependency_keys.add(owner.dependency_key)
            for key in sorted(dependency_keys):
                owner = self._state.load_dependency(key)
                if owner is not None:
                    owners[key] = owner
            packets: dict[str, _DecisionPacketState] = {}
            for path in sorted(self._state._packets.glob("*.json")):
                packet = self._state._load_model_strict(path, _DecisionPacketState)
                if (
                    packet is None
                    or path != self._state._packet_path(packet.packet_ref)
                    or packet.packet_ref in packets
                ):
                    raise ValueError("packet index address mismatch")
                if packet.owner is not None and packet.owner.scope != owner_scope:
                    continue
                if (
                    packet.owner is None
                    and owner_scope is not None
                    and not self._state.legacy_packet_owned(packet.packet_ref)
                ):
                    continue
                packets[packet.packet_ref] = packet
            # Reconcile every member of this owner's inventory before selecting
            # targets. An unreadable member of that scope makes the inventory incomplete.
            for packet in packets.values():
                packet_id = ArtifactID.model_validate(packet.packet_ref)
                selection = packet.owner.selected_packet_ref if packet.owner else packet_id
                packet_raw = self._store.get_bytes(selection)
                packet_manifest = self._store.get_manifest(selection)
                if (
                    not self._store.verify(selection).ok
                    or packet_manifest.artifact_id != packet_id
                    or packet_manifest.kind != "scientist.decision_packet"
                    or packet_manifest.media_type != "application/json"
                    or "sha256:" + hashlib.sha256(packet_raw).hexdigest() != str(packet_id)
                ):
                    raise ValueError("packet artifact profile mismatch")
            expected_packets: dict[str, set[str]] = {key: set() for key in owners}
            expected_lineages: dict[str, set[str]] = {key: set() for key in owners}
            for packet in packets.values():
                for key in packet.dependency_keys:
                    if key not in owners:
                        raise ValueError("packet dependency index missing")
                    expected_packets[key].add(packet.packet_ref)
                    expected_lineages[key].add(packet.decision_lineage_key)
            for key, owner in owners.items():
                if (
                    set(owner.packet_refs) != expected_packets[key]
                    or set(owner.lineage_keys) != expected_lineages[key]
                    or len(owner.packet_refs) != len(set(owner.packet_refs))
                    or len(owner.lineage_keys) != len(set(owner.lineage_keys))
                ):
                    raise ValueError("owner indexes do not reconcile")
        except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
            raise RuntimeError("decision_validity_owner_state_corrupt") from exc
        return self.persist_epoch_impact_snapshot(
            dependency_keys=tuple(
                sorted(
                    key
                    for key, owner in owners.items()
                    if owner.dependency_kind == DecisionDependencyKind.SEMANTIC_EPOCH
                    and owner.artifact_id in target_ids
                )
            ),
            requested_query_context_ref=requested_query_context_ref,
        )

    @_owner_transactional
    def persist_epoch_impact_snapshot(
        self,
        *,
        dependency_keys: tuple[str, ...],
        requested_query_context_ref: str,
    ) -> PersistedDecisionValidityEpochImpactSnapshot:
        """Persist the exact strict Scientist projection for a reconciliation candidate."""

        projection = self._resolve_epoch_impact_projection(dependency_keys=dependency_keys)
        strict_rows: list[DecisionValidityEpochImpactOwnerRow] = []
        try:
            for row in projection.owner_rows:
                artifact_id = row["artifact_id"]
                if not isinstance(artifact_id, str):
                    raise ValueError("owner artifact id is null")
                ArtifactID.model_validate(artifact_id)
                strict_rows.append(DecisionValidityEpochImpactOwnerRow.model_validate(row))
        except (TypeError, ValueError, ValidationError) as exc:
            raise ValueError("epoch_impact_snapshot_artifact_id_unresolved") from exc
        snapshot = DecisionValidityEpochImpactSnapshot.build(
            requested_query_context_ref=requested_query_context_ref,
            requested_dependency_keys=dependency_keys,
            owner_rows=tuple(strict_rows),
            targets=tuple(
                DecisionValidityEpochImpactTarget(
                    packet_ref=packet_ref,
                    dependency_key=dependency_key,
                    decision_lineage_key=lineage_key,
                )
                for packet_ref, dependency_key, lineage_key in projection.targets
            ),
        )
        if snapshot.decision_impact_denominator_ref != projection.decision_impact_denominator_ref:
            raise RuntimeError("decision_validity_epoch_impact_snapshot_unresolved")
        snapshot_bytes = to_canonical_bytes(
            snapshot.model_dump(mode="json"),
            _EPOCH_IMPACT_SNAPSHOT_CANON,
        )
        snapshot_ref = self._store.put_bytes(
            snapshot_bytes,
            ArtifactWriteOptions(
                kind=_EPOCH_IMPACT_SNAPSHOT_KIND,
                media_type=_EPOCH_IMPACT_SNAPSHOT_MEDIA_TYPE,
                schema=SchemaInfo(name=_EPOCH_IMPACT_SNAPSHOT_SCHEMA, version="1.0"),
                canon=CanonInfo.from_spec(_EPOCH_IMPACT_SNAPSHOT_CANON),
            ),
        )
        return self.resolve_epoch_impact_snapshot(
            handle=DecisionValidityEpochImpactSnapshotHandle(
                snapshot_ref=snapshot_ref,
                snapshot_content_hash=snapshot.snapshot_content_hash,
            )
        )

    def resolve_epoch_impact_snapshot(
        self,
        *,
        handle: DecisionValidityEpochImpactSnapshotHandle,
    ) -> PersistedDecisionValidityEpochImpactSnapshot:
        """Resolve one snapshot with exact CAS, manifest, canonical-byte, and model checks."""

        try:
            snapshot_ref = handle.snapshot_ref
            if (
                snapshot_ref.kind != _EPOCH_IMPACT_SNAPSHOT_KIND
                or snapshot_ref.media_type != _EPOCH_IMPACT_SNAPSHOT_MEDIA_TYPE
            ):
                raise ValueError("snapshot ref profile mismatch")
            report = self._store.verify(snapshot_ref)
            manifest = self._store.get_manifest(snapshot_ref)
            snapshot_bytes = self._store.get_bytes(snapshot_ref)
            if (
                not report.ok
                or str(manifest.artifact_id) != str(snapshot_ref.artifact_id)
                or manifest.kind != _EPOCH_IMPACT_SNAPSHOT_KIND
                or manifest.media_type != _EPOCH_IMPACT_SNAPSHOT_MEDIA_TYPE
                or manifest.artifact_schema
                != SchemaInfo(name=_EPOCH_IMPACT_SNAPSHOT_SCHEMA, version="1.0")
                or manifest.canon != CanonInfo.from_spec(_EPOCH_IMPACT_SNAPSHOT_CANON)
                or "sha256:" + hashlib.sha256(snapshot_bytes).hexdigest()
                != str(snapshot_ref.artifact_id)
            ):
                raise ValueError("snapshot manifest mismatch")
            snapshot = DecisionValidityEpochImpactSnapshot.model_validate(
                read_core_json_artifact(
                    self._store,
                    snapshot_ref,
                    raw_payload_bytes=snapshot_bytes,
                ).value
            )
            if (
                to_canonical_bytes(
                    snapshot.model_dump(mode="json"),
                    _EPOCH_IMPACT_SNAPSHOT_CANON,
                )
                != snapshot_bytes
                or handle.snapshot_content_hash != snapshot.snapshot_content_hash
            ):
                raise ValueError("snapshot bytes mismatch")
            return PersistedDecisionValidityEpochImpactSnapshot(
                handle=handle,
                snapshot_bytes=snapshot_bytes,
                snapshot=snapshot,
            )
        except KeyError as exc:
            raise RuntimeError("decision_validity_epoch_impact_snapshot_unresolved") from exc
        except _DECISION_VALIDITY_ARTIFACT_LOAD_ERRORS as exc:
            raise RuntimeError("decision_validity_epoch_impact_snapshot_unresolved") from exc

    @_owner_transactional
    def register_decision_packet(
        self,
        *,
        packet_ref: str,
        envelope: DecisionValidityEnvelope,
        baseline: DecisionValidityEvaluation,
        monitoring_contract_ref: str | None = None,
        selected_packet_ref: ArtifactRef | None = None,
        expected_head_packet_ref: ArtifactRef | None = None,
    ) -> DecisionValidityEvaluation:
        """Register a packet under its computed lineage and optional exact head fence.

        Raises:
            ValueError: A supplied selected identity or expected head is unavailable.
        """
        if selected_packet_ref is not None and (
            str(selected_packet_ref.artifact_id) != packet_ref
            or selected_packet_ref.kind != "scientist.decision_packet"
            or selected_packet_ref.media_type != "application/json"
            or selected_packet_ref.manifest_profile_sha256 is None
        ):
            raise ValueError("decision_validity_selected_packet_ref_invalid")
        packet_owner = None
        owner_scope = (
            self._state.artifact_owner_scope() if selected_packet_ref is not None else None
        )
        if owner_scope is not None and selected_packet_ref is not None:
            if not self._store.verify(selected_packet_ref).ok:
                raise ValueError("decision_validity_selected_packet_unavailable")
            packet_owner = _DecisionPacketOwner(
                scope=owner_scope, selected_packet_ref=selected_packet_ref
            )
        previous = self._state.load_packet(packet_ref)
        if previous is not None and previous.owner != packet_owner:
            raise ValueError("decision_validity_packet_owner_not_established")

        dependency_keys = envelope.dependency_keys()
        head = self._state.load_lineage(envelope.decision_lineage_key, owner_scope=owner_scope)
        if owner_scope is not None and head is not None:
            predecessor = self._state.load_packet(head.head_packet_ref)
            if (
                predecessor is None
                or predecessor.decision_lineage_key != envelope.decision_lineage_key
                or predecessor.owner is None
                or predecessor.owner.scope != owner_scope
                or predecessor.owner.selected_packet_ref != head.selected_head_packet_ref
            ):
                raise ValueError("decision_validity_lineage_head_owner_not_established")
        custody = self._read_registration_assignment(
            envelope, selected_packet_ref=selected_packet_ref, owner_scope=owner_scope
        )
        if custody is not None:
            if (
                head is not None
                and head.head_packet_ref == packet_ref
                and head.custody_revision == custody.revision
                and head.custody_effective_at == custody.effective_at
            ):
                return self.read_current_projection(packet_ref)
            if head is None:
                if custody.revision != 1:
                    raise ValueError("decision_validity_expected_head_not_established")
            elif (
                head.custody_revision is None
                or head.custody_effective_at is None
                or custody.revision != head.custody_revision + 1
                or custody.effective_at < head.custody_effective_at
            ):
                raise ValueError("local_decision_custody_revision_mismatch")
            if (
                expected_head_packet_ref is not None
                and expected_head_packet_ref != custody.predecessor_packet_ref
            ):
                raise ValueError("local_decision_custody_predecessor_mismatch")
            expected_head_packet_ref = custody.predecessor_packet_ref
        elif head is not None and head.custody_revision is not None:
            raise ValueError("local_decision_custody_assignment_required")
        if expected_head_packet_ref is not None:
            if head is None or head.selected_head_packet_ref is None or selected_packet_ref is None:
                raise ValueError("decision_validity_expected_head_not_established")
            if str(
                expected_head_packet_ref.artifact_id
            ) != head.head_packet_ref or artifact_ref_identity_key(
                expected_head_packet_ref
            ) != artifact_ref_identity_key(head.selected_head_packet_ref):
                raise ValueError("decision_validity_expected_head_not_current")
            if (
                not self._store.verify(expected_head_packet_ref).ok
                or not self._store.verify(selected_packet_ref).ok
            ):
                raise ValueError("decision_validity_selected_packet_unavailable")
        if selected_packet_ref is None and head is not None and head.head_packet_ref == packet_ref:
            selected_packet_ref = head.selected_head_packet_ref
        supersedes_ref = head.head_packet_ref if head is not None else None

        evaluation = baseline.model_copy(
            update={
                "decision_packet_ref": packet_ref,
                "decision_lineage_key": envelope.decision_lineage_key,
                "dependency_keys": dependency_keys,
                "evaluated_at": utc_now(),
                "supersedes_decision_ref": supersedes_ref,
                "superseded_by_ref": None,
            }
        )
        inherited = self._snapshot_invalidations(dependency_keys, selected_packet_ref)
        if inherited and previous is not None:
            # Never replay an active baseline over a restriction or a supersession.
            return self._record_late_invalidations(packet_ref, previous, inherited)
        sticky = _dedupe_trigger_records(
            [trigger for event in inherited for trigger in _trigger_records_from_event(event)]
        )
        if inherited:
            evaluation = _restrict_snapshot_evaluation(evaluation, sticky).model_copy(
                update={"supersedes_decision_ref": None}
            )
        self._persist_evaluation(
            packet_ref=packet_ref,
            evaluation=evaluation,
            sticky_triggers=sticky,
            registration_events=tuple(inherited),
            monitoring_contract_ref=monitoring_contract_ref,
            packet_owner=packet_owner,
        )
        self._register_dependencies(
            packet_ref=packet_ref,
            decision_lineage_key=envelope.decision_lineage_key,
            owner_scope=owner_scope,
            dependencies=tuple(
                dependency
                for section in (
                    envelope.normative_basis,
                    envelope.data_basis,
                    envelope.knowledge_basis,
                    envelope.transportability_basis,
                )
                for dependency in section.dependencies
            ),
        )
        if inherited:
            # A late result remains readable, but cannot replace a newer head.
            return evaluation
        packet_state = self._state.load_packet(packet_ref)
        if supersedes_ref and supersedes_ref != packet_ref and custody is not None:
            assignment_ref = envelope.custody_assignment_ref
            assert assignment_ref is not None
            assert selected_packet_ref is not None
            assert custody.predecessor_packet_ref is not None
            event_key = f"local_decision_custody:{assignment_ref.artifact_id}"
            self._mark_superseded(
                packet_ref=supersedes_ref,
                superseded_by_ref=packet_ref,
                lineage_key=envelope.decision_lineage_key,
                custody_event=DecisionDependencyEvent(
                    event_id=event_key,
                    dedupe_key=event_key,
                    occurred_at=custody.effective_at,
                    trigger_type=DecisionTriggerType.SUPERSEDED,
                    status=DecisionValidityStatus.SUPERSEDED,
                    reason=custody.reason,
                    source_ref=str(assignment_ref.artifact_id),
                    payload={
                        "assignment_ref": assignment_ref.model_dump(mode="json"),
                        "authority_purpose": custody.authority_purpose,
                        "issued_at": custody.issued_at.isoformat(),
                        "rule_version": custody.rule_version,
                        "revision": custody.revision,
                        "superseded_by_ref": packet_ref,
                        "predecessor_packet_ref": custody.predecessor_packet_ref.model_dump(
                            mode="json"
                        ),
                        "successor_packet_ref": selected_packet_ref.model_dump(mode="json"),
                    },
                ),
            )
        self._state.save_lineage(
            _DecisionLineageState(
                decision_lineage_key=envelope.decision_lineage_key,
                head_packet_ref=packet_ref,
                selected_head_packet_ref=selected_packet_ref,
                evaluation_ref=packet_state.evaluation_ref if packet_state is not None else None,
                updated_at=utc_now(),
                custody_revision=custody.revision if custody is not None else None,
                custody_effective_at=custody.effective_at if custody is not None else None,
            ),
            owner_scope=owner_scope,
        )
        if supersedes_ref and supersedes_ref != packet_ref and custody is None:
            self._mark_superseded(
                packet_ref=supersedes_ref,
                superseded_by_ref=packet_ref,
                lineage_key=envelope.decision_lineage_key,
            )
        return evaluation

    @_owner_transactional
    def record_monitoring_consent(
        self,
        packet_ref: str,
        *,
        request: MonitoringConsentRequest,
        consent_record_ref: ArtifactRef,
        tenant_id: str,
        run_id: str,
    ) -> ArtifactRef:
        """Record a custody-verified opt-in without creating a monitoring job.

        The request digest binds the exact monitoring terms. A separate verified
        cost assessment is required before a job can be scheduled.
        """
        now = utc_now()
        state = self._require_current_packet_head(packet_ref, tenant_id=tenant_id, run_id=run_id)
        terms = request.monitoring_consent_terms
        if terms is None or request.decision_class_id != "decision_monitoring_consent":
            raise ValueError("decision_monitoring_typed_consent_required")
        if request.case_id != packet_ref or tuple(request.available_actions) != (
            "approve",
            "reject",
        ):
            raise ValueError("decision_monitoring_request_identity_invalid")
        if tuple(request.source_seed_refs) != tuple(
            str(ref.artifact_id) for ref in terms.source_refs
        ):
            raise ValueError("decision_monitoring_request_sources_mismatch")
        if (
            str(terms.decision_packet_ref.artifact_id) != packet_ref
            or terms.decision_packet_ref != state.owner.selected_packet_ref
            or terms.decision_lineage_key != state.decision_lineage_key
            or terms.expires_at <= now
        ):
            raise ValueError("decision_monitoring_terms_not_current")
        for ref in (terms.decision_packet_ref, terms.scope_ref, *terms.source_refs):
            if not self._store.verify(ref).ok:
                raise ValueError("decision_monitoring_scope_or_source_unavailable")
        if (
            consent_record_ref.kind != "runtime_quality.agent_action_human_decision"
            or consent_record_ref.media_type != "application/json"
            or consent_record_ref.manifest_profile_sha256 is None
            or not self._store.verify(consent_record_ref).ok
        ):
            raise ValueError("decision_monitoring_custody_record_unavailable")
        request_digest = _canonical_sha256(request.model_dump(mode="json"))
        self._read_verified_monitoring_decision(
            record_ref=consent_record_ref,
            packet_ref=packet_ref,
            request_ref=request.request_ref,
            request_digest=request_digest,
            required_role=request.required_role,
            expected_action="approve",
            tenant_id=tenant_id,
            run_id=run_id,
            terms=terms,
            now=now,
        )
        previous = state.monitoring_consent_binding
        if previous is not None:
            if (
                previous.consent_record_ref == consent_record_ref
                and previous.request_ref == request.request_ref
                and previous.request_digest == request_digest
                and previous.terms == terms
            ):
                return consent_record_ref
            if previous.revoked_at is None and previous.terms.expires_at > now:
                raise ValueError("decision_monitoring_prior_consent_still_current")
        binding = _MonitoringConsentBinding(
            terms=terms,
            consent_record_ref=consent_record_ref,
            request_ref=request.request_ref,
            request_digest=request_digest,
            tenant_id=tenant_id,
            run_id=run_id,
            approved_at=now,
        )
        self._state.save_packet(state.model_copy(update={"monitoring_consent_binding": binding}))
        return consent_record_ref

    @_owner_transactional
    def persist_consented_monitoring_contract(
        self,
        packet_ref: str,
        *,
        contract: DecisionMonitoringContract,
        tenant_id: str,
        run_id: str,
    ) -> ArtifactRef:
        """Persist the exact monitoring plan only after current signed opt-in."""
        state = self._state.load_packet(packet_ref)
        binding = state.monitoring_consent_binding if state is not None else None
        now = utc_now()
        if state is None or binding is None:
            raise ValueError("decision_monitoring_consent_not_established")
        self._require_current_packet_head(packet_ref, tenant_id=tenant_id, run_id=run_id)
        if (
            binding.tenant_id != tenant_id
            or binding.run_id != run_id
            or binding.revoked_at is not None
            or binding.terms.expires_at <= now
            or contract.decision_lineage_key not in {None, state.decision_lineage_key}
            or (contract.run_id is not None and contract.run_id != run_id)
            or _canonical_sha256(contract.model_dump(mode="json"), forbid_floats=False)
            != binding.terms.monitoring_contract_digest
        ):
            raise ValueError("decision_monitoring_contract_not_authorized_by_terms")
        self._read_verified_monitoring_decision(
            record_ref=binding.consent_record_ref,
            packet_ref=packet_ref,
            request_ref=binding.request_ref,
            request_digest=binding.request_digest,
            required_role=None,
            expected_action="approve",
            tenant_id=tenant_id,
            run_id=run_id,
            terms=binding.terms,
            now=now,
        )
        if binding.monitoring_contract_ref is not None:
            existing = self._read_monitoring_contract_for_terms(
                binding.monitoring_contract_ref,
                terms=binding.terms,
            )
            if existing != contract:
                raise ValueError("decision_monitoring_contract_already_bound")
            return binding.monitoring_contract_ref
        packet_artifact_id = state.owner.selected_packet_ref.artifact_id
        ref = self._store.put_json(
            contract.model_dump(mode="json"),
            ArtifactWriteOptions(
                kind="scientist.decision_monitoring_contract",
                media_type="application/json",
                schema=SchemaInfo(
                    name="polisyos.scientist.DecisionMonitoringContract",
                    version=contract.schema_version,
                ),
                inputs=[InputRef(artifact_id=packet_artifact_id, role="decision_packet")],
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
        if ref.manifest_profile_sha256 is None or not self._store.verify(ref).ok:
            raise ValueError("decision_monitoring_contract_readback_not_established")
        updated_binding = binding.model_copy(update={"monitoring_contract_ref": ref})
        self._state.save_packet(
            state.model_copy(
                update={
                    "monitoring_contract_ref": str(ref.artifact_id),
                    "monitoring_consent_binding": updated_binding,
                }
            )
        )
        self._read_monitoring_contract_for_terms(ref, terms=binding.terms)
        return ref

    @_owner_transactional
    def bind_monitoring_cost_assessment(
        self,
        packet_ref: str,
        *,
        monitoring_contract_ref: ArtifactRef,
        cost_assessment_ref: ArtifactRef,
    ) -> DecisionLifecycleJob:
        """Schedule only after current signed consent and a separate cost check."""
        state = self._state.load_packet(packet_ref)
        binding = state.monitoring_consent_binding if state is not None else None
        now = utc_now()
        if state is None or binding is None:
            raise ValueError("decision_monitoring_consent_not_established")
        self._require_current_packet_head(
            packet_ref,
            tenant_id=binding.tenant_id,
            run_id=binding.run_id,
        )
        if binding.revoked_at is not None or binding.terms.expires_at <= now:
            raise ValueError("decision_monitoring_consent_not_current")
        if self._monitoring_cost_assessment_reader is None:
            raise ValueError("decision_monitoring_cost_verifier_not_configured")
        self._read_verified_monitoring_decision(
            record_ref=binding.consent_record_ref,
            packet_ref=packet_ref,
            request_ref=binding.request_ref,
            request_digest=binding.request_digest,
            required_role=None,
            expected_action="approve",
            tenant_id=binding.tenant_id,
            run_id=binding.run_id,
            terms=binding.terms,
            now=now,
        )
        contract = self._read_monitoring_contract_for_terms(
            monitoring_contract_ref,
            terms=binding.terms,
        )
        assessment = self._read_verified_monitoring_cost_assessment(
            cost_assessment_ref,
            tenant_id=binding.tenant_id,
            run_id=binding.run_id,
        )
        self._validate_monitoring_cost_assessment(
            assessment,
            assessment_ref=cost_assessment_ref,
            packet_ref=binding.terms.decision_packet_ref,
            monitoring_contract_ref=monitoring_contract_ref,
            consent_record_ref=binding.consent_record_ref,
            terms=binding.terms,
            now=now,
        )
        if contract.decision_lineage_key not in {None, binding.terms.decision_lineage_key}:
            raise ValueError("decision_monitoring_contract_lineage_mismatch")
        if contract.run_id is not None and contract.run_id != binding.run_id:
            raise ValueError("decision_monitoring_contract_run_mismatch")
        job_id = _monitoring_job_id(packet_ref, binding.consent_record_ref, binding.request_digest)
        existing = next((job for job in state.lifecycle_jobs if job.job_id == job_id), None)
        if existing is not None:
            if (
                existing.monitoring_consent_ref != binding.consent_record_ref
                or existing.monitoring_cost_assessment_ref != cost_assessment_ref
                or existing.monitoring_contract_ref != str(monitoring_contract_ref.artifact_id)
            ):
                raise ValueError("decision_monitoring_job_binding_conflict")
            return existing
        job = DecisionLifecycleJob(
            job_id=job_id,
            job_kind="scheduled_monitoring",
            packet_ref=packet_ref,
            decision_lineage_key=state.decision_lineage_key,
            state="pending",
            reason="signed_monitoring_consent_and_cost_assessment_verified",
            scheduled_for=now,
            monitoring_contract_ref=str(monitoring_contract_ref.artifact_id),
            monitoring_consent_ref=binding.consent_record_ref,
            monitoring_cost_assessment_ref=cost_assessment_ref,
            payload={
                "consent_terms_digest": _canonical_sha256(binding.terms.model_dump(mode="json")),
                "recipient_ref": binding.terms.recipient_ref,
                "scope_ref": binding.terms.scope_ref.model_dump(mode="json"),
                "scope_claim_ids": list(binding.terms.scope_claim_ids),
                "source_refs": [ref.model_dump(mode="json") for ref in binding.terms.source_refs],
                "cadence_seconds": binding.terms.cadence_seconds,
                "response_rule": binding.terms.response_rule,
                "budget_limit_micro_usd": binding.terms.budget_limit_micro_usd,
                "estimated_cost_micro_usd": assessment.estimated_cost_micro_usd,
                "run_id": binding.run_id,
            },
        )
        updated_binding = binding.model_copy(
            update={
                "monitoring_contract_ref": monitoring_contract_ref,
                "cost_assessment_ref": cost_assessment_ref,
            }
        )
        self._state.save_packet(
            state.model_copy(
                update={
                    "monitoring_contract_ref": str(monitoring_contract_ref.artifact_id),
                    "monitoring_consent_binding": updated_binding,
                    "lifecycle_jobs": [*state.lifecycle_jobs, job],
                }
            )
        )
        return job

    def list_pending_monitoring_jobs(self) -> tuple[PendingDecisionMonitoringJob, ...]:
        """Enumerate durable owned requests for idempotent ControlPlaneStore recovery.

        This returns candidates from local lifecycle state only. Runtime must
        reauthorize every row against current packet head, consent custody, and
        cost assessment under the exact tenant scope before queueing or dispatch.
        """
        rows: list[PendingDecisionMonitoringJob] = []
        for path in sorted(self._state._packets.glob("*.json")):
            state = self._state._load_model_strict(path, _DecisionPacketState)
            if state is None or state.owner is None:
                continue
            owner = state.owner
            packet_ref = owner.selected_packet_ref
            if (
                state.packet_ref != str(packet_ref.artifact_id)
                or packet_ref.kind != "scientist.decision_packet"
                or packet_ref.media_type != "application/json"
                or packet_ref.manifest_profile_sha256 is None
            ):
                raise RuntimeError("decision_monitoring_pending_packet_owner_not_established")
            binding = state.monitoring_consent_binding
            for job in state.lifecycle_jobs:
                if job.job_kind != "scheduled_monitoring" or job.state != "pending":
                    continue
                dispatch_status = job.payload.get("dispatch_status")
                if dispatch_status is not None:
                    if (
                        dispatch_status != "blocked"
                        or job.payload.get("dispatch_failure_code")
                        != "decision_monitoring_source_dispatch_not_configured"
                        or job.reason
                        != "dispatch_blocked:decision_monitoring_source_dispatch_not_configured"
                    ):
                        raise RuntimeError("decision_monitoring_pending_dispatch_state_invalid")
                    continue
                run_id = job.payload.get("run_id")
                if (
                    binding is None
                    or type(run_id) is not str
                    or not run_id
                    or job.packet_ref != state.packet_ref
                    or job.decision_lineage_key != state.decision_lineage_key
                    or job.monitoring_consent_ref != binding.consent_record_ref
                    or job.monitoring_cost_assessment_ref != binding.cost_assessment_ref
                    or binding.monitoring_contract_ref is None
                    or job.monitoring_contract_ref
                    != str(binding.monitoring_contract_ref.artifact_id)
                    or binding.tenant_id != owner.scope[0]
                    or binding.run_id != run_id
                ):
                    raise RuntimeError("decision_monitoring_pending_job_binding_invalid")
                rows.append(
                    PendingDecisionMonitoringJob(
                        packet_ref=packet_ref,
                        tenant_id=owner.scope[0],
                        cell_id=owner.scope[1],
                        run_id=run_id,
                        job=job,
                        monitoring_contract_ref=binding.monitoring_contract_ref,
                    )
                )
        return tuple(sorted(rows, key=lambda row: row.job.job_id))

    @_owner_transactional
    def revoke_monitoring_consent(
        self,
        packet_ref: str,
        *,
        request: MonitoringConsentRequest,
        revocation_record_ref: ArtifactRef,
        tenant_id: str,
        run_id: str,
    ) -> None:
        """Revoke a current subscription with a separately custodied reject decision."""
        state = self._state.load_packet(packet_ref)
        binding = state.monitoring_consent_binding if state is not None else None
        now = utc_now()
        if state is None or binding is None or binding.revoked_at is not None:
            raise ValueError("decision_monitoring_active_consent_not_established")
        self._require_current_packet_head(packet_ref, tenant_id=tenant_id, run_id=run_id)
        terms = request.monitoring_consent_terms
        if (
            terms is None
            or terms != binding.terms
            or request.case_id != packet_ref
            or request.decision_class_id != "decision_monitoring_consent"
            or "reject" not in request.available_actions
        ):
            raise ValueError("decision_monitoring_revocation_request_mismatch")
        if (
            revocation_record_ref.kind != "runtime_quality.agent_action_human_decision"
            or revocation_record_ref.media_type != "application/json"
            or revocation_record_ref.manifest_profile_sha256 is None
            or not self._store.verify(revocation_record_ref).ok
        ):
            raise ValueError("decision_monitoring_revocation_record_unavailable")
        request_digest = _canonical_sha256(request.model_dump(mode="json"))
        self._read_verified_monitoring_decision(
            record_ref=revocation_record_ref,
            packet_ref=packet_ref,
            request_ref=request.request_ref,
            request_digest=request_digest,
            required_role=request.required_role,
            expected_action="reject",
            tenant_id=tenant_id,
            run_id=run_id,
            terms=terms,
            now=now,
        )
        if binding.tenant_id != tenant_id or binding.run_id != run_id:
            raise ValueError("decision_monitoring_revocation_scope_mismatch")
        revoked = binding.model_copy(
            update={"revoked_at": now, "revocation_record_ref": revocation_record_ref}
        )
        jobs = [
            job.model_copy(update={"state": "cancelled", "reason": "monitoring_consent_revoked"})
            if job.job_kind == "scheduled_monitoring"
            and job.monitoring_consent_ref == binding.consent_record_ref
            and job.state == "pending"
            else job
            for job in state.lifecycle_jobs
        ]
        self._state.save_packet(
            state.model_copy(update={"monitoring_consent_binding": revoked, "lifecycle_jobs": jobs})
        )

    @_owner_transactional
    def authorize_scheduled_monitoring_job(
        self,
        packet_ref: str,
        job_id: str,
        *,
        recipient_ref: str,
        tenant_id: str,
        run_id: str,
        expected_monitoring_contract_ref: ArtifactRef | None = None,
        expected_consent_record_ref: ArtifactRef | None = None,
        expected_cost_assessment_ref: ArtifactRef | None = None,
    ) -> DecisionLifecycleJob:
        """Recheck active custody, scope, cost, and recipient before source access."""
        state = self._state.load_packet(packet_ref)
        binding = state.monitoring_consent_binding if state is not None else None
        now = utc_now()
        job = next(
            (
                item
                for item in (state.lifecycle_jobs if state is not None else [])
                if item.job_id == job_id
            ),
            None,
        )
        if state is None or binding is None or job is None or job.state != "pending":
            raise ValueError("decision_monitoring_job_not_pending")
        if job.payload.get("dispatch_status") is not None:
            if (
                job.payload.get("dispatch_status") == "blocked"
                and job.payload.get("dispatch_failure_code")
                == "decision_monitoring_source_dispatch_not_configured"
                and job.reason
                == "dispatch_blocked:decision_monitoring_source_dispatch_not_configured"
            ):
                raise ValueError("decision_monitoring_dispatch_blocked")
            raise ValueError("decision_monitoring_job_dispatch_state_invalid")
        if (
            job.job_kind != "scheduled_monitoring"
            or job.packet_ref != packet_ref
            or job.decision_lineage_key != state.decision_lineage_key
            or binding.tenant_id != tenant_id
            or binding.run_id != run_id
            or recipient_ref != binding.terms.recipient_ref
            or binding.revoked_at is not None
            or binding.terms.expires_at <= now
            or binding.monitoring_contract_ref is None
            or binding.cost_assessment_ref is None
            or job.monitoring_consent_ref != binding.consent_record_ref
            or job.monitoring_cost_assessment_ref != binding.cost_assessment_ref
            or job.monitoring_contract_ref != str(binding.monitoring_contract_ref.artifact_id)
            or (
                expected_monitoring_contract_ref is not None
                and expected_monitoring_contract_ref != binding.monitoring_contract_ref
            )
            or (
                expected_consent_record_ref is not None
                and expected_consent_record_ref != binding.consent_record_ref
            )
            or (
                expected_cost_assessment_ref is not None
                and expected_cost_assessment_ref != binding.cost_assessment_ref
            )
            or job.job_id
            != _monitoring_job_id(packet_ref, binding.consent_record_ref, binding.request_digest)
        ):
            raise ValueError("decision_monitoring_job_authority_not_current")
        self._require_current_packet_head(packet_ref, tenant_id=tenant_id, run_id=run_id)
        self._read_verified_monitoring_decision(
            record_ref=binding.consent_record_ref,
            packet_ref=packet_ref,
            request_ref=binding.request_ref,
            request_digest=binding.request_digest,
            required_role=None,
            expected_action="approve",
            tenant_id=tenant_id,
            run_id=run_id,
            terms=binding.terms,
            now=now,
        )
        self._read_monitoring_contract_for_terms(
            binding.monitoring_contract_ref,
            terms=binding.terms,
        )
        assessment = self._read_verified_monitoring_cost_assessment(
            binding.cost_assessment_ref,
            tenant_id=tenant_id,
            run_id=run_id,
        )
        self._validate_monitoring_cost_assessment(
            assessment,
            assessment_ref=binding.cost_assessment_ref,
            packet_ref=binding.terms.decision_packet_ref,
            monitoring_contract_ref=binding.monitoring_contract_ref,
            consent_record_ref=binding.consent_record_ref,
            terms=binding.terms,
            now=now,
        )
        expected_payload = {
            "consent_terms_digest": _canonical_sha256(binding.terms.model_dump(mode="json")),
            "recipient_ref": binding.terms.recipient_ref,
            "scope_ref": binding.terms.scope_ref.model_dump(mode="json"),
            "scope_claim_ids": list(binding.terms.scope_claim_ids),
            "source_refs": [ref.model_dump(mode="json") for ref in binding.terms.source_refs],
            "cadence_seconds": binding.terms.cadence_seconds,
            "response_rule": binding.terms.response_rule,
            "budget_limit_micro_usd": binding.terms.budget_limit_micro_usd,
            "estimated_cost_micro_usd": assessment.estimated_cost_micro_usd,
            "run_id": binding.run_id,
        }
        if job.payload != expected_payload:
            raise ValueError("decision_monitoring_job_payload_not_current")
        return job

    @_owner_transactional
    def complete_scheduled_monitoring_job(
        self,
        packet_ref: str,
        *,
        job_id: str,
        recipient_ref: str,
        tenant_id: str,
        run_id: str,
        expected_monitoring_contract_ref: ArtifactRef,
        expected_consent_record_ref: ArtifactRef,
        expected_cost_assessment_ref: ArtifactRef,
        expected_job_digest: str,
        source_read_ref: ArtifactRef,
        request_digest: str,
        monitoring_report_ref: ArtifactRef,
    ) -> DecisionLifecycleJob:
        """Complete one admitted monitoring job after source and report readback."""
        from polisyos.core.artifacts.manifest import ArtifactTenantContextInfo

        job = self.authorize_scheduled_monitoring_job(
            packet_ref,
            job_id,
            recipient_ref=recipient_ref,
            tenant_id=tenant_id,
            run_id=run_id,
            expected_monitoring_contract_ref=expected_monitoring_contract_ref,
            expected_consent_record_ref=expected_consent_record_ref,
            expected_cost_assessment_ref=expected_cost_assessment_ref,
        )
        if content_hash(to_canonical_bytes(job.model_dump(mode="json")), prefix=True) != (
            expected_job_digest
        ):
            raise ValueError("decision_monitoring_job_current_lifecycle_binding_mismatch")
        state = self._state.load_packet(packet_ref)
        if state is None or state.owner is None or state.owner.scope[0] != tenant_id:
            raise ValueError("decision_monitoring_job_completion_owner_not_established")
        cell_id = state.owner.scope[1]
        if (
            not cell_id
            or state.owner.scope[0] != tenant_id
            or state.owner.selected_packet_ref.kind != "scientist.decision_packet"
            or str(state.owner.selected_packet_ref.artifact_id) != packet_ref
            or not self._store.verify(state.owner.selected_packet_ref).ok
        ):
            raise ValueError("decision_monitoring_job_completion_owner_not_established")
        if (
            source_read_ref.kind != "runtime.decision_monitoring_source_read"
            or source_read_ref.media_type != "application/json"
            or source_read_ref.manifest_profile_sha256 is None
            or not self._store.verify(source_read_ref).ok
            or monitoring_report_ref.kind != "scientist.decision_monitoring_report"
            or monitoring_report_ref.media_type != "application/json"
            or monitoring_report_ref.manifest_profile_sha256 is None
            or not self._store.verify(monitoring_report_ref).ok
        ):
            raise ValueError("decision_monitoring_job_completion_artifacts_not_established")
        try:
            source_manifest = self._store.get_manifest(source_read_ref)
            report_manifest = self._store.get_manifest(monitoring_report_ref)
            source_read = read_core_json_artifact(self._store, source_read_ref).value
            report = read_core_json_artifact(self._store, monitoring_report_ref).value
            raw_source_refs = job.payload["source_refs"]
            source_refs = tuple(ArtifactRef.model_validate(ref) for ref in raw_source_refs)
            scope_ref = ArtifactRef.model_validate(job.payload["scope_ref"])
            consent_terms_digest = job.payload["consent_terms_digest"]
            estimated_cost_micro_usd = job.payload["estimated_cost_micro_usd"]
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("decision_monitoring_job_completion_readback_invalid") from exc
        if not isinstance(source_read, dict) or not isinstance(report, dict):
            raise ValueError("decision_monitoring_job_completion_readback_invalid")
        expected_source_edges = (
            (state.owner.selected_packet_ref, "decision_packet"),
            (expected_monitoring_contract_ref, "monitoring_contract"),
            (expected_consent_record_ref, "monitoring_consent"),
            (expected_cost_assessment_ref, "monitoring_cost_assessment"),
            (scope_ref, "monitoring_scope"),
            *tuple((ref, f"monitoring_source_{index}") for index, ref in enumerate(source_refs)),
        )
        expected_report_edges = (
            (state.owner.selected_packet_ref, "decision_packet"),
            (expected_monitoring_contract_ref, "monitoring_contract"),
            (source_read_ref, "monitoring_source_read"),
        )

        def input_edges_match(manifest: Any, expected: tuple[tuple[ArtifactRef, str], ...]) -> bool:
            actual = sorted(
                (
                    str(edge.artifact_id),
                    edge.manifest_profile_sha256,
                    edge.role,
                )
                for edge in manifest.inputs
            )
            target = sorted(
                (str(ref.artifact_id), ref.manifest_profile_sha256, role) for ref, role in expected
            )
            return actual == target

        expected_scope = ArtifactTenantContextInfo(tenant_id=tenant_id, cell_id=cell_id)
        try:
            observed_at = datetime.fromisoformat(
                str(source_read.get("observed_at")).replace("Z", "+00:00")
            )
        except ValueError as exc:
            raise ValueError("decision_monitoring_source_read_time_invalid") from exc
        if (
            observed_at.tzinfo is None
            or observed_at < job.scheduled_for
            or observed_at > utc_now() + timedelta(minutes=2)
            or source_manifest.kind != "runtime.decision_monitoring_source_read"
            or source_manifest.media_type != "application/json"
            or source_manifest.artifact_schema
            != SchemaInfo(name="polisyos.runtime.DecisionMonitoringSourceRead", version="1.0")
            or source_manifest.tenant_context != expected_scope
            or not input_edges_match(source_manifest, expected_source_edges)
            or report_manifest.kind != "scientist.decision_monitoring_report"
            or report_manifest.media_type != "application/json"
            or report_manifest.tenant_context != expected_scope
            or not input_edges_match(report_manifest, expected_report_edges)
            or source_read.get("idempotency_key") != job_id
            or source_read.get("request_digest") != request_digest
            or source_read.get("tenant_id") != tenant_id
            or source_read.get("cell_id") != cell_id
            or source_read.get("run_id") != run_id
            or source_read.get("recipient_ref") != recipient_ref
            or source_read.get("decision_lineage_key") != job.decision_lineage_key
            or source_read.get("scope_claim_ids") != job.payload.get("scope_claim_ids")
            or not isinstance(source_read.get("decision_packet_ref"), dict)
            or not isinstance(source_read.get("monitoring_contract_ref"), dict)
            or not isinstance(source_read.get("consent_record_ref"), dict)
            or not isinstance(source_read.get("cost_assessment_ref"), dict)
            or source_read["decision_packet_ref"].get("artifact_id") != packet_ref
            or source_read["monitoring_contract_ref"].get("artifact_id")
            != str(expected_monitoring_contract_ref.artifact_id)
            or source_read["consent_record_ref"].get("artifact_id")
            != str(expected_consent_record_ref.artifact_id)
            or source_read["cost_assessment_ref"].get("artifact_id")
            != str(expected_cost_assessment_ref.artifact_id)
            or source_read.get("consent_terms_digest") != consent_terms_digest
            or source_read.get("scope_ref") != scope_ref.model_dump(mode="json")
            or source_read.get("source_refs")
            != [ref.model_dump(mode="json") for ref in source_refs]
            or source_read.get("metering_status") != "consumer_asserted"
            or type(source_read.get("actual_cost_micro_usd")) is not int
            or source_read.get("actual_cost_micro_usd", estimated_cost_micro_usd + 1)
            > estimated_cost_micro_usd
            or report.get("run_id") != run_id
            or report.get("decision_packet_ref") != packet_ref
            or report.get("monitoring_contract_ref")
            != str(expected_monitoring_contract_ref.artifact_id)
            or f"monitoring_source_read_ref:{source_read_ref.artifact_id}"
            not in report.get("notes", [])
        ):
            raise ValueError("decision_monitoring_job_completion_readback_mismatch")
        if sum(item.job_id == job_id for item in state.lifecycle_jobs) != 1:
            raise ValueError("decision_monitoring_job_not_unique")
        completed = job.model_copy(
            update={
                "state": "completed",
                "reason": "consented_source_read_and_report_reconciled",
                "completed_at": utc_now(),
                "payload": {
                    **job.payload,
                    "dispatch_status": "completed",
                    "source_read_ref": str(source_read_ref.artifact_id),
                    "monitoring_report_ref": str(monitoring_report_ref.artifact_id),
                },
            }
        )
        self._state.save_packet(
            state.model_copy(
                update={
                    "lifecycle_jobs": [
                        completed if item.job_id == job_id else item
                        for item in state.lifecycle_jobs
                    ]
                }
            )
        )
        return completed

    @_owner_transactional
    def block_scheduled_monitoring_dispatch(
        self,
        packet_ref: str,
        *,
        job_id: str,
        recipient_ref: str,
        tenant_id: str,
        run_id: str,
        expected_monitoring_contract_ref: ArtifactRef,
        expected_consent_record_ref: ArtifactRef,
        expected_cost_assessment_ref: ArtifactRef,
        expected_job_digest: str,
        failure_code: str,
    ) -> DecisionLifecycleJob:
        """Persist a visible no-dispatch blocker after the full current recheck."""
        if failure_code != "decision_monitoring_source_dispatch_not_configured":
            raise ValueError("decision_monitoring_dispatch_failure_code_not_supported")
        job = self.authorize_scheduled_monitoring_job(
            packet_ref,
            job_id,
            recipient_ref=recipient_ref,
            tenant_id=tenant_id,
            run_id=run_id,
            expected_monitoring_contract_ref=expected_monitoring_contract_ref,
            expected_consent_record_ref=expected_consent_record_ref,
            expected_cost_assessment_ref=expected_cost_assessment_ref,
        )
        actual_digest = _canonical_sha256(job.model_dump(mode="json"))
        if actual_digest != expected_job_digest:
            raise ValueError("decision_monitoring_job_current_lifecycle_binding_mismatch")
        state = self._state.load_packet(packet_ref)
        if state is None:
            raise ValueError("decision_monitoring_job_not_pending")
        blocked_job = job.model_copy(
            update={
                "reason": f"dispatch_blocked:{failure_code}",
                "payload": {
                    **job.payload,
                    "dispatch_status": "blocked",
                    "dispatch_failure_code": failure_code,
                },
            }
        )
        jobs = [blocked_job if item.job_id == job_id else item for item in state.lifecycle_jobs]
        if sum(item.job_id == job_id for item in state.lifecycle_jobs) != 1:
            raise ValueError("decision_monitoring_job_not_unique")
        self._state.save_packet(state.model_copy(update={"lifecycle_jobs": jobs}))
        return blocked_job

    def _require_current_packet_head(
        self,
        packet_ref: str,
        *,
        tenant_id: str,
        run_id: str,
    ) -> _DecisionPacketState:
        state = self._state.load_packet(packet_ref)
        if (
            state is None
            or state.owner is None
            or state.owner.scope[0] != tenant_id
            or state.owner.selected_packet_ref.kind != "scientist.decision_packet"
            or str(state.owner.selected_packet_ref.artifact_id) != packet_ref
            or not self._store.verify(state.owner.selected_packet_ref).ok
        ):
            raise ValueError("decision_monitoring_packet_owner_not_established")
        head = self._state.load_lineage(state.decision_lineage_key, owner_scope=state.owner.scope)
        if (
            head is None
            or head.head_packet_ref != packet_ref
            or head.selected_head_packet_ref != state.owner.selected_packet_ref
        ):
            raise ValueError("decision_monitoring_packet_not_current_head")
        payload = self._load_packet_payload(packet_ref)
        if payload.get("run_id") != run_id:
            raise ValueError("decision_monitoring_run_scope_mismatch")
        return state

    def _read_verified_monitoring_decision(
        self,
        *,
        record_ref: ArtifactRef,
        packet_ref: str,
        request_ref: str,
        request_digest: str,
        required_role: str | None,
        expected_action: Literal["approve", "reject"],
        tenant_id: str,
        run_id: str,
        terms: DecisionMonitoringConsentTerms,
        now: datetime,
    ) -> CustodiedMonitoringDecision:
        reader = self._monitoring_consent_record_reader
        if reader is None:
            raise ValueError("decision_monitoring_record_reader_not_configured")
        try:
            record = reader.read_record(record_ref, tenant_id=tenant_id, run_id=run_id)
        except Exception as exc:
            raise ValueError("decision_monitoring_custody_record_unresolved") from exc
        boundary = record.authority_boundary
        authoritative_for = getattr(boundary, "authoritative_for", ())
        if (
            record.schema_version != "policyos.runtime.human_decision_record.v2"
            or record.case_id != packet_ref
            or record.human_decision_request_ref != request_ref
            or record.decision_request_digest != request_digest
            or record.tenant_id != tenant_id
            or record.run_id != run_id
            or record.decision_action_exercised != expected_action
            or record.active_choice is not True
            or (required_role is not None and record.actor_role != required_role)
            or not record.five_rights_check.all_pass()
            or record.responsibility_integrity.status != "pass"
            or getattr(boundary, "source_authority", None) != "human_governance"
            or "human_decision_act" not in authoritative_for
            or not record.custody_signer_identity
            or not record.custody_key_id
            or record.valid_from is None
            or record.valid_until is None
            or record.valid_from > now
            or record.valid_until <= now
        ):
            raise ValueError("decision_monitoring_human_decision_not_admissible")
        if expected_action == "approve":
            if (
                record.decision_mode not in {"ordinary", "override"}
                or record.valid_until < terms.expires_at
            ):
                raise ValueError("decision_monitoring_approval_window_or_mode_invalid")
        elif record.decision_mode != "blocking" or not record.blocking_reason:
            raise ValueError("decision_monitoring_revocation_not_blocking")
        return record

    def _read_monitoring_contract_for_terms(
        self,
        monitoring_contract_ref: ArtifactRef,
        *,
        terms: DecisionMonitoringConsentTerms,
    ) -> DecisionMonitoringContract:
        if (
            monitoring_contract_ref.kind != "scientist.decision_monitoring_contract"
            or monitoring_contract_ref.media_type != "application/json"
            or monitoring_contract_ref.manifest_profile_sha256 is None
            or not self._store.verify(monitoring_contract_ref).ok
        ):
            raise ValueError("decision_monitoring_contract_unavailable")
        try:
            contract = DecisionMonitoringContract.model_validate(
                read_core_json_artifact(self._store, monitoring_contract_ref).value
            )
        except _DECISION_VALIDITY_ARTIFACT_LOAD_ERRORS as exc:
            raise ValueError("decision_monitoring_contract_invalid") from exc
        if (
            _canonical_sha256(contract.model_dump(mode="json"), forbid_floats=False)
            != terms.monitoring_contract_digest
        ):
            raise ValueError("decision_monitoring_contract_digest_mismatch")
        return contract

    def _read_verified_monitoring_cost_assessment(
        self,
        assessment_ref: ArtifactRef,
        *,
        tenant_id: str,
        run_id: str,
    ) -> DecisionMonitoringCostAssessment:
        reader = self._monitoring_cost_assessment_reader
        if reader is None:
            raise ValueError("decision_monitoring_cost_verifier_not_configured")
        if (
            assessment_ref.kind != "scientist.decision_monitoring_cost_assessment"
            or assessment_ref.media_type != "application/json"
            or assessment_ref.manifest_profile_sha256 is None
            or not self._store.verify(assessment_ref).ok
        ):
            raise ValueError("decision_monitoring_cost_assessment_unavailable")
        try:
            assessment = reader.read_verified_cost_assessment(
                assessment_ref,
                tenant_id=tenant_id,
                run_id=run_id,
            )
        except Exception as exc:
            raise ValueError("decision_monitoring_cost_assessment_unresolved") from exc
        if not isinstance(assessment, DecisionMonitoringCostAssessment):
            raise ValueError("decision_monitoring_cost_assessment_invalid")
        try:
            cas_assessment = DecisionMonitoringCostAssessment.model_validate(
                read_core_json_artifact(self._store, assessment_ref).value
            )
        except _DECISION_VALIDITY_ARTIFACT_LOAD_ERRORS as exc:
            raise ValueError("decision_monitoring_cost_assessment_unavailable") from exc
        if cas_assessment != assessment:
            raise ValueError("decision_monitoring_cost_assessment_readback_mismatch")
        return assessment

    def _validate_monitoring_cost_assessment(
        self,
        assessment: DecisionMonitoringCostAssessment,
        *,
        assessment_ref: ArtifactRef,
        packet_ref: ArtifactRef,
        monitoring_contract_ref: ArtifactRef,
        consent_record_ref: ArtifactRef,
        terms: DecisionMonitoringConsentTerms,
        now: datetime,
    ) -> None:
        if (
            assessment.decision_packet_ref != packet_ref
            or assessment.monitoring_contract_ref != monitoring_contract_ref
            or assessment.consent_record_ref != consent_record_ref
            or assessment.consent_terms_digest != _canonical_sha256(terms.model_dump(mode="json"))
            or assessment.budget_limit_micro_usd != terms.budget_limit_micro_usd
            or assessment.estimated_cost_micro_usd > terms.budget_limit_micro_usd
            or assessment.checked_at > now
            or assessment.valid_until < terms.expires_at
            or assessment.valid_until <= now
            or not self._store.verify(assessment_ref).ok
            or not self._store.verify(assessment.pricing_basis_ref).ok
        ):
            raise ValueError("decision_monitoring_cost_assessment_not_admissible")

    def _read_registration_assignment(
        self,
        envelope: DecisionValidityEnvelope,
        *,
        selected_packet_ref: ArtifactRef | None,
        owner_scope: _DecisionOwnerScope | None,
    ) -> LocalDecisionCustodyAssignment | None:
        ref = envelope.custody_assignment_ref
        if ref is None:
            return None
        if selected_packet_ref is None or owner_scope is None or not owner_scope[1]:
            raise ValueError("local_decision_custody_packet_scope_required")
        packet = read_core_json_artifact(self._store, selected_packet_ref).value
        if not isinstance(packet, dict) or _load_envelope(packet) != envelope:
            raise ValueError("local_decision_custody_packet_envelope_mismatch")
        run_id = packet.get("run_id")
        if not isinstance(run_id, str) or not run_id:
            raise ValueError("local_decision_custody_run_required")
        custody = read_local_decision_custody_assignment(
            self._store, ref, run_id=run_id, tenant_id=owner_scope[0], cell_id=owner_scope[1]
        )
        if envelope.decision_lineage_key != custody.lineage_key():
            raise ValueError("local_decision_custody_lineage_mismatch")
        return custody

    @_owner_transactional
    def ensure_evaluation(
        self,
        packet_ref: str,
        *,
        packet_payload: dict[str, Any] | None = None,
        force: bool = False,
    ) -> DecisionValidityEvaluation:
        current_state = self._state.load_packet(packet_ref)
        if (
            not force
            and current_state is not None
            and current_state.evaluation_ref
            and current_state.last_checked_at is not None
        ):
            age = utc_now() - current_state.last_checked_at
            if age <= timedelta(seconds=self._ttl):
                loaded = self._load_evaluation(current_state.evaluation_ref)
                if loaded is not None:
                    return self._current_projection(loaded, current_state)

        payload = (
            packet_payload if packet_payload is not None else self._load_packet_payload(packet_ref)
        )
        evaluation = self._compute_evaluation(
            packet_ref=packet_ref,
            packet_payload=payload,
            current_state=current_state,
        )
        if current_state is None and self._snapshot_invalidations(evaluation.dependency_keys, None):
            # A cold, unregistered read has no verified selected packet to project.
            raise ValueError("decision_validity_snapshot_registration_required")
        self._persist_evaluation(
            packet_ref=packet_ref,
            evaluation=evaluation,
            sticky_triggers=list(current_state.sticky_triggers) if current_state else [],
        )
        return self._current_projection(evaluation, current_state)

    def read_current_projection(self, packet_ref: str) -> DecisionValidityEvaluation:
        """Read current owner state plus a restart-safe pending-batch overlay."""

        return self._read_current_projection(packet_ref, self._state.load_packet(packet_ref))

    @_owner_transactional
    def is_current_selected_packet(self, packet_ref: ArtifactRef) -> bool:
        """Check that an exact scoped packet view is the registered lineage head."""
        if (
            packet_ref.kind != "scientist.decision_packet"
            or packet_ref.media_type != "application/json"
            or packet_ref.manifest_profile_sha256 is None
        ):
            return False
        try:
            owner_scope = self._state.artifact_owner_scope()
            if owner_scope is None or not self._store.verify(packet_ref).ok:
                return False
            state = self._state.load_packet(str(packet_ref.artifact_id))
            if (
                state is None
                or state.owner is None
                or state.owner.scope != owner_scope
                or state.owner.selected_packet_ref != packet_ref
            ):
                return False
            head = self._state.load_lineage(
                state.decision_lineage_key,
                owner_scope=owner_scope,
            )
            return bool(
                head is not None
                and head.head_packet_ref == str(packet_ref.artifact_id)
                and head.selected_head_packet_ref == packet_ref
            )
        except (KeyError, OSError, RuntimeError, TypeError, ValueError):
            return False

    def read_registered_packet_ref(self, packet_ref: str) -> ArtifactRef | None:
        """Resolve the scoped owner's exact selected packet view when registered."""
        state = self._state.load_packet(packet_ref)
        return state.owner.selected_packet_ref if state is not None and state.owner else None

    def read_completed_epoch_transition_status(
        self,
        *,
        decision_packet_ref: ArtifactRef,
        receipt: EpochTransitionVerificationReceipt,
    ) -> DecisionValidityStatus | None:
        """Read the selected packet status backed by a completed strict epoch batch."""

        evaluation = self.read_completed_epoch_transition_evaluation(
            decision_packet_ref=decision_packet_ref, receipt=receipt
        )
        return evaluation.status if evaluation is not None else None

    @_owner_transactional
    def read_completed_epoch_transition_evaluation(
        self,
        *,
        decision_packet_ref: ArtifactRef,
        receipt: EpochTransitionVerificationReceipt,
        tx_at: datetime | None = None,
    ) -> DecisionValidityEvaluation | None:
        """Read the scoped current evaluation or the batch's visible recorded evaluation.

        A transaction cursor reopens the evaluation recorded for this particular
        batch event. It does not select the latest evaluation at an arbitrary time.
        """

        packet_id = str(decision_packet_ref.artifact_id)
        state = self._state.load_packet(packet_id)
        if (
            state is None
            or state.owner is None
            or state.owner.selected_packet_ref != decision_packet_ref
            or state.evaluation_ref is None
            or not any(
                row.packet_ref == packet_id and row.status is not DecisionValidityStatus.ACTIVE
                for row in receipt.targets
            )
        ):
            return None
        batch_id = _epoch_batch_id(
            transition_artifact_ref=receipt.transition_artifact_ref,
            requested_query_context_ref=receipt.requested_query_context_ref,
        )
        completed = self._load_completed_epoch_receipt(batch_id)
        binding = self._state.load_epoch_reconciliation_admission_binding(batch_id)
        reader = self._epoch_denominator_reconciliation_reader
        if completed is None or binding is None or reader is None:
            return None
        if reader.verifier_provenance_ref != receipt.verifier_provenance_ref:
            raise ValueError("verifier_provenance_untrusted")
        self._validate_epoch_transition_receipt(
            receipt=receipt,
            transition_artifact_ref=binding.transition_artifact_ref,
            requested_query_context_ref=binding.requested_query_context_ref,
        )
        self._require_binding_matches_reconciliation(
            binding=binding,
            persisted=reader.resolve_exact(handle=binding.handle),
            receipt=receipt,
            batch_id=batch_id,
        )
        self._require_completed_matches_verification(completed=completed, receipt=receipt)
        if tx_at is not None:
            return self._read_exact_epoch_batch_evaluation(
                state=state, completed=completed, tx_at=tx_at
            )
        evaluation = self._load_evaluation(state.evaluation_ref)
        if (
            evaluation is None
            or evaluation.decision_packet_ref != packet_id
            or evaluation.decision_lineage_key != state.decision_lineage_key
            or evaluation.status != state.current_status
        ):
            return None
        return self._current_projection(evaluation, state)

    def _read_exact_epoch_batch_evaluation(
        self,
        *,
        state: _DecisionPacketState,
        completed: EpochValidityBatchReceipt,
        tx_at: datetime,
    ) -> DecisionValidityEvaluation | None:
        retained = self._state.load_epoch_receipt_evidence(completed.batch_id)
        if retained is None or retained.receipt != completed:
            return None
        recorded_at = retained.completion_recorded_at
        if tx_at.utcoffset() is None or recorded_at is None or recorded_at >= tx_at:
            return None
        packet_id = state.packet_ref
        event_id = f"{completed.batch_id}:{self._state.make_key(packet_id)}"
        events = [row for row in state.lifecycle_events if row.event_id == event_id]
        transitions = [
            row for row in state.transition_history if row.triggered_by_event_id == event_id
        ]
        if len(events) != 1 or len(transitions) != 1:
            return None
        event, transition = events[0], transitions[0]
        targets = [row for row in completed.targets if row.packet_ref == packet_id]
        if (
            event.dedupe_key != event_id
            or event.trigger_type is not DecisionTriggerType.HISTORICAL_SEMANTIC_REVISION
            or event.source_ref != str(completed.transition_artifact_ref.artifact_id)
            or event.payload
            != {
                "epoch_batch_id": completed.batch_id,
                "requested_query_context_ref": completed.requested_query_context_ref,
                "dependency_denominator_ref": completed.dependency_denominator_ref,
                "adjudication_denominator_ref": completed.adjudication_denominator_ref,
                "target_dispositions": [row.model_dump(mode="json") for row in targets],
            }
            or event.dependency_keys != [row.dependency_key for row in targets]
            or transition.packet_ref != packet_id
            or transition.decision_lineage_key != state.decision_lineage_key
            or transition.reason != event.reason
            or transition.evaluation_ref is None
        ):
            return None
        evaluation_id = ArtifactID.model_validate(transition.evaluation_ref)
        manifest = self._store.get_manifest(evaluation_id)
        if (
            manifest.kind != "scientist.decision_validity_evaluation"
            or manifest.media_type != "application/json"
            or manifest.artifact_schema
            != SchemaInfo(
                name=_DECISION_VALIDITY_EVALUATION_SCHEMA,
                version=_DECISION_VALIDITY_EVALUATION_SCHEMA_VERSION,
            )
            or manifest.inputs
            != [InputRef(artifact_id=ArtifactID.model_validate(packet_id), role="decision_packet")]
        ):
            return None
        selected_ref = artifact_ref_for_manifest(manifest)
        evaluation = DecisionValidityEvaluation.model_validate(
            read_core_json_artifact(self._store, selected_ref).value
        )
        times = (event.recorded_at, evaluation.evaluated_at, transition.occurred_at, recorded_at)
        if (
            evaluation.schema_version != _DECISION_VALIDITY_EVALUATION_SCHEMA_VERSION
            or evaluation.decision_packet_ref != packet_id
            or evaluation.decision_lineage_key != state.decision_lineage_key
            or evaluation.status != transition.current_status
            or evaluation.review_required != transition.review_required
            or any(
                trigger not in evaluation.triggers for trigger in _trigger_records_from_event(event)
            )
            or any(time.utcoffset() is None for time in times)
            or times != tuple(sorted(times))
        ):
            return None
        return evaluation

    @_owner_transactional
    def read_current_world_model_correction_event(
        self,
        *,
        predecessor_packet_ref: ArtifactRef,
        event_id: str,
    ) -> DecisionDependencyEvent:
        """Read the exact current correction event under the packet's authenticated owner.

        This establishes custody and selection of the pending invalidation event. It
        does not establish that the referenced world correction is true; Runtime must
        replay that claim against its typed source artifacts.
        """
        if (
            predecessor_packet_ref.kind != "scientist.decision_packet"
            or predecessor_packet_ref.media_type != "application/json"
            or predecessor_packet_ref.manifest_profile_sha256 is None
            or not isinstance(event_id, str)
            or not event_id
        ):
            raise ValueError("world_model_correction_event_not_established")
        owner_scope = self._state.artifact_owner_scope()
        if owner_scope is None or not self._store.verify(predecessor_packet_ref).ok:
            raise ValueError("world_model_correction_predecessor_unestablished")

        packet_id = str(predecessor_packet_ref.artifact_id)
        state = self._state.load_packet(packet_id)
        if (
            state is None
            or state.owner is None
            or state.owner.scope != owner_scope
            or state.owner.selected_packet_ref != predecessor_packet_ref
        ):
            raise ValueError("world_model_correction_predecessor_unestablished")
        if state.superseded_by_ref is not None:
            raise ValueError("world_model_correction_predecessor_changed")
        head = self._state.load_lineage(state.decision_lineage_key, owner_scope=owner_scope)
        if (
            head is None
            or head.head_packet_ref != packet_id
            or head.selected_head_packet_ref != predecessor_packet_ref
        ):
            raise ValueError("world_model_correction_predecessor_changed")
        if state.current_status is not DecisionValidityStatus.STALE or state.evaluation_ref is None:
            raise ValueError("world_model_correction_event_not_current")

        packet_manifest = self._store.get_manifest(predecessor_packet_ref)
        if (
            packet_manifest.artifact_id != predecessor_packet_ref.artifact_id
            or packet_manifest.kind != "scientist.decision_packet"
            or packet_manifest.media_type != "application/json"
        ):
            raise ValueError("world_model_correction_predecessor_unestablished")
        packet_envelope = _load_envelope(self._load_packet_payload(packet_id))

        evaluation_id = ArtifactID.model_validate(state.evaluation_ref)
        evaluation_manifest = self._store.get_manifest(evaluation_id)
        evaluation = self._load_evaluation(state.evaluation_ref)
        if (
            evaluation is None
            or evaluation_manifest.kind != "scientist.decision_validity_evaluation"
            or evaluation_manifest.media_type != "application/json"
            or evaluation_manifest.artifact_schema
            != SchemaInfo(
                name=_DECISION_VALIDITY_EVALUATION_SCHEMA,
                version=_DECISION_VALIDITY_EVALUATION_SCHEMA_VERSION,
            )
            or evaluation_manifest.inputs
            != [InputRef(artifact_id=predecessor_packet_ref.artifact_id, role="decision_packet")]
            or evaluation.schema_version != _DECISION_VALIDITY_EVALUATION_SCHEMA_VERSION
            or evaluation.decision_packet_ref != packet_id
            or evaluation.decision_lineage_key != state.decision_lineage_key
            or evaluation.status is not DecisionValidityStatus.STALE
            or evaluation.superseded_by_ref is not None
        ):
            raise ValueError("world_model_correction_event_not_current")

        requested = [row for row in state.lifecycle_events if row.event_id == event_id]
        if len(requested) != 1:
            raise ValueError("world_model_correction_event_not_established")
        event = requested[0]
        predecessor, previous_snapshot_ref = _world_model_correction_event_basis(event)
        if predecessor != predecessor_packet_ref:
            raise ValueError("world_model_correction_event_owner_mismatch")
        dependency_key = f"data_snapshot:{previous_snapshot_ref.artifact_id}"
        if event.dependency_keys != [dependency_key]:
            raise ValueError("world_model_correction_event_references_not_established")

        snapshot_edges = [
            edge for edge in packet_manifest.inputs if edge.role == "input.data_snapshot_ref"
        ]
        expected_snapshot_edge = input_ref_from_artifact_ref(
            previous_snapshot_ref,
            role="input.data_snapshot_ref",
        )
        dependency = self._state.load_dependency_index(
            dependency_key,
            owner_scope=owner_scope,
        )
        if (
            packet_envelope is None
            or dependency_key not in packet_envelope.dependency_keys()
            or dependency_key not in state.dependency_keys
            or len(snapshot_edges) != 1
            or snapshot_edges[0] != expected_snapshot_edge
            or dependency is None
            or dependency.dependency_key != dependency_key
            or dependency.dependency_kind is not DecisionDependencyKind.DATA_SNAPSHOT
            or dependency.artifact_id != str(previous_snapshot_ref.artifact_id)
            or packet_id not in dependency.packet_refs
            or state.decision_lineage_key not in dependency.lineage_keys
        ):
            raise ValueError("world_model_correction_snapshot_not_bound")

        dedupe_event_id = self._state.load_dedupe_event_id(event.dedupe_key)
        if dedupe_event_id != event.event_id:
            raise ValueError("world_model_correction_event_identity_conflict")

        transitions = [
            row for row in state.transition_history if row.triggered_by_event_id == event.event_id
        ]
        if (
            len(transitions) != 1
            or transitions[0].packet_ref != packet_id
            or transitions[0].decision_lineage_key != state.decision_lineage_key
            or transitions[0].reason != event.reason
            or transitions[0].current_status is not DecisionValidityStatus.STALE
            or transitions[0].evaluation_ref is None
            or transitions[0].review_required != evaluation.review_required
        ):
            raise ValueError("world_model_correction_event_not_current")
        transition_evaluation_id = ArtifactID.model_validate(transitions[0].evaluation_ref)
        transition_evaluation_manifest = self._store.get_manifest(transition_evaluation_id)
        transition_evaluation = self._load_evaluation(transitions[0].evaluation_ref)
        if (
            transition_evaluation is None
            or transition_evaluation_manifest.kind != "scientist.decision_validity_evaluation"
            or transition_evaluation_manifest.media_type != "application/json"
            or transition_evaluation_manifest.artifact_schema
            != SchemaInfo(
                name=_DECISION_VALIDITY_EVALUATION_SCHEMA,
                version=_DECISION_VALIDITY_EVALUATION_SCHEMA_VERSION,
            )
            or transition_evaluation_manifest.inputs
            != [InputRef(artifact_id=predecessor_packet_ref.artifact_id, role="decision_packet")]
            or transition_evaluation.schema_version != _DECISION_VALIDITY_EVALUATION_SCHEMA_VERSION
            or transition_evaluation.decision_packet_ref != packet_id
            or transition_evaluation.decision_lineage_key != state.decision_lineage_key
            or transition_evaluation.status is not transitions[0].current_status
            or transition_evaluation.review_required != transitions[0].review_required
            or any(
                trigger not in transition_evaluation.triggers
                for trigger in _trigger_records_from_event(event)
            )
        ):
            raise ValueError("world_model_correction_event_not_current")

        applicable: list[DecisionDependencyEvent] = []
        correction_prefix = "decision_world_correction_"
        for retained in state.lifecycle_events:
            if not (
                retained.event_id.startswith(correction_prefix)
                or "world_model_correction" in retained.payload
            ):
                continue
            retained_predecessor, retained_snapshot_ref = _world_model_correction_event_basis(
                retained
            )
            if retained_predecessor != predecessor_packet_ref:
                continue
            if retained_snapshot_ref != previous_snapshot_ref:
                continue
            if retained.recorded_at.tzinfo is None or retained.recorded_at.utcoffset() is None:
                raise ValueError("world_model_correction_event_not_current")
            retained_dedupe_id = self._state.load_dedupe_event_id(retained.dedupe_key)
            if retained_dedupe_id != retained.event_id:
                raise ValueError("world_model_correction_event_identity_conflict")
            applicable.append(retained)

        if not applicable or event not in applicable:
            raise ValueError("world_model_correction_event_not_current")
        if len({row.event_id for row in applicable}) != 1:
            raise ValueError("world_model_correction_event_ambiguous")
        return event

    def read_run_index_projection(
        self, selected_ref: ArtifactRef
    ) -> DecisionValidityEvaluation | None:
        """Overlay validity when the active owner can read the indexed packet view."""
        packet_ref = str(selected_ref.artifact_id)
        try:
            state = self._state.load_packet(packet_ref)
            if (
                state is not None
                and state.owner is not None
                and artifact_ref_identity_key(state.owner.selected_packet_ref)
                != artifact_ref_identity_key(selected_ref)
            ):
                return None
            return self._read_current_projection(packet_ref, state)
        except (_DecisionValidityScopeMismatch, ArtifactOwnershipError):
            return None

    def _read_current_projection(
        self, packet_ref: str, state: _DecisionPacketState | None
    ) -> DecisionValidityEvaluation:
        if state is not None and state.evaluation_ref is not None:
            loaded = self._load_evaluation(state.evaluation_ref)
            if loaded is not None:
                return self._current_projection(loaded, state)
        return self.ensure_evaluation(packet_ref)

    def _current_projection(
        self,
        evaluation: DecisionValidityEvaluation,
        state: _DecisionPacketState | None,
    ) -> DecisionValidityEvaluation:
        """Hold current use during interrupted fan-out, leaving historical reads unchanged."""
        if state is not None:
            pending = self._snapshot_invalidations(
                state.dependency_keys, state.owner.selected_packet_ref if state.owner else None
            )
            if pending:
                completed = {row.triggered_by_event_id for row in state.transition_history}
                missing = [
                    trigger
                    for event in pending
                    if event.event_id not in completed
                    for trigger in _trigger_records_from_event(event)
                ]
                if missing:
                    evaluation = _restrict_snapshot_evaluation(evaluation, missing)
        return self._overlay_epoch_pending(evaluation)

    def _overlay_epoch_pending(
        self,
        evaluation: DecisionValidityEvaluation,
    ) -> DecisionValidityEvaluation:
        pending = tuple(
            batch
            for batch in self._state.list_epoch_pending()
            if any(target.packet_ref == evaluation.decision_packet_ref for target in batch.targets)
        )
        if not pending:
            return evaluation
        status = _max_status(evaluation.status, DecisionValidityStatus.STALE)
        reasons = _dedupe_strings(
            [
                *evaluation.reasons,
                *(f"epoch_validity_batch_pending:{batch.batch_id}" for batch in pending),
            ]
        )
        return evaluation.model_copy(
            update={
                "status": status,
                "reasons": reasons,
                "review_required": _is_review_required_status(status),
                "recommended_action": _recommended_action(status),
            }
        )

    def get_evaluation(
        self,
        packet_ref: str,
        *,
        packet_payload: dict[str, Any] | None = None,
        force: bool = False,
    ) -> tuple[DecisionValidityEvaluation, str | None]:
        evaluation = self.ensure_evaluation(
            packet_ref,
            packet_payload=packet_payload,
            force=force,
        )
        state = self._state.load_packet(packet_ref)
        return evaluation, (state.evaluation_ref if state is not None else None)

    def get_summary(
        self,
        packet_ref: str,
        *,
        packet_payload: dict[str, Any] | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        evaluation, evaluation_ref = self.get_evaluation(
            packet_ref,
            packet_payload=packet_payload,
            force=force,
        )

        def packet_link(artifact_id: str | None) -> dict[str, Any] | None:
            if artifact_id is None:
                return None
            selected = self.read_registered_packet_ref(artifact_id)
            return selected.model_dump(mode="json") if selected else {"artifact_id": artifact_id}

        return {
            "status": evaluation.status.value,
            "lifecycle_status": evaluation.status.value,
            "checked_at": evaluation.evaluated_at.isoformat(),
            "reasons": list(evaluation.reasons),
            "triggers": [item.model_dump(mode="json") for item in evaluation.triggers],
            "review_required": bool(evaluation.review_required),
            "supersedes_decision_ref": packet_link(evaluation.supersedes_decision_ref),
            "superseded_by_ref": packet_link(evaluation.superseded_by_ref),
            "evaluation_ref": {"artifact_id": evaluation_ref} if evaluation_ref else None,
            "decision_lineage_key": evaluation.decision_lineage_key,
            "recommended_action": evaluation.recommended_action,
            "lifecycle": self._lifecycle_summary(packet_ref),
        }

    def mark_dependency_trigger(
        self,
        *,
        dependency_key: str,
        trigger: DecisionTriggerRecord,
    ) -> list[DecisionValidityEvaluation]:
        event = DecisionDependencyEvent(
            event_id=uuid.uuid4().hex,
            dedupe_key=_build_event_dedupe_key(
                trigger=trigger,
                dependency_keys=[dependency_key],
            ),
            trigger_type=trigger.trigger_type,
            status=trigger.status,
            reason=trigger.reason,
            dependency_keys=[dependency_key],
            source_ref=trigger.source_ref,
            payload=dict(trigger.details),
        )
        return self.record_dependency_event(event=event)

    @_owner_transactional
    def record_world_model_correction_event(
        self,
        *,
        event: DecisionDependencyEvent,
        predecessor_packet_ref: ArtifactRef,
        previous_snapshot_ref: ArtifactRef,
    ) -> list[DecisionValidityEvaluation]:
        """Apply verified source invalidation to the selected current decision lineage."""
        packet_ref = str(predecessor_packet_ref.artifact_id)
        snapshot_id = str(previous_snapshot_ref.artifact_id)
        dependency_key = f"data_snapshot:{snapshot_id}"
        if (
            event.dependency_keys != [dependency_key]
            or event.trigger_type != DecisionTriggerType.DATA_INVALIDATION
            or event.status != DecisionValidityStatus.STALE
            or previous_snapshot_ref.manifest_profile_sha256 is None
        ):
            raise ValueError("world_model_correction_event_mismatch")
        state = self._state.load_packet(packet_ref)
        if (
            state is None
            or state.owner is None
            or state.owner.selected_packet_ref != predecessor_packet_ref
        ):
            raise ValueError("world_model_correction_predecessor_unestablished")
        head = self._state.load_lineage(state.decision_lineage_key, owner_scope=state.owner.scope)
        if head is None or head.selected_head_packet_ref != predecessor_packet_ref:
            raise ValueError("world_model_correction_predecessor_changed")
        dependency = self._state.load_dependency_index(
            dependency_key, owner_scope=state.owner.scope
        )
        packet_manifest = self._store.get_manifest(predecessor_packet_ref)
        snapshot_edges = [
            edge for edge in packet_manifest.inputs if edge.role == "input.data_snapshot_ref"
        ]
        if (
            dependency is None
            or dependency.dependency_kind != DecisionDependencyKind.DATA_SNAPSHOT
            or dependency.artifact_id != snapshot_id
            or packet_ref not in dependency.packet_refs
            or len(snapshot_edges) != 1
            or snapshot_edges[0].artifact_id != previous_snapshot_ref.artifact_id
            or snapshot_edges[0].manifest_profile_sha256
            != previous_snapshot_ref.manifest_profile_sha256
        ):
            raise ValueError("world_model_correction_snapshot_not_bound")
        retained_event_id = self._state.load_dedupe_event_id(event.dedupe_key)
        if retained_event_id is not None and (
            retained_event_id != event.event_id
            or not any(row.event_id == retained_event_id for row in state.lifecycle_events)
        ):
            raise ValueError("world_model_correction_event_identity_conflict")
        exact_snapshot_edge = input_ref_from_artifact_ref(
            previous_snapshot_ref,
            role="input.data_snapshot_ref",
        )
        dependent_packet_refs: list[str] = []
        # The index key stores the snapshot content id but not its manifest view.
        # Reconcile every indexed member before writing any lifecycle event so a
        # stale or unreadable index cannot cause a partial invalidation.
        for candidate_ref in dict.fromkeys(dependency.packet_refs):
            try:
                candidate = self._state.load_packet(candidate_ref)
                if (
                    candidate is None
                    or candidate.owner is None
                    or candidate.owner.scope != state.owner.scope
                    or dependency_key not in candidate.dependency_keys
                ):
                    raise ValueError("world_model_correction_dependent_consumer_unestablished")
                selected_ref = candidate.owner.selected_packet_ref
                if (
                    selected_ref.kind != "scientist.decision_packet"
                    or selected_ref.media_type != "application/json"
                    or selected_ref.manifest_profile_sha256 is None
                    or not self._store.verify(selected_ref).ok
                ):
                    raise ValueError("world_model_correction_dependent_consumer_unestablished")
                manifest = self._store.get_manifest(selected_ref)
                snapshot_edges = [
                    edge for edge in manifest.inputs if edge.role == "input.data_snapshot_ref"
                ]
                envelope = _load_envelope(self._load_packet_payload(candidate_ref))
                if (
                    manifest.artifact_id != selected_ref.artifact_id
                    or manifest.kind != "scientist.decision_packet"
                    or manifest.media_type != "application/json"
                    or len(snapshot_edges) != 1
                    or envelope is None
                    or dependency_key not in envelope.dependency_keys()
                    or snapshot_edges[0].artifact_id != previous_snapshot_ref.artifact_id
                ):
                    raise ValueError("world_model_correction_dependent_consumer_unestablished")
                # Same bytes under another manifest profile are a separate selected
                # basis; this correction only invalidates its exact previous view.
                if snapshot_edges[0] == exact_snapshot_edge:
                    dependent_packet_refs.append(candidate_ref)
            except (
                ArtifactOwnershipError,
                KeyError,
                OSError,
                RuntimeError,
                TypeError,
                ValueError,
            ) as exc:
                if str(exc) == "world_model_correction_dependent_consumer_unestablished":
                    raise
                raise ValueError("world_model_correction_dependent_consumer_unestablished") from exc
        snapshot, updates = self._plan_snapshot_invalidations(event, exact_snapshot_edge)
        return self._record_dependency_event_for_packets(
            event=snapshot.event if snapshot is not None else event,
            packet_refs=dependent_packet_refs,
            updates=tuple(updates),
            snapshot=snapshot,
        )

    def record_dependency_event(
        self,
        *,
        event: DecisionDependencyEvent,
    ) -> list[DecisionValidityEvaluation]:
        """Record an event with an established occurrence time."""
        return self.record_dependency_delivery(event=event, generated_occurrence=False)[1]

    @_owner_transactional
    def record_dependency_delivery(
        self,
        *,
        event: DecisionDependencyEvent,
        generated_occurrence: bool,
    ) -> tuple[DecisionDependencyEvent, list[DecisionValidityEvaluation]]:
        """Return the admitted event and its projections, preserving the first delivery clock."""
        owner_rows = tuple(self._state.load_dependency(key) for key in event.dependency_keys)
        if any(
            row is not None and row.dependency_kind == DecisionDependencyKind.SEMANTIC_EPOCH
            for row in owner_rows
        ):
            raise ValueError("semantic_epoch_dependency_requires_owner_batch")
        packet_refs = list(
            dict.fromkeys(
                packet_ref
                for dependency in owner_rows
                if dependency is not None
                for packet_ref in dependency.packet_refs
            )
        )
        snapshot, updates = self._plan_snapshot_invalidations(
            event, None, generated_occurrence=generated_occurrence
        )
        admitted = snapshot.event if snapshot is not None else event
        return admitted, self._record_dependency_event_for_packets(
            event=admitted, packet_refs=packet_refs, updates=tuple(updates), snapshot=snapshot
        )

    @_owner_transactional
    def apply_institutional_event_intake(
        self,
        packet_ref: str,
        intake_result_ref: ArtifactRef,
        *,
        expected_tenant_id: str | None = None,
        expected_cell_id: str | None = None,
    ) -> tuple[DecisionValidityEvaluation, ...]:
        """Apply replayed facts only when packet, authenticated caller, and policy scopes bind."""
        state = self._state.load_packet(packet_ref)
        if state is None or state.owner is None:
            raise ValueError("decision_institutional_packet_owner_not_established")
        payload = self._load_packet_payload(packet_ref)
        run_id = payload.get("run_id")
        if not isinstance(run_id, str) or not run_id:
            raise ValueError("decision_institutional_packet_run_not_established")
        tenant_id = state.owner.scope[0]
        if expected_tenant_id is not None and state.owner.scope[0] != expected_tenant_id:
            raise ValueError("decision_institutional_authenticated_tenant_mismatch")
        if expected_cell_id is not None and state.owner.scope[1] != expected_cell_id:
            raise ValueError("decision_institutional_authenticated_cell_mismatch")
        state = self._require_current_packet_head(
            packet_ref,
            tenant_id=tenant_id,
            run_id=run_id,
        )
        if (
            intake_result_ref.kind != "runtime.quality.institutional_event_intake"
            or intake_result_ref.media_type != "application/json"
            or intake_result_ref.manifest_profile_sha256 is None
            or not self._store.verify(intake_result_ref).ok
        ):
            raise ValueError("decision_institutional_intake_ref_unavailable")
        reader = self._institutional_event_intake_reader
        if reader is None:
            raise ValueError("decision_institutional_intake_reader_not_configured")
        try:
            intake = reader.read_verified_intake(intake_result_ref)
        except Exception as exc:
            raise ValueError("decision_institutional_intake_not_verified") from exc
        if intake.result_ref != intake_result_ref:
            raise ValueError("decision_institutional_intake_readback_mismatch")
        if (intake.request.scope.tenant_id, intake.request.scope.cell_id) != state.owner.scope:
            raise ValueError("decision_institutional_intake_owner_scope_mismatch")
        envelope = _load_envelope(payload)
        if envelope is None or envelope.policy_ref is None:
            raise ValueError("decision_institutional_policy_scope_not_established")
        if intake.request.scope.policy_ref != envelope.policy_ref:
            raise ValueError("decision_institutional_policy_scope_mismatch")
        policy_dependencies = [
            dependency
            for section in (
                envelope.normative_basis,
                envelope.data_basis,
                envelope.knowledge_basis,
                envelope.transportability_basis,
            )
            for dependency in section.dependencies
            if dependency.kind is DecisionDependencyKind.POLICY_SPEC
            and dependency.artifact_id == str(envelope.policy_ref.artifact_id)
        ]
        if len(policy_dependencies) != 1 or policy_dependencies[0].key not in state.dependency_keys:
            raise ValueError("decision_institutional_policy_dependency_not_established")
        dependency_key = policy_dependencies[0].key
        dependency = self._state.load_dependency(dependency_key)
        if dependency is None or packet_ref not in dependency.packet_refs:
            raise ValueError("decision_institutional_policy_dependency_not_registered")
        # Resolve all revisions before applying any lifecycle effects. A
        # withdrawal is relevant here only when the replayed predecessor is
        # itself an admitted harm signal, including a corrected one.
        harm_rows: list[tuple[AdmittedInstitutionalEventView, InstitutionalHarmSignalFact]] = []
        for row in intake.active_events:
            if row.fact.kind == "harm_signal":
                harm_rows.append((row, row.fact))
                continue
            if row.fact.kind != "withdrawal":
                raise ValueError("decision_institutional_event_kind_not_supported")
            target_ref = row.fact.target_event_ref
            predecessors = [item for item in intake.events if item.event_ref == target_ref]
            if (
                len(predecessors) != 1
                or predecessors[0].fact.kind != "harm_signal"
                or predecessors[0].event.scope != row.event.scope
                or predecessors[0].event.source_id != row.event.source_id
                or predecessors[0].event.sequence >= row.event.sequence
                or target_ref.manifest_profile_sha256 is None
                or not self._store.verify(target_ref).ok
            ):
                raise ValueError("decision_institutional_event_kind_not_supported")
            harm_rows.append((row, predecessors[0].fact))

        evaluations: dict[str, DecisionValidityEvaluation] = {}

        def _apply(event: DecisionDependencyEvent) -> None:
            affected_packet_refs = list(
                dict.fromkeys(
                    ref
                    for key in event.dependency_keys
                    for edge in [self._state.load_dependency(key)]
                    if edge is not None
                    for ref in edge.packet_refs
                )
            )
            for evaluation in self._record_dependency_event_for_packets(
                event=event,
                packet_refs=affected_packet_refs,
            ):
                evaluations[evaluation.decision_packet_ref or packet_ref] = evaluation

        for row, prior_signal in harm_rows:
            fact = row.fact
            if row.event.scope.policy_ref != envelope.policy_ref:
                raise ValueError("decision_institutional_harm_scope_mismatch")
            if (
                row.event_ref.manifest_profile_sha256 is None
                or not self._store.verify(row.event_ref).ok
            ):
                raise ValueError("decision_institutional_harm_event_ref_unavailable")
            if fact.kind == "withdrawal":
                event_id = _institutional_event_key(
                    "harm_withdrawal", policy_ref=envelope.policy_ref, event_ref=row.event_ref
                )
                _apply(
                    DecisionDependencyEvent(
                        event_id=event_id,
                        dedupe_key=event_id,
                        occurred_at=row.event.effective_at,
                        trigger_type=DecisionTriggerType.EXPERT_REVIEW,
                        status=DecisionValidityStatus.REQUIRES_HUMAN_REVIEW,
                        reason="institutional_harm_withdrawal_requires_owner_review",
                        dependency_keys=[dependency_key],
                        source_ref=str(row.event_ref.artifact_id),
                        payload={
                            "institutional_event_ref": row.event_ref.model_dump(mode="json"),
                            "withdrawn_event_ref": fact.target_event_ref.model_dump(mode="json"),
                            "policy_ref": envelope.policy_ref.model_dump(mode="json"),
                            "signal_id": prior_signal.signal_id,
                            "response_owner_id": prior_signal.response_owner_id,
                            "review_by": prior_signal.review_by.isoformat(),
                            "issued_at": row.event.issued_at.isoformat(),
                            "received_at": row.event.received_at.isoformat(),
                            "effective_at": row.event.effective_at.isoformat(),
                        },
                    )
                )
                continue
            severity = getattr(fact, "severity", None)
            response_owner_id = getattr(fact, "response_owner_id", None)
            review_by = getattr(fact, "review_by", None)
            if (
                severity not in {"serious", "critical"}
                or not isinstance(response_owner_id, str)
                or not response_owner_id
                or not isinstance(review_by, datetime)
                or review_by.utcoffset() is None
            ):
                raise ValueError("decision_institutional_harm_signal_not_admissible")
            event_id = _institutional_event_key(
                "harm_signal",
                policy_ref=envelope.policy_ref,
                event_ref=row.event_ref,
            )
            _apply(
                DecisionDependencyEvent(
                    event_id=event_id,
                    dedupe_key=event_id,
                    occurred_at=row.event.effective_at,
                    trigger_type=DecisionTriggerType.EXPERT_REVIEW,
                    status=DecisionValidityStatus.REQUIRES_HUMAN_REVIEW,
                    reason="verified_institutional_harm_signal_requires_owner_review",
                    dependency_keys=[dependency_key],
                    source_ref=str(row.event_ref.artifact_id),
                    payload={
                        "institutional_event_ref": row.event_ref.model_dump(mode="json"),
                        "policy_ref": envelope.policy_ref.model_dump(mode="json"),
                        "signal_id": fact.signal_id,
                        "severity": severity,
                        "concern_code": fact.concern_code,
                        "response_owner_id": response_owner_id,
                        "review_by": review_by.isoformat(),
                        "effective_at": row.event.effective_at.isoformat(),
                        "received_at": row.event.received_at.isoformat(),
                    },
                )
            )
        for refusal in intake.refused:
            if refusal.candidate_kind != "unverified_harm_signal":
                continue
            if (
                refusal.event_ref.manifest_profile_sha256 is None
                or not self._store.verify(refusal.event_ref).ok
            ):
                raise ValueError("decision_institutional_refusal_ref_unavailable")
            event_id = _institutional_event_key(
                "unverified_harm_signal",
                policy_ref=envelope.policy_ref,
                event_ref=refusal.event_ref,
            )
            _apply(
                DecisionDependencyEvent(
                    event_id=event_id,
                    dedupe_key=event_id,
                    occurred_at=refusal.received_at or utc_now(),
                    trigger_type=DecisionTriggerType.EXPERT_REVIEW,
                    status=DecisionValidityStatus.WARNING,
                    reason="unverified_institutional_harm_signal_warning_only",
                    dependency_keys=[dependency_key],
                    source_ref=str(refusal.event_ref.artifact_id),
                    payload={
                        "candidate_kind": refusal.candidate_kind,
                        "source_id": refusal.source_id,
                        "sequence": refusal.sequence,
                        "refusal_reason": refusal.reason,
                        "received_at": _serialize_datetime(refusal.received_at),
                        "declared_response_owner_id": refusal.declared_response_owner_id,
                        "declared_review_by": _serialize_datetime(refusal.declared_review_by),
                        "institutional_event_ref": refusal.event_ref.model_dump(mode="json"),
                        "policy_ref": envelope.policy_ref.model_dump(mode="json"),
                        "authority_status": "unverified_warning_only",
                    },
                )
            )
        if intake.transition_status == "limited":
            event_id = _institutional_event_key(
                "limited_intake",
                policy_ref=envelope.policy_ref,
                event_ref=intake_result_ref,
            )
            _apply(
                DecisionDependencyEvent(
                    event_id=event_id,
                    dedupe_key=event_id,
                    occurred_at=intake.request.known_at,
                    trigger_type=DecisionTriggerType.EXPERT_REVIEW,
                    status=DecisionValidityStatus.WARNING,
                    reason="institutional_event_intake_coverage_limited",
                    dependency_keys=[dependency_key],
                    source_ref=str(intake_result_ref.artifact_id),
                    payload={
                        "intake_result_ref": intake_result_ref.model_dump(mode="json"),
                        "policy_ref": envelope.policy_ref.model_dump(mode="json"),
                        "transition_status": intake.transition_status,
                        "authority_status": "incomplete_source_coverage",
                    },
                )
            )
        return tuple(evaluations.values())

    def _plan_snapshot_invalidations(
        self,
        event: DecisionDependencyEvent,
        selected_input: InputRef | None,
        *,
        generated_occurrence: bool = False,
    ) -> tuple[_SnapshotInvalidation | None, list[_DecisionDependencyIndex]]:
        """Keep invalidations of immutable inputs even if the reader arrives later."""
        previous = self._state.snapshot_delivery(event.dedupe_key)
        if previous is not None:
            # The HTTP adapter creates a delivery ID and a clock when none was supplied.
            # Neither a changed status nor a removed key may sidestep this comparison.
            transport = {"recorded_at", "event_id"}
            if generated_occurrence:
                transport.add("occurred_at")
            if (
                previous.generated_occurrence != generated_occurrence
                or previous.selected_input != selected_input
                or previous.event.model_dump(mode="json", exclude=transport)
                != event.model_dump(mode="json", exclude=transport)
            ):
                raise ValueError("decision_validity_dependency_event_conflict")
            event = previous.event
        if (
            event.trigger_type != DecisionTriggerType.DATA_INVALIDATION
            or event.status != DecisionValidityStatus.STALE
        ):
            return None, []
        scope = self._state.artifact_owner_scope()
        prior_id = self._state.load_dedupe_event_id(event.dedupe_key)
        updates: list[_DecisionDependencyIndex] = []
        selected: _SnapshotInvalidation | None = None
        for key in dict.fromkeys(event.dependency_keys):
            artifact = _immutable_snapshot_id(key)
            if artifact is None:
                continue
            selected = previous or _SnapshotInvalidation(
                event=event,
                selected_input=selected_input,
                generated_occurrence=generated_occurrence,
            )
            row = self._state.load_dependency_index(key, owner_scope=scope)
            if row is None:
                row = _DecisionDependencyIndex(
                    dependency_key=key,
                    dependency_kind=DecisionDependencyKind.DATA_SNAPSHOT,
                    artifact_id=artifact,
                )
            if (
                row.dependency_kind != DecisionDependencyKind.DATA_SNAPSHOT
                or row.artifact_id != artifact
            ):
                raise ValueError("decision_dependency_owner_identity_mismatch")
            existing = next(
                (
                    item
                    for item in row.invalidations
                    if item.event.dedupe_key == event.dedupe_key
                    or item.event.event_id == event.event_id
                ),
                None,
            )
            if existing is not None:
                if existing != selected:
                    raise ValueError("decision_validity_dependency_event_conflict")
                continue
            if prior_id is not None:
                raise ValueError("decision_validity_snapshot_scope_not_established")
            updates.append(
                row.model_copy(
                    update={
                        "invalidations": (*row.invalidations, selected),
                        "updated_at": utc_now(),
                    }
                )
            )
        return selected, updates

    def _snapshot_invalidations(
        self,
        dependency_keys: list[str],
        selected_packet_ref: ArtifactRef | None,
    ) -> list[DecisionDependencyEvent]:
        """Resolve existing restrictions before publishing the first evaluation."""
        events: list[DecisionDependencyEvent] = []
        pending: tuple[_SnapshotInvalidation, ...] | None = None
        for key in dependency_keys:
            artifact = _immutable_snapshot_id(key)
            if artifact is None:
                continue
            if pending is None:
                pending = self._state.list_pending_snapshots()
            row = self._state.load_dependency_index(
                key, owner_scope=self._state.artifact_owner_scope()
            )
            if (
                row is not None
                and row.invalidations
                and (
                    row.dependency_kind != DecisionDependencyKind.DATA_SNAPSHOT
                    or row.artifact_id != artifact
                )
            ):
                raise ValueError("decision_dependency_owner_identity_mismatch")
            restrictions = [item for item in pending if key in item.event.dependency_keys]
            if row is not None:
                restrictions.extend(row.invalidations)
            selected = None
            if any(item.selected_input is not None for item in restrictions):
                if selected_packet_ref is None:
                    raise ValueError("decision_validity_snapshot_profile_not_established")
                manifest = self._store.get_manifest(selected_packet_ref)
                edges = [edge for edge in manifest.inputs if edge.role == "input.data_snapshot_ref"]
                if (
                    len(edges) != 1
                    or str(edges[0].artifact_id) != artifact
                    or edges[0].manifest_profile_sha256 is None
                ):
                    raise ValueError("decision_validity_snapshot_profile_not_established")
                selected = edges[0]
            for item in restrictions:
                if (
                    key not in item.event.dependency_keys
                    or item.event.trigger_type != DecisionTriggerType.DATA_INVALIDATION
                    or item.event.status != DecisionValidityStatus.STALE
                    or (
                        item.selected_input is not None
                        and (
                            str(item.selected_input.artifact_id) != artifact
                            or item.selected_input.role != "input.data_snapshot_ref"
                            or item.selected_input.manifest_profile_sha256 is None
                        )
                    )
                ):
                    raise ValueError("decision_validity_snapshot_scope_not_established")
                if item.selected_input is None or selected == item.selected_input:
                    events.append(item.event)
        return _dedupe_events(events)

    def _record_late_invalidations(
        self,
        packet_ref: str,
        state: _DecisionPacketState,
        events: list[DecisionDependencyEvent],
    ) -> DecisionValidityEvaluation:
        completed = {row.triggered_by_event_id for row in state.transition_history}
        for event in events:
            if event.event_id not in completed:
                self._apply_event_to_packet(packet_ref=packet_ref, event=event)
        return self.read_current_projection(packet_ref)

    def _record_dependency_event_for_packets(
        self,
        *,
        event: DecisionDependencyEvent,
        packet_refs: list[str],
        updates: tuple[_DecisionDependencyIndex, ...] = (),
        snapshot: _SnapshotInvalidation | None = None,
    ) -> list[DecisionValidityEvaluation]:
        completed: set[str] = set()
        for packet_ref in packet_refs:
            packet = self._state.load_packet(packet_ref)
            if packet is None:
                raise ValueError("decision_validity_dependency_packet_unresolved")
            prior = next(
                (row for row in packet.lifecycle_events if row.event_id == event.event_id), None
            )
            if prior is None:
                continue
            if prior.model_dump(mode="json", exclude={"recorded_at"}) != event.model_dump(
                mode="json", exclude={"recorded_at"}
            ):
                raise ValueError("decision_validity_dependency_event_conflict")
            if any(
                transition.triggered_by_event_id == event.event_id
                for transition in packet.transition_history
            ):
                completed.add(packet_ref)
        # Admit the immutable restriction only after checking every member.
        # If an application stops here, a retry will resume its remaining packets.
        if self._state.load_dedupe_event_id(event.dedupe_key):
            if snapshot is not None:
                self._state.clear_pending_snapshot(event.dedupe_key)
            return [self.ensure_evaluation(packet_ref) for packet_ref in packet_refs]
        if snapshot is not None:
            self._state.begin_snapshot_delivery(snapshot)
        for row in updates:
            self._state.save_dependency(row, owner_scope=self._state.artifact_owner_scope())

        if event.trigger_type == DecisionTriggerType.CONTEXT_PROFILE_DRIFT:
            get_operational_monitor().record_alert(
                alert_type="drift",
                severity="warn",
                details={
                    "dependency_keys": list(event.dependency_keys),
                    "event_id": event.event_id,
                },
            )
        evaluations: list[DecisionValidityEvaluation] = []
        for packet_ref in packet_refs:
            evaluation = (
                self.read_current_projection(packet_ref)
                if packet_ref in completed
                else self._apply_event_to_packet(packet_ref=packet_ref, event=event)
            )
            evaluations.append(evaluation)
        if snapshot is None:
            self._state.save_dedupe_event_id(event.dedupe_key, event.event_id)
        else:
            self._state.finish_snapshot_delivery(snapshot)
        return evaluations

    @_owner_transactional
    def apply_completed_hte_source_validity_event(
        self, *, event: DecisionDependencyEvent
    ) -> tuple[DecisionValidityEvaluation, ...]:
        """Apply Runtime's admitted HTE completion and return its historical outcomes.

        Args:
            event: The event reconstructed by Runtime from its selected completion row.

        Returns:
            The durable evaluation of each target in the original application order.
        """
        source_run_id = event.payload.get("source_run_id")
        if (
            type(source_run_id) is not str
            or not source_run_id
            or event.dependency_keys != [f"hte_completed_source_run:{source_run_id}"]
            or event.trigger_type != DecisionTriggerType.METRIC_INVALIDATION
            or event.status != DecisionValidityStatus.STALE
            or event.reason != "completed_hte_source_owner_selection_updated"
            or not event.event_id
            or not event.dedupe_key
            or not event.source_ref
        ):
            raise ValueError("completed_hte_validity_event_not_established")

        application = self._state.load_completed_hte_application(event.dedupe_key)
        if application is None:
            dependency_key = event.dependency_keys[0]
            dependency = self._state.load_dependency(dependency_key)
            if dependency is not None and (
                dependency.dependency_key != dependency_key
                or dependency.dependency_kind != DecisionDependencyKind.ECONOMETRIC_EVIDENCE
            ):
                raise RuntimeError("completed_hte_validity_dependency_not_established")
            application = _CompletedHteValidityApplication(
                event=event,
                packet_refs=tuple(dict.fromkeys(dependency.packet_refs)) if dependency else (),
            )
            self._state.save_completed_hte_application(application)
        elif self._hte_event_bytes(
            application.event, exclude_recorded_at=True
        ) != self._hte_event_bytes(event, exclude_recorded_at=True):
            raise ValueError("completed_hte_validity_event_conflict")

        evaluations: list[DecisionValidityEvaluation] = []
        for packet_ref in application.packet_refs:
            evaluation = self._read_completed_hte_target(
                packet_ref=packet_ref, event=application.event
            )
            if evaluation is None:
                self._apply_event_to_packet(
                    packet_ref=packet_ref,
                    event=application.event,
                    bind_hte_evaluation=True,
                )
                evaluation = self._read_completed_hte_target(
                    packet_ref=packet_ref, event=application.event
                )
                if evaluation is None:
                    raise RuntimeError("completed_hte_validity_target_not_established")
            evaluations.append(evaluation)
        return tuple(evaluations)

    @staticmethod
    def _hte_event_bytes(
        event: DecisionDependencyEvent, *, exclude_recorded_at: bool = False
    ) -> bytes:
        return to_canonical_bytes(
            event.model_dump(mode="json", exclude={"recorded_at"} if exclude_recorded_at else None),
            CanonSpec(),
        )

    def _read_completed_hte_target(
        self, *, packet_ref: str, event: DecisionDependencyEvent
    ) -> DecisionValidityEvaluation | None:
        state = self._state.load_packet(packet_ref)
        if state is None or state.packet_ref != packet_ref:
            raise RuntimeError("completed_hte_validity_target_not_established")
        recorded_events = [row for row in state.lifecycle_events if row.event_id == event.event_id]
        transitions = [
            row for row in state.transition_history if row.triggered_by_event_id == event.event_id
        ]
        selected_ref = state.hte_transition_evaluations.get(event.event_id)
        pending = state.hte_pending_transitions.get(event.event_id)
        if recorded_events and (
            len(recorded_events) != 1
            or self._hte_event_bytes(recorded_events[0]) != self._hte_event_bytes(event)
        ):
            raise RuntimeError("completed_hte_validity_target_event_conflict")
        if not recorded_events and not transitions and selected_ref is None and pending is None:
            return None
        if (
            not recorded_events
            or len(transitions) + int(pending is not None) != 1
            or selected_ref is None
        ):
            raise RuntimeError("completed_hte_validity_target_transition_unresolved")
        transition = pending if pending is not None else transitions[0]
        if (
            transition.packet_ref != packet_ref
            or transition.decision_lineage_key != state.decision_lineage_key
            or transition.triggered_by_event_id != event.event_id
            or transition.reason != event.reason
            or transition.evaluation_ref != str(selected_ref.artifact_id)
            or selected_ref.kind != "scientist.decision_validity_evaluation"
            or selected_ref.media_type != "application/json"
            or selected_ref.manifest_profile_sha256 is None
        ):
            raise RuntimeError("completed_hte_validity_target_transition_unresolved")
        try:
            manifest = self._store.get_manifest(selected_ref)
            evaluation = DecisionValidityEvaluation.model_validate(
                read_core_json_artifact(self._store, selected_ref).value
            )
        except _DECISION_VALIDITY_ARTIFACT_LOAD_ERRORS + (KeyError,) as exc:
            raise RuntimeError("completed_hte_validity_target_evaluation_unresolved") from exc
        if (
            manifest.artifact_schema
            != SchemaInfo(
                name=_DECISION_VALIDITY_EVALUATION_SCHEMA,
                version=_DECISION_VALIDITY_EVALUATION_SCHEMA_VERSION,
            )
            or manifest.inputs
            != [InputRef(artifact_id=ArtifactID.model_validate(packet_ref), role="decision_packet")]
            or evaluation.schema_version != _DECISION_VALIDITY_EVALUATION_SCHEMA_VERSION
            or evaluation.decision_packet_ref != packet_ref
            or evaluation.decision_lineage_key != transition.decision_lineage_key
            or evaluation.status != transition.current_status
            or evaluation.review_required != transition.review_required
            or any(
                trigger not in evaluation.triggers for trigger in _trigger_records_from_event(event)
            )
        ):
            raise RuntimeError("completed_hte_validity_target_evaluation_unresolved")
        if pending is not None:
            pending_transitions = dict(state.hte_pending_transitions)
            del pending_transitions[event.event_id]
            self._state.save_packet(
                state.model_copy(
                    update={
                        "transition_history": [*state.transition_history, transition],
                        "last_transition_at": max(
                            transition.occurred_at,
                            state.last_transition_at or transition.occurred_at,
                        ),
                        "hte_pending_transitions": pending_transitions,
                    }
                )
            )
        return evaluation

    @_owner_transactional
    def mark_packet_trigger(
        self,
        *,
        packet_ref: str,
        trigger: DecisionTriggerRecord,
    ) -> DecisionValidityEvaluation:
        state = self._state.load_packet(packet_ref)
        dependency_keys = (
            [trigger.dependency_key]
            if trigger.dependency_key
            else list(state.dependency_keys)
            if state is not None
            else []
        )
        event = DecisionDependencyEvent(
            event_id=uuid.uuid4().hex,
            dedupe_key=_build_event_dedupe_key(
                trigger=trigger,
                dependency_keys=dependency_keys,
                packet_ref=packet_ref,
            ),
            trigger_type=trigger.trigger_type,
            status=trigger.status,
            reason=trigger.reason,
            dependency_keys=dependency_keys,
            source_ref=trigger.source_ref,
            payload=dict(trigger.details),
        )
        if self._state.load_dedupe_event_id(event.dedupe_key):
            return self.ensure_evaluation(packet_ref)
        self._state.save_dedupe_event_id(event.dedupe_key, event.event_id)
        return self._apply_event_to_packet(packet_ref=packet_ref, event=event)

    @_owner_transactional
    def backfill_packet(self, packet_ref: str) -> DecisionValidityEvaluation:
        payload = self._load_packet_payload(packet_ref)
        evaluation = self.ensure_evaluation(packet_ref, packet_payload=payload, force=True)
        if _load_envelope(payload) is None:
            trigger = DecisionTriggerRecord(
                trigger_type=DecisionTriggerType.LEGACY_PACKET,
                status=DecisionValidityStatus.WARNING,
                reason="legacy_packet_missing_validity_envelope",
            )
            evaluation = self.mark_packet_trigger(packet_ref=packet_ref, trigger=trigger)
        return evaluation

    def _apply_event_to_packet(
        self,
        *,
        packet_ref: str,
        event: DecisionDependencyEvent,
        bind_hte_evaluation: bool = False,
    ) -> DecisionValidityEvaluation:
        state = self._state.load_packet(packet_ref)
        if state is None:
            self.ensure_evaluation(packet_ref)
            state = self._state.load_packet(packet_ref)
        if state is None:
            payload = self._load_packet_payload(packet_ref)
            envelope = _load_envelope(payload)
            lineage_key = envelope.decision_lineage_key if envelope is not None else packet_ref
            dependency_keys = envelope.dependency_keys() if envelope is not None else []
            state = _DecisionPacketState(
                packet_ref=packet_ref,
                decision_lineage_key=lineage_key,
                dependency_keys=dependency_keys,
            )
        previous_status = state.current_status
        previous_evaluation_ref = state.evaluation_ref
        sticky = list(state.sticky_triggers if state is not None else [])
        triggers = _trigger_records_from_event(event)
        sticky = _dedupe_trigger_records([*sticky, *triggers])
        lifecycle_events = _dedupe_events([*state.lifecycle_events, event])
        lifecycle_jobs = list(state.lifecycle_jobs)
        job_key = hashlib.sha256(
            f"{packet_ref}\0{event.event_id}\0evaluation".encode()
        ).hexdigest()[:24]
        lifecycle_jobs.append(
            DecisionLifecycleJob(
                job_id=f"decision_eval_{job_key}",
                job_kind="evaluation",
                packet_ref=packet_ref,
                decision_lineage_key=state.decision_lineage_key,
                state="completed",
                reason=event.reason,
                scheduled_for=event.occurred_at,
                trigger_event_id=event.event_id,
                completed_at=utc_now(),
                payload={"dependency_keys": list(event.dependency_keys)},
            )
        )
        state = state.model_copy(
            update={
                "sticky_triggers": sticky,
                "lifecycle_events": lifecycle_events,
                "lifecycle_jobs": _dedupe_jobs(lifecycle_jobs),
            }
        )
        if bind_hte_evaluation:
            evaluation = self._compute_evaluation(
                packet_ref=packet_ref,
                packet_payload=self._load_packet_payload(packet_ref),
                current_state=state,
            )
            self._persist_evaluation(
                packet_ref=packet_ref,
                evaluation=evaluation,
                sticky_triggers=sticky,
                hte_target=_CompletedHteTarget(packet=state, event=event),
            )
            # The HTE fan-out owner reopens this selection and completes its
            # transition before it can advance to the next target or acknowledge.
            return evaluation
        self._state.save_packet(state)
        evaluation = self.ensure_evaluation(packet_ref, force=True)
        refreshed_state = self._state.load_packet(packet_ref)
        self._record_transition(
            packet_ref=packet_ref,
            decision_lineage_key=evaluation.decision_lineage_key,
            previous_status=previous_status,
            current_status=evaluation.status,
            reason=event.reason,
            event_id=event.event_id,
            review_required=evaluation.review_required,
            evaluation_ref=(
                refreshed_state.evaluation_ref
                if refreshed_state is not None
                else previous_evaluation_ref
            ),
        )
        return evaluation

    def _mark_superseded(
        self,
        *,
        packet_ref: str,
        superseded_by_ref: str,
        lineage_key: str,
        custody_event: DecisionDependencyEvent | None = None,
    ) -> DecisionValidityEvaluation:
        current = self.ensure_evaluation(packet_ref)
        state = self._state.load_packet(packet_ref)
        if state is None:
            raise ValueError("decision_validity_predecessor_missing")
        if custody_event is not None and any(
            transition.triggered_by_event_id == custody_event.event_id
            for transition in state.transition_history
        ):
            if state.superseded_by_ref != superseded_by_ref:
                raise ValueError("local_decision_custody_supersession_conflict")
            return current
        trigger = DecisionTriggerRecord(
            trigger_type=DecisionTriggerType.SUPERSEDED,
            status=DecisionValidityStatus.SUPERSEDED,
            reason=f"superseded_by:{superseded_by_ref}",
            source_ref=superseded_by_ref,
            details={"superseded_by_ref": superseded_by_ref},
        )
        scoped_triggers = _trigger_records_from_event(custody_event) if custody_event else []
        status = DecisionValidityStatus.SUPERSEDED
        if custody_event is not None:
            status = _max_status(current.status, status)
        updated = current.model_copy(
            update={
                "status": status,
                "evaluated_at": utc_now(),
                "reasons": _dedupe_strings(
                    [*current.reasons, trigger.reason, *(row.reason for row in scoped_triggers)]
                ),
                "triggers": _dedupe_trigger_records([*current.triggers, trigger, *scoped_triggers]),
                "review_required": _is_review_required_status(status),
                "recommended_action": _recommended_action(status),
                "superseded_by_ref": superseded_by_ref,
                "decision_lineage_key": lineage_key,
            }
        )
        self._persist_evaluation(
            packet_ref=packet_ref,
            evaluation=updated,
            sticky_triggers=_dedupe_trigger_records([*state.sticky_triggers, *scoped_triggers]),
            custody_event=custody_event,
        )
        return updated

    def _persist_evaluation(
        self,
        *,
        packet_ref: str,
        evaluation: DecisionValidityEvaluation,
        sticky_triggers: list[DecisionTriggerRecord],
        monitoring_contract_ref: str | None = None,
        hte_target: _CompletedHteTarget | None = None,
        packet_owner: _DecisionPacketOwner | None = None,
        registration_events: tuple[DecisionDependencyEvent, ...] = (),
        custody_event: DecisionDependencyEvent | None = None,
    ) -> ArtifactRef:
        packet_artifact_id = ArtifactID.model_validate(packet_ref)
        options = ArtifactWriteOptions(
            kind="scientist.decision_validity_evaluation",
            media_type="application/json",
            schema=SchemaInfo(
                name=_DECISION_VALIDITY_EVALUATION_SCHEMA,
                version=_DECISION_VALIDITY_EVALUATION_SCHEMA_VERSION,
            ),
            inputs=[InputRef(artifact_id=packet_artifact_id, role="decision_packet")],
        )
        payload = evaluation.model_dump(mode="json")
        if hte_target is not None:
            evaluation_ref = self._store.put_json(payload, options, return_selected_profile=True)
            if evaluation_ref.manifest_profile_sha256 is None:
                raise RuntimeError("completed_hte_validity_target_evaluation_unresolved")
        else:
            evaluation_ref = self._store.put_json(payload, options)
        state = hte_target.packet if hte_target is not None else self._state.load_packet(packet_ref)
        dependency_keys = list(evaluation.dependency_keys)
        if state is not None and not dependency_keys:
            dependency_keys = list(state.dependency_keys)
        events = list(state.lifecycle_events) if state is not None else []
        transitions = list(state.transition_history) if state is not None else []
        last_transition_at = state.last_transition_at if state is not None else None
        for event in registration_events:
            events.append(event)
            last_transition_at = evaluation.evaluated_at
            transitions.append(
                DecisionValidityTransition(
                    transition_id=f"decision_transition_{uuid.uuid4().hex[:12]}",
                    packet_ref=packet_ref,
                    decision_lineage_key=evaluation.decision_lineage_key,
                    previous_status=None,
                    current_status=evaluation.status,
                    reason=event.reason,
                    occurred_at=last_transition_at,
                    triggered_by_event_id=event.event_id,
                    evaluation_ref=str(evaluation_ref.artifact_id),
                    review_required=evaluation.review_required,
                )
            )
        if custody_event is not None:
            assert state is not None
            events = _dedupe_events([*events, custody_event])
            last_transition_at = custody_event.recorded_at
            transitions.append(
                DecisionValidityTransition(
                    transition_id=f"decision_transition_{uuid.uuid4().hex[:12]}",
                    packet_ref=packet_ref,
                    decision_lineage_key=evaluation.decision_lineage_key,
                    previous_status=state.current_status,
                    current_status=evaluation.status,
                    reason=custody_event.reason,
                    occurred_at=last_transition_at,
                    triggered_by_event_id=custody_event.event_id,
                    evaluation_ref=str(evaluation_ref.artifact_id),
                    review_required=evaluation.review_required,
                )
            )
        hte_evaluations = state.hte_transition_evaluations if state is not None else {}
        hte_pending = state.hte_pending_transitions if state is not None else {}
        if hte_target is not None:
            event = hte_target.event
            if event.event_id in hte_evaluations or event.event_id in hte_pending:
                raise RuntimeError("completed_hte_validity_target_transition_conflict")
            hte_evaluations = {**hte_evaluations, event.event_id: evaluation_ref}
            hte_pending = {
                **hte_pending,
                event.event_id: DecisionValidityTransition(
                    transition_id=f"decision_transition_{uuid.uuid4().hex[:12]}",
                    packet_ref=packet_ref,
                    decision_lineage_key=evaluation.decision_lineage_key,
                    previous_status=hte_target.packet.current_status,
                    current_status=evaluation.status,
                    reason=event.reason,
                    occurred_at=evaluation.evaluated_at,
                    triggered_by_event_id=event.event_id,
                    evaluation_ref=str(evaluation_ref.artifact_id),
                    review_required=evaluation.review_required,
                ),
            }
        packet_state = _DecisionPacketState(
            packet_ref=packet_ref,
            decision_lineage_key=evaluation.decision_lineage_key,
            owner=packet_owner if packet_owner is not None else (state.owner if state else None),
            current_status=evaluation.status,
            last_checked_at=evaluation.evaluated_at,
            evaluation_ref=str(evaluation_ref.artifact_id),
            reasons=list(evaluation.reasons),
            active_triggers=list(evaluation.triggers),
            sticky_triggers=sticky_triggers,
            dependency_keys=dependency_keys,
            review_required=evaluation.review_required,
            supersedes_decision_ref=evaluation.supersedes_decision_ref,
            superseded_by_ref=evaluation.superseded_by_ref,
            monitoring_contract_ref=(
                monitoring_contract_ref
                if monitoring_contract_ref is not None
                else (state.monitoring_contract_ref if state is not None else None)
            ),
            latest_monitoring_report_ref=(
                state.latest_monitoring_report_ref if state is not None else None
            ),
            latest_compare_report_ref=(
                state.latest_compare_report_ref if state is not None else None
            ),
            latest_reissue_plan_ref=(state.latest_reissue_plan_ref if state is not None else None),
            monitoring_consent_binding=(
                state.monitoring_consent_binding if state is not None else None
            ),
            lifecycle_events=events,
            transition_history=transitions,
            lifecycle_jobs=list(state.lifecycle_jobs) if state is not None else [],
            last_transition_at=last_transition_at,
            hte_transition_evaluations=hte_evaluations,
            hte_pending_transitions=hte_pending,
        )
        self._state.save_packet(packet_state)
        return evaluation_ref

    @_owner_transactional
    def update_feedback_refs(
        self,
        packet_ref: str,
        *,
        monitoring_contract_ref: str | None = None,
        monitoring_report_ref: str | None = None,
        compare_report_ref: str | None = None,
        reissue_plan_ref: str | None = None,
    ) -> None:
        state = self._state.load_packet(packet_ref)
        if state is None:
            self.ensure_evaluation(packet_ref)
            state = self._state.load_packet(packet_ref)
        if state is None:
            return
        self._state.save_packet(
            state.model_copy(
                update={
                    "monitoring_contract_ref": (
                        monitoring_contract_ref
                        if monitoring_contract_ref is not None
                        else state.monitoring_contract_ref
                    ),
                    "latest_monitoring_report_ref": (
                        monitoring_report_ref
                        if monitoring_report_ref is not None
                        else state.latest_monitoring_report_ref
                    ),
                    "latest_compare_report_ref": (
                        compare_report_ref
                        if compare_report_ref is not None
                        else state.latest_compare_report_ref
                    ),
                    "latest_reissue_plan_ref": (
                        reissue_plan_ref
                        if reissue_plan_ref is not None
                        else state.latest_reissue_plan_ref
                    ),
                }
            )
        )

    def get_feedback_refs(self, packet_ref: str) -> dict[str, str | None]:
        state = self._state.load_packet(packet_ref)
        if state is None:
            self.ensure_evaluation(packet_ref)
            state = self._state.load_packet(packet_ref)
        if state is None:
            return {
                "monitoring_contract_ref": None,
                "latest_monitoring_report_ref": None,
                "latest_compare_report_ref": None,
                "latest_reissue_plan_ref": None,
            }
        return {
            "monitoring_contract_ref": state.monitoring_contract_ref,
            "latest_monitoring_report_ref": state.latest_monitoring_report_ref,
            "latest_compare_report_ref": state.latest_compare_report_ref,
            "latest_reissue_plan_ref": state.latest_reissue_plan_ref,
        }

    def _lifecycle_summary(self, packet_ref: str) -> dict[str, Any]:
        state = self._state.load_packet(packet_ref)
        if state is None:
            return {
                "events": [],
                "transitions": [],
                "pending_reviews": [],
                "scheduled_jobs": [],
                "reissue_candidates": [],
                "monitoring_consent": None,
                "latest_transition_at": None,
            }
        pending_reviews = [
            {
                "event_id": event.event_id,
                "trigger_type": event.trigger_type.value,
                "reason": event.reason,
                "occurred_at": event.occurred_at.isoformat(),
            }
            for event in state.lifecycle_events
            if _is_review_required_status(event.status)
        ]
        reissue_candidates = []
        if state.latest_reissue_plan_ref:
            reissue_candidates.append({"artifact_id": state.latest_reissue_plan_ref})
        consent = state.monitoring_consent_binding
        consent_state = None
        if consent is not None:
            consent_status = (
                "revoked"
                if consent.revoked_at is not None
                else "expired"
                if consent.terms.expires_at <= utc_now()
                else "scheduled"
                if consent.cost_assessment_ref is not None
                else "approved_pending_cost"
            )
            consent_state = {
                "status": consent_status,
                "consent_record_ref": consent.consent_record_ref.model_dump(mode="json"),
                "request_digest": consent.request_digest,
                "terms": consent.terms.model_dump(mode="json"),
                "monitoring_contract_ref": (
                    consent.monitoring_contract_ref.model_dump(mode="json")
                    if consent.monitoring_contract_ref is not None
                    else None
                ),
                "cost_assessment_ref": (
                    consent.cost_assessment_ref.model_dump(mode="json")
                    if consent.cost_assessment_ref is not None
                    else None
                ),
                "revocation_record_ref": (
                    consent.revocation_record_ref.model_dump(mode="json")
                    if consent.revocation_record_ref is not None
                    else None
                ),
            }
        return {
            "events": [item.model_dump(mode="json") for item in state.lifecycle_events[-20:]],
            "transitions": [
                item.model_dump(mode="json") for item in state.transition_history[-20:]
            ],
            "pending_reviews": pending_reviews,
            "scheduled_jobs": [item.model_dump(mode="json") for item in state.lifecycle_jobs[-20:]],
            "reissue_candidates": reissue_candidates,
            "monitoring_consent": consent_state,
            "latest_transition_at": _serialize_datetime(state.last_transition_at),
        }

    def _record_transition(
        self,
        *,
        packet_ref: str,
        decision_lineage_key: str,
        previous_status: DecisionValidityStatus | None,
        current_status: DecisionValidityStatus,
        reason: str,
        event_id: str | None,
        review_required: bool,
        evaluation_ref: str | None,
    ) -> None:
        state = self._state.load_packet(packet_ref)
        if state is None:
            return
        latest = state.transition_history[-1] if state.transition_history else None
        if (
            latest is not None
            and latest.current_status == current_status
            and latest.reason == reason
            and latest.triggered_by_event_id == event_id
        ):
            return
        occurred_at = utc_now()
        transition = DecisionValidityTransition(
            transition_id=f"decision_transition_{uuid.uuid4().hex[:12]}",
            packet_ref=packet_ref,
            decision_lineage_key=decision_lineage_key,
            previous_status=previous_status,
            current_status=current_status,
            reason=reason,
            occurred_at=occurred_at,
            triggered_by_event_id=event_id,
            evaluation_ref=evaluation_ref,
            review_required=review_required,
        )
        self._state.save_packet(
            state.model_copy(
                update={
                    "transition_history": [*state.transition_history, transition],
                    "last_transition_at": occurred_at,
                }
            )
        )

    def _completed_hte_dependency_integrity_trigger(
        self,
        *,
        packet_payload: dict[str, Any],
        envelope: DecisionValidityEnvelope,
    ) -> DecisionTriggerRecord | None:
        """Reconcile the scalar HTE projection with its persisted owner basis."""
        basis = envelope.data_basis.summary
        request_selection_trigger = _completed_hte_request_selection_trigger(
            packet_payload=packet_payload,
            envelope=envelope,
        )
        if request_selection_trigger is not None:
            return request_selection_trigger
        if basis.get("completed_hte_source_status") != "selected":
            return None

        requested_source_run_id = basis.get("completed_hte_requested_source_run_id")
        hte_value = packet_payload.get("hte")
        try:
            from polisyos.core.contracts.owned_attempt_anchor import (
                OwnedAttemptAnchorProjectionAssociation,
            )
            from polisyos.core.contracts.runtime import DirectMethodExecutionHTESummary

            association_payload = basis.get("completed_hte_owner_association")
            if not isinstance(hte_value, dict) or not isinstance(association_payload, dict):
                raise ValueError("completed_hte_owner_source_missing")
            summary = DirectMethodExecutionHTESummary.model_validate_json(
                json.dumps(hte_value),
                strict=True,
            )
            association = OwnedAttemptAnchorProjectionAssociation.model_validate_json(
                json.dumps(association_payload),
                strict=True,
            )
            event = association.job_completed_event
            source_run_id = basis.get("completed_hte_source_run_id")
            source_job_id = basis.get("completed_hte_source_job_id")
            source_attempt = basis.get("completed_hte_source_attempt")
            event_id = basis.get("completed_hte_completion_event_id")
            event_payload_sha256 = basis.get("completed_hte_completion_event_payload_sha256")
            if (
                type(source_run_id) is not str
                or not source_run_id
                or type(source_job_id) is not str
                or not source_job_id
                or type(source_attempt) is not int
                or source_attempt < 1
                or type(event_id) is not int
                or event_id < 1
                or type(event_payload_sha256) is not str
                or not event_payload_sha256
                or requested_source_run_id != source_run_id
                or association.run_id != source_run_id
                or association.job_id != source_job_id
                or association.attempt != source_attempt
                or association.outcome_kind != summary.kind
                or event.job_id != source_job_id
                or event.event_id != event_id
                or event.payload_sha256 != event_payload_sha256
                or event.event_type != "job_completed"
                or basis.get("completed_hte_association_status") != association.status
                or basis.get("completed_hte_content_validation_status")
                != association.content_validation_status
                or basis.get("completed_hte_manifest_identity_status")
                != association.manifest_identity_status
                or basis.get("completed_hte_outcome_kind") != summary.kind
                or basis.get("completed_hte_method_profile_id") != summary.method_profile_id
                or basis.get("completed_hte_authority_purpose") != "candidate_method_evidence"
                or basis.get("completed_hte_publication_authorization") != "not_established"
                or basis.get("completed_hte_currentness_status") != "reconciled_at_completed_event"
                or basis.get("completed_hte_limitations") != list(summary.limitations)
            ):
                raise ValueError("completed_hte_owner_source_identity_mismatch")

            summary_digest = hashlib.sha256(
                json.dumps(
                    summary.model_dump(mode="json"),
                    ensure_ascii=False,
                    allow_nan=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
            if association.selected_summary_sha256 != summary_digest:
                raise ValueError("completed_hte_owner_summary_digest_mismatch")

            matching_fields = (
                (summary.owned_attempt_anchor_ref, association.anchor_ref),
                (summary.hte_outcome_ref, association.outcome_ref),
                (summary.source_data_ref, association.source_data_ref),
                (summary.method_result_ref, association.method_result_ref),
                (summary.method_evidence_ref, association.method_evidence_ref),
                (summary.point_result_ref, association.point_result_ref),
                (summary.hte_result_ref, association.hte_result_ref),
                (summary.inference_basis_ref, association.inference_basis_ref),
                (summary.refusal_diagnostic_ref, association.refusal_diagnostic_ref),
                (
                    summary.materialization_binding_ref,
                    association.materialization_binding_ref,
                ),
                (
                    summary.search_uncertainty_task_binding_ref,
                    association.search_uncertainty_task_binding_ref,
                ),
            )
            for summary_ref, association_ref in matching_fields:
                if summary_ref != association_ref:
                    raise ValueError("completed_hte_summary_association_ref_mismatch")

            def artifact_refs(value: object) -> tuple[ArtifactRef, ...]:
                if isinstance(value, ArtifactRef):
                    return (value,)
                if isinstance(value, BaseModel):
                    field_names = getattr(type(value), "model_fields", {})
                    if {"artifact_id", "kind", "media_type"}.issubset(field_names):
                        ref = ArtifactRef.model_validate(
                            {
                                "artifact_id": value.artifact_id,
                                "kind": value.kind,
                                "media_type": value.media_type,
                                "manifest_profile_sha256": getattr(
                                    value,
                                    "manifest_profile_sha256",
                                    None,
                                ),
                            }
                        )
                        if ref.manifest_profile_sha256 is None:
                            raise ValueError("completed_hte_selected_ref_profile_missing")
                        return (ref,)
                    return tuple(
                        ref
                        for field_name in field_names
                        for ref in artifact_refs(getattr(value, field_name))
                    )
                if isinstance(value, (tuple, list)):
                    return tuple(ref for item in value for ref in artifact_refs(item))
                if isinstance(value, dict):
                    return tuple(ref for item in value.values() for ref in artifact_refs(item))
                return ()

            refs_by_identity: dict[tuple[str, str, str, str | None], ArtifactRef] = {}
            for ref in (*artifact_refs(summary), *artifact_refs(association)):
                self._store.get_manifest(ref)
                refs_by_identity[artifact_ref_identity_key(ref)] = ref
            if not refs_by_identity:
                raise ValueError("completed_hte_selected_refs_missing")

            expected: dict[
                str,
                tuple[str | None, DecisionDependencyKind, dict[str, Any]],
            ] = {}
            for identity, ref in refs_by_identity.items():
                artifact_id, kind, media_type, profile_sha256 = identity
                if profile_sha256 is None:
                    raise ValueError("completed_hte_selected_ref_profile_missing")
                key = f"hte_completed_source_artifact:{artifact_id}:{profile_sha256}"
                expected[key] = (
                    artifact_id,
                    DecisionDependencyKind.ECONOMETRIC_EVIDENCE,
                    {
                        "media_type": media_type,
                        "manifest_profile_sha256": profile_sha256,
                        "source_run_id": source_run_id,
                        "source_job_id": source_job_id,
                        "source_attempt": source_attempt,
                        "completed_event_id": event_id,
                        "completed_event_payload_sha256": event_payload_sha256,
                    },
                )
            source_run_key = f"hte_completed_source_run:{source_run_id}"
            expected[source_run_key] = (
                None,
                DecisionDependencyKind.ECONOMETRIC_EVIDENCE,
                {
                    "source_run_id": source_run_id,
                    "source_job_id": source_job_id,
                    "source_attempt": source_attempt,
                    "completed_event_id": event_id,
                    "completed_event_payload_sha256": event_payload_sha256,
                },
            )
            event_key = (
                f"hte_completed_source_event:{source_job_id}:{event_id}:{event_payload_sha256}"
            )
            expected[event_key] = (
                None,
                DecisionDependencyKind.ECONOMETRIC_EVIDENCE,
                {
                    "source_run_id": source_run_id,
                    "source_job_id": source_job_id,
                    "source_attempt": source_attempt,
                    "completed_event_id": event_id,
                    "completed_event_payload_sha256": event_payload_sha256,
                },
            )
            expected_keys = sorted(expected)
            if basis.get("completed_hte_dependency_keys") != expected_keys:
                raise ValueError("completed_hte_dependency_summary_mismatch")
            actual_rows = [
                dependency
                for dependency in envelope.data_basis.dependencies
                if dependency.key.startswith("hte_completed_source_")
            ]
            actual_keys = [dependency.key for dependency in actual_rows]
            if len(actual_rows) != len(expected):
                raise ValueError("completed_hte_dependency_cardinality_mismatch")
            if len(set(actual_keys)) != len(actual_keys):
                raise ValueError("completed_hte_duplicate_dependency_key")
            if set(actual_keys) != set(expected):
                raise ValueError("completed_hte_dependency_key_set_mismatch")
            for dependency in actual_rows:
                artifact_id, kind, metadata = expected[dependency.key]
                if (
                    dependency.kind != kind
                    or dependency.artifact_id != artifact_id
                    or dependency.metadata != metadata
                ):
                    raise ValueError("completed_hte_dependency_binding_mismatch")
        except _DECISION_VALIDITY_ARTIFACT_LOAD_ERRORS:
            return _completed_hte_basis_warning_trigger(
                basis=basis,
                reason="completed_hte_dependency_basis_not_established",
            )
        except (AttributeError, ImportError, KeyError, TypeError, ValueError):
            return _completed_hte_basis_warning_trigger(
                basis=basis,
                reason="completed_hte_dependency_basis_not_established",
            )
        return None

    def _compute_evaluation(
        self,
        *,
        packet_ref: str,
        packet_payload: dict[str, Any],
        current_state: _DecisionPacketState | None,
    ) -> DecisionValidityEvaluation:
        envelope = _load_envelope(packet_payload)
        baseline = _load_baseline(packet_payload)
        sticky_triggers = list(current_state.sticky_triggers) if current_state is not None else []
        superseded_by_ref = current_state.superseded_by_ref if current_state is not None else None

        if envelope is None:
            triggers = _dedupe_trigger_records(
                [
                    DecisionTriggerRecord(
                        trigger_type=DecisionTriggerType.LEGACY_PACKET,
                        status=DecisionValidityStatus.WARNING,
                        reason="legacy_packet_missing_validity_envelope",
                    ),
                    *sticky_triggers,
                ]
            )
            reasons = _dedupe_strings(
                [
                    "legacy_packet_missing_validity_envelope",
                    *(trigger.reason for trigger in sticky_triggers),
                ]
            )
            status = DecisionValidityStatus.WARNING
            for trigger in triggers:
                status = _max_status(status, trigger.status)
            if superseded_by_ref:
                status = DecisionValidityStatus.SUPERSEDED
                superseded_reason = f"superseded_by:{superseded_by_ref}"
                reasons = _dedupe_strings([*reasons, superseded_reason])
                triggers = _dedupe_trigger_records(
                    [
                        *triggers,
                        DecisionTriggerRecord(
                            trigger_type=DecisionTriggerType.SUPERSEDED,
                            status=DecisionValidityStatus.SUPERSEDED,
                            reason=superseded_reason,
                            source_ref=superseded_by_ref,
                            details={"superseded_by_ref": superseded_by_ref},
                        ),
                    ]
                )
            return DecisionValidityEvaluation(
                decision_packet_ref=packet_ref,
                decision_lineage_key=packet_ref,
                status=status,
                reasons=reasons,
                triggers=triggers,
                dependency_keys=[],
                recommended_action=_recommended_action(status),
                review_required=_is_review_required_status(status),
                superseded_by_ref=superseded_by_ref,
            )

        if baseline is None:
            baseline = DecisionValidityEvaluation(
                decision_packet_ref=packet_ref,
                decision_lineage_key=envelope.decision_lineage_key,
                status=DecisionValidityStatus.ACTIVE,
                dependency_keys=envelope.dependency_keys(),
                recommended_action=_recommended_action(DecisionValidityStatus.ACTIVE),
            )

        completed_hte_trigger = self._completed_hte_dependency_integrity_trigger(
            packet_payload=packet_payload,
            envelope=envelope,
        )
        integrity_triggers = (
            [
                completed_hte_trigger,
            ]
            if completed_hte_trigger is not None
            else []
        )
        triggers = _dedupe_trigger_records(
            [*baseline.triggers, *sticky_triggers, *integrity_triggers]
        )
        reasons = _dedupe_strings(
            [
                *baseline.reasons,
                *(trigger.reason for trigger in sticky_triggers),
                *(trigger.reason for trigger in integrity_triggers),
            ]
        )
        status = baseline.status
        for trigger in triggers:
            status = _max_status(status, trigger.status)

        if superseded_by_ref:
            status = (
                _max_status(status, DecisionValidityStatus.SUPERSEDED)
                if envelope.custody_assignment_ref is not None
                else DecisionValidityStatus.SUPERSEDED
            )
            superseded_reason = f"superseded_by:{superseded_by_ref}"
            reasons = _dedupe_strings([*reasons, superseded_reason])
            triggers = _dedupe_trigger_records(
                [
                    *triggers,
                    DecisionTriggerRecord(
                        trigger_type=DecisionTriggerType.SUPERSEDED,
                        status=DecisionValidityStatus.SUPERSEDED,
                        reason=superseded_reason,
                        source_ref=superseded_by_ref,
                        details={"superseded_by_ref": superseded_by_ref},
                    ),
                ]
            )

        return baseline.model_copy(
            update={
                "decision_packet_ref": packet_ref,
                "decision_lineage_key": envelope.decision_lineage_key,
                "evaluated_at": utc_now(),
                "status": status,
                "reasons": reasons,
                "triggers": triggers,
                "dependency_keys": (
                    baseline.dependency_keys
                    if baseline.dependency_keys
                    else envelope.dependency_keys()
                ),
                "review_required": _is_review_required_status(status),
                "recommended_action": _recommended_action(status),
                "supersedes_decision_ref": (
                    current_state.supersedes_decision_ref if current_state is not None else None
                ),
                "superseded_by_ref": superseded_by_ref,
            }
        )

    def _register_dependencies(
        self,
        *,
        packet_ref: str,
        decision_lineage_key: str,
        owner_scope: _DecisionOwnerScope | None,
        dependencies: tuple[object, ...],
    ) -> None:
        for dependency in dependencies:
            dependency_key = str(dependency.key)
            dependency_kind = DecisionDependencyKind(dependency.kind)
            artifact_id = getattr(dependency, "artifact_id", None)
            dependency_state = self._state.load_dependency_index(
                dependency_key, owner_scope=owner_scope
            )
            if dependency_state is None:
                dependency_state = _DecisionDependencyIndex(
                    dependency_key=dependency_key,
                    dependency_kind=dependency_kind,
                    artifact_id=artifact_id,
                )
            elif (
                dependency_state.dependency_kind != dependency_kind
                or dependency_state.artifact_id != artifact_id
            ):
                raise ValueError("decision_dependency_owner_identity_mismatch")
            packet_refs = list(dependency_state.packet_refs)
            lineage_keys = list(dependency_state.lineage_keys)
            if packet_ref not in packet_refs:
                packet_refs.append(packet_ref)
            if decision_lineage_key not in lineage_keys:
                lineage_keys.append(decision_lineage_key)
            self._state.save_dependency(
                dependency_state.model_copy(
                    update={
                        "packet_refs": sorted(packet_refs),
                        "lineage_keys": sorted(lineage_keys),
                        "updated_at": utc_now(),
                    }
                ),
                owner_scope=owner_scope,
            )

    def _load_packet_payload(self, packet_ref: str) -> dict[str, Any]:
        state = self._state.load_packet(packet_ref)
        selection = (
            state.owner.selected_packet_ref
            if state is not None and state.owner is not None
            else ArtifactID.model_validate(packet_ref)
        )
        payload = read_core_json_artifact(self._store, selection).value
        return payload if isinstance(payload, dict) else {}

    def _load_evaluation(self, evaluation_ref: str) -> DecisionValidityEvaluation | None:
        try:
            artifact_id = ArtifactID.model_validate(evaluation_ref)
            payload = read_core_json_artifact(self._store, artifact_id).value
        except _DECISION_VALIDITY_ARTIFACT_LOAD_ERRORS:
            return None
        if not isinstance(payload, dict):
            return None
        try:
            return DecisionValidityEvaluation.model_validate(payload)
        except _DECISION_VALIDITY_MODEL_ERRORS:
            return None


def _load_envelope(packet_payload: dict[str, Any]) -> DecisionValidityEnvelope | None:
    value = packet_payload.get("decision_validity_envelope")
    if not isinstance(value, dict):
        return None
    try:
        return DecisionValidityEnvelope.model_validate(value)
    except _DECISION_VALIDITY_MODEL_ERRORS:
        return None


def _load_baseline(packet_payload: dict[str, Any]) -> DecisionValidityEvaluation | None:
    value = packet_payload.get("decision_validity_baseline")
    if not isinstance(value, dict):
        return None
    try:
        return DecisionValidityEvaluation.model_validate(value)
    except _DECISION_VALIDITY_MODEL_ERRORS:
        return None


def _immutable_snapshot_id(key: str) -> str | None:
    """Restrict continuing invalidation to an exact content-addressed snapshot."""
    if not key.startswith("data_snapshot:sha256:"):
        return None
    artifact = key.removeprefix("data_snapshot:")
    try:
        parsed = ArtifactID.model_validate(artifact)
    except ValueError:
        return None
    return artifact if str(parsed) == artifact else None


def _restrict_snapshot_evaluation(
    evaluation: DecisionValidityEvaluation,
    sticky: list[DecisionTriggerRecord],
) -> DecisionValidityEvaluation:
    status = evaluation.status
    for trigger in sticky:
        status = _max_status(status, trigger.status)
    return evaluation.model_copy(
        update={
            "status": status,
            "review_required": evaluation.review_required or _is_review_required_status(status),
            "recommended_action": _recommended_action(status),
            "triggers": _dedupe_trigger_records([*evaluation.triggers, *sticky]),
            "reasons": _dedupe_strings([*evaluation.reasons, *(item.reason for item in sticky)]),
        }
    )


def _dedupe_strings(values: list[str]) -> list[str]:
    result: list[str] = []
    for value in values:
        normalized = value.strip()
        if normalized and normalized not in result:
            result.append(normalized)
    return result


def _dedupe_trigger_records(
    values: list[DecisionTriggerRecord],
) -> list[DecisionTriggerRecord]:
    deduped: list[DecisionTriggerRecord] = []
    seen: set[tuple[str, str, str | None, str | None]] = set()
    for item in values:
        key = (
            item.trigger_type.value,
            item.reason,
            item.dependency_key,
            item.source_ref,
        )
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)
    return deduped


def _dedupe_events(
    values: list[DecisionDependencyEvent],
) -> list[DecisionDependencyEvent]:
    deduped: list[DecisionDependencyEvent] = []
    seen: set[str] = set()
    for item in values:
        if item.event_id in seen:
            continue
        seen.add(item.event_id)
        deduped.append(item)
    return deduped


def _dedupe_jobs(
    values: list[DecisionLifecycleJob],
) -> list[DecisionLifecycleJob]:
    deduped: list[DecisionLifecycleJob] = []
    seen: set[tuple[str, str | None, str]] = set()
    for item in values:
        key = (item.packet_ref, item.trigger_event_id, item.job_kind)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)
    return deduped


def _build_event_dedupe_key(
    *,
    trigger: DecisionTriggerRecord,
    dependency_keys: list[str],
    packet_ref: str | None = None,
) -> str:
    return str(
        content_hash(
            json.dumps(
                {
                    "trigger_type": trigger.trigger_type.value,
                    "status": trigger.status.value,
                    "reason": trigger.reason,
                    "dependency_keys": sorted(item for item in dependency_keys if item),
                    "source_ref": trigger.source_ref,
                    "packet_ref": packet_ref,
                    "details": trigger.details,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
        )
    )


def _epoch_batch_id(
    *,
    transition_artifact_ref: ArtifactRef,
    requested_query_context_ref: str,
) -> str:
    payload = json.dumps(
        {
            "transition_artifact_id": str(transition_artifact_ref.artifact_id),
            "transition_kind": transition_artifact_ref.kind,
            "requested_query_context_ref": requested_query_context_ref,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return "epoch_batch_" + hashlib.sha256(payload).hexdigest()


def _trigger_records_from_event(
    event: DecisionDependencyEvent,
) -> list[DecisionTriggerRecord]:
    if event.dependency_keys:
        return [
            DecisionTriggerRecord(
                trigger_type=event.trigger_type,
                status=event.status,
                reason=event.reason,
                dependency_key=dependency_key,
                source_ref=event.source_ref,
                details=dict(event.payload),
            )
            for dependency_key in event.dependency_keys
        ]
    return [
        DecisionTriggerRecord(
            trigger_type=event.trigger_type,
            status=event.status,
            reason=event.reason,
            source_ref=event.source_ref,
            details=dict(event.payload),
        )
    ]


def _canonical_sha256(value: object, *, forbid_floats: bool = True) -> str:
    """Return the canonical SHA-256 used by signed human-decision requests."""
    return content_hash(
        to_canonical_bytes(value, CanonSpec(forbid_floats=forbid_floats)),
        prefix=True,
    )


def _monitoring_job_id(
    packet_ref: str,
    consent_record_ref: ArtifactRef,
    request_digest: str,
) -> str:
    """Derive an idempotent job identity from the exact consent decision."""
    digest = _canonical_sha256(
        {
            "packet_ref": packet_ref,
            "consent_record_ref": consent_record_ref.model_dump(mode="json"),
            "request_digest": request_digest,
        }
    )
    return f"decision_monitor_{digest.removeprefix('sha256:')[:24]}"


def _institutional_event_key(
    event_kind: str,
    *,
    policy_ref: ArtifactRef,
    event_ref: ArtifactRef,
) -> str:
    """Derive stable lifecycle idempotency from exact policy and source refs."""
    digest = _canonical_sha256(
        {
            "event_kind": event_kind,
            "policy_ref": policy_ref.model_dump(mode="json"),
            "event_ref": event_ref.model_dump(mode="json"),
        }
    )
    return f"institutional_event_{digest.removeprefix('sha256:')[:24]}"


def _recommended_action(status: DecisionValidityStatus) -> str:
    if status == DecisionValidityStatus.ACTIVE:
        return "none"
    if status == DecisionValidityStatus.WARNING:
        return "monitor"
    if status == DecisionValidityStatus.STALE:
        return "refresh_decision"
    if status in {
        DecisionValidityStatus.REVIEW_REQUIRED,
        DecisionValidityStatus.REQUIRES_HUMAN_REVIEW,
    }:
        return "human_review"
    if status == DecisionValidityStatus.SUPERSEDED:
        return "review_superseded"
    if status == DecisionValidityStatus.REISSUED:
        return "record_reissue"
    if status == DecisionValidityStatus.WITHDRAWN:
        return "record_withdrawal"
    if status == DecisionValidityStatus.REVOKED:
        return "record_revocation"
    return "human_review"


def _max_status(
    left: DecisionValidityStatus,
    right: DecisionValidityStatus,
) -> DecisionValidityStatus:
    order = {
        DecisionValidityStatus.ACTIVE: 0,
        DecisionValidityStatus.WARNING: 1,
        DecisionValidityStatus.STALE: 2,
        DecisionValidityStatus.REVIEW_REQUIRED: 3,
        DecisionValidityStatus.REQUIRES_HUMAN_REVIEW: 3,
        DecisionValidityStatus.SUPERSEDED: 4,
        DecisionValidityStatus.REISSUED: 5,
        DecisionValidityStatus.REVOKED: 6,
        DecisionValidityStatus.WITHDRAWN: 7,
    }
    return right if order[right] > order[left] else left


def _is_review_required_status(status: DecisionValidityStatus) -> bool:
    return status in {
        DecisionValidityStatus.REVIEW_REQUIRED,
        DecisionValidityStatus.REQUIRES_HUMAN_REVIEW,
        DecisionValidityStatus.WITHDRAWN,
    }


__all__ = [
    "DecisionValidityService",
]
