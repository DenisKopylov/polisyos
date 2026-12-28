from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

import polisyos.runtime.http.services.temporal as temporal_service_module
from polisyos.core.contracts.runtime import (
    LineageRef,
    QuantityCoverageEntry,
    QuantityValue,
    RunDetails,
    RunTimelineEvent,
    RunTimelineSummary,
    RunTimelineView,
    TemporalEventPoint,
    TemporalRef,
    TemporalScope,
    UnitRef,
)
from polisyos.runtime.http.services.temporal import (
    TemporalService,
    TimeSourceConsistencyAuditProjection,
    build_time_source_consistency_audit_projection,
)
from polisyos.runtime.quality.authority import (
    TIME_SOURCE_CONSISTENCY_PRODUCER_REF,
    TIME_SOURCE_CONSISTENCY_PROJECTION_KIND,
    TIME_SOURCE_CONSISTENCY_PROJECTION_SCOPE,
    TIME_SOURCE_CONSISTENT_DISPOSITION,
)


def _parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def test_temporal_capabilities_expose_supported_surfaces_and_ranges(runtime_api_env) -> None:
    client = runtime_api_env["client"]
    run_id = runtime_api_env["core_run_id"]

    response = client.get("/api/v1/temporal/capabilities", params={"run_id": run_id})

    assert response.status_code == 200
    capabilities = response.json()["capabilities"]
    assert capabilities["run_id"] == run_id
    assert capabilities["valid_range"]["earliest"]
    assert capabilities["valid_range"]["latest"]
    assert capabilities["tx_range"]["latest"]
    observed = client.get(f"/api/v1/runs/{run_id}")
    timeline = client.get(f"/api/v1/runs/{run_id}/timeline")
    assert observed.status_code == 200, observed.text
    assert timeline.status_code == 200, timeline.text
    details = observed.json()["run"]
    trace = timeline.json()["timeline"]["events"]
    observed_timestamps = {
        f"{run_id}:trace:{event['index']}": event["timestamp"]
        for event in trace
        if event["timestamp"] is not None
    }
    assert observed_timestamps
    observed_timestamps.update(
        {f"{run_id}:start": details["started_at"], f"{run_id}:finish": details["finished_at"]}
    )
    points = capabilities["event_points"]
    assert {point["id"]: point["timestamp"] for point in points} == observed_timestamps
    assert all(point["observed"] for point in points)
    assert all(point["valid_at"] is None and point["tx_at"] is None for point in points)

    surfaces = {item["surface"]: item for item in capabilities["surfaces"]}
    assert surfaces["run_details"]["supported"] is True
    assert surfaces["run_timeline"]["supported"] is True
    assert surfaces["run_lineage"]["supported"] is True
    assert surfaces["run_quantities"]["supported"] is True
    assert surfaces["run_agents"]["supported"] is False
    assert surfaces["run_agents"]["reason_code"] == "temporal_surface_unsupported"
    assert all(
        point in points
        for surface in surfaces.values()
        for point in surface["nearest_event_points"]
    )

    context = runtime_api_env["app"].state.runtime_api_ctx
    indexed = context.run_index.get_run(run_id)
    without_run_time = replace(
        indexed,
        details=indexed.details.model_copy(update={"started_at": None, "finished_at": None}),
    )
    fallback_service = TemporalService()
    scoped = fallback_service.build_capabilities(run=without_run_time)
    global_scope = fallback_service.build_capabilities()
    assert [point.id for point in scoped.event_points] == [f"{run_id}:now"]
    assert [point.id for point in global_scope.event_points] == ["now"]
    for view in (scoped, global_scope):
        (point,) = view.event_points
        assert point.kind == "now"
        assert point.observed is True
        assert point.valid_at is None and point.tx_at is None
        assert view.valid_range.earliest <= point.timestamp <= view.valid_range.latest
        assert view.tx_range.earliest <= point.timestamp <= view.tx_range.latest


def test_temporal_capabilities_preserve_explicitly_supplied_event_time_roles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    temporal = TemporalService()
    observation = datetime(2026, 4, 16, 12, tzinfo=UTC)
    sourced = TemporalEventPoint(
        id="policy-source-transition",
        timestamp=observation,
        kind="policy_change",
        label="Recorded policy transition",
        valid_at=observation - timedelta(days=1),
        tx_at=observation - timedelta(hours=1),
    )
    monkeypatch.setattr(temporal, "_event_points_for_run", lambda _run: [sourced])

    capabilities = temporal.build_capabilities()
    assert capabilities.event_points == [sourced]
    assert capabilities.default_scope.valid_at == observation
    assert capabilities.default_scope.valid_at != sourced.valid_at
    assert all(surface.nearest_event_points == [sourced] for surface in capabilities.surfaces)


