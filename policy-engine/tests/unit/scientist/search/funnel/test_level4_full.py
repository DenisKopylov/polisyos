from __future__ import annotations

import json
from decimal import Decimal
from types import SimpleNamespace

import pytest

import polisyos.scientist.methods.search.objective as objective_module
from polisyos.core.artifacts import ArtifactRef
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.scientist.methods.search.funnel.level4_full import Level4FullFidelity
from polisyos.scientist.methods.search.objective import ObjectiveScoreStatus


class _StubWorkflowEngine:
    def run(self, initial_state: dict[str, object]) -> dict[str, object]:
        del initial_state
        return {
            "simulation_results": {
                "gdp_change": 1.5,
                "gov_balance": -0.2,
                "ate": 1.1,
                "bootstrap": {"ci_width": 0.3},
            },
            "feedback": {"verdict": "APPROVE"},
        }

    def step(self, state: dict[str, object]) -> tuple[dict[str, object], bool]:
        return state, True

    @property
    def current_phase(self) -> str:
        return "done"

    @property
    def current_node(self) -> str | None:
        return "stub"

    def reset(self) -> None:
        return None


def test_level4_full_emits_full_fidelity_stage_result() -> None:
    stage = Level4FullFidelity(workflow_engine=_StubWorkflowEngine())

    result = stage.evaluate({"candidate_id": "c1"}, {})

    assert result.stage_name == "funnel_L4_full"
    assert result.fidelity_level == 4
    assert result.is_promising is False
    assert result.score_status is ObjectiveScoreStatus.NOT_ESTABLISHED
    assert result.objective_value is None
    assert result.uncertainty_envelope.uncertainties
    assert result.compute_cost_usd is not None
    assert result.compute_cost_origin == "estimated"


def test_level4_ranks_from_selected_period_metric_without_aggregating_default_scalar(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    projection_ref = ArtifactRef(
        artifact_id=f"sha256:{'5' * 64}",
        kind="scientist.search.candidate_period_deficit_projection",
        media_type="application/json",
        manifest_profile_sha256=f"sha256:{'6' * 64}",
    )
    direct_ref = ArtifactRef(
        artifact_id=f"sha256:{'7' * 64}",
        kind="test.direct_catalog_projection",
        media_type="application/json",
        manifest_profile_sha256=f"sha256:{'8' * 64}",
    )
    monkeypatch.setattr(
        objective_module,
        "_read_candidate_period_deficit_projection",
        lambda owner, ref: (
            SimpleNamespace(
                direct_catalog_projection_ref=direct_ref,
                deficit_amount=Decimal("21"),
            )
            if owner is store and ref == projection_ref
            else pytest.fail("unexpected projection owner or reference")
        ),
    )
    stage = Level4FullFidelity(workflow_engine=_StubWorkflowEngine())

    result = stage.evaluate(
        {"candidate_id": "c1"},
        {"store": store, "selected_period_deficit_projection_ref": projection_ref},
    )

    assert result.is_promising is True
    assert result.score_status is ObjectiveScoreStatus.AVAILABLE
    assert result.objective_value == 21.0
    assert result.score_admission is not None
    assert result.score_admission.predicate_status == "recomputed"
    assert result.score_assessment is not None
    assert objective_module.score_assessment_matches_source(
        result.score_assessment,
        result.simulation_results,
        owner_context=store,
    )
    assert json.loads(result.score_assessment.rule_spec or "{}")["kind"] == (
        "selected_period_deficit_projection"
    )
    assert result.feedback["objective_score_status"] == "available"
    assert result.feedback["default_policy_objective_score_status"] == "not_established"
    assert result.feedback["default_policy_objective_limitations"] == [
        "search_objective_fiscal_period_flow_not_established"
    ]
    period_score = result.feedback["selected_period_deficit_projection_score"]
    assert period_score["authority_purpose"] == "candidate_search_scoring_only"
    assert period_score["status"] == "available"
    assert period_score["value"] == 21.0
