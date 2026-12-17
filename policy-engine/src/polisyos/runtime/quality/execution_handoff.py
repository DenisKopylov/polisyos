"""Prepare scoped instructions and reconcile independent delivery and execution evidence."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts import (
    ArtifactRef,
    ArtifactStore,
    ArtifactStoreConfig,
    Ed25519Verifier,
    ProducerInfo,
    PutOptions,
    RootedArtifactStore,
    SchemaInfo,
    artifact_ref_identity_key,
    build_artifact_store,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
    validate_core_model_json_artifact,
)
from polisyos.core.contracts import SelectedArtifactRef
from polisyos.ir.trinity import load_trinity_bundle_artifact
from polisyos.pdc import AuthorityBoundary
from polisyos.runtime.http.services.temporary_artifact_grants import (
    ArtifactGrantRecipient,
    LocalArtifactGrantStore,
    TemporaryArtifactGrantRefusedError,
    TemporaryArtifactGrantUnavailableError,
)
from polisyos.runtime.quality.institutional_event_intake import (
    InstitutionalAct,
    InstitutionalEventScope,
    InstitutionalEventTrust,
    InstitutionalExecution,
    read_institutional_event_intake,
)
from polisyos.runtime.quality.policy_trajectory import TrajectoryHistory, read_policy_trajectory
from polisyos.runtime.quality.study_protocol import StudyProtocolTrust, read_study_protocol

if TYPE_CHECKING:
    from polisyos.core.artifacts import InputRef
    from polisyos.runtime.quality.institutional_event_intake import AdmittedInstitutionalEvent
    from polisyos.runtime.quality.policy_trajectory import PolicyTrajectoryRead
    from polisyos.runtime.quality.study_protocol import StudyProtocolRead

_APPROVAL = "runtime.quality.execution_handoff_approval"
_PACKAGE = "runtime.quality.execution_handoff"
_REVIEW = "runtime.quality.execution_handoff_review"
_PRODUCER = ProducerInfo(component=__name__, version="1.0")
_PURPOSE = "execution_handoff"
_RULE = "execution-handoff.v1"
_Text = Annotated[str, Field(min_length=1, max_length=160, pattern=r"^\S(?:.*\S)?$")]
_Note = Annotated[str, Field(min_length=1, max_length=1000)]
_Count = Annotated[int, Field(strict=True, ge=1, le=1_000_000)]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")


class ExecutionInstruction(_Record):
    """Carry the appointed owner's procedure, window and evidence requirement."""

    action_id: _Text
    accountable_role: _Text
    instruction: _Note
    depends_on: tuple[_Text, ...] = ()
    allowed_from: AwareDatetime
    allowed_until: AwareDatetime
    minimum_units: _Count
    external_decision: _Note
    exclusions: tuple[_Note, ...] = ()

    @model_validator(mode="after")
    def _validate_window(self) -> Self:
        if self.allowed_from >= self.allowed_until:
            raise ValueError("execution_handoff_invalid_action_window")
        if len(self.depends_on) != len(set(self.depends_on)):
            raise ValueError("execution_handoff_repeated_dependency")
        return self


class ExecutionHandoffApproval(_Record):
    """Local publisher input selecting one version, recipient and native procedure."""

    handoff_id: _Text
    revision: _Count
    previous_ref: SelectedArtifactRef | None = None
    recipient: ArtifactGrantRecipient
    jurisdiction: _Text
    population: _Text
    trajectory_ref: SelectedArtifactRef
    study_ref: SelectedArtifactRef
    issued_at: AwareDatetime
    instructions: tuple[ExecutionInstruction, ...] = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def _validate_revision(self) -> Self:
        if (self.previous_ref is None) != (self.revision == 1):
            raise ValueError("execution_handoff_predecessor_required")
        return self


class ExecutionHandoffTrust(_Record):
    """Installer-selected recipient, publisher, and independent evidence verifiers."""

    recipient: ArtifactGrantRecipient
    publisher_id: _Text
    publisher_public_key_pem: Annotated[str, Field(min_length=1, max_length=4096)]
    publisher_from: AwareDatetime
    publisher_until: AwareDatetime
    study: StudyProtocolTrust
    grant_operator_id: _Text
    delivery_journal: Path
    institutional: InstitutionalEventTrust | None = None

    @model_validator(mode="after")
    def _validate_operator_configuration(self) -> Self:
        if self.publisher_from >= self.publisher_until or not self.delivery_journal.is_absolute():
            raise ValueError("execution_handoff_operator_configuration_invalid")
        return self


