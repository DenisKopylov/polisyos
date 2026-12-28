from __future__ import annotations

import asyncio
import json
import shutil
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from polisyos.core.artifacts.ids import ArtifactID
from polisyos.core.artifacts.manifest import ArtifactRef, EnvInfo, InputRef, ProducerInfo
from polisyos.core.artifacts.ownership import ArtifactOwnershipError
from polisyos.core.artifacts.store import PutOptions
from polisyos.core.contracts.decision_validity import (
    DecisionBasisSection,
    DecisionDependencyKind,
    DecisionDependencyRef,
    DecisionValidityEnvelope,
    DecisionValidityEvaluation,
    DecisionValidityStatus,
    EpochValidityBatchTarget,
    EpochValidityPendingBatch,
)
from polisyos.core.run import context as run_context_module
from polisyos.core.run.context import RunContext
from polisyos.core.run.manifest import RunManifest
from polisyos.core.security.identity import PolicyOSRole
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.core.trace import RunTerminality
from polisyos.core.trace.record import TraceRecord, TraceRefs
from polisyos.core.trace.sink import JsonlTraceSink
from polisyos.runtime.http.dependencies import get_runtime_api_context
from polisyos.runtime.http.routes import runs as runs_routes
from polisyos.runtime.http.services import run_index as run_index_module
from polisyos.runtime.http.services.channel_contracts import RunDetailSnapshot
from polisyos.runtime.http.services.predictive_calibration import (
    PredictiveCalibrationAssociation,
    PredictiveCalibrationResolution,
    PredictiveCalibrationS10Summary,
)
from polisyos.runtime.http.services.run_index import RunIndexService
from polisyos.scientist.validation.decision_validity import DecisionValidityService
from tests._helpers.candidate_cycle_source_profile import build_isolated_candidate_catalog
from tests._helpers.runtime_http import _runtime_api_tenant_scope
from tests.unit.runtime.http.test_runtime_api_authz import (
    _AllowOPA,
    _build_secure_client,
    _claims,
    _fixture_bearer,
    _install_bound_test_step_up,
)


def _with_runtime_api_owner(
    runtime_api_env: Mapping[str, object],
    operation: Callable[..., Any],
    /,
    *args: Any,
    **kwargs: Any,
) -> Any:
    """Run one direct owner-bound operation under the fixture's tenant and cell."""
    with _runtime_api_tenant_scope(runtime_api_env):
        return operation(*args, **kwargs)


def test_direct_owner_bound_cas_write_requires_explicit_fixture_scope(runtime_api_env) -> None:
    """A direct CAS lineage write requires its caller to select the real owner."""
    ctx = runtime_api_env["app"].state.runtime_api_ctx
    registry_ref = _with_runtime_api_owner(
        runtime_api_env,
        ctx.store.put_json,
        {"registry": {}},
        PutOptions(kind="core.registry.bundle", media_type="application/json"),
    )
    run_manifest = RunManifest(
        run_id="R_direct_owner_scope_control",
        registry_bundle=registry_ref,
        status="running",
        started_at=datetime.now(UTC).replace(microsecond=0),
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=runtime_api_env["cell_a"],
    )
    write_options = run_context_module._run_manifest_write_options(run_manifest)

    with pytest.raises(ArtifactOwnershipError, match="write input:registry_bundle"):
        ctx.store.put_json(run_manifest, write_options)

    manifest_ref = _with_runtime_api_owner(
        runtime_api_env,
        ctx.store.put_json,
        run_manifest,
        write_options,
        return_selected_profile=True,
    )
    owner_store = ctx.store.for_tenant(runtime_api_env["tenant_a"], runtime_api_env["cell_a"])
    assert manifest_ref.manifest_profile_sha256 is not None
    assert _with_runtime_api_owner(runtime_api_env, owner_store.has, manifest_ref)


def _read_first_sse_snapshot(client: Any, path: str) -> dict[str, Any]:
    with client.stream("GET", path) as response:
        assert response.status_code == 200
        body = "".join(chunk for chunk in response.iter_text() if chunk)

    for event_block in body.split("\n\n"):
        if "event: snapshot" not in event_block:
            continue
        data_line = next(line for line in event_block.splitlines() if line.startswith("data: "))
        payload = json.loads(data_line.removeprefix("data: "))
        assert isinstance(payload, dict)
        return payload
    raise AssertionError(f"No snapshot event emitted by {path}")


