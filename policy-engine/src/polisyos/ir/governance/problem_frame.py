"""Define the Trinity ``what`` artifact and its objective/constraint vocabulary.

``ProblemFrame`` is the stable problem statement in the Trinity contract: it
captures the decision objective, KPI semantics, feasibility boundaries, and
stakeholder scope that policy proposals must respect. ``PolicySpec`` and
``ModelSpec`` may iterate around this artifact, but downstream governance and
optimization should treat ``ProblemFrame`` as the fixed reference for "what
success means" and "what cannot be violated".
"""

from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from itertools import chain
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import BeforeValidator, Field, ValidationInfo, field_validator, model_validator

from polisyos.ir._internal.validation import ensure_unique_ids
from polisyos.ir.kernel.base import SLOT_ID_PATTERN, KernelModel, reject_float

if TYPE_CHECKING:
    from collections.abc import Iterator

    from polisyos.ir.kernel.numbers import DecimalValue, NonNegativeDecimal
    from polisyos.ir.kernel.values import (
        CountValue,
        DurationValue,
        MoneyValue,
        RateValue,
    )
    from polisyos.ir.model_layer.types import EntityType, OptimizationDirection, TranslatableString
else:
    from polisyos.ir.kernel.numbers import DecimalValue, NonNegativeDecimal
    from polisyos.ir.kernel.values import CountValue, DurationValue, MoneyValue, RateValue
    from polisyos.ir.model_layer.types import EntityType, OptimizationDirection, TranslatableString

# Constants
ID_PATTERN = r"^[a-z][a-z0-9_]*$"
SCHEMA_VERSION_PATTERN = r"^\d+\.\d+$"
MAX_OBJECTIVES = 20
MAX_CONSTRAINTS = 50
MAX_STAKEHOLDERS = 100
MAX_KPIS = 30
MAX_SUCCESS_CRITERIA = 20

PercentValue = Annotated[Decimal, BeforeValidator(reject_float), Field(ge=0, le=100)]
UnitIntervalValue = Annotated[Decimal, BeforeValidator(reject_float), Field(ge=0, le=1)]


class ProblemDomain(str, Enum):
    """Classify the domain vocabulary used to route metrics and templates.

    The domain label is consumed by authoring tools and reporting layers to
    choose problem-specific defaults; ``CUSTOM`` is the escape hatch when no
    built-in domain taxonomy applies.
    """

    FISCAL = "fiscal"
    MONETARY = "monetary"
    SOCIAL = "social"
    ENVIRONMENTAL = "environmental"
    LABOR = "labor"
    HEALTHCARE = "healthcare"
    EDUCATION = "education"
    INFRASTRUCTURE = "infrastructure"
    REGULATORY = "regulatory"
    TRADE = "trade"
    CUSTOM = "custom"


