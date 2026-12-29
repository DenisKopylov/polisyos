from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from _helpers.runtime_http import (
    build_runtime_api_env,
    build_runtime_api_env_from_fixture_seed,
    close_runtime_api_env,
)

from polisyos.core.artifacts import ensure_ir_artifact_store as _ensure_ir_artifact_store
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.contracts.runtime import (
    CounterfactualMetric,
    LineageRef,
    QuantityValue,
    ScenarioRef,
    TemporalRef,
    UnitRef,
)
from polisyos.ir.analytics.forecasting_uncertainty import (
    FanChartSpec,
    ForecastCalibrationMethod,
    ForecastCoverageDiagnostic,
    ForecastIntervalSemantics,
    HorizonDiagnosticState,
    HorizonInterval,
    HorizonPolicyRule,
    HorizonPolicySpec,
    HorizonQuantileSet,
)
from polisyos.ir.analytics.regime_shift_forecast import (
    ForecastShiftTypeAssessment,
    RegimeBenchmarkStatus,
    RegimeForecastCalibrationStatus,
    RegimeIdentifiabilityStatus,
    RegimeModelFamily,
    RegimeShiftForecastBundle,
    persist_regime_shift_forecast_bundle,
)
from polisyos.ir.registry.refs import ArtifactRefModel
from polisyos.runtime.http.errors import RuntimeHTTPError
from polisyos.runtime.http.services.scenarios import _enforce_phase4_scenario_gate


def test_run_scenarios_return_manifest_with_assumptions_and_lineage(runtime_api_env) -> None:
    client = runtime_api_env["client"]
    run_id = runtime_api_env["core_run_id"]

    response = client.get(f"/api/v1/runs/{run_id}/scenarios")

    assert response.status_code == 200
    payload = response.json()
    assert payload["run_id"] == run_id
    assert payload["temporal_scope"] is None
    assert payload["scenarios"]

    scenario = payload["scenarios"][0]
    assert scenario["baseline_run_id"] == run_id
    assert scenario["interventions"]
    assert scenario["assumptions"]
    assert scenario["phase4_gate_verdict"]["gate_id"] == "phase4_temporal_policy_gate"
    assert scenario["phase4_gate_verdict"]["status"] == "allowed"
    assert scenario["model_lineage"]["id"].startswith(f"scenario:{scenario['id']}:model")
    assert scenario["assumptions"][0]["lineage"]["id"].startswith(
        f"scenario:{scenario['id']}:assumption"
    )

    manifest_response = client.get(f"/api/v1/scenarios/{scenario['id']}")
    assert manifest_response.status_code == 200
    assert manifest_response.json()["scenario"]["id"] == scenario["id"]

    by_branch = client.get(f"/api/v1/runs/{run_id}/scenarios", params={"branch": "main"})
    assert by_branch.status_code == 200, by_branch.text
    branch_payload = by_branch.json()
    assert branch_payload["temporal_scope"]["branch"] == "main"
    assert branch_payload["temporal_scope"]["valid_at"] is None
    assert branch_payload["temporal_scope"]["tx_at"] is None
    branch_scenario = branch_payload["scenarios"][0]
    assert branch_scenario["id"] == scenario["id"]
    assert (
        branch_scenario["interventions"][0]["baseline_value"]
        == (scenario["interventions"][0]["baseline_value"])
    )


def test_runtime_scenario_gate_rejects_long_uncalibrated_temporal_window() -> None:
    run = SimpleNamespace(
        run_id="R_phase4_long_window",
        details=SimpleNamespace(
            started_at=datetime(2024, 1, 1, tzinfo=UTC),
            finished_at=datetime(2025, 2, 15, tzinfo=UTC),
        ),
    )

    with pytest.raises(RuntimeHTTPError) as exc:
        _enforce_phase4_scenario_gate(run, scenario_id="scn_phase4_long_window")

    assert exc.value.code == "phase4_regime_gate_failed"
    assert exc.value.extensions is not None
    assert exc.value.extensions["phase4_gate_verdict"]["refusal_code"] == (
        "phase4_regime_gate_failed"
    )


