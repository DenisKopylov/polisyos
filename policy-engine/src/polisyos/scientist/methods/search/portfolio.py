"""Public search portfolio module API."""

from __future__ import annotations

import itertools
import math
import random
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)

from polisyos.core import canon
from polisyos.core.contracts import SelectedArtifactRef
from polisyos.core.resources import (
    decode_exact_count,
    encode_exact_count,
    subset_count,
    subset_positions,
)
from polisyos.ir.loading.portfolio import PolicyPortfolio, PortfolioBenefitValidationError

if TYPE_CHECKING:
    from polisyos.core.artifacts import (
        ArtifactRef,
        ArtifactStore,
        CoreJSONArtifactBoundedMemberReader,
        CoreJsonReadLimits,
    )
    from polisyos.scientist.methods.search.portfolio_paid import PortfolioPaidEvaluationOwner
    from polisyos.scientist.methods.search.portfolio_resolution import ResolvedPortfolioView


class PortfolioSearchMode(str, Enum):
    """Portfolio search mode public type."""

    ENUMERATE = "enumerate"
    SAMPLE = "sample"
    GREEDY = "greedy"


@dataclass(frozen=True, slots=True)
class PortfolioSearchProfile:
    """Operation-owner default for one bounded portfolio search.

    A caller can explicitly choose another positive traversal limit. This is an
    operational budget, not evidence that a larger search is affordable or that
    its results are authoritative.
    """

    profile_id: str = "legacy"
    version: str = "1.0"
    enumeration_limit: int = 10_000

    def __post_init__(self) -> None:
        if any(
            not isinstance(value, str) or not value.strip() or value != value.strip()
            for value in (self.profile_id, self.version)
        ):
            raise ValueError("portfolio search profile identity is invalid")
        if type(self.enumeration_limit) is not int or self.enumeration_limit < 1:
            raise ValueError("portfolio enumeration_limit must be a positive integer")


DEFAULT_PORTFOLIO_SEARCH_PROFILE = PortfolioSearchProfile()


def _selected_enumeration_limit(profile: PortfolioSearchProfile, requested: int | None) -> int:
    """Resolve one owner-selected page budget without claiming a platform ceiling."""
    if not isinstance(profile, PortfolioSearchProfile):
        raise TypeError("portfolio search requires an owner-selected profile")
    value = profile.enumeration_limit if requested is None else requested
    if type(value) is not int or value < 1:
        raise ValueError("portfolio enumeration_limit must be a positive integer")
    return value


PortfolioCoverageReason = Literal[
    "sampling_requested",
    "greedy_requested",
    "enumeration_limit_exceeded",
    "combination_limit_exceeded",
    "parameter_grid_empty",
    "parameter_grid_limit_exceeded",
    "portfolio_cost_evidence_missing",
    "portfolio_policy_references_unresolved",
    "portfolio_roster_not_established",
    "portfolio_required_set_not_feasible",
    "portfolio_definition_changed",
    "portfolio_benefit_basis_incomplete",
    "portfolio_benefit_basis_foreign",
    "portfolio_benefit_values_invalid",
    "portfolio_benefit_total_nonfinite",
    "coverage_not_recorded",
    "prior_results_not_reconciled",
    "portfolio_combination_feasibility_unknown",
    "evaluation_provenance_not_established",
]


class PortfolioSearchUnsupportedError(ValueError):
    """Refuse a portfolio search whose inputs cannot support its result."""

    def __init__(self, reasons: tuple[PortfolioCoverageReason, ...]) -> None:
        if not reasons:
            raise ValueError("portfolio search refusal requires a reason")
        self.reasons = reasons
        super().__init__("portfolio search unsupported: " + ", ".join(reasons))


class _PortfolioEnumerationLimitExceeded(ValueError):
    """The number of combinations inspected exceeded the configured limit."""


@dataclass(frozen=True)
class PortfolioCombination:
    """Portfolio combination public type."""

    active_policy_ids: frozenset[str]
    parameter_overrides: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)

    @property
    def combination_key(self) -> str:
        """Return a stable descriptor key; evaluations need a separate basis key."""
        policy_key = "|".join(sorted(self.active_policy_ids))
        if not self.parameter_overrides:
            return policy_key
        overrides = {
            policy_id: {parameter_id: value for parameter_id, value in sorted(parameters.items())}
            for policy_id, parameters in sorted(self.parameter_overrides.items())
        }
        payload = {
            "active_policy_ids": sorted(self.active_policy_ids),
            "parameter_overrides": overrides,
        }
        digest = canon.content_hash(
            canon.to_canonical_bytes(payload, canon.CanonSpec(forbid_floats=False)),
            prefix=True,
        )
        return f"{policy_key}#{digest}"


@dataclass(frozen=True)
class PortfolioEvaluationResult:
    """Portfolio evaluation result data model."""

    combination: PortfolioCombination
    objective_value: float
    metrics: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if isinstance(self.objective_value, bool):
            raise ValueError("portfolio objective_value must be a finite number")
        try:
            value = float(self.objective_value)
        except (OverflowError, TypeError, ValueError) as exc:
            raise ValueError("portfolio objective_value must be a finite number") from exc
        if not math.isfinite(value):
            raise ValueError("portfolio objective_value must be a finite number")
        object.__setattr__(self, "objective_value", value)


def _evaluate_combination(
    selected: PortfolioCombination,
    evaluator: Callable[[PortfolioCombination], PortfolioEvaluationResult],
) -> PortfolioEvaluationResult:
    """Keep an evaluator's mutable grid view separate from the selected candidate."""
    result = evaluator(deepcopy(selected))
    if (
        not isinstance(result, PortfolioEvaluationResult)
        or not isinstance(result.combination, PortfolioCombination)
        or result.combination.active_policy_ids != selected.active_policy_ids
        or result.combination.combination_key != selected.combination_key
    ):
        raise ValueError("portfolio evaluator combination mismatch")
    return PortfolioEvaluationResult(
        combination=selected,
        objective_value=result.objective_value,
        metrics=result.metrics,
    )


