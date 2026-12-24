"""Canonical design-problem bridge over existing PolicyOS problem surfaces."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from polisyos.core.artifacts import ArtifactRef
from polisyos.data_requirement import DataRequirementTimeRole
from polisyos.ir import SLOT_ID_PATTERN
from polisyos.ir.kernel.time_semantics import TimeSemantics

DESIGN_PROBLEM_SCHEMA_VERSION = "policyos.runtime.design_problem.v1"
DESIGN_PROBLEM_V1_SCHEMA_VERSION = DESIGN_PROBLEM_SCHEMA_VERSION
DESIGN_PROBLEM_V2_SCHEMA_VERSION = "policyos.runtime.design_problem.v2"
DESIGN_PROBLEM_V3_SCHEMA_VERSION = "policyos.runtime.design_problem.v3"
DESIGN_PROBLEM_CURRENT_SCHEMA_VERSION = DESIGN_PROBLEM_V3_SCHEMA_VERSION
DESIGN_PROBLEM_PROJECTION_SCHEMA_VERSION = "policyos.runtime.design_problem.projection.v1"
_DESIGN_PROBLEM_PROJECTION_KEY = "design_problem_projection"
_DESIGN_PROBLEM_PROJECTION_NOTE_PREFIX = "design_problem_projection:"
NL_COMPILER_CANDIDATE_ACQUISITION_FIELD = "candidate_acquisition_intent"
DESIGN_PROBLEM_CANDIDATE_ACQUISITION_RUNTIME_KEY = "candidate_acquisition_intent_v1"
_PROJECTION_LOSSY_FIELDS: dict[str, tuple[str, ...]] = {
    "policy_intent_envelope": (),
    "scientist_problem_frame": (),
    "ir_problem_frame": (),
    "model_spec": (),
    "policy_request_frame": (),
}
_LEGACY_TARGET_SLOT_PATTERN = r"^[a-z][a-z0-9_]*$"
_CANDIDATE_TEXT_CONTINUATION = r"\w./:%-"
_CANDIDATE_NATURAL_ENUM_FIELDS = frozenset(
    {"population", "time_role", "granularity", "period_basis", "entity_scope"}
)
_CANDIDATE_MAGNITUDE = re.compile(r"(?<![\w./:%-])[+-]?\d+(?:[.,]\d+)*(?:[eE][+-]?\d+)?")
_INTENT_SENTENCE_BOUNDARY = re.compile(r"(?<![\dpп])\.(?![\dpп])|[!?;\r\n]+", re.IGNORECASE)
_BASELINE_PERCENT_RE = re.compile(
    r"(?:\bfrom\s+(?:a\s+)?|"
    r"\b(?:baseline|base)\s*(?:(?:is|of|at)\s+)?|"
    r"\bcurrent(?:\s+level)?\s+(?:is|at)\s+|"
    r"баз\w*\s+уровн\w*\s*(?:(?:составляет|равен|становит|дорівнює)\s+)?|"
    r"исходн\w*\s+уровн\w*\s*(?:(?:составляет|равен)\s+)?|"
    r"вихідн\w*\s+рівн\w*\s*(?:(?:становить|дорівнює)\s+)?|"
    r"\bбаза\s*(?:(?:составляет|равна|становить)\s+)?"
    r")(?P<value>\d+(?:[.,]\d+)?)\s*%(?:\s+baseline)?",
    re.IGNORECASE,
)
_PERCENT_CHANGE_RE = re.compile(
    r"(?P<direction>\b(?:increase|raise|rise|grow|improve|boost|decrease|reduce|lower|fall|drop|decline|"
    r"увелич\w*|повыс\w*|поднять|сниз\w*|уменьш\w*|сократ\w*|"
    r"збільш\w*|підвищ\w*|зменш\w*|скорот\w*)\b)"
    r"(?:\s+(?:the|its|outcome|level|rate|indicator|результат|показатель|показник)\b){0,4}"
    r"\s*(?:by|of|на)\s+(?P<value>\d+(?:[.,]\d+)?)\s*"
    r"(?P<unit>percentage\s+points?|percent(?:age)?|pp|p\.\s*p\.|п\.\s*п\.|"
    r"процентн\w*\s+пункт\w*|процент\w*|відсотков\w*\s+пункт\w*|%)",
    re.IGNORECASE,
)
_PERCENT_MENTION_RE = re.compile(
    r"\d+(?:[.,]\d+)?\s*(?:percentage\s+points?|percent(?:age)?(?:\s+points?)?|"
    r"pp|p\.\s*p\.|п\.\s*п\.|процентн\w*\s+пункт\w*|"
    r"процент\w*|відсотков\w*\s+пункт\w*|%)",
    re.IGNORECASE,
)
_RELATIVE_GOAL_RE = re.compile(
    r"\b(?:relative(?:ly)?|proportionally)\b|относительн\w*|відносн\w*",
    re.IGNORECASE,
)


def _candidate_phrase_pattern(value: str, *, after_magnitude: bool = False) -> re.Pattern[str]:
    """Build a case-insensitive phrase matcher with identifier-aware boundaries."""

    normalized = " ".join(value.strip().split())
    escaped = re.escape(normalized).replace(r"\ ", r"\s+")
    left_boundary = "" if after_magnitude else rf"(?<![{_CANDIDATE_TEXT_CONTINUATION}])"
    return re.compile(
        left_boundary + escaped + r"(?![\w/:%-]|\.\w)",
        flags=re.IGNORECASE,
    )


def _candidate_phrase_is_present(value: str, text: str) -> bool:
    """Match an exact phrase while preserving metric and unit punctuation."""

    return _candidate_phrase_pattern(value).search(text) is not None


def _candidate_coordinate_is_present(value: str, text: str, *, field_name: str) -> bool:
    """Match a declared coordinate and its supported textual representation."""

    variants = {value}
    if field_name in _CANDIDATE_NATURAL_ENUM_FIELDS and "_" in value:
        variants.add(value.replace("_", " "))
    if any(_candidate_phrase_is_present(variant, text) for variant in variants):
        return True
    if field_name == "measurement_unit":
        unit = _candidate_phrase_pattern(value, after_magnitude=True)
        return any(
            unit.match(text, magnitude.end()) for magnitude in _CANDIDATE_MAGNITUDE.finditer(text)
        )
    if field_name in {"time_start", "time_end"} and re.fullmatch(r"\d{4}", value):
        # A four-digit year is a complete temporal coordinate when it is the
        # year component of one ISO date, but not a digit substring or fiscal
        # year suffix of another identifier.
        year_date = re.compile(
            rf"(?<![\w-]){re.escape(value)}"
            rf"(?:-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01]))?"
            r"(?![\w-])"
        )
        return year_date.search(text) is not None
    return False


def _country_codes_in_candidate_text(text: str) -> frozenset[str]:
    """Resolve country mentions through the existing country-code owner."""

    from polisyos.data_forge.read_api.catalog import normalize_country_code

    tokens = tuple(re.finditer(r"[^\W_]+(?:[\u2019'][^\W_]+)*", text, flags=re.UNICODE))
    found: set[str] = set()
    # The current country-code owner includes names up to four tokens long.
    # Scan bounded contiguous spans so surrounding prose such as "in Ukraine"
    # remains harmless without treating arbitrary long request text as a code.
    for start in range(len(tokens)):
        for stop in range(start + 1, min(start + 4, len(tokens)) + 1):
            phrase = text[tokens[start].start() : tokens[stop - 1].end()]
            country_code = normalize_country_code(phrase)
            if country_code:
                found.add(country_code)
    return frozenset(found)


@dataclass(frozen=True, slots=True)
class _RequestTextSpanV1:
    """Opaque codepoint locator bound to one exact request string."""

    source_sha256: str
    span_sha256: str
    offset_start: int
    offset_end: int

    def binds_to(self, source_text: str) -> bool:
        """Check both full source identity and selected span bytes."""

        if not isinstance(source_text, str) or self.offset_end > len(source_text):
            return False
        if f"sha256:{hashlib.sha256(source_text.encode('utf-8')).hexdigest()}" != (
            self.source_sha256
        ):
            return False
        excerpt = source_text[self.offset_start : self.offset_end]
        return bool(
            excerpt
        ) and f"sha256:{hashlib.sha256(excerpt.encode('utf-8')).hexdigest()}" == (self.span_sha256)


@dataclass(frozen=True, slots=True)
class _CandidateNumericIntentValue:
    """One explicitly supplied baseline or requested change, still candidate-only."""

    role: Literal["observed_baseline", "requested_change"]
    value: Decimal
    unit: Literal["percent", "percentage_points"]
    source_span: _RequestTextSpanV1


@dataclass(frozen=True, slots=True)
class _CandidateGoalTarget:
    """One arithmetic reading of a user change, with no selected authority."""

    interpretation: Literal["relative_percent_change", "percentage_point_change"]
    value: Decimal
    unit: Literal["percent"]
    source_spans: tuple[_RequestTextSpanV1, _RequestTextSpanV1]


@dataclass(frozen=True, slots=True)
class _CandidateBaselineGoalIntent:
    """Source-bound baseline/change candidate with unselected goal interpretations."""

    baseline: _CandidateNumericIntentValue
    requested_change: _CandidateNumericIntentValue
    direction: Literal["increase", "decrease"]
    target_candidates: tuple[_CandidateGoalTarget, ...]
    selected_target: None = None
    status: Literal["candidate_unselected"] = "candidate_unselected"


def _intent_source_span(source_text: str, start: int, end: int) -> _RequestTextSpanV1:
    """Bind a local parsed number expression to the exact request text."""

    excerpt = source_text[start:end]
    return _RequestTextSpanV1(
        source_sha256=f"sha256:{hashlib.sha256(source_text.encode('utf-8')).hexdigest()}",
        span_sha256=f"sha256:{hashlib.sha256(excerpt.encode('utf-8')).hexdigest()}",
        offset_start=start,
        offset_end=end,
    )


def _candidate_change_sign(direction: str) -> int | None:
    """Resolve a narrow allowlist of direction verbs, without using an LLM."""

    normalized = direction.casefold()
    if normalized in {"increase", "raise", "rise", "grow", "improve", "boost"}:
        return 1
    if normalized in {"decrease", "reduce", "lower", "fall", "drop", "decline"}:
        return -1
    if normalized.startswith(("увелич", "повыс", "поднять", "збільш", "підвищ")):
        return 1
    if normalized.startswith(("сниз", "уменьш", "сократ", "зменш", "скорот")):
        return -1
    return None


def _derive_candidate_baseline_goal_intent(
    raw_request: str,
) -> _CandidateBaselineGoalIntent | None:
    """Keep a numeric baseline separate from a goal and enumerate only supported readings.

    The local recognizer handles one explicit percentage baseline and one directed
    percentage change in the same sentence. Ambiguous ``+10%`` yields relative and
    percentage-point candidates with no selected target. Unsupported or competing
    values remain unparsed for the caller to preserve as a typed limitation.
    """

    if not isinstance(raw_request, str) or not raw_request.strip():
        return None
    baseline_matches = tuple(_BASELINE_PERCENT_RE.finditer(raw_request))
    if len(baseline_matches) != 1:
        return None
    baseline_match = baseline_matches[0]
    sentence_start = max(
        (
            match.end()
            for match in _INTENT_SENTENCE_BOUNDARY.finditer(raw_request, 0, baseline_match.start())
        ),
        default=0,
    )
    sentence_end_match = _INTENT_SENTENCE_BOUNDARY.search(raw_request, baseline_match.end())
    sentence_end = (
        sentence_end_match.start() if sentence_end_match is not None else len(raw_request)
    )
    change_matches = tuple(_PERCENT_CHANGE_RE.finditer(raw_request, sentence_start, sentence_end))
    if len(change_matches) != 1:
        return None
    sentence = raw_request[sentence_start:sentence_end]
    if len(tuple(_PERCENT_MENTION_RE.finditer(sentence))) != 2:
        return None
    change_match = change_matches[0]
    sign = _candidate_change_sign(change_match.group("direction"))
    if sign is None:
        return None
    try:
        baseline_value = Decimal(baseline_match.group("value").replace(",", "."))
        change_value = Decimal(change_match.group("value").replace(",", "."))
    except InvalidOperation:
        return None
    if not baseline_value.is_finite() or not change_value.is_finite():
        return None

    unit_text = change_match.group("unit").casefold()
    point_unit = bool(
        "point" in unit_text
        or "пункт" in unit_text
        or "".join(unit_text.split()) in {"pp", "p.p.", "п.п."}
    )
    explicit_relative = _RELATIVE_GOAL_RE.search(sentence) is not None
    if point_unit and explicit_relative:
        return None
    interpretations = (
        ("percentage_point_change",)
        if point_unit
        else ("relative_percent_change",)
        if explicit_relative
        else ("relative_percent_change", "percentage_point_change")
    )
    baseline_span = _intent_source_span(raw_request, baseline_match.start(), baseline_match.end())
    change_span = _intent_source_span(raw_request, change_match.start(), change_match.end())
    if not baseline_span.binds_to(raw_request) or not change_span.binds_to(raw_request):
        return None

    baseline = _CandidateNumericIntentValue(
        role="observed_baseline",
        value=baseline_value,
        unit="percent",
        source_span=baseline_span,
    )
    requested_change = _CandidateNumericIntentValue(
        role="requested_change",
        value=change_value,
        unit="percentage_points" if point_unit else "percent",
        source_span=change_span,
    )
    relative_target = (
        baseline_value * (Decimal("1") + sign * change_value / Decimal("100"))
    ).normalize()
    point_target = (baseline_value + sign * change_value).normalize()
    candidate_by_kind = {
        "relative_percent_change": relative_target,
        "percentage_point_change": point_target,
    }
    return _CandidateBaselineGoalIntent(
        baseline=baseline,
        requested_change=requested_change,
        direction="increase" if sign > 0 else "decrease",
        target_candidates=tuple(
            _CandidateGoalTarget(
                interpretation=kind,
                value=candidate_by_kind[kind],
                unit="percent",
                source_spans=(baseline_span, change_span),
            )
            for kind in interpretations
        ),
    )


def _add_versioned_target_slot_json_schema(schema: dict[str, Any]) -> None:
    """Keep the exported schema aligned with versioned slot/outcome rules.

    Generic ``DesignProblem`` construction retains its historical v1 default.
    Explicit v2 and v3 payloads accept qualified lever slots; only v3 accepts
    qualified outcome variable identifiers. Unknown versions keep the legacy
    unqualified grammar.
    """

    schema.setdefault("allOf", []).append(
        {
            "if": {
                "not": {
                    "required": ["schema_version"],
                    "properties": {
                        "schema_version": {
                            "enum": [
                                DESIGN_PROBLEM_V2_SCHEMA_VERSION,
                                DESIGN_PROBLEM_V3_SCHEMA_VERSION,
                            ]
                        }
                    },
                },
            },
            "then": {
                "properties": {
                    "candidate_lever_space": {
                        "properties": {
                            "candidate_levers": {
                                "items": {
                                    "properties": {
                                        "target_slot": {"pattern": _LEGACY_TARGET_SLOT_PATTERN}
                                    }
                                }
                            }
                        }
                    }
                }
            },
        }
    )
    schema.setdefault("allOf", []).append(
        {
            "if": {
                "not": {
                    "required": ["schema_version"],
                    "properties": {"schema_version": {"const": DESIGN_PROBLEM_V3_SCHEMA_VERSION}},
                },
            },
            "then": {
                "properties": {
                    "outcome_of_interest": {
                        "properties": {"target_variable": {"pattern": _LEGACY_TARGET_SLOT_PATTERN}}
                    }
                }
            },
        }
    )


class DesignProblemAuthorityError(ValueError):
    """Fail-closed DesignProblem authority or admissibility violation."""

    def __init__(self, code: str, message: str | None = None) -> None:
        self.code = code
        super().__init__(f"{code}: {message or code}")


class _StrictModel(BaseModel):
    """Base strict model for DesignProblem subcontracts."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class NLProvenance(_StrictModel):
    """Record raw natural-language request provenance.

    Attributes:
        raw_request: Original user request text before producer interpretation.
        source_surface: Runtime or API surface that captured the request.
        source_context: Structured context supplied at capture time.
    """

    raw_request: str = Field(..., min_length=1)
    source_surface: str = Field(..., min_length=1)
    source_context: dict[str, Any] = Field(default_factory=dict)


