from __future__ import annotations

import logging
from datetime import date
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

from polisyos.core.artifacts import PutOptions
from polisyos.core.artifacts import ensure_ir_artifact_store as _ensure_ir_artifact_store
from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.run.context import RunContext
from polisyos.foundry.methods.catalog.causal.protocols import DynamicTreatmentData
from polisyos.ir.analytics.partial_identification import load_bounds_bundle
from polisyos.ir.governance.policy_spec import TemporalInterventionSequence
from polisyos.ir.model_layer.types import TimeFrequency
from polisyos.ir.observation.causal_execution import TemporalDTRTask, load_causal_execution_bundle
from polisyos.ir.observation.contract_compilers import (
    DynamicTreatmentCompileSpec,
    ObservationContractCompilerSuite,
)
from polisyos.ir.observation.contracts import (
    EntityScope,
    IdentificationMode,
    ObservationFamily,
    ObservationPanel,
    ObservationRecord,
    SourceConfidenceTier,
    StrategicResponseChannel,
)
from polisyos.ir.registry.refs import CausalExecutionBundleRef
from polisyos.scientist.nodes.builtins.causal.run_causal_contract_execution import (
    RunCausalContractExecutionNode,
    TemporalInterventionSequenceCompiler,
    _to_dynamic_treatment,
)
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_BOUNDS_BUNDLE_REF,
    ARTIFACT_CAUSAL_EXECUTION_BUNDLE_REF,
    ARTIFACT_DYNAMIC_TREATMENT_REGIME_REF,
    ARTIFACT_EFFECT_TRAJECTORY_BUNDLE_REF,
)
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.state import ExperimentState


def _build_ctx(tmp_path, *, run_id: str) -> ExecutionContext:
    store = FileSystemCAS(tmp_path)
    registry_bundle = build_default_registry_bundle(store).bundle_ref
    run = RunContext.start(store=store, registry_bundle=registry_bundle, run_id=run_id)
    return ExecutionContext(store=store, run=run, logger=logging.getLogger(f"test.{run_id}"))


def test_temporal_intervention_sequence_compiler_is_scientist_owned() -> None:
    assert TemporalInterventionSequenceCompiler.__module__ == (
        "polisyos.scientist.nodes.builtins.causal.run_causal_contract_execution"
    )


def test_temporal_sequence_materialization_builds_valid_dynamic_treatment_data() -> None:
    sequence = TemporalInterventionSequence(
        sequence_id="ua_wage_support_sequence",
        dynamic_intervention_id="dynamic_wage_support",
        strategic_response_expected=True,
        transmission_channels=[StrategicResponseChannel.LABOR_CHANNEL],
        steps=[
            {"step_id": "s1", "effective_date": "2022-01", "intervention_id": "launch"},
            {"step_id": "s2", "effective_date": "2022-06", "intervention_id": "expand"},
            {"step_id": "s3", "effective_date": "2023-01", "intervention_id": "taper"},
        ],
    )

    dynamic = _to_dynamic_treatment(sequence, n_units=12)

    assert dynamic.treatment_sequence.shape == (12, 4)
    assert dynamic.covariate_sequence.shape == (12, 4, 2)
    assert dynamic.time_ids.tolist() == ["baseline", "2022-01", "2022-06", "2023-01"]
    assert dynamic.treatment_sequence[:, 0].sum() == 0
    assert dynamic.treatment_sequence[:, 1:].min() == 1
    assert dynamic.metadata["data_origin"] == "c6a_synthetic_scaffold"


def test_temporal_sequence_materialization_rejects_short_time_ids() -> None:
    sequence = TemporalInterventionSequence(
        sequence_id="ua_wage_support_sequence",
        dynamic_intervention_id="dynamic_wage_support",
        steps=[
            {"step_id": "s1", "effective_date": "2022-01", "intervention_id": "launch"},
            {"step_id": "s2", "effective_date": "2022-06", "intervention_id": "expand"},
            {"step_id": "s3", "effective_date": "2023-01", "intervention_id": "taper"},
        ],
    )

    with pytest.raises(ValueError, match="at least 4 periods"):
        _to_dynamic_treatment(
            sequence,
            n_units=12,
            time_ids=["baseline", "2022-01", "2022-06"],
        )


def _period(month: int) -> tuple[date, date]:
    return date(2024, month, 1), date(2024, month, 28)