@dataclass(frozen=True)
class PortfolioSweepConfig:
    """Portfolio sweep config data model.

    ``caller_asserted_pure`` is an unverified caller declaration. It does not
    establish idempotence, prevent payment, or settle an unknown prior attempt.
    Side-effecting evaluators require a separate durable operation owner.
    """

    portfolio: PolicyPortfolio | ResolvedPortfolioView
    combination_mode: PortfolioSearchMode = PortfolioSearchMode.ENUMERATE
    max_combinations: int = 100
    enumeration_limit: int | None = None
    parameter_grid: Mapping[str, list[Any]] | None = None
    base_benefits: Mapping[str, float] | None = None
    evaluation_basis: str | None = None
    evaluation_context: Mapping[str, Any] | None = None
    evaluation_execution: Literal[
        "not_established", "caller_asserted_pure", "durable_paid_owner"
    ] = "not_established"
    search_profile: PortfolioSearchProfile = DEFAULT_PORTFOLIO_SEARCH_PROFILE
    paid_owner_ref: SelectedArtifactRef | None = None

    def __post_init__(self) -> None:
        if type(self.max_combinations) is not int or self.max_combinations < 1:
            raise ValueError("portfolio max_combinations must be a positive integer")
        _selected_enumeration_limit(self.search_profile, self.enumeration_limit)
        if self.evaluation_basis is not None and (
            not isinstance(self.evaluation_basis, str) or not self.evaluation_basis.strip()
        ):
            raise ValueError("portfolio evaluation_basis must be a nonempty identifier")
        if self.evaluation_execution not in (
            "not_established",
            "caller_asserted_pure",
            "durable_paid_owner",
        ):
            raise ValueError("portfolio evaluation execution is invalid")
        if (self.evaluation_execution == "durable_paid_owner") != (self.paid_owner_ref is not None):
            raise ValueError("portfolio paid execution requires its exact owner binding")
        if self.paid_owner_ref is not None and type(self.paid_owner_ref) is not SelectedArtifactRef:
            raise TypeError("portfolio paid owner binding must select an exact artifact")

    @property
    def applied_enumeration_limit(self) -> int:
        """Return the resolved limit selected for this operation."""
        return _selected_enumeration_limit(self.search_profile, self.enumeration_limit)


@dataclass(frozen=True)
class PortfolioSearchCursor:
    """Next deterministic subset and its selected portfolio and evaluation basis.

    The cursor is a continuation coordinate, not evidence that earlier evaluations
    were performed or that an objective measures the real policy effect.
    """

    space_fingerprint: str
    evaluation_basis: str | None
    next_index: int


@dataclass(frozen=True)
class PortfolioEnumerationPage:
    """A bounded deterministic traversal through the selected subset space."""

    combinations: tuple[PortfolioCombination, ...]
    inspected: int
    start_index: int
    next_index: int | None
    total_subsets: int
    unresolved_combinations: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class PortfolioSweepReport:
    """Portfolio sweep result with explicit coverage of its selected finite space."""

    total_evaluations: int
    best_result: PortfolioEvaluationResult | None
    all_results: tuple[PortfolioEvaluationResult, ...]
    candidate_best_result: PortfolioEvaluationResult | None = None
    # Candidate rows may be supplied without evidence of execution.
    reported_evaluation_count: int | None = None
    verified_evaluation_count: int = 0
    replayed_evaluation_count: int = 0
    coverage: Literal["complete_selected_space", "open_selected_space"] = "open_selected_space"
    coverage_reasons: tuple[PortfolioCoverageReason, ...] = ("coverage_not_recorded",)
    searched_combinations: int = 0
    # An optional policy can introduce extra axes only when it is active.
    # A single factor is undefined if selected combinations differ in size.
    parameter_variants_per_combination: int | None = 0
    parameter_variant_counts: tuple[tuple[str, int], ...] = ()
    # Completeness describes traversal of the chosen finite space only.
    # It does not establish evaluator, benefit, or causal-model authority.
    evaluation_authority: Literal["not_established"] = "not_established"
    paid_charge_authority: Literal["not_established"] = "not_established"
    effect_safety: Literal["not_established"] = "not_established"
    evaluation_execution: Literal[
        "not_established", "caller_asserted_pure", "durable_paid_owner"
    ] = "not_established"
    paid_owner_ref: SelectedArtifactRef | None = None
    search_profile_id: str | None = None
    search_profile_version: str | None = None
    search_profile_default_limit: int | None = None
    applied_enumeration_limit: int | None = None
    search_profile_provenance: Literal["consumer_asserted", "not_established"] = "not_established"
    enumeration_coverage: Literal["complete_selected_space", "open_selected_space"] | None = None
    joint_effect_coverage: Literal["not_applicable", "not_established"] = "not_established"
    space_fingerprint: str | None = None
    evaluation_basis: str | None = None
    start_index: int = 0
    next_cursor: PortfolioSearchCursor | None = None
    inspected_subsets: int = 0
    total_subsets: int | None = None
    unresolved_combinations: tuple[tuple[str, str], ...] = ()
    unresolved_count: int = 0
    details_retained: bool = True


class PortfolioSearchResults(list[PortfolioEvaluationResult]):
    """Historical list view with the actual bounded-search report attached."""

    def __init__(self, report: PortfolioSweepReport) -> None:
        super().__init__(report.all_results)
        self.report = report
        self.checkpoint_ref: ArtifactRef | None = None


class PortfolioCheckpointWriteError(RuntimeError):
    """An evaluated candidate page could not be persisted without data loss."""

    def __init__(self, report: PortfolioSweepReport) -> None:
        self.report = report
        super().__init__("portfolio page persistence failed after evaluation")


class _StoredPortfolioResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    active_policy_ids: list[str]
    parameter_overrides: dict[str, dict[str, Any]]
    objective_value: float = Field(strict=True, allow_inf_nan=False)
    metrics: dict[str, Any]


class _StoredPortfolioCount(BaseModel):
    model_config = ConfigDict(extra="forbid")

    combination_key: str
    count: int = Field(ge=0, strict=True)


class _StoredPortfolioIssue(BaseModel):
    model_config = ConfigDict(extra="forbid")

    combination_key: str
    reason: str = Field(min_length=1)


class _StoredPortfolioProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    profile_id: str = Field(min_length=1)
    version: str = Field(min_length=1)
    default_limit: int = Field(ge=1)
    applied_limit: int = Field(ge=1)
    provenance: Literal["consumer_asserted"] = "consumer_asserted"

    @field_validator("profile_id", "version")
    @classmethod
    def _check_identity(cls, value: str) -> str:
        if not value.strip() or value != value.strip():
            raise ValueError("portfolio search profile identity is invalid")
        return value


