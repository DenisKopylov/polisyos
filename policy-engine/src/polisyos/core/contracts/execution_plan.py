"""Execution-plan contracts for unified LLM policy cycle."""

from __future__ import annotations

from datetime import datetime
from typing import Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictStr, field_validator, model_validator

from polisyos.common.timestamps import ensure_utc, utc_now
from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.core.canon import fingerprint
from polisyos.core.canon.canon_json import CanonSpec
from polisyos.core.contracts.method_input import (
    MethodInputPortSource,
    validate_method_input_port_name,
)
from polisyos.core.contracts.resource_policy import JSON_SAFE_INTEGER_MAX, ResolvedLimit
from polisyos.core.contracts.scientist import (
    DiscoveryTaskProfileRef,
    GraphHypothesisRef,
    GraphHypothesisSetRef,
)
from polisyos.ir import CausalQuery
from polisyos.ir.analytics import (
    TruthfulnessTier,
    parse_truthfulness_scope,
    parse_truthfulness_status,
    parse_truthfulness_tier,
    reconcile_truthfulness_tiers,
)

DiagnosticSeverity = Literal["info", "warning", "error", "blocker"]
EvaluatorVerdict = Literal[
    "APPROVE",
    "REPLAN_DATA",
    "REPLAN_METHOD",
    "REPLAN_PARAMS",
    "STOP_BUDGET",
]
IterationLifecycleState = Literal[
    "plan_created",
    "preflight_running",
    "preflight_failed",
    "ready_to_run",
    "executing",
    "evaluating",
    "replanning",
    "approved",
    "stopped_budget",
    "stopped_no_delta",
    "stopped_iteration_limit",
    "stopped_cancelled",
    "stopped_guardrail",
]
StopReason = Literal[
    "approved",
    "budget_exhausted",
    "no_delta",
    "iteration_limit",
    "cancelled",
    "guardrail_violation",
]

DEFAULT_ITERATION_RESUME_PAGE_SIZE = 16


class IterationResumeReadProfile(BaseModel):
    """Trusted local audit-reader budget, independent of NL iteration capacity."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["polisyos.iteration.resume-read.v1"] = (
        "polisyos.iteration.resume-read.v1"
    )
    history_window_size: int = Field(default=2, ge=1, le=JSON_SAFE_INTEGER_MAX, strict=True)
    page_size: int = Field(
        default=DEFAULT_ITERATION_RESUME_PAGE_SIZE,
        ge=1,
        le=JSON_SAFE_INTEGER_MAX,
        strict=True,
    )


class ExecutionPlanRef(ArtifactRef):
    """Artifact reference for the execution plan driving a Scientist iteration."""

    kind: str = "scientist.execution_plan"
    media_type: str = "application/json"


class MethodCatalogSnapshotRef(ArtifactRef):
    """Artifact reference for the method-catalog snapshot available during planning."""

    kind: str = "foundry.method_catalog_snapshot"
    media_type: str = "application/json"


class PreflightReportRef(ArtifactRef):
    """Artifact reference for readiness diagnostics generated before execution starts."""

    kind: str = "scientist.preflight_report"
    media_type: str = "application/json"


class EvaluatorReportRef(ArtifactRef):
    """Artifact reference for the evaluator verdict emitted after an iteration runs."""

    kind: str = "scientist.evaluator_report"
    media_type: str = "application/json"


class IterationStateRef(ArtifactRef):
    """Artifact reference for persisted lifecycle state of one planning iteration."""

    kind: str = "scientist.iteration_state"
    media_type: str = "application/json"


class ReproducibilityManifestRef(ArtifactRef):
    """Artifact reference for the hashes and seeds required to replay an iteration."""

    kind: str = "scientist.reproducibility_manifest"
    media_type: str = "application/json"


class PlanDataNeed(BaseModel):
    """Plan data need public type."""

    model_config = ConfigDict(extra="forbid")

    metric: str = Field(..., min_length=1, max_length=256)
    geography: str | None = Field(default=None, max_length=128)
    time_start: str | None = Field(default=None, max_length=64)
    time_end: str | None = Field(default=None, max_length=64)
    granularity: str = Field(default="annual", max_length=64)
    quality_min: float = Field(default=0.6, ge=0.0, le=1.0)
    purpose: str = Field(default="policy_drafting", min_length=1, max_length=256)


class MethodDagNode(BaseModel):
    """One planned method invocation in the execution DAG, including dependencies and slots."""

    model_config = ConfigDict(extra="forbid")

    node_id: str = Field(..., min_length=1, max_length=128)
    method_fqn: str = Field(..., min_length=1, max_length=256)
    method_version: str | None = Field(default=None, max_length=32)
    backend: str | None = Field(default=None, max_length=32)
    execution_strategy: Literal["econml_direct", "custom", "bounds"] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    backend_target: str | None = Field(default=None, max_length=256, exclude_if=lambda v: v is None)
    is_nuisance: bool = Field(default=False, strict=True, exclude_if=lambda value: not value)
    dataset_ref: str | None = Field(default=None, max_length=512, exclude_if=lambda v: v is None)
    skip_if_failed: list[str] = Field(
        default_factory=list,
        exclude_if=lambda value: not value,
    )
    params: dict[str, Any] = Field(default_factory=dict)
    depends_on: list[str] = Field(default_factory=list)
    reads_slots: list[str] = Field(default_factory=list)
    writes_slots: list[str] = Field(default_factory=list)
    state_writes: list[str] | None = Field(default=None, exclude_if=lambda value: value is None)
    input_ports: dict[StrictStr, MethodInputPortSource] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    incompatibilities: list[str] = Field(default_factory=list)
    deprecations: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _state_writes_are_unique(self) -> MethodDagNode:
        if self.state_writes is not None and (
            len(set(self.state_writes)) != len(self.state_writes)
            or any(not value or value != value.strip() for value in self.state_writes)
        ):
            raise ValueError("method_dag_state_writes_invalid")
        return self


class MethodDagEdge(BaseModel):
    """Method dag edge public type."""

    model_config = ConfigDict(extra="forbid")

    src: str = Field(..., min_length=1, max_length=128)
    dst: str = Field(..., min_length=1, max_length=128)
    relation: str = Field(default="depends_on", max_length=64)


class MethodCompositionMember(BaseModel):
    """Reference to one method node or nested composition group."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    member_kind: Literal["method_node", "group"]
    ref: StrictStr = Field(min_length=1, max_length=128)

    @field_validator("ref")
    @classmethod
    def _ref_is_trimmed(cls, value: str) -> str:
        if value != value.strip():
            raise ValueError("execution_plan_composition_member_ref_invalid")
        return value