class AuthorityProfile(_StrictModel):
    """Record requester authority and mandate context for the problem."""

    requester_authority: str = Field(..., min_length=1)
    requested_authority_level: Literal["research", "governed", "production"]
    mandate: str = Field(..., min_length=1)
    authority_refs: list[str] = Field(default_factory=list)


class JurisdictionTimeSemantics(_StrictModel):
    """Bind jurisdiction and time-role semantics for the design problem."""

    model_config = ConfigDict(
        extra="forbid", frozen=True, json_schema_mode_override="serialization"
    )

    region: str = Field(..., min_length=1)
    valid_time: str = Field(..., min_length=1)
    as_of: str = Field(..., min_length=1)
    policy_time: str = Field(..., min_length=1)
    data_time: str = Field(..., min_length=1)
    time_semantics: TimeSemantics | None = None

    @field_validator("time_semantics", mode="before")
    @classmethod
    def _validate_time_semantics(cls, value: object) -> TimeSemantics | None:
        """Validate through the existing IR ModelSpec time-semantics owner."""

        if value is None or isinstance(value, TimeSemantics):
            return value
        return TimeSemantics.model_validate(value)


class DesignObjective(_StrictModel):
    """Represent one objective reused by generator and IR projections."""

    objective_id: str = Field(..., pattern=r"^[a-z][a-z0-9_]*$")
    description: str = Field(..., min_length=1)
    metric_id: str = Field(..., pattern=r"^[a-z][a-z0-9_]*$")
    direction: Literal["maximize", "minimize", "maintain_range"] = "maximize"


