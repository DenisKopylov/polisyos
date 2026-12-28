"""Version and select candidate interpretations of an original policy question."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Context, Decimal, localcontext
from typing import TYPE_CHECKING, Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from polisyos.core import artifacts, canon
from polisyos.core.artifacts import ArtifactRef
from polisyos.core.contracts import ScopedMeasurementOccurrenceRef
from polisyos.core.contracts.variable_binding import SelectedVariableBindingRef
from polisyos.core.security import tenant_scope
from polisyos.runtime.quality.design_problem import (
    DESIGN_PROBLEM_CURRENT_SCHEMA_VERSION,
    AuthorityProfile,
    CandidateLeverSpace,
    DesignConstraint,
    DesignObjective,
    DesignProblem,
    DesignProblemAuthorityError,
    DesignStakeholder,
    EvidenceAcquisitionNeeds,
    EvidenceNeed,
    JurisdictionTimeSemantics,
    NLProvenance,
    OutcomeOfInterest,
    UserSourceRefusalBinding,
)
from polisyos.runtime.quality.framing_case import (
    FramingAnswer,
    FramingAnswerRecord,
    FramingCaseContext,
)
from polisyos.runtime.quality.program_composition import (
    PROGRAM_COMPOSITION_HINT,
    candidate_program_review,
)

if TYPE_CHECKING:
    from polisyos.core.artifacts import ArtifactStore

FRAMING_CONTEXT_KEY = "policy_problem_framing"
CAPACITY_CANDIDATE_CONTEXT_KEY = "policy_capacity_candidate"
FRAMING_SOURCE_SURFACE = "runtime.control.nl_problem_framing"
FRAMING_REVISION_KIND = "runtime.quality.problem_framing_revision"
FRAMING_SELECTION_KIND = "runtime.quality.problem_framing_selection"
_LEGACY_RULE_VERSION = "polisyos.problem_framing.explicit_scope.v1"
_RULE_VERSION = "polisyos.problem_framing.explicit_scope.v2"
_LEGACY_REVISION_SCHEMA = "polisyos.problem_framing.revision.v1"
_PREVIOUS_REVISION_SCHEMA = "polisyos.problem_framing.revision.v2"
_REVISION_SCHEMA = "polisyos.problem_framing.revision.v3"
_LEGACY_SELECTION_SCHEMA = "polisyos.problem_framing.selection.v1"
_SELECTION_SCHEMA = "polisyos.problem_framing.selection.v2"
_PRODUCER = artifacts.ProducerInfo(
    component="polisyos.runtime.quality.problem_framing", version="1"
)
_CANON = canon.CanonSpec()
_ID = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,127}$")]
_MAX_FRAME_EVIDENCE_NEEDS = 20
_IDENTITY = Annotated[str, Field(min_length=1, max_length=256)]
_QUESTION = Annotated[str, Field(min_length=1, max_length=10_000, pattern=r"\S")]
_DESCRIPTION = Annotated[str, Field(min_length=1, max_length=2000, pattern=r"\S")]
_LANGUAGE = Annotated[str, Field(pattern=r"^[a-z]{2,8}(?:-[a-zA-Z0-9]{1,8}){0,3}$")]
_HASH = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
_CapacityParameter = Annotated[Decimal, Field(allow_inf_nan=False, max_digits=15)]
_SCOPE_FIELDS = frozenset(
    {
        "domain",
        "problem_statement",
        "jurisdiction_time",
        "outcome",
        "measurement_version",
    }
)


def _normalize_framing_text(value: str | None) -> str:
    """Match the NL compiler's literal-quote normalization without semantic rewriting."""
    return " ".join((value or "").casefold().split())


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class FramingOption(_Model):
    """Describe candidate consequences without selecting or authorizing an option."""

    option_id: _ID
    label: _DESCRIPTION
    action_effect: _DESCRIPTION | None = None
    admissibility_effect: _DESCRIPTION | None = None
    affected_group_effect: _DESCRIPTION | None = None
    cost_effect: _DESCRIPTION | None = None

    @model_validator(mode="after")
    def _has_decision_effect(self) -> Self:
        if not any(
            (
                self.action_effect,
                self.admissibility_effect,
                self.affected_group_effect,
                self.cost_effect,
            )
        ):
            raise ValueError("pdc_framing_option_consequence_required")
        return self

    def consequence_signature(self) -> tuple[str | None, ...]:
        """Return only the declared decision dimensions, excluding display labels."""
        return (
            self.action_effect,
            self.admissibility_effect,
            self.affected_group_effect,
            self.cost_effect,
        )


class FramingUnknown(_Model):
    """Name an unresolved question and the work that could resolve it."""

    unknown_id: _ID
    question: _DESCRIPTION
    next_work: _DESCRIPTION
    resolution_kind: Literal["unspecified", "user_choice", "external_fact"] = "unspecified"
    hard: bool = True
    evidence_need_id: _ID | None = None
    affected_scope_ids: tuple[_ID, ...] = ()
    allow_refusal: bool = False
    options: tuple[FramingOption, ...] = Field(default=(), max_length=8)

    @model_validator(mode="after")
    def _typed_resolution(self) -> Self:
        if len(self.affected_scope_ids) != len(set(self.affected_scope_ids)):
            raise ValueError("pdc_framing_unknown_scope_id_duplicated")
        option_ids = [option.option_id for option in self.options]
        if len(option_ids) != len(set(option_ids)):
            raise ValueError("pdc_framing_unknown_option_id_duplicated")

        if self.resolution_kind == "user_choice":
            if self.evidence_need_id is not None or len(self.options) < 2:
                raise ValueError("pdc_framing_user_choice_options_required")
            if len({option.consequence_signature() for option in self.options}) < 2:
                raise ValueError("pdc_framing_user_choice_consequence_not_distinct")
        elif self.resolution_kind == "external_fact":
            if self.options or self.allow_refusal or self.evidence_need_id is None:
                raise ValueError("pdc_framing_external_fact_requires_evidence_need")
        elif self.evidence_need_id is not None or self.options or self.allow_refusal:
            raise ValueError("pdc_framing_untyped_unknown_has_resolution_fields")
        return self


class FramingEvidenceLead(_Model):
    """Carry a discovery clue with no status upgrade from its label or presence."""

    kind: Literal["url", "source_family", "search_no_hits"]
    detail: _DESCRIPTION
    status: Literal["candidate_unverified"] = "candidate_unverified"


class FramingPopulation(_Model):
    """Pin population membership separately from a translated display name."""

    population_id: _ID
    population_ref: _IDENTITY | None = None
    name: _DESCRIPTION
    eligibility: _DESCRIPTION


class CapacityMeasurementSelection(ScopedMeasurementOccurrenceRef):
    """Require an explicit kind and media type at the framing input boundary."""

    kind: Literal["catalog.scoped_measurement_occurrence"] = Field(...)
    media_type: Literal["application/json"] = Field(...)


class CapacityInputPortsSelection(SelectedVariableBindingRef):
    """Pin model-side input requirements independently of a source measurement."""

    kind: Literal["ir.model_input_port_declaration"] = Field(...)
    media_type: Literal["application/json"] = Field(...)