class ExecutionHandoffDelivery(_Record):
    """Select a delivery already acknowledged by the appointed recipient."""

    package_ref: SelectedArtifactRef
    delivery_id: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
    institutional_intake_ref: SelectedArtifactRef | None = None


class ExecutionHandoffRequest(_Record):
    """Select either preparation or a later independent delivery assessment."""

    approval_ref: SelectedArtifactRef | None = None
    delivery: ExecutionHandoffDelivery | None = None

    @model_validator(mode="after")
    def _one_operation(self) -> Self:
        if (self.approval_ref is None) == (self.delivery is None):
            raise ValueError("execution_handoff_one_operation_required")
        return self


class ExecutionHandoffStep(_Record):
    """Project a signed instruction with resource context from the native program.

    The capacity-plan source date is `planned_on`. The signed instruction's
    `allowed_from` and `allowed_until` delimit the half-open execution window.
    """

    instruction: ExecutionInstruction
    planned_on: date
    target_group: _Text
    channel: _Text
    planned_people_for_group: int
    shared_operator_minutes: int
    shared_delivery_slots: int
    shared_cost_minor: int
    required_fact_kind: Literal["institutional_execution"] = "institutional_execution"
    required_act: Literal["adopted"] = "adopted"
    evidence_source: Literal["appointed_institutional_source"] = "appointed_institutional_source"


class ExecutionHandoffPackage(_Record):
    """The immutable executor-visible package opened through an exact local grant."""

    rule_version: Literal["execution-handoff.v1"] = _RULE
    approval_ref: SelectedArtifactRef
    handoff_id: _Text
    revision: _Count
    previous_ref: SelectedArtifactRef | None = None
    recipient: ArtifactGrantRecipient
    jurisdiction: _Text
    territory: _Text
    population: _Text
    case_id: _Text
    issued_at: AwareDatetime
    policy_ref: SelectedArtifactRef
    trajectory_ref: SelectedArtifactRef
    study_ref: SelectedArtifactRef
    registration_ref: SelectedArtifactRef
    capacity_ref: SelectedArtifactRef
    currency: _Text
    metric_id: _Text
    metric_unit: _Text
    observation_windows: tuple[tuple[_Text, AwareDatetime, AwareDatetime], ...]
    steps: tuple[ExecutionHandoffStep, ...]
    revised_actions: tuple[_Text, ...]
    authority_result: Literal["authority"] = "authority"
    legacy_path_disposition: Literal["authority_path"] = "authority_path"
    authority_boundary: AuthorityBoundary


class ExecutionStepEvidence(_Record):
    """Distinguish the required source observation from the package receipt."""

    action_id: _Text
    status: Literal["execution_not_established", "verified_local_execution"]
    minimum_units: _Count
    reason: _Text
    execution_ref: SelectedArtifactRef | None = None


class _Review(_Record):
    request: ExecutionHandoffDelivery
    receipt_status: Literal["confirmed_delivery"] = "confirmed_delivery"
    package_revision: _Count
    recipient: ArtifactGrantRecipient
    receipt_at: AwareDatetime
    steps: tuple[ExecutionStepEvidence, ...]
    rule_version: Literal["execution-handoff.v1"] = _RULE


class ExecutionHandoffRead(_Record):
    """Reopened package or historic delivery review, with its exact selected reference."""

    result_ref: SelectedArtifactRef
    package: ExecutionHandoffPackage
    review: _Review | None = None


@dataclass(frozen=True, slots=True)
class _VerifiedSources:
    study: StudyProtocolRead
    trajectory: PolicyTrajectoryRead
    history: TrajectoryHistory


type _ArtifactIdentity = tuple[str, str, str, str | None]
type _CheckedSources = dict[tuple[_ArtifactIdentity, _ArtifactIdentity], _VerifiedSources]


def _selected(ref: ArtifactRef) -> SelectedArtifactRef:
    return SelectedArtifactRef.model_validate(ref.model_dump(mode="json"))


def _refs(**refs: ArtifactRef | None) -> list[InputRef]:
    return [
        input_ref_from_artifact_ref(_selected(ref), role=role)
        for role, ref in refs.items()
        if ref is not None
    ]


def _schema(kind: str) -> SchemaInfo:
    return SchemaInfo(name=kind, version="1.0")


