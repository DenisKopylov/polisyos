"""Malformed direction must refuse before sampling or evaluator work."""

from __future__ import annotations

import pytest

from polisyos.scientist.methods.search.adversarial import (
    StressObjectiveDirectionError,
    run_stress_test,
)


@pytest.mark.parametrize("direction", [None, "maximize", "minimize", "unknown", True, 1])
def test_invalid_typed_direction_refuses_before_sampling_or_evaluation(direction):
    class InvalidObjective:
        @property
        def direction(self):
            return direction

    class UnreadablePlan:
        @property
        def parameter_specs(self):
            raise AssertionError("sampling began before direction admission")

    calls = []
    with pytest.raises(StressObjectiveDirectionError) as error:
        run_stress_test(
            adversarial_plan=UnreadablePlan(),
            base_objective=InvalidObjective(),
            stage_b_evaluator=lambda *args: calls.append(args),
        )
    assert error.value.code == "stress_objective_direction_not_established"
    assert calls == []


@pytest.mark.parametrize("direction", ["maximize", "minimize"])
def test_raw_stress_metric_keeps_direction_and_measured_unit(direction):
    from polisyos.scientist.methods.search.objective import (
        ObjectiveScoreStatus,
        OptimizationDirection,
        RawMetricObjective,
        configured_objective_rule_spec,
        objective_value_matches_rule,
    )

    objective = RawMetricObjective(
        "government_balance", direction=OptimizationDirection(direction), expected_unit="usd"
    )
    source = {"government_balance": -6.0, "metric_units": {"government_balance": "usd"}}
    value = objective.evaluate(source)
    assert value.raw_value == -6.0
    assert value.direction.value == direction
    assert objective_value_matches_rule(
        value,
        source,
        expected_name=objective.name,
        expected_direction=objective.direction,
        expected_rule_spec=configured_objective_rule_spec(objective),
    )
    mismatched = {**source, "metric_units": {"government_balance": "eur"}}
    assert objective.evaluate(mismatched).score_status is ObjectiveScoreStatus.INVALID


@pytest.mark.parametrize("invalid_selection", ["plan", "late"])
def test_selected_stress_refuses_changed_plan_or_late_intent_before_work(
    tmp_path, invalid_selection
):
    from datetime import UTC, datetime, timedelta

    from polisyos.core.artifacts import ArtifactRef
    from polisyos.core.artifacts.store import FileSystemCAS
    from polisyos.core.contracts.control import (
        WorkflowStressObjectiveAdmission,
        WorkflowStressObjectiveIntent,
    )
    from polisyos.scientist.methods.doe import (
        AdversarialPlan,
        AdversarialStrategy,
        ParameterSpec,
        configured_runtime_stress_objective,
        load_selected_adversarial_plan,
        persist_adversarial_plan,
    )

    store = FileSystemCAS(tmp_path / "cas")
    authored_plan = AdversarialPlan(
        strategy=AdversarialStrategy.GRID_EXTREME,
        max_iterations=2,
        vulnerability_threshold=4.0,
        stop_on_first_vulnerability=False,
        parameter_specs=[
            ParameterSpec(name="tax_rate", lower_bound=0.1, upper_bound=0.2, unit="ratio")
        ],
    )
    plan_ref = persist_adversarial_plan(store, authored_plan)
    assert load_selected_adversarial_plan(store, plan_ref) == authored_plan
    candidate_ref = ArtifactRef(
        artifact_id="sha256:" + "a" * 64,
        kind="scientist.policy_design.candidate",
        media_type="application/json",
        manifest_profile_sha256="sha256:" + "b" * 64,
    )
    intent = WorkflowStressObjectiveIntent(
        candidate_ref=candidate_ref,
        plan_ref=plan_ref,
        metric_id="government_balance",
        unit="usd",
        rule_spec=(
            '{"direction":"maximize","expected_unit":"usd","kind":"raw_metric",'
            '"metric_name":"government_balance","rule_version":"1.0"}'
        ),
        direction="maximize",
        threshold=4.0,
    )
    selected = WorkflowStressObjectiveAdmission(
        run_id="stress-run",
        job_id="stress-job",
        tenant_id="tenant-a",
        cell_id="cell-a",
        actor_subject="authorized-analyst",
        created_event_id="test-created-event",
        created_at=datetime.now(UTC)
        + timedelta(seconds=30 if invalid_selection == "late" else -30),
        intent=intent,
        intent_ref=plan_ref,
    )
    selected_plan = (
        authored_plan.model_copy(update={"vulnerability_threshold": 5.0})
        if invalid_selection == "plan"
        else authored_plan
    )
    expected_error = (
        "workflow_stress_selection_mismatch_before_work"
        if invalid_selection == "plan"
        else "workflow_stress_intent_required_before_work"
    )
    invocations = []
    with pytest.raises(ValueError, match=expected_error):
        run_stress_test(
            adversarial_plan=selected_plan,
            base_objective=configured_runtime_stress_objective(intent),
            stage_b_evaluator=lambda *args: invocations.append(args),
            context={"policy_candidate_ref": candidate_ref},
            cas=store,
            selected_intent=selected,
        )
    assert invocations == []