def test_runtime_scenario_gate_passes_long_calibrated_bundle_ref(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    ref = persist_regime_shift_forecast_bundle(
        _ensure_ir_artifact_store(store),
        _sample_regime_bundle(horizon=13),
    )
    run = SimpleNamespace(
        run_id="R_phase4_calibrated_window",
        details=SimpleNamespace(
            started_at=datetime(2024, 1, 1, tzinfo=UTC),
            finished_at=datetime(2025, 2, 15, tzinfo=UTC),
        ),
    )

    verdict = _enforce_phase4_scenario_gate(
        run,
        scenario_id="scn_phase4_calibrated_window",
        store=store,
        regime_shift_forecast_bundle_ref=str(ref.artifact_id),
    )

    assert verdict.allowed
    assert verdict.checked_regime_bundle is True
    assert verdict.regime_status == "calibrated"


def test_runtime_scenario_gate_rejects_bad_long_horizon_bundle_ref(tmp_path) -> None:
    run = SimpleNamespace(
        run_id="R_phase4_bad_ref_window",
        details=SimpleNamespace(
            started_at=datetime(2024, 1, 1, tzinfo=UTC),
            finished_at=datetime(2025, 2, 15, tzinfo=UTC),
        ),
    )

    with pytest.raises(RuntimeHTTPError) as exc:
        _enforce_phase4_scenario_gate(
            run,
            scenario_id="scn_phase4_bad_ref_window",
            store=FileSystemCAS(tmp_path),
            regime_shift_forecast_bundle_ref="sha256:" + "f" * 64,
        )

    verdict = exc.value.extensions["phase4_gate_verdict"]
    assert "regime_shift_forecast_bundle_ref_load_failed" in verdict["reasons"]


def test_scenario_capabilities_list_supported_and_unsupported_surfaces(runtime_api_env) -> None:
    client = runtime_api_env["client"]
    run_id = runtime_api_env["core_run_id"]
    scenario = client.get(f"/api/v1/runs/{run_id}/scenarios").json()["scenarios"][0]

    response = client.get(f"/api/v1/scenarios/{scenario['id']}/capabilities")

    assert response.status_code == 200
    payload = response.json()
    assert payload["run_id"] == run_id
    assert payload["scenario_id"] == scenario["id"]
    surfaces = {item["surface"]: item for item in payload["capabilities"] if not item["metric_id"]}
    assert surfaces["run_metrics"]["supported"] is True
    assert surfaces["whatif"]["supported"] is True
    assert any(
        item["metric_id"] == "policy_cost" and item["supported"] for item in payload["capabilities"]
    )


def test_counterfactual_metrics_are_single_payload_with_scenario_ref(
    runtime_api_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = runtime_api_env["client"]
    run_id = runtime_api_env["core_run_id"]
    run_path = f"/api/v1/runs/{run_id}"
    scenario = client.get(f"{run_path}/scenarios").json()["scenarios"][0]

    response = client.get(
        f"{run_path}/metrics",
        params={"scenario_id": scenario["id"]},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["scenario"]["id"] == scenario["id"]
    metric = payload["metrics"]["policy_cost"]
    assert metric["actual"]["quantity_class"] == "decision"
    assert metric["actual"]["time"] is None
    assert metric["counterfactual"]["quantity_class"] == "decision"
    assert metric["delta"]["quantity_class"] == "decision"
    assert metric["counterfactual"]["time"]["scenario_id"] == scenario["id"]
    assert metric["delta"]["time"]["scenario_id"] == scenario["id"]
    assert metric["scenario_ref"]["id"] == scenario["id"]
    assert metric["scenario_ref"]["assumption_ids"]
    assert metric["counterfactual"]["lineage"]["summary"]["assumptions"]

    capabilities = client.get("/api/v1/temporal/capabilities", params={"run_id": run_id}).json()[
        "capabilities"
    ]
    cursor = {
        "valid_at": capabilities["valid_range"]["latest"],
        "tx_at": capabilities["tx_range"]["latest"],
    }
    metric_params = {**cursor, "scenario_id": scenario["id"]}
    for suffix, params in (("scenarios", cursor), ("metrics", metric_params)):
        unknown = client.get(f"{run_path}/{suffix}", params=params)
        assert unknown.status_code == 409, unknown.text
        assert unknown.json()["code"] == "temporal_surface_unsupported"
        assert unknown.json()["extensions"] == {
            "reason_code": "decision_quantity_source_time_not_established",
            "missing_time_roles": ["tx_at", "valid_at"],
        }

    context = runtime_api_env["app"].state.runtime_api_ctx
    read_inventory = context.lineage.build_quantity_inventory_for_run
    source_time = TemporalRef(
        valid_at=datetime.fromisoformat(cursor["valid_at"]) - timedelta(days=1),
        tx_at=datetime.fromisoformat(cursor["tx_at"]) - timedelta(hours=1),
    )

    def inventory_with_fixture_source_time(run):
        quantities, coverage, entries = read_inventory(run)
        return (
            [
                quantity.model_copy(update={"time": source_time})
                if quantity.quantity_class == "decision"
                else quantity
                for quantity in quantities
            ],
            coverage,
            entries,
        )

    monkeypatch.setattr(
        context.lineage, "build_quantity_inventory_for_run", inventory_with_fixture_source_time
    )
    selected = client.get(f"{run_path}/scenarios", params=cursor)
    assert selected.status_code == 200, selected.text
    selected_scenario = selected.json()["scenarios"][0]
    baseline = selected_scenario["interventions"][0]["baseline_value"]
    assert baseline["time"] == source_time.model_dump(mode="json")

    scoped = client.get(f"{run_path}/metrics", params=metric_params)
    assert scoped.status_code == 200, scoped.text
    scoped_metric = scoped.json()["metrics"]["policy_cost"]
    assert scoped_metric["actual"] == {
        **metric["actual"],
        "time": source_time.model_dump(mode="json"),
    }
    assert scoped_metric["counterfactual"]["point"] == metric["counterfactual"]["point"]
    assert scoped_metric["counterfactual"]["lineage"]["status"] == "pending"
    assert scoped_metric["counterfactual"]["time"]["valid_at"] == cursor["valid_at"]


def test_scenario_lineage_deep_dive_contains_assumptions_and_exports(runtime_api_env) -> None:
    client = runtime_api_env["client"]
    run_id = runtime_api_env["core_run_id"]
    scenario = client.get(f"/api/v1/runs/{run_id}/scenarios").json()["scenarios"][0]
    metrics = client.get(
        f"/api/v1/runs/{run_id}/metrics",
        params={"scenario_id": scenario["id"]},
    ).json()["metrics"]
    lineage_id = metrics["policy_cost"]["counterfactual"]["lineage"]["id"]

    response = client.get(
        f"/api/v1/lineage/{lineage_id}",
        params={"scenario_id": scenario["id"]},
    )

    assert response.status_code == 200
    payload = response.json()
    lineage = payload["lineage"]
    assert payload["temporal_scope"]["scenario_id"] == scenario["id"]
    assert lineage["id"] == lineage_id
    assert lineage["status"] == "pending"
    node_kinds = {node["kind"] for node in lineage["nodes"]}
    assert {"assumption", "model", "baseline_run", "intervention"}.issubset(node_kinds)
    assert any(edge["relation"] == "assumes" for edge in lineage["edges"])
    assert lineage["exports"]["openlineage"].endswith("/export/openlineage")

    prov_response = client.get(f"/api/v1/lineage/{lineage_id}/export/prov")
    assert prov_response.status_code == 200
    prov_payload = prov_response.json()["payload"]
    assert any(
        entity.get("polisyos:kind") == "assumption" for entity in prov_payload["entity"].values()
    )


def test_create_scenario_draft_is_fetchable(runtime_api_env) -> None:
    client = runtime_api_env["client"]
    run_id = runtime_api_env["core_run_id"]
    quantity = next(
        item
        for item in client.get(f"/api/v1/runs/{run_id}/quantities").json()["quantities"]
        if item["metric_id"] == "policy_cost"
    )
    body = {
        "id": "scn_operator_fixture",
        "policy_question": "What if policy cost is capped?",
        "author": "test-operator",
        "model_family": "operator-specified",
        "interventions": [
            {
                "field": "policy_cost",
                "operator": "set",
                "value": quantity,
                "baseline_value": quantity,
                "constraint_ids": [],
            }
        ],
        "assumptions": [
            {
                "id": "asm_fixture",
                "label": "No behavior change",
                "status": "operator_assumption",
                "lineage": {
                    "id": "scenario:fixture:assumption",
                    "status": "pending",
                    "freshness": "current",
                    "summary": {"source": "test"},
                },
            }
        ],
    }

    response = client.post(f"/api/v1/runs/{run_id}/scenarios", json=body)

    assert response.status_code == 200
    assert response.headers["Location"] == "/api/v1/scenarios/scn_operator_fixture"
    scenario = response.json()["scenario"]
    assert scenario["status"] == "draft"
    assert scenario["assumptions"][0]["lineage"]["id"] == "scenario:fixture:assumption"
    fetched = client.get("/api/v1/scenarios/scn_operator_fixture")
    assert fetched.status_code == 200
    assert fetched.json()["scenario"]["policy_question"] == "What if policy cost is capped?"
    # Saved input, including a no-op, is not a model result. Even a new draft
    # shadowing the already viewed generated preview must not inherit its values.
    path = f"/api/v1/runs/{run_id}"
    preview = client.get(f"{path}/scenarios").json()["scenarios"][0]
    assert preview["lifecycle_status"] == "generated"
    assert client.get(f"{path}/metrics", params={"scenario_id": preview["id"]}).json()["metrics"]
    for index, factor in enumerate((0.9, 1.0, 1.1)):
        scenario_id = preview["id"] if index == 2 else f"scn_alternative_{index}"
        value = {**quantity, "point": round(quantity["point"] * factor, 6)}
        intervention = {**body["interventions"][0], "value": value}
        created = client.post(
            f"{path}/scenarios", json={**body, "id": scenario_id, "interventions": [intervention]}
        )
        assert created.status_code == 200, created.text
        metrics = client.get(f"{path}/metrics", params={"scenario_id": scenario_id})
        assert metrics.status_code == 200, metrics.text
        result = metrics.json()
        assert result["scenario"] == created.json()["scenario"]
        assert result["scenario"]["interventions"][0]["value"] == value
        assert result["metrics"] == {}
        caps = client.get(f"/api/v1/scenarios/{scenario_id}/capabilities")
        assert caps.status_code == 200
        surfaces = caps.json()["capabilities"]
        assert {item["surface"] for item in surfaces if item["supported"]} == {"lineage", "whatif"}
        for item in surfaces:
            if item["surface"] in {"charts", "quantities", "run_metrics"}:
                assert item["reason_code"] == "scenario_execution_not_established"
                assert item["supported_modes"] == []

    model = client.get(
        f"/api/v1/lineage/{result['scenario']['model_lineage']['id']}",
        params={"scenario_id": preview["id"]},
    )
    assert model.status_code == 200, model.text
    assert model.json()["lineage"]["status"] == "pending"
    for kind in ("projection", "delta", "result"):
        lineage_id = f"scenario:{preview['id']}:{kind}"
        url = f"/api/v1/lineage/{lineage_id}"
        graph = client.get(url, params={"scenario_id": preview["id"]})
        assert graph.status_code == 200, graph.text
        assert graph.json()["lineage"]["status"] == "untraced"
        for fmt in ("openlineage", "prov"):
            export = client.get(f"{url}/export/{fmt}")
            assert export.status_code == 400, export.text
            assert export.json()["code"] == "unsupported_lineage_export"


def test_unknown_scenario_cannot_borrow_the_generated_preview(runtime_api_env) -> None:
    client = runtime_api_env["client"]
    path = f"/api/v1/runs/{runtime_api_env['core_run_id']}"
    unknown = "scn_unsaved_alternative"
    response = client.get(f"{path}/metrics", params={"scenario_id": unknown})
    assert response.status_code == 404
    assert response.json()["code"] == "scenario_not_found"
    listed = client.get(f"{path}/scenarios").json()["scenarios"]
    assert unknown not in {item["id"] for item in listed}
    preview = client.get(f"{path}/metrics", params={"scenario_id": listed[0]["id"]})
    assert preview.status_code == 200
    assert (
        preview.json()["metrics"]["policy_cost"]["counterfactual"]["lineage"]["status"] == "pending"
    )


def test_created_scenario_survives_fresh_runtime_context(tmp_path) -> None:
    first_env = build_runtime_api_env(tmp_path)
    first_client = first_env["client"]
    run_id = first_env["core_run_id"]
    quantity = next(
        item
        for item in first_client.get(f"/api/v1/runs/{run_id}/quantities").json()["quantities"]
        if item["metric_id"] == "policy_cost"
    )
    body = {
        "id": "scn_durable_fixture",
        "policy_question": "What if policy cost is capped durably?",
        "author": "test-operator",
        "model_family": "operator-specified",
        "interventions": [
            {
                "field": "policy_cost",
                "operator": "set",
                "value": quantity,
                "baseline_value": quantity,
                "constraint_ids": [],
            }
        ],
        "assumptions": [
            {
                "id": "asm_durable_fixture",
                "label": "No behavior change",
                "status": "operator_assumption",
                "lineage": {
                    "id": "scenario:durable:assumption",
                    "status": "pending",
                    "freshness": "current",
                    "summary": {"source": "test"},
                },
            }
        ],
    }

    created = first_client.post(f"/api/v1/runs/{run_id}/scenarios", json=body)
    assert created.status_code == 200
    scenario = created.json()["scenario"]
    assert scenario["lifecycle_status"] == "saved"
    assert scenario["manifest_hash"].startswith("sha256:")
    assert scenario["revision"] == 1

    close_runtime_api_env(first_env)
    second_env = build_runtime_api_env_from_fixture_seed(first_env)
    second_client = second_env["client"]
    reopened = second_client.get(
        f"/api/v1/runs/{run_id}/metrics", params={"scenario_id": scenario["id"]}
    )
    assert reopened.status_code == 200
    assert reopened.json()["scenario"] == scenario
    assert reopened.json()["metrics"] == {}
    fetched = second_client.get("/api/v1/scenarios/scn_durable_fixture")

    assert fetched.status_code == 200
    payload = fetched.json()
    assert payload["scenario"]["policy_question"] == body["policy_question"]
    assert payload["scenario"]["manifest_hash"] == scenario["manifest_hash"]


def test_scenario_manifest_rejects_conflicting_temporal_scope(runtime_api_env) -> None:
    client = runtime_api_env["client"]
    run_id = runtime_api_env["core_run_id"]
    scenario_id = "scn_scoped_draft"
    operator_value = _quantity(metric_id="policy_cost", scenario_id=scenario_id)
    draft = client.post(
        f"/api/v1/runs/{run_id}/scenarios",
        params={"branch": "main", "scenario_id": scenario_id},
        json={
            "id": scenario_id,
            "policy_question": "What if policy cost is capped?",
            "interventions": [
                {
                    "field": "policy_cost",
                    "operator": "set",
                    "value": operator_value.model_dump(mode="json"),
                }
            ],
            "assumptions": [
                {
                    "id": "asm_operator_scope",
                    "label": "Demand remains stable",
                    "status": "operator_assumption",
                    "lineage": {"id": "scenario:operator_scope:assumption", "status": "pending"},
                }
            ],
        },
    )
    assert draft.status_code == 200, draft.text
    manifest = draft.json()["scenario"]
    assert manifest["status"] == "draft"
    assert manifest["temporal_scope"]["branch"] == "main"
    assert manifest["temporal_scope"]["valid_at"] is None
    assert manifest["interventions"][0]["baseline_value"] is None
    manifest_path = f"/api/v1/scenarios/{scenario_id}"

    fetched = client.get(manifest_path, params={"branch": "main"})
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["scenario"] == manifest

    response = client.get(manifest_path, params={"branch": "policy-draft"})

    assert response.status_code == 409, response.text
    assert response.json()["code"] == "scenario_temporal_scope_mismatch"
    assert response.json()["extensions"]["mismatches"] == {
        "branch": {"manifest": "main", "requested": "policy-draft"}
    }


def test_counterfactual_metric_rejects_anonymous_scenario_values() -> None:
    actual = _quantity(metric_id="effect_size", scenario_id=None)
    scenario_ref = ScenarioRef(
        id="scn_named",
        status="computed",
        baseline_run_id="run_actual",
        lineage=LineageRef(
            id="scenario:scn_named:model",
            status="pending",
            freshness="current",
            summary={"source": "test"},
        ),
        assumption_ids=["asm_1"],
    )

    with pytest.raises(ValueError, match=r"time\.scenario_id"):
        CounterfactualMetric(
            metric_id="effect_size",
            label="Effect size",
            actual=actual,
            counterfactual=_quantity(metric_id="effect_size.cf", scenario_id=None),
            delta=_quantity(metric_id="effect_size.delta", scenario_id="scn_named"),
            scenario_ref=scenario_ref,
            assumption_ids=["asm_1"],
        )


def _quantity(*, metric_id: str, scenario_id: str | None) -> QuantityValue:
    return QuantityValue(
        point=1.0,
        unit=UnitRef(code="1", system="ucum", display="ratio"),
        metric_id=metric_id,
        lineage=LineageRef(
            id=f"lineage:{metric_id}",
            status="verified",
            freshness="current",
            summary={"source": "test"},
        ),
        time=TemporalRef(scenario_id=scenario_id),
        quantity_class="decision",
    )


def _ref(hex_digit: str, *, kind: str = "ir.test_artifact") -> ArtifactRefModel:
    return ArtifactRefModel(
        artifact_id=f"sha256:{hex_digit * 64}",
        kind=kind,
        media_type="application/json",
    )


def _sample_regime_bundle(*, horizon: int) -> RegimeShiftForecastBundle:
    generated_at = datetime.now(UTC)
    return RegimeShiftForecastBundle(
        method_fqn="forecasting.regime.hybrid@1.0.0",
        target_id="tax_receipts",
        generated_at=generated_at,
        prediction_interval=(
            HorizonInterval(
                horizon=horizon,
                point=10.0,
                lower=8.0,
                upper=12.0,
                coverage_target=0.9,
                constructor=ForecastCalibrationMethod.BAYESIAN_PLUS_CONFORMAL,
                sample_count=40,
            ),
        ),
        fan_chart=FanChartSpec(
            quantile_levels=(0.05, 0.50, 0.95),
            horizons=(
                HorizonQuantileSet(
                    horizon=horizon,
                    quantiles={"0.05": 8.0, "0.5": 10.0, "0.95": 12.0},
                ),
            ),
        ),
        coverage_diagnostic=ForecastCoverageDiagnostic(
            nominal_coverage=0.9,
            empirical_coverage_by_horizon={horizon: 0.91},
            coverage_gap_by_horizon={horizon: 0.01},
            mean_interval_width_by_horizon={horizon: 4.0},
            sample_count_by_horizon={horizon: 40},
            last_recalibrated_at=generated_at,
        ),
        horizon_policy=HorizonPolicySpec(
            default_method=ForecastCalibrationMethod.BAYESIAN_PLUS_CONFORMAL,
            rules=(
                HorizonPolicyRule(
                    horizon_start=horizon,
                    horizon_end=horizon,
                    diagnostic_state=HorizonDiagnosticState.GREEN,
                    allowed_methods=(ForecastCalibrationMethod.BAYESIAN_PLUS_CONFORMAL,),
                    gate_eligible=True,
                    regime="hybrid_regime_shift",
                ),
            ),
            gate_eligible=True,
        ),
        interval_semantics=ForecastIntervalSemantics.CONFORMALIZED_PREDICTION_INTERVAL,
        calibration_method=ForecastCalibrationMethod.BAYESIAN_PLUS_CONFORMAL,
        nominal_coverage=0.9,
        sample_size_assumption="unit_test_fixture",
        regime_assumption="hybrid recurring regimes and one-off structural breaks",
        regime_model_family=RegimeModelFamily.HYBRID,
        identifiability_status=RegimeIdentifiabilityStatus.IDENTIFIED,
        regime_status=RegimeForecastCalibrationStatus.CALIBRATED,
        regime_count_posterior_ref=_ref("1"),
        break_count_posterior_ref=_ref("2"),
        assignment_posterior_ref=_ref("3"),
        break_posterior_ref=_ref("4"),
        permutation_invariant_regime_map_ref=_ref("5"),
        regime_parameter_summary_ref=_ref("6"),
        transition_summary_ref=_ref("7"),
        predictive_mixture_ref=_ref("8"),
        regime_conditional_forecasts_ref=_ref("9"),
        calibration_slice_ref=_ref("a"),
        break_recovery_curve_ref=_ref("b"),
        shift_type_assessment=ForecastShiftTypeAssessment.STRUCTURAL,
        shift_type_assessment_ref=_ref("c"),
        identifiability_diagnostics_ref=_ref("d"),
        benchmark_status=RegimeBenchmarkStatus.GREEN,
    )