def _put(
    store: ArtifactStore, kind: str, value: _Record, inputs: list[InputRef]
) -> SelectedArtifactRef:
    result = store.put_json(
        value.model_dump(mode="json"),
        PutOptions(
            kind=kind,
            media_type="application/json",
            producer=_PRODUCER,
            schema=_schema(kind),
            inputs=inputs,
        ),
        return_selected_profile=True,
    )
    return _selected(result)


def _load[T: _Record](store: ArtifactStore, ref: ArtifactRef, kind: str, model: type[T]) -> T:
    selected = _selected(ref)
    manifest = store.get_manifest(selected)
    if (
        selected.kind != kind
        or selected.media_type != "application/json"
        or manifest.producer != _PRODUCER
        or manifest.artifact_schema != _schema(kind)
        or not store.verify(selected).ok
    ):
        raise ValueError("execution_handoff_owner_or_selected_kind_mismatch")
    return validate_core_model_json_artifact(model, store, selected)


def _approval_inputs(approval: ExecutionHandoffApproval) -> list[InputRef]:
    return _refs(
        trajectory=approval.trajectory_ref,
        study=approval.study_ref,
        previous_package=approval.previous_ref,
    )


def persist_execution_handoff_approval(
    store: ArtifactStore, approval: ExecutionHandoffApproval
) -> SelectedArtifactRef:
    """Persist the exact instruction selection for detached publisher signature."""
    return _put(store, _APPROVAL, approval, _approval_inputs(approval))


def _approved(
    store: ArtifactStore, ref: SelectedArtifactRef, trust: ExecutionHandoffTrust
) -> ExecutionHandoffApproval:
    approval = _load(store, ref, _APPROVAL, ExecutionHandoffApproval)
    verifier = Ed25519Verifier(strict_identity=True)
    key_id = verifier.load_trusted_key_pem(
        trust.publisher_public_key_pem.encode(), identity=trust.publisher_id
    )
    signature = store.verify_signature(ref, verifier)
    if (
        list(store.get_manifest(ref).inputs) != _approval_inputs(approval)
        or approval.recipient != trust.recipient
        or not trust.publisher_from <= approval.issued_at < trust.publisher_until
        or not signature.ok
        or signature.key_id != key_id
        or signature.signer_identity != trust.publisher_id
    ):
        raise ValueError("execution_handoff_approval_not_verified")
    return approval


def _change_inventory(
    previous: ExecutionHandoffPackage | None, steps: tuple[ExecutionHandoffStep, ...]
) -> tuple[str, ...]:
    if previous is None:
        return ()
    old = {step.instruction.action_id: step for step in previous.steps}
    new = {step.instruction.action_id: step for step in steps}
    return tuple(key for key in dict.fromkeys((*new, *old)) if new.get(key) != old.get(key))


def _package_inputs(package: ExecutionHandoffPackage) -> list[InputRef]:
    return _refs(
        approval=package.approval_ref,
        program=package.policy_ref,
        trajectory=package.trajectory_ref,
        study=package.study_ref,
        registration=package.registration_ref,
        capacity=package.capacity_ref,
        previous_package=package.previous_ref,
    )


def _verify_sources(
    store: ArtifactStore,
    approval: ExecutionHandoffApproval,
    trust: ExecutionHandoffTrust,
    checked: _CheckedSources,
) -> _VerifiedSources:
    key = (
        artifact_ref_identity_key(approval.study_ref),
        artifact_ref_identity_key(approval.trajectory_ref),
    )
    if key in checked:
        return checked[key]
    study = read_study_protocol(store, approval.study_ref, trust=trust.study)
    # The study reader verifies the selected rollout and replays its lineage.
    rollout_edges = store.get_manifest(study.request.rollout_ref).inputs
    if input_ref_from_artifact_ref(approval.trajectory_ref, role="trajectory") not in rollout_edges:
        raise ValueError("execution_handoff_trajectory_study_selection_mismatch")
    planning_prefixes = (
        "study_registration_",
        "study_amended_registration_",
        "selected_rollout_",
        "selected_study_",
    )
    if any(
        issue.startswith(planning_prefixes) for window in study.windows for issue in window.issues
    ):
        raise ValueError("execution_handoff_study_design_unqualified")
    trajectory = read_policy_trajectory(
        store, approval.trajectory_ref, trust=trust.study.trajectory
    )
    history = validate_core_model_json_artifact(
        TrajectoryHistory, store, trajectory.request.history_ref
    )
    sources = _VerifiedSources(study=study, trajectory=trajectory, history=history)
    checked[key] = sources
    return sources


