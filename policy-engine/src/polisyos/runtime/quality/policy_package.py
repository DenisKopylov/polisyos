"""Review one finite, local policy package against its selected native inputs."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from itertools import combinations
from typing import TYPE_CHECKING, Annotated, ClassVar, Literal, Self

import numpy as np
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts import (
    ArtifactRef,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    artifact_ref_identity_key,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
    validate_core_model_json_artifact,
)
from polisyos.core.contracts import ExecuteRequest, ProgramGraph, ProgramGraphActuationSelection
from polisyos.foundry.execute import (
    admit_execution_source,
    create_program_graph_actuation_selection,
    get_state_path,
    load_state_snapshot,
)
from polisyos.ir.governance import schedule_range
from polisyos.ir.trinity import load_trinity_bundle_artifact
from polisyos.runtime.quality.design_axes.executed_composition import (
    ExecutedComposition,
    execute_composed_program,
    read_executed_composition,
)
from polisyos.runtime.quality.design_search_portfolio import (
    DesignSearchMetric,
    _checks,
    _measure,
    _prepare,
    read_design_search_portfolio,
)
from polisyos.runtime.quality.legal_action_applicability import (
    LegalActionApplicabilityRead,
    LegalActionScope,
    LegalActionTrust,
    read_legal_action_applicability,
)
from polisyos.runtime.quality.policy_delivery_incidence import read_policy_delivery_capacity
from polisyos.scientist.policy_design import CurrentPolicyTrust, MeasuredBoundReading

if TYPE_CHECKING:
    from polisyos.core.artifacts import FileSystemCAS, InputRef
    from polisyos.core.contracts import FoundryExecutionInputBasis, StateSnapshotRef
    from polisyos.runtime.quality.design_search_portfolio import _PreparedPortfolio
    from polisyos.runtime.quality.world_model_record import WorldModelRecord

_RULE = "local_selected_package.v1"
_PRODUCER = ProducerInfo(component=__name__, version="1.0")
_Name = Annotated[str, Field(min_length=1, max_length=128, strict=True)]
_Selection = tuple[str, ...]
_LegalStatus = Literal["admissible", "conditional", "inapplicable", "contested", "unavailable"]
_Status = Literal["admissible", "limited", "contested", "blocked"]
_Count = Annotated[int, Field(ge=0, strict=True)]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")


class PolicyPackageTrust(_Record):
    """Select the independently pinned design and legal verification contexts."""

    search_trust: CurrentPolicyTrust
    legal_trust: LegalActionTrust


class PolicyPackageRequest(_Record):
    """Bind one observed L07 program and exact resource and legal review scopes."""

    search_ref: ArtifactRef
    candidate_id: _Name
    model_id: _Name
    legal_refs: dict[_Name, ArtifactRef]
    legal_scope: LegalActionScope
    capacity_ref: ArtifactRef
    channel: _Name
    resource_metric_id: _Name
    as_of: date
    known_at: AwareDatetime
    removed_measures: tuple[_Name, ...] = Field(default=(), max_length=6)

    @model_validator(mode="after")
    def _selected_inputs(self) -> Self:
        refs = (self.search_ref, self.capacity_ref, *self.legal_refs.values())
        if any(ref.manifest_profile_sha256 is None for ref in refs):
            raise ValueError("package_requires_exact_selected_inputs")
        if self.removed_measures != tuple(sorted(set(self.removed_measures))):
            raise ValueError("package_removal_requires_sorted_unique_measures")
        return self


class PackageLegalReading(_Record):
    """One obligation and its recomputed source, exact action, and accountable owner."""

    measure_id: str
    requirement_id: str | None
    source_ref: ArtifactRef | None
    status: _LegalStatus
    reason: str
    external_owner: str | None = None


class PackageArmReading(_Record):
    """Actual selected native execution and all applicable local hard gates."""

    measures: _Selection
    status: _Status
    service_slots_used: _Count | None
    resource_state: Literal["within_limit", "exceeded", "unavailable"]
    hard_bounds: tuple[MeasuredBoundReading, ...]
    unresolved_prerequisites: dict[str, _Selection]
    reasons: tuple[str, ...]
    composition_ref: ArtifactRef | None = None
    active_plan_nodes: _Selection = ()


class PackageInteraction(_Record):
    """Change beyond the independent effects of the selected participant set."""

    measures: _Selection
    additional_service_slots: int | None


class PolicyPackageRead(_Record):
    """Selected package, compared scopes, and the outcome of actually rerunning the residue."""

    result_ref: ArtifactRef
    rule_version: Literal["local_selected_package.v1"] = _RULE
    purpose: Literal["candidate_local_package_review"] = "candidate_local_package_review"
    request: PolicyPackageRequest
    case_id: str
    district: str
    model_population_scope: str
    model_valid_time_scope: str
    model_transaction_time: str
    policy_ref: ArtifactRef
    resource_unit: Literal["service_slot"] = "service_slot"
    resource_reading: Literal["new_native_threshold_crossings"] = "new_native_threshold_crossings"
    capacity_limit: _Count | None
    capacity_limitation: str | None
    legal: tuple[PackageLegalReading, ...]
    baseline: PackageArmReading
    singletons: tuple[PackageArmReading, ...]
    pairs: tuple[PackageArmReading, ...]
    full: PackageArmReading
    residual: PackageArmReading
    held_measures: _Selection
    pairwise_interactions: tuple[PackageInteraction, ...]
    triple_interaction: PackageInteraction | None
    lost_interactions: tuple[PackageInteraction, ...]
    lost_service_slots: _Count | None
    gained_service_slots: _Count | None
    recalculation_required: bool


class _NativeArm(_Record):
    measures: _Selection
    composition_ref: ArtifactRef | None


class _Receipt(_Record):
    ARTIFACT_KIND: ClassVar[str] = "runtime.quality.policy_package"
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = "polisyos.runtime.PolicyPackage"
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1.0"
    ARTIFACT_MEDIA_TYPE: ClassVar[str] = "application/json"

    request: PolicyPackageRequest
    rule_version: Literal["local_selected_package.v1"] = _RULE
    arms: tuple[_NativeArm, ...]


@dataclass(frozen=True)
class _Basis:
    prepared: _PreparedPortfolio
    world: WorldModelRecord
    case_id: str
    policy_ref: ArtifactRef
    source: FoundryExecutionInputBasis
    metric: DesignSearchMetric
    metrics: tuple[DesignSearchMetric, ...]
    measure_ids: _Selection
    needs: dict[str, _Selection]
    capacity: int | None
    capacity_limitation: str | None
    legal: tuple[PackageLegalReading, ...]


def _exact(left: ArtifactRef, right: ArtifactRef) -> bool:
    return artifact_ref_identity_key(left) == artifact_ref_identity_key(right)


def _inputs(receipt: _Receipt) -> list[InputRef]:
    request = receipt.request
    return [
        input_ref_from_artifact_ref(request.search_ref, role="selected_design_search"),
        input_ref_from_artifact_ref(request.capacity_ref, role="selected_delivery_capacity"),
        *(
            input_ref_from_artifact_ref(ref, role=f"selected_legal_assessment:{name}")
            for name, ref in sorted(request.legal_refs.items())
        ),
        *(
            input_ref_from_artifact_ref(arm.composition_ref, role=f"selected_native_trial:{index}")
            for index, arm in enumerate(receipt.arms)
            if arm.composition_ref is not None
        ),
    ]


def _capacity(
    store: FileSystemCAS, request: PolicyPackageRequest, case_id: str, district: str
) -> tuple[int | None, str | None]:
    try:
        capacity = read_policy_delivery_capacity(store, request.capacity_ref)
    except (KeyError, OSError, ValueError):
        return None, "selected_capacity_unavailable"
    if (capacity.case_id, capacity.district) != (case_id, district):
        return None, "selected_capacity_scope_mismatch"
    matching = [
        row
        for row in capacity.buckets
        if row.channel == request.channel and row.start_on <= request.as_of < row.until_on
    ]
    if len(matching) != 1:
        return None, "selected_capacity_period_or_channel_unavailable"
    return matching[0].available_slots, None


def _legal(
    store: FileSystemCAS,
    request: PolicyPackageRequest,
    policy: ArtifactRef,
    requirements: dict[str, str | None],
    trust: LegalActionTrust,
) -> tuple[PackageLegalReading, ...]:
    reports: dict[tuple[object, ...], LegalActionApplicabilityRead | None] = {}
    readings = []
    for name, requirement in sorted(requirements.items()):
        ref = request.legal_refs.get(name)
        selected = PackageLegalReading(
            measure_id=name,
            requirement_id=requirement,
            source_ref=ref,
            status="unavailable",
            reason="mandatory_scoped_legal_assessment_missing",
        )
        if ref is not None and requirement is not None:
            key = artifact_ref_identity_key(ref)
            if key not in reports:
                try:
                    reports[key] = read_legal_action_applicability(store, ref, trust=trust)
                except (KeyError, OSError, ValueError):
                    reports[key] = None
            report = reports[key]
            if report is not None:
                selected = _legal_reading(request, policy, selected, report)
            else:
                selected = selected.model_copy(
                    update={"reason": "legal_assessment_replay_unavailable"}
                )
        readings.append(selected)
    return tuple(readings)


def _legal_reading(
    request: PolicyPackageRequest,
    policy: ArtifactRef,
    selected: PackageLegalReading,
    report: LegalActionApplicabilityRead,
) -> PackageLegalReading:
    matching = [
        row
        for row in report.actions
        if row.target.step_id == selected.measure_id
        and row.target.requirement_id == selected.requirement_id
        and row.target.scope == request.legal_scope
        and _exact(row.target.policy_ref, policy)
    ]
    if (
        (report.request.as_of, report.request.known_at) != (request.as_of, request.known_at)
        or report.docket_state != "current_in_selected_profile"
        or len(matching) != 1
    ):
        return selected.model_copy(update={"reason": "legal_assessment_binding_mismatch"})
    (found,) = matching
    return selected.model_copy(
        update={
            "status": found.status,
            "reason": found.reason,
            "external_owner": found.external_owner,
        }
    )


def _basis(
    store: FileSystemCAS, request: PolicyPackageRequest, trust: PolicyPackageTrust
) -> _Basis:
    search = read_design_search_portfolio(store, request.search_ref, trust=trust.search_trust)
    ref = search.native_result_refs.get(request.candidate_id, {}).get(request.model_id)
    if ref is None:
        raise ValueError("package_requires_observed_design_search_result")
    source = admit_execution_source(store, ref).basis
    if (
        source is None
        or source.effective_step != 0
        or source.execution_mode != "single_step"
        or source.actuation_selection_ref is not None
    ):
        raise ValueError("package_requires_unselected_native_single_step_basis")
    prepared = _prepare(store, search.request, trust.search_trust)
    world = prepared.worlds[request.model_id]
    metric = next(
        (row for row in search.request.metrics if row.metric_id == request.resource_metric_id),
        None,
    )
    if (
        metric is None
        or metric.threshold is None
        or metric.population_positions
        or request.legal_scope.territory != world.region_or_jurisdiction
        or request.legal_scope.population != world.population_scope
    ):
        raise ValueError("package_scope_or_resource_threshold_not_established")
    model_known = datetime.fromisoformat(world.tx_time_scope)
    if model_known.tzinfo is None or model_known > request.known_at:
        raise ValueError("package_model_not_available_at_knowledge_cut")
    graph = validate_core_model_json_artifact(ProgramGraph, store, source.program_graph_ref)
    if not _exact(graph.ir_ref, source.trinity_bundle_ref):
        raise ValueError("package_graph_policy_source_mismatch")
    bundle = load_trinity_bundle_artifact(ensure_ir_artifact_store(store), graph.ir_ref)
    policy = bundle.policy_spec
    actions = {row.intervention_id: row for row in policy.interventions if row.enabled}
    measure_ids = tuple(sorted(actions))
    if (
        not 2 <= len(actions) <= 6
        or not set(request.removed_measures).union(request.legal_refs) <= actions.keys()
        or any(schedule_range(row.schedule) != (0, 0) for row in actions.values())
        or any(
            row.target_population_type != world.population_scope
            or row.target_region_ids != [world.region_or_jurisdiction]
            for row in actions.values()
        )
        or policy.temporal_constraints
        or policy.composition is not None
        or (policy.global_schedule is not None and schedule_range(policy.global_schedule) != (0, 0))
    ):
        raise ValueError("package_requires_finite_single_step_intervention_scope")
    requirements = {name: row.lex_provision_ref for name, row in actions.items()}
    needs = {name: tuple(sorted(row.execution_prerequisites)) for name, row in actions.items()}
    capacity, limitation = _capacity(
        store, request, prepared.decision.case_id, world.region_or_jurisdiction
    )
    return _Basis(
        prepared=prepared,
        world=world,
        case_id=prepared.decision.case_id,
        policy_ref=graph.ir_ref,
        source=source,
        metric=metric,
        metrics=search.request.metrics,
        measure_ids=measure_ids,
        needs=needs,
        capacity=capacity,
        capacity_limitation=limitation,
        legal=_legal(store, request, graph.ir_ref, requirements, trust.legal_trust),
    )


def _unclosed(needs: dict[str, _Selection], measures: _Selection) -> dict[str, _Selection]:
    selected = set(measures)
    return {
        name: missing
        for name in measures
        if (missing := tuple(item for item in needs[name] if item not in selected))
    }


def _close(needs: dict[str, _Selection], measures: set[str]) -> _Selection:
    remaining = tuple(sorted(measures))
    while missing := _unclosed(needs, remaining):
        remaining = tuple(name for name in remaining if name not in missing)
    return remaining


def _residual(basis: _Basis, request: PolicyPackageRequest) -> _Selection:
    admissible = {row.measure_id for row in basis.legal if row.status == "admissible"}
    return _close(basis.needs, admissible.difference(request.removed_measures))


def _denominator(basis: _Basis, request: PolicyPackageRequest) -> set[_Selection]:
    all_measures = set(basis.measure_ids)
    removed = all_measures.difference(request.removed_measures)
    return {
        (),
        *combinations(basis.measure_ids, 1),
        *combinations(basis.measure_ids, 2),
        basis.measure_ids,
        _close(basis.needs, removed),
        *(_close(basis.needs, removed.difference((name,))) for name in basis.measure_ids),
    }


def _compare_source(
    actual: FoundryExecutionInputBasis, expected: FoundryExecutionInputBasis
) -> bool:
    excluded = {"actuation_selection_ref", "schema_version"}
    return (
        actual.execution_mode == "single_step"
        and actual.effective_step == expected.effective_step
        and actual.effective_seed == expected.effective_seed
        and actual.effective_mode == expected.effective_mode
        and actual.effective_max_steps == expected.effective_max_steps
        and _exact(actual.bound_state_snapshot_ref, expected.bound_state_snapshot_ref)
        and _exact(actual.data_snapshot_ref, expected.data_snapshot_ref)
        and actual.request.model_dump(exclude=excluded)
        == expected.request.model_dump(exclude=excluded)
    )


def _observation(
    store: FileSystemCAS, request: PolicyPackageRequest, basis: _Basis, arm: _NativeArm
) -> tuple[ExecutedComposition, StateSnapshotRef] | None:
    if arm.composition_ref is None:
        return None
    composition = read_executed_composition(store, arm.composition_ref)
    admitted = admit_execution_source(store, composition.result_ref)
    actual = admitted.basis
    snapshot = admitted.simulation_result.state_snapshot_ref
    if (
        composition.candidate_ref != request.candidate_id
        or actual is None
        or actual.actuation_selection_ref is None
        or snapshot is None
        or not _compare_source(actual, basis.source)
        or _unclosed(basis.needs, arm.measures)
        or (
            composition.certificate is not None
            and composition.certificate.coupling_gate.verdict != "valid"
        )
    ):
        raise ValueError("package_native_composition_source_mismatch")
    selected = validate_core_model_json_artifact(
        ProgramGraphActuationSelection, store, actual.actuation_selection_ref
    )
    if selected.selected_intervention_ids != arm.measures:
        raise ValueError("package_native_denominator_does_not_match_selected_measures")
    return composition, snapshot


def _completions(
    store: FileSystemCAS, basis: _Basis, ref: StateSnapshotRef
) -> tuple[int, frozenset[int]]:
    slot = basis.world.slot_binding(basis.metric.slot_id)
    threshold = basis.metric.threshold
    if slot is None or threshold is None:
        raise ValueError("package_completion_slot_unavailable")
    state = load_state_snapshot(store, snapshot_ref=ref)
    values = np.asarray(get_state_path(state, slot.state_path))
    if (
        values.ndim != 1
        or values.dtype.kind not in {"f", "i", "u"}
        or not np.isfinite(values).all()
    ):
        raise ValueError("package_completion_roster_has_no_finite_native_values")
    if not len(values):
        raise ValueError("package_completion_roster_empty")
    return len(values), frozenset(int(index) for index in np.flatnonzero(values >= threshold))


def _status(
    readings: tuple[PackageLegalReading, ...],
    checks: tuple[MeasuredBoundReading, ...],
    missing: dict[str, _Selection],
    resource: Literal["within_limit", "exceeded", "unavailable"],
    limitations: tuple[str, ...],
) -> _Status:
    if (
        missing
        or resource == "exceeded"
        or any(row.status == "violated" for row in checks)
        or any(row.status == "inapplicable" for row in readings)
    ):
        return "blocked"
    if any(row.status == "contested" for row in readings):
        return "contested"
    if (
        limitations
        or any(row.status != "admissible" for row in readings)
        or any(row.status != "compliant" for row in checks)
    ):
        return "limited"
    return "admissible"


def _arm_reading(
    store: FileSystemCAS,
    request: PolicyPackageRequest,
    basis: _Basis,
    arm: _NativeArm,
    baseline: tuple[int, frozenset[int]] | None,
) -> tuple[PackageArmReading, frozenset[int] | None]:
    actual = _observation(store, request, basis, arm)
    missing = _unclosed(basis.needs, arm.measures)
    obligations = tuple(row for row in basis.legal if row.measure_id in arm.measures)
    checks = ()
    completed = None
    nodes = ()
    limits = []
    if missing:
        limits.append("mandatory_execution_prerequisites_unselected")
    elif actual is None or baseline is None:
        limits.append("selected_native_recalculation_required")
    else:
        composition, snapshot = actual
        nodes = tuple(row.node_id for row in composition.participants)
        checks = _checks(
            basis.prepared,
            {
                item.metric_id: _measure(store, basis.world, snapshot, item)
                for item in basis.metrics
            },
        )
        size, reached = _completions(store, basis, snapshot)
        if size != baseline[0]:
            raise ValueError("package_completion_roster_changed")
        completed = reached.difference(baseline[1])
    if basis.prepared.decision.controlling_rule is None:
        limits.append("protected_measured_rule_not_established")
    if basis.capacity_limitation is not None:
        limits.append(basis.capacity_limitation)
    demand = len(completed) if completed is not None else None
    if demand is None or basis.capacity is None:
        resource = "unavailable"
    else:
        resource = "exceeded" if demand > basis.capacity else "within_limit"
    return PackageArmReading(
        measures=arm.measures,
        status=_status(obligations, checks, missing, resource, tuple(limits)),
        service_slots_used=demand,
        resource_state=resource,
        hard_bounds=checks,
        unresolved_prerequisites=missing,
        composition_ref=arm.composition_ref,
        active_plan_nodes=nodes,
        reasons=(
            *limits,
            *(
                f"{row.measure_id}:{row.reason}"
                for row in obligations
                if row.status != "admissible"
            ),
            *(f"{row.constraint_id}:{row.reason}" for row in checks if row.status != "compliant"),
            *(("shared_service_slot_capacity_exceeded",) if resource == "exceeded" else ()),
        ),
    ), completed


def _interaction(
    readings: dict[_Selection, PackageArmReading], measures: _Selection
) -> PackageInteraction:
    values = [
        (len(measures) - size, readings[part].service_slots_used)
        for size in range(len(measures) + 1)
        for part in combinations(measures, size)
    ]
    result = sum((-1) ** offset * value for offset, value in values if value is not None)
    return PackageInteraction(
        measures=measures,
        additional_service_slots=result if all(value is not None for _, value in values) else None,
    )


def execute_policy_package(
    store: FileSystemCAS, request: PolicyPackageRequest, *, trust: PolicyPackageTrust
) -> ArtifactRef:
    """Run actual native selections against the same selected baseline and persist their inputs."""
    request = PolicyPackageRequest.model_validate(request)
    trust = PolicyPackageTrust.model_validate(trust)
    basis = _basis(store, request, trust)
    arms = []
    for selected in sorted(
        _denominator(basis, request) | {_residual(basis, request)}, key=lambda row: (len(row), row)
    ):
        composition = None
        if not _unclosed(basis.needs, selected):
            selection = create_program_graph_actuation_selection(
                store,
                program_ref=basis.source.program_graph_ref,
                exec_plan_ref=basis.source.exec_plan_ref,
                selected_intervention_ids=selected,
            )
            native = ExecuteRequest.model_validate(
                {
                    **basis.source.request.model_dump(),
                    "schema_version": "1.1",
                    "actuation_selection_ref": selection,
                }
            )
            execution, composition = execute_composed_program(
                store, native, candidate_ref=request.candidate_id
            )
            if not execution.ok or composition is None:
                raise ValueError(
                    f"package_native_trial_did_not_establish_composition:{selected}:{execution.notes}"
                )
        arms.append(_NativeArm(measures=selected, composition_ref=composition))
    receipt = _Receipt(request=request, arms=tuple(arms))
    return store.put_json(
        receipt.model_dump(mode="json"),
        PutOptions(
            kind=receipt.ARTIFACT_KIND,
            media_type=receipt.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=receipt.ARTIFACT_SCHEMA_NAME, version=receipt.ARTIFACT_SCHEMA_VERSION
            ),
            producer=_PRODUCER,
            inputs=_inputs(receipt),
        ),
        return_selected_profile=True,
    )


def read_policy_package(
    store: FileSystemCAS, ref: ArtifactRef, *, trust: PolicyPackageTrust
) -> PolicyPackageRead:
    """Reopen exact legal and native sources and recompute package, interactions, and residue."""
    if ref.manifest_profile_sha256 is None:
        raise ValueError("package_read_requires_exact_selected_result")
    trust = PolicyPackageTrust.model_validate(trust)
    receipt = validate_core_model_json_artifact(_Receipt, store, ref)
    manifest = store.get_manifest(ref)
    if manifest.producer != _PRODUCER or list(manifest.inputs) != _inputs(receipt):
        raise ValueError("package_selected_receipt_owner_or_inputs_mismatch")
    request = receipt.request
    basis = _basis(store, request, trust)
    arms = {row.measures: row for row in receipt.arms}
    fixed = _denominator(basis, request)
    if (
        tuple(arms) != tuple(sorted(arms, key=lambda row: (len(row), row)))
        or len(arms) != len(receipt.arms)
        or not fixed <= arms.keys()
        or len(arms.keys() - fixed) > 1
        or any(
            row != tuple(sorted(set(row))) or not set(row) <= set(basis.measure_ids) for row in arms
        )
    ):
        raise ValueError("package_native_receipt_inventory_mismatch")
    baseline_result = _observation(store, request, basis, arms[()])
    baseline = (
        _completions(store, basis, baseline_result[1]) if baseline_result is not None else None
    )
    readings = {}
    completions = {}
    selected_residual = _residual(basis, request)
    arms.setdefault(selected_residual, _NativeArm(measures=selected_residual, composition_ref=None))
    for key, arm in arms.items():
        readings[key], completions[key] = _arm_reading(store, request, basis, arm, baseline)
    full, residual = readings[basis.measure_ids], readings[selected_residual]
    full_completed, residual_completed = completions[full.measures], completions[residual.measures]
    pairs = tuple(_interaction(readings, pair) for pair in combinations(full.measures, 2))
    triple = _interaction(readings, full.measures) if len(full.measures) == 3 else None
    lost = tuple(
        item
        for item in (*pairs, *((triple,) if triple is not None else ()))
        if item.additional_service_slots and not set(item.measures) <= set(residual.measures)
    )
    lost_slots = gained_slots = None
    if full_completed is not None and residual_completed is not None:
        lost_slots = len(full_completed - residual_completed)
        gained_slots = len(residual_completed - full_completed)
    return PolicyPackageRead(
        result_ref=ref,
        request=request,
        case_id=basis.case_id,
        district=basis.world.region_or_jurisdiction,
        model_population_scope=basis.world.population_scope,
        model_valid_time_scope=basis.world.valid_time_scope,
        model_transaction_time=basis.world.tx_time_scope,
        policy_ref=basis.policy_ref,
        capacity_limit=basis.capacity,
        capacity_limitation=basis.capacity_limitation,
        legal=basis.legal,
        baseline=readings[()],
        singletons=tuple(readings[(name,)] for name in full.measures),
        pairs=tuple(readings[pair] for pair in combinations(full.measures, 2)),
        full=full,
        residual=residual,
        held_measures=tuple(sorted(set(full.measures) - set(residual.measures))),
        pairwise_interactions=pairs,
        triple_interaction=triple,
        lost_interactions=lost,
        lost_service_slots=lost_slots,
        gained_service_slots=gained_slots,
        recalculation_required=residual.composition_ref is None,
    )
