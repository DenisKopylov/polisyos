from __future__ import annotations

from copy import deepcopy
from datetime import datetime

import numpy as np
import pytest
from pydantic import ValidationError

from polisyos.core.artifacts import ensure_ir_artifact_store
from polisyos.ir.observation.causal_execution import (
    TemporalDTRTask,
    load_causal_execution_bundle,
)
from polisyos.ir.registry.refs import CausalExecutionBundleRef
from polisyos.scientist.nodes.builtins.causal.run_causal_contract_execution import (
    RunCausalContractExecutionNode,
    TemporalInterventionSequenceCompiler,
)
from polisyos.scientist.nodes.builtins.state_keys import ARTIFACT_CAUSAL_EXECUTION_BUNDLE_REF
from polisyos.scientist.orchestration.engine.state import ExperimentState

from .test_run_causal_contract_execution import _build_ctx, _dynamic_treatment_panel


def _signal(
    observation_id: str,
    value: float,
    *,
    event_at: str = "2025-01-08T12:00:00Z",
    available_at: str = "2025-01-08T13:00:00Z",
    metric: str = "eligible_households",
) -> dict[str, object]:
    return {
        "observation_id": observation_id,
        "source": "weekly_release_v4",
        "metric": metric,
        "unit": "households",
        "event_at": event_at,
        "available_at": available_at,
        "value": value,
    }


def _adaptive_rule(
    rule_id: str = "add_b_when_ready",
    *,
    metric: str = "eligible_households",
    decision_at: str = "2025-01-08T08:00:00-05:00",
    threshold: float = 10,
    on_trigger: int = 1,
    on_no_trigger: int = 0,
    on_missing: int = 0,
    assignment_scope: str = "intervention",
) -> dict[str, object]:
    return {
        "rule_id": rule_id,
        "rule_version": "1.0",
        "observed_metric": metric,
        "unit": "households",
        "comparison": "gt",
        "threshold": threshold,
        "decision_at": decision_at,
        "decision_deadline": "2025-01-08T23:00:00-05:00",
        "max_signal_age_seconds": 86_400,
        "on_trigger": {"action_id": "activate", "treatment_assignment": on_trigger},
        "on_no_trigger": {"action_id": "hold", "treatment_assignment": on_no_trigger},
        "on_missing": {"action_id": "hold_unknown", "treatment_assignment": on_missing},
        "assignment_scope": assignment_scope,
    }


def _program_task(
    task_id: str,
    observations: list[dict[str, object]],
    *,
    raw_steps: bool = False,
    assignment_scope: str = "intervention",
) -> TemporalDTRTask:
    steps = [
        {
            "step_id": "begin_a",
            "effective_date": "2025-01-01",
            "intervention_id": "measure_a",
        },
        {
            "step_id": "conditional_b",
            "effective_date": "2025-01-08",
            "intervention_id": "measure_b",
            "adaptation_rule": _adaptive_rule(assignment_scope=assignment_scope),
        },
    ]
    sequence = {
        "sequence_id": f"{task_id}_sequence",
        "dynamic_intervention_id": f"{task_id}_program",
        "steps": steps,
    }
    task = {
        "task_id": task_id,
        "n_units": 10,
        "time_ids": ["baseline", "2025-01-01", "2025-01-08"],
        "observations": observations,
        **({"steps": steps} if raw_steps else {"temporal_sequence": sequence}),
    }
    return TemporalDTRTask.model_validate(task)