def test_temporal_capabilities_include_events_after_the_previous_preview_boundary() -> None:
    base = datetime(2026, 6, 16, 12, 5, 11, tzinfo=UTC)
    events = [
        RunTimelineEvent(
            index=index,
            timestamp=base + timedelta(seconds=index),
            phase="fixture",
            event="late_evidence" if index == 204 else "node_completed",
        )
        for index in range(205)
    ]
    timeline_service = SimpleNamespace(
        build_for_run=lambda _run: SimpleNamespace(timeline=SimpleNamespace(events=events))
    )
    run = SimpleNamespace(
        run_id="long-run",
        details=SimpleNamespace(started_at=base, finished_at=base + timedelta(seconds=205)),
    )

    capabilities = TemporalService(timeline_service=timeline_service).build_capabilities(run=run)

    points = {point.id: point for point in capabilities.event_points}
    assert len(points) == 207  # 205 trace events plus run start and finish
    assert "long-run:trace:199" in points
    assert "long-run:trace:200" in points
    assert points["long-run:trace:204"].kind == "late_evidence"


def test_run_temporal_scope_is_echoed_in_supported_surfaces(runtime_api_env) -> None:
    client = runtime_api_env["client"]
    run_id = runtime_api_env["core_run_id"]
    secondary_id = runtime_api_env["core_run_id_secondary"]

    def latest_cursor(source_run_id: str) -> dict[str, str]:
        capabilities = client.get(
            "/api/v1/temporal/capabilities", params={"run_id": source_run_id}
        ).json()["capabilities"]
        return {
            "valid_at": capabilities["valid_range"]["latest"],
            "tx_at": capabilities["tx_range"]["latest"],
            "branch": "main",
        }

    primary = f"/api/v1/runs/{run_id}"
    secondary_lineage = f"/api/v1/runs/{secondary_id}/lineage"
    primary_cursor = latest_cursor(run_id)
    for path, cursor in (
        (primary, primary_cursor),
        (f"{primary}/timeline", primary_cursor),
        (secondary_lineage, latest_cursor(secondary_id)),
    ):
        response = client.get(path, params=cursor)
        assert response.status_code == 200, response.text
        assert response.headers["x-temporal-scope"] != "current"
        assert response.headers["etag"].startswith('W/"temporal-')
        scope = response.json()["temporal_scope"]
        assert scope["branch"] == "main"
        assert _parse_iso(scope["valid_at"]) == _parse_iso(cursor["valid_at"])
        assert _parse_iso(scope["tx_at"]) == _parse_iso(cursor["tx_at"])

    branch_selector = {"branch": "main"}
    for path in (
        primary,
        f"{primary}/timeline",
        secondary_lineage,
        f"{primary}/quantities",
        f"{primary}/fabric-decision-data",
    ):
        branch = client.get(path, params=branch_selector)
        assert branch.status_code == 200, branch.text
        scope = branch.json()["temporal_scope"]
        assert scope["branch"] == "main"
        assert scope["valid_at"] is None
        assert scope["tx_at"] is None

    for cursor in (primary_cursor, branch_selector):
        denied = client.get(f"{primary}/lineage", params=cursor)
        assert denied.status_code == 409, denied.text
        assert denied.json()["code"] == "authority_surface_admission_blocked"
        decision = denied.json()["extensions"]["authority_surface_decision"]
        assert decision["authority_boundary_ref"] == "boundary-runtime-api-secret-lineage-refusal"

    quantities = client.get(f"{primary}/quantities", params=primary_cursor)
    assert quantities.status_code == 409, quantities.text
    assert quantities.json()["code"] == "temporal_surface_unsupported"
    assert quantities.json()["extensions"] == {
        "reason_code": "decision_quantity_source_time_not_established",
        "missing_time_roles": ["tx_at", "valid_at"],
    }


