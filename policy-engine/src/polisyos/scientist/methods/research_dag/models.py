"""Typed research DAG contracts for Scientist runs."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, model_validator

from polisyos.core.artifacts.manifest import ArtifactRef, artifact_ref_identity_key
from polisyos.core.contracts import (
    ExecutionPlanRef,
    MethodCatalogSnapshotRef,
    MethodCompositionGroup,
    MethodExecutionBundleRef,
    MethodInputPortSource,
    PreflightReportRef,
    ProgramGraphRef,
)

FORBIDDEN_PUBLIC_METADATA_TOKENS: tuple[str, ...] = (
    "hidden_benchmark",
    "hidden_eval",
    "hidden_holdout",
    "private_eval",
    "raw_transcript",
    "system_prompt",
    "developer_prompt",
)
FORBIDDEN_PUBLIC_ARTIFACT_KIND_TOKENS: tuple[str, ...] = (
    "hidden_benchmark",
    "hidden_eval",
    "hidden_holdout",
    "private_eval",
)


class ResearchNodeType(str, Enum):
    """High-level research action families preserved in the DAG."""

    QUESTION = "question"
    PLAN = "plan"
    SOURCE_ACQUISITION = "source_acquisition"
    SOURCE_READ = "source_read"
    EXTRACTION = "extraction"
    VERIFICATION = "verification"
    SYNTHESIS = "synthesis"
    CRITIQUE = "critique"
    GOVERNANCE = "governance"
    PUBLICATION = "publication"
    METHOD_EXECUTION = "method_execution"


class ResearchDAGNode(BaseModel):
    """One replayable, high-signal research action."""

    model_config = ConfigDict(extra="forbid")

    node_id: str = Field(min_length=1)
    node_type: ResearchNodeType
    run_id: str = Field(min_length=1)
    workflow_id: str | None = None
    producer: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    artifact_refs: list[ArtifactRef] = Field(default_factory=list)
    claim_ids: list[str] = Field(default_factory=list)
    input_fingerprint: str | None = None
    output_fingerprint: str | None = None
    safety_labels: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class ResearchEdgeType(str, Enum):
    """Typed relationships between research DAG nodes."""

    DEPENDS_ON = "depends_on"
    SUPPORTS = "supports"
    REFUTES = "refutes"
    SUMMARIZES = "summarizes"
    DERIVES = "derives"
    GATES = "gates"
    SUPERSEDES = "supersedes"


class ResearchDAGEdge(BaseModel):
    """Directed relation between two research nodes."""

    model_config = ConfigDict(extra="forbid")

    source_node_id: str = Field(min_length=1)
    target_node_id: str = Field(min_length=1)
    edge_type: ResearchEdgeType
    claim_ids: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class MethodBranchOccurrenceAudit(BaseModel):
    """Bounded audit projection of one planned method and its actual occurrences."""

    model_config = ConfigDict(extra="forbid")

    node_id: StrictStr = Field(min_length=1)
    method_fqn: StrictStr = Field(min_length=1)
    method_version: StrictStr | None = None
    schedule_index: int = Field(ge=0)
    prerequisite_node_ids: tuple[StrictStr, ...] = ()
    input_ports: dict[StrictStr, MethodInputPortSource] | None = None
    occurrence_ids: tuple[StrictStr, ...] = ()
    observed_method_identities: tuple[StrictStr, ...] = ()
    method_abi_digests: tuple[StrictStr, ...] = ()
    method_build_digests: tuple[StrictStr, ...] = ()
    actual_backends: tuple[StrictStr, ...] = ()
    method_seeds: tuple[int, ...] = ()
    method_identity_status: Literal["matched", "mismatch", "not_observed"]
    execution_status: Literal["not_observed", "planned", "succeeded", "failed", "skipped", "mixed"]
    input_state_refs: tuple[ArtifactRef, ...] = ()
    input_state_digests: tuple[StrictStr, ...] = ()
    output_refs: tuple[ArtifactRef, ...] = ()
    preflight_diagnostic_codes: tuple[StrictStr, ...] = ()
    dispatch_elapsed_ms: float | None = Field(default=None, ge=0)
    runner_wall_time_ms: float | None = Field(default=None, ge=0)
    runner_cpu_time_ms: float | None = Field(default=None, ge=0)
    runner_compile_time_ms: float | None = Field(default=None, ge=0)
    exclusion_reason: StrictStr | None = None
    target_binding_status: Literal["not_established"] = "not_established"
    uncertainty_status: Literal["not_established"] = "not_established"

    @model_validator(mode="after")
    def _validate_occurrence_identity(self) -> MethodBranchOccurrenceAudit:
        if len(self.occurrence_ids) != len(set(self.occurrence_ids)):
            raise ValueError("method branch occurrence ids must be unique per node")
        if len(self.input_state_digests) != len(set(self.input_state_digests)):
            raise ValueError("method branch input-state digests must be unique per node")
        if self.method_identity_status == "not_observed" and self.occurrence_ids:
            raise ValueError("observed method branch rows cannot lack method identity")
        if self.method_identity_status == "matched" and not self.occurrence_ids:
            raise ValueError("matched method branch identity requires actual occurrences")
        return self


class MethodBranchAudit(BaseModel):
    """Content-bound audit joining plan, preflight, catalog, and method execution."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1.0"] = "1.0"
    audit_id: StrictStr = Field(min_length=1)
    run_id: StrictStr = Field(min_length=1)
    workflow_id: StrictStr = Field(min_length=1)
    execution_plan_ref: ExecutionPlanRef
    catalog_snapshot_ref: MethodCatalogSnapshotRef
    preflight_report_ref: PreflightReportRef
    program_graph_ref: ProgramGraphRef
    method_execution_bundle_ref: MethodExecutionBundleRef
    environment_manifest_ref: ArtifactRef | None = None
    plan_hash: StrictStr = Field(min_length=32)
    catalog_hash: StrictStr = Field(min_length=32)
    dependency_resolution_hash: StrictStr | None = Field(default=None, min_length=32)
    execution_order: tuple[StrictStr, ...] = ()
    composition_groups: tuple[MethodCompositionGroup, ...] = ()
    occurrences: tuple[MethodBranchOccurrenceAudit, ...] = ()
    audit_status: Literal["reconciled", "partial", "blocked"]
    limitations: tuple[StrictStr, ...] = ()
    execution_plan_binding_status: Literal["reconciled", "not_established"] = "not_established"
    target_binding_status: Literal["not_established"] = "not_established"

    @model_validator(mode="after")
    def _validate_branch_audit(self) -> MethodBranchAudit:
        occurrence_ids = [
            occurrence_id for row in self.occurrences for occurrence_id in row.occurrence_ids
        ]
        if len(occurrence_ids) != len(set(occurrence_ids)):
            raise ValueError("method branch occurrence ids must be unique across the audit")
        node_ids = [row.node_id for row in self.occurrences]
        if len(node_ids) != len(set(node_ids)):
            raise ValueError("method branch node ids must be unique")
        if len(self.execution_order) != len(set(self.execution_order)):
            raise ValueError("method branch execution order must be unique")
        if self.audit_status != "reconciled" and not self.limitations:
            raise ValueError("partial or blocked method branch audit requires a limitation")
        if self.audit_status == "reconciled" and not self.occurrences:
            raise ValueError("reconciled method branch audit requires occurrence rows")
        if self.audit_status == "reconciled" and self.execution_plan_binding_status != "reconciled":
            raise ValueError("reconciled method branch audit requires exact plan lineage")
        if any(is_hidden_artifact_ref(ref) for ref in self.artifact_refs()):
            raise ValueError("method branch audit cannot expose hidden artifact refs")
        return self

    def artifact_refs(self) -> tuple[ArtifactRef, ...]:
        """Return the exact source refs that this audit depends on."""

        refs = [
            self.execution_plan_ref,
            self.catalog_snapshot_ref,
            self.preflight_report_ref,
            self.program_graph_ref,
            self.method_execution_bundle_ref,
        ]
        if self.environment_manifest_ref is not None:
            refs.append(self.environment_manifest_ref)
        for occurrence in self.occurrences:
            refs.extend(occurrence.input_state_refs)
            refs.extend(occurrence.output_refs)
        unique: dict[tuple[str, str, str, str | None], ArtifactRef] = {}
        for ref in refs:
            unique.setdefault(artifact_ref_identity_key(ref), ref)
        return tuple(unique.values())