class CapacityPopulationOutcome(_Model):
    """Declare a candidate model output for one framed population and period."""

    period: int = Field(strict=True, gt=0)
    metric_id: _ID
    population_id: _ID


class CapacityFramingProfile(_Model):
    """Declare the bounded model assumptions selected with a capacity frame."""

    model_artifact_id: _HASH
    world_scope: _DESCRIPTION
    known_at: AwareDatetime
    protected_minimum: _CapacityParameter
    evidence: dict[_ID, _CapacityParameter]
    input_ports_ref: CapacityInputPortsSelection | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Exact model input declaration for the selected historical measurements.",
    )
    observed_inputs: dict[_ID, CapacityMeasurementSelection] = Field(
        default_factory=dict,
        max_length=24,
        exclude_if=lambda value: not value,
        description="Explicit candidate assignments to selected historical cells. Verified on use.",
    )
    outcome_path: tuple[tuple[int, _ID, _ID], ...] = Field(min_length=1)
    population_outcomes: tuple[CapacityPopulationOutcome, ...] = Field(
        default_factory=tuple,
        exclude_if=lambda value: not value,
        description="Candidate output bindings to framed populations, checked on use.",
    )

    @model_validator(mode="after")
    def _separate_observations(self) -> Self:
        if self.input_ports_ref is not None and not self.observed_inputs:
            raise ValueError("pdc_framing_input_ports_without_observations")
        if self.evidence.keys() & self.observed_inputs.keys():
            raise ValueError("pdc_framing_observation_assumption_collision")
        if len({str(ref.artifact_id) for ref in self.observed_inputs.values()}) != len(
            self.observed_inputs
        ):
            raise ValueError("pdc_framing_duplicate_observation")
        if self.population_outcomes:
            outcome_periods = tuple(period for period, _, _ in self.outcome_path)
            binding_periods = tuple(item.period for item in self.population_outcomes)
            if set(binding_periods) != set(outcome_periods):
                raise ValueError("pdc_framing_population_outcome_periods_mismatch")
            by_period: dict[int, tuple[CapacityPopulationOutcome, ...]] = {
                period: tuple(item for item in self.population_outcomes if item.period == period)
                for period in outcome_periods
            }
            population_ids_by_period = []
            for period, overall, protected in self.outcome_path:
                rows = by_period[period]
                metric_ids = tuple(item.metric_id for item in rows)
                population_ids = tuple(item.population_id for item in rows)
                if (
                    len(set(metric_ids)) != len(metric_ids)
                    or len(set(population_ids)) != len(population_ids)
                    or set(metric_ids).intersection({overall, protected})
                ):
                    raise ValueError("pdc_framing_population_outcomes_must_be_distinct")
                population_ids_by_period.append(tuple(sorted(population_ids)))
            if any(ids != population_ids_by_period[0] for ids in population_ids_by_period[1:]):
                raise ValueError("pdc_framing_population_outcomes_must_be_stable_across_periods")
            ordered_population_outcomes = tuple(
                sorted(
                    self.population_outcomes,
                    key=lambda item: (item.period, item.metric_id, item.population_id),
                )
            )
            if ordered_population_outcomes != self.population_outcomes:
                return self.model_copy(update={"population_outcomes": ordered_population_outcomes})
        return self