def test_run_index_reads_scoped_decision_validity_only_for_current_owner(runtime_api_env) -> None:
    context = runtime_api_env["app"].state.runtime_api_ctx
    tenant_id = runtime_api_env["tenant_a"]
    cell_id = runtime_api_env["cell_a"]
    run_id = "R_index_scoped_decision_validity"
    envelope = DecisionValidityEnvelope(
        decision_lineage_key="index-scoped-owner",
        policy_fingerprint="index-scoped-owner",
    )
    with _runtime_api_tenant_scope(runtime_api_env):
        selected_ref = context.store.put_json(
            {"run_id": run_id, "decision_validity_envelope": envelope.model_dump(mode="json")},
            PutOptions(kind="scientist.decision_packet", media_type="application/json"),
            return_selected_profile=True,
        )
        DecisionValidityService(context.store).register_decision_packet(
            packet_ref=str(selected_ref.artifact_id),
            selected_packet_ref=selected_ref,
            envelope=envelope,
            baseline=DecisionValidityEvaluation(
                decision_lineage_key=envelope.decision_lineage_key,
                status=DecisionValidityStatus.ACTIVE,
            ),
        )
        run = RunContext.start(
            store=context.store,
            registry_bundle=runtime_api_env["registry_bundle_ref"],
            run_id=run_id,
            run_dir=context.core_runs_root / run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        run.add_output(selected_ref)
        run.finalize(status="completed")

    cold_index = RunIndexService(
        store=context.run_index.store, core_runs_root=context.core_runs_root
    )
    cold_index.refresh(force=True)
    indexed = cold_index.get_run(run_id)
    assert indexed.decision_packet_ref == selected_ref
    assert (indexed.details.tenant_id, indexed.details.cell_id) == (tenant_id, cell_id)
    assert indexed.summary.decision_validity_status is None

    metadata = _with_runtime_api_owner(runtime_api_env, cold_index.get_run_metadata, run_id)
    assert metadata.details.tenant_id == tenant_id
    assert metadata.summary.decision_validity_status is None

    owned = _with_runtime_api_owner(runtime_api_env, cold_index.get_run, run_id)
    assert owned.summary.decision_validity_status == DecisionValidityStatus.ACTIVE
    with tenant_scope(None, tenant_id=tenant_id, cell_id="cell-other"):
        sibling = cold_index.get_run(run_id)
        assert sibling.details.decision_validity_status is None
        assert sibling.summary.decision_validity_status is None
    assert cold_index.get_run(run_id).summary.decision_validity_status is None


def test_run_index_generation_invalidates_cached_active_status(runtime_api_env) -> None:
    """A pending DV owner phase invalidates ACTIVE without touching the run dir."""

    context = runtime_api_env["client"].app.state.runtime_api_ctx
    run_index = context.run_index
    run_id = runtime_api_env["core_run_id"]
    indexed = _with_runtime_api_owner(runtime_api_env, run_index.get_run, run_id)
    assert indexed.decision_packet_ref is not None
    packet_ref = str(indexed.decision_packet_ref.artifact_id)
    service = DecisionValidityService(context.store)
    envelope = DecisionValidityEnvelope(
        decision_lineage_key="run-index-epoch-lineage",
        policy_fingerprint="run-index-epoch-policy",
        knowledge_basis=DecisionBasisSection(
            dependencies=[
                DecisionDependencyRef(
                    kind=DecisionDependencyKind.SEMANTIC_EPOCH,
                    key="epoch::run-index-owner",
                    artifact_id="epoch-run-index-owner",
                )
            ]
        ),
    )
    _with_runtime_api_owner(
        runtime_api_env,
        service.register_decision_packet,
        packet_ref=packet_ref,
        envelope=envelope,
        baseline=DecisionValidityEvaluation(
            decision_lineage_key=envelope.decision_lineage_key,
            status=DecisionValidityStatus.ACTIVE,
            dependency_keys=envelope.dependency_keys(),
        ),
    )
    assert (
        _with_runtime_api_owner(
            runtime_api_env, run_index.get_run, run_id
        ).summary.decision_validity_status
        == "active"
    )
    transition_ref = ArtifactRef(
        artifact_id=indexed.decision_packet_ref.artifact_id,
        kind="chronology.epoch_transition",
        media_type="application/vnd.polisyos.chronology+json",
    )
    _with_runtime_api_owner(
        runtime_api_env,
        service._state.save_epoch_pending,
        EpochValidityPendingBatch(
            batch_id="epoch_batch_run_index_cache",
            transition_artifact_ref=transition_ref,
            transition_content_hash="sha256:" + "1" * 64,
            requested_query_context_ref="sha256:" + "2" * 64,
            verifier_provenance_ref=transition_ref.model_copy(
                update={"kind": "chronology.epoch_transition_verifier"}
            ),
            dependency_denominator_ref="sha256:" + "3" * 64,
            adjudication_denominator_ref="sha256:" + "4" * 64,
            targets=(
                EpochValidityBatchTarget(
                    packet_ref=packet_ref,
                    decision_lineage_key=envelope.decision_lineage_key,
                    dependency_key="epoch::run-index-owner",
                    status=DecisionValidityStatus.STALE,
                    reason="epoch_batch_pending",
                ),
            ),
        ),
    )

    refreshed = _with_runtime_api_owner(runtime_api_env, run_index.get_run, run_id)
    assert refreshed.summary.decision_validity_status == "stale"
    assert refreshed.details.decision_validity_status == "stale"


def test_runs_api_crash_restart_keeps_complete_pending_denominator_non_current(
    runtime_api_env,
) -> None:
    """A new process re-enumerates the persisted phase-one freeze."""

    context = runtime_api_env["client"].app.state.runtime_api_ctx
    run_index = context.run_index
    run_id = runtime_api_env["core_run_id"]
    indexed = _with_runtime_api_owner(runtime_api_env, run_index.get_run, run_id)
    assert indexed.decision_packet_ref is not None
    packet_ref = str(indexed.decision_packet_ref.artifact_id)
    service = DecisionValidityService(context.store)
    envelope = DecisionValidityEnvelope(
        decision_lineage_key="run-index-restart-epoch-lineage",
        policy_fingerprint="run-index-restart-epoch-policy",
        knowledge_basis=DecisionBasisSection(
            dependencies=[
                DecisionDependencyRef(
                    kind=DecisionDependencyKind.SEMANTIC_EPOCH,
                    key="epoch::run-index-restart-owner",
                    artifact_id="epoch-run-index-restart-owner",
                )
            ]
        ),
    )
    _with_runtime_api_owner(
        runtime_api_env,
        service.register_decision_packet,
        packet_ref=packet_ref,
        envelope=envelope,
        baseline=DecisionValidityEvaluation(
            decision_lineage_key=envelope.decision_lineage_key,
            status=DecisionValidityStatus.ACTIVE,
            dependency_keys=envelope.dependency_keys(),
        ),
    )
    transition_ref = ArtifactRef(
        artifact_id=indexed.decision_packet_ref.artifact_id,
        kind="chronology.epoch_transition",
        media_type="application/vnd.polisyos.chronology+json",
    )
    _with_runtime_api_owner(
        runtime_api_env,
        service._state.save_epoch_pending,
        EpochValidityPendingBatch(
            batch_id="epoch_batch_run_index_restart",
            transition_artifact_ref=transition_ref,
            transition_content_hash="sha256:" + "1" * 64,
            requested_query_context_ref="sha256:" + "2" * 64,
            verifier_provenance_ref=transition_ref.model_copy(
                update={"kind": "chronology.epoch_transition_verifier"}
            ),
            dependency_denominator_ref="sha256:" + "3" * 64,
            adjudication_denominator_ref="sha256:" + "4" * 64,
            targets=(
                EpochValidityBatchTarget(
                    packet_ref=packet_ref,
                    decision_lineage_key=envelope.decision_lineage_key,
                    dependency_key="epoch::run-index-restart-owner",
                    status=DecisionValidityStatus.STALE,
                    reason="epoch_batch_pending_after_crash",
                ),
            ),
        ),
    )

    restarted = RunIndexService(
        store=context.store,
        core_runs_root=run_index._core_runs_root,
        refresh_ttl_seconds=run_index._refresh_ttl_seconds,
    )
    detail = _with_runtime_api_owner(runtime_api_env, restarted.get_run, run_id)
    summaries, _ = _with_runtime_api_owner(runtime_api_env, restarted.list_runs, limit=200)
    summary = next(row for row in summaries if row.run_id == run_id)
    assert detail.details.decision_validity_status == "stale"
    assert detail.summary.decision_validity_status == "stale"
    assert summary.decision_validity_status == "stale"


def test_hidden_runs_sse_channels_emit_versioned_contracts(runtime_api_env, monkeypatch) -> None:
    monkeypatch.setattr(
        runs_routes.LiveStreamPolicy,
        "from_env",
        classmethod(
            lambda cls: cls(
                min_interval_seconds=0.01,
                max_interval_seconds=0.01,
                keepalive_seconds=10.0,
                max_duration_seconds=0.02,
            )
        ),
    )
    client = runtime_api_env["client"]

    runs_snapshot = _read_first_sse_snapshot(client, "/api/v1/runs/live")
    assert runs_snapshot["contract_id"] == "policyos.runtime.runs_list_snapshot"
    assert runs_snapshot["schema_version"] == "policyos.runtime.runs_list_snapshot.v2"
    assert isinstance(runs_snapshot["runs"], list)
    assert {run["run_terminality"] for run in runs_snapshot["runs"]} == {"terminal"}

    run_snapshot = _read_first_sse_snapshot(
        client, f"/api/v1/runs/{runtime_api_env['core_run_id']}/live"
    )
    assert run_snapshot["contract_id"] == "policyos.runtime.run_detail_snapshot"
    assert run_snapshot["schema_version"] == "policyos.runtime.run_detail_snapshot.v2"
    assert run_snapshot["run_id"] == runtime_api_env["core_run_id"]
    assert run_snapshot["run_terminality"] == "terminal"


def test_runs_sse_emission_rejects_marker_complete_malformed_payload() -> None:
    class _ConnectedRequest:
        async def is_disconnected(self) -> bool:
            return False

    now = datetime.now(UTC)

    async def _emit() -> None:
        stream = runs_routes._stream_payloads(
            lambda: {
                "contract_id": "policyos.runtime.runs_list_snapshot",
                "schema_version": "policyos.runtime.runs_list_snapshot.v2",
                "cursor": now,
                "generated_at": now,
                "page": {"count": 0, "total": 0, "next_cursor": None},
                "status_counts": {},
                "runs": "present-but-not-a-run-list",
            },
            _ConnectedRequest(),
            policy=runs_routes.LiveStreamPolicy(
                min_interval_seconds=0.01,
                max_interval_seconds=0.01,
                keepalive_seconds=10.0,
                max_duration_seconds=1.0,
            ),
        )
        with pytest.raises(ValidationError):
            await anext(stream)
        await stream.aclose()

    asyncio.run(_emit())


def test_runs_sse_timeout_emits_a_versioned_strict_contract() -> None:
    class _ConnectedRequest:
        async def is_disconnected(self) -> bool:
            return False

    async def _emit_timeout() -> dict[str, Any]:
        stream = runs_routes._stream_payloads(
            lambda: pytest.fail("the snapshot builder must not run after timeout"),
            _ConnectedRequest(),
            policy=runs_routes.LiveStreamPolicy(
                min_interval_seconds=0.01,
                max_interval_seconds=0.01,
                keepalive_seconds=10.0,
                max_duration_seconds=0.0,
            ),
        )
        event_block = await anext(stream)
        await stream.aclose()
        assert "event: stream.timeout" in event_block
        data_line = next(line for line in event_block.splitlines() if line.startswith("data: "))
        payload = json.loads(data_line.removeprefix("data: "))
        assert isinstance(payload, dict)
        return payload

    payload = asyncio.run(_emit_timeout())

    assert payload["contract_id"] == "policyos.runtime.runs_stream_timeout"
    assert payload["schema_version"] == "policyos.runtime.runs_stream_timeout.v1"
    assert payload["reason"] == "stream_timeout_budget_exhausted"
    assert payload["cursor"] == payload["generated_at"]


def test_runs_sse_exit_consumes_producer_terminality_not_status_text() -> None:
    class _ConnectedRequest:
        async def is_disconnected(self) -> bool:
            return False

    now = datetime.now(UTC)
    snapshot = RunDetailSnapshot(
        run_id="R_novel_terminal_label",
        cursor=now,
        status="still_running_but_owner_finalized_v47",
        run_terminality=RunTerminality.TERMINAL,
        timeline_events=0,
        agent_attempts=0,
        agent_steps=0,
        governance_issues=0,
        decision_review_required=False,
        generated_at=now,
    )

    async def _emit_terminal() -> str:
        stream = runs_routes._stream_payloads(
            lambda: snapshot,
            _ConnectedRequest(),
            policy=runs_routes.LiveStreamPolicy(
                min_interval_seconds=0.01,
                max_interval_seconds=0.01,
                keepalive_seconds=10.0,
                max_duration_seconds=1.0,
            ),
        )
        event = await anext(stream)
        with pytest.raises(StopAsyncIteration):
            await anext(stream)
        return event

    event = asyncio.run(_emit_terminal())

    assert "still_running_but_owner_finalized_v47" in event
    assert '"run_terminality": "terminal"' in event


@pytest.mark.parametrize(
    "run_terminality",
    [RunTerminality.NON_TERMINAL, RunTerminality.NOT_ESTABLISHED],
)
def test_runs_sse_does_not_exit_on_completed_looking_status_without_terminal_fact(
    run_terminality: RunTerminality,
    monkeypatch,
) -> None:
    checks = 0

    class _DisconnectAfterFirstSnapshot:
        async def is_disconnected(self) -> bool:
            nonlocal checks
            checks += 1
            return checks > 1

    async def _no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(runs_routes.asyncio, "sleep", _no_sleep)
    now = datetime.now(UTC)
    snapshot = RunDetailSnapshot(
        run_id="R_completed_label_without_terminal_fact",
        cursor=now,
        status="completed_successfully",
        run_terminality=run_terminality,
        timeline_events=0,
        agent_attempts=0,
        agent_steps=0,
        governance_issues=0,
        decision_review_required=False,
        generated_at=now,
    )

    async def _emit_one_snapshot() -> str:
        stream = runs_routes._stream_payloads(
            lambda: snapshot,
            _DisconnectAfterFirstSnapshot(),
            policy=runs_routes.LiveStreamPolicy(
                min_interval_seconds=0.01,
                max_interval_seconds=0.01,
                keepalive_seconds=10.0,
                max_duration_seconds=1.0,
            ),
        )
        event = await anext(stream)
        with pytest.raises(StopAsyncIteration):
            await anext(stream)
        return event

    event = asyncio.run(_emit_one_snapshot())

    assert "completed_successfully" in event
    assert checks == 2


def test_runs_sse_final_encoder_rejects_malformed_timeout_data() -> None:
    encoder = getattr(runs_routes, "_encode_validated_runs_sse", None)
    assert callable(encoder), "runs data events require one final validated encoder"

    now = datetime.now(UTC)
    with pytest.raises(ValidationError):
        encoder(
            {
                "contract_id": "policyos.runtime.runs_stream_timeout",
                "schema_version": "policyos.runtime.runs_stream_timeout.v1",
                "cursor": now,
                "generated_at": now,
                "reason": "stream_timeout_budget_exhausted",
                "uncontracted": "must-fail-closed",
            },
            event="stream.timeout",
        )


def test_runs_sse_snapshot_and_timeout_share_final_data_encoder(monkeypatch) -> None:
    class _ConnectedRequest:
        async def is_disconnected(self) -> bool:
            return False

    now = datetime.now(UTC)
    snapshot = {
        "contract_id": "policyos.runtime.runs_list_snapshot",
        "schema_version": "policyos.runtime.runs_list_snapshot.v2",
        "cursor": now,
        "generated_at": now,
        "page": {"count": 0, "total": 0, "next_cursor": None},
        "status_counts": {},
        "runs": [],
    }
    monotonic_values = iter((0.0, 0.0, 0.0, 0.0, 2.0))
    monkeypatch.setattr(runs_routes, "monotonic", lambda: next(monotonic_values))

    async def _no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(runs_routes.asyncio, "sleep", _no_sleep)
    calls: list[str] = []

    def _recording_encoder(
        payload: object,
        *,
        event: str,
        event_id: str | None = None,
    ) -> str:
        calls.append(event)
        if hasattr(payload, "model_dump"):
            payload = payload.model_dump(mode="json")
        assert isinstance(payload, dict)
        return runs_routes._encode_sse(payload, event=event, event_id=event_id)

    monkeypatch.setattr(
        runs_routes,
        "_encode_validated_runs_sse",
        _recording_encoder,
        raising=False,
    )

    async def _emit() -> list[str]:
        stream = runs_routes._stream_payloads(
            lambda: snapshot,
            _ConnectedRequest(),
            policy=runs_routes.LiveStreamPolicy(
                min_interval_seconds=0.01,
                max_interval_seconds=0.01,
                keepalive_seconds=10.0,
                max_duration_seconds=1.0,
            ),
        )
        events = [await anext(stream), await anext(stream)]
        await stream.aclose()
        return events

    events = asyncio.run(_emit())

    assert "event: snapshot" in events[0]
    assert events[1].splitlines()[0] == "event: stream.timeout"
    assert calls == ["snapshot", "stream.timeout"]


def test_runs_sse_keepalive_comment_bypasses_data_encoder(monkeypatch) -> None:
    class _ConnectedRequest:
        async def is_disconnected(self) -> bool:
            return False

    now = datetime.now(UTC)
    snapshot = {
        "contract_id": "policyos.runtime.runs_list_snapshot",
        "schema_version": "policyos.runtime.runs_list_snapshot.v2",
        "cursor": now,
        "generated_at": now,
        "page": {"count": 0, "total": 0, "next_cursor": None},
        "status_counts": {},
        "runs": [],
    }
    monotonic_values = iter((0.0, 0.0, 0.0, 0.0, 0.1, 0.1, 0.1))
    monkeypatch.setattr(runs_routes, "monotonic", lambda: next(monotonic_values))

    async def _no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(runs_routes.asyncio, "sleep", _no_sleep)
    calls: list[str] = []

    def _recording_encoder(
        payload: object,
        *,
        event: str,
        event_id: str | None = None,
    ) -> str:
        calls.append(event)
        if hasattr(payload, "model_dump"):
            payload = payload.model_dump(mode="json")
        assert isinstance(payload, dict)
        return runs_routes._encode_sse(payload, event=event, event_id=event_id)

    monkeypatch.setattr(
        runs_routes,
        "_encode_validated_runs_sse",
        _recording_encoder,
        raising=False,
    )

    async def _emit() -> list[str]:
        stream = runs_routes._stream_payloads(
            lambda: snapshot,
            _ConnectedRequest(),
            policy=runs_routes.LiveStreamPolicy(
                min_interval_seconds=0.01,
                max_interval_seconds=0.01,
                keepalive_seconds=0.05,
                max_duration_seconds=10.0,
            ),
        )
        events = [await anext(stream), await anext(stream)]
        await stream.aclose()
        return events

    events = asyncio.run(_emit())

    assert events[1] == ": keep-alive\n\n"
    assert calls == ["snapshot"]


def test_list_runs_returns_only_core_sources(runtime_api_env) -> None:
    client = runtime_api_env["client"]
    response = client.get("/api/v1/runs?limit=20")
    assert response.status_code == 200

    payload = response.json()
    run_ids = {item["run_id"] for item in payload["runs"]}
    assert runtime_api_env["core_run_id"] in run_ids
    assert runtime_api_env["core_run_id_secondary"] in run_ids

    by_id = {item["run_id"]: item for item in payload["runs"]}
    assert by_id[runtime_api_env["core_run_id"]]["source_kind"] == "core_run"
    assert by_id[runtime_api_env["core_run_id"]]["execution_profile"] == "governed"
    assert by_id[runtime_api_env["core_run_id"]]["control_job_id"] == "job_ctrl_fixture_001"
    assert by_id[runtime_api_env["core_run_id_secondary"]]["source_kind"] == "core_run"


def test_run_terminality_is_producer_owned_and_novel_status_labels_stay_opaque(
    runtime_api_env,
) -> None:
    app = runtime_api_env["app"]
    ctx = app.state.runtime_api_ctx
    store = ctx.store
    run_id = "R_terminality_novel_status"
    registry_ref = _with_runtime_api_owner(
        runtime_api_env,
        store.put_json,
        {"registry": {}},
        PutOptions(kind="core.registry.bundle", media_type="application/json"),
    )
    run = _with_runtime_api_owner(
        runtime_api_env,
        RunContext.start,
        store=store,
        registry_bundle=registry_ref,
        run_id=run_id,
        run_dir=runtime_api_env["cas_root"] / "runs" / run_id,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=runtime_api_env["cell_a"],
    )

    _with_runtime_api_owner(runtime_api_env, ctx.run_index.refresh, force=True)
    active = runtime_api_env["client"].get(f"/api/v1/runs?q={run_id}").json()["runs"][0]
    assert active["run_terminality"] == RunTerminality.NON_TERMINAL

    novel_status = "still_running_but_owner_finalized_v47"
    _with_runtime_api_owner(runtime_api_env, run.finalize, status=novel_status)
    _with_runtime_api_owner(runtime_api_env, ctx.run_index.refresh, force=True)
    finalized = runtime_api_env["client"].get(f"/api/v1/runs?q={run_id}").json()["runs"][0]

    assert finalized["status"] == novel_status
    assert finalized["run_terminality"] == RunTerminality.TERMINAL
    live_snapshot = _with_runtime_api_owner(
        runtime_api_env, runs_routes._build_run_live_payload, run_id, ctx
    )
    assert live_snapshot.status == novel_status
    assert live_snapshot.run_terminality is RunTerminality.TERMINAL


def test_unknown_run_terminality_cannot_be_read_as_non_terminal(runtime_api_env) -> None:
    app = runtime_api_env["app"]
    ctx = app.state.runtime_api_ctx
    store = ctx.store
    run_id = "R_legacy_terminality_absent"
    registry_ref = store.put_json(
        {"registry": {}},
        PutOptions(kind="core.registry.bundle", media_type="application/json"),
    )
    now = datetime.now(UTC).replace(microsecond=0)
    manifest = RunManifest(
        run_id=run_id,
        registry_bundle=registry_ref,
        status="completed",
        started_at=now,
        finished_at=now,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=runtime_api_env["cell_a"],
    )
    manifest_ref = store.put_json(
        manifest,
        PutOptions(kind="core.run_manifest", media_type="application/json"),
    )
    trace_path = runtime_api_env["cas_root"] / "runs" / run_id / "trace.jsonl"
    trace_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_records = (
        TraceRecord(run_id=run_id, phase="core", event="RUN_STARTED"),
        TraceRecord(
            run_id="R_foreign_terminal_fact",
            phase="core",
            event="RUN_FINALIZED",
            run_terminality=RunTerminality.TERMINAL,
            refs=TraceRefs(outputs=[manifest_ref]),
        ),
        TraceRecord(
            run_id=run_id,
            phase="core",
            event="RUN_FINALIZED",
            refs=TraceRefs(outputs=[manifest_ref]),
        ),
    )
    trace_path.write_text(
        "".join(f"{record.model_dump_json(exclude_none=True)}\n" for record in legacy_records),
        encoding="utf-8",
    )

    ctx.run_index.refresh(force=True)
    projected = runtime_api_env["client"].get(f"/api/v1/runs?q={run_id}").json()["runs"][0]

    assert projected["status"] == "completed"
    assert projected["finished_at"] is not None
    assert projected["run_terminality"] == RunTerminality.NOT_ESTABLISHED
    assert projected["run_terminality"] != RunTerminality.NON_TERMINAL
    assert "core_run_trace_run_id_mismatch" in projected["warnings"]


@pytest.mark.parametrize(
    ("lifecycle_record", "warning"),
    [
        (
            {"event": "RUN_FINALIZED", "run_terminality": "future_terminal_state"},
            "core_run_trace_record_invalid",
        ),
        (
            {"event": "RUN_STARTED", "run_terminality": "terminal"},
            "core_run_terminality_fact_conflict",
        ),
        (
            {
                "phase": "not_the_lifecycle_owner",
                "event": "RUN_FINALIZED",
                "run_terminality": "terminal",
            },
            "core_run_terminality_fact_conflict",
        ),
        (
            {"event": "RUN_FINALIZED"},
            "core_run_finalized_without_terminality",
        ),
    ],
)
def test_untrusted_lifecycle_transition_degrades_non_terminal_to_not_established(
    runtime_api_env,
    lifecycle_record: dict[str, str],
    warning: str,
) -> None:
    ctx = runtime_api_env["app"].state.runtime_api_ctx
    run_id = "R_terminality_invalid_fact"
    registry_ref = _with_runtime_api_owner(
        runtime_api_env,
        ctx.store.put_json,
        {"registry": {}},
        PutOptions(kind="core.registry.bundle", media_type="application/json"),
    )
    run_dir = runtime_api_env["cas_root"] / "runs" / run_id
    _with_runtime_api_owner(
        runtime_api_env,
        RunContext.start,
        store=ctx.store,
        registry_bundle=registry_ref,
        run_id=run_id,
        run_dir=run_dir,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=runtime_api_env["cell_a"],
    )
    with (run_dir / "trace.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                {
                    "run_id": run_id,
                    "phase": "core",
                    **lifecycle_record,
                }
            )
            + "\n"
        )

    _with_runtime_api_owner(runtime_api_env, ctx.run_index.refresh, force=True)
    projected = runtime_api_env["client"].get(f"/api/v1/runs?q={run_id}").json()["runs"][0]

    assert projected["run_terminality"] == RunTerminality.NOT_ESTABLISHED
    assert projected["run_terminality"] != RunTerminality.NON_TERMINAL
    assert warning in projected["warnings"]