class SearchLedgerCandidateAudit(BaseModel):
    """Machine-readable status and reason for one declared search candidate."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schedule_index: int = Field(ge=0)
    candidate_id: StrictStr = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    status: Literal["evaluated", "rejected", "frontier"]
    reason: StrictStr | None = Field(default=None, min_length=1, max_length=512)

    @model_validator(mode="after")
    def _validate_rejection_reason(self) -> SearchLedgerCandidateAudit:
        if self.status == "rejected" and not self.reason:
            raise ValueError("search_ledger_audit_rejection_reason_required")
        return self


class SearchLedgerAudit(BaseModel):
    """Candidate-only machine projection of one CAS-backed SearchLedger."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["1.0"] = "1.0"
    ledger_id: StrictStr = Field(min_length=1, max_length=128)
    run_id: StrictStr = Field(min_length=1, max_length=128)
    workflow_id: StrictStr = Field(min_length=1, max_length=128)
    search_ledger_ref: ArtifactRef
    search_space_version: StrictStr = Field(min_length=1, max_length=64)
    generator_version: StrictStr = Field(min_length=1, max_length=64)
    seed: StrictInt | None = Field(default=None, ge=0)
    evaluation_budget: StrictInt | None = Field(default=None, ge=0)
    base_execution_plan_ref: ExecutionPlanRef | None = None
    base_execution_plan_hash: StrictStr | None = Field(
        default=None,
        pattern=r"^sha256:[0-9a-f]{64}$",
    )
    catalog_snapshot_ref: MethodCatalogSnapshotRef | None = None
    catalog_snapshot_hash: StrictStr | None = Field(
        default=None,
        pattern=r"^sha256:[0-9a-f]{64}$",
    )
    preflight_report_ref: PreflightReportRef | None = None
    preflight_report_hash: StrictStr | None = Field(
        default=None,
        pattern=r"^sha256:[0-9a-f]{64}$",
    )
    candidate_rows: tuple[SearchLedgerCandidateAudit, ...] = Field(min_length=1)
    frontier_candidate_ids: tuple[StrictStr, ...] = ()
    selected_candidate_id: StrictStr | None = Field(
        default=None,
        pattern=r"^sha256:[0-9a-f]{64}$",
    )
    stop_reason: Literal[
        "finite_space_exhausted",
        "evaluation_budget_reached",
        "interrupted",
        "open_generation",
        "unknown",
    ]
    finite_space_declared: bool
    completion_status: Literal["complete_finite_space", "open", "not_established"]
    selection_status: Literal[
        "selected_after_complete_search",
        "best_so_far",
        "not_available",
    ]
    search_space_fingerprint: StrictStr = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    trace_fingerprint: StrictStr = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    authority_purpose: Literal["candidate_search_audit"] = "candidate_search_audit"
    may_not_use_for: tuple[
        Literal[
            "scientific_admissibility",
            "effect_authority",
            "publication_authority",
            "unbounded_optimality",
            "multi_period_feasibility",
        ],
        ...,
    ] = (
        "scientific_admissibility",
        "effect_authority",
        "publication_authority",
        "unbounded_optimality",
        "multi_period_feasibility",
    )

    @model_validator(mode="after")
    def _validate_search_audit(self) -> SearchLedgerAudit:
        if self.search_ledger_ref.kind != "scientist.execution_plan_search_ledger":
            raise ValueError("search_ledger_audit_ref_kind_mismatch")
        if self.search_ledger_ref.manifest_profile_sha256 is None:
            raise ValueError("search_ledger_audit_ref_profile_required")
        expected_source_kinds = (
            (self.base_execution_plan_ref, "scientist.execution_plan"),
            (self.catalog_snapshot_ref, "foundry.method_catalog_snapshot"),
            (self.preflight_report_ref, "scientist.preflight_report"),
        )
        if any(ref is not None and ref.kind != kind for ref, kind in expected_source_kinds):
            raise ValueError("search_ledger_audit_source_kind_mismatch")
        candidate_ids = tuple(row.candidate_id for row in self.candidate_rows)
        if len(candidate_ids) != len(set(candidate_ids)):
            raise ValueError("search_ledger_audit_candidate_ids_not_unique")
        if tuple(row.schedule_index for row in self.candidate_rows) != tuple(
            range(len(self.candidate_rows))
        ):
            raise ValueError("search_ledger_audit_schedule_not_canonical")
        expected_frontier = tuple(
            row.candidate_id for row in self.candidate_rows if row.status == "frontier"
        )
        if self.frontier_candidate_ids != expected_frontier:
            raise ValueError("search_ledger_audit_frontier_mismatch")
        if self.selected_candidate_id is not None:
            selected = next(
                (
                    row
                    for row in self.candidate_rows
                    if row.candidate_id == self.selected_candidate_id
                ),
                None,
            )
            if selected is None or selected.status != "evaluated":
                raise ValueError("search_ledger_audit_selected_candidate_unchecked")
        exact_basis = all(
            ref is not None and ref.manifest_profile_sha256 is not None
            for ref in (
                self.base_execution_plan_ref,
                self.catalog_snapshot_ref,
                self.preflight_report_ref,
            )
        ) and all(
            value is not None
            for value in (
                self.base_execution_plan_hash,
                self.catalog_snapshot_hash,
                self.preflight_report_hash,
                self.seed,
                self.evaluation_budget,
            )
        )
        if self.finite_space_declared != exact_basis:
            raise ValueError("search_ledger_audit_finite_basis_not_reconciled")
        if self.stop_reason == "finite_space_exhausted":
            if not self.finite_space_declared or self.frontier_candidate_ids:
                raise ValueError("search_ledger_audit_exhaustion_not_proven")
            expected_completion = "complete_finite_space"
        elif self.finite_space_declared:
            expected_completion = "open"
        else:
            expected_completion = "not_established"
        if self.completion_status != expected_completion:
            raise ValueError("search_ledger_audit_completion_status_mismatch")
        expected_selection = (
            "not_available"
            if self.selected_candidate_id is None
            else (
                "selected_after_complete_search"
                if self.completion_status == "complete_finite_space"
                else "best_so_far"
            )
        )
        if self.selection_status != expected_selection:
            raise ValueError("search_ledger_audit_selection_status_mismatch")
        return self

    def artifact_refs(self) -> tuple[ArtifactRef, ...]:
        """Return the exact ledger ref that anchors this audit projection."""
        return (self.search_ledger_ref,)


