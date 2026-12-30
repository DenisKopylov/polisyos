"""Evaluate local calendar trajectories from selected programs, capacity, and observations."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, timedelta
from typing import TYPE_CHECKING, Annotated, Any, Final, Literal, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

from polisyos.core.artifacts import (
    ArtifactRef,
    Ed25519Verifier,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    artifact_ref_identity_key,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
    validate_core_model_json_artifact,
)
from polisyos.core.contracts import ExecPlan, ExecuteRequest, ProgramGraph, SimulationResultRef
from polisyos.foundry.execute import admit_execution_source, execute
from polisyos.ir.governance import ORDERED_POLICY_SPEC_SCHEMA_VERSION, schedule_range
from polisyos.ir.trinity import load_trinity_bundle_artifact
from polisyos.pdc import AuthorityBoundary
from polisyos.runtime.quality.legal_action_applicability import (
    LegalActionTrust,
    read_legal_action_applicability,
)
from polisyos.runtime.quality.policy_delivery_incidence import (
    OperatorCapacityPool,
    OperatorCapacityRequest,
    OperatorPoolUsage,
    allocate_delivery_slots,
    allocate_operator_capacity,
    read_policy_delivery_capacity,
)
from polisyos.runtime.quality.temporal_policy_baseline import (
    DeliveryPoint,
    read_temporal_policy_baseline,
)
from polisyos.runtime.quality.world_model_record import (
    load_world_model_record,
    world_model_artifact_views,
)
from polisyos.scientist.policy_design import (
    CurrentPolicyTrust,
    FiniteProgramAxis,
    FiniteProgramBudget,
    FiniteProgramCandidate,
    FiniteProgramOutcome,
    FiniteProgramRun,
    PolicySlice,
    frontier_for_trials,
    run_finite_program_search,
)

if TYPE_CHECKING:
    from polisyos.core.artifacts import FileSystemCAS, InputRef
    from polisyos.ir.governance import InterventionSpec
    from polisyos.runtime.quality.policy_delivery_incidence import DeliveryCapacityBucket
    from polisyos.runtime.quality.temporal_policy_baseline import TemporalPolicyBaselineRead

_PREFIX = "runtime.quality.policy_trajectory"
_HISTORY = f"{_PREFIX}_history"
_SIGNAL = f"{_PREFIX}_observation"
_PRODUCER_COMPONENT = "polisyos.runtime.quality.policy_trajectory"
_PRODUCER_V1 = ProducerInfo(component=_PRODUCER_COMPONENT, version="1.0")
_PRODUCER = ProducerInfo(component=_PRODUCER_COMPONENT, version="2.0")
_CONTINGENT_PRODUCER = ProducerInfo(component=_PRODUCER_COMPONENT, version="3.0")
_CONTINGENT_RULE: Final = "policy-trajectory.v3"
_CONTINGENT_SCHEMA = SchemaInfo(name=f"polisyos.{_PREFIX}", version="1.2")
_CONTINGENT_HISTORY_SCHEMA = SchemaInfo(name=f"polisyos.{_HISTORY}", version="1.1")
_LEGACY_RULE: Final = "policy-trajectory.v1"
_RULE: Final = "policy-trajectory.v2"
_REVIEWED_EXCEPTION_RULE: Final = "policy-trajectory.v4"
_LEGACY_TRAJECTORY_SCHEMA = SchemaInfo(name=f"polisyos.{_PREFIX}", version="1.0")
_TRAJECTORY_SCHEMA = SchemaInfo(name=f"polisyos.{_PREFIX}", version="1.1")
_TRAJECTORY_PROFILES = {
    _RULE: (_PRODUCER, _TRAJECTORY_SCHEMA),
    _CONTINGENT_RULE: (_CONTINGENT_PRODUCER, _CONTINGENT_SCHEMA),
    _REVIEWED_EXCEPTION_RULE: (
        ProducerInfo(component=_PRODUCER_COMPONENT, version="4.0"),
        SchemaInfo(name=f"polisyos.{_PREFIX}", version="1.3"),
    ),
}
type _VersionedRule = Literal[
    "policy-trajectory.v2", "policy-trajectory.v3", "policy-trajectory.v4"
]
_Name = Annotated[str, Field(min_length=1, max_length=160, pattern=r"\S")]
_Quantity = Annotated[int, Field(strict=True, ge=0, le=1_000_000_000)]
_RouteStatus = Literal["feasible", "infeasible", "conditional"]
_COMPARISON_MODEL_ID = "selected_local_operating_profile"


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")


class PolicyTrajectoryTrust(_Record):
    """Selected local verifiers for the incumbent, operating history, and legal acts."""

    incumbent: CurrentPolicyTrust
    legal: LegalActionTrust
    history_owner: _Name
    history_key_pem: str = Field(min_length=1, max_length=4096)


class TrajectoryCohort(_Record):
    """One bounded population cohort drawn from the selected operating ledger."""

    id: _Name
    release_action: _Name
    group: _Name
    territory: _Name
    eligible_on: date
    due_on: date
    first_ready_on: date
    people: Annotated[int, Field(strict=True, ge=1, le=1000)]


class ContingentAssessment(_Record):
    """One local assessment of a single final loss, carried by the signed ledger."""

    status: Literal["triggered", "no_trigger", "contested"]
    received_at: AwareDatetime
    verified_at: AwareDatetime
    event_on: date | None = None
    loss_minor: _Quantity | None = None
    recovery_minor: _Quantity | None = None

    @model_validator(mode="after")
    def _check_evidence(self) -> Self:
        if self.received_at > self.verified_at:
            raise ValueError("trajectory_assessment_verification_before_receipt")
        if self.status == "triggered":
            if (
                self.event_on is None
                or self.event_on > self.received_at.astimezone(UTC).date()
                or self.loss_minor is None
                or self.recovery_minor is None
                or self.recovery_minor > self.loss_minor
            ):
                raise ValueError("trajectory_contingent_loss_not_established")
        elif any(v is not None for v in (self.event_on, self.loss_minor, self.recovery_minor)):
            raise ValueError("trajectory_unconfirmed_loss_amount")
        return self


class ContingentTerms(_Record):
    """Separate the issue window from continuing coverage of one eligible balance."""

    issuer: _Name
    issue_from: date
    issue_through: date
    covered_through: date
    eligible_minor: Annotated[int, Field(strict=True, gt=0, le=1_000_000_000)]
    coverage_bps: Annotated[int, Field(strict=True, gt=0, le=10_000)]
    assessment: ContingentAssessment | None = None

    @model_validator(mode="after")
    def _check_terms(self) -> Self:
        if not self.issue_from <= self.issue_through <= self.covered_through:
            raise ValueError("trajectory_contingent_window_invalid")
        assessment = self.assessment
        if assessment is not None:
            if assessment.loss_minor is not None and assessment.loss_minor > self.eligible_minor:
                raise ValueError("trajectory_contingent_loss_exceeds_eligible_balance")
            if (
                assessment.status == "no_trigger"
                and assessment.received_at.astimezone(UTC).date() <= self.covered_through
            ):
                raise ValueError("trajectory_absence_before_coverage_closed")
        return self


class ContingentReading(_Record):
    """Capped scenario liability, kept separate from a verified modeled amount due."""

    commitment_id: _Name
    issuer: _Name
    group: _Name
    cap_minor: _Quantity
    due_on: date
    issued_on: date | None = None
    status: Literal[
        "triggered", "no_trigger", "pending", "contested", "issuance_blocked", "not_issued"
    ]
    payout_minor: _Quantity | None = None
    exposure_minor: _Quantity


class TrajectoryCommitment(_Record):
    """An existing obligation or a consequence of the indicated release action."""

    id: _Name
    group: _Name
    due_on: date
    amount_minor: _Quantity
    incurred_on: date | None = None
    release_action: _Name | None = None
    contingency: ContingentTerms | None = Field(default=None, exclude_if=lambda v: v is None)

    @model_validator(mode="after")
    def _check_origin(self) -> Self:
        if (self.incurred_on is None) == (self.release_action is None):
            raise ValueError("trajectory_commitment_origin_ambiguous")
        terms = self.contingency
        if terms is not None:
            if self.amount_minor == 0 or terms.covered_through > self.due_on:
                raise ValueError("trajectory_contingent_cap_or_settlement_invalid")
            if self.incurred_on is not None and not (
                terms.issue_from <= self.incurred_on <= terms.issue_through
            ):
                raise ValueError("trajectory_contingent_issuance_outside_window")
            if terms.assessment is not None:
                event = terms.assessment.event_on
                if self.incurred_on is None or (
                    event is not None and not self.incurred_on <= event <= terms.covered_through
                ):
                    raise ValueError("trajectory_assessment_without_covered_issue")
        return self


class TrajectoryHistory(_Record):
    """Scope-bound operating facts from a locally appointed observer."""

    case_id: _Name
    jurisdiction: _Name
    scope: PolicySlice
    world_ref: ArtifactRef
    capacity_ref: ArtifactRef
    capacity_basis: Literal["observed_local_ledger", "planned_capacity"]
    incumbent_ref: ArtifactRef | None = None
    available_at: AwareDatetime
    start_on: date
    until_on: date
    complete_through: date
    currency: _Name
    cohorts: tuple[TrajectoryCohort, ...] = Field(min_length=1, max_length=128)
    commitments: tuple[TrajectoryCommitment, ...] = Field(default=(), max_length=128)
    maximum_wait_days: _Quantity
    signal_id: _Name
    switch_requirement_id: _Name
    switch_purpose: _Name
    switch_recipient: _Name
    switch_audience: _Name = "local-review"
    change_cost_minor: _Quantity

    @model_validator(mode="after")
    def _validate_scope(self) -> Self:
        days = (self.until_on - self.start_on).days
        if not 1 <= days <= 366 or sum(row.people for row in self.cohorts) > 10_000:
            raise ValueError("trajectory_workload_outside_local_envelope")
        if len({item.id for item in self.cohorts}) != len(self.cohorts) or len(
            {item.id for item in self.commitments}
        ) != len(self.commitments):
            raise ValueError("trajectory_ledger_duplicate_identity")
        if any(
            not self.start_on <= row.eligible_on <= row.first_ready_on <= row.due_on
            for row in self.cohorts
        ):
            raise ValueError("trajectory_cohort_dates_inconsistent")
        if any(
            row.incurred_on is not None and row.incurred_on > row.due_on for row in self.commitments
        ):
            raise ValueError("trajectory_commitment_dates_inconsistent")
        for row in self.commitments:
            terms = row.contingency
            if terms is None or row.incurred_on is None:
                continue
            if row.incurred_on > min(
                self.available_at.astimezone(UTC).date(), self.complete_through
            ):
                raise ValueError("trajectory_contingent_issuance_not_observed")
            assessment = terms.assessment
            if assessment is not None and (
                assessment.verified_at > self.available_at
                or (assessment.event_on is not None and assessment.event_on > self.complete_through)
                or (
                    assessment.status == "no_trigger"
                    and self.complete_through < terms.covered_through
                )
            ):
                raise ValueError("trajectory_contingent_assessment_not_available")
        return self

    @property
    def has_contingencies(self) -> bool:
        """Whether the signed profile requires contingent-cost semantics."""
        return any(row.contingency is not None for row in self.commitments)


class TrajectoryObservation(_Record):
    """An observed interval with separate measurement, receipt, and verification clocks."""

    history_ref: ArtifactRef
    signal_id: _Name
    source_kind: Literal["observation", "forecast", "latent"]
    measured_at: AwareDatetime
    received_at: AwareDatetime
    verified_at: AwareDatetime
    lower: _Quantity
    upper: _Quantity

    @model_validator(mode="after")
    def _chronology(self) -> Self:
        if not self.measured_at <= self.received_at <= self.verified_at or self.lower > self.upper:
            raise ValueError("trajectory_observation_invalid")
        return self


class TrajectoryAlternative(_Record):
    """One actual Foundry plan and the channels used by its release actions."""

    id: _Name
    execution: ExecuteRequest
    channels: dict[_Name, _Name] = Field(max_length=128)


class TrajectorySwitch(_Record):
    """The explicit threshold and eligibility window for one adaptive transition."""

    target_id: _Name
    earliest_on: date
    decision_deadline: AwareDatetime
    threshold: _Quantity


class PolicyTrajectoryRequest(_Record):
    """Compare a finite strategy set and optionally add a new appraisal revision."""

    history_ref: ArtifactRef
    as_of: AwareDatetime
    alternatives: tuple[TrajectoryAlternative, ...] = Field(min_length=2, max_length=12)
    initial_id: _Name
    required_delivery_capacities: tuple[Literal["service_slot", "operator_minute"], ...] = (
        "service_slot",
    )
    switching: TrajectorySwitch | None = None
    observation_refs: tuple[ArtifactRef, ...] = Field(default=(), max_length=128)
    legal_ref: ArtifactRef | None = None
    previous_ref: ArtifactRef | None = None

    @model_validator(mode="after")
    def _validate_graph(self) -> Self:
        ids = {item.id for item in self.alternatives}
        if (
            self.initial_id not in ids
            or len(ids) != len(self.alternatives)
            or not self.required_delivery_capacities
            or len(set(self.required_delivery_capacities)) != len(self.required_delivery_capacities)
        ):
            raise ValueError("trajectory_alternative_identity_invalid")
        if self.switching is not None and (
            self.switching.target_id not in ids or self.switching.target_id == self.initial_id
        ):
            raise ValueError("trajectory_transition_not_bound")
        return self


class TrajectoryService(_Record):
    """A dated delivery batch and its observed scenario delays."""

    cohort_id: _Name
    territory: _Name
    group: _Name
    channel: _Name
    released_on: date
    served_on: date
    people: _Quantity
    queue_wait_days: _Quantity
    access_wait_days: _Quantity


class TrajectoryDay(_Record):
    """Calendar-day flows under a shared pool, including prior loads and cash."""

    on: date
    started_actions: tuple[str, ...]
    delivery: tuple[TrajectoryService, ...]
    new_slots: _Quantity
    incumbent_slots: _Quantity
    used_slots: _Quantity
    available_operator_minutes: _Quantity | None = None
    operator_minutes: _Quantity
    waiting_people: _Quantity
    cost_minor: _Quantity
    unresolved_cost_ids: tuple[_Name, ...] = Field(default=(), exclude_if=lambda v: not v)
    operator_pool_usage: tuple[OperatorPoolUsage, ...] = ()


class TrajectoryPlan(_Record):
    """One independently reproducible conditional rollout and its disposition."""

    strategy_id: _Name
    program_ref: ArtifactRef
    native_result_ref: SimulationResultRef
    plan_status: _RouteStatus
    required_delivery_capacities: tuple[Literal["service_slot", "operator_minute"], ...] = (
        "service_slot",
    )
    limitations: tuple[str, ...]
    calendar: tuple[TrajectoryDay, ...]
    remaining_by_cohort: dict[str, int]
    open_commitments: tuple[TrajectoryCommitment, ...]
    contingent_readings: tuple[ContingentReading, ...] = Field(
        default=(), exclude_if=lambda v: not v
    )
    timely_access_by_group: dict[str, tuple[int, int]]
    peak_used_slots: _Quantity
    peak_operator_minutes: _Quantity
    first_started_actions: tuple[str, ...]
    first_start_reversible: bool
    maximum_observed_wait_days: _Quantity
    total_available_slots: _Quantity
    incurred_cost_minor: _Quantity


class TrajectoryDecision(_Record):
    """A local feasibility selection, with no dispatch or publication authority."""

    state: Literal["fixed", "conditional", "retained", "modeled_switch"]
    decision_at: AwareDatetime
    effective_on: date | None = None
    reasons: tuple[str, ...] = ()
    selected_observation_ref: ArtifactRef | None = None
    selected_legal_ref: ArtifactRef | None = None
    external_legal_owner: _Name | None = None
    observation: TrajectoryObservation | None = None
    retained_commitments: tuple[TrajectoryCommitment, ...] = ()
    next_step: str | None = None


class _Projection(_Record):
    selected_id: _Name
    incumbent_scope: PolicySlice | None = None
    incumbent_periods: tuple[tuple[date, date, ArtifactRef], ...]
    incumbent_last_confirmed: DeliveryPoint | None = None
    incumbent_conditional_estimate: DeliveryPoint | None = None
    plans: tuple[TrajectoryPlan, ...]
    selected_path: TrajectoryPlan
    decision: TrajectoryDecision


class TrajectoryAlternativeComparison(_Record):
    """Pareto comparison of saved plans, separate from the trajectory decision."""

    rule_version: Literal["policy-trajectory-comparison.v1"] = "policy-trajectory-comparison.v1"
    source_trajectory_ref: ArtifactRef
    model_id: Literal["selected_local_operating_profile"]
    axes: tuple[FiniteProgramAxis, ...]
    run: FiniteProgramRun
    frontier_ids: tuple[str, ...]
    dominated_by: dict[str, tuple[str, ...]]
    native_result_refs: dict[str, SimulationResultRef]
    evaluation_timing: Literal["not_observed"] = "not_observed"
    comparison_scope: Literal["verified_plans_same_local_profile"] = (
        "verified_plans_same_local_profile"
    )
    action_selection_claim: Literal["none"] = "none"
    may_not_use_for: tuple[str, ...] = (
        "selected_action_or_effective_date",
        "legal_action_authorization",
        "publication_authority",
        "cross_profile_comparison",
    )

    @model_validator(mode="after")
    def _replay_comparison(self) -> Self:
        if (
            self.source_trajectory_ref.manifest_profile_sha256 is None
            or not self.axes
            or len({axis.metric_id for axis in self.axes}) != len(self.axes)
        ):
            raise ValueError("trajectory_comparison_axes_invalid")
        expected_frontier, expected_dominated = frontier_for_trials(
            self.axes, (self.model_id,), self.run.trials
        )
        expected_refs = {
            row.candidate_id: artifact_ref_identity_key(row.joint_result_ref)
            for row in self.run.trials
            if row.joint_result_ref is not None
        }
        actual_refs = {
            candidate_id: artifact_ref_identity_key(ref)
            for candidate_id, ref in self.native_result_refs.items()
        }
        if (
            self.frontier_ids != expected_frontier
            or self.dominated_by != expected_dominated
            or actual_refs != expected_refs
            or any(
                row.status != "feasible"
                for row in self.run.trials
                if row.candidate_id in self.frontier_ids
            )
            or self.run.strategy != "approximation_first"
            or self.run.elapsed_ns != 0
            or self.run.scheduled != tuple(sorted(expected_refs))
            or self.run.cheap_order != tuple(sorted(expected_refs))
            or self.run.budget.joint_trials != len(expected_refs)
            or self.run.budget.work_units != len(expected_refs)
            or self.run.native_stage_b != len(expected_refs)
            or any(row.duration_ns != 0 or row.completed_ns is not None for row in self.run.trials)
        ):
            raise ValueError("trajectory_comparison_replay_mismatch")
        return self


class _VersionedProjection(_Projection):
    """A projection whose persisted rule version identifies its replay semantics."""

    rule_version: _VersionedRule = _RULE


class _Receipt(_Record):
    rule_version: _VersionedRule = _RULE
    request: PolicyTrajectoryRequest
    effects: dict[str, SimulationResultRef]
    projection: _VersionedProjection


class _LegacyReceipt(_Record):
    """The exact original v1 receipt shape, with no later rule or pool fields."""

    request: PolicyTrajectoryRequest
    effects: dict[str, SimulationResultRef]
    projection: _Projection


type _TrajectoryReceipt = _Receipt | _LegacyReceipt


class PolicyTrajectoryRead(_Projection):
    """Fresh trajectory reader output with all bound inputs and visible limitations."""

    result_ref: ArtifactRef
    request: PolicyTrajectoryRequest
    authority_boundary: AuthorityBoundary
    currency: _Name
    incumbent_ref: ArtifactRef | None = None
    capacity_ref: ArtifactRef
    capacity_basis: Literal["observed_local_ledger", "planned_capacity"]
    ledger_available_at: AwareDatetime
    audited_through: date
    rule_version: Literal["policy-trajectory.v1"] | _VersionedRule
    alternative_comparison: TrajectoryAlternativeComparison
    authority_purpose: Literal["local_candidate_trajectory"] = "local_candidate_trajectory"

    @model_validator(mode="after")
    def _comparison_matches_receipt(self) -> Self:
        if artifact_ref_identity_key(
            self.alternative_comparison.source_trajectory_ref
        ) != artifact_ref_identity_key(self.result_ref):
            raise ValueError("trajectory_comparison_receipt_mismatch")
        plans = {plan.strategy_id: plan for plan in self.plans}
        trials = {trial.candidate_id: trial for trial in self.alternative_comparison.run.trials}
        if len(plans) != len(self.plans) or trials.keys() != plans.keys():
            raise ValueError("trajectory_comparison_plan_denominator_mismatch")
        for strategy_id, plan in plans.items():
            trial = trials[strategy_id]
            status, reasons = _trajectory_plan_comparison_status(plan)
            if (
                trial.status != status
                or trial.reasons != reasons
                or trial.model_values
                != {self.alternative_comparison.model_id: _trajectory_plan_comparison_values(plan)}
                or trial.joint_result_ref is None
                or artifact_ref_identity_key(trial.joint_result_ref)
                != artifact_ref_identity_key(plan.native_result_ref)
                or not trial.cache_hit
                or trial.work_units
            ):
                raise ValueError("trajectory_comparison_plan_binding_mismatch")
        return self

    @model_serializer(mode="wrap")
    def _serialize_legacy_projection(
        self, handler: SerializerFunctionWrapHandler
    ) -> dict[str, Any]:
        payload = handler(self)
        if self.rule_version == _LEGACY_RULE:
            payload["request"].pop("required_delivery_capacities", None)
            for plan in (*payload["plans"], payload["selected_path"]):
                plan.pop("required_delivery_capacities", None)
                for day in plan["calendar"]:
                    day.pop("available_operator_minutes", None)
                    day.pop("operator_pool_usage", None)
        return payload


@dataclass(frozen=True)
class _Program:
    source: ArtifactRef
    outcome: SimulationResultRef
    actions: tuple[InterventionSpec, ...]
    channels: dict[str, str]


@dataclass(frozen=True)
class _Basis:
    history: TrajectoryHistory
    capacities: dict[tuple[date, str], DeliveryCapacityBucket]
    operator_pools: dict[tuple[date, date, str], OperatorCapacityPool]
    incumbent: TemporalPolicyBaselineRead | None
    issues: tuple[str, ...]


def _schema(kind: str) -> SchemaInfo:
    return SchemaInfo(name=f"polisyos.{kind}", version="1.0")


def _edge(ref: ArtifactRef, role: str) -> InputRef:
    if ref.manifest_profile_sha256 is None:
        raise ValueError(f"trajectory_exact_selected_input_required:{role}")
    return input_ref_from_artifact_ref(ref, role=role)


def _identity(ref: ArtifactRef) -> tuple[str, str, str, str | None]:
    return artifact_ref_identity_key(ref)


def _write(store: FileSystemCAS, record: _Record, kind: str, inputs: list[InputRef]) -> ArtifactRef:
    is_trajectory_receipt = kind == _PREFIX
    producer = _PRODUCER_V1
    schema = _schema(kind)
    if isinstance(record, TrajectoryHistory) and record.has_contingencies:
        producer, schema = _CONTINGENT_PRODUCER, _CONTINGENT_HISTORY_SCHEMA
    payload: object = record
    if is_trajectory_receipt:
        if not isinstance(record, _Receipt):
            raise ValueError("trajectory_v2_receipt_model_required")
        producer, schema = _TRAJECTORY_PROFILES[record.rule_version]
        payload = record.model_dump(mode="json", exclude_none=True)
        projection_payload = payload["projection"]
        plans = (*record.projection.plans, record.projection.selected_path)
        payload_plans = (*projection_payload["plans"], projection_payload["selected_path"])
        for plan, plan_payload in zip(plans, payload_plans, strict=True):
            for day, day_payload in zip(plan.calendar, plan_payload["calendar"], strict=True):
                day_payload["available_operator_minutes"] = day.available_operator_minutes
    return store.put_json(
        payload,
        PutOptions(
            kind=kind,
            media_type="application/json",
            producer=producer,
            schema=schema,
            inputs=inputs,
        ),
        return_selected_profile=True,
    )


def _read[T: _Record](store: FileSystemCAS, ref: ArtifactRef, kind: str, model: type[T]) -> T:
    _edge(ref, "selected")
    manifest = store.get_manifest(ref)
    if ref.kind != kind:
        raise ValueError("trajectory_producer_or_kind_changed")
    record = validate_core_model_json_artifact(model, store, ref)
    producer, schema = _PRODUCER_V1, _schema(kind)
    if isinstance(record, TrajectoryHistory) and record.has_contingencies:
        producer, schema = _CONTINGENT_PRODUCER, _CONTINGENT_HISTORY_SCHEMA
    if manifest.producer != producer or manifest.artifact_schema != schema:
        raise ValueError("trajectory_producer_or_kind_changed")
    return record


def _history_inputs(history: TrajectoryHistory) -> list[InputRef]:
    inputs = [_edge(history.world_ref, "world"), _edge(history.capacity_ref, "capacity")]
    if history.incumbent_ref is not None:
        inputs.append(_edge(history.incumbent_ref, "incumbent"))
    return inputs


def persist_trajectory_history(store: FileSystemCAS, history: TrajectoryHistory) -> ArtifactRef:
    """Select the exact operating facts for detached attestation by their observer."""
    value = TrajectoryHistory.model_validate(history)
    return _write(store, value, _HISTORY, _history_inputs(value))


def persist_trajectory_observation(
    store: FileSystemCAS, observation: TrajectoryObservation
) -> ArtifactRef:
    """Select one exact timed signpost prior to detached attestation."""
    value = TrajectoryObservation.model_validate(observation)
    return _write(store, value, _SIGNAL, [_edge(value.history_ref, "history")])


def _attested(store: FileSystemCAS, ref: ArtifactRef, trust: PolicyTrajectoryTrust) -> bool:
    verifier = Ed25519Verifier(strict_identity=True)
    key = verifier.load_trusted_key_pem(
        trust.history_key_pem.encode(), identity=trust.history_owner
    )
    result = store.verify_signature(ref, verifier)
    return result.ok and result.key_id == key and result.signer_identity == trust.history_owner


def _days(start: date, until: date) -> tuple[date, ...]:
    return tuple(start + timedelta(days=step) for step in range((until - start).days))


def _basis(
    store: FileSystemCAS, request: PolicyTrajectoryRequest, trust: PolicyTrajectoryTrust
) -> _Basis:
    history = _read(store, request.history_ref, _HISTORY, TrajectoryHistory)
    if (
        list(store.get_manifest(request.history_ref).inputs) != _history_inputs(history)
        or not _attested(store, request.history_ref, trust)
        or history.available_at > request.as_of
    ):
        raise ValueError("trajectory_operating_history_not_admitted")
    # A stopped alternative may deliberately omit an action still named by the ledger.
    origins = {cohort.release_action for cohort in history.cohorts}
    if any(
        row.release_action is not None and row.release_action not in origins
        for row in history.commitments
    ):
        raise ValueError("trajectory_commitment_origin_unresolved")
    limits = []
    capacity = read_policy_delivery_capacity(store, history.capacity_ref)
    if (capacity.case_id, capacity.district) != (history.case_id, history.scope.district):
        raise ValueError("trajectory_capacity_outside_operating_scope")
    capacities = {(row.start_on, row.channel): row for row in capacity.buckets}
    operator_pools = {
        (row.start_on, row.until_on, row.pool_id): row for row in capacity.operator_pools
    }
    if any(row.until_on != row.start_on + timedelta(days=1) for row in capacity.buckets):
        raise ValueError("trajectory_requires_daily_capacity")
    if history.capacity_basis != "observed_local_ledger":
        limits.append("capacity_planned_only")
    if history.complete_through < history.until_on - timedelta(days=1) or any(
        row.due_on >= history.until_on for row in (*history.cohorts, *history.commitments)
    ):
        limits.append("end_of_horizon_censoring")
    incumbent = None
    if history.incumbent_ref is None:
        limits.append("incumbent_scope_unestablished")
    else:
        incumbent = read_temporal_policy_baseline(
            store, history.incumbent_ref, trust=trust.incumbent
        )
        opening = incumbent.request
        if (
            incumbent.case_id != history.case_id
            or opening.scope != history.scope
            or _identity(opening.world_ref) != _identity(history.world_ref)
            or opening.known_at > request.as_of
            or opening.start_on > history.start_on
            or opening.until_on < history.until_on
            or incumbent.currency_unit != history.currency
        ):
            raise ValueError("trajectory_incumbent_outside_current_calendar")
    return _Basis(history, capacities, operator_pools, incumbent, tuple(limits))


def _program(
    store: FileSystemCAS,
    history: TrajectoryHistory,
    choice: TrajectoryAlternative,
    outcome: SimulationResultRef,
) -> _Program:
    admitted = admit_execution_source(store, outcome)
    basis = admitted.basis
    world = world_model_artifact_views(load_world_model_record(store, history.world_ref))
    if (
        basis is None
        or basis.request != choice.execution
        or basis.effective_step != 0
        or not choice.execution.return_selected_profile
        or choice.execution.actuation_selection_ref is not None
        or _identity(basis.data_snapshot_ref) != _identity(world.data_snapshot_ref)
        or _identity(basis.bound_state_snapshot_ref) != _identity(world.bound_state_snapshot_ref)
        or _identity(basis.input_bindings_ref) != _identity(world.input_bindings_ref)
        or _identity(basis.compile_registry_ref) != _identity(world.registry_bundle_ref)
        or _identity(basis.runtime_registry_ref) != _identity(world.registry_bundle_ref)
    ):
        raise ValueError("trajectory_foundry_execution_scope_mismatch")
    plan = validate_core_model_json_artifact(ExecPlan, store, basis.exec_plan_ref)
    graph = validate_core_model_json_artifact(ProgramGraph, store, basis.program_graph_ref)
    if _identity(plan.program_ref) != _identity(basis.program_graph_ref) or _identity(
        graph.ir_ref
    ) != _identity(basis.trinity_bundle_ref):
        raise ValueError("trajectory_foundry_graph_not_selected")
    bundle = load_trinity_bundle_artifact(ensure_ir_artifact_store(store), graph.ir_ref)
    policy = bundle.policy_spec
    if policy.schema_version != ORDERED_POLICY_SPEC_SCHEMA_VERSION:
        raise ValueError("trajectory_ordered_foundry_program_required")
    interventions = {item.intervention_id: item for item in policy.interventions if item.enabled}
    declared_channels = {
        key: item.measurement_expectations.get("delivery_channel")
        for key, item in interventions.items()
    }
    if declared_channels != choice.channels or not set(interventions) <= {
        row.release_action for row in history.cohorts
    }:
        raise ValueError("trajectory_channels_or_cohorts_not_bound_to_compiled_policy")
    bound_ids = {
        binding.binding_id: tuple(binding.intervention_ids) for binding in policy.mechanism_bindings
    }
    graph_bindings = {
        node.node_id: node.op.params["binding_id"]
        for node in graph.nodes
        if node.op is not None and node.op.op_kind == "apply_mechanism"
    }
    order = tuple(
        action
        for node in plan.order
        if node in graph_bindings
        for action in bound_ids[graph_bindings[node]]
    )
    if (
        len(order) != len(interventions)
        or set(order) != set(interventions)
        or set(choice.channels) != set(interventions)
    ):
        raise ValueError("trajectory_release_inventory_not_covered_by_foundry")
    actions = tuple(interventions[action] for action in order)
    if policy.global_schedule is not None:
        actions = tuple(
            action.model_copy(update={"schedule": policy.global_schedule}) for action in actions
        )
    for row in history.cohorts:
        action = interventions.get(row.release_action)
        if action is not None and (
            tuple(action.target_region_ids) != (row.territory,)
            or action.target_population_type != row.group
        ):
            raise ValueError("trajectory_rollout_group_outside_foundry_action")
    return _Program(graph.ir_ref, outcome, actions, choice.channels)


def _receipt_inputs(
    request: PolicyTrajectoryRequest, effects: dict[str, SimulationResultRef]
) -> list[InputRef]:
    inputs = [_edge(request.history_ref, "history")]
    if request.previous_ref is not None:
        inputs.append(_edge(request.previous_ref, "previous_edition"))
    if request.legal_ref is not None:
        inputs.append(_edge(request.legal_ref, "legal_applicability"))
    inputs.extend(
        _edge(ref, f"signal:{ordinal}") for ordinal, ref in enumerate(request.observation_refs)
    )
    inputs.extend(_edge(effects[item.id], f"executed:{item.id}") for item in request.alternatives)
    return inputs


def _releases(program: _Program, start: date) -> dict[str, date]:
    return {
        row.intervention_id: start + timedelta(days=schedule_range(row.schedule)[0])
        for row in program.actions
    }


def _calendar_prefix(program: _Program, start: date, through: date) -> tuple:
    releases = _releases(program, start)
    return tuple(
        (row.model_dump(mode="json"), program.channels[row.intervention_id])
        for row in program.actions
        if releases[row.intervention_id] < through
    )


def _unavoidable_queue(
    queue: tuple[tuple[TrajectoryCohort, date], ...],
    pending: dict[str, int],
    bucket: DeliveryCapacityBucket | None,
    day: date,
) -> tuple[int, bool]:
    """Bound waiting and missed deadlines even if an unknown bucket served everyone.

    The reported service calendar only allocates known slots. This independent
    FIFO count is a lower bound on demand, never a record of extra services.
    """
    slots = bucket.service_slot_limit if bucket is not None else None
    wait = 0
    missed = False
    for cohort, arrival in queue:
        count = pending[cohort.id]
        if not count:
            continue
        wait = max(wait, (day - arrival).days)
        if slots is None:
            pending[cohort.id] = 0
        else:
            allocated = min(count, slots)
            pending[cohort.id] -= allocated
            slots -= allocated
        if day > cohort.due_on or (day == cohort.due_on and pending[cohort.id]):
            missed = True
    return wait, missed


def _allocate_day(
    day: date,
    channel: str,
    bucket: DeliveryCapacityBucket,
    queue: tuple[tuple[TrajectoryCohort, date], ...],
    remaining: dict[str, int],
) -> tuple[TrajectoryService, ...]:
    requests = tuple((row, arrival) for row, arrival in queue for _ in range(remaining[row.id]))
    served, _ = allocate_delivery_slots(bucket.service_slot_limit, requests)
    batches: dict[tuple[str, date], int] = defaultdict(int)
    for row, arrival in served:
        remaining[row.id] -= 1
        batches[row.id, arrival] += 1
    return tuple(
        TrajectoryService(
            cohort_id=row.id,
            territory=row.territory,
            group=row.group,
            channel=channel,
            released_on=arrival,
            served_on=day,
            people=batches[row.id, arrival],
            queue_wait_days=(day - arrival).days,
            access_wait_days=(day - row.eligible_on).days,
        )
        for row, arrival in queue
        if batches[row.id, arrival]
    )


def _allocate_shared_pool_day(
    day: date,
    available_minutes: int,
    channels: dict[
        str,
        tuple[DeliveryCapacityBucket, tuple[tuple[TrajectoryCohort, date], ...]],
    ],
    remaining: dict[str, int],
) -> tuple[tuple[TrajectoryService, ...], int, int, bool]:
    requests = []
    physical_queues: dict[str, tuple[tuple[TrajectoryCohort, date], ...]] = {}
    for channel, (bucket, queue) in sorted(channels.items()):
        ranked = tuple(
            (cohort, arrival, ordinal)
            for cohort, arrival in queue
            for ordinal in range(remaining[cohort.id])
        )
        physical, physical_queue = allocate_delivery_slots(bucket.available_slots, ranked)
        physical_queues[channel] = tuple((cohort, arrival) for cohort, arrival, _ in physical_queue)
        requests.extend(
            OperatorCapacityRequest(
                item=(cohort, arrival),
                channel=channel,
                minutes=bucket.operator_minutes_per_delivery,
                priority=bucket.operator_allocation_priority,
                ready_on=arrival,
                stable_id=cohort.id,
                ordinal=ordinal,
            )
            for cohort, arrival, ordinal in physical
        )
    allocation = allocate_operator_capacity(available_minutes, tuple(requests))
    batches: dict[tuple[str, str, date], int] = defaultdict(int)
    for request in allocation.served:
        cohort, arrival = request.item
        remaining[cohort.id] -= 1
        batches[request.channel, cohort.id, arrival] += 1
    services = []
    for channel, (_bucket, queue) in sorted(channels.items()):
        for cohort, arrival in queue:
            people = batches[channel, cohort.id, arrival]
            if not people:
                continue
            services.append(
                TrajectoryService(
                    cohort_id=cohort.id,
                    territory=cohort.territory,
                    group=cohort.group,
                    channel=channel,
                    released_on=arrival,
                    served_on=day,
                    people=people,
                    queue_wait_days=(day - arrival).days,
                    access_wait_days=(day - cohort.eligible_on).days,
                )
            )
    queued_people = len(allocation.queued) + sum(len(rows) for rows in physical_queues.values())
    return (
        tuple(services),
        allocation.used_minutes,
        queued_people,
        allocation.priority_established,
    )


def _contingent_reading(row: TrajectoryCommitment, issued_on: date | None) -> ContingentReading:
    terms = row.contingency
    if terms is None:
        raise ValueError("trajectory_contingent_terms_required")

    def covered(net_loss: int) -> int:
        # One final settlement, rounded down once in minor currency units.
        return min(row.amount_minor, net_loss * terms.coverage_bps // 10_000)

    reading = ContingentReading(
        commitment_id=row.id,
        issuer=terms.issuer,
        group=row.group,
        cap_minor=row.amount_minor,
        due_on=row.due_on,
        status="not_issued",
        exposure_minor=0,
    )
    if issued_on is None:
        return reading
    if not terms.issue_from <= issued_on <= terms.issue_through:
        return reading.model_copy(update={"status": "issuance_blocked"})
    assessment = terms.assessment
    if assessment is None or assessment.status == "contested":
        return reading.model_copy(
            update={
                "issued_on": issued_on,
                "status": "pending" if assessment is None else "contested",
                "exposure_minor": covered(terms.eligible_minor),
            }
        )
    payout = 0
    if assessment.status == "triggered":
        if assessment.loss_minor is None or assessment.recovery_minor is None:
            raise ValueError("trajectory_contingent_loss_not_established")
        payout = covered(assessment.loss_minor - assessment.recovery_minor)
    return reading.model_copy(
        update={
            "issued_on": issued_on,
            "status": assessment.status,
            "payout_minor": payout,
        }
    )


def _calendar(
    basis: _Basis,
    strategy_id: str,
    program: _Program,
    *,
    switch_on: date | None = None,
    required_delivery_capacities: tuple[Literal["service_slot", "operator_minute"], ...] = (
        "service_slot",
    ),
) -> TrajectoryPlan:
    history = basis.history
    releases = _releases(program, history.start_on)
    remaining = {row.id: row.people for row in history.cohorts}
    unavoidable = remaining.copy()
    original_cohorts = {row.id: row for row in history.cohorts}
    admitted_groups: dict[str, int] = defaultdict(int)
    totals: dict[str, int] = defaultdict(int)
    for row in history.cohorts:
        totals[row.group] += row.people
    obligations = tuple(
        (row, row.incurred_on if row.release_action is None else releases.get(row.release_action))
        for row in history.commitments
    )
    readings = {
        row.id: _contingent_reading(row, issued_on)
        for row, issued_on in obligations
        if row.contingency is not None
    }
    unresolved = {
        reading.commitment_id
        for reading in readings.values()
        if reading.status in ("pending", "contested")
    }
    calendar = []
    max_wait = 0
    flags = set(basis.issues)
    for reading in readings.values():
        if reading.status in ("pending", "contested", "issuance_blocked"):
            flags.add(f"contingent_{reading.status}")
    if any(
        incurred_on is not None and incurred_on > row.due_on for row, incurred_on in obligations
    ):
        flags.add("incurred_commitment_misses_due_date")
    for day in _days(history.start_on, history.until_on):
        routed: dict[str, list[tuple[TrajectoryCohort, date]]] = defaultdict(list)
        for row in history.cohorts:
            action_day = releases.get(row.release_action)
            if action_day is not None:
                released = max(action_day, row.first_ready_on)
                if remaining[row.id] and released <= day:
                    routed[program.channels[row.release_action]].append((row, released))
        day_capacity = {
            channel: capacity
            for (start, channel), capacity in basis.capacities.items()
            if start == day
        }
        delivery = []
        waiting = 0
        minutes = 0
        queues: dict[str, tuple[tuple[TrajectoryCohort, date], ...]] = {}
        for channel, rows in sorted(routed.items()):
            queue = tuple(sorted(rows, key=lambda item: (item[1], item[0].id)))
            queues[channel] = queue
            bucket = day_capacity.get(channel)
            if bucket is not None and bucket.operator_pool_id is not None:
                continue
            wait, missed = _unavoidable_queue(queue, unavoidable, bucket, day)
            max_wait = max(max_wait, wait)
            if missed or wait > history.maximum_wait_days:
                flags.add("waiting_or_access_limit_exceeded")
            if bucket is None:
                flags.add("delivery_bucket_unestablished")
                waiting += sum(remaining[row.id] for row, _ in queue)
                continue
            if (
                "operator_minute" in required_delivery_capacities
                and bucket.operator_pool_id is None
                and bucket.available_operator_minutes is None
                and any(remaining[row.id] for row, _ in queue)
            ):
                flags.add("operator_capacity_unestablished")
            served = _allocate_day(day, channel, bucket, queue, remaining)
            for row in served:
                if row.served_on <= original_cohorts[row.cohort_id].due_on:
                    admitted_groups[row.group] += row.people
            minutes += bucket.operator_minutes_per_delivery * sum(item.people for item in served)
            delivery.extend(served)
        pool_usage = []
        pooled_bucket_channels: dict[str, dict[str, DeliveryCapacityBucket]] = defaultdict(dict)
        for channel, bucket in day_capacity.items():
            if bucket.operator_pool_id is not None:
                pooled_bucket_channels[bucket.operator_pool_id][channel] = bucket
        for pool_id, buckets in sorted(pooled_bucket_channels.items()):
            pool = basis.operator_pools[(day, day + timedelta(days=1), pool_id)]
            channels = {
                channel: (bucket, queues.get(channel, ())) for channel, bucket in buckets.items()
            }
            services, used_minutes, queued_people, priority_established = _allocate_shared_pool_day(
                day, pool.available_minutes, channels, remaining
            )
            delivery.extend(services)
            minutes += used_minutes
            for service in services:
                cohort = original_cohorts[service.cohort_id]
                if service.served_on <= cohort.due_on:
                    admitted_groups[service.group] += service.people
            if not priority_established:
                flags.add("operator_pool_allocation_unestablished")

            # The observed calendar cannot record service in an unreported week.
            # Replaying the pool on the optimistic backlog keeps such people from
            # crowding out later arrivals in the independent impossibility proof.
            optimistic = unavoidable.copy()
            _, _, _, resolved = _allocate_shared_pool_day(
                day, pool.available_minutes, channels, optimistic
            )
            for bucket, queue in channels.values():
                if not resolved:
                    wait, missed = _unavoidable_queue(queue, unavoidable, bucket, day)
                    max_wait = max(max_wait, wait)
                    if missed or wait > history.maximum_wait_days:
                        flags.add("waiting_or_access_limit_exceeded")
                    continue
                for cohort, arrival in queue:
                    if not unavoidable[cohort.id]:
                        continue
                    wait = (day - arrival).days
                    max_wait = max(max_wait, wait)
                    if (
                        day > cohort.due_on
                        or (day == cohort.due_on and optimistic[cohort.id])
                        or wait > history.maximum_wait_days
                    ):
                        flags.add("waiting_or_access_limit_exceeded")
                    unavoidable[cohort.id] = optimistic[cohort.id]
            pool_usage.append(
                OperatorPoolUsage(
                    pool_id=pool_id,
                    start_on=day,
                    until_on=day + timedelta(days=1),
                    available_minutes=pool.available_minutes,
                    used_minutes=used_minutes,
                    queued_people=queued_people,
                    allocation_status=("resolved" if priority_established else "not_established"),
                )
            )
        for channel, queue in queues.items():
            if day_capacity.get(channel) is not None:
                waiting += sum(remaining[row.id] for row, _ in queue)
        incurred = sum(
            amount
            for row, incurred_on in obligations
            if incurred_on is not None and incurred_on <= day and row.due_on == day
            if (amount := readings[row.id].payout_minor if row.id in readings else row.amount_minor)
            is not None
        )
        if day == switch_on:
            incurred += history.change_cost_minor
        calendar.append(
            TrajectoryDay(
                on=day,
                started_actions=tuple(name for name, start in releases.items() if start == day),
                delivery=tuple(delivery),
                new_slots=sum(row.available_slots for row in day_capacity.values()),
                incumbent_slots=sum(row.incumbent_slots for row in day_capacity.values()),
                used_slots=sum(item.people for item in delivery)
                + sum(row.incumbent_slots for row in day_capacity.values()),
                available_operator_minutes=(
                    sum(row.available_minutes for row in pool_usage)
                    + sum(
                        row.available_operator_minutes
                        for row in day_capacity.values()
                        if row.operator_pool_id is None
                        and row.available_operator_minutes is not None
                    )
                    if day_capacity
                    and all(
                        row.operator_pool_id is not None
                        or row.available_operator_minutes is not None
                        for row in day_capacity.values()
                    )
                    else None
                ),
                operator_minutes=minutes,
                waiting_people=waiting,
                cost_minor=incurred,
                unresolved_cost_ids=tuple(
                    row.id
                    for row in history.commitments
                    if row.id in unresolved and row.due_on == day
                ),
                operator_pool_usage=tuple(pool_usage),
            )
        )
    if any(unavoidable[row.id] and row.due_on < history.until_on for row in history.cohorts):
        flags.add("waiting_or_access_limit_exceeded")
    if remaining and any(remaining.values()):
        flags.add("unserved_cohort_tail")
    hard_limits = {
        "contingent_issuance_blocked",
        "waiting_or_access_limit_exceeded",
        "incurred_commitment_misses_due_date",
    }
    status = "infeasible" if flags & hard_limits else "conditional" if flags else "feasible"
    first_day = next((day for day in calendar if day.started_actions), None)
    return TrajectoryPlan(
        strategy_id=strategy_id,
        program_ref=program.source,
        native_result_ref=program.outcome,
        plan_status=status,
        required_delivery_capacities=required_delivery_capacities,
        limitations=tuple(sorted(flags)),
        calendar=tuple(calendar),
        remaining_by_cohort=remaining,
        contingent_readings=tuple(readings.values()),
        open_commitments=tuple(
            row
            for row, incurred_on in obligations
            if incurred_on is not None
            and incurred_on < history.until_on
            and (history.until_on <= row.due_on or row.id in unresolved)
            and (
                row.id not in readings
                or row.id in unresolved
                or readings[row.id].payout_minor not in (None, 0)
            )
        ),
        timely_access_by_group={
            group: (admitted_groups[group], total) for group, total in totals.items()
        },
        peak_used_slots=max((day.used_slots for day in calendar), default=0),
        peak_operator_minutes=max((day.operator_minutes for day in calendar), default=0),
        first_started_actions=first_day.started_actions if first_day is not None else (),
        first_start_reversible=first_day is not None
        and not any(
            incurred_on == first_day.on and row.release_action is not None
            for row, incurred_on in obligations
        ),
        maximum_observed_wait_days=max_wait,
        total_available_slots=sum(day.new_slots for day in calendar),
        incurred_cost_minor=sum(day.cost_minor for day in calendar),
    )


def _observation(
    store: FileSystemCAS,
    request: PolicyTrajectoryRequest,
    history: TrajectoryHistory,
    trust: PolicyTrajectoryTrust,
) -> tuple[ArtifactRef | None, TrajectoryObservation | None, str | None]:
    available = []
    unseen = False
    unauthorized = False
    nonobservations = False
    for ref in request.observation_refs:
        row = _read(store, ref, _SIGNAL, TrajectoryObservation)
        if (
            _identity(row.history_ref) != _identity(request.history_ref)
            or row.signal_id != history.signal_id
            or list(store.get_manifest(ref).inputs) != [_edge(row.history_ref, "history")]
            or not _attested(store, ref, trust)
        ):
            unauthorized = True
        elif row.source_kind != "observation":
            nonobservations = True
        elif row.verified_at > request.as_of:
            unseen = True
        else:
            available.append((ref, row))
    if not available:
        reason = (
            "signpost_unavailable_at_decision"
            if unseen
            else "signpost_scope_or_signature_unverified"
            if unauthorized
            else "forecast_or_latent_signpost"
            if nonobservations
            else "observe_before_switching"
        )
        return None, None, reason
    latest = max((row.measured_at, row.verified_at) for _, row in available)
    selected = [
        (ref, row) for ref, row in available if (row.measured_at, row.verified_at) == latest
    ]
    if len({(row.lower, row.upper) for _, row in selected}) != 1:
        return None, None, "contested_current_signpost"
    ref, row = min(selected, key=lambda item: str(item[0].artifact_id))
    return ref, row, None


def _action_signatures(
    program: _Program, start: date
) -> dict[str, tuple[InterventionSpec, str, date]]:
    releases = _releases(program, start)
    return {
        action.intervention_id: (
            action,
            program.channels[action.intervention_id],
            releases[action.intervention_id],
        )
        for action in program.actions
    }


def _changed_actions(initial: _Program, alternative: _Program, start: date) -> tuple[str, ...]:
    opening = _action_signatures(initial, start)
    amended = _action_signatures(alternative, start)
    return tuple(
        identifier
        for identifier in sorted(opening.keys() | amended.keys())
        if opening.get(identifier) != amended.get(identifier)
    )


def _legal_status(
    store: FileSystemCAS,
    request: PolicyTrajectoryRequest,
    history: TrajectoryHistory,
    target: _Program,
    action_ids: tuple[str, ...],
    effective_on: date,
    trust: PolicyTrajectoryTrust,
    *,
    allow_reviewed_exception: bool,
) -> tuple[bool, str | None, bool]:
    if request.legal_ref is None:
        return False, None, False
    legal = read_legal_action_applicability(store, request.legal_ref, trust=trust.legal)
    if legal.request.as_of != effective_on or legal.request.known_at != request.as_of:
        return False, None, False
    # The jurisdiction/beneficiary scope is taken from the exact operating
    # ledger and compiled action. A sound Lex result for a neighboring release
    # is not a permission to cross this transition.
    known_actions = {row.intervention_id: row for row in target.actions}
    owners = set()
    used_reviewed_exception = False
    for action in action_ids:
        candidate = known_actions.get(action)
        if (
            candidate is None
            or len(candidate.target_region_ids) != 1
            or candidate.target_population_type is None
        ):
            return False, None, used_reviewed_exception
        matching = [
            row
            for row in legal.actions
            if row.target.step_id == action
            and _identity(row.target.policy_ref) == _identity(target.source)
            and row.target.requirement_id == history.switch_requirement_id
            and (
                row.target.scope.jurisdiction,
                row.target.scope.territory,
                row.target.scope.population,
                row.target.scope.purpose,
                row.target.scope.recipient,
                row.target.scope.audience,
            )
            == (
                history.jurisdiction,
                candidate.target_region_ids[0],
                candidate.target_population_type,
                history.switch_purpose,
                history.switch_recipient,
                history.switch_audience,
            )
        ]
        if len(matching) != 1:
            return False, None, used_reviewed_exception
        finding = matching[0]
        owner = finding.external_owner
        if (
            finding.status != "admissible"
            or finding.effect_status != "effective"
            or finding.competence_status != "verified"
            or owner is None
        ):
            return False, owner, used_reviewed_exception
        if not finding.act_refs:
            # Replay establishes the scoped rule and its applicable window.
            # An empty set of acts can only qualify through that reviewed rule.
            if (
                not allow_reviewed_exception
                or finding.rule_ref is None
                or finding.relation_ref is None
                or finding.transition is None
                or finding.transition.requires_act
                or finding.notice_status != "not_required"
            ):
                return False, owner, used_reviewed_exception
            used_reviewed_exception = True
        owners.add(owner)
    return bool(owners), ", ".join(sorted(owners)) if owners else None, used_reviewed_exception


def _same_frozen_case(before: PolicyTrajectoryRequest, after: PolicyTrajectoryRequest) -> bool:
    revision_fields = {"as_of", "previous_ref", "observation_refs", "legal_ref"}
    return before.model_dump(mode="json", exclude=revision_fields) == after.model_dump(
        mode="json", exclude=revision_fields
    )


@dataclass(frozen=True)
class _TransitionOutcome:
    strategy_id: str
    plan: TrajectoryPlan
    decision: TrajectoryDecision
    used_reviewed_exception: bool = False


def _transition(
    store: FileSystemCAS,
    request: PolicyTrajectoryRequest,
    basis: _Basis,
    programs: dict[str, _Program],
    plans: dict[str, TrajectoryPlan],
    previous: _TrajectoryReceipt | None,
    trust: PolicyTrajectoryTrust,
    *,
    allow_reviewed_exception: bool,
) -> _TransitionOutcome:
    history = basis.history
    incumbent = request.initial_id
    opening = plans[incumbent]
    rule = request.switching
    selected_observation = None
    row = None

    def retained(
        code: str,
        next_step: str,
        *,
        state: Literal["conditional", "retained"] = "conditional",
        owner: str | None = None,
        used_reviewed_exception: bool = False,
    ) -> _TransitionOutcome:
        return _TransitionOutcome(
            incumbent,
            opening,
            TrajectoryDecision(
                state=state,
                decision_at=request.as_of,
                reasons=(code,),
                selected_observation_ref=selected_observation,
                external_legal_owner=owner,
                observation=row,
                next_step=next_step,
            ),
            used_reviewed_exception=used_reviewed_exception,
        )

    if rule is None:
        return _TransitionOutcome(
            incumbent, opening, TrajectoryDecision(state="fixed", decision_at=request.as_of)
        )
    if previous is not None and previous.projection.decision.effective_on is not None:
        fact = previous.projection.decision
        if (
            fact.effective_on is not None
            and fact.effective_on <= request.as_of.astimezone(UTC).date()
        ):
            # Do not erase an earlier transition when reappraising its remaining
            # effects. Replay preserves that edition and the already incurred
            # commitments. A current license for later action is a separate fact.
            old = previous.projection.selected_path
            return _TransitionOutcome(
                old.strategy_id,
                old.model_copy(
                    update={
                        "plan_status": "conditional",
                        "limitations": tuple(
                            sorted(
                                {
                                    *old.limitations,
                                    "post_transition_current_authority_unestablished",
                                }
                            )
                        ),
                    }
                ),
                TrajectoryDecision(
                    state="conditional",
                    decision_at=request.as_of,
                    effective_on=fact.effective_on,
                    reasons=("post_transition_current_authority_unestablished",),
                    selected_observation_ref=fact.selected_observation_ref,
                    selected_legal_ref=fact.selected_legal_ref,
                    external_legal_owner=fact.external_legal_owner,
                    observation=fact.observation,
                    retained_commitments=fact.retained_commitments,
                    next_step="reconcile_the_retained_path_with_the_current_owner",
                ),
            )
    if request.as_of > rule.decision_deadline:
        return retained(
            "transition_window_closed", "retain_the_previous_schedule", state="retained"
        )

    selected_observation, row, issue = _observation(store, request, history, trust)
    if issue is not None or row is None:
        return retained(issue or "signpost_unestablished", "obtain_a_verified_observation")
    if row.upper < rule.threshold:
        return retained("signpost_below_threshold", "continue_monitoring", state="retained")
    if row.lower < rule.threshold:
        return retained("signpost_interval_crosses_threshold", "refine_the_noisy_measurement")
    if basis.issues:
        return retained("operating_basis_unestablished", "establish_incumbent_capacity_and_tail")

    effective_on = max(rule.earliest_on, request.as_of.astimezone(UTC).date() + timedelta(days=1))
    if not history.start_on <= effective_on < history.until_on:
        return retained("no_future_selected_period", "retain_the_previous_schedule")
    initial_program = programs[incumbent]
    target = programs[rule.target_id]
    if _calendar_prefix(initial_program, history.start_on, effective_on) != _calendar_prefix(
        target, history.start_on, effective_on
    ):
        return retained(
            "transition_would_rewrite_accrued_actions", "recompile_only_the_future_suffix"
        )
    changed = _changed_actions(initial_program, target, history.start_on)
    if not changed or plans[rule.target_id].plan_status != "feasible":
        return retained("target_trajectory_unestablished", "resolve_future_resources_and_due_dates")
    authorized, owner, used_reviewed_exception = _legal_status(
        store,
        request,
        history,
        target,
        changed,
        effective_on,
        trust,
        allow_reviewed_exception=allow_reviewed_exception,
    )
    if not authorized:
        return retained(
            "switching_authority_unestablished",
            f"obtain_qualified_act_from:{owner}" if owner else "obtain_qualified_transition_act",
            owner=owner,
            used_reviewed_exception=used_reviewed_exception,
        )
    planned = _calendar(
        basis,
        rule.target_id,
        target,
        switch_on=effective_on,
        required_delivery_capacities=request.required_delivery_capacities,
    )
    old = opening if previous is None else previous.projection.selected_path
    if tuple(row for row in planned.calendar if row.on < effective_on) != tuple(
        item for item in old.calendar if item.on < effective_on
    ):
        raise ValueError("trajectory_prefix_flow_replay_mismatch")
    releases = _releases(initial_program, history.start_on)
    retained_commitments = tuple(
        row
        for row in history.commitments
        if (incurred_on := row.incurred_on or releases.get(row.release_action or "")) is not None
        and incurred_on < effective_on <= row.due_on
    )
    return _TransitionOutcome(
        rule.target_id,
        planned,
        TrajectoryDecision(
            state="modeled_switch",
            decision_at=request.as_of,
            effective_on=effective_on,
            selected_observation_ref=selected_observation,
            selected_legal_ref=request.legal_ref,
            external_legal_owner=owner,
            observation=row,
            retained_commitments=retained_commitments,
            next_step="review_the_candidate_suffix_with_the_operating_owner",
        ),
        used_reviewed_exception=used_reviewed_exception,
    )


def _project(
    store: FileSystemCAS,
    request: PolicyTrajectoryRequest,
    effects: dict[str, SimulationResultRef],
    previous: _TrajectoryReceipt | None,
    trust: PolicyTrajectoryTrust,
    *,
    allow_reviewed_exception: bool,
) -> tuple[_VersionedProjection, str]:
    if set(effects) != {item.id for item in request.alternatives}:
        raise ValueError("trajectory_native_result_denominator_mismatch")
    if previous is not None and any(
        _identity(effects[key]) != _identity(previous.effects[key]) for key in effects
    ):
        raise ValueError("trajectory_prior_selected_native_result_changed")
    basis = _basis(store, request, trust)
    programs = {
        row.id: _program(store, basis.history, row, effects[row.id]) for row in request.alternatives
    }
    plans = {
        key: _calendar(
            basis,
            key,
            program,
            required_delivery_capacities=request.required_delivery_capacities,
        )
        for key, program in programs.items()
    }
    transition = _transition(
        store,
        request,
        basis,
        programs,
        plans,
        previous,
        trust,
        allow_reviewed_exception=allow_reviewed_exception,
    )
    rule_version: _VersionedRule = _CONTINGENT_RULE if basis.history.has_contingencies else _RULE
    # A refusal can depend on the exception rule when a later action lacks evidence.
    if transition.used_reviewed_exception:
        rule_version = _REVIEWED_EXCEPTION_RULE
    incumbent = basis.incumbent
    return _VersionedProjection(
        rule_version=rule_version,
        selected_id=transition.strategy_id,
        incumbent_scope=incumbent.request.scope if incumbent is not None else None,
        incumbent_periods=tuple(
            (item.start_on, item.until_on, item.rule_edition.rule_ref) for item in incumbent.periods
        )
        if incumbent is not None
        else (),
        incumbent_last_confirmed=incumbent.last_confirmed if incumbent is not None else None,
        incumbent_conditional_estimate=incumbent.conditional_current_estimate
        if incumbent is not None
        else None,
        plans=tuple(plans.values()),
        selected_path=transition.plan,
        decision=transition.decision,
    ), basis.history.currency


def _previous(
    store: FileSystemCAS,
    request: PolicyTrajectoryRequest,
    trust: PolicyTrajectoryTrust,
    checked: frozenset[str],
) -> _TrajectoryReceipt | None:
    if request.previous_ref is None:
        return None
    previous, _ = _replay(store, request.previous_ref, trust, checked)
    if not _same_frozen_case(previous.request, request) or previous.request.as_of >= request.as_of:
        raise ValueError("trajectory_previous_edition_not_compatible")
    if not {_identity(ref) for ref in previous.request.observation_refs} <= {
        _identity(ref) for ref in request.observation_refs
    }:
        raise ValueError("trajectory_known_history_removed_from_revision")
    return previous


def _require_v1_capacity(store: FileSystemCAS, receipt: _LegacyReceipt) -> None:
    history = _read(store, receipt.request.history_ref, _HISTORY, TrajectoryHistory)
    manifest = store.get_manifest(history.capacity_ref)
    if (
        manifest.artifact_schema is None
        or manifest.artifact_schema.name != "polisyos.runtime.quality.policy_delivery_capacity"
        or manifest.artifact_schema.version != "1.0"
        or manifest.producer.component != "polisyos.runtime.quality.policy_delivery_incidence"
        or manifest.producer.version != "policy-delivery-incidence.v1"
    ):
        raise ValueError("trajectory_v1_capacity_version_not_admitted")


def _validate_v1_wire_shape(payload: object) -> None:
    if not isinstance(payload, dict):
        raise ValueError("trajectory_v1_receipt_shape_invalid")
    request = payload.get("request")
    projection = payload.get("projection")
    plans = projection.get("plans") if isinstance(projection, dict) else None
    selected_path = projection.get("selected_path") if isinstance(projection, dict) else None
    if (
        "rule_version" in payload
        or not isinstance(request, dict)
        or "required_delivery_capacities" in request
        or not isinstance(projection, dict)
        or "rule_version" in projection
        or not isinstance(plans, list)
        or not isinstance(selected_path, dict)
    ):
        raise ValueError("trajectory_v1_receipt_shape_invalid")
    for plan in (*plans, selected_path):
        if (
            not isinstance(plan, dict)
            or "required_delivery_capacities" in plan
            or "contingent_readings" in plan
        ):
            raise ValueError("trajectory_v1_receipt_shape_invalid")
        calendar = plan.get("calendar")
        if not isinstance(calendar, list) or any(
            not isinstance(day, dict)
            or "available_operator_minutes" in day
            or "operator_pool_usage" in day
            or "unresolved_cost_ids" in day
            for day in calendar
        ):
            raise ValueError("trajectory_v1_receipt_shape_invalid")


def _read_trajectory_receipt(store: FileSystemCAS, ref: ArtifactRef) -> _TrajectoryReceipt:
    _edge(ref, "selected")
    manifest = store.get_manifest(ref)
    if ref.kind != _PREFIX:
        raise ValueError("trajectory_producer_or_kind_changed")
    if manifest.producer == _PRODUCER_V1 and manifest.artifact_schema == _LEGACY_TRAJECTORY_SCHEMA:
        _validate_v1_wire_shape(load_core_json_artifact(store, ref))
        receipt = validate_core_model_json_artifact(_LegacyReceipt, store, ref)
        _require_v1_capacity(store, receipt)
        return receipt
    for rule, (producer, schema) in _TRAJECTORY_PROFILES.items():
        if manifest.producer == producer and manifest.artifact_schema == schema:
            current = validate_core_model_json_artifact(_Receipt, store, ref)
            if current.rule_version != rule or current.projection.rule_version != rule:
                raise ValueError("trajectory_receipt_rule_mismatch")
            return current
    raise ValueError("trajectory_producer_or_kind_changed")


def _replay(
    store: FileSystemCAS,
    ref: ArtifactRef,
    trust: PolicyTrajectoryTrust,
    checked: frozenset[str],
) -> tuple[_TrajectoryReceipt, str]:
    identifier = str(ref.artifact_id)
    if identifier in checked or len(checked) >= 8:
        raise ValueError("trajectory_prior_edition_chain_invalid")
    receipt = _read_trajectory_receipt(store, ref)
    if list(store.get_manifest(ref).inputs) != _receipt_inputs(receipt.request, receipt.effects):
        raise ValueError("trajectory_receipt_selected_lineage_mismatch")
    previous = _previous(store, receipt.request, trust, checked | {identifier})
    projection, currency = _project(
        store,
        receipt.request,
        receipt.effects,
        previous,
        trust,
        allow_reviewed_exception=isinstance(receipt, _Receipt)
        and receipt.rule_version == _REVIEWED_EXCEPTION_RULE,
    )
    replayed_projection: _Projection | _VersionedProjection
    if isinstance(receipt, _LegacyReceipt):
        if projection.rule_version != _RULE:
            raise ValueError("trajectory_receipt_rule_mismatch")
        legacy_payload = projection.model_dump(mode="python")
        legacy_payload.pop("rule_version", None)
        replayed_projection = _Projection.model_validate(legacy_payload)
    else:
        replayed_projection = projection
    if replayed_projection.model_dump(mode="json") != receipt.projection.model_dump(mode="json"):
        raise ValueError("trajectory_projection_semantic_replay_mismatch")
    return receipt, currency


def execute_policy_trajectory(
    store: FileSystemCAS, request: PolicyTrajectoryRequest, *, trust: PolicyTrajectoryTrust
) -> ArtifactRef:
    """Evaluate an exact ordered program set and persist the bounded decision path."""
    request = PolicyTrajectoryRequest.model_validate(request)
    trust = PolicyTrajectoryTrust.model_validate(trust)
    previous = _previous(store, request, trust, frozenset())
    if previous is not None:
        effects = previous.effects
    else:
        _basis(store, request, trust)
        effects = {}
        for variant in request.alternatives:
            result = execute(store, variant.execution)
            if not result.ok or result.simulation_result_ref is None:
                raise ValueError(f"trajectory_native_foundry_execution_refused:{variant.id}")
            effects[variant.id] = result.simulation_result_ref
    projection, _ = _project(
        store, request, effects, previous, trust, allow_reviewed_exception=True
    )
    receipt = _Receipt(
        rule_version=projection.rule_version,
        request=request,
        effects=effects,
        projection=projection,
    )
    return _write(store, receipt, _PREFIX, _receipt_inputs(request, effects))


def _trajectory_plan_comparison_values(plan: TrajectoryPlan) -> dict[str, float]:
    """Project directly recorded queue, timely completion, and cost fields for comparison."""
    return {
        "peak_waiting_people": float(max((day.waiting_people for day in plan.calendar), default=0)),
        "maximum_queue_wait_days": float(plan.maximum_observed_wait_days),
        "completed_by_due_people": float(
            sum(admitted for admitted, _total in plan.timely_access_by_group.values())
        ),
        "incurred_cost_minor": float(plan.incurred_cost_minor),
    }


def _trajectory_plan_comparison_status(
    plan: TrajectoryPlan,
) -> tuple[Literal["feasible", "infeasible", "limited"], tuple[str, ...]]:
    """Keep conditional or incompletely covered calendar plans out of the frontier."""
    if plan.plan_status == "feasible":
        return "feasible", ()
    if plan.plan_status == "infeasible":
        return "infeasible", plan.limitations or ("trajectory_plan_infeasible",)
    return "limited", plan.limitations or ("trajectory_plan_conditional",)


def _compare_verified_trajectory_plans(
    plans: tuple[TrajectoryPlan, ...], currency: str, source_trajectory_ref: ArtifactRef
) -> TrajectoryAlternativeComparison:
    """Compare calendar outcomes on named axes while reusing their native result refs."""
    if len(plans) < 2 or len({plan.strategy_id for plan in plans}) != len(plans):
        raise ValueError("trajectory_comparison_plan_denominator_invalid")
    model_id = _COMPARISON_MODEL_ID
    axes = (
        FiniteProgramAxis(metric_id="peak_waiting_people", unit="people", direction="minimize"),
        FiniteProgramAxis(metric_id="maximum_queue_wait_days", unit="days", direction="minimize"),
        FiniteProgramAxis(metric_id="completed_by_due_people", unit="people", direction="maximize"),
        FiniteProgramAxis(
            metric_id="incurred_cost_minor",
            unit=f"{currency}:minor_unit",
            direction="minimize",
        ),
    )
    by_id = {plan.strategy_id: plan for plan in plans}
    candidates = tuple(
        FiniteProgramCandidate(
            candidate_id=plan.strategy_id,
            mechanism_id="local_trajectory_plan",
            effort_limit=1,
        )
        for plan in plans
    )

    def evaluate(candidate: FiniteProgramCandidate) -> FiniteProgramOutcome:
        plan = by_id[candidate.candidate_id]
        status, reasons = _trajectory_plan_comparison_status(plan)
        return FiniteProgramOutcome(
            status=status,
            joint_result_ref=plan.native_result_ref,
            model_values={model_id: _trajectory_plan_comparison_values(plan)},
            cache_hit=True,
            reasons=reasons,
        )

    run = run_finite_program_search(
        candidates,
        FiniteProgramBudget(joint_trials=len(candidates), work_units=len(candidates)),
        "approximation_first",
        evaluate,
    )
    run = run.model_copy(
        update={
            "elapsed_ns": 0,
            "trials": tuple(
                trial.model_copy(update={"duration_ns": 0, "completed_ns": None})
                for trial in run.trials
            ),
        }
    )
    frontier, dominated = frontier_for_trials(axes, (model_id,), run.trials)
    refs = {plan.strategy_id: plan.native_result_ref for plan in plans}
    return TrajectoryAlternativeComparison(
        source_trajectory_ref=source_trajectory_ref,
        model_id=model_id,
        axes=axes,
        run=run,
        frontier_ids=frontier,
        dominated_by=dominated,
        native_result_refs=refs,
    )


def read_policy_trajectory(
    store: FileSystemCAS, ref: ArtifactRef, *, trust: PolicyTrajectoryTrust
) -> PolicyTrajectoryRead:
    """Reopen an exact selected history and recompute the published candidate path."""
    receipt, currency = _replay(
        store, ref, PolicyTrajectoryTrust.model_validate(trust), frozenset()
    )
    history = _read(store, receipt.request.history_ref, _HISTORY, TrajectoryHistory)
    projection_payload = receipt.projection.model_dump(mode="python")
    projection_payload.pop("rule_version", None)
    return PolicyTrajectoryRead(
        **projection_payload,
        request=receipt.request,
        result_ref=ref,
        currency=currency,
        incumbent_ref=history.incumbent_ref,
        capacity_ref=history.capacity_ref,
        capacity_basis=history.capacity_basis,
        ledger_available_at=history.available_at,
        audited_through=history.complete_through,
        authority_boundary=AuthorityBoundary(
            authoritative_for=["local_candidate_trajectory_comparison"],
            may_not_use_for=[
                "empirical_causal_validation",
                "external_policy_execution",
                "protected_action_authorization",
                "publication_authorization",
            ],
            source_authority="deterministic_producer",
            posture="shadow",
            rule_version_refs=[
                _LEGACY_RULE if isinstance(receipt, _LegacyReceipt) else receipt.rule_version
            ],
            evidence_kind="simulation",
            known_limits=[
                "Daily finite service-slot model with a selected opening Foundry execution.",
                "Each compiled release adds its cohorts once at its effective start.",
                "The incumbent and capacity ledgers cover only the selected local profile.",
                "Reversibility is limited to the opening action's recorded commitments.",
                "Legal applicability is scoped evidence for the candidate transition.",
                *(
                    [
                        "A single final net loss per commitment uses signed local observations "
                        "and floors the covered share to minor units before applying the cap.",
                        "Costs include only amounts established as due in the calendar. "
                        "Unresolved exposure is separate. No payment or issuance is executed.",
                    ]
                    if history.has_contingencies
                    else []
                ),
            ],
        ),
        rule_version=_LEGACY_RULE if isinstance(receipt, _LegacyReceipt) else receipt.rule_version,
        alternative_comparison=_compare_verified_trajectory_plans(
            receipt.projection.plans, currency, ref
        ),
    )
