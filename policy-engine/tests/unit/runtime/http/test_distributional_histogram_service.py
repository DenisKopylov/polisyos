from __future__ import annotations

from types import SimpleNamespace

import pytest

from polisyos.core.artifacts import ArtifactRef, FileSystemCAS, PutOptions, SchemaInfo
from polisyos.core.contracts import DistributionalHistogramPreview
from polisyos.runtime.http.services.artifact_inspector import (
    ArtifactInspectorService,
    ArtifactSurfaceAdmissionError,
)
from polisyos.runtime.http.services.distributional_histogram import (
    _DISTRIBUTION_COMPONENT_ID,
    _SIMULATION_COMPONENT_ID,
    _load_selected_summary,
    _select_current_attempts,
)
from polisyos.runtime.http.services.lineage import LineageService
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_SELECTED_BASELINE_INCOME_DISTRIBUTION_REF,
    ARTIFACT_SELECTED_COUNTERFACTUAL_INCOME_DISTRIBUTION_REF,
    ARTIFACT_SIMULATION_RESULT_REF,
)
from polisyos.scientist.orchestration.engine import ExperimentState

_RUN_ID = "histogram-selection-test"
_PROFILE = "sha256:" + "a" * 64


def _ref(digest_char: str, kind: str) -> ArtifactRef:
    return ArtifactRef(
        artifact_id=f"sha256:{digest_char * 64}",
        kind=kind,
        media_type="application/json",
        manifest_profile_sha256=_PROFILE,
    )


def _attempt(
    *,
    alias: str,
    component_id: str,
    workflow_spec_ref: ArtifactRef,
    input_state_ref: ArtifactRef,
    outcome_state_ref: ArtifactRef,
    outcome_ref: ArtifactRef,
    output_refs: list[ArtifactRef],
) -> SimpleNamespace:
    return SimpleNamespace(
        basis=SimpleNamespace(
            node_alias=alias,
            workflow_spec_ref=workflow_spec_ref,
            component_id=component_id,
            input_state_ref=input_state_ref,
        ),
        outcome=SimpleNamespace(
            status="ok",
            outcome_state_ref=outcome_state_ref,
            output_refs=output_refs,
        ),
        outcome_ref=outcome_ref,
    )


def _valid_selection_owner() -> tuple[SimpleNamespace, ArtifactRef, ArtifactRef, ArtifactRef]:
    workflow_spec_ref = _ref("1", "scientist.workflow_spec")
    simulation_ref = _ref("2", "foundry.simulation_result")
    baseline_ref = _ref("3", "ir.discrete_distribution_summary")
    counterfactual_ref = _ref("4", "ir.discrete_distribution_summary")
    simulator_input_ref = _ref("5", "scientist.experiment_state")
    simulator_state_ref = _ref("6", "scientist.experiment_state")
    analysis_input_ref = _ref("7", "scientist.experiment_state")
    analysis_state_ref = _ref("8", "scientist.experiment_state")
    simulation_outcome_ref = _ref("9", "core.run_invocation_attempt")
    analysis_outcome_ref = _ref("b", "core.run_invocation_attempt")
    simulator = _attempt(
        alias="simulate",
        component_id=_SIMULATION_COMPONENT_ID,
        workflow_spec_ref=workflow_spec_ref,
        input_state_ref=simulator_input_ref,
        outcome_state_ref=simulator_state_ref,
        outcome_ref=simulation_outcome_ref,
        output_refs=[simulation_ref],
    )
    analyzer = _attempt(
        alias="analyze",
        component_id=_DISTRIBUTION_COMPONENT_ID,
        workflow_spec_ref=workflow_spec_ref,
        input_state_ref=analysis_input_ref,
        outcome_state_ref=analysis_state_ref,
        outcome_ref=analysis_outcome_ref,
        output_refs=[baseline_ref, counterfactual_ref],
    )
    states = {
        str(simulator_input_ref.artifact_id): ExperimentState(run_id=_RUN_ID),
        str(simulator_state_ref.artifact_id): ExperimentState(
            run_id=_RUN_ID,
            artifacts_index={ARTIFACT_SIMULATION_RESULT_REF: simulation_ref},
        ),
        str(analysis_input_ref.artifact_id): ExperimentState(
            run_id=_RUN_ID,
            artifacts_index={ARTIFACT_SIMULATION_RESULT_REF: simulation_ref},
        ),
        str(analysis_state_ref.artifact_id): ExperimentState(
            run_id=_RUN_ID,
            artifacts_index={
                ARTIFACT_SELECTED_BASELINE_INCOME_DISTRIBUTION_REF: baseline_ref,
                ARTIFACT_SELECTED_COUNTERFACTUAL_INCOME_DISTRIBUTION_REF: counterfactual_ref,
            },
        ),
    }

    class Reader:
        def load(self, model: type[object], ref: ArtifactRef) -> object:
            assert model is ExperimentState
            return states[str(ref.artifact_id)]

    owner = SimpleNamespace(
        terminal=SimpleNamespace(run_id=_RUN_ID),
        workflow_spec_ref=workflow_spec_ref,
        workflow_spec=SimpleNamespace(
            nodes=[
                SimpleNamespace(alias="simulate", node_id=_SIMULATION_COMPONENT_ID),
                SimpleNamespace(alias="analyze", node_id=_DISTRIBUTION_COMPONENT_ID),
            ]
        ),
        workflow_report=SimpleNamespace(
            nodes=[
                SimpleNamespace(
                    alias="simulate",
                    node_id=_SIMULATION_COMPONENT_ID,
                    status="ok",
                    artifacts=[simulation_ref],
                ),
                SimpleNamespace(
                    alias="analyze",
                    node_id=_DISTRIBUTION_COMPONENT_ID,
                    status="ok",
                    artifacts=[baseline_ref, counterfactual_ref],
                ),
            ]
        ),
        final_state=ExperimentState(
            run_id=_RUN_ID,
            artifacts_index={
                ARTIFACT_SIMULATION_RESULT_REF: simulation_ref,
                ARTIFACT_SELECTED_BASELINE_INCOME_DISTRIBUTION_REF: baseline_ref,
                ARTIFACT_SELECTED_COUNTERFACTUAL_INCOME_DISTRIBUTION_REF: counterfactual_ref,
            },
        ),
        attempts=[simulator, analyzer],
        model_reader=Reader(),
    )
    return owner, simulation_ref, baseline_ref, counterfactual_ref


