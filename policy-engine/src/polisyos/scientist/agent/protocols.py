"""
Agent protocols and supporting types for the Scientist module.

This module defines the protocol interfaces for the Hierarchical Agent
Orchestration pattern along with immutable/mutable artifacts used in the
pipeline.
"""

from __future__ import annotations

from abc import abstractmethod
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from typing import TYPE_CHECKING, Annotated, Any, Literal, Protocol, TypeAlias, runtime_checkable

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    StrictStr,
    field_validator,
    model_serializer,
    model_validator,
)

from polisyos.core.contracts import DataNeedSourceRefV1, ResolvedLimit
from polisyos.scientist.orchestration.engine.convergence import (
    ConvergenceObservation,
    ConvergenceState,
)

if TYPE_CHECKING:
    from polisyos.ir.trinity import TrinityBundle


# =============================================================================
# SUPPORTING DATA TYPES
# =============================================================================


class TaskPriority(str, Enum):
    """Priority levels for sub-tasks."""

    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class TaskStatus(str, Enum):
    """Status of a sub-task in the decomposition."""

    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    FAILED = "failed"
    BLOCKED = "blocked"


class AgentRole(str, Enum):
    """Roles that can be delegated to."""

    PI = "pi"
    DATA_NEED_EXTRACTOR = "data_need_extractor"
    DRAFTER = "drafter"
    FORMALIZER = "formalizer"
    CRITIC = "critic"


class CritiqueSeverity(str, Enum):
    """Severity levels for critique issues."""

    BLOCKER = "blocker"
    WARNING = "warning"
    INFO = "info"


class CritiqueCategory(str, Enum):
    """Categories of critique issues."""

    ALIGNMENT = "alignment"
    COMPLETENESS = "completeness"
    CONSISTENCY = "consistency"
    FEASIBILITY = "feasibility"
    COMPLIANCE = "compliance"
    SCHEMA = "schema"


@dataclass(frozen=True, slots=True)
class ProblemFrame:
    """
    Formalized problem statement capturing the "what" before the "how".

    ProblemFrame is immutable within an experiment and referenced by all
    downstream artifacts.
    """

    frame_id: str
    domain: str
    problem_statement: str
    actors: tuple[str, ...] = field(default_factory=tuple)
    goals: tuple[str, ...] = field(default_factory=tuple)
    constraints: tuple[str, ...] = field(default_factory=tuple)
    success_criteria: dict[str, Any] = field(default_factory=dict)
    assumptions: tuple[str, ...] = field(default_factory=tuple)
    context: dict[str, Any] = field(default_factory=dict)
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def __hash__(self) -> int:
        """Enable use as dict key based on frame_id."""
        return hash(self.frame_id)


@dataclass(frozen=True, slots=True)
class SubTask:
    """
    A decomposed sub-task from the PI agent.

    SubTasks form a DAG (Directed Acyclic Graph) of work items that can be
    delegated to specialized agents.
    """

    task_id: str
    description: str
    target_agent: AgentRole
    priority: TaskPriority = TaskPriority.MEDIUM
    status: TaskStatus = TaskStatus.PENDING
    dependencies: tuple[str, ...] = field(default_factory=tuple)
    inputs: dict[str, Any] = field(default_factory=dict)
    expected_output: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class DataNeedSpec:
    """Candidate metric-level retrieval need with an opaque source locator."""

    metric: str
    source_ref: DataNeedSourceRefV1 | None = None
    geography: str | None = None
    time_start: str | None = None
    time_end: str | None = None
    granularity: str = "annual"
    quality_min: float = 0.6
    purpose: str = "policy_drafting"