class ProblemFramingDraft(_Model):
    """One candidate interpretation authored against a literal question span."""

    frame_id: _ID
    source_excerpt: _DESCRIPTION
    problem_statement: _DESCRIPTION
    domain: _ID
    objectives: tuple[DesignObjective, ...] = Field(min_length=1, max_length=20)
    target_population: tuple[FramingPopulation, ...] = Field(min_length=1, max_length=20)
    jurisdiction_time: JurisdictionTimeSemantics
    outcome: OutcomeOfInterest
    measurement_version: _DESCRIPTION
    candidate_lever_space: CandidateLeverSpace
    constraints: tuple[DesignConstraint, ...] = Field(default=(), max_length=40)
    evidence_needs: tuple[EvidenceNeed, ...] = Field(
        default=(), max_length=_MAX_FRAME_EVIDENCE_NEEDS
    )
    # One unresolved question per need plus the choice between target interpretations.
    unknowns: tuple[FramingUnknown, ...] = Field(
        default=(), max_length=_MAX_FRAME_EVIDENCE_NEEDS + 1
    )
    evidence_leads: tuple[FramingEvidenceLead, ...] = Field(default=(), max_length=30)
    admission_state: Literal["candidate_unverified"] = "candidate_unverified"
    capacity_parameters: dict[_ID, _CapacityParameter] | None = Field(
        default=None, min_length=1, max_length=24, exclude_if=lambda value: value is None
    )
    capacity_profile: CapacityFramingProfile | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _candidate_basis(self) -> Self:
        if (self.capacity_parameters is None) != (self.capacity_profile is None):
            raise ValueError("pdc_framing_capacity_profile_incomplete")
        if any(need.status != "required" or need.artifact_ref for need in self.evidence_needs):
            raise ValueError("pdc_framing_evidence_needs_are_candidate_only")
        for ids in (
            [row.objective_id for row in self.objectives],
            [row.population_id for row in self.target_population],
            [row.need_id for row in self.evidence_needs],
            [row.unknown_id for row in self.unknowns],
            [row.constraint_id for row in self.constraints],
            [row.lever_id for row in self.candidate_lever_space.candidate_levers],
        ):
            if len(ids) != len(set(ids)):
                raise ValueError("pdc_framing_scope_id_duplicated")

        evidence_need_ids = {need.need_id for need in self.evidence_needs}
        scope_ids = set(_SCOPE_FIELDS)
        scope_ids.update(row.objective_id for row in self.objectives)
        scope_ids.update(row.population_id for row in self.target_population)
        scope_ids.update(row.constraint_id for row in self.constraints)
        scope_ids.update(row.need_id for row in self.evidence_needs)
        scope_ids.update(row.lever_id for row in self.candidate_lever_space.candidate_levers)
        for unknown in self.unknowns:
            if (
                unknown.resolution_kind == "external_fact"
                and unknown.evidence_need_id not in evidence_need_ids
            ):
                raise ValueError("pdc_framing_external_fact_evidence_need_unbound")
            if set(unknown.affected_scope_ids) - scope_ids:
                raise ValueError("pdc_framing_unknown_scope_unbound")

        for constraint in self.constraints:
            if constraint.admissibility_basis != "request_text":
                raise ValueError(
                    f"pdc_framing_constraint_source_owner_unresolved:{constraint.constraint_id}"
                )
            if not constraint.source_text:
                raise ValueError(
                    f"pdc_framing_constraint_source_text_missing:{constraint.constraint_id}"
                )
            if constraint.evidence_ref is not None:
                raise ValueError(
                    f"pdc_framing_constraint_unverified_evidence_ref:{constraint.constraint_id}"
                )
        return self

    def _capacity_scope(self) -> dict[str, object]:
        """Keep both scope versions on their original exact decimal spelling."""
        if self.capacity_parameters is None or self.capacity_profile is None:
            return {}
        # _CapacityParameter admits at most 15 digits. Never round them to
        # an embedding caller's arithmetic precision or inherit its casing.
        with localcontext(Context(prec=28, capitals=1, Emin=-999999, Emax=999999, clamp=0)):
            return {
                "capacity_parameters": {
                    name: str(value.normalize()) for name, value in self.capacity_parameters.items()
                },
                "capacity_profile": self.capacity_profile.model_dump(mode="json"),
            }

    def scope_ref(self) -> str:
        """Hash current scope, constraints, evidence needs and typed uncertainty."""
        scope = {
            "rule_version": _RULE_VERSION,
            "domain": self.domain,
            "problem_statement": self.problem_statement,
            "objectives": sorted(
                (o.objective_id, o.metric_id, o.direction, o.description) for o in self.objectives
            ),
            "population": sorted(
                (p.population_id, p.population_ref or p.population_id, p.eligibility)
                for p in self.target_population
            ),
            "jurisdiction_time": self.jurisdiction_time.model_dump(mode="json"),
            "outcome": self.outcome.model_dump(mode="json"),
            "measurement_version": self.measurement_version,
            "operator_kinds": sorted(set(self.candidate_lever_space.allowed_operator_kinds)),
            "levers": sorted(
                (lever.lever_id, lever.operator_kind, lever.instrument, lever.target_slot)
                for lever in self.candidate_lever_space.candidate_levers
            ),
            "evidence": sorted(
                (
                    need.need_id,
                    need.required_for,
                    need.question,
                    need.status,
                    need.source_hint,
                    need.artifact_ref,
                )
                for need in self.evidence_needs
            ),
            "constraints": [
                constraint.model_dump(mode="json")
                for constraint in sorted(self.constraints, key=lambda row: row.constraint_id)
            ],
            "unknowns": [
                unknown.model_dump(mode="json")
                for unknown in sorted(self.unknowns, key=lambda row: row.unknown_id)
            ],
        }
        scope.update(self._capacity_scope())
        return canon.content_hash(canon.to_canonical_bytes(scope), prefix=True)

    def scope_ref_v1(self) -> str:
        """Recompute the original v1 digest for an already-persisted revision only."""
        scope = {
            "rule_version": _LEGACY_RULE_VERSION,
            "domain": self.domain,
            "problem_statement": self.problem_statement,
            "objectives": sorted(
                (o.objective_id, o.metric_id, o.direction, o.description) for o in self.objectives
            ),
            "population": sorted(
                (p.population_id, p.population_ref or p.population_id, p.eligibility)
                for p in self.target_population
            ),
            "jurisdiction_time": self.jurisdiction_time.model_dump(mode="json"),
            "outcome": self.outcome.model_dump(mode="json"),
            "measurement_version": self.measurement_version,
            "operator_kinds": sorted(set(self.candidate_lever_space.allowed_operator_kinds)),
            "levers": sorted(
                (lever.lever_id, lever.operator_kind, lever.instrument, lever.target_slot)
                for lever in self.candidate_lever_space.candidate_levers
            ),
            "evidence": sorted(
                (need.need_id, need.required_for, need.question) for need in self.evidence_needs
            ),
        }
        scope.update(self._capacity_scope())
        return canon.content_hash(canon.to_canonical_bytes(scope), prefix=True)

    def decision_signature(self) -> str:
        """Hash material action, admissibility, group, cost and evidence differences."""
        consequence_options = [
            {
                "unknown_id": unknown.unknown_id,
                "option_id": option.option_id,
                "consequences": option.consequence_signature(),
            }
            for unknown in self.unknowns
            if unknown.resolution_kind == "user_choice"
            for option in unknown.options
        ]
        decision_unknowns = [
            {
                "resolution_kind": unknown.resolution_kind,
                "hard": unknown.hard,
                "affected_scope_ids": sorted(unknown.affected_scope_ids),
            }
            for unknown in self.unknowns
            if unknown.resolution_kind != "unspecified"
        ]
        signature = {
            "domain": self.domain,
            "objectives": [item.model_dump(mode="json") for item in self.objectives],
            "constraints": [item.model_dump(mode="json") for item in self.constraints],
            "population": [item.model_dump(mode="json") for item in self.target_population],
            "jurisdiction_time": self.jurisdiction_time.model_dump(mode="json"),
            "outcome": self.outcome.model_dump(mode="json"),
            "measurement_version": self.measurement_version,
            "candidate_levers": [
                item.model_dump(mode="json") for item in self.candidate_lever_space.candidate_levers
            ],
            "evidence_needs": [item.model_dump(mode="json") for item in self.evidence_needs],
            "decision_unknowns": decision_unknowns,
            "consequence_options": consequence_options,
        }
        return canon.content_hash(canon.to_canonical_bytes(signature), prefix=True)


class FramingDecisionQuestion(_Model):
    """Expose a user-choice question with its exact candidate frame binding."""

    frame_id: _ID
    unknown: FramingUnknown


class ProblemFramingCommonBasis(_Model):
    """Represent exact common candidate facets while retaining unresolved limits."""

    status: Literal["candidate", "limited", "blocked"]
    admission_state: Literal["candidate_unverified"] = "candidate_unverified"
    domain: _ID | None = None
    objectives: tuple[DesignObjective, ...] = ()
    constraints: tuple[DesignConstraint, ...] = ()
    target_population: tuple[FramingPopulation, ...] = ()
    jurisdiction_time: JurisdictionTimeSemantics | None = None
    outcome: OutcomeOfInterest | None = None
    measurement_version: _DESCRIPTION | None = None
    candidate_lever_space: CandidateLeverSpace | None = None
    evidence_needs: tuple[EvidenceNeed, ...] = ()
    blocked_unknown_ids: tuple[_ID, ...] = ()
    soft_unknown_ids: tuple[_ID, ...] = ()


