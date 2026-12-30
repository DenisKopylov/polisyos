from __future__ import annotations

import json
import time
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

import polisyos.core.artifacts.store as cas_store_module
from polisyos.core.artifacts import ArtifactID, ArtifactIntegrityError
from polisyos.core.artifacts.manifest import ArtifactRef, SchemaInfo
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.artifacts.write_contract import ArtifactWriteOptions
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts.decision_validity import EpochValidityGateNonReceipt
from polisyos.core.contracts.runtime import (
    LineageRef,
    QuantityCoverageEntry,
    QuantityValue,
    TemporalRef,
    TemporalScope,
    UnitRef,
)
from polisyos.core.security.cell import CellSpec, CellTier
from polisyos.core.security.identity import PolicyOSRole
from polisyos.runtime.http.errors import RuntimeHTTPError
from polisyos.runtime.http.services import temporal as temporal_runtime
from polisyos.runtime.http.services.temporal import TemporalService
from polisyos.runtime.quality import derived_observations as derived_observations_runtime
from polisyos.runtime.quality import epoch_validity_cascade as epoch_validity_runtime
from polisyos.runtime.quality.epoch_staleness_projection import (
    EpochInheritanceRecomputeProjectionReader,
    compile_epoch_staleness_projection,
)
from polisyos.runtime.quality.epoch_validity_cascade import (
    EpochTransitionSigningNonReceipt,
    NoEpochTransitionSigningAuthority,
)
from polisyos.runtime.quality.semantic_epoch import SemanticEpochService
from polisyos.scientist.governance.continuous.invalidation import (
    EvidenceValidityEvent,
    governance_event_from_evidence_validity,
    persist_evidence_validity_event,
)
from polisyos.scientist.governance.continuous.monitors import (
    GOVERNANCE_MONITOR_EVENT_KIND,
    GOVERNANCE_MONITOR_EVENT_SCHEMA_NAME,
    GOVERNANCE_MONITOR_EVENT_SCHEMA_VERSION,
    GovernanceMonitorEvent,
    IncidentPerturbation,
    persist_governance_monitor_event,
)
from tests._helpers.runtime_http import _record_fixture_owner, _runtime_api_tenant_scope
from tests.unit.runtime.http.test_runtime_api_authz import (
    _AllowOPA,
    _build_secure_client,
    _claims,
    _fixture_bearer,
)


@pytest.fixture
def runtime_api_env(tmp_path: Path, pytestconfig: pytest.Config, monkeypatch: pytest.MonkeyPatch):
    """Use one registered cell for both the seeded run and authenticated readers."""
    from tests._helpers.runtime_http import (
        build_runtime_api_env_with_fixture_catalog,
        close_runtime_api_env,
    )

    cell = CellSpec(tier=CellTier.SHARED, region="us-gov-west-1", max_tenants=50)
    env = build_runtime_api_env_with_fixture_catalog(
        tmp_path,
        include_test_client=True,
        app_kwargs={"repo_root": pytestconfig.rootpath.resolve(strict=True)},
        monkeypatch=monkeypatch,
        cell_id=cell.cell_id,
    )
    env["test_registered_cell"] = cell
    try:
        yield env
    finally:
        close_runtime_api_env(env)


from tests.unit.runtime.quality.test_derived_observations import (
    _epoch_recompute_fixture,
    _EpochRecomputeFixture,
    _produce_epoch_recompute,
)


def _digest(seed: str) -> str:
    import hashlib

    return "sha256:" + hashlib.sha256(seed.encode("utf-8")).hexdigest()


def _absence_projection(*, run_id: str, scope: TemporalScope, observed_at: datetime):
    query_ref = _digest(f"{run_id}:query")
    subject_ref = ArtifactRef(
        artifact_id=_digest(f"{run_id}:subject"),
        kind="scientist.decision_packet",
        media_type="application/json",
    )
    return compile_epoch_staleness_projection(
        run_id=run_id,
        decision_packet_ref=subject_ref,
        temporal_scope=scope,
        requested_query_context_ref=query_ref,
        owner_as_of=None,
        observed_at=observed_at,
        epoch_gate=EpochValidityGateNonReceipt(
            status="not_established",
            code="policy_admission_missing",
            subject_ref=subject_ref,
            requested_query_context_ref=query_ref,
        ),
        transition=EpochTransitionSigningNonReceipt(
            status="not_established",
            code="epoch_transition_signer_not_established",
            predicate_class="not_established",
        ),
    )


def _review_client(
    runtime_api_env,
    *,
    bearer_suffix: str,
    raise_server_exceptions: bool = False,
    cell_spec: CellSpec | None = None,
):
    bearer = _fixture_bearer(bearer_suffix)
    client, cell, provider = _build_secure_client(
        runtime_api_env,
        opa_client=_AllowOPA(),
        claims_by_token={},
        raise_server_exceptions=raise_server_exceptions,
        cell_spec=cell_spec,
    )
    provider.put_claim(
        bearer,
        _claims(
            tenant_id=runtime_api_env["tenant_a"],
            cell_id=cell.cell_id,
            jti=f"jwt-{bearer_suffix}",
            roles=frozenset({PolicyOSRole.ANALYST}),
        ),
    )
    return client, bearer, cell


@dataclass(frozen=True)
class _TemporalRecomputeSetup:
    run: SimpleNamespace
    scope: TemporalScope
    requested_query_context_ref: str
    fixture: _EpochRecomputeFixture
    persisted: derived_observations_runtime.PersistedEpochInheritanceRecomputeReceipt
    temporal: TemporalService


def _temporal_recompute_setup(
    tmp_path: Path,
    *,
    run_id: str,
) -> _TemporalRecomputeSetup:
    run = SimpleNamespace(run_id=run_id, decision_packet_ref=None)
    scope = TemporalScope(valid_at=datetime(2026, 8, 30, tzinfo=UTC))
    scope_payload = {
        "run_id": run.run_id,
        "decision_packet_ref": None,
        "temporal_scope": scope.model_dump(mode="json"),
    }
    scope_ref = temporal_runtime._semantic_digest(
        "polisyos.runtime.epoch-staleness.scope.v1",
        scope_payload,
    )
    requested_cutoff_ref = temporal_runtime._semantic_digest(
        "polisyos.runtime.epoch-staleness.run-cutoff.v1",
        {"run_id": run.run_id},
    )
    requested_query_context_ref = temporal_runtime._semantic_digest(
        "polisyos.runtime.epoch-staleness.query.v1",
        {
            **scope_payload,
            "scope_ref": scope_ref,
            "requested_cutoff_ref": requested_cutoff_ref,
        },
    )
    fixture = _epoch_recompute_fixture(
        tmp_path,
        authority_purpose="decision_validity",
    )
    transition_payload = fixture.transition.model_dump(
        mode="python",
        exclude={"transition_content_hash"},
    )
    transition_payload["requested_query_context_ref"] = requested_query_context_ref
    transition = epoch_validity_runtime.EpochValidityTransitionArtifact(
        **transition_payload,
        transition_content_hash=epoch_validity_runtime._semantic_hash(
            "polisyos.epoch.validity-transition.v1",
            transition_payload,
        ),
    )
    transition_ref = fixture.store.put_bytes(
        epoch_validity_runtime._canonical_bytes(transition),
        epoch_validity_runtime._epoch_transition_artifact_write_options(),
    )
    rebound = replace(
        fixture,
        transition=transition,
        transition_ref=transition_ref,
        query_ref=requested_query_context_ref,
    )
    persisted = _produce_epoch_recompute(rebound)
    temporal = TemporalService(
        artifact_store=fixture.store,
        semantic_epoch_service=SemanticEpochService.for_unallocated_policy_query(
            artifact_store=fixture.store
        ),
        transition_signing_authority=NoEpochTransitionSigningAuthority(),
    )
    return _TemporalRecomputeSetup(
        run=run,
        scope=scope,
        requested_query_context_ref=requested_query_context_ref,
        fixture=rebound,
        persisted=persisted,
        temporal=temporal,
    )