class _StoredPortfolioPage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1.0.0", "1.1.0", "1.2.0", "1.3.0"] = "1.0.0"
    space_fingerprint: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    evaluation_basis: str = Field(min_length=1)
    evaluation_execution: Literal["caller_asserted_pure", "durable_paid_owner"]
    paid_owner_ref: SelectedArtifactRef | None = None
    start_index: StrictInt | StrictStr
    next_index: StrictInt | StrictStr | None = None
    inspected_subsets: StrictInt | StrictStr
    total_subsets: StrictInt | StrictStr
    searched_combinations: int = Field(ge=0, strict=True)
    coverage: Literal["complete_selected_space", "open_selected_space"]
    coverage_reasons: list[PortfolioCoverageReason]
    joint_effect_coverage: Literal["not_applicable", "not_established"]
    parameter_variant_counts: list[_StoredPortfolioCount]
    unresolved_combinations: list[_StoredPortfolioIssue]
    results: list[_StoredPortfolioResult]
    search_profile: _StoredPortfolioProfile | None = None

    @model_validator(mode="after")
    def _validate_versioned_counts_and_owner(self) -> _StoredPortfolioPage:
        """Keep historical integer pages readable and require canonical wide counts."""
        counts = (self.start_index, self.inspected_subsets, self.total_subsets)
        if self.next_index is not None:
            counts = (*counts, self.next_index)
        if self.schema_version == "1.3.0":
            try:
                for value in counts:
                    decode_exact_count(value)
            except ValueError as exc:
                raise ValueError("portfolio wide page count is not canonical") from exc
        elif any(type(value) is not int or value < 0 for value in counts):
            raise ValueError("historical portfolio page counts must be JSON integers")

        has_profile = self.search_profile is not None
        has_paid_owner = self.paid_owner_ref is not None
        is_paid = self.evaluation_execution == "durable_paid_owner"
        if self.schema_version == "1.0.0" and (has_profile or has_paid_owner or is_paid):
            raise ValueError("portfolio page legacy schema relation mismatch")
        if self.schema_version == "1.1.0" and (not has_profile or has_paid_owner or is_paid):
            raise ValueError("portfolio page profile schema relation mismatch")
        if self.schema_version == "1.2.0" and (
            not has_profile or not has_paid_owner or not is_paid
        ):
            raise ValueError("portfolio page paid schema relation mismatch")
        if self.schema_version == "1.3.0" and (
            has_paid_owner != is_paid or (is_paid and not has_profile)
        ):
            raise ValueError("portfolio wide page execution schema relation mismatch")
        return self


def _stored_page_count(value: int | str, schema_version: str) -> int:
    """Normalize one validated page count to an exact Python integer."""
    if schema_version == "1.3.0":
        return decode_exact_count(value)
    if type(value) is not int or value < 0:
        raise ValueError("historical portfolio page counts must be JSON integers")
    return value


_PORTFOLIO_PAGE_KIND = "search.portfolio.evaluation_page"
_PORTFOLIO_PAGE_PRODUCER = "polisyos.scientist.methods.search.portfolio"


def save_portfolio_sweep_page(store: ArtifactStore, report: PortfolioSweepReport) -> ArtifactRef:
    """Persist a candidate page with its continuation and selected-space binding.

    The caller must retain the returned exact reference. Persisting it does not
    certify the supplied objective values, scientific model, or external facts.
    """
    from polisyos.core.artifacts import ProducerInfo, PutOptions, SchemaInfo

    if report.evaluation_execution not in ("caller_asserted_pure", "durable_paid_owner"):
        raise ValueError("portfolio page persistence requires a selected execution owner")
    if (report.evaluation_execution == "durable_paid_owner") != (report.paid_owner_ref is not None):
        raise ValueError("portfolio page paid owner binding mismatch")
    if not report.details_retained:
        raise ValueError("portfolio page persistence requires all page details")
    if report.space_fingerprint is None or report.evaluation_basis is None:
        raise ValueError("portfolio page persistence requires a bound evaluation basis")
    if report.total_subsets is None:
        raise ValueError("portfolio page persistence requires an enumeration page")
    if report.next_cursor is not None and (
        report.next_cursor.space_fingerprint != report.space_fingerprint
        or report.next_cursor.evaluation_basis != report.evaluation_basis
        or report.next_cursor.next_index != report.start_index + report.inspected_subsets
    ):
        raise ValueError("portfolio page continuation basis mismatch")
    profile_fields = (
        report.search_profile_id,
        report.search_profile_version,
        report.search_profile_default_limit,
        report.applied_enumeration_limit,
    )
    if any(value is not None for value in profile_fields) and any(
        value is None for value in profile_fields
    ):
        raise ValueError("portfolio page search profile is incomplete")
    profile = None
    if all(value is not None for value in profile_fields):
        if report.search_profile_provenance != "consumer_asserted":
            raise ValueError("portfolio page profile provenance is not established")
        profile = _StoredPortfolioProfile(
            profile_id=report.search_profile_id,
            version=report.search_profile_version,
            default_limit=report.search_profile_default_limit,
            applied_limit=report.applied_enumeration_limit,
        )
    if report.evaluation_execution == "durable_paid_owner" and profile is None:
        raise ValueError("portfolio paid page requires its search profile")
    wide_counts = any(
        isinstance(encode_exact_count(value), str)
        for value in (
            report.start_index,
            report.inspected_subsets,
            report.total_subsets,
            report.next_cursor.next_index if report.next_cursor is not None else 0,
        )
    )
    schema_version = (
        "1.3.0"
        if wide_counts
        else "1.2.0"
        if report.evaluation_execution == "durable_paid_owner"
        else "1.1.0"
        if profile is not None
        else "1.0.0"
    )
    start_index = encode_exact_count(report.start_index) if wide_counts else report.start_index
    next_index = (
        encode_exact_count(report.next_cursor.next_index)
        if wide_counts and report.next_cursor is not None
        else report.next_cursor.next_index
        if report.next_cursor is not None
        else None
    )
    inspected_subsets = (
        encode_exact_count(report.inspected_subsets) if wide_counts else report.inspected_subsets
    )
    total_subsets = (
        encode_exact_count(report.total_subsets) if wide_counts else report.total_subsets
    )
    dto = _StoredPortfolioPage(
        schema_version=schema_version,
        space_fingerprint=report.space_fingerprint,
        evaluation_basis=report.evaluation_basis,
        evaluation_execution=report.evaluation_execution,
        paid_owner_ref=report.paid_owner_ref,
        start_index=start_index,
        next_index=next_index,
        inspected_subsets=inspected_subsets,
        total_subsets=total_subsets,
        searched_combinations=report.searched_combinations,
        coverage=report.coverage,
        coverage_reasons=list(report.coverage_reasons),
        joint_effect_coverage=report.joint_effect_coverage,
        parameter_variant_counts=[
            _StoredPortfolioCount(combination_key=key, count=count)
            for key, count in report.parameter_variant_counts
        ],
        unresolved_combinations=[
            _StoredPortfolioIssue(combination_key=key, reason=reason)
            for key, reason in report.unresolved_combinations
        ],
        results=[
            _StoredPortfolioResult(
                active_policy_ids=sorted(row.combination.active_policy_ids),
                parameter_overrides=deepcopy(dict(row.combination.parameter_overrides)),
                objective_value=row.objective_value,
                metrics=deepcopy(dict(row.metrics)),
            )
            for row in report.all_results
        ],
        search_profile=profile,
    )
    return store.put_json(
        dto.model_dump(mode="json", exclude_none=True),
        PutOptions(
            kind=_PORTFOLIO_PAGE_KIND,
            media_type="application/json",
            schema=SchemaInfo(name=_PORTFOLIO_PAGE_KIND, version=schema_version),
            producer=ProducerInfo(component=_PORTFOLIO_PAGE_PRODUCER, version=schema_version),
        ),
        canon_spec=canon.CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )


def read_portfolio_sweep_page(
    store: CoreJSONArtifactBoundedMemberReader,
    ref: ArtifactRef,
    *,
    limits: CoreJsonReadLimits,
) -> PortfolioSweepReport:
    """Read an exact CAS page under the caller's resolved reading limits."""
    from polisyos.core.artifacts import read_core_json_artifact_bounded

    if (
        ref.kind != _PORTFOLIO_PAGE_KIND
        or ref.media_type != "application/json"
        or ref.manifest_profile_sha256 is None
    ):
        raise ValueError("portfolio page requires its exact selected manifest")
    read = read_core_json_artifact_bounded(store, ref, limits=limits)
    manifest = read.manifest
    if (
        manifest.kind != _PORTFOLIO_PAGE_KIND
        or manifest.media_type != "application/json"
        or manifest.artifact_schema is None
        or manifest.artifact_schema.name != _PORTFOLIO_PAGE_KIND
        or manifest.artifact_schema.version not in ("1.0.0", "1.1.0", "1.2.0", "1.3.0")
        or manifest.producer is None
        or str(manifest.producer.component) != _PORTFOLIO_PAGE_PRODUCER
        or manifest.producer.version != manifest.artifact_schema.version
    ):
        raise ValueError("portfolio page manifest mismatch")
    page = _StoredPortfolioPage.model_validate(read.value)
    if page.schema_version != manifest.artifact_schema.version:
        raise ValueError("portfolio page profile schema mismatch")
    start_index = _stored_page_count(page.start_index, page.schema_version)
    next_index = (
        _stored_page_count(page.next_index, page.schema_version)
        if page.next_index is not None
        else None
    )
    inspected_subsets = _stored_page_count(page.inspected_subsets, page.schema_version)
    total_subsets = _stored_page_count(page.total_subsets, page.schema_version)
    end = start_index + inspected_subsets
    if end > total_subsets or (next_index is not None and next_index != end):
        raise ValueError("portfolio page continuation is inconsistent")
    results = tuple(
        PortfolioEvaluationResult(
            combination=PortfolioCombination(
                active_policy_ids=frozenset(row.active_policy_ids),
                parameter_overrides=deepcopy(row.parameter_overrides),
            ),
            objective_value=row.objective_value,
            metrics=deepcopy(row.metrics),
        )
        for row in page.results
    )
    counts = tuple((row.combination_key, row.count) for row in page.parameter_variant_counts)
    factors = {count for _, count in counts}
    return PortfolioSweepReport(
        total_evaluations=0,
        best_result=None,
        candidate_best_result=max(results, key=lambda item: item.objective_value)
        if results
        else None,
        all_results=results,
        reported_evaluation_count=len(results),
        # A stored producer claim cannot establish that its own page covers the
        # selected set. The search owner independently reconciles the cells.
        coverage="open_selected_space",
        coverage_reasons=tuple(dict.fromkeys(("coverage_not_recorded", *page.coverage_reasons))),
        searched_combinations=page.searched_combinations,
        parameter_variants_per_combination=next(iter(factors)) if len(factors) == 1 else None,
        parameter_variant_counts=counts,
        joint_effect_coverage=page.joint_effect_coverage,
        space_fingerprint=page.space_fingerprint,
        evaluation_basis=page.evaluation_basis,
        evaluation_execution=page.evaluation_execution,
        paid_owner_ref=page.paid_owner_ref,
        search_profile_id=page.search_profile.profile_id if page.search_profile else None,
        search_profile_version=page.search_profile.version if page.search_profile else None,
        search_profile_default_limit=page.search_profile.default_limit
        if page.search_profile
        else None,
        applied_enumeration_limit=page.search_profile.applied_limit
        if page.search_profile
        else None,
        search_profile_provenance=(
            "consumer_asserted" if page.search_profile is not None else "not_established"
        ),
        start_index=start_index,
        next_cursor=(
            PortfolioSearchCursor(page.space_fingerprint, page.evaluation_basis, next_index)
            if next_index is not None
            else None
        ),
        inspected_subsets=inspected_subsets,
        total_subsets=total_subsets,
        unresolved_combinations=tuple(
            (row.combination_key, row.reason) for row in page.unresolved_combinations
        ),
        unresolved_count=len(page.unresolved_combinations),
    )


