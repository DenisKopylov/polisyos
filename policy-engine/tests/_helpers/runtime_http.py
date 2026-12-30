from __future__ import annotations

import hashlib
import json
import re
import sys
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import import_module
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Protocol, cast

import pytest
from jwt.algorithms import RSAAlgorithm

try:  # pragma: no cover - optional dependency guard
    from fastapi.testclient import TestClient
except ModuleNotFoundError:  # pragma: no cover
    TestClient = None  # type: ignore[assignment]

from _helpers.artifacts import put_json_artifact
from polisyos.core.artifacts import (
    AUTHORITY_ENVELOPE_ARTIFACT_KIND,
    AUTHORITY_ENVELOPE_SCHEMA_NAME,
    AUTHORITY_ENVELOPE_SCHEMA_VERSION,
    ArtifactStore,
    artifact_manifest_profile_sha256,
    artifact_ref_identity_key,
    input_ref_from_artifact_ref,
    profile_bound_ref,
)
from polisyos.core.artifacts.manifest import (
    ArtifactAuthorityInfo,
    ArtifactRef,
    InputRef,
    ProducerInfo,
    SchemaInfo,
)
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.canon import CanonSpec, to_canonical_bytes
from polisyos.core.components import ComponentId
from polisyos.core.contracts.control import PromotionCandidate
from polisyos.core.contracts.fabric import DataSnapshot, EvidenceBundleRef
from polisyos.core.run.context import RunContext
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.core.trace.record import TraceRecord
from polisyos.fabric.catalog.source_selection_audit import (
    build_fabric_source_selection_trace,
)
from polisyos.pdc import ArtifactRef as PDCArtifactRef
from polisyos.runtime.http.app import create_runtime_api_app
from polisyos.runtime.http.execution_policy import RuntimeExecutionPolicyResolver
from polisyos.runtime.http.resilience import run_guarded_dependency_operation
from polisyos.runtime.http.services.control import ControlPlaneService
from polisyos.runtime.http.services.control.evaluation_safety import (
    EvaluationSafetyAuthoritiesSource,
)
from polisyos.runtime.http.services.control_plane_store import ControlJobExecutionScope
from polisyos.runtime.http.services.control_registry_providers import (
    ControlRegistryProviders,
)
from polisyos.runtime.quality.evaluation_modes import resolve_evaluation_mode
from polisyos.runtime.quality.evaluation_safety import EvaluationAttemptIntake

if TYPE_CHECKING:
    from starlette.routing import BaseRoute

_put_json_raw = put_json_artifact
_RUNTIME_API_ENVS: list[dict[str, object]] = []
_RUN_PAPER_BOUND_ARTIFACT_KINDS = (
    "policyos.layer2_s2.design_record_v0",
    "policyos.layer2_s2.search_ledger",
    "policyos.pdc.run_bound_design_record_binding",
)


class _RunPaperBindingFactory(Protocol):
    """Persist the exact S2 chain that one fixture run must name."""

    def __call__(
        self,
        *,
        store: FileSystemCAS,
        run_id: str,
        tenant_id: str,
        cell_id: str,
        fixture_role: str,
    ) -> tuple[ArtifactRef, ArtifactRef, ArtifactRef]: ...


def iter_framework_routes(
    app: object, *, route_type: type[BaseRoute] | None = None
) -> Iterator[Any]:
    """Yield FastAPI's effective registrations, using HTTP API routes by default.

    Derive test denominators directly from the framework, independently of the
    runtime's authorization route adapter.
    """
    from fastapi import routing

    registered_routes = getattr(app, "routes", ())
    iter_contexts = getattr(routing, "iter_route_contexts", None)
    effective_routes = (
        registered_routes if iter_contexts is None else iter_contexts(registered_routes)
    )
    expected_type = route_type or routing.APIRoute
    for route in effective_routes:
        if isinstance(getattr(route, "original_route", route), expected_type):
            yield route


@pytest.fixture(autouse=True)
def runtime_http_cache_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep runtime HTTP catalog graphs inside the test-owned directory."""

    monkeypatch.setenv("POLISYOS_CACHE_HOME", (tmp_path / "runtime-http-cache").as_posix())


@contextmanager
def _runtime_api_tenant_scope(runtime_api_env: Mapping[str, object]) -> Iterator[None]:
    """Enter the request owner context used by the runtime HTTP middleware."""
    tenant_id = runtime_api_env.get("tenant_a")
    cell_id = runtime_api_env.get("cell_a")
    if not isinstance(tenant_id, str) or not isinstance(cell_id, str):
        raise ValueError("runtime_api_tenant_scope_requires_fixture_owner")
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        yield


def _runtime_api_request(
    runtime_api_env: Mapping[str, object],
    request: Callable[..., Any],
    /,
    *args: Any,
    **kwargs: Any,
) -> Any:
    """Run one test-client request under the fixture's actual tenant context."""
    with _runtime_api_tenant_scope(runtime_api_env):
        return request(*args, **kwargs)


def _runtime_fixture_authority_boundary(
    *,
    boundary_id: str = "boundary-runtime-api-fixture",
) -> dict[str, object]:
    return {
        "boundary_id": boundary_id,
        "authoritative_for": [
            "runtime_closeout_authority",
            "dashboard_display",
            "publication",
        ],
        "may_not_use_for": ["claim_authority"],
        "source_authority": "runtime_api_fixture",
        "posture": "governed",
        "rule_version_refs": ["policyos.test.runtime_api.authority.v1"],
        "evidence_kind": "measurement",
        "decision_grade": "decision_admissible",
    }


def _with_runtime_fixture_authority(payload: object) -> object:
    if not isinstance(payload, Mapping):
        return payload
    if "authority_boundary" in payload:
        return payload
    result = dict(payload)
    result.setdefault("authority_result", "authority")
    result.setdefault("legacy_path_disposition", "authority_path")
    result["authority_boundary"] = _runtime_fixture_authority_boundary()
    return result


def _put_json(
    store: FileSystemCAS,
    payload: object,
    *args: object,
    return_selected_profile: bool = False,
    **kwargs: object,
):
    fixture_payload = _with_runtime_fixture_authority(payload)
    if not return_selected_profile:
        return _put_json_raw(store, fixture_payload, *args, **kwargs)
    if args:
        raise TypeError("selected_profile_fixture_writer_requires_keyword_options")

    kind = kwargs.pop("kind", None)
    inputs = kwargs.pop("inputs", None)
    schema_version = kwargs.pop("schema_version", "1.0")
    forbid_floats = kwargs.pop("forbid_floats", False)
    if (
        kwargs
        or not isinstance(kind, str)
        or (inputs is not None and not isinstance(inputs, list))
        or not isinstance(schema_version, str)
        or not isinstance(forbid_floats, bool)
    ):
        raise TypeError("selected_profile_fixture_writer_requires_supported_options")
    return store.put_json(
        fixture_payload,
        PutOptions(
            kind=kind,
            media_type="application/json",
            schema=SchemaInfo(name=kind, version=schema_version),
            inputs=cast("list[InputRef] | None", inputs),
        ),
        canon_spec=CanonSpec(forbid_floats=forbid_floats),
        return_selected_profile=True,
    )


def _record_fixture_view_owner(
    store: Any,
    artifact_id: object,
    manifest_profile_sha256: str,
    *,
    tenant_id: str,
    cell_id: str,
    writer: str,
) -> None:
    """Record one selected view through the configured store guard."""

    def record_view_owner() -> None:
        store._ownership_index.record_view_owner(
            artifact_id,
            manifest_profile_sha256,
            tenant_id=tenant_id,
            cell_id=cell_id,
            writer=writer,
        )

    run_guarded_dependency_operation(store, record_view_owner)


def _record_fixture_owner(
    store: Any,
    *refs: object,
    tenant_id: str,
    cell_id: str,
    runtime_api_env: Mapping[str, object] | None = None,
) -> None:
    """Mark exact CAS views through the raw store or its guarded runtime facade."""
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        for ref in refs:
            artifact_id = getattr(ref, "artifact_id", None)
            if artifact_id is None:
                continue
            store.record_artifact_owner(
                artifact_id,
                tenant_id=tenant_id,
                cell_id=cell_id,
                writer="tests.runtime_api_env",
            )
            supplied_profile = getattr(ref, "manifest_profile_sha256", None)
            if supplied_profile is not None:
                if not isinstance(ref, ArtifactRef):
                    raise TypeError("fixture_profile_view_requires_core_artifact_ref")
                _record_fixture_view_owner(
                    store,
                    artifact_id,
                    supplied_profile,
                    tenant_id=tenant_id,
                    cell_id=cell_id,
                    writer="tests.runtime_api_env",
                )
                selected_ref = ref
            else:
                selected_ref = artifact_id

            manifest = store.get_manifest(selected_ref)
            profile = artifact_manifest_profile_sha256(manifest)
            if supplied_profile is not None and supplied_profile != profile:
                raise ValueError("fixture_owner_ref_profile_mismatch")
            if supplied_profile is None:
                _record_fixture_view_owner(
                    store,
                    artifact_id,
                    profile,
                    tenant_id=tenant_id,
                    cell_id=cell_id,
                    writer="tests.runtime_api_env",
                )
    if runtime_api_env is not None:
        _persist_fixture_owner_run(
            store,
            refs,
            runtime_api_env=runtime_api_env,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )


def _read_persisted_run_index_record(run_index: Any, run_id: str) -> Any:
    """Read the persisted index through its service method, bypassing route stubs."""
    get_run = getattr(type(run_index), "get_run", None)
    if not callable(get_run):
        raise TypeError("fixture_owner_run_requires_runtime_run_index_service")
    return get_run(run_index, run_id)