class UserSourceRefusalBinding(_StrictModel):
    """Bind a restrictive candidate constraint to one persisted case answer."""

    answer_revision_ref: ArtifactRef
    case_id: str = Field(..., pattern=r"^[a-zA-Z0-9_-]{1,100}$")
    frame_id: str = Field(..., pattern=r"^[a-z][a-z0-9_]{0,127}$")
    frame_scope_ref: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$")
    unknown_id: str = Field(..., pattern=r"^[a-z][a-z0-9_]{0,127}$")
    evidence_need_id: str = Field(..., pattern=r"^[a-z][a-z0-9_]{0,127}$")
    actor_subject: str = Field(..., min_length=1, max_length=256)


class DesignConstraint(_StrictModel):
    """Represent a constraint with explicit admissibility provenance."""

    constraint_id: str = Field(..., pattern=r"^[a-z][a-z0-9_]*$")
    description: str = Field(..., min_length=1)
    hard: bool = True
    admissibility_basis: str = Field(..., min_length=1)
    source_text: str | None = None
    evidence_ref: str | None = None
    source_refusal_binding: UserSourceRefusalBinding | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _bind_source_refusal_basis(self) -> DesignConstraint:
        """Require the typed source record exactly when this basis is claimed."""
        if self.admissibility_basis == "authenticated_user_refusal":
            if (
                self.source_refusal_binding is None
                or self.source_text is not None
                or self.evidence_ref is not None
            ):
                raise ValueError("design_constraint_source_refusal_binding_required")
        elif self.source_refusal_binding is not None:
            raise ValueError("design_constraint_unexpected_source_refusal_binding")
        return self


class DesignStakeholder(_StrictModel):
    """Represent an affected stakeholder shared across projections."""

    stakeholder_id: str = Field(..., pattern=r"^[a-z][a-z0-9_]*$")
    name: str = Field(..., min_length=1)
    role: str | None = None


