"""Candidate-only Search scoring from the selected LANE01 signed period flow."""

from __future__ import annotations

import json
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any

import pytest

import polisyos.scientist.methods.search.objective as objective_module
from polisyos.core.artifacts import FileSystemCAS, artifact_ref_identity_key
from polisyos.data_forge.read_api import catalog as catalog_api
from polisyos.fabric.connectors.sources.world_bank import WorldBankConnector
from polisyos.scientist.methods.search.objective import (
    BudgetDeficitObjective,
    ObjectiveScoreStatus,
    _assessment_for_rule_spec,
    _CandidatePeriodDeficitProjection,
    _persist_candidate_direct_catalog_projection,
    _persist_candidate_period_deficit_projection,
    _read_candidate_period_deficit_projection,
    _selected_period_deficit_score_assessment,
    reconcile_objective_score_assessment,
    score_assessment_matches_source,
)
from tests._helpers.registered_derived_method_input import (
    materialize_registered_method_input_case,
)
from tests._helpers.semantic_epoch_native import make_native_multivariable_active_projections
from tests.integration.runtime_quality.test_native_derivation_acquisition_served import (
    _install_two_role_wdi_declarations,
    _prepare_declared_native_fiscal_case,
)


def _make_direct_catalog_owner(
    root: Path,
    store: FileSystemCAS,
    *,
    amount: float,
    model_input_scope: dict[str, Any],
) -> Any:
    """Build one configured synthetic cash-deficit observation in Catalog."""
    condition = {
        "model_input_scope": model_input_scope,
        "currency": "USD",
        "price_base": "current",
        "nominal_year": 2024,
        "quantity_kind": "flow",
        "time_support": "period_total",
        "temporal_granularity": "annual",
        "aggregation": "identity",
        "cash_measure": "government_cash_deficit_period_total",
        "sign_convention": "nonnegative_deficit_amount",
        "source_kind": "configured_catalog_fixture",
        "unit": "usd",
    }
    return make_native_multivariable_active_projections(
        root,
        source_rows=[
            {
                "country_code": "UA",
                "year": 2024,
                "cash_deficit_usd": amount,
                "condition_json": json.dumps(condition, sort_keys=True),
            }
        ],
        variable_specs=(
            {
                "target_variable": "fixture.government_cash_deficit_period_total",
                "raw_field": "cash_deficit_usd",
                "raw_unit": "usd",
                "canonical_unit": "usd",
                "unit_transform_ref": "fabric://units/usd-identity/v1",
                "valid_min": 0.0,
                "valid_max": 10_000_000_000.0,
                "source_measure_scope": {
                    "population": "population:government",
                    "temporal_granularity": "annual",
                    "jurisdiction_ref": "jurisdiction:fixture",
                    "time_period_basis": "calendar_year",
                    "source_geography_id": "UA",
                    "geography_ref": "UA",
                },
            },
        ),
        artifact_store=store,
        return_selected_raw_profile=True,
    )