def _persist_fixture_owner_run(
    store: Any,
    refs: tuple[object, ...],
    *,
    runtime_api_env: Mapping[str, object],
    tenant_id: str,
    cell_id: str,
) -> None:
    """Persist exact fixture refs as roots so the real RunIndex admits HTTP reads."""
    typed_refs = tuple(ref for ref in refs if isinstance(ref, ArtifactRef))
    if len(typed_refs) != len(refs) or not typed_refs:
        raise TypeError("fixture_owner_run_requires_typed_artifact_refs")

    app = runtime_api_env.get("app")
    runtime_context = getattr(getattr(app, "state", None), "runtime_api_ctx", None)
    if runtime_context is None or getattr(runtime_context, "store", None) is not store:
        raise ValueError("fixture_owner_run_requires_matching_runtime_store")
    registry_ref = runtime_api_env.get("registry_bundle_ref")
    if not isinstance(registry_ref, ArtifactRef):
        raise TypeError("fixture_owner_run_requires_typed_registry_bundle_ref")

    identities = sorted(
        (list(artifact_ref_identity_key(ref)) for ref in typed_refs),
        key=repr,
    )
    owner_digest = hashlib.sha256(
        json.dumps(
            {"cell_id": cell_id, "refs": identities, "tenant_id": tenant_id},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()[:20]
    run_id = f"R_fixture_artifact_owner_{owner_digest}"
    run_dir = runtime_context.core_runs_root / run_id
    expected_identities = tuple(
        sorted((artifact_ref_identity_key(ref) for ref in typed_refs), key=repr)
    )

    if run_dir.exists():
        runtime_context.run_index.refresh(force=True)
        try:
            indexed = _read_persisted_run_index_record(runtime_context.run_index, run_id)
        except KeyError as exc:
            raise RuntimeError("fixture_owner_run_exists_without_indexed_record") from exc
        indexed_identities = tuple(
            sorted(
                (artifact_ref_identity_key(ref) for ref in indexed.details.root_artifacts),
                key=repr,
            )
        )
        if (
            indexed.details.tenant_id != tenant_id
            or indexed.details.cell_id != cell_id
            or indexed_identities != expected_identities
        ):
            raise RuntimeError("fixture_owner_run_identity_conflict")
    else:
        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
            _record_fixture_owner(
                store,
                registry_ref,
                tenant_id=tenant_id,
                cell_id=cell_id,
            )
            run = RunContext.start(
                store=store,
                registry_bundle=registry_ref,
                producer=ProducerInfo(
                    component="polisyos.tests.runtime_http.fixture_artifact_owner",
                    version="1.0.0",
                ),
                run_dir=run_dir,
                run_id=run_id,
                tenant_id=tenant_id,
                cell_id=cell_id,
            )
            for ref in typed_refs:
                run.add_output(ref)
            _finalize_fixture_run(
                run,
                tenant_id=tenant_id,
                cell_id=cell_id,
                status="completed",
            )
        runtime_context.run_index.refresh(force=True)
        indexed = _read_persisted_run_index_record(runtime_context.run_index, run_id)
        indexed_identities = tuple(
            sorted(
                (artifact_ref_identity_key(ref) for ref in indexed.details.root_artifacts),
                key=repr,
            )
        )
        if (
            indexed.details.tenant_id != tenant_id
            or indexed.details.cell_id != cell_id
            or indexed_identities != expected_identities
        ):
            raise RuntimeError("fixture_owner_run_readback_mismatch")

    for ref in typed_refs:
        if runtime_context.run_index.get_artifact_tenant(str(ref.artifact_id)) != tenant_id:
            raise RuntimeError("fixture_owner_run_tenant_readback_mismatch")


def _put_fixture_authority_envelope(
    store: FileSystemCAS,
    boundary: Mapping[str, object],
    *,
    producer_version: str,
) -> ArtifactRef:
    """Persist a local purpose boundary under the consumer's envelope contract."""
    ref = store.put_json(
        {
            "authority_result": "authority",
            "legacy_path_disposition": "authority_path",
            "authority_boundary": dict(boundary),
        },
        PutOptions(
            kind=AUTHORITY_ENVELOPE_ARTIFACT_KIND,
            media_type="application/json",
            schema=SchemaInfo(
                name=AUTHORITY_ENVELOPE_SCHEMA_NAME,
                version=AUTHORITY_ENVELOPE_SCHEMA_VERSION,
            ),
            producer=ProducerInfo(
                component="polisyos.tests.runtime_api_env",
                version=producer_version,
            ),
        ),
    )
    return profile_bound_ref(store, ref)


def _finalize_fixture_run(
    run: RunContext,
    *,
    tenant_id: str,
    cell_id: str,
    status: str,
    errors: list[dict[str, object]] | None = None,
) -> ArtifactRef:
    """Finalize the fixture run and register its exact selected manifest view."""
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        manifest_ref = run.finalize(status=status, errors=errors)
        _record_fixture_owner(run.store, manifest_ref, tenant_id=tenant_id, cell_id=cell_id)
    return manifest_ref


def _seed_fixture_producer_cost_events(
    settlement_store: object,
    event_sources: tuple[object, ...],
    *,
    run_id: str,
    tenant_id: str,
    cell_id: str,
    execution_profile: str,
    control_job_id: str,
) -> None:
    """Create explicit durable fixture records for rows claiming ledger custody."""
    from polisyos.scientist.orchestration.engine.budget_ledger import (
        BudgetLedgerProducerRunBinding,
    )
    from polisyos.scientist.orchestration.engine.budget_middleware import (
        BudgetMiddleware,
    )

    if type(settlement_store) is not BudgetMiddleware:
        raise TypeError("fixture_producer_settlement_store_must_be_budget_middleware")
    rows_by_id: dict[str, dict[str, object]] = {}
    conflicting_ids: set[str] = set()

    def visit(value: object) -> None:
        if isinstance(value, Mapping):
            if isinstance(value.get("event_id"), str):
                event = dict(value)
                event_id = str(event["event_id"])
                prior = rows_by_id.setdefault(event_id, event)
                if prior != event:
                    conflicting_ids.add(event_id)
            for child in value.values():
                visit(child)
        elif isinstance(value, (list, tuple)):
            for child in value:
                visit(child)

    for source in event_sources:
        visit(source)
    binding = BudgetLedgerProducerRunBinding(
        run_id=run_id,
        tenant_id=tenant_id,
        cell_id=cell_id,
        profile_id=execution_profile,
        control_job_id=control_job_id,
    )
    with settlement_store.producer_run_binding_scope(binding):
        for event in rows_by_id.values():
            if str(event["event_id"]) in conflicting_ids:
                continue
            if event.get("durability") != "ledger":
                continue
            event_id = str(event["event_id"])
            request_digest = hashlib.sha256(f"fixture-request:{event_id}".encode()).hexdigest()
            settlement_store.begin_producer_event_safe(
                event_id,
                request_digest,
                key=f"nl-run:{run_id}",
                model=str(event.get("model") or "fixture-model"),
                provider=str(event.get("provider") or "fixture-provider"),
            )
            status = event.get("settlement_status")
            if status == "pending":
                continue
            if status not in {"committed", "unknown"}:
                raise ValueError("fixture_ledger_cost_event_status_invalid")
            raw_amount = event.get("amount", event.get("cost_usd"))
            amount = None if raw_amount is None else Decimal(str(raw_amount))
            payload_digest = event.get("payload_digest")
            if not isinstance(payload_digest, str) or len(payload_digest) != 64:
                raise ValueError("fixture_ledger_cost_event_payload_digest_invalid")
            settlement_store.settle_producer_event_safe(
                event_id,
                request_digest,
                payload_digest,
                key=f"nl-run:{run_id}",
                model=str(event.get("model") or "fixture-model"),
                provider=str(event.get("provider") or "fixture-provider"),
                amount=amount,
                cost_origin=str(event.get("cost_origin") or "unknown"),
                origin_event_id=(
                    str(event["origin_event_id"])
                    if event.get("origin_event_id") is not None
                    else None
                ),
            )


def _attach_run_paper_binding(
    run: RunContext,
    *,
    store: FileSystemCAS,
    run_id: str,
    tenant_id: str,
    cell_id: str,
    fixture_role: str,
    binding_factory: _RunPaperBindingFactory,
) -> None:
    """Attach one producer-persisted S2 chain to a fixture's terminal manifest."""
    refs = binding_factory(
        store=store,
        run_id=run_id,
        tenant_id=tenant_id,
        cell_id=cell_id,
        fixture_role=fixture_role,
    )
    observed_kinds = tuple(ref.kind for ref in refs)
    if observed_kinds != _RUN_PAPER_BOUND_ARTIFACT_KINDS:
        raise ValueError(
            f"run paper binding factory returned an invalid artifact chain: {observed_kinds!r}"
        )
    _record_fixture_owner(
        store,
        *refs,
        tenant_id=tenant_id,
        cell_id=cell_id,
    )
    for ref in refs:
        run.add_output(ref)


def _pin_run_fixture_times(
    run: RunContext,
    *,
    started_at: datetime,
    finished_at: datetime,
) -> None:
    """Make one real fixture run content-stable across independent servers."""
    run.run_manifest.started_at = started_at
    run.run_manifest.finished_at = finished_at
    trace_path = run.trace_path
    if trace_path is None:
        raise RuntimeError("run paper fixture trace path is not established")
    records = [
        TraceRecord.model_validate_json(line)
        for line in trace_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    pinned_lines = [
        record.model_copy(update={"ts": started_at + timedelta(seconds=index)}).model_dump_json(
            exclude_none=True
        )
        for index, record in enumerate(records)
    ]
    trace_path.write_text("\n".join(pinned_lines) + "\n", encoding="utf-8")


def _with_fixture_authority_surface_packet(
    payload: dict[str, object],
    *,
    run_id: str,
) -> dict[str, object]:
    """Attach bounded authority metadata required by runtime read surfaces."""

    boundary = {
        "boundary_id": f"boundary-fixture-runtime-surface-{run_id}",
        "authoritative_for": ["runtime_closeout_authority", "dashboard_display"],
        "may_not_use_for": ["publication", "policy_recommendation"],
        "source_authority": "fixture_runtime_api_env",
        "posture": "governed_fixture",
        "rule_version_refs": ["policyos.runtime.authority_surface.v1"],
        "evidence_kind": "measurement",
        "decision_grade": "descriptive_only",
        "known_limits": [
            "fixture read-surface authority only",
            "not admissible for publication or policy recommendation",
        ],
    }
    surfaces = {
        surface: {
            "surface": surface,
            "status": "allowed",
            "authority_result": "allowed",
            "transition_disposition": "workspace_loop",
            "consumed_boundary_id": boundary["boundary_id"],
            "boundary": boundary,
            "boundary_source": "AuthorityBoundary",
            "decision_grade": boundary["decision_grade"],
            "evidence_kind": boundary["evidence_kind"],
            "may_not_use_for": boundary["may_not_use_for"],
            "reason": "fixture_runtime_surface_boundary",
        }
        for surface in (
            "run",
            "artifact",
            "lineage",
            "dashboard",
        )
    }
    surfaces.update(
        {
            "export": {
                **surfaces["artifact"],
                "surface": "export",
                "status": "blocked",
                "authority_result": "allowed",
                "reason": "fixture_export_publication_not_authorized",
            },
            "public_packet": {
                **surfaces["artifact"],
                "surface": "public_packet",
                "status": "blocked",
                "authority_result": "allowed",
                "reason": "fixture_publication_not_authorized",
            },
        }
    )
    packet = {
        "schema_version": "policyos.runtime.authority_surface_packet.v1",
        "phase": "runtime_api_fixture",
        "gate_code": "fixture_runtime_surface_boundary",
        "authority_result": "allowed",
        "boundary": boundary,
        "surfaces": surfaces,
    }
    return {
        **payload,
        "authority_boundary": boundary,
        "authority_surface_packet": packet,
        "surface_authority": surfaces,
        "artifact_projection": surfaces["artifact"],
        "lineage_projection": surfaces["lineage"],
        "public_packet": {
            "authority_boundary": boundary,
            "projection": surfaces["public_packet"],
        },
    }


def close_runtime_api_env(env: dict[str, object]) -> None:
    """Close resources created by ``build_runtime_api_env`` exactly once."""
    if env.get("_runtime_api_env_closed") is True:
        return
    env["_runtime_api_env_closed"] = True
    _RUNTIME_API_ENVS[:] = [
        registered_env for registered_env in _RUNTIME_API_ENVS if registered_env is not env
    ]

    client = env.get("client")
    client_close = getattr(client, "close", None)
    app = env.get("app")
    state = getattr(app, "state", None)
    service = getattr(state, "_control_service", None)
    if service is None:
        container = getattr(state, "runtime_container", None)
        service = getattr(container, "control_service", None)
    service_close = getattr(service, "close", None)
    catalog_fixture = env.pop("_runtime_http_catalog_fixture", None)
    try:
        if callable(client_close):
            client_close()
    finally:
        try:
            if callable(service_close):
                service_close()
        finally:
            if catalog_fixture is not None:
                graph = getattr(catalog_fixture, "producer_graph", None)
                graph_close = getattr(graph, "close", None)
                fixture_close = getattr(catalog_fixture, "close", None)
                try:
                    if callable(graph_close):
                        graph_close()
                finally:
                    if callable(fixture_close):
                        fixture_close()


def close_registered_runtime_api_envs() -> None:
    """Close runtime API envs built directly by tests outside the fixture wrapper."""
    while _RUNTIME_API_ENVS:
        env = _RUNTIME_API_ENVS[-1]
        with suppress(ValueError):
            close_runtime_api_env(env)


def submit_ordinary_nl_post(
    env: dict[str, object],
    *,
    request: str = "Analyze a small-business liquidity support policy.",
    llm_model: str = "simulated-qwen",
    max_iterations: int = 1,
    data_snapshot_ref: ArtifactRef | None = None,
    before_run_index_refresh: Callable[[Any, Any, str], None] | None = None,
) -> dict[str, object]:
    """Create and execute a real NL control job, returning its persisted owner."""
    from tests._helpers.control_worker import dispatch_one_control_job

    client = env.get("client")
    app = env.get("app")
    if client is None or app is None:
        raise TypeError("ordinary_nl_post_requires_test_client_and_app")
    control_service = getattr(getattr(app, "state", None), "_control_service", None)
    if control_service is None:
        raise RuntimeError("ordinary_nl_post_control_service_not_bound")
    worker = getattr(control_service, "_worker", None)
    if worker is not None:
        worker.stop()

    request_payload: dict[str, object] = {
        "request": request,
        "llm_model": llm_model,
        "max_iterations": max_iterations,
    }
    if data_snapshot_ref is not None:
        request_payload["data_source"] = {
            "data_snapshot_ref": data_snapshot_ref.model_dump(mode="json")
        }
    launch_response = client.post(
        "/api/v1/control/runs/nl",
        headers={"Idempotency-Key": uuid.uuid4().hex},
        json=request_payload,
    )
    if launch_response.status_code != 200:
        raise AssertionError(
            f"ordinary NL control POST failed: {launch_response.status_code}: "
            f"{launch_response.text}"
        )
    launch = launch_response.json()
    job_id = str(launch["job_id"])
    job = control_service._control_store.get_job(job_id)
    if job is None or not job.run_id:
        raise AssertionError("ordinary NL control POST did not persist its job owner")
    creation_payload = control_service._control_store.get_job_created_event_payload(job_id)
    creation_outbox = control_service._control_store.get_job_created_outbox_event(job_id)
    if creation_outbox is None or creation_outbox.payload != creation_payload:
        raise AssertionError("ordinary NL control job lost its exact created-event binding")

    dispatch_one_control_job(
        store=control_service._control_store,
        handler=control_service._process_control_job,
        expected_job_id=job_id,
    )
    completed = control_service._control_store.get_job(job_id)
    if completed is None or completed.state != "completed":
        raise AssertionError(f"ordinary NL control job did not complete: {completed!r}")
    runtime_container = getattr(getattr(app, "state", None), "runtime_container", None)
    runtime_context = getattr(runtime_container, "runtime_api_context", None)
    if runtime_context is None:
        raise RuntimeError("ordinary NL runtime API context not bound")
    core_run_id = str(completed.progress["core_run_id"])
    if before_run_index_refresh is not None:
        before_run_index_refresh(completed, runtime_context.run_index, core_run_id)
    runtime_context.run_index.refresh(force=True)
    run = runtime_context.run_index.get_run(core_run_id)
    if run is None:
        raise AssertionError("ordinary NL core run is absent from the persisted run index")
    binding, binding_note = runtime_context.debug._producer_run_binding_for_indexed_run(run)
    if binding is None or binding_note is not None:
        raise AssertionError(f"ordinary NL producer owner is not established: {binding_note}")
    if binding.run_id != str(job.run_id) or binding.control_job_id != job_id:
        raise AssertionError("ordinary NL producer owner differs from the persisted job")
    return {
        "launch": launch,
        "job": completed,
        "job_id": job_id,
        "run_id": core_run_id,
        "run": run,
        "binding": binding,
        "runtime_context": runtime_context,
        "creation_payload": creation_payload,
        "creation_outbox": creation_outbox,
    }


def _seed_fixture_run_job(
    service: ControlPlaneService,
    *,
    run_id: str,
    tenant_id: str,
    cell_id: str,
    capability_ref: str,
) -> None:
    """Persist the failed core run's exact owner once, before serving its outputs."""
    scope = ControlJobExecutionScope(
        status="established",
        tenant_id=tenant_id,
        cell_id=cell_id,
        actor_subject="fixture-analyst",
        actor_authenticated=True,
        actor_roles=("analyst",),
    )
    job_id = "job_ctrl_fixture_001"
    created = service._job_created_event_payload(
        job_id=job_id,
        job_kind="workflow_run",
        run_id=run_id,
        pipeline_id=None,
        payload_ref=None,
        submitted_by=scope.actor_subject,
        requested_execution_profile=None,
        effective_execution_profile="governed",
        policy_flags={},
        capability_manifest_ref=capability_ref,
        execution_scope=scope,
    )
    service._control_store.create_job(
        job_id=job_id,
        kind="workflow_run",
        run_id=run_id,
        pipeline_id=None,
        requested_execution_profile=None,
        effective_execution_profile="governed",
        policy_flags={},
        capability_manifest_ref=capability_ref,
        payload_ref=None,
        submitted_by=scope.actor_subject,
        creation_event_payload=created,
        initial_state="failed",
        initial_error_message="workflow execution failed",
    )


def _build_runtime_api_env_for_fixture_data(
    fixture_data: Mapping[str, object],
    *,
    cas_root: Path,
    core_run_id: str,
    tenant_a: str,
    cell_a: str,
    include_test_client: bool,
    app_kwargs: dict[str, object] | None,
    agent_cost_events: object | None = None,
    nl_preflight_cost_events: object | None = None,
    seed_ledger_cost_events: bool = True,
    raise_server_exceptions: bool = True,
    initial_capability_ref: str | None = None,
) -> dict[str, object]:
    """Build one independently owned Runtime app over a materialized fixture graph."""
    selected_repo_root = (app_kwargs or {}).get("repo_root")
    if selected_repo_root is not None and not isinstance(selected_repo_root, Path):
        raise TypeError("runtime_api_fixture_repo_root_must_be_path")
    app = create_runtime_api_app(
        cas_root=cas_root,
        core_runs_root=cas_root / "runs",
        enable_security_middlewares=False,
        allow_fixture_identity=True,
        **(app_kwargs or {}),
    )
    env: dict[str, object] = {**fixture_data, "app": app, "client": None}
    try:
        container = getattr(app.state, "runtime_container", None)
        shared_store = (
            container.runtime_api_context.store
            if container is not None
            else app.state.runtime_api_ctx.store
        )
        if (
            seed_ledger_cost_events
            and container is not None
            and (agent_cost_events is not None or nl_preflight_cost_events is not None)
        ):
            _seed_fixture_producer_cost_events(
                container.llm_producer_settlement_store,
                (agent_cost_events, nl_preflight_cost_events),
                run_id=core_run_id,
                tenant_id=tenant_a,
                cell_id=cell_a,
                execution_profile="governed",
                control_job_id="job_ctrl_fixture_001",
            )
        # Materialize the lazy control service with the container's existing owners.
        # A standalone service over the same CAS would create a different graph.
        control_service = (
            container.control_service
            if container is not None and container.control_service is not None
            else ControlPlaneService(
                cas_root=cas_root,
                core_runs_root=cas_root / "runs",
                repo_root=selected_repo_root,
                metrics=app.state.runtime_metrics,
                tracer=app.state.runtime_tracer,
                artifact_store=shared_store,
                **(
                    {
                        "signature_verifier": container.runtime_api_context.signature_verifier,
                        "async_artifact_store": container.runtime_api_context.async_store,
                        "evaluation_safety_authorities_source": (
                            container.config.overrides.evaluation_safety_authorities_source
                        ),
                        "registry_providers": container.control_registry_providers,
                        "decision_validity_service": container.decision_validity_service,
                        "epoch_certificate_issuance_owner": container.epoch_certificate_issuance_owner,
                        "promotion_runtime": container.promotion_runtime,
                        "epoch_claim_lifecycle_bridge": container.epoch_claim_lifecycle_bridge,
                        "normative_authority_trust": container.config.normative_authority_trust,
                        "exploratory_question_case_selection_owner": (
                            container.config.overrides.exploratory_question_case_selection_owner
                        ),
                        "cycle_substrate_context_admission_owner": (
                            container.candidate_simulation_context_admission_owner
                        ),
                        "llm_producer_settlement_store": (container.llm_producer_settlement_store),
                    }
                    if container is not None
                    else {}
                ),
            )
        )
        # Publish the owner before fixture materialization so the shared teardown path can
        # close it if any later setup operation raises.
        app.state._control_service = control_service
        if container is not None:
            container.control_service = control_service
        if initial_capability_ref is not None:
            _seed_fixture_run_job(
                control_service,
                run_id=core_run_id,
                tenant_id=tenant_a,
                cell_id=cell_a,
                capability_ref=initial_capability_ref,
            )
        control_service._retrieval._promotion_queue["promotion_fixture_001"] = PromotionCandidate(
            promotion_id="promotion_fixture_001",
            metric_id="macro.gdp.real",
            connector_id="worldbank.wdi",
            dataset_id="NY.GDP.MKTP.KD",
            profile_id="worldbank_wdi",
            source_lane="explorelane",
            confidence=0.87,
            status="pending",
            created_at=datetime.fromisoformat("2026-02-11T12:00:00+00:00"),
            signals=["new_source", "coverage_gap_closed"],
            metadata={
                "profile": "worldbank_wdi",
                "run_id": core_run_id,
            },
        )
        if container is not None:
            container.install(app)
        client = (
            TestClient(app, raise_server_exceptions=raise_server_exceptions)
            if include_test_client and TestClient is not None
            else None
        )
        # Publish every acquired resource before the registration step can fail, so the
        # common exception path can close both client and service.
        env["client"] = client
        _RUNTIME_API_ENVS.append(env)
        return env
    except BaseException:
        close_runtime_api_env(env)
        raise


def build_runtime_api_env_from_fixture_seed(
    fixture_seed: Mapping[str, object],
    *,
    include_test_client: bool = True,
    app_kwargs: dict[str, object] | None = None,
    raise_server_exceptions: bool = True,
) -> dict[str, object]:
    """Build a distinct Runtime app while reusing an already persisted fixture graph.

    The returned app gets a fresh container, control service, worker, and optional HTTP
    client. Fixture artifacts and ownership rows are read from the original CAS namespace
    rather than republished under a new ambient owner.
    """
    cas_root = fixture_seed.get("cas_root")
    core_run_id = fixture_seed.get("core_run_id")
    tenant_a = fixture_seed.get("tenant_a")
    cell_a = fixture_seed.get("cell_a")
    if (
        not isinstance(cas_root, Path)
        or not isinstance(core_run_id, str)
        or not isinstance(tenant_a, str)
        or not isinstance(cell_a, str)
    ):
        raise TypeError("runtime_api_fixture_seed_requires_cas_and_runtime_identity")
    if not cas_root.is_dir():
        raise ValueError("runtime_api_fixture_seed_cas_root_unavailable")

    fixture_data = {
        name: value
        for name, value in fixture_seed.items()
        if name not in {"app", "client", "_runtime_api_env_closed"}
    }
    return _build_runtime_api_env_for_fixture_data(
        fixture_data,
        cas_root=cas_root,
        core_run_id=core_run_id,
        tenant_a=tenant_a,
        cell_a=cell_a,
        include_test_client=include_test_client,
        app_kwargs=app_kwargs,
        seed_ledger_cost_events=False,
        raise_server_exceptions=raise_server_exceptions,
    )


def build_runtime_api_env(
    tmp_path: Path,
    *,
    include_test_client: bool = True,
    include_run_paper_fixtures: bool = False,
    run_paper_binding_factory: _RunPaperBindingFactory | None = None,
    app_kwargs: dict[str, object] | None = None,
    agent_cost_events: object | None = None,
    nl_preflight_cost_events: object | None = None,
    seed_ledger_cost_events: bool = True,
    raise_server_exceptions: bool = True,
    cell_id: str = "cell-a",
):
    tenant_a = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    tenant_b = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    cell_a = cell_id

    cas_root = tmp_path / ".polisyos"
    store = FileSystemCAS(cas_root)

    child_ref = profile_bound_ref(
        store,
        _put_json(store, {"child": 1}, kind="test.child"),
    )
    root_ref = profile_bound_ref(
        store,
        _put_json(
            store,
            {"root": True},
            kind="test.root",
            inputs=[
                InputRef(
                    artifact_id=child_ref.artifact_id,
                    role="child",
                    manifest_profile_sha256=child_ref.manifest_profile_sha256,
                )
            ],
        ),
    )
    binary_payload = b"x" * 5000
    binary_payload_sha256 = "sha256:" + hashlib.sha256(binary_payload).hexdigest()
    binary_boundary = {
        **_runtime_fixture_authority_boundary(boundary_id="boundary-runtime-api-binary"),
        "subject_ref": binary_payload_sha256,
        "subject_kind": "test.binary",
    }
    binary_authority_ref = _put_fixture_authority_envelope(
        store,
        binary_boundary,
        producer_version="binary-content-preview-v1",
    )
    binary_ref = profile_bound_ref(
        store,
        store.put_bytes(
            binary_payload,
            PutOptions(
                kind="test.binary",
                media_type="application/octet-stream",
                authority=ArtifactAuthorityInfo(
                    authority_envelope_ref=str(binary_authority_ref.artifact_id),
                    authority_envelope_manifest_profile_sha256=(
                        binary_authority_ref.manifest_profile_sha256
                    ),
                    diagnostic_event_ref="event://tests/runtime-api/binary-authority",
                    manifest_ref=f"cas-manifest://{binary_payload_sha256}",
                    payload_sha256=binary_payload_sha256,
                ),
            ),
        ),
    )
    secret_payload = _with_runtime_fixture_authority({"token": "do-not-expose"})
    secret_payload_bytes = to_canonical_bytes(secret_payload)
    secret_payload_sha256 = "sha256:" + hashlib.sha256(secret_payload_bytes).hexdigest()
    secret_boundary = {
        "boundary_id": "boundary-runtime-api-secret-lineage-refusal",
        "authoritative_for": ["dashboard_display"],
        "may_not_use_for": ["runtime_closeout_authority"],
        "source_authority": "polisyos.tests.runtime_api_env",
        "posture": "explicit_fixture_refusal",
        "rule_version_refs": ["policyos.test.runtime_api.secret-lineage.v1"],
        "subject_ref": secret_payload_sha256,
        "subject_kind": "security.secret_bundle",
    }
    secret_authority_ref = _put_fixture_authority_envelope(
        store,
        secret_boundary,
        producer_version="secret-lineage-refusal-v1",
    )
    secret_ref = store.put_json(
        secret_payload,
        PutOptions(
            kind="security.secret_bundle",
            media_type="application/json",
            schema=SchemaInfo(name="security.secret_bundle", version="1.0"),
            producer=ProducerInfo(
                component="polisyos.tests.runtime_api_env",
                version="secret-bundle-v1",
            ),
            authority=ArtifactAuthorityInfo(
                authority_envelope_ref=str(secret_authority_ref.artifact_id),
                authority_envelope_manifest_profile_sha256=(
                    secret_authority_ref.manifest_profile_sha256
                ),
                diagnostic_event_ref="event://tests/runtime-api/secret-authority",
                manifest_ref=f"cas-manifest://{secret_payload_sha256}",
                payload_sha256=secret_payload_sha256,
            ),
        ),
        return_selected_profile=True,
    )

    core_run_id = "R_core_api_001"
    registry_ref = _put_json(store, {"registry": {}}, kind="core.registry_bundle")
    governance_ref = _put_json(
        store,
        {
            "schema_version": "1.0",
            "verdict": "reject",
            "issues": [{"code": "GOV001", "message": "Policy blocker", "severity": "blocker"}],
            "notes": ["manual review required"],
            "links": {},
        },
        kind="scientist.governance_report",
    )
    evidence_bundle_ref = _put_json(
        store,
        {
            "schema_version": "1.0",
            "sources": [{"title": "World Bank GDP", "source_id": "wb.gdp"}],
            "notes": ["fixture evidence bundle"],
        },
        kind="fabric.evidence_bundle",
    )
    actual_data_ref = _put_json(
        store,
        {
            "policy_cost": [95, 102, 140],
            "applied_nodes": [1, 1, 1],
        },
        kind="fabric.actuals_bundle",
    )
    quality_ref = _put_json(
        store,
        {
            "quality_score": "0.82",
            "status": "warn",
            "metrics": {"coverage": "0.74", "completeness": "0.81"},
            "gates": {"status": "review_required"},
            "violations": [{"severity": "warning", "code": "coverage_gap"}],
        },
        kind="fabric.quality_report",
    )
    legal_ref = _put_json(
        store,
        {
            "status": "blocked",
            "verdict": "reject",
            "jurisdiction": "US",
            "issues": [{"code": "LEGAL001", "message": "Statutory conflict"}],
            "issue_summary": {"blocker_count": 1},
            "links": {"quality_report_ref": quality_ref.model_dump(mode="json")},
            "recommendations": ["Escalate to legal review"],
        },
        kind="lex.legal_report",
    )
    calibration_report_ref = _put_json(
        store,
        {
            "schema_version": "1.0",
            "calibrated_params": {"tax_node.rate": 0.33},
            "total_loss": 1.0,
            "per_target_loss": {"policy_cost": 1.0},
            "target_weights": {"policy_cost": 1.0},
            "loss_history": [1.0],
            "grad_norm_history": [0.1],
            "series_comparison": {},
            "fit_quality": None,
            "uncertainties": None,
            "diagnostics": [],
            "execution_context": {},
        },
        kind="foundry.calibration_report",
    )
    norm_pack_primary_ref = _put_json(
        store,
        {
            "schema_version": "1.0",
            "pack_id": "fixture_pack_a",
            "jurisdiction": "US",
            "norms": [
                {
                    "schema_version": "1.0",
                    "norm_id": "norm_1",
                    "provision_refs": [
                        {
                            "schema_version": "1.0",
                            "provision_id": "prov_1",
                            "source_document": "fixture_law_a",
                        }
                    ],
                    "rule_type": "obligation",
                    "description": "Primary fixture norm",
                    "applicability": {},
                    "backend_refs": [],
                    "backend_exprs": [],
                    "backend_metadata": {},
                    "notes": [],
                }
            ],
            "metadata": {},
        },
        kind="lex.norm_pack",
    )
    norm_pack_secondary_ref = _put_json(
        store,
        {
            "schema_version": "1.0",
            "pack_id": "fixture_pack_b",
            "jurisdiction": "US",
            "norms": [
                {
                    "schema_version": "1.0",
                    "norm_id": "norm_1",
                    "provision_refs": [
                        {
                            "schema_version": "1.0",
                            "provision_id": "prov_1",
                            "source_document": "fixture_law_b",
                        }
                    ],
                    "rule_type": "obligation",
                    "description": "Secondary fixture norm",
                    "applicability": {},
                    "backend_refs": [],
                    "backend_exprs": [],
                    "backend_metadata": {},
                    "notes": [],
                }
            ],
            "metadata": {},
        },
        kind="lex.norm_pack",
    )
    execution_plan_ref = _put_json(
        store,
        {
            "schema_version": "1.0",
            "plan_id": "plan_fixture_001",
            "run_id": core_run_id,
            "iteration": 1,
            "data_needs": [
                {
                    "metric": "macro.gdp.real",
                    "geography": "USA",
                    "time_start": "2019",
                    "time_end": "2024",
                    "granularity": "annual",
                    "quality_min": "0.75",
                    "purpose": "policy_drafting",
                }
            ],
            "method_dag": [],
            "method_edges": [],
            "params": {"operator_intent": "Assess macro outlook"},
            "budgets": {"max_iterations": 2},
            "stop_criteria": {"max_no_delta_iterations": 1},
            "governance_constraints": [],
            "expected_outputs": [],
            "notes": ["fixture execution plan"],
        },
        kind="scientist.execution_plan",
    )
    preflight_ref = _put_json(
        store,
        {
            "schema_version": "1.0",
            "ready_to_run": False,
            "diagnostics": [
                {
                    "code": "MISSING_BINDING",
                    "severity": "error",
                    "message": "Bindings require review",
                    "path": ["inputs", "input_bindings_ref"],
                    "replanning_hints": ["Refresh bindings before execution"],
                }
            ],
            "notes": ["fixture preflight"],
        },
        kind="scientist.preflight_report",
    )
    evaluator_ref = _put_json(
        store,
        {
            "schema_version": "1.0",
            "verdict": "REPLAN_DATA",
            "scores": {
                "kpi_score": "0.71",
                "uncertainty_score": "0.52",
                "constraints_score": "0.64",
                "data_quality_score": "0.58",
                "budget_score": "0.93",
                "total_score": "0.67",
            },
            "reasons": ["Coverage below threshold"],
            "replanning_hints": ["Resolve fresher macro data"],
        },
        kind="scientist.evaluator_report",
    )
    reproducibility_ref = _put_json(
        store,
        {
            "schema_version": "1.0",
            "seed": 42,
            "plan_hash": "plan_hash_fixture",
            "registry_hash": "registry_hash_fixture",
            "method_catalog_hash": "catalog_hash_fixture",
            "data_snapshot_hash": "snapshot_hash_fixture",
            "input_bindings_hash": "bindings_hash_fixture",
            "notes": ["fixture reproducibility manifest"],
        },
        kind="scientist.reproducibility_manifest",
    )
    capability_manifest_ref = _put_json(
        store,
        {
            "schema_version": "1.0",
            "job_id": "job_ctrl_fixture_001",
            "run_id": core_run_id,
            "effective_execution_profile": "governed",
            "worker_backend": "external",
            "state_store_backend": "postgres",
            "security_posture": {"required": True},
            "fallback_rules": {"mock_fallback_allowed": False},
        },
        kind="runtime.capability_manifest",
    )
    data_snapshot = DataSnapshot(
        data_ref=actual_data_ref,
        evidence_ref=EvidenceBundleRef.model_validate(
            evidence_bundle_ref.model_dump(mode="python")
        ),
        quality_report_ref=quality_ref,
        stats={"metric_count": 1, "metadata_docs_fetched": 18},
        notes=["fixture data snapshot"],
    )
    data_snapshot_ref = store.put_json(
        data_snapshot,
        PutOptions(
            kind=DataSnapshot.ARTIFACT_KIND,
            media_type=DataSnapshot.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=DataSnapshot.ARTIFACT_SCHEMA_NAME,
                version=DataSnapshot.ARTIFACT_SCHEMA_VERSION,
            ),
            inputs=[
                input_ref_from_artifact_ref(actual_data_ref, role="data_ref"),
                input_ref_from_artifact_ref(evidence_bundle_ref, role="evidence_ref"),
                input_ref_from_artifact_ref(quality_ref, role="quality_report_ref"),
            ],
        ),
        return_selected_profile=True,
    )
    input_bindings_ref = _put_json(
        store,
        {
            "data_snapshot_ref": str(data_snapshot_ref.artifact_id),
            "registry_bundle_ref": str(registry_ref.artifact_id),
            "rules": [{"name": "macro.default"}],
            "notes": ["fixture input bindings"],
        },
        kind="foundry.input_bindings",
    )
    materialization_refs = {
        "data_snapshot_ref": str(data_snapshot_ref.artifact_id),
        "input_bindings_ref": str(input_bindings_ref.artifact_id),
        "registry_bundle_ref": str(registry_ref.artifact_id),
        "quality_report_ref": str(quality_ref.artifact_id),
    }
    production_data_evidence_context = {
        "root": "/var/lib/polisyos/production_data",
        "manifest_path": "/var/lib/polisyos/production_data/manifest.json",
        "manifest_sha256": "sha256:" + "9" * 64,
        "bundles": {
            "datasets": {
                "version_id": "prod-msme-panel",
                "source_family": "production_msme_panel",
                "path": "datasets/msme_panel",
                "readiness": "available",
            }
        },
        "materialization_refs": materialization_refs,
    }
    fabric_retrieval_trace_ref = _put_json(
        store,
        build_fabric_source_selection_trace(
            query_intent={
                "policy_domain": "wartime_msme_support",
                "query_outcome": "macro.gdp.real",
            },
            candidate_sources=[
                {
                    "source_id": "prod-msme-panel",
                    "source_family": "production_msme_panel",
                    "source_kind": "production_data",
                    "freshness": {"status": "pass", "as_of": "2026-03-27"},
                    "coverage": {
                        "status": "pass",
                        "geography": "USA",
                        "population": "macro",
                    },
                    "schema_compatibility": {
                        "status": "pass",
                        "required_fields": ["macro.gdp.real"],
                    },
                    "relevance_score": 0.94,
                    "relevance_rationale": (
                        "Production panel covers the run outcome and materialized snapshot."
                    ),
                },
                {
                    "source_id": "macro-nearby-panel",
                    "source_family": "macro_indicators",
                    "source_kind": "catalog_candidate",
                    "relevance_score": 0.64,
                    "relevance_rationale": "Nearby macro source lacks the materialized binding.",
                },
            ],
            selected_source_ids=["prod-msme-panel"],
            rejected_sources=[
                {
                    "source_id": "macro-nearby-panel",
                    "source_family": "macro_indicators",
                    "reason_code": "not_materialized_for_run",
                    "relevance_rationale": "Candidate was plausible but not bound to this run.",
                }
            ],
            expected_source_families=["production_msme_panel"],
            canary_kind="governed",
            materialization_refs=materialization_refs,
            production_data_evidence_context=production_data_evidence_context,
        ),
        kind="fabric.retrieval_trace",
    )
    production_data_evidence_context["fabric_retrieval_trace_ref"] = str(
        fabric_retrieval_trace_ref.artifact_id
    )
    decision_card_ref = _put_json(
        store,
        {
            "schema_version": "1.0",
            "headline": "Replan data sourcing",
            "summary": "Macro evidence is incomplete.",
            "recommended_action": "Refresh evidence before recommendation.",
        },
        kind="scientist.decision_card",
    )
    from polisyos.core.contracts.lex import LegalReportRef
    from polisyos.scientist.governance.report import GovernanceReport, GovernanceReportLinks

    governance_report = GovernanceReport(
        schema_version="1.0",
        verdict="reject",
        issues=[{"code": "GOV001", "message": "Policy blocker", "severity": "blocker"}],
        notes=["manual review required"],
        links=GovernanceReportLinks(
            legal_report_ref=LegalReportRef.model_validate(legal_ref.model_dump(mode="json")),
        ),
    )
    governance_ref = store.put_json(
        governance_report,
        PutOptions(
            kind="scientist.governance_report",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.scientist.GovernanceReport", version="1.0"),
        ),
        return_selected_profile=True,
    )
    normative_ref = _put_json(
        store,
        {
            "schema_version": "1.0",
            "selected_policy": "weighted_welfare",
            "selected_option": "baseline",
        },
        kind="ir.normative_arbitration_result",
    )
    # This contract is a strict owner DTO and deliberately has no generic
    # authority-surface fields.  Persist its exact schema bytes; stamping the
    # fixture's unrelated surface envelope makes the real reader reject it.
    monitoring_contract_ref = _put_json_raw(
        store,
        {
            "schema_version": "1.0",
            "run_id": core_run_id,
            "decision_lineage_key": "fixture_feedback_lineage",
            "anchor_at": "2026-02-11T12:00:00Z",
            "backtest_mode_effective": "scientist",
            "backtest_trust_eligible": True,
            "metrics": [
                {
                    "metric_id": "policy_cost",
                    "source_metric_id": "policy_cost",
                    "baseline_value": 100.0,
                    "confirm_range": {"lower": 90.0, "upper": 110.0},
                    "refute_range": {"lower": 80.0, "upper": 120.0},
                    "window": {
                        "start_offset_days": 0,
                        "end_offset_days": 30,
                        "grace_days": 7,
                    },
                    "min_observations": 1,
                    "weight": 1.0,
                    "recalibration_target": True,
                    "metadata": {},
                }
            ],
            "notes": [],
        },
        kind="scientist.decision_monitoring_contract",
    )
    decision_packet_ref = _put_json(
        store,
        _with_fixture_authority_surface_packet(
            {
                "schema_version": "3.4",
                "run_id": core_run_id,
                "inputs": {
                    "data_snapshot_ref": str(data_snapshot_ref.artifact_id),
                    "input_bindings_ref": str(input_bindings_ref.artifact_id),
                    "evidence_bundle_ref": str(evidence_bundle_ref.artifact_id),
                    "norm_pack_ref": str(norm_pack_primary_ref.artifact_id),
                    "calibration_report_ref": str(calibration_report_ref.artifact_id),
                },
                "artifacts": {
                    "decision_card_ref": str(decision_card_ref.artifact_id),
                    "execution_plan_ref": str(execution_plan_ref.artifact_id),
                    "normative_arbitration_result_ref": str(normative_ref.artifact_id),
                },
                "simulation_results": {
                    "policy_cost": 100.0,
                    "applied_nodes": 1,
                },
                "backtest": {
                    "prediction_mode_requested": "scientist",
                    "prediction_mode_effective": "scientist",
                    "degraded": False,
                    "degraded_reasons": [],
                    "trust_eligible": True,
                    "trust_score": 0.82,
                    "trust_grade": "B",
                },
                "feedback_loop": {
                    "anchor_at": "2026-02-11T12:00:00Z",
                    "monitoring_contract_ref": monitoring_contract_ref.model_dump(mode="json"),
                    "latest_monitoring_report_ref": None,
                    "latest_compare_report_ref": None,
                    "latest_reissue_plan_ref": None,
                    "backtest_mode_effective": "scientist",
                    "backtest_trust_eligible": True,
                },
                "governance": {
                    "verdict": "reject",
                    "issues": [
                        {
                            "code": "GOV001",
                            "message": "Policy blocker",
                            "severity": "blocker",
                        }
                    ],
                    "notes": ["fallback-governance"],
                },
                "causal": {
                    "transportability_summary": {
                        "status": "blocked",
                        "assumptions": ["parallel trends not established"],
                        "portability_blockers": ["missing external validation set"],
                        "trace": {"source": "fixture"},
                    }
                },
                "diagnostics_summary": {
                    "legal_executed": True,
                    "contract_warnings": ["norm_pack_ref_missing"],
                    "normative_selected_policy": "weighted_welfare",
                    "normative_selected_option": "baseline",
                    "normative_model_completeness": "partial",
                    "normative_residual_dissent_count": 1,
                    "normative_rights_violation_count": 0,
                },
                "tradeoff_certificate": {
                    "selected_policy": "weighted_welfare",
                    "selected_option": "baseline",
                    "winners": ["owners"],
                    "losers": ["workers"],
                },
                "audit_trail": [
                    {
                        "timestamp": "2026-02-11T12:00:00Z",
                        "node": "pi_decompose",
                        "action": "problem_frame_created",
                        "details": {"summary": "Problem framed", "attempt": 1},
                    },
                    {
                        "timestamp": "2026-02-11T12:00:01Z",
                        "node": "drafter",
                        "action": "draft_created",
                        "details": {
                            "summary": "Draft policy prepared",
                            "attempt": 1,
                            **(
                                {"cost_events": agent_cost_events}
                                if agent_cost_events is not None
                                else {}
                            ),
                        },
                    },
                    {
                        "timestamp": "2026-02-11T12:00:02Z",
                        "node": "formalize",
                        "action": "ir_generated",
                        "details": {
                            "summary": "Trinity bundle assembled",
                            "attempt": 1,
                        },
                    },
                    {
                        "timestamp": "2026-02-11T12:00:03Z",
                        "node": "critic_review",
                        "action": "critique_complete",
                        "details": {"verdict": "NEEDS_REVISION", "attempt": 1},
                    },
                    {
                        "timestamp": "2026-02-11T12:00:04Z",
                        "node": "reflexion",
                        "action": "abort_with_report",
                        "details": {"attempt": 1, "can_retry": False},
                    },
                ],
            },
            run_id=core_run_id,
        ),
        kind="scientist.decision_packet",
    )
    secondary_dependency_refs = [("fixture_parent", root_ref)]
    decision_packet_ref_secondary = profile_bound_ref(
        store,
        _put_json(
            store,
            _with_fixture_authority_surface_packet(
                {
                    "schema_version": "3.4",
                    "run_id": "R_core_api_002",
                    "inputs": {
                        "data_snapshot_ref": str(data_snapshot_ref.artifact_id),
                        "input_bindings_ref": str(input_bindings_ref.artifact_id),
                        "evidence_bundle_ref": str(evidence_bundle_ref.artifact_id),
                        "norm_pack_ref": str(norm_pack_secondary_ref.artifact_id),
                    },
                    "artifacts": {
                        "decision_card_ref": str(decision_card_ref.artifact_id),
                        "execution_plan_ref": str(execution_plan_ref.artifact_id),
                        "normative_arbitration_result_ref": str(normative_ref.artifact_id),
                    },
                    "simulation_results": {
                        "policy_cost": 100.0,
                        "applied_nodes": 1,
                    },
                    "feedback_loop": {
                        "anchor_at": "2026-02-11T12:05:00Z",
                        "monitoring_contract_ref": monitoring_contract_ref.model_dump(mode="json"),
                        "latest_monitoring_report_ref": None,
                        "latest_compare_report_ref": None,
                        "latest_reissue_plan_ref": None,
                        "backtest_mode_effective": "scientist",
                        "backtest_trust_eligible": True,
                    },
                    "governance": {
                        "verdict": "reject",
                        "issues": [
                            {
                                "code": "GOV001",
                                "message": "Policy blocker",
                                "severity": "blocker",
                            }
                        ],
                        "notes": ["fallback-governance"],
                    },
                    "diagnostics_summary": {
                        "legal_executed": True,
                        "contract_warnings": [],
                    },
                },
                run_id="R_core_api_002",
            ),
            kind="scientist.decision_packet",
            inputs=[
                InputRef(
                    artifact_id=ref.artifact_id,
                    role=role,
                    manifest_profile_sha256=ref.manifest_profile_sha256,
                )
                for role, ref in secondary_dependency_refs
            ],
        ),
    )
    reflexion_terminal_ref = _put_json(
        store,
        {
            "decision": "abort_with_report",
            "card": {
                "attempt_number": 1,
                "created_at": "2026-02-11T12:00:04Z",
                "violation_summary": "NEEDS_REVISION",
            },
            "failure_history": [
                {
                    "artifact_type": "failure_card",
                    "attempt_number": 1,
                    "error_code": "CRITIC_REJECTION",
                }
            ],
        },
        kind="scientist.reflexion_terminal",
    )
    experiment_state_ref = _put_json(
        store,
        {
            "schema_version": "1.1",
            "run_id": core_run_id,
            "inputs": {
                "data_snapshot_ref": data_snapshot_ref.model_dump(mode="json"),
                "input_bindings_ref": input_bindings_ref.model_dump(mode="json"),
                "registry_bundle_ref": registry_ref.model_dump(mode="json"),
                "norm_pack_ref": norm_pack_primary_ref.model_dump(mode="json"),
                "calibration_report_ref": calibration_report_ref.model_dump(mode="json"),
            },
            "artifacts_index": {
                "decision_packet_ref": decision_packet_ref.model_dump(mode="json"),
            },
            "reports_index": {
                "governance_report_ref": governance_ref.model_dump(mode="json"),
            },
            "params": {
                **(
                    {"nl_preflight_cost_events": nl_preflight_cost_events}
                    if nl_preflight_cost_events is not None
                    else {}
                ),
                "validation_trace": {"total_issues": 1, "total_blockers": 1},
                "retrieval_mode": "hybrid",
                "retrieval_lane_used": "explorelane",
                "retrieval_telemetry": {
                    "mode": "hybrid",
                    "lane_used": "explorelane",
                    "metadata_docs_fetched": 18,
                    "local_index_size_bytes": 4096,
                    "local_index_docs_total": 12,
                    "candidates_filtered": 2,
                    "candidates_promoted": 1,
                    "phases": [
                        {
                            "phase": "resolve_fast_lane",
                            "lane": "fastlane",
                            "duration_ms": 9,
                            "candidates_total": 1,
                            "candidates_selected": 0,
                            "docs_fetched": 0,
                        },
                        {
                            "phase": "discover_explore_lane",
                            "lane": "explorelane",
                            "duration_ms": 22,
                            "candidates_total": 3,
                            "candidates_selected": 1,
                            "docs_fetched": 18,
                        },
                    ],
                    "warnings": ["quality_review_required"],
                },
                "run_performance_summary": {
                    "schema_version": "1.0",
                    "variants": {"total": 2, "completed": 1, "failed": 1},
                    "llm": {
                        "latency_ms": 125000,
                        "total_tokens": 3400,
                        "cost_usd": 0.42,
                    },
                    "steps_by_action": {
                        "create_problem_frame": {"count": 1, "duration_ms": 9000},
                        "materialize_data": {"count": 1, "duration_ms": 65000},
                    },
                    "retrieval_phase_durations": {
                        "retrieval.materialize": 65000,
                    },
                    "phase_budgets": [
                        {
                            "category": "llm",
                            "phase": "llm.total",
                            "duration_ms": 125000,
                            "budget_ms": 120000,
                            "status": "over_budget",
                            "over_by_ms": 5000,
                        },
                        {
                            "category": "retrieval",
                            "phase": "retrieval.materialize",
                            "duration_ms": 65000,
                            "budget_ms": 60000,
                            "status": "over_budget",
                            "over_by_ms": 5000,
                        },
                    ],
                    "budget_summary": {
                        "phase_count": 2,
                        "over_budget_count": 2,
                        "slowest_phase": "llm.total",
                        "slowest_duration_ms": 125000,
                    },
                },
                "execution_plan_ref": str(execution_plan_ref.artifact_id),
                "preflight_report_ref": str(preflight_ref.artifact_id),
                "evaluator_report_ref": str(evaluator_ref.artifact_id),
                "reproducibility_manifest_ref": str(reproducibility_ref.artifact_id),
                "retrieval_context": {
                    "data_needs": [
                        {
                            "metric": "macro.gdp.real",
                            "geography": "USA",
                            "time_start": "2019",
                            "time_end": "2024",
                            "granularity": "annual",
                            "quality_min": "0.75",
                            "purpose": "policy_drafting",
                        }
                    ],
                    "fetch_plans": [
                        {
                            "plan_id": "plan_fixture_fetch_001",
                            "metric_id": "macro.gdp.real",
                            "connector_id": "worldbank.wdi",
                            "dataset_id": "NY.GDP.MKTP.KD",
                            "profile_id": "worldbank_wdi",
                            "filters": {"country": ["USA"]},
                            "date_start": "2019",
                            "date_end": "2024",
                            "granularity": "annual",
                            "quality_min": "0.75",
                            "source_lane": "explorelane",
                            "fallbacks": [],
                        }
                    ],
                    "promotion_candidates": [
                        {
                            "promotion_id": "promotion_fixture_001",
                            "metric_id": "macro.gdp.real",
                            "connector_id": "worldbank.wdi",
                            "dataset_id": "NY.GDP.MKTP.KD",
                            "profile_id": "worldbank_wdi",
                            "source_lane": "explorelane",
                            "confidence": "0.87",
                            "status": "pending",
                            "signals": ["new_source", "coverage_gap_closed"],
                            "metadata": {"profile": "worldbank_wdi"},
                        }
                    ],
                    "auto_data_source_refs": {
                        "data_snapshot_ref": str(data_snapshot_ref.artifact_id),
                        "input_bindings_ref": str(input_bindings_ref.artifact_id),
                        "registry_bundle_ref": str(registry_ref.artifact_id),
                        "quality_report_ref": str(quality_ref.artifact_id),
                        "evidence_bundle_ref": str(evidence_bundle_ref.artifact_id),
                        "fabric_retrieval_trace_ref": str(fabric_retrieval_trace_ref.artifact_id),
                    },
                    "production_data_evidence_context": production_data_evidence_context,
                },
            },
            "budgets": {},
            "execution_plan_ref": execution_plan_ref.model_dump(mode="json"),
            "preflight_report_ref": preflight_ref.model_dump(mode="json"),
            "evaluator_report_ref": evaluator_ref.model_dump(mode="json"),
            "reproducibility_manifest_ref": reproducibility_ref.model_dump(mode="json"),
        },
        kind="scientist.experiment_state",
    )
    workflow_report_ref = _put_json(
        store,
        {
            "schema_version": "1.0",
            "workflow_id": "scientist_default",
            "run_id": core_run_id,
            "error_policy": "fail_fast",
            "status": "fail",
            "nodes": [
                {
                    "alias": "compile_foundry",
                    "node_id": "scientist.node_compile_foundry@1.0.0",
                    "status": "ok",
                    "duration_ms": 11,
                    "artifacts": [experiment_state_ref.model_dump(mode="json")],
                },
                {
                    "alias": "run_governance",
                    "node_id": "scientist.node_run_governance@1.2.0",
                    "status": "fail",
                    "duration_ms": 7,
                    "artifacts": [governance_ref.model_dump(mode="json")],
                    "error": {
                        "code": "governance.blocked",
                        "message": "Blocked by policy",
                        "details": {
                            "severity": "blocker",
                            "api_token": "Bearer should-not-leak",
                        },
                    },
                },
            ],
        },
        kind="scientist.workflow_report",
        return_selected_profile=True,
    )
    workflow_spec_ref = _put_json(
        store,
        {
            "schema_version": "1.0",
            "workflow_id": "scientist_default",
            "error_policy": "fail_fast",
            "nodes": [
                {
                    "alias": "compile_foundry",
                    "node_id": "scientist.node_compile_foundry@1.0.0",
                    "depends_on": [],
                    "params": {},
                },
                {
                    "alias": "run_governance",
                    "node_id": "scientist.node_run_governance@1.2.0",
                    "depends_on": ["compile_foundry"],
                    "params": {},
                },
            ],
            "required_binds": [],
            "notes": [],
        },
        kind="scientist.workflow_spec",
    )
    equilibrium_report_ref = _put_json_raw(
        store,
        {
            "schema_version": "1.0",
            "model_id": "ks_lite_fixture",
            "search_protocol": {
                "mode": "baseline",
                "start_domain": {"belief_slope": [0.0, 1.0]},
                "n_attempts": 2,
                "merge_tol": 1.0e-6,
                "residual_tol": 1.0e-8,
                "basin_draws": 0,
            },
            "equilibria": [
                {
                    "equilibrium_id": "eq_001",
                    "state": {
                        "variable_ids": ["belief_slope"],
                        "values": [0.72],
                        "scales": [1.0],
                        "lower_bounds": [0.0],
                        "upper_bounds": [1.0],
                        "weights": [1.0],
                    },
                    "residual_norm": 1.0e-9,
                    "local_stability": "attractive",
                    "discovered_from_starts": 2,
                }
            ],
            "branches": [
                {
                    "branch_id": "br_001",
                    "points": [{"lambda": 0.0, "equilibrium_id": "eq_001"}],
                }
            ],
            "bifurcation_candidates": [],
            "basin_estimates": [],
            "unresolved_starts": [],
            "global_diagnostics": {
                "num_attempts": 2,
                "num_converged": 2,
                "num_equilibria": 1,
                "num_unresolved": 0,
            },
            "provenance": {
                "solver_version": "polisyos-foundry-feedback-1.0",
                "git_sha": "fixture",
            },
        },
        kind="foundry.equilibrium_multiplicity_report",
    )

    _record_fixture_owner(
        store,
        child_ref,
        root_ref,
        binary_ref,
        binary_authority_ref,
        secret_ref,
        secret_authority_ref,
        registry_ref,
        governance_ref,
        evidence_bundle_ref,
        actual_data_ref,
        quality_ref,
        legal_ref,
        calibration_report_ref,
        norm_pack_primary_ref,
        norm_pack_secondary_ref,
        execution_plan_ref,
        preflight_ref,
        evaluator_ref,
        reproducibility_ref,
        capability_manifest_ref,
        data_snapshot_ref,
        input_bindings_ref,
        fabric_retrieval_trace_ref,
        decision_card_ref,
        normative_ref,
        monitoring_contract_ref,
        decision_packet_ref,
        decision_packet_ref_secondary,
        reflexion_terminal_ref,
        experiment_state_ref,
        workflow_report_ref,
        workflow_spec_ref,
        equilibrium_report_ref,
        tenant_id=tenant_a,
        cell_id=cell_a,
    )

    run = RunContext.start(
        store=store,
        registry_bundle=registry_ref,
        run_id=core_run_id,
        tenant_id=tenant_a,
        cell_id=cell_a,
    )
    run.add_input(workflow_spec_ref)
    run.add_input(data_snapshot_ref)
    run.add_input(input_bindings_ref)
    run.add_input(evidence_bundle_ref)
    run.emit(
        "fabric.source_selection",
        "SOURCE_SELECTION_TRACE_PERSISTED:prod-msme-panel",
        inputs=[data_snapshot_ref, input_bindings_ref, registry_ref, quality_ref],
        outputs=[fabric_retrieval_trace_ref],
        metrics={"selected_source_count": 1, "materialization_ref_count": 4},
    )
    run.emit(
        "scientist.node.compile_foundry",
        "NODE_OK",
        outputs=[experiment_state_ref],
        metrics={"duration_ms": 11, "status_ok": 1, "cache_hit": 1},
    )
    run.emit(
        "scientist.node.run_governance",
        "NODE_FAIL",
        outputs=[governance_ref],
        metrics={"duration_ms": 7, "status_ok": 0, "cache_bypass": 1},
    )
    run.add_output(experiment_state_ref)
    run.add_output(workflow_report_ref)
    run.add_output(binary_ref)
    run.add_output(secret_ref)
    run.add_output(decision_packet_ref)
    run.add_output(decision_card_ref)
    run.add_output(execution_plan_ref)
    run.add_output(preflight_ref)
    run.add_output(evaluator_ref)
    run.add_output(reproducibility_ref)
    run.add_output(fabric_retrieval_trace_ref)
    run.add_output(quality_ref)
    run.add_output(legal_ref)
    run.add_output(reflexion_terminal_ref)
    run.add_output(equilibrium_report_ref)
    run.run_manifest.execution_profile = "governed"
    run.run_manifest.control_job_id = "job_ctrl_fixture_001"
    run.run_manifest.capability_manifest_ref = capability_manifest_ref
    if include_run_paper_fixtures and run_paper_binding_factory is not None:
        _attach_run_paper_binding(
            run,
            store=store,
            run_id=core_run_id,
            tenant_id=tenant_a,
            cell_id=cell_a,
            fixture_role="core",
            binding_factory=run_paper_binding_factory,
        )
    _finalize_fixture_run(
        run,
        tenant_id=tenant_a,
        cell_id=cell_a,
        status="fail",
        errors=[{"code": "run.failed", "message": "workflow execution failed"}],
    )

    core_run_id_secondary = "R_core_api_002"
    second_run = RunContext.start(
        store=store,
        registry_bundle=registry_ref,
        run_id=core_run_id_secondary,
        tenant_id=tenant_a,
        cell_id=cell_a,
    )
    second_run.emit(
        "scientist.node.compile_foundry",
        "NODE_OK",
        metrics={"duration_ms": 3, "status_ok": 1},
    )
    second_run.add_output(decision_packet_ref_secondary)
    _finalize_fixture_run(
        second_run,
        tenant_id=tenant_a,
        cell_id=cell_a,
        status="completed",
    )

    # The peer run must remain a real, readable decision for its own tenant.
    # Neither its registry nor its output may acquire the other tenant's inputs.
    cross_tenant_run_id = "R_core_api_tenant_b_001"
    with tenant_scope(None, tenant_id=tenant_b, cell_id=cell_a):
        peer_store = store.for_tenant(tenant_b, cell_a)
        peer_registry = _put_json(
            peer_store,
            {"registry": {}, "fixture_tenant": tenant_b},
            kind="core.registry_bundle",
            return_selected_profile=True,
        )
        peer_packet = _put_json(
            peer_store,
            _with_fixture_authority_surface_packet(
                {
                    "schema_version": "3.4",
                    "run_id": cross_tenant_run_id,
                    "inputs": {},
                    "artifacts": {},
                    "governance": {"verdict": "reject", "issues": [], "notes": []},
                },
                run_id=cross_tenant_run_id,
            ),
            kind="scientist.decision_packet",
            return_selected_profile=True,
        )
        cross_tenant_run = RunContext.start(
            store=peer_store,
            registry_bundle=peer_registry,
            run_id=cross_tenant_run_id,
            tenant_id=tenant_b,
            cell_id=cell_a,
        )
        cross_tenant_run.emit(
            "scientist.node.compile_foundry",
            "NODE_OK",
            metrics={"duration_ms": 2, "status_ok": 1},
        )
        cross_tenant_run.add_output(peer_packet)
        _finalize_fixture_run(
            cross_tenant_run,
            tenant_id=tenant_b,
            cell_id=cell_a,
            status="completed",
        )

    run_paper_metadata: dict[str, str] = {}
    if include_run_paper_fixtures:
        paper_started_at = datetime.fromisoformat("2026-01-01T00:00:00+00:00")
        paper_finished_at = datetime.fromisoformat("2026-01-01T00:05:00+00:00")

        run_paper_empty_run_id = "R_run_paper_empty_001"
        empty_run = RunContext.start(
            store=store,
            registry_bundle=registry_ref,
            run_id=run_paper_empty_run_id,
            tenant_id=tenant_a,
            cell_id=cell_a,
        )
        _pin_run_fixture_times(
            empty_run,
            started_at=paper_started_at,
            finished_at=paper_finished_at,
        )
        if run_paper_binding_factory is not None:
            _attach_run_paper_binding(
                empty_run,
                store=store,
                run_id=run_paper_empty_run_id,
                tenant_id=tenant_a,
                cell_id=cell_a,
                fixture_role="empty",
                binding_factory=run_paper_binding_factory,
            )
        _finalize_fixture_run(
            empty_run,
            tenant_id=tenant_a,
            cell_id=cell_a,
            status="completed",
        )

        growth_store = store.for_tenant(tenant_a, cell_a)
        growth_refs = [
            _put_json(
                growth_store,
                {
                    "fixture": "run_paper_admitted_growth",
                    "ordinal": ordinal,
                    "statement": f"Admitted paper output {ordinal:03d}",
                },
                kind="test.run_paper_growth_output",
            )
            for ordinal in range(64)
        ]
        run_paper_growth_run_id = "R_run_paper_growth_001"
        growth_run = RunContext.start(
            store=store,
            registry_bundle=registry_ref,
            run_id=run_paper_growth_run_id,
            tenant_id=tenant_a,
            cell_id=cell_a,
        )
        for growth_ref in growth_refs:
            growth_run.add_output(growth_ref)
        _pin_run_fixture_times(
            growth_run,
            started_at=paper_started_at,
            finished_at=paper_finished_at,
        )
        if run_paper_binding_factory is not None:
            _attach_run_paper_binding(
                growth_run,
                store=store,
                run_id=run_paper_growth_run_id,
                tenant_id=tenant_a,
                cell_id=cell_a,
                fixture_role="growth",
                binding_factory=run_paper_binding_factory,
            )
        _finalize_fixture_run(
            growth_run,
            tenant_id=tenant_a,
            cell_id=cell_a,
            status="completed",
        )
        run_paper_metadata = {
            **(
                {"run_paper_bound_run_id": core_run_id}
                if run_paper_binding_factory is not None
                else {}
            ),
            "run_paper_empty_run_id": run_paper_empty_run_id,
            "run_paper_growth_run_id": run_paper_growth_run_id,
        }

    fixture_data: dict[str, object] = {
        "cas_root": cas_root,
        "registry_bundle_ref": registry_ref,
        "core_run_id": core_run_id,
        "core_run_id_secondary": core_run_id_secondary,
        "cross_tenant_run_id": cross_tenant_run_id,
        "root_artifact_id": str(root_ref.artifact_id),
        "child_artifact_id": str(child_ref.artifact_id),
        "binary_artifact_id": str(binary_ref.artifact_id),
        "secret_artifact_id": str(secret_ref.artifact_id),
        "governance_artifact_id": str(governance_ref.artifact_id),
        "decision_card_artifact_id": str(decision_card_ref.artifact_id),
        "decision_packet_artifact_id": str(decision_packet_ref.artifact_id),
        "decision_packet_artifact_id_secondary": str(decision_packet_ref_secondary.artifact_id),
        "reflexion_terminal_artifact_id": str(reflexion_terminal_ref.artifact_id),
        "workflow_spec_artifact_id": str(workflow_spec_ref.artifact_id),
        "experiment_state_artifact_id": str(experiment_state_ref.artifact_id),
        "workflow_report_artifact_id": str(workflow_report_ref.artifact_id),
        "equilibrium_report_artifact_id": str(equilibrium_report_ref.artifact_id),
        "execution_plan_artifact_id": str(execution_plan_ref.artifact_id),
        "preflight_artifact_id": str(preflight_ref.artifact_id),
        "evaluator_artifact_id": str(evaluator_ref.artifact_id),
        "reproducibility_artifact_id": str(reproducibility_ref.artifact_id),
        "capability_manifest_artifact_id": str(capability_manifest_ref.artifact_id),
        "data_snapshot_artifact_id": str(data_snapshot_ref.artifact_id),
        "input_bindings_artifact_id": str(input_bindings_ref.artifact_id),
        "evidence_bundle_artifact_id": str(evidence_bundle_ref.artifact_id),
        "quality_artifact_id": str(quality_ref.artifact_id),
        "fabric_retrieval_trace_artifact_id": str(fabric_retrieval_trace_ref.artifact_id),
        "legal_artifact_id": str(legal_ref.artifact_id),
        "promotion_candidate_id": "promotion_fixture_001",
        "tenant_a": tenant_a,
        "tenant_b": tenant_b,
        "cell_a": cell_a,
        **run_paper_metadata,
    }
    return _build_runtime_api_env_for_fixture_data(
        fixture_data,
        cas_root=cas_root,
        core_run_id=core_run_id,
        tenant_a=tenant_a,
        cell_a=cell_a,
        include_test_client=include_test_client,
        app_kwargs=app_kwargs,
        agent_cost_events=agent_cost_events,
        nl_preflight_cost_events=nl_preflight_cost_events,
        seed_ledger_cost_events=seed_ledger_cost_events,
        initial_capability_ref=str(capability_manifest_ref.artifact_id),
        raise_server_exceptions=raise_server_exceptions,
    )


def build_runtime_api_env_with_fixture_catalog(
    tmp_path: Path,
    *,
    app_kwargs: dict[str, object] | None = None,
    monkeypatch: pytest.MonkeyPatch | None = None,
    include_test_client: bool = True,
    include_run_paper_fixtures: bool = False,
    run_paper_binding_factory: _RunPaperBindingFactory | None = None,
    raise_server_exceptions: bool = True,
    cell_id: str = "cell-a",
) -> dict[str, object]:
    """Build a runtime HTTP fixture with a complete isolated catalog owner by default.

    An explicit ``catalog_source_selection`` in ``app_kwargs`` is preserved. The
    default fixture includes a published L1 snapshot and test-owned L5/L2/L3/L6
    inputs below ``tmp_path``. Catalog readers retain their normal identity and
    registry checks without reading production-data bytes.
    """
    selected_app_kwargs = dict(app_kwargs or {})
    published_fixture = None
    if selected_app_kwargs.get("catalog_source_selection") is None:
        project_root = selected_app_kwargs.get("repo_root")
        if not isinstance(project_root, Path):
            raise TypeError("runtime_api_fixture_catalog_requires_project_repo_root")
        if monkeypatch is None:
            raise TypeError("runtime_api_fixture_catalog_requires_monkeypatch")
        from polisyos.runtime.quality.substrate_registry import (
            CatalogServingSourceSelection,
            default_substrate_catalog_paths,
        )
        from tests._helpers.catalog_source_admission import (
            _write_substrate_catalog_fixture,
        )
        from tests._helpers.published_catalog_fixture import (
            _build_complete_published_fixture,
        )

        owner_root = tmp_path / "catalog-fixture-owner"
        owner_root.mkdir(parents=True, exist_ok=True)
        _write_substrate_catalog_fixture(owner_root)
        owner_paths = default_substrate_catalog_paths(
            project_root,
            source_owner_root=owner_root,
        )
        # Epoch regimes remain code-root owned; keep the synthetic dynamic L5
        # registry empty so it composes without conflicting duplicate regime rows.
        owner_paths.schema_regime_registry_path.write_text('{"regimes": {}}\n', encoding="utf-8")
        published_root = owner_root / "published"
        published_root.mkdir(parents=True, exist_ok=True)
        published_fixture = _build_complete_published_fixture(published_root, monkeypatch)
        selection = CatalogServingSourceSelection(
            snapshot_root=published_fixture.snapshot_root,
            source_owner_root=owner_root,
            catalog_run_profile="prod_full",
        )
        selected_app_kwargs["catalog_source_selection"] = selection
    try:
        env = build_runtime_api_env(
            tmp_path,
            include_test_client=include_test_client,
            include_run_paper_fixtures=include_run_paper_fixtures,
            run_paper_binding_factory=run_paper_binding_factory,
            app_kwargs=selected_app_kwargs,
            raise_server_exceptions=raise_server_exceptions,
            cell_id=cell_id,
        )
    except BaseException:
        if published_fixture is not None:
            try:
                published_fixture.producer_graph.close()
            finally:
                published_fixture.close()
        raise
    if published_fixture is not None:
        env["_runtime_http_catalog_fixture"] = published_fixture
    return env


@pytest.fixture
def runtime_api_env(tmp_path: Path, pytestconfig: pytest.Config, monkeypatch: pytest.MonkeyPatch):
    if TestClient is None:  # pragma: no cover
        pytest.skip("fastapi is not installed")

    project_root = Path(pytestconfig.rootpath).resolve(strict=True)
    env = build_runtime_api_env_with_fixture_catalog(
        tmp_path,
        include_test_client=True,
        app_kwargs={"repo_root": project_root},
        monkeypatch=monkeypatch,
    )
    try:
        yield env
    finally:
        close_runtime_api_env(env)


@contextmanager
def isolated_postgres_schema_dsn(dsn: str, *, schema_prefix: str) -> Iterator[tuple[str, str]]:
    """Yield a DSN scoped to a new schema owned and removed by this context.

    The result contains the schema name and scoped DSN. Only the unique schema
    created here is dropped; connections through the DSN are checked to use it.
    """
    if re.fullmatch(r"[a-z][a-z0-9_]{0,19}", schema_prefix) is None:
        raise ValueError("postgres_schema_prefix_invalid")

    from psycopg import connect, sql
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    schema = f"{schema_prefix}_{uuid.uuid4().hex}"
    identifier = sql.Identifier(schema)
    schema_created = False
    try:
        with connect(dsn, autocommit=True) as connection, connection.cursor() as cursor:
            cursor.execute(sql.SQL("CREATE SCHEMA {}").format(identifier))
            schema_created = True

        existing_options = str(conninfo_to_dict(dsn).get("options") or "").strip()
        options = f"{existing_options} -csearch_path={schema}".strip()
        scoped_dsn = make_conninfo(dsn, options=options)
        with connect(scoped_dsn, autocommit=True) as connection:
            current_schema = connection.execute("SELECT current_schema()").fetchone()
        if current_schema != (schema,):
            raise RuntimeError("postgres_schema_search_path_mismatch")

        yield schema, scoped_dsn
    finally:
        if schema_created:
            with connect(dsn, autocommit=True) as connection, connection.cursor() as cursor:
                cursor.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(identifier))


@pytest.fixture
def postgres_control_runtime_api_env(
    tmp_path: Path, pytestconfig: pytest.Config, monkeypatch: pytest.MonkeyPatch
) -> Iterator[dict[str, Any]]:
    """Bind the served app, lifecycle owners and external worker to one test DB."""
    import os

    dsn = os.environ.get("POLISYOS_TEST_C57_DISPOSABLE_PG_DSN")
    if not dsn:
        pytest.skip("A disposable PostgreSQL control-plane schema is required")
    # A restart leaves one live claim on purpose. No later worker may inherit it.
    with isolated_postgres_schema_dsn(dsn, schema_prefix="control_http") as (
        schema,
        scoped_dsn,
    ):
        monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
        monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
        monkeypatch.setenv("POLISYOS_CONTROL_STATE_STORE_BACKEND", "postgres")
        monkeypatch.setenv("POLISYOS_CONTROL_POSTGRES_DSN", scoped_dsn)
        monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
        monkeypatch.setenv("POLISYOS_LLM_GATEWAY_BASE_URL", "http://127.0.0.1:1/v1")
        monkeypatch.setenv("POLISYOS_LLM_GATEWAY_API_KEY", "local-simulated-only")
        env = build_runtime_api_env_with_fixture_catalog(
            tmp_path,
            include_test_client=True,
            app_kwargs={"repo_root": Path(pytestconfig.rootpath).resolve(strict=True)},
            monkeypatch=monkeypatch,
        )
        try:
            service = env["app"].state._control_service
            assert service._control_store.backend == "postgres"
            assert service._worker is None
            env["control_schema"] = schema
            yield env
        finally:
            close_runtime_api_env(env)


class _NoOpRetrievalService:
    def list_promotion_candidates(self):
        return []


def _build_control_service(
    tmp_path,
    *,
    artifact_store: ArtifactStore | None = None,
    cycle_substrate_context_admission_owner=None,
    candidate_simulation_profiles=(),
    candidate_simulation_model_declarations=(),
    catalog_run_profile: str | None = None,
    repo_root: Path | None = None,
    evaluation_safety_authorities_source: EvaluationSafetyAuthoritiesSource | None = None,
) -> ControlPlaneService:
    store = artifact_store if artifact_store is not None else FileSystemCAS(tmp_path / ".polisyos")
    admission_owner = cycle_substrate_context_admission_owner
    if candidate_simulation_profiles or candidate_simulation_model_declarations:
        from polisyos.runtime.quality.cycle_substrate import (
            ConfiguredCandidateSimulationContextAdmissionOwner,
        )

        if admission_owner is not None:
            raise ValueError("candidate_simulation_context_owner_duplicate")
        admission_owner = ConfiguredCandidateSimulationContextAdmissionOwner(
            profiles=candidate_simulation_profiles,
            model_declarations=candidate_simulation_model_declarations,
            store=store,
        )
    resolver = RuntimeExecutionPolicyResolver(
        default_profile="dev",
        worker_backend="external",
        state_store_backend="sqlite",
        sqlite_path=".polisyos/control.sqlite3",
        postgres_dsn=None,
    )
    return ControlPlaneService(
        cas_root=tmp_path / ".polisyos",
        core_runs_root=tmp_path / ".polisyos" / "runs",
        repo_root=repo_root,
        artifact_store=store,
        retrieval_service=_NoOpRetrievalService(),
        policy_resolver=resolver,
        registry_providers=_build_registry_providers(catalog_run_profile=catalog_run_profile),
        cycle_substrate_context_admission_owner=admission_owner,
        evaluation_safety_authorities_source=evaluation_safety_authorities_source,
    )


def _build_registry_providers(
    *,
    catalog_run_profile: str | None = None,
) -> ControlRegistryProviders:
    source_profile = SimpleNamespace(
        profile_id="fixture_profile",
        display_name="Fixture Profile",
        description="fixture source profile",
        connector_family="fixture.family",
        base_url="https://example.test/api",
        auth_policy="none",
        tags=("fixture",),
        source_organization="Fixture Org",
        estimated_datasets=1,
    )
    binding_profile = SimpleNamespace(
        profile_id="fixture_binding",
        display_name="Fixture Binding",
        description="fixture binding profile",
        schema_family="time_series",
        strategy="strict",
        rules=[{"name": "metric"}],
        expected_columns=["metric"],
        tags=("fixture",),
    )
    model_profile = SimpleNamespace(
        profile_id="fixture_model",
        display_name="Fixture Model",
        description="fixture llm profile",
        provider="openai",
        model_id="gpt-5-mini",
        base_url="https://api.example.test/v1",
        tags=("fixture",),
        capabilities=["chat"],
        input_cost_per_mtoken_usd=0.1,
        output_cost_per_mtoken_usd=0.2,
        enabled=True,
    )
    connector_entry = SimpleNamespace(
        metadata=SimpleNamespace(
            fully_qualified_id="fixture.family.connector",
            namespace="fixture.family",
            version="1.0.0",
            observed_latency_ms=12,
        ),
        known_datasets={"fixture.dataset"},
        loaded=True,
        last_health_check=datetime.now(UTC),
        short_id="fixture.family.connector",
    )

    return ControlRegistryProviders(
        connectors=SimpleNamespace(query_entries=lambda *args, **kwargs: [connector_entry]),
        source_profiles=SimpleNamespace(
            get=lambda profile_id: source_profile if profile_id == "fixture_profile" else None,
            list_all=lambda: [source_profile],
            list_by_family=lambda connector_family: (
                [source_profile] if connector_family == "fixture.family" else []
            ),
        ),
        binding_profiles=SimpleNamespace(
            get=lambda profile_id: binding_profile if profile_id == "fixture_binding" else None,
            list_all=lambda: [binding_profile],
        ),
        model_profiles=SimpleNamespace(list_all=lambda: [model_profile]),
        catalog_run_profile=catalog_run_profile,
    )


class _DeterministicSpanSupportClient:
    def __init__(self, *, decision: str = "entails", confidence: float = 0.93) -> None:
        self.decision = decision
        self.confidence = confidence
        self.calls: list[dict[str, Any]] = []

    async def generate(
        self,
        *,
        messages: list[dict[str, object]],
        tools: list[dict[str, object]],
        temperature: float | None = None,
        seed: int | None = None,
    ) -> Any:
        self.calls.append(
            {
                "messages": messages,
                "tools": tools,
                "temperature": temperature,
                "seed": seed,
            }
        )
        return SimpleNamespace(
            content="",
            model="deterministic-span-support",
            provider="test-gateway",
            request_id="span-support-request",
            tool_calls=[
                SimpleNamespace(
                    id="call-span-support",
                    name="layer3_gy_record_span_support_judgment",
                    arguments={
                        "decision": self.decision,
                        "confidence": self.confidence,
                        "rationale": "deterministic test judgment",
                    },
                )
            ],
        )


def _artifact_ref(kind: str, digit: str) -> PDCArtifactRef:
    digest = "sha256:" + digit * 64
    return PDCArtifactRef(
        artifact_id=digest,
        artifact_type=kind,
        content_hash=digest,
        schema_ref=f"{kind}.v1",
        uri=f"cas://sha256/{digest.removeprefix('sha256:')}",
        version="1.0",
    )


def _field_pilot_intake() -> EvaluationAttemptIntake:
    requested_at = datetime.now(UTC)
    return EvaluationAttemptIntake(
        attempt_id="attempt-r5-durable-intent",
        evaluator_owner_id=ComponentId("polisyos.runtime.quality.foundry_value_port@1.0.0"),
        design_problem_ref="sha256:" + "1" * 64,
        candidate_ref=_artifact_ref("test.candidate", "2"),
        world_model_record_ref=_artifact_ref("test.world_model_record", "3"),
        requested_mode_token="field_pilot",  # noqa: S106
        mode_resolution=resolve_evaluation_mode("field_pilot"),
        domain_hint=None,
        domain_pack_ref=None,
        target_population_scope_ref=_artifact_ref("test.population", "4"),
        evaluation_input_refs=(),
        evaluation_input_provenance=(),
        evidence_refs=(),
        requested_at=requested_at,
        intended_start_at=requested_at,
        requested_rule_version=None,
        external_executor_identity_ref=None,
    )


def _valid_intake_for_mode(mode: str) -> EvaluationAttemptIntake:
    original = _field_pilot_intake()
    return original.model_copy(
        update={
            "requested_mode_token": mode,
            "mode_resolution": resolve_evaluation_mode(mode),
        }
    )


class LocalJWKSStub:
    """Serve one RSA public key through a real JWKS retrieval path."""

    def __init__(
        self,
        private_key: Any,
        *,
        key_id: str = "identity-2026-07",
        on_request: Callable[[], None] | None = None,
    ) -> None:
        public_jwk = RSAAlgorithm.to_jwk(
            private_key.public_key(),
            as_dict=True,
        )
        public_jwk.update({"alg": "RS256", "kid": key_id, "use": "sig"})
        self._payload = {"keys": [public_jwk]}
        self._on_request = on_request
        self._server: ThreadingHTTPServer | None = None
        self._thread: Thread | None = None

    def start(self) -> str:
        """Start the loopback JWKS endpoint and return its document URI."""
        payload = self._payload
        on_request = self._on_request

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - stdlib handler contract
                if self.path != "/.well-known/jwks.json":
                    self.send_error(404)
                    return
                if on_request is not None:
                    on_request()
                response = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        thread = Thread(
            target=server.serve_forever,
            name="ds20-local-jwks",
            daemon=True,
        )
        thread.start()
        self._server = server
        self._thread = thread
        host, port = cast("tuple[str, int]", server.server_address)
        return f"http://{host}:{port}/.well-known/jwks.json"

    def close(self) -> None:
        """Stop the endpoint and release its listening socket."""
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)