@pytest.mark.parametrize(
    ("case", "observations", "branch", "action_id", "fallback", "kept_ids", "active"),
    [
        (
            "above-cutoff",
            [_signal("ready-11", 11)],
            "triggered",
            "activate",
            None,
            ["ready-11"],
            [["measure_a"], ["measure_a", "measure_b"]],
        ),
        (
            "at-cutoff",
            [_signal("ready-10", 10)],
            "not_triggered",
            "hold",
            None,
            ["ready-10"],
            [["measure_a"], ["measure_a"]],
        ),
        (
            "below-cutoff",
            [_signal("ready-9", 9)],
            "not_triggered",
            "hold",
            None,
            ["ready-9"],
            [["measure_a"], ["measure_a"]],
        ),
        (
            "same-instant-other-zone",
            [
                _signal(
                    "ready-at-cutoff",
                    11,
                    event_at="2025-01-08T13:00:00Z",
                    available_at="2025-01-08T13:00:00Z",
                )
            ],
            "triggered",
            "activate",
            None,
            ["ready-at-cutoff"],
            [["measure_a"], ["measure_a", "measure_b"]],
        ),
        (
            "arrived-after-decision",
            [
                _signal(
                    "late-release",
                    11,
                    event_at="2025-01-08T12:00:00Z",
                    available_at="2025-01-08T14:00:00Z",
                )
            ],
            "missing",
            "hold_unknown",
            "no_matching_observation",
            [],
            [["measure_a"], ["measure_a"]],
        ),
        (
            "event-after-decision",
            [
                _signal(
                    "future-event",
                    11,
                    event_at="2025-01-08T14:00:00Z",
                    available_at="2025-01-08T14:00:00Z",
                )
            ],
            "missing",
            "hold_unknown",
            "no_matching_observation",
            [],
            [["measure_a"], ["measure_a"]],
        ),
        (
            "no-observation",
            [],
            "missing",
            "hold_unknown",
            "no_matching_observation",
            [],
            [["measure_a"], ["measure_a"]],
        ),
        (
            "ambiguous-latest",
            [_signal("ready-a", 11), _signal("ready-b", 12)],
            "missing",
            "hold_unknown",
            "ambiguous_latest_observations",
            ["ready-a", "ready-b"],
            [["measure_a"], ["measure_a"]],
        ),
        (
            "stale-observation",
            [
                _signal(
                    "stale-release",
                    11,
                    event_at="2025-01-06T12:00:00Z",
                    available_at="2025-01-07T13:00:00Z",
                )
            ],
            "missing",
            "hold_unknown",
            "observation_expired_before_decision",
            ["stale-release"],
            [["measure_a"], ["measure_a"]],
        ),
    ],
)
def test_intervention_scoped_program_uses_only_available_as_of_rows(
    case: str,
    observations: list[dict[str, object]],
    branch: str,
    action_id: str,
    fallback: str | None,
    kept_ids: list[str],
    active: list[list[str]],
) -> None:
    """One threshold controls B while the already active A keeps its own state."""
    result = TemporalInterventionSequenceCompiler().compile(
        _program_task(f"program_{case.replace('-', '_')}", observations)
    )

    entry = result.entry
    trajectory = entry.program_trajectory
    assert trajectory is not None
    assert trajectory.active_intervention_ids_by_step == active
    assert result.dynamic_treatment_data.metadata["active_intervention_ids_by_step"] == active
    assert trajectory.sequence.steps[0].intervention_id == "measure_a"
    assert [row.observation_id for row in trajectory.observations] == kept_ids
    assert entry.adaptive_decisions is not None
    [decision] = entry.adaptive_decisions
    assert decision.branch == branch
    assert decision.action_id == action_id
    assert decision.fallback_reason == fallback
    assert result.dtr_result is None
    assert entry.status == "blocked"
    assert entry.value_estimate is None
    assert entry.dynamic_treatment_regime_ref is None
    assert entry.metadata["dynamic_treatment_evidence"] == "synthetic_not_observed"

    # This downstream DTR matrix is a binary projection of membership. It
    # cannot distinguish A alone from A+B, so the typed trajectory is retained.
    np.testing.assert_array_equal(
        result.dynamic_treatment_data.treatment_sequence[:, :],
        np.tile(np.asarray([0, 1, 1], dtype=np.int8), (10, 1)),
    )


