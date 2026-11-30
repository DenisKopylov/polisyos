"""Verify selected binary sensitivity routing and owner-bound refusal."""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest

from polisyos.core.artifacts import ArtifactRef
from polisyos.foundry.methods.causal import HTEObservationalData, TMLEEstimator
from polisyos.scientist.nodes.builtins.simulate.run_binary_risk_sensitivity import (
    RunBinaryRiskSensitivityNode,
)
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_BINARY_RISK_SENSITIVITY_RESULT_REF,
    ARTIFACT_CAUSAL_METHOD_EVIDENCE_REF,
    ARTIFACT_CAUSAL_METHOD_RESULT_REF,
    ARTIFACT_SENSITIVITY_RESULT_REF,
    INPUT_CAUSAL_BINARY_EVENT_ESTIMAND_REF,
)
from polisyos.scientist.orchestration.engine.state import ExperimentState
from polisyos.scientist.orchestration.workflows.builder import (
    _default_execution_workflow,
    build_registry_with_builtin_nodes,
)
from polisyos.scientist.orchestration.workflows.default import default_workflow_spec


def _ref(kind: str) -> ArtifactRef:
    return ArtifactRef(
        artifact_id="sha256:" + "a" * 64,
        kind=kind,
        media_type="application/json",
        manifest_profile_sha256="sha256:" + "b" * 64,
    )


def test_default_workflow_adds_only_the_selected_diagnostic_leaf() -> None:
    initial = ExperimentState(run_id="binary_opt_in")
    unchanged = _default_execution_workflow(initial)
    assert unchanged.model_dump_json() == default_workflow_spec().model_dump_json()

    initial.inputs[INPUT_CAUSAL_BINARY_EVENT_ESTIMAND_REF] = _ref("ir.estimand_ast")
    selected = _default_execution_workflow(initial)
    assert selected.nodes[:-1] == unchanged.nodes
    leaf = selected.nodes[-1]
    assert leaf.depends_on == ["run_causal_evaluation"]
    registry = build_registry_with_builtin_nodes(include_discovered_nodes=False)
    assert isinstance(registry.get(leaf.node_id), RunBinaryRiskSensitivityNode)
    assert registry.get("scientist.node_run_causal_evaluation@2.0.0").spec.produces
    assert [
        key
        for node in selected.nodes
        for key in registry.get(node.node_id).spec.produces
        if key == ARTIFACT_BINARY_RISK_SENSITIVITY_RESULT_REF
    ] == [ARTIFACT_BINARY_RISK_SENSITIVITY_RESULT_REF]


def test_unowned_refs_do_not_authorize_a_diagnostic() -> None:
    state = ExperimentState(
        run_id="binary_unowned",
        observational_data_ref=_ref("ir.observational_data"),
        inputs={INPUT_CAUSAL_BINARY_EVENT_ESTIMAND_REF: _ref("ir.estimand_ast")},
        artifacts_index={
            ARTIFACT_CAUSAL_METHOD_RESULT_REF: _ref(
                "scientist.method_result.causal.treatment_effects"
            ),
            ARTIFACT_CAUSAL_METHOD_EVIDENCE_REF: _ref("scientist.method_evidence"),
            ARTIFACT_SENSITIVITY_RESULT_REF: _ref("ir.sensitivity_result"),
        },
    )
    outcome = RunBinaryRiskSensitivityNode().execute(
        SimpleNamespace(_engine_invocation=None), state
    )
    assert outcome.status == "skip"
    assert outcome.events[0].code == "binary_risk_sensitivity_not_established"
    assert not outcome.artifacts
    assert ARTIFACT_BINARY_RISK_SENSITIVITY_RESULT_REF not in outcome.state.artifacts_index


def test_bounded_replay_reproduces_legacy_tmle_without_persisting_arm_means() -> None:
    observations = HTEObservationalData(
        treatment=np.repeat([0.0, 1.0], 40),
        outcome=np.concatenate(
            (np.tile([1.0, 0.0, 0.0, 0.0, 0.0], 8), np.tile([1.0, 1.0, 0.0, 0.0, 0.0], 8))
        ),
        covariates=np.zeros((80, 1)),
    )
    params = {
        "propensity_backend": "logistic",
        "outcome_backend": "linear",
        "calibration_mode": "none",
        "outcome_scaling": "raw",
        "crossfit_folds": 2,
        "n_repeats": 1,
        "random_seed": 18,
        "ci_mode": "wald",
        "inference_profile": "regular_iid",
        "coverage_guard": "off",
        "outcome_family": "binary",
        "parallel_folds": False,
    }
    legacy = TMLEEstimator.pure_step(observations, params)
    assert "binary_risk_arms" not in legacy["result"]
    selected_params = legacy["report"].method_params
    replay = TMLEEstimator.replay_selected_binary_risks(observations, params=selected_params)
    assert replay is not None
    replayed, (control_risk, treated_risk) = replay
    assert replayed == legacy
    assert control_risk == pytest.approx(0.27263522825138548)
    assert treated_risk == pytest.approx(0.52105986817799022)
    assert (
        TMLEEstimator.replay_selected_binary_risks(
            observations, params={**selected_params, "outcome_family": "continuous"}
        )
        is None
    )
    assert (
        TMLEEstimator.replay_selected_binary_risks(
            observations, params={**selected_params, "parallel_folds": True}
        )
        is None
    )