def _project(
    store: ArtifactStore,
    ref: SelectedArtifactRef,
    approval: ExecutionHandoffApproval,
    trust: ExecutionHandoffTrust,
    previous: ExecutionHandoffPackage | None,
    checked: _CheckedSources,
) -> ExecutionHandoffPackage:
    source = _verify_sources(store, approval, trust, checked)
    study, trajectory, history = source.study, source.trajectory, source.history
    if approval.jurisdiction != history.jurisdiction:
        raise ValueError("execution_handoff_trajectory_jurisdiction_mismatch")
    if study.request.known_at > approval.issued_at:
        raise ValueError("execution_handoff_study_unavailable_at_issue")
    plan = next(
        (row for row in trajectory.plans if row.strategy_id == study.registration.strategy_id),
        None,
    )
    if plan is None or plan.plan_status == "infeasible":
        raise ValueError("execution_handoff_route_infeasible")
    if artifact_ref_identity_key(plan.program_ref) != artifact_ref_identity_key(study.policy_ref):
        raise ValueError("execution_handoff_trajectory_study_selection_mismatch")
    program_ref = _selected(study.policy_ref)
    policy = load_trinity_bundle_artifact(ensure_ir_artifact_store(store), program_ref).policy_spec
    interventions = {step.intervention_id: step for step in policy.interventions if step.enabled}
    activation = {key: day for day in plan.calendar for key in day.started_actions}
    choice = next(row for row in trajectory.request.alternatives if row.id == plan.strategy_id)
    steps: list[ExecutionHandoffStep] = []
    opened: dict[str, ExecutionInstruction] = {}
    for instruction in approval.instructions:
        key = instruction.action_id
        native, day = interventions.get(key), activation.get(key)
        if (
            key in opened
            or native is None
            or day is None
            or native.target_population_type is None
            or not set(native.execution_prerequisites) <= set(instruction.depends_on)
            or not set(instruction.depends_on) <= opened.keys()
            or any(
                opened[parent].allowed_from > instruction.allowed_from
                for parent in instruction.depends_on
            )
            or instruction.allowed_from < approval.issued_at
            or instruction.allowed_from.astimezone(UTC).date() < day.on
            or instruction.allowed_until.astimezone(UTC).date() > history.until_on
        ):
            raise ValueError("execution_handoff_action_order_or_window_mismatch")
        people = sum(
            activity.people
            for activity in day.delivery
            if activity.group == native.target_population_type
            and activity.channel == choice.channels[key]
        )
        steps.append(
            ExecutionHandoffStep(
                instruction=instruction,
                planned_on=day.on,
                target_group=native.target_population_type,
                channel=choice.channels[key],
                planned_people_for_group=people,
                shared_operator_minutes=day.operator_minutes,
                shared_delivery_slots=day.used_slots,
                shared_cost_minor=day.cost_minor,
            )
        )
        opened[key] = instruction
    changes = _change_inventory(previous, tuple(steps))
    if previous is not None and (
        previous.handoff_id != approval.handoff_id
        or previous.revision + 1 != approval.revision
        or previous.issued_at >= approval.issued_at
        or previous.recipient != approval.recipient
        or previous.case_id != history.case_id
        or previous.jurisdiction != approval.jurisdiction
        or previous.territory != study.scope.district
        or previous.population != approval.population
        or not changes
    ):
        raise ValueError("execution_handoff_revision_not_bound_or_unchanged")
    return ExecutionHandoffPackage(
        approval_ref=ref,
        handoff_id=approval.handoff_id,
        revision=approval.revision,
        previous_ref=approval.previous_ref,
        recipient=approval.recipient,
        jurisdiction=approval.jurisdiction,
        territory=study.scope.district,
        population=approval.population,
        case_id=history.case_id,
        issued_at=approval.issued_at,
        policy_ref=program_ref,
        trajectory_ref=approval.trajectory_ref,
        study_ref=approval.study_ref,
        registration_ref=_selected(study.registration_ref),
        capacity_ref=_selected(trajectory.capacity_ref),
        currency=trajectory.currency,
        metric_id=study.metric.metric_id,
        metric_unit=study.metric.unit,
        observation_windows=tuple(
            (row.window_id, row.start_at, row.end_at) for row in study.registration.windows
        ),
        steps=tuple(steps),
        revised_actions=changes,
        authority_boundary=AuthorityBoundary(
            authoritative_for=["runtime_closeout_authority"],
            may_not_use_for=[
                "external_policy_execution",
                "external_act_authorization",
                "causal_effect_identification",
                "publication",
            ],
            source_authority="deterministic_producer",
            posture="advisory",
            decision_grade="descriptive_only",
            rule_version_refs=[_RULE],
            known_limits=[
                "Runtime custody covers preparation and exact recipient delivery.",
                "Instructions require independent external decisions and execution evidence.",
                "Resource amounts describe the selected shared modeled day.",
            ],
        ),
    )


