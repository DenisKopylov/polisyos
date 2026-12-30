"""Exercise the sample contrast check shared by AIPW and the positivity screen."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from polisyos.core.artifacts import FileSystemCAS, ensure_ir_artifact_store
from polisyos.foundry.methods.catalog.causal.causal_engine import CausalEngine
from polisyos.foundry.methods.catalog.causal.diagnostics import PositivityDiagnostic
from polisyos.foundry.methods.catalog.causal.estimand_compiler import ExecutorGraph, ExecutorNode
from polisyos.foundry.methods.catalog.causal.treatment_effects import AIPWEstimator
from polisyos.foundry.methods.selection.registry import registry_scope
from polisyos.ir.analytics.causal import (
    EstimationStatus,
    build_data_readiness_report,
    load_causal_effect_report,
    persist_causal_effect_report,
)

_FIT_PARAMS = {
    "n_repeats": 1,
    "crossfit_folds": 3,
    "parallel_folds": False,
    "propensity_backend": "logistic",
    "outcome_backend": "compat_linear",
    "calibration_mode": "none",
    "coverage_guard": "off",
    "ci_mode": "wald",
    "weak_overlap_mode": "diagnostic_only",
}
_GAP = "missing_observed_contrast"
_GAP_REASON = "missing_observed_treatment_contrast"


def _paired_worlds() -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    rare = np.arange(144) >= 132
    baseline = np.tile([-2.0, -1.0, 1.0, 2.0], 36)
    x = np.column_stack((baseline, rare.astype(float)))
    treatment = np.tile([0.0] * 4 + [1.0] * 4, 18)
    treatment[rare] = 1.0
    control = 0.7 * baseline
    alternative_control = control + 4.0 * rare
    treated = control + 1.0
    return x, treatment, control, alternative_control, treated


def test_one_sided_rare_group_blocks_observationally_equivalent_worlds(tmp_path: Path) -> None:
    x, treatment, control, alternative_control, treated = _paired_worlds()
    observed = np.where(treatment == 1.0, treated, control)
    alternative_observed = np.where(treatment == 1.0, treated, alternative_control)
    np.testing.assert_array_equal(observed, alternative_observed)
    assert np.mean(treated - control) != np.mean(treated - alternative_control)
    assert 0.45 < treatment.mean() < 0.55
    state = {"X": x, "treatment": treatment, "outcome": observed}
    output = AIPWEstimator.pure_step(state, _FIT_PARAMS)
    result, report = output["result"], output["report"]
    independent = PositivityDiagnostic.pure_step(state, {"min_threshold": 0.02})["result"]
    readiness = build_data_readiness_report(positivity=independent)

    assert result["nuisance_diagnostics"]["support_status"] == "supported"
    assert result["support_status"] == _GAP
    assert independent["support_status"] == _GAP
    assert result["observed_treatment_support"] == independent["observed_treatment_support"]
    coverage = result["observed_treatment_support"]
    assert coverage["resolution"] == "observed_binary_margins"
    assert coverage["strata"][-1] == {
        "columns": [1],
        "level": [1.0],
        "n_treated": 12,
        "n_control": 0,
    }
    assert result["status"] == "blocked"
    assert result["ate"] is None
    assert report.status is EstimationStatus.ASSUMPTION_FAILED
    assert report.confidence_interval is None
    assert readiness.decision == "block"
    assert _GAP_REASON in readiness.blocking_reasons

    writer = ensure_ir_artifact_store(FileSystemCAS(tmp_path))
    ref = persist_causal_effect_report(writer, report, return_selected_profile=True)
    reopened = load_causal_effect_report(ensure_ir_artifact_store(FileSystemCAS(tmp_path)), ref)

    assert reopened.metadata["observed_treatment_support"] == result["observed_treatment_support"]
    assert reopened.metadata["gate_eligible"] is False
    assert reopened.status is EstimationStatus.ASSUMPTION_FAILED
    assert _GAP_REASON in reopened.status_reason

    # A result from an old projector with only raw propensity support cannot
    # turn the same current input into a point estimate on readback.
    old_output = {
        "ate": 1.0,
        "standard_error": 0.10,
        "ci_lower": 0.80,
        "ci_upper": 1.20,
        "interval_method": "wald_eif",
        "confidence_level": 0.95,
        "status": "candidate",
        "support_status": "supported",
    }
    replay = AIPWEstimator.report_from_result(data=state, params=_FIT_PARAMS, result=old_output)
    assert replay.status == reopened.status
    assert replay.metadata["observed_treatment_support"] == coverage
    assert replay.point_estimate is None


def test_restoring_controls_or_selecting_a_new_population_recomputes_support() -> None:
    x, treatment, control, _, treated = _paired_worlds()
    common = x[:, 1] == 0.0
    # Preserve the rows, then observe new outcomes under control in the rare group.
    restored_assignment = np.tile([0.0] * 4 + [1.0] * 4, 18)
    for rows, assignment, expected_resolution in (
        (np.ones(len(x), dtype=bool), restored_assignment, "observed_binary_margins"),
        (common, treatment, "sample"),
    ):
        outcome = np.where(assignment == 1.0, treated, control)
        state = {"X": x[rows], "treatment": assignment[rows], "outcome": outcome[rows]}
        output = AIPWEstimator.pure_step(state, _FIT_PARAMS)
        independent = PositivityDiagnostic.pure_step(state, {})["result"]
        result, report = output["result"], output["report"]

        assert result["support_status"] == independent["support_status"] == "supported"
        assert result["observed_treatment_support"] == independent["observed_treatment_support"]
        assert result["observed_treatment_support"]["resolution"] == expected_resolution
        assert result["n_obs"] == int(rows.sum())
        assert result["ate"] == pytest.approx(1.0, abs=0.02)
        assert result["gate_eligible"] is report.metadata["gate_eligible"] is False


def _joint_cells() -> dict[str, np.ndarray]:
    x = np.repeat(np.asarray([[0, 0], [0, 1], [1, 0], [1, 1]]), 32, axis=0)
    treatment = np.tile([0.0, 1.0], 64)
    treatment[-32:] = 1.0
    return {"X": x, "treatment": treatment, "outcome": x[:, 0] + treatment}


def test_declared_joint_cells_uncover_a_gap_missed_by_margins() -> None:
    state = _joint_cells()
    marginal = PositivityDiagnostic.pure_step(state, {})["result"]
    marginal_fit = AIPWEstimator.pure_step(state, _FIT_PARAMS)["result"]
    params = {**_FIT_PARAMS, "support_strata_columns": [0, 1]}
    joint = PositivityDiagnostic.pure_step(state, params)["result"]
    output = AIPWEstimator.pure_step(state, params)
    estimator = output["result"]

    assert marginal["passes_positivity"] is True
    assert marginal_fit["status"] == "candidate"
    assert marginal_fit["ate"] is not None
    assert (
        marginal_fit["nuisance_diagnostics"]["fit_identity"]
        == estimator["nuisance_diagnostics"]["fit_identity"]
    )
    assert joint["passes_positivity"] is False
    assert joint["raw_propensity_support_status"] == "supported"
    assert joint["support_status"] == estimator["support_status"] == _GAP
    assert joint["observed_treatment_support"]["resolution"] == "declared_joint"
    assert joint["observed_treatment_support"] == estimator["observed_treatment_support"]
    assert output["report"].method_params["support_strata_columns"] == [0, 1]
    readiness = build_data_readiness_report(positivity=joint)
    assert readiness.positivity is not None
    assert _GAP_REASON in readiness.blocking_reasons

    spoofed = {
        **joint,
        "support_status": "supported",
        "support_status_basis": "raw_unclipped_propensity",
        "passes_positivity": True,
        "point_estimate_allowed": True,
    }
    poisoned = build_data_readiness_report(positivity=spoofed)
    assert poisoned.decision == "block"
    assert "positivity_observed_counts_invalid" in poisoned.blocking_reasons


@pytest.mark.parametrize(
    ("checker_params", "conflicting"),
    (
        ({}, False),
        ({"support_strata_columns": (0, 1)}, False),
        ({"support_strata_columns": [0]}, True),
    ),
)
def test_execution_graph_binds_positivity_to_the_aipw_comparison(
    checker_params: dict[str, list[int] | tuple[int, ...]],
    conflicting: bool,
) -> None:
    original_checker_params = dict(checker_params)
    diagnostic = ExecutorNode(
        node_id="positivity",
        method_fqn="causal.diagnostics.positivity_check",
        method_version="1.0.0",
        params=checker_params,
        depends_on=(),
        reads_slots=(),
        writes_slots=(),
    )
    estimator = ExecutorNode(
        node_id="aipw",
        method_fqn="causal.treatment_effects.aipw",
        method_version="1.0.0",
        params={**_FIT_PARAMS, "support_strata_columns": [0, 1]},
        depends_on=("positivity",),
        reads_slots=(),
        writes_slots=(),
    )
    graph = ExecutorGraph(
        nodes=(diagnostic, estimator),
        edges=(("positivity", "aipw"),),
        nuisance_schedule=(),
    )
    with registry_scope() as registry:
        registry.register(PositivityDiagnostic)
        registry.register(AIPWEstimator)
        report, outputs = CausalEngine(registry=registry).estimate(graph, _joint_cells())

    assert report.point_estimate is None
    if conflicting:
        assert "positivity_comparison_resolution_conflicts_with_aipw" in report.status_reason
        assert "aipw" not in outputs
    else:
        result = outputs["positivity"]["result"]
        assert result["support_status"] == _GAP
        assert result["observed_treatment_support"] == report.metadata["observed_treatment_support"]
        assert diagnostic.params == original_checker_params


@pytest.mark.parametrize("columns", ([], [0, 0], [False], ["0"], [-1], [2]))
def test_invalid_comparison_scope_cannot_fall_back_to_the_pooled_sample(columns: list) -> None:
    x, treatment, control, _, treated = _paired_worlds()
    state = {"X": x, "treatment": treatment, "outcome": np.where(treatment == 1, treated, control)}
    params = {**_FIT_PARAMS, "support_strata_columns": columns}
    for method in (AIPWEstimator, PositivityDiagnostic):
        with pytest.raises(ValueError, match="support_strata_columns_must_name_distinct"):
            method.pure_step(state, params)