class MethodCompositionGroup(BaseModel):
    """Nested, typed composition whose lowering is retained in the plan artifact."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    group_id: StrictStr = Field(min_length=1, max_length=128)
    parent_ref: StrictStr | None = Field(default=None, max_length=128)
    mode: Literal["sequence", "parallel"]
    participants: tuple[MethodCompositionMember, ...] = Field(min_length=2)
    join_policy: Literal["all"] = "all"

    @field_validator("group_id", "parent_ref")
    @classmethod
    def _group_refs_are_trimmed(cls, value: str | None) -> str | None:
        if value is not None and value != value.strip():
            raise ValueError("execution_plan_composition_group_ref_invalid")
        return value

    @field_validator("participants")
    @classmethod
    def _participants_are_unique(
        cls, value: tuple[MethodCompositionMember, ...]
    ) -> tuple[MethodCompositionMember, ...]:
        refs = [(item.member_kind, item.ref) for item in value]
        if len(refs) != len(set(refs)):
            raise ValueError("execution_plan_composition_participants_not_unique")
        return value


class MethodPreconditionSpec(BaseModel):
    """Typed method precondition definition projected into the planning snapshot."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    requirement_id: StrictStr = Field(min_length=1, max_length=128)
    version: StrictStr = Field(
        min_length=5,
        max_length=64,
        pattern=r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$",
    )
    input_ports: tuple[StrictStr, ...] = Field(default_factory=tuple)
    checker_fqn: StrictStr = Field(min_length=1, max_length=256)
    evidence_kind: StrictStr = Field(min_length=1, max_length=128)
    unknown_disposition: Literal["blocked", "limited"]
    violated_disposition: Literal["blocked", "limited"]

    @field_validator("requirement_id", "checker_fqn", "evidence_kind")
    @classmethod
    def _precondition_names_are_trimmed(cls, value: str) -> str:
        if value != value.strip():
            raise ValueError("method_precondition_identifier_invalid")
        return value

    @field_validator("checker_fqn")
    @classmethod
    def _checker_fqn_is_versioned(cls, value: str) -> str:
        if "@" not in value or not value.rsplit("@", 1)[1]:
            raise ValueError("method_precondition_checker_fqn_must_be_versioned")
        return value

    @field_validator("input_ports")
    @classmethod
    def _input_ports_are_valid(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        normalized = tuple(validate_method_input_port_name(item) for item in value)
        if len(normalized) != len(set(normalized)):
            raise ValueError("method_precondition_input_ports_not_unique")
        return normalized


class MethodPreconditionOutcome(BaseModel):
    """Resolved precondition result bound to one exact method and independent verifier."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    requirement_id: StrictStr = Field(min_length=1, max_length=128)
    requirement_version: StrictStr = Field(
        min_length=5,
        max_length=64,
        pattern=r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$",
    )
    method_node_id: StrictStr | None = Field(default=None, min_length=1, max_length=128)
    method_fqn: StrictStr = Field(min_length=1, max_length=256)
    method_version: StrictStr = Field(
        min_length=5,
        max_length=64,
        pattern=r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$",
    )
    method_signature_digest: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    status: Literal["satisfied", "unknown", "violated"]
    evidence_ref: ArtifactRef | None = None
    evidence_content_hash: StrictStr | None = Field(
        default=None,
        pattern=r"^(?:sha256:)?[0-9a-f]{64}$",
    )
    evidence_kind: StrictStr | None = Field(default=None, min_length=1, max_length=128)
    evidence_producer_fqn: StrictStr | None = Field(default=None, min_length=1, max_length=256)
    evidence_producer_version: StrictStr | None = Field(default=None, min_length=1, max_length=64)
    verifier_fqn: StrictStr | None = Field(default=None, min_length=1, max_length=256)
    verifier_version: StrictStr | None = Field(default=None, min_length=1, max_length=64)
    verifier_provenance_ref: ArtifactRef | None = None
    verifier_identity: StrictStr | None = Field(default=None, min_length=1, max_length=256)
    reason_code: StrictStr | None = Field(default=None, min_length=1, max_length=128)

    @model_validator(mode="after")
    def _outcome_evidence_is_independent(self) -> MethodPreconditionOutcome:
        if (
            "@" not in self.method_fqn
            or self.method_fqn.rsplit("@", 1)[1] != self.method_version
            or (
                self.method_node_id is not None
                and self.method_node_id != self.method_node_id.strip()
            )
        ):
            raise ValueError("method_precondition_method_identity_invalid")
        evidence_fields = (
            self.evidence_ref,
            self.evidence_content_hash,
            self.evidence_kind,
            self.evidence_producer_fqn,
            self.evidence_producer_version,
            self.verifier_fqn,
            self.verifier_version,
            self.verifier_provenance_ref,
            self.verifier_identity,
        )
        if self.status == "unknown":
            if any(item is not None for item in evidence_fields) or self.reason_code is None:
                raise ValueError("method_precondition_unknown_outcome_shape_invalid")
            return self
        if (
            any(item is None for item in evidence_fields)
            or self.reason_code is not None
            or self.evidence_ref is None
            or self.evidence_ref.manifest_profile_sha256 is None
            or self.verifier_provenance_ref is None
            or self.verifier_provenance_ref.manifest_profile_sha256 is None
        ):
            raise ValueError("method_precondition_resolved_outcome_evidence_missing")
        if self.evidence_producer_fqn == self.verifier_fqn:
            raise ValueError("method_precondition_evidence_verifier_not_independent")
        if (
            self.evidence_producer_fqn is None
            or self.evidence_producer_fqn.rsplit("@", 1)[-1] != self.evidence_producer_version
            or self.verifier_fqn is None
            or self.verifier_fqn.rsplit("@", 1)[-1] != self.verifier_version
        ):
            raise ValueError("method_precondition_verifier_identity_invalid")
        return self


class NormalizedMethodInputBinding(BaseModel):
    """One plan input binding after it has been reconciled against method ABIs."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    consumer_node_id: StrictStr
    input_port: StrictStr
    source: MethodInputPortSource


class NormalizedMethodOutputBinding(BaseModel):
    """Exact output-to-input binding verified during preflight."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    producer_node_id: StrictStr
    producer_method_fqn: StrictStr
    producer_method_version: StrictStr
    producer_signature_digest: StrictStr
    producer_output_slot_id: StrictStr
    consumer_node_id: StrictStr
    consumer_method_fqn: StrictStr
    consumer_method_version: StrictStr
    consumer_signature_digest: StrictStr
    consumer_input_slot_id: StrictStr


class NormalizedMethodDependencies(BaseModel):
    """Content-bound result shared by preflight and the compiler."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    plan_hash: StrictStr = Field(min_length=32, max_length=256)
    catalog_hash: StrictStr = Field(min_length=32, max_length=256)
    edges: tuple[MethodDagEdge, ...] = Field(default_factory=tuple)
    input_bindings: tuple[NormalizedMethodInputBinding, ...] = Field(default_factory=tuple)
    output_bindings: tuple[NormalizedMethodOutputBinding, ...] = Field(default_factory=tuple)
    execution_order: tuple[StrictStr, ...] = Field(default_factory=tuple)
    resolution_hash: StrictStr = Field(min_length=32, max_length=256)

    @classmethod
    def from_rows(
        cls,
        *,
        plan_hash: str,
        catalog_hash: str,
        edges: tuple[MethodDagEdge, ...],
        input_bindings: tuple[NormalizedMethodInputBinding, ...],
        output_bindings: tuple[NormalizedMethodOutputBinding, ...],
        execution_order: tuple[str, ...],
    ) -> NormalizedMethodDependencies:
        """Build a stable receipt from one canonical method-dataflow result."""
        canonical_edges = tuple(sorted(edges, key=lambda row: (row.src, row.dst, row.relation)))
        canonical_inputs = tuple(
            sorted(input_bindings, key=lambda row: (row.consumer_node_id, row.input_port))
        )
        canonical_outputs = tuple(
            sorted(
                output_bindings,
                key=lambda row: (
                    row.consumer_node_id,
                    row.consumer_input_slot_id,
                    row.producer_node_id,
                    row.producer_output_slot_id,
                ),
            )
        )
        basis = {
            "plan_hash": plan_hash,
            "catalog_hash": catalog_hash,
            "edges": [row.model_dump(mode="json") for row in canonical_edges],
            "input_bindings": [row.model_dump(mode="json") for row in canonical_inputs],
            "output_bindings": [row.model_dump(mode="json") for row in canonical_outputs],
            "execution_order": list(execution_order),
        }
        return cls(
            plan_hash=plan_hash,
            catalog_hash=catalog_hash,
            edges=canonical_edges,
            input_bindings=canonical_inputs,
            output_bindings=canonical_outputs,
            execution_order=execution_order,
            resolution_hash=fingerprint(basis, canon_spec=CanonSpec(forbid_floats=False)),
        )

    @model_validator(mode="after")
    def _normalized_rows_are_unique(self) -> NormalizedMethodDependencies:
        edge_keys = [(row.src, row.dst, row.relation) for row in self.edges]
        input_keys = [(row.consumer_node_id, row.input_port) for row in self.input_bindings]
        output_keys = [
            (
                row.consumer_node_id,
                row.consumer_input_slot_id,
                row.producer_node_id,
                row.producer_output_slot_id,
            )
            for row in self.output_bindings
        ]
        if (
            len(edge_keys) != len(set(edge_keys))
            or len(input_keys) != len(set(input_keys))
            or len(output_keys) != len(set(output_keys))
            or len(self.execution_order) != len(set(self.execution_order))
        ):
            raise ValueError("normalized_method_dependencies_not_unique")
        return self


class BudgetSpec(BaseModel):
    """Budget ceilings that bound iterations, spend, wall time, and token consumption."""

    model_config = ConfigDict(extra="forbid")

    max_iterations: int = Field(default=3, ge=1, le=100)
    run_budget_usd: float | None = Field(default=None, ge=0.0)
    per_model_budget_usd: float | None = Field(default=None, ge=0.0)
    max_wall_time_ms: int | None = Field(default=None, ge=1)
    max_tokens_total: int | None = Field(default=None, ge=1)


class StopCriteria(BaseModel):
    """Stop criteria public type."""

    model_config = ConfigDict(extra="forbid")

    min_delta_improvement: float = Field(default=0.0, ge=0.0, le=1.0)
    max_no_delta_iterations: int = Field(default=1, ge=1, le=100)
    block_on_guardrail_violation: bool = True
    block_on_preflight_error: bool = True


class GovernanceConstraint(BaseModel):
    """Governance constraint public type."""

    model_config = ConfigDict(extra="forbid")

    constraint_id: str = Field(..., min_length=1, max_length=128)
    kind: str = Field(..., min_length=1, max_length=64)
    severity: DiagnosticSeverity = "warning"
    value: dict[str, Any] = Field(default_factory=dict)
    notes: list[str] = Field(default_factory=list)


class ExpectedOutputSpec(BaseModel):
    """Target metric and tolerance that the planned run is expected to satisfy."""

    model_config = ConfigDict(extra="forbid")

    output_id: str = Field(..., min_length=1, max_length=128)
    metric_id: str = Field(..., min_length=1, max_length=256)
    comparator: str = Field(default=">=", min_length=1, max_length=16)
    target_value: str = Field(default="", max_length=128)
    tolerance: float | None = Field(default=None, ge=0.0)
    notes: list[str] = Field(default_factory=list)


class ExecutionPlan(BaseModel):
    """First-class planning artifact for unified LLM execution loops."""

    SUPPORTED_SCHEMA_VERSIONS: ClassVar[tuple[str, ...]] = (
        "1.0",
        "1.1",
        "1.2",
        "1.3",
        "1.4",
        "1.5",
    )

    model_config = ConfigDict(extra="forbid")

    schema_version: str = Field("1.0", pattern=r"^\d+\.\d+$")
    plan_id: str = Field(..., min_length=1, max_length=128)
    run_id: str | None = Field(default=None, max_length=128)
    discovery_task_profile_ref: DiscoveryTaskProfileRef | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    causal_query: CausalQuery | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    graph_hypothesis_set_ref: GraphHypothesisSetRef | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    iteration: int = Field(default=1, ge=1, le=1000)
    data_needs: list[PlanDataNeed] = Field(default_factory=list)
    method_dag: list[MethodDagNode] = Field(default_factory=list)
    method_edges: list[MethodDagEdge] = Field(default_factory=list)
    composition_groups: tuple[MethodCompositionGroup, ...] = Field(
        default_factory=tuple,
        exclude_if=lambda value: not value,
    )
    params: dict[str, Any] = Field(default_factory=dict)
    budgets: BudgetSpec = Field(default_factory=BudgetSpec)
    stop_criteria: StopCriteria = Field(default_factory=StopCriteria)
    governance_constraints: list[GovernanceConstraint] = Field(default_factory=list)
    expected_outputs: list[ExpectedOutputSpec] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=utc_now)
    notes: list[str] = Field(default_factory=list)

    @field_validator("created_at")
    @classmethod
    def _ensure_created_at_utc(cls, value: datetime) -> datetime:
        return ensure_utc(value)

    @model_validator(mode="after")
    def _state_writes_version(self) -> ExecutionPlan:
        node_ids = [node.node_id for node in self.method_dag]
        if len(node_ids) != len(set(node_ids)):
            raise ValueError("execution_plan_method_node_ids_not_unique")
        if any(
            node.state_writes is not None for node in self.method_dag
        ) and self.schema_version not in {"1.1", "1.2", "1.3", "1.4", "1.5"}:
            raise ValueError("execution_plan_state_writes_version_mismatch")
        if self.composition_groups and self.schema_version not in {"1.3", "1.4", "1.5"}:
            raise ValueError("execution_plan_composition_groups_version_mismatch")
        compiler_fields_present = any(
            node.execution_strategy is not None
            or node.backend_target is not None
            or node.is_nuisance
            or node.dataset_ref is not None
            or bool(node.skip_if_failed)
            for node in self.method_dag
        )
        if compiler_fields_present and self.schema_version not in {"1.4", "1.5"}:
            raise ValueError("execution_plan_compiler_fields_version_mismatch")
        graph_hypothesis_binding_present = (
            self.discovery_task_profile_ref is not None
            or self.causal_query is not None
            or self.graph_hypothesis_set_ref is not None
        )
        if graph_hypothesis_binding_present:
            if self.schema_version != "1.5":
                raise ValueError("execution_plan_graph_hypothesis_refs_version_mismatch")
            if (
                self.discovery_task_profile_ref is None
                or self.causal_query is None
                or self.graph_hypothesis_set_ref is None
            ):
                raise ValueError("execution_plan_graph_hypothesis_binding_incomplete")
            if self.run_id is None or not self.run_id.strip():
                raise ValueError("execution_plan_graph_hypothesis_binding_requires_run_id")
            if (
                self.discovery_task_profile_ref.manifest_profile_sha256 is None
                or self.graph_hypothesis_set_ref.manifest_profile_sha256 is None
            ):
                raise ValueError("execution_plan_graph_hypothesis_refs_require_exact_profiles")
        for node in self.method_dag:
            supplied = "input_ports" in node.model_fields_set
            if supplied and node.input_ports is None:
                raise ValueError("execution_plan_input_ports_explicit_null")
            if node.input_ports is None:
                continue
            if self.schema_version not in {"1.2", "1.3", "1.4", "1.5"}:
                raise ValueError("execution_plan_input_ports_version_mismatch")
            reads = tuple(node.reads_slots)
            if (
                len(set(reads)) != len(reads)
                or set(node.input_ports) != set(reads)
                or any(validate_method_input_port_name(key) != key for key in node.input_ports)
            ):
                raise ValueError("execution_plan_input_ports_abi_coverage_mismatch")
        self._validate_composition_groups(node_ids)
        return self

    def normalized_method_edges(self) -> list[MethodDagEdge]:
        """Return the canonical dependency edges, including nested sequence groups."""
        node_ids = {node.node_id for node in self.method_dag}
        edges: set[tuple[str, str, str]] = set()
        for node in self.method_dag:
            if len(node.depends_on) != len(set(node.depends_on)):
                raise ValueError("execution_plan_method_dependencies_not_unique")
            edges.update((dependency, node.node_id, "depends_on") for dependency in node.depends_on)
        for edge in self.method_edges:
            if edge.relation != "depends_on":
                raise ValueError("execution_plan_method_edge_relation_unsupported")
            edges.add((edge.src, edge.dst, edge.relation))
        edges.update(self._composition_group_edges())
        if any(source not in node_ids or target not in node_ids for source, target, _ in edges):
            raise ValueError("execution_plan_method_dependency_endpoint_missing")
        if any(source == target for source, target, _ in edges):
            raise ValueError("execution_plan_method_dependency_self_edge")
        return [
            MethodDagEdge(src=source, dst=target, relation=relation)
            for source, target, relation in sorted(edges)
        ]

    def with_normalized_method_edges(self) -> ExecutionPlan:
        """Return a copy materializing every declared dependency in `method_edges`."""
        return self.model_copy(update={"method_edges": self.normalized_method_edges()})

    def stable_hash(self) -> str:
        payload = self.model_dump(mode="json")
        payload["method_dag"] = [
            {
                **row,
                "depends_on": sorted(row.get("depends_on", [])),
                "reads_slots": sorted(row.get("reads_slots", [])),
                "writes_slots": sorted(row.get("writes_slots", [])),
            }
            for row in sorted(payload.get("method_dag", []), key=lambda item: item["node_id"])
        ]
        payload["method_edges"] = [
            row.model_dump(mode="json") for row in self.normalized_method_edges()
        ]
        if payload.get("composition_groups"):
            canonical_groups = []
            for group in sorted(self.composition_groups, key=lambda item: item.group_id):
                row = group.model_dump(mode="json")
                if group.mode == "parallel":
                    row["participants"] = sorted(
                        row["participants"], key=lambda item: (item["member_kind"], item["ref"])
                    )
                canonical_groups.append(row)
            payload["composition_groups"] = canonical_groups
        return fingerprint(
            payload,
            canon_spec=CanonSpec(forbid_floats=False),
        )

    def _validate_composition_groups(self, node_ids: list[str]) -> None:
        groups_by_id = {group.group_id: group for group in self.composition_groups}
        group_ids = list(groups_by_id)
        if len(group_ids) != len(self.composition_groups):
            raise ValueError("execution_plan_composition_group_ids_not_unique")
        if set(group_ids).intersection(node_ids):
            raise ValueError("execution_plan_composition_group_id_collision")
        seen_children: dict[str, str] = {}
        for group in self.composition_groups:
            for participant in group.participants:
                if participant.member_kind == "method_node":
                    if participant.ref not in node_ids:
                        raise ValueError("execution_plan_composition_method_node_missing")
                    previous = seen_children.setdefault(participant.ref, group.group_id)
                    if previous != group.group_id:
                        raise ValueError("execution_plan_composition_member_has_multiple_parents")
                else:
                    if participant.ref not in groups_by_id:
                        raise ValueError("execution_plan_composition_child_group_missing")
                    previous = seen_children.setdefault(participant.ref, group.group_id)
                    if previous != group.group_id:
                        raise ValueError("execution_plan_composition_member_has_multiple_parents")

        for group in self.composition_groups:
            if group.parent_ref is not None and group.parent_ref not in groups_by_id:
                raise ValueError("execution_plan_composition_parent_group_missing")
            expected_parent = seen_children.get(group.group_id)
            if group.parent_ref != expected_parent:
                raise ValueError("execution_plan_composition_parent_ref_mismatch")

        visiting: set[str] = set()
        visited: set[str] = set()

        def visit(group_id: str) -> None:
            if group_id in visiting:
                raise ValueError("execution_plan_composition_group_cycle")
            if group_id in visited:
                return
            visiting.add(group_id)
            for member in groups_by_id[group_id].participants:
                if member.member_kind == "group":
                    visit(member.ref)
            visiting.remove(group_id)
            visited.add(group_id)

        for group_id in groups_by_id:
            visit(group_id)

    def _composition_group_edges(self) -> set[tuple[str, str, str]]:
        groups_by_id = {group.group_id: group for group in self.composition_groups}
        nodes_by_id = {node.node_id for node in self.method_dag}
        if not groups_by_id:
            return set()

        def boundaries(member: MethodCompositionMember) -> tuple[set[str], set[str]]:
            if member.member_kind == "method_node":
                return {member.ref}, {member.ref}
            group = groups_by_id[member.ref]
            child_boundaries = [boundaries(item) for item in group.participants]
            if group.mode == "sequence":
                return child_boundaries[0][0], child_boundaries[-1][1]
            return (
                set().union(*(entry for entry, _ in child_boundaries)),
                set().union(*(exit_nodes for _, exit_nodes in child_boundaries)),
            )

        edges: set[tuple[str, str, str]] = set()
        for group in self.composition_groups:
            for member in group.participants:
                if member.member_kind == "group":
                    nested = groups_by_id[member.ref]
                    if nested.mode == "sequence":
                        for left, right in zip(
                            nested.participants, nested.participants[1:], strict=False
                        ):
                            left_exits = boundaries(left)[1]
                            right_entries = boundaries(right)[0]
                            edges.update(
                                (source, target, "depends_on")
                                for source in left_exits
                                for target in right_entries
                            )
            if group.mode == "sequence":
                for left, right in zip(group.participants, group.participants[1:], strict=False):
                    left_exits = boundaries(left)[1]
                    right_entries = boundaries(right)[0]
                    edges.update(
                        (source, target, "depends_on")
                        for source in left_exits
                        for target in right_entries
                    )
        if any(
            source not in nodes_by_id or target not in nodes_by_id for source, target, _ in edges
        ):
            raise ValueError("execution_plan_composition_lowering_endpoint_missing")
        return edges