class PortfolioSearchSpace:
    """Combinatorial search space over policy activation choices."""

    def __init__(
        self,
        portfolio: PolicyPortfolio | ResolvedPortfolioView,
        *,
        enumeration_limit: int | None = None,
        search_profile: PortfolioSearchProfile = DEFAULT_PORTFOLIO_SEARCH_PROFILE,
    ) -> None:
        from polisyos.scientist.methods.search.portfolio_resolution import ResolvedPortfolioView

        self.portfolio = portfolio
        self.enumeration_limit = _selected_enumeration_limit(search_profile, enumeration_limit)
        self._portfolio_state = deepcopy(portfolio.model_dump(mode="python"))
        if isinstance(portfolio, ResolvedPortfolioView):
            if not portfolio.verify_current():
                raise PortfolioSearchUnsupportedError(("portfolio_definition_changed",))
        else:
            try:
                PolicyPortfolio.model_validate(self._portfolio_state)
            except (TypeError, ValueError) as exc:
                raise ValueError("portfolio definition is invalid") from exc
        self._all_ids = list(portfolio.policy_ids)
        self._required = set(portfolio.required_policies)
        self._excluded = {frozenset(pair) for pair in portfolio.excluded_pairs}
        self._optional = [
            policy_id for policy_id in self._all_ids if policy_id not in self._required
        ]

    @property
    def unsupported_reasons(self) -> tuple[PortfolioCoverageReason, ...]:
        """Return limitations that prevent an evidence-backed portfolio search."""
        if self._definition_changed():
            return ("portfolio_definition_changed",)
        reasons: list[PortfolioCoverageReason] = []
        if not self._all_ids and not self.portfolio.policy_refs:
            reasons.append("portfolio_roster_not_established")
        if self.portfolio.total_budget_constraint is not None:
            reasons.append("portfolio_cost_evidence_missing")
        if self.portfolio.policy_refs:
            reasons.append("portfolio_policy_references_unresolved")
        required_is_valid = (
            self._required <= set(self._all_ids)
            and (
                self.portfolio.max_active_policies is None
                or len(self._required) <= self.portfolio.max_active_policies
            )
            and not any(pair <= self._required for pair in self._excluded)
        )
        if not self.portfolio.policy_refs and not required_is_valid:
            reasons.append("portfolio_required_set_not_feasible")
        return tuple(reasons)

    def _definition_changed(self) -> bool:
        from polisyos.scientist.methods.search.portfolio_resolution import ResolvedPortfolioView

        if (
            isinstance(self.portfolio, ResolvedPortfolioView)
            and not self.portfolio.verify_current()
        ):
            return True
        return self.portfolio.model_dump(mode="python") != self._portfolio_state

    def _benefit_basis_reasons(
        self, base_benefits: Mapping[str, float]
    ) -> tuple[PortfolioCoverageReason, ...]:
        policy_ids = set(self._all_ids)
        reasons: list[PortfolioCoverageReason] = []
        if set(base_benefits) - policy_ids:
            reasons.append("portfolio_benefit_basis_foreign")
        if policy_ids - set(base_benefits):
            reasons.append("portfolio_benefit_basis_incomplete")
        if not reasons:
            try:
                self.portfolio.normalize_benefit_basis(base_benefits)
            except PortfolioBenefitValidationError as exc:
                reasons.append(exc.reason)
        return tuple(reasons)

    def _require_searchable(self) -> None:
        reasons = self.unsupported_reasons
        if reasons:
            raise PortfolioSearchUnsupportedError(reasons)

    def enumerate_page(
        self,
        *,
        start_index: int = 0,
        max_combinations: int,
        inspection_limit: int | None = None,
    ) -> PortfolioEnumerationPage:
        """Inspect a bounded range of combinations in deterministic cardinality order.

        The index counts all subsets before feasibility filtering. Consequently a
        resumed page never depends on the number of rejected combinations or on
        an earlier page remaining in memory. It does not establish evaluator or
        causal-model validity.

        Args:
            start_index: Inclusive subset position, including infeasible subsets.
            max_combinations: Maximum feasible combinations returned by this page.
            inspection_limit: Maximum subsets examined, including infeasible ones.

        Returns:
            A page with the exact next position and the selected-space denominator.
        """
        self._require_searchable()
        if type(start_index) is not int or start_index < 0:
            raise ValueError("portfolio start_index must be a nonnegative integer")
        if type(max_combinations) is not int or max_combinations < 1:
            raise ValueError("portfolio max_combinations must be a positive integer")
        if inspection_limit is None:
            inspection_limit = self.enumeration_limit
        if type(inspection_limit) is not int or inspection_limit < 1:
            raise ValueError("portfolio inspection_limit must be a positive integer")

        max_optional = len(self._optional)
        if self.portfolio.max_active_policies is not None:
            max_optional = min(
                max_optional, self.portfolio.max_active_policies - len(self._required)
            )
        total = subset_count(len(self._optional), max_size=max_optional)
        if start_index > total:
            raise ValueError("portfolio continuation is outside the selected space")

        def combination_at(ordinal: int) -> set[str]:
            # Random access avoids materializing cardinalities or earlier subsets.
            positions = subset_positions(len(self._optional), ordinal, max_size=max_optional)
            return self._required | {self._optional[position] for position in positions}

        combinations: list[PortfolioCombination] = []
        unresolved: list[tuple[str, str]] = []
        inspected = 0
        index = start_index
        while index < total and inspected < inspection_limit:
            active = combination_at(index)
            try:
                valid = self._is_valid(active)
            except PortfolioSearchUnsupportedError as exc:
                if exc.reasons != ("portfolio_combination_feasibility_unknown",):
                    raise
                assessment = self.portfolio.assess_combination(active)
                unresolved.append(
                    (
                        PortfolioCombination(frozenset(active)).combination_key,
                        assessment.reason or "feasibility_not_established",
                    )
                )
                valid = False
            if valid:
                if len(combinations) == max_combinations:
                    break
                combinations.append(PortfolioCombination(active_policy_ids=frozenset(active)))
            inspected += 1
            index += 1
        self._require_searchable()
        return PortfolioEnumerationPage(
            combinations=tuple(combinations),
            inspected=inspected,
            start_index=start_index,
            next_index=index if index < total else None,
            total_subsets=total,
            unresolved_combinations=tuple(unresolved),
        )

    def enumerate_combinations(self) -> list[PortfolioCombination]:
        self._require_searchable()
        max_optional = len(self._optional)
        if self.portfolio.max_active_policies is not None:
            max_optional = min(
                max_optional,
                self.portfolio.max_active_policies - len(self._required),
            )

        combinations: list[PortfolioCombination] = []
        inspected = 0
        for cardinality in range(max_optional + 1):
            for subset in itertools.combinations(self._optional, cardinality):
                if inspected >= self.enumeration_limit:
                    raise _PortfolioEnumerationLimitExceeded(
                        "portfolio combination count exceeded enumeration limit; "
                        "switch to sample mode or increase limit"
                    )
                inspected += 1
                active = self._required | set(subset)
                if not self._is_valid(active):
                    continue
                combinations.append(PortfolioCombination(active_policy_ids=frozenset(active)))
        self._require_searchable()
        return combinations

    def sample_combinations(
        self,
        n: int,
        *,
        rng_seed: int = 42,
    ) -> list[PortfolioCombination]:
        self._require_searchable()
        n = max(1, int(n))
        rng = random.Random(rng_seed)

        if len(self._optional) <= 15:
            try:
                all_combinations = self.enumerate_combinations()
            except _PortfolioEnumerationLimitExceeded:
                pass
            else:
                if len(all_combinations) <= n:
                    self._require_searchable()
                    return all_combinations
                rng.shuffle(all_combinations)
                self._require_searchable()
                return all_combinations[:n]

        sampled: dict[str, PortfolioCombination] = {}
        attempts = 0
        max_attempts = max(n * 50, 100)

        while len(sampled) < n and attempts < max_attempts:
            attempts += 1
            active = set(self._required)
            for policy_id in self._optional:
                if rng.random() < 0.5:
                    active.add(policy_id)
            if not self._is_valid(active):
                continue
            combination = PortfolioCombination(active_policy_ids=frozenset(active))
            sampled[combination.combination_key] = combination

        self._require_searchable()
        return list(sampled.values())

    def greedy_combinations(
        self,
        *,
        base_benefits: Mapping[str, float],
        max_combinations: int,
    ) -> list[PortfolioCombination]:
        self._require_searchable()
        benefit_basis = dict(base_benefits)
        benefit_reasons = self._benefit_basis_reasons(benefit_basis)
        if benefit_reasons:
            raise PortfolioSearchUnsupportedError(benefit_reasons)
        max_combinations = max(1, int(max_combinations))
        active = set(self._required)
        if not self._is_valid(active):
            raise PortfolioSearchUnsupportedError(("portfolio_required_set_not_feasible",))

        def score(active_ids: set[str]) -> float:
            try:
                return self.portfolio.total_benefit(benefit_basis, active_policy_ids=active_ids)
            except PortfolioBenefitValidationError as exc:
                self._require_searchable()
                raise PortfolioSearchUnsupportedError((exc.reason,)) from exc

        # Even a required-only portfolio or a one-cell budget must pass scoring.
        score(active)
        yielded: list[PortfolioCombination] = [
            PortfolioCombination(active_policy_ids=frozenset(active))
        ]

        remaining = [policy_id for policy_id in self._optional if policy_id not in active]
        while remaining and len(yielded) < max_combinations:
            best_policy: str | None = None
            best_score = float("-inf")

            for candidate in remaining:
                candidate_active = set(active)
                candidate_active.add(candidate)
                if not self._is_valid(candidate_active):
                    continue
                # The baseline is common to every extension. Comparing proposed
                # totals directly avoids overflow in subtraction.
                proposed = score(candidate_active)
                if proposed > best_score:
                    best_score = proposed
                    best_policy = candidate

            if best_policy is None:
                break
            active.add(best_policy)
            remaining.remove(best_policy)
            yielded.append(PortfolioCombination(active_policy_ids=frozenset(active)))

        self._require_searchable()
        return yielded[:max_combinations]

    def _is_valid(self, active: set[str]) -> bool:
        assessment = self.portfolio.assess_combination(active)
        if assessment.status == "not_established":
            raise PortfolioSearchUnsupportedError(("portfolio_combination_feasibility_unknown",))
        if assessment.status != "valid":
            return False
        for pair in self._excluded:
            if pair.issubset(active):
                return False
        return True