@pytest.mark.parametrize(
    "failure_kind",
    [
        "missing_ref",
        "unresolvable_ref",
        "wrong_media_ref",
        "missing_schema_provenance",
        "producer_mismatch",
        "environment_mismatch",
        "registry_lineage_mismatch",
        "duplicate_manifest_refs",
    ],
)
def test_terminal_fact_requires_a_resolved_owner_manifest_ref(
    runtime_api_env,
    failure_kind: str,
) -> None:
    ctx = runtime_api_env["app"].state.runtime_api_ctx
    run_id = f"R_terminal_fact_{failure_kind}"
    registry_ref = _with_runtime_api_owner(
        runtime_api_env,
        ctx.store.put_json,
        {"registry": {}},
        PutOptions(kind="core.registry.bundle", media_type="application/json"),
    )
    run_dir = runtime_api_env["cas_root"] / "runs" / run_id
    _with_runtime_api_owner(
        runtime_api_env,
        RunContext.start,
        store=ctx.store,
        registry_bundle=registry_ref,
        run_id=run_id,
        run_dir=run_dir,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=runtime_api_env["cell_a"],
    )
    outputs = []
    if failure_kind == "unresolvable_ref":
        outputs = [
            ArtifactRef(
                artifact_id=ArtifactID("sha256:" + "f" * 64),
                kind="core.run_manifest",
                media_type="application/json",
            )
        ]
    elif failure_kind != "missing_ref":
        producer = ProducerInfo(component="tests.run-owner", version="1.0")
        env = EnvInfo(python="test", platform="test", deps_lock_hash="sha256:test")
        manifest = RunManifest(
            run_id=run_id,
            registry_bundle=registry_ref,
            status="completed",
            started_at=datetime.now(UTC).replace(microsecond=0),
            finished_at=datetime.now(UTC).replace(microsecond=0),
            producer=producer,
            env=env,
            tenant_id=runtime_api_env["tenant_a"],
            cell_id=runtime_api_env["cell_a"],
        )
        options = run_context_module._run_manifest_write_options(manifest)
        if failure_kind == "missing_schema_provenance":
            options = replace(options, schema=None)
        else:
            if failure_kind == "producer_mismatch":
                options = replace(
                    options,
                    producer=ProducerInfo(component="tests.substituted-owner", version="9.9"),
                )
            elif failure_kind == "environment_mismatch":
                options = replace(
                    options,
                    env=EnvInfo(
                        python="substituted",
                        platform="substituted",
                        deps_lock_hash="sha256:substituted",
                    ),
                )
            elif failure_kind == "registry_lineage_mismatch":
                substituted_registry = _with_runtime_api_owner(
                    runtime_api_env,
                    ctx.store.put_json,
                    {"registry": {"substituted": True}},
                    PutOptions(kind="core.registry.bundle", media_type="application/json"),
                )
                options = replace(
                    options,
                    inputs=[
                        InputRef(
                            artifact_id=substituted_registry.artifact_id,
                            role="registry_bundle",
                        )
                    ],
                )
        ref = _with_runtime_api_owner(runtime_api_env, ctx.store.put_json, manifest, options)
        if failure_kind == "wrong_media_ref":
            ref = ref.model_copy(update={"media_type": "text/plain"})
        outputs = [ref]
        if failure_kind == "duplicate_manifest_refs":
            outputs.append(
                _with_runtime_api_owner(
                    runtime_api_env,
                    ctx.store.put_json,
                    {"not": "the owner manifest"},
                    PutOptions(kind="core.run_manifest", media_type="application/json"),
                )
            )
    with (run_dir / "trace.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(
            TraceRecord(
                run_id=run_id,
                phase="core",
                event="RUN_FINALIZED",
                run_terminality=RunTerminality.TERMINAL,
                tenant_id=runtime_api_env["tenant_a"],
                cell_id=runtime_api_env["cell_a"],
                refs=TraceRefs(outputs=outputs),
            ).model_dump_json(exclude_none=True)
            + "\n"
        )

    _with_runtime_api_owner(runtime_api_env, ctx.run_index.refresh, force=True)
    projected = runtime_api_env["client"].get(f"/api/v1/runs?q={run_id}").json()["runs"][0]

    assert projected["run_terminality"] == RunTerminality.NOT_ESTABLISHED
    assert projected["run_terminality"] != RunTerminality.NON_TERMINAL


def test_terminal_fact_manifest_scope_must_match_started_owner(runtime_api_env) -> None:
    ctx = runtime_api_env["app"].state.runtime_api_ctx
    run_id = "R_terminal_manifest_scope_mismatch"
    registry_ref = _with_runtime_api_owner(
        runtime_api_env,
        ctx.store.put_json,
        {"registry": {}},
        PutOptions(kind="core.registry.bundle", media_type="application/json"),
    )
    run_dir = runtime_api_env["cas_root"] / "runs" / run_id
    _with_runtime_api_owner(
        runtime_api_env,
        RunContext.start,
        store=ctx.store,
        registry_bundle=registry_ref,
        run_id=run_id,
        run_dir=run_dir,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=runtime_api_env["cell_a"],
    )
    with tenant_scope(
        None,
        tenant_id=runtime_api_env["tenant_b"],
        cell_id=runtime_api_env["cell_a"],
    ):
        substituted_registry = ctx.store.put_json(
            {"registry": {"substituted": True}},
            PutOptions(kind="core.registry.bundle", media_type="application/json"),
        )
        substituted_manifest = RunManifest(
            run_id=run_id,
            registry_bundle=substituted_registry,
            status="completed",
            started_at=datetime.now(UTC).replace(microsecond=0),
            finished_at=datetime.now(UTC).replace(microsecond=0),
            tenant_id=runtime_api_env["tenant_b"],
            cell_id=runtime_api_env["cell_a"],
        )
        manifest_ref = ctx.store.put_json(
            substituted_manifest,
            run_context_module._run_manifest_write_options(substituted_manifest),
        )
    with (run_dir / "trace.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(
            TraceRecord(
                run_id=run_id,
                phase="core",
                event="RUN_FINALIZED",
                run_terminality=RunTerminality.TERMINAL,
                tenant_id=runtime_api_env["tenant_a"],
                cell_id=runtime_api_env["cell_a"],
                refs=TraceRefs(outputs=[manifest_ref]),
            ).model_dump_json(exclude_none=True)
            + "\n"
        )

    _with_runtime_api_owner(runtime_api_env, ctx.run_index.refresh, force=True)
    projected = _with_runtime_api_owner(runtime_api_env, ctx.run_index.get_run, run_id).summary

    assert projected.run_terminality is RunTerminality.NOT_ESTABLISHED
    assert projected.tenant_id == runtime_api_env["tenant_a"]
    assert projected.cell_id == runtime_api_env["cell_a"]
    assert "core_run_manifest_load_failed:ValueError" in projected.warnings


def test_terminal_fact_is_absorbing_against_a_later_non_terminal_fact(runtime_api_env) -> None:
    ctx = runtime_api_env["app"].state.runtime_api_ctx
    run_id = "R_terminality_regression"
    registry_ref = _with_runtime_api_owner(
        runtime_api_env,
        ctx.store.put_json,
        {"registry": {}},
        PutOptions(kind="core.registry.bundle", media_type="application/json"),
    )
    run_dir = runtime_api_env["cas_root"] / "runs" / run_id
    run = _with_runtime_api_owner(
        runtime_api_env,
        RunContext.start,
        store=ctx.store,
        registry_bundle=registry_ref,
        run_id=run_id,
        run_dir=run_dir,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=runtime_api_env["cell_a"],
    )
    _with_runtime_api_owner(runtime_api_env, run.finalize, status="completed")
    with (run_dir / "trace.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(
            TraceRecord(
                run_id=run_id,
                phase="core",
                event="RUN_STARTED",
                run_terminality=RunTerminality.NON_TERMINAL,
                tenant_id=runtime_api_env["tenant_a"],
                cell_id=runtime_api_env["cell_a"],
            ).model_dump_json(exclude_none=True)
            + "\n"
        )

    _with_runtime_api_owner(runtime_api_env, ctx.run_index.refresh, force=True)
    projected = runtime_api_env["client"].get(f"/api/v1/runs?q={run_id}").json()["runs"][0]

    assert projected["run_terminality"] == RunTerminality.NOT_ESTABLISHED
    assert "core_run_terminality_fact_regression" in projected["warnings"]


def test_foreign_finalize_journal_cannot_sign_or_clear_another_run(runtime_api_env) -> None:
    ctx = runtime_api_env["app"].state.runtime_api_ctx
    run_id = "R_terminality_journal_owner"
    registry_ref = _with_runtime_api_owner(
        runtime_api_env,
        ctx.store.put_json,
        {"registry": {}},
        PutOptions(kind="core.registry.bundle", media_type="application/json"),
    )
    run_dir = runtime_api_env["cas_root"] / "runs" / run_id
    _with_runtime_api_owner(
        runtime_api_env,
        RunContext.start,
        store=ctx.store,
        registry_bundle=registry_ref,
        run_id=run_id,
        run_dir=run_dir,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=runtime_api_env["cell_a"],
    )
    foreign_manifest = RunManifest(
        run_id="R_foreign_finalize_journal",
        registry_bundle=registry_ref,
        status="completed",
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=runtime_api_env["cell_a"],
    )
    journal_path = run_dir / ".finalize-journal.json"
    journal_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "run_manifest": foreign_manifest.model_dump(mode="json"),
            }
        ),
        encoding="utf-8",
    )

    _with_runtime_api_owner(runtime_api_env, ctx.run_index.refresh, force=True)
    projected = runtime_api_env["client"].get(f"/api/v1/runs?q={run_id}").json()["runs"][0]

    assert projected["run_terminality"] == RunTerminality.NON_TERMINAL
    assert journal_path.exists()
    records = [
        TraceRecord.model_validate_json(line)
        for line in (run_dir / "trace.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert all(record.event != "RUN_FINALIZED" for record in records)


def test_finalize_recovery_refuses_journal_without_owner_start(runtime_api_env) -> None:
    ctx = runtime_api_env["app"].state.runtime_api_ctx
    run_id = "R_terminality_journal_without_owner"
    registry_ref = ctx.store.put_json(
        {"registry": {}},
        PutOptions(kind="core.registry.bundle", media_type="application/json"),
    )
    run_dir = runtime_api_env["cas_root"] / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    trace_path = run_dir / "trace.jsonl"
    trace_path.write_text(
        TraceRecord(
            run_id=run_id,
            phase="observer",
            event="RUN_OBSERVED",
        ).model_dump_json(exclude_none=True)
        + "\n",
        encoding="utf-8",
    )
    foreign_manifest = RunManifest(
        run_id="R_foreign_journal_without_owner",
        registry_bundle=registry_ref,
        status="completed",
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=runtime_api_env["cell_a"],
    )
    journal_path = run_dir / ".finalize-journal.json"
    journal_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "run_manifest": foreign_manifest.model_dump(mode="json"),
            }
        ),
        encoding="utf-8",
    )

    ctx.run_index.refresh(force=True)

    assert journal_path.exists()
    assert "RUN_FINALIZED" not in trace_path.read_text(encoding="utf-8")