class ProblemFramingSubmission(_Model):
    """Submit competing working interpretations of a free policy question."""

    question: _QUESTION
    language: _LANGUAGE
    frames: tuple[ProblemFramingDraft, ...] = Field(min_length=1, max_length=8)
    previous_revision_ref: ArtifactRef | None = None
    case_context: FramingCaseContext | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _bind_question(self) -> Self:
        if len({frame.frame_id for frame in self.frames}) != len(self.frames):
            raise ValueError("pdc_framing_duplicate_frame_id")
        if len({frame.scope_ref() for frame in self.frames}) != len(self.frames):
            raise ValueError("pdc_framing_duplicate_scope")
        if len({frame.decision_signature() for frame in self.frames}) != len(self.frames):
            raise ValueError("pdc_framing_alternative_without_decision_change")
        if any(frame.source_excerpt not in self.question for frame in self.frames):
            raise ValueError("pdc_framing_excerpt_not_in_question")
        for frame in self.frames:
            for constraint in frame.constraints:
                if (
                    constraint.admissibility_basis == "request_text"
                    and constraint.source_text not in self.question
                ):
                    raise ValueError(
                        f"pdc_framing_constraint_source_not_in_question:{constraint.constraint_id}"
                    )
                if _normalize_framing_text(constraint.description) != _normalize_framing_text(
                    constraint.source_text
                ):
                    raise ValueError(
                        "pdc_framing_constraint_description_not_literal_source_quote:"
                        f"{constraint.constraint_id}"
                    )
        if (
            self.case_context is not None
            and self.case_context.compiled_problem.nl_provenance.raw_request != self.question
        ):
            raise ValueError("pdc_framing_case_question_mismatch")
        return self

    def decision_questions(self) -> tuple[FramingDecisionQuestion, ...]:
        """Return only explicit user-choice questions with distinct consequences."""
        return tuple(
            FramingDecisionQuestion(frame_id=frame.frame_id, unknown=unknown)
            for frame in self.frames
            for unknown in frame.unknowns
            if unknown.resolution_kind == "user_choice"
        )

    def common_basis(self) -> ProblemFramingCommonBasis:
        """Return shared typed facets, with hard unknowns removing only bound scope."""
        objectives = self._common_items("objectives", "objective_id")
        constraints = self._common_items("constraints", "constraint_id")
        population = self._common_items("target_population", "population_id")
        evidence = self._common_items("evidence_needs", "need_id")
        levers = self._common_items("candidate_lever_space", "lever_id", nested="candidate_levers")
        common_operator_kinds = set(self.frames[0].candidate_lever_space.allowed_operator_kinds)
        for frame in self.frames[1:]:
            common_operator_kinds.intersection_update(
                frame.candidate_lever_space.allowed_operator_kinds
            )
        common_operator_kinds.intersection_update(lever.operator_kind for lever in levers)
        lever_space = (
            CandidateLeverSpace(
                allowed_operator_kinds=sorted(common_operator_kinds),
                candidate_levers=list(levers),
            )
            if levers and common_operator_kinds
            else None
        )

        def common_scalar(attribute: str, scope_id: str) -> object | None:
            values = [getattr(frame, attribute) for frame in self.frames]
            if any(self._blocked_by_hard_unknown(frame, scope_id) for frame in self.frames):
                return None
            canonical = [
                canon.to_canonical_bytes(
                    value.model_dump(mode="json") if isinstance(value, BaseModel) else value
                )
                for value in values
            ]
            return values[0] if all(value == canonical[0] for value in canonical[1:]) else None

        domain = common_scalar("domain", "domain")
        jurisdiction_time = common_scalar("jurisdiction_time", "jurisdiction_time")
        outcome = common_scalar("outcome", "outcome")
        measurement_version = common_scalar("measurement_version", "measurement_version")
        blocked_unknown_ids = tuple(
            sorted(
                {
                    unknown.unknown_id
                    for frame in self.frames
                    for unknown in frame.unknowns
                    if unknown.hard
                }
            )
        )
        soft_unknown_ids = tuple(
            sorted(
                {
                    unknown.unknown_id
                    for frame in self.frames
                    for unknown in frame.unknowns
                    if not unknown.hard
                }
            )
        )
        core_complete = bool(
            domain
            and objectives
            and population
            and jurisdiction_time
            and outcome
            and measurement_version
            and lever_space
        )
        unresolved = bool(blocked_unknown_ids or soft_unknown_ids)
        status: Literal["candidate", "limited", "blocked"] = (
            "blocked"
            if not core_complete
            else "limited"
            if unresolved or len(self.frames) > 1
            else "candidate"
        )
        return ProblemFramingCommonBasis(
            status=status,
            domain=domain if isinstance(domain, str) else None,
            objectives=objectives,
            constraints=constraints,
            target_population=population,
            jurisdiction_time=(
                jurisdiction_time
                if isinstance(jurisdiction_time, JurisdictionTimeSemantics)
                else None
            ),
            outcome=outcome if isinstance(outcome, OutcomeOfInterest) else None,
            measurement_version=(
                measurement_version if isinstance(measurement_version, str) else None
            ),
            candidate_lever_space=lever_space,
            evidence_needs=evidence,
            blocked_unknown_ids=blocked_unknown_ids,
            soft_unknown_ids=soft_unknown_ids,
        )

    def _common_items(
        self, attribute: str, id_attribute: str, *, nested: str | None = None
    ) -> tuple[object, ...]:
        by_frame: list[dict[str, object]] = []
        for frame in self.frames:
            raw_items = getattr(frame, attribute)
            if nested is not None:
                raw_items = getattr(raw_items, nested)
            items = {
                getattr(item, id_attribute): item
                for item in raw_items
                if not self._blocked_by_hard_unknown(frame, getattr(item, id_attribute))
            }
            by_frame.append(items)
        common_ids = set(by_frame[0])
        for items in by_frame[1:]:
            common_ids.intersection_update(items)
        return tuple(
            by_frame[0][item_id]
            for item_id in sorted(common_ids)
            if all(
                canon.to_canonical_bytes(items[item_id].model_dump(mode="json"))
                == canon.to_canonical_bytes(by_frame[0][item_id].model_dump(mode="json"))
                for items in by_frame[1:]
            )
        )

    @staticmethod
    def _blocked_by_hard_unknown(frame: ProblemFramingDraft, scope_id: str) -> bool:
        return any(
            unknown.hard
            and (not unknown.affected_scope_ids or scope_id in unknown.affected_scope_ids)
            for unknown in frame.unknowns
        )


class ProblemFramingRevision(_Model):
    """Retain original words, candidate frames, author and the exact predecessor."""

    schema_version: Literal[
        "polisyos.problem_framing.revision.v1",
        "polisyos.problem_framing.revision.v2",
        "polisyos.problem_framing.revision.v3",
    ] = _REVISION_SCHEMA
    rule_version: Literal[
        "polisyos.problem_framing.explicit_scope.v1",
        "polisyos.problem_framing.explicit_scope.v2",
    ] = _RULE_VERSION
    tenant_id: _IDENTITY
    cell_id: _IDENTITY
    actor_subject: _IDENTITY
    created_at: AwareDatetime
    revision_number: int = Field(ge=1)
    change: Literal["initial", "same_scope", "changed_scope"]
    original_question: _QUESTION
    original_language: _LANGUAGE
    submission: ProblemFramingSubmission

    @model_validator(mode="after")
    def _validate_schema_evolution(self) -> Self:
        is_legacy = self.schema_version == _LEGACY_REVISION_SCHEMA
        population_outcomes_declared = any(
            frame.capacity_profile is not None
            and "population_outcomes" in frame.capacity_profile.model_fields_set
            for frame in self.submission.frames
        )
        if self.schema_version != _REVISION_SCHEMA and population_outcomes_declared:
            raise ValueError("pdc_framing_legacy_population_outcomes_forbidden")
        if is_legacy != (self.rule_version == _LEGACY_RULE_VERSION):
            raise ValueError("pdc_framing_revision_rule_schema_mismatch")
        if is_legacy:
            if self.submission.case_context is not None or "case_context" in (
                self.submission.model_fields_set
            ):
                raise ValueError("pdc_framing_legacy_case_context_forbidden")
            if len(self.submission.frames) < 2:
                raise ValueError("pdc_framing_legacy_single_frame_forbidden")
            for frame in self.submission.frames:
                if (
                    frame.capacity_profile is not None
                    and {"observed_inputs", "input_ports_ref"}
                    & frame.capacity_profile.model_fields_set
                ):
                    raise ValueError("pdc_framing_legacy_observations_forbidden")
                if frame.constraints or "constraints" in frame.model_fields_set:
                    raise ValueError("pdc_framing_legacy_constraints_forbidden")
                if not frame.evidence_needs or not frame.unknowns:
                    raise ValueError("pdc_framing_legacy_empty_requirement_forbidden")
                for unknown in frame.unknowns:
                    if unknown.model_fields_set.intersection(
                        {
                            "resolution_kind",
                            "hard",
                            "evidence_need_id",
                            "affected_scope_ids",
                            "allow_refusal",
                            "options",
                        }
                    ):
                        raise ValueError("pdc_framing_legacy_unknown_extension_forbidden")
        if self.submission.case_context is not None:
            case = self.submission.case_context
            if case.compiled_problem.nl_provenance.raw_request != self.submission.question:
                raise ValueError("pdc_framing_case_question_mismatch")
            answers = case.answers
            if case.schema_version in {
                "polisyos.problem_framing.case.v2",
                "polisyos.problem_framing.case.v3",
            } and (
                case.compiler_actor_subject != self.actor_subject
                or case.compiler_language != self.submission.language
                or (
                    not answers
                    and case.compiler_parent_revision_ref != self.submission.previous_revision_ref
                )
            ):
                raise ValueError("pdc_framing_compiler_turn_owner_mismatch")
            if any(answer.actor_subject != self.actor_subject for answer in answers):
                raise ValueError("pdc_framing_case_answer_actor_mismatch")
            if answers and self.submission.previous_revision_ref is None:
                raise ValueError("pdc_framing_case_answer_predecessor_missing")
            if (
                answers
                and answers[-1].answer.previous_revision_ref
                != self.submission.previous_revision_ref
            ):
                raise ValueError("pdc_framing_case_answer_predecessor_mismatch")
        return self