@dataclass(frozen=True, slots=True)
class DataNeedRegistryCoverage:
    """Bounded metric-registry visibility used by one extraction attempt.

    The record describes what the model could inspect. A returned metric is
    separately resolved against the full registry before it is accepted.
    """

    status: Literal["complete", "partial", "not_used"]
    registry_count: int
    visible_count: int
    resource_limit: ResolvedLimit | None = None

    def __post_init__(self) -> None:
        """Reject counts or status that overstate the declared inventory view."""
        if self.status not in {"complete", "partial", "not_used"} or (
            type(self.registry_count) is not int
            or type(self.visible_count) is not int
            or self.registry_count < 0
            or self.visible_count < 0
            or self.visible_count > self.registry_count
        ):
            raise ValueError("data_need_registry_coverage_counts_invalid")
        if self.status == "complete" and self.visible_count != self.registry_count:
            raise ValueError("complete_data_need_registry_coverage_mismatch")
        if self.status == "partial" and self.visible_count >= self.registry_count:
            raise ValueError("partial_data_need_registry_coverage_mismatch")
        if self.status == "not_used" and self.visible_count != 0:
            raise ValueError("unused_data_need_registry_coverage_has_visible_ids")
        if self.status == "not_used":
            if self.resource_limit is not None:
                raise ValueError("unused_data_need_registry_coverage_has_resource_limit")
            return
        if not isinstance(self.resource_limit, ResolvedLimit):
            raise ValueError("data_need_registry_coverage_limit_missing")
        try:
            reconciled_limit = ResolvedLimit.model_validate(
                self.resource_limit.model_dump(mode="python")
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("data_need_registry_coverage_limit_invalid") from exc
        if (
            reconciled_limit != self.resource_limit
            or reconciled_limit.operation != "scientist.data_need.metric_registry_prompt"
            or reconciled_limit.unit != "metric_ids"
            or reconciled_limit.effective is None
            or self.visible_count > reconciled_limit.effective
        ):
            raise ValueError("data_need_registry_coverage_limit_mismatch")

    @property
    def has_more(self) -> bool | None:
        """Return whether this model page omits registered IDs, when a page was used."""
        return None if self.status == "not_used" else self.status == "partial"

    def revalidate(self) -> DataNeedRegistryCoverage:
        """Rebuild this record and rerun its invariants before a consumer readback."""

        return DataNeedRegistryCoverage(
            status=self.status,
            registry_count=self.registry_count,
            visible_count=self.visible_count,
            resource_limit=self.resource_limit,
        )

    def to_payload(self) -> dict[str, object]:
        """Return a small JSON-compatible coverage record for run surfaces."""
        checked = self.revalidate()
        return {
            "status": checked.status,
            "registry_count": checked.registry_count,
            "visible_count": checked.visible_count,
            "has_more": checked.has_more,
            "resource_limit": (
                checked.resource_limit.model_dump(mode="json")
                if checked.resource_limit is not None
                else None
            ),
        }


@dataclass(frozen=True, slots=True)
class DataNeedExtractionResult:
    """Data-need candidates together with their registry discovery coverage."""

    needs: tuple[DataNeedSpec, ...]
    registry_coverage: DataNeedRegistryCoverage

    def __post_init__(self) -> None:
        """Keep the boundary result typed and immutable at runtime."""
        if type(self.needs) is not tuple or any(
            not isinstance(need, DataNeedSpec) for need in self.needs
        ):
            raise ValueError("data_need_extraction_result_needs_invalid")
        if not isinstance(self.registry_coverage, DataNeedRegistryCoverage):
            raise ValueError("data_need_extraction_result_coverage_invalid")


UnresolvedDraftCheckStage: TypeAlias = Literal[
    "side_effects_check", "constraint_verify", "consolidation"
]
UnresolvedDraftCheckReason: TypeAlias = Literal[
    "parse_failed",
    "attempts_exhausted",
    "call_budget_exhausted",
    "producer_unavailable",
    "narrative_equivalence_unverified",
]


class UnresolvedDraftCheck(BaseModel):
    """Typed status for a multipass check that could not be completed."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    stage: UnresolvedDraftCheckStage
    reason: UnresolvedDraftCheckReason


class DraftCompositionProposal(BaseModel):
    """Carry a candidate grouping claim and unsupported relation explicitly.

    The source quote and member IDs are untrusted model output. A consumer must
    bind them to the supplied request and declared actions before using a
    candidate relation.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    status: Literal["candidate_relation", "conditional", "ambiguous"]
    relation: Literal["one_of", "all_of"] | None = None
    source_quote: StrictStr = Field(min_length=1)
    member_ids: tuple[StrictStr, ...] = ()
    limitation: StrictStr | None = None

    @field_validator("member_ids", mode="before")
    @classmethod
    def _accept_json_member_array(cls, value: object) -> object:
        """Normalize the JSON array wire form before strict tuple validation."""
        return tuple(value) if isinstance(value, list) else value

    @model_validator(mode="after")
    def _validate_relation_shape(self) -> DraftCompositionProposal:
        if not self.source_quote.strip() or self.source_quote != self.source_quote.strip():
            raise ValueError("draft_composition_source_quote_invalid")
        if any(not member_id or member_id != member_id.strip() for member_id in self.member_ids):
            raise ValueError("draft_composition_member_id_invalid")
        if len(set(self.member_ids)) != len(self.member_ids):
            raise ValueError("draft_composition_member_ids_not_unique")
        if self.status == "candidate_relation":
            if self.relation not in {"one_of", "all_of"} or len(self.member_ids) < 2:
                raise ValueError("draft_composition_candidate_relation_incomplete")
            if self.limitation is not None:
                raise ValueError("draft_composition_candidate_relation_has_limitation")
        elif self.relation is not None:
            raise ValueError("draft_composition_limited_relation_must_not_claim_relation")
        elif self.limitation is None or not self.limitation.strip():
            raise ValueError("draft_composition_limitation_required")
        return self

    def bind_source_quote(self, raw_request: str) -> tuple[int, int]:
        """Locate the exact unique quote, counting overlapping matches."""
        return self.locate_source_quote(self.source_quote, raw_request)

    @staticmethod
    def locate_source_quote(quote: str, raw_request: str) -> tuple[int, int]:
        """Resolve a unique literal span for a group or a nested option."""
        if not isinstance(quote, str) or not quote.strip() or quote.strip() != quote:
            raise ValueError("draft_composition_source_quote_invalid")
        if not isinstance(raw_request, str) or not raw_request:
            raise ValueError("candidate_group_original_source_required")
        start = raw_request.find(quote)
        if start < 0:
            raise ValueError("candidate_group_source_span_mismatch")
        if raw_request.find(quote, start + 1) >= 0:
            raise ValueError("candidate_group_source_span_ambiguous")
        return start, start + len(quote)

    def unresolved_members(self, offered: tuple[str, ...]) -> tuple[str, ...]:
        """Return offered actions outside this ordered group, without inferring independence."""
        return self.ordered_remainder(self.member_ids, offered)

    @staticmethod
    def ordered_remainder(members: tuple[str, ...], offered: tuple[str, ...]) -> tuple[str, ...]:
        """Check declared action membership before exposing any complete choice."""
        if (
            not offered
            or any(type(item) is not str or not item or item.strip() != item for item in offered)
            or len(set(offered)) != len(offered)
        ):
            raise ValueError("program_composition_lever_identity_not_unique")
        grouped = frozenset(members)
        if tuple(item for item in offered if item in grouped) != members:
            raise ValueError("program_composition_binding_invalid")
        return tuple(item for item in offered if item not in grouped)

    def complete_options(self) -> tuple[tuple[str, ...], ...]:
        """List candidate member sets without endorsing or selecting one."""
        if self.status != "candidate_relation":
            return ()
        if self.relation == "one_of":
            return tuple((member,) for member in self.member_ids)
        return (self.member_ids,)


@dataclass(slots=True)
class DraftResult:
    """
    Output from the Drafter agent - a natural language policy draft.
    """

    draft_id: str
    problem_frame_ref: str
    narrative: str
    interventions: list[dict[str, Any]] = field(default_factory=list)
    rationale: str = ""
    domain_references: list[str] = field(default_factory=list)
    citations: list[dict[str, Any]] = field(default_factory=list)
    claim_supports: list[dict[str, Any]] = field(default_factory=list)
    grounding_notes: list[str] = field(default_factory=list)
    confidence: float = 0.0
    alternatives_considered: list[str] = field(default_factory=list)
    raw_llm_response: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    confidence_status: Literal[
        "candidate_self_assessment", "candidate_after_checks", "not_established"
    ] = "not_established"
    confidence_request_ref: str | None = None
    confidence_observation: ConvergenceObservation | None = None
    convergence_state: ConvergenceState | None = None
    unresolved_checks: list[UnresolvedDraftCheck] = field(default_factory=list)
    composition_proposal: Annotated[
        DraftCompositionProposal | None,
        Field(exclude_if=lambda value: value is None),
    ] = field(default=None)

    @model_serializer(mode="wrap")
    def _serialize_optional_observation(
        self,
        handler: SerializerFunctionWrapHandler,
    ) -> dict[str, Any]:
        """Retain historical draft bytes when no new signal was produced."""
        payload = handler(self)
        if not isinstance(payload, dict):
            raise TypeError("draft_serializer_must_return_object")
        if self.confidence_status == "not_established":
            payload.pop("confidence_status", None)
        if not self.unresolved_checks:
            payload.pop("unresolved_checks", None)
        for name in ("confidence_request_ref", "confidence_observation", "convergence_state"):
            if getattr(self, name) is None:
                payload.pop(name, None)
        if self.composition_proposal is None:
            payload.pop("composition_proposal", None)
        return payload


@dataclass(frozen=True, slots=True)
class CritiqueIssue:
    """
    A single issue identified during critique.
    """

    issue_id: str
    category: CritiqueCategory
    severity: CritiqueSeverity
    message: str
    location: str = ""
    suggestion: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)

    @property
    def review_scope(
        self,
    ) -> Literal["objective_alignment", "policy_admissibility", "unresolved_scope", "other"]:
        """Classify whether this issue reaches a decision-bearing field.

        A malformed or mismatched location in an alignment or compliance issue
        stays unresolved. The caller cannot clear review by changing an arbitrary
        location string.
        """

        objective_roots = (
            "problem_frame.objectives",
            "problem_frame.goals",
            "problem_frame.problem_statement",
            "problem_frame.success_criteria",
        )
        policy_roots = (
            "policy_spec.interventions",
            "problem_frame.hard_constraints",
            "problem_frame.soft_constraints",
            "problem_frame.constraints",
        )
        location = self.location.strip() if isinstance(self.location, str) else ""

        def in_scope(roots: tuple[str, ...]) -> bool:
            for root in roots:
                if location == root or location.startswith(f"{root}."):
                    return True
                if not location.startswith(f"{root}["):
                    continue
                suffix = location[len(root) :]
                end = suffix.find("]")
                if (
                    end > 1
                    and suffix[1:end].isdigit()
                    and (end == len(suffix) - 1 or suffix[end + 1] == ".")
                ):
                    return True
            return False

        objective_location = in_scope(objective_roots)
        policy_location = in_scope(policy_roots)
        if self.category == CritiqueCategory.ALIGNMENT and (objective_location or policy_location):
            return "objective_alignment"
        if self.category == CritiqueCategory.COMPLIANCE and policy_location:
            return "policy_admissibility"
        if (
            objective_location
            or policy_location
            or self.category in {CritiqueCategory.ALIGNMENT, CritiqueCategory.COMPLIANCE}
        ):
            return "unresolved_scope"
        return "other"

    @property
    def requires_review(self) -> bool:
        """Return whether this non-informational issue must be resolved first."""

        return self.severity != CritiqueSeverity.INFO and self.review_scope != "other"

    @property
    def blocks_outside_review_scope(self) -> bool:
        """Return whether a separate blocker survives a pending decision review."""
        return self.severity == CritiqueSeverity.BLOCKER and not self.requires_review