def _dynamic_treatment_panel(n_units: int = 24, n_periods: int = 4) -> ObservationPanel:
    records: list[ObservationRecord] = []
    for unit_idx in range(n_units):
        unit_id = f"hh_{unit_idx:02d}"
        base_cov = 1.0 + unit_idx / 10.0
        for period_idx in range(n_periods):
            period_start, period_end = _period(period_idx + 1)
            treated = 1.0 if unit_idx % 2 == 0 and period_idx >= 1 else 0.0
            outcome = 2.0 + 0.5 * treated + 0.2 * period_idx + 0.05 * unit_idx
            metrics = {
                "outcome_score": outcome,
                "treatment": treated,
                "cov_a": base_cov,
                "cov_b": base_cov + period_idx / 10.0,
            }
            for metric_id, value in metrics.items():
                records.append(
                    ObservationRecord(
                        observation_id=f"obs_{unit_id}_{metric_id}_{period_idx}",
                        family=ObservationFamily.HOUSEHOLD_DISTRIBUTION,
                        time_grain=TimeFrequency.MONTH,
                        period_start=period_start,
                        period_end=period_end,
                        entity_scope=EntityScope.HOUSEHOLD,
                        entity_id=unit_id,
                        metric_id=metric_id,
                        observed_value=value,
                        unit="value",
                        coverage_estimate=0.95,
                        measurement_bias_flag=False,
                        censoring_mask=False,
                        trust_weight=1.0,
                        lag_days_estimate=1,
                        source_id="synthetic_dynamic_panel",
                        source_version="1.0",
                        regime_id="ua_2024",
                        shock_mask=False,
                        schema_regime_id="schema_v1",
                        identification_mode=IdentificationMode.SEQUENTIAL,
                        source_confidence_tier=SourceConfidenceTier.VALIDATED,
                    )
                )
    return ObservationPanel(
        panel_id="synthetic_dynamic_panel",
        family=ObservationFamily.HOUSEHOLD_DISTRIBUTION,
        time_grain=TimeFrequency.MONTH,
        records=records,
    )


def _direct_dynamic_treatment_data() -> DynamicTreatmentData:
    return DynamicTreatmentData(
        outcome=[1.0 + (idx % 4) for idx in range(24)],
        treatment_sequence=[[0, 1, 1], [0, 0, 1], [0, 1, 1], [0, 0, 1]] * 6,
        covariate_sequence=[
            [[0.1, 0.2], [0.2, 0.3], [0.3, 0.4]],
            [[0.5, 0.2], [0.6, 0.3], [0.7, 0.4]],
            [[0.2, 0.1], [0.3, 0.2], [0.4, 0.3]],
            [[0.8, 0.4], [0.9, 0.5], [1.0, 0.6]],
        ]
        * 6,
        time_ids=["baseline", "step_1", "step_2"],
        variable_names=["cov_a", "cov_b"],
    )


def test_temporal_compiler_does_not_promote_synthetic_scaffold_to_dtr_result(tmp_path) -> None:
    compiler = TemporalInterventionSequenceCompiler(store=FileSystemCAS(tmp_path))

    result = compiler.compile(
        {
            "task_id": "temporal_sequence_task",
            "sequence_id": "ua_wage_support_sequence",
            "dynamic_intervention_id": "dynamic_wage_support",
            "steps": [
                {"effective_date": "2022-01", "intervention_id": "launch"},
                {"effective_date": "2022-06", "intervention_id": "expand"},
                {"effective_date": "2023-01", "intervention_id": "taper"},
            ],
            "n_units": 24,
            "params": {"n_bootstrap": 20},
        }
    )

    assert result.dynamic_treatment_data.treatment_sequence.shape == (24, 4)
    assert result.dtr_result is None
    assert result.entry.status == "blocked"
    assert result.entry.dynamic_treatment_regime_ref is None
    assert "synthetic_temporal_scaffold_is_not_observed_assignment_data" in result.entry.warnings
    assert result.entry.metadata["dynamic_treatment_evidence"] == "synthetic_not_observed"
    assert "adaptive_decisions" not in result.entry.model_dump(mode="json")
    assert (
        result.dynamic_treatment_data.metadata["assignment_semantics"]
        == "unconditional_full_population_placeholder"
    )


