from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta

from polisyos.core.contracts.runtime import (
    LineageRef,
    QuantityCoverageEntry,
    QuantityCoverageSummary,
    QuantityUncertainty,
    QuantityValue,
    TemporalRef,
    UnitRef,
)


def test_compare_runs_returns_comparison_frame_and_quantity_deltas(runtime_api_env) -> None:
    client = runtime_api_env["client"]
    run_a = runtime_api_env["core_run_id"]
    run_b = runtime_api_env["core_run_id_secondary"]
    response = client.get(
        "/api/v1/runs/compare",
        params={"a": run_a, "b": run_b},
    )

    assert response.status_code == 200
    payload = response.json()
    assert response.headers["X-Temporal-Scope"] == "current"
    assert payload["comparison_frame"]["run_a"] == run_a
    assert payload["comparison_frame"]["run_b"] == run_b
    assert payload["comparison_frame"]["temporal_scope"] is None
    assert payload["comparability"]["status"] in {"compatible", "warning"}
    assert payload["deltas"]

    by_metric = {item["metric_id"]: item for item in payload["deltas"]}
    assert "policy_cost" in by_metric
    policy_cost = by_metric["policy_cost"]
    assert policy_cost["a"]["quantity_class"] == "decision"
    assert policy_cost["b"]["quantity_class"] == "decision"
    assert policy_cost["delta_absolute"]["quantity_class"] == "decision"
    assert policy_cost["delta_absolute"]["lineage"]["summary"]["method"] == "QuantityValue delta"
    assert policy_cost["lineage_delta"]["source_changed"] is True

    by_branch = client.get(
        "/api/v1/runs/compare",
        params={"a": run_a, "b": run_b, "branch": "main"},
    )
    assert by_branch.status_code == 200, by_branch.text
    branch_payload = by_branch.json()
    assert branch_payload["temporal_scope"]["branch"] == "main"
    assert branch_payload["temporal_scope"]["valid_at"] is None
    assert branch_payload["temporal_scope"]["tx_at"] is None
    assert branch_payload["deltas"][0]["a"] == payload["deltas"][0]["a"]
    assert branch_payload["deltas"][0]["b"] == payload["deltas"][0]["b"]


def test_compare_runs_blocks_same_run_without_misleading_deltas(runtime_api_env) -> None:
    client = runtime_api_env["client"]
    run_id = runtime_api_env["core_run_id"]

    response = client.get("/api/v1/runs/compare", params={"a": run_id, "b": run_id})

    assert response.status_code == 200
    payload = response.json()
    assert payload["comparability"]["status"] == "blocked"
    assert "same_run" in payload["comparability"]["blocked_reasons"]
    assert payload["deltas"] == []