class ProblemFramingReadback(_Model):
    """Provide exact selection coordinates with the readable candidate revision."""

    revision_ref: ArtifactRef
    revision: ProblemFramingRevision
    frame_scope_refs: dict[_ID, _HASH]


def _source_refusal_constraint(
    answer: FramingAnswer, record: FramingAnswerRecord, revision_ref: ArtifactRef
) -> DesignConstraint:
    """Project a case-scoped refusal as a restrictive planning input, never permission."""
    if answer.evidence_need_id is None:
        raise DesignProblemAuthorityError("pdc_framing_source_refusal_need_unbound")
    return DesignConstraint(
        constraint_id=f"source_refusal_{answer.evidence_need_id}",
        description=(
            f"Do not order, collect, monitor, or request evidence need "
            f"'{answer.evidence_need_id}' under this "
            "case without separate authorization. This refusal supplies no observation; the "
            "need remains unresolved."
        ),
        hard=True,
        admissibility_basis="authenticated_user_refusal",
        source_refusal_binding=UserSourceRefusalBinding(
            answer_revision_ref=revision_ref,
            case_id=answer.case_id,
            frame_id=answer.frame_id,
            frame_scope_ref=answer.frame_scope_ref,
            unknown_id=answer.unknown_id,
            evidence_need_id=answer.evidence_need_id,
            actor_subject=record.actor_subject,
        ),
    )


class FramingAssumption(_Model):
    """An explicit temporary assumption tied to a known open question."""

    unknown_id: _ID
    text: _DESCRIPTION


class ProblemFramingSelectionRequest(_Model):
    """Select a known revision and exact candidate scope during ordinary NL launch."""

    revision_ref: ArtifactRef
    frame_id: _ID
    frame_scope_ref: _HASH
    assumptions: tuple[FramingAssumption, ...] = Field(default=(), max_length=20)


class _ProblemFramingSelection(_Model):
    """Record the authenticated local planning selection for one admitted run."""

    schema_version: Literal[
        "polisyos.problem_framing.selection.v1", "polisyos.problem_framing.selection.v2"
    ] = _SELECTION_SCHEMA
    rule_version: Literal[
        "polisyos.problem_framing.explicit_scope.v1",
        "polisyos.problem_framing.explicit_scope.v2",
    ] = _RULE_VERSION
    authority_purpose: Literal["conditional_n4_planning_only"] = "conditional_n4_planning_only"
    selection: ProblemFramingSelectionRequest
    tenant_id: _IDENTITY
    cell_id: _IDENTITY
    actor_subject: _IDENTITY
    job_id: _IDENTITY
    run_id: _IDENTITY


def problem_framing_selection_ref(problem: DesignProblem) -> ArtifactRef | None:
    """Return the framing selection locator carried by the ordinary problem owner."""
    if problem.nl_provenance.source_surface != FRAMING_SOURCE_SURFACE:
        return None
    binding = problem.nl_provenance.source_context.get(FRAMING_CONTEXT_KEY)
    if not isinstance(binding, dict) or "selection_ref" not in binding:
        raise DesignProblemAuthorityError("pdc_framing_selection_reference_missing")
    return ArtifactRef.model_validate(binding["selection_ref"])