class PolicyDomainIdentity(KernelModel):
    """Preserve a declared domain independently of the routing category.

    The identity is a candidate description, never proof that a domain,
    method, data source, or intervention is admissible. Namespace and revision
    are both absent for an unresolved name and both present for a scoped name.
    Labels may be translated without changing identity.
    """

    name: str = Field(min_length=1, strict=True)
    namespace: str | None = Field(default=None, min_length=1, strict=True)
    revision: str | None = Field(default=None, min_length=1, strict=True)
    labels: dict[str, str] = Field(default_factory=dict)

    @field_validator("name", "namespace", "revision")
    @classmethod
    def _reject_padded_identity(cls, value: str | None) -> str | None:
        if value is not None and (not value.strip() or value != value.strip()):
            raise ValueError("domain identity must be nonempty and unpadded")
        return value

    @model_validator(mode="after")
    def _complete_scope(self) -> PolicyDomainIdentity:
        if (self.namespace is None) != (self.revision is None):
            raise ValueError("domain identity needs both namespace and revision")
        if any(not key.strip() or not value.strip() for key, value in self.labels.items()):
            raise ValueError("domain identity labels must be nonempty")
        return self

    def candidate_ref(self) -> str:
        """Return a stable scoped reference without conferring authority."""
        payload = json.dumps(
            [self.namespace, self.name, self.revision],
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        return f"domain-candidate:sha256:{hashlib.sha256(payload).hexdigest()}"


class ProblemFrameCapacity(KernelModel):
    """Versioned operational limits selected by a trusted caller.

    Limits govern one materialized frame and are not authority to weaken any
    substantive goal, obligation, norm, or stakeholder right.
    """

    profile_id: str = Field(min_length=1, max_length=200, strict=True)
    version: str = Field(min_length=1, max_length=100, strict=True)
    max_objectives: int = Field(default=MAX_OBJECTIVES, ge=0, strict=True)
    max_kpis: int = Field(default=MAX_KPIS, ge=0, strict=True)
    max_success_criteria: int = Field(default=MAX_SUCCESS_CRITERIA, ge=0, strict=True)
    max_hard_constraints: int = Field(default=MAX_CONSTRAINTS, ge=0, strict=True)
    max_soft_constraints: int = Field(default=MAX_CONSTRAINTS, ge=0, strict=True)
    max_stakeholders: int = Field(default=MAX_STAKEHOLDERS, ge=0, strict=True)
    max_stakeholder_bindings: int = Field(default=MAX_STAKEHOLDERS * 5, ge=0, strict=True)
    max_utility_terms: int = Field(default=MAX_STAKEHOLDERS * 5, ge=0, strict=True)
    max_rights: int = Field(default=MAX_STAKEHOLDERS * 5, ge=0, strict=True)
    max_normative_constraint_refs: int = Field(default=MAX_CONSTRAINTS, ge=0, strict=True)
    max_narrative_chars: int = Field(
        default=5000, ge=0, strict=True, exclude_if=lambda value: value == 5000
    )
    max_labels: int = Field(default=20, ge=0, strict=True, exclude_if=lambda value: value == 20)
    max_notes: int = Field(default=50, ge=0, strict=True, exclude_if=lambda value: value == 50)

    @field_validator("profile_id", "version")
    @classmethod
    def _reject_unstable_name(cls, value: str) -> str:
        if not value.strip() or value != value.strip():
            raise ValueError("capacity profile identity must be nonempty and unpadded")
        return value


_DEFAULT_FRAME_CAPACITY = ProblemFrameCapacity(profile_id="legacy", version="1.0")
_FRAME_CAPACITY_FIELDS = (
    "max_objectives",
    "max_kpis",
    "max_success_criteria",
    "max_hard_constraints",
    "max_soft_constraints",
    "max_stakeholders",
    "max_stakeholder_bindings",
    "max_utility_terms",
    "max_rights",
    "max_normative_constraint_refs",
    "max_narrative_chars",
    "max_labels",
    "max_notes",
)


@dataclass(slots=True)
class _FrameCapacityLease:
    profile: ProblemFrameCapacity
    parent: _FrameCapacityLease | None
    active: bool = True


_ACTIVE_FRAME_CAPACITY: ContextVar[_FrameCapacityLease | None] = ContextVar(
    "policyos_problem_frame_capacity", default=None
)


def _capacity_lease_is_live(lease: _FrameCapacityLease | None) -> bool:
    if lease is None:
        return False
    while lease is not None:
        if not lease.active:
            return False
        lease = lease.parent
    return True


def _problem_frame_capacity_scope_is_live() -> bool:
    """Identify whether an admitted operation currently constrains reads."""
    return _capacity_lease_is_live(_ACTIVE_FRAME_CAPACITY.get())


def _profile_fits_parent(child: ProblemFrameCapacity, parent: ProblemFrameCapacity) -> bool:
    return all(getattr(child, name) <= getattr(parent, name) for name in _FRAME_CAPACITY_FIELDS)


def _check_frame_capacity_scope(profile: ProblemFrameCapacity) -> None:
    if not isinstance(profile, ProblemFrameCapacity):
        raise TypeError("problem frame capacity must be a ProblemFrameCapacity")
    # A frozen Pydantic object can still have been forged with model_copy.
    ProblemFrameCapacity.model_validate(profile.model_dump(mode="python"))
    parent = _ACTIVE_FRAME_CAPACITY.get()
    if parent is not None:
        if not _capacity_lease_is_live(parent):
            raise ValueError("problem frame capacity scope expired")
        if not _profile_fits_parent(profile, parent.profile):
            raise ValueError("nested problem frame capacity cannot expand its parent")


@contextmanager
def _problem_frame_capacity_scope(profile: ProblemFrameCapacity | None) -> Iterator[None]:
    """Carry a selected capacity across nested owner calls without widening it."""
    parent = _ACTIVE_FRAME_CAPACITY.get()
    if parent is not None and not _capacity_lease_is_live(parent):
        raise ValueError("problem frame capacity scope expired")
    if profile is None:
        yield
        return
    _check_frame_capacity_scope(profile)
    lease = _FrameCapacityLease(profile=profile, parent=parent)
    token = _ACTIVE_FRAME_CAPACITY.set(lease)
    try:
        yield
    finally:
        lease.active = False
        _ACTIVE_FRAME_CAPACITY.reset(token)


@contextmanager
def problem_frame_capacity_scope(profile: ProblemFrameCapacity) -> Iterator[None]:
    """Bind one trusted operation's capacity to nested frame consumers.

    A child scope may narrow capacity. A task that outlives its parent scope
    cannot keep using the expired permission. This scope is not authority to
    select a profile from an untrusted candidate or bypass artifact admission.
    """
    if not isinstance(profile, ProblemFrameCapacity):
        raise TypeError("problem frame capacity must be a ProblemFrameCapacity")
    with _problem_frame_capacity_scope(profile):
        yield


class ConstraintType(str, Enum):
    """Declare whether a constraint is a hard feasibility gate or a soft penalty.

    ``ProblemFrame`` validators keep hard and soft constraints in separate
    collections, while portfolio/search routines can use ``SOFT`` entries with
    ``ConstraintSpec.penalty_weight`` as a scalarized penalty term.
    """

    HARD = "hard"  # Must be satisfied
    SOFT = "soft"  # Preferred but not required


class NormativeArbitrationPolicy(str, Enum):
    """Supported formal arbitration policies."""

    LEXICOGRAPHIC_RIGHTS = "lexicographic_rights"
    WEIGHTED_WELFARE = "weighted_welfare"
    MAX_MIN_HARM = "max_min_harm"
    PARETO_FILTER = "pareto_filter"


class NormativeComparisonMode(str, Enum):
    """Supported comparison modes for arbitration."""

    PROPOSAL_VS_BASELINE = "proposal_vs_baseline"


class NormativeOutcomeChannel(str, Enum):
    """Canonical channels that can feed normative utilities/rights."""

    SIMULATION_METRIC = "simulation_metric"
    DISTRIBUTIONAL_NET_IMPACT = "distributional_net_impact"
    DISTRIBUTIONAL_LOSERS_SHARE = "distributional_losers_share"
    DISTRIBUTIONAL_WINNERS_SHARE = "distributional_winners_share"
    DISTRIBUTIONAL_OVERALL_GINI_DELTA = "distributional_overall_gini_delta"
    UNCERTAINTY_CI_WIDTH_RATIO = "uncertainty_ci_width_ratio"
    SYNTHESIZED = "synthesized"


class NormativeComparisonTarget(str, Enum):
    """Which quantity a right condition evaluates."""

    PROPOSAL = "proposal"
    BASELINE = "baseline"
    DELTA = "delta"


class UtilityDirection(str, Enum):
    """Utility aggregation direction for a stakeholder term."""

    MAXIMIZE = "maximize"
    MINIMIZE = "minimize"


class KPISpec(KernelModel):
    """Describe one measurable success signal anchored to the metric registry.

    A KPI is the user-facing metric vocabulary for the ``what`` artifact: it
    links narrative objectives to a concrete ``metric_id``, optional
    baseline/target values, and an optimization direction that downstream
    scoring and reporting stages can interpret consistently.
    """

    kpi_id: str = Field(..., pattern=ID_PATTERN, description="Unique KPI identifier")
    metric_id: str = Field(..., pattern=ID_PATTERN, description="Reference to metric registry")
    name: TranslatableString | None = Field(None, description="Human-readable KPI name")
    unit_id: str | None = Field(None, pattern=ID_PATTERN, description="Unit of measurement")
    baseline_value: DecimalValue | None = Field(None, description="Current/starting value")
    target_value: DecimalValue | None = Field(None, description="Desired target value")
    direction: OptimizationDirection = Field(
        ..., description="Optimization direction: maximize, minimize, or maintain_range"
    )
    weight: PercentValue = Field(
        default=Decimal("1"), description="Relative importance weight (0-100)"
    )
    notes: list[str] = Field(default_factory=list, max_length=10)


class ObjectiveSpec(KernelModel):
    """
    Formal objective specification linking to metrics.

    Preserves compatibility with existing ObjectiveSpec in surface.py.
    """

    objective_id: str = Field(..., pattern=ID_PATTERN)
    metric_id: str = Field(..., pattern=ID_PATTERN)
    direction: OptimizationDirection
    target: DecimalValue | None = None
    weight: NonNegativeDecimal = Decimal("1")
    kpi_refs: list[str] = Field(
        default_factory=list,
        description="References to KPIs this objective relates to",
    )


class SuccessCriterion(KernelModel):
    """
    Formal success criterion with threshold and operator.

    Defines when an objective/KPI is considered achieved.
    """

    criterion_id: str = Field(..., pattern=ID_PATTERN)
    kpi_id: str = Field(..., pattern=ID_PATTERN, description="KPI this criterion evaluates")
    operator: Literal["<", "<=", "==", "!=", ">=", ">"] = Field(
        ..., description="Comparison operator"
    )
    threshold: DecimalValue | MoneyValue | RateValue | CountValue = Field(
        ..., description="Success threshold value"
    )
    confidence_level: UnitIntervalValue | None = Field(
        None, description="Required confidence level (0-1)"
    )
    notes: list[str] = Field(default_factory=list, max_length=5)


class ConstraintSpec(KernelModel):
    """Specify one feasibility boundary or soft penalty attached to a metric slot.

    Hard constraints are expected to fail governance or search admission when
    violated, whereas soft constraints may be traded off using
    ``penalty_weight``. Use ``slot_id`` and ``operator`` when the constraint is
    tied to a concrete metric channel.
    """

    constraint_id: str = Field(..., pattern=ID_PATTERN)
    constraint_type: ConstraintType = Field(
        default=ConstraintType.HARD, description="Hard (must satisfy) or soft (preferred)"
    )
    value: MoneyValue | RateValue | CountValue | DurationValue | DecimalValue | int | str | bool = (
        Field(..., description="Constraint value or threshold")
    )
    slot_id: str | None = Field(None, pattern=SLOT_ID_PATTERN, description="Slot this constrains")
    operator: Literal["<", "<=", "==", "!=", ">=", ">"] | None = Field(
        None, description="Comparison operator (if applicable)"
    )
    penalty_weight: NonNegativeDecimal | None = Field(
        None, description="Penalty weight for soft constraint violation"
    )
    notes: list[str] = Field(default_factory=list, max_length=5)


class StakeholderSpec(KernelModel):
    """Capture the affected actor set used by equity and arbitration passes.

    Stakeholders define whose outcomes must be tracked in ``ProblemFrame`` and
    optionally prioritized in ``NormativeFrame``. Downstream fairness,
    distributional, and policy communication layers read this contract to align
    metric impacts with stakeholder semantics.
    """

    stakeholder_id: str = Field(..., pattern=ID_PATTERN)
    entity_type: EntityType
    name: TranslatableString | None = None
    role: str | None = Field(None, max_length=100, description="Role in the problem space")
    impact_direction: Literal["positive", "negative", "mixed", "neutral"] | None = Field(
        None, description="Expected policy impact direction"
    )
    priority: Annotated[int, Field(ge=1, le=10)] = Field(
        default=5, description="Stakeholder priority (1-10)"
    )
    attributes: dict[str, str | int | bool] = Field(default_factory=dict)


class StakeholderOutcomeBinding(KernelModel):
    """Map a stakeholder to a concrete outcome channel and key."""

    binding_id: str = Field(..., pattern=ID_PATTERN)
    stakeholder_id: str = Field(..., pattern=ID_PATTERN)
    channel: NormativeOutcomeChannel
    outcome_key: str = Field(..., min_length=1, max_length=200)
    weight: NonNegativeDecimal = Decimal("1")
    notes: list[str] = Field(default_factory=list, max_length=10)


class StakeholderUtilityTerm(KernelModel):
    """Explicit utility term for stakeholder welfare aggregation."""

    term_id: str = Field(..., pattern=ID_PATTERN)
    stakeholder_id: str = Field(..., pattern=ID_PATTERN)
    binding_refs: list[str] = Field(default_factory=list, max_length=10)
    direction: UtilityDirection = UtilityDirection.MAXIMIZE
    coefficient: DecimalValue = Decimal("1")
    welfare_weight: NonNegativeDecimal = Decimal("1")
    notes: list[str] = Field(default_factory=list, max_length=10)


class StakeholderRightSpec(KernelModel):
    """Explicit normative right attached to a stakeholder."""

    right_id: str = Field(..., pattern=ID_PATTERN)
    stakeholder_id: str = Field(..., pattern=ID_PATTERN)
    binding_ref: str | None = Field(None, pattern=ID_PATTERN)
    compare_to: NormativeComparisonTarget = NormativeComparisonTarget.DELTA
    operator: Literal["<", "<=", "==", "!=", ">=", ">"]
    threshold: DecimalValue | int | str | bool
    hard: bool = True
    notes: list[str] = Field(default_factory=list, max_length=10)


class NormativeFrame(KernelModel):
    """Formal value-conflict model used by normative arbitration."""

    comparison_mode: NormativeComparisonMode = NormativeComparisonMode.PROPOSAL_VS_BASELINE
    default_policy: NormativeArbitrationPolicy = NormativeArbitrationPolicy.LEXICOGRAPHIC_RIGHTS
    enabled_policies: list[NormativeArbitrationPolicy] = Field(
        default_factory=lambda: [NormativeArbitrationPolicy.LEXICOGRAPHIC_RIGHTS],
        max_length=4,
    )
    stakeholder_bindings: list[StakeholderOutcomeBinding] = Field(
        default_factory=list,
    )
    utility_terms: list[StakeholderUtilityTerm] = Field(
        default_factory=list,
    )
    rights_catalog: list[StakeholderRightSpec] = Field(
        default_factory=list,
    )
    hard_constraint_refs: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def _validate_capacity(self, info: ValidationInfo) -> NormativeFrame:
        profile = _capacity_from_context(info)
        _check_collection_capacity(_normative_counts(self, profile))
        return self


class ProblemFrameCounts(KernelModel):
    """Number of records declared for each collection in a frame manifest."""

    objectives: int = Field(ge=0, strict=True)
    kpis: int = Field(ge=0, strict=True)
    success_criteria: int = Field(ge=0, strict=True)
    hard_constraints: int = Field(ge=0, strict=True)
    soft_constraints: int = Field(ge=0, strict=True)
    stakeholders: int = Field(ge=0, strict=True)


class ProblemFramePart(KernelModel):
    """One content-bound part of a candidate problem frame."""

    schema_version: Literal["1.0"] = "1.0"
    problem_id: str = Field(pattern=ID_PATTERN)
    part_id: str = Field(pattern=ID_PATTERN)
    objectives: list[ObjectiveSpec] = Field(default_factory=list)
    kpis: list[KPISpec] = Field(default_factory=list)
    success_criteria: list[SuccessCriterion] = Field(default_factory=list)
    hard_constraints: list[ConstraintSpec] = Field(default_factory=list)
    soft_constraints: list[ConstraintSpec] = Field(default_factory=list)
    stakeholders: list[StakeholderSpec] = Field(default_factory=list)


class ProblemFramePartReference(KernelModel):
    """Pin the bytes and identity of a part without granting read access."""

    part_id: str = Field(pattern=ID_PATTERN)
    content_ref: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    bytes: int = Field(ge=0, strict=True)


class ProblemFrameManifest(KernelModel):
    """Declare one frame's part sequence and expected collection sizes.

    The declaration is candidate input. It does not establish that an external
    source or human-authored problem was completely captured.
    """

    schema_version: Literal["1.0"] = "1.0"
    problem_id: str = Field(pattern=ID_PATTERN)
    domain: ProblemDomain
    domain_identity: PolicyDomainIdentity | None = None
    capacity_profile: ProblemFrameCapacity
    expected_counts: ProblemFrameCounts
    parts: list[ProblemFramePartReference]
    normative_frame: NormativeFrame | None = None
    narrative: str | None = None
    labels: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_metadata_capacity(self, info: ValidationInfo) -> ProblemFrameManifest:
        profile = _capacity_from_context(info)
        _check_collection_capacity(
            _metadata_counts(
                narrative=self.narrative,
                labels=self.labels,
                notes=self.notes,
                profile=profile,
            )
        )
        return self

    @model_validator(mode="after")
    def _unique_parts(self) -> ProblemFrameManifest:
        ensure_unique_ids(self.parts, key_fn=lambda item: item.part_id, label="part_id")
        return self


def _capacity_from_context(info: ValidationInfo) -> ProblemFrameCapacity:
    lease = _ACTIVE_FRAME_CAPACITY.get()
    live = _capacity_lease_is_live(lease)
    if lease is not None and not live:
        raise ValueError("problem frame capacity scope expired")
    if isinstance(info.context, dict) and "problem_frame_capacity" in info.context:
        profile = info.context["problem_frame_capacity"]
        if not isinstance(profile, ProblemFrameCapacity):
            raise ValueError("problem_frame_capacity must be a trusted ProblemFrameCapacity")
        ProblemFrameCapacity.model_validate(profile.model_dump(mode="python"))
        if live and lease is not None and not _profile_fits_parent(profile, lease.profile):
            raise ValueError("nested problem frame capacity cannot expand its parent")
        return profile
    if live and lease is not None:
        return lease.profile
    return _DEFAULT_FRAME_CAPACITY


def _check_collection_capacity(counts: tuple[tuple[str, int, int], ...]) -> None:
    for label, actual, limit in counts:
        if actual > limit:
            raise ValueError(f"{label} exceeds selected capacity: {actual} > {limit}")


def _metadata_counts(
    *, narrative: str | None, labels: list[str], notes: list[str], profile: ProblemFrameCapacity
) -> tuple[tuple[str, int, int], ...]:
    """Return candidate metadata sizes against the caller-selected profile."""
    return (
        (
            "narrative_chars",
            0 if narrative is None else len(narrative),
            profile.max_narrative_chars,
        ),
        ("labels", len(labels), profile.max_labels),
        ("notes", len(notes), profile.max_notes),
    )


def _normative_counts(
    normative: NormativeFrame, profile: ProblemFrameCapacity
) -> tuple[tuple[str, int, int], ...]:
    return (
        (
            "stakeholder_bindings",
            len(normative.stakeholder_bindings),
            profile.max_stakeholder_bindings,
        ),
        ("utility_terms", len(normative.utility_terms), profile.max_utility_terms),
        ("rights_catalog", len(normative.rights_catalog), profile.max_rights),
        (
            "hard_constraint_refs",
            len(normative.hard_constraint_refs),
            profile.max_normative_constraint_refs,
        ),
    )


def _legacy_capacity(profile: ProblemFrameCapacity) -> ProblemFrameCapacity:
    """Allow a caller to narrow, but never expand, historical frame limits."""
    return profile.model_copy(
        update={
            name: min(getattr(profile, name), getattr(_DEFAULT_FRAME_CAPACITY, name))
            for name in _FRAME_CAPACITY_FIELDS
        }
    )


def default_problem_frame_capacity() -> ProblemFrameCapacity:
    """Return legacy capacity intersected with a live enclosing operation.

    The derived identity binds both the parent profile and the versioned
    intersection rule. An expired parent cannot grant a new default scope.
    """
    lease = _ACTIVE_FRAME_CAPACITY.get()
    if lease is None:
        return _DEFAULT_FRAME_CAPACITY
    if not _capacity_lease_is_live(lease):
        raise ValueError("problem frame capacity scope expired")
    payload = json.dumps(
        {"rule": "legacy_intersection.v1", "parent": lease.profile.model_dump(mode="json")},
        sort_keys=True,
        ensure_ascii=True,
        separators=(",", ":"),
    ).encode("ascii")
    derived = _legacy_capacity(lease.profile)
    return derived.model_copy(
        update={
            "profile_id": f"legacy-intersection:{hashlib.sha256(payload).hexdigest()}",
            "version": "1.0",
        }
    )


class ProblemFrame(KernelModel):
    """Define the Trinity ``what`` contract for objectives, metrics, and guardrails.

    ``ProblemFrame`` answers "what problem are we solving and under which
    boundaries?" and is expected to remain stable while ``PolicySpec`` explores
    interventions and ``ModelSpec`` explores simulation assumptions. Use this
    artifact as the canonical anchor for optimizer objectives, governance
    constraints, stakeholder interpretation, and human-facing summaries.

    Attributes:
        problem_id: Stable identifier for the policy problem within a project.
        domain: Domain taxonomy used for reporting and authoring defaults.
        objectives: Formal optimization objectives tied to registry metrics.
        kpis: Business-facing KPI definitions that quantify progress.
        success_criteria: Threshold tests that define when a KPI is considered met.
        hard_constraints: Non-negotiable feasibility boundaries.
        soft_constraints: Penalty-based preferences that search may trade off.
        stakeholders: Affected actor groups used by equity and arbitration logic.
        normative_frame: Optional welfare/rights model for normative arbitration.
        narrative: Human-readable problem statement preserved alongside the schema.
    """

    schema_version: str = Field(default="1.0", pattern=SCHEMA_VERSION_PATTERN)

    # Identity
    problem_id: str = Field(..., pattern=ID_PATTERN, description="Unique problem identifier")
    domain: ProblemDomain = Field(..., description="Policy domain classification")
    domain_identity: PolicyDomainIdentity | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    capacity_profile: ProblemFrameCapacity | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    assembly_manifest_ref: str | None = Field(
        default=None,
        pattern=r"^sha256:[a-f0-9]{64}$",
        exclude_if=lambda value: value is None,
        description="Candidate part manifest; source completeness is not established by this ref.",
    )
    assembly_coverage: Literal["manifest_declared"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    # Goals and Metrics
    objectives: list[ObjectiveSpec] = Field(
        default_factory=list,
        description="Formal optimization objectives",
    )
    kpis: list[KPISpec] = Field(
        default_factory=list,
        description="Key Performance Indicators",
    )
    success_criteria: list[SuccessCriterion] = Field(
        default_factory=list,
        description="Formal success thresholds",
    )

    # Constraints
    hard_constraints: list[ConstraintSpec] = Field(
        default_factory=list,
        description="Inviolable constraints",
    )
    soft_constraints: list[ConstraintSpec] = Field(
        default_factory=list,
        description="Preferred but flexible constraints",
    )

    # Stakeholders
    stakeholders: list[StakeholderSpec] = Field(
        default_factory=list,
        description="Entities affected by the problem",
    )
    normative_frame: NormativeFrame | None = Field(
        default=None,
        description="Optional formal normative arbitration model",
    )

    # Metadata
    narrative: str | None = Field(default=None, description="Human-readable problem description")
    labels: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_problem_frame(self, info: ValidationInfo) -> ProblemFrame:
        """Validate internal consistency of the problem frame."""

        profile = _capacity_from_context(info)
        if (self.assembly_manifest_ref is None) != (self.assembly_coverage is None):
            raise ValueError("problem frame assembly reference and coverage must appear together")
        if self.capacity_profile is not None:
            if self.schema_version != "1.1":
                raise ValueError("capacity profile requires problem frame schema 1.1")
            if (
                not (
                    (isinstance(info.context, dict) and "problem_frame_capacity" in info.context)
                    or _capacity_lease_is_live(_ACTIVE_FRAME_CAPACITY.get())
                )
                or self.capacity_profile != profile
            ):
                raise ValueError("problem frame capacity profile is not authorized by caller")
        else:
            profile = _legacy_capacity(profile)
        _check_collection_capacity(
            _metadata_counts(
                narrative=self.narrative,
                labels=self.labels,
                notes=self.notes,
                profile=profile,
            )
        )
        _check_collection_capacity(
            (
                ("objectives", len(self.objectives), profile.max_objectives),
                ("kpis", len(self.kpis), profile.max_kpis),
                ("success_criteria", len(self.success_criteria), profile.max_success_criteria),
                ("hard_constraints", len(self.hard_constraints), profile.max_hard_constraints),
                ("soft_constraints", len(self.soft_constraints), profile.max_soft_constraints),
                ("stakeholders", len(self.stakeholders), profile.max_stakeholders),
            )
        )

        ensure_unique_ids(
            self.objectives,
            key_fn=lambda item: item.objective_id,
            label="objective_id",
        )
        ensure_unique_ids(self.kpis, key_fn=lambda item: item.kpi_id, label="kpi_id")
        ensure_unique_ids(
            self.success_criteria,
            key_fn=lambda item: item.criterion_id,
            label="criterion_id",
        )
        ensure_unique_ids(
            chain(self.hard_constraints, self.soft_constraints),
            key_fn=lambda item: item.constraint_id,
            label="constraint_id",
        )
        ensure_unique_ids(
            self.stakeholders,
            key_fn=lambda item: item.stakeholder_id,
            label="stakeholder_id",
        )

        kpi_ids = {kpi.kpi_id for kpi in self.kpis}
        # Previously accepted frames did not carry a bound capacity profile.
        # New profiled frames validate links without changing historical replay.
        if self.capacity_profile is not None:
            for objective in self.objectives:
                if len(set(objective.kpi_refs)) != len(objective.kpi_refs):
                    raise ValueError(
                        f"Objective '{objective.objective_id}' has duplicate KPI references"
                    )
                for kpi_ref in objective.kpi_refs:
                    if kpi_ref not in kpi_ids:
                        raise ValueError(
                            f"Objective '{objective.objective_id}' references "
                            f"unknown KPI '{kpi_ref}'"
                        )
        for criterion in self.success_criteria:
            if criterion.kpi_id not in kpi_ids:
                raise ValueError(
                    f"Success criterion '{criterion.criterion_id}' references "
                    f"unknown KPI '{criterion.kpi_id}'"
                )

        for constraint in self.hard_constraints:
            if constraint.constraint_type != ConstraintType.HARD:
                raise ValueError(
                    f"Constraint '{constraint.constraint_id}' in hard_constraints "
                    f"must have constraint_type=HARD"
                )
        for constraint in self.soft_constraints:
            if constraint.constraint_type != ConstraintType.SOFT:
                raise ValueError(
                    f"Constraint '{constraint.constraint_id}' in soft_constraints "
                    f"must have constraint_type=SOFT"
                )

        if self.normative_frame is not None:
            _check_collection_capacity(_normative_counts(self.normative_frame, profile))
            self._validate_normative_frame()

        return self

    def _validate_normative_frame(self) -> None:
        if self.normative_frame is None:
            raise ValueError("normative_frame must be present before validation")
        normative = self.normative_frame
        stakeholder_ids = {stakeholder.stakeholder_id for stakeholder in self.stakeholders}
        hard_constraint_ids = {constraint.constraint_id for constraint in self.hard_constraints}

        ensure_unique_ids(
            normative.stakeholder_bindings,
            key_fn=lambda item: item.binding_id,
            label="binding_id",
        )
        ensure_unique_ids(
            normative.utility_terms,
            key_fn=lambda item: item.term_id,
            label="term_id",
        )
        ensure_unique_ids(
            normative.rights_catalog,
            key_fn=lambda item: item.right_id,
            label="right_id",
        )

        if not normative.enabled_policies:
            raise ValueError("normative_frame.enabled_policies must not be empty")
        if normative.default_policy not in normative.enabled_policies:
            raise ValueError("normative_frame.default_policy must be present in enabled_policies")

        binding_ids = {binding.binding_id for binding in normative.stakeholder_bindings}
        for binding in normative.stakeholder_bindings:
            if binding.stakeholder_id not in stakeholder_ids:
                raise ValueError(
                    "normative_frame.stakeholder_bindings references unknown stakeholder "
                    f"'{binding.stakeholder_id}'"
                )

        for term in normative.utility_terms:
            if term.stakeholder_id not in stakeholder_ids:
                raise ValueError(
                    "normative_frame.utility_terms references unknown stakeholder "
                    f"'{term.stakeholder_id}'"
                )
            if self.capacity_profile is not None and len(set(term.binding_refs)) != len(
                term.binding_refs
            ):
                raise ValueError(
                    f"normative_frame.utility_terms '{term.term_id}' has duplicate binding refs"
                )
            for binding_ref in term.binding_refs:
                if binding_ref not in binding_ids:
                    raise ValueError(
                        f"normative_frame.utility_terms references unknown binding '{binding_ref}'"
                    )

        for right in normative.rights_catalog:
            if right.stakeholder_id not in stakeholder_ids:
                raise ValueError(
                    "normative_frame.rights_catalog references unknown stakeholder "
                    f"'{right.stakeholder_id}'"
                )
            if right.binding_ref is not None and right.binding_ref not in binding_ids:
                raise ValueError(
                    "normative_frame.rights_catalog references unknown binding "
                    f"'{right.binding_ref}'"
                )

        if self.capacity_profile is not None and len(set(normative.hard_constraint_refs)) != len(
            normative.hard_constraint_refs
        ):
            raise ValueError("normative_frame.hard_constraint_refs contains duplicate refs")
        for constraint_ref in normative.hard_constraint_refs:
            if constraint_ref not in hard_constraint_ids:
                raise ValueError(
                    "normative_frame.hard_constraint_refs references unknown hard constraint "
                    f"'{constraint_ref}'"
                )