def test_program_can_withdraw_a_without_removing_b_and_reopens_bound_history(tmp_path) -> None:
    """A later branch can withdraw A alone while retaining previously selected B."""
    task_id = "withdraw_a_keep_b"
    steps = [
        {
            "step_id": "begin_a",
            "effective_date": "2025-01-01",
            "intervention_id": "measure_a",
        },
        {
            "step_id": "conditional_b",
            "effective_date": "2025-01-08",
            "intervention_id": "measure_b",
            "adaptation_rule": _adaptive_rule(),
        },
        {
            "step_id": "withdraw_a",
            "effective_date": "2025-01-10",
            "intervention_id": "measure_a",
            "adaptation_rule": {
                **_adaptive_rule(
                    "withdraw_a_after_review",
                    metric="review_complete",
                    decision_at="2025-01-10T08:00:00-05:00",
                    threshold=0,
                    on_trigger=0,
                    on_no_trigger=1,
                    on_missing=1,
                ),
                "decision_deadline": "2025-01-10T23:00:00-05:00",
            },
        },
    ]
    task = TemporalDTRTask.model_validate(
        {
            "task_id": task_id,
            "n_units": 10,
            "time_ids": ["baseline", "2025-01-01", "2025-01-08", "2025-01-10"],
            "temporal_sequence": {
                "sequence_id": "withdraw_a_keep_b_sequence",
                "dynamic_intervention_id": "withdraw_a_keep_b_program",
                "steps": steps,
            },
            "observations": [
                _signal("eligible-11", 11),
                _signal(
                    "review-done",
                    1,
                    metric="review_complete",
                    event_at="2025-01-10T12:00:00Z",
                    available_at="2025-01-10T13:00:00Z",
                ),
            ],
        }
    )
    context = _build_ctx(tmp_path, run_id="R_program_trajectory")
    outcome = RunCausalContractExecutionNode().execute(
        context,
        ExperimentState(
            run_id="R_program_trajectory",
            artifacts_index={},
            params={"temporal_dtr_tasks": [task]},
        ),
    )
    assert outcome.status == "ok"
    bundle_ref = CausalExecutionBundleRef.model_validate(
        outcome.state.artifacts_index[ARTIFACT_CAUSAL_EXECUTION_BUNDLE_REF].model_dump(mode="json")
    )
    bundle = load_causal_execution_bundle(ensure_ir_artifact_store(context.store), bundle_ref)
    assert bundle.schema_version == "1.2"
    [entry] = bundle.temporal_results
    assert entry.status == "blocked"
    assert entry.value_estimate is None
    assert entry.program_trajectory is not None
    trajectory = entry.program_trajectory
    assert trajectory.sequence.schema_version == "1.1"
    assert trajectory.active_intervention_ids_by_step == [
        ["measure_a"],
        ["measure_a", "measure_b"],
        ["measure_b"],
    ]
    assert [row.observation_id for row in trajectory.observations] == [
        "eligible-11",
        "review-done",
    ]
    assert [row.step_id for row in entry.adaptive_decisions or []] == [
        "conditional_b",
        "withdraw_a",
    ]

    downgraded = bundle.model_dump(mode="python")
    downgraded["schema_version"] = "1.1"
    with pytest.raises(ValidationError, match="temporal_program_requires_schema_1_2"):
        type(bundle).model_validate(downgraded)
    old_sequence = trajectory.sequence.model_dump(mode="python")
    old_sequence["schema_version"] = "1.0"
    with pytest.raises(ValidationError, match="temporal_program_requires_sequence_1_1"):
        type(trajectory.sequence).model_validate(old_sequence)
    with pytest.raises(ValidationError, match="temporal_program_synthetic_only"):
        type(entry).model_validate({**entry.model_dump(mode="python"), "status": "ok"})

    member_change = deepcopy(trajectory.model_dump(mode="python"))
    member_change["sequence"]["steps"][1]["intervention_id"] = "other_program"
    with pytest.raises(ValidationError, match="temporal_program_membership_replay_mismatch"):
        type(trajectory).model_validate(member_change)

    observation_change = deepcopy(trajectory.model_dump(mode="python"))
    observation_change["observations"][0]["value"] = 9.0
    with pytest.raises(ValidationError, match="temporal_program_membership_replay_mismatch"):
        type(trajectory).model_validate(observation_change)

    forged_fallback = deepcopy(entry.model_dump(mode="python"))
    forged_fallback["adaptive_decisions"][0].update(
        branch="missing",
        action_id="hold_unknown",
        used_observations=[],
        fallback_reason="invented_absence",
    )
    with pytest.raises(ValidationError, match="temporal_program_decision_replay_mismatch"):
        type(entry).model_validate(forged_fallback)


def test_raw_step_program_and_observed_assignment_conflict() -> None:
    """Raw steps preserve the same trajectory and cannot overwrite supplied assignments."""
    task = _program_task("raw_steps_program", [_signal("ready-11", 11)], raw_steps=True)
    compiled = TemporalInterventionSequenceCompiler().compile(task)
    assert compiled.entry.program_trajectory is not None
    assert compiled.entry.program_trajectory.active_intervention_ids_by_step == [
        ["measure_a"],
        ["measure_a", "measure_b"],
    ]

    with pytest.raises(
        ValidationError, match="synthetic_adaptation_cannot_change_provided_treatment_data"
    ):
        TemporalDTRTask.model_validate(
            {
                **task.model_dump(mode="python"),
                "dynamic_treatment_data": {"treatment_sequence": [[0, 1]]},
            }
        )

    mixed_scopes = _program_task(
        "mixed_scope_program",
        [_signal("ready-11", 11)],
    )
    mixed_sequence = mixed_scopes.temporal_sequence
    assert mixed_sequence is not None
    mixed_steps = [step.model_dump(mode="python") for step in mixed_sequence.steps]
    second_rule = _adaptive_rule(
        "legacy_scope_rule",
        decision_at="2025-01-09T08:00:00-05:00",
        assignment_scope="sequence",
    )
    second_rule["decision_deadline"] = "2025-01-09T23:00:00-05:00"
    mixed_steps.append(
        {
            "step_id": "conditional_c",
            "effective_date": "2025-01-09",
            "intervention_id": "measure_c",
            "adaptation_rule": second_rule,
        }
    )
    with pytest.raises(ValidationError, match="temporal_program_assignment_scopes_mixed"):
        TemporalDTRTask.model_validate(
            {
                "task_id": "mixed_scope_program",
                "temporal_sequence": {
                    "sequence_id": "mixed_scope_program_sequence",
                    "dynamic_intervention_id": "mixed_scope_program",
                    "steps": mixed_steps,
                },
                "observations": [_signal("ready-11", 11)],
            }
        )