def test_synthetic_adaptation_uses_only_as_of_observations_and_persists_its_basis(tmp_path) -> None:
    decision_rule = {
        "rule_id": "day8_household_threshold",
        "rule_version": "1.0",
        "observed_metric": "eligible_households",
        "unit": "households",
        "comparison": "gte",
        "threshold": 10,
        "decision_at": "2025-01-08T08:00:00-05:00",
        "decision_deadline": "2025-01-08T23:00:00-05:00",
        "max_signal_age_seconds": 86_400,
        "on_trigger": {"action_id": "continue", "treatment_assignment": 1},
        "on_no_trigger": {"action_id": "pause", "treatment_assignment": 0},
        "on_missing": {"action_id": "hold", "treatment_assignment": 0},
    }

    def make_task(
        task_id: str,
        day8_rows: list[dict[str, object]],
        *,
        include_day7: bool = True,
    ) -> TemporalDTRTask:
        observations: list[dict[str, object]] = []
        if include_day7:
            observations.append(
                {
                    "observation_id": "signal_day7",
                    "source": "weekly_release",
                    "metric": "eligible_households",
                    "unit": "households",
                    "event_at": "2025-01-07T12:00:00Z",
                    "available_at": "2025-01-07T13:00:00Z",
                    "value": 4,
                }
            )
        observations.extend(day8_rows)
        return TemporalDTRTask.model_validate(
            {
                "task_id": task_id,
                "n_units": 10,
                "time_ids": ["baseline", "day-7", "day-8"],
                "temporal_sequence": {
                    "sequence_id": f"{task_id}_sequence",
                    "dynamic_intervention_id": f"{task_id}_dynamic",
                    "steps": [
                        {
                            "step_id": "s7",
                            "effective_date": "2025-01-07",
                            "intervention_id": "continue_support",
                        },
                        {
                            "step_id": "s8",
                            "effective_date": "2025-01-08",
                            "intervention_id": "adaptive_support",
                            "adaptation_rule": decision_rule,
                        },
                    ],
                },
                "observations": observations,
            }
        )

    day8_timing = {
        "source": "weekly_release",
        "metric": "eligible_households",
        "unit": "households",
        "event_at": "2025-01-08T12:00:00Z",
        # This equals decision_at in a different timezone.
        "available_at": "2025-01-08T13:00:00Z",
    }
    tasks = [
        make_task(
            "adaptive_high",
            [{"observation_id": "signal_day8", **day8_timing, "value": 12}],
        ),
        make_task(
            "adaptive_low",
            [{"observation_id": "signal_day8", **day8_timing, "value": 6}],
        ),
        make_task(
            "adaptive_delayed",
            [
                {
                    "observation_id": "signal_day8_delayed",
                    "source": "weekly_release",
                    "metric": "eligible_households",
                    "unit": "households",
                    "event_at": "2025-01-07T11:00:00Z",
                    "available_at": "2025-01-10T13:00:00Z",
                    "value": 12,
                }
            ],
        ),
        make_task("adaptive_expired", []),
        make_task("adaptive_missing", [], include_day7=False),
    ]

    compiler = TemporalInterventionSequenceCompiler()
    compiled = [compiler.compile(task) for task in tasks]
    raw_steps = [step.model_dump(mode="python") for step in tasks[0].temporal_sequence.steps]
    raw_synthetic = compiler.compile(
        TemporalDTRTask.model_validate(
            {
                "task_id": "raw_synthetic_adaptive_task",
                "n_units": 10,
                "time_ids": ["baseline", "day-7", "day-8"],
                "steps": raw_steps,
                "observations": tasks[0].observations,
            }
        )
    )
    assert raw_synthetic.entry.sequence_id == "raw_synthetic_adaptive_task_sequence"
    assert raw_synthetic.entry.dynamic_intervention_id == "raw_synthetic_adaptive_task_dynamic"
    high, low, delayed, expired, missing = compiled
    high_treatment = high.dynamic_treatment_data.treatment_sequence
    low_treatment = low.dynamic_treatment_data.treatment_sequence
    delayed_treatment = delayed.dynamic_treatment_data.treatment_sequence
    expired_treatment = expired.dynamic_treatment_data.treatment_sequence
    np.testing.assert_array_equal(high_treatment[:, :2], low_treatment[:, :2])
    np.testing.assert_array_equal(high_treatment[:, :2], delayed_treatment[:, :2])
    np.testing.assert_array_equal(high_treatment[:, :2], expired_treatment[:, :2])
    assert np.all(high_treatment[:, 2] == 1)
    assert np.all(low_treatment[:, 2] == 0)
    assert np.all(delayed_treatment[:, 2] == 0)
    assert np.all(expired_treatment[:, 2] == 0)
    assert np.all(raw_synthetic.dynamic_treatment_data.treatment_sequence[:, 2] == 1)
    assert raw_synthetic.entry.adaptive_decisions[0].action_id == "continue"
    assert high.entry.adaptive_decisions[0].used_observations[0].observation_id == "signal_day8"
    assert low.entry.adaptive_decisions[0].used_observations[0].observation_id == "signal_day8"
    assert delayed.entry.adaptive_decisions[0].branch == "missing"
    assert delayed.entry.adaptive_decisions[0].action_id == "hold"
    assert delayed.entry.adaptive_decisions[0].fallback_reason == (
        "observation_expired_before_decision"
    )
    assert delayed.entry.adaptive_decisions[0].used_observations == []
    assert delayed.entry.adaptive_decisions == expired.entry.adaptive_decisions
    np.testing.assert_array_equal(delayed_treatment, expired_treatment)
    assert expired.entry.adaptive_decisions[0].fallback_reason == (
        "observation_expired_before_decision"
    )
    assert expired.entry.adaptive_decisions[0].used_observations == []
    assert delayed.entry.adaptive_decisions[0].rule_version == "1.0"
    assert missing.entry.adaptive_decisions[0].branch == "missing"
    assert missing.entry.adaptive_decisions[0].action_id == "hold"
    assert missing.entry.adaptive_decisions[0].fallback_reason == "no_matching_observation"
    assert missing.entry.adaptive_decisions[0].used_observations == []
    for result in compiled:
        assert result.dtr_result is None
        assert result.entry.status == "blocked"
        assert result.entry.metadata["dynamic_treatment_evidence"] == "synthetic_not_observed"

    ctx = _build_ctx(tmp_path, run_id="R_day8_adaptation")
    state = ExperimentState(
        run_id="R_day8_adaptation",
        artifacts_index={},
        params={"temporal_dtr_tasks": tasks},
    )
    outcome = RunCausalContractExecutionNode().execute(ctx, state)
    assert outcome.status == "ok"
    ref = CausalExecutionBundleRef.model_validate(
        outcome.state.artifacts_index[ARTIFACT_CAUSAL_EXECUTION_BUNDLE_REF].model_dump(mode="json")
    )
    bundle = load_causal_execution_bundle(_ensure_ir_artifact_store(ctx.store), ref)
    assert bundle.schema_version == "1.1"
    persisted = {entry.task_id: entry for entry in bundle.temporal_results}
    assert persisted["adaptive_high"].adaptive_decisions[0].action_id == "continue"
    assert (
        persisted["adaptive_high"]
        .adaptive_decisions[0]
        .used_observations[0]
        .available_at.isoformat()
        == "2025-01-08T13:00:00+00:00"
    )
    assert persisted["adaptive_delayed"].adaptive_decisions[0].fallback_reason == (
        "observation_expired_before_decision"
    )

    with pytest.raises(
        ValueError, match="synthetic_adaptation_cannot_change_provided_treatment_data"
    ):
        TemporalDTRTask.model_validate(
            {
                "task_id": "observed_adaptive_task",
                "dynamic_treatment_data": {},
                "temporal_sequence": tasks[0].temporal_sequence.model_dump(mode="python"),
            }
        )
    with pytest.raises(
        ValueError, match="synthetic_adaptation_cannot_change_provided_treatment_data"
    ):
        TemporalDTRTask.model_validate(
            {
                "task_id": "raw_steps_observed_adaptive_task",
                "dynamic_treatment_data": {},
                "steps": raw_steps,
            }
        )


