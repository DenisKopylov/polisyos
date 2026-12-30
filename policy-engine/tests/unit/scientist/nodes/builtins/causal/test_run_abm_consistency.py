"""Gap-coverage tests for RunABMConsistencyCheckNode."""

from __future__ import annotations

from unittest.mock import patch

import numpy as np
import pytest

from polisyos.core.artifacts import ArtifactRef, ensure_ir_artifact_store
from polisyos.foundry.methods.catalog.causal.did import StandardDifferenceInDifferences
from polisyos.ir.analytics.abm_bridge import AlignmentStatus, load_abm_alignment_report
from polisyos.ir.analytics.causal import (
    CausalMethod,
    EstimationStatus,
    persist_causal_effect_report,
)
from polisyos.scientist.nodes.builtins import errors as node_errors
from polisyos.scientist.nodes.builtins.causal.run_abm_consistency import (
    RunABMConsistencyCheckNode,
)
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_ABM_ALIGNMENT_REPORT_REF,
    ARTIFACT_CAUSAL_REPORT_REF,
)
from polisyos.scientist.orchestration.engine.state_branching import (
    branch_state as real_branch_state,
)


def test_skip_when_no_mappings(execution_context, minimal_state):
    """No abm_macro_micro_mappings -> skip."""
    state = minimal_state.model_copy(update={"params": {}})
    outcome = RunABMConsistencyCheckNode().execute(execution_context, state)
    assert outcome.status == "skip"
    assert any("No params.abm_macro_micro_mappings" in e.message for e in outcome.events)


def test_fail_when_mappings_invalid(execution_context, minimal_state):
    """abm_macro_micro_mappings is not a list -> fail."""
    state = minimal_state.model_copy(
        update={
            "params": {
                "abm_macro_micro_mappings": "not_a_list",
            },
        },
    )
    outcome = RunABMConsistencyCheckNode().execute(execution_context, state)
    assert outcome.status == "fail"
    assert outcome.error is not None
    assert outcome.error.code == node_errors.ERROR_INVALID_STATE


def test_already_has_alignment_report_returns_ok(
    execution_context, minimal_state, artifact_ref_factory
):
    """If alignment report already in artifacts_index, short-circuit ok."""
    ref = artifact_ref_factory(kind="ir.abm_alignment_report")
    state = minimal_state.model_copy(deep=True)
    state.artifacts_index[ARTIFACT_ABM_ALIGNMENT_REPORT_REF] = ref
    outcome = RunABMConsistencyCheckNode().execute(execution_context, state)
    assert outcome.status == "ok"


def test_abm_mapping_assertion_is_not_swallowed(
    execution_context, minimal_state, monkeypatch: pytest.MonkeyPatch
):
    state = minimal_state.model_copy(
        update={"params": {"abm_macro_micro_mappings": [{"macro_variable": "gdp"}]}}
    )

    def _boom(*args, **kwargs):
        del args, kwargs
        raise AssertionError("abm-mapping-broken")

    monkeypatch.setattr(
        "polisyos.scientist.nodes.builtins.causal.run_abm_consistency.MacroMicroMapping.model_validate",
        _boom,
    )

    with pytest.raises(AssertionError, match="abm-mapping-broken"):
        RunABMConsistencyCheckNode().execute(execution_context, state)