@dataclass(slots=True)
class CritiqueReport:
    """
    Output from the Critic agent - assessment of IR quality.
    """

    report_id: str
    ir_ref: str
    problem_frame_ref: str
    verdict: str  # "APPROVE" | "NEEDS_REVISION" | "REJECT"
    issues: list[CritiqueIssue] = field(default_factory=list)
    alignment_score: float = 0.0
    completeness_score: float = 0.0
    overall_quality: float = 0.0
    reflexion_hint: str = ""
    citations: list[dict[str, Any]] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    @property
    def has_blockers(self) -> bool:
        """Check if any blocker-level issues exist."""
        return any(issue.severity == CritiqueSeverity.BLOCKER for issue in self.issues)

    @property
    def blocker_count(self) -> int:
        """Count of blocker-level issues."""
        return sum(1 for issue in self.issues if issue.severity == CritiqueSeverity.BLOCKER)

    @property
    def warning_count(self) -> int:
        """Count of warning-level issues."""
        return sum(1 for issue in self.issues if issue.severity == CritiqueSeverity.WARNING)


@dataclass(slots=True)
class DelegationResult:
    """
    Result of delegating a task to an agent.
    """

    task_id: str
    agent_role: AgentRole
    success: bool
    output: Any = None
    error: str | None = None
    duration_ms: int = 0
    token_usage: dict[str, int] = field(default_factory=dict)