def test_fabric_decision_data_route_wraps_unscoped_decision_values(runtime_api_env) -> None:
    client = runtime_api_env["client"]
    run_id = runtime_api_env["core_run_id"]

    response = client.get(f"/api/v1/runs/{run_id}/fabric-decision-data")

    assert response.status_code == 200
    assert response.headers["x-temporal-scope"] == "current"
    payload = response.json()
    assert payload["temporal_scope"] is None
    assert payload["coverage"]["naked_decision_values"] == 0
    assert payload["coverage"]["decision"] >= 1
    assert payload["decision_data"]
    for item in payload["decision_data"]:
        assert item["kind"] == "quantity"
        assert set(item) >= {
            "value",
            "source_contract",
            "quality",
            "lineage",
            "access",
            "time",
            "replay",
            "gaps",
        }
        assert item["time"]["valid_at"] is None
        assert item["time"]["tx_at"] is None
        assert item["source_contract"] == {
            "id": "worldbank.wdi.generic",
            "version": "1.1.0",
        }
        assert item["quality"]["status"] in {"passed", "warning", "failed", "unknown_quality"}
        assert item["lineage"]["compact_summary_ref"].startswith("/api/v1/lineage/")
        assert item["lineage"]["full_graph_ref"].endswith("?view=full")
        assert item["lineage"]["raw_evidence_refs"]
        assert set(item["lineage"]["export_links"]) == {"openlineage", "prov"}


