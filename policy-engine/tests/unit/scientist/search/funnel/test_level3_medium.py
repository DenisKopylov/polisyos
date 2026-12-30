"""Tests for Level 3 Medium Fidelity (A.5)."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import polisyos.scientist.methods.search.objective as objective_module
from polisyos.core.artifacts import ArtifactRef
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.scientist.methods.search.funnel.level3_medium import (
    _FORBIDDEN_PRUNING_METRICS,
    Level3MediumFidelity,
)
from polisyos.scientist.methods.search.objective import ObjectiveScoreStatus


def _make_candidate():
    return {
        "semantic": {
            "interventions": [
                {"type": "tax_reform", "parameters": {"rate": 0.2}},
            ],
            "objectives": [{"name": "gdp_growth"}],
        },
    }


def _make_mock_engine(result=None):
    engine = MagicMock()
    if result is None:
        result = {
            "simulation_results": {
                "gdp_change": 0.03,
                "gov_balance": -0.01,
                "metric_units": {
                    "gdp_change": "fixture-unit",
                    "gov_balance": "fixture-unit",
                },
            },
            "feedback": {"verdict": "APPROVE"},
        }
    engine.run.return_value = result
    return engine


def _configured_stage(engine, **kwargs):
    return Level3MediumFidelity(
        workflow_engine=engine,
        expected_objective_unit="fixture-unit",
        **kwargs,
    )


class TestLevel3MediumFidelity:
    def test_stage_metadata(self):
        engine = _make_mock_engine()
        stage = _configured_stage(engine)
        assert stage.stage_name == "funnel_L3_medium"
        assert stage.fidelity_level == 3
        assert stage.estimated_cost_usd > 0

    def test_approval_without_period_flow_defers_candidate(self):
        engine = _make_mock_engine()
        stage = _configured_stage(engine)
        result = stage.evaluate(_make_candidate(), {})

        assert result.is_promising is False
        assert result.score_status is ObjectiveScoreStatus.NOT_ESTABLISHED
        assert result.terminal_action == "defer"
        assert result.fidelity_level == 3
        assert result.simulation_results["gdp_change"] == 0.03

    def test_reduced_config_injected(self):
        engine = _make_mock_engine()
        stage = Level3MediumFidelity(
            workflow_engine=engine,
            subsample_fraction=0.15,
            bootstrap_draws=30,
            estimator_tier="matching",
            expected_objective_unit="fixture-unit",
        )
        stage.evaluate(_make_candidate(), {})

        # Inspect what was passed to engine.run().
        call_args = engine.run.call_args[0][0]
        assert call_args["data_config"]["subsample_fraction"] == 0.15
        assert call_args["data_config"]["stratified"] is True
        assert call_args["estimation_config"]["estimator"] == "matching"
        assert call_args["estimation_config"]["n_bootstrap"] == 30
        assert call_args["model_config"]["scm_complexity"] == "reduced"

    def test_cardinal_rule_disclaimer(self):
        engine = _make_mock_engine()
        stage = _configured_stage(engine)
        result = stage.evaluate(_make_candidate(), {})

        assert result.feedback["level3_disclaimer"] == "routing_signal_only"
        assert result.feedback["forbidden_for_pruning"] == _FORBIDDEN_PRUNING_METRICS

    def test_fidelity_config_in_feedback(self):
        engine = _make_mock_engine()
        stage = Level3MediumFidelity(
            workflow_engine=engine,
            subsample_fraction=0.3,
            bootstrap_draws=40,
            expected_objective_unit="fixture-unit",
        )
        result = stage.evaluate(_make_candidate(), {})

        fidelity_cfg = result.feedback["fidelity_config"]
        assert fidelity_cfg["subsample_fraction"] == 0.3
        assert fidelity_cfg["bootstrap_draws"] == 40

    def test_workflow_failure_produces_reject(self):
        engine = MagicMock()
        engine.run.side_effect = RuntimeError("engine crash")

        stage = _configured_stage(engine)
        result = stage.evaluate(_make_candidate(), {})

        assert result.is_promising is False
        assert result.objective_value is None
        assert result.score_status is ObjectiveScoreStatus.UNAVAILABLE
        assert any(fc.failure_type == "workflow_error" for fc in result.failure_cards)

    def test_default_scalar_does_not_score_stock_aliases_without_selected_period_flow(self):
        """A balance stock and a unit label cannot fill the selected period-flow basis."""
        engine = _make_mock_engine(
            {
                "simulation_results": {
                    "gdp_change": 0.05,
                    "gov_balance": -0.02,
                    "metric_units": {
                        "gdp_change": "fixture-unit",
                        "gov_balance": "fixture-unit",
                    },
                },
                "feedback": {"verdict": "APPROVE"},
            }
        )
        stage = _configured_stage(engine)
        result = stage.evaluate(_make_candidate(), {})

        assert result.score_status is ObjectiveScoreStatus.NOT_ESTABLISHED
        assert result.objective_value is None
        assert result.is_promising is False

    def test_raw_budget_deficit_alias_and_approval_marker_do_not_establish_period_source(self):
        engine = _make_mock_engine(
            {
                "simulation_results": {
                    "gdp_change": 0.05,
                    "budget_deficit": 0.02,
                    "budget_deficit_objective_usable": True,
                    "metric_units": {
                        "gdp_change": "fixture-unit",
                        "budget_deficit": "fixture-unit",
                    },
                },
                "feedback": {"verdict": "APPROVE"},
            }
        )
        result = _configured_stage(engine).evaluate(_make_candidate(), {})

        assert result.score_status is ObjectiveScoreStatus.INVALID
        assert result.objective_value is None
        assert result.is_promising is False

    @pytest.mark.parametrize(
        ("simulation_results", "expected_score", "expected_status"),
        [
            pytest.param(
                {
                    "gdp_change": 0.05,
                    "metric_units": {"gdp_change": "fixture-unit"},
                },
                None,
                "unavailable",
                id="marker-absent",
            ),
            pytest.param(
                {
                    "gdp_change": 0.05,
                    "budget_deficit_objective_usable": True,
                    "metric_units": {"gdp_change": "fixture-unit"},
                },
                None,
                "invalid",
                id="incomplete-available-marker",
            ),
            pytest.param(
                {
                    "gdp_change": 0.05,
                    "budget_deficit": 0.02,
                    "metric_units": {
                        "gdp_change": "fixture-unit",
                        "budget_deficit": "fixture-unit",
                    },
                },
                None,
                "not_established",
                id="direct-alias-without-period-projection",
            ),
            pytest.param(
                {
                    "gdp_change": 0.05,
                    "budget_deficit": 0.02,
                    "budget_deficit_objective_usable": False,
                    "budget_deficit_objective_value": None,
                    "metric_units": {
                        "gdp_change": "fixture-unit",
                        "budget_deficit": "fixture-unit",
                    },
                },
                None,
                "not_established",
                id="unavailable-marker-preserves-unbound-period-limit",
            ),
            pytest.param(
                {
                    "gdp_change": 0.05,
                    "budget_deficit": 0.02,
                    "budget_deficit_objective_usable": True,
                    "budget_deficit_objective_value": 0.02,
                    "metric_units": {
                        "gdp_change": "fixture-unit",
                        "budget_deficit": "fixture-unit",
                    },
                },
                None,
                "invalid",
                id="producer-marker-cannot-authorize-raw-alias",
            ),
        ],
    )
    def test_objective_limitation_comes_from_fiscal_assessment(
        self, simulation_results, expected_score, expected_status
    ):
        feedback = {"verdict": "APPROVE"}
        if expected_status == "available":
            feedback["objective_limitations"] = ["search_objective_fiscal_measurement_unavailable"]
        engine = _make_mock_engine({"simulation_results": simulation_results, "feedback": feedback})

        result = _configured_stage(engine).evaluate(_make_candidate(), {})

        assert result.score_status.value == expected_status
        if expected_score is None:
            assert result.objective_value is None
        else:
            assert result.objective_value == pytest.approx(expected_score)
        if expected_status == "available":
            assert "objective_limitations" not in result.feedback
        else:
            assert result.feedback["objective_limitations"] == [
                {
                    "not_established": "search_objective_fiscal_period_flow_not_established",
                    "invalid": "search_objective_fiscal_measurement_invalid",
                    "unavailable": "search_objective_fiscal_measurement_unavailable",
                }[expected_status]
            ]

    def test_selected_projection_reaches_stage_as_a_separate_candidate_metric(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The typed projection is measured without promoting the compound scalar."""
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
        engine = _make_mock_engine(
            {
                "simulation_results": {
                    "gdp_change": 0.05,
                    "gov_balance": 99.0,
                    "budget_deficit": 21.0,
                    "metric_units": {
                        "gdp_change": "fixture-unit",
                        "gov_balance": "fixture-unit",
                        "budget_deficit": "fixture-unit",
                    },
                },
                "feedback": {"verdict": "APPROVE"},
            }
        )
        result = _configured_stage(engine).evaluate(
            _make_candidate(),
            {
                "store": store,
                "selected_period_deficit_projection_ref": projection_ref,
            },
        )

        assert result.score_status is ObjectiveScoreStatus.AVAILABLE
        assert result.objective_value == 21.0
        assert result.is_promising is True
        assert result.score_admission is not None
        assert result.score_admission.predicate_status == "recomputed"
        assert result.score_assessment is not None
        assert json.loads(result.score_assessment.rule_spec or "{}")["kind"] == (
            "selected_period_deficit_projection"
        )
        assert objective_module.score_assessment_matches_source(
            result.score_assessment,
            result.simulation_results,
            owner_context=store,
        )
        assert result.simulation_results["selected_period_deficit_projection_ref"] == (
            projection_ref.model_dump(mode="json")
        )
        period_score = result.feedback["selected_period_deficit_projection_score"]
        assert period_score["authority_purpose"] == "candidate_search_scoring_only"
        assert period_score["status"] == "available"
        assert period_score["value"] == 21.0
        assert result.feedback["objective_score_status"] == "available"
        assert result.feedback["default_policy_objective_score_status"] == "not_established"
        assert result.feedback["default_policy_objective_limitations"] == [
            "search_objective_fiscal_period_flow_not_established"
        ]
        assert json.loads(period_score["rule_spec"])["projection_ref"] == projection_ref.model_dump(
            mode="json"
        )
        assert engine.run.call_args.args[0]["selected_period_deficit_projection_ref"] == (
            projection_ref
        )

    def test_approved_verdict_with_missing_unit_is_limited_not_promoted(self):
        engine = _make_mock_engine(
            {
                "simulation_results": {
                    "gdp_change": 0.0,
                    "budget_deficit": 0.0,
                    "metric_units": {},
                },
                "feedback": {"verdict": "APPROVE"},
            }
        )
        result = Level3MediumFidelity(
            workflow_engine=engine,
            expected_objective_unit="fixture-unit",
        ).evaluate(_make_candidate(), {})

        assert result.score_status is ObjectiveScoreStatus.NOT_ESTABLISHED
        assert result.objective_value is None
        assert result.is_promising is False
        assert result.terminal_action == "defer"
        assert result.feedback["selected_objective_admission"] == "not_established"

    def test_duration_based_cost_is_explicitly_estimated(self):
        engine = _make_mock_engine()
        stage = _configured_stage(engine)
        result = stage.evaluate(_make_candidate(), {})
        assert result.compute_cost_usd is not None
        assert result.compute_cost_usd >= 0.0
        assert result.compute_cost_origin == "estimated"

    def test_uncertainty_envelope_has_model(self):
        engine = _make_mock_engine()
        stage = _configured_stage(engine)
        result = stage.evaluate(_make_candidate(), {})

        from polisyos.scientist.methods.search.funnel.types import UncertaintyType

        assert UncertaintyType.MODEL in result.uncertainty_envelope.uncertainties

    def test_as_stage_b_callable(self):
        engine = _make_mock_engine()
        stage = _configured_stage(engine)
        callable_fn = stage.as_stage_b_callable()

        result = callable_fn(_make_candidate(), {})
        assert "simulation_results" in result
        assert "feedback" in result
        assert result["is_promising"] is False
        assert result["objective_value"] is None
        assert result["feedback"]["selected_objective_admission"] == "not_established"

    def test_context_keys_propagated(self):
        """Non-reserved context keys should be propagated to engine."""
        engine = _make_mock_engine()
        stage = _configured_stage(engine)
        stage.evaluate(_make_candidate(), {"custom_key": "value"})

        call_args = engine.run.call_args[0][0]
        assert call_args["custom_key"] == "value"

    def test_funnel_context_keys_excluded(self):
        """Keys starting with _funnel_ should not be propagated."""
        engine = _make_mock_engine()
        stage = _configured_stage(engine)
        stage.evaluate(_make_candidate(), {"_funnel_L1_result": "should_not_appear"})

        call_args = engine.run.call_args[0][0]
        assert "_funnel_L1_result" not in call_args