def test_temporal_compiler_keeps_unmodelled_strategic_response_blocked(tmp_path) -> None:
    result = TemporalInterventionSequenceCompiler(store=FileSystemCAS(tmp_path)).compile(
        {
            "task_id": "strategic_temporal_task",
            "sequence_id": "ua_wage_support_sequence",
            "dynamic_intervention_id": "dynamic_wage_support",
            "strategic_response_expected": True,
            "transmission_channels": ["labor_channel"],
            "metadata": {
                "dynamic_treatment_evidence": "verified",
                "strategic_response_status": "modelled",
                "source_precedence": "dynamic_treatment_data",
            },
            "steps": [
                {"effective_date": "2022-01", "intervention_id": "wage_support"},
            ],
            "n_units": 24,
        }
    )

    assert result.entry.status == "blocked"
    assert result.dtr_result is None
    assert result.entry.dynamic_treatment_regime_ref is None
    assert "strategic_response_is_not_modelled_in_temporal_scaffold" in result.entry.warnings
    assert result.entry.metadata["strategic_response_status"] == "not_established"
    assert result.entry.metadata["dynamic_treatment_evidence"] == "synthetic_not_observed"
    assert result.entry.metadata["source_precedence"] == "sequence_steps"


def test_temporal_compiler_accepts_direct_dynamic_data_and_method_override(tmp_path) -> None:
    compiler = TemporalInterventionSequenceCompiler(store=FileSystemCAS(tmp_path))
    task = TemporalDTRTask.model_validate(
        {
            "task_id": "temporal_direct_task",
            "dynamic_treatment_data": _direct_dynamic_treatment_data().model_dump(mode="json"),
            "dtr_method": "a_learning",
            "params": {"n_bootstrap": 20},
        }
    )
    assert isinstance(task.dynamic_treatment_data, dict)

    result = compiler.compile(task)

    assert result.dtr_result is not None
    assert result.dtr_result.method == "a_learning"
    assert result.entry.metadata["source_precedence"] == "dynamic_treatment_data"
    assert result.entry.dynamic_treatment_regime_ref is not None