# =============================================================================
# AGENT PROTOCOLS
# =============================================================================


@runtime_checkable
class PIAgent(Protocol):
    """Principal Investigator agent protocol."""

    @abstractmethod
    async def decompose_task(
        self,
        request: str,
        *,
        context: dict[str, Any] | None = None,
    ) -> list[SubTask]:
        """Decompose a high-level request into sub-tasks."""
        ...

    @abstractmethod
    async def create_problem_frame(
        self,
        request: str,
        *,
        domain_hint: str | None = None,
    ) -> ProblemFrame:
        """Create a ProblemFrame from a user request."""
        ...

    @abstractmethod
    async def delegate(
        self,
        task: SubTask,
        agent_role: AgentRole,
    ) -> DelegationResult:
        """Delegate a sub-task to a specialized agent."""
        ...

    @abstractmethod
    async def hold_problem_frame(
        self,
        problem_frame: ProblemFrame,
    ) -> None:
        """Set the current ProblemFrame for the session."""
        ...

    @property
    @abstractmethod
    def current_problem_frame(self) -> ProblemFrame | None:
        """Get the currently held ProblemFrame."""
        ...


@runtime_checkable
class DataNeedExtractorAgent(Protocol):
    """Data need extractor protocol (ProblemFrame -> DataNeedSpec[])."""

    @abstractmethod
    async def extract_data_needs(self, problem_frame: ProblemFrame) -> list[DataNeedSpec]:
        """Extract normalized retrieval needs from the problem frame."""
        ...


