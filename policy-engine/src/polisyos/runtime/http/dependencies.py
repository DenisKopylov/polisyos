"""Provide FastAPI dependencies and tenant guards for the Runtime API boundary."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

from polisyos.core.artifacts import (
    ExactManifestViewAccessReader,
    matches_runtime_protocol,
)
from polisyos.core.artifacts.backends.config import (
    ArtifactStoreConfig,
    build_artifact_store,
    build_async_artifact_store,
    with_ambient_ownership_enforcement_if_supported,
)
from polisyos.core.artifacts.ids import ArtifactID
from polisyos.core.contracts.runtime import ApiMeta, SourceKind
from polisyos.core.security import AccessScope
from polisyos.runtime.quality.epoch_validity_cascade import (
    NoEpochTransitionSigningAuthority,
)
from polisyos.runtime.quality.semantic_epoch import SemanticEpochService

from .errors import forbidden, not_found, service_unavailable, unauthorized
from .resilience import build_guarded_signature_verifier, guard_runtime_cas
from .services.artifact_inspector import ArtifactInspectorService
from .services.attractors import AttractorAnalysisService
from .services.bureaucratic_rendering import BureaucraticRenderingService
from .services.compare import CompareService
from .services.debug import DebugService
from .services.fabric import FabricIntegrationService
from .services.feedback import FeedbackService
from .services.lineage import LineageService
from .services.mobility import MobilityService
from .services.run_index import IndexedRunRecord, RunIndexService
from .services.scenarios import ScenarioService
from .services.temporal import TemporalService
from .services.timeline import TimelineService

# Runtime HTTP modules consume the verified scope through this local boundary so
# they do not proliferate imports of Core's internal identity implementation.
RuntimeAccessScope = AccessScope
_LOGGER = logging.getLogger(__name__)

if TYPE_CHECKING:
    from fastapi import Request
    from starlette.requests import HTTPConnection

    from polisyos.core.artifacts import InventoryResourceProfile
    from polisyos.core.artifacts.protocol import (
        ArtifactStore,
        AsyncArtifactStore,
        SignatureVerifyingArtifactStore,
    )
    from polisyos.core.observability import MetricsRegistry, PolicyOSTracer
    from polisyos.runtime.http.services.acquisition_action_service import (
        AcquisitionActionService,
    )
    from polisyos.runtime.http.services.human_decisions import HumanDecisionService
    from polisyos.scientist.orchestration.engine import BudgetMiddleware
else:
    try:  # pragma: no cover - optional runtime dependency
        from fastapi import Request
        from starlette.requests import HTTPConnection
    except ModuleNotFoundError:  # pragma: no cover
        Request = Any
        HTTPConnection = Any


@dataclass(frozen=True)
class RuntimeApiContext:
    """Bundle stateful services and policy knobs shared by runtime route handlers."""

    cas_root: Path
    core_runs_root: Path
    store: ArtifactStore
    async_store: AsyncArtifactStore
    run_index: RunIndexService
    timeline: TimelineService
    debug: DebugService
    feedback: FeedbackService
    fabric: FabricIntegrationService
    lineage: LineageService
    compare: CompareService
    temporal: TemporalService
    scenarios: ScenarioService
    artifacts: ArtifactInspectorService
    analysis: AttractorAnalysisService
    bureaucratic_rendering: BureaucraticRenderingService
    mobility: MobilityService
    max_preview_bytes: int
    lineage_max_depth: int
    lineage_max_nodes: int
    allow_unscoped_artifacts: bool = False
    allow_candidate_predictive_diagnostic_surface: bool = False
    allow_candidate_run_predictive_calibration_surface: bool = True
    signature_verifier: SignatureVerifyingArtifactStore | None = None


def build_runtime_api_context(
    *,
    cas_root: Path,
    core_runs_root: Path,
    max_preview_bytes: int = 64 * 1024,
    lineage_max_depth: int = 64,
    lineage_max_nodes: int = 2000,
    allow_unscoped_artifacts: bool = False,
    allow_candidate_run_predictive_calibration_surface: bool = True,
    artifact_redaction_hooks: dict[str, Any] | None = None,
    metrics: MetricsRegistry | None = None,
    tracer: PolicyOSTracer | None = None,
    producer_settlement_store: BudgetMiddleware | None = None,
    inventory_resource_profile: InventoryResourceProfile | None = None,
    inventory_scratch_directory: Path | None = None,
    inventory_scratch_max_bytes: int | None = None,
) -> RuntimeApiContext:
    """Create the service graph used by read-only runtime routes and artifact inspection."""
    store_config = ArtifactStoreConfig.from_env().model_copy(update={"root": str(cas_root)})
    base_store = build_artifact_store(store_config, metrics=metrics, tracer=tracer)
    ambient_store = with_ambient_ownership_enforcement_if_supported(base_store)
    store = cast(
        "ArtifactStore",
        guard_runtime_cas(ambient_store),
    )
    signature_verifier = build_guarded_signature_verifier(
        backend=store_config.backend, guarded_store=store
    )
    index_backend = ambient_store if inventory_resource_profile is not None else base_store
    index_store = cast("ArtifactStore", guard_runtime_cas(index_backend))
    async_store = build_async_artifact_store(
        store_config,
        metrics=metrics,
        tracer=tracer,
        sync_store=ambient_store,
    )
    timeline = TimelineService(metrics=metrics)
    cursor_path = os.getenv("POLISYOS_RUN_CURSOR_DATABASE")
    if cursor_path is not None and not Path(cursor_path).is_absolute():
        raise ValueError("run_cursor_database_requires_absolute_path")
    run_index = RunIndexService(
        store=index_store,
        cursor_database=Path(cursor_path) if cursor_path is not None else None,
        core_runs_root=core_runs_root,
        metrics=metrics,
        epoch_index_resource_profile=inventory_resource_profile,
        epoch_index_scratch_directory=inventory_scratch_directory,
        epoch_index_scratch_max_bytes=inventory_scratch_max_bytes,
    )
    lineage = LineageService(
        store=store,
        run_index=run_index,
        default_max_depth=lineage_max_depth,
        default_max_nodes=lineage_max_nodes,
    )
    debug = DebugService(
        store=store,
        timeline_service=timeline,
        producer_settlement_store=producer_settlement_store,
    )
    feedback = FeedbackService(store=store, run_index=run_index)
    fabric = FabricIntegrationService(lineage_service=lineage)
    temporal = TemporalService(
        timeline_service=timeline,
        artifact_store=store,
        semantic_epoch_service=SemanticEpochService.for_unallocated_policy_query(
            artifact_store=store
        ),
        transition_signing_authority=NoEpochTransitionSigningAuthority(),
    )
    compare = CompareService(lineage_service=lineage, temporal_service=temporal)
    scenarios = ScenarioService(
        lineage_service=lineage,
        temporal_service=temporal,
        store=store,
        require_durable_heads=True,
    )
    artifacts = ArtifactInspectorService(
        store=store,
        lineage_service=lineage,
        default_max_preview_bytes=max_preview_bytes,
        redaction_hooks=artifact_redaction_hooks,
    )
    analysis = AttractorAnalysisService(store=store)
    bureaucratic_rendering = BureaucraticRenderingService(store=store)
    mobility = MobilityService(store=store)
    return RuntimeApiContext(
        cas_root=cas_root,
        core_runs_root=core_runs_root,
        store=store,
        async_store=async_store,
        run_index=run_index,
        timeline=timeline,
        debug=debug,
        feedback=feedback,
        fabric=fabric,
        lineage=lineage,
        compare=compare,
        temporal=temporal,
        scenarios=scenarios,
        artifacts=artifacts,
        analysis=analysis,
        bureaucratic_rendering=bureaucratic_rendering,
        mobility=mobility,
        max_preview_bytes=max_preview_bytes,
        lineage_max_depth=lineage_max_depth,
        lineage_max_nodes=lineage_max_nodes,
        allow_unscoped_artifacts=allow_unscoped_artifacts,
        allow_candidate_run_predictive_calibration_surface=(
            allow_candidate_run_predictive_calibration_surface
        ),
        signature_verifier=signature_verifier,
    )


def get_runtime_api_context(request: Request) -> RuntimeApiContext:  # pragma: no cover
    """Return the application-scoped runtime context created during API bootstrap."""
    from .container import resolve_runtime_api_context

    context = resolve_runtime_api_context(request)
    if context is None:
        raise RuntimeError("RuntimeApiContext was not initialized during application startup")
    return context


def get_human_decision_service(request: Request) -> HumanDecisionService:
    """Return the exact deployment-composed DS9 service or a typed refusal."""
    from .container import resolve_human_decision_service

    service = resolve_human_decision_service(request)
    if service is None:
        raise service_unavailable(
            "Human-decision service is unavailable",
            code="human_decision_service_unavailable",
        )
    return service


def get_optional_human_decision_service(
    request: Request,
) -> HumanDecisionService | None:
    """Return the composed service when startup installed it, else typed absence."""
    from .container import resolve_human_decision_service

    return resolve_human_decision_service(request)


def get_acquisition_action_service(request: Request) -> AcquisitionActionService:
    """Return the container-composed acquisition action service or a typed refusal."""

    from .container import resolve_acquisition_action_service

    if request.method not in {"GET", "HEAD"}:
        from .deployment_security import require_factory_produced_deployment_security

        installed = getattr(request.app.state, "runtime_deployment_security", None)
        if installed is not None:
            deployment = require_factory_produced_deployment_security(installed)
            if deployment.acquisition_authority.config.history_decision_verifier is not None:
                raise forbidden(
                    "Acquisition history readers cannot submit actions",
                    code="acquisition_history_reader_read_only",
                )

    service = resolve_acquisition_action_service(request)
    if service is None:
        raise service_unavailable(
            "Acquisition action service is unavailable",
            code="acquisition_action_service_unavailable",
        )
    return service


def ensure_request_id(request: Request) -> str:  # pragma: no cover
    """Resolve `X-Request-ID` or generate a correlation ID and cache it on `request.state`."""
    request_id = getattr(request.state, "request_id", None)
    if isinstance(request_id, str) and request_id:
        return request_id
    header_id = request.headers.get("X-Request-ID")
    if isinstance(header_id, str) and header_id:
        request.state.request_id = header_id
        return header_id
    generated = uuid.uuid4().hex
    request.state.request_id = generated
    return generated


def build_meta(
    request: Request,
    *,
    source_kinds: list[SourceKind] | None = None,
) -> ApiMeta:  # pragma: no cover
    """Build the common response envelope metadata for one request."""
    request_id = ensure_request_id(request)
    dedup = sorted(set(source_kinds or []))
    return ApiMeta(request_id=request_id, source_kinds=dedup)


def set_authz_resource(
    request: Request,
    *,
    tenant_id: str | None,
    kind: str,
    artifact_id: str | None = None,
) -> None:  # pragma: no cover
    """Attach legacy resource metadata without replacing a frozen pre-OPA binding."""
    if getattr(request.state, "authz_resource_frozen", False):
        return
    request.state.authz_resource = {
        "tenant_id": tenant_id or "",
        "kind": kind,
        "artifact_id": artifact_id or "",
    }


def record_data_access_audit(
    request: Request,
    *,
    resource_id: str | None = None,
    resource_kind: str | None = None,
    tenant_id: str | None = None,
    outcome: str = "success",
    metadata: dict[str, Any] | None = None,
) -> None:
    """Append a read-path audit entry and emit matching telemetry if configured."""
    from .container import resolve_runtime_access_audit, resolve_runtime_metrics

    authz_resource = getattr(request.state, "authz_resource", None)
    resolved_resource_kind = resource_kind or (
        str(authz_resource.get("kind", "runtime.unknown"))
        if isinstance(authz_resource, Mapping)
        else "runtime.unknown"
    )
    resolved_resource_id = resource_id
    if not resolved_resource_id and isinstance(authz_resource, Mapping):
        candidate = authz_resource.get("artifact_id")
        if isinstance(candidate, str) and candidate:
            resolved_resource_id = candidate

    scope = get_access_scope(request)
    resolved_tenant = tenant_id or (
        scope.tenant_id if scope is not None else getattr(request.state, "tenant_id", None)
    )
    claims = getattr(request.state, "user_claims", None)
    effective_scope = getattr(request.state, "authz_effective_scope", None)
    actor = (
        getattr(effective_scope, "user_sub", None)
        or getattr(effective_scope, "spiffe_id", None)
        or getattr(claims, "sub", None)
        or getattr(request.state, "authenticated_tenant_id", None)
        or "anonymous"
    )
    entry = {
        "timestamp": time.time(),
        "request_id": ensure_request_id(request),
        "tenant_id": resolved_tenant or "",
        "actor": actor,
        "method": request.method.upper(),
        "endpoint": str(getattr(request.url, "path", "")),
        "operation": f"READ {resolved_resource_kind}",
        "resource_kind": resolved_resource_kind,
        "resource_id": resolved_resource_id or "",
        "outcome": outcome,
        "metadata": metadata or {},
    }
    audit_trail = resolve_runtime_access_audit(request)
    append = getattr(audit_trail, "append", None)
    if callable(append):
        append(entry)

    metrics = resolve_runtime_metrics(request)
    record_access_metric = getattr(metrics, "record_runtime_data_access", None)
    if callable(record_access_metric):
        record_access_metric(
            resource_kind=resolved_resource_kind,
            endpoint=entry["endpoint"],
            outcome=outcome,
            tenant_scoped=bool(resolved_tenant),
        )
    record_audit_metric = getattr(metrics, "record_audit_entry", None)
    if callable(record_audit_metric):
        record_audit_metric(chain_id="runtime.data_access", event_type="read")


def continuation_recipient_fingerprint(scope: AccessScope) -> str:
    """Bind continuations to the principal, roles and delegation across token refreshes."""
    identity = scope.to_dict()
    identity.pop("jwt_jti", None)
    data = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(data).hexdigest()


def get_access_scope(request: HTTPConnection) -> AccessScope | None:  # pragma: no cover
    """Return the resolved request scope from JWT/SPIFFE middleware, if present."""
    scope = getattr(request.state, "access_scope", None)
    return scope if isinstance(scope, AccessScope) else None


def require_access_scope(request: HTTPConnection) -> AccessScope:  # pragma: no cover
    """Return the resolved request scope or fail closed."""
    scope = get_access_scope(request)
    if scope is None:
        raise unauthorized(
            "Authenticated access scope is required for this endpoint",
            code="missing_access_scope",
        )
    return scope


def require_access_cell_id(
    request: Request, *, scope: AccessScope | None = None
) -> str:  # pragma: no cover
    """Return the server-routed or authenticated cell, failing closed if absent."""
    resolved_scope = scope or require_access_scope(request)
    routed_cell_id = getattr(request.state, "cell_id", None)
    if isinstance(routed_cell_id, str) and routed_cell_id.strip():
        if resolved_scope.cell_id and resolved_scope.cell_id != routed_cell_id:
            raise forbidden(
                "Authenticated access scope does not match the routed cell",
                code="cell_binding_mismatch",
            )
        return routed_cell_id
    if isinstance(resolved_scope.cell_id, str) and resolved_scope.cell_id.strip():
        return resolved_scope.cell_id
    raise forbidden(
        "A trusted cell selection is required for this endpoint",
        code="missing_cell_scope",
    )


def _record_tenant_ownership_denial(
    request: Request,
    *,
    scope: AccessScope,
    resource_id: str,
    resource_kind: str,
    denial_reason: str,
    target_tenant_id: str | None = None,
    target_tenant_ids: frozenset[str] | None = None,
) -> None:
    """Append a caller-scoped denial to the existing data-access trail.

    The indexed owner identity is intentionally not copied into the event. The
    authenticated request scope owns the tenant and actor fields, while the
    requested run or artifact id identifies only the attempted resource. A
    verified cross-tenant mismatch also feeds the existing boundary-violation
    metric; missing owner scope does not imply a mismatch.
    """
    try:
        record_data_access_audit(
            request,
            resource_id=resource_id,
            resource_kind=resource_kind,
            tenant_id=scope.tenant_id,
            outcome="deny",
            metadata={"denial_reason": denial_reason},
        )
    except Exception:
        # The original ownership refusal remains authoritative if the audit
        # append fails; an audit outage must never release the protected data.
        _LOGGER.exception("Runtime tenant ownership denial audit append failed")

    targets = target_tenant_ids or (
        frozenset({target_tenant_id}) if target_tenant_id is not None else frozenset()
    )
    targets = targets - {scope.tenant_id}
    if not targets:
        return
    try:
        from .container import resolve_runtime_metrics

        metrics = resolve_runtime_metrics(request)
        record_violation = getattr(metrics, "record_tenant_boundary_violation", None)
        if callable(record_violation):
            for target_tenant in sorted(targets):
                record_violation(
                    source_tenant=scope.tenant_id,
                    target_tenant=target_tenant,
                    resource_type=resource_kind.removeprefix("runtime."),
                )
    except Exception:
        # Telemetry failure cannot change or weaken the ownership refusal.
        _LOGGER.exception("Runtime tenant boundary violation metric failed")


def enforce_run_tenant_access(
    request: Request,
    *,
    ctx: RuntimeApiContext,
    run: IndexedRunRecord,
) -> None:  # pragma: no cover
    """Deny run access unless its tenant and cell match trusted request scope."""
    scope = require_access_scope(request)

    # Core runs include tenant metadata and must match access scope.
    if not run.details.tenant_id:
        _record_tenant_ownership_denial(
            request,
            scope=scope,
            resource_id=run.run_id,
            resource_kind="runtime.run",
            denial_reason="run_tenant_unscoped",
        )
        raise forbidden(
            "Tenant metadata is missing for run; access denied by policy",
            code="run_tenant_unscoped",
        )
    if scope.tenant_id != run.details.tenant_id:
        _record_tenant_ownership_denial(
            request,
            scope=scope,
            resource_id=run.run_id,
            resource_kind="runtime.run",
            denial_reason="run_tenant_mismatch",
            target_tenant_id=run.details.tenant_id,
        )
        raise forbidden(
            "Run belongs to a different tenant",
            code="run_tenant_mismatch",
        )

    routed_cell_id = require_access_cell_id(request, scope=scope)
    if not run.details.cell_id:
        _record_tenant_ownership_denial(
            request,
            scope=scope,
            resource_id=run.run_id,
            resource_kind="runtime.run",
            denial_reason="run_cell_unscoped",
        )
        raise forbidden(
            "Cell metadata is missing for run; access denied by policy",
            code="run_cell_unscoped",
        )
    if routed_cell_id != run.details.cell_id:
        _record_tenant_ownership_denial(
            request,
            scope=scope,
            resource_id=run.run_id,
            resource_kind="runtime.run",
            denial_reason="run_cell_mismatch",
        )
        raise forbidden(
            "Run belongs to a different cell",
            code="run_cell_mismatch",
        )


def enforce_artifact_tenant_access(
    request: Request,
    *,
    ctx: RuntimeApiContext,
    artifact_id: ArtifactID,
    selected_manifest_profile_sha256: str | None = None,
    profile_source: Literal["request", "lineage"] = "request",
) -> str | None:  # pragma: no cover
    """Deny cross-tenant artifact access unless unscoped CAS objects are explicitly allowed."""
    scope = require_access_scope(request)
    selected_profile = selected_manifest_profile_sha256
    require_indexed_ref = profile_source == "lineage"
    if selected_profile is not None:
        try:
            if _has_scoped_artifact_view(
                ctx,
                artifact_id,
                tenant_id=scope.tenant_id,
                cell_id=scope.cell_id,
                manifest_profile_sha256=selected_profile,
                require_indexed_ref=require_indexed_ref,
            ):
                return scope.tenant_id
            tenant_ids = ctx.run_index.get_artifact_tenants(str(artifact_id))
        except Exception as exc:
            raise service_unavailable(
                "Artifact ownership resolver failed",
                code="artifact_ownership_resolver_failed",
            ) from exc
        if tenant_ids and scope.tenant_id not in tenant_ids:
            _record_tenant_ownership_denial(
                request,
                scope=scope,
                resource_id=str(artifact_id),
                resource_kind="runtime.artifact",
                denial_reason="artifact_tenant_mismatch",
                target_tenant_ids=tenant_ids,
            )
            raise forbidden(
                "Artifact belongs to a different tenant",
                code="artifact_tenant_mismatch",
            )
        _record_tenant_ownership_denial(
            request,
            scope=scope,
            resource_id=str(artifact_id),
            resource_kind="runtime.artifact",
            denial_reason="artifact_profile_unavailable",
        )
        raise not_found(
            "Selected artifact manifest profile is unavailable",
            code="artifact_manifest_profile_not_found",
        )
    tenant_ids = ctx.run_index.get_artifact_tenants(str(artifact_id))
    if not tenant_ids:
        if ctx.allow_unscoped_artifacts and not require_indexed_ref:
            return None
        _record_tenant_ownership_denial(
            request,
            scope=scope,
            resource_id=str(artifact_id),
            resource_kind="runtime.artifact",
            denial_reason="artifact_tenant_unscoped",
        )
        raise forbidden(
            "Artifact is not linked to a tenant-scoped run",
            code="artifact_tenant_unscoped",
        )
    if scope.tenant_id not in tenant_ids:
        _record_tenant_ownership_denial(
            request,
            scope=scope,
            resource_id=str(artifact_id),
            resource_kind="runtime.artifact",
            denial_reason="artifact_tenant_mismatch",
            target_tenant_ids=tenant_ids,
        )
        raise forbidden(
            "Artifact belongs to a different tenant",
            code="artifact_tenant_mismatch",
        )
    try:
        has_owned_view = _has_scoped_artifact_view(
            ctx,
            artifact_id,
            tenant_id=scope.tenant_id,
            cell_id=scope.cell_id,
            require_indexed_ref=require_indexed_ref,
        )
    except Exception as exc:
        raise service_unavailable(
            "Artifact ownership resolver failed",
            code="artifact_ownership_resolver_failed",
        ) from exc
    if not has_owned_view:
        _record_tenant_ownership_denial(
            request,
            scope=scope,
            resource_id=str(artifact_id),
            resource_kind="runtime.artifact",
            denial_reason="artifact_profile_unavailable",
        )
        raise not_found(
            "The default artifact manifest view is unavailable",
            code="artifact_manifest_profile_not_found",
        )
    return scope.tenant_id


def _has_scoped_artifact_view(
    ctx: RuntimeApiContext,
    artifact_id: ArtifactID,
    *,
    tenant_id: str,
    cell_id: str | None,
    manifest_profile_sha256: str | None = None,
    require_indexed_ref: bool = False,
) -> bool:
    """Check one metadata-only view grant in an exact CAS and optional run-index scope."""
    if not tenant_id or not cell_id:
        return False
    indexed_refs = None
    if require_indexed_ref:
        indexed_refs = ctx.run_index.get_owned_artifact_refs(
            artifact_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        if not any(ref.manifest_profile_sha256 == manifest_profile_sha256 for ref in indexed_refs):
            return False
    if matches_runtime_protocol(ctx.store, ExactManifestViewAccessReader):
        return ctx.store.can_read_manifest_view(
            artifact_id,
            manifest_profile_sha256,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
    if indexed_refs is None:
        indexed_refs = ctx.run_index.get_owned_artifact_refs(
            artifact_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
    return any(ref.manifest_profile_sha256 == manifest_profile_sha256 for ref in indexed_refs)


def parse_artifact_ids(values: list[str]) -> list[ArtifactID]:
    """Parse URL/query artifact references into validated `ArtifactID` objects."""
    return [ArtifactID(value) for value in values]