def test_finalize_recovery_refuses_same_run_with_substituted_scope(runtime_api_env) -> None:
    ctx = runtime_api_env["app"].state.runtime_api_ctx
    run_id = "R_terminality_journal_scope_owner"
    registry_ref = _with_runtime_api_owner(
        runtime_api_env,
        ctx.store.put_json,
        {"registry": {}},
        PutOptions(kind="core.registry.bundle", media_type="application/json"),
    )
    run_dir = runtime_api_env["cas_root"] / "runs" / run_id
    _with_runtime_api_owner(
        runtime_api_env,
        RunContext.start,
        store=ctx.store,
        registry_bundle=registry_ref,
        run_id=run_id,
        run_dir=run_dir,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=runtime_api_env["cell_a"],
    )
    substituted_manifest = RunManifest(
        run_id=run_id,
        registry_bundle=registry_ref,
        status="completed",
        tenant_id="tenant_substituted",
        cell_id="cell_substituted",
    )
    journal_path = run_dir / ".finalize-journal.json"
    journal_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "run_manifest": substituted_manifest.model_dump(mode="json"),
            }
        ),
        encoding="utf-8",
    )

    journal_before = journal_path.read_bytes()
    trace_before = (run_dir / "trace.jsonl").read_bytes()
    with pytest.raises(
        run_context_module._FinalizeRecoveryError,
        match=r"^run_finalize_journal_owner_scope_mismatch$",
    ):
        _with_runtime_api_owner(
            runtime_api_env, run_context_module.recover_pending_run_finalize, ctx.store, run_dir
        )

    assert journal_path.read_bytes() == journal_before
    assert (run_dir / "trace.jsonl").read_bytes() == trace_before
    assert "RUN_FINALIZED" not in (run_dir / "trace.jsonl").read_text(encoding="utf-8")


def test_finalize_recovery_refuses_ambiguous_started_owner(runtime_api_env) -> None:
    ctx = runtime_api_env["app"].state.runtime_api_ctx
    run_id = "R_terminality_journal_ambiguous_owner"
    registry_ref = _with_runtime_api_owner(
        runtime_api_env,
        ctx.store.put_json,
        {"registry": {}},
        PutOptions(kind="core.registry.bundle", media_type="application/json"),
    )
    run_dir = runtime_api_env["cas_root"] / "runs" / run_id
    run = _with_runtime_api_owner(
        runtime_api_env,
        RunContext.start,
        store=ctx.store,
        registry_bundle=registry_ref,
        run_id=run_id,
        run_dir=run_dir,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=runtime_api_env["cell_a"],
    )
    with (run_dir / "trace.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(
            TraceRecord(
                run_id="R_conflicting_started_owner",
                phase="core",
                event="RUN_STARTED",
                run_terminality=RunTerminality.NON_TERMINAL,
                tenant_id=runtime_api_env["tenant_a"],
                cell_id=runtime_api_env["cell_a"],
            ).model_dump_json(exclude_none=True)
            + "\n"
        )
    pending_manifest = run.run_manifest.model_copy(deep=True)
    pending_manifest.status = "completed"
    pending_manifest.finished_at = datetime.now(UTC).replace(microsecond=0)
    journal_path = run_dir / ".finalize-journal.json"
    journal_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "run_manifest": pending_manifest.model_dump(mode="json"),
            }
        ),
        encoding="utf-8",
    )

    journal_before = journal_path.read_bytes()
    trace_before = (run_dir / "trace.jsonl").read_bytes()
    with pytest.raises(
        run_context_module._FinalizeRecoveryError,
        match=r"^run_finalize_trace_owner_not_established$",
    ):
        _with_runtime_api_owner(
            runtime_api_env, run_context_module.recover_pending_run_finalize, ctx.store, run_dir
        )

    assert journal_path.read_bytes() == journal_before
    assert (run_dir / "trace.jsonl").read_bytes() == trace_before
    assert "RUN_FINALIZED" not in (run_dir / "trace.jsonl").read_text(encoding="utf-8")


@pytest.mark.parametrize("journal_kind", ["non_mapping", "missing_version", "future_version"])
def test_finalize_recovery_refuses_invalid_journal_envelope(
    runtime_api_env,
    journal_kind: str,
) -> None:
    ctx = runtime_api_env["app"].state.runtime_api_ctx
    run_id = f"R_terminality_invalid_journal_{journal_kind}"
    registry_ref = _with_runtime_api_owner(
        runtime_api_env,
        ctx.store.put_json,
        {"registry": {}},
        PutOptions(kind="core.registry.bundle", media_type="application/json"),
    )
    run_dir = runtime_api_env["cas_root"] / "runs" / run_id
    run = _with_runtime_api_owner(
        runtime_api_env,
        RunContext.start,
        store=ctx.store,
        registry_bundle=registry_ref,
        run_id=run_id,
        run_dir=run_dir,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=runtime_api_env["cell_a"],
    )
    if journal_kind == "non_mapping":
        payload: object = []
    elif journal_kind == "missing_version":
        payload = {"run_manifest": run.run_manifest.model_dump(mode="json")}
    else:
        payload = {
            "schema_version": "2.0",
            "run_manifest": run.run_manifest.model_dump(mode="json"),
        }
    journal_path = run_dir / ".finalize-journal.json"
    journal_path.write_text(json.dumps(payload), encoding="utf-8")

    journal_before = journal_path.read_bytes()
    trace_before = (run_dir / "trace.jsonl").read_bytes()
    with pytest.raises(
        run_context_module._FinalizeRecoveryError,
        match=r"^run_finalize_journal_not_established$",
    ):
        _with_runtime_api_owner(
            runtime_api_env, run_context_module.recover_pending_run_finalize, ctx.store, run_dir
        )

    assert journal_path.read_bytes() == journal_before
    assert (run_dir / "trace.jsonl").read_bytes() == trace_before
    assert "RUN_FINALIZED" not in (run_dir / "trace.jsonl").read_text(encoding="utf-8")


def test_finalize_recovery_requires_exact_manifest_ref_metadata(runtime_api_env) -> None:
    ctx = runtime_api_env["app"].state.runtime_api_ctx
    run_id = "R_terminality_recovery_exact_ref"
    registry_ref = _with_runtime_api_owner(
        runtime_api_env,
        ctx.store.put_json,
        {"registry": {}},
        PutOptions(kind="core.registry.bundle", media_type="application/json"),
    )
    run_dir = runtime_api_env["cas_root"] / "runs" / run_id
    run = _with_runtime_api_owner(
        runtime_api_env,
        RunContext.start,
        store=ctx.store,
        registry_bundle=registry_ref,
        run_id=run_id,
        run_dir=run_dir,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=runtime_api_env["cell_a"],
    )
    pending_manifest = run.run_manifest.model_copy(deep=True)
    pending_manifest.status = "completed"
    pending_manifest.finished_at = datetime.now(UTC).replace(microsecond=0)
    manifest_ref = _with_runtime_api_owner(
        runtime_api_env,
        ctx.store.put_json,
        pending_manifest,
        run_context_module._run_manifest_write_options(pending_manifest),
    )
    wrong_media_ref = manifest_ref.model_copy(update={"media_type": "text/plain"})
    trace_path = run_dir / "trace.jsonl"
    with trace_path.open("a", encoding="utf-8") as handle:
        handle.write(
            TraceRecord(
                run_id=run_id,
                phase="core",
                event="RUN_FINALIZED",
                run_terminality=RunTerminality.TERMINAL,
                tenant_id=runtime_api_env["tenant_a"],
                cell_id=runtime_api_env["cell_a"],
                refs=TraceRefs(outputs=[wrong_media_ref]),
            ).model_dump_json(exclude_none=True)
            + "\n"
        )
    journal_path = run_dir / ".finalize-journal.json"
    journal_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "run_manifest": pending_manifest.model_dump(mode="json"),
            }
        ),
        encoding="utf-8",
    )

    journal_before = journal_path.read_bytes()
    trace_before = trace_path.read_bytes()
    with pytest.raises(
        run_context_module._FinalizeRecoveryError,
        match=r"^run_finalize_trace_manifest_ref_invalid$",
    ):
        _with_runtime_api_owner(
            runtime_api_env, run_context_module.recover_pending_run_finalize, ctx.store, run_dir
        )

    assert journal_path.read_bytes() == journal_before
    assert trace_path.read_bytes() == trace_before
    finalized = [
        TraceRecord.model_validate_json(line)
        for line in trace_path.read_text(encoding="utf-8").splitlines()
        if '"event":"RUN_FINALIZED"' in line
    ]
    assert len(finalized) == 1
    assert finalized[0].refs.outputs == [wrong_media_ref]
    assert ctx.store.for_tenant(runtime_api_env["tenant_a"], runtime_api_env["cell_a"]).has(
        manifest_ref.artifact_id
    )


def test_finalize_recovery_does_not_accept_ambiguous_manifest_outputs(runtime_api_env) -> None:
    ctx = runtime_api_env["app"].state.runtime_api_ctx
    run_id = "R_terminality_recovery_ambiguous_outputs"
    registry_ref = _with_runtime_api_owner(
        runtime_api_env,
        ctx.store.put_json,
        {"registry": {}},
        PutOptions(kind="core.registry.bundle", media_type="application/json"),
    )
    run_dir = runtime_api_env["cas_root"] / "runs" / run_id
    run = _with_runtime_api_owner(
        runtime_api_env,
        RunContext.start,
        store=ctx.store,
        registry_bundle=registry_ref,
        run_id=run_id,
        run_dir=run_dir,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=runtime_api_env["cell_a"],
    )
    pending_manifest = run.run_manifest.model_copy(deep=True)
    pending_manifest.status = "completed"
    pending_manifest.finished_at = datetime.now(UTC).replace(microsecond=0)
    manifest_ref = _with_runtime_api_owner(
        runtime_api_env,
        ctx.store.put_json,
        pending_manifest,
        run_context_module._run_manifest_write_options(pending_manifest),
    )
    decoy_ref = _with_runtime_api_owner(
        runtime_api_env,
        ctx.store.put_json,
        {"not": "the recovered manifest"},
        PutOptions(kind="core.run_manifest", media_type="application/json"),
    )
    trace_path = run_dir / "trace.jsonl"
    with trace_path.open("a", encoding="utf-8") as handle:
        handle.write(
            TraceRecord(
                run_id=run_id,
                phase="core",
                event="RUN_FINALIZED",
                run_terminality=RunTerminality.TERMINAL,
                tenant_id=runtime_api_env["tenant_a"],
                cell_id=runtime_api_env["cell_a"],
                refs=TraceRefs(outputs=[manifest_ref, decoy_ref]),
            ).model_dump_json(exclude_none=True)
            + "\n"
        )
    journal_path = run_dir / ".finalize-journal.json"
    journal_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "run_manifest": pending_manifest.model_dump(mode="json"),
            }
        ),
        encoding="utf-8",
    )

    journal_before = journal_path.read_bytes()
    trace_before = trace_path.read_bytes()
    with pytest.raises(
        run_context_module._FinalizeRecoveryError,
        match=r"^run_finalize_trace_manifest_ref_invalid$",
    ):
        _with_runtime_api_owner(
            runtime_api_env, run_context_module.recover_pending_run_finalize, ctx.store, run_dir
        )

    assert journal_path.read_bytes() == journal_before
    assert trace_path.read_bytes() == trace_before
    finalized = [
        TraceRecord.model_validate_json(line)
        for line in trace_path.read_text(encoding="utf-8").splitlines()
        if '"event":"RUN_FINALIZED"' in line
    ]
    assert len(finalized) == 1
    assert finalized[0].refs.outputs == [manifest_ref, decoy_ref]


def test_run_index_observes_pending_finalize_without_replaying_the_journal(runtime_api_env) -> None:
    ctx = runtime_api_env["app"].state.runtime_api_ctx
    run_id = "R_terminality_cached_journal_recovery"
    registry_ref = _with_runtime_api_owner(
        runtime_api_env,
        ctx.store.put_json,
        {"registry": {}},
        PutOptions(kind="core.registry.bundle", media_type="application/json"),
    )
    run_dir = runtime_api_env["cas_root"] / "runs" / run_id
    run = _with_runtime_api_owner(
        runtime_api_env,
        RunContext.start,
        store=ctx.store,
        registry_bundle=registry_ref,
        run_id=run_id,
        run_dir=run_dir,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=runtime_api_env["cell_a"],
    )
    _with_runtime_api_owner(runtime_api_env, ctx.run_index.refresh, force=True)
    assert (
        _with_runtime_api_owner(
            runtime_api_env, ctx.run_index.get_run, run_id
        ).summary.run_terminality
        is RunTerminality.NON_TERMINAL
    )

    pending_manifest = run.run_manifest.model_copy(deep=True)
    pending_manifest.status = "completed"
    pending_manifest.finished_at = datetime.now(UTC).replace(microsecond=0)
    journal_path = run_dir / ".finalize-journal.json"
    journal_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "run_manifest": pending_manifest.model_dump(mode="json"),
            }
        ),
        encoding="utf-8",
    )
    journal_before = journal_path.read_bytes()
    trace_before = (run_dir / "trace.jsonl").read_bytes()

    _with_runtime_api_owner(runtime_api_env, ctx.run_index.refresh, force=True)

    assert journal_path.read_bytes() == journal_before
    assert (run_dir / "trace.jsonl").read_bytes() == trace_before
    assert (
        _with_runtime_api_owner(
            runtime_api_env, ctx.run_index.get_run, run_id
        ).summary.run_terminality
        is RunTerminality.NON_TERMINAL
    )