class OutcomeOfInterest(_StrictModel):
    """Represent the target variable the value gate will estimate."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    target_variable: str = Field(..., pattern=r"^[a-z][a-z0-9_]*$")
    metric_id: str = Field(..., pattern=r"^[a-z][a-z0-9_]*$")
    estimand: str = Field(..., min_length=1)
    direction: Literal["maximize", "minimize", "maintain_range"] = "maximize"
    conditioning_variables: tuple[Annotated[str, Field(pattern=SLOT_ID_PATTERN)], ...] = Field(
        default_factory=tuple,
        exclude_if=lambda value: not value,
        description="Explicit candidate query conditioning, not an identified adjustment set.",
    )
    measurement_unit: str | None = Field(
        default=None,
        min_length=1,
        strict=True,
        exclude_if=lambda value: value is None,
        description="Declared outcome unit; an atom binds it only to the exact world-slot owner.",
    )

    query_coordinate_status: Literal["candidate_proposed_unverified"] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Proposed query coordinates do not establish agreement with user intent.",
    )

    @model_validator(mode="after")
    def _mark_proposed_query_coordinates(self) -> OutcomeOfInterest:
        if self.conditioning_variables or self.measurement_unit is not None:
            object.__setattr__(self, "query_coordinate_status", "candidate_proposed_unverified")
        elif self.query_coordinate_status is not None:
            raise ValueError("outcome_query_coordinate_status_without_coordinates")
        return self

    @field_validator("conditioning_variables")
    @classmethod
    def _unique_conditioning_variables(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        if len(values) != len(set(values)):
            raise ValueError("outcome_conditioning_variables_not_unique")
        return values

    @field_validator("measurement_unit")
    @classmethod
    def _canonical_measurement_unit(cls, value: str | None) -> str | None:
        if value is not None and value != value.strip():
            raise ValueError("outcome_measurement_unit_not_canonical")
        return value


class _QualifiedOutcomeOfInterestV3(OutcomeOfInterest):
    """Nested v3 outcome contract for exact qualified canonical identifiers."""

    target_variable: str = Field(..., pattern=SLOT_ID_PATTERN)


class CandidateLever(_StrictModel):
    """Represent one candidate operator/instrument slot for atom binding."""

    lever_id: str = Field(..., pattern=r"^[a-z][a-z0-9_]*$")
    operator_kind: str = Field(..., min_length=1)
    instrument: str = Field(..., min_length=1)
    target_slot: str = Field(..., pattern=SLOT_ID_PATTERN)


class CandidateLeverSpace(_StrictModel):
    """Represent the allowed lever/operator space for candidate generation."""

    allowed_operator_kinds: list[str] = Field(default_factory=list)
    candidate_levers: list[CandidateLever] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_levers(self) -> CandidateLeverSpace:
        """Validate lever/operator consistency."""

        if not self.candidate_levers:
            raise ValueError("candidate_lever_space_empty")
        allowed = {item.strip() for item in self.allowed_operator_kinds if item.strip()}
        if not allowed:
            raise ValueError("candidate_lever_space_allowed_operator_kinds_empty")
        unknown = [
            lever.operator_kind
            for lever in self.candidate_levers
            if lever.operator_kind not in allowed
        ]
        if unknown:
            raise ValueError(f"candidate_lever_space_operator_not_allowed:{','.join(unknown)}")
        return self


class EvidenceNeed(_StrictModel):
    """Represent one grounding or acquisition demand."""

    need_id: str = Field(..., pattern=r"^[a-z][a-z0-9_]*$")
    question: str = Field(..., min_length=1)
    required_for: str = Field(..., min_length=1)
    status: Literal["required", "satisfied", "blocked"] = "required"
    source_hint: str | None = None
    artifact_ref: str | None = None


class CandidateAcquisitionCoordinateV1(_StrictModel):
    """One candidate coordinate and its literal raw-request excerpt."""

    value: str = Field(
        ...,
        min_length=1,
        strict=True,
        description=(
            "Preserve human-language construct terms as written. Do not rewrite them as slugs "
            "or registry IDs unless the identifier appears in source_excerpt. Geography and "
            "time use their existing typed representations."
        ),
    )
    source_excerpt: str = Field(
        ...,
        min_length=1,
        strict=True,
        description=(
            "Copy verbatim from raw_request. Do not paraphrase, normalize, or synthesize this "
            "supporting excerpt."
        ),
    )

    @field_validator("value", "source_excerpt")
    @classmethod
    def _nonblank_coordinate(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("candidate_acquisition_coordinate_empty")
        return normalized


class CandidateAcquisitionTimeRoleV1(_StrictModel):
    """Candidate time role using the existing DataRequirement vocabulary."""

    value: DataRequirementTimeRole
    source_excerpt: str = Field(..., min_length=1, strict=True)

    @field_validator("source_excerpt")
    @classmethod
    def _nonblank_excerpt(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("candidate_acquisition_coordinate_empty")
        return normalized


class CandidateAcquisitionIntentV1(_StrictModel):
    """Candidate-only, per-need query coordinates emitted by the NL compiler.

    The intent contains no source locator, connector, profile grant, or authority
    decision. Missing coordinates remain absent; the consumer can refuse a
    route that the existing DataRequirement/Catalog owners cannot represent.
    """

    schema_version: Literal["policyos.runtime.candidate_acquisition_intent.v1"] = (
        "policyos.runtime.candidate_acquisition_intent.v1"
    )
    authority_purpose: Literal["candidate_acquisition_routing_only"] = (
        "candidate_acquisition_routing_only"
    )
    need_id: str = Field(..., pattern=r"^[a-z][a-z0-9_]*$")
    construct_ref: CandidateAcquisitionCoordinateV1
    geography: CandidateAcquisitionCoordinateV1 | None = None
    population: CandidateAcquisitionCoordinateV1 | None = None
    time_start: CandidateAcquisitionCoordinateV1 | None = None
    time_end: CandidateAcquisitionCoordinateV1 | None = None
    time_role: CandidateAcquisitionTimeRoleV1 | None = None
    granularity: CandidateAcquisitionCoordinateV1 | None = None
    period_basis: CandidateAcquisitionCoordinateV1 | None = None
    measurement_unit: CandidateAcquisitionCoordinateV1 | None = None
    entity_scope: CandidateAcquisitionCoordinateV1 | None = None

    def to_scope_profile(self, *, design_problem_id: str) -> dict[str, Any] | None:
        """Project one complete supported scope through the existing N7 profile shape."""

        geography = self.geography
        population = self.population
        time_start = self.time_start
        time_end = self.time_end
        time_role = self.time_role
        granularity = self.granularity
        if (
            geography is None
            or population is None
            or time_start is None
            or time_end is None
            or time_role is None
            or granularity is None
        ):
            return None
        # The current DataRequirement→Catalog projection can route only source
        # observation time. Keep other valid DataRequirement roles typed, but
        # do not silently reinterpret them as an observation-time query.
        if time_role.value != "observation_time":
            return None
        profile: dict[str, Any] = {
            "profile_id": f"candidate_acquisition_intent_{design_problem_id}_{self.need_id}",
            "jurisdiction": geography.value,
            "population": population.value,
            "time_window": {
                "start": time_start.value,
                "end": time_end.value,
            },
            "time_role": time_role.value,
            "granularity": granularity.value,
            "required_constructs": [self.construct_ref.value],
            "candidate_construct_proposals": [],
            "candidate_occurrence": {
                "schema_version": "policyos.data_requirement.candidate_scope_occurrence.v1",
                "need_id": self.need_id,
            },
        }
        if self.entity_scope is not None:
            profile["entity_scope"] = self.entity_scope.value
        occurrence = profile["candidate_occurrence"]
        if self.measurement_unit is not None:
            occurrence["measurement_unit"] = self.measurement_unit.value
        if self.period_basis is not None:
            occurrence["period_basis"] = self.period_basis.value
        return profile

    def validate_request_support(self, raw_request: str) -> None:
        """Check excerpt membership and declared-value support at token boundaries.

        This check establishes candidate text provenance only. It is not a
        semantic entailment verifier or source-authority decision.
        """

        coordinates = (
            ("construct_ref", self.construct_ref),
            ("geography", self.geography),
            ("population", self.population),
            ("time_start", self.time_start),
            ("time_end", self.time_end),
            ("granularity", self.granularity),
            ("period_basis", self.period_basis),
            ("measurement_unit", self.measurement_unit),
            ("entity_scope", self.entity_scope),
        )
        for field_name, coordinate in coordinates:
            if coordinate is not None:
                if not _candidate_coordinate_is_present(
                    coordinate.source_excerpt,
                    raw_request,
                    field_name=field_name if field_name == "measurement_unit" else "",
                ):
                    raise ValueError(
                        f"candidate_acquisition_source_excerpt_not_in_request:{field_name}"
                    )
                if field_name == "geography":
                    from polisyos.data_forge.read_api.catalog import normalize_country_code

                    value_country = normalize_country_code(coordinate.value)
                    if not value_country:
                        raise ValueError("candidate_acquisition_geography_value_not_supported")
                    excerpt_countries = _country_codes_in_candidate_text(coordinate.source_excerpt)
                    if excerpt_countries != frozenset({value_country}):
                        raise ValueError("candidate_acquisition_geography_excerpt_mismatch")
                elif not _candidate_coordinate_is_present(
                    coordinate.value, coordinate.source_excerpt, field_name=field_name
                ):
                    raise ValueError(f"candidate_acquisition_value_not_in_excerpt:{field_name}")
        if self.time_role is not None:
            if not _candidate_phrase_is_present(self.time_role.source_excerpt, raw_request):
                raise ValueError("candidate_acquisition_source_excerpt_not_in_request:time_role")
            if not _candidate_coordinate_is_present(
                self.time_role.value, self.time_role.source_excerpt, field_name="time_role"
            ):
                raise ValueError("candidate_acquisition_value_not_in_excerpt:time_role")


class CandidateAcquisitionIntentEnvelopeV1(_StrictModel):
    """Compiler-owned declarations for multiple, independently scoped evidence needs."""

    schema_version: Literal["policyos.runtime.candidate_acquisition_intents.v1"] = (
        "policyos.runtime.candidate_acquisition_intents.v1"
    )
    authority_purpose: Literal["candidate_acquisition_routing_only"] = (
        "candidate_acquisition_routing_only"
    )
    intents: tuple[CandidateAcquisitionIntentV1, ...] = Field(..., min_length=1)

    @field_validator("intents")
    @classmethod
    def _unique_need_ids(
        cls, value: tuple[CandidateAcquisitionIntentV1, ...]
    ) -> tuple[CandidateAcquisitionIntentV1, ...]:
        need_ids = tuple(intent.need_id for intent in value)
        if len(need_ids) != len(set(need_ids)):
            raise ValueError("candidate_acquisition_need_id_duplicate")
        return value

    def intent_for(self, need_id: str) -> CandidateAcquisitionIntentV1 | None:
        """Return the unique declared occurrence for one existing need ID."""

        matches = tuple(intent for intent in self.intents if intent.need_id == need_id)
        return matches[0] if len(matches) == 1 else None


class EvidenceAcquisitionNeeds(_StrictModel):
    """Represent grounding demands carried into GY-N3/GY-N7."""

    needs: list[EvidenceNeed] = Field(default_factory=list)


class DesignProblem(_StrictModel):
    """Bridge one policy-design problem across existing PolicyOS owners.

    ``DesignProblem`` is the canonical request/problem bridge for the generation
    cycle. It reuses ``PolicyIntentEnvelope`` request semantics, projects to the
    Scientist agent ``ProblemFrame``, projects to IR governance ``ProblemFrame``,
    keeps the verified ``PolicyRequestFrame`` as a legal sub-projection, and
    carries ``ModelSpec`` time semantics by reference instead of creating a
    parallel ontology.

    Attributes:
        design_problem_id: Stable problem id used by projections.
        nl_provenance: Raw NL request and capture context.
        authority_profile: Requester authority and mandate boundaries.
        jurisdiction_time: Jurisdiction and valid/as-of/policy/data time roles.
        objectives: Formal objective candidates for generator and IR projection.
        constraints: Constraints admitted only with request, authority, or
            producer-evidence support.
        stakeholders: Affected actor set.
        outcome_of_interest: Target variable and estimand for value gating.
        candidate_lever_space: Operator/instrument space for atom binding.
        evidence_acquisition_needs: Grounding and acquisition demands.
        model_spec_ref: Optional persisted ModelSpec reference.
        ir_problem_frame_ref: Optional persisted IR ProblemFrame reference.
        policy_request_frame_ref: Optional verified-policy sub-projection ref.
        runtime_hints: Runtime-only projection hints for current cycle adapters.
    """

    schema_version: str = DESIGN_PROBLEM_SCHEMA_VERSION
    design_problem_id: str = Field(..., pattern=r"^[a-z][a-z0-9_]*$")
    problem_statement: str = Field(..., min_length=1)
    domain: str = Field(..., min_length=1)
    nl_provenance: NLProvenance
    authority_profile: AuthorityProfile
    jurisdiction_time: JurisdictionTimeSemantics
    objectives: list[DesignObjective] = Field(default_factory=list)
    constraints: list[DesignConstraint] = Field(default_factory=list)
    stakeholders: list[DesignStakeholder] = Field(default_factory=list)
    outcome_of_interest: OutcomeOfInterest | _QualifiedOutcomeOfInterestV3
    candidate_lever_space: CandidateLeverSpace
    evidence_acquisition_needs: EvidenceAcquisitionNeeds
    model_spec_ref: str | None = Field(None, pattern=r"^sha256:[a-f0-9]{64}$")
    ir_problem_frame_ref: str | None = None
    policy_request_frame_ref: str | None = None
    runtime_hints: dict[str, Any] = Field(default_factory=dict)
    _projection_lossy_fields: ClassVar[dict[str, tuple[str, ...]]] = _PROJECTION_LOSSY_FIELDS

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        json_schema_extra=_add_versioned_target_slot_json_schema,
    )

    @field_validator("objectives")
    @classmethod
    def _objectives_required(cls, value: list[DesignObjective]) -> list[DesignObjective]:
        if not value:
            raise ValueError("design_problem_objectives_empty")
        return value

    @field_validator("stakeholders")
    @classmethod
    def _stakeholders_required(cls, value: list[DesignStakeholder]) -> list[DesignStakeholder]:
        if not value:
            raise ValueError("design_problem_stakeholders_empty")
        return value

    def _source_refusal_is_bound(self, binding: UserSourceRefusalBinding) -> bool:
        """Match refusal metadata to the selected CAS revision and open need."""
        if self.nl_provenance.source_surface != "runtime.control.nl_problem_framing":
            return False
        framing = self.nl_provenance.source_context.get("policy_problem_framing")
        if not isinstance(framing, dict):
            return False
        if (
            framing.get("revision_ref") != binding.answer_revision_ref.model_dump(mode="json")
            or framing.get("revision_actor_subject") != binding.actor_subject
            or framing.get("frame_scope_ref") != binding.frame_scope_ref
            or self.design_problem_id != binding.frame_id
        ):
            return False
        case_context = framing.get("case_context")
        if (
            not isinstance(case_context, dict)
            or case_context.get("case_id") != binding.case_id
            or not isinstance(case_context.get("answers"), list)
        ):
            return False
        answer_bound = any(
            isinstance(record, dict)
            and record.get("actor_subject") == binding.actor_subject
            and isinstance(record.get("answer"), dict)
            and record["answer"].get("action") == "refuse_source"
            and record["answer"].get("case_id") == binding.case_id
            and record["answer"].get("frame_id") == binding.frame_id
            and record["answer"].get("frame_scope_ref") == binding.frame_scope_ref
            and record["answer"].get("unknown_id") == binding.unknown_id
            and record["answer"].get("evidence_need_id") == binding.evidence_need_id
            for record in case_context["answers"]
        )
        unknown_bound = any(
            isinstance(unknown, dict)
            and unknown.get("unknown_id") == binding.unknown_id
            and unknown.get("resolution_kind") == "external_fact"
            and unknown.get("evidence_need_id") == binding.evidence_need_id
            for unknown in framing.get("unknowns", ())
        )
        need_bound = any(
            need.need_id == binding.evidence_need_id
            and need.status == "required"
            and need.artifact_ref is None
            for need in self.evidence_acquisition_needs.needs
        )
        return answer_bound and unknown_bound and need_bound

    @model_validator(mode="after")
    def validate_admissibility(self) -> DesignProblem:
        """Validate structural admissibility fields without granting authority."""

        raw_candidate_intent = self.runtime_hints.get(
            DESIGN_PROBLEM_CANDIDATE_ACQUISITION_RUNTIME_KEY
        )
        if raw_candidate_intent is not None:
            if self.schema_version != DESIGN_PROBLEM_V3_SCHEMA_VERSION:
                raise ValueError("candidate_acquisition_intent_requires_design_problem_v3")
            if "n7_scope_profile" in self.runtime_hints:
                raise ValueError("candidate_acquisition_intent_duplicate_scope_source")
            candidate_intents = CandidateAcquisitionIntentEnvelopeV1.model_validate(
                raw_candidate_intent
            )
            needs_by_id: dict[str, list[EvidenceNeed]] = {}
            for need in self.evidence_acquisition_needs.needs:
                needs_by_id.setdefault(need.need_id, []).append(need)
            for candidate_intent in candidate_intents.intents:
                matching_needs = needs_by_id.get(candidate_intent.need_id, ())
                if len(matching_needs) != 1:
                    raise ValueError("candidate_acquisition_need_binding_not_unique")
                if matching_needs[0].status != "required":
                    raise ValueError("candidate_acquisition_need_not_required")

        if (
            self.outcome_of_interest.query_coordinate_status is not None
            and self.schema_version != DESIGN_PROBLEM_V3_SCHEMA_VERSION
        ):
            raise ValueError("outcome_query_coordinates_require_current_schema")
        if not self.objectives:
            raise ValueError("design_problem_objectives_empty")
        if not self.stakeholders:
            raise ValueError("design_problem_stakeholders_empty")
        for constraint in self.constraints:
            if constraint.admissibility_basis not in {
                "request_text",
                "authority_profile",
                "producer_evidence",
                "authenticated_user_refusal",
            }:
                raise ValueError(
                    f"invented_admissibility:{constraint.constraint_id}:unsupported_basis"
                )
            if constraint.admissibility_basis == "authenticated_user_refusal":
                if constraint.source_refusal_binding is None or not self._source_refusal_is_bound(
                    constraint.source_refusal_binding
                ):
                    raise ValueError(
                        f"invented_admissibility:{constraint.constraint_id}:unbound_user_refusal"
                    )
                continue
            if constraint.admissibility_basis == "producer_evidence":
                if not constraint.evidence_ref:
                    raise ValueError(
                        f"invented_admissibility:{constraint.constraint_id}:missing_evidence_ref"
                    )
                continue
            if not constraint.source_text:
                raise ValueError(
                    f"invented_admissibility:{constraint.constraint_id}:missing_source_text"
                )
        if self.schema_version not in {
            DESIGN_PROBLEM_V2_SCHEMA_VERSION,
            DESIGN_PROBLEM_V3_SCHEMA_VERSION,
        }:
            for lever in self.candidate_lever_space.candidate_levers:
                if re.fullmatch(_LEGACY_TARGET_SLOT_PATTERN, lever.target_slot) is None:
                    if self.schema_version == DESIGN_PROBLEM_V1_SCHEMA_VERSION:
                        raise ValueError("design_problem_v1_target_slot_invalid")
                    raise ValueError("design_problem_legacy_target_slot_invalid")
        if (
            self.schema_version != DESIGN_PROBLEM_V3_SCHEMA_VERSION
            and re.fullmatch(
                _LEGACY_TARGET_SLOT_PATTERN,
                self.outcome_of_interest.target_variable,
            )
            is None
        ):
            if self.schema_version == DESIGN_PROBLEM_V1_SCHEMA_VERSION:
                raise ValueError("design_problem_v1_outcome_target_invalid")
            raise ValueError("design_problem_legacy_outcome_target_invalid")
        if (
            self.schema_version == DESIGN_PROBLEM_V3_SCHEMA_VERSION
            and "." in self.outcome_of_interest.target_variable
            and type(self.outcome_of_interest) is not _QualifiedOutcomeOfInterestV3
        ):
            raise ValueError("design_problem_v3_outcome_requires_qualified_owner")
        return self

    @classmethod
    def projection_lossy_fields(cls, owner: str) -> tuple[str, ...]:
        """Return declared lossy fields for a DesignProblem projection owner."""

        return cls._projection_lossy_fields.get(owner, ())

    def projection_payload(self, *, owner: str) -> dict[str, Any]:
        """Return the canonical no-loss DesignProblem projection sidecar."""

        return {
            "schema_version": DESIGN_PROBLEM_PROJECTION_SCHEMA_VERSION,
            "owner": owner,
            "lossy_fields": list(self.projection_lossy_fields(owner)),
            "design_problem": self.model_dump(mode="json"),
        }

    @property
    def candidate_acquisition_intents(self) -> CandidateAcquisitionIntentEnvelopeV1 | None:
        """Return the typed candidate sidecar carried in the persisted V3 map.

        The value is content, not proof of compiler ownership. Runtime consumers
        must bind it to the active verified NL job before using it.
        """

        raw = self.runtime_hints.get(DESIGN_PROBLEM_CANDIDATE_ACQUISITION_RUNTIME_KEY)
        if raw is None:
            return None
        return CandidateAcquisitionIntentEnvelopeV1.model_validate(raw)

    @classmethod
    def _from_projection_payload(cls, payload: object) -> DesignProblem | None:
        if not isinstance(payload, dict):
            return None
        if payload.get("schema_version") == DESIGN_PROBLEM_PROJECTION_SCHEMA_VERSION:
            design_problem = payload.get("design_problem")
            if isinstance(design_problem, dict):
                return cls.model_validate(design_problem)
            return None
        if payload.get("schema_version") in {
            DESIGN_PROBLEM_V1_SCHEMA_VERSION,
            DESIGN_PROBLEM_V2_SCHEMA_VERSION,
            DESIGN_PROBLEM_CURRENT_SCHEMA_VERSION,
        }:
            return cls.model_validate(payload)
        return None

    @classmethod
    def _from_projection_notes(cls, notes: object) -> DesignProblem | None:
        if not isinstance(notes, list):
            return None
        for note in notes:
            if not isinstance(note, str):
                continue
            if not note.startswith(_DESIGN_PROBLEM_PROJECTION_NOTE_PREFIX):
                continue
            raw = note.removeprefix(_DESIGN_PROBLEM_PROJECTION_NOTE_PREFIX)
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                continue
            projected = cls._from_projection_payload(payload)
            if projected is not None:
                return projected
        return None

    def _projection_note(self, *, owner: str) -> str:
        payload = self.projection_payload(owner=owner)
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return f"{_DESIGN_PROBLEM_PROJECTION_NOTE_PREFIX}{encoded}"

    @classmethod
    def from_policy_intent_envelope(
        cls,
        envelope: dict[str, Any],
        *,
        raw_request: str,
        outcome_of_interest: dict[str, Any],
        candidate_lever_space: dict[str, Any],
        model_spec_ref: str | None = None,
        runtime_hints: dict[str, Any] | None = None,
    ) -> DesignProblem:
        """Build a DesignProblem from the runtime PolicyIntentEnvelope owner."""

        from polisyos.runtime.quality.assurance_case import (
            validate_policy_intent_envelope,
        )

        intent = validate_policy_intent_envelope(envelope)
        projected = cls._from_projection_payload(
            intent.get("authoring_provenance", {}).get(_DESIGN_PROBLEM_PROJECTION_KEY)
        )
        if projected is not None:
            return projected
        objectives = [
            DesignObjective(
                objective_id=_slug_id(text, fallback=f"objective_{index + 1}"),
                description=text,
                metric_id=_slug_id(
                    outcome_of_interest.get("metric_id") or text,
                    fallback=f"metric_{index + 1}",
                ),
                direction=str(outcome_of_interest.get("direction") or "maximize"),
            )
            for index, text in enumerate(intent.get("objectives") or [])
        ] or [
            DesignObjective(
                objective_id="desired_outcome",
                description=str(intent["desired_outcome"]),
                metric_id=_slug_id(outcome_of_interest.get("metric_id"), fallback="outcome"),
                direction=str(outcome_of_interest.get("direction") or "maximize"),
            )
        ]
        constraints = [
            DesignConstraint(
                constraint_id=_slug_id(text, fallback=f"constraint_{index + 1}"),
                description=text,
                hard=True,
                admissibility_basis="request_text",
                source_text=text,
            )
            for index, text in enumerate(intent.get("constraints") or [])
        ]
        stakeholders = [
            DesignStakeholder(
                stakeholder_id=_slug_id(text, fallback=f"stakeholder_{index + 1}"),
                name=text,
                role="affected",
            )
            for index, text in enumerate(intent.get("affected_stakeholders") or [])
        ] or [
            DesignStakeholder(
                stakeholder_id=_slug_id(intent.get("target_population"), fallback="population"),
                name=str(intent.get("target_population") or "target population"),
                role="target_population",
            )
        ]
        evidence_needs = [
            EvidenceNeed(
                need_id=_slug_id(text, fallback=f"evidence_need_{index + 1}"),
                question=text,
                required_for="grounding",
                status="required",
            )
            for index, text in enumerate(intent.get("evidence_expectations") or [])
        ]
        return cls(
            design_problem_id=_slug_id(intent.get("intent_id"), fallback="design_problem"),
            problem_statement=str(intent["policy_problem"]),
            domain=_domain_from_text(intent.get("policy_problem")),
            nl_provenance=NLProvenance(
                raw_request=raw_request,
                source_surface="runtime.policy_intent_envelope",
                source_context={
                    "run_id": intent.get("run_id"),
                    "job_id": intent.get("job_id"),
                    "tenant_id": intent.get("tenant_id"),
                    "intent_id": intent.get("intent_id"),
                },
            ),
            authority_profile=AuthorityProfile(
                requester_authority=str(intent.get("requested_execution_profile") or "research"),
                requested_authority_level=str(intent["requested_authority_level"]),
                mandate=str(
                    intent.get("authoring_provenance", {}).get("mandate")
                    or "runtime captured requester intent"
                ),
            ),
            jurisdiction_time=JurisdictionTimeSemantics(
                region=str(intent["jurisdiction"]),
                valid_time=str(intent["policy_time"]),
                as_of=str(intent.get("generated_at") or intent["policy_time"]),
                policy_time=str(intent["policy_time"]),
                data_time=str(intent["data_time"]),
            ),
            objectives=objectives,
            constraints=constraints,
            stakeholders=stakeholders,
            outcome_of_interest=OutcomeOfInterest.model_validate(outcome_of_interest),
            candidate_lever_space=CandidateLeverSpace.model_validate(candidate_lever_space),
            evidence_acquisition_needs=EvidenceAcquisitionNeeds(needs=evidence_needs),
            model_spec_ref=model_spec_ref,
            runtime_hints=dict(runtime_hints or {}),
        )

    @classmethod
    def from_scientist_problem_frame(
        cls,
        frame: object,
        *,
        authority_profile: dict[str, Any],
        jurisdiction_time: dict[str, Any],
        outcome_of_interest: dict[str, Any],
        candidate_lever_space: dict[str, Any],
        raw_request: str | None = None,
    ) -> DesignProblem:
        """Build a DesignProblem from the Scientist agent ProblemFrame surface."""

        context = getattr(frame, "context", {}) or {}
        if isinstance(context, dict):
            projected = cls._from_projection_payload(context.get(_DESIGN_PROBLEM_PROJECTION_KEY))
            if projected is not None:
                return projected
        return cls(
            design_problem_id=_slug_id(getattr(frame, "frame_id", None), fallback="problem_frame"),
            problem_statement=str(frame.problem_statement),
            domain=str(frame.domain),
            nl_provenance=NLProvenance(
                raw_request=raw_request or str(frame.problem_statement),
                source_surface="scientist.agent.problem_frame",
                source_context={"frame_id": getattr(frame, "frame_id", None)},
            ),
            authority_profile=AuthorityProfile.model_validate(authority_profile),
            jurisdiction_time=JurisdictionTimeSemantics.model_validate(jurisdiction_time),
            objectives=[
                DesignObjective(
                    objective_id=_slug_id(goal, fallback=f"objective_{index + 1}"),
                    description=str(goal),
                    metric_id=_slug_id(goal, fallback=f"metric_{index + 1}"),
                    direction="maximize",
                )
                for index, goal in enumerate(getattr(frame, "goals", ()) or ())
            ],
            constraints=[
                DesignConstraint(
                    constraint_id=_slug_id(text, fallback=f"constraint_{index + 1}"),
                    description=str(text),
                    hard=True,
                    admissibility_basis="request_text",
                    source_text=str(text),
                )
                for index, text in enumerate(getattr(frame, "constraints", ()) or ())
            ],
            stakeholders=[
                DesignStakeholder(
                    stakeholder_id=_slug_id(actor, fallback=f"stakeholder_{index + 1}"),
                    name=str(actor),
                    role="actor",
                )
                for index, actor in enumerate(getattr(frame, "actors", ()) or ())
            ],
            outcome_of_interest=OutcomeOfInterest.model_validate(outcome_of_interest),
            candidate_lever_space=CandidateLeverSpace.model_validate(candidate_lever_space),
            evidence_acquisition_needs=EvidenceAcquisitionNeeds(needs=[]),
        )

    @classmethod
    def from_ir_problem_frame(cls, frame: object) -> DesignProblem:
        """Build a DesignProblem from the IR governance ProblemFrame projection."""

        projected = cls._from_projection_notes(getattr(frame, "notes", None))
        if projected is None:
            raise ValueError("design_problem_projection_missing:ir_problem_frame")
        return projected

    @classmethod
    def from_model_spec(cls, model_spec: object) -> DesignProblem:
        """Build a DesignProblem from the IR ModelSpec projection."""

        projected = cls._from_projection_notes(getattr(model_spec, "notes", None))
        if projected is None:
            raise ValueError("design_problem_projection_missing:model_spec")
        return projected

    @classmethod
    def from_policy_request_frame(
        cls,
        frame: object,
        *,
        authority_profile: dict[str, Any],
        outcome_of_interest: dict[str, Any],
        candidate_lever_space: dict[str, Any],
    ) -> DesignProblem:
        """Build a DesignProblem from the verified PolicyRequestFrame sub-surface."""

        target_context = getattr(frame, "target_context", {}) or {}
        if isinstance(target_context, dict):
            projected = cls._from_projection_payload(
                target_context.get(_DESIGN_PROBLEM_PROJECTION_KEY)
            )
            if projected is not None:
                return projected
        projected = cls._from_projection_notes(getattr(frame, "notes", None))
        if projected is not None:
            return projected
        return cls(
            design_problem_id=_slug_id(
                getattr(frame, "request_id", None),
                fallback="policy_request",
            ),
            problem_statement=str(frame.policy_question),
            domain=str(getattr(frame, "policy_domain", None) or "custom"),
            nl_provenance=NLProvenance(
                raw_request=str(frame.policy_question),
                source_surface="scientist.policy_verified.policy_request_frame",
                source_context={"request_id": getattr(frame, "request_id", None)},
            ),
            authority_profile=AuthorityProfile.model_validate(authority_profile),
            jurisdiction_time=JurisdictionTimeSemantics(
                region=str(getattr(frame, "jurisdiction", None) or "UA"),
                valid_time=str(getattr(frame, "as_of", None) or "unspecified"),
                as_of=str(getattr(frame, "as_of", None) or "unspecified"),
                policy_time=str(getattr(frame, "as_of", None) or "unspecified"),
                data_time=str(getattr(frame, "as_of", None) or "unspecified"),
            ),
            objectives=[
                DesignObjective(
                    objective_id=_slug_id(goal, fallback=f"objective_{index + 1}"),
                    description=str(goal),
                    metric_id=_slug_id(goal, fallback=f"metric_{index + 1}"),
                    direction="maximize",
                )
                for index, goal in enumerate(getattr(frame, "goals", []) or [])
            ],
            constraints=[
                DesignConstraint(
                    constraint_id=_slug_id(text, fallback=f"constraint_{index + 1}"),
                    description=str(text),
                    hard=True,
                    admissibility_basis="request_text",
                    source_text=str(text),
                )
                for index, text in enumerate(getattr(frame, "constraints", []) or [])
            ],
            stakeholders=[
                DesignStakeholder(stakeholder_id="target_context", name="target context")
            ],
            outcome_of_interest=OutcomeOfInterest.model_validate(outcome_of_interest),
            candidate_lever_space=CandidateLeverSpace.model_validate(candidate_lever_space),
            evidence_acquisition_needs=EvidenceAcquisitionNeeds(needs=[]),
        )

    def to_policy_intent_envelope(self) -> dict[str, Any]:
        """Project to the existing runtime PolicyIntentEnvelope surface."""

        from polisyos.runtime.quality.assurance_case import build_policy_intent_envelope

        context = self.nl_provenance.source_context
        return build_policy_intent_envelope(
            intent_id=str(context.get("intent_id") or f"intent_{self.design_problem_id}"),
            run_id=str(context.get("run_id") or f"run_{self.design_problem_id}"),
            job_id=str(context.get("job_id") or f"job_{self.design_problem_id}"),
            tenant_id=str(context.get("tenant_id") or "tenant-default"),
            policy_problem=self.problem_statement,
            desired_outcome="; ".join(item.description for item in self.objectives),
            proposed_intervention="; ".join(
                item.instrument for item in self.candidate_lever_space.candidate_levers
            ),
            jurisdiction=self.jurisdiction_time.region,
            target_population="; ".join(item.name for item in self.stakeholders),
            policy_time=self.jurisdiction_time.policy_time,
            data_time=self.jurisdiction_time.data_time,
            requester_preferred_conclusion=None,
            requested_authority_level=self.authority_profile.requested_authority_level,
            affected_stakeholders=[item.name for item in self.stakeholders],
            constraints=[item.description for item in self.constraints],
            objectives=[item.description for item in self.objectives],
            evidence_expectations=[item.question for item in self.evidence_acquisition_needs.needs],
            authoring_provenance={
                "captured_by": "design_problem_bridge",
                "source_surface": self.nl_provenance.source_surface,
                "source_context": dict(context),
                "mandate": self.authority_profile.mandate,
                _DESIGN_PROBLEM_PROJECTION_KEY: self.projection_payload(
                    owner="policy_intent_envelope"
                ),
            },
            generated_at=datetime.now(UTC),
        )

    def to_scientist_problem_frame(self) -> object:
        """Project to the Scientist agent ProblemFrame generator surface."""

        from polisyos.runtime.quality.problem_framing import (
            FRAMING_CONTEXT_KEY,
            FRAMING_SOURCE_SURFACE,
            FramingAssumption,
        )
        from polisyos.scientist.agent.protocols import ProblemFrame

        assumptions: tuple[str, ...] = ()
        success_criteria = {
            "outcome_of_interest": self.outcome_of_interest.model_dump(mode="json"),
        }
        if self.nl_provenance.source_surface == FRAMING_SOURCE_SURFACE:
            framing = self.nl_provenance.source_context[FRAMING_CONTEXT_KEY]
            assumptions = tuple(
                FramingAssumption.model_validate(item).text for item in framing["assumptions"]
            )
            success_criteria["conditional_planning_scope"] = {
                "authority_purpose": framing["authority_purpose"],
                "original_question": framing["original_question"],
                "original_language": framing["original_language"],
                "current_question": self.nl_provenance.raw_request,
                "current_language": framing["language"],
                "target_population": framing["target_population"],
                "jurisdiction_time": self.jurisdiction_time.model_dump(mode="json"),
                "measurement_version": framing["measurement_version"],
                "evidence_needs": self.evidence_acquisition_needs.model_dump(mode="json"),
                "unknowns": framing["unknowns"],
            }

        return ProblemFrame(
            frame_id=self.design_problem_id,
            domain=self.domain,
            problem_statement=self.problem_statement,
            actors=tuple(item.name for item in self.stakeholders),
            goals=tuple(item.description for item in self.objectives),
            constraints=tuple(item.description for item in self.constraints),
            success_criteria=success_criteria,
            assumptions=assumptions,
            context={
                "design_problem_id": self.design_problem_id,
                "nl_provenance": self.nl_provenance.model_dump(mode="json"),
                "authority_profile": self.authority_profile.model_dump(mode="json"),
                "jurisdiction_time": self.jurisdiction_time.model_dump(mode="json"),
                "outcome_of_interest": self.outcome_of_interest.model_dump(mode="json"),
                "candidate_lever_space": self.candidate_lever_space.model_dump(mode="json"),
                "evidence_acquisition_needs": self.evidence_acquisition_needs.model_dump(
                    mode="json"
                ),
                "model_spec_ref": self.model_spec_ref,
                _DESIGN_PROBLEM_PROJECTION_KEY: self.projection_payload(
                    owner="scientist_problem_frame"
                ),
            },
        )

    def to_ir_problem_frame(self) -> object:
        """Project to the IR governance ProblemFrame formal problem surface."""

        from polisyos.ir.governance.problem_frame import (
            ConstraintSpec,
            ConstraintType,
            ObjectiveSpec,
            ProblemDomain,
            ProblemFrame,
            StakeholderSpec,
        )
        from polisyos.ir.model_layer.types import EntityType, OptimizationDirection

        domain = _enum_value(ProblemDomain, self.domain, default=ProblemDomain.CUSTOM)
        return ProblemFrame(
            problem_id=self.design_problem_id,
            domain=domain,
            objectives=[
                ObjectiveSpec(
                    objective_id=item.objective_id,
                    metric_id=item.metric_id,
                    direction=_enum_value(
                        OptimizationDirection,
                        item.direction,
                        default=OptimizationDirection.MAXIMIZE,
                    ),
                )
                for item in self.objectives
            ],
            hard_constraints=[
                ConstraintSpec(
                    constraint_id=item.constraint_id,
                    constraint_type=ConstraintType.HARD,
                    value=item.description,
                )
                for item in self.constraints
                if item.hard
            ],
            soft_constraints=[
                ConstraintSpec(
                    constraint_id=item.constraint_id,
                    constraint_type=ConstraintType.SOFT,
                    value=item.description,
                )
                for item in self.constraints
                if not item.hard
            ],
            stakeholders=[
                StakeholderSpec(
                    stakeholder_id=item.stakeholder_id,
                    entity_type=EntityType.AGENT,
                    role=item.role,
                )
                for item in self.stakeholders
            ],
            narrative=self.problem_statement,
            labels=["design_problem"],
            notes=[
                f"outcome_of_interest:{self.outcome_of_interest.target_variable}",
                (
                    f"model_spec_ref:{self.model_spec_ref}"
                    if self.model_spec_ref
                    else "model_spec_ref:unset"
                ),
                self._projection_note(owner="ir_problem_frame"),
            ],
        )

    def to_policy_request_frame(self) -> object:
        """Project to the verified PolicyRequestFrame legal subflow surface."""

        from polisyos.scientist.validation.policy_verified.models import (
            PolicyRequestFrame,
        )

        return PolicyRequestFrame(
            request_id=self.design_problem_id,
            policy_question=self.problem_statement,
            jurisdiction=self.jurisdiction_time.region,
            as_of=self.jurisdiction_time.as_of,
            policy_domain=self.domain,
            target_context={
                "region": self.jurisdiction_time.region,
                "stakeholders": [item.model_dump(mode="json") for item in self.stakeholders],
                _DESIGN_PROBLEM_PROJECTION_KEY: self.projection_payload(
                    owner="policy_request_frame"
                ),
            },
            evaluation_criteria=[self.outcome_of_interest.estimand],
            goals=[item.description for item in self.objectives],
            constraints=[item.description for item in self.constraints],
            notes=[
                f"design_problem_id:{self.design_problem_id}",
                (
                    f"model_spec_ref:{self.model_spec_ref}"
                    if self.model_spec_ref
                    else "model_spec_ref:unset"
                ),
                self._projection_note(owner="policy_request_frame"),
            ],
        )

    def to_model_spec(self, *, data_snapshot_ref: str) -> object:
        """Project time semantics into the existing IR ModelSpec surface."""

        from polisyos.ir.model_layer.model_spec import ModelSpec

        return ModelSpec(
            model_id=_slug_id(
                f"model_{self.design_problem_id}",
                fallback="model_design_problem",
            ),
            data_snapshot_ref=data_snapshot_ref,
            time_semantics=self.jurisdiction_time.time_semantics,
            description=f"ModelSpec projection for {self.design_problem_id}.",
            labels=["design_problem_projection"],
            notes=[self._projection_note(owner="model_spec")],
        )

    def to_workspace_intent(self) -> dict[str, Any]:
        """Project to the current workspace adapter's internal intent facts."""

        lever = self.candidate_lever_space.candidate_levers[0]
        intent: dict[str, Any] = {
            "design_problem_id": self.design_problem_id,
            "policy_question": self.problem_statement,
            "jurisdiction": self.jurisdiction_time.region,
            "causal_variables": [
                lever.target_slot,
                self.outcome_of_interest.target_variable,
            ],
            "outcome_of_interest": self.outcome_of_interest.model_dump(mode="json"),
            "candidate_lever_space": self.candidate_lever_space.model_dump(mode="json"),
            "evidence_acquisition_needs": self.evidence_acquisition_needs.model_dump(mode="json"),
            "verification_required": bool(self.runtime_hints.get("verification_required")),
        }
        for key in (
            "observational_data_ref",
            "force_counterexample",
            "upper_bound",
            "random_seed",
            "causal_method_fqn",
        ):
            if key in self.runtime_hints:
                intent[key] = self.runtime_hints[key]
        return intent


