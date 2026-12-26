"""Evaluate local calendar trajectories from selected programs, capacity, and observations."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, timedelta
from typing import TYPE_CHECKING, Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts import (
    ArtifactRef,
    Ed25519Verifier,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    artifact_ref_identity_key,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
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
    allocate_delivery_slots,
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
from polisyos.scientist.policy_design import CurrentPolicyTrust, PolicySlice

if TYPE_CHECKING:
    from polisyos.core.artifacts import FileSystemCAS, InputRef
    from polisyos.ir.governance import InterventionSpec
    from polisyos.runtime.quality.policy_delivery_incidence import DeliveryCapacityBucket
    from polisyos.runtime.quality.temporal_policy_baseline import TemporalPolicyBaselineRead

_PREFIX = "runtime.quality.policy_trajectory"
_HISTORY = f"{_PREFIX}_history"
_SIGNAL = f"{_PREFIX}_observation"
_PRODUCER = ProducerInfo(component="polisyos.runtime.quality.policy_trajectory", version="1.0")
_RULE = "policy-trajectory.v1"
_Name = Annotated[str, Field(min_length=1, max_length=160, pattern=r"\S")]
_Quantity = Annotated[int, Field(strict=True, ge=0, le=1_000_000_000)]
_RouteStatus = Literal["feasible", "infeasible", "conditional"]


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


class TrajectoryCommitment(_Record):
    """An existing obligation or a consequence of the indicated release action."""

    id: _Name
    group: _Name
    due_on: date
    amount_minor: _Quantity
    incurred_on: date | None = None
    release_action: _Name | None = None

    @model_validator(mode="after")
    def _check_origin(self) -> Self:
        if (self.incurred_on is None) == (self.release_action is None):
            raise ValueError("trajectory_commitment_origin_ambiguous")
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
        return self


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
    switching: TrajectorySwitch | None = None
    observation_refs: tuple[ArtifactRef, ...] = Field(default=(), max_length=128)
    legal_ref: ArtifactRef | None = None
    previous_ref: ArtifactRef | None = None

    @model_validator(mode="after")
    def _validate_graph(self) -> Self:
        ids = {item.id for item in self.alternatives}
        if self.initial_id not in ids or len(ids) != len(self.alternatives):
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
    operator_minutes: _Quantity
    waiting_people: _Quantity
    cost_minor: _Quantity


class TrajectoryPlan(_Record):
    """One independently reproducible conditional rollout and its disposition."""

    strategy_id: _Name
    program_ref: ArtifactRef
    native_result_ref: SimulationResultRef
    plan_status: _RouteStatus
    limitations: tuple[str, ...]
    calendar: tuple[TrajectoryDay, ...]
    remaining_by_cohort: dict[str, int]
    open_commitments: tuple[TrajectoryCommitment, ...]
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


class _Receipt(_Record):
    request: PolicyTrajectoryRequest
    effects: dict[str, SimulationResultRef]
    projection: _Projection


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
    authority_purpose: Literal["local_candidate_trajectory"] = "local_candidate_trajectory"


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
    return store.put_json(
        record,
        PutOptions(
            kind=kind,
            media_type="application/json",
            producer=_PRODUCER,
            schema=_schema(kind),
            inputs=inputs,
        ),
        return_selected_profile=True,
    )


def _read[T: _Record](store: FileSystemCAS, ref: ArtifactRef, kind: str, model: type[T]) -> T:
    _edge(ref, "selected")
    manifest = store.get_manifest(ref)
    if (
        ref.kind != kind
        or manifest.producer != _PRODUCER
        or manifest.artifact_schema != _schema(kind)
    ):
        raise ValueError("trajectory_producer_or_kind_changed")
    return validate_core_model_json_artifact(model, store, ref)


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
    limits = []
    capacity = read_policy_delivery_capacity(store, history.capacity_ref)
    if (capacity.case_id, capacity.district) != (history.case_id, history.scope.district):
        raise ValueError("trajectory_capacity_outside_operating_scope")
    capacities = {(row.start_on, row.channel): row for row in capacity.buckets}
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
    return _Basis(history, capacities, incumbent, tuple(limits))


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
    slots = bucket.available_slots if bucket is not None else None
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
    served, _ = allocate_delivery_slots(bucket.available_slots, requests)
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


def _calendar(
    basis: _Basis, strategy_id: str, program: _Program, *, switch_on: date | None = None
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
    calendar = []
    max_wait = 0
    flags = set(basis.issues)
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
        for channel, rows in sorted(routed.items()):
            queue = tuple(sorted(rows, key=lambda item: (item[1], item[0].id)))
            bucket = day_capacity.get(channel)
            wait, missed = _unavoidable_queue(queue, unavoidable, bucket, day)
            max_wait = max(max_wait, wait)
            if missed or wait > history.maximum_wait_days:
                flags.add("waiting_or_access_limit_exceeded")
            if bucket is None:
                flags.add("delivery_bucket_unestablished")
                waiting += sum(remaining[row.id] for row, _ in queue)
                continue
            served = _allocate_day(day, channel, bucket, queue, remaining)
            for row in served:
                if row.served_on <= original_cohorts[row.cohort_id].due_on:
                    admitted_groups[row.group] += row.people
            waiting += sum(remaining[row.id] for row, _ in queue)
            minutes += bucket.operator_minutes_per_delivery * sum(item.people for item in served)
            delivery.extend(served)
        incurred = sum(
            row.amount_minor
            for row, incurred_on in obligations
            if incurred_on is not None and incurred_on <= day and row.due_on == day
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
                operator_minutes=minutes,
                waiting_people=waiting,
                cost_minor=incurred,
            )
        )
    if any(unavoidable[row.id] and row.due_on < history.until_on for row in history.cohorts):
        flags.add("waiting_or_access_limit_exceeded")
    if remaining and any(remaining.values()):
        flags.add("unserved_cohort_tail")
    hard_limits = {"waiting_or_access_limit_exceeded", "incurred_commitment_misses_due_date"}
    status = "infeasible" if flags & hard_limits else "conditional" if flags else "feasible"
    first_day = next((day for day in calendar if day.started_actions), None)
    return TrajectoryPlan(
        strategy_id=strategy_id,
        program_ref=program.source,
        native_result_ref=program.outcome,
        plan_status=status,
        limitations=tuple(sorted(flags)),
        calendar=tuple(calendar),
        remaining_by_cohort=remaining,
        open_commitments=tuple(
            row
            for row, incurred_on in obligations
            if incurred_on is not None and incurred_on < history.until_on <= row.due_on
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
) -> tuple[bool, str | None]:
    if request.legal_ref is None:
        return False, None
    legal = read_legal_action_applicability(store, request.legal_ref, trust=trust.legal)
    if legal.request.as_of != effective_on or legal.request.known_at != request.as_of:
        return False, None
    # The jurisdiction/beneficiary scope is taken from the exact operating
    # ledger and compiled action. A sound Lex result for a neighboring release
    # is not a permission to cross this transition.
    known_actions = {row.intervention_id: row for row in target.actions}
    owners = set()
    for action in action_ids:
        candidate = known_actions.get(action)
        if (
            candidate is None
            or len(candidate.target_region_ids) != 1
            or candidate.target_population_type is None
        ):
            return False, None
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
            return False, None
        finding = matching[0]
        owner = finding.external_owner
        if (
            finding.status != "admissible"
            or finding.effect_status != "effective"
            or finding.competence_status != "verified"
            or not finding.act_refs
            or owner is None
        ):
            return False, owner
        owners.add(owner)
    return bool(owners), ", ".join(sorted(owners)) if owners else None


def _same_frozen_case(before: PolicyTrajectoryRequest, after: PolicyTrajectoryRequest) -> bool:
    revision_fields = {"as_of", "previous_ref", "observation_refs", "legal_ref"}
    return before.model_dump(mode="json", exclude=revision_fields) == after.model_dump(
        mode="json", exclude=revision_fields
    )


def _transition(
    store: FileSystemCAS,
    request: PolicyTrajectoryRequest,
    basis: _Basis,
    programs: dict[str, _Program],
    plans: dict[str, TrajectoryPlan],
    previous: _Receipt | None,
    trust: PolicyTrajectoryTrust,
) -> tuple[str, TrajectoryPlan, TrajectoryDecision]:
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
    ) -> tuple[str, TrajectoryPlan, TrajectoryDecision]:
        return (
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
        )

    if rule is None:
        return incumbent, opening, TrajectoryDecision(state="fixed", decision_at=request.as_of)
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
            return (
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
    authorized, owner = _legal_status(store, request, history, target, changed, effective_on, trust)
    if not authorized:
        return retained(
            "switching_authority_unestablished",
            f"obtain_qualified_act_from:{owner}" if owner else "obtain_qualified_transition_act",
            owner=owner,
        )
    planned = _calendar(basis, rule.target_id, target, switch_on=effective_on)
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
    return (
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
    )


def _project(
    store: FileSystemCAS,
    request: PolicyTrajectoryRequest,
    effects: dict[str, SimulationResultRef],
    previous: _Receipt | None,
    trust: PolicyTrajectoryTrust,
) -> tuple[_Projection, str]:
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
    plans = {key: _calendar(basis, key, program) for key, program in programs.items()}
    identifier, selected, decision = _transition(
        store, request, basis, programs, plans, previous, trust
    )
    incumbent = basis.incumbent
    return _Projection(
        selected_id=identifier,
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
        selected_path=selected,
        decision=decision,
    ), basis.history.currency


def _previous(
    store: FileSystemCAS,
    request: PolicyTrajectoryRequest,
    trust: PolicyTrajectoryTrust,
    checked: frozenset[str],
) -> _Receipt | None:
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


def _replay(
    store: FileSystemCAS,
    ref: ArtifactRef,
    trust: PolicyTrajectoryTrust,
    checked: frozenset[str],
) -> tuple[_Receipt, str]:
    identifier = str(ref.artifact_id)
    if identifier in checked or len(checked) >= 8:
        raise ValueError("trajectory_prior_edition_chain_invalid")
    receipt = _read(store, ref, _PREFIX, _Receipt)
    if list(store.get_manifest(ref).inputs) != _receipt_inputs(receipt.request, receipt.effects):
        raise ValueError("trajectory_receipt_selected_lineage_mismatch")
    previous = _previous(store, receipt.request, trust, checked | {identifier})
    projection, currency = _project(store, receipt.request, receipt.effects, previous, trust)
    if projection.model_dump(mode="json") != receipt.projection.model_dump(mode="json"):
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
    projection, _ = _project(store, request, effects, previous, trust)
    receipt = _Receipt(request=request, effects=effects, projection=projection)
    return _write(store, receipt, _PREFIX, _receipt_inputs(request, effects))


def read_policy_trajectory(
    store: FileSystemCAS, ref: ArtifactRef, *, trust: PolicyTrajectoryTrust
) -> PolicyTrajectoryRead:
    """Reopen an exact selected history and recompute the published candidate path."""
    receipt, currency = _replay(
        store, ref, PolicyTrajectoryTrust.model_validate(trust), frozenset()
    )
    history = _read(store, receipt.request.history_ref, _HISTORY, TrajectoryHistory)
    return PolicyTrajectoryRead(
        **receipt.projection.model_dump(mode="python"),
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
            rule_version_refs=[_RULE],
            evidence_kind="simulation",
            known_limits=[
                "Daily finite service-slot model with a selected opening Foundry execution.",
                "Each compiled release adds its cohorts once at its effective start.",
                "The incumbent and capacity ledgers cover only the selected local profile.",
                "Reversibility is limited to the opening action's recorded commitments.",
                "Legal applicability is scoped evidence for the candidate transition.",
            ],
        ),
    )