def _package(
    store: ArtifactStore,
    ref: SelectedArtifactRef,
    trust: ExecutionHandoffTrust,
    checked: _CheckedSources,
    depth: int = 0,
) -> ExecutionHandoffPackage:
    if depth > 32:
        raise ValueError("execution_handoff_revision_chain_limit")
    retained = _load(store, ref, _PACKAGE, ExecutionHandoffPackage)
    if list(store.get_manifest(ref).inputs) != _package_inputs(retained):
        raise ValueError("execution_handoff_selected_manifest_mismatch")
    approval = _approved(store, retained.approval_ref, trust)
    previous = (
        _package(store, approval.previous_ref, trust, checked, depth + 1)
        if approval.previous_ref is not None
        else None
    )
    if retained != _project(store, retained.approval_ref, approval, trust, previous, checked):
        raise ValueError("execution_handoff_recomputed_projection_mismatch")
    return retained


def _expected_intake_scope(
    packet: ExecutionHandoffPackage, selected: SelectedArtifactRef
) -> InstitutionalEventScope:
    recipient = packet.recipient
    return InstitutionalEventScope(
        tenant_id=recipient.tenant_id,
        cell_id=recipient.cell_id,
        case_id=packet.case_id,
        policy_ref=ArtifactRef.model_validate(selected.model_dump(mode="json")),
        action_id=packet.handoff_id,
        jurisdiction=packet.jurisdiction,
        territory=packet.territory,
        population=packet.population,
        purpose=_PURPOSE,
        recipient=recipient.subject,
        audience="executor",
    )


def _execution_rows(
    store: ArtifactStore,
    request: ExecutionHandoffDelivery,
    packet: ExecutionHandoffPackage,
    trust: ExecutionHandoffTrust,
    received: AwareDatetime,
) -> tuple[ExecutionStepEvidence, ...]:
    active: tuple[AdmittedInstitutionalEvent, ...] = ()
    reason = "independently_signed_execution_required"
    if request.institutional_intake_ref is not None:
        if trust.institutional is None or trust.institutional.scope != _expected_intake_scope(
            packet, request.package_ref
        ):
            raise ValueError("execution_handoff_institutional_scope_mismatch")
        intake = read_institutional_event_intake(
            store, request.institutional_intake_ref, trust=trust.institutional
        )
        if intake.transition_status == "reconciled":
            active = intake.active_events
        else:
            reason = "institutional_source_coverage_limited"
    adopted = {
        artifact_ref_identity_key(event.event_ref)
        for event in active
        if isinstance(event.fact, InstitutionalAct) and event.fact.decision == "adopted"
    }
    complete: dict[str, AwareDatetime] = {}
    steps: list[ExecutionStepEvidence] = []
    for step in packet.steps:
        instruction = step.instruction
        qualifying = tuple(
            event
            for event in active
            if isinstance(event.fact, InstitutionalExecution)
            and event.fact.operation_code == instruction.action_id
            and event.fact.units >= instruction.minimum_units
            and artifact_ref_identity_key(event.fact.act_ref) in adopted
            and instruction.allowed_from <= event.event.effective_at < instruction.allowed_until
            and received <= event.event.effective_at
        )
        candidate = qualifying[0] if len(qualifying) == 1 else None
        dependency_ok = candidate is not None and all(
            key in complete and complete[key] < candidate.event.effective_at
            for key in instruction.depends_on
        )
        if dependency_ok and candidate is not None:
            complete[instruction.action_id] = candidate.event.effective_at
        steps.append(
            ExecutionStepEvidence(
                action_id=instruction.action_id,
                minimum_units=instruction.minimum_units,
                status="verified_local_execution" if dependency_ok else "execution_not_established",
                reason=(
                    "exact_appointed_act_and_performance"
                    if dependency_ok
                    else "prerequisite_execution_unverified"
                    if candidate is not None
                    else "execution_occurrence_ambiguous"
                    if qualifying
                    else reason
                ),
                execution_ref=_selected(candidate.event_ref)
                if dependency_ok and candidate
                else None,
            )
        )
    return tuple(steps)