class MethodCatalogEntry(BaseModel):
    """Semantically rich description of one runnable method candidate exposed to the planner."""

    model_config = ConfigDict(extra="forbid")

    fqn: str = Field(..., min_length=1)
    namespace: str = Field(..., min_length=1)
    name: str = Field(..., min_length=1)
    version: str = Field(..., min_length=1)
    backend: str = Field(..., min_length=1)
    execution_backend: str = Field(..., min_length=1)
    kind: str = Field(..., min_length=1)
    family: str = Field(..., min_length=1)
    variant: str = Field(..., min_length=1)
    fidelity_tier: str = Field(..., min_length=1)
    data_modalities: list[str] = Field(default_factory=list)
    runtime_stack: list[str] = Field(default_factory=list)
    determinism_tier: str | None = None
    required_deps: list[str] = Field(default_factory=list)
    optional_deps: list[str] = Field(default_factory=list)
    fallback_policy: str = Field(default="none")
    side_effect_profile: str = Field(default="none")
    runnable: bool = True
    disabled_reasons: list[str] = Field(default_factory=list)
    dependency_posture: dict[str, Any] = Field(default_factory=dict)
    capability_matrix: dict[str, Any] = Field(default_factory=dict)
    input_slots: list[dict[str, Any]] = Field(default_factory=list)
    output_slots: list[dict[str, Any]] = Field(default_factory=list)
    parameters: list[dict[str, Any]] = Field(default_factory=list)
    requires: list[str] = Field(default_factory=list)
    conflicts_with: list[str] = Field(default_factory=list)
    incompatibilities: list[str] = Field(default_factory=list)
    deprecations: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    causal_capability_requirements: list[str] = Field(default_factory=list)
    causal_available: bool | None = None
    causal_disabled_reasons: list[str] = Field(default_factory=list)
    truthfulness_tier: str = Field(default=TruthfulnessTier.UNVERIFIED.value)
    implementation_depth_tier: str = Field(default="production_method")
    implementation_depth_notes: str = Field(default="")
    declared_truthfulness_tier: str | None = None
    runtime_truthfulness_tier: str | None = None
    effective_truthfulness_tier: str | None = None
    truthfulness_scope: str | None = None
    truthfulness_status: str | None = None
    truthfulness_evidence_ref: str | None = None
    truthfulness_notes: str = Field(default="")
    effect_semantics: dict[str, Any] = Field(default_factory=dict)
    shape_semantics: dict[str, Any] = Field(default_factory=dict)
    dependency_semantics: dict[str, Any] = Field(default_factory=dict)
    # Rich semantic metadata for LLM planning
    description: str = Field(default="")
    citations: list[str] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    when_to_use: str = Field(default="")
    when_not_to_use: str = Field(default="")
    prerequisites: list[str] = Field(default_factory=list)
    diagnostic_checks: list[str] = Field(default_factory=list)
    typical_min_obs: int | None = Field(default=None)
    output_interpretation: str = Field(default="")
    simulator_regime_schema: dict[str, Any] = Field(default_factory=dict)
    summary_schema_ref: str | None = Field(default=None)
    identifiable_target: dict[str, Any] = Field(default_factory=dict)
    coverage_contract: dict[str, Any] = Field(default_factory=dict)
    diagnostic_contract: dict[str, Any] = Field(default_factory=dict)
    method_preconditions: list[MethodPreconditionSpec] = Field(
        default_factory=list,
        exclude_if=lambda value: not value,
    )

    @model_validator(mode="after")
    def _method_preconditions_are_unique(self) -> MethodCatalogEntry:
        keys = [(item.requirement_id, item.version) for item in self.method_preconditions]
        if len(keys) != len(set(keys)):
            raise ValueError("method_catalog_preconditions_not_unique")
        return self

    @model_validator(mode="after")
    def _synchronize_truthfulness_fields(self) -> MethodCatalogEntry:
        legacy_depth_tiers = {
            "heuristic_baseline",
            "structural_scoring",
            "frontier_trainable",
            "production_method",
        }
        alias_value = str(self.truthfulness_tier or "").strip().lower()
        implementation_depth = str(self.implementation_depth_tier or "").strip().lower()
        if alias_value in legacy_depth_tiers:
            implementation_depth = alias_value
        if not implementation_depth:
            implementation_depth = "production_method"

        declared = parse_truthfulness_tier(self.declared_truthfulness_tier)
        runtime = parse_truthfulness_tier(self.runtime_truthfulness_tier)
        effective = parse_truthfulness_tier(self.effective_truthfulness_tier)
        if effective is None:
            alias_tier = parse_truthfulness_tier(alias_value)
            if alias_tier is not None and (
                alias_tier is not TruthfulnessTier.UNVERIFIED
                or (declared is None and runtime is None)
            ):
                effective = alias_tier
            else:
                effective, _ = reconcile_truthfulness_tiers(declared, runtime)

        status = parse_truthfulness_status(self.truthfulness_status)
        if status is None:
            _, status = reconcile_truthfulness_tiers(declared, runtime)
        scope = parse_truthfulness_scope(self.truthfulness_scope)

        self.truthfulness_tier = effective.value
        self.effective_truthfulness_tier = effective.value
        self.truthfulness_status = status.value
        self.truthfulness_scope = None if scope is None else scope.value
        self.implementation_depth_tier = implementation_depth
        return self