def test_signed_run_details_replays_only_the_authorized_current_finalize(
    tmp_path, monkeypatch
) -> None:
    import logging
    from pathlib import Path

    from _helpers.process_run_lifecycle import CachedCounterNode

    from polisyos.core.artifacts import read_core_json_artifact
    from polisyos.core.artifacts.store import FileSystemCAS
    from polisyos.core.registry import build_default_registry_bundle
    from polisyos.core.security.cell import CellSpec, CellTier
    from polisyos.scientist.orchestration.engine.context import ExecutionContext
    from polisyos.scientist.orchestration.engine.executor import WorkflowExecutor
    from polisyos.scientist.orchestration.engine.finalization import (
        FINAL_WORKFLOW_REPORT_STATE_PATH,
        WorkflowStateFinalization,
    )
    from polisyos.scientist.orchestration.engine.registry import NodeRegistry
    from polisyos.scientist.orchestration.engine.state import ExperimentState
    from polisyos.scientist.orchestration.engine.workflow_spec import NodeInvocation, WorkflowSpec
    from tests.unit.runtime.http.test_runtime_api_authz import _MethodSelectionOPA

    cas_root = tmp_path / "cas"
    runs_root = cas_root / "runs"
    catalog_source_selection = build_isolated_candidate_catalog(tmp_path)
    tenant = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    foreign_tenant = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    cell = CellSpec(tier=CellTier.SHARED, region="us-gov-west-1", max_tenants=10)
    other_cell = CellSpec(tier=CellTier.SHARED, region="us-gov-west-1", max_tenants=10)
    store = FileSystemCAS(cas_root).for_tenant(tenant, cell.cell_id)
    run_ids = {
        "healthy": "R_auto_finalize_healthy",
        "selected": "R_auto_finalize_selected",
        "damaged": "R_auto_finalize_damaged",
        "foreign": "R_auto_finalize_foreign",
    }
    monkeypatch.setenv("POLISYOS_RUNNER_BACKEND", "local")
    monkeypatch.setattr(CachedCounterNode, "calls", 0)
    node = CachedCounterNode()
    registry = NodeRegistry()
    registry.register(node)
    workflow = WorkflowSpec(
        workflow_id="auto_finalize_readback",
        nodes=[NodeInvocation(alias="cached", node_id=node.spec.metadata.component_id)],
    )

    with tenant_scope(None, tenant_id=tenant, cell_id=cell.cell_id):
        bundle = build_default_registry_bundle(store, return_selected_profile=True)

        def produce(run_id: str, *, interrupted: bool) -> tuple[ArtifactRef, ArtifactRef]:
            run = RunContext.start(
                store=store,
                registry_bundle=bundle.bundle_ref,
                run_id=run_id,
                tenant_id=tenant,
                cell_id=cell.cell_id,
            )
            context = ExecutionContext(store=store, run=run, logger=logging.getLogger(__name__))
            executor = WorkflowExecutor(context, registry)
            state = ExperimentState(
                run_id=run_id, inputs={"registry_bundle_ref": bundle.bundle_ref}, params={"seed": 3}
            )
            terminal_inputs: list[ArtifactRef] = []
            emit = run._emit_record

            def observe_terminal(phase, event, **kwargs):
                if phase == "core" and event == "RUN_FINALIZED":
                    terminal_inputs.extend(kwargs["inputs"])
                    if interrupted:
                        raise OSError("before terminal append")
                return emit(phase, event, **kwargs)

            with monkeypatch.context() as fault:
                fault.setattr(run, "_emit_record", observe_terminal)
                if interrupted:
                    with pytest.raises(OSError, match="before terminal append"):
                        executor.execute(workflow, state)
                else:
                    assert executor.execute(workflow, state).run_ref is not None
            (selected,) = terminal_inputs
            receipt = WorkflowStateFinalization.model_validate(
                read_core_json_artifact(store, selected).value
            )
            report = next(
                binding.artifact_ref
                for binding in receipt.output_bindings
                if binding.state_path == FINAL_WORKFLOW_REPORT_STATE_PATH
            )
            return selected, report

        _, healthy_report = produce(run_ids["healthy"], interrupted=False)
        selected_receipt, selected_report = produce(run_ids["selected"], interrupted=True)
        produce(run_ids["damaged"], interrupted=True)

    foreign_store = FileSystemCAS(cas_root).for_tenant(foreign_tenant, cell.cell_id)
    with tenant_scope(None, tenant_id=foreign_tenant, cell_id=cell.cell_id):
        registry_ref = foreign_store.put_json(
            {"fixture": "foreign-auto-finalize"},
            PutOptions(kind="core.registry_bundle", media_type="application/json"),
            return_selected_profile=True,
        )
        foreign_run = RunContext.start(
            store=foreign_store,
            registry_bundle=registry_ref,
            run_id=run_ids["foreign"],
            tenant_id=foreign_tenant,
            cell_id=cell.cell_id,
        )
        foreign_run.suspend_for_resume()

    def journal_path(name: str) -> Path:
        return runs_root / run_ids[name] / ".finalize-journal.json"

    def trace_path(name: str) -> Path:
        return runs_root / run_ids[name] / "trace.jsonl"

    journal_path("foreign").write_bytes(b'{"malformed-journal":')
    damaged = json.loads(journal_path("damaged").read_bytes())
    # This is a valid CAS artifact in the right tenant, but it was never
    # recorded as an output of this run's durable producer history.
    damaged["run_manifest"]["outputs"].append(healthy_report.model_dump(mode="json"))
    journal_path("damaged").write_text(json.dumps(damaged), encoding="utf-8")
    pending = {
        name: (journal_path(name).read_bytes(), trace_path(name).read_bytes())
        for name in ("selected", "damaged", "foreign")
    }

    def assert_unchanged(name: str) -> None:
        assert (journal_path(name).read_bytes(), trace_path(name).read_bytes()) == pending[name]

    def trusted_reader(policy):
        client, _, provider = _build_secure_client(
            {"cas_root": cas_root, "tenant_a": tenant, "tenant_b": foreign_tenant},
            opa_client=policy,
            claims_by_token={},
            catalog_source_selection=catalog_source_selection,
            cell_spec=cell,
            repo_root=Path.cwd(),
        )
        headers = {}
        for role, owner, cell_id, roles in (
            ("analyst", tenant, cell.cell_id, frozenset({PolicyOSRole.ANALYST})),
            ("viewer", tenant, cell.cell_id, frozenset({PolicyOSRole.VIEWER})),
            ("other_tenant", foreign_tenant, cell.cell_id, frozenset({PolicyOSRole.ANALYST})),
            ("foreign_viewer", foreign_tenant, cell.cell_id, frozenset({PolicyOSRole.VIEWER})),
            ("other_cell", tenant, other_cell.cell_id, frozenset({PolicyOSRole.ANALYST})),
        ):
            bearer = _fixture_bearer(f"auto-finalize-{role}")
            provider.put_claim(
                bearer,
                _claims(
                    tenant_id=owner, cell_id=cell_id, jti=f"jwt-auto-finalize-{role}", roles=roles
                ),
            )
            headers[role] = {"Authorization": f"Bearer {bearer}", "X-Tenant-ID": owner}
        return client, headers

    selected_route = f"/api/v1/runs/{run_ids['selected']}"
    denied_client, denied_headers = trusted_reader(_MethodSelectionOPA(decision="deny"))
    with denied_client:
        denied = denied_client.get(selected_route, headers=denied_headers["analyst"])
        assert denied.status_code == 200, denied.text
        assert denied.json()["run"]["workflow_report_ref"] is None
        assert_unchanged("selected")

    client, headers = trusted_reader(_AllowOPA())
    with client:
        healthy = client.get(f"/api/v1/runs/{run_ids['healthy']}", headers=headers["analyst"])
        assert healthy.status_code == 200, healthy.text
        assert healthy.json()["run"]["workflow_report_ref"] == healthy_report.model_dump(
            mode="json"
        )
        for name in pending:
            assert_unchanged(name)
        for role, expected_status in (("viewer", 200), ("other_tenant", 403), ("other_cell", 403)):
            restricted = client.get(selected_route, headers=headers[role])
            assert restricted.status_code == expected_status, restricted.text
            assert_unchanged("selected")
        foreign_view = client.get(
            f"/api/v1/runs/{run_ids['foreign']}", headers=headers["foreign_viewer"]
        )
        assert foreign_view.status_code == 200, foreign_view.text
        assert foreign_view.json()["run"]["workflow_report_ref"] is None
        assert_unchanged("foreign")
        started_at = json.loads(pending["selected"][1].splitlines()[0])["ts"]
        dated = client.get(
            selected_route, params={"valid_at": started_at}, headers=headers["analyst"]
        )
        assert dated.status_code == 200, dated.text
        assert dated.json()["run"]["workflow_report_ref"] is None
        assert_unchanged("selected")

        refused = client.get(f"/api/v1/runs/{run_ids['damaged']}", headers=headers["analyst"])
        assert refused.status_code == 409, refused.text
        assert refused.json()["code"] == "run_finalize_recovery_unavailable"
        assert_unchanged("damaged")
        restored = client.get(selected_route, headers=headers["analyst"])
        assert restored.status_code == 200, restored.text
        assert restored.json()["run"]["workflow_report_ref"] == selected_report.model_dump(
            mode="json"
        )
        assert not journal_path("selected").exists()
        sealed_trace = trace_path("selected").read_bytes()
        terminal = [
            row
            for line in sealed_trace.splitlines()
            if (row := json.loads(line))["event"] == "RUN_FINALIZED"
        ]
        (one_terminal,) = terminal
        assert one_terminal["refs"]["inputs"] == [selected_receipt.model_dump(mode="json")]

        again = client.get(selected_route, headers=headers["analyst"])
        assert again.status_code == 200, again.text
        assert (
            again.json()["run"]["workflow_report_ref"]
            == restored.json()["run"]["workflow_report_ref"]
        )
        assert trace_path("selected").read_bytes() == sealed_trace
        assert_unchanged("damaged")
        assert_unchanged("foreign")
    assert CachedCounterNode.calls == 3