@runtime_checkable
class DataNeedExtractorWithCoverageAgent(Protocol):
    """Optional extractor interface that preserves bounded registry coverage."""

    @abstractmethod
    async def extract_data_needs_with_coverage(
        self, problem_frame: ProblemFrame
    ) -> DataNeedExtractionResult:
        """Extract candidate needs and the registry visibility used to select them."""
        ...


@runtime_checkable
class DrafterAgent(Protocol):
    """Drafter agent protocol (creative hypothesis generator)."""

    @abstractmethod
    async def draft_policy(
        self,
        problem_frame: ProblemFrame,
        *,
        data_context: dict[str, Any] | None = None,
        hints: list[str] | None = None,
        prior_drafts: list[DraftResult] | None = None,
    ) -> DraftResult:
        """Generate a policy draft from a ProblemFrame."""
        ...

    @abstractmethod
    async def refine_draft(
        self,
        draft: DraftResult,
        critique: CritiqueReport,
    ) -> DraftResult:
        """Refine a draft based on critique feedback."""
        ...


@runtime_checkable
class FormalizerAgent(Protocol):
    """Formalizer agent protocol (draft to Trinity artifacts)."""

    @abstractmethod
    async def formalize(
        self,
        draft: DraftResult,
        *,
        schema_version: str = "1.0",
    ) -> TrinityBundle:
        """Convert a natural language draft to canonical TrinityBundle."""
        ...

    @abstractmethod
    async def repair_ir(
        self,
        ir: TrinityBundle,
        errors: list[str],
        *,
        hint: str | None = None,
    ) -> TrinityBundle:
        """Repair invalid Trinity artifacts based on validation errors."""
        ...

    @abstractmethod
    async def validate_structure(
        self,
        ir: TrinityBundle,
    ) -> tuple[bool, list[str]]:
        """Validate Trinity structure without full semantic check."""
        ...