class MethodCatalogSnapshot(BaseModel):
    """Point-in-time inventory of the methods and capabilities available to a run planner."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = Field("2.0", pattern=r"^\d+\.\d+$")
    snapshot_id: str = Field(..., min_length=1, max_length=128)
    run_id: str | None = Field(default=None, max_length=128)
    generated_at: datetime = Field(default_factory=utc_now)
    causal_capability_hash: str | None = None
    causal_runtime_posture: dict[str, Any] = Field(default_factory=dict)
    entries: list[MethodCatalogEntry] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)

    @field_validator("generated_at")
    @classmethod
    def _ensure_generated_at_utc(cls, value: datetime) -> datetime:
        return ensure_utc(value)

    def stable_hash(self) -> str:
        return fingerprint(
            self.model_dump(mode="json"),
            canon_spec=CanonSpec(forbid_floats=False),
        )


class PreflightDiagnostic(BaseModel):
    """Preflight diagnostic public type."""

    model_config = ConfigDict(extra="forbid")

    code: str = Field(..., min_length=1, max_length=128)
    severity: DiagnosticSeverity = "error"
    message: str = Field(..., min_length=1, max_length=2000)
    path: list[str] = Field(default_factory=list)
    replanning_hints: list[str] = Field(default_factory=list)
    data: dict[str, Any] = Field(default_factory=dict)


class GraphIdentificationOutcome(BaseModel):
    """Candidate-scoped identification result for one persisted graph hypothesis."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    graph_hypothesis_ref: GraphHypothesisRef
    hypothesis_id: StrictStr = Field(min_length=1)
    identification_algorithm_version: StrictStr = Field(min_length=1)
    identification_status: StrictStr = Field(min_length=1)
    identifiability_score: float = Field(ge=0.0, le=1.0)
    reasons: list[StrictStr] = Field(default_factory=list)
    warnings: list[StrictStr] = Field(default_factory=list)
    blocking_certificates: list[StrictStr] = Field(default_factory=list)