def test_finalize_keeps_journal_when_required_local_trace_write_fails(
    runtime_api_env,
    monkeypatch,
) -> None:
    monkeypatch.setenv("POLISYOS_AUDIT_CHAIN_ENABLED", "1")
    monkeypatch.delenv("POLISYOS_AUDIT_HOT_TIER_URL", raising=False)
    monkeypatch.delenv("POLISYOS_AUDIT_COLD_TIER_BUCKET", raising=False)
    ctx = runtime_api_env["app"].state.runtime_api_ctx
    run_id = "R_terminality_required_trace_failure"
    registry_ref = _with_runtime_api_owner(
        runtime_api_env,
        ctx.store.put_json,
        {"registry": {}},
        PutOptions(kind="core.registry.bundle", media_type="application/json"),
    )
    run_dir = runtime_api_env["cas_root"] / "runs" / run_id
    run = _with_runtime_api_owner(
        runtime_api_env,
        RunContext.start,
        store=ctx.store,
        registry_bundle=registry_ref,
        run_id=run_id,
        run_dir=run_dir,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=runtime_api_env["cell_a"],
    )
    original_emit = JsonlTraceSink.emit

    def _fail_terminal_write(self, record: TraceRecord) -> None:
        if record.event == "RUN_FINALIZED":
            raise OSError("simulated required trace failure")
        original_emit(self, record)

    monkeypatch.setattr(JsonlTraceSink, "emit", _fail_terminal_write)

    with pytest.raises(OSError, match="required trace failure"):
        _with_runtime_api_owner(runtime_api_env, run.finalize, status="completed")

    assert (run_dir / ".finalize-journal.json").exists()
    assert "RUN_FINALIZED" not in (run_dir / "trace.jsonl").read_text(encoding="utf-8")
    if run._audit_sink is not None:
        run._audit_sink.close()


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_native_finalize_crash_recovery_preserves_report_for_fresh_signed_reader(
    tmp_path, monkeypatch, mode: str
) -> None:
    """A fresh Core recovery and a secured Runtime read see the producer's exact selection."""
    import logging
    from pathlib import Path

    from _helpers.process_run_lifecycle import CachedCounterNode

    from polisyos.core.artifacts import read_core_json_artifact
    from polisyos.core.artifacts.store import FileSystemCAS
    from polisyos.core.registry import build_default_registry_bundle
    from polisyos.core.security.cell import CellSpec, CellTier
    from polisyos.runtime.http.services.adapters.core_run import load_terminal_core_run_source
    from polisyos.scientist.orchestration.engine.async_executor import AsyncWorkflowExecutor
    from polisyos.scientist.orchestration.engine.context import ExecutionContext
    from polisyos.scientist.orchestration.engine.executor import WorkflowExecutor
    from polisyos.scientist.orchestration.engine.finalization import (
        FINAL_WORKFLOW_REPORT_STATE_PATH,
        WorkflowStateFinalization,
    )
    from polisyos.scientist.orchestration.engine.registry import NodeRegistry
    from polisyos.scientist.orchestration.engine.state import ExperimentState
    from polisyos.scientist.orchestration.engine.workflow_spec import NodeInvocation, WorkflowSpec

    cas_root = tmp_path / "cas"
    runs = cas_root / "runs"
    catalog_source_selection = build_isolated_candidate_catalog(tmp_path)
    tenant = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    foreign_tenant = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    cell = CellSpec(tier=CellTier.SHARED, region="us-gov-west-1", max_tenants=10)
    store = FileSystemCAS(cas_root).for_tenant(tenant, cell.cell_id)
    fresh = FileSystemCAS(cas_root).for_tenant(tenant, cell.cell_id)
    monkeypatch.setenv("POLISYOS_RUNNER_BACKEND", "local")
    monkeypatch.setattr(CachedCounterNode, "calls", 0)
    node = CachedCounterNode()
    registry = NodeRegistry()
    registry.register(node)
    workflow = WorkflowSpec(
        workflow_id=f"state01_native_{mode}",
        nodes=[NodeInvocation(alias="cached", node_id=node.spec.metadata.component_id)],
    )
    cuts = ("normal", "before_manifest", "after_manifest", "before_terminal", "after_terminal")
    with tenant_scope(None, tenant_id=tenant, cell_id=cell.cell_id):
        bundle = build_default_registry_bundle(store, return_selected_profile=True)

        def produce_at_cut(cut: str) -> tuple[str, ArtifactRef]:
            run_id = f"R_state01_{mode}_{cut}"
            run_dir = runs / run_id
            journal_path = run_dir / ".finalize-journal.json"
            run = RunContext.start(
                store=store,
                registry_bundle=bundle.bundle_ref,
                run_id=run_id,
                tenant_id=tenant,
                cell_id=cell.cell_id,
            )
            context = ExecutionContext(store=store, run=run, logger=logging.getLogger(__name__))
            state = ExperimentState(
                run_id=run_id, inputs={"registry_bundle_ref": bundle.bundle_ref}, params={"seed": 3}
            )
            supplied: list[ArtifactRef] = []
            manifests: list[ArtifactRef] = []
            finalize, put_json, emit = run.finalize, store.put_json, run._emit_record

            def capture_finalize(*args, **kwargs):
                supplied.append(kwargs["workflow_finalization_ref"])
                return finalize(*args, **kwargs)

            def persist_manifest(obj, opts=None, canon_spec=None, *, return_selected_profile=False):
                is_terminal_manifest = getattr(opts, "kind", None) == "core.run_manifest"
                if is_terminal_manifest and cut == "before_manifest":
                    raise OSError(cut)
                ref = put_json(
                    obj,
                    opts,
                    canon_spec=canon_spec,
                    return_selected_profile=return_selected_profile,
                )
                if is_terminal_manifest:
                    manifests.append(ref)
                    if cut == "after_manifest":
                        raise OSError(cut)
                return ref

            def emit_terminal(phase, event, **kwargs):
                if phase == "core" and event == "RUN_FINALIZED" and cut == "before_terminal":
                    raise OSError(cut)
                return emit(phase, event, **kwargs)

            def crash_at_clear(_run_dir):
                raise OSError(cut)

            def execute():
                if mode == "async":
                    return asyncio.run(
                        AsyncWorkflowExecutor(context, registry).execute(workflow, state)
                    )
                return WorkflowExecutor(context, registry).execute(workflow, state)

            with monkeypatch.context() as fault:
                fault.setattr(run, "finalize", capture_finalize)
                fault.setattr(store, "put_json", persist_manifest)
                fault.setattr(run, "_emit_record", emit_terminal)
                if cut == "after_terminal":
                    fault.setattr(run_context_module, "_clear_finalize_journal", crash_at_clear)
                if cut == "normal":
                    assert execute().run_ref is not None
                else:
                    with pytest.raises(OSError, match=cut):
                        execute()

            (expected,) = supplied
            expected_bytes = fresh.get_bytes(expected)
            before_recovery = (run_dir / "trace.jsonl").read_bytes()
            if cut != "normal":
                assert journal_path.exists()
                journal = json.loads(journal_path.read_bytes())
                assert journal["workflow_finalization_ref"] == expected.model_dump(mode="json")
                assert (b'"event":"RUN_FINALIZED"' in before_recovery) == (cut == "after_terminal")
                recovered = run_context_module.recover_pending_run_finalize(fresh, run_dir)
                assert recovered is not None
                if manifests:
                    assert recovered == manifests[0]
                if cut == "after_terminal":
                    assert (run_dir / "trace.jsonl").read_bytes() == before_recovery
            assert not journal_path.exists()
            terminal = load_terminal_core_run_source(
                store=fresh, core_runs_root=runs, run_id=run_id
            )
            assert terminal.workflow_finalization_ref == expected
            assert terminal.manifest.outputs.count(expected) == 1
            assert fresh.get_bytes(expected) == expected_bytes
            settled_trace = terminal.trace_path.read_bytes()
            assert run_context_module.recover_pending_run_finalize(fresh, run_dir) is None
            assert terminal.trace_path.read_bytes() == settled_trace
            assert settled_trace.count(b'"event":"RUN_FINALIZED"') == 1
            receipt = WorkflowStateFinalization.model_validate(
                read_core_json_artifact(fresh, expected).value
            )
            final_state = ExperimentState.model_validate(
                read_core_json_artifact(fresh, receipt.final_state_ref).value
            )
            assert final_state.params["cached_counter"] == CachedCounterNode.calls
            report = next(
                binding.artifact_ref
                for binding in receipt.output_bindings
                if binding.state_path == FINAL_WORKFLOW_REPORT_STATE_PATH
            )
            return run_id, report

        reports = dict(produce_at_cut(cut) for cut in cuts)

    assert CachedCounterNode.calls == len(cuts)
    client, _, provider = _build_secure_client(
        {"cas_root": cas_root, "tenant_a": tenant, "tenant_b": foreign_tenant},
        opa_client=_AllowOPA(),
        claims_by_token={},
        catalog_source_selection=catalog_source_selection,
        cell_spec=cell,
        repo_root=Path.cwd(),
    )
    bearer = _fixture_bearer(f"state01-{mode}")
    provider.put_claim(
        bearer,
        _claims(
            tenant_id=tenant,
            cell_id=cell.cell_id,
            jti=f"jwt-state01-{mode}",
            roles=frozenset({PolicyOSRole.ANALYST}),
        ),
    )
    headers = {"Authorization": f"Bearer {bearer}", "X-Tenant-ID": tenant}
    with client:
        for run_id, report in reports.items():
            response = client.get(f"/api/v1/runs/{run_id}", headers=headers)
            assert response.status_code == 200, response.text
            view = response.json()["run"]
            assert view["status"] == "ok"
            assert view["has_workflow_report"] is True
            assert view["workflow_report_ref"] == report.model_dump(mode="json")
            assert "core_run_workflow_finalization_unavailable" not in view["warnings"]
    assert CachedCounterNode.calls == len(cuts)


def test_finalize_isolates_optional_audit_emit_and_close_failures(runtime_api_env) -> None:
    class _FailingOptionalAuditSink:
        def emit(self, _record: TraceRecord) -> None:
            raise AttributeError("simulated optional audit emit failure")

        def close(self) -> None:
            raise KeyError("simulated optional audit close failure")

    ctx = runtime_api_env["app"].state.runtime_api_ctx
    run_id = "R_terminality_optional_audit_failure"
    registry_ref = _with_runtime_api_owner(
        runtime_api_env,
        ctx.store.put_json,
        {"registry": {}},
        PutOptions(kind="core.registry.bundle", media_type="application/json"),
    )
    run_dir = runtime_api_env["cas_root"] / "runs" / run_id
    run = _with_runtime_api_owner(
        runtime_api_env,
        RunContext.start,
        store=ctx.store,
        registry_bundle=registry_ref,
        run_id=run_id,
        run_dir=run_dir,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=runtime_api_env["cell_a"],
    )
    run._audit_sink = _FailingOptionalAuditSink()

    manifest_ref = _with_runtime_api_owner(runtime_api_env, run.finalize, status="completed")

    assert manifest_ref.kind == "core.run_manifest"
    assert (run_dir / ".finalize-journal.json").exists() is False
    finalized = [
        TraceRecord.model_validate_json(line)
        for line in (run_dir / "trace.jsonl").read_text(encoding="utf-8").splitlines()
        if '"event":"RUN_FINALIZED"' in line
    ]
    assert len(finalized) == 1
    assert finalized[0].run_terminality is RunTerminality.TERMINAL


@pytest.mark.parametrize(
    "terminal_error",
    [None, "run_finalize_trace_owner_scope_mismatch", "run_finalize_trace_manifest_ref_invalid"],
)
def test_recovery_requires_an_unambiguous_owned_terminal_fact(
    runtime_api_env, terminal_error: str | None
) -> None:
    ctx = runtime_api_env["app"].state.runtime_api_ctx
    run_id = "R_terminality_recovery_binding"
    registry_ref = _with_runtime_api_owner(
        runtime_api_env,
        ctx.store.put_json,
        {"registry": {}},
        PutOptions(kind="core.registry.bundle", media_type="application/json"),
    )
    run_dir = runtime_api_env["cas_root"] / "runs" / run_id
    run = _with_runtime_api_owner(
        runtime_api_env,
        RunContext.start,
        store=ctx.store,
        registry_bundle=registry_ref,
        run_id=run_id,
        run_dir=run_dir,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=runtime_api_env["cell_a"],
    )
    trace_path = run_dir / "trace.jsonl"
    if terminal_error is not None:
        scoped = terminal_error == "run_finalize_trace_manifest_ref_invalid"
        with trace_path.open("a", encoding="utf-8") as handle:
            handle.write(
                TraceRecord(
                    run_id=run_id,
                    tenant_id=runtime_api_env["tenant_a"] if scoped else None,
                    cell_id=runtime_api_env["cell_a"] if scoped else None,
                    phase="core",
                    event="RUN_FINALIZED",
                    run_terminality=RunTerminality.TERMINAL,
                ).model_dump_json(exclude_none=True)
                + "\n"
            )
    pending_manifest = run.run_manifest.model_copy(deep=True)
    pending_manifest.status = "completed"
    pending_manifest.finished_at = datetime.now(UTC).replace(microsecond=0)
    journal_path = run_dir / ".finalize-journal.json"
    journal_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "run_manifest": pending_manifest.model_dump(mode="json"),
            }
        ),
        encoding="utf-8",
    )

    journal_before = journal_path.read_bytes()
    trace_before = trace_path.read_bytes()
    _with_runtime_api_owner(runtime_api_env, ctx.run_index.refresh, force=True)
    assert journal_path.read_bytes() == journal_before
    assert trace_path.read_bytes() == trace_before

    # Appending a second terminal event to "repair" an unlinked first one
    # would leave two contradictory closure facts. Preserve it for review.
    if terminal_error is not None:
        with pytest.raises(run_context_module._FinalizeRecoveryError, match=f"^{terminal_error}$"):
            _with_runtime_api_owner(
                runtime_api_env, run_context_module.recover_pending_run_finalize, ctx.store, run_dir
            )
        assert journal_path.read_bytes() == journal_before
        assert trace_path.read_bytes() == trace_before
        return

    _with_runtime_api_owner(
        runtime_api_env, run_context_module.recover_pending_run_finalize, ctx.store, run_dir
    )
    assert journal_path.exists() is False
    finalized = [
        record
        for record in (
            TraceRecord.model_validate_json(line)
            for line in trace_path.read_text(encoding="utf-8").splitlines()
        )
        if record.phase == "core" and record.event == "RUN_FINALIZED"
    ]
    assert len(finalized) == 1
    assert len(finalized[0].refs.outputs) == 1
    assert finalized[0].refs.outputs[0].kind == "core.run_manifest"


def test_model_input_inventory_first_get_and_followup_are_private(
    runtime_api_env, tmp_path, monkeypatch
) -> None:
    """Exercise the dashboard request without a cursor, then resume after no visible rows."""
    from polisyos.runtime.http.routes import runs as routes
    from tests.unit.runtime.http.routes import test_runs_model_input_use_actions as inventory

    # Mount the real discovery store on the HTTP fixture. Keep its source
    # resolver scoped to this projection so the other route owners still run.
    with monkeypatch.context() as setup:
        case = inventory._case(tmp_path, setup)
        resolver = inventory.ControlPlaneService.resolve_completed_control_job_core_run_source
        inventory._action(case, "zzz-real")
        other = inventory._put(
            case.store,
            "runtime.control_job_payload.acquisition",
            "other-kind",
            payload={"action_kind": "runtime.evidence.candidate_experiment.reuse"},
        )
        inventory._job(
            case,
            job_id="aaa-other",
            kind="acquisition",
            run_id="logical-run",
            payload_ref=str(other.artifact_id),
        )
    discover = routes._model_input_use_actions_for_indexed_run

    def mount(_run: Any, *, store: Any, control_service: Any, window: Any) -> Any:
        assert window.recipient_ref
        with monkeypatch.context() as local:
            local.setattr(
                inventory.ControlPlaneService,
                "resolve_completed_control_job_core_run_source",
                resolver,
            )
            return discover(case.run, store=case.store, control_service=case.control, window=window)

    monkeypatch.setattr(routes, "_model_input_use_actions_for_indexed_run", mount)
    client = runtime_api_env["client"]
    path = f"/api/v1/runs/{runtime_api_env['core_run_id']}"
    first = client.get(path, params={"model_input_page_size": 1})
    assert first.status_code == 200, first.text
    assert first.headers["cache-control"] == "no-store"
    start = first.json()["run"]["model_input_use_actions"]
    assert start["actions"] == []
    assert start["page"]["count"] == 1 and start["page"]["total"] == 2
    token = start["page"]["next_cursor"]
    assert token
    second = client.get(
        path, params={"model_input_actions_cursor": token, "model_input_page_size": 2}
    )
    assert second.status_code == 200, second.text
    assert second.headers["cache-control"] == "no-store"
    end = second.json()["run"]["model_input_use_actions"]
    assert [item["action_job_id"] for item in end["actions"]] == ["zzz-real"]
    assert end["page"].get("next_cursor") is None
    assert end["inventory_status"] == "limited"
    complete = client.get(path)
    assert complete.status_code == 200, complete.text
    assert complete.headers["cache-control"] == "no-store"
    assert complete.json()["run"]["model_input_use_actions"]["inventory_status"] == "complete"