def test_decision_packet_quantities_keep_lifecycle_time_out_of_source_roles(
    runtime_api_env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The selected packet retains its numbers independently of its run lifetime."""
    client, bearer, cell = _review_client(
        runtime_api_env,
        bearer_suffix="fabric-decision-data-unscoped-time",
        raise_server_exceptions=True,
    )
    run_id = runtime_api_env["core_run_id"]
    run_path = f"/api/v1/runs/{run_id}"
    headers = {
        "Authorization": f"Bearer {bearer}",
        "X-Tenant-ID": runtime_api_env["tenant_a"],
    }
    fixture_context = runtime_api_env["app"].state.runtime_container.runtime_api_context
    fixture_run = fixture_context.run_index.get_run(run_id)
    with _runtime_api_tenant_scope(runtime_api_env):
        selected = fixture_context.lineage.selected_decision_packet_ref_for_run(fixture_run)
        assert selected is not None
    selected_ref, _provenance = selected
    _record_fixture_owner(
        fixture_context.store,
        selected_ref,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=cell.cell_id,
        runtime_api_env=runtime_api_env,
    )

    with client:
        details = client.get(run_path, headers=headers)
        timeline = client.get(f"{run_path}/timeline", headers=headers)
        quantities = client.get(f"{run_path}/quantities", headers=headers)
        original = client.get(f"{run_path}/fabric-decision-data", headers=headers)
        assert details.status_code == 200, details.text
        assert timeline.status_code == 200, timeline.text
        assert quantities.status_code == 200, quantities.text
        assert original.status_code == 200, original.text
        run = details.json()["run"]
        event_times = {
            event["event"]: event["timestamp"]
            for event in timeline.json()["timeline"]["events"]
            if event["event"] in {"RUN_STARTED", "RUN_FINALIZED"}
        }
        assert event_times == {
            "RUN_STARTED": run["started_at"],
            "RUN_FINALIZED": run["finished_at"],
        }
        cursor = {
            "valid_at": run["started_at"],
            "tx_at": run["finished_at"],
            "branch": "main",
        }
        for suffix in ("quantities", "fabric-decision-data"):
            historical = client.get(f"{run_path}/{suffix}", headers=headers, params=cursor)
            assert historical.status_code == 409, historical.text
            problem = historical.json()
            assert problem["code"] == "temporal_surface_unsupported"
            assert problem["extensions"]["reason_code"] == (
                "decision_quantity_source_time_not_established"
            )
            assert problem["extensions"]["missing_time_roles"] == ["tx_at", "valid_at"]

        context = client.app.state.runtime_container.runtime_api_context
        get_run = context.run_index.get_run
        indexed = get_run(run_id)
        assert indexed.decision_packet_ref is not None
        assert indexed.details.started_at is not None
        assert indexed.details.finished_at is not None
        without_run_time = replace(
            indexed,
            details=indexed.details.model_copy(update={"started_at": None, "finished_at": None}),
        )
        monkeypatch.setattr(
            context.run_index,
            "get_run",
            lambda selected_id: without_run_time if selected_id == run_id else get_run(selected_id),
        )
        missing = client.get(f"{run_path}/fabric-decision-data", headers=headers)

    assert missing.status_code == 200, missing.text
    original_payload = original.json()
    missing_payload = missing.json()
    inventory = quantities.json()
    assert inventory["temporal_scope"] is None
    assert original_payload["temporal_scope"] is None
    assert missing_payload["temporal_scope"] is None
    assert inventory["meta"]["generated_at"]
    assert missing_payload["meta"]["generated_at"]
    decisions = {
        row["metric_id"]: row
        for row in inventory["quantities"]
        if row["quantity_class"] == "decision"
    }
    assert decisions
    assert original_payload["decision_data"] == missing_payload["decision_data"]
    assert len(decisions) == len(original_payload["decision_data"])
    for wrapped in original_payload["decision_data"]:
        quantity = decisions[wrapped["value"]["metric_id"]]
        assert wrapped["value"]["point"] == quantity["point"]
        assert wrapped["lineage"]["id"] == quantity["lineage"]["id"]
        assert wrapped["lineage"]["artifact_ref"] == quantity["lineage"]["artifact_ref"]
        assert quantity["lineage"]["artifact_ref"] == selected_ref.model_dump(mode="json")
        assert quantity["time"] is None
        assert wrapped["time"]["valid_at"] is None
        assert wrapped["time"]["tx_at"] is None


def test_historical_quantity_projection_requires_each_selected_packet_time_role() -> None:
    temporal = TemporalService()
    packet = ArtifactRef(
        artifact_id=_digest("decision-packet"),
        kind="scientist.decision_packet",
        media_type="application/json",
        manifest_profile_sha256=_digest("decision-packet-profile"),
    )
    bound_time = TemporalRef(
        valid_at=datetime(2026, 4, 15, 12, tzinfo=UTC),
        tx_at=datetime(2026, 4, 16, 9, 20, tzinfo=UTC),
    )
    decision = QuantityValue(
        point=17,
        unit=UnitRef(code="1"),
        lineage=LineageRef(id="decision", status="verified", artifact_ref=packet),
        time=bound_time,
    )
    telemetry = decision.model_copy(update={"quantity_class": "telemetry", "time": None})
    timeless = decision.model_copy(
        update={
            "lineage": decision.lineage.model_copy(
                update={"artifact_ref": packet.model_copy(update={"kind": "fabric.fact"})}
            ),
            "time": None,
        }
    )
    entries = [
        QuantityCoverageEntry(path="decision", quantity_class="decision", status="verified"),
        QuantityCoverageEntry(path="telemetry", quantity_class="telemetry", status="verified"),
        QuantityCoverageEntry(path="timeless", quantity_class="decision", status="verified"),
    ]
    cursor = TemporalScope(valid_at=bound_time.valid_at, tx_at=bound_time.tx_at)

    visible, summary, selected = temporal.project_quantities(
        [decision, telemetry, timeless], entries, cursor
    )
    assert visible == [decision, telemetry, timeless]
    assert selected == entries
    assert summary.decision == 2

    early_cutoff = datetime(2026, 4, 14, 12, tzinfo=UTC)
    for clock in ("valid_at", "tx_at"):
        earlier = cursor.model_copy(update={clock: early_cutoff})
        visible, summary, selected = temporal.project_quantities(
            [decision, telemetry, timeless], entries, earlier
        )
        assert visible == [telemetry, timeless]
        assert selected == entries[1:]
        assert summary.decision == 1

        missing_time = bound_time.model_copy(update={clock: None})
        missing_decision = decision.model_copy(update={"time": missing_time})
        with pytest.raises(RuntimeHTTPError) as error:
            temporal.project_quantities([missing_decision], entries[:1], cursor)
        assert error.value.status_code == 409
        assert error.value.code == "temporal_surface_unsupported"
        assert error.value.extensions == {
            "reason_code": "decision_quantity_source_time_not_established",
            "missing_time_roles": [clock],
        }


def test_runtime_batches_quality_and_trust_refs_without_n_plus_one(runtime_api_env) -> None:
    container = runtime_api_env["app"].state.runtime_container
    ctx = container.runtime_api_context
    run = ctx.run_index.get_run(runtime_api_env["core_run_id"])

    with _runtime_api_tenant_scope(runtime_api_env):
        decision_data, coverage = ctx.lineage.build_fabric_decision_data_for_run(run)
    quality_refs = ctx.lineage.build_quality_refs_batch(decision_data)
    trust_refs = ctx.lineage.build_trust_refs_batch(decision_data)

    assert coverage.decision == len(decision_data)
    assert set(quality_refs) == {item.id for item in decision_data}
    assert set(trust_refs) == {item.id for item in decision_data}
    assert all(ref.status == "passed" for ref in quality_refs.values())
    assert all(
        {"quality", "lineage", "access", "replay", "time"} <= set(row)
        for row in trust_refs.values()
    )


def test_fabric_trust_metadata_is_stable_for_same_valid_time_and_different_tx_time(
    runtime_api_env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    container = runtime_api_env["app"].state.runtime_container
    ctx = container.runtime_api_context
    run = ctx.run_index.get_run(runtime_api_env["core_run_id"])
    valid_at = datetime(2026, 4, 15, 12, tzinfo=UTC)
    early_scope = TemporalScope(
        valid_at=valid_at,
        tx_at=datetime(2026, 4, 16, 9, 20, tzinfo=UTC),
        branch="main",
    )
    late_scope = TemporalScope(
        valid_at=valid_at,
        tx_at=datetime(2026, 4, 26, 10, tzinfo=UTC),
        branch="main",
    )
    source_time = TemporalRef(
        valid_at=datetime(2026, 4, 14, 8, tzinfo=UTC),
        tx_at=datetime(2026, 4, 16, 8, tzinfo=UTC),
    )
    read_inventory = ctx.lineage.build_quantity_inventory_for_run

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
        ctx.lineage, "build_quantity_inventory_for_run", inventory_with_fixture_source_time
    )

    with _runtime_api_tenant_scope(runtime_api_env):
        early_data, _early_coverage = ctx.lineage.build_fabric_decision_data_for_run(
            run,
            temporal_scope=early_scope,
        )
        late_data, _late_coverage = ctx.lineage.build_fabric_decision_data_for_run(
            run,
            temporal_scope=late_scope,
        )
    early_trust = ctx.lineage.build_trust_refs_batch(early_data)
    late_trust = ctx.lineage.build_trust_refs_batch(late_data)

    assert early_data and late_data
    assert {item.id for item in early_data} == {item.id for item in late_data}
    for item_id in early_trust:
        assert early_trust[item_id]["time"]["valid_at"] == late_trust[item_id]["time"]["valid_at"]
        assert (
            early_trust[item_id]["time"]["valid_at"]
            == early_scope.model_dump(mode="json")["valid_at"]
        )
        assert early_trust[item_id]["time"]["tx_at"] != late_trust[item_id]["time"]["tx_at"]
        assert early_trust[item_id]["quality"]["status"] == late_trust[item_id]["quality"]["status"]
        assert early_trust[item_id]["lineage"]["id"] == late_trust[item_id]["lineage"]["id"]


def test_temporal_capabilities_include_fabric_decision_data_surface(runtime_api_env) -> None:
    client = runtime_api_env["client"]
    run_id = runtime_api_env["core_run_id"]

    response = client.get("/api/v1/temporal/capabilities", params={"run_id": run_id})

    assert response.status_code == 200
    capabilities = response.json()["capabilities"]
    surfaces = {item["surface"]: item for item in capabilities["surfaces"]}
    assert surfaces["run_fabric_decision_data"]["supported"] is True
    assert capabilities["branch_support"] is True
    assert capabilities["snapshot_support"] is True
    assert capabilities["graph_temporal_scope"] == "partial"
    assert "world.world_facts" in capabilities["supported_tables"]


def test_epoch_staleness_route_invokes_canonical_temporal_service(
    runtime_api_env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Changing the service result must change the route, even with markers fixed."""

    client, bearer, _cell = _review_client(
        runtime_api_env,
        bearer_suffix="epoch-staleness-service-dispatch",
        raise_server_exceptions=True,
    )
    run_id = runtime_api_env["core_run_id"]
    calls: list[tuple[str, TemporalScope]] = []

    def project(*, run, scope: TemporalScope, observed_at: datetime):
        calls.append((run.run_id, scope))
        return _absence_projection(run_id=run.run_id, scope=scope, observed_at=observed_at)

    with client:
        temporal = client.app.state.runtime_container.runtime_api_context.temporal
        monkeypatch.setattr(
            temporal,
            "build_epoch_staleness_projection",
            project,
            raising=False,
        )
        response = client.get(
            f"/api/v1/temporal/runs/{run_id}/epoch-staleness",
            headers={
                "Authorization": f"Bearer {bearer}",
                "X-Tenant-ID": runtime_api_env["tenant_a"],
            },
            params={"branch": "review-branch"},
        )

    assert response.status_code == 200
    assert calls == [(run_id, TemporalScope(branch="review-branch"))]
    assert response.json()["projection"]["temporal_scope"]["branch"] == "review-branch"


def test_epoch_staleness_route_renders_real_declared_absences_as_usable_state(
    runtime_api_env,
) -> None:
    client, bearer, _cell = _review_client(
        runtime_api_env,
        bearer_suffix="epoch-staleness-declared-absence",
    )
    run_id = runtime_api_env["core_run_id"]

    with client:
        response = client.get(
            f"/api/v1/temporal/runs/{run_id}/epoch-staleness",
            headers={
                "Authorization": f"Bearer {bearer}",
                "X-Tenant-ID": runtime_api_env["tenant_a"],
            },
        )

    assert response.status_code == 200
    projection = response.json()["projection"]
    assert projection["status"] == "not_established"
    assert projection["owner_as_of"] is None
    assert projection["owner_time_reason"] == "owner_time_not_established"
    assert projection["open_world_risk"]["promotion_frozen"] is True
    assert projection["fixture_only"] is False
    institutional = projection["institutional_absences"]
    engineering = projection["engineering_absences"]
    assert {row["title"] for row in institutional} == {"Authority not appointed"}
    assert {row["refusal_code"] for row in institutional} == {
        "policy_admission_missing",
        "epoch_transition_signer_not_established",
    }
    assert all(row["appointment_is_closure_precondition"] is False for row in institutional)
    assert all("MACHINE" in row["inspectable_capabilities"] for row in institutional)
    assert engineering == []


def test_temporal_service_exact_reads_completed_recompute_at_requested_coordinate(
    tmp_path: Path,
) -> None:
    """A persisted owner receipt changes only its exact dependency recompute status."""

    setup = _temporal_recompute_setup(tmp_path, run_id="run-exact-recompute")
    projection = setup.temporal.build_epoch_staleness_projection(
        run=setup.run,
        scope=setup.scope,
        observed_at=datetime(2026, 8, 30, 12, tzinfo=UTC),
    )

    assert projection.status == "not_established"
    assert projection.current_epoch_ref is None
    assert projection.decision_validity_status is None
    assert projection.revalidation_required is False
    assert projection.engineering_absences == ()
    assert {row.refusal_code for row in projection.institutional_absences} == {
        "policy_admission_missing",
        "epoch_transition_signer_not_established",
    }
    assert len(projection.dependencies) == 1
    dependency = projection.dependencies[0]
    assert dependency.disposition == setup.fixture.disposition
    assert dependency.source_classes == ()
    assert dependency.advisory_event_refs == ()
    assert dependency.owner_evidence_refs == ()
    recompute = dependency.recompute
    assert recompute.status == "completed"
    assert recompute.predicate_provenance == "recomputed"
    assert recompute.evidence_ref == setup.persisted.receipt_artifact_ref
    assert recompute.evidence_content_hash == setup.persisted.receipt_content_hash
    assert "derived_recompute_status_not_established" not in projection.limitations

    other_coordinate = setup.temporal.build_epoch_staleness_projection(
        run=setup.run,
        scope=TemporalScope(valid_at=datetime(2026, 8, 31, tzinfo=UTC)),
        observed_at=datetime(2026, 8, 31, 12, tzinfo=UTC),
    )
    assert other_coordinate.dependencies == ()
    assert other_coordinate.current_epoch_ref is None
    assert other_coordinate.decision_validity_status is None
    assert other_coordinate.revalidation_required is False
    assert "derived_recompute_status_not_established" in other_coordinate.limitations


def test_epoch_recompute_reader_uses_kind_inventory_with_legacy_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep exact receipt selection while avoiding unrelated CAS payload scans."""
    setup = _temporal_recompute_setup(tmp_path, run_id="run-kind-inventory-recompute")
    store = setup.fixture.store
    reader = EpochInheritanceRecomputeProjectionReader(artifact_store=store)
    original_snapshot = store.manifest_inventory_snapshot
    original_iter = store.iter_artifact_ids
    snapshots = []
    iterator_calls = []

    def record_snapshot(*, kind: str):
        snapshot = original_snapshot(kind=kind)
        snapshots.append(snapshot)
        return snapshot

    def record_iter():
        iterator_calls.append(True)
        return original_iter()

    monkeypatch.setattr(store, "manifest_inventory_snapshot", record_snapshot)
    monkeypatch.setattr(store, "iter_artifact_ids", record_iter)

    exact = reader.resolve(
        requested_query_context_ref=setup.requested_query_context_ref,
        authority_purpose="decision_validity",
    )
    mismatched = reader.resolve(
        requested_query_context_ref=_digest("different-recompute-coordinate"),
        authority_purpose="decision_validity",
    )

    assert exact.complete is True
    assert len(exact.receipts) == 1
    assert mismatched.complete is False
    assert mismatched.receipts == {}
    assert mismatched.recomputes == {}
    assert [snapshot.verdict for snapshot in snapshots] == ["pass", "pass"]
    assert all(
        len([entry for entry in snapshot.entries if type(entry.artifact_ref) is ArtifactID]) == 1
        for snapshot in snapshots
    )
    assert all(
        any(type(entry.artifact_ref) is not ArtifactID for entry in snapshot.entries)
        for snapshot in snapshots
    )
    assert all(
        entry.manifest.kind == derived_observations_runtime.EPOCH_INHERITANCE_RECOMPUTE_RECEIPT_KIND
        for snapshot in snapshots
        for entry in snapshot.entries
    )
    assert iterator_calls == []

    class LegacyArtifactStore:
        """Delegate the old store surface while omitting the optional inventory port."""

        def __getattr__(self, name: str):
            if name == "manifest_inventory_snapshot":
                raise AttributeError(name)
            return getattr(store, name)

    legacy = EpochInheritanceRecomputeProjectionReader(
        artifact_store=LegacyArtifactStore(),  # type: ignore[arg-type]
    ).resolve(
        requested_query_context_ref=setup.requested_query_context_ref,
        authority_purpose="decision_validity",
    )
    assert legacy == exact
    assert iterator_calls == [True]

    for verdict in ("fail", "UNRUN"):
        with monkeypatch.context() as scoped:
            scoped.setattr(
                store,
                "manifest_inventory_snapshot",
                lambda *, kind, selected_verdict=verdict: replace(
                    original_snapshot(kind=kind),
                    verdict=selected_verdict,
                    reason="test_inventory_not_established",
                ),
            )
            scoped.setattr(
                store,
                "iter_artifact_ids",
                lambda: pytest.fail("an unavailable present snapshot must not retry full scan"),
            )
            with pytest.raises(
                ArtifactIntegrityError,
                match="manifest_inventory_not_established",
            ):
                reader.resolve(
                    requested_query_context_ref=setup.requested_query_context_ref,
                    authority_purpose="decision_validity",
                )

    valid_snapshot = original_snapshot(
        kind=derived_observations_runtime.EPOCH_INHERITANCE_RECOMPUTE_RECEIPT_KIND
    )
    selected_index = next(
        index
        for index, entry in enumerate(valid_snapshot.entries)
        if type(entry.artifact_ref) is ArtifactID
    )
    selected_entry = valid_snapshot.entries[selected_index]
    mismatched_entry = replace(
        selected_entry,
        artifact_ref=ArtifactID.model_validate(_digest("wrong-recompute-default-id")),
    )
    mismatched_entries = list(valid_snapshot.entries)
    mismatched_entries[selected_index] = mismatched_entry
    mismatched_snapshot = replace(valid_snapshot, entries=tuple(mismatched_entries))

    with monkeypatch.context() as scoped:
        scoped.setattr(
            store,
            "manifest_inventory_snapshot",
            lambda *, kind: mismatched_snapshot,
        )
        scoped.setattr(
            store,
            "get_manifest",
            lambda *_args, **_kwargs: pytest.fail(
                "a mismatched default artifact ID must fail before owner reads"
            ),
        )
        scoped.setattr(
            store,
            "get_bytes",
            lambda *_args, **_kwargs: pytest.fail(
                "a mismatched default artifact ID must fail before payload reads"
            ),
        )
        with pytest.raises(
            ArtifactIntegrityError,
            match="manifest_inventory_entry_identity_invalid",
        ):
            reader.resolve(
                requested_query_context_ref=setup.requested_query_context_ref,
                authority_purpose="decision_validity",
            )


def test_temporal_monitor_kind_inventory_preserves_legacy_results_and_skips_unrelated_payloads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Use stable kind metadata while still verifying the selected monitor payload."""
    setup = _temporal_recompute_setup(tmp_path, run_id="run-monitor-kind-inventory")
    store = setup.fixture.store
    temporal = setup.temporal
    packet_ref = ArtifactRef(
        artifact_id=_digest("monitor-kind-inventory-packet"),
        kind="scientist.decision_packet",
        media_type="application/json",
    )
    incident_ref = ArtifactRef(
        artifact_id=_digest("monitor-kind-inventory-incident"),
        kind="scientist.incident_report",
        media_type="application/json",
    )
    persisted = persist_governance_monitor_event(
        store,
        GovernanceMonitorEvent(
            event_id="monitor-kind-inventory-positive",
            decision_packet_ref=packet_ref,
            event_type="incident",
            severity="warning",
            affected_claim_ids=["claim-monitor-kind-inventory"],
            reason="A locally persisted owner event for the selected packet.",
            perturbation=IncidentPerturbation(incident_report_ref=incident_ref),
            advisory_posture="review_required",
        ),
    )
    source_blob_hex = str(setup.fixture.transition_ref.artifact_id).removeprefix("sha256:")
    streamed_blob_hexes: dict[str, list[str]] = {"legacy": [], "candidate": []}
    current_mode = ["legacy"]
    inventory_results = []
    iterator_modes: list[str] = []
    selected_payload_bytes: dict[str, int] = {"legacy": 0, "candidate": 0}

    stream_type = cas_store_module._VerifiedCASMemberStream
    original_stream_read = stream_type.read
    original_inventory = store.manifest_inventory_snapshot
    original_iterator = store.iter_artifact_ids
    original_get_bytes = store.get_bytes

    def count_stream_read(stream, size: int = -1) -> bytes:
        payload = original_stream_read(stream, size)
        if payload and stream._member.endswith(".blob"):
            member_hex = stream._member.rsplit("/", maxsplit=1)[-1].split(".", maxsplit=1)[0]
            streamed_blob_hexes[current_mode[0]].append(member_hex)
        return payload

    def record_inventory(*, kind: str):
        snapshot = original_inventory(kind=kind)
        inventory_results.append((kind, snapshot))
        return snapshot

    def record_iterator():
        iterator_modes.append(current_mode[0])
        return original_iterator()

    def count_selected_payload(ref):
        payload = original_get_bytes(ref)
        selected_payload_bytes[current_mode[0]] += len(payload)
        return payload

    class LegacyArtifactStore:
        """Expose the older store protocol without the optional inventory method."""

        def __getattr__(self, name: str):
            if name == "manifest_inventory_snapshot":
                raise AttributeError(name)
            return getattr(store, name)

    monkeypatch.setattr(stream_type, "read", count_stream_read)
    monkeypatch.setattr(store, "manifest_inventory_snapshot", record_inventory)
    monkeypatch.setattr(store, "iter_artifact_ids", record_iterator)
    monkeypatch.setattr(store, "get_bytes", count_selected_payload)

    monkeypatch.setattr(temporal, "_artifact_store", LegacyArtifactStore())
    legacy = temporal._monitor_events_for_packet(packet_ref)
    current_mode[0] = "candidate"
    monkeypatch.setattr(temporal, "_artifact_store", store)
    candidate = temporal._monitor_events_for_packet(packet_ref)

    assert legacy == candidate == (persisted,)
    assert len(inventory_results) == 1
    kind, snapshot = inventory_results[0]
    assert kind == GOVERNANCE_MONITOR_EVENT_KIND
    assert snapshot.verdict == "pass"
    assert sum(type(entry.artifact_ref) is ArtifactID for entry in snapshot.entries) == 1
    assert any(type(entry.artifact_ref) is ArtifactRef for entry in snapshot.entries)
    assert iterator_modes == ["legacy"]
    assert selected_payload_bytes["legacy"] == selected_payload_bytes["candidate"]
    assert source_blob_hex in streamed_blob_hexes["legacy"]
    assert source_blob_hex not in streamed_blob_hexes["candidate"]


def test_temporal_service_rejects_corrupt_same_coordinate_recompute_receipt(
    tmp_path: Path,
) -> None:
    setup = _temporal_recompute_setup(tmp_path, run_id="run-corrupt-recompute")
    blob_path, _ = setup.fixture.store._paths(setup.persisted.receipt_artifact_ref.artifact_id)
    blob_path.write_bytes(blob_path.read_bytes() + b"corrupt")

    with pytest.raises(RuntimeHTTPError) as exc_info:
        setup.temporal.build_epoch_staleness_projection(
            run=setup.run,
            scope=setup.scope,
            observed_at=datetime(2026, 8, 30, 12, tzinfo=UTC),
        )

    assert exc_info.value.status_code == 422
    assert exc_info.value.code == "epoch_staleness_recompute_receipt_invalid"


def test_temporal_service_rejects_ambiguous_same_coordinate_recompute_receipts(
    tmp_path: Path,
) -> None:
    setup = _temporal_recompute_setup(tmp_path, run_id="run-ambiguous-recompute")
    transition_payload = setup.fixture.transition.model_dump(
        mode="python",
        exclude={"transition_content_hash"},
    )
    transition_payload["current_epoch_ref"] = _digest("ambiguous-current-epoch")
    transition = epoch_validity_runtime.EpochValidityTransitionArtifact(
        **transition_payload,
        transition_content_hash=epoch_validity_runtime._semantic_hash(
            "polisyos.epoch.validity-transition.v1",
            transition_payload,
        ),
    )
    transition_ref = setup.fixture.store.put_bytes(
        epoch_validity_runtime._canonical_bytes(transition),
        epoch_validity_runtime._epoch_transition_artifact_write_options(),
    )
    _produce_epoch_recompute(
        replace(
            setup.fixture,
            transition=transition,
            transition_ref=transition_ref,
        )
    )

    with pytest.raises(RuntimeHTTPError) as exc_info:
        setup.temporal.build_epoch_staleness_projection(
            run=setup.run,
            scope=setup.scope,
            observed_at=datetime(2026, 8, 30, 12, tzinfo=UTC),
        )

    assert exc_info.value.status_code == 422
    assert exc_info.value.code == "epoch_staleness_recompute_receipt_invalid"


def test_epoch_staleness_route_requires_review_and_exact_run_tenant(
    runtime_api_env,
) -> None:
    client, cell, provider = _build_secure_client(
        runtime_api_env,
        opa_client=_AllowOPA(),
        claims_by_token={},
        raise_server_exceptions=False,
    )
    reviewer_bearer = _fixture_bearer("epoch-staleness-reviewer")
    viewer_bearer = _fixture_bearer("epoch-staleness-viewer")
    cross_tenant_bearer = _fixture_bearer("epoch-staleness-cross-tenant")
    provider.put_claim(
        reviewer_bearer,
        _claims(
            tenant_id=runtime_api_env["tenant_a"],
            cell_id=cell.cell_id,
            jti="jwt-epoch-staleness-reviewer",
            roles=frozenset({PolicyOSRole.ANALYST}),
        ),
    )
    provider.put_claim(
        viewer_bearer,
        _claims(
            tenant_id=runtime_api_env["tenant_a"],
            cell_id=cell.cell_id,
            jti="jwt-epoch-staleness-viewer",
            roles=frozenset({PolicyOSRole.VIEWER}),
        ),
    )
    provider.put_claim(
        cross_tenant_bearer,
        _claims(
            tenant_id=runtime_api_env["tenant_b"],
            cell_id=cell.cell_id,
            jti="jwt-epoch-staleness-cross-tenant",
            roles=frozenset({PolicyOSRole.ANALYST}),
        ),
    )
    path = f"/api/v1/temporal/runs/{runtime_api_env['core_run_id']}/epoch-staleness"

    with client:
        reviewer = client.get(
            path,
            headers={
                "Authorization": f"Bearer {reviewer_bearer}",
                "X-Tenant-ID": runtime_api_env["tenant_a"],
            },
        )
        viewer = client.get(
            path,
            headers={
                "Authorization": f"Bearer {viewer_bearer}",
                "X-Tenant-ID": runtime_api_env["tenant_a"],
            },
        )
        cross_tenant = client.get(
            path,
            headers={
                "Authorization": f"Bearer {cross_tenant_bearer}",
                "X-Tenant-ID": runtime_api_env["tenant_b"],
            },
        )

    assert reviewer.status_code == 200, reviewer.text
    assert viewer.status_code == 403
    assert viewer.json()["code"] == "action_permission_denied"
    assert cross_tenant.status_code == 403
    assert cross_tenant.json()["code"] == "authorization_binding_run_tenant_mismatch"


def test_epoch_staleness_route_rejects_malformed_owner_artifact(
    runtime_api_env,
) -> None:
    client, bearer, cell = _review_client(
        runtime_api_env,
        bearer_suffix="epoch-staleness-malformed-monitor",
    )
    store = FileSystemCAS(runtime_api_env["cas_root"])
    malformed_ref = store.put_json(
        {"schema_version": "1.0", "event_id": "present-but-incomplete"},
        ArtifactWriteOptions(
            kind=GOVERNANCE_MONITOR_EVENT_KIND,
            media_type="application/json",
            schema=SchemaInfo(
                name=GOVERNANCE_MONITOR_EVENT_SCHEMA_NAME,
                version=GOVERNANCE_MONITOR_EVENT_SCHEMA_VERSION,
            ),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
    )
    store.record_artifact_owner(
        malformed_ref.artifact_id,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=cell.cell_id,
        writer="tests.ds18.malformed-monitor",
    )

    with client:
        response = client.get(
            f"/api/v1/temporal/runs/{runtime_api_env['core_run_id']}/epoch-staleness",
            headers={
                "Authorization": f"Bearer {bearer}",
                "X-Tenant-ID": runtime_api_env["tenant_a"],
            },
        )

    assert response.status_code == 422, response.text
    assert response.headers["content-type"].startswith("application/problem+json")
    assert response.json()["code"] == "epoch_staleness_monitor_artifact_invalid"


def test_epoch_staleness_route_replay_pin_excludes_server_observation_time(
    runtime_api_env,
) -> None:
    client, bearer, _cell = _review_client(
        runtime_api_env,
        bearer_suffix="epoch-staleness-replay",
    )
    path = f"/api/v1/temporal/runs/{runtime_api_env['core_run_id']}/epoch-staleness"
    headers = {
        "Authorization": f"Bearer {bearer}",
        "X-Tenant-ID": runtime_api_env["tenant_a"],
    }

    with client:
        first = client.get(path, headers=headers)
        projection_hash = first.headers["x-policyos-export-projection-hash"]
        replay = client.get(
            path,
            headers=headers,
            params={"export_projection_hash": projection_hash},
        )
        stale_pin = client.get(
            path,
            headers=headers,
            params={"export_projection_hash": "sha256:" + "0" * 64},
        )

    assert first.status_code == 200
    assert replay.status_code == 200
    assert replay.headers["x-policyos-export-projection-hash"] == projection_hash
    assert first.json()["projection"]["observed_at"] != replay.json()["projection"]["observed_at"]
    assert (
        first.json()["projection"]["projection_semantic_hash"]
        == replay.json()["projection"]["projection_semantic_hash"]
    )
    assert stale_pin.status_code == 409
    assert stale_pin.json()["code"] == "export_replay_pin_mismatch"


@pytest.mark.parametrize("event_class", ["correction", "retraction"])
def test_epoch_staleness_uses_correction_arrival_for_historical_replay(
    runtime_api_env, event_class, tmp_path: Path
) -> None:
    """A late validity event changes the current route and preserves prior knowledge."""
    run_id = runtime_api_env["core_run_id"]
    path = f"/api/v1/temporal/runs/{run_id}/epoch-staleness"
    client, bearer, cell = _review_client(
        runtime_api_env, bearer_suffix="epoch-staleness-late-correction"
    )
    headers = {
        "Authorization": f"Bearer {bearer}",
        "X-Tenant-ID": runtime_api_env["tenant_a"],
    }
    with client:
        current_before = client.get(path, headers=headers)
        assert current_before.status_code == 200, current_before.text
        tx_cutoff = datetime.now(UTC)
        occurred_at = tx_cutoff - timedelta(minutes=1)
        historical_scope = {"tx_at": tx_cutoff.isoformat()}
        historical_before = client.get(path, headers=headers, params=historical_scope)
        assert historical_before.status_code == 200, historical_before.text

    store = FileSystemCAS(runtime_api_env["cas_root"])
    packet_ref = ArtifactRef.model_validate(
        current_before.json()["projection"]["decision_packet_ref"]
    )

    def input_artifact(kind: str, result: str) -> ArtifactRef:
        return store.put_json(
            {"result": result},
            ArtifactWriteOptions(kind=kind, media_type="application/json"),
            canon_spec=CanonSpec(forbid_floats=False),
        )

    # CAS manifests retain whole seconds. Record the source event on a later tick.
    next_tick = tx_cutoff.replace(microsecond=0) + timedelta(seconds=1)
    remaining = (next_tick - datetime.now(UTC)).total_seconds()
    if remaining > 0:
        time.sleep(remaining)
    replacements = (
        (input_artifact("scientist.evidence_line", "corrected observation: 8"),)
        if event_class == "correction"
        else ()
    )
    validity_event = persist_evidence_validity_event(
        store,
        EvidenceValidityEvent(
            event_id=f"late-reported-{event_class}",
            event_class=event_class,
            source_event_ref=input_artifact("fabric.source_event", f"source issued {event_class}"),
            evidence_line_ref=input_artifact("scientist.evidence_line", "original observation: 10"),
            claim_ref=input_artifact("scientist.claim_record", "supported value: 10"),
            claim_id="claim-late-correction",
            publication_ref=packet_ref,
            reason=f"Source {event_class} changes the deciding evidence.",
            replacement_refs=replacements,
            logic_relation="changed",
            occurred_at=occurred_at,
        ),
    )
    monitor = persist_governance_monitor_event(
        store, governance_event_from_evidence_validity(persisted=validity_event)
    )
    retained_at = store.get_manifest(monitor.event_ref).created_at
    assert occurred_at < retained_at
    assert tx_cutoff < retained_at
    _record_fixture_owner(
        store,
        monitor.event_ref,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=cell.cell_id,
    )

    # Reopen the ordinary app and backing store with the same tenant and cell.
    fresh, fresh_bearer, _ = _review_client(
        runtime_api_env, bearer_suffix="epoch-staleness-late-correction-reopen", cell_spec=cell
    )
    headers["Authorization"] = f"Bearer {fresh_bearer}"
    current_pin = current_before.headers["x-policyos-export-projection-hash"]
    old_pin = historical_before.headers["x-policyos-export-projection-hash"]
    with fresh:
        history = fresh.get(
            path, headers=headers, params={**historical_scope, "export_projection_hash": old_pin}
        )
        current = fresh.get(path, headers=headers)
        stale = fresh.get(path, headers=headers, params={"export_projection_hash": current_pin})

    assert history.status_code == 200, history.text
    assert history.headers["x-policyos-export-projection-hash"] == old_pin
    assert history.json()["projection"]["perturbations"] == []
    assert current.status_code == 200, current.text
    assert current.headers["x-policyos-export-projection-hash"] != current_pin
    current_projection = current.json()["projection"]
    assert current_projection["status"] == "not_established"
    assert current_projection["open_world_risk"]["promotion_frozen"] is True
    (event,) = current_projection["perturbations"]
    assert event["source_class"] == event_class
    assert event["event_ref"]["artifact_id"] == str(monitor.event_ref.artifact_id)
    assert event["advisory_posture"] == "review_required"
    assert (stale.status_code, stale.json()["code"]) == (409, "export_replay_pin_mismatch")
    (tmp_path / f"temporal-{event_class}-replay.json").write_text(
        json.dumps(
            {
                "validity_event_ref": validity_event.event_ref.model_dump(mode="json"),
                "monitor_event_ref": monitor.event_ref.model_dump(mode="json"),
                "occurred_at": occurred_at.isoformat(),
                "retained_at": retained_at.isoformat(),
                "historical_cutoff": tx_cutoff.isoformat(),
                "historical_response": history.json(),
                "current_response": current.json(),
                "stale_pin_status": stale.status_code,
                "stale_pin_code": stale.json()["code"],
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )


def test_epoch_staleness_semantics_do_not_substitute_server_read_time(
    tmp_path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    temporal = TemporalService(
        artifact_store=store,
        semantic_epoch_service=SemanticEpochService.for_unallocated_policy_query(
            artifact_store=store
        ),
        transition_signing_authority=NoEpochTransitionSigningAuthority(),
    )
    run = SimpleNamespace(run_id="run-time-role-proof", decision_packet_ref=None)
    scope = TemporalScope(branch="same-owner-state")

    first = temporal.build_epoch_staleness_projection(
        run=run,
        scope=scope,
        observed_at=datetime(2026, 8, 28, 8, 0, tzinfo=UTC),
    )
    second = temporal.build_epoch_staleness_projection(
        run=run,
        scope=scope,
        observed_at=datetime(2026, 8, 28, 9, 0, tzinfo=UTC),
    )

    assert first.observed_at != second.observed_at
    assert first.owner_as_of is None and second.owner_as_of is None
    assert first.projection_semantic_hash == second.projection_semantic_hash


@pytest.mark.parametrize("distinct_native_context", [False, True], ids=["legacy", "native"])
def test_epoch_staleness_http_reads_exact_enrolled_signed_transition(
    runtime_api_env, tmp_path, monkeypatch, distinct_native_context: bool
):
    """A completed canonical transition changes the native projection for its exact scoped run."""
    from polisyos.core.contracts.decision_validity import (
        DecisionBasisSection,
        DecisionDependencyKind,
        DecisionDependencyRef,
        DecisionTriggerRecord,
        DecisionTriggerType,
        DecisionValidityEnvelope,
        DecisionValidityEvaluation,
        DecisionValidityStatus,
    )
    from polisyos.core.registry import build_default_registry_bundle
    from polisyos.core.run.context import RunContext
    from polisyos.core.security import tenant_scope
    from polisyos.runtime.quality.epoch_deployment import EpochStalenessReadSelection
    from polisyos.runtime.quality.epoch_transition_verification import (
        configure_epoch_decision_validity_owner,
    )
    from tests.unit.runtime.quality.test_epoch_source_boundary import _query as source_cut_query
    from tests.unit.runtime.quality.test_epoch_transition_origin import _producer_fixture
    from tests.unit.runtime.quality.test_epoch_validity_cascade import _epoch_scope

    client, bearer, cell = _review_client(
        runtime_api_env, bearer_suffix="epoch-staleness-exact-source-transition"
    )
    tenant = runtime_api_env["tenant_a"]
    headers = {"Authorization": f"Bearer {bearer}", "X-Tenant-ID": tenant}
    run_id = "epoch-source-staleness-current"
    path = f"/api/v1/temporal/runs/{run_id}/epoch-staleness"
    authority_purpose = "decision_validity_epoch_transition"

    with client:
        container = client.app.state.runtime_container
        context = container.runtime_api_context
        owner = container.decision_validity_service
        with tenant_scope(None, tenant_id=tenant, cell_id=cell.cell_id):
            store = owner._store
            target = store.put_bytes(
                b"owned source result used by the simulated decision",
                ArtifactWriteOptions(
                    kind="test.epoch_target", media_type="application/octet-stream"
                ),
                return_selected_profile=True,
            )
            envelope = DecisionValidityEnvelope(
                decision_lineage_key=run_id,
                policy_fingerprint="metered-source-evaluation",
                knowledge_basis=DecisionBasisSection(
                    dependencies=[
                        DecisionDependencyRef(
                            key=str(target.artifact_id),
                            kind=DecisionDependencyKind.SEMANTIC_EPOCH,
                            artifact_id=str(target.artifact_id),
                        ),
                    ],
                ),
            )
            baseline = DecisionValidityEvaluation(
                decision_lineage_key=run_id,
                status=DecisionValidityStatus.ACTIVE,
            )
            packet = store.put_json(
                {
                    "schema_version": "3.4",
                    "run_id": run_id,
                    "decision_validity_envelope": envelope.model_dump(mode="json"),
                    "decision_validity_baseline": baseline.model_dump(mode="json"),
                },
                ArtifactWriteOptions(
                    kind="scientist.decision_packet", media_type="application/json"
                ),
                return_selected_profile=True,
            )
            owner.register_decision_packet(
                packet_ref=str(packet.artifact_id),
                envelope=envelope,
                baseline=baseline,
                selected_packet_ref=packet,
            )
            bundle = build_default_registry_bundle(store, return_selected_profile=True)
            run = RunContext.start(
                store=store,
                registry_bundle=bundle.bundle_ref,
                run_dir=context.core_runs_root / run_id,
                run_id=run_id,
                tenant_id=tenant,
                cell_id=cell.cell_id,
            )
            run.add_output(packet)
            _record_fixture_owner(
                store, run.finalize(status="completed"), tenant_id=tenant, cell_id=cell.cell_id
            )
        context.run_index.refresh(force=True)

        before = client.get(path, headers=headers)
        assert before.status_code == 200, before.text
        old = before.json()["projection"]
        assert old["status"] == "not_established"
        served_context = old["requested_query_context_ref"]

        with tenant_scope(None, tenant_id=tenant, cell_id=cell.cell_id):
            native_query = None
            if distinct_native_context:
                observed = datetime(2025, 1, 1, tzinfo=UTC)
                native_query = source_cut_query(
                    store, _epoch_scope(), retrieved=observed, committed=observed
                )
                assert native_query.requested_query_context_ref != served_context
            producer, origins, _profiles, history, _signed, kwargs = _producer_fixture(
                tmp_path,
                store=store,
                authority_purpose=authority_purpose,
                disposition="invalidate",
                targets=(target,),
                requested_query_context_ref=served_context if native_query is None else None,
                native_query=native_query,
            )
            result = producer.produce_and_persist(**kwargs)
            if native_query is not None:
                assert (
                    result.requested_query_context_ref == native_query.requested_query_context_ref
                )
            transition = result.transition_artifact_ref
            verifier = configure_epoch_decision_validity_owner(owner=owner, origins=origins)
            precompletion_witness = {}
            save_receipt = owner._state.save_epoch_receipt

            def observe_cas_before_owner_record(receipt, *, receipt_artifact_ref, **kwargs):
                assert owner._state.load_epoch_receipt(receipt.batch_id) is None
                precompletion_witness["ref"] = receipt_artifact_ref
                precompletion_witness["raw"] = store.get_bytes(receipt_artifact_ref)
                precompletion_witness["cutoff"] = datetime.now(UTC)
                assert (
                    store.get_manifest(receipt_artifact_ref).created_at
                    < (precompletion_witness["cutoff"])
                )
                return save_receipt(receipt, receipt_artifact_ref=receipt_artifact_ref, **kwargs)

            with monkeypatch.context() as observer:
                observer.setattr(
                    owner._state, "save_epoch_receipt", observe_cas_before_owner_record
                )
                completed = owner.admit_epoch_validity_batch(
                    transition_artifact_ref=transition,
                    requested_query_context_ref=result.requested_query_context_ref,
                )
            completed_cutoff = datetime.now(UTC)
            persisted = owner.resolve_completed_epoch_batch_evidence_by_id(
                batch_id=completed.batch_id
            )
            assert persisted.batch_receipt_ref == precompletion_witness["ref"]
            assert persisted.receipt_bytes == precompletion_witness["raw"]
            sibling = store.put_bytes(
                store.get_bytes(transition),
                ArtifactWriteOptions(
                    kind=transition.kind,
                    media_type=transition.media_type,
                    schema=SchemaInfo(name="unbound.epoch_transition", version="1.0"),
                ),
                return_selected_profile=True,
            )
            assert sibling.artifact_id == transition.artifact_id
            assert sibling.manifest_profile_sha256 != transition.manifest_profile_sha256

        selected = EpochStalenessReadSelection(
            tenant_id=tenant,
            cell_id=cell.cell_id,
            decision_packet_ref=packet,
            transition_artifact_ref=transition,
            requested_query_context_ref=served_context,
            native_requested_query_context_ref=(
                result.requested_query_context_ref if distinct_native_context else None
            ),
        )
        context.temporal.configure_epoch_staleness_reader(verifier, (selected,))
        classified = client.get(path, headers=headers)
        assert classified.status_code == 200, classified.text
        active_read = classified.json()["projection"]
        assert active_read["status"] == "stale"
        assert active_read["requested_query_context_ref"] == served_context
        assert active_read["decision_validity_status"] == "stale"
        assert active_read["decision_packet_ref"] == old["decision_packet_ref"]
        assert active_read["current_epoch_ref"] is None
        assert active_read["scoped_epoch_refs"] == [
            history.previous.epoch_ref,
            history.current.epoch_ref,
        ]
        assert active_read["lineage"][0]["current_epoch_ref"] == history.current.epoch_ref
        assert active_read["denominator"]["predicate_provenance"] == "independently_reconciled"
        assert active_read["owner_as_of"] is None and not active_read["fixture_only"]
        assert {row["refusal_code"] for row in active_read["institutional_absences"]} == {
            "policy_admission_missing"
        }
        assert (
            classified.headers["x-policyos-export-projection-hash"]
            != before.headers["x-policyos-export-projection-hash"]
        )

        capabilities = client.get(
            "/api/v1/temporal/capabilities", headers=headers, params={"run_id": run_id}
        )
        assert capabilities.status_code == 200, capabilities.text
        historical_cutoff = capabilities.json()["capabilities"]["tx_range"]["earliest"]
        scoped_query = client.get(path, headers=headers, params={"tx_at": historical_cutoff})
        assert scoped_query.status_code == 200, scoped_query.text
        assert scoped_query.json()["projection"]["status"] == "not_established"

        if distinct_native_context:
            early_scope = {"tx_at": precompletion_witness["cutoff"].isoformat()}
            admitted_scope = {"tx_at": completed_cutoff.isoformat()}
            exact_history = []
            for cursor in (early_scope, admitted_scope):
                unselected = client.get(path, headers=headers, params=cursor)
                assert unselected.status_code == 200, unselected.text
                projection = unselected.json()["projection"]
                assert projection["status"] == "not_established"
                exact_history.append(
                    selected.model_copy(
                        update={
                            "requested_query_context_ref": projection["requested_query_context_ref"]
                        }
                    )
                )
            context.temporal.configure_epoch_staleness_reader(verifier, (selected, *exact_history))
            rejected = client.get(path, headers=headers, params=early_scope)
            historical = client.get(path, headers=headers, params=admitted_scope)
            assert rejected.status_code == historical.status_code == 200
            assert rejected.json()["projection"]["status"] == "not_established"
            older = historical.json()["projection"]
            assert older["status"] == "stale"
            assert older["decision_validity_status"] == "stale"
            assert older["owner_as_of"] is not None
            assert datetime.fromisoformat(older["owner_as_of"]) < completed_cutoff
            assert older["scoped_epoch_refs"] == active_read["scoped_epoch_refs"]

            with tenant_scope(None, tenant_id=tenant, cell_id=cell.cell_id):
                changed = owner.mark_packet_trigger(
                    packet_ref=str(packet.artifact_id),
                    trigger=DecisionTriggerRecord(
                        trigger_type=DecisionTriggerType.REVOKED,
                        status=DecisionValidityStatus.WITHDRAWN,
                        reason="Later fixture owner withdrew this packet.",
                    ),
                )
                assert changed.status is DecisionValidityStatus.WITHDRAWN
            current = client.get(path, headers=headers)
            assert current.status_code == 200, current.text
            assert current.json()["projection"]["decision_validity_status"] == "withdrawn"
            replay_pin = historical.headers["x-policyos-export-projection-hash"]
            replay = client.get(
                path,
                headers=headers,
                params={**admitted_scope, "export_projection_hash": replay_pin},
            )
            assert replay.status_code == 200, replay.text
            assert replay.headers["x-policyos-export-projection-hash"] == replay_pin
            assert replay.json()["projection"]["decision_validity_status"] == "stale"

        decoys: list[dict[str, object]] = [{"transition_artifact_ref": sibling}]
        if distinct_native_context:
            # Keep the original selected bytes, admitted batch and every other binding.
            decoys.extend(
                (
                    {"requested_query_context_ref": result.requested_query_context_ref},
                    {"native_requested_query_context_ref": served_context},
                )
            )
        for decoy in decoys:
            context.temporal.configure_epoch_staleness_reader(
                verifier,
                (EpochStalenessReadSelection.model_validate({**selected.model_dump(), **decoy}),),
            )
            denied = client.get(path, headers=headers)
            assert denied.status_code == 200, denied.text
            refused_projection = denied.json()["projection"]
            assert refused_projection["status"] == "not_established"
            assert refused_projection["current_epoch_ref"] is None
            assert refused_projection["lineage"] == []