def test_selected_stress_reads_the_persisted_rate_declaration_and_preserves_compiler_abi(tmp_path):
    from polisyos.core.artifacts.store import FileSystemCAS
    from polisyos.ir.governance.policy_spec import (
        InterventionSpec,
        PolicySpec,
    )
    from polisyos.ir.governance.policy_spec import ParameterSpec as PolicyParameterSpec
    from polisyos.ir.governance.problem_frame import ProblemDomain, ProblemFrame
    from polisyos.ir.governance.schedule import ScheduleSpec
    from polisyos.ir.governance.selector_expr import SelectorOperator, SelectorPredicate
    from polisyos.ir.kernel.values import RateValue
    from polisyos.ir.model_layer.model_spec import ModelSpec
    from polisyos.ir.trinity import TrinityBundle
    from polisyos.scientist.methods.doe import (
        AdversarialPlan,
        AdversarialStrategy,
        ParameterSpec,
        prepare_policy_stress_scenario,
    )
    from polisyos.scientist.policy_design.schema import (
        PolicyCandidateSchema,
        load_policy_candidate_schema,
        persist_policy_candidate_schema,
    )

    def rate(value: str) -> RateValue:
        return RateValue.model_validate({"value": value, "base": "ratio"})

    original = PolicyCandidateSchema.from_trinity_bundle(
        TrinityBundle(
            problem_frame=ProblemFrame(problem_id="fiscal", domain=ProblemDomain.FISCAL),
            policy_spec=PolicySpec(
                policy_id="tax",
                interventions=[
                    InterventionSpec(
                        intervention_id="income_tax",
                        kind="tax",
                        target=SelectorPredicate(
                            field="region_code", operator=SelectorOperator.EQUALS, value="UA-30"
                        ),
                        schedule=ScheduleSpec(start_step=0, duration_steps=1),
                        params={"rate": "0.125"},
                    )
                ],
                parameters=[
                    PolicyParameterSpec(
                        param_id="tax_rate",
                        intervention_id="income_tax",
                        param_path="rate",
                        default_value=rate("0.125"),
                        min_value=rate("0.0"),
                        max_value=rate("0.5"),
                    )
                ],
            ),
            model_spec=ModelSpec(model_id="fiscal", data_snapshot_ref="sha256:" + "3" * 64),
        )
    )
    store = FileSystemCAS(tmp_path / "cas")
    candidate_ref = persist_policy_candidate_schema(store, original, return_selected_profile=True)
    selected = load_policy_candidate_schema(store, candidate_ref)
    parameter = selected.trinity_bundle.policy_spec.parameters[0]
    assert isinstance(parameter.default_value, dict)
    assert RateValue.model_validate(parameter.default_value) == rate("0.125")
    plan = AdversarialPlan(
        strategy=AdversarialStrategy.GRID_EXTREME,
        max_iterations=2,
        vulnerability_threshold=4.0,
        stop_on_first_vulnerability=False,
        parameter_specs=[
            ParameterSpec(name="tax_rate", lower_bound=0.0, upper_bound=0.5, unit="ratio")
        ],
    )

    materialize = prepare_policy_stress_scenario(selected, plan)
    rates = [
        materialize({"tax_rate": value}).model_dump(mode="json")["trinity_bundle"]["policy_spec"][
            "interventions"
        ][0]["params"]["rate"]
        for value in (0.0, 0.5)
    ]
    assert rates == ["0.0", "0.5"]
    assert selected.trinity_bundle.policy_spec.interventions[0].params["rate"] == "0.125"
    foreign = plan.model_copy(
        update={"parameter_specs": [plan.parameter_specs[0].model_copy(update={"unit": "usd"})]}
    )
    with pytest.raises(ValueError, match="workflow_stress_parameter_profile_mismatch"):
        prepare_policy_stress_scenario(selected, foreign)