def test_get_run_details_returns_normalized_payload(runtime_api_env) -> None:
    client = runtime_api_env["client"]

    core = client.get(f"/api/v1/runs/{runtime_api_env['core_run_id']}")
    assert core.status_code == 200
    core_payload = core.json()["run"]
    assert core_payload["source_kind"] == "core_run"
    assert core_payload["has_workflow_report"] is True
    assert core_payload["tenant_id"] == runtime_api_env["tenant_a"]
    assert core_payload["execution_profile"] == "governed"
    assert core_payload["control_job_id"] == "job_ctrl_fixture_001"
    assert core.headers["Cache-Control"] == "no-store"
    missing = client.get(
        f"/api/v1/runs/{runtime_api_env['core_run_id']}/model-input-use/missing-action/n5-result"
    )
    assert missing.status_code in {403, 404}, missing.text
    assert missing.headers["Cache-Control"] == "no-store"
    for inventory in ("actions", "observations"):
        stale = client.get(
            f"/api/v1/runs/{runtime_api_env['core_run_id']}",
            params={f"model_input_{inventory}_cursor": "not-a-current-listing"},
        )
        assert stale.status_code == 409, stale.text
        assert stale.headers["Cache-Control"] == "no-store"
        assert stale.json()["code"] == "run_list_cursor_expired"
        assert "run" not in stale.json()
    assert (
        core_payload["capability_manifest_ref"]["artifact_id"]
        == runtime_api_env["capability_manifest_artifact_id"]
    )

    secondary = client.get(f"/api/v1/runs/{runtime_api_env['core_run_id_secondary']}")
    assert secondary.status_code == 200
    secondary_payload = secondary.json()["run"]
    assert secondary_payload["source_kind"] == "core_run"
    assert secondary_payload["tenant_id"] == runtime_api_env["tenant_a"]
    assert secondary_payload["execution_profile"] is None


@pytest.mark.parametrize("selected_result_scope_control", [False, True])
def test_model_input_use_result_ignores_mutable_completed_progress_without_terminal_event(
    runtime_api_env,
    monkeypatch,
    selected_result_scope_control: bool,
) -> None:
    """A completed job row cannot establish a selected result without lifecycle proof."""
    from polisyos.core.contracts.runtime import (
        RunModelInputUseN5SuccessorProjection,
    )
    from polisyos.runtime.http.services.control_plane_store import (
        ControlJobExecutionScope,
        ControlJobRecord,
    )

    app = runtime_api_env["app"]
    context = app.state.runtime_api_ctx
    control_service = app.state._control_service
    job_id = "job-model-input-use-no-terminal"
    run_id = runtime_api_env["core_run_id"]
    payload_ref = "sha256:" + "a" * 64
    now = datetime.now(UTC)
    job = ControlJobRecord(
        job_id=job_id,
        kind="acquisition",
        state="completed",
        run_id=run_id,
        pipeline_id=None,
        requested_execution_profile=None,
        effective_execution_profile="dev",
        policy_flags={},
        capability_manifest_ref=None,
        payload_ref=payload_ref,
        submitted_by="fixture-actor",
        created_at=now,
        started_at=now,
        finished_at=now,
        lease_owner=None,
        lease_expires_at=None,
        attempt=1,
        error_message=None,
        # These mutable fields are deliberately success-shaped and must be ignored.
        progress={
            "receipt_phase": "terminal",
            "terminal_receipt_ref": "sha256:" + "b" * 64,
            "model_input_use": {"forged": True},
            "semantic_input_limitation_codes": ["forged_caller_limitation"],
        },
    )
    scope = ControlJobExecutionScope(
        status="established",
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=runtime_api_env["cell_a"],
        actor_subject="fixture-actor",
        actor_authenticated=True,
        actor_roles=("operator",),
    )
    refs = {
        "compiled_ref": (
            "runtime.compiled_recursive_generation_cycle",
            "application/json",
        ),
        "blocked_execution_ref": (
            "runtime.quality.generic_cycle_simulation_n5_execution",
            "application/json",
        ),
        "routing_report_ref": (
            "runtime.quality.model_input_routing_report",
            "application/json",
        ),
        "activation_receipt_ref": (
            "epoch.activated_overlay_admission_receipt",
            "application/vnd.polisyos.epoch+json",
        ),
    }
    request_payload = {
        name: ArtifactRef(
            artifact_id="sha256:" + str(index) * 64,
            kind=kind,
            media_type=media_type,
            manifest_profile_sha256="sha256:" + "f" * 64,
        ).model_dump(mode="json")
        for index, (name, (kind, media_type)) in enumerate(refs.items(), start=1)
    }
    request_payload.update({"observation_id": "obs-1", "idempotency_key": "request-1"})
    payload = {
        "action_kind": "runtime.evidence.model_input.use",
        "tenant_id": runtime_api_env["tenant_a"],
        "cell_id": runtime_api_env["cell_a"],
        "run_id": run_id,
        "route_id": "route-1",
        "decision_ref": "sha256:" + "c" * 64,
        "request": request_payload,
    }

    from types import SimpleNamespace

    from polisyos.runtime.http.services import (
        acquisition_n5_projection,
        model_input_successor_action,
    )
    from polisyos.runtime.quality.generic_simulation_admission import GenericN5ResolvedResult
    from polisyos.runtime.quality.joint_simulation_horizon import JointSimulationResult

    def selected_ref(kind: str, fill: str) -> ArtifactRef:
        return ArtifactRef(
            artifact_id="sha256:" + fill * 64,
            kind=kind,
            media_type="application/json",
            manifest_profile_sha256="sha256:" + "f" * 64,
        )

    checkpoint = model_input_successor_action.ModelInputUseActionCheckpoint(
        phase_ref=selected_ref("runtime.quality.model_input_use_action_phase", "5"),
        semantic_successor_ref=selected_ref("runtime.quality.model_input_successor_selection", "6"),
        execution_ref=selected_ref("runtime.quality.generic_cycle_simulation_n5_execution", "7"),
        result_ref=selected_ref("polisyos.runtime.joint_simulation_result", "8"),
    )

    class _StoreWithoutTerminal:
        def get_job(self, selected_job_id: str):
            assert selected_job_id == job_id
            return job

        def _reconcile_control_job_creation_envelope(self, selected_job):
            assert selected_job is job
            return scope, None

        def get_job_created_event_payload(self, selected_job_id: str):
            assert selected_job_id == job_id
            return {
                "job_id": job_id,
                "run_id": run_id,
                "job_kind": "acquisition",
                "payload_ref": payload_ref,
            }

        def get_job_terminal_source_event_record(self, selected_job_id: str):
            assert selected_job_id == job_id
            if selected_result_scope_control:
                return SimpleNamespace(
                    event_type="job_completed",
                    job_id=job_id,
                    payload={
                        "state": "completed",
                        "attempt": job.attempt,
                        "lease_owner": "fixture-lease",
                    },
                )
            raise RuntimeError("control job terminal event is unavailable")

        def get_job_completed_outbox_event(self, selected_job_id: str):
            assert selected_job_id == job_id
            return SimpleNamespace(
                topic="control.job.completed",
                event_key=f"{job_id}:job_completed",
                job_id=job_id,
                run_id=run_id,
                payload={
                    "state": "completed",
                    "attempt": job.attempt,
                    "lease_owner": "fixture-lease",
                    "progress": {
                        "receipt_phase": "terminal",
                        "terminal_receipt_ref": str(checkpoint.execution_ref.artifact_id),
                        "model_input_use": checkpoint.model_dump(mode="json"),
                    },
                },
            )

    with monkeypatch.context() as scoped:
        scoped.setattr(control_service, "_control_store", _StoreWithoutTerminal())
        scoped.setattr(
            control_service,
            "_load_payload_ref",
            lambda selected_ref, *, kind: payload
            if selected_ref == payload_ref and kind == "runtime.control_job_payload.acquisition"
            else pytest.fail("unexpected action payload read"),
        )

        if selected_result_scope_control:
            from polisyos.runtime.http.services.acquisition_action_service import (
                AcquisitionActionService,
            )

            # This boundary control isolates manifest authorization ordering;
            # the real served PA2/DS9/action chain is covered independently.
            action_service = object.__new__(AcquisitionActionService)
            action_service.control_service = control_service
            origin = SimpleNamespace(
                run_id=run_id,
                source_job_id="source-job",
                source_cycle=SimpleNamespace(
                    design_problem_ref="sha256:" + "1" * 64,
                    cycle_index=0,
                    selected_candidate_ref="candidate-model-input",
                    selected_candidate_content_hash="sha256:" + "2" * 64,
                ),
                n5_execution_ref=ArtifactRef.model_validate(
                    request_payload["blocked_execution_ref"]
                ),
                routing_report=SimpleNamespace(
                    obligation_set_ref=selected_ref(
                        "runtime.quality.model_input_obligation_set", "9"
                    )
                ),
                routing_report_ref=ArtifactRef.model_validate(
                    request_payload["routing_report_ref"]
                ),
            )
            selection = SimpleNamespace(job_id=job_id, route_id=payload["route_id"], origin=origin)
            scoped.setattr(
                model_input_successor_action,
                "resolve_model_input_successor_history",
                lambda *args, **kwargs: selection,
            )
            scoped.setattr(
                type(action_service),
                "require_model_input_use_decision_history",
                lambda *args, **kwargs: None,
            )
            unknown_result = JointSimulationResult.model_construct()
            assert unknown_result.verified_semantic_input_limitation_codes is None
            scoped.setattr(
                model_input_successor_action,
                "verify_model_input_use_result",
                lambda *args, **kwargs: GenericN5ResolvedResult(
                    result=unknown_result, request=None
                ),
            )
            calls = []

            def refuse_selected_result(*args, **kwargs):
                calls.append("selected_result_scope")
                raise ArtifactOwnershipError("selected-result-scope-refused")

            scoped.setattr(
                acquisition_n5_projection,
                "read_selected_n5_result_manifest",
                refuse_selected_result,
            )
            with pytest.raises(ArtifactOwnershipError, match="selected-result-scope-refused"):
                runs_routes._model_input_use_n5_successor_projection(
                    run_id=run_id,
                    action_job_id=job_id,
                    tenant_id=runtime_api_env["tenant_a"],
                    cell_id=runtime_api_env["cell_a"],
                    store=context.store,
                    control_service=control_service,
                    action_service=action_service,
                )
            assert calls == ["selected_result_scope"]
            return

        projection = runs_routes._model_input_use_n5_successor_projection(
            run_id=run_id,
            action_job_id=job_id,
            tenant_id=runtime_api_env["tenant_a"],
            cell_id=runtime_api_env["cell_a"],
            store=context.store,
            control_service=control_service,
        )

    selected = RunModelInputUseN5SuccessorProjection.model_validate(
        projection.model_dump(mode="json")
    )
    assert selected.action_status == "completed"
    assert selected.result_status == "not_established"
    assert selected.limitation_code == "model_input_use_action_terminal_not_established"
    assert selected.semantic_successor_ref is None
    assert selected.n5_execution_ref is None
    assert selected.simulation_result_ref is None
    assert selected.result_body is None
    assert selected.semantic_input_limitation_codes == ()
    assert "semantic_input_limitation_codes" not in selected.model_dump(mode="json")