class PreflightReport(BaseModel):
    """Readiness diagnostics indicating whether a plan can execute or must be replanned."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = Field("1.0", pattern=r"^\d+\.\d+$")
    plan_ref: ExecutionPlanRef | None = None
    catalog_snapshot_ref: MethodCatalogSnapshotRef | None = None
    registry_bundle_ref: ArtifactRef | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    discovery_task_profile_ref: DiscoveryTaskProfileRef | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    graph_hypothesis_set_ref: GraphHypothesisSetRef | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    graph_identification_status: (
        Literal[
            "not_established",
            "all_retained_candidates_identified",
            "partially_identified_candidate_set",
            "no_retained_candidate_fully_identified",
        ]
        | None
    ) = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    graph_identification_scope: Literal["retained_candidate_hypotheses_only"] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    graph_identification_outcomes: list[GraphIdentificationOutcome] = Field(
        default_factory=list,
        exclude_if=lambda value: not value,
    )
    normalized_method_dependencies: NormalizedMethodDependencies | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    method_precondition_outcomes: list[MethodPreconditionOutcome] = Field(
        default_factory=list,
        exclude_if=lambda value: not value,
    )
    ready_to_run: bool = False
    diagnostics: list[PreflightDiagnostic] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _preflight_schema_carries_its_typed_results(self) -> PreflightReport:
        if self.normalized_method_dependencies is not None and self.schema_version not in {
            "1.1",
            "1.2",
            "1.3",
            "1.4",
        }:
            raise ValueError("preflight_normalized_dependencies_require_schema_1_1")
        if self.method_precondition_outcomes:
            if self.schema_version not in {"1.2", "1.3", "1.4"}:
                raise ValueError("preflight_method_precondition_outcomes_require_schema_1_2")
            if any(item.status != "unknown" for item in self.method_precondition_outcomes):
                raise ValueError("preflight_resolved_precondition_requires_cas_verifier")
            if any(item.method_node_id is None for item in self.method_precondition_outcomes):
                raise ValueError("preflight_method_precondition_outcome_requires_node_id")
            keys = [
                (item.method_node_id, item.requirement_id, item.requirement_version)
                for item in self.method_precondition_outcomes
            ]
            if len(keys) != len(set(keys)):
                raise ValueError("preflight_method_precondition_outcomes_not_unique")
        graph_hypothesis_binding_present = (
            self.discovery_task_profile_ref is not None
            or self.graph_hypothesis_set_ref is not None
            or self.graph_identification_status is not None
            or self.graph_identification_scope is not None
            or bool(self.graph_identification_outcomes)
        )
        if graph_hypothesis_binding_present:
            if self.discovery_task_profile_ref is None or self.graph_hypothesis_set_ref is None:
                raise ValueError("preflight_graph_hypothesis_binding_incomplete")
            if (
                self.discovery_task_profile_ref.manifest_profile_sha256 is None
                or self.graph_hypothesis_set_ref.manifest_profile_sha256 is None
            ):
                raise ValueError("preflight_graph_hypothesis_refs_require_exact_profiles")
            if self.schema_version == "1.3":
                if (
                    self.graph_identification_status != "not_established"
                    or self.graph_identification_scope is not None
                    or self.graph_identification_outcomes
                ):
                    raise ValueError("preflight_graph_hypothesis_legacy_scope_invalid")
                return self
            if self.schema_version != "1.4":
                raise ValueError("preflight_graph_hypothesis_results_require_schema_1_4")
            if (
                self.graph_identification_scope != "retained_candidate_hypotheses_only"
                or not self.graph_identification_outcomes
            ):
                raise ValueError("preflight_graph_identification_scope_or_outcomes_missing")
            refs = [item.graph_hypothesis_ref for item in self.graph_identification_outcomes]
            if any(item.manifest_profile_sha256 is None for item in refs):
                raise ValueError("preflight_graph_identification_hypothesis_profile_missing")
            if len({item.hypothesis_id for item in self.graph_identification_outcomes}) != len(
                self.graph_identification_outcomes
            ):
                raise ValueError("preflight_graph_identification_hypothesis_ids_not_unique")
            if len({(str(item.artifact_id), item.manifest_profile_sha256) for item in refs}) != len(
                refs
            ):
                raise ValueError("preflight_graph_identification_refs_not_unique")
            identified_count = sum(
                item.identification_status == "identified"
                for item in self.graph_identification_outcomes
            )
            expected_status = (
                "all_retained_candidates_identified"
                if identified_count == len(self.graph_identification_outcomes)
                else "partially_identified_candidate_set"
                if identified_count
                else "no_retained_candidate_fully_identified"
            )
            if self.graph_identification_status != expected_status:
                raise ValueError("preflight_graph_identification_aggregate_status_mismatch")
            if expected_status != "all_retained_candidates_identified" and self.ready_to_run:
                raise ValueError("preflight_limited_graph_identification_cannot_be_ready")
        elif self.schema_version == "1.4":
            raise ValueError("preflight_graph_identification_binding_missing")
        return self


class EvaluatorScores(BaseModel):
    """Evaluator scores public type."""

    model_config = ConfigDict(extra="forbid")

    kpi_score: float = Field(default=0.0, ge=0.0, le=1.0)
    uncertainty_score: float = Field(default=0.0, ge=0.0, le=1.0)
    constraints_score: float = Field(default=0.0, ge=0.0, le=1.0)
    data_quality_score: float = Field(default=0.0, ge=0.0, le=1.0)
    budget_score: float = Field(default=0.0, ge=0.0, le=1.0)
    total_score: float = Field(default=0.0, ge=0.0, le=1.0)


class EvaluatorObjection(BaseModel):
    """Candidate critique signal retained with its evaluator decision."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    objection_id: StrictStr = Field(min_length=1, max_length=256)
    category: StrictStr = Field(min_length=1, max_length=128)
    severity: Literal["blocker", "warning", "info"]
    message: StrictStr = Field(min_length=1)
    location: StrictStr = ""
    suggestion: StrictStr = ""
    authority: Literal["candidate"] = "candidate"
    disposition: Literal["unresolved"] = "unresolved"