def test_compare_runs_keeps_unbound_numeric_shift_descriptive(
    monkeypatch,
    runtime_api_env,
) -> None:
    client = runtime_api_env["client"]
    run_a_id = runtime_api_env["core_run_id"]
    run_b_id = runtime_api_env["core_run_id_secondary"]
    ctx = runtime_api_env["app"].state.runtime_api_ctx
    original_get_run = ctx.run_index.get_run
    source_intervals = {
        "unemployment_rate": ((9.0, 11.0), (13.0, 15.0)),
        "overlapping_measurements": ((9.0, 12.0), (11.0, 15.0)),
    }

    def get_run(run_id):
        run = original_get_run(run_id)
        if run_id == run_a_id:
            return replace(run, details=run.details.model_copy(update={"cell_id": "cell-a"}))
        if run_id == run_b_id:
            return replace(run, details=run.details.model_copy(update={"cell_id": "cell-b"}))
        return run

    def fake_inventory(run):
        is_b = run.run_id == run_b_id
        point = 14.0 if is_b else 10.0
        measurements = [
            QuantityValue(
                point=point,
                unit=UnitRef(code="%", system="ucum", display="percent"),
                metric_id=metric_id,
                label=metric_id.replace("_", " ").capitalize(),
                lineage=LineageRef(
                    id=f"lin_{run.run_id}_{metric_id}",
                    status="verified",
                    freshness="current",
                    summary={"source": run.run_id, "method": "fixture"},
                ),
                uncertainty=QuantityUncertainty(
                    ci_95=right_interval if is_b else left_interval,
                    quantiles={"0.5": 5.0},
                    method="bootstrap",
                    identifiability="estimated",
                ),
                quantity_class="decision",
            )
            for metric_id, (left_interval, right_interval) in source_intervals.items()
        ]
        incompatible = QuantityValue(
            point=2.0 if is_b else 1.0,
            unit=UnitRef(
                code="d" if is_b else "[USD]",
                system="ucum",
                display="days" if is_b else "USD",
            ),
            metric_id="incompatible_metric",
            lineage=LineageRef(
                id=f"lin_{run.run_id}_incompatible_metric",
                status="verified",
                freshness="current",
                summary={"source": run.run_id},
            ),
            quantity_class="decision",
        )
        quantities = [*measurements, incompatible]
        entries = [
            QuantityCoverageEntry(
                path=f"fixture.{quantity.metric_id}",
                quantity_class="decision",
                status="verified",
                lineage_id=quantity.lineage.id,
                metric_id=quantity.metric_id,
            )
            for quantity in quantities
        ]
        return (
            quantities,
            QuantityCoverageSummary(
                total=len(quantities), decision=len(quantities), traced=len(quantities)
            ),
            entries,
        )

    monkeypatch.setattr(ctx.run_index, "get_run", get_run)
    monkeypatch.setattr(
        ctx.compare._lineage,
        "build_quantity_inventory_for_run",
        fake_inventory,
    )

    response = client.get(
        "/api/v1/runs/compare",
        params={"a": run_a_id, "b": run_b_id},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["comparison_frame"]["population"] is None
    assert payload["comparability"]["status"] == "warning"
    warnings = set(payload["comparability"]["warnings"])
    assert {
        "population_not_established",
        "measurement_period_not_established",
        "measurement_method_not_established",
        "desired_direction_not_established",
        "different_cell_scope",
        "incompatible_units:incompatible_metric",
    } <= warnings

    by_metric = {item["metric_id"]: item for item in payload["deltas"]}
    assert by_metric.keys() == source_intervals.keys()
    for metric_id, (left_interval, right_interval) in source_intervals.items():
        delta = by_metric[metric_id]
        assert delta["a"]["uncertainty"]["ci_95"] == list(left_interval)
        assert delta["b"]["uncertainty"]["ci_95"] == list(right_interval)
        assert delta["delta_absolute"]["point"] == 4.0
        assert delta["delta_absolute"]["uncertainty"] is None
        assert delta["delta_distribution"]["mean_shift"] is None
        assert delta["delta_distribution"]["median_shift"] == 0.0
        assert delta["significance"] == "uncertain"
        assert delta["dominance"] == "none"
    assert by_metric["unemployment_rate"]["delta_distribution"]["ci_overlap"] is False
    assert by_metric["overlapping_measurements"]["delta_distribution"]["ci_overlap"] is True


def test_compare_runs_denies_cross_tenant_run(runtime_api_env) -> None:
    client = runtime_api_env["client"]
    response = client.get(
        "/api/v1/runs/compare",
        params={
            "a": runtime_api_env["core_run_id"],
            "b": runtime_api_env["cross_tenant_run_id"],
        },
    )

    assert response.status_code == 403
    assert response.json()["code"] == "run_tenant_mismatch"


def test_compare_candidates_respects_tenant_and_reports_comparability(runtime_api_env) -> None:
    client = runtime_api_env["client"]
    run_id = runtime_api_env["core_run_id"]

    response = client.get(f"/api/v1/runs/{run_id}/compare-candidates")

    assert response.status_code == 200
    payload = response.json()
    candidate_ids = {item["run_id"] for item in payload["candidates"]}
    assert runtime_api_env["core_run_id_secondary"] in candidate_ids
    assert runtime_api_env["cross_tenant_run_id"] not in candidate_ids
    assert all("comparability" in item for item in payload["candidates"])
    assert all(
        item["relation"] in {"baseline", "previous", "recommended"}
        for item in payload["candidates"]
    )


def test_compare_runs_respects_tx_at_for_late_arriving_quantity(
    monkeypatch,
    runtime_api_env,
) -> None:
    client = runtime_api_env["client"]
    run_a_id = runtime_api_env["core_run_id"]
    run_b_id = runtime_api_env["core_run_id_secondary"]
    ctx = runtime_api_env["app"].state.runtime_api_ctx

    capabilities_a = client.get(
        "/api/v1/temporal/capabilities",
        params={"run_id": run_a_id},
    ).json()["capabilities"]
    capabilities_b = client.get(
        "/api/v1/temporal/capabilities",
        params={"run_id": run_b_id},
    ).json()["capabilities"]
    valid_at = min(
        _parse_dt(capabilities_a["valid_range"]["latest"]),
        _parse_dt(capabilities_b["valid_range"]["latest"]),
    )
    early_tx_at = max(
        _parse_dt(capabilities_a["tx_range"]["earliest"]),
        _parse_dt(capabilities_b["tx_range"]["earliest"]),
    )
    late_tx_at = min(
        _parse_dt(capabilities_a["tx_range"]["latest"]),
        _parse_dt(capabilities_b["tx_range"]["latest"]),
    )
    assert early_tx_at < late_tx_at

    compare_path = "/api/v1/runs/compare"
    cursor = {
        "a": run_a_id,
        "b": run_b_id,
        "valid_at": valid_at.isoformat(),
        "tx_at": late_tx_at.isoformat(),
    }
    unknown = client.get(compare_path, params=cursor)
    assert unknown.status_code == 409, unknown.text
    assert unknown.json()["extensions"] == {
        "reason_code": "decision_quantity_source_time_not_established",
        "missing_time_roles": ["tx_at", "valid_at"],
    }
    unknown_candidates = client.get(
        f"/api/v1/runs/{run_a_id}/compare-candidates",
        params={"valid_at": cursor["valid_at"], "tx_at": cursor["tx_at"]},
    )
    assert unknown_candidates.status_code == 409, unknown_candidates.text
    assert unknown_candidates.json()["code"] == "temporal_surface_unsupported"

    read_inventory = ctx.lineage.build_quantity_inventory_for_run
    source_time = TemporalRef(valid_at=valid_at - timedelta(days=1), tx_at=late_tx_at)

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
        ctx.lineage,
        "build_quantity_inventory_for_run",
        inventory_with_fixture_source_time,
    )

    early_response = client.get(
        compare_path,
        params={**cursor, "tx_at": early_tx_at.isoformat()},
    )
    late_response = client.get(compare_path, params=cursor)

    assert early_response.status_code == 200, early_response.text
    assert late_response.status_code == 200, late_response.text
    assert early_response.json()["deltas"] == []
    by_metric = {item["metric_id"]: item for item in late_response.json()["deltas"]}
    policy_cost = by_metric["policy_cost"]
    assert policy_cost["a"]["point"] == policy_cost["b"]["point"] == 100
    assert policy_cost["delta_absolute"]["point"] == 0
    assert (
        policy_cost["a"]["time"] == policy_cost["b"]["time"] == source_time.model_dump(mode="json")
    )
    assert policy_cost["a"]["lineage"]["artifact_ref"]["kind"] == "scientist.decision_packet"


def _parse_dt(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))