def test_get_run_predictive_calibration_exposes_only_the_typed_limited_attachment(
    runtime_api_env,
    monkeypatch,
) -> None:
    context = runtime_api_env["app"].state.runtime_api_ctx
    run = context.run_index.get_run(runtime_api_env["core_run_id"])
    selected_run_ref = run.details.manifest_ref
    assert selected_run_ref is not None
    selected_input_refs = tuple(run.details.root_artifacts)
    assert selected_input_refs
    association_ref = ArtifactRef(
        artifact_id="sha256:" + "f" * 64,
        kind="runtime.predictive_calibration_association",
        media_type="application/json",
        manifest_profile_sha256="sha256:" + "e" * 64,
    )
    from polisyos.runtime.http.openapi_contract import _predictive_calibration_success_examples

    association_example = _predictive_calibration_success_examples()[
        "controlled_insufficient_history_candidate"
    ]["value"]["association"]
    association = PredictiveCalibrationAssociation(
        event_id="evt_run_predictive_calibration_fixture",
        intent_id="intent-run-predictive-calibration-fixture",
        request_sha256="a" * 64,
        run_id=run.details.run_id,
        control_run_id="control-run-fixture",
        job_id=run.details.control_job_id or "",
        tenant_id=run.details.tenant_id or "",
        cell_id=run.details.cell_id or "",
        run_manifest_ref=selected_run_ref,
        candidate_source_ref=selected_input_refs[0],
        observed_source_ref=selected_input_refs[0],
        model_spec_ref=selected_input_refs[0],
        policy_spec_ref=selected_input_refs[0],
        calibration_rule_ref=selected_input_refs[0],
        backtest_report_ref=selected_input_refs[0],
        empirical_evidence_ref=selected_input_refs[0],
        uncertainty_bundle_ref=selected_input_refs[0],
        observed_numerator=3,
        observed_denominator=4,
        observed_hit_rate=0.75,
        owner_suitability="limited",
        s10=PredictiveCalibrationS10Summary.model_validate(association_example["s10"]),
        may_not_use_for=tuple(association_example["may_not_use_for"]),
        created_at=datetime(2026, 10, 12, tzinfo=UTC),
    )
    observed_calls: list[tuple[str, str, str]] = []

    def _read_association(**kwargs):
        observed_run = kwargs["run"]
        event_log = kwargs["event_log"]
        observed_calls.append(
            (
                observed_run.details.run_id,
                observed_run.details.control_job_id or "",
                type(event_log).__name__,
            )
        )
        return PredictiveCalibrationResolution(association_ref, association)

    monkeypatch.setattr(
        runs_routes,
        "load_run_predictive_calibration",
        _read_association,
    )

    response = runtime_api_env["client"].get(
        f"/api/v1/runs/{run.details.run_id}/predictive-calibration"
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["association"]["assessment"] == "limited"
    assert payload["association"]["authority_scope"] == "predictive_only"
    assert payload["association"]["counterfactual_credibility_status"] == "not_established"
    assert observed_calls == [
        (
            run.details.run_id,
            run.details.control_job_id or "",
            "RuntimeDiagnosticEventLog",
        )
    ]
    assert context.allow_candidate_predictive_diagnostic_surface is False
    assert context.allow_candidate_run_predictive_calibration_surface is True

    app = runtime_api_env["app"]
    previous_override = app.dependency_overrides.get(get_runtime_api_context)
    app.dependency_overrides[get_runtime_api_context] = lambda: replace(
        context,
        allow_candidate_run_predictive_calibration_surface=False,
    )
    try:
        disabled = runtime_api_env["client"].get(
            f"/api/v1/runs/{run.details.run_id}/predictive-calibration"
        )
    finally:
        if previous_override is None:
            app.dependency_overrides.pop(get_runtime_api_context, None)
        else:
            app.dependency_overrides[get_runtime_api_context] = previous_override
    assert disabled.status_code == 503
    assert disabled.json()["code"] == "candidate_predictive_diagnostic_surface_disabled"
    assert len(observed_calls) == 1


def test_list_runs_cursor_pagination(runtime_api_env, monkeypatch) -> None:
    client = runtime_api_env["client"]
    first_page = client.get("/api/v1/runs?limit=1")
    assert first_page.status_code == 200
    assert first_page.headers["Cache-Control"] == "no-store"
    first_payload = first_page.json()
    assert first_payload["page"]["count"] == 1
    next_cursor = first_payload["page"]["next_cursor"]
    assert isinstance(next_cursor, str) and next_cursor.startswith("v1.")

    changed_filters = client.get(
        f"/api/v1/runs?limit=1&cursor={next_cursor}&q=not-the-original-query"
    )
    assert changed_filters.status_code == 400
    assert changed_filters.json()["code"] == "run_list_cursor_invalid"

    resolve = runs_routes.require_access_scope
    with monkeypatch.context() as scoped:

        def changed_roles(request):
            scope = resolve(request)
            return replace(scope, roles=scope.roles ^ frozenset({PolicyOSRole.VIEWER}))

        scoped.setattr(runs_routes, "require_access_scope", changed_roles)
        wrong_role = client.get("/api/v1/runs", params={"limit": 1, "cursor": next_cursor})
        assert wrong_role.status_code == 400
        assert wrong_role.headers["Cache-Control"] == "no-store"
        assert wrong_role.json()["code"] == "run_list_cursor_invalid"

    monkeypatch.setattr(
        runs_routes,
        "require_access_scope",
        lambda request: replace(resolve(request), jwt_jti="refreshed-only"),
    )
    second_page = client.get(f"/api/v1/runs?limit=1&cursor={next_cursor}")
    if second_page.status_code == 409:
        assert second_page.json()["code"] == "run_list_cursor_expired"
        restarted_first_page = client.get("/api/v1/runs?limit=1")
        assert restarted_first_page.status_code == 200
        restarted_cursor = restarted_first_page.json()["page"]["next_cursor"]
        assert isinstance(restarted_cursor, str) and restarted_cursor.startswith("v1.")
        second_page = client.get(f"/api/v1/runs?limit=1&cursor={restarted_cursor}")
    assert second_page.status_code == 200
    second_payload = second_page.json()
    assert second_payload["page"]["count"] == 1


def test_list_runs_returns_conflict_when_cursor_snapshot_expires(
    runtime_api_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = runtime_api_env["client"]
    first_page = client.get("/api/v1/runs?limit=1")
    assert first_page.status_code == 200
    cursor = first_page.json()["page"]["next_cursor"]
    assert isinstance(cursor, str) and cursor.startswith("v1.")

    run_index = runtime_api_env["app"].state.runtime_api_ctx.run_index
    monkeypatch.setattr(run_index, "refresh", lambda *, force=False: None)
    run_index._cursor_snapshots.clear()
    response = client.get(f"/api/v1/runs?limit=1&cursor={cursor}")
    assert response.status_code == 409
    assert response.json()["code"] == "run_list_cursor_expired"


def test_list_runs_refuses_to_mix_when_cursor_record_disappears(runtime_api_env) -> None:
    client = runtime_api_env["client"]
    first_response = client.get("/api/v1/runs?limit=1")
    assert first_response.status_code == 200
    first_payload = first_response.json()
    cursor = first_payload["page"]["next_cursor"]
    assert isinstance(cursor, str) and cursor.startswith("v1.")

    run_index = runtime_api_env["app"].state.runtime_api_ctx.run_index
    cursor_state = run_index_module._decode_list_cursor(cursor)
    assert cursor_state is not None
    cursor_snapshot = run_index._cursor_snapshots[cursor_state["generation_ref"]][1]
    visible_entries = [
        entry
        for entry in cursor_snapshot.ordered_entries
        if entry.summary.tenant_id == runtime_api_env["tenant_a"]
        and entry.summary.cell_id == runtime_api_env["cell_a"]
    ]
    assert len(visible_entries) > 1
    assert first_payload["runs"][0]["run_id"] == visible_entries[0].run_id
    missing_entry = visible_entries[1]
    with cursor_snapshot.decoded_cache_lock:
        cursor_snapshot.decoded_cache.pop(missing_entry.run_id, None)
    shutil.rmtree(missing_entry.run_dir)
    run_index.refresh(force=True)
    assert missing_entry.run_id not in run_index._snapshot.entries_by_id

    continuation = client.get(f"/api/v1/runs?limit=1&cursor={cursor}")
    assert continuation.status_code == 409
    assert continuation.json()["code"] == "run_list_cursor_expired"


def test_list_runs_rejects_malformed_cursor_as_bad_request(runtime_api_env) -> None:
    response = runtime_api_env["client"].get("/api/v1/runs?cursor=invalid-cursor")
    assert response.status_code == 400
    assert response.json()["code"] == "run_list_cursor_invalid"


def test_list_runs_applies_server_side_query_filter_before_pagination(runtime_api_env) -> None:
    client = runtime_api_env["client"]

    target_query = runtime_api_env["core_run_id"].lower()
    response = client.get(f"/api/v1/runs?limit=20&q={target_query}")
    assert response.status_code == 200

    payload = response.json()
    assert payload["page"]["total"] == 1
    assert payload["page"]["count"] == 1
    assert [item["run_id"] for item in payload["runs"]] == [runtime_api_env["core_run_id"]]


def test_evaluate_feedback_endpoint_persists_monitoring_report(runtime_api_env) -> None:
    client = runtime_api_env["client"]
    response = client.post(
        f"/api/v1/control/runs/{runtime_api_env['core_run_id']}/feedback/evaluate"
    )
    assert response.status_code == 200

    payload = response.json()
    assert payload["action"] == "evaluate_feedback"
    assert payload["monitoring_report_ref"] is not None
    assert payload["compare_report_ref"] is not None
    assert payload["reissue_plan_ref"] is not None


def test_reissue_endpoint_fails_closed_without_source_execution_profile(
    runtime_api_env,
    monkeypatch,
) -> None:
    bearer = _fixture_bearer("reissue-inherited-control-plane")
    client, cell, provider = _build_secure_client(
        runtime_api_env,
        opa_client=_AllowOPA(),
        claims_by_token={},
        raise_server_exceptions=False,
    )
    provider.put_claim(
        bearer,
        _claims(
            tenant_id=runtime_api_env["tenant_a"],
            cell_id=cell.cell_id,
            jti="jwt-reissue-inherited-control-plane",
            roles=frozenset({PolicyOSRole.ADMIN}),
        ),
    )
    context = runtime_api_env["app"].state.runtime_api_ctx
    run_id = "R_reissue_requires_source_profile"
    with tenant_scope(
        None,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=cell.cell_id,
    ):
        registry_bundle_ref = context.store.put_json(
            {"registry": {}, "purpose": "reissue-profile-admission"},
            PutOptions(kind="core.registry_bundle", media_type="application/json"),
            return_selected_profile=True,
        )
        run = RunContext.start(
            store=context.store,
            registry_bundle=registry_bundle_ref,
            run_id=run_id,
            run_dir=context.core_runs_root / run_id,
            tenant_id=runtime_api_env["tenant_a"],
            cell_id=cell.cell_id,
        )
        run.finalize(status="completed")
        source_run = RunIndexService(
            store=context.run_index.store,
            core_runs_root=context.core_runs_root,
        ).get_run(run_id)
    assert source_run.details.manifest_ref is not None
    assert source_run.details.execution_profile is None
    feedback_calls: list[str] = []

    def _unexpected_feedback_prepare(*args: object, **kwargs: object) -> None:
        del args, kwargs
        feedback_calls.append("prepare_reissue")
        raise AssertionError("feedback_prepared_before_execution_policy_admission")

    monkeypatch.setattr(
        "polisyos.runtime.http.services.feedback.FeedbackService.prepare_reissue",
        _unexpected_feedback_prepare,
    )

    store = context.store
    packet_ref = runtime_api_env["decision_packet_artifact_id"]
    validity_state = DecisionValidityService(store)._state
    # A fresh run index materializes read-derived validity evaluations. Exclude
    # only that known read-through artifact; every other CAS kind must be stable.
    _feedback_fields = (
        "monitoring_contract_ref",
        "latest_monitoring_report_ref",
        "latest_compare_report_ref",
        "latest_reissue_plan_ref",
    )

    def _artifact_kinds() -> dict[str, str]:
        return {
            str(artifact_id): store.get_manifest(artifact_id).kind
            for artifact_id in store.iter_artifact_ids()
            if store.get_manifest(artifact_id).kind != "scientist.decision_validity_evaluation"
        }

    def _feedback_state() -> dict[str, object]:
        packet_state = validity_state.load_packet(packet_ref)
        return {f: getattr(packet_state, f, None) for f in _feedback_fields}

    with client:
        # Lifespan maintenance has its own admitted writes. Measure only the
        # reissue request after startup has completed.
        artifacts_before = _artifact_kinds()
        feedback_state_before = _feedback_state()
        response = client.post(
            f"/api/v1/control/runs/{run_id}/reissue",
            headers={
                "Authorization": f"Bearer {bearer}",
                "X-Tenant-ID": runtime_api_env["tenant_a"],
                "Idempotency-Key": "reissue-governed-source-check-1",
                "X-PolicyOS-Step-Up": _install_bound_test_step_up(client),
            },
        )
        assert _artifact_kinds() == artifacts_before
        assert _feedback_state() == feedback_state_before
    assert response.status_code == 422, response.text

    payload = response.json()
    assert payload["code"] == "reissue_source_execution_profile_unavailable"
    assert feedback_calls == []


def test_reissue_endpoint_requires_durable_control_plane_for_governed_source(
    runtime_api_env,
    monkeypatch,
) -> None:
    bearer = _fixture_bearer("reissue-governed-source-control-plane")
    client, cell, provider = _build_secure_client(
        runtime_api_env,
        opa_client=_AllowOPA(),
        claims_by_token={},
        raise_server_exceptions=False,
    )
    provider.put_claim(
        bearer,
        _claims(
            tenant_id=runtime_api_env["tenant_a"],
            cell_id=cell.cell_id,
            jti="jwt-reissue-governed-source-control-plane",
            roles=frozenset({PolicyOSRole.ADMIN}),
        ),
    )
    context = runtime_api_env["app"].state.runtime_api_ctx
    run_id = "R_reissue_governed_requires_durable_control_plane"
    with tenant_scope(
        None,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=cell.cell_id,
    ):
        registry_bundle_ref = context.store.put_json(
            {"registry": {}, "purpose": "reissue-profile-admission"},
            PutOptions(kind="core.registry_bundle", media_type="application/json"),
            return_selected_profile=True,
        )
        run = RunContext.start(
            store=context.store,
            registry_bundle=registry_bundle_ref,
            run_id=run_id,
            run_dir=context.core_runs_root / run_id,
            tenant_id=runtime_api_env["tenant_a"],
            cell_id=cell.cell_id,
        )
        run.run_manifest.execution_profile = "governed"
        run.finalize(status="completed")
        source_run = RunIndexService(
            store=context.run_index.store,
            core_runs_root=context.core_runs_root,
        ).get_run(run_id)
    assert source_run.details.execution_profile == "governed"

    feedback_calls: list[str] = []

    def _unexpected_feedback_prepare(*args: object, **kwargs: object) -> None:
        del args, kwargs
        feedback_calls.append("prepare_reissue")
        raise AssertionError("feedback_prepared_before_execution_policy_admission")

    monkeypatch.setattr(
        "polisyos.runtime.http.services.feedback.FeedbackService.prepare_reissue",
        _unexpected_feedback_prepare,
    )

    with client:
        response = client.post(
            f"/api/v1/control/runs/{run_id}/reissue",
            headers={
                "Authorization": f"Bearer {bearer}",
                "X-Tenant-ID": runtime_api_env["tenant_a"],
                "Idempotency-Key": "reissue-governed-source-check-2",
                "X-PolicyOS-Step-Up": _install_bound_test_step_up(client),
            },
        )
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "durable_worker_required"
    assert feedback_calls == []