class PortfolioSweep:
    """Two-level sweep over portfolio combinations and optional parameter grid."""

    def __init__(self, config: PortfolioSweepConfig) -> None:
        self.config = config

    def _open_report(
        self,
        reasons: tuple[PortfolioCoverageReason, ...],
    ) -> PortfolioSweepReport:
        return PortfolioSweepReport(
            total_evaluations=0,
            best_result=None,
            all_results=(),
            coverage="open_selected_space",
            coverage_reasons=reasons,
            searched_combinations=0,
            parameter_variants_per_combination=None,
            parameter_variant_counts=(),
            evaluation_execution=self.config.evaluation_execution,
            paid_owner_ref=self.config.paid_owner_ref,
            search_profile_id=self.config.search_profile.profile_id,
            search_profile_version=self.config.search_profile.version,
            search_profile_default_limit=self.config.search_profile.enumeration_limit,
            applied_enumeration_limit=self.config.applied_enumeration_limit,
            search_profile_provenance="consumer_asserted",
        )

    def run(
        self,
        evaluator: Callable[[PortfolioCombination], PortfolioEvaluationResult],
        *,
        continuation: PortfolioSearchCursor | None = None,
        paid_owner: PortfolioPaidEvaluationOwner | None = None,
    ) -> PortfolioSweepReport:
        """Evaluate a bounded page without claiming the validity of its evaluator.

        A continuation avoids evaluating subsets from the preceding completed
        page. Separate page results require reconciliation. Caller-asserted
        purity does not establish that a paid or external operation is safe to
        repeat after a process failure. A selected paid owner reopens each
        settled cell or refuses an unresolved attempt before calling again.
        This does not verify the callback's external sends or provider charges.
        """
        from polisyos.scientist.methods.search.portfolio_paid import PortfolioPaidEvaluationOwner

        if self.config.evaluation_execution == "durable_paid_owner":
            if (
                type(paid_owner) is not PortfolioPaidEvaluationOwner
                or paid_owner.binding_ref != self.config.paid_owner_ref
                or self.config.evaluation_basis is None
                or self.config.combination_mode is not PortfolioSearchMode.ENUMERATE
            ):
                raise ValueError("portfolio paid execution requires its selected durable owner")
        elif paid_owner is not None:
            raise ValueError("portfolio paid owner requires durable execution mode")
        search_space = PortfolioSearchSpace(
            self.config.portfolio, enumeration_limit=self.config.applied_enumeration_limit
        )
        unsupported = search_space.unsupported_reasons
        benefit_basis = (
            None if self.config.base_benefits is None else deepcopy(dict(self.config.base_benefits))
        )
        if self.config.combination_mode is PortfolioSearchMode.GREEDY:
            benefit_reasons = (
                ("portfolio_benefit_basis_incomplete",)
                if benefit_basis is None and search_space._all_ids
                else search_space._benefit_basis_reasons(benefit_basis or {})
            )
            unsupported = (*unsupported, *benefit_reasons)
        if unsupported:
            return self._open_report(unsupported)
        reasons: list[PortfolioCoverageReason] = []
        page: PortfolioEnumerationPage | None = None
        search_fingerprint: str | None = None
        start_index = 0

        if self.config.combination_mode is PortfolioSearchMode.ENUMERATE:
            search_fingerprint = self._space_fingerprint()
            if continuation is not None:
                if self.config.evaluation_execution not in (
                    "caller_asserted_pure",
                    "durable_paid_owner",
                ):
                    raise ValueError(
                        "portfolio continuation requires caller-asserted pure evaluation"
                    )
                if self.config.evaluation_basis is None:
                    raise ValueError("portfolio continuation requires an evaluation basis")
                if (
                    continuation.space_fingerprint != search_fingerprint
                    or continuation.evaluation_basis != self.config.evaluation_basis
                ):
                    raise ValueError("portfolio continuation basis mismatch")
                start_index = continuation.next_index
                if start_index:
                    reasons.append("prior_results_not_reconciled")
            page = search_space.enumerate_page(
                start_index=start_index,
                max_combinations=self.config.max_combinations,
                inspection_limit=self.config.applied_enumeration_limit,
            )
            combinations = list(page.combinations)
            if page.unresolved_combinations:
                reasons.append("portfolio_combination_feasibility_unknown")
            if page.next_index is not None:
                reasons.append(
                    "enumeration_limit_exceeded"
                    if page.inspected >= self.config.applied_enumeration_limit
                    else "combination_limit_exceeded"
                )
        elif self.config.combination_mode is PortfolioSearchMode.SAMPLE:
            if continuation is not None:
                raise ValueError("portfolio continuation requires enumeration mode")
            reasons.append("sampling_requested")
            combinations = search_space.sample_combinations(self.config.max_combinations)
        else:
            if continuation is not None:
                raise ValueError("portfolio continuation requires enumeration mode")
            reasons.append("greedy_requested")
            try:
                combinations = search_space.greedy_combinations(
                    base_benefits=benefit_basis or {},
                    max_combinations=self.config.max_combinations,
                )
            except PortfolioSearchUnsupportedError as exc:
                return self._open_report(exc.reasons)

        if len(combinations) > self.config.max_combinations:
            reasons.append("combination_limit_exceeded")
            combinations = combinations[: self.config.max_combinations]

        results: list[PortfolioEvaluationResult] = []
        grid = deepcopy(dict(self.config.parameter_grid or {}))
        for key, domain in grid.items():
            policy_id, _, param_id = key.partition(".")
            if policy_id not in self.config.portfolio.policy_ids or not param_id.strip():
                raise ValueError("portfolio parameter grid requires a known policy and parameter")
            # Check every value that can occur in this bounded expansion before
            # invoking any potentially paid evaluator. Identical entries do not
            # constitute independent parameter cells.
            selected_values = domain[: self.config.applied_enumeration_limit]
            identities = [
                canon.to_canonical_bytes(value, canon.CanonSpec(forbid_floats=False))
                for value in selected_values
            ]
            if len(identities) != len(set(identities)):
                raise ValueError("portfolio parameter grid repeats a selected cell")
        counts = []
        all_cells: set[str] = set()
        executed_count = 0
        replayed_count = 0
        for combination in combinations:
            active = {
                key: domain
                for key, domain in grid.items()
                if key.partition(".")[0] in combination.active_policy_ids
            }
            expanded, complete = self._expand_grid(
                active, limit=self.config.applied_enumeration_limit
            )
            if not complete and "parameter_grid_limit_exceeded" not in reasons:
                reasons.append("parameter_grid_limit_exceeded")
            if not expanded and "parameter_grid_empty" not in reasons:
                reasons.append("parameter_grid_empty")
            counts.append((combination.combination_key, len(expanded)))
            cells = set()
            for overrides in expanded:
                search_space._require_searchable()
                combo = PortfolioCombination(
                    active_policy_ids=combination.active_policy_ids,
                    parameter_overrides=overrides,
                )
                if combo.combination_key in cells or combo.combination_key in all_cells:
                    raise ValueError("portfolio parameter grid repeats a selected cell")
                cells.add(combo.combination_key)
                all_cells.add(combo.combination_key)

                def evaluate_selected(selected: PortfolioCombination) -> PortfolioEvaluationResult:
                    result = _evaluate_combination(selected, evaluator)
                    search_space._require_searchable()
                    if (
                        search_fingerprint is not None
                        and self._space_fingerprint() != search_fingerprint
                    ):
                        raise ValueError("portfolio evaluation basis changed during search")
                    return result

                if paid_owner is None:
                    result = evaluate_selected(combo)
                    executed_count += 1
                else:
                    if search_fingerprint is None or self.config.evaluation_basis is None:
                        raise ValueError("portfolio paid evaluation basis is not established")
                    result, created = paid_owner.evaluate_once(
                        combo,
                        space_fingerprint=search_fingerprint,
                        evaluation_basis=self.config.evaluation_basis,
                        evaluator=evaluate_selected,
                    )
                    executed_count += int(created)
                    replayed_count += int(not created)
                    search_space._require_searchable()
                    if self._space_fingerprint() != search_fingerprint:
                        raise ValueError("portfolio evaluation basis changed during search")
                results.append(result)

        search_space._require_searchable()
        factors = {count for _, count in counts}
        results.sort(key=lambda item: item.objective_value, reverse=True)
        best = results[0] if results else None
        return PortfolioSweepReport(
            total_evaluations=executed_count,
            best_result=best,
            all_results=tuple(results),
            reported_evaluation_count=len(results),
            replayed_evaluation_count=replayed_count,
            coverage="open_selected_space" if reasons else "complete_selected_space",
            coverage_reasons=tuple(reasons),
            searched_combinations=len(combinations),
            parameter_variants_per_combination=(next(iter(factors)) if len(factors) == 1 else None),
            parameter_variant_counts=tuple(counts),
            space_fingerprint=search_fingerprint,
            evaluation_basis=self.config.evaluation_basis,
            evaluation_execution=self.config.evaluation_execution,
            paid_owner_ref=self.config.paid_owner_ref,
            search_profile_id=self.config.search_profile.profile_id,
            search_profile_version=self.config.search_profile.version,
            search_profile_default_limit=self.config.search_profile.enumeration_limit,
            applied_enumeration_limit=self.config.applied_enumeration_limit,
            search_profile_provenance="consumer_asserted",
            start_index=start_index,
            next_cursor=(
                PortfolioSearchCursor(
                    space_fingerprint=search_fingerprint,
                    evaluation_basis=self.config.evaluation_basis,
                    next_index=page.next_index,
                )
                if page is not None
                and page.next_index is not None
                and search_fingerprint is not None
                and "parameter_grid_limit_exceeded" not in reasons
                and "parameter_grid_empty" not in reasons
                else None
            ),
            inspected_subsets=page.inspected if page else 0,
            total_subsets=page.total_subsets if page else None,
            unresolved_combinations=page.unresolved_combinations if page else (),
            unresolved_count=len(page.unresolved_combinations) if page else 0,
            joint_effect_coverage=self.config.portfolio.joint_effect_coverage(
                set(self.config.portfolio.policy_ids)
            ),
        )

    def _space_fingerprint(self) -> str:
        """Bind a continuation to the inputs that determine its logical space."""
        payload = {
            "order": "cardinality_lexicographic_v1",
            "portfolio": self.config.portfolio.model_dump(mode="json"),
            "parameter_grid": deepcopy(dict(self.config.parameter_grid or {})),
            "evaluation_basis": self.config.evaluation_basis,
            "evaluation_context": deepcopy(dict(self.config.evaluation_context or {})),
            "evaluation_execution": self.config.evaluation_execution,
        }
        if self.config.paid_owner_ref is not None:
            payload["paid_owner_ref"] = self.config.paid_owner_ref.model_dump(mode="json")
        return canon.content_hash(
            canon.to_canonical_bytes(payload, canon.CanonSpec(forbid_floats=False)),
            prefix=True,
        )

    def reconcile_pages(
        self, pages: Iterable[PortfolioSweepReport], *, retain_results: bool = True
    ) -> PortfolioSweepReport:
        """Recompute page coverage without re-running the supplied evaluator.

        This checks subset and parameter-cell membership, sequence, and the
        selected-space denominator. The returned coverage remains open and its
        reported result count is not a count of independently verified runs.
        Reconciliation does not establish the truth, provenance, authority, or
        numerical correctness of evaluations.

        Args:
            pages: Ordered candidate reports beginning at subset zero.
            retain_results: Keep all evaluation and per-combination details.
                If false, return only counters and a candidate best result.

        Returns:
            One candidate report over the reconciled pages.

        Raises:
            ValueError: A page is missing, changed, duplicated, or out of scope.
        """
        if self.config.combination_mode is not PortfolioSearchMode.ENUMERATE:
            raise ValueError("portfolio reconciliation requires enumeration mode")
        if self.config.evaluation_execution not in ("caller_asserted_pure", "durable_paid_owner"):
            raise ValueError("portfolio reconciliation requires a selected execution owner")
        if self.config.evaluation_basis is None:
            raise ValueError("portfolio reconciliation requires a basis and pages")
        if type(retain_results) is not bool:
            raise ValueError("portfolio retain_results must be a boolean")
        fingerprint = self._space_fingerprint()
        space = PortfolioSearchSpace(self.config.portfolio)
        grid = deepcopy(dict(self.config.parameter_grid or {}))
        next_index = 0
        results: list[PortfolioEvaluationResult] = []
        unresolved: list[tuple[str, str]] = []
        counts: list[tuple[str, int]] = []
        result_count = 0
        combination_count = 0
        unresolved_count = 0
        first_factor: int | None = None
        factors_differ = False
        candidate_best: PortfolioEvaluationResult | None = None
        last_page: PortfolioSweepReport | None = None
        total = None
        for page in pages:
            last_page = page
            if (
                page.space_fingerprint != fingerprint
                or page.evaluation_basis != self.config.evaluation_basis
                or page.evaluation_execution != self.config.evaluation_execution
                or page.paid_owner_ref != self.config.paid_owner_ref
                or page.start_index != next_index
                or page.inspected_subsets < 1
                or not page.details_retained
                or (
                    page.reported_evaluation_count
                    if page.reported_evaluation_count is not None
                    else page.total_evaluations
                )
                != len(page.all_results)
            ):
                raise ValueError("portfolio page basis or sequence mismatch")
            replay = space.enumerate_page(
                start_index=next_index,
                max_combinations=max(1, page.searched_combinations),
                inspection_limit=page.inspected_subsets,
            )
            if (
                replay.inspected != page.inspected_subsets
                or len(replay.combinations) != page.searched_combinations
                or replay.total_subsets != page.total_subsets
                or replay.unresolved_combinations != page.unresolved_combinations
            ):
                raise ValueError("portfolio page subset coverage mismatch")
            expected: list[str] = []
            page_counts: list[tuple[str, int]] = []
            for combination in replay.combinations:
                active_grid = {
                    key: domain
                    for key, domain in grid.items()
                    if key.partition(".")[0] in combination.active_policy_ids
                }
                expanded, complete = self._expand_grid(
                    active_grid, limit=self.config.applied_enumeration_limit
                )
                if not complete or not expanded:
                    raise ValueError("portfolio page parameter grid is incomplete")
                page_counts.append((combination.combination_key, len(expanded)))
                expected.extend(
                    PortfolioCombination(combination.active_policy_ids, overrides).combination_key
                    for overrides in expanded
                )
            actual = [result.combination.combination_key for result in page.all_results]
            if Counter(actual) != Counter(expected) or len(actual) != len(set(actual)):
                raise ValueError("portfolio page evaluation cells mismatch")
            if page.parameter_variant_counts != tuple(page_counts):
                raise ValueError("portfolio page parameter counts mismatch")
            # The validated roster has unique policy IDs and pages cover
            # disjoint subset indices. The per-page cell comparison above then
            # establishes cross-page uniqueness without a global key set.
            result_count += len(page.all_results)
            combination_count += len(page_counts)
            unresolved_count += len(replay.unresolved_combinations)
            for _, count in page_counts:
                if first_factor is None:
                    first_factor = count
                elif count != first_factor:
                    factors_differ = True
            for result in page.all_results:
                if (
                    candidate_best is None
                    or result.objective_value > candidate_best.objective_value
                ):
                    candidate_best = deepcopy(result)
            if retain_results:
                results.extend(page.all_results)
                counts.extend(page_counts)
                unresolved.extend(replay.unresolved_combinations)
            total = replay.total_subsets
            next_index += replay.inspected
            expected_next = None if next_index == total else next_index
            if (page.next_cursor.next_index if page.next_cursor else None) != expected_next:
                raise ValueError("portfolio page continuation mismatch")
            if page.next_cursor and (
                page.next_cursor.space_fingerprint != fingerprint
                or page.next_cursor.evaluation_basis != self.config.evaluation_basis
            ):
                raise ValueError("portfolio page continuation basis mismatch")

        if last_page is None:
            raise ValueError("portfolio reconciliation requires a basis and pages")
        if self._space_fingerprint() != fingerprint:
            raise ValueError("portfolio evaluation basis changed during reconciliation")
        reasons: list[PortfolioCoverageReason] = ["evaluation_provenance_not_established"]
        if unresolved_count:
            reasons.append("portfolio_combination_feasibility_unknown")
        if next_index != total:
            reasons.append("combination_limit_exceeded")
        results.sort(key=lambda item: item.objective_value, reverse=True)
        return PortfolioSweepReport(
            total_evaluations=0,
            best_result=None,
            candidate_best_result=candidate_best,
            all_results=tuple(results),
            reported_evaluation_count=result_count,
            coverage="open_selected_space",
            coverage_reasons=tuple(reasons),
            searched_combinations=combination_count,
            parameter_variants_per_combination=first_factor if not factors_differ else None,
            parameter_variant_counts=tuple(counts),
            space_fingerprint=fingerprint,
            evaluation_basis=self.config.evaluation_basis,
            evaluation_execution=self.config.evaluation_execution,
            paid_owner_ref=self.config.paid_owner_ref,
            enumeration_coverage=(
                "complete_selected_space"
                if not unresolved_count and next_index == total
                else "open_selected_space"
            ),
            start_index=0,
            next_cursor=last_page.next_cursor,
            inspected_subsets=next_index,
            total_subsets=total,
            unresolved_combinations=tuple(unresolved),
            unresolved_count=unresolved_count,
            details_retained=retain_results,
            joint_effect_coverage=self.config.portfolio.joint_effect_coverage(
                set(self.config.portfolio.policy_ids)
            ),
        )

    def _expand_grid(
        self,
        grid: Mapping[str, list[Any]],
        *,
        limit: int,
    ) -> tuple[list[dict[str, dict[str, Any]]], bool]:
        if not grid:
            return [{}], True

        keys = sorted(grid.keys())
        values = [grid[key] for key in keys]
        combination_count = math.prod(len(domain) for domain in values)
        variants: list[dict[str, dict[str, Any]]] = []
        indices = [0] * len(values)
        for _ in range(min(combination_count, limit)):
            tuple_values = tuple(
                domain[index] for domain, index in zip(values, indices, strict=True)
            )
            payload: dict[str, dict[str, Any]] = {}
            for key, value in zip(keys, tuple_values, strict=True):
                policy_id, _, param_id = key.partition(".")
                payload.setdefault(policy_id, {})[param_id] = deepcopy(value)
            variants.append(payload)
            for position in range(len(indices) - 1, -1, -1):
                indices[position] += 1
                if indices[position] < len(values[position]):
                    break
                indices[position] = 0
        return variants, combination_count <= limit


__all__ = [
    "DEFAULT_PORTFOLIO_SEARCH_PROFILE",
    "PortfolioCombination",
    "PortfolioCheckpointWriteError",
    "PortfolioCoverageReason",
    "PortfolioEnumerationPage",
    "PortfolioEvaluationResult",
    "PortfolioSearchUnsupportedError",
    "PortfolioSearchMode",
    "PortfolioSearchProfile",
    "PortfolioSearchCursor",
    "PortfolioSearchSpace",
    "PortfolioSearchResults",
    "PortfolioSweep",
    "PortfolioSweepConfig",
    "PortfolioSweepReport",
    "read_portfolio_sweep_page",
    "save_portfolio_sweep_page",
]