def test_run_temporal_shorthand_maps_to_valid_at(runtime_api_env) -> None:
    client = runtime_api_env["client"]
    run_id = runtime_api_env["core_run_id"]
    capabilities = client.get(
        "/api/v1/temporal/capabilities",
        params={"run_id": run_id},
    ).json()["capabilities"]
    valid_at = capabilities["valid_range"]["latest"]
    latest_tx_at = capabilities["tx_range"]["latest"]

    response = client.get(f"/api/v1/runs/{run_id}", params={"t": valid_at})

    assert response.status_code == 200
    temporal_scope = response.json()["temporal_scope"]
    assert _parse_iso(temporal_scope["valid_at"]) == _parse_iso(valid_at)
    assert temporal_scope["tx_at"]
    assert _parse_iso(temporal_scope["tx_at"]) >= _parse_iso(latest_tx_at)

    snapshot = client.get(f"/api/v1/runs/{run_id}", params={"snapshot_id": "run-fixture-snapshot"})
    assert snapshot.status_code == 200, snapshot.text
    snapshot_scope = snapshot.json()["temporal_scope"]
    assert snapshot_scope["snapshot_id"] == "run-fixture-snapshot"
    assert _parse_iso(snapshot_scope["valid_at"]) >= _parse_iso(valid_at)
    assert _parse_iso(snapshot_scope["tx_at"]) >= _parse_iso(latest_tx_at)


def test_temporal_scope_projects_runtime_state_without_naked_echo() -> None:
    service = TemporalService()
    base = datetime(2026, 4, 15, 12, tzinfo=UTC)
    scope = TemporalScope(valid_at=base + timedelta(seconds=1), tx_at=base + timedelta(seconds=1))

    projected_run = service.project_run_details(
        RunDetails(
            run_id="run_temporal",
            source_kind="core_run",
            status="completed",
            started_at=base,
            finished_at=base + timedelta(seconds=10),
            duration_ms=10_000,
        ),
        scope,
    )
    assert projected_run.status == "running"
    assert projected_run.finished_at is None
    assert projected_run.duration_ms == 1_000

    projected_timeline = service.project_timeline(
        RunTimelineView(
            run_id="run_temporal",
            source_kind="core_run",
            summary=RunTimelineSummary(run_id="run_temporal", total_events=2),
            events=[
                RunTimelineEvent(
                    index=0,
                    timestamp=base,
                    phase="core",
                    event="RUN_STARTED",
                ),
                RunTimelineEvent(
                    index=1,
                    timestamp=base + timedelta(seconds=2),
                    phase="core",
                    event="RUN_FINALIZED",
                ),
            ],
        ),
        scope,
    )
    assert projected_timeline.summary.total_events == 1
    assert [event.event for event in projected_timeline.events] == ["RUN_STARTED"]
    assert "temporal_scope_applied" in projected_timeline.notes

    unit = UnitRef(code="1", system="ucum", display="value")
    lineage = LineageRef(id="lin_metric", status="verified")
    quantities, coverage, entries = service.project_quantities(
        [
            QuantityValue(
                point=1.0,
                unit=unit,
                metric_id="known_metric",
                lineage=lineage,
                time=TemporalRef(valid_at=base, tx_at=base),
            ),
            QuantityValue(
                point=2.0,
                unit=unit,
                metric_id="future_metric",
                lineage=lineage,
                time=TemporalRef(
                    valid_at=base + timedelta(seconds=3),
                    tx_at=base + timedelta(seconds=3),
                ),
            ),
        ],
        [
            QuantityCoverageEntry(
                path="known_metric",
                quantity_class="decision",
                status="verified",
                metric_id="known_metric",
            ),
            QuantityCoverageEntry(
                path="future_metric",
                quantity_class="decision",
                status="verified",
                metric_id="future_metric",
            ),
        ],
        scope,
    )
    assert [quantity.metric_id for quantity in quantities] == ["known_metric"]
    assert [entry.metric_id for entry in entries] == ["known_metric"]
    assert coverage.total == 1


def test_time_source_consistency_projection_marks_stale_catalog_inconsistent() -> None:
    catalog_time = datetime(2026, 1, 15, 10, 5, 7, tzinfo=UTC)
    run_time = datetime(2026, 6, 16, 12, 5, 11, tzinfo=UTC)

    audit = build_time_source_consistency_audit_projection(
        catalog_watermark=catalog_time,
        source_observed_at=run_time,
        source_published_at=catalog_time,
        source_updated_at=run_time,
        ingested_at=run_time,
        effective_time=run_time,
        legal_valid_time=run_time,
        transaction_time=run_time,
        as_of_time=run_time,
        replay_time=run_time,
        run_started_at=run_time,
        run_finished_at=run_time + timedelta(seconds=5),
        node_started_at=run_time,
        node_finished_at=run_time + timedelta(seconds=1),
        retention_or_expiry=run_time + timedelta(days=30),
    )

    assert audit.mismatch_disposition == "inconsistent"