def test_c3_dynamic_treatment_artifact_flows_into_temporal_compiler(tmp_path) -> None:
    compiled = ObservationContractCompilerSuite().compile_all(
        observation_panel=_dynamic_treatment_panel(),
        dynamic_treatment_spec=DynamicTreatmentCompileSpec(
            spec_id="dynamic_treatment_spec",
            outcome_metric_id="outcome_score",
            treatment_metric_id="treatment",
            covariate_metric_ids=["cov_a", "cov_b"],
        ),
    )
    artifact = compiled.artifacts["dynamic_treatment_data"]
    assert isinstance(artifact.contract, dict)
    result = TemporalInterventionSequenceCompiler(store=FileSystemCAS(tmp_path)).compile(
        {
            "task_id": "compiled_dynamic_task",
            "bundle_manifest": artifact.bundle.model_dump(mode="json"),
            "params": {"n_bootstrap": 20},
        }
    )

    assert result.entry.status == "ok"
    assert result.dtr_result is not None
    assert result.entry.dynamic_treatment_regime_ref is not None


def test_run_causal_contract_execution_node_persists_aggregate_and_primary_refs(tmp_path) -> None:
    ctx = _build_ctx(tmp_path, run_id="R_c4b")
    state = ExperimentState(
        run_id="R_c4b",
        artifacts_index={},
        params={
            "bounds_estimation_tasks": [
                {
                    "task_id": "bounds_task",
                    "bounds_input": {
                        "outcome": [0.1, 0.2, 0.8, 0.9],
                        "treatment": [0.0, 0.0, 1.0, 1.0],
                        "instrument": [0.0, 1.0, 0.0, 1.0],
                    },
                    "bundle": {
                        "channels": [
                            {
                                "family": "household_distribution",
                                "bound_strategy": "iv_bounds",
                                "fallback_reason": "synthetic",
                            }
                        ]
                    },
                }
            ],
            "temporal_dtr_tasks": [
                {
                    "task_id": "temporal_task",
                    "sequence_id": "ua_seq",
                    "dynamic_intervention_id": "ua_dyn",
                    "steps": [
                        {"effective_date": "2022-01", "intervention_id": "launch"},
                        {"effective_date": "2022-06", "intervention_id": "expand"},
                        {"effective_date": "2023-01", "intervention_id": "taper"},
                    ],
                    "n_units": 24,
                    "params": {"n_bootstrap": 20},
                }
            ],
        },
    )

    outcome = RunCausalContractExecutionNode().execute(ctx, state)

    assert outcome.status == "ok"
    assert ARTIFACT_CAUSAL_EXECUTION_BUNDLE_REF in outcome.state.artifacts_index
    assert ARTIFACT_BOUNDS_BUNDLE_REF in outcome.state.artifacts_index
    assert ARTIFACT_DYNAMIC_TREATMENT_REGIME_REF not in outcome.state.artifacts_index

    bundle_ref = outcome.state.artifacts_index[ARTIFACT_CAUSAL_EXECUTION_BUNDLE_REF]
    bundle = load_causal_execution_bundle(
        _ensure_ir_artifact_store(ctx.store),
        CausalExecutionBundleRef.model_validate(bundle_ref.model_dump(mode="json")),
    )
    assert bundle.schema_version == "1.0"
    assert len(bundle.bounds_results) == 1
    assert len(bundle.temporal_results) == 1
    assert bundle.bounds_results[0].status == "ok"
    assert bundle.temporal_results[0].status == "blocked"
    assert "synthetic_temporal_scaffold_is_not_observed_assignment_data" in (
        bundle.temporal_results[0].warnings
    )
    assert isinstance(
        outcome.state.artifacts_index[ARTIFACT_CAUSAL_EXECUTION_BUNDLE_REF], ArtifactRef
    )

    next_run = outcome.state.model_copy(
        update={"params": {"temporal_dtr_tasks": [_sequence_only_task()]}}
    )
    current = RunCausalContractExecutionNode().execute(ctx, next_run)
    assert current.status == "ok"
    assert ARTIFACT_BOUNDS_BUNDLE_REF not in current.state.artifacts_index
    assert ARTIFACT_BOUNDS_BUNDLE_REF in outcome.state.artifacts_index
    assert current.state.artifacts_index[ARTIFACT_CAUSAL_EXECUTION_BUNDLE_REF] != bundle_ref