class ProblemFramingRepository:
    """Read/write candidate PDC framing through the tenant-owned artifact store."""

    def __init__(self, store: ArtifactStore) -> None:
        self._store = store

    def submit(
        self,
        submission: ProblemFramingSubmission,
        *,
        tenant_id: str,
        cell_id: str,
        actor_subject: str,
    ) -> ProblemFramingReadback:
        """Reconcile the previous revision and persist the new candidate question."""
        previous_ref = submission.previous_revision_ref
        previous = (
            self.read(previous_ref, tenant_id=tenant_id, cell_id=cell_id)
            if previous_ref is not None
            else None
        )
        if previous is None:
            change = "initial"
            number = 1
            original_question = submission.question
            original_language = submission.language
        else:
            old = previous.revision
            if old.actor_subject != actor_subject:
                raise DesignProblemAuthorityError("pdc_framing_revision_actor_mismatch")
            if self._case_id(old.submission) != self._case_id(submission):
                raise DesignProblemAuthorityError("pdc_framing_case_lineage_mismatch")
            new_scopes = {frame.scope_ref() for frame in submission.frames}
            previous_current_scopes = {frame.scope_ref() for frame in old.submission.frames}
            change = "same_scope" if new_scopes == previous_current_scopes else "changed_scope"
            number = old.revision_number + 1
            original_question = old.original_question
            original_language = old.original_language
        revision = ProblemFramingRevision(
            tenant_id=tenant_id,
            cell_id=cell_id,
            actor_subject=actor_subject,
            created_at=datetime.now(UTC),
            revision_number=number,
            change=change,
            original_question=original_question,
            original_language=original_language,
            submission=submission,
        )
        ref = self._put(
            revision, FRAMING_REVISION_KIND, _REVISION_SCHEMA, previous_ref, "previous_revision"
        )
        return self.read(ref, tenant_id=tenant_id, cell_id=cell_id)

    def read(
        self, revision_ref: ArtifactRef, *, tenant_id: str, cell_id: str
    ) -> ProblemFramingReadback:
        """Replay an exact revision through its typed tenant and lineage boundary."""
        revision = self._read(
            revision_ref,
            ProblemFramingRevision,
            FRAMING_REVISION_KIND,
            _REVISION_SCHEMA,
            tenant_id,
            cell_id,
        )
        return ProblemFramingReadback(
            revision_ref=revision_ref,
            revision=revision,
            frame_scope_refs={
                frame.frame_id: (
                    frame.scope_ref_v1()
                    if revision.schema_version == _LEGACY_REVISION_SCHEMA
                    else frame.scope_ref()
                )
                for frame in revision.submission.frames
            },
        )

    @staticmethod
    def _case_id(submission: ProblemFramingSubmission) -> str | None:
        context = submission.case_context
        return context.case_id if context is not None else None

    def read_for_actor(
        self, revision_ref: ArtifactRef, *, tenant_id: str, cell_id: str, actor_subject: str
    ) -> ProblemFramingReadback:
        """Reopen a managed conversation for its author and verify its full predecessor chain.

        Shared, manually submitted framing drafts retain the tenant/cell read contract.
        A managed revision can be historical. Only the reservation owner selects a live head.
        """
        selected = self.read(revision_ref, tenant_id=tenant_id, cell_id=cell_id)
        revision = selected.revision
        if revision.submission.case_context is not None:
            if revision.actor_subject != actor_subject:
                raise artifacts.ArtifactOwnershipError("Framing conversation is unavailable.")
            self._verify_history(revision)
        return selected

    def _verify_history(self, revision: ProblemFramingRevision) -> None:
        actor_subject = revision.actor_subject
        tenant_id, cell_id = revision.tenant_id, revision.cell_id
        case_id = self._case_id(revision.submission)
        while (parent_ref := revision.submission.previous_revision_ref) is not None:
            parent = self.read(parent_ref, tenant_id=tenant_id, cell_id=cell_id).revision
            if (
                parent.actor_subject != actor_subject
                or self._case_id(parent.submission) != case_id
                or parent.revision_number + 1 != revision.revision_number
                or parent.original_question != revision.original_question
                or parent.original_language != revision.original_language
                or revision.change == "initial"
            ):
                raise DesignProblemAuthorityError("pdc_framing_case_lineage_mismatch")
            current_context = revision.submission.case_context
            parent_context = parent.submission.case_context
            if (
                current_context is not None
                and current_context.answers
                and (
                    parent_context is None
                    or current_context.answers[:-1] != parent_context.answers
                    or current_context.model_copy(update={"answers": ()})
                    != parent_context.model_copy(update={"answers": ()})
                    or revision.submission.frames != parent.submission.frames
                    or revision.submission.language != parent.submission.language
                )
            ):
                raise DesignProblemAuthorityError("pdc_framing_case_answer_history_mismatch")
            revision = parent
        if (
            revision.revision_number != 1
            or revision.change != "initial"
            or revision.original_question != revision.submission.question
            or revision.original_language != revision.submission.language
        ):
            raise DesignProblemAuthorityError("pdc_framing_case_lineage_mismatch")

    def validate_selection(
        self,
        selection: ProblemFramingSelectionRequest,
        *,
        question: str,
        tenant_id: str,
        cell_id: str,
        actor_subject: str,
    ) -> ProblemFramingRevision:
        """Validate a selection without persisting a receipt or allocating a run."""
        revision, _ = self._resolve_selection_draft(
            selection,
            tenant_id=tenant_id,
            cell_id=cell_id,
            actor_subject=actor_subject,
        )
        if revision.submission.question != question:
            raise DesignProblemAuthorityError(
                "pdc_framing_question_changed",
                "Open a revision for the changed question and make a new selection.",
            )
        return revision

    def resolve_for_n4(
        self,
        selection: ProblemFramingSelectionRequest,
        *,
        question: str,
        tenant_id: str,
        cell_id: str,
        actor_subject: str,
        job_id: str,
        run_id: str,
    ) -> DesignProblem:
        """Reopen the typed revision and emit the exact conditional N4 request."""
        receipt = _ProblemFramingSelection(
            selection=selection,
            tenant_id=tenant_id,
            cell_id=cell_id,
            actor_subject=actor_subject,
            job_id=job_id,
            run_id=run_id,
        )
        revision, _ = self._resolve_selection_draft(
            selection,
            tenant_id=tenant_id,
            cell_id=cell_id,
            actor_subject=actor_subject,
        )
        if revision.submission.question != question:
            raise DesignProblemAuthorityError(
                "pdc_framing_question_changed",
                "Open a revision for the changed question and make a new selection.",
            )
        receipt_ref = self._put(
            receipt, FRAMING_SELECTION_KIND, _SELECTION_SCHEMA, selection.revision_ref, "revision"
        )
        return self.read_selected_problem(
            receipt_ref, tenant_id=tenant_id, cell_id=cell_id, job_id=job_id, run_id=run_id
        )

    def read_selected_problem(
        self, selection_ref: ArtifactRef, *, tenant_id: str, cell_id: str, job_id: str, run_id: str
    ) -> DesignProblem:
        """Rebuild the selected N4 input from both persisted artifacts."""
        receipt = self._read(
            selection_ref,
            _ProblemFramingSelection,
            FRAMING_SELECTION_KIND,
            _SELECTION_SCHEMA,
            tenant_id,
            cell_id,
        )
        if (receipt.job_id, receipt.run_id) != (job_id, run_id):
            raise DesignProblemAuthorityError("pdc_framing_selection_run_scope_mismatch")
        revision, frame = self._resolve_draft(receipt)
        selection = receipt.selection
        constraints = list(frame.constraints)
        case_context = revision.submission.case_context
        source_refusal_records = (
            tuple(
                record
                for record in case_context.answers
                if record.answer.action == "refuse_source"
                and record.answer.frame_id == frame.frame_id
                and record.answer.frame_scope_ref == selection.frame_scope_ref
            )
            if case_context is not None
            else ()
        )
        if source_refusal_records:
            present_constraint_ids = {constraint.constraint_id for constraint in constraints}
            for record in source_refusal_records:
                answer = record.answer
                need = next(
                    (
                        item
                        for item in frame.evidence_needs
                        if item.need_id == answer.evidence_need_id
                    ),
                    None,
                )
                if need is None or need.status != "required" or need.artifact_ref is not None:
                    raise DesignProblemAuthorityError("pdc_framing_source_refusal_need_not_open")
                constraint = _source_refusal_constraint(answer, record, selection.revision_ref)
                if constraint.constraint_id not in present_constraint_ids:
                    constraints.append(constraint)
                    present_constraint_ids.add(constraint.constraint_id)
        return DesignProblem(
            schema_version=DESIGN_PROBLEM_CURRENT_SCHEMA_VERSION,
            design_problem_id=frame.frame_id,
            problem_statement=frame.problem_statement,
            domain=frame.domain,
            nl_provenance=NLProvenance(
                raw_request=revision.submission.question,
                source_surface=FRAMING_SOURCE_SURFACE,
                source_context={
                    "tenant_id": tenant_id,
                    "cell_id": cell_id,
                    "job_id": job_id,
                    "run_id": run_id,
                    FRAMING_CONTEXT_KEY: {
                        "authority_purpose": receipt.authority_purpose,
                        "rule_version": revision.rule_version,
                        "selection_ref": selection_ref.model_dump(mode="json"),
                        "revision_ref": selection.revision_ref.model_dump(mode="json"),
                        "revision_number": revision.revision_number,
                        **(
                            {"revision_actor_subject": revision.actor_subject}
                            if source_refusal_records
                            else {}
                        ),
                        "frame_scope_ref": selection.frame_scope_ref,
                        "original_question": revision.original_question,
                        "original_language": revision.original_language,
                        "language": revision.submission.language,
                        "source_excerpt": frame.source_excerpt,
                        "measurement_version": frame.measurement_version,
                        "constraints": [
                            constraint.model_dump(mode="json") for constraint in frame.constraints
                        ],
                        "target_population": [
                            population.model_dump(mode="json")
                            for population in frame.target_population
                        ],
                        "unknowns": [unknown.model_dump(mode="json") for unknown in frame.unknowns],
                        "assumptions": [
                            assumption.model_dump(mode="json")
                            for assumption in selection.assumptions
                        ],
                        "evidence_leads": [
                            lead.model_dump(mode="json") for lead in frame.evidence_leads
                        ],
                        "case_context": (
                            revision.submission.case_context.model_dump(mode="json")
                            if revision.submission.case_context is not None
                            else None
                        ),
                    },
                },
            ),
            authority_profile=AuthorityProfile(
                requester_authority="authenticated_candidate_frame_author",
                requested_authority_level="research",
                mandate="conditional local planning",
            ),
            jurisdiction_time=frame.jurisdiction_time,
            objectives=list(frame.objectives),
            constraints=constraints,
            stakeholders=[
                DesignStakeholder(stakeholder_id=p.population_id, name=p.name)
                for p in frame.target_population
            ],
            outcome_of_interest=frame.outcome,
            candidate_lever_space=frame.candidate_lever_space,
            # Carry only the reviewed composition proposal. Arbitrary runtime
            # hints from an earlier compiler call do not bind this selection.
            runtime_hints=(
                {
                    PROGRAM_COMPOSITION_HINT: case_context.compiled_problem.runtime_hints[
                        PROGRAM_COMPOSITION_HINT
                    ]
                }
                if case_context is not None
                and PROGRAM_COMPOSITION_HINT in case_context.compiled_problem.runtime_hints
                else {}
            ),
            evidence_acquisition_needs=EvidenceAcquisitionNeeds(needs=list(frame.evidence_needs)),
        )

    def _resolve_draft(
        self, receipt: _ProblemFramingSelection
    ) -> tuple[ProblemFramingRevision, ProblemFramingDraft]:
        return self._resolve_selection_draft(
            receipt.selection,
            tenant_id=receipt.tenant_id,
            cell_id=receipt.cell_id,
            actor_subject=receipt.actor_subject,
        )

    def _resolve_selection_draft(
        self,
        selection: ProblemFramingSelectionRequest,
        *,
        tenant_id: str,
        cell_id: str,
        actor_subject: str,
    ) -> tuple[ProblemFramingRevision, ProblemFramingDraft]:
        selected = self.read(selection.revision_ref, tenant_id=tenant_id, cell_id=cell_id)
        revision = selected.revision
        if revision.actor_subject != actor_subject:
            raise DesignProblemAuthorityError("pdc_framing_selection_actor_mismatch")
        if selected.frame_scope_refs.get(selection.frame_id) != selection.frame_scope_ref:
            raise DesignProblemAuthorityError(
                "pdc_framing_scope_changed",
                "Review the goals, population and jurisdiction in this revision before selection.",
            )
        frame = next(
            frame for frame in revision.submission.frames if frame.frame_id == selection.frame_id
        )
        unknown_ids = {unknown.unknown_id for unknown in frame.unknowns}
        assumption_ids = [assumption.unknown_id for assumption in selection.assumptions]
        if len(assumption_ids) != len(set(assumption_ids)) or set(assumption_ids) - unknown_ids:
            raise DesignProblemAuthorityError(
                "pdc_framing_assumption_unbound", "Tie each assumption to a distinct open question."
            )
        answers_by_unknown: dict[tuple[str, str, str], FramingAnswer] = {}
        if revision.submission.case_context is not None:
            answers_by_unknown = self._validate_case_context_selection(
                revision,
                frame,
                selection,
                tenant_id=tenant_id,
                cell_id=cell_id,
            )
            self._verify_history(revision)
        if revision.schema_version != _LEGACY_REVISION_SCHEMA:
            for unknown in frame.unknowns:
                if not unknown.hard:
                    continue
                answer = answers_by_unknown.get(
                    (frame.frame_id, selection.frame_scope_ref, unknown.unknown_id)
                )
                if answer is None:
                    raise DesignProblemAuthorityError("pdc_framing_hard_unknown_unanswered")
                if answer.action != "select":
                    raise DesignProblemAuthorityError("pdc_framing_hard_unknown_declined")
                if answer.option_id not in {option.option_id for option in unknown.options}:
                    raise DesignProblemAuthorityError("pdc_framing_hard_unknown_option_unbound")
        return revision, frame

    def _validate_case_context_selection(
        self,
        revision: ProblemFramingRevision,
        frame: ProblemFramingDraft,
        selection: ProblemFramingSelectionRequest,
        *,
        tenant_id: str,
        cell_id: str,
    ) -> dict[tuple[str, str, str], FramingAnswer]:
        case_context = revision.submission.case_context
        if case_context is None:
            return {}

        compiled = case_context.compiled_problem
        if PROGRAM_COMPOSITION_HINT in compiled.runtime_hints:
            if frame.candidate_lever_space != compiled.candidate_lever_space:
                raise DesignProblemAuthorityError("pdc_framing_program_lever_scope_changed")
            try:
                candidate_program_review(compiled)
            except ValueError as exc:
                raise DesignProblemAuthorityError(
                    "pdc_framing_program_composition_invalid"
                ) from exc

        answers_by_unknown: dict[tuple[str, str, str], FramingAnswer] = {}
        for record in case_context.answers:
            answer = record.answer
            if record.actor_subject != revision.actor_subject:
                raise DesignProblemAuthorityError("pdc_framing_case_answer_actor_mismatch")
            previous = self.read(
                answer.previous_revision_ref,
                tenant_id=tenant_id,
                cell_id=cell_id,
            )
            if previous.revision.submission.question != revision.submission.question:
                raise DesignProblemAuthorityError("pdc_framing_case_answer_question_changed")
            previous_context = previous.revision.submission.case_context
            if previous_context is None or previous_context.case_id != case_context.case_id:
                raise DesignProblemAuthorityError("pdc_framing_case_answer_case_mismatch")
            previous_scope = previous.frame_scope_refs.get(answer.frame_id)
            if previous_scope != answer.frame_scope_ref:
                raise DesignProblemAuthorityError("pdc_framing_case_answer_scope_changed")
            previous_frame = next(
                (
                    item
                    for item in previous.revision.submission.frames
                    if item.frame_id == answer.frame_id
                ),
                None,
            )
            if previous_frame is None:
                raise DesignProblemAuthorityError("pdc_framing_case_answer_frame_unbound")

            previous_unknown = next(
                (
                    unknown
                    for unknown in previous_frame.unknowns
                    if unknown.unknown_id == answer.unknown_id
                ),
                None,
            )
            if answer.action == "refuse_source":
                previous_need = next(
                    (
                        need
                        for need in previous_frame.evidence_needs
                        if need.need_id == answer.evidence_need_id
                    ),
                    None,
                )
                if (
                    previous_unknown is None
                    or previous_unknown.resolution_kind != "external_fact"
                    or previous_unknown.evidence_need_id != answer.evidence_need_id
                    or previous_need is None
                    or previous_need.status != "required"
                    or previous_need.artifact_ref is not None
                ):
                    raise DesignProblemAuthorityError("pdc_framing_case_answer_source_need_unbound")
            elif answer.unknown_id == "percent_interpretation":
                target_ids = {target.option_id for target in case_context.targets}
                if answer.action == "select" and answer.option_id not in target_ids:
                    raise DesignProblemAuthorityError("pdc_framing_case_target_option_unbound")
            else:
                if previous_unknown is None or previous_unknown.resolution_kind != "user_choice":
                    raise DesignProblemAuthorityError("pdc_framing_case_answer_unknown_unbound")
                if answer.action == "select" and answer.option_id not in {
                    option.option_id for option in previous_unknown.options
                }:
                    raise DesignProblemAuthorityError("pdc_framing_case_answer_option_unbound")
                if answer.action == "decline" and not previous_unknown.allow_refusal:
                    raise DesignProblemAuthorityError("pdc_framing_case_answer_refusal_unbound")
            answers_by_unknown[(answer.frame_id, answer.frame_scope_ref, answer.unknown_id)] = (
                answer
            )

        # Both numeric frames describe one mutually exclusive choice. Even
        # within an unchanged scope only the last answer may authorize it.
        latest_percent_answer = next(
            (
                row.answer
                for row in reversed(case_context.answers)
                if row.answer.unknown_id == "percent_interpretation"
            ),
            None,
        )
        target_ids = {target.option_id for target in case_context.targets}
        percent_unknown = next(
            (
                unknown
                for unknown in frame.unknowns
                if unknown.unknown_id == "percent_interpretation"
            ),
            None,
        )
        if (
            percent_unknown is not None
            and {option.option_id for option in percent_unknown.options} != target_ids
        ):
            raise DesignProblemAuthorityError("pdc_framing_case_target_options_mismatch")
        if len(case_context.targets) > 1:
            if latest_percent_answer is None:
                raise DesignProblemAuthorityError("pdc_framing_case_target_answer_required")
            if (
                latest_percent_answer.frame_id != selection.frame_id
                or latest_percent_answer.frame_scope_ref != selection.frame_scope_ref
                or latest_percent_answer.action != "select"
                or latest_percent_answer.option_id != selection.frame_id
            ):
                raise DesignProblemAuthorityError("pdc_framing_case_target_selection_mismatch")

        return answers_by_unknown

    def _put(
        self,
        record: ProblemFramingRevision | _ProblemFramingSelection,
        kind: str,
        schema: str,
        parent_ref: ArtifactRef | None,
        parent_role: str,
    ) -> ArtifactRef:
        tenant = artifacts.ArtifactTenantContextInfo(
            tenant_id=record.tenant_id, cell_id=record.cell_id
        )
        payload = record.model_dump(mode="json")
        if isinstance(record, ProblemFramingRevision) and record.schema_version == (
            _LEGACY_REVISION_SCHEMA
        ):
            submission_payload = payload["submission"]
            submission_payload.pop("case_context", None)
            for frame_payload in submission_payload["frames"]:
                frame_payload.pop("constraints", None)
                for unknown_payload in frame_payload["unknowns"]:
                    for name in (
                        "resolution_kind",
                        "hard",
                        "evidence_need_id",
                        "affected_scope_ids",
                        "allow_refusal",
                        "options",
                    ):
                        unknown_payload.pop(name, None)
        parents = (
            [artifacts.input_ref_from_artifact_ref(parent_ref, role=parent_role)]
            if parent_ref is not None
            else []
        )
        with tenant_scope(None, tenant_id=record.tenant_id, cell_id=record.cell_id):
            return self._store.put_json(
                payload,
                artifacts.ArtifactWriteOptions(
                    kind=kind,
                    media_type="application/json",
                    schema=artifacts.SchemaInfo(name=schema, version="1"),
                    producer=_PRODUCER,
                    inputs=parents,
                    tenant_context=tenant,
                ),
                canon_spec=_CANON,
                return_selected_profile=True,
            )

    def _read[RecordT: (ProblemFramingRevision, _ProblemFramingSelection)](
        self,
        ref: ArtifactRef,
        model: type[RecordT],
        kind: str,
        schema: str,
        tenant_id: str,
        cell_id: str,
    ) -> RecordT:
        if (
            ref.kind != kind
            or ref.media_type != "application/json"
            or not ref.manifest_profile_sha256
        ):
            raise DesignProblemAuthorityError("pdc_framing_exact_revision_required")
        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
            manifest, _ = artifacts.read_core_manifest_profile(self._store, ref)
            if (
                manifest.artifact_schema.name not in self._accepted_schema_names(kind, schema)
                or manifest.artifact_schema.version != "1"
                or manifest.producer != _PRODUCER
                or manifest.tenant_context
                != artifacts.ArtifactTenantContextInfo(tenant_id=tenant_id, cell_id=cell_id)
                or manifest.canon != artifacts.CanonInfo.from_spec(_CANON)
            ):
                raise DesignProblemAuthorityError("pdc_framing_owner_profile_mismatch")
            record = model.model_validate(artifacts.load_core_json_artifact(self._store, ref))
            if record.schema_version != manifest.artifact_schema.name:
                raise DesignProblemAuthorityError("pdc_framing_schema_manifest_mismatch")
        if (record.tenant_id, record.cell_id) != (tenant_id, cell_id):
            raise DesignProblemAuthorityError("pdc_framing_tenant_scope_mismatch")
        if isinstance(record, ProblemFramingRevision):
            predecessor = record.submission.previous_revision_ref
            role = "previous_revision"
        else:
            predecessor = record.selection.revision_ref
            role = "revision"
        expected = (
            [artifacts.input_ref_from_artifact_ref(predecessor, role=role)]
            if predecessor is not None
            else []
        )
        if list(manifest.inputs or ()) != expected:
            raise DesignProblemAuthorityError("pdc_framing_lineage_mismatch")
        return record

    @staticmethod
    def _accepted_schema_names(kind: str, current_schema: str) -> frozenset[str]:
        if kind == FRAMING_REVISION_KIND:
            return frozenset({_LEGACY_REVISION_SCHEMA, _PREVIOUS_REVISION_SCHEMA, current_schema})
        if kind == FRAMING_SELECTION_KIND:
            return frozenset({_LEGACY_SELECTION_SCHEMA, current_schema})
        return frozenset({current_schema})