class EvaluatorReport(BaseModel):
    """Evaluator verdict plus scores, reasons, and replanning hints for an iteration."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = Field("1.1", pattern=r"^\d+\.\d+$")
    run_id: StrictStr | None = Field(default=None, min_length=1)
    iteration: int | None = Field(default=None, ge=1, strict=True)
    objective_fingerprint: StrictStr | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    verdict: EvaluatorVerdict
    scores: EvaluatorScores = Field(default_factory=EvaluatorScores)
    reasons: list[str] = Field(default_factory=list)
    replanning_hints: list[str] = Field(default_factory=list)
    diagnostics: list[PreflightDiagnostic] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    objections: list[EvaluatorObjection] = Field(default_factory=list)
    budget_snapshot: BudgetSpec | None = None

    @model_validator(mode="after")
    def _objections_are_unique_candidate_signals(self) -> EvaluatorReport:
        if self.schema_version == "1.0" and self.objections:
            raise ValueError("evaluator_report_objections_require_schema_1_1")
        keys = [item.objection_id for item in self.objections]
        if len(keys) != len(set(keys)):
            raise ValueError("evaluator_report_objection_ids_not_unique")
        if self.objections and not any(
            reason == f"issue_count:{len(self.objections)}" for reason in self.reasons
        ):
            raise ValueError("evaluator_report_objection_count_mismatch")
        return self


class IterationDecisionRecord(BaseModel):
    """A compact index entry pointing to an evaluator decision artifact.

    The record stores lifecycle, objection identifiers, and an exact report ref.
    It does not copy objection text or change the report's retention policy.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    iteration: int = Field(ge=1, strict=True)
    evaluator_report_ref: EvaluatorReportRef
    verdict: EvaluatorVerdict
    issue_count: int = Field(default=0, ge=0, strict=True)
    objection_ids: list[str] = Field(default_factory=list)
    disposition: Literal[
        "approved",
        "replan_required",
        "budget_stopped",
        "iteration_limit_reached",
    ]

    @model_validator(mode="after")
    def _selected_report_reference(self) -> IterationDecisionRecord:
        if self.evaluator_report_ref.manifest_profile_sha256 is None:
            raise ValueError("iteration_decision_requires_selected_evaluator_report")
        if len(self.objection_ids) != len(set(self.objection_ids)):
            raise ValueError("iteration_decision_objection_ids_not_unique")
        if self.objection_ids and self.issue_count != len(self.objection_ids):
            raise ValueError("iteration_decision_objection_count_mismatch")
        if (self.verdict == "APPROVE") != (self.disposition == "approved"):
            raise ValueError("iteration_decision_approval_disposition_mismatch")
        if (self.verdict == "STOP_BUDGET") != (self.disposition == "budget_stopped"):
            raise ValueError("iteration_decision_budget_disposition_mismatch")
        return self


class IterationDecisionContext(BaseModel):
    """Source-backed candidate context projected from one evaluator report."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    iteration: int = Field(ge=1, strict=True)
    evaluator_report_ref: EvaluatorReportRef
    verdict: EvaluatorVerdict
    objections: list[EvaluatorObjection] = Field(default_factory=list)
    objective_fingerprint: StrictStr | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    budget_snapshot: BudgetSpec | None = None


class IterationObjectionEntry(BaseModel):
    """Source pointer for an objection that has no recorded closure evidence."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    iteration: int = Field(ge=1, strict=True)
    evaluator_report_ref: EvaluatorReportRef
    objection: EvaluatorObjection