class ResearchDAGArtifact(BaseModel):
    """CAS-persisted research DAG sidecar for one Scientist run."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1.0", "1.1", "1.2"] = "1.2"
    run_id: str = Field(min_length=1)
    workflow_id: str = Field(min_length=1)
    nodes: list[ResearchDAGNode] = Field(min_length=1)
    edges: list[ResearchDAGEdge] = Field(default_factory=list)
    claim_ledger_ref: ArtifactRef | None = None
    method_branch_audits: list[MethodBranchAudit] = Field(default_factory=list)
    search_ledger_audits: list[SearchLedgerAudit] = Field(default_factory=list)
    hidden_content_redacted: bool = True
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_graph_shape(self) -> ResearchDAGArtifact:
        node_ids = [node.node_id for node in self.nodes]
        node_id_set = set(node_ids)
        if len(node_ids) != len(node_id_set):
            raise ValueError("ResearchDAGArtifact node_id values must be unique")
        audit_ids = [audit.audit_id for audit in self.method_branch_audits]
        if len(audit_ids) != len(set(audit_ids)):
            raise ValueError("ResearchDAGArtifact method branch audit ids must be unique")
        if self.schema_version == "1.0" and self.method_branch_audits:
            raise ValueError("ResearchDAGArtifact method branch audits require schema 1.1")
        if any(
            audit.run_id != self.run_id or audit.workflow_id != self.workflow_id
            for audit in self.method_branch_audits
        ):
            raise ValueError("ResearchDAGArtifact method branch identity mismatch")
        search_ledger_ids = [audit.ledger_id for audit in self.search_ledger_audits]
        if len(search_ledger_ids) != len(set(search_ledger_ids)):
            raise ValueError("ResearchDAGArtifact search ledger ids must be unique")
        if self.schema_version != "1.2" and self.search_ledger_audits:
            raise ValueError("ResearchDAGArtifact search ledger audits require schema 1.2")
        if any(
            audit.run_id != self.run_id or audit.workflow_id != self.workflow_id
            for audit in self.search_ledger_audits
        ):
            raise ValueError("ResearchDAGArtifact search ledger identity mismatch")
        for node in self.nodes:
            if node.run_id != self.run_id:
                raise ValueError(
                    "ResearchDAGArtifact node run_id values must match artifact run_id"
                )
            if node.workflow_id is not None and node.workflow_id != self.workflow_id:
                raise ValueError(
                    "ResearchDAGArtifact node workflow_id values must match artifact workflow_id"
                )
        for edge in self.edges:
            if edge.source_node_id not in node_id_set:
                raise ValueError(f"Research DAG edge source is orphaned: {edge.source_node_id}")
            if edge.target_node_id not in node_id_set:
                raise ValueError(f"Research DAG edge target is orphaned: {edge.target_node_id}")
        _raise_if_cyclic(self.nodes, self.edges)
        if self.hidden_content_redacted:
            _raise_if_forbidden_public_metadata(self.metadata, path="metadata")
            for node in self.nodes:
                for ref in node.artifact_refs:
                    if is_hidden_artifact_ref(ref):
                        raise ValueError(
                            f"Research DAG public export contains hidden artifact ref: {ref.kind}"
                        )
                _raise_if_forbidden_public_metadata(
                    node.metadata,
                    path=f"nodes.{node.node_id}.metadata",
                )
            for index, edge in enumerate(self.edges):
                _raise_if_forbidden_public_metadata(edge.metadata, path=f"edges.{index}.metadata")
            for audit in self.search_ledger_audits:
                if is_hidden_artifact_ref(audit.search_ledger_ref):
                    raise ValueError("Research DAG public export contains hidden search ledger ref")
        return self


def has_forbidden_public_metadata(value: Any) -> bool:
    """Return whether a value carries hidden eval/transcript metadata keys."""

    try:
        _raise_if_forbidden_public_metadata(value, path="value")
    except ValueError:
        return True
    return False


def is_hidden_artifact_ref(ref: ArtifactRef) -> bool:
    """Return whether an artifact ref should be excluded from public DAG exports."""

    kind = str(ref.kind).lower()
    return any(token in kind for token in FORBIDDEN_PUBLIC_ARTIFACT_KIND_TOKENS)


def _raise_if_forbidden_public_metadata(value: Any, *, path: str) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            lowered = str(key).lower()
            if any(token in lowered for token in FORBIDDEN_PUBLIC_METADATA_TOKENS):
                raise ValueError(
                    f"Research DAG public export contains forbidden metadata: {path}.{key}"
                )
            _raise_if_forbidden_public_metadata(item, path=f"{path}.{key}")
    elif isinstance(value, list | tuple):
        for index, item in enumerate(value):
            _raise_if_forbidden_public_metadata(item, path=f"{path}[{index}]")


def _raise_if_cyclic(nodes: list[ResearchDAGNode], edges: list[ResearchDAGEdge]) -> None:
    outgoing: dict[str, list[str]] = {node.node_id: [] for node in nodes}
    indegree: dict[str, int] = {node.node_id: 0 for node in nodes}
    for edge in edges:
        outgoing[edge.source_node_id].append(edge.target_node_id)
        indegree[edge.target_node_id] += 1

    queue = [node_id for node_id, degree in indegree.items() if degree == 0]
    visited = 0
    while queue:
        current = queue.pop()
        visited += 1
        for child in outgoing[current]:
            indegree[child] -= 1
            if indegree[child] == 0:
                queue.append(child)
    if visited != len(nodes):
        raise ValueError("Research DAG edges must be acyclic")


__all__ = [
    "FORBIDDEN_PUBLIC_ARTIFACT_KIND_TOKENS",
    "FORBIDDEN_PUBLIC_METADATA_TOKENS",
    "ResearchDAGArtifact",
    "ResearchDAGEdge",
    "ResearchDAGNode",
    "ResearchEdgeType",
    "MethodBranchAudit",
    "MethodBranchOccurrenceAudit",
    "ResearchNodeType",
    "SearchLedgerAudit",
    "SearchLedgerCandidateAudit",
    "has_forbidden_public_metadata",
    "is_hidden_artifact_ref",
]