def _review_inputs(request: ExecutionHandoffDelivery) -> list[InputRef]:
    return _refs(
        discharged_package=request.package_ref, institution=request.institutional_intake_ref
    )


def _reconcile(
    store: ArtifactStore,
    request: ExecutionHandoffDelivery,
    packet: ExecutionHandoffPackage,
    trust: ExecutionHandoffTrust,
) -> _Review:
    try:
        binding, events = LocalArtifactGrantStore(trust.delivery_journal).read_delivery_history(
            request.delivery_id
        )
    except (TemporaryArtifactGrantRefusedError, TemporaryArtifactGrantUnavailableError) as exc:
        raise ValueError("execution_handoff_delivery_unverified") from exc
    receipt = events[-1].receipt
    grant = binding.grant
    if (
        binding.surface != "download"
        or artifact_ref_identity_key(grant.artifact_ref)
        != artifact_ref_identity_key(request.package_ref)
        or grant.recipient != trust.recipient
        or grant.issued_by != trust.grant_operator_id
        or grant.purpose != _PURPOSE
        or events[-1].phase != "confirmed"
        or receipt is None
        or receipt.payload_sha256 != request.package_ref.artifact_id.hex
        or receipt.observed_at < packet.issued_at
    ):
        raise ValueError("execution_handoff_delivery_subject_mismatch")
    return _Review(
        request=request,
        package_revision=packet.revision,
        recipient=packet.recipient,
        receipt_at=receipt.observed_at,
        steps=_execution_rows(store, request, packet, trust, receipt.observed_at),
    )


def _owned(store: RootedArtifactStore, trust: ExecutionHandoffTrust) -> ArtifactStore:
    recipient = trust.recipient
    return build_artifact_store(
        ArtifactStoreConfig(backend="filesystem", root=str(store.root)),
        tenant_id=recipient.tenant_id,
        cell_id=recipient.cell_id,
    )


def execute_execution_handoff(
    store: RootedArtifactStore,
    request: ExecutionHandoffRequest,
    *,
    trust: ExecutionHandoffTrust,
) -> SelectedArtifactRef:
    """Persist a verified package or a separately reconciled recipient observation."""
    return apply_execution_handoff(store, request, trust=trust).result_ref


def apply_execution_handoff(
    store: RootedArtifactStore,
    request: ExecutionHandoffRequest,
    *,
    trust: ExecutionHandoffTrust,
) -> ExecutionHandoffRead:
    """Apply the selected operation and return its persisted verified projection."""
    scoped = _owned(store, trust)
    checked: _CheckedSources = {}
    if request.approval_ref is not None:
        approval = _approved(scoped, request.approval_ref, trust)
        previous = (
            _package(scoped, approval.previous_ref, trust, checked)
            if approval.previous_ref is not None
            else None
        )
        packet = _project(scoped, request.approval_ref, approval, trust, previous, checked)
        ref = _put(scoped, _PACKAGE, packet, _package_inputs(packet))
        return ExecutionHandoffRead(result_ref=ref, package=packet)
    if request.delivery is None:
        raise ValueError("execution_handoff_delivery_required")
    packet = _package(scoped, request.delivery.package_ref, trust, checked)
    review = _reconcile(scoped, request.delivery, packet, trust)
    ref = _put(scoped, _REVIEW, review, _review_inputs(request.delivery))
    return ExecutionHandoffRead(result_ref=ref, package=packet, review=review)


def read_execution_handoff(
    store: RootedArtifactStore, ref: ArtifactRef, *, trust: ExecutionHandoffTrust
) -> ExecutionHandoffRead:
    """Freshly verify the selected package or an exact distinct assessment."""
    scoped = _owned(store, trust)
    selected = _selected(ref)
    checked: _CheckedSources = {}
    if selected.kind == _PACKAGE:
        return ExecutionHandoffRead(
            result_ref=selected, package=_package(scoped, selected, trust, checked)
        )
    review = _load(scoped, selected, _REVIEW, _Review)
    if list(scoped.get_manifest(selected).inputs) != _review_inputs(review.request):
        raise ValueError("execution_handoff_review_manifest_mismatch")
    packet = _package(scoped, review.request.package_ref, trust, checked)
    if review != _reconcile(scoped, review.request, packet, trust):
        raise ValueError("execution_handoff_recomputed_review_mismatch")
    return ExecutionHandoffRead(result_ref=selected, package=packet, review=review)