class IterationState(BaseModel):
    """Persisted lifecycle and report index for one iterative planning run.

    The state points to permitted report artifacts instead of retaining their
    source text. A limit stop records an explicit resume position and cannot be
    confused with approval or scientific convergence.
    """

    model_config = ConfigDict(extra="forbid")

    schema_version: str = Field("1.2", pattern=r"^\d+\.\d+$")
    run_id: str
    iteration: int = Field(default=1, ge=1)
    lifecycle_state: IterationLifecycleState = "plan_created"
    stop_reason: StopReason | None = None
    last_verdict: EvaluatorVerdict | None = None
    plan_ref: ExecutionPlanRef | None = None
    preflight_report_ref: PreflightReportRef | None = None
    evaluator_report_ref: EvaluatorReportRef | None = None
    decision_history: list[IterationDecisionRecord] = Field(default_factory=list)
    objective_fingerprint: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    requested_max_iterations: int | None = Field(default=None, ge=1)
    plan_max_iterations: int | None = Field(default=None, ge=1)
    effective_max_iterations: int | None = Field(default=None, ge=1)
    requested_max_parallel_models: int | None = Field(default=None, ge=1)
    effective_max_parallel_models: int | None = Field(default=None, ge=1)
    iteration_limit_profile: ResolvedLimit | None = None
    parallel_models_limit_profile: ResolvedLimit | None = None
    resume_iteration: int | None = Field(default=None, ge=1)
    parent_state_ref: IterationStateRef | None = None
    started_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
    notes: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_decision_history(self) -> IterationState:
        iterations = [entry.iteration for entry in self.decision_history]
        if iterations != sorted(set(iterations)):
            raise ValueError("iteration_decision_history_not_ordered_unique")
        if self.schema_version in {"1.0", "1.1"} and any(
            entry.objection_ids for entry in self.decision_history
        ):
            raise ValueError("iteration_state_objection_index_requires_schema_1_2")
        if self.decision_history:
            if self.schema_version == "1.2" and any(
                entry.issue_count != len(entry.objection_ids) for entry in self.decision_history
            ):
                raise ValueError("iteration_state_objection_index_incomplete")
            latest = self.decision_history[-1]
            if self.evaluator_report_ref != latest.evaluator_report_ref:
                raise ValueError("iteration_decision_history_latest_report_mismatch")
            if self.last_verdict != latest.verdict:
                raise ValueError("iteration_decision_history_latest_verdict_mismatch")
        if (
            self.effective_max_iterations is not None
            and self.iteration > self.effective_max_iterations
        ):
            raise ValueError("iteration_state_exceeds_effective_limit")
        if self.iteration_limit_profile is not None:
            profile = self.iteration_limit_profile
            if (
                profile.operation != "nl.iterations"
                or profile.unit != "iterations"
                or profile.effective is None
                or self.effective_max_iterations is None
                or self.effective_max_iterations > profile.effective
            ):
                raise ValueError("iteration_state_iteration_profile_mismatch")
            if self.requested_max_iterations != profile.requested:
                raise ValueError("iteration_state_iteration_request_mismatch")
        if self.parallel_models_limit_profile is not None:
            profile = self.parallel_models_limit_profile
            if (
                profile.operation != "nl.parallel"
                or profile.unit != "models"
                or profile.effective is None
                or self.effective_max_parallel_models != profile.effective
                or self.requested_max_parallel_models != profile.requested
            ):
                raise ValueError("iteration_state_parallel_profile_mismatch")
        if self.resume_iteration is not None and self.lifecycle_state not in {
            "stopped_budget",
            "stopped_no_delta",
            "stopped_iteration_limit",
            "stopped_cancelled",
        }:
            raise ValueError("iteration_resume_position_requires_terminal_stop")
        if self.lifecycle_state == "stopped_iteration_limit":
            if self.stop_reason != "iteration_limit" or self.resume_iteration is None:
                raise ValueError("iteration_limit_stop_requires_resume_position")
            if self.last_verdict in {None, "APPROVE", "STOP_BUDGET"}:
                raise ValueError("iteration_limit_stop_requires_unresolved_verdict")
            if (
                self.effective_max_iterations is None
                or self.iteration != self.effective_max_iterations
                or self.resume_iteration != self.iteration + 1
                or not self.decision_history
                or self.decision_history[-1].iteration != self.iteration
            ):
                raise ValueError("iteration_limit_stop_history_or_limit_binding_missing")
        if self.lifecycle_state == "stopped_cancelled":
            if self.stop_reason != "cancelled" or self.resume_iteration is None:
                raise ValueError("iteration_cancel_stop_requires_resume_position")
            expected_resume = (
                self.decision_history[-1].iteration + 1 if self.decision_history else 1
            )
            if self.resume_iteration != expected_resume:
                raise ValueError("iteration_cancel_resume_position_mismatch")
        return self

    @field_validator("started_at", "updated_at")
    @classmethod
    def _ensure_iteration_timestamps_utc(cls, value: datetime) -> datetime:
        return ensure_utc(value)


class IterationResumePageCursor(BaseModel):
    """Read-only continuation for one bounded view of selected iteration history."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    reader: Literal["polisyos.scientist.orchestration.llm.cycle.read_iteration_resume_page.v1"] = (
        "polisyos.scientist.orchestration.llm.cycle.read_iteration_resume_page.v1"
    )
    purpose: Literal["read_only_history"] = "read_only_history"
    run_id: StrictStr = Field(min_length=1)
    selected_state_ref: IterationStateRef
    current_objective_fingerprint: StrictStr = Field(pattern=r"^[a-f0-9]{64}$")
    source_objective_fingerprint: StrictStr | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    history_snapshot_fingerprint: StrictStr = Field(pattern=r"^[a-f0-9]{64}$")
    read_profile_fingerprint: StrictStr = Field(pattern=r"^[a-f0-9]{64}$")
    collection: Literal["decision_history", "outstanding_objections", "missing_decision_refs"]
    offset: int = Field(ge=0, strict=True)
    page_size: int = Field(gt=0, le=JSON_SAFE_INTEGER_MAX, strict=True)


class IterationResumeAssessment(BaseModel):
    """Fail-closed assessment of whether a saved iteration can be resumed."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["resumable", "limited", "new_revision_required", "not_resumable"]
    run_id: str
    next_iteration: int | None = Field(default=None, ge=1)
    missing_decision_refs: list[EvaluatorReportRef] = Field(default_factory=list)
    recovered_decision_history: list[IterationDecisionRecord] = Field(default_factory=list)
    working_context: list[IterationDecisionContext] = Field(default_factory=list)
    outstanding_objections: list[IterationObjectionEntry] = Field(default_factory=list)
    history_window_size: int = Field(default=2, ge=1, strict=True)
    recovered_from_parent: bool = False
    selected_state_ref: IterationStateRef | None = None
    source_objective_fingerprint: StrictStr | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    history_snapshot_fingerprint: StrictStr | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    decision_history_offset: int = Field(default=0, ge=0, strict=True)
    decision_history_total: int | None = Field(default=None, ge=0, strict=True)
    decision_history_remaining: int | None = Field(default=None, ge=0, strict=True)
    outstanding_objections_offset: int = Field(default=0, ge=0, strict=True)
    outstanding_objections_verified_total: int | None = Field(default=None, ge=0, strict=True)
    outstanding_objections_remaining: int | None = Field(default=None, ge=0, strict=True)
    outstanding_objections_sources_complete: bool = False
    earlier_unresolved_objections_verified_total: int | None = Field(
        default=None, ge=0, strict=True
    )
    earlier_unresolved_objections_possible: bool = False
    earlier_objection_sources_complete: bool = False
    missing_decision_refs_offset: int = Field(default=0, ge=0, strict=True)
    missing_decision_refs_total: int | None = Field(default=None, ge=0, strict=True)
    missing_decision_refs_remaining: int | None = Field(default=None, ge=0, strict=True)
    history_source_scan_complete: bool = False
    history_page_size: int | None = Field(default=None, gt=0, le=JSON_SAFE_INTEGER_MAX, strict=True)
    read_profile_fingerprint: StrictStr | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    decision_history_continuation: IterationResumePageCursor | None = None
    outstanding_objections_continuation: IterationResumePageCursor | None = None
    missing_decision_refs_continuation: IterationResumePageCursor | None = None
    refreshed_iteration_limit_profile: ResolvedLimit | None = None
    refreshed_parallel_models_limit_profile: ResolvedLimit | None = None
    effective_max_iterations: int | None = Field(default=None, ge=1)
    effective_max_parallel_models: int | None = Field(default=None, ge=1)
    reasons: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _resumable_limits_bound_new_work(self) -> IterationResumeAssessment:
        if self.history_page_size is not None:
            if (
                len(self.recovered_decision_history) > self.history_page_size
                or len(self.outstanding_objections) > self.history_page_size
                or len(self.missing_decision_refs) > self.history_page_size
                or (
                    not self.history_source_scan_complete
                    and any(
                        cursor is not None
                        for cursor in (
                            self.decision_history_continuation,
                            self.outstanding_objections_continuation,
                            self.missing_decision_refs_continuation,
                        )
                    )
                )
            ):
                raise ValueError("iteration_resume_page_projection_invalid")
            count_bindings = (
                (
                    self.decision_history_total,
                    self.decision_history_remaining,
                    len(self.recovered_decision_history),
                    self.decision_history_offset,
                    self.decision_history_continuation,
                    "decision_history",
                ),
                (
                    self.outstanding_objections_verified_total,
                    self.outstanding_objections_remaining,
                    len(self.outstanding_objections),
                    self.outstanding_objections_offset,
                    self.outstanding_objections_continuation,
                    "outstanding_objections",
                ),
                (
                    self.missing_decision_refs_total,
                    self.missing_decision_refs_remaining,
                    len(self.missing_decision_refs),
                    self.missing_decision_refs_offset,
                    self.missing_decision_refs_continuation,
                    "missing_decision_refs",
                ),
            )
            for total, remaining, visible, offset, cursor, collection in count_bindings:
                if total is None or remaining is None:
                    if self.history_source_scan_complete:
                        raise ValueError("iteration_resume_page_count_unavailable")
                    continue
                if remaining != max(0, total - offset - visible):
                    raise ValueError("iteration_resume_page_remainder_mismatch")
                if cursor is not None and (
                    cursor.run_id != self.run_id
                    or cursor.selected_state_ref != self.selected_state_ref
                    or cursor.source_objective_fingerprint != self.source_objective_fingerprint
                    or cursor.history_snapshot_fingerprint != self.history_snapshot_fingerprint
                    or cursor.read_profile_fingerprint != self.read_profile_fingerprint
                    or cursor.collection != collection
                    or cursor.offset != offset + visible
                    or cursor.page_size != self.history_page_size
                ):
                    raise ValueError("iteration_resume_page_cursor_binding_mismatch")
            if self.outstanding_objections_sources_complete and (
                not self.history_source_scan_complete or self.missing_decision_refs_total != 0
            ):
                raise ValueError("iteration_resume_objection_source_completeness_invalid")
        if self.status == "resumable":
            iteration_profile = self.refreshed_iteration_limit_profile
            parallel_profile = self.refreshed_parallel_models_limit_profile
            if (
                iteration_profile is None
                or parallel_profile is None
                or self.effective_max_iterations is None
                or iteration_profile.effective is None
                or self.effective_max_iterations > iteration_profile.effective
                or self.effective_max_parallel_models != parallel_profile.effective
                or self.next_iteration is None
                or self.effective_max_iterations < self.next_iteration
            ):
                raise ValueError("iteration_resume_refreshed_limits_missing")
        return self


