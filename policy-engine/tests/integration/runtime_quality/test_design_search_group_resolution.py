"""Keep an explicitly selected protected subgroup in native portfolio bounds."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from functools import partial
from typing import TYPE_CHECKING

import pytest

from polisyos.core.artifacts import ensure_ir_artifact_store
from polisyos.core.contracts import SelectedArtifactRef
from polisyos.foundry.execute import admit_execution_source, load_state_snapshot
from polisyos.ir.governance import ConstraintSpec
from polisyos.ir.kernel.values import RateValue
from polisyos.ir.trinity import TrinityBundle, persist_trinity_bundle_artifact
from polisyos.runtime.quality.candidate_mechanism_registry import (
    execute_candidate_mechanism_registry,
    read_candidate_mechanism_registry,
)
from polisyos.runtime.quality.design_search_portfolio import (
    DesignSearchMetric,
    DesignSearchProgram,
    DesignSearchRequest,
    _load_joint_trial,
    _portfolio_inputs,
    _PortfolioRecord,
    _put,
    _trial_inputs,
    execute_design_search_portfolio,
    read_design_search_portfolio,
)
from polisyos.runtime.quality.measured_decision_framing import verify_measured_decision_framing
from polisyos.runtime.quality.temporal_policy_baseline import read_temporal_policy_baseline
from polisyos.runtime.quality.world_model_record import (
    load_world_model_record,
    world_model_artifact_views,
)
from polisyos.scientist.methods.search.measured_decision import ProtectedScenarioMetric
from polisyos.scientist.policy_design import (
    FiniteProgramAxis,
    FiniteProgramBudget,
    MeasuredDecisionRule,
    materialize_measured_decision,
    persist_measured_decision_rule,
    read_measured_decision,
)
from tests._helpers.candidate_mechanism_registry import build_candidate_mechanism_case
from tests._helpers.design_search_portfolio import (
    ACCESS,
    FLOOR,
    _compile_program,
    _decision,
    _measurement,
    _policy,
)
from tests._helpers.policy_package import _action

if TYPE_CHECKING:
    from pathlib import Path


def test_native_search_resolves_the_selected_protected_group_from_counts(
    tmp_path: Path,
) -> None:
    """Compare two real policies whose overall access masks different subgroup outcomes."""
    case = build_candidate_mechanism_case(
        tmp_path,
        incomes=(8.0,) * 100,
        opening_balance=1000.0,
    )
    policies = (
        _policy(
            "outside_protected_group",
            _action(
                "outside_group_subsidy",
                0,
                {
                    "kind": "not",
                    "clause": {
                        "kind": "predicate",
                        "field": "id",
                        "operator": "in",
                        "value": [*range(5), *range(95, 100)],
                    },
                },
                ".5",
            ),
        ),
        _policy(
            "cover_protected_group",
            _action(
                "cover_group_subsidy",
                0,
                {
                    "kind": "not",
                    "clause": {
                        "kind": "predicate",
                        "field": "id",
                        "operator": "in",
                        "value": list(range(90, 100)),
                    },
                },
                ".5",
            ),
        ),
    )
    registry_ref = asyncio.run(
        execute_candidate_mechanism_registry(
            case.store,
            case.request.model_copy(
                update={"grammar_refs": tuple(map(case.persist_grammar, policies))}
            ),
            trust=case.trust,
        )
    )
    registry = read_candidate_mechanism_registry(case.store, registry_ref, trust=case.trust)
    candidate_ids = {row.policy.policy_id: row.candidate_id for row in registry.candidates}
    assert set(candidate_ids) == {policy.policy_id for policy in policies}, registry.excluded

    baseline = read_temporal_policy_baseline(
        case.store, case.request.baseline_ref, trust=case.trust
    )
    world = load_world_model_record(case.store, baseline.request.world_ref)
    views = world_model_artifact_views(world)
    definitions = {
        metric: _measurement(case.store, metric, baseline.measurement_version)
        for metric in (ACCESS, FLOOR)
    }

    prior_ref = _decision(case, definitions)
    prior = read_measured_decision(
        case.store,
        prior_ref,
        verify_framing=partial(verify_measured_decision_framing, case.store),
    )
    floor = ConstraintSpec(
        constraint_id="resident_floor",
        slot_id=FLOOR,
        operator=">=",
        value=RateValue(value=Decimal(".8")),
    )
    frame = case.frame.model_copy(update={"hard_constraints": [floor]})
    frame_ref = SelectedArtifactRef.model_validate(
        persist_trinity_bundle_artifact(
            ensure_ir_artifact_store(case.store),
            TrinityBundle(
                problem_frame=frame,
                policy_spec=policies[0],
                model_spec=case.model,
            ),
        ).model_dump()
    )
    rule_ref = persist_measured_decision_rule(
        case.store,
        MeasuredDecisionRule(
            case_id=frame.problem_id,
            revision="resident-protected-floor.v1",
            rule_owner="district-access-reviewer",
            source_ref=frame_ref,
            constraints=(floor,),
            measurement_definitions=definitions,
            protected_groups={floor.constraint_id: "resident"},
            scenario_group_metrics={
                floor.constraint_id: ProtectedScenarioMetric(
                    slot_id="agents.income",
                    population_positions=tuple(range(5)),
                    threshold=Decimal("10.8"),
                )
            },
            scenario_world_refs=(
                SelectedArtifactRef.model_validate(baseline.request.world_ref.model_dump()),
            ),
        ),
    )
    decision_ref = materialize_measured_decision(
        case.store,
        prior.selection.model_copy(update={"frame_ref": frame_ref, "rule_ref": rule_ref}),
        verify_framing=partial(verify_measured_decision_framing, case.store),
    )

    binding = world.slot_binding("agents.income")
    assert binding is not None
    metrics = (
        DesignSearchMetric(
            metric_id=ACCESS,
            definition_ref=definitions[ACCESS],
            slot_id="agents.income",
            slot_unit=binding.unit,
            population_ref="resident",
            threshold=10.8,
        ),
        DesignSearchMetric(
            metric_id=FLOOR,
            definition_ref=definitions[FLOOR],
            slot_id="agents.income",
            slot_unit=binding.unit,
            population_ref="resident",
            population_positions=tuple(range(5)),
            threshold=10.8,
        ),
    )
    request = DesignSearchRequest(
        registry_ref=registry_ref,
        world_ref=baseline.request.world_ref,
        decision_ref=decision_ref,
        model_worlds={"controlled": baseline.request.world_ref},
        axes=(FiniteProgramAxis(metric_id=ACCESS, unit="ratio", direction="maximize"),),
        metrics=metrics,
        programs=tuple(
            DesignSearchProgram(
                candidate_id=row.candidate_id,
                compile_reports={
                    "controlled": _compile_program(case, row.policy, views, case.model)
                },
            )
            for row in registry.candidates
        ),
        budget=FiniteProgramBudget(joint_trials=2, work_units=2),
        strategy="approximation_first",
    )
    result_ref = execute_design_search_portfolio(case.store, request, trust=case.trust)
    result = read_design_search_portfolio(case.store, result_ref, trust=case.trust)

    assert result.protected_cohort_scope == "selected_scenario"
    outside_id = candidate_ids["outside_protected_group"]
    covering_id = candidate_ids["cover_protected_group"]
    assert result.measurement_counts[outside_id]["controlled"][ACCESS] == (90, 100)
    assert result.measurement_counts[outside_id]["controlled"][FLOOR] == (0, 5)
    assert result.measurement_counts[covering_id]["controlled"][ACCESS] == (90, 100)
    assert result.measurement_counts[covering_id]["controlled"][FLOOR] == (5, 5)
    outside_bound = result.checked_constraints[outside_id]["controlled"][0]
    covering_bound = result.checked_constraints[covering_id]["controlled"][0]
    assert (outside_bound.status, outside_bound.reason) == ("violated", "bound_violated")
    assert (covering_bound.status, covering_bound.reason) == ("compliant", "bound_satisfied")
    trials = {row.candidate_id: row for row in result.trials}
    assert trials[outside_id].status == "infeasible"
    assert trials[covering_id].status == "feasible"
    assert result.frontier_ids == (covering_id,)

    for candidate_id, protected_range, expected_protected in (
        (outside_id, range(5, 95), 0),
        (covering_id, range(90), 5),
    ):
        source = admit_execution_source(
            case.store, result.native_result_refs[candidate_id]["controlled"]
        )
        assert source.simulation_result is not None
        state = load_state_snapshot(
            case.store, snapshot_ref=source.simulation_result.state_snapshot_ref
        )
        incomes = tuple(float(value) for value in state.agents.income.tolist())
        assert len(incomes) == 100
        assert sum(value >= 10.8 for value in incomes) == 90
        assert sum(incomes[index] >= 10.8 for index in range(5)) == expected_protected
        assert tuple(index for index, value in enumerate(incomes) if value >= 10.8) == tuple(
            protected_range
        )

    unbound = request.model_copy(update={"decision_ref": prior_ref})
    with pytest.raises(ValueError, match="design_search_protected_group_unbound"):
        execute_design_search_portfolio(case.store, unbound, trust=case.trust)

    # Reconstruct a pre-binding comparison using the same native outputs.
    # The earlier 1/2 floor agrees on these two extremes (0/5 and 5/5).
    # It can still be inspected, but it cannot supply a new comparison.
    old_trials = []
    for trial in result.trials:
        assert trial.joint_result_ref is not None
        original = _load_joint_trial(case.store, trial.joint_result_ref)
        historical = original.model_copy(update={"decision_ref": prior_ref})
        ref = _put(case.store, historical, _trial_inputs(historical))
        old_trials.append(trial.model_copy(update={"joint_result_ref": ref}))
    archive = _PortfolioRecord(
        request=unbound, run=result.run.model_copy(update={"trials": tuple(old_trials)})
    )
    archive_ref = _put(case.store, archive, _portfolio_inputs(archive))
    historical_result = read_design_search_portfolio(case.store, archive_ref, trust=case.trust)
    assert historical_result.protected_cohort_scope == "historical_unbound"
    assert historical_result.coverage == "open_selected_finite_space"
    assert historical_result.frontier_ids == result.frontier_ids
    with pytest.raises(ValueError, match="design_search_historical_portfolio_requires_reissue"):
        historical_result.require_current_comparison()

    for changes in (
        {"population_positions": tuple(range(5, 10))},
        {"population_positions": ()},
        {"threshold": 1.0},
    ):
        substituted = request.model_copy(
            update={
                "metrics": (
                    metrics[0],
                    metrics[1].model_copy(update=changes),
                )
            }
        )
        with pytest.raises(ValueError, match="design_search_protected_group_scope_mismatch"):
            execute_design_search_portfolio(case.store, substituted, trust=case.trust)