def test_time_source_consistency_projection_blocks_legal_time_for_owner_review() -> None:
    base = datetime(2026, 6, 16, 12, 5, 11, tzinfo=UTC)

    audit = build_time_source_consistency_audit_projection(
        catalog_watermark=base,
        source_observed_at=base,
        source_published_at=base,
        source_updated_at=base,
        ingested_at=base,
        effective_time=base,
        legal_valid_time=base + timedelta(days=1),
        transaction_time=base,
        as_of_time=base,
        replay_time=base,
        run_started_at=base,
        run_finished_at=base + timedelta(seconds=5),
        node_started_at=base,
        node_finished_at=base + timedelta(seconds=1),
        retention_or_expiry=base + timedelta(days=30),
    )

    assert audit.mismatch_disposition == "blocked_for_owner_review"


def test_time_source_consistency_projection_uses_authority_owned_pass_contract() -> None:
    base = datetime(2026, 6, 16, 12, 5, 11, tzinfo=UTC)

    audit = build_time_source_consistency_audit_projection(
        catalog_watermark=base,
        source_observed_at=base,
        source_published_at=base,
        source_updated_at=base,
        ingested_at=base,
        effective_time=base,
        legal_valid_time=base,
        transaction_time=base,
        as_of_time=base,
        replay_time=base,
        run_started_at=base,
        run_finished_at=base + timedelta(seconds=5),
        node_started_at=base,
        node_finished_at=base + timedelta(seconds=1),
        retention_or_expiry=base + timedelta(days=30),
    )

    assert isinstance(audit, TimeSourceConsistencyAuditProjection)
    assert audit.projection_kind == TIME_SOURCE_CONSISTENCY_PROJECTION_KIND
    assert audit.producer_ref == TIME_SOURCE_CONSISTENCY_PRODUCER_REF
    assert audit.projection_scope == TIME_SOURCE_CONSISTENCY_PROJECTION_SCOPE
    assert audit.mismatch_disposition == TIME_SOURCE_CONSISTENT_DISPOSITION


def test_time_source_consistency_projection_marks_missing_roles_insufficient() -> None:
    audit = build_time_source_consistency_audit_projection()

    assert audit.mismatch_disposition == "insufficient_evidence"


@pytest.mark.parametrize(
    "unknown_disposition",
    ["admitted", "renamed_consistent", "CONSISTENT", " consistent "],
)
def test_time_source_consistency_projection_rejects_unknown_disposition(
    unknown_disposition: str,
) -> None:
    base = build_time_source_consistency_audit_projection().model_dump(mode="json")
    base["mismatch_disposition"] = unknown_disposition

    with pytest.raises(ValidationError):
        TimeSourceConsistencyAuditProjection.model_validate(base)


def test_time_source_consistency_projection_has_no_legacy_model_or_builder_alias() -> None:
    assert not hasattr(temporal_service_module, "TimeSourceEnvelopeAudit")
    assert not hasattr(temporal_service_module, "build_time_source_envelope_audit")


def test_temporal_scope_conflict_returns_422(runtime_api_env) -> None:
    client = runtime_api_env["client"]
    run_id = runtime_api_env["core_run_id"]

    response = client.get(
        f"/api/v1/runs/{run_id}",
        params={
            "valid_at": "2026-01-01T00:00:00Z",
            "t": "2026-01-02T00:00:00Z",
        },
    )

    assert response.status_code == 422
    assert response.json()["code"] == "temporal_scope_conflict"


def test_temporal_scope_out_of_range_returns_typed_payload(runtime_api_env) -> None:
    client = runtime_api_env["client"]
    run_id = runtime_api_env["core_run_id"]

    response = client.get(
        f"/api/v1/runs/{run_id}/timeline",
        params={"valid_at": "1999-01-01T00:00:00Z"},
    )

    assert response.status_code == 422
    payload = response.json()
    assert payload["code"] == "temporal_scope_out_of_range"
    assert payload["extensions"]["valid_range"]["earliest"]
    assert payload["extensions"]["tx_range"]["latest"]
    nearby = payload["extensions"]["nearest_event_points"]
    assert nearby
    assert all(point["valid_at"] is None and point["tx_at"] is None for point in nearby)


def test_unsupported_temporal_surface_fails_closed(runtime_api_env) -> None:
    client = runtime_api_env["client"]
    run_id = runtime_api_env["core_run_id"]
    valid_at = client.get(
        "/api/v1/temporal/capabilities",
        params={"run_id": run_id},
    ).json()["capabilities"]["valid_range"]["latest"]

    response = client.get(
        f"/api/v1/runs/{run_id}/agents",
        params={"valid_at": valid_at},
    )

    assert response.status_code == 409
    assert response.json()["code"] == "temporal_surface_unsupported"
