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
    assert response.headers["Cache-Control"] == "no-store"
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


def test_compare_runs_refuses_incompatible_selected_causal_units(runtime_api_env) -> None:
    import logging
    from decimal import Decimal
    from types import SimpleNamespace

    import pytest

    from polisyos.core.artifacts import (
        ArtifactRef,
        FileSystemCAS,
        PutOptions,
        SchemaInfo,
        ensure_ir_artifact_store,
        input_ref_from_artifact_ref,
        load_core_json_artifact,
    )
    from polisyos.core.canon import CanonSpec
    from polisyos.core.contracts.variable_binding import VariableRepresentation
    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.foundry.methods.catalog.causal.did import StandardDifferenceInDifferences
    from polisyos.foundry.methods.catalog.causal.protocols import PanelObservationalData
    from polisyos.foundry.methods.registry import MethodRegistry
    from polisyos.ir.analytics.causal import CausalEffectReport, persist_causal_effect_report
    from polisyos.ir.observation.bundles import (
        OBSERVATION_METHOD_INPUT_KIND,
        OBSERVATION_METHOD_INPUT_SCHEMA_NAME,
        OBSERVATION_METHOD_INPUT_SCHEMA_VERSION,
        ObservationMethodInputEnvelope,
    )
    from polisyos.scientist.compute.job_spec import JobSpec
    from polisyos.scientist.nodes.builtins.simulate.run_causal_evaluation import (
        _run_primary_causal_job,
    )
    from tests._helpers.artifacts import (
        make_variable_semantic_definition,
        put_selected_variable_contract,
    )
    from tests._helpers.runtime_http import _finalize_fixture_run, _record_fixture_owner
    from tests.unit.scientist.nodes import test_decision_packet_node_v3 as packet_owner

    tenant = runtime_api_env["tenant_a"]
    cell = runtime_api_env["cell_a"]
    store = FileSystemCAS(runtime_api_env["cas_root"]).with_ambient_ownership_enforcement()
    client = runtime_api_env["client"]
    registry = runtime_api_env["registry_bundle_ref"]
    method = StandardDifferenceInDifferences
    MethodRegistry.get_instance().register(method, override=True)
    candidates = {}
    with tenant_scope(None, tenant_id=tenant, cell_id=cell):
        trinity = packet_owner._persist_trinity_bundle(store)
        snapshot = packet_owner._persist_data_snapshot(store)
        definitions = {
            kind: make_variable_semantic_definition(store, f"ux06.{kind}")
            for kind in ("mass", "duration")
        }
        for unit, quantity, scale, effect in (
            ("g", "mass", 1.0, 3.0),
            ("kg", "mass", 0.001, 3.0),
            ("s", "duration", 1.0, 7.0),
        ):
            definition, definition_value = definitions[quantity]
            representation = put_selected_variable_contract(
                store,
                VariableRepresentation(
                    representation_id=f"fixture.ux06.{unit}",
                    revision="1",
                    semantic_definition_ref=definition,
                    quantity_kind="outcome",
                    measure_form="absolute",
                    unit_id=unit,
                    scale_to_unit=Decimal("1"),
                    population_ref="fixture.ux06.panel",
                    temporal_granularity="step",
                    time_support="period_average",
                    grain=("panel_unit", "period"),
                    aggregation="identity",
                ),
                inputs=[input_ref_from_artifact_ref(definition, role="semantic_definition")],
            )
            data = PanelObservationalData(
                outcome=[
                    [
                        scale * (10 + row + period + (effect + row - 1) * (row < 3 and period >= 3))
                        for period in range(6)
                    ]
                    for row in range(6)
                ],
                treatment=[1, 1, 1, 0, 0, 0],
                time_treatment=3,
            )
            envelope = ObservationMethodInputEnvelope(
                contract_target={
                    "contract_id": PanelObservationalData.contract_id,
                    "contract_fqn": f"{PanelObservationalData.__module__}.{PanelObservationalData.__name__}",
                },
                contract_payload=data.model_dump(mode="json"),
            )
            source = store.put_json(
                envelope,
                PutOptions(
                    kind=OBSERVATION_METHOD_INPUT_KIND,
                    media_type="application/json",
                    schema=SchemaInfo(
                        name=OBSERVATION_METHOD_INPUT_SCHEMA_NAME,
                        version=OBSERVATION_METHOD_INPUT_SCHEMA_VERSION,
                    ),
                    inputs=[
                        input_ref_from_artifact_ref(representation, role="outcome_representation")
                    ],
                ),
                canon_spec=CanonSpec(forbid_floats=False),
                return_selected_profile=True,
            )
            input_refs = (
                source,
                *(
                    ArtifactRef.model_validate(ref.model_dump(mode="json"))
                    for ref in (
                        representation,
                        definition,
                        *definition_value.definition_evidence_refs,
                    )
                ),
            )
            _record_fixture_owner(store, *input_refs, tenant_id=tenant, cell_id=cell)
            run_id = f"R_ux06_{unit}"
            state = packet_owner.ExperimentState(
                run_id=run_id,
                observational_data_ref=source,
                causal_method_fqn=method.signature.fqn,
            )
            result = _run_primary_causal_job(
                ctx=SimpleNamespace(store=store),
                state=state,
                spec=JobSpec(job_kind="method", method_fqn=method.signature.fqn, seed=731),
                observational_data=data,
            )
            assert not result.issues and result.method_result_ref is not None, result.issues
            _record_fixture_owner(store, result.method_result_ref, tenant_id=tenant, cell_id=cell)
            report = CausalEffectReport.model_validate(
                load_core_json_artifact(store, result.method_result_ref)["report"]
            )
            assert report.point_estimate == pytest.approx(effect * scale)
            source_report = ArtifactRef.model_validate(
                persist_causal_effect_report(
                    ensure_ir_artifact_store(store),
                    report,
                    inputs=[
                        input_ref_from_artifact_ref(
                            result.method_result_ref, role="causal_method_result"
                        )
                    ],
                    return_selected_profile=True,
                ).model_dump(mode="json")
            )
            _record_fixture_owner(store, source_report, tenant_id=tenant, cell_id=cell)
            run = packet_owner.RunContext.start(
                store=store,
                registry_bundle=registry,
                run_id=run_id,
                tenant_id=tenant,
                cell_id=cell,
            )
            packet_state = packet_owner.ExperimentState(
                run_id=run_id,
                inputs={
                    packet_owner.INPUT_TRINITY_BUNDLE_REF: trinity,
                    packet_owner.INPUT_REGISTRY_BUNDLE_REF: registry,
                    packet_owner.INPUT_DATA_SNAPSHOT_REF: snapshot,
                },
                artifacts_index={packet_owner.ARTIFACT_CAUSAL_REPORT_REF: source_report},
            )
            built = packet_owner.BuildDecisionPacketNode().execute(
                packet_owner.ExecutionContext(
                    store=store, run=run, logger=logging.getLogger(run_id)
                ),
                packet_state,
            )
            assert built.status == "ok", built
            [artifact] = built.artifacts
            packet = ArtifactRef.model_validate(artifact.model_dump(mode="json"))
            _record_fixture_owner(store, packet, tenant_id=tenant, cell_id=cell)
            for ref in (packet, source_report, result.method_result_ref, *input_refs):
                run.add_output(ref)
            _finalize_fixture_run(run, tenant_id=tenant, cell_id=cell, status="completed")
            candidates[unit] = (run_id, packet, source_report)

    for unit, (_run_id, packet, _report) in candidates.items():
        response = client.get(
            f"/api/v1/artifacts/{packet.artifact_id}/content",
            params={
                "manifest_profile_sha256": packet.manifest_profile_sha256,
                "candidate_causal_preview": True,
            },
        )
        assert response.status_code == 200, response.text
        view = response.json()["artifact"]
        assert view["manifest_profile_sha256"] == packet.manifest_profile_sha256
        assert (
            view["decision_packet_preview"]["causal"]["outcome_representation"]["unit_id"] == unit
        )

    def compare_to(unit):
        response = client.get(
            "/api/v1/runs/compare",
            params={"a": candidates["g"][0], "b": candidates[unit][0]},
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["comparison_frame"]["metric_set"] == []
        assert payload["comparability"]["status"] == "blocked"
        assert payload["deltas"] == []
        return response, payload["comparability"]["blocked_reasons"]

    incompatible, blockers = compare_to("s")
    assert "no_compatible_metric_units" in blockers
    assert incompatible.headers["Cache-Control"] == "no-store"
    _, blockers = compare_to("kg")
    assert blockers == ["no_overlapping_decision_metrics"]

    report_id = candidates["s"][2].artifact_id.hex
    blob = (
        store.root / "artifacts" / "sha256" / report_id[:2] / report_id[2:4] / f"{report_id}.blob"
    )
    moved = blob.with_suffix(".withdrawn-test")
    blob.rename(moved)
    try:
        _, blockers = compare_to("s")
        assert blockers == ["no_overlapping_decision_metrics"]
    finally:
        moved.rename(blob)
    _, blockers = compare_to("s")
    assert "no_compatible_metric_units" in blockers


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
            return replace(run, details=run.details.model_copy(update={"cell_id": "cell-a"}))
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

    cross_cell_a = replace(
        original_get_run(run_a_id),
        details=original_get_run(run_a_id).details.model_copy(update={"cell_id": "cell-a"}),
    )
    cross_cell_b = replace(
        original_get_run(run_b_id),
        details=original_get_run(run_b_id).details.model_copy(update={"cell_id": "cell-b"}),
    )
    _, cross_cell_comparability, _ = ctx.compare.build_compare(
        run_a=cross_cell_a,
        run_b=cross_cell_b,
        temporal_scope=None,
    )
    assert "different_cell_scope" in cross_cell_comparability.warnings

    def get_cross_cell_run(run_id):
        run = original_get_run(run_id)
        if run_id == run_b_id:
            return replace(run, details=run.details.model_copy(update={"cell_id": "cell-b"}))
        return run

    monkeypatch.setattr(ctx.run_index, "get_run", get_cross_cell_run)
    cross_cell_response = client.get(
        "/api/v1/runs/compare",
        params={"a": run_a_id, "b": run_b_id},
    )
    assert cross_cell_response.status_code == 403
    assert cross_cell_response.json()["code"] == "run_cell_mismatch"


def test_compare_runs_denies_cross_tenant_run(runtime_api_env, tmp_path) -> None:
    """Check both parties can use their own exact views before testing denial."""
    import json

    import pytest

    from polisyos.core.artifacts import ArtifactOwnershipError, FileSystemCAS
    from polisyos.core.run.context import RunContext

    store = FileSystemCAS(runtime_api_env["cas_root"])
    cell = runtime_api_env["cell_a"]
    local = store.for_tenant(runtime_api_env["tenant_a"], cell)
    peer = store.for_tenant(runtime_api_env["tenant_b"], cell)
    index = runtime_api_env["app"].state.runtime_api_ctx.run_index
    secondary_id = runtime_api_env["core_run_id_secondary"]
    peer_id = runtime_api_env["cross_tenant_run_id"]
    (local_ref,) = index.get_run(secondary_id).details.root_artifacts
    (peer_ref,) = index.get_run(peer_id).details.root_artifacts
    assert local_ref.manifest_profile_sha256 and peer_ref.manifest_profile_sha256
    assert local_ref.artifact_id != peer_ref.artifact_id
    assert json.loads(local.get_bytes(local_ref))["run_id"] == secondary_id
    assert json.loads(peer.get_bytes(peer_ref))["run_id"] == peer_id
    with pytest.raises(ArtifactOwnershipError):
        peer.get_bytes(local_ref)
    with pytest.raises(ArtifactOwnershipError):
        local.get_bytes(peer_ref)

    refused = tmp_path / "unadmitted"
    with pytest.raises(ArtifactOwnershipError):
        RunContext.start(
            store,
            runtime_api_env["registry_bundle_ref"],
            run_dir=refused,
            tenant_id=runtime_api_env["tenant_b"],
            cell_id=cell,
        )
    assert not refused.exists()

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
    assert payload["ranking_scope"] == "page"
    assert response.headers["Cache-Control"] == "no-store"
    assert run_id not in candidate_ids
    assert payload["page"]["count"] == len(candidate_ids)
    assert payload["page"]["total"] >= len(candidate_ids)
    invalid = client.get(f"/api/v1/runs/{run_id}/compare-candidates", params={"cursor": "1"})
    assert invalid.status_code == 400
    assert invalid.json()["code"] == "run_list_cursor_invalid"
    assert invalid.headers["Cache-Control"] == "no-store"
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