@pytest.mark.integration
def test_selected_native_flow_projects_and_reopens_candidate_search_deficit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Replay the true registered input, score its projection, and refuse after removal."""

    def forbidden_fetch(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("selected_fiscal_projection_attempted_provider_fetch")

    monkeypatch.setattr(WorldBankConnector, "fetch", forbidden_fetch)
    store = FileSystemCAS(tmp_path / "cas")
    case, metadata = _prepare_declared_native_fiscal_case(tmp_path / "graph", store=store)
    direct_owner = None
    try:
        _install_two_role_wdi_declarations(
            store=store,
            case=case,
            metadata=metadata,
            root=tmp_path / "catalog-owner",
        )
        selected = materialize_registered_method_input_case(
            case,
            metadata,
            ratio_value=Decimal("-0.03"),
            denominator_value=Decimal("200000000000"),
            source_bases=metadata["native_source_bases"],
        )
        direct_owner = _make_direct_catalog_owner(
            tmp_path / "direct-catalog-owner",
            store,
            amount=6_000_000_000.0,
            model_input_scope=metadata["port"].scope.model_dump(mode="json"),
        )
        direct_projection_ref = _persist_candidate_direct_catalog_projection(
            store,
            direct_owner.projections["fixture.government_cash_deficit_period_total"],
        )
        projection_ref = _persist_candidate_period_deficit_projection(
            store,
            input_bindings_ref=selected.input_bindings_ref,
            correspondence_ref=selected.correspondence_ref,
            sign_convention="surplus_positive_deficit_negative",
            cash_measure="government_cash_surplus_or_deficit",
            direct_catalog_projection_ref=direct_projection_ref,
        )
        projection = _read_candidate_period_deficit_projection(store, projection_ref)

        assert projection.signed_flow_value == Decimal("-6000000000")
        assert projection.deficit_amount == Decimal("6000000000")
        assert projection.currency == "USD"
        assert projection.price_base == "current"
        assert projection.nominal_year == projection.year == 2024
        assert projection.time_support == "period_total"
        assert projection.scope.jurisdiction_ref == "jurisdiction:fixture"
        assert projection.empirical_truth == "not_established"
        assert projection.direct_observed_deficit_amount == Decimal("6000000000.0")
        assert projection.direct_deficit_amount == Decimal("6000000000.0")
        assert projection.direct_source_status == "recomputed"
        assert projection.direct_path_relation == "separate_catalog_input"
        assert projection.independent_direct_amount == "recomputed"
        assert projection.limitation_codes == (
            "candidate_sign_convention_declared_by_adapter",
            "empirical_source_truth_not_established",
            "direct_source_is_configured_fixture",
        )
        for signed_flow, expected_deficit in (
            (Decimal("6000000000"), Decimal(0)),
            (Decimal(0), Decimal(0)),
        ):
            clamp_control = projection.model_dump(mode="python")
            clamp_control.update(
                {
                    "signed_flow_value": signed_flow,
                    "deficit_amount": expected_deficit,
                    "direct_catalog_projection_ref": None,
                    "direct_observed_deficit_amount": None,
                    "direct_deficit_amount": None,
                    "direct_source_status": "not_established",
                    "direct_path_relation": "not_selected",
                    "independent_direct_amount": "not_established",
                    "limitation_codes": (
                        "candidate_sign_convention_declared_by_adapter",
                        "empirical_source_truth_not_established",
                        "independent_direct_deficit_amount_not_selected",
                    ),
                }
            )
            projected = _CandidatePeriodDeficitProjection.model_validate(clamp_control)
            assert projected.deficit_amount == expected_deficit
        with pytest.raises(ValueError, match="projection_formula_mismatch"):
            _CandidatePeriodDeficitProjection.model_validate(
                {
                    **projection.model_dump(mode="python"),
                    "signed_flow_value": Decimal("6000000000"),
                    "deficit_amount": Decimal("6000000000"),
                }
            )
        assert artifact_ref_identity_key(projection.selected_input_bindings_ref) == (
            artifact_ref_identity_key(selected.input_bindings_ref)
        )
        assert artifact_ref_identity_key(projection.selected_correspondence_ref) == (
            artifact_ref_identity_key(selected.correspondence_ref)
        )

        fresh = FileSystemCAS.open_existing_read_only(store.root)
        objective = BudgetDeficitObjective(
            expected_unit="usd",
            selected_period_deficit_projection_ref=projection_ref,
        )
        score = objective.evaluate_selected_period_deficit(fresh, projection_ref)
        assert score.score_status is ObjectiveScoreStatus.AVAILABLE
        assert score.raw_value == 6_000_000_000.0
        assert score.direction.value == "minimize"
        assert score.score_assessment is not None
        assert score.score_assessment.source_unit_bindings == (
            ("selected_period_deficit_amount", "usd"),
        )
        assert score_assessment_matches_source(
            score.score_assessment,
            projection_ref,
            owner_context=fresh,
        )
        wrong_source_ref = projection_ref.model_copy(
            update={"manifest_profile_sha256": "sha256:" + "0" * 64}
        )
        assert not score_assessment_matches_source(
            score.score_assessment,
            wrong_source_ref,
            owner_context=fresh,
        )
        admitted = reconcile_objective_score_assessment(
            score.score_assessment,
            projection_ref,
            reported_status=score.score_status,
            reported_value=score.raw_value,
            owner_context=fresh,
        )
        assert admitted.status is ObjectiveScoreStatus.AVAILABLE
        assert admitted.predicate_status == "recomputed"
        rule = json.loads(score.score_assessment.rule_spec)
        assert (
            _selected_period_deficit_score_assessment(rule, Decimal("0")).status
            is ObjectiveScoreStatus.AVAILABLE
        )
        tiny_score = _selected_period_deficit_score_assessment(rule, Decimal("1e-500"))
        assert tiny_score.status is ObjectiveScoreStatus.UNAVAILABLE
        assert tiny_score.value is None
        overflow_score = _selected_period_deficit_score_assessment(rule, Decimal("1e5000"))
        assert overflow_score.status is ObjectiveScoreStatus.UNAVAILABLE
        assert overflow_score.value is None
        malformed_unit_results: dict[str, Any] = {
            "simulation_results": {
                "selected_period_deficit_projection_ref": projection_ref.model_dump(mode="python")
            },
            "metric_units": {"selected_period_deficit_amount": []},
        }
        malformed_unit_assessment = _assessment_for_rule_spec(
            rule,
            malformed_unit_results,
            owner_context=fresh,
        )
        assert malformed_unit_assessment.status is ObjectiveScoreStatus.INVALID
        assert malformed_unit_results["metric_units"] == {"selected_period_deficit_amount": []}
        assert "selected_period_deficit_amount" not in malformed_unit_results

        underflow_data = projection.model_dump(mode="python")
        underflow_data.update(
            {
                "signed_flow_value": Decimal("-1e-500"),
                "deficit_amount": Decimal("1e-500"),
                "direct_observed_deficit_amount": Decimal("1e-500"),
                "direct_deficit_amount": Decimal("1e-500"),
            }
        )
        underflow_projection = _CandidatePeriodDeficitProjection.model_validate(underflow_data)
        underflow_results: dict[str, Any] = {
            "simulation_results": {
                "selected_period_deficit_projection_ref": projection_ref.model_dump(mode="python")
            },
            "metric_units": {"existing_metric": "usd"},
        }
        with monkeypatch.context() as patch:
            patch.setattr(
                objective_module,
                "_read_candidate_period_deficit_projection",
                lambda _owner, _ref: underflow_projection,
            )
            underflow_assessment = _assessment_for_rule_spec(
                rule,
                underflow_results,
                owner_context=fresh,
            )
        assert underflow_assessment.status is ObjectiveScoreStatus.UNAVAILABLE
        assert underflow_assessment.value is None
        assert underflow_results["metric_units"] == {"existing_metric": "usd"}
        assert "selected_period_deficit_amount" not in underflow_results
        with localcontext() as decimal_context:
            decimal_context.prec = 2
            exact_projection = _CandidatePeriodDeficitProjection.model_validate(
                {
                    **projection.model_dump(mode="python"),
                    "signed_flow_value": Decimal("-123.45"),
                    "deficit_amount": Decimal("123.45"),
                    "direct_observed_deficit_amount": Decimal("123.45"),
                    "direct_deficit_amount": Decimal("123.45"),
                }
            )
            assert exact_projection.deficit_amount == Decimal("123.45")
        invalid_owner_score = objective.evaluate_selected_period_deficit(object(), projection_ref)
        assert invalid_owner_score.score_status is ObjectiveScoreStatus.INVALID
        assert invalid_owner_score.score_assessment is not None
        assert invalid_owner_score.score_assessment.value is None

        wrong_unit = BudgetDeficitObjective(expected_unit="eur").evaluate_selected_period_deficit(
            fresh, projection_ref
        )
        assert wrong_unit.score_status is ObjectiveScoreStatus.INVALID
        assert wrong_unit.score_assessment is not None
        assert wrong_unit.score_assessment.value is None

        selected_output_manifest = store._manifest_path_for_ref(
            projection.selected_derived_output_ref.artifact_id,
            projection.selected_derived_output_ref.manifest_profile_sha256,
        )
        held_manifest = selected_output_manifest.with_suffix(".held")
        assert selected_output_manifest.is_file() and not held_manifest.exists()
        selected_output_manifest.rename(held_manifest)
        try:
            after_removal = FileSystemCAS.open_existing_read_only(store.root)
            refused = objective.evaluate_selected_period_deficit(after_removal, projection_ref)
            assert refused.score_status is ObjectiveScoreStatus.INVALID
            assert refused.score_assessment is not None
            assert refused.score_assessment.value is None
            stale_admission = reconcile_objective_score_assessment(
                score.score_assessment,
                projection_ref,
                owner_context=after_removal,
            )
            assert stale_admission.status is ObjectiveScoreStatus.INVALID
        finally:
            held_manifest.rename(selected_output_manifest)

        class FixedCandidateGenerator:
            """Emit one controlled candidate through the ordinary Search API."""

            def generate(self, _history: Any, _best: Any, _context: Any) -> dict[str, str]:
                return {"scenario": "selected-fiscal-period"}

        from polisyos.scientist.methods.search.controller import SearchConfig, SearchController
        from polisyos.scientist.methods.search.objective import CompositeObjective
        from polisyos.scientist.methods.search.stopping import MaxIterations

        configured_objective = CompositeObjective([objective])

        def evaluate_selected_source(_candidate: Any, _context: Any) -> dict[str, Any]:
            return {
                "simulation_results": {
                    "selected_period_deficit_projection_ref": projection_ref.model_dump(
                        mode="python"
                    )
                },
                "feedback": {"verdict": "APPROVE"},
            }

        controller = SearchController(
            SearchConfig(
                stopping=MaxIterations(1),
                objective=configured_objective,
                max_iterations_hard_limit=1,
                enable_stage_a=True,
                policy_source_store=fresh,
            ),
            FixedCandidateGenerator(),
            stage_a_evaluator=lambda _candidate, _context: (0.0, True),
            stage_b_evaluator=evaluate_selected_source,
        )
        run = controller.run({})
        assert run.iterations_completed == 1
        assert run.best_objective == 6_000_000_000.0
        assert len(run.history) == 1
        assert run.history[0].score_status is ObjectiveScoreStatus.AVAILABLE
        assert run.history[0].objective_value == 6_000_000_000.0
        assert run.history[0].score_assessment is not None
        assert score_assessment_matches_source(
            run.history[0].score_assessment,
            run.history[0].stage_b_result["simulation_results"],
            owner_context=fresh,
        )

        # A newly constructed Search controller reopens the same selected CAS source.
        restarted = SearchController(
            SearchConfig(
                stopping=MaxIterations(1),
                objective=configured_objective,
                max_iterations_hard_limit=1,
                enable_stage_a=True,
                policy_source_store=FileSystemCAS.open_existing_read_only(store.root),
            ),
            FixedCandidateGenerator(),
            stage_a_evaluator=lambda _candidate, _context: (0.0, True),
            stage_b_evaluator=evaluate_selected_source,
        ).run({})
        assert restarted.best_objective == run.best_objective
        assert restarted.history[0].score_assessment == run.history[0].score_assessment

        direct_manifest = store._manifest_path_for_ref(
            direct_projection_ref.artifact_id,
            direct_projection_ref.manifest_profile_sha256,
        )
        held_direct_manifest = direct_manifest.with_suffix(".held")
        assert direct_manifest.is_file() and not held_direct_manifest.exists()
        direct_manifest.rename(held_direct_manifest)
        try:
            after_direct_removal = FileSystemCAS.open_existing_read_only(store.root)
            removed_direct = objective.evaluate_selected_period_deficit(
                after_direct_removal,
                projection_ref,
            )
            assert removed_direct.score_status is ObjectiveScoreStatus.INVALID
            assert removed_direct.score_assessment is not None
            assert removed_direct.score_assessment.value is None
        finally:
            held_direct_manifest.rename(direct_manifest)
    finally:
        if direct_owner is not None:
            direct_owner.overlay.close()
        case.close()


@pytest.mark.integration
def test_direct_catalog_projection_rejects_rehashed_same_coordinate_row(
    tmp_path: Path,
) -> None:
    """A 5B admitted Catalog row cannot be rehashed into a 6B direct source."""
    store = FileSystemCAS(tmp_path / "cas")
    owner = None
    try:
        owner = _make_direct_catalog_owner(
            tmp_path / "direct-catalog-owner",
            store,
            amount=5_000_000_000.0,
            model_input_scope={
                "population_ref": "population:government",
                "geography_ref": "UA",
                "jurisdiction_ref": "jurisdiction:fixture",
                "period_start": "2024-01-01",
                "period_end": "2024-12-31",
                "period_basis": "calendar_year",
                "time_role": "observation_time",
            },
        )
        actual_five_billion = owner.projections["fixture.government_cash_deficit_period_total"]
        assert actual_five_billion.observations[0].observation.value == 5_000_000_000.0
        projected_six_billion_row = actual_five_billion.observations[0].observation.model_copy(
            update={"value": 6_000_000_000.0}
        )
        projected_six_billion = catalog_api.ActivatedAcquisitionObservationProjection.issue(
            receipt_ref=actual_five_billion.receipt_ref,
            receipt_content_sha256=actual_five_billion.receipt_content_sha256,
            passport_ref=actual_five_billion.passport_ref,
            passport_content_sha256=actual_five_billion.passport_content_sha256,
            variable_id=actual_five_billion.variable_id,
            epoch_id=actual_five_billion.epoch_id,
            passport_id=actual_five_billion.passport_id,
            admission_content_sha256=actual_five_billion.admission_content_sha256,
            observations=(projected_six_billion_row,),
        )
        assert projected_six_billion.observations[0].observation.value == 6_000_000_000.0
        with pytest.raises(ValueError, match="direct_catalog_admission_content_mismatch"):
            _persist_candidate_direct_catalog_projection(store, projected_six_billion)
    finally:
        if owner is not None:
            owner.overlay.close()
