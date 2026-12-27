"""Build the declared district portfolio against an executable predecessor world."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import partial
from typing import TYPE_CHECKING

import pytest

from polisyos.core.artifacts import (
    ArtifactRef,
    FileSystemCAS,
    PutOptions,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
)
from polisyos.core.contracts import (
    CompileRequest,
    SelectedArtifactRef,
    SelectedVariableBindingRef,
    VariableRepresentationRef,
)
from polisyos.core.contracts.variable_binding import (
    VariableRepresentation,
    WindowedRateDefinition,
    variable_representation_manifest_inputs,
)
from polisyos.foundry.compile.api import compile as compile_foundry
from polisyos.ir.governance import (
    ORDERED_POLICY_SPEC_SCHEMA_VERSION,
    ConstraintSpec,
    InterventionSpec,
    MechanismBinding,
    ScheduleSpec,
    SelectorAll,
    SelectorPredicate,
)
from polisyos.ir.kernel.values import RateValue
from polisyos.ir.model_layer import SelectorOperator
from polisyos.ir.trinity import (
    ModelSpec,
    PolicySpec,
    TrinityBundle,
    persist_trinity_bundle_artifact,
)
from polisyos.runtime.quality.candidate_mechanism_registry import (
    execute_candidate_mechanism_registry,
    read_candidate_mechanism_registry,
)
from polisyos.runtime.quality.design_search_portfolio import (
    DesignSearchMetric,
    DesignSearchProgram,
    DesignSearchRequest,
)
from polisyos.runtime.quality.measured_decision_framing import verify_measured_decision_framing
from polisyos.runtime.quality.temporal_policy_baseline import read_temporal_policy_baseline
from polisyos.runtime.quality.world_model_record import (
    load_world_model_record,
    world_model_artifact_views,
)
from polisyos.scientist.methods.backtesting.windowed_measurement import (
    WindowedMeasurementEvent,
    WindowedMeasurementEvents,
    WindowedRateObservationRef,
    WindowedRateSelection,
    materialize_windowed_rate,
    persist_windowed_measurement_events,
)
from polisyos.scientist.methods.search.measured_decision import ProtectedScenarioMetric
from polisyos.scientist.policy_design import (
    CurrentPolicyTrust,
    FiniteProgramAxis,
    FiniteProgramBudget,
    MeasuredDecisionFramingSource,
    MeasuredDecisionResultRef,
    MeasuredDecisionRule,
    MeasuredDecisionSelection,
    materialize_measured_decision,
    persist_measured_decision_rule,
)
from polisyos.scientist.policy_design.schema import (
    PolicyCandidateSchema,
    TargetPopulationSpec,
    persist_policy_candidate_schema,
)
from tests._helpers import world_model_record as world_fixture
from tests._helpers.artifacts import (
    make_variable_semantic_definition,
    put_selected_variable_contract,
)
from tests._helpers.candidate_mechanism_registry import (
    CandidateMechanismCase,
    build_candidate_mechanism_case,
)
from tests.integration.runtime_quality.test_temporal_policy_baseline import (
    _EARLY_AT,
    _compile_world,
    _write_world,
)

if TYPE_CHECKING:
    from pathlib import Path

    from polisyos.runtime.quality.world_model_record import WorldModelArtifactViews

_START = datetime(2026, 1, 6, tzinfo=UTC)
_END = datetime(2026, 1, 18, tzinfo=UTC)
_AS_OF = datetime(2026, 2, 5, 12, tzinfo=UTC)
_COVERAGE = "district:north:counter:resident"
ACCESS = "eligible_reach_share"
BURDEN = "resident_overshoot_share"
FLOOR = "resident_floor_share"
APPROXIMATION = {
    "joint_reversed": 100.0,
    "tax_only": 90.0,
    "broad_subsidy": 60.0,
    "small_subsidy": 55.0,
    "single_high_subsidy": 30.0,
    "not_compiled": None,
    "rare_joint": -1.0,
}


@dataclass(frozen=True)
class DesignSearchCase:
    """Native inputs and local test coordinates for independent reproduction."""

    store: FileSystemCAS
    request: DesignSearchRequest
    trust: CurrentPolicyTrust
    ids: dict[str, str]


def _policy(identifier: str, *actions: InterventionSpec) -> PolicySpec:
    return PolicySpec(
        schema_version=ORDERED_POLICY_SPEC_SCHEMA_VERSION,
        policy_id=identifier,
        interventions=list(actions),
        mechanism_bindings=[
            MechanismBinding(
                binding_id=f"binding_{action.intervention_id}",
                mechanism_id=action.kind,
                intervention_ids=[action.intervention_id],
            )
            for action in actions
        ],
    )


def _arms() -> tuple[PolicySpec, ...]:
    protected = SelectorPredicate(field="id", operator=SelectorOperator.EQUALS, value=0)
    eligible = SelectorAll(
        clauses=[
            protected,
            SelectorPredicate(field="income", operator=SelectorOperator.GREATER_EQUAL, value=9),
        ],
    )

    def action(
        identifier: str,
        rate: str,
        *,
        target: SelectorPredicate | SelectorAll = protected,
        kind: str = "tax_subsidy",
        priority: int | None = None,
        slot: str = "agents.income",
    ) -> InterventionSpec:
        return InterventionSpec(
            intervention_id=identifier,
            kind=kind,
            target=target,
            target_population_type="resident",
            target_region_ids=["north"],
            schedule=ScheduleSpec(start_step=0, duration_steps=1),
            priority=priority,
            params={"rate": Decimal(rate), "target_world_slot": slot},
        )

    return (
        _policy(
            "rare_joint",
            action("entry", ".125", priority=0),
            action("step", ".25", target=eligible, priority=1),
        ),
        _policy(
            "joint_reversed",
            action("entry", ".125", priority=1),
            action("step", ".25", target=eligible, priority=0),
        ),
        _policy("tax_only", action("tax", ".001", kind="income_tax")),
        _policy(
            "broad_subsidy",
            action(
                "fund",
                ".25",
                target=SelectorPredicate(field="id", operator=SelectorOperator.IN, value=[0, 1]),
            ),
        ),
        _policy("small_subsidy", action("fund", ".3125")),
        _policy("single_high_subsidy", action("fund", ".375")),
        _policy("not_compiled", action("fund", ".4375")),
        _policy("unresolved_category", action("fund", ".5625", slot="forbidden.selector")),
    )


def _measurement(store: FileSystemCAS, metric: str, revision: str) -> VariableRepresentationRef:
    measure, denominator, numerator = (
        make_variable_semantic_definition(store, f"local.{metric}_{name}")[0]
        for name in ("rate", "eligible", "reached")
    )
    profile = VariableRepresentation(
        schema_version="polisyos.catalog.variable_representation.v4",
        representation_id=f"local.{metric}",
        revision=revision,
        semantic_definition_ref=measure,
        quantity_kind="outcome",
        measure_form="rate",
        unit_id="ratio",
        scale_to_unit=Decimal(1),
        numerator_ref=numerator,
        denominator_ref=denominator,
        time_support="period_rate",
        temporal_granularity="day",
        population_ref="resident",
        windowed_rate=WindowedRateDefinition(
            title=metric,
            cohort_event="eligible",
            start_event="eligible",
            end_event="reached",
            window_days=3,
            channels=("counter",),
            time_zone="UTC",
            coverage_ref=_COVERAGE,
        ),
    )
    return VariableRepresentationRef.model_validate(
        put_selected_variable_contract(
            store,
            profile,
            version="4.0",
            inputs=variable_representation_manifest_inputs(profile),
        ).model_dump()
    )


def _historical_rates(
    store: FileSystemCAS,
    definitions: dict[str, VariableRepresentationRef],
    completions: int,
) -> dict[str, WindowedRateObservationRef]:
    key = f"controlled{completions}"
    panel = WindowedMeasurementEvents(
        events=tuple(
            WindowedMeasurementEvent(
                event_id=f"{key}:{index}:{event}",
                subject_id=f"{key}:{index}",
                event=event,
                occurred_at=_START + timedelta(days=delta),
                channel="counter",
            )
            for index in range(4)
            for event, delta in (("eligible", 1), ("reached", 2))
            if event == "eligible" or index < completions
        ),
        population_ref="resident",
        coverage_ref=_COVERAGE,
        coverage_start=_START,
        observed_through=_AS_OF,
        available_at=_AS_OF,
    )
    source = store.put_json(
        panel.model_dump(mode="json"),
        PutOptions(kind="test.district_access_events", media_type="application/json"),
        return_selected_profile=True,
    )
    panel_ref = persist_windowed_measurement_events(
        store, panel, source_ref=SelectedVariableBindingRef.model_validate(source.model_dump())
    )
    return {
        metric: materialize_windowed_rate(
            store,
            WindowedRateSelection(
                representation_ref=definition,
                event_panel_ref=panel_ref,
                cohort_start=_START.date(),
                cohort_end=_END.date(),
                as_of=_AS_OF,
            ),
        )
        for metric, definition in definitions.items()
    }


def _decision(
    case: CandidateMechanismCase,
    definitions: dict[str, VariableRepresentationRef],
    *,
    scenario_worlds: tuple[ArtifactRef, ...] = (),
) -> MeasuredDecisionResultRef:
    store = case.store
    floor = ConstraintSpec(
        constraint_id="resident_floor",
        slot_id=FLOOR,
        operator=">=",
        value=RateValue(value=Decimal(".5")),
    )
    frame = case.frame.model_copy(update={"hard_constraints": [floor]})
    reference = persist_trinity_bundle_artifact(
        ensure_ir_artifact_store(store),
        TrinityBundle(problem_frame=frame, policy_spec=_arms()[0], model_spec=case.model),
    )
    frame_ref = SelectedArtifactRef.model_validate(reference.model_dump())
    rule_ref = persist_measured_decision_rule(
        store,
        MeasuredDecisionRule(
            case_id=frame.problem_id,
            revision="north-resident-floor.1",
            rule_owner="district-access-reviewer",
            source_ref=frame_ref,
            constraints=(floor,),
            measurement_definitions=definitions,
            protected_groups={floor.constraint_id: "resident"},
            scenario_group_metrics={
                floor.constraint_id: ProtectedScenarioMetric(
                    slot_id="agents.income", population_positions=(0,), threshold=Decimal("9.6")
                )
            }
            if scenario_worlds
            else {},
            scenario_world_refs=tuple(
                SelectedArtifactRef.model_validate(ref.model_dump()) for ref in scenario_worlds
            ),
        ),
    )
    return materialize_measured_decision(
        store,
        MeasuredDecisionSelection(
            frame_ref=frame_ref,
            selected_framing=MeasuredDecisionFramingSource.model_validate(
                case.request.model_dump(
                    include={"selection_ref", "tenant_id", "cell_id", "job_id", "run_id"}
                )
            ),
            planning_time=case.problem.jurisdiction_time.time_semantics,
            rule_ref=rule_ref,
            measurement_definitions=definitions,
            measurement_groups=dict.fromkeys(definitions, "resident"),
            alternatives={
                "prior_desk": _historical_rates(store, definitions, 2),
                "prior_counter": _historical_rates(store, definitions, 3),
            },
            cohort_start=_START.date(),
            cohort_end=_END.date(),
            as_of=_AS_OF,
        ),
        verify_framing=partial(verify_measured_decision_framing, store),
    )


def _compile_program(
    case: CandidateMechanismCase,
    policy: PolicySpec,
    views: WorldModelArtifactViews,
    model: ModelSpec,
) -> ArtifactRef:
    # The modeled acquisition metrics remain on the selected measured frame.
    # Foundry's registered slots are the inputs to those metric projections.
    frame = case.frame.model_copy(update={"objectives": []})
    bundle = TrinityBundle(problem_frame=frame, policy_spec=policy, model_spec=model)
    candidate_ref = persist_policy_candidate_schema(
        case.store,
        PolicyCandidateSchema(
            candidate_id=policy.policy_id,
            trinity_bundle=bundle,
            target_population=TargetPopulationSpec(
                population_id="resident",
                description="Two controlled district resident rows.",
            ),
        ),
        inputs=[
            input_ref_from_artifact_ref(views.data_snapshot_ref, role="world_model_data_snapshot"),
            input_ref_from_artifact_ref(views.registry_bundle_ref, role="world_model_registry"),
        ],
        return_selected_profile=True,
    )
    trinity_ref = persist_trinity_bundle_artifact(
        ensure_ir_artifact_store(case.store),
        bundle,
        inputs=[input_ref_from_artifact_ref(candidate_ref, role="policy_candidate")],
    )
    result = compile_foundry(
        case.store,
        CompileRequest(
            input_kind="trinity",
            policy_ref=ArtifactRef.model_validate(trinity_ref.model_dump()),
            registry_bundle_ref=views.registry_bundle_ref,
            return_selected_profile=True,
        ),
    )
    assert result.ok, (policy.policy_id, result)
    return result.compile_report_ref


def _rival_world(
    root: Path, store: FileSystemCAS, source_refs: tuple[ArtifactRef, ...]
) -> ArtifactRef:
    root.mkdir(parents=True, exist_ok=True)
    snapshot = "district-rival-design-basis"
    _write_world(root, snapshot, _EARLY_AT, source_refs)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            world_fixture,
            "FABRIC_PAYLOAD",
            {
                **world_fixture.FABRIC_PAYLOAD,
                "agents": {**world_fixture.FABRIC_PAYLOAD["agents"], "income": [7.9, 16.0]},
                "government_balance": 8.0,
            },
        )
        return _compile_world(root, store, snapshot, _EARLY_AT).record_ref


def build_design_search_case(
    root: Path, *, burden_direction: str = "minimize", include_rival: bool = False
) -> DesignSearchCase:
    """Use independent candidate programs on the same framed, measured Foundry world."""
    preference = "lower" if burden_direction == "minimize" else "higher"
    case = build_candidate_mechanism_case(
        root,
        incomes=(8.0, 16.0),
        additional_objectives=(
            {
                "objective_id": "burden",
                "description": f"Prefer {preference} upper-bracket crossings in the protected group.",
                "metric_id": BURDEN,
                "direction": burden_direction,
            },
        ),
    )
    store = case.store
    baseline = read_temporal_policy_baseline(store, case.request.baseline_ref, trust=case.trust)
    world_ref = baseline.request.world_ref
    world = load_world_model_record(store, world_ref)
    registry_ref = asyncio.run(
        execute_candidate_mechanism_registry(
            store,
            case.request.model_copy(
                update={"grammar_refs": tuple(map(case.persist_grammar, _arms()))}
            ),
            trust=case.trust,
        )
    )
    registry = read_candidate_mechanism_registry(store, registry_ref, trust=case.trust)
    ids = {item.policy.policy_id: item.candidate_id for item in registry.candidates}
    assert ids.keys() == APPROXIMATION.keys(), registry.excluded
    definitions = {
        metric: _measurement(store, metric, baseline.measurement_version)
        for metric in (ACCESS, BURDEN, FLOOR)
    }
    model_worlds = {"controlled": world_ref}
    if include_rival:
        model_worlds["rival"] = _rival_world(root / "rival", store, (world_ref, registry_ref))
    decision = _decision(case, definitions, scenario_worlds=tuple(model_worlds.values()))
    model_views = {
        label: world_model_artifact_views(load_world_model_record(store, ref))
        for label, ref in model_worlds.items()
    }
    model_specs = {
        label: ModelSpec.model_validate(load_core_json_artifact(store, source.model_spec_ref))
        for label, source in model_views.items()
    }
    binding = world.slot_binding("agents.income")
    assert binding is not None
    metrics = tuple(
        DesignSearchMetric(
            metric_id=metric,
            definition_ref=definitions[metric],
            slot_id="agents.income",
            slot_unit=binding.unit,
            population_ref="resident",
            population_positions=positions,
            threshold=threshold,
        )
        for metric, positions, threshold in (
            (ACCESS, (), 10.8),
            (BURDEN, (0,), 10.8),
            (FLOOR, (0,), 9.6),
        )
    )
    request = DesignSearchRequest(
        registry_ref=registry_ref,
        world_ref=world_ref,
        decision_ref=decision,
        model_worlds=model_worlds,
        axes=(
            FiniteProgramAxis(metric_id=ACCESS, unit="ratio", direction="maximize"),
            FiniteProgramAxis(metric_id=BURDEN, unit="ratio", direction=burden_direction),
        ),
        metrics=metrics,
        programs=tuple(
            DesignSearchProgram(
                candidate_id=item.candidate_id,
                compile_reports=(
                    {
                        label: _compile_program(case, item.policy, source, model_specs[label])
                        for label, source in model_views.items()
                    }
                    if item.policy.policy_id != "not_compiled"
                    else {}
                ),
                approximation=APPROXIMATION[item.policy.policy_id],
            )
            for item in registry.candidates
        ),
        budget=FiniteProgramBudget(
            joint_trials=7, work_units=7 * len(model_worlds), protected_trials=1
        ),
        local_tariff_per_work_unit=Decimal(".025"),
    )
    return DesignSearchCase(store, request, case.trust, ids)
