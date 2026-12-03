"""Replay a local rule calendar and its same-input paired Foundry forecasts."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Self

import numpy as np
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, FiniteFloat, model_validator

from polisyos.core.artifacts import (
    ArtifactID,
    ArtifactRef,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    artifact_ref_identity_key,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
    validate_core_model_json_artifact,
)
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts import (
    ExecPlan,
    ExecPlanRef,
    ExecuteRequest,
    FoundryExecConfig,
    FoundryInputBindingsRef,
    ProgramGraphActuationSelectionRef,
    SimulationResultRef,
)
from polisyos.fabric import (
    SimulationDB,
    WorldQueryRequest,
    execute_world_query,
    resolve_world_snapshot,
)
from polisyos.foundry.execute import (
    admit_execution_source,
    create_program_graph_actuation_selection,
    execute,
    get_state_path,
    load_state_snapshot,
    resolve_program_graph_actuation,
)
from polisyos.ir.governance import ScheduleSpec, schedule_range
from polisyos.pdc import AuthorityBoundary, BranchMode
from polisyos.runtime.quality.world_model_record import (
    load_world_model_record,
    verify_world_model_fabric_snapshot,
    world_model_artifact_views,
)
from polisyos.scientist.policy_design import (
    PolicyDeliveryJournal,
    PolicyMeasurement,
    PolicyPopulation,
    PolicyRuleEdition,
    PolicySlice,
    load_current_policy_catalog,
    load_current_policy_rule,
    load_policy_input,
    read_current_policy_comparison,
    select_current_policy_rule,
)

if TYPE_CHECKING:
    from polisyos.core.artifacts import FileSystemCAS, InputRef
    from polisyos.core.contracts import ProgramGraphRef
    from polisyos.pdc import WorldModelArtifactViews, WorldModelRecord
    from polisyos.scientist.policy_design import CurrentPolicyTrust

_KIND = "runtime.quality.temporal_policy_baseline"
_SCHEMA = SchemaInfo(name="polisyos.runtime.TemporalPolicyBaseline", version="1.0")
_RULE_VERSION = "temporal-policy-baseline.v1"
_CANON = CanonSpec(forbid_floats=False, forbid_nan_inf=True)
_SOURCE_TYPES = (PolicyPopulation, PolicyMeasurement, PolicyDeliveryJournal)
_SOURCE_SCAN_LIMIT = 257


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")


def _authority_boundary() -> AuthorityBoundary:
    return AuthorityBoundary(
        authoritative_for=["local_conditional_temporal_comparison"],
        may_not_use_for=[
            "legal_effectivity_determination",
            "protected_action_authorization",
            "empirical_causal_validation",
            "publication_authorization",
        ],
        source_authority="deterministic_producer",
        posture="shadow",
        rule_version_refs=[_RULE_VERSION],
        evidence_kind="simulation",
        known_limits=[
            "Local bitemporal corpus and candidate funding mechanism.",
            "Same opening world per day. Flow differences are additive across days.",
        ],
    )


class TemporalPolicyBaselineRequest(_Model):
    """Select a signed rule catalog, world, calendar and compiled policy for comparison."""

    catalog_ref: ArtifactRef
    reconstruction_ref: ArtifactRef
    world_ref: ArtifactRef
    exec_plan_ref: ExecPlanRef
    scope: PolicySlice
    known_at: AwareDatetime
    state_on: date
    start_on: date
    until_on: date
    continued_practice_id: str = Field(min_length=1)
    draft_rule_ref: ArtifactRef | None = None
    previous_comparison_ref: ArtifactRef | None = None
    seed: int = Field(default=0, strict=True, ge=0, lt=2**31)

    @model_validator(mode="after")
    def _time_roles(self) -> Self:
        if (
            self.state_on > self.known_at.astimezone(UTC).date()
            or not 0 < (self.until_on - self.start_on).days <= 366
        ):
            raise ValueError("temporal_policy_calendar_invalid")
        return self


class DeliveryPoint(_Model):
    """Outcome interval recomputed from the actual known reporting denominator."""

    release_ref: ArtifactRef
    release_revision: str
    observed_through: date
    known_on: date
    source_population: int
    registered: int
    completed: int
    unreported: int
    possible_completed: tuple[int, int]


class CompiledDeliveryRun(_Model):
    """Selected whole-policy actuation and exact native Foundry result."""

    intervention_id: str | None
    selection_ref: ProgramGraphActuationSelectionRef
    result_ref: SimulationResultRef


class PeriodFunding(_Model):
    """Paired monetary flows, per day and over the half-open period."""

    intervention_id: str | None
    result_ref: SimulationResultRef
    daily_cost: FiniteFloat
    daily_recipient_gain: FiniteFloat
    total_cost: FiniteFloat
    total_recipient_gain: FiniteFloat


class PolicyBaselinePeriod(_Model):
    """One calendar interval with known enacted and explicitly hypothetical programs."""

    start_on: date
    until_on: date
    rule_edition: PolicyRuleEdition
    draft_edition: PolicyRuleEdition | None
    enacted: PeriodFunding
    continued_practice: PeriodFunding
    empty_intervention: PeriodFunding
    draft_scenario: PeriodFunding | None


class PolicyBaselineChange(_Model):
    """Recomputed deltas from the selected earlier comparison on the same scope."""

    previous_ref: ArtifactRef
    previous_world_ref: ArtifactRef
    previous_known_at: AwareDatetime
    previous_estimate: DeliveryPoint
    previous_calendar: tuple[tuple[date, date, ArtifactRef], ...]
    change_in_enacted_cost: FiniteFloat


class TemporalPolicyBaselineRead(_Model):
    """Versioned candidate result for the local comparison reader and the next comparison."""

    schema_version: Literal["1.0"] = "1.0"
    authority_boundary: AuthorityBoundary
    forecast_basis: Literal["same_input_paired_daily_flows_without_carry_over"] = (
        "same_input_paired_daily_flows_without_carry_over"
    )
    comparison_ref: ArtifactRef
    case_id: str
    request: TemporalPolicyBaselineRequest
    currency_unit: str
    measurement_ref: ArtifactRef
    measurement_version: str
    population_ref: ArtifactRef
    last_confirmed: DeliveryPoint | None
    conditional_current_estimate: DeliveryPoint
    periods: tuple[PolicyBaselinePeriod, ...]
    enacted_cost: FiniteFloat
    enacted_recipient_gain: FiniteFloat
    change_since_previous: PolicyBaselineChange | None = None


class _Receipt(_Model):
    schema_version: Literal["1.0"] = "1.0"
    rule_version: Literal["temporal-policy-baseline.v1"]
    authority_boundary: AuthorityBoundary
    request: TemporalPolicyBaselineRequest
    measurements: tuple[ArtifactRef, ...]
    runs: tuple[CompiledDeliveryRun, ...]


@dataclass(frozen=True, slots=True)
class _Period:
    start_on: date
    until_on: date
    enacted: PolicyRuleEdition
    draft: PolicyRuleEdition | None


@dataclass(frozen=True, slots=True)
class _Basis:
    case_id: str
    world: WorldModelRecord
    views: WorldModelArtifactViews
    graph_ref: ProgramGraphRef
    currency_unit: str
    measurement_ref: ArtifactRef
    measurement_version: str
    population_ref: ArtifactRef
    delivery_points: tuple[DeliveryPoint, ...]
    periods: tuple[_Period, ...]
    # Rule groups drive eligibility. IDs are absent for out-of-scope rules.
    rule_ids: dict[str, str | None]
    rates: dict[str, Fraction]

    @property
    def measurement_refs(self) -> tuple[ArtifactRef, ...]:
        return (
            self.measurement_ref,
            self.population_ref,
            *(point.release_ref for point in self.delivery_points),
        )


def _require_selected(ref: ArtifactRef, kind: str) -> None:
    if ref.manifest_profile_sha256 is None or ref.kind != kind:
        raise ValueError("temporal_policy_selected_source_required")


def _read_report_index(world: WorldModelRecord, case_id: str) -> dict[str, list[ArtifactRef]]:
    fabric = world.fabric_world_ref
    with SimulationDB(db_path=":memory:") as db:
        rows = execute_world_query(
            db,
            WorldQueryRequest(
                table="world_nodes",
                columns=("kind", "artifact_id", "props_ref"),
                where={"label": case_id},
                order_by=("node_id",),
                snapshot_root=fabric.snapshot_root,
                snapshot_id=fabric.snapshot_id,
                limit=_SOURCE_SCAN_LIMIT,
            ),
        )
    if len(rows) >= _SOURCE_SCAN_LIMIT:
        raise ValueError("temporal_policy_report_index_exceeds_profile")
    refs: dict[str, list[ArtifactRef]] = {kind.ARTIFACT_KIND: [] for kind in _SOURCE_TYPES}
    for row in rows.itertuples(index=False):
        if row.kind in refs:
            ref = ArtifactRef(
                artifact_id=ArtifactID(row.artifact_id),
                kind=row.kind,
                media_type="application/json",
                manifest_profile_sha256=row.props_ref,
            )
            _require_selected(ref, row.kind)
            refs[row.kind].append(ref)
    return refs


def _read_delivery_points(
    store: FileSystemCAS,
    world: WorldModelRecord,
    request: TemporalPolicyBaselineRequest,
    case_id: str,
    retained_on: date,
    visible_through: date,
    reconstruction_sources: tuple[ArtifactRef, ArtifactRef, ArtifactRef],
) -> tuple[ArtifactRef, str, ArtifactRef, tuple[DeliveryPoint, ...]]:
    index = _read_report_index(world, case_id)
    measurements = index[PolicyMeasurement.ARTIFACT_KIND]
    populations = index[PolicyPopulation.ARTIFACT_KIND]
    if len(measurements) != 1 or len(populations) != 1:
        raise ValueError("temporal_policy_measurement_or_population_ambiguous")
    (measurement_ref,) = measurements
    (population_ref,) = populations
    baseline_measure, baseline_population, baseline_journal = reconstruction_sources
    if (baseline_measure, baseline_population) != (
        measurement_ref,
        population_ref,
    ) or baseline_journal not in index[PolicyDeliveryJournal.ARTIFACT_KIND]:
        raise ValueError("temporal_policy_reconstruction_world_mismatch")
    measurement = load_policy_input(store, PolicyMeasurement, measurement_ref)
    population = load_policy_input(store, PolicyPopulation, population_ref)
    if measurement.case_id != case_id or population.case_id != case_id:
        raise ValueError("temporal_policy_measurement_scope_mismatch")
    all_case_ids = {record.case_id for record in population.cases}
    scope_cases = tuple(case for case in population.cases if case.scope == request.scope)
    points: dict[date, DeliveryPoint] = {}
    release_coordinates: set[tuple[date, date]] = set()
    for ref in index[PolicyDeliveryJournal.ARTIFACT_KIND]:
        journal = load_policy_input(store, PolicyDeliveryJournal, ref)
        if (
            journal.case_id != case_id
            or journal.measurement_version != measurement.version
            or journal.known_on > retained_on
            or journal.observed_through > visible_through
        ):
            raise ValueError("temporal_policy_report_scope_or_publication_mismatch")
        if journal.observed_through > request.state_on:
            continue
        coordinate = (journal.observed_through, journal.known_on)
        if coordinate in release_coordinates:
            raise ValueError("temporal_policy_report_release_ambiguous")
        release_coordinates.add(coordinate)
        current = points.get(journal.observed_through)
        if current is not None and current.known_on > journal.known_on:
            continue
        cohort = {
            case.case_id for case in scope_cases if case.arrived_on <= journal.observed_through
        }
        records = {row.case_id: row for row in journal.records}
        if not records.keys() <= all_case_ids:
            raise ValueError("temporal_policy_report_contains_foreign_case")
        visible = [records[identity] for identity in cohort & records.keys()]
        registered = sum(row.registered_on is not None for row in visible)
        completed = sum(row.completed_on is not None for row in visible)
        unreported = len(cohort) - len(visible)
        points[journal.observed_through] = DeliveryPoint(
            release_ref=ref,
            release_revision=journal.revision,
            observed_through=journal.observed_through,
            known_on=journal.known_on,
            source_population=len(cohort),
            registered=registered,
            completed=completed,
            unreported=unreported,
            possible_completed=(completed, completed + unreported),
        )
    if not points or not points[max(points)].registered:
        raise ValueError("temporal_policy_scoped_practice_unobserved")
    return (
        measurement_ref,
        measurement.version,
        population_ref,
        tuple(points[key] for key in sorted(points)),
    )


def _period_inventory(
    store: FileSystemCAS, request: TemporalPolicyBaselineRequest, trust: CurrentPolicyTrust
) -> tuple[str, tuple[_Period, ...], dict[str, str | None], dict[str, Fraction]]:
    catalog = load_current_policy_catalog(store, request.catalog_ref, trust=trust)
    known_on = request.known_at.astimezone(UTC).date()
    relevant = tuple(edition for edition in catalog.editions if edition.known_on <= known_on)
    draft = next(
        (
            edition
            for edition in relevant
            if edition.state == "draft" and edition.rule_ref == request.draft_rule_ref
        ),
        None,
    )
    if request.draft_rule_ref is not None and draft is None:
        raise ValueError("temporal_policy_draft_not_visible")
    boundaries = {request.start_on, request.until_on}
    for edition in relevant:
        if edition.state == "enacted" or edition == draft:
            boundaries.update(
                day
                for day in (edition.effective_on, edition.effective_until)
                if day is not None and request.start_on < day < request.until_on
            )
    periods: list[_Period] = []
    for start, end in pairwise(sorted(boundaries)):
        applicable = select_current_policy_rule(catalog, effective_on=start, known_on=known_on)
        if applicable is None:
            raise ValueError("temporal_policy_enacted_basis_unestablished")
        scenario = draft if draft is not None and _effective(draft, start) else None
        if periods and (periods[-1].enacted, periods[-1].draft) == (applicable, scenario):
            previous = periods.pop()
            start = previous.start_on
        periods.append(_Period(start, end, applicable, scenario))
    rules: dict[str, str | None] = {}
    rates: dict[str, Fraction] = {}
    for edition in relevant:
        rule = load_current_policy_rule(store, edition.rule_ref)
        if request.scope.group in rule.eligible_groups:
            if rule.revision in rates:
                raise ValueError("temporal_policy_rule_revision_not_unique")
            rules[str(edition.rule_ref.artifact_id)] = rule.revision
            rates[rule.revision] = Fraction(rule.actuation_value)
        else:
            rules[str(edition.rule_ref.artifact_id)] = None
    return catalog.case_id, tuple(periods), rules, rates


def _effective(edition: PolicyRuleEdition, day: date) -> bool:
    return edition.effective_on <= day and (
        edition.effective_until is None or day < edition.effective_until
    )


def _read_basis(
    store: FileSystemCAS, request: TemporalPolicyBaselineRequest, trust: CurrentPolicyTrust
) -> _Basis:
    case_id, periods, rules, rates = _period_inventory(store, request, trust)
    source = read_current_policy_comparison(store, request.reconstruction_ref, trust=trust)
    if source.comparison is None:
        raise ValueError("temporal_policy_reconstruction_unverified")
    reconstruction = source.comparison.request
    if (
        reconstruction.case_id != case_id
        or reconstruction.known_on > request.known_at.astimezone(UTC).date()
        or reconstruction.effective_on > request.state_on
    ):
        raise ValueError("temporal_policy_reconstruction_scope_mismatch")
    _require_selected(request.world_ref, "runtime.quality.world_model_record")
    _require_selected(request.exec_plan_ref, ExecPlan.ARTIFACT_KIND)
    world = load_world_model_record(store, request.world_ref)
    views = world_model_artifact_views(world)
    plan = validate_core_model_json_artifact(ExecPlan, store, request.exec_plan_ref)
    graph_ref = plan.program_ref
    if (
        world.branch_mode != BranchMode.OBSERVED
        or (world.policy_domain, world.region_or_jurisdiction, world.population_scope)
        != (case_id, request.scope.district, request.scope.group)
        or all(
            artifact_ref_identity_key(ref) != artifact_ref_identity_key(graph_ref)
            for ref in views.program_graph_refs
        )
        or world.fabric_world_ref.as_of_tx_time is None
        or world.fabric_world_ref.as_of_valid_time is None
    ):
        raise ValueError("temporal_policy_world_scope_mismatch")
    retained_at = datetime.fromisoformat(world.fabric_world_ref.as_of_tx_time)
    visible_through = datetime.fromisoformat(world.fabric_world_ref.as_of_valid_time)
    if (
        retained_at.utcoffset() is None
        or visible_through.utcoffset() is None
        or retained_at > request.known_at
        or visible_through.astimezone(UTC).date() > request.state_on
    ):
        raise ValueError("temporal_policy_future_world_view")
    verify_world_model_fabric_snapshot(world)
    fabric = world.fabric_world_ref
    selected_snapshot = resolve_world_snapshot(
        Path(fabric.snapshot_root),
        branch_name=fabric.branch,
        as_of_tx_time=request.known_at.isoformat(),
        as_of_valid_time=datetime.combine(request.state_on, time.max, UTC).isoformat(),
    )
    if selected_snapshot.snapshot_id != fabric.snapshot_id:
        raise ValueError("temporal_policy_stale_world_view")
    measured, version, population, points = _read_delivery_points(
        store,
        world,
        request,
        case_id,
        retained_at.astimezone(UTC).date(),
        visible_through.astimezone(UTC).date(),
        (reconstruction.measurement_ref, reconstruction.population_ref, reconstruction.journal_ref),
    )
    if request.continued_practice_id in rates:
        raise ValueError("temporal_policy_practice_conflicts_with_rule")
    latest = points[-1]
    rates[request.continued_practice_id] = Fraction(latest.completed, latest.registered)
    budget = world.slot_binding("government.balance")
    income = world.slot_binding("agents.income")
    if budget is None or income is None or not budget.unit or income.unit != budget.unit:
        raise ValueError("temporal_policy_funding_slot_unit_unestablished")
    return _Basis(
        case_id,
        world,
        views,
        graph_ref,
        budget.unit,
        measured,
        version,
        population,
        points,
        periods,
        rules,
        rates,
    )


def _ids(basis: _Basis, request: TemporalPolicyBaselineRequest) -> tuple[str | None, ...]:
    selected = {request.continued_practice_id}
    for period in basis.periods:
        for edition in (period.enacted, period.draft):
            if edition is not None:
                intervention_id = basis.rule_ids[str(edition.rule_ref.artifact_id)]
                if intervention_id is not None:
                    selected.add(intervention_id)
    return (None, *sorted(selected))


def _execution_request(
    request: TemporalPolicyBaselineRequest,
    basis: _Basis,
    selection: ProgramGraphActuationSelectionRef,
) -> ExecuteRequest:
    bindings = basis.views.input_bindings_ref
    if bindings.manifest_profile_sha256 is None:
        raise ValueError("temporal_policy_foundry_inputs_unselected")
    return ExecuteRequest(
        schema_version="1.1",
        exec_plan_ref=request.exec_plan_ref,
        registry_bundle_ref=basis.views.registry_bundle_ref,
        input_bindings_ref=FoundryInputBindingsRef.model_validate(bindings.model_dump()),
        actuation_selection_ref=selection,
        exec_config=FoundryExecConfig(seed=request.seed),
        return_selected_profile=True,
    )


def _selected_ids(intervention_id: str | None) -> tuple[str, ...]:
    return (intervention_id,) if intervention_id is not None else ()


def _verify_actuation(
    store: FileSystemCAS,
    request: TemporalPolicyBaselineRequest,
    basis: _Basis,
    intervention_id: str | None,
    selection: ProgramGraphActuationSelectionRef,
) -> None:
    resolved = resolve_program_graph_actuation(
        store,
        program_ref=basis.graph_ref,
        exec_plan_ref=request.exec_plan_ref,
        actuation_selection_ref=selection,
    )
    if resolved.selected_intervention_ids != _selected_ids(intervention_id):
        raise ValueError("temporal_policy_foundry_selected_rule_mismatch")
    if intervention_id is None:
        return
    groups = tuple(
        group
        for group in resolved.binding_groups
        if group.apply_node_id in resolved.active_apply_node_ids
    )
    if len(groups) != 1 or groups[0].mechanism_id != "tax_subsidy":
        raise ValueError("temporal_policy_foundry_mechanism_outside_profile")
    (group,) = groups
    payload = load_core_json_artifact(store, group.effective_params_ref)
    schedule = ScheduleSpec.model_validate(payload["schedule"])
    try:
        rate = Fraction(Decimal(str(payload["params"]["rate"])))
    except (KeyError, InvalidOperation, ValueError, OverflowError) as exc:
        raise ValueError("temporal_policy_foundry_rate_unestablished") from exc
    if (
        schedule_range(schedule) != (0, 0)
        or rate != basis.rates[intervention_id]
        or set(group.output_slot_ids) != {"government.balance", "agents.income"}
    ):
        raise ValueError("temporal_policy_foundry_rule_terms_mismatch")


def _read_run(
    store: FileSystemCAS,
    request: TemporalPolicyBaselineRequest,
    basis: _Basis,
    run: CompiledDeliveryRun,
) -> tuple[float, float]:
    admitted = admit_execution_source(store, run.result_ref)
    inputs = admitted.basis
    expected = _execution_request(request, basis, run.selection_ref)
    if (
        inputs is None
        or inputs.request != expected
        or inputs.effective_step != 0
        or artifact_ref_identity_key(inputs.bound_state_snapshot_ref)
        != artifact_ref_identity_key(basis.views.bound_state_snapshot_ref)
        or artifact_ref_identity_key(inputs.data_snapshot_ref)
        != artifact_ref_identity_key(basis.views.data_snapshot_ref)
        or artifact_ref_identity_key(inputs.candidate_data_snapshot_ref)
        != artifact_ref_identity_key(basis.views.data_snapshot_ref)
        or admitted.simulation_result.state_snapshot_ref is None
    ):
        raise ValueError("temporal_policy_foundry_exact_basis_mismatch")
    _verify_actuation(store, request, basis, run.intervention_id, run.selection_ref)
    state = load_state_snapshot(store, snapshot_ref=admitted.simulation_result.state_snapshot_ref)
    budget = _read_slot(state, basis, "government.balance")
    income = _read_slot(state, basis, "agents.income")
    if budget.shape != () or income.ndim != 1:
        raise ValueError("temporal_policy_foundry_funding_shape_invalid")
    return float(budget.item()), math.fsum(float(value) for value in income)


def _read_slot(state: object, basis: _Basis, slot_id: str) -> np.ndarray:
    slot = basis.world.slot_binding(slot_id)
    if slot is None:
        raise ValueError("temporal_policy_foundry_funding_slot_missing")
    value = np.asarray(get_state_path(state, slot.state_path))
    if value.dtype.kind not in "fiu" or not np.isfinite(value).all():
        raise ValueError("temporal_policy_foundry_funding_value_invalid")
    return value


def _inputs(receipt: _Receipt) -> list[InputRef]:
    request = receipt.request
    inputs = [
        input_ref_from_artifact_ref(ref, role=role)
        for role, ref in (
            ("catalog", request.catalog_ref),
            ("reconstruction", request.reconstruction_ref),
            ("world", request.world_ref),
            ("plan", request.exec_plan_ref),
            ("draft", request.draft_rule_ref),
            ("previous", request.previous_comparison_ref),
        )
        if ref is not None
    ]
    inputs.extend(
        input_ref_from_artifact_ref(ref, role=f"measurement:{index}")
        for index, ref in enumerate(receipt.measurements)
    )
    inputs.extend(
        input_ref_from_artifact_ref(ref, role=f"paired:{index}:{role}")
        for index, run in enumerate(receipt.runs)
        for role, ref in (("selection", run.selection_ref), ("result", run.result_ref))
    )
    return inputs


def execute_temporal_policy_baseline(
    store: FileSystemCAS, request: TemporalPolicyBaselineRequest, *, trust: CurrentPolicyTrust
) -> ArtifactRef:
    """Run actual paired Foundry arms and persist exact replay inputs for each."""
    request = TemporalPolicyBaselineRequest.model_validate(request)
    basis = _read_basis(store, request, trust)
    runs: list[CompiledDeliveryRun] = []
    for identifier in _ids(basis, request):
        selection = create_program_graph_actuation_selection(
            store,
            program_ref=basis.graph_ref,
            exec_plan_ref=request.exec_plan_ref,
            selected_intervention_ids=_selected_ids(identifier),
        )
        _verify_actuation(store, request, basis, identifier, selection)
        result = execute(store, _execution_request(request, basis, selection))
        if not result.ok or result.simulation_result_ref is None:
            raise ValueError("temporal_policy_foundry_run_failed")
        runs.append(
            CompiledDeliveryRun(
                intervention_id=identifier,
                selection_ref=selection,
                result_ref=result.simulation_result_ref,
            )
        )
    receipt = _Receipt(
        rule_version=_RULE_VERSION,
        authority_boundary=_authority_boundary(),
        request=request,
        measurements=basis.measurement_refs,
        runs=tuple(runs),
    )
    return store.put_json(
        receipt.model_dump(mode="json"),
        PutOptions(
            kind=_KIND,
            media_type="application/json",
            schema=_SCHEMA,
            producer=ProducerInfo(
                component="polisyos.runtime.quality.temporal_policy_baseline",
                version=_RULE_VERSION,
            ),
            inputs=_inputs(receipt),
        ),
        canon_spec=_CANON,
        return_selected_profile=True,
    )


def _read_projection(
    store: FileSystemCAS, ref: ArtifactRef, trust: CurrentPolicyTrust
) -> TemporalPolicyBaselineRead:
    _require_selected(ref, _KIND)
    manifest = store.get_manifest(ref)
    receipt = _Receipt.model_validate(load_core_json_artifact(store, ref))
    if (
        not store.verify(ref).ok
        or manifest.artifact_schema != _SCHEMA
        or receipt.authority_boundary != _authority_boundary()
        or sorted(manifest.inputs, key=lambda item: item.role)
        != sorted(_inputs(receipt), key=lambda item: item.role)
    ):
        raise ValueError("temporal_policy_comparison_input_edges_invalid")
    request = receipt.request
    basis = _read_basis(store, request, trust)
    if basis.measurement_refs != receipt.measurements or _ids(basis, request) != tuple(
        run.intervention_id for run in receipt.runs
    ):
        raise ValueError("temporal_policy_comparison_denominator_mismatch")
    actual = {
        run.intervention_id: (run, _read_run(store, request, basis, run)) for run in receipt.runs
    }
    _, (empty_budget, empty_income) = actual[None]

    def funding(identifier: str | None, days: int) -> PeriodFunding:
        run, (budget, income) = actual[identifier]
        cost, gain = empty_budget - budget, income - empty_income
        return PeriodFunding(
            intervention_id=identifier,
            result_ref=run.result_ref,
            daily_cost=cost,
            daily_recipient_gain=gain,
            total_cost=cost * days,
            total_recipient_gain=gain * days,
        )

    periods = []
    for period in basis.periods:
        days = (period.until_on - period.start_on).days
        periods.append(
            PolicyBaselinePeriod(
                start_on=period.start_on,
                until_on=period.until_on,
                rule_edition=period.enacted,
                draft_edition=period.draft,
                enacted=funding(basis.rule_ids[str(period.enacted.rule_ref.artifact_id)], days),
                continued_practice=funding(request.continued_practice_id, days),
                empty_intervention=funding(None, days),
                draft_scenario=(
                    funding(basis.rule_ids[str(period.draft.rule_ref.artifact_id)], days)
                    if period.draft is not None
                    else None
                ),
            )
        )
    return TemporalPolicyBaselineRead(
        authority_boundary=receipt.authority_boundary,
        comparison_ref=ref,
        case_id=basis.case_id,
        request=request,
        currency_unit=basis.currency_unit,
        measurement_ref=basis.measurement_ref,
        measurement_version=basis.measurement_version,
        population_ref=basis.population_ref,
        last_confirmed=next(
            (
                point
                for point in reversed(basis.delivery_points)
                if point.source_population and point.unreported == 0
            ),
            None,
        ),
        conditional_current_estimate=basis.delivery_points[-1],
        periods=tuple(periods),
        enacted_cost=math.fsum(period.enacted.total_cost for period in periods),
        enacted_recipient_gain=math.fsum(period.enacted.total_recipient_gain for period in periods),
    )


def read_temporal_policy_baseline(
    store: FileSystemCAS, ref: ArtifactRef, *, trust: CurrentPolicyTrust
) -> TemporalPolicyBaselineRead:
    """Recompute the calendar, verify paired Foundry results and explain the prior delta."""
    current = _read_projection(store, ref, trust)
    current_request = current.request
    previous_ref = current_request.previous_comparison_ref
    if previous_ref is None:
        return current
    previous = _read_projection(store, previous_ref, trust)
    prior_request = previous.request
    if (
        previous.case_id != current.case_id
        or previous.measurement_ref != current.measurement_ref
        or previous.population_ref != current.population_ref
        or previous.currency_unit != current.currency_unit
        or prior_request.reconstruction_ref != current_request.reconstruction_ref
        or prior_request.scope != current_request.scope
        or (prior_request.start_on, prior_request.until_on)
        != (current_request.start_on, current_request.until_on)
        or prior_request.known_at >= current_request.known_at
    ):
        raise ValueError("temporal_policy_prior_comparison_scope_mismatch")
    return current.model_copy(
        update={
            "change_since_previous": PolicyBaselineChange(
                previous_ref=previous_ref,
                previous_world_ref=prior_request.world_ref,
                previous_known_at=prior_request.known_at,
                previous_estimate=previous.conditional_current_estimate,
                previous_calendar=tuple(
                    (period.start_on, period.until_on, period.rule_edition.rule_ref)
                    for period in previous.periods
                ),
                change_in_enacted_cost=current.enacted_cost - previous.enacted_cost,
            )
        }
    )