def test_c4b_skips_invalid_population_interval_before_selecting_primary_bounds(
    tmp_path: Path,
) -> None:
    ctx = _build_ctx(tmp_path, run_id="R_c4b_selection")
    bounds_input = {
        "outcome": [0.0, 1.0, 0.5, 0.5, 0.5, 0.5, -20.0],
        "treatment": [1.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        "selected": [1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 0.0],
    }
    valid_task = {
        "task_id": "valid_selection",
        "params": {"y_lower": 0.0, "y_upper": 1.0},
        "bounds_input": bounds_input,
        "bundle": {
            "channels": [
                {
                    "family": "household_distribution",
                    "bound_strategy": "selection_bounds",
                    "fallback_reason": "missing outcomes",
                }
            ]
        },
    }
    invalid_task = {
        **valid_task,
        "task_id": "invalid_selection",
        "bounds_input": {
            **bounds_input,
            "selected": [1.0] * 7,
        },
    }
    state = ExperimentState(
        run_id="R_c4b_selection",
        params={
            "bounds_estimation_tasks": [
                invalid_task,
                {**valid_task, "task_id": "no_support", "params": {}},
                valid_task,
            ]
        },
    )

    node = RunCausalContractExecutionNode()
    outcome = node.execute(ctx, state)

    assert outcome.status == "ok"
    assert outcome.events[0].attrs["successful_runs"] == 1
    assert outcome.events[0].attrs["blocked_runs"] == 2
    store = _ensure_ir_artifact_store(ctx.store)
    aggregate_ref = outcome.state.artifacts_index[ARTIFACT_CAUSAL_EXECUTION_BUNDLE_REF]
    aggregate = load_causal_execution_bundle(
        store, CausalExecutionBundleRef.model_validate(aggregate_ref.model_dump(mode="json"))
    )
    blocked, no_support, valid = aggregate.bounds_results
    assert no_support.task_id == "no_support"
    assert no_support.status == "blocked" and no_support.interval is None
    assert (
        no_support.bounds_bundle_ref is None
        and "missing_outcomes_require_declared_support" in no_support.warnings
    )
    assert blocked.task_id == "invalid_selection"
    assert blocked.status == "blocked"
    assert blocked.interval is None
    assert blocked.bounds_bundle_ref is None
    assert "ValueError: population_bounds_interval_unavailable" in blocked.warnings
    assert valid.task_id == "valid_selection"
    assert valid.status == "ok"
    assert valid.bounds_bundle_ref is not None
    assert valid.interval == pytest.approx((-4.0 / 7.0, 4.0 / 7.0))

    primary_ref = outcome.state.artifacts_index[ARTIFACT_BOUNDS_BUNDLE_REF]
    assert primary_ref.artifact_id.root == valid.bounds_bundle_ref.artifact_id.root
    bundle = load_bounds_bundle(store, valid.bounds_bundle_ref)
    assert (bundle.lower_bound, bundle.upper_bound) == valid.interval

    retry_state = outcome.state.model_copy(
        update={"params": {"bounds_estimation_tasks": [invalid_task]}}
    )
    retry = node.execute(ctx, retry_state)
    assert retry.status == "ok"
    assert ARTIFACT_BOUNDS_BUNDLE_REF not in retry.state.artifacts_index
    assert ARTIFACT_BOUNDS_BUNDLE_REF in outcome.state.artifacts_index


def test_run_causal_contract_execution_task_assertion_is_not_swallowed(tmp_path) -> None:
    ctx = _build_ctx(tmp_path, run_id="R_c4b_assert")
    state = ExperimentState(
        run_id="R_c4b_assert",
        params={"bounds_estimation_tasks": [{"task_id": "bounds_task"}]},
    )

    with patch(
        "polisyos.scientist.nodes.builtins.causal.run_causal_contract_execution.BoundsEstimationTask.model_validate",
        side_effect=AssertionError("task validator invariant"),
    ):
        with pytest.raises(AssertionError, match="task validator invariant"):
            RunCausalContractExecutionNode().execute(ctx, state)


@pytest.mark.parametrize("foreign_profile", [False, True])
def test_temporal_bundle_selected_profile_flows_into_fresh_aggregate(
    tmp_path, monkeypatch, foreign_profile: bool
) -> None:
    import polisyos.scientist.nodes.builtins.causal.run_causal_contract_execution as execution
    from polisyos.ir.analytics.dynamic_regime import (
        ContinuousTimeQuery,
        TemporalQueryMode,
        load_effect_trajectory_bundle,
    )
    from polisyos.ir.model_layer.canon import CanonViolation
    from polisyos.ir.registry.refs import EffectTrajectoryBundleRef

    ctx = _build_ctx(tmp_path, run_id="R_temporal_selected_profile")
    rng = np.random.default_rng(918)
    treatments = rng.integers(0, 2, size=(64, 3))
    covariates = rng.normal(0.0, 0.2, size=(64, 3, 1))
    data = DynamicTreatmentData(
        outcome=2.0 * treatments.sum(axis=1) + covariates[:, 0, 0],
        treatment_sequence=treatments,
        covariate_sequence=covariates,
        time_ids=[0.0, 1.0, 2.0],
        variable_names=["state"],
    )
    query = ContinuousTimeQuery(
        query_mode=TemporalQueryMode.OPTIMAL_POLICY_DISCOVERY,
        outcome_process="state",
        horizon_start=0.0,
        horizon_end=2.0,
        time_scale="days",
        metadata={"preferred_backend": "linear_sde"},
    )
    state = ExperimentState(
        run_id="R_temporal_selected_profile",
        params={
            "temporal_dtr_tasks": [
                {
                    "task_id": "temporal_selected_profile",
                    "dynamic_treatment_data": data.model_dump(mode="json"),
                    "continuous_time_query": query.model_dump(mode="json"),
                    "params": {"n_bootstrap": 20},
                }
            ]
        },
    )
    original_producer = execution.CausalEngine.temporal_causal_effect
    producer_refs = []

    def real_producer_with_profile_control(self, *args, **kwargs):
        trajectory = original_producer(self, *args, **kwargs)
        selected_ref = EffectTrajectoryBundleRef.model_validate(
            trajectory.metadata["effect_bundle_artifact_ref"]
        )
        producer_refs.append(selected_ref)
        if foreign_profile:
            alternate = ctx.store.put_bytes(
                ctx.store.get_bytes(selected_ref),
                PutOptions(kind="benchmark.foreign_temporal_bundle", media_type="application/json"),
                return_selected_profile=True,
            )
            assert str(alternate.artifact_id) == str(selected_ref.artifact_id)
            assert alternate.manifest_profile_sha256 != selected_ref.manifest_profile_sha256
            trajectory.metadata["effect_bundle_artifact_ref"] = selected_ref.model_copy(
                update={"manifest_profile_sha256": alternate.manifest_profile_sha256}
            ).model_dump(mode="json")
        return trajectory

    monkeypatch.setattr(
        execution.CausalEngine, "temporal_causal_effect", real_producer_with_profile_control
    )
    aggregate_writer = execution.persist_causal_execution_bundle
    aggregate_emissions = []

    def record_real_aggregate_write(*args, **kwargs):
        aggregate_emissions.append(True)
        return aggregate_writer(*args, **kwargs)

    monkeypatch.setattr(execution, "persist_causal_execution_bundle", record_real_aggregate_write)
    if foreign_profile:
        with pytest.raises(CanonViolation):
            RunCausalContractExecutionNode().execute(ctx, state)
        assert len(producer_refs) == 1
        assert not aggregate_emissions
        return

    outcome = RunCausalContractExecutionNode().execute(ctx, state)
    assert outcome.status == "ok"
    assert len(producer_refs) == len(aggregate_emissions) == 1
    selected_ref = producer_refs[0]
    served_ref = outcome.state.artifacts_index[ARTIFACT_EFFECT_TRAJECTORY_BUNDLE_REF]
    assert served_ref.model_dump(mode="json") == selected_ref.model_dump(mode="json")
    aggregate_ref = outcome.state.artifacts_index[ARTIFACT_CAUSAL_EXECUTION_BUNDLE_REF]
    fresh_store = FileSystemCAS(tmp_path)
    fresh_bundle = load_causal_execution_bundle(
        _ensure_ir_artifact_store(fresh_store),
        CausalExecutionBundleRef.model_validate(aggregate_ref.model_dump(mode="json")),
    )
    assert fresh_bundle.temporal_results[0].effect_trajectory_bundle_ref == selected_ref
    load_effect_trajectory_bundle(_ensure_ir_artifact_store(fresh_store), selected_ref)
    inputs_by_role = {edge.role: edge for edge in fresh_store.get_manifest(aggregate_ref).inputs}
    for role, ref in (
        ("effect_trajectory_bundle", selected_ref),
        ("dynamic_treatment_regime", fresh_bundle.temporal_results[0].dynamic_treatment_regime_ref),
    ):
        assert ref is not None
        assert str(inputs_by_role[role].artifact_id) == str(ref.artifact_id)
        assert inputs_by_role[role].manifest_profile_sha256 == ref.manifest_profile_sha256

    # A new aggregate replaces its current outputs without erasing the prior edition.
    retry = outcome.state.model_copy(
        update={
            "params": {"temporal_dtr_tasks": [_sequence_only_task()]},
        }
    )
    repeated = RunCausalContractExecutionNode().execute(ctx, retry)
    assert repeated.status == "ok"
    assert repeated.events[0].attrs["blocked_runs"] == 1
    assert ARTIFACT_EFFECT_TRAJECTORY_BUNDLE_REF not in repeated.state.artifacts_index
    assert ARTIFACT_DYNAMIC_TREATMENT_REGIME_REF not in repeated.state.artifacts_index
    assert outcome.state.artifacts_index[ARTIFACT_EFFECT_TRAJECTORY_BUNDLE_REF] == served_ref
    assert retry.artifacts_index == outcome.state.artifacts_index
    assert repeated.state.artifacts_index[ARTIFACT_CAUSAL_EXECUTION_BUNDLE_REF] != aggregate_ref
    assert len(producer_refs) == 1
    load_effect_trajectory_bundle(_ensure_ir_artifact_store(fresh_store), selected_ref)

    from polisyos.ir.observation.causal_execution import persist_causal_execution_bundle

    updated = repeated.state.artifacts_index[ARTIFACT_CAUSAL_EXECUTION_BUNDLE_REF]
    blocked = load_causal_execution_bundle(
        _ensure_ir_artifact_store(fresh_store),
        CausalExecutionBundleRef.model_validate(updated.model_dump(mode="json")),
    )
    (entry,) = blocked.temporal_results
    for invalid_update in (
        {"effect_trajectory_bundle_ref": selected_ref},
        {
            "dynamic_treatment_regime_ref": fresh_bundle.temporal_results[
                0
            ].dynamic_treatment_regime_ref
        },
        {"status": "ok", "value_estimate": 1.0},
    ):
        reissue = blocked.model_copy(
            update={"temporal_results": [entry.model_copy(update=invalid_update)]}
        )
        with pytest.raises(ValueError, match="synthetic_temporal_result_cannot_be_issued"):
            persist_causal_execution_bundle(_ensure_ir_artifact_store(fresh_store), reissue)


def _sequence_only_task() -> dict:
    return {
        "task_id": "temporal_selected_profile",
        "steps": [
            {"effective_date": "2022-01", "intervention_id": "start"},
            {"effective_date": "2022-03", "intervention_id": "expand"},
        ],
        "time_ids": [0.0, 1.0, 2.0],
        "covariate_names": ["state"],
        "n_units": 24,
    }


def test_blocked_synthetic_sequence_cannot_emit_a_continuous_effect(tmp_path) -> None:
    """A time-series query must not make generated assignments into observational input."""
    from polisyos.ir.analytics.dynamic_regime import ContinuousTimeQuery, TemporalQueryMode

    ctx = _build_ctx(tmp_path, run_id="R_sequence_only")
    query = ContinuousTimeQuery(
        query_mode=TemporalQueryMode.OPTIMAL_POLICY_DISCOVERY,
        outcome_process="state",
        horizon_start=0.0,
        horizon_end=2.0,
        time_scale="days",
        metadata={"preferred_backend": "linear_sde"},
    )
    state = ExperimentState(
        run_id="R_sequence_only",
        params={
            "temporal_dtr_tasks": [
                _sequence_only_task() | {"continuous_time_query": query.model_dump(mode="json")}
            ]
        },
    )
    outcome = RunCausalContractExecutionNode().execute(ctx, state)
    assert outcome.status == "ok"
    aggregate = outcome.state.artifacts_index[ARTIFACT_CAUSAL_EXECUTION_BUNDLE_REF]
    fresh = FileSystemCAS(tmp_path)
    bundle = load_causal_execution_bundle(
        _ensure_ir_artifact_store(fresh),
        CausalExecutionBundleRef.model_validate(aggregate.model_dump(mode="json")),
    )
    (entry,) = bundle.temporal_results
    assert entry.status == "blocked"
    assert entry.metadata["dynamic_treatment_evidence"] == "synthetic_not_observed"
    assert entry.effect_trajectory_bundle_ref is None
    assert entry.dynamic_treatment_regime_ref is None
    assert entry.value_estimate is None
    assert "synthetic_temporal_scaffold_cannot_estimate_continuous_effect" in entry.warnings
    assert ARTIFACT_EFFECT_TRAJECTORY_BUNDLE_REF not in outcome.state.artifacts_index
    assert ARTIFACT_DYNAMIC_TREATMENT_REGIME_REF not in outcome.state.artifacts_index
    assert not any(
        edge.role in {"dynamic_treatment_regime", "effect_trajectory_bundle"}
        for edge in fresh.get_manifest(aggregate).inputs
    )