def test_legacy_sequence_wide_rule_keeps_its_existing_projection_and_schema(tmp_path) -> None:
    """An omitted scope retains v1.1 binary sequence behavior and wire shape."""
    task = _program_task(
        "legacy_binary_sequence",
        [_signal("ready-10", 10)],
        assignment_scope="sequence",
    )
    sequence = task.temporal_sequence
    assert sequence is not None
    rule = sequence.steps[1].adaptation_rule
    assert rule is not None
    assert rule.assignment_scope == "sequence"
    assert "assignment_scope" not in rule.model_dump(mode="json")
    assert sequence.schema_version == "1.0"

    context = _build_ctx(tmp_path, run_id="R_legacy_temporal_sequence")
    outcome = RunCausalContractExecutionNode().execute(
        context,
        ExperimentState(
            run_id="R_legacy_temporal_sequence",
            artifacts_index={},
            params={"temporal_dtr_tasks": [task]},
        ),
    )
    assert outcome.status == "ok"
    bundle_ref = CausalExecutionBundleRef.model_validate(
        outcome.state.artifacts_index[ARTIFACT_CAUSAL_EXECUTION_BUNDLE_REF].model_dump(mode="json")
    )
    bundle = load_causal_execution_bundle(ensure_ir_artifact_store(context.store), bundle_ref)
    assert bundle.schema_version == "1.1"
    [entry] = bundle.temporal_results
    assert entry.program_trajectory is None
    np.testing.assert_array_equal(
        TemporalInterventionSequenceCompiler()
        .compile(task)
        .dynamic_treatment_data.treatment_sequence,
        np.tile(np.asarray([0, 1, 0], dtype=np.int8), (10, 1)),
    )


def test_program_release_at_next_review_is_not_visible_to_previous_decision() -> None:
    """The same late observation can first inform a later decision and its audit."""
    task = _program_task("release_history", [], raw_steps=True).model_dump(mode="python")
    task["steps"].append(
        {
            "step_id": "review_b",
            "effective_date": "2025-01-10",
            "intervention_id": "measure_b",
            "adaptation_rule": {
                **_adaptive_rule("retry_b", decision_at="2025-01-10T13:00:00Z"),
                "decision_deadline": "2025-01-10T23:00:00Z",
                "max_signal_age_seconds": 3 * 86400,
            },
        }
    )
    task["time_ids"].append("2025-01-10")
    compiler = TemporalInterventionSequenceCompiler()
    absent = compiler.compile(task).entry
    late = _signal("delayed_release", 11, available_at="2025-01-10T13:00:00Z")
    issued = compiler.compile({**task, "observations": [late]}).entry
    assert absent.adaptive_decisions[0] == issued.adaptive_decisions[0]
    assert absent.program_trajectory.active_intervention_ids_by_step[-1] == ["measure_a"]
    trajectory = issued.program_trajectory
    assert trajectory.active_intervention_ids_by_step == [
        ["measure_a"],
        ["measure_a"],
        ["measure_a", "measure_b"],
    ]
    assert (
        trajectory.late_observations(
            step_id="conditional_b", as_of=datetime.fromisoformat("2025-01-10T12:59:59Z")
        )
        == ()
    )
    [row] = trajectory.late_observations(
        step_id="conditional_b", as_of=datetime.fromisoformat("2025-01-10T13:00:00Z")
    )
    assert row == issued.adaptive_decisions[1].used_observations[0]
    assert row.source == late["source"] and row.observation_id == "delayed_release"


def test_adaptation_refuses_to_overwrite_an_observed_bundle() -> None:
    """A real panel bundle stays byte-for-byte unchanged after the conflict."""
    from polisyos.ir.observation.contract_compilers import (
        DynamicTreatmentCompileSpec,
        ObservationContractCompilerSuite,
    )

    compiled = ObservationContractCompilerSuite().compile_all(
        observation_panel=_dynamic_treatment_panel(),
        dynamic_treatment_spec=DynamicTreatmentCompileSpec(
            spec_id="observed_history",
            outcome_metric_id="outcome_score",
            treatment_metric_id="treatment",
            covariate_metric_ids=["cov_a", "cov_b"],
        ),
    )
    bundle = compiled.artifacts["dynamic_treatment_data"].bundle
    original = bundle.model_dump_json()
    assert bundle.contract_payload
    for raw in (True, False):
        task = _program_task("observed_conflict", [_signal("ready-11", 11)], raw_steps=raw)
        supplied = task.model_copy(update={"bundle_manifest": bundle})
        with pytest.raises(
            ValidationError, match="synthetic_adaptation_cannot_change_provided_treatment_data"
        ):
            TemporalInterventionSequenceCompiler().compile(supplied)
        assert bundle.model_dump_json() == original