def test_latest_attempt_must_match_terminal_simulation_selection() -> None:
    owner, _, baseline_ref, _ = _valid_selection_owner()

    selected = _select_current_attempts(owner, selected_leaf_ref=baseline_ref)

    assert isinstance(selected, tuple)
    assert selected[1].kind == "foundry.simulation_result"

    owner.final_state.artifacts_index[ARTIFACT_SIMULATION_RESULT_REF] = _ref(
        "c", "foundry.simulation_result"
    )
    stale = _select_current_attempts(owner, selected_leaf_ref=baseline_ref)

    assert isinstance(stale, DistributionalHistogramPreview)
    assert stale.measurement_status == "invalid_source"
    assert stale.reason_code == "simulation_invocation_not_selected"
    assert stale.bins == []


def test_missing_selected_run_with_no_authority_signal_never_returns_raw_preview(
    tmp_path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    ref = store.put_json(
        {"schema_version": "1.0", "metadata": {"scope": "overall"}, "sample_size": 1},
        PutOptions(
            kind="ir.discrete_distribution_summary",
            media_type="application/json",
            schema=SchemaInfo(name="ir.discrete_distribution_summary", version="1.0"),
        ),
        return_selected_profile=True,
    )
    projection = DistributionalHistogramPreview(
        measurement_status="not_measured",
        reason_code="selected_run_unavailable",
    )
    service = ArtifactInspectorService(store=store, lineage_service=LineageService(store=store))

    with pytest.raises(ArtifactSurfaceAdmissionError) as raised:
        service.get_content_preview(
            ref.artifact_id,
            manifest=store.get_manifest(ref),
            distributional_histogram_projection=projection,
        )

    assert raised.value.decision.reason == "authority_surface_signal_missing"


def test_selected_distribution_summary_rejects_boolean_count(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    ref = store.put_json(
        {
            "schema_version": "1.0",
            "outcome_name": "income",
            "sample_size": 1,
            "total_weight": 1,
            "weighting_mode": "uniform",
            "mean_value": 1,
            "min_value": 0,
            "max_value": 1,
            "bins": [
                {
                    "index": 0,
                    "lower_edge": 0,
                    "upper_edge": 1,
                    "midpoint": 1,
                    "probability": 1,
                    "sample_count": True,
                }
            ],
            "metadata": {},
        },
        PutOptions(
            kind="ir.discrete_distribution_summary",
            media_type="application/json",
            schema=SchemaInfo(name="ir.discrete_distribution_summary", version="1.0"),
        ),
        return_selected_profile=True,
    )

    with pytest.raises(ValueError):
        _load_selected_summary(store, ref)