def test_run_abm_consistency_uses_branch_state_for_declared_outputs(
    execution_context, minimal_state
):
    state = minimal_state.model_copy(deep=True)
    state.params.update(
        {
            "abm_macro_micro_mappings": [
                {
                    "macro_variable": "gdp",
                    "abm_aggregation": "gdp",
                    "aggregation_function": "mean",
                    "agent_property": "firm_output",
                    "tolerance_method": "adaptive",
                }
            ],
            "abm_run_stats": {"gdp": {"effects": [1.0, 1.1, 0.9]}},
            "scm_effects": {"gdp": 1.0},
            "nested": {"baseline": True},
        }
    )
    observed: dict[str, tuple[str, ...]] = {}

    def _spy_branch(base_state, *, write_paths=()):
        observed["write_paths"] = tuple(write_paths)
        return real_branch_state(base_state, write_paths=write_paths)

    with patch(
        "polisyos.scientist.nodes.builtins.causal.run_abm_consistency.branch_state",
        _spy_branch,
    ):
        outcome = RunABMConsistencyCheckNode().execute(execution_context, state)

    assert outcome.status == "ok"
    assert observed["write_paths"] == (
        "artifacts_index.abm_alignment_report_ref",
        "artifacts_index.finite_state_abstraction_map_ref",
        "artifacts_index.abstraction_certificate_ref",
        "params.abm_alignment_overall_consistent",
        "params.abm_alignment_warnings",
        "params.abstraction_preservation_type",
    )
    assert state.params["nested"] == {"baseline": True}
    assert ARTIFACT_ABM_ALIGNMENT_REPORT_REF not in state.artifacts_index
    assert ARTIFACT_ABM_ALIGNMENT_REPORT_REF in outcome.state.artifacts_index


@pytest.mark.parametrize(
    ("report_kind", "explicit_scm", "expected_scm"),
    [
        ("signed", False, -2.0),
        ("kernel", False, None),
        ("failed", False, None),
        ("kernel", True, -2.0),
    ],
)
def test_abm_alignment_consumes_only_signed_successful_report_fallback(
    execution_context,
    minimal_state,
    report_kind: str,
    explicit_scm: bool,
    expected_scm: float | None,
) -> None:
    outcome_panel = np.tile(np.arange(10, dtype=float), (8, 1))
    outcome_panel[:3, 5:] -= 2.0
    signed = StandardDifferenceInDifferences.pure_step(
        {
            "outcome": outcome_panel,
            "treatment": np.array([1, 1, 1, 0, 0, 0, 0, 0]),
            "time_treatment": 5,
        },
        {},
    )["report"]
    assert signed.status is EstimationStatus.SUCCESS
    assert signed.point_estimate == pytest.approx(-2.0)

    report = signed
    if report_kind == "kernel":
        report = signed.model_copy(
            update={
                "method": CausalMethod.KERNEL_TRANSPORT,
                "estimand": "kernel_distributional_effect",
                "point_estimate": 2.0,
                "confidence_interval": (1.0, 3.0),
            }
        )
    elif report_kind == "failed":
        report = signed.model_copy(update={"status": EstimationStatus.ASSUMPTION_FAILED})

    store = ensure_ir_artifact_store(execution_context.store)
    report_ref = persist_causal_effect_report(store, report, return_selected_profile=True)
    state = minimal_state.model_copy(deep=True)
    state.artifacts_index[ARTIFACT_CAUSAL_REPORT_REF] = ArtifactRef.model_validate(
        report_ref.model_dump(mode="json")
    )
    state.params.update(
        {
            "abm_macro_micro_mappings": [
                {
                    "macro_variable": "gdp",
                    "abm_aggregation": "gdp",
                    "aggregation_function": "mean",
                    "agent_property": "firm_output",
                    "tolerance_method": "fixed",
                    "tolerance": 0.2,
                }
            ],
            "abm_run_stats": {"gdp": {"effects": [-2.0, -2.0, -2.0]}},
        }
    )
    if explicit_scm:
        state.params["scm_effects"] = {"gdp": expected_scm}
    elif report_kind == "kernel":
        # These runs would falsely agree with the unsigned distance.
        state.params["abm_run_stats"] = {"gdp": {"effects": [2.0, 2.0, 2.0]}}

    outcome = RunABMConsistencyCheckNode().execute(execution_context, state)

    assert outcome.status == "ok"
    alignment_ref = outcome.state.artifacts_index[ARTIFACT_ABM_ALIGNMENT_REPORT_REF]
    alignment = load_abm_alignment_report(store, alignment_ref)
    result = alignment.alignment_results["gdp"]
    if expected_scm is None:
        assert result.scm_effect is None
        assert result.status is AlignmentStatus.INCONSISTENT
        assert "gdp: missing_scm_effect" in alignment.warnings
    else:
        assert result.scm_effect == pytest.approx(expected_scm)
        assert result.status is AlignmentStatus.CONSISTENT