def _normalize_text(value: object) -> str:
    return " ".join(str(value or "").casefold().split())


def _slug_id(value: object, *, fallback: str) -> str:
    raw = str(value or "").casefold()
    chars = [char if char.isalnum() else "_" for char in raw]
    compact = "_".join(part for part in "".join(chars).split("_") if part)
    if not compact:
        compact = fallback
    if not compact[0].isalpha():
        compact = f"id_{compact}"
    return compact[:80]


def _domain_from_text(value: object) -> str:
    text = _normalize_text(value)
    if any(token in text for token in ("credit", "firm", "msme", "welfare")):
        return "social"
    if "health" in text:
        return "healthcare"
    if "education" in text:
        return "education"
    return "custom"


def _enum_value(enum_type: object, value: str, *, default: object) -> object:
    try:
        return enum_type(value)
    except ValueError:
        return default


__all__ = [
    "DESIGN_PROBLEM_CANDIDATE_ACQUISITION_RUNTIME_KEY",
    "DESIGN_PROBLEM_CURRENT_SCHEMA_VERSION",
    "DESIGN_PROBLEM_PROJECTION_SCHEMA_VERSION",
    "DESIGN_PROBLEM_SCHEMA_VERSION",
    "DESIGN_PROBLEM_V2_SCHEMA_VERSION",
    "DESIGN_PROBLEM_V3_SCHEMA_VERSION",
    "NL_COMPILER_CANDIDATE_ACQUISITION_FIELD",
    "AuthorityProfile",
    "CandidateAcquisitionCoordinateV1",
    "CandidateAcquisitionIntentEnvelopeV1",
    "CandidateAcquisitionIntentV1",
    "CandidateAcquisitionTimeRoleV1",
    "CandidateLever",
    "CandidateLeverSpace",
    "DesignConstraint",
    "DesignObjective",
    "DesignProblem",
    "DesignProblemAuthorityError",
    "DesignStakeholder",
    "EvidenceAcquisitionNeeds",
    "EvidenceNeed",
    "JurisdictionTimeSemantics",
    "NLProvenance",
    "OutcomeOfInterest",
]