class IterationResumePage(BaseModel):
    """One read-only page of records reopened from the selected iteration state."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    purpose: Literal["read_only_history"] = "read_only_history"
    run_id: StrictStr = Field(min_length=1)
    selected_state_ref: IterationStateRef
    current_objective_fingerprint: StrictStr = Field(pattern=r"^[a-f0-9]{64}$")
    source_objective_fingerprint: StrictStr | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    history_snapshot_fingerprint: StrictStr = Field(pattern=r"^[a-f0-9]{64}$")
    read_profile_fingerprint: StrictStr = Field(pattern=r"^[a-f0-9]{64}$")
    collection: Literal["decision_history", "outstanding_objections", "missing_decision_refs"]
    offset: int = Field(ge=0, strict=True)
    page_size: int = Field(gt=0, le=JSON_SAFE_INTEGER_MAX, strict=True)
    total_count: int = Field(ge=0, strict=True)
    remaining_count: int = Field(ge=0, strict=True)
    history_source_scan_complete: bool
    all_report_sources_available: bool
    decision_history: list[IterationDecisionRecord] = Field(default_factory=list)
    outstanding_objections: list[IterationObjectionEntry] = Field(default_factory=list)
    missing_decision_refs: list[EvaluatorReportRef] = Field(default_factory=list)
    next_cursor: IterationResumePageCursor | None = None

    @model_validator(mode="after")
    def _page_matches_its_collection(self) -> IterationResumePage:
        collections = {
            "decision_history": self.decision_history,
            "outstanding_objections": self.outstanding_objections,
            "missing_decision_refs": self.missing_decision_refs,
        }
        if any(values and key != self.collection for key, values in collections.items()):
            raise ValueError("iteration_resume_page_collection_mismatch")
        visible_count = len(collections[self.collection])
        if visible_count > self.page_size or self.remaining_count != max(
            0, self.total_count - self.offset - visible_count
        ):
            raise ValueError("iteration_resume_page_count_mismatch")
        if self.all_report_sources_available and not self.history_source_scan_complete:
            raise ValueError("iteration_resume_page_source_status_mismatch")
        if self.next_cursor is not None and (
            self.next_cursor.selected_state_ref != self.selected_state_ref
            or self.next_cursor.current_objective_fingerprint != self.current_objective_fingerprint
            or self.next_cursor.source_objective_fingerprint != self.source_objective_fingerprint
            or self.next_cursor.history_snapshot_fingerprint != self.history_snapshot_fingerprint
            or self.next_cursor.read_profile_fingerprint != self.read_profile_fingerprint
            or self.next_cursor.run_id != self.run_id
            or self.next_cursor.collection != self.collection
            or self.next_cursor.offset != self.offset + visible_count
            or self.next_cursor.page_size != self.page_size
        ):
            raise ValueError("iteration_resume_page_cursor_mismatch")
        if self.next_cursor is not None and self.remaining_count <= 0:
            raise ValueError("iteration_resume_page_cursor_without_remainder")
        return self


class ReproducibilityManifest(BaseModel):
    """Hashes, refs, and seed material required to replay one iteration deterministically."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = Field("1.0", pattern=r"^\d+\.\d+$")
    run_id: str
    iteration: int = Field(default=1, ge=1)
    seed: int = Field(default=0, ge=0)
    plan_hash: str = Field(default="", max_length=256)
    registry_bundle_ref: str | None = None
    registry_hash: str | None = None
    method_catalog_snapshot_ref: str | None = None
    method_catalog_hash: str | None = None
    data_snapshot_ref: str | None = None
    data_snapshot_hash: str | None = None
    input_bindings_ref: str | None = None
    input_bindings_hash: str | None = None
    created_at: datetime = Field(default_factory=utc_now)
    notes: list[str] = Field(default_factory=list)

    @field_validator("created_at")
    @classmethod
    def _ensure_reproducibility_created_at_utc(cls, value: datetime) -> datetime:
        return ensure_utc(value)


__all__ = [
    "DEFAULT_ITERATION_RESUME_PAGE_SIZE",
    "BudgetSpec",
    "DiagnosticSeverity",
    "EvaluatorObjection",
    "EvaluatorReport",
    "EvaluatorReportRef",
    "EvaluatorScores",
    "EvaluatorVerdict",
    "ExecutionPlan",
    "ExecutionPlanRef",
    "ExpectedOutputSpec",
    "GovernanceConstraint",
    "GraphIdentificationOutcome",
    "IterationDecisionContext",
    "IterationDecisionRecord",
    "IterationLifecycleState",
    "IterationObjectionEntry",
    "IterationResumeAssessment",
    "IterationResumePage",
    "IterationResumePageCursor",
    "IterationResumeReadProfile",
    "IterationState",
    "IterationStateRef",
    "MethodCatalogEntry",
    "MethodCatalogSnapshot",
    "MethodCatalogSnapshotRef",
    "MethodCompositionGroup",
    "MethodCompositionMember",
    "MethodDagEdge",
    "MethodDagNode",
    "MethodPreconditionSpec",
    "NormalizedMethodDependencies",
    "NormalizedMethodInputBinding",
    "NormalizedMethodOutputBinding",
    "PlanDataNeed",
    "PreflightDiagnostic",
    "PreflightReport",
    "PreflightReportRef",
    "ReproducibilityManifest",
    "ReproducibilityManifestRef",
    "StopCriteria",
    "StopReason",
]
