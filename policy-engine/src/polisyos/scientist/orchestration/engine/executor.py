"""Public engine executor module API."""

from __future__ import annotations

import json
import logging
import time
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from polisyos.common.logger import get_logger
from polisyos.core.artifacts import (
    ArtifactWriteOptions,
    FileSystemCAS,
    artifact_ref_for_manifest,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
    read_core_manifest_profile,
)
from polisyos.core.artifacts.manifest import (
    ArtifactRef,
    InputRef,
    ProducerInfo,
    SchemaInfo,
    artifact_ref_identity_key,
)
from polisyos.core.artifacts.store import PutOptions
from polisyos.core.canon import CanonSpec, CanonViolation, to_canonical_bytes
from polisyos.core.contracts import (
    MEMORY_INFLUENCE_RECORD_KIND,
    MemoryInfluenceRecord,
    assert_memory_influence_not_claim_evidence,
)
from polisyos.core.contracts.skip_blockers import (
    SkippedNodeBlocker,
    build_skip_blocker_record,
    classify_optional_analytic_node,
)
from polisyos.data_forge.read_api.academic import retained_skg_source_binding
from polisyos.scientist.methods.research_dag.persistence import persist_research_dag
from polisyos.scientist.methods.research_dag.projections import (
    SELECTED_RESEARCH_DAG_WORKFLOWS,
    is_research_dag_enabled,
    project_workflow_execution_to_research_dag,
)
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_CLAIMS_REF,
    ARTIFACT_RESEARCH_DAG_REF,
)
from polisyos.scientist.orchestration.engine.checkpoint import compute_workflow_fingerprint
from polisyos.scientist.orchestration.engine.component_identity import (
    capture_engine_component_identity,
)
from polisyos.scientist.orchestration.engine.condition import (
    ConditionSyntaxError,
    evaluate_condition,
)
from polisyos.scientist.orchestration.engine.context import _EngineInvocationBinding
from polisyos.scientist.orchestration.engine.error_semantics import emit_degraded_path
from polisyos.scientist.orchestration.engine.errors import (
    CycleDetectedError,
    DuplicateAliasError,
    MissingDependencyError,
    NodeTimeoutError,
    RetryExhaustedError,
    WorkflowSpecError,
)
from polisyos.scientist.orchestration.engine.finalization import (
    FINAL_RESEARCH_DAG_STATE_PATH,
    FINAL_WORKFLOW_REPORT_STATE_PATH,
    FINALIZATION_KIND,
    FINALIZATION_SCHEMA_NAME,
    FINALIZATION_SCHEMA_VERSION,
    WorkflowStateFinalization,
)
from polisyos.scientist.orchestration.engine.idempotency import (
    NodeResultCache,
    compute_idempotency_key,
)
from polisyos.scientist.orchestration.engine.protocol import (
    CacheHitValidator,
    CacheInputPreparer,
    NodeError,
    NodeEvent,
    NodeOutcome,
    NodeStatus,
    decode_node_outcome,
)
from polisyos.scientist.orchestration.engine.retry import (
    RetryPolicy,
    _node_facing_context,
    _preserve_retry_spend,
    _require_node_outcome,
    execute_with_retry_sync,
)
from polisyos.scientist.orchestration.engine.skg_snapshot import (
    SNAPSHOT_INPUT_KEY,
    RetainedSKGSnapshotError,
    bind_retained_skg_workflow_input,
    prepare_retained_skg_read,
    retain_prepared_skg_read,
    retained_skg_snapshot_directory,
)
from polisyos.scientist.orchestration.engine.state_branching import (
    _completed_producer_state,
    _completed_producer_value,
    _validate_producer_state,
    branch_state,
    mutation_journal_for_state,
    snapshot_state,
)
from polisyos.scientist.orchestration.engine.state_merge import (
    StateReplayIncompatible,
    merge_parallel_outcomes,
)
from polisyos.scientist.orchestration.engine.telemetry import (
    add_span_events,
    set_span_attribute,
    start_node_span,
)
from polisyos.scientist.orchestration.engine.workflow_spec import ErrorPolicy
from polisyos.scientist.orchestration.memory.authority import (
    MemoryUseAdmission,
    _load_memory_authority_artifact,
    _memory_influence_artifact_schema,
    _persist_memory_authority_record,
    _revalidate_memory_authority_record,
    _verify_retained_memory_advisory_source,
    assert_memory_authority_for_serious_output,
    build_memory_use_authority_record,
    build_no_memory_abstention_record,
    prepare_verified_memory_advisory,
    verify_memory_advisory_source,
)
from polisyos.scientist.orchestration.memory.balanced import (
    BalancedMemoryApplicability,
    BalancedMemoryRecord,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from polisyos.core.artifacts import ArtifactTenantContextInfo
    from polisyos.data_forge.read_api.academic import PreparedSKGRead
    from polisyos.scientist.methods.search.lessons import LessonCard
    from polisyos.scientist.orchestration.engine.checkpoint import (
        CheckpointHook,
        CheckpointPublicationBudget,
    )
    from polisyos.scientist.orchestration.engine.context import ExecutionContext
    from polisyos.scientist.orchestration.engine.registry import NodeRegistry
    from polisyos.scientist.orchestration.engine.state import ExperimentState
    from polisyos.scientist.orchestration.engine.workflow_spec import NodeInvocation, WorkflowSpec
    from polisyos.scientist.orchestration.memory.authority import MemoryAuthorityRecord
    from polisyos.scientist.orchestration.memory.contracts import ReflexiveMemoryEvent

_CACHE_BYPASS_DISABLED = 1
_CACHE_BYPASS_KEY_ERROR = 2
_CACHE_BYPASS_STORE_ERROR = 3
_CACHE_BYPASS_REPLAY_INCOMPATIBLE = 4
_CACHE_BYPASS_PREPARED_READ = 5
_CACHE_BYPASS_CACHE_HIT_VALIDATION = 6
_CACHE_BYPASS_PREPARED_READ_TIMEOUT = 7
_PREPARED_READ_SELECTOR_EPOCH = "prepared-read-retained-source-v6"

_CACHE_DISABLED_NODE_IDS = frozenset(
    {
        "scientist.node_noop@1.0.0",
        "scientist.node_set_state@1.0.0",
        "scientist.node_emit_artifact@1.0.0",
        "scientist.node_enrich_knowledge@1.0.0",
        "scientist.node_enrich_knowledge@1.1.0",
        # A sub-workflow must reconcile its independently owned child run.
        "scientist.node_sub_workflow@1.0.0",
        # Selected binary sensitivity requires a current engine invocation and source views.
        "scientist.node_run_binary_risk_sensitivity@1.0.0",
    }
)


class WorkflowExecutionStatus(StrEnum):
    """Terminal statuses emitted by current workflow execution-result producers."""

    OK = "ok"
    FAIL = "fail"

    @classmethod
    def from_failures(cls, failed: bool) -> WorkflowExecutionStatus:
        """Derive the result status from the executor's failed-node signal."""
        return cls.FAIL if failed else cls.OK


_EXECUTOR_DEGRADED_ERRORS = (
    ArithmeticError,
    AssertionError,
    AttributeError,
    LookupError,
    OSError,
    RuntimeError,
    TypeError,
    ValidationError,
    ValueError,
)
_NODE_BIND_ERRORS = _EXECUTOR_DEGRADED_ERRORS
_NODE_EXECUTION_ERRORS = _EXECUTOR_DEGRADED_ERRORS
_SERIOUS_EXECUTION_PROFILES = frozenset({"research", "governed", "production"})
_MEMORY_AUTHORITY_RECORD_PARAM = "memory_authority_record"
_MEMORY_AUTHORITY_REF_PARAM = "memory_authority_record_ref"
_MEMORY_INFLUENCE_REF_PARAM = "memory_influence_record_ref"
_MEMORY_AUTHORITY_PHASE = "scientist.memory.authority"
_MEMORY_AUTHORITY_EVENT = "MEMORY_AUTHORITY_RECORDED"


@dataclass(frozen=True, slots=True)
class _MemoryAuthorityPublication:
    """Fresh runtime-owned memory records and their exact trace inputs."""

    record: MemoryAuthorityRecord
    authority_ref: ArtifactRef
    influence_ref: ArtifactRef | None = None
    input_refs: tuple[ArtifactRef, ...] = ()
    memory_admission: MemoryUseAdmission | None = None
    workflow_id: str | None = None


class _WorkflowResumeFrontierUnreconciledError(ValueError):
    """A prior run attempt has no verified frontier for full-DAG execution."""

    code = "workflow_execution_admission_frontier_not_reconciled"

    def __init__(
        self,
        *,
        run_id: str,
        run_dir: Path,
        attempt_id: str | None,
        basis_ref: ArtifactRef | None,
    ) -> None:
        super().__init__(self.code)
        self.run_id = run_id
        self.run_dir = run_dir
        self.trace_path = run_dir / "trace.jsonl"
        self.attempt_id = attempt_id
        self.basis_ref = basis_ref


class NodeRunRecord(BaseModel):
    """Node run record data model."""

    model_config = ConfigDict(extra="forbid")

    alias: str
    node_id: str
    status: NodeStatus
    duration_ms: int = Field(ge=0)
    artifacts: list[ArtifactRef] = Field(default_factory=list)
    error: NodeError | None = None
    skip_reason: str | None = None
    skip_blocker: SkippedNodeBlocker | None = None

    @model_validator(mode="after")
    def _validate_skip_blocker(self) -> NodeRunRecord:
        if self.status == "skip" and self.skip_blocker is None:
            raise ValueError("NodeRunRecord.skip_blocker must be set when status=skip")
        return self


def _selected_successful_node_output_refs(
    records: list[NodeRunRecord],
    selected_artifacts: Iterable[ArtifactRef],
    existing_outputs: Iterable[ArtifactRef] = (),
) -> list[ArtifactRef]:
    """Select only exact output refs retained by the final successful state.

    ``NodeOutcome.artifacts`` is a typed producer declaration. It does not by
    itself prove that a reference survived state merge or rollback. This helper
    reconciles the declaration against the actual selected state by complete
    artifact-view identity and removes outputs already registered by the run.
    Callers still resolve and verify each returned view before owner mapping.
    """
    selected_by_identity = {artifact_ref_identity_key(ref): ref for ref in selected_artifacts}
    registered_identities = {artifact_ref_identity_key(ref) for ref in existing_outputs}
    selected_outputs: list[ArtifactRef] = []
    for record in records:
        if record.status != "ok":
            continue
        for declared_ref in record.artifacts:
            identity = artifact_ref_identity_key(declared_ref)
            selected_ref = selected_by_identity.get(identity)
            if selected_ref is None or identity in registered_identities:
                continue
            selected_outputs.append(selected_ref)
            registered_identities.add(identity)
    return selected_outputs


class _WorkflowReportCanonicalizationError(ValueError):
    """Workflow report diagnostics cannot be represented by the strict CAS profile."""

    def __init__(self, *, node_alias: str, cause: CanonViolation) -> None:
        self.node_alias = node_alias
        self.cause = cause
        super().__init__(
            f"Workflow report error details for node {node_alias!r} are not canonical: {cause}"
        )


class _WorkflowReportStatusError(ValueError):
    """A report status is outside the current execution-result contract."""

    def __init__(self, *, status: Any) -> None:
        self.status = status
        super().__init__(
            f"Workflow report status {status!r} is not emitted by current execution producers"
        )


class WorkflowReport(BaseModel):
    """Record a workflow run's status and individual node outcomes.

    The executor persists this report as a ``scientist.workflow_report``
    artifact. New writes require a current execution status and node error
    details that satisfy the strict CAS profile. Historical reports retain
    their recorded status when read.
    """

    model_config = ConfigDict(extra="forbid")

    ARTIFACT_KIND: ClassVar[str] = "scientist.workflow_report"
    ARTIFACT_MEDIA_TYPE: ClassVar[str] = "application/json"
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = "polisyos.scientist.orchestration.engine.WorkflowReport"
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1.0"

    schema_version: str = Field("1.0", pattern=r"^\d+\.\d+$")
    workflow_id: str
    run_id: str
    error_policy: ErrorPolicy
    status: str
    nodes: list[NodeRunRecord] = Field(default_factory=list)

    def _validated_payload(self) -> dict[str, Any]:
        """Return a detached payload after strict CAS-profile admission of error details.

        NodeError remains permissive when reading historical workflow histories. New
        report writes validate current producer status and dynamic details here, at the
        persistence boundary, before asking the artifact store to persist them. The
        status field itself stays broad for historical read compatibility.
        """
        payload = self.model_dump()
        try:
            WorkflowExecutionStatus(payload["status"])
        except (TypeError, ValueError) as exc:
            raise _WorkflowReportStatusError(status=payload["status"]) from exc

        for record in payload["nodes"]:
            error = record["error"]
            if error is not None:
                try:
                    to_canonical_bytes(error["details"])
                except CanonViolation as exc:
                    raise _WorkflowReportCanonicalizationError(
                        node_alias=record["alias"],
                        cause=exc,
                    ) from exc
        return payload


@dataclass(frozen=True)
class WorkflowExecutionResult:
    """Workflow execution result data model."""

    state: ExperimentState
    report: WorkflowReport
    run_ref: ArtifactRef | None = None


class NodeBindError(RuntimeError):
    """Binding runtime parameters to a node failed."""

    def __init__(
        self,
        *,
        node_label: str,
        param_keys: tuple[str, ...],
        cause: BaseException,
    ) -> None:
        self.node_label = node_label
        self.param_keys = param_keys
        self.error_type = cause.__class__.__name__
        super().__init__(f"Node bind failed for {node_label}: {cause}")


def _node_level_to_logging(level: str) -> int:
    return {
        "debug": logging.DEBUG,
        "info": logging.INFO,
        "warn": logging.WARNING,
        "error": logging.ERROR,
    }.get(level, logging.INFO)


def _log_node_events(logger: logging.Logger, alias: str, events: Iterable[Any]) -> None:
    for event in events:
        level = _node_level_to_logging(getattr(event, "level", "info"))
        code = getattr(event, "code", None)
        message = getattr(event, "message", "")
        attrs = getattr(event, "attrs", {})
        prefix = f"[{alias}]"
        if code:
            logger.log(level, "%s %s (%s) %s", prefix, message, code, attrs)
        else:
            logger.log(level, "%s %s %s", prefix, message, attrs)


def _skip_blocker_for_engine_skip(
    *,
    alias: str,
    node_id: str,
    skip_reason: str,
    missing_input: str,
    phase: str,
) -> SkippedNodeBlocker:
    return _build_skip_blocker(
        alias=alias,
        node_id=node_id,
        reason=skip_reason,
        missing_input=missing_input,
        phase=phase,
    )


def _skip_blocker_for_outcome(
    *,
    alias: str,
    node_id: str,
    outcome: NodeOutcome,
) -> SkippedNodeBlocker | None:
    if outcome.status != "skip":
        return None
    explicit = getattr(outcome, "skip_blocker", None)
    if isinstance(explicit, SkippedNodeBlocker):
        return explicit
    return _build_skip_blocker(
        alias=alias,
        node_id=node_id,
        reason=_outcome_skip_reason(outcome),
        missing_input=_outcome_missing_input(outcome) or _default_missing_input(alias, node_id),
        phase=_default_skip_phase(alias, node_id),
    )


def _build_skip_blocker(
    *,
    alias: str,
    node_id: str,
    reason: str,
    missing_input: str,
    phase: str,
) -> SkippedNodeBlocker:
    node_kind = classify_optional_analytic_node(alias=alias, node_id=node_id, phase=phase)
    return build_skip_blocker_record(
        node_id=node_id,
        alias=alias,
        node_kind=node_kind or "other_optional_analytic",
        reason=reason,
        missing_input=missing_input,
        owner=_default_skip_owner(node_kind),
        phase=phase,
        downstream_impact=_default_downstream_impact(node_kind, alias),
        allowed_profile="dev",
        closeout_blocking_policy="blocks_serious_closeout",
        scorecard_blocking_policy="blocks_scorecard_pass",
        approval_blocking_policy="blocks_approval_ready",
        public_export_blocking_policy="blocks_public_export",
    )


def _outcome_skip_reason(outcome: NodeOutcome) -> str:
    for event in outcome.events:
        attrs = getattr(event, "attrs", {})
        if isinstance(attrs, dict):
            value = attrs.get("skip_reason") or attrs.get("reason")
            if value:
                return str(value)
        code = getattr(event, "code", None)
        if code:
            return str(code)
    for event in outcome.events:
        message = getattr(event, "message", None)
        if message:
            return str(message)
    return "node_skipped"


def _outcome_missing_input(outcome: NodeOutcome) -> str | None:
    for event in outcome.events:
        attrs = getattr(event, "attrs", {})
        if isinstance(attrs, dict):
            value = attrs.get("missing_input") or attrs.get("missing_ref")
            if value:
                return str(value)
    return None


def _default_skip_owner(node_kind: str | None) -> str:
    if node_kind in {"causal", "transportability"}:
        return "team-scientist-causal"
    if node_kind in {"normative_arbitration", "governance"}:
        return "team-scientist-governance"
    if node_kind in {"evaluator", "decision_packet"}:
        return "team-scientist-decision"
    return "team-scientist"


def _default_skip_phase(alias: str, node_id: str) -> str:
    node_kind = classify_optional_analytic_node(alias=alias, node_id=node_id)
    return {
        "causal": "causal_analytics",
        "transportability": "transportability",
        "normative_arbitration": "normative_arbitration",
        "governance": "governance_validation",
        "evaluator": "evaluator",
        "decision_packet": "decision_packet",
    }.get(node_kind or "", "workflow_execution")


def _default_missing_input(alias: str, node_id: str) -> str:
    node_kind = classify_optional_analytic_node(alias=alias, node_id=node_id)
    return {
        "causal": "causal_inputs",
        "transportability": "transportability_inputs",
        "normative_arbitration": "normative_inputs",
        "governance": "governance_inputs",
        "evaluator": "evaluator_inputs",
        "decision_packet": "decision_packet_inputs",
    }.get(node_kind or "", "node_inputs")


def _default_downstream_impact(node_kind: str | None, alias: str) -> str:
    if node_kind in {
        "causal",
        "transportability",
        "normative_arbitration",
        "governance",
        "evaluator",
        "decision_packet",
    }:
        return (
            f"Skipped {node_kind} node {alias} cannot satisfy serious scorecard, "
            "approval, closeout, or public export evidence."
        )
    return f"Skipped node {alias} did not produce its declared workflow evidence."


_module_logger = get_logger(__name__)


def _executor_degraded(
    *,
    operation: str,
    reason: str,
    exc: BaseException,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return emit_degraded_path(
        component="engine.executor",
        operation=operation,
        reason=reason,
        exc=exc,
        details=details,
        log=_module_logger,
    )


def _is_duckdb_error(exc: Exception) -> bool:
    """Resolve DuckDB's exception family only when cache preparation fails."""
    try:
        import duckdb
    except ImportError:
        return False
    return isinstance(exc, duckdb.Error)


def bind_node_params(node: Any, params: dict[str, Any]) -> Any:
    if not params:
        return node
    binder = getattr(node, "bind", None)
    if callable(binder):
        try:
            bound = binder(params)
            return bound if bound is not None else node
        except _NODE_BIND_ERRORS as exc:
            raise NodeBindError(
                node_label=str(getattr(node, "spec", node.__class__.__name__)),
                param_keys=tuple(sorted(params)),
                cause=exc,
            ) from exc
    return node


_bind_node_params = bind_node_params


def _merge_cached_outcome_state(
    *,
    alias: str,
    node: Any,
    base_state: ExperimentState,
    outcome: NodeOutcome,
) -> ExperimentState:
    """Apply cached branch-local state onto the current base state by declared writes."""
    merge_result = merge_parallel_outcomes(
        base_state,
        {alias: outcome},
        {alias: list(getattr(node.spec, "state_writes", ()))},
        mutation_journals={alias: mutation_journal_for_state(outcome.state)},
    )
    return merge_result.state


def _bind_retained_workflow_input(
    ctx: ExecutionContext,
    state: ExperimentState,
) -> ExperimentState:
    """Compatibility entrypoint for shared retained-source workflow intake."""
    return bind_retained_skg_workflow_input(ctx, state)


def _retained_snapshot_directory(ctx: ExecutionContext) -> Path:
    return retained_skg_snapshot_directory(ctx.run.trace_path)


def _prepared_read_origin(outcome: NodeOutcome, *, selector_version: str) -> dict[str, str] | None:
    """Read the bound-connection query evidence in the persisted cached outcome."""
    origins = [event for event in outcome.events if event.code == "skg.prepared_connection_query"]
    if len(origins) != 1:
        return None
    attrs = origins[0].attrs
    required = (
        "source_snapshot_ref",
        "source_snapshot_sha256",
        "source_binding_schema_version",
        "query_version",
        "selector_version",
        "prepared_at",
        "read_evidence_scope",
        "output_dependency",
        "retained_snapshot_ref_json",
        "retained_snapshot_schema_version",
        "retained_source_original_reference",
        "retained_source_version_id",
        "retained_source_version_identity_kind",
    )
    if any(not isinstance(attrs.get(key), str) or not attrs[key] for key in required):
        return None
    if attrs.get("retained_snapshot_schema_version") != "1.1":
        return None
    try:
        source_version_id = int(attrs["retained_source_version_id"])
    except (TypeError, ValueError):
        return None
    if (
        source_version_id <= 0
        or attrs.get("retained_source_version_identity_kind") != "content_digest"
    ):
        return None
    if attrs.get("selector_version") != selector_version:
        return None
    if attrs.get("time_semantics") != "read_transaction_opened_at":
        return None
    if attrs.get("read_evidence_scope") != "bound_connection_query_execution_only":
        return None
    if attrs.get("output_dependency") != "not_established":
        return None
    query_fingerprints_json = attrs.get("connection_query_fingerprints_json")
    if not isinstance(query_fingerprints_json, str) or not query_fingerprints_json:
        return None
    try:
        query_fingerprints = json.loads(query_fingerprints_json)
    except json.JSONDecodeError:
        return None
    if not isinstance(query_fingerprints, list) or not query_fingerprints:
        return None
    if any(
        not isinstance(fingerprint, str)
        or len(fingerprint) != 64
        or any(char not in "0123456789abcdef" for char in fingerprint)
        for fingerprint in query_fingerprints
    ):
        return None
    return {key: str(attrs[key]) for key in required}


def _retained_prepared_source(
    *,
    ctx: ExecutionContext,
    prepared_read: PreparedSKGRead,
    selected_ref: ArtifactRef | None,
    existing_ref: ArtifactRef | None = None,
) -> tuple[ArtifactRef, str, int]:
    """Reconcile the real prepared generation with one retained descriptor.

    Explicit replay preserves its selected full ref. Its original logical source
    reference differs from the materialized reader's physical path, so it must
    not enter default live-source existing-ref reconciliation.
    """
    if not isinstance(ctx.store, FileSystemCAS):
        raise RetainedSKGSnapshotError("retained_skg_local_cas_required")
    if selected_ref is None:
        ref = retain_prepared_skg_read(
            ctx.store,
            prepared_read,
            existing_ref=existing_ref,
        )
    else:
        if existing_ref is not None and existing_ref != selected_ref:
            raise RetainedSKGSnapshotError("retained_skg_selected_ref_mismatch")
        ref = selected_ref
    source_binding = retained_skg_source_binding(ctx.store, ref)
    source_version_id = prepared_read.query.latest_skg_version_id()
    if (
        source_version_id is None
        or prepared_read.query.skg_snapshot_ref(version_id=source_version_id)
        != prepared_read.source_snapshot_ref
        or source_binding.source_sha256 != prepared_read.source_snapshot_sha256
        or source_binding.source_binding_schema_version
        != prepared_read.source_binding_schema_version
        or source_binding.query_version != prepared_read.query_version
        or source_binding.source_version_id != source_version_id
        or (
            selected_ref is None
            and source_binding.source_reference != prepared_read.source_snapshot_ref
        )
        or not prepared_read.source_generation_matches()
    ):
        raise RetainedSKGSnapshotError("retained_skg_prepared_source_mismatch")
    return ref, source_binding.source_reference, source_version_id


def _prepared_read_selector_version(node_id: str) -> str:
    """Version the cache binding when its persisted consumption proof changes."""
    return f"{node_id}:{_PREPARED_READ_SELECTOR_EPOCH}"


def _reconcile_prepared_read_cache_hit(
    *,
    ctx: ExecutionContext,
    prepared_read: PreparedSKGRead,
    cached_outcome: NodeOutcome,
    selected_ref: ArtifactRef | None,
    node_id: str,
    alias: str,
) -> ArtifactRef | None:
    """Verify that a cached outcome belongs to the actual prepared source."""
    origin = _prepared_read_origin(
        cached_outcome,
        selector_version=_prepared_read_selector_version(node_id),
    )
    if origin is None or any(
        (
            origin["source_snapshot_ref"] != prepared_read.source_snapshot_ref,
            origin["source_snapshot_sha256"] != prepared_read.source_snapshot_sha256,
            origin["source_binding_schema_version"] != prepared_read.source_binding_schema_version,
            origin["query_version"] != prepared_read.query_version,
        )
    ):
        return None
    try:
        origin_ref = ArtifactRef.model_validate_json(origin["retained_snapshot_ref_json"])
    except ValidationError:
        return None
    if selected_ref is not None and origin_ref != selected_ref:
        return None
    try:
        retained_ref, original_reference, version_id = _retained_prepared_source(
            ctx=ctx,
            prepared_read=prepared_read,
            selected_ref=selected_ref,
            existing_ref=origin_ref,
        )
    except _EXECUTOR_DEGRADED_ERRORS as exc:
        if selected_ref is not None:
            raise RetainedSKGSnapshotError("retained_skg_selected_source_unavailable") from exc
        ctx.logger.warning("Retained SKG cache source unavailable for node %s: %s", alias, exc)
        return None
    if (
        original_reference != origin["retained_source_original_reference"]
        or str(version_id) != origin["retained_source_version_id"]
    ):
        return None
    return retained_ref


def _prepare_prepared_read_success(
    *,
    ctx: ExecutionContext,
    prepared_read: PreparedSKGRead,
    outcome: NodeOutcome,
    selected_ref: ArtifactRef | None,
) -> tuple[ArtifactRef, str, int]:
    """Retain and reconcile the source used by a successful prepared read."""
    retained_source_refs = [
        ref
        for ref in outcome.artifacts
        if isinstance(ref, ArtifactRef) and ref.kind == "scientist.skg_source_snapshot"
    ]
    has_parameter_bundle = any(
        getattr(ref, "kind", None) == "ir.context_adaptive_parameter_bundle"
        for ref in outcome.artifacts
    )
    if has_parameter_bundle and len(retained_source_refs) != 1:
        raise RetainedSKGSnapshotError("retained_skg_bundle_source_join_missing")
    if len(retained_source_refs) > 1:
        raise RetainedSKGSnapshotError("retained_skg_bundle_source_join_ambiguous")
    return _retained_prepared_source(
        ctx=ctx,
        prepared_read=prepared_read,
        selected_ref=selected_ref,
        existing_ref=retained_source_refs[0] if retained_source_refs else None,
    )


def _attach_prepared_read_success(
    *,
    ctx: ExecutionContext,
    prepared_read: PreparedSKGRead,
    outcome: NodeOutcome,
    retained_ref: ArtifactRef,
    original_reference: str,
    retained_version_id: int,
    query_fingerprints: tuple[str, ...],
    node_id: str,
) -> None:
    """Attach verified source and query evidence to the active run and outcome."""
    ctx.run.add_input(retained_ref)
    if retained_ref not in outcome.artifacts:
        outcome.artifacts.append(retained_ref)
    outcome.events.append(
        NodeEvent(
            level="info",
            code="skg.prepared_connection_query",
            message=(
                "A successful SELECT/WITH ran on the "
                "bound source connection; "
                "output dependence is not established."
            ),
            attrs={
                "source_snapshot_ref": prepared_read.source_snapshot_ref,
                "retained_snapshot_ref_json": retained_ref.model_dump_json(),
                "retained_snapshot_schema_version": "1.1",
                "retained_source_original_reference": original_reference,
                "retained_source_version_id": str(retained_version_id),
                "retained_source_version_identity_kind": "content_digest",
                "source_snapshot_sha256": prepared_read.source_snapshot_sha256,
                "source_binding_schema_version": prepared_read.source_binding_schema_version,
                "query_version": prepared_read.query_version,
                "selector_version": _prepared_read_selector_version(node_id),
                "prepared_at": prepared_read.prepared_at.isoformat(),
                "connection_query_fingerprints_json": json.dumps(
                    list(query_fingerprints), separators=(",", ":")
                ),
                "read_evidence_scope": "bound_connection_query_execution_only",
                "output_dependency": "not_established",
                "time_semantics": "read_transaction_opened_at",
                "source_snapshot_authenticity": "not_established",
                "authority_band": "candidate",
            },
        )
    )


def _persist_prepared_read_receipt(
    *,
    ctx: ExecutionContext,
    run_id: str,
    node_id: str,
    cache_key: str,
    prepared_read: PreparedSKGRead,
    cached_outcome: NodeOutcome,
) -> ArtifactRef | None:
    """Persist a current hit receipt while retaining the cached result's source lineage."""
    from polisyos.data_forge.read_api.academic import PreparedSKGReadReceipt

    if not prepared_read.source_generation_matches():
        return None
    selector_version = _prepared_read_selector_version(node_id)
    origin = _prepared_read_origin(cached_outcome, selector_version=selector_version)
    if (
        origin is None
        or origin["source_snapshot_sha256"] != prepared_read.source_snapshot_sha256
        or origin["source_binding_schema_version"] != prepared_read.source_binding_schema_version
    ):
        return None
    receipt = PreparedSKGReadReceipt(
        run_id=run_id,
        node_id=node_id,
        cache_key=cache_key,
        current_source_snapshot_ref=prepared_read.source_snapshot_ref,
        current_source_snapshot_sha256=prepared_read.source_snapshot_sha256,
        source_binding_schema_version=prepared_read.source_binding_schema_version,
        original_source_snapshot_ref=origin["source_snapshot_ref"],
        original_source_snapshot_sha256=origin["source_snapshot_sha256"],
        selector_version=selector_version,
        query_version=prepared_read.query_version,
        original_prepared_at=datetime.fromisoformat(origin["prepared_at"]),
        current_prepared_at=prepared_read.prepared_at,
        read_evidence_scope="bound_connection_query_execution_only",
        output_dependency="not_established",
        original_output_refs=tuple(cached_outcome.artifacts),
    )
    payload = json.dumps(
        receipt.model_dump(mode="json"),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    receipt_ref = ctx.store.put_bytes(
        payload,
        ArtifactWriteOptions(
            kind="scientist.skg_cache_read_receipt",
            media_type="application/json",
            schema=SchemaInfo(name="scientist.skg_cache_read_receipt", version="3.0"),
            producer=ProducerInfo(component="scientist.engine.skg_cache_bridge", version="1.0.0"),
            inputs=[
                InputRef(artifact_id=str(ref.artifact_id), role="cached_node_output")
                for ref in cached_outcome.artifacts
            ],
        ),
    )
    if not prepared_read.source_generation_matches():
        return None
    return receipt_ref


def _validate_required_binds(required: list[str], state: ExperimentState) -> None:
    for bind in required:
        if not _has_bind(state, bind):
            raise WorkflowSpecError(f"Missing required bind: {bind}")


def _has_bind(state: ExperimentState, bind: str) -> bool:
    parts = bind.split(".")
    current: Any = state
    for part in parts:
        if isinstance(current, BaseModel):
            if not hasattr(current, part):
                return False
            current = getattr(current, part)
        elif isinstance(current, dict):
            if part not in current:
                return False
            current = current.get(part)
        else:
            return False
    return current is not None


def _validate_aliases(nodes: list[NodeInvocation]) -> None:
    aliases = [n.alias for n in nodes]
    if len(set(aliases)) != len(aliases):
        raise DuplicateAliasError("NodeInvocation.alias must be unique within workflow")


def _validate_dependencies(invocations: dict[str, NodeInvocation]) -> None:
    for alias, inv in invocations.items():
        for dep in inv.depends_on:
            if dep not in invocations:
                raise MissingDependencyError(f"Missing dependency '{dep}' for node '{alias}'")


def _should_cache(node_id: str) -> bool:
    return node_id not in _CACHE_DISABLED_NODE_IDS


def _validate_cached_node_hit(
    node: CacheHitValidator,
    ctx: ExecutionContext,
    state: ExperimentState,
    cached_outcome: NodeOutcome,
) -> bool:
    """Apply the node owner's existing cache-hit acceptance rule."""
    try:
        return node.validate_cache_hit(_node_facing_context(ctx), state, cached_outcome)
    except _EXECUTOR_DEGRADED_ERRORS:
        return False


def _topo_sort(invocations: dict[str, NodeInvocation]) -> list[str]:
    indegree: dict[str, int] = dict.fromkeys(invocations, 0)
    edges: dict[str, list[str]] = {alias: [] for alias in invocations}
    order_index = {alias: idx for idx, alias in enumerate(invocations.keys())}

    for alias, inv in invocations.items():
        for dep in inv.depends_on:
            edges[dep].append(alias)
            indegree[alias] += 1

    queue = [alias for alias, deg in indegree.items() if deg == 0]
    queue.sort(key=lambda a: order_index.get(a, 0))

    ordered: list[str] = []
    while queue:
        alias = queue.pop(0)
        ordered.append(alias)
        for nxt in edges[alias]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                queue.append(nxt)
        queue.sort(key=lambda a: order_index.get(a, 0))

    if len(ordered) != len(invocations):
        raise CycleDetectedError("Cycle detected in workflow graph")
    return ordered


def _execution_profile_for_memory_authority(state: ExperimentState) -> str:
    profile = state.execution_profile
    if not profile:
        for key in (
            "effective_execution_profile",
            "execution_profile",
            "requested_execution_profile",
        ):
            value = state.params.get(key)
            if isinstance(value, str) and value.strip():
                profile = value
                break
    return (profile or "dev").strip().lower()


def _requires_workflow_memory_authority(state: ExperimentState) -> bool:
    return _execution_profile_for_memory_authority(state) in _SERIOUS_EXECUTION_PROFILES


def _prompt_authority_refs_for_memory(state: ExperimentState) -> dict[str, str]:
    refs = _string_mapping_param(state, "prompt_authority_refs")
    if refs:
        return refs
    profile = _execution_profile_for_memory_authority(state)
    return {
        "execution_profile": f"state.execution_profile:{profile}",
        "workflow_state": "src/polisyos/scientist/orchestration/engine/state.py#ExperimentState",
    }


def _tool_authority_refs_for_memory() -> dict[str, str]:
    return {
        "workflow_executor": (
            "src/polisyos/scientist/orchestration/engine/executor.py"
            "#_ensure_memory_authority_for_serious_output"
        ),
        "runtime_memory_authority_gate": (
            "src/polisyos/scientist/orchestration/memory/authority.py"
        ),
    }


def _contamination_checks_for_memory(
    state: ExperimentState, *, tenant_id: str, cell_id: str
) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    raw_checks = state.params.get("memory_contamination_checks")
    if isinstance(raw_checks, list):
        for raw_check in raw_checks:
            if not isinstance(raw_check, dict):
                continue
            checks.append(
                {
                    "check_id": str(
                        raw_check.get("check_id") or "runtime_memory_contamination_check"
                    ),
                    "status": str(raw_check.get("status") or "pass"),
                    "contamination_detected": bool(raw_check.get("contamination_detected")),
                    "evidence_ref": str(
                        raw_check.get("evidence_ref") or "runtime://memory/contamination/check"
                    ),
                    "observed_scope": raw_check.get("observed_scope"),
                }
            )
    if checks:
        return checks
    return [
        {
            "check_id": "runtime_memory_contamination_gate",
            "status": "pass",
            "contamination_detected": False,
            "evidence_ref": "runtime://memory/contamination/no-contamination-observed",
            "observed_scope": {
                "tenant_id": tenant_id,
                "cell_id": cell_id,
            },
        }
    ]


def _string_mapping_param(state: ExperimentState, key: str) -> dict[str, str]:
    value = state.params.get(key)
    if not isinstance(value, dict):
        return {}
    return {
        str(raw_key): str(raw_value)
        for raw_key, raw_value in value.items()
        if raw_key not in (None, "") and raw_value not in (None, "")
    }


def _fresh_admitted_memory_source(
    ctx: ExecutionContext,
    state: ExperimentState,
    *,
    owner: ArtifactTenantContextInfo | None,
    workflow_id: str,
    admission: MemoryUseAdmission,
    application_at: datetime,
    retained: bool = False,
) -> (
    tuple[
        ArtifactRef,
        BalancedMemoryRecord,
        BalancedMemoryApplicability,
        ReflexiveMemoryEvent,
        LessonCard,
    ]
    | None
):
    """Adapt the shared fresh-source verifier to the legacy executor tuple."""
    verify = _verify_retained_memory_advisory_source if retained else verify_memory_advisory_source
    source = verify(
        ctx.run,
        run_id=state.run_id,
        workflow_id=workflow_id,
        admission=admission,
        application_at=application_at,
    )
    if source is None:
        return None
    return (
        source.source_ref,
        source.memory,
        source.applicability,
        source.retrieval_event,
        source.lesson,
    )


def _memory_application_now() -> datetime:
    """Return the current time from the Runtime consumer at first application."""
    return datetime.now(UTC)


def _retained_memory_application_time(
    ctx: ExecutionContext,
    admission: MemoryUseAdmission,
) -> datetime:
    """Resolve the original decision time only from the exact owned replay event."""
    selected = admission.selected_memory
    source_ref = selected.source_artifact_ref if selected is not None else None
    if source_ref is None or source_ref.manifest_profile_sha256 is None:
        raise ValueError("memory_authority_history_not_established")
    trace = ctx.run._read_active_runtime_owner_trace()
    prior_events = [
        event
        for event in trace
        if event.phase == _MEMORY_AUTHORITY_PHASE and event.event == _MEMORY_AUTHORITY_EVENT
    ]
    if len(prior_events) != 1:
        raise ValueError("memory_authority_history_not_established")
    (event,) = prior_events
    owner = ctx.run.artifact_tenant_context()
    if (
        owner is None
        or event.worker_invocation_id is not None
        or (event.tenant_id, event.cell_id) != (owner.tenant_id, owner.cell_id)
    ):
        raise ValueError("memory_authority_history_not_established")
    authority_outputs = [
        reference
        for reference in event.refs.outputs
        if reference.kind == "scientist.memory_authority_record"
    ]
    influence_outputs = [
        reference
        for reference in event.refs.outputs
        if reference.kind == MEMORY_INFLUENCE_RECORD_KIND
    ]
    if (
        len(authority_outputs) != 1
        or len(influence_outputs) != 1
        or event.refs.outputs != [*authority_outputs, *influence_outputs]
    ):
        raise ValueError("memory_authority_history_not_established")
    (influence_ref,) = influence_outputs
    expected_inputs = [admission.authorized_request_ref, source_ref, influence_ref]
    if influence_ref.manifest_profile_sha256 is None or event.refs.inputs != expected_inputs:
        raise ValueError("memory_authority_history_not_established")
    try:
        manifest, _profile = read_core_manifest_profile(ctx.store, influence_ref)
        influence = MemoryInfluenceRecord.model_validate(
            load_core_json_artifact(ctx.store, influence_ref)
        )
        raw_at = influence.metadata.get("applicability_evaluated_at")
        if not isinstance(raw_at, str):
            raise ValueError("memory_authority_history_not_established")
        application_at = datetime.fromisoformat(raw_at.replace("Z", "+00:00"))
        if application_at.tzinfo is None or application_at.utcoffset() is None:
            raise ValueError("memory_authority_history_not_established")
        application_at = application_at.astimezone(UTC)
    except (KeyError, OSError, TypeError, ValueError) as error:
        raise ValueError("memory_authority_history_not_established") from error
    floor_at = application_at.replace(microsecond=0)
    expected_manifest_inputs = (
        input_ref_from_artifact_ref(
            admission.authorized_request_ref,
            role="authorized_memory_use_request",
        ),
        input_ref_from_artifact_ref(source_ref, role="balanced_memory_source"),
    )
    try:
        persisted_applicability = BalancedMemoryApplicability.model_validate(
            influence.metadata.get("applicability")
        )
    except (TypeError, ValueError) as error:
        raise ValueError("memory_authority_history_not_established") from error
    if (
        manifest.kind != MEMORY_INFLUENCE_RECORD_KIND
        or manifest.media_type != "application/json"
        or manifest.artifact_schema != _memory_influence_artifact_schema()
        or tuple(manifest.inputs or ()) != expected_manifest_inputs
        or influence.run_id != ctx.run.run_manifest.run_id
        or influence.memory_id != selected.memory.memory_id
        or influence.metadata.get("authorized_request_ref")
        != admission.authorized_request_ref.model_dump(mode="json")
        or influence.metadata.get("selected_source_ref") != source_ref.model_dump(mode="json")
        or influence.applicability_reasons != persisted_applicability.reasons
        or influence.scope != persisted_applicability.scope
        or influence.emitted_at.astimezone(UTC) < application_at
        or event.ts.astimezone(UTC) < floor_at
        or manifest.created_at.astimezone(UTC) < floor_at
    ):
        raise ValueError("memory_authority_history_not_established")
    return application_at.astimezone(UTC)


def _ensure_memory_authority_for_serious_output(
    ctx: ExecutionContext,
    state: ExperimentState,
    *,
    workflow_id: str,
    publication_budget: CheckpointPublicationBudget | None = None,
) -> tuple[ExperimentState, _MemoryAuthorityPublication | None]:
    """Prepare verified memory state and any new record for the active run owner."""
    owner = ctx.run.artifact_tenant_context()
    if state.run_id != ctx.run.run_manifest.run_id:
        raise ValueError("memory_authority_scope_mismatch")
    owned_tenant_id = owner.tenant_id if owner is not None else None
    owned_cell_id = owner.cell_id if owner is not None else None
    declared_tenant_id = state.params.get("tenant_id")
    declared_cell_id = state.params.get("cell_id")
    if any(
        scoped_id is not None and declared_id not in (None, "", scoped_id)
        for scoped_id, declared_id in (
            (owned_tenant_id, declared_tenant_id),
            (owned_cell_id, declared_cell_id),
        )
    ):
        raise ValueError("memory_authority_scope_mismatch")
    tenant_id = owned_tenant_id or "not_established"
    cell_id = owned_cell_id or "not_established"
    if any(
        state.params.get(key)
        for key in (
            "selected_memory_refs",
            "memory_selected_refs",
            "memory_refs",
            "retrieval_event_refs",
            "memory_retrieval_event_refs",
            "retrieved_memory_refs",
            "memory_use_admission",
        )
    ):
        if owned_tenant_id is None or owned_cell_id is None:
            raise ValueError("memory_authority_scope_not_established")
        raise ValueError("memory_authority_selection_not_established")

    trace = ctx.run._read_active_runtime_owner_trace()
    first_node = next(
        (index for index, event in enumerate(trace) if event.event == "NODE_STARTED"),
        len(trace),
    )
    prior_memory_events = [
        event
        for event in trace[:first_node]
        if event.phase == _MEMORY_AUTHORITY_PHASE and event.event == _MEMORY_AUTHORITY_EVENT
    ]
    admission = ctx.memory_use_admission
    application_at = None
    if admission is not None:
        if admission.selected_memory is not None and prior_memory_events:
            application_at = _retained_memory_application_time(ctx, admission)
        else:
            application_at = _memory_application_now()
        if application_at is None:
            raise ValueError("memory_authority_application_time_not_established")
    selected_source = (
        _fresh_admitted_memory_source(
            ctx,
            state,
            owner=owner,
            workflow_id=workflow_id,
            admission=admission,
            application_at=application_at,
            retained=bool(prior_memory_events),
        )
        if admission is not None
        else None
    )
    if admission is not None and admission.selected_memory is not None and selected_source is None:
        raise ValueError("memory_authority_source_not_established")

    producer_ref = None
    producer_influence_ref = None
    if len(prior_memory_events) == 1:
        (memory_event,) = prior_memory_events
        authority_outputs = [
            reference
            for reference in memory_event.refs.outputs
            if reference.kind == "scientist.memory_authority_record"
        ]
        influence_outputs = [
            reference
            for reference in memory_event.refs.outputs
            if reference.kind == MEMORY_INFLUENCE_RECORD_KIND
        ]
        if (
            len(authority_outputs) == 1
            and len(influence_outputs) <= 1
            and len(memory_event.refs.outputs) == len(authority_outputs) + len(influence_outputs)
            and memory_event.refs.outputs == [*authority_outputs, *influence_outputs]
            and memory_event.worker_invocation_id is None
            and (memory_event.tenant_id, memory_event.cell_id) == (owned_tenant_id, owned_cell_id)
        ):
            (producer_ref,) = authority_outputs
            if influence_outputs:
                (producer_influence_ref,) = influence_outputs
    supplied_record = None
    if _MEMORY_AUTHORITY_RECORD_PARAM in state.params:
        supplied_record = _revalidate_memory_authority_record(
            state.params[_MEMORY_AUTHORITY_RECORD_PARAM],
            run_id=state.run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        try:
            selector = ArtifactRef.model_validate(
                state.params.get(_MEMORY_AUTHORITY_REF_PARAM), strict=True
            )
        except ValueError as error:
            raise ValueError("memory_authority_producer_not_established") from error
        if selector != producer_ref:
            raise ValueError("memory_authority_producer_not_established")
    elif _MEMORY_AUTHORITY_REF_PARAM in state.params:
        raise ValueError("memory_authority_history_not_established")
    if _MEMORY_INFLUENCE_REF_PARAM in state.params:
        try:
            influence_selector = ArtifactRef.model_validate(
                state.params[_MEMORY_INFLUENCE_REF_PARAM], strict=True
            )
        except ValueError as error:
            raise ValueError("memory_authority_history_not_established") from error
        if influence_selector != producer_influence_ref:
            raise ValueError("memory_authority_history_not_established")
    publication = None
    influence_ref = producer_influence_ref
    if producer_ref is not None:
        record_ref = producer_ref
        record = _load_memory_authority_artifact(
            ctx.store,
            record_ref,
            run_id=state.run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            tenant_context=owner,
        )
        if supplied_record is not None and supplied_record != record:
            raise ValueError("memory_authority_evidence_mismatch")
        if record.memory_used != (selected_source is not None):
            raise ValueError("memory_authority_evidence_mismatch")
        if selected_source is None:
            if (
                producer_influence_ref is not None
                or record.authority_kind != "no_memory_abstention"
            ):
                raise ValueError("memory_authority_evidence_mismatch")
            expected_event_inputs = (
                [admission.authorized_request_ref] if admission is not None else []
            )
            if memory_event.refs.inputs != expected_event_inputs:
                raise ValueError("memory_authority_history_not_established")
        else:
            if producer_influence_ref is None or record.authority_kind != "memory_use_authority":
                raise ValueError("memory_authority_evidence_mismatch")
            source_ref, memory, applicability, event, _lesson = selected_source
            if (
                record.selected_memory_refs != [memory.memory_id]
                or record.retrieval_event_refs != [event.event_id]
                or record.applicability_refs != [str(producer_influence_ref.artifact_id)]
            ):
                raise ValueError("memory_authority_evidence_mismatch")
            influence_manifest = ctx.store.get_manifest(producer_influence_ref)
            influence_record = MemoryInfluenceRecord.model_validate(
                load_core_json_artifact(ctx.store, producer_influence_ref)
            )
            assert_memory_influence_not_claim_evidence(influence_record)
            expected_manifest_inputs = (
                input_ref_from_artifact_ref(
                    admission.authorized_request_ref,
                    role="authorized_memory_use_request",
                ),
                input_ref_from_artifact_ref(source_ref, role="balanced_memory_source"),
            )
            if (
                influence_manifest.kind != MEMORY_INFLUENCE_RECORD_KIND
                or influence_manifest.artifact_schema != _memory_influence_artifact_schema()
                or tuple(influence_manifest.inputs or ()) != expected_manifest_inputs
                or (influence_record.run_id, influence_record.memory_id)
                != (state.run_id, memory.memory_id)
                or influence_record.applicability_reasons != applicability.reasons
                or influence_record.scope != applicability.scope
                or tuple(influence_record.influence_modes)
                != tuple(mode.value for mode in applicability.influence_modes)
                or influence_record.metadata.get("applicability")
                != applicability.model_dump(mode="json")
            ):
                raise ValueError("memory_authority_influence_record_mismatch")
            expected_event_inputs = [
                admission.authorized_request_ref,
                source_ref,
                producer_influence_ref,
            ]
            if memory_event.refs.inputs != expected_event_inputs:
                raise ValueError("memory_authority_history_not_established")
        authorized = assert_memory_authority_for_serious_output(
            record, replay_surface_empty=record.replay_surface_empty
        )
    else:
        if first_node != len(trace) or prior_memory_events:
            raise ValueError("memory_authority_history_not_established")
        input_refs: list[ArtifactRef] = []
        influence_ref = None
        if admission is not None and selected_source is None:
            input_refs.append(admission.authorized_request_ref)
        if selected_source is None:
            record = build_no_memory_abstention_record(
                run_id=state.run_id,
                tenant_id=tenant_id,
                cell_id=cell_id,
                replay_surface_empty=True,
                prompt_authority_refs=_prompt_authority_refs_for_memory(state),
                tool_authority_refs=_tool_authority_refs_for_memory(),
                contamination_checks=_contamination_checks_for_memory(
                    state, tenant_id=tenant_id, cell_id=cell_id
                ),
                emission_order=0,
                serious_output_influence_order=1,
                no_memory_reason=(admission.no_memory_reason if admission is not None else None),
            )
        else:
            prepared = prepare_verified_memory_advisory(
                ctx.run,
                run_id=state.run_id,
                workflow_id=workflow_id,
                admission=admission,
                application_at=application_at,
                publication_budget=publication_budget,
            )
            if prepared is None:
                raise ValueError("memory_authority_source_not_established")
            source_ref = prepared.source.source_ref
            memory = prepared.source.memory
            applicability = prepared.source.applicability
            event = prepared.source.retrieval_event
            contamination_check = prepared.contamination_check
            influence_record = prepared.influence_record
            influence_ref = prepared.influence_ref
            input_refs.extend((admission.authorized_request_ref, source_ref, influence_ref))
            record = build_memory_use_authority_record(
                run_id=state.run_id,
                tenant_id=tenant_id,
                cell_id=cell_id,
                selected_memory_refs=[memory.memory_id],
                retrieval_event_refs=[event.event_id],
                applicability_refs=[str(influence_ref.artifact_id)],
                prompt_authority_refs=_prompt_authority_refs_for_memory(state),
                tool_authority_refs=_tool_authority_refs_for_memory(),
                contamination_checks=[contamination_check.model_dump(mode="python")],
                emission_order=0,
                serious_output_influence_order=1,
            )
        authorized = assert_memory_authority_for_serious_output(
            record, replay_surface_empty=record.replay_surface_empty
        )
        if publication_budget is not None:
            publication_budget.require_active("workflow_memory_authority")
        record_inputs = [
            input_ref_from_artifact_ref(reference, role="memory_authority_basis")
            for reference in input_refs
        ]
        record_ref = _persist_memory_authority_record(
            ctx.store,
            authorized,
            tenant_context=owner,
            inputs=record_inputs,
        )
        if record_ref.manifest_profile_sha256 is None:
            raise ValueError("memory_authority_producer_not_established")
        if publication_budget is not None:
            publication_budget.require_active(
                "workflow_memory_authority", execution_state="unknown"
            )
        publication = _MemoryAuthorityPublication(
            authorized,
            record_ref,
            influence_ref,
            tuple(input_refs),
            memory_admission=admission if authorized.memory_used else None,
            workflow_id=workflow_id,
        )
    next_state = branch_state(
        state,
        write_paths=(
            f"params.{_MEMORY_AUTHORITY_RECORD_PARAM}",
            f"params.{_MEMORY_AUTHORITY_REF_PARAM}",
            f"params.{_MEMORY_INFLUENCE_REF_PARAM}",
        ),
    ).state
    next_state.params[_MEMORY_AUTHORITY_RECORD_PARAM] = authorized.to_trace_dict()
    next_state.params[_MEMORY_AUTHORITY_REF_PARAM] = record_ref.model_dump(mode="json")
    if producer_influence_ref is not None:
        influence_ref = producer_influence_ref
    if influence_ref is not None:
        next_state.params[_MEMORY_INFLUENCE_REF_PARAM] = influence_ref.model_dump(mode="json")
    return next_state, publication


def _emit_workflow_memory_authority(
    ctx: ExecutionContext, publication: _MemoryAuthorityPublication
) -> None:
    if publication.record.memory_used:
        admission = publication.memory_admission
        if admission is None or publication.workflow_id is None:
            raise ValueError("memory_authority_publication_currentness_not_established")
        application_at = _memory_application_now()
        source = verify_memory_advisory_source(
            ctx.run,
            run_id=publication.record.run_id,
            workflow_id=publication.workflow_id,
            admission=admission,
            application_at=application_at,
        )
        if source is None or publication.influence_ref is None:
            raise ValueError("memory_authority_publication_currentness_not_established")
        expected_inputs = (
            admission.authorized_request_ref,
            source.source_ref,
            publication.influence_ref,
        )
        if (
            publication.input_refs != expected_inputs
            or publication.record.selected_memory_refs != [source.memory.memory_id]
            or publication.record.retrieval_event_refs != [source.retrieval_event.event_id]
            or publication.record.applicability_refs != [str(publication.influence_ref.artifact_id)]
        ):
            raise ValueError("memory_authority_publication_source_mismatch")
    outputs = [publication.authority_ref]
    if publication.influence_ref is not None:
        outputs.append(publication.influence_ref)
    ctx.run.emit(
        _MEMORY_AUTHORITY_PHASE,
        _MEMORY_AUTHORITY_EVENT,
        inputs=list(publication.input_refs),
        outputs=outputs,
        metrics={
            "authority_recorded": 1,
            "memory_used": int(publication.record.memory_used),
            "runtime_owned": int(publication.record.runtime_owned),
            "emission_order": publication.record.emission_order,
            "serious_output_influence_order": (publication.record.serious_output_influence_order),
        },
    )


def _workflow_selects_research_dag(workflow: WorkflowSpec, state: ExperimentState) -> bool:
    return workflow.workflow_id in SELECTED_RESEARCH_DAG_WORKFLOWS and is_research_dag_enabled(
        state.params
    )


def _persist_workflow_research_dag(
    ctx: ExecutionContext,
    workflow: WorkflowSpec,
    state: ExperimentState,
    records: list[NodeRunRecord],
    *,
    publication_budget: CheckpointPublicationBudget | None = None,
) -> ArtifactRef | None:
    try:
        research_dag = project_workflow_execution_to_research_dag(
            run_id=state.run_id,
            workflow_id=workflow.workflow_id,
            records=records,
            workflow_spec=workflow,
            state=state,
            claim_ledger_ref=state.artifacts_index.get(ARTIFACT_CLAIMS_REF),
        )
        if publication_budget is not None:
            publication_budget.require_active("workflow_research_dag")
        reference = persist_research_dag(ctx.store, research_dag)
        if reference.manifest_profile_sha256 is None:
            raise ValueError("research_dag_selected_profile_not_established")
        if publication_budget is not None:
            publication_budget.require_active("workflow_research_dag", execution_state="unknown")
    except _EXECUTOR_DEGRADED_ERRORS as exc:
        _executor_degraded(
            operation="persist_research_dag",
            reason="research_dag_sidecar_failed",
            exc=exc,
            details={"workflow_id": workflow.workflow_id},
        )
        return None
    return reference


def _admit_workflow_research_dag(
    ctx: ExecutionContext, workflow: WorkflowSpec, reference: ArtifactRef
) -> ArtifactRef | None:
    try:
        ctx.run.add_output(reference)
    except _EXECUTOR_DEGRADED_ERRORS as exc:
        _executor_degraded(
            operation="admit_research_dag",
            reason="research_dag_sidecar_failed",
            exc=exc,
            details={"workflow_id": workflow.workflow_id},
        )
        return None
    return reference


def _bind_workflow_finalization_outputs(
    state: ExperimentState,
    report_ref: ArtifactRef,
    research_dag_ref: ArtifactRef | None,
) -> tuple[ExperimentState, dict[str, ArtifactRef]]:
    output_refs = {FINAL_WORKFLOW_REPORT_STATE_PATH: report_ref}
    if research_dag_ref is not None:
        output_refs[FINAL_RESEARCH_DAG_STATE_PATH] = research_dag_ref
    final_state = branch_state(state, write_paths=tuple(output_refs)).state
    final_state.reports_index["workflow_report"] = report_ref
    if research_dag_ref is not None:
        final_state.artifacts_index[ARTIFACT_RESEARCH_DAG_REF] = research_dag_ref
    return final_state, output_refs


class WorkflowExecutor:
    """Sequential workflow executor (v0)."""

    def __init__(
        self,
        ctx: ExecutionContext,
        registry: NodeRegistry,
        *,
        checkpoint_hook: CheckpointHook | None = None,
        checkpoint_cache_seed_refs: list[ArtifactRef] | None = None,
        provenance_dag: Any | None = None,
        _child_input_hook: Callable[[ArtifactRef, ArtifactRef], None] | None = None,
        workflow_execution_admission_ref: ArtifactRef | None = None,
    ) -> None:
        self._ctx = ctx
        self._registry = registry
        self._cache: NodeResultCache | None = None
        self._checkpoint_hook = checkpoint_hook
        self._checkpoint_cache_seed_refs = list(checkpoint_cache_seed_refs or [])
        self._provenance_dag = provenance_dag
        self._child_input_hook = _child_input_hook
        self._workflow_execution_admission_ref = workflow_execution_admission_ref
        self._node_outputs: dict[str, list[ArtifactRef]] = {}

    def execute(self, workflow: WorkflowSpec, state: ExperimentState) -> WorkflowExecutionResult:
        from polisyos.core import run as core_run

        run = self._ctx.run
        guard = (
            run._workflow_execution_guard()
            if isinstance(run, core_run.RunContext)
            else nullcontext()
        )
        with guard:
            return self._execute_workflow(workflow, state)

    def _execute_workflow(
        self, workflow: WorkflowSpec, state: ExperimentState
    ) -> WorkflowExecutionResult:
        _validate_aliases(workflow.nodes)
        invocations = {inv.alias: inv for inv in workflow.nodes}
        _validate_dependencies(invocations)

        # Validate node availability before execution
        for inv in workflow.nodes:
            self._registry.get(inv.node_id)

        order = _topo_sort(invocations)
        _validate_producer_state(state)
        try:
            result = self._execute_admitted(workflow, state, invocations, order)
        except BaseException as exc:
            # A cleanup error cannot erase a child recovery locator or a cancellation.
            try:
                self._ctx.run.suspend_for_resume()
            except BaseException as cleanup:
                exc.add_note(f"run_suspend_for_resume_failed: {cleanup!r}")
            raise
        self._ctx.run.suspend_for_resume()
        return result

    def _execute_admitted(
        self,
        workflow: WorkflowSpec,
        state: ExperimentState,
        invocations: dict[str, NodeInvocation],
        order: list[str],
    ) -> WorkflowExecutionResult:
        workflow_started = time.perf_counter()
        state = _bind_retained_workflow_input(self._ctx, state)
        _validate_required_binds(workflow.required_binds, state)
        replay_source_ref = state.inputs.get(SNAPSHOT_INPUT_KEY)
        if _requires_workflow_memory_authority(state):
            state, authority_to_record = _ensure_memory_authority_for_serious_output(
                self._ctx,
                state,
                workflow_id=workflow.workflow_id,
            )
            if authority_to_record is not None:
                _emit_workflow_memory_authority(self._ctx, authority_to_record)

        initial_state = snapshot_state(state)
        workflow_ref = self._persist_workflow_spec(workflow, return_selected_profile=True)
        self._ctx.run.add_input(workflow_ref)
        from polisyos.core import run as core_run
        from polisyos.core.security import (
            get_current_access_scope_or_none,
            get_current_cell_id,
            get_current_tenant_id_or_none,
        )

        actual_run = self._ctx.run
        active_scope = get_current_access_scope_or_none()
        active_tenant = get_current_tenant_id_or_none() or (
            active_scope.tenant_id if active_scope is not None else None
        )
        active_cell = get_current_cell_id() or (
            active_scope.cell_id if active_scope is not None else None
        )
        admission_eligible = (
            type(actual_run) is core_run.RunContext
            and actual_run.run_manifest.control_job_id is None
            and actual_run.run_manifest.registry_bundle.manifest_profile_sha256 is not None
            and actual_run.trace_path is not None
            and actual_run._active_lease is not None
            and state.run_id == actual_run.run_manifest.run_id
            and (
                (actual_run.tenant_id is None and actual_run.cell_id is None)
                or actual_run.access_scope is not None
            )
            and active_scope == actual_run.access_scope
            and (active_tenant, active_cell) == (actual_run.tenant_id, actual_run.cell_id)
            and not state.budgets
            and self._ctx._engine_invocation is None
        )
        admission_ref = self._workflow_execution_admission_ref

        def require_admission(ref: ArtifactRef, original_ref: ArtifactRef) -> None:
            from polisyos.core.artifacts import (
                input_ref_from_artifact_ref,
                validate_core_model_json_artifact,
            )
            from polisyos.scientist.orchestration.engine.execution_admission import (
                WorkflowExecutionAdmission,
            )

            if ref.manifest_profile_sha256 is None or not self._ctx.store.verify(ref).ok:
                raise ValueError("workflow_execution_admission_selected_ref_invalid")
            admission = validate_core_model_json_artifact(
                WorkflowExecutionAdmission, self._ctx.store, ref
            )
            if (
                admission.run_id != state.run_id
                or admission.workflow_spec_ref != original_ref
                or self._ctx.store.get_manifest(ref).inputs
                != [input_ref_from_artifact_ref(original_ref, role="original_workflow")]
            ):
                raise ValueError("workflow_execution_admission_content_mismatch")

        def require_current_admission(
            ref: ArtifactRef,
            original_ref: ArtifactRef,
            *,
            terminal_alias: str | None = None,
        ) -> None:
            from polisyos.core.artifacts import validate_core_model_json_artifact
            from polisyos.scientist.orchestration.engine.execution_admission import (
                verify_workflow_execution_admission,
            )
            from polisyos.scientist.orchestration.engine.workflow_spec import WorkflowSpec

            original = validate_core_model_json_artifact(
                WorkflowSpec, self._ctx.store, original_ref
            )
            original_fingerprint = compute_workflow_fingerprint(original)
            if original_fingerprint != compute_workflow_fingerprint(workflow):
                raise ValueError("workflow_execution_admission_residual_not_verified")
            checked = {artifact_ref_identity_key(original_ref)}
            for item in attempts:
                history_ref = item.basis.workflow_spec_ref
                identity = artifact_ref_identity_key(history_ref)
                if identity in checked:
                    continue
                prior = validate_core_model_json_artifact(
                    WorkflowSpec, self._ctx.store, history_ref
                )
                if compute_workflow_fingerprint(prior) != original_fingerprint:
                    raise ValueError("workflow_execution_admission_history_mismatch")
                checked.add(identity)
            residual = (
                workflow.model_copy(
                    update={
                        "nodes": [node for node in workflow.nodes if node.alias != terminal_alias]
                    }
                )
                if terminal_alias is not None
                else workflow
            )
            verify_workflow_execution_admission(
                self._ctx.store,
                ref,
                original_workflow_ref=original_ref,
                original_workflow=original,
                residual_workflow=residual,
                registry=self._registry,
                run_id=state.run_id,
            )

        attempts = (
            actual_run._read_active_runtime_invocation_attempts()
            if type(actual_run) is core_run.RunContext and actual_run.trace_path is not None
            else []
        )
        owner_records = (
            actual_run._read_active_runtime_owner_trace()
            if type(actual_run) is core_run.RunContext and actual_run.trace_path is not None
            else []
        )
        terminal_recovery_alias: str | None = None
        if not attempts and any(record.event == "NODE_STARTED" for record in owner_records):
            assert actual_run.trace_path is not None
            raise _WorkflowResumeFrontierUnreconciledError(
                run_id=actual_run.run_manifest.run_id,
                run_dir=actual_run.trace_path.parent,
                attempt_id=None,
                basis_ref=None,
            )
        if admission_ref is None and attempts:
            previous = attempts[0]

            def unreconciled() -> _WorkflowResumeFrontierUnreconciledError:
                assert actual_run.trace_path is not None
                return _WorkflowResumeFrontierUnreconciledError(
                    run_id=actual_run.run_manifest.run_id,
                    run_dir=actual_run.trace_path.parent,
                    attempt_id=previous.basis.attempt_id,
                    basis_ref=previous.basis_ref,
                )

            # A full-DAG replay has no right to repeat ordinary prior effects.
            # The bounded exception is the first managed node whose original
            # attempt is unknown and whose terminal child is freshly verified.
            if (
                not admission_eligible
                or len(attempts) != 1
                or not order
                or previous.basis.node_alias != order[0]
                or (previous.outcome is not None and previous.outcome.status != "unknown")
            ):
                raise unreconciled()
            first_invocation = invocations[order[0]]
            from polisyos.scientist.orchestration.engine.child_workflow import (
                ChildWorkflowOutcomeUnknownError,
                _ManagedSubWorkflowDispatch,
                _ref_payload,
                _verified_state,
            )
            from polisyos.scientist.orchestration.engine.sub_workflow import SubWorkflowNode
            from polisyos.scientist.orchestration.engine.workflow_spec import WorkflowSpec

            first_node = self._registry.get(first_invocation.node_id)
            if (
                type(first_node) is not SubWorkflowNode
                or first_invocation.condition is not None
                or first_invocation.timeout_s is not None
                or previous.basis.component_id != str(first_invocation.node_id)
            ):
                raise unreconciled()
            try:
                original_admission = previous.basis.workflow_execution_admission_ref
                if original_admission is None:
                    raise unreconciled()
                require_admission(original_admission, previous.basis.workflow_spec_ref)
                require_current_admission(
                    original_admission, previous.basis.workflow_spec_ref, terminal_alias=order[0]
                )
                original_workflow = WorkflowSpec.model_validate(
                    _ref_payload(
                        self._ctx.store,
                        previous.basis.workflow_spec_ref,
                        kind="scientist.workflow_spec",
                        schema="polisyos.scientist.orchestration.engine.WorkflowSpec",
                    )
                )
                if original_workflow != workflow:
                    raise unreconciled()
                previous_state = _verified_state(self._ctx.store, previous.basis.input_state_ref)
                dispatch = _ManagedSubWorkflowDispatch(
                    first_node, self._ctx, alias=order[0], timeout_s=None
                )
                dispatch.preflight_terminal_recovery(
                    state, original_basis_ref=previous.basis_ref, original_state=previous_state
                )
                terminal_recovery_alias = order[0]
            except ChildWorkflowOutcomeUnknownError:
                raise
            except _WorkflowResumeFrontierUnreconciledError:
                raise
            except _EXECUTOR_DEGRADED_ERRORS as exc:
                raise unreconciled() from exc
        if admission_ref is not None:
            if not admission_eligible:
                raise ValueError("workflow_execution_admission_sync_owner_not_established")
            if not attempts or any(
                item.basis.workflow_execution_admission_ref != admission_ref for item in attempts
            ):
                raise ValueError("workflow_execution_admission_owner_binding_mismatch")
            require_admission(admission_ref, attempts[0].basis.workflow_spec_ref)
            require_current_admission(admission_ref, attempts[0].basis.workflow_spec_ref)
            # Source continuity alone does not establish which prior effects
            # completed or which nodes may safely be dispatched again.
            raise ValueError("workflow_execution_admission_frontier_not_reconciled")
        elif admission_eligible and not attempts:
            try:
                if any(record.event in {"RUN_RESUMED", "NODE_STARTED"} for record in owner_records):
                    raise ValueError("workflow_execution_admission_original_not_established")
                from polisyos.scientist.orchestration.engine.execution_admission import (
                    persist_workflow_execution_admission,
                )

                admission_ref = persist_workflow_execution_admission(
                    self._ctx.store,
                    workflow,
                    self._registry,
                    workflow_ref=workflow_ref,
                    run_id=state.run_id,
                )
                require_admission(admission_ref, workflow_ref)
            except _EXECUTOR_DEGRADED_ERRORS as exc:
                admission_ref = None
                _executor_degraded(
                    operation="capture_workflow_execution_admission",
                    reason="workflow_execution_admission_not_established",
                    exc=exc,
                    details={"workflow_id": workflow.workflow_id},
                )
        self._workflow_execution_admission_ref = admission_ref
        state_input_ref = self._persist_state(initial_state, return_selected_profile=True)
        self._ctx.run.add_input(state_input_ref)
        if self._child_input_hook is not None:
            self._child_input_hook(workflow_ref, state_input_ref)
        self._cache = NodeResultCache(self._ctx.store, run_id=state.run_id)
        restored_entries = self._cache.seed_from_trace(self._ctx.run.trace_path)
        restored_from_checkpoint = self._cache.seed_from_entry_refs(
            self._checkpoint_cache_seed_refs
        )
        if restored_entries:
            self._ctx.logger.info(
                "Recovered %s cached node outcomes for run_id=%s",
                restored_entries,
                state.run_id,
            )
        if restored_from_checkpoint:
            self._ctx.logger.info(
                "Recovered %s cached node outcomes from checkpoint refs for run_id=%s",
                restored_from_checkpoint,
                state.run_id,
            )

        records: list[NodeRunRecord] = []
        failed: set[str] = set()
        blocked: set[str] = set()
        condition_skipped: set[str] = set()
        completed_nodes: list[str] = []
        workflow_fingerprint = compute_workflow_fingerprint(workflow)

        for alias in order:
            inv = invocations[alias]

            if any(dep in failed or dep in blocked for dep in inv.depends_on):
                record = NodeRunRecord(
                    alias=alias,
                    node_id=str(inv.node_id),
                    status="skip",
                    duration_ms=0,
                    skip_reason="upstream_failed",
                    skip_blocker=_skip_blocker_for_engine_skip(
                        alias=alias,
                        node_id=str(inv.node_id),
                        skip_reason="upstream_failed",
                        missing_input="upstream_dependency",
                        phase="dependency_resolution",
                    ),
                )
                records.append(record)
                blocked.add(alias)
                self._ctx.run.emit(
                    f"scientist.node.{alias}",
                    "NODE_SKIP",
                    metrics={"duration_ms": 0, "status_ok": 0},
                )
                continue

            # --- Condition evaluation ---
            if inv.condition is not None:
                try:
                    cond_result = evaluate_condition(inv.condition.expr, state)
                except ConditionSyntaxError as exc:
                    self._ctx.logger.error(
                        "Condition syntax error for node %s: %s",
                        alias,
                        exc,
                    )
                    cond_result = False

                if not cond_result:
                    if inv.condition.on_false == "fail":
                        record = NodeRunRecord(
                            alias=alias,
                            node_id=str(inv.node_id),
                            status="fail",
                            duration_ms=0,
                            error=NodeError(
                                code="node.condition_false",
                                message=f"Condition not met: {inv.condition.expr}",
                                details={"expr": inv.condition.expr, "on_false": "fail"},
                            ),
                        )
                        records.append(record)
                        failed.add(alias)
                        self._ctx.run.emit(
                            f"scientist.node.{alias}",
                            "NODE_FAIL",
                            metrics={"duration_ms": 0, "status_ok": 0},
                        )
                    else:
                        record = NodeRunRecord(
                            alias=alias,
                            node_id=str(inv.node_id),
                            status="skip",
                            duration_ms=0,
                            skip_reason="condition_false",
                            skip_blocker=_skip_blocker_for_engine_skip(
                                alias=alias,
                                node_id=str(inv.node_id),
                                skip_reason="condition_false",
                                missing_input=inv.condition.expr,
                                phase="condition_evaluation",
                            ),
                        )
                        records.append(record)
                        condition_skipped.add(alias)
                        self._ctx.run.emit(
                            f"scientist.node.{alias}",
                            "NODE_SKIP",
                            metrics={"duration_ms": 0, "status_ok": 0},
                        )
                    if workflow.error_policy == "fail_fast" and alias in failed:
                        break
                    continue

            try:
                node = _bind_node_params(self._registry.get(inv.node_id), inv.params)
            except NodeBindError as exc:
                self._ctx.logger.exception("Node %s bind failed", alias)
                record = NodeRunRecord(
                    alias=alias,
                    node_id=str(inv.node_id),
                    status="fail",
                    duration_ms=0,
                    error=NodeError(
                        code="node.bind_failed",
                        message=str(exc),
                        details={
                            "node": exc.node_label,
                            "param_keys": list(exc.param_keys),
                            "type": exc.error_type,
                        },
                    ),
                )
                records.append(record)
                failed.add(alias)
                self._ctx.run.emit(
                    f"scientist.node.{alias}",
                    "NODE_FAIL",
                    metrics={"duration_ms": 0, "status_ok": 0},
                )
                if self._ctx.metrics is not None:
                    self._ctx.metrics.record_node_completed(
                        alias=alias,
                        node_id=str(inv.node_id),
                        workflow_id=workflow.workflow_id,
                        status="fail",
                        duration_ms=0,
                        cache_hit=False,
                        retry_count=0,
                    )
                if workflow.error_policy == "fail_fast":
                    break
                continue
            span_attrs = {
                "polisyos.run_id": state.run_id,
                "polisyos.workflow_id": workflow.workflow_id,
                "polisyos.node.alias": alias,
                "polisyos.node.id": str(inv.node_id),
            }

            with (
                start_node_span(self._ctx.tracer, span_attrs) as span,
                ExitStack() as node_resources,
            ):
                self._ctx.run.emit(f"scientist.node.{alias}", "NODE_STARTED")
                if self._ctx.audit is not None:
                    self._ctx.audit.append(
                        run_id=state.run_id,
                        actor="engine",
                        action="NODE_STARTED",
                        metadata={"alias": alias, "node_id": str(inv.node_id)},
                    )
                if self._ctx.metrics is not None:
                    self._ctx.metrics.record_node_started(
                        alias=alias,
                        node_id=str(inv.node_id),
                        workflow_id=workflow.workflow_id,
                    )
                started = time.perf_counter()
                node_id = str(inv.node_id)
                cache_enabled = _should_cache(node_id)
                cache_key: str | None = None
                cache_hit = False
                cache_stored = False
                cache_entry_ref: ArtifactRef | None = None
                cache_bypass_reason: int | None = None
                prepared_read: PreparedSKGRead | None = None
                retained_hit_ref: ArtifactRef | None = None
                retained_ref: ArtifactRef | None = None
                query_execution_marker: int | None = None
                connection_query_fingerprints: tuple[str, ...] = ()
                node_context = self._ctx
                cache_bind_params = dict(inv.params or {})
                set_span_attribute(span, "polisyos.node.cache.enabled", cache_enabled)

                if cache_enabled:
                    if isinstance(node, CacheInputPreparer):
                        if inv.timeout_s is not None:
                            cache_bypass_reason = _CACHE_BYPASS_PREPARED_READ_TIMEOUT
                        else:
                            try:
                                if replay_source_ref is None:
                                    prepared_read = node.prepare_cache_input(
                                        _node_facing_context(self._ctx), state
                                    )
                                else:
                                    if not isinstance(self._ctx.store, FileSystemCAS):
                                        raise RetainedSKGSnapshotError(
                                            "retained_skg_local_cas_required"
                                        )
                                    index_dir = (
                                        Path(str(state.params["skg_index_dir"]))
                                        if state.params.get("skg_index_dir") is not None
                                        else Path(str(state.params["skg_db_path"])).parent
                                    )
                                    prepared_read = prepare_retained_skg_read(
                                        self._ctx.store,
                                        replay_source_ref,
                                        directory=_retained_snapshot_directory(self._ctx),
                                        index_dir=index_dir,
                                    )
                                if prepared_read is None:
                                    cache_bypass_reason = _CACHE_BYPASS_PREPARED_READ
                                else:
                                    node_resources.callback(prepared_read.close)
                                    node_context = replace(
                                        self._ctx,
                                        prepared_skg_read=prepared_read,
                                    )
                                    cache_bind_params["prepared_skg_read"] = (
                                        prepared_read.cache_binding(
                                            selector_version=_prepared_read_selector_version(
                                                node_id
                                            )
                                        )
                                    )
                            except _EXECUTOR_DEGRADED_ERRORS as exc:
                                if replay_source_ref is not None:
                                    raise RetainedSKGSnapshotError(
                                        "retained_skg_preparation_failed"
                                    ) from exc
                                cache_bypass_reason = _CACHE_BYPASS_PREPARED_READ
                                self._ctx.logger.warning(
                                    "Prepared SKG read unavailable for node %s: %s",
                                    alias,
                                    exc,
                                )
                            except Exception as exc:
                                if replay_source_ref is not None:
                                    raise RetainedSKGSnapshotError(
                                        "retained_skg_preparation_failed"
                                    ) from exc
                                if not _is_duckdb_error(exc):
                                    raise
                                cache_bypass_reason = _CACHE_BYPASS_PREPARED_READ
                                self._ctx.logger.warning(
                                    "Prepared SKG read unavailable for node %s: %s",
                                    alias,
                                    exc,
                                )
                    if prepared_read is not None and not isinstance(self._ctx.store, FileSystemCAS):
                        # A generic backend may compute a live result, but cannot
                        # publish this concrete CAS retained-source cache proof.
                        cache_bypass_reason = _CACHE_BYPASS_PREPARED_READ
                    try:
                        if cache_bypass_reason is None:
                            cache_key = compute_idempotency_key(
                                spec=node.spec,
                                state=state,
                                bind_params=cache_bind_params,
                            )
                    except (CanonViolation, ValueError, TypeError) as exc:
                        cache_bypass_reason = _CACHE_BYPASS_KEY_ERROR
                        self._ctx.logger.warning(
                            "Idempotency key generation failed for node %s: %s",
                            alias,
                            exc,
                        )
                    except _EXECUTOR_DEGRADED_ERRORS as exc:
                        cache_bypass_reason = _CACHE_BYPASS_KEY_ERROR
                        _executor_degraded(
                            operation="compute_idempotency_key",
                            reason="unexpected_cache_key_failure",
                            exc=exc,
                            details={"alias": alias, "node_id": node_id},
                        )
                else:
                    cache_bypass_reason = _CACHE_BYPASS_DISABLED

                # A live source may be replaced after preparation/key calculation.
                # Re-open once from the current path and disable this invocation's
                # key so fresh output cannot be read or stored under the old digest.
                # An explicitly selected retained replay remains fail-closed.
                if (
                    prepared_read is not None
                    and replay_source_ref is None
                    and not prepared_read.source_generation_matches()
                ):
                    prepared_read.close()
                    try:
                        rebound_read = node.prepare_cache_input(
                            _node_facing_context(self._ctx), state
                        )
                    except Exception as exc:
                        raise RetainedSKGSnapshotError(
                            "retained_skg_live_source_rebind_failed"
                        ) from exc
                    if rebound_read is None:
                        raise RetainedSKGSnapshotError("retained_skg_live_source_rebind_failed")
                    if not rebound_read.source_generation_matches():
                        rebound_read.close()
                        raise RetainedSKGSnapshotError("retained_skg_live_source_rebind_unstable")
                    prepared_read = rebound_read
                    node_resources.callback(prepared_read.close)
                    node_context = replace(self._ctx, prepared_skg_read=prepared_read)
                    cache_key = None
                    if cache_bypass_reason is None:
                        cache_bypass_reason = _CACHE_BYPASS_PREPARED_READ

                if cache_key is not None:
                    set_span_attribute(
                        span,
                        "polisyos.node.idempotency_key_prefix",
                        cache_key[:16],
                    )

                if cache_bypass_reason is not None:
                    self._ctx.run.emit(
                        f"scientist.node.{alias}",
                        "NODE_CACHE_BYPASS",
                        metrics={
                            "duration_ms": 0,
                            "cache_bypass": 1,
                            "reason_code": cache_bypass_reason,
                        },
                    )
                    set_span_attribute(
                        span,
                        "polisyos.node.cache.bypass_reason",
                        cache_bypass_reason,
                    )

                cached_outcome: NodeOutcome | None = None
                if cache_key is not None and self._cache is not None:
                    cached_outcome = self._cache.get(cache_key)
                    if cached_outcome is not None and isinstance(node, CacheHitValidator):
                        cache_hit_valid = _validate_cached_node_hit(
                            node, node_context, state, cached_outcome
                        )
                        if not cache_hit_valid:
                            self._cache.discard(cache_key)
                            cached_outcome = None
                            cache_bypass_reason = _CACHE_BYPASS_CACHE_HIT_VALIDATION
                            self._ctx.run.emit(
                                f"scientist.node.{alias}",
                                "NODE_CACHE_BYPASS",
                                metrics={
                                    "duration_ms": int((time.perf_counter() - started) * 1000),
                                    "cache_bypass": 1,
                                    "reason_code": _CACHE_BYPASS_CACHE_HIT_VALIDATION,
                                },
                            )
                    if cached_outcome is not None and prepared_read is not None:
                        retained_hit_ref = _reconcile_prepared_read_cache_hit(
                            ctx=self._ctx,
                            prepared_read=prepared_read,
                            cached_outcome=cached_outcome,
                            selected_ref=replay_source_ref,
                            node_id=node_id,
                            alias=alias,
                        )
                        if retained_hit_ref is None:
                            self._cache.discard(cache_key)
                            cached_outcome = None
                            cache_bypass_reason = _CACHE_BYPASS_PREPARED_READ
                            self._ctx.run.emit(
                                f"scientist.node.{alias}",
                                "NODE_CACHE_BYPASS",
                                metrics={
                                    "duration_ms": int((time.perf_counter() - started) * 1000),
                                    "cache_bypass": 1,
                                    "reason_code": _CACHE_BYPASS_PREPARED_READ,
                                },
                            )

                if cached_outcome is not None:
                    if prepared_read is not None and retained_hit_ref is not None:
                        self._ctx.run.add_input(retained_hit_ref)
                    try:
                        merged_cached_state = _merge_cached_outcome_state(
                            alias=alias,
                            node=node,
                            base_state=state,
                            outcome=cached_outcome,
                        )
                    except StateReplayIncompatible as exc:
                        if self._cache is not None and cache_key is not None:
                            self._cache.discard(cache_key)
                        cached_outcome = None
                        cache_hit = False
                        self._ctx.run.emit(
                            f"scientist.node.{alias}",
                            "NODE_CACHE_BYPASS",
                            metrics={
                                "duration_ms": int((time.perf_counter() - started) * 1000),
                                "cache_bypass": 1,
                                "reason_code": _CACHE_BYPASS_REPLAY_INCOMPATIBLE,
                            },
                        )
                        self._ctx.logger.warning(
                            "Node %s cache replay bypassed: %s",
                            alias,
                            exc,
                        )
                        set_span_attribute(
                            span,
                            "polisyos.node.cache.bypass_reason",
                            _CACHE_BYPASS_REPLAY_INCOMPATIBLE,
                        )
                    else:
                        receipt_ref: ArtifactRef | None = None
                        if prepared_read is not None and cache_key is not None:
                            try:
                                receipt_ref = _persist_prepared_read_receipt(
                                    ctx=self._ctx,
                                    run_id=state.run_id,
                                    node_id=node_id,
                                    cache_key=cache_key,
                                    prepared_read=prepared_read,
                                    cached_outcome=cached_outcome,
                                )
                            except _EXECUTOR_DEGRADED_ERRORS as exc:
                                self._ctx.logger.warning(
                                    "Prepared SKG cache receipt could not be stored "
                                    "for node %s: %s",
                                    alias,
                                    exc,
                                )
                            if receipt_ref is None:
                                if self._cache is not None:
                                    self._cache.discard(cache_key)
                                cached_outcome = None
                                cache_bypass_reason = _CACHE_BYPASS_PREPARED_READ
                                self._ctx.run.emit(
                                    f"scientist.node.{alias}",
                                    "NODE_CACHE_BYPASS",
                                    metrics={
                                        "duration_ms": int((time.perf_counter() - started) * 1000),
                                        "cache_bypass": 1,
                                        "reason_code": _CACHE_BYPASS_PREPARED_READ,
                                    },
                                )
                            else:
                                receipt_event = NodeEvent(
                                    level="info",
                                    code="skg.cache_read_receipt",
                                    message="Candidate SKG cache reuse receipt persisted.",
                                    attrs={
                                        "artifact_id": str(receipt_ref.artifact_id),
                                        "source_binding_schema_version": (
                                            prepared_read.source_binding_schema_version
                                        ),
                                        "source_snapshot_sha256": (
                                            prepared_read.source_snapshot_sha256
                                        ),
                                        "source_snapshot_authenticity": "not_established",
                                    },
                                )
                                outcome = cached_outcome.model_copy(
                                    update={
                                        "state": merged_cached_state,
                                        "events": [*cached_outcome.events, receipt_event],
                                        "artifacts": [*cached_outcome.artifacts, receipt_ref],
                                    }
                                )
                                cache_hit = True
                        else:
                            outcome = cached_outcome.model_copy(
                                update={"state": merged_cached_state}
                            )
                            cache_hit = True

                        if cache_hit:
                            self._ctx.run.emit(
                                f"scientist.node.{alias}",
                                "NODE_CACHE_HIT",
                                outputs=[receipt_ref] if receipt_ref is not None else None,
                                metrics={
                                    "duration_ms": int((time.perf_counter() - started) * 1000),
                                    "cache_hit": 1,
                                },
                            )

                if cached_outcome is None:
                    retry_policy = inv.retry or RetryPolicy()
                    branched_state = branch_state(
                        state,
                        write_paths=getattr(node.spec, "state_writes", ()),
                        enforce_write_scope=True,
                    )
                    node_state = branched_state.state
                    set_span_attribute(
                        span,
                        "polisyos.node.state_branch.isolated_paths",
                        ",".join(branched_state.journal.isolated_paths),
                    )
                    attempt_basis_refs: dict[str, tuple[ArtifactRef, int]] = {}

                    selected_params_snapshot = dict(inv.params or {})

                    def record_attempt_started(
                        attempt_number: int,
                        attempt_state: ExperimentState,
                        *,
                        selected_alias: str = alias,
                        selected_component_id: str = node_id,
                        selected_workflow_ref: ArtifactRef = workflow_ref,
                        attempt_bases: dict[str, tuple[ArtifactRef, int]] = attempt_basis_refs,
                        selected_node: object = node,
                        selected_params: dict[str, Any] = selected_params_snapshot,
                    ) -> str:
                        attempt_id = str(uuid4())
                        input_state_ref = self._persist_state(
                            attempt_state,
                            return_selected_profile=True,
                        )
                        implementation_identity = capture_engine_component_identity(
                            selected_node,
                            selected_component_id,
                            selected_params,
                        )
                        basis_ref = self._ctx.run._record_runtime_invocation_started(
                            attempt_id=attempt_id,
                            attempt_number=attempt_number,
                            workflow_spec_ref=selected_workflow_ref,
                            node_alias=selected_alias,
                            component_id=selected_component_id,
                            input_state_ref=input_state_ref,
                            implementation_identity=implementation_identity,
                            **(
                                {
                                    "execution_budget_contract": "admitted_workflow_budget_v1",
                                    "execution_deadline_at": None,
                                    "budget_middleware_active": False,
                                    "workflow_execution_admission_ref": admission_ref,
                                }
                                if admission_ref is not None
                                else {}
                            ),
                        )
                        attempt_bases[attempt_id] = (basis_ref, attempt_number)
                        return attempt_id

                    def record_attempt_completed(
                        attempt_id: str,
                        attempt_outcome: NodeOutcome | None,
                        *,
                        attempt_bases: dict[str, tuple[ArtifactRef, int]] = attempt_basis_refs,
                    ) -> None:
                        basis = attempt_bases.pop(attempt_id, None)
                        if basis is None:
                            raise ValueError("run_invocation_attempt_basis_missing")
                        basis_ref, attempt_number = basis
                        outcome_state_ref = (
                            self._persist_state(
                                attempt_outcome.state,
                                return_selected_profile=True,
                            )
                            if attempt_outcome is not None
                            else None
                        )
                        self._ctx.run._record_runtime_invocation_completed(
                            attempt_id=attempt_id,
                            attempt_number=attempt_number,
                            basis_ref=basis_ref,
                            status=(
                                attempt_outcome.status if attempt_outcome is not None else "unknown"
                            ),
                            outcome_state_ref=outcome_state_ref,
                            output_refs=(
                                list(attempt_outcome.artifacts)
                                if attempt_outcome is not None
                                else []
                            ),
                        )

                    def bind_attempt_context(
                        attempt_id: str,
                        *,
                        selected_context: ExecutionContext = node_context,
                        attempt_bases: dict[str, tuple[ArtifactRef, int]] = attempt_basis_refs,
                        selected_run_id: str = self._ctx.run.run_manifest.run_id,
                    ) -> ExecutionContext:
                        attempt_basis = attempt_bases.get(attempt_id)
                        if attempt_basis is None:
                            raise ValueError("run_invocation_attempt_context_basis_missing")
                        return replace(
                            selected_context,
                            _engine_invocation=_EngineInvocationBinding(
                                run_id=selected_run_id,
                                attempt_id=attempt_id,
                                basis_ref=attempt_basis[0],
                            ),
                        )

                    try:
                        if prepared_read is not None:
                            query_execution_marker = prepared_read.query_execution_marker()
                        from polisyos.scientist.orchestration.engine.sub_workflow import (
                            SubWorkflowNode,
                        )

                        dispatch_node = node
                        dispatch_timeout = inv.timeout_s
                        if type(node) is SubWorkflowNode:
                            from polisyos.scientist.orchestration.engine.child_workflow import (
                                _ManagedSubWorkflowDispatch,
                            )

                            dispatch_node = _ManagedSubWorkflowDispatch(
                                node,
                                self._ctx,
                                alias=alias,
                                timeout_s=inv.timeout_s,
                                recover_only=alias == terminal_recovery_alias,
                            )
                            # The local child owner refuses an unsupported timeout
                            # before any worker or child producer is dispatched.
                            dispatch_timeout = None
                        raw_outcome = execute_with_retry_sync(
                            dispatch_node,
                            node_context,
                            node_state,
                            retry_policy=retry_policy,
                            timeout_s=dispatch_timeout,
                            alias=alias,
                            dispatch_params=inv.params or {},
                            attempt_started=record_attempt_started,
                            attempt_completed=record_attempt_completed,
                            attempt_context=bind_attempt_context,
                        )
                        outcome = decode_node_outcome(_require_node_outcome(raw_outcome))
                    except NodeTimeoutError as exc:
                        if exc.code == "node.timeout_worker_unsupported":
                            self._ctx.logger.error(
                                "Node %s refused before timeout worker start", alias
                            )
                            error = NodeError(
                                code=exc.code,
                                message=str(exc),
                                details=dict(exc.details),
                            )
                        else:
                            self._ctx.logger.error("Node %s timed out", alias)
                            error = NodeError.for_timeout(
                                message=str(exc),
                                timeout_s=inv.timeout_s,
                            )
                            error.details.update(exc.details)
                        outcome = NodeOutcome(status="fail", state=state, error=error)
                    except RetryExhaustedError as exc:
                        self._ctx.logger.error("Node %s exhausted retries", alias)
                        state = _preserve_retry_spend(state, node_state)
                        outcome = NodeOutcome(
                            status="fail",
                            state=state,
                            error=NodeError(
                                code="node.retry_exhausted",
                                message=str(exc),
                                details={"max_retries": retry_policy.max_retries},
                            ),
                        )
                    except ValidationError as exc:
                        self._ctx.logger.exception("Node %s returned invalid outcome", alias)
                        outcome = NodeOutcome(
                            status="fail",
                            state=state,
                            error=NodeError(
                                code="node.invalid_outcome",
                                message="Node returned invalid outcome",
                                details={"error": str(exc)},
                            ),
                        )
                    except _NODE_EXECUTION_ERRORS as exc:
                        self._ctx.logger.exception("Node %s failed", alias)
                        outcome = NodeOutcome(
                            status="fail",
                            state=state,
                            error=NodeError(
                                code="node.exception",
                                message=str(exc),
                                details={"type": exc.__class__.__name__},
                            ),
                        )

                    if outcome.status == "fail":
                        state = _preserve_retry_spend(state, outcome.state)
                        outcome = outcome.model_copy(update={"state": state})

                    if prepared_read is not None and query_execution_marker is not None:
                        if prepared_read.source_generation_matches():
                            connection_query_fingerprints = prepared_read.query_fingerprints_since(
                                query_execution_marker
                            )

                    if (
                        prepared_read is not None
                        and connection_query_fingerprints
                        and outcome.status == "ok"
                    ):
                        try:
                            retained_ref, original_reference, retained_version_id = (
                                _prepare_prepared_read_success(
                                    ctx=self._ctx,
                                    prepared_read=prepared_read,
                                    outcome=outcome,
                                    selected_ref=replay_source_ref,
                                )
                            )
                        except _EXECUTOR_DEGRADED_ERRORS as exc:
                            if replay_source_ref is not None:
                                raise RetainedSKGSnapshotError(
                                    "retained_skg_selected_source_unavailable"
                                ) from exc
                            cache_key = None
                            cache_bypass_reason = _CACHE_BYPASS_PREPARED_READ
                            self._ctx.logger.warning(
                                "Retained SKG capture unavailable for node %s: %s",
                                alias,
                                exc,
                            )
                            self._ctx.run.emit(
                                f"scientist.node.{alias}",
                                "NODE_CACHE_BYPASS",
                                metrics={
                                    "duration_ms": int((time.perf_counter() - started) * 1000),
                                    "cache_bypass": 1,
                                    "reason_code": _CACHE_BYPASS_PREPARED_READ,
                                },
                            )
                        else:
                            _attach_prepared_read_success(
                                ctx=self._ctx,
                                prepared_read=prepared_read,
                                outcome=outcome,
                                retained_ref=retained_ref,
                                original_reference=original_reference,
                                retained_version_id=retained_version_id,
                                query_fingerprints=connection_query_fingerprints,
                                node_id=node_id,
                            )

                    if (
                        outcome.status == "ok"
                        and cache_key is not None
                        and self._cache is not None
                        and (prepared_read is None or retained_ref is not None)
                    ):
                        try:
                            entry_ref = self._cache.put(cache_key, node_id=node_id, outcome=outcome)
                            cache_entry_ref = entry_ref
                            cache_stored = True
                            self._ctx.run.emit(
                                f"scientist.node.{alias}",
                                "NODE_CACHE_STORE",
                                outputs=[entry_ref],
                                metrics={
                                    "duration_ms": int((time.perf_counter() - started) * 1000),
                                    "cache_store": 1,
                                },
                            )
                        except _EXECUTOR_DEGRADED_ERRORS as exc:
                            envelope = _executor_degraded(
                                operation="store_cache_entry",
                                reason="cache_bypass",
                                exc=exc,
                                details={"alias": alias, "node_id": node_id},
                            )
                            outcome.events.append(
                                NodeEvent(
                                    level="warn",
                                    message="Node result cache write bypassed",
                                    code="node.cache_bypass",
                                    attrs={
                                        "reason": str(envelope.get("reason", "cache_bypass")),
                                        "error_type": str(
                                            envelope.get("error_type", "runtime_error")
                                        ),
                                    },
                                )
                            )
                            self._ctx.run.emit(
                                f"scientist.node.{alias}",
                                "NODE_CACHE_BYPASS",
                                metrics={
                                    "duration_ms": 0,
                                    "cache_bypass": 1,
                                    "reason_code": _CACHE_BYPASS_STORE_ERROR,
                                },
                            )
                            set_span_attribute(
                                span,
                                "polisyos.node.cache.bypass_reason",
                                _CACHE_BYPASS_STORE_ERROR,
                            )
                    elif (
                        outcome.status == "ok"
                        and cache_key is not None
                        and self._cache is not None
                        and prepared_read is not None
                    ):
                        cache_bypass_reason = _CACHE_BYPASS_PREPARED_READ
                        self._ctx.run.emit(
                            f"scientist.node.{alias}",
                            "NODE_CACHE_BYPASS",
                            metrics={
                                "duration_ms": int((time.perf_counter() - started) * 1000),
                                "cache_bypass": 1,
                                "reason_code": _CACHE_BYPASS_PREPARED_READ,
                            },
                        )
                        set_span_attribute(
                            span,
                            "polisyos.node.cache.bypass_reason",
                            _CACHE_BYPASS_PREPARED_READ,
                        )

                outcome = outcome.model_copy(
                    update={
                        "state": _completed_producer_state(outcome.state),
                        "artifacts": _completed_producer_value(outcome.artifacts),
                    }
                )
                duration_ms = int((time.perf_counter() - started) * 1000)
                if self._ctx.metrics is not None:
                    self._ctx.metrics.record_node_completed(
                        alias=alias,
                        node_id=str(inv.node_id),
                        workflow_id=workflow.workflow_id,
                        status=outcome.status,
                        duration_ms=duration_ms,
                        cache_hit=cache_hit,
                        retry_count=0,
                    )
                if outcome.status == "ok":
                    state = outcome.state

                # Record provenance
                if self._provenance_dag is not None:
                    try:
                        ended_at = datetime.now(UTC)
                        started_at_dt = datetime.fromtimestamp(
                            ended_at.timestamp() - duration_ms / 1000,
                            tz=UTC,
                        )
                        if outcome.status == "ok":
                            input_refs: list[Any] = []
                            for dep in inv.depends_on or []:
                                input_refs.extend(self._node_outputs.get(dep, []))
                            self._provenance_dag.record_node_execution(
                                alias=alias,
                                node_id=node_id,
                                started_at=started_at_dt,
                                ended_at=ended_at,
                                input_refs=input_refs,
                                output_refs=list(outcome.artifacts),
                                params=dict(inv.params) if inv.params else {},
                            )
                            self._node_outputs[alias] = list(outcome.artifacts)
                        elif outcome.status == "fail":
                            self._provenance_dag.record_node_failure(
                                alias=alias,
                                node_id=node_id,
                                error=str(outcome.error.message) if outcome.error else "Unknown",
                                traceback=(
                                    outcome.error.details.get("type", "")
                                    if outcome.error and outcome.error.details
                                    else None
                                ),
                                started_at=started_at_dt,
                                ended_at=ended_at,
                            )
                    except _EXECUTOR_DEGRADED_ERRORS as exc:
                        envelope = _executor_degraded(
                            operation="record_provenance",
                            reason="provenance_record_failed",
                            exc=exc,
                            details={"alias": alias, "node_id": node_id},
                        )
                        outcome.events.append(
                            NodeEvent(
                                level="warn",
                                message="Node provenance recording degraded",
                                code="node.provenance_degraded",
                                attrs={
                                    "reason": str(
                                        envelope.get("reason", "provenance_record_failed")
                                    ),
                                    "error_type": str(envelope.get("error_type", "runtime_error")),
                                },
                            )
                        )

                _log_node_events(self._ctx.logger, alias, outcome.events)
                add_span_events(span, outcome.events)
                set_span_attribute(span, "polisyos.node.status", outcome.status)
                set_span_attribute(span, "polisyos.node.duration_ms", duration_ms)
                set_span_attribute(span, "polisyos.node.cache.hit", cache_hit)
                set_span_attribute(span, "polisyos.node.cache.store", cache_stored)

                status_event = {
                    "ok": "NODE_OK",
                    "skip": "NODE_SKIP",
                    "fail": "NODE_FAIL",
                }[outcome.status]
                self._ctx.run.emit(
                    f"scientist.node.{alias}",
                    status_event,
                    outputs=outcome.artifacts,
                    metrics={
                        "duration_ms": duration_ms,
                        "status_ok": 1 if outcome.status == "ok" else 0,
                    },
                )

                if self._ctx.audit is not None:
                    audit_action = "NODE_COMPLETED" if outcome.status == "ok" else "NODE_FAILED"
                    self._ctx.audit.append(
                        run_id=state.run_id,
                        actor="engine",
                        action=audit_action,
                        artifact_refs=list(outcome.artifacts) if outcome.artifacts else None,
                        metadata={
                            "alias": alias,
                            "node_id": node_id,
                            "status": outcome.status,
                            "duration_ms": duration_ms,
                            "cache_hit": cache_hit,
                            "error": str(outcome.error) if outcome.error else None,
                        },
                    )

                if outcome.status == "fail":
                    failed.add(alias)

                if outcome.status == "ok":
                    completed_nodes.append(alias)
                    if self._checkpoint_hook is not None:
                        checkpoint_result = self._checkpoint_hook.on_node_complete(
                            state=state,
                            alias=alias,
                            node_id=node_id,
                            completed_nodes=list(completed_nodes),
                            workflow_id=workflow.workflow_id,
                            workflow_fingerprint=workflow_fingerprint,
                            cache_entry_ref=cache_entry_ref,
                        )
                        if checkpoint_result is not None:
                            checkpoint_state = branch_state(
                                state,
                                write_paths=("last_checkpoint_ref",),
                            ).state
                            checkpoint_state.last_checkpoint_ref = checkpoint_result.checkpoint_ref
                            state = checkpoint_state
                            self._ctx.run.emit(
                                "scientist.checkpoint",
                                "CHECKPOINT_CREATED",
                                outputs=[checkpoint_result.checkpoint_ref],
                                metrics={
                                    "sequence_number": checkpoint_result.sequence_number,
                                    "duration_ms": checkpoint_result.duration_ms,
                                },
                            )
                            if self._ctx.audit is not None:
                                self._ctx.audit.append(
                                    run_id=state.run_id,
                                    actor="engine",
                                    action="CHECKPOINT_CREATED",
                                    artifact_refs=[checkpoint_result.checkpoint_ref],
                                    metadata={
                                        "sequence_number": checkpoint_result.sequence_number,
                                        "alias": alias,
                                    },
                                )

                record = NodeRunRecord(
                    alias=alias,
                    node_id=str(inv.node_id),
                    status=outcome.status,
                    duration_ms=duration_ms,
                    artifacts=list(outcome.artifacts),
                    error=outcome.error,
                    skip_reason=(
                        _outcome_skip_reason(outcome) if outcome.status == "skip" else None
                    ),
                    skip_blocker=_skip_blocker_for_outcome(
                        alias=alias,
                        node_id=str(inv.node_id),
                        outcome=outcome,
                    ),
                )
                records.append(record)

                if outcome.status == "fail" and workflow.error_policy == "fail_fast":
                    break

        overall_status = WorkflowExecutionStatus.from_failures(bool(failed)).value
        if self._ctx.metrics is not None:
            self._ctx.metrics.record_workflow_completed(
                workflow_id=workflow.workflow_id,
                status=overall_status,
                duration_ms=int((time.perf_counter() - workflow_started) * 1000),
                node_count=len(records),
            )
        run_manifest = getattr(self._ctx.run, "run_manifest", None)
        registered_outputs = getattr(run_manifest, "outputs", ())
        for output_ref in _selected_successful_node_output_refs(
            records,
            selected_artifacts=state.artifacts_index.values(),
            existing_outputs=registered_outputs,
        ):
            try:
                verification = self._ctx.store.verify(output_ref)
            except _EXECUTOR_DEGRADED_ERRORS as exc:
                self._ctx.logger.warning(
                    "Skipping unverified selected node output for run_id=%s: %s",
                    state.run_id,
                    exc,
                )
                continue
            if not verification.ok:
                self._ctx.logger.warning(
                    "Skipping selected node output with failed CAS verification for run_id=%s: %s",
                    state.run_id,
                    verification.error,
                )
                continue
            self._ctx.run.add_output(output_ref)
        prior_state_ref = self._persist_state(state, return_selected_profile=True)
        self._ctx.run.add_output(prior_state_ref)
        report = WorkflowReport(
            workflow_id=workflow.workflow_id,
            run_id=state.run_id,
            error_policy=workflow.error_policy,
            status=overall_status,
            nodes=records,
        )

        report_ref = self._persist_report(report)
        research_dag_ref = (
            _persist_workflow_research_dag(self._ctx, workflow, state, records)
            if _workflow_selects_research_dag(workflow, state)
            else None
        )
        if research_dag_ref is not None:
            research_dag_ref = _admit_workflow_research_dag(self._ctx, workflow, research_dag_ref)
        final_state, output_refs = _bind_workflow_finalization_outputs(
            state, report_ref, research_dag_ref
        )
        final_state_ref = self._persist_state(final_state, return_selected_profile=True)

        self._ctx.run.add_output(final_state_ref)
        self._ctx.run.add_output(report_ref)
        finalization = WorkflowStateFinalization.create(
            run_id=state.run_id,
            workflow_id=workflow.workflow_id,
            workflow_spec_ref=workflow_ref,
            prior_state_ref=prior_state_ref,
            final_state_ref=final_state_ref,
            output_refs=output_refs,
        )
        finalization_ref = self._ctx.store.put_json(
            finalization.model_dump(mode="json"),
            PutOptions(
                kind=FINALIZATION_KIND,
                media_type="application/json",
                schema=SchemaInfo(
                    name=FINALIZATION_SCHEMA_NAME,
                    version=FINALIZATION_SCHEMA_VERSION,
                ),
                tenant_context=self._ctx.run.artifact_tenant_context(),
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
        self._ctx.run.add_output(finalization_ref)

        # Finalize and persist provenance DAG
        if self._provenance_dag is not None:
            try:
                self._provenance_dag.finalize()
                prov_json = self._provenance_dag.to_prov_json()
                prov_ref = self._ctx.store.put_json(
                    prov_json,
                    PutOptions(
                        kind="scientist.provenance.run_dag",
                        media_type="application/json",
                    ),
                )
                self._ctx.run.add_output(prov_ref)
            except _EXECUTOR_DEGRADED_ERRORS as exc:
                _executor_degraded(
                    operation="finalize_provenance",
                    reason="provenance_finalize_failed",
                    exc=exc,
                    details={"workflow_id": workflow.workflow_id},
                )

        errors_payload: list[dict[str, object]] = [
            {
                "node": rec.alias,
                "code": rec.error.code,
                "message": rec.error.message,
            }
            for rec in records
            if rec.status == "fail" and rec.error is not None
        ]

        run_ref = self._ctx.run.finalize(
            status=overall_status,
            errors=errors_payload or None,
            workflow_finalization_ref=finalization_ref,
        )

        return WorkflowExecutionResult(state=final_state, report=report, run_ref=run_ref)

    def _persist_workflow_spec(
        self,
        workflow: WorkflowSpec,
        *,
        return_selected_profile: bool = False,
    ) -> ArtifactRef:
        return self._ctx.store.put_json(
            workflow.model_dump(),
            PutOptions(
                kind=workflow.ARTIFACT_KIND,
                media_type=workflow.ARTIFACT_MEDIA_TYPE,
                schema=SchemaInfo(
                    name=workflow.ARTIFACT_SCHEMA_NAME,
                    version=workflow.ARTIFACT_SCHEMA_VERSION,
                ),
                tenant_context=self._ctx.run.artifact_tenant_context(),
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=return_selected_profile,
        )

    def _persist_state(
        self,
        state: ExperimentState,
        *,
        return_selected_profile: bool = False,
    ) -> ArtifactRef:
        return self._ctx.store.put_json(
            state.model_dump(),
            PutOptions(
                kind="scientist.experiment_state",
                media_type="application/json",
                schema=SchemaInfo(
                    name="polisyos.scientist.orchestration.engine.ExperimentState",
                    version=state.schema_version,
                ),
                tenant_context=self._ctx.run.artifact_tenant_context(),
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=return_selected_profile,
        )

    def _persist_report(self, report: WorkflowReport) -> ArtifactRef:
        return self._ctx.store.put_json(
            report._validated_payload(),
            PutOptions(
                kind=report.ARTIFACT_KIND,
                media_type=report.ARTIFACT_MEDIA_TYPE,
                schema=SchemaInfo(
                    name=report.ARTIFACT_SCHEMA_NAME,
                    version=report.ARTIFACT_SCHEMA_VERSION,
                ),
                tenant_context=self._ctx.run.artifact_tenant_context(),
            ),
            return_selected_profile=True,
        )