@runtime_checkable
class CriticAgent(Protocol):
    """Critic agent protocol (IR reviewer)."""

    @abstractmethod
    async def critique(
        self,
        ir: TrinityBundle,
        problem_frame: ProblemFrame,
        *,
        depth: str = "standard",
    ) -> CritiqueReport:
        """Review Trinity artifacts against the ProblemFrame."""
        ...

    @abstractmethod
    async def generate_hint(
        self,
        issues: list[CritiqueIssue],
    ) -> str:
        """Generate a verbal hint from issues for Reflexion."""
        ...

    @abstractmethod
    async def check_alignment(
        self,
        ir: TrinityBundle,
        problem_frame: ProblemFrame,
    ) -> float:
        """Calculate alignment score between Trinity artifacts and ProblemFrame."""
        ...


# =============================================================================
# TYPE ALIASES AND REGISTRY HELPERS
# =============================================================================

AnyAgent = PIAgent | DataNeedExtractorAgent | DrafterAgent | FormalizerAgent | CriticAgent
AgentFactory = (
    type[PIAgent]
    | type[DataNeedExtractorAgent]
    | type[DrafterAgent]
    | type[FormalizerAgent]
    | type[CriticAgent]
)


AGENT_PROTOCOLS: dict[AgentRole, type] = {
    AgentRole.PI: PIAgent,
    AgentRole.DATA_NEED_EXTRACTOR: DataNeedExtractorAgent,
    AgentRole.DRAFTER: DrafterAgent,
    AgentRole.FORMALIZER: FormalizerAgent,
    AgentRole.CRITIC: CriticAgent,
}


def get_protocol_for_role(role: AgentRole) -> type:
    """Get the Protocol type for a given agent role."""
    return AGENT_PROTOCOLS[role]


def is_valid_agent(agent: object, role: AgentRole) -> bool:
    """Check if an object implements the protocol for a role."""
    protocol = get_protocol_for_role(role)
    return isinstance(agent, protocol)


# =============================================================================
# AGENT ROUTING (Phase 6 WS6.3)
# =============================================================================


@dataclass(frozen=True, slots=True)
class RoutingState:
    """Immutable snapshot of agent pipeline state for routing decisions."""

    current_role: AgentRole
    iteration: int
    error_count: int
    confidence: float  # 0.0 - 1.0
    budget_remaining_ratio: float  # 0.0 - 1.0
    history: tuple[AgentRole, ...] = ()


@runtime_checkable
class AgentRouter(Protocol):
    """Protocol for dynamic agent selection and routing."""

    def select_next_agent(self, state: RoutingState) -> AgentRole:
        """Choose the next agent role based on pipeline state."""
        ...

    def should_escalate(self, state: RoutingState) -> bool:
        """Return ``True`` if the pipeline should escalate to PI."""
        ...