def deployment_security_config_mapping(tmp_path: Path) -> dict[str, object]:
    registry_path = tmp_path / "cells.json"
    registry_path.write_text(
        """{
  "cells": [{
    "cell_id": "018f47a0-0000-7000-8000-000000000001",
    "tier": "shared",
    "region": "eu-central-1",
    "max_tenants": 10
  }],
  "tenants": [{
    "tenant_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
    "name": "Tenant A",
    "tier": "shared",
    "region": "eu-central-1",
    "cell_id": "018f47a0-0000-7000-8000-000000000001"
  }]
}
""",
        encoding="utf-8",
    )
    return {
        "identity_verifier": {
            "issuer": "https://idp.example",
            "audience": "polisyos-runtime",
            "algorithms": ["RS256"],
            "jwks_uri": "https://idp.example/.well-known/jwks.json",
            "allowed_key_ids": ["identity-2026-07"],
            "revoked_key_ids": [],
            "jwks_cache_ttl_seconds": 300,
            "provenance": {
                "source": "deployment_environment",
                "reference": "POLISYOS_RUNTIME_IDENTITY_VERIFIER",
            },
        },
        "step_up_verifier": {
            "issuer": "https://step-up.example",
            "audience": "polisyos-runtime-step-up",
            "algorithms": ["RS256"],
            "jwks_uri": "https://step-up.example/.well-known/jwks.json",
            "allowed_key_ids": ["step-up-2026-07"],
            "revoked_key_ids": [],
            "maximum_age_seconds": 300,
            "clock_skew_seconds": 30,
            "provenance": {
                "source": "deployment_environment",
                "reference": "POLISYOS_RUNTIME_STEP_UP_VERIFIER",
            },
        },
        "cell_registry_path": str(registry_path),
        "opa": {
            "url": "http://opa.example:8181",
            "policy_path": "polisyos/authz/decision",
            "timeout_seconds": 2.0,
        },
        "service_principals": [
            {
                "issuer": "https://idp.example",
                "audience": "polisyos-runtime",
                "subject": "runtime-canary",
                "tenant_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
                "cell_id": "018f47a0-0000-7000-8000-000000000001",
                "permissions": ["runs.launch", "runs.view"],
            }
        ],
    }


def _publish_runtime_http_aliases() -> None:
    """Share the completed fixture owner across pytest's supported import roots."""
    packages = [sys.modules["_helpers"]]
    try:
        packages.append(import_module("tests._helpers"))
    except ModuleNotFoundError as error:
        if error.name not in {"tests", "tests._helpers"}:
            raise

    owner = sys.modules.setdefault("polisyos_tests_runtime_http_conftest", sys.modules[__name__])
    package_file = Path(__file__).resolve().with_name("__init__.py")
    for package in packages:
        origin = getattr(package, "__file__", None)
        if origin is not None and Path(origin).resolve() == package_file:
            sys.modules[f"{package.__name__}.runtime_http"] = owner
            package.runtime_http = owner


# Publish only after all fixtures and their shared resource registry are defined.
_publish_runtime_http_aliases()
