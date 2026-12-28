"""Reconcile candidate pages with an exact saved native package calculation.

This does not establish model validity, independent capacity, source rights,
publication authority, or total package execution costs.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, ClassVar, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    FiniteFloat,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

from polisyos.core.artifacts import (
    ArtifactRef,
    CoreJsonReadLimits,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    artifact_ref_identity_key,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
    read_core_json_artifact_bounded,
)
from polisyos.core.contracts import ResolvedLimit
from polisyos.core.resources import decode_exact_count, encode_exact_count
from polisyos.foundry.execute import admit_execution_source
from polisyos.ir.governance import (
    ORDERED_POLICY_SPEC_SCHEMA_VERSION,
    InterventionSpec,
    PolicySpec,
)
from polisyos.ir.loading import MAX_PORTFOLIO_POLICIES, PolicyPortfolio
from polisyos.ir.trinity import load_trinity_bundle_artifact
from polisyos.runtime.quality.design_axes.executed_composition import read_executed_composition
from polisyos.runtime.quality.design_search_portfolio import read_design_search_portfolio
from polisyos.runtime.quality.policy_package import (
    PolicyPackageRequest,
    execute_policy_package,
    read_policy_package,
)
from polisyos.scientist import (
    PortfolioCombination,
    PortfolioEvaluationResult,
    PortfolioSearchCursor,
    PortfolioSweep,
    PortfolioSweepConfig,
    PortfolioSweepReport,
    read_portfolio_sweep_page,
    save_portfolio_sweep_page,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from polisyos.core.artifacts import FileSystemCAS, InputRef
    from polisyos.runtime.quality.native_package_partial import NativePackagePartialRead
    from polisyos.runtime.quality.policy_package import (
        PackageArmReading,
        PackageLegalReading,
        PolicyPackageTrust,
    )

_PRODUCER = ProducerInfo(component=__name__, version="1.0")
_BASIS = "policyos.native_package_sweep.service_slots.v1"
_COUNT_ENCODING_VERSION = "core_exact_count.v1"
_COUNT_ENCODING_FIELD = "count_encoding_version"
_OBJECTIVE_LOSS_MESSAGE = (
    "service slot count is not exactly representable as the legacy float objective"
)
_SELECTION_COUNT_FIELDS = ("scenario_capacity",)
_CURSOR_COUNT_FIELDS = ("next_index",)
_PAGE_REQUEST_COUNT_FIELDS = ("page_size", "inspection_limit")
_SWEEP_READ_COUNT_FIELDS = (
    "checked_candidate_rows",
    "admissible_candidate_rows",
    "admissible_nonempty_candidate_rows",
    "limited_candidate_rows",
    "contested_candidate_rows",
    "blocked_candidate_rows",
    "baseline_observed_service_slots",
    "inspected_subsets",
    "total_subsets",
    "highest_admissible_nonempty_observed_service_slots",
    "native_search_attempts",
    "native_search_work_units",
    "native_search_work_limit",
)


def _decode_exact_count_fields(value: object, fields: tuple[str, ...], *, owner: str) -> object:
    """Decode one tagged exact-count mapping while preserving Python integers."""
    if not isinstance(value, dict):
        return value
    payload = dict(value)
    has_version = _COUNT_ENCODING_FIELD in payload
    version = payload.pop(_COUNT_ENCODING_FIELD, None)
    string_counts = tuple(name for name in fields if type(payload.get(name)) is str)
    if not has_version:
        if string_counts:
            raise ValueError(f"{owner}_count_encoding_version_required")
        return payload
    if version != _COUNT_ENCODING_VERSION or not string_counts:
        raise ValueError(f"{owner}_count_encoding_version_invalid")
    try:
        for name in fields:
            if name in payload and payload[name] is not None:
                payload[name] = decode_exact_count(payload[name])
    except ValueError as exc:
        raise ValueError(f"{owner}_exact_count_is_not_canonical") from exc
    return payload


def _encode_exact_count_fields(payload: object, fields: tuple[str, ...]) -> object:
    """Tag a wire mapping only when one of its exact counts exceeds JSON safety."""
    if not isinstance(payload, dict):
        return payload
    wide = any(
        name in payload
        and payload[name] is not None
        and isinstance(encode_exact_count(payload[name]), str)
        for name in fields
    )
    if not wide:
        return payload
    for name in fields:
        if name in payload and payload[name] is not None:
            payload[name] = encode_exact_count(payload[name])
    payload[_COUNT_ENCODING_FIELD] = _COUNT_ENCODING_VERSION
    return payload


def _contains_count_encoding(value: object) -> bool:
    """Report whether a nested wire projection contains a versioned wide count."""
    if isinstance(value, dict):
        return _COUNT_ENCODING_FIELD in value or any(
            _contains_count_encoding(child) for child in value.values()
        )
    if isinstance(value, (list, tuple)):
        return any(_contains_count_encoding(child) for child in value)
    return False


def _verify_exact_count_wire(value: object, fields: tuple[str, ...], *, owner: str) -> None:
    """Verify a versioned persisted count mapping before model normalization."""
    if not isinstance(value, dict):
        raise ValueError(f"{owner}_count_mapping_required")
    has_version = _COUNT_ENCODING_FIELD in value
    version = value.get(_COUNT_ENCODING_FIELD)
    string_counts = tuple(name for name in fields if type(value.get(name)) is str)
    if not has_version:
        if string_counts or any(
            name in value
            and type(value[name]) is int
            and isinstance(encode_exact_count(value[name]), str)
            for name in fields
        ):
            raise ValueError(f"{owner}_wide_count_requires_version")
        return
    if version != _COUNT_ENCODING_VERSION or not string_counts:
        raise ValueError(f"{owner}_count_encoding_version_invalid")
    try:
        for name in fields:
            if name in value and value[name] is not None:
                decode_exact_count(value[name])
    except ValueError as exc:
        raise ValueError(f"{owner}_exact_count_is_not_canonical") from exc


def _normalize_resolved_limit_wire(value: object) -> object:
    """Convert JSON arrays to the tuple fields of the strict limit statement."""
    if not isinstance(value, dict):
        return value
    payload = dict(value)
    if isinstance(payload.get("constraints"), list):
        payload["constraints"] = tuple(
            tuple(item) if isinstance(item, list) else item for item in payload["constraints"]
        )
    if isinstance(payload.get("limiting_sources"), list):
        payload["limiting_sources"] = tuple(payload["limiting_sources"])
    return payload


def _exact_service_slots_objective(value: int) -> float:
    """Project an integer objective only when binary64 preserves it exactly."""
    maximum_finite_integer = ((1 << 53) - 1) << (1024 - 53)
    if type(value) is not int or value < 0 or value > maximum_finite_integer:
        raise ValueError(_OBJECTIVE_LOSS_MESSAGE)
    precision_shift = value.bit_length() - 53
    if precision_shift > 0 and value & ((1 << precision_shift) - 1):
        raise ValueError(_OBJECTIVE_LOSS_MESSAGE)
    return float(value)


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class NativePackageSweepSelection(_Record):
    """One native package, its selected measure roster, and a scenario capacity."""

    package_ref: ArtifactRef
    selected_measures: tuple[str, ...] = Field(min_length=1)
    scenario_capacity: int = Field(ge=0, strict=True)

    @model_validator(mode="before")
    @classmethod
    def _decode_count_wire(cls, value: object) -> object:
        return _decode_exact_count_fields(
            value, _SELECTION_COUNT_FIELDS, owner="native_package_sweep_selection"
        )

    @model_serializer(mode="wrap")
    def _serialize_count_wire(self, handler: SerializerFunctionWrapHandler) -> object:
        return _encode_exact_count_fields(handler(self), _SELECTION_COUNT_FIELDS)

    @model_validator(mode="after")
    def _selected(self) -> Self:
        if self.package_ref.manifest_profile_sha256 is None:
            raise ValueError("native_package_sweep_selected_package_required")
        if self.selected_measures != tuple(sorted(set(self.selected_measures))):
            raise ValueError("native_package_sweep_sorted_unique_measures_required")
        return self


class _SweepReceipt(_Record):
    ARTIFACT_KIND: ClassVar[str] = "runtime.quality.native_package_sweep"
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = "polisyos.runtime.NativePackageSweep"
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1.0"

    selection: NativePackageSweepSelection
    page_refs: tuple[ArtifactRef, ...] = Field(min_length=1)
    purpose: Literal["candidate_package_search"] = "candidate_package_search"

    @model_validator(mode="after")
    def _pages(self) -> Self:
        if any(ref.manifest_profile_sha256 is None for ref in self.page_refs):
            raise ValueError("native_package_sweep_selected_page_required")
        ids = [(str(ref.artifact_id), ref.manifest_profile_sha256) for ref in self.page_refs]
        if len(ids) != len(set(ids)):
            raise ValueError("native_package_sweep_duplicate_page")
        return self


class NativePackageSweepCursor(_Record):
    """A continuation bound to the exact previously checked search space."""

    space_fingerprint: str = Field(min_length=1)
    evaluation_basis: str = Field(min_length=1)
    next_index: int = Field(ge=0, strict=True)

    @classmethod
    def from_exact_index(
        cls, *, space_fingerprint: str, evaluation_basis: str, next_index: int
    ) -> Self:
        """Build an exact Python-coordinate cursor for any supported index."""
        return cls(
            space_fingerprint=space_fingerprint,
            evaluation_basis=evaluation_basis,
            next_index=next_index,
        )

    @model_validator(mode="before")
    @classmethod
    def _decode_count_wire(cls, value: object) -> object:
        return _decode_exact_count_fields(
            value, _CURSOR_COUNT_FIELDS, owner="native_package_sweep_cursor"
        )

    @model_serializer(mode="wrap")
    def _serialize_count_wire(self, handler: SerializerFunctionWrapHandler) -> object:
        return _encode_exact_count_fields(handler(self), _CURSOR_COUNT_FIELDS)


class NativePackageSweepPageRequest(_Record):
    """Selected package, owner-chosen page budgets, and optional continuation."""

    selection: NativePackageSweepSelection
    page_size: int = Field(ge=1, strict=True)
    inspection_limit: int = Field(ge=1, strict=True)
    continuation: NativePackageSweepCursor | None = None

    @model_validator(mode="before")
    @classmethod
    def _decode_count_wire(cls, value: object) -> object:
        return _decode_exact_count_fields(
            value, _PAGE_REQUEST_COUNT_FIELDS, owner="native_package_sweep_page_request"
        )

    @model_serializer(mode="wrap")
    def _serialize_count_wire(self, handler: SerializerFunctionWrapHandler) -> object:
        return _encode_exact_count_fields(handler(self), _PAGE_REQUEST_COUNT_FIELDS)


class NativePackageSweepReconcileRequest(_Record):
    """Exact selected scope and ordered page references for a candidate read."""

    selection: NativePackageSweepSelection
    page_refs: tuple[ArtifactRef, ...] = Field(min_length=1)


class NativePackageSweepRead(_Record):
    """A checked candidate enumeration and separate native search accounting."""

    result_ref: ArtifactRef
    rule_version: Literal["native_package_sweep.v1"] = "native_package_sweep.v1"
    selection: NativePackageSweepSelection
    page_refs: tuple[ArtifactRef, ...]
    checked_candidate_rows: int = Field(ge=0, strict=True)
    admissible_candidate_rows: int = Field(ge=0, strict=True)
    admissible_nonempty_candidate_rows: int = Field(ge=0, strict=True)
    limited_candidate_rows: int = Field(ge=0, strict=True)
    contested_candidate_rows: int = Field(ge=0, strict=True)
    blocked_candidate_rows: int = Field(ge=0, strict=True)
    baseline_candidate_status: Literal["admissible", "limited", "contested", "blocked"] | None
    baseline_observed_service_slots: int | None = Field(ge=0, strict=True)
    inspected_subsets: int = Field(ge=0, strict=True)
    total_subsets: int = Field(ge=0, strict=True)
    enumeration_coverage: Literal["complete_selected_space", "open_selected_space"]
    coverage: Literal["open_selected_space"] = "open_selected_space"
    verified_evaluation_count: Literal[0] = 0
    highest_admissible_nonempty_observed_service_slots: int | None = Field(ge=0, strict=True)
    next_cursor: NativePackageSweepCursor | None
    native_search_attempts: int = Field(ge=0, strict=True)
    native_search_work_units: int = Field(ge=0, strict=True)
    native_search_charge: Decimal | None
    native_search_work_limit: int = Field(ge=0, strict=True)
    composition_limit: ResolvedLimit | None
    composition_direct_read_limits: CoreJsonReadLimits | None
    accounting_scope: Literal["native_design_search_only"] = "native_design_search_only"
    purpose: Literal["candidate_package_search"] = "candidate_package_search"
    trust_provenance: Literal["consumer_asserted"] = "consumer_asserted"
    currentness_observation: Literal["two_nonatomic_reads"] = "two_nonatomic_reads"
    may_not_use_for: tuple[str, ...] = (
        "population_effect_authority",
        "independently_verified_resource_capacity",
        "source_rights_admission",
        "continuous_currentness_or_atomic_snapshot",
        "bounded_nested_source_admission_or_total_memory",
        "publication_authority",
        "policy_recommendation_or_social_ranking",
        "full_package_execution_cost",
        "multi_district_scope_without_a_multi_district_native_model",
        "native_sweep_inline_roster_beyond_portfolio_capacity",
    )

    @model_validator(mode="before")
    @classmethod
    def _decode_count_wire(cls, value: object) -> object:
        payload = _decode_exact_count_fields(
            value, _SWEEP_READ_COUNT_FIELDS, owner="native_package_sweep_read"
        )
        if isinstance(payload, dict) and "composition_limit" in payload:
            payload["composition_limit"] = _normalize_resolved_limit_wire(
                payload["composition_limit"]
            )
        return payload

    @model_serializer(mode="wrap")
    def _serialize_count_wire(self, handler: SerializerFunctionWrapHandler) -> object:
        return _encode_exact_count_fields(handler(self), _SWEEP_READ_COUNT_FIELDS)

    @model_validator(mode="after")
    def _outcomes(self) -> Self:
        outcomes = (
            self.admissible_candidate_rows,
            self.limited_candidate_rows,
            self.contested_candidate_rows,
            self.blocked_candidate_rows,
        )
        if sum(outcomes) != self.checked_candidate_rows:
            raise ValueError("native_package_sweep_outcome_denominator_mismatch")
        if (self.baseline_candidate_status is None) != (
            self.baseline_observed_service_slots is None
        ):
            raise ValueError("native_package_sweep_baseline_summary_mismatch")
        if self.admissible_nonempty_candidate_rows != self.admissible_candidate_rows - int(
            self.baseline_candidate_status == "admissible"
        ):
            raise ValueError("native_package_sweep_nonempty_denominator_mismatch")
        if (self.admissible_nonempty_candidate_rows == 0) != (
            self.highest_admissible_nonempty_observed_service_slots is None
        ):
            raise ValueError("native_package_sweep_admissible_objective_mismatch")
        complete = self.inspected_subsets == self.total_subsets
        if (
            self.inspected_subsets > self.total_subsets
            or (self.enumeration_coverage == "complete_selected_space") != complete
            or (self.next_cursor is None) != complete
            or (
                self.next_cursor is not None
                and self.next_cursor.next_index != self.inspected_subsets
            )
        ):
            raise ValueError("native_package_sweep_cursor_coverage_mismatch")
        return self


@dataclass(frozen=True, slots=True)
class _Prepared:
    arms: dict[frozenset[str], PackageArmReading]
    legal: dict[str, PackageLegalReading]
    config: PortfolioSweepConfig
    composition_limit: ResolvedLimit | None
    composition_direct_read_limits: CoreJsonReadLimits | None
    case_id: str
    district: str
    capacity_limit: int
    scenario_capacity: int
    attempts: int
    work_units: int
    work_limit: int
    charge: Decimal | None


def _prepare(
    store: FileSystemCAS,
    selection: NativePackageSweepSelection,
    *,
    trust: PolicyPackageTrust,
    page_size: int,
    inspection_limit: int,
    allow_partial: bool = False,
) -> _Prepared:
    selection = NativePackageSweepSelection.model_validate(selection.model_dump(mode="python"))
    if len(selection.selected_measures) > MAX_PORTFOLIO_POLICIES:
        raise ValueError("native_package_sweep_inline_roster_exceeds_portfolio_capacity")
    package = read_policy_package(store, selection.package_ref, trust=trust)
    if package.capacity_limit is None or selection.scenario_capacity > package.capacity_limit:
        raise ValueError("native_package_sweep_capacity_not_established")
    search = read_design_search_portfolio(
        store,
        package.request.search_ref,
        trust=trust.search_trust,
        composition_limit=trust.composition_limit,
        direct_read_limits=trust.composition_direct_read_limits,
    )
    # Package admission verified this exact bundle against the native program.
    policy = load_trinity_bundle_artifact(
        ensure_ir_artifact_store(store), package.policy_ref
    ).policy_spec
    enabled = tuple(action for action in policy.interventions if action.enabled)
    actions = {action.intervention_id: action for action in enabled}
    if len(actions) != len(enabled) or not set(selection.selected_measures) <= actions.keys():
        raise ValueError("native_package_sweep_measure_roster_unresolved")
    available = (package.baseline, *package.singletons, *package.pairs, package.full)
    arms: dict[frozenset[str], PackageArmReading] = {}
    for arm in available:
        key = frozenset(arm.measures)
        if key in arms and arms[key] != arm:
            raise ValueError("native_package_sweep_conflicting_arm")
        arms[key] = arm
    selected = frozenset(selection.selected_measures)
    scoped = {key: arm for key, arm in arms.items() if key <= selected}
    if not allow_partial and (
        len(selected) > len(scoped).bit_length() or len(scoped) != 2 ** len(selected)
    ):
        raise ValueError("native_package_sweep_native_combination_denominator_incomplete")
    legal = {row.measure_id: row for row in package.legal if row.measure_id in selected}
    if len(legal) != len(selected):
        raise ValueError("native_package_sweep_legal_denominator_incomplete")
    baseline = scoped[frozenset()]
    if baseline.service_slots_used != 0:
        raise ValueError("native_package_sweep_baseline_not_established")
    # Every candidate is enumerated; its own joint observation, not the sum of
    # singleton observations, supplies its resource status below.
    if not allow_partial and any(arm.service_slots_used is None for arm in scoped.values()):
        raise ValueError("native_package_sweep_native_capacity_measurement_missing")

    # A measure may declare execution prerequisites in the package's ordered
    # policy. Preserve its prerequisite closure in the per-measure portfolio
    # policy so validation and replay keep those semantics. Package arms for a
    # subset that cannot be measured remain unresolved below; the closure does
    # not manufacture an observation for them.
    def prerequisite_closure(measure: str) -> list[InterventionSpec]:
        closure = {measure}
        while True:
            expanded = closure | {
                prerequisite
                for action_id in closure
                for prerequisite in actions[action_id].execution_prerequisites
            }
            if expanded == closure:
                break
            if not expanded <= actions.keys():
                raise ValueError("native_package_sweep_measure_prerequisite_unresolved")
            closure = expanded
        return [action for action in enabled if action.intervention_id in closure]

    portfolio = PolicyPortfolio(
        portfolio_id="native_package_measures",
        policies=[
            PolicySpec(
                schema_version=ORDERED_POLICY_SPEC_SCHEMA_VERSION,
                policy_id=measure,
                interventions=prerequisite_closure(measure),
            )
            for measure in selection.selected_measures
        ],
    )
    config = PortfolioSweepConfig(
        portfolio=portfolio,
        max_combinations=page_size,
        enumeration_limit=inspection_limit,
        evaluation_basis=_BASIS,
        evaluation_context={
            "selection": selection.model_dump(mode="json"),
            "composition_limit": (
                trust.composition_limit.model_dump(mode="json")
                if trust.composition_limit is not None
                else None
            ),
            "composition_direct_read_limits": (
                asdict(trust.composition_direct_read_limits)
                if trust.composition_direct_read_limits is not None
                else None
            ),
        },
        evaluation_execution="caller_asserted_pure",
    )
    return _Prepared(
        arms=scoped,
        legal=legal,
        config=config,
        composition_limit=trust.composition_limit,
        composition_direct_read_limits=trust.composition_direct_read_limits,
        case_id=package.case_id,
        district=package.district,
        capacity_limit=package.capacity_limit,
        scenario_capacity=selection.scenario_capacity,
        attempts=search.attempts,
        work_units=search.actual_work_units,
        work_limit=search.request.budget.work_units,
        charge=search.local_compute_charge,
    )


def _expected(
    store: FileSystemCAS, prepared: _Prepared, combination: PortfolioCombination
) -> PortfolioEvaluationResult:
    if combination.parameter_overrides:
        raise ValueError("native_package_sweep_parameter_overrides_unresolved")
    arm = prepared.arms.get(combination.active_policy_ids)
    if arm is None or arm.service_slots_used is None:
        raise ValueError("native_package_sweep_native_arm_measurement_missing")
    native = arm.composition_ref
    if native is None:
        raise ValueError("native_package_sweep_native_composition_missing")
    composition = read_executed_composition(
        store,
        native,
        composition_limit=prepared.composition_limit,
        direct_read_limits=prepared.composition_direct_read_limits,
    )
    # The package reader already verifies the exact intervention selection.
    # A measure may execute multiple native nodes (or share a node), so node
    # count is not an admissible proxy for the selected measure denominator.
    if tuple(item.node_id for item in composition.participants) != arm.active_plan_nodes:
        raise ValueError("native_package_sweep_native_composition_nodes_changed")
    capacity_exceeded = arm.service_slots_used > prepared.scenario_capacity
    # Keep PortfolioSweep's existing float objective; refuse a projection that
    # could merge distinct exact integer service-slot values into one score.
    return PortfolioEvaluationResult(
        combination=combination,
        objective_value=_exact_service_slots_objective(arm.service_slots_used),
        metrics={
            "native_composition": native.model_dump(mode="json"),
            "package_status": arm.status,
            "package_modeled_status": arm.modeled_status,
            "scenario_status": "blocked" if capacity_exceeded else arm.status,
            "service_slots_used": arm.service_slots_used,
            "scenario_capacity": prepared.scenario_capacity,
            "scenario_resource_state": "exceeded" if capacity_exceeded else "within_limit",
            "package_reasons": list(arm.reasons),
            "composition_evidence": (
                arm.composition_evidence.model_dump(mode="json")
                if arm.composition_evidence is not None
                else None
            ),
            "legal_basis": [
                prepared.legal[measure].model_dump(mode="json")
                for measure in sorted(combination.active_policy_ids)
            ],
        },
    )


def produce_native_package_sweep_page(
    store: FileSystemCAS,
    selection: NativePackageSweepSelection,
    *,
    trust: PolicyPackageTrust,
    page_size: int,
    inspection_limit: int,
    continuation: NativePackageSweepCursor | None = None,
    partial_page_limit: ResolvedLimit | None = None,
    partial_inspection_limit: ResolvedLimit | None = None,
) -> ArtifactRef:
    """Produce one saved candidate page after rechecking its selected basis.

    Args:
        store: Artifact store containing the selected package and native results.
        selection: Exact package, measure roster, and scenario capacity.
        trust: Trust material for rereading the package.
        page_size: Maximum feasible combinations in this page.
        inspection_limit: Maximum subset positions inspected in this page.
        continuation: Previously returned candidate continuation, if any.
        partial_page_limit: Executor-selected candidate-row cap for partial pages.
        partial_inspection_limit: Executor-selected subset-inspection cap.

    Returns:
        Exact selected reference to a saved, unverified candidate page.

    Raises:
        ValueError: Scope, observations, source currentness, or cursor is unresolved.
    """
    if partial_page_limit is not None or partial_inspection_limit is not None:
        from polisyos.runtime.quality.native_package_partial import require_partial_work_limits

        require_partial_work_limits(
            partial_page_limit,
            partial_inspection_limit,
            page_size=page_size,
            inspection_count=inspection_limit,
        )
    prepared = _prepare(
        store,
        selection,
        trust=trust,
        page_size=page_size,
        inspection_limit=inspection_limit,
        allow_partial=True,
    )
    selected_count = len(selection.selected_measures)
    if (
        selected_count > len(prepared.arms).bit_length()
        or len(prepared.arms) != 2**selected_count
        or any(
            arm.service_slots_used is None or arm.composition_ref is None
            for arm in prepared.arms.values()
        )
    ):
        from polisyos.runtime.quality.native_package_partial import (
            produce_prepared_native_package_partial_page,
        )

        return produce_prepared_native_package_partial_page(
            store,
            selection,
            prepared=prepared,
            trust=trust,
            page_size=page_size,
            inspection_limit=inspection_limit,
            continuation=continuation,
            page_limit=partial_page_limit,
            inspection_work_limit=partial_inspection_limit,
        )
    cursor = (
        PortfolioSearchCursor(**continuation.model_dump()) if continuation is not None else None
    )
    page = PortfolioSweep(prepared.config).run(
        lambda combination: _expected(store, prepared, combination), continuation=cursor
    )
    _require_same_scope(store, prepared, selection=selection, trust=trust)
    return save_portfolio_sweep_page(store, page)


def _inputs(receipt: _SweepReceipt) -> list[InputRef]:
    return [
        input_ref_from_artifact_ref(receipt.selection.package_ref, role="native_package"),
        *(
            input_ref_from_artifact_ref(ref, role=f"page_{index:08d}")
            for index, ref in enumerate(receipt.page_refs)
        ),
    ]


def _require_same_scope(
    store: FileSystemCAS,
    prepared: _Prepared,
    *,
    selection: NativePackageSweepSelection,
    trust: PolicyPackageTrust,
) -> None:
    # A traversal can outlive the legal inputs used for its first read.
    # Reopen those inputs and selected native arms before returning a page
    # or receipt. Actual release also requires a consumer's source-rights fence.
    latest = read_policy_package(store, selection.package_ref, trust=trust)
    selected = frozenset(selection.selected_measures)
    latest_arms = {
        frozenset(arm.measures): arm
        for arm in (latest.baseline, *latest.singletons, *latest.pairs, latest.full)
        if set(arm.measures) <= selected
    }
    latest_legal = {row.measure_id: row for row in latest.legal if row.measure_id in selected}
    if (
        latest.case_id != prepared.case_id
        or latest.district != prepared.district
        or latest.capacity_limit != prepared.capacity_limit
        or latest_arms != prepared.arms
        or latest_legal != prepared.legal
    ):
        raise ValueError("native_package_sweep_basis_changed_during_replay")


@dataclass(slots=True)
class _ScenarioSummary:
    admissible: int = 0
    admissible_nonempty: int = 0
    limited: int = 0
    contested: int = 0
    blocked: int = 0
    baseline_status: str | None = None
    baseline_observed: int | None = None
    admissible_nonempty_best: int | None = None

    def include(self, row: PortfolioEvaluationResult) -> None:
        status = row.metrics["scenario_status"]
        observed = row.metrics["service_slots_used"]
        if type(observed) is not int or observed < 0:
            raise ValueError("native_package_sweep_invalid_service_slots")
        if not row.combination.active_policy_ids:
            if self.baseline_status is not None:
                raise ValueError("native_package_sweep_duplicate_baseline")
            self.baseline_status = status
            self.baseline_observed = observed
        if status == "admissible":
            self.admissible += 1
            if row.combination.active_policy_ids:
                self.admissible_nonempty += 1
                if (
                    self.admissible_nonempty_best is None
                    or observed > self.admissible_nonempty_best
                ):
                    self.admissible_nonempty_best = observed
        elif status == "limited":
            self.limited += 1
        elif status == "contested":
            self.contested += 1
        elif status == "blocked":
            self.blocked += 1
        else:
            raise ValueError("native_package_sweep_unknown_scenario_status")


def _verify(
    store: FileSystemCAS,
    receipt: _SweepReceipt,
    *,
    trust: PolicyPackageTrust,
    limits: CoreJsonReadLimits,
) -> tuple[_Prepared, PortfolioSweepReport, _ScenarioSummary]:
    prepared = _prepare(store, receipt.selection, trust=trust, page_size=1, inspection_limit=1)
    summary = _ScenarioSummary()

    def pages() -> Iterator[PortfolioSweepReport]:
        for ref in receipt.page_refs:
            page = read_portfolio_sweep_page(store, ref, limits=limits)
            for row in page.all_results:
                expected = _expected(store, prepared, row.combination)
                if row != expected:
                    raise ValueError("native_package_sweep_saved_result_mismatch")
                summary.include(expected)
            yield page

    result = PortfolioSweep(prepared.config).reconcile_pages(pages(), retain_results=False)
    _require_same_scope(store, prepared, selection=receipt.selection, trust=trust)
    return prepared, result, summary


def persist_native_package_sweep(
    store: FileSystemCAS,
    selection: NativePackageSweepSelection,
    page_refs: tuple[ArtifactRef, ...],
    *,
    trust: PolicyPackageTrust,
    limits: CoreJsonReadLimits,
    partial_page_limit: ResolvedLimit | None = None,
    partial_inspection_limit: ResolvedLimit | None = None,
    partial_replay_limit: ResolvedLimit | None = None,
) -> ArtifactRef:
    """Verify and persist the selected package and ordered candidate pages.

    Args:
        store: Artifact store for the package, pages, and new receipt.
        selection: Exact native package, measure roster, and scenario capacity.
        page_refs: Ordered exact references to the saved candidate pages.
        trust: Trust material for rereading the package.
        limits: Owner-selected bounded reading profile for every page.
        partial_page_limit: Executor-selected candidate-row cap for partial pages.
        partial_inspection_limit: Executor-selected subset-inspection cap.
        partial_replay_limit: Executor-selected aggregate replay cap.

    Returns:
        Exact selected reference to the saved receipt.

    Raises:
        ValueError: Any page, native result, scope, or sequence fails verification.
    """
    from polisyos.runtime.quality.native_package_partial import (
        NATIVE_PARTIAL_PAGE_KIND,
        persist_native_package_partial_sweep,
    )

    if page_refs and page_refs[0].kind == NATIVE_PARTIAL_PAGE_KIND:
        return persist_native_package_partial_sweep(
            store,
            selection,
            page_refs,
            trust=trust,
            limits=limits,
            page_limit=partial_page_limit,
            inspection_work_limit=partial_inspection_limit,
            replay_work_limit=partial_replay_limit,
        )
    receipt = _SweepReceipt(selection=selection, page_refs=page_refs)
    _verify(store, receipt, trust=trust, limits=limits)
    return store.put_json(
        receipt.model_dump(mode="json"),
        PutOptions(
            kind=receipt.ARTIFACT_KIND,
            media_type="application/json",
            schema=SchemaInfo(
                name=receipt.ARTIFACT_SCHEMA_NAME, version=receipt.ARTIFACT_SCHEMA_VERSION
            ),
            producer=_PRODUCER,
            inputs=_inputs(receipt),
        ),
        return_selected_profile=True,
    )


def read_native_package_sweep(
    store: FileSystemCAS,
    ref: ArtifactRef,
    *,
    trust: PolicyPackageTrust,
    limits: CoreJsonReadLimits,
    partial_page_limit: ResolvedLimit | None = None,
    partial_inspection_limit: ResolvedLimit | None = None,
    partial_replay_limit: ResolvedLimit | None = None,
) -> NativePackageSweepRead | NativePackagePartialRead:
    """Independently reopen pages and recheck them against current native facts.

    Args:
        store: Artifact store containing the receipt and its selected inputs.
        ref: Exact selected reference to a saved native-package receipt.
        trust: Trust material for rereading the package.
        limits: Owner-selected bounded reading profile for the receipt and pages.
        partial_page_limit: Executor-selected candidate-row cap for a partial sweep.
        partial_inspection_limit: Executor-selected subset-inspection cap.
        partial_replay_limit: Executor-selected aggregate replay cap.

    Returns:
        Candidate coverage, continuation, checked rows, and search-only accounting.

    Raises:
        ValueError: The receipt or its current native and page facts do not match.
    """
    from polisyos.runtime.quality.native_package_partial import (
        NATIVE_PARTIAL_SWEEP_KIND,
        read_native_package_partial_sweep,
    )

    if ref.kind == NATIVE_PARTIAL_SWEEP_KIND:
        return read_native_package_partial_sweep(
            store,
            ref,
            trust=trust,
            limits=limits,
            page_limit=partial_page_limit,
            inspection_work_limit=partial_inspection_limit,
            replay_work_limit=partial_replay_limit,
        )
    if (
        ref.manifest_profile_sha256 is None
        or ref.kind != _SweepReceipt.ARTIFACT_KIND
        or ref.media_type != "application/json"
    ):
        raise ValueError("native_package_sweep_selected_receipt_required")
    read = read_core_json_artifact_bounded(store, ref, limits=limits)
    receipt = _SweepReceipt.model_validate(read.value)
    if (
        read.manifest.producer != _PRODUCER
        or read.manifest.artifact_schema
        != SchemaInfo(name=receipt.ARTIFACT_SCHEMA_NAME, version=receipt.ARTIFACT_SCHEMA_VERSION)
        or read.manifest.inputs != _inputs(receipt)
    ):
        raise ValueError("native_package_sweep_receipt_lineage_mismatch")
    prepared, result, summary = _verify(store, receipt, trust=trust, limits=limits)
    if result.total_subsets is None or result.enumeration_coverage is None:
        raise ValueError("native_package_sweep_enumeration_not_established")
    return NativePackageSweepRead(
        result_ref=ref,
        selection=receipt.selection,
        page_refs=receipt.page_refs,
        checked_candidate_rows=result.reported_evaluation_count or 0,
        admissible_candidate_rows=summary.admissible,
        admissible_nonempty_candidate_rows=summary.admissible_nonempty,
        limited_candidate_rows=summary.limited,
        contested_candidate_rows=summary.contested,
        blocked_candidate_rows=summary.blocked,
        baseline_candidate_status=summary.baseline_status,
        baseline_observed_service_slots=summary.baseline_observed,
        inspected_subsets=result.inspected_subsets,
        total_subsets=result.total_subsets,
        enumeration_coverage=result.enumeration_coverage,
        highest_admissible_nonempty_observed_service_slots=summary.admissible_nonempty_best,
        next_cursor=(
            NativePackageSweepCursor.from_exact_index(
                space_fingerprint=result.next_cursor.space_fingerprint,
                evaluation_basis=result.next_cursor.evaluation_basis,
                next_index=result.next_cursor.next_index,
            )
            if result.next_cursor is not None
            else None
        ),
        native_search_attempts=prepared.attempts,
        native_search_work_units=prepared.work_units,
        native_search_work_limit=prepared.work_limit,
        native_search_charge=prepared.charge,
        composition_limit=prepared.composition_limit,
        composition_direct_read_limits=prepared.composition_direct_read_limits,
    )


class NativePolicyRouteRequest(_Record):
    """Select one executed candidate and an optional exactly scoped package request."""

    search_ref: ArtifactRef
    candidate_id: str = Field(min_length=1)
    model_id: str = Field(min_length=1)
    package_request: PolicyPackageRequest | None = None

    @model_validator(mode="after")
    def _selected(self) -> Self:
        if self.search_ref.manifest_profile_sha256 is None:
            raise ValueError("native_policy_route_selected_search_required")
        if self.package_request is not None and (
            artifact_ref_identity_key(self.package_request.search_ref)
            != artifact_ref_identity_key(self.search_ref)
            or self.package_request.candidate_id != self.candidate_id
            or self.package_request.model_id != self.model_id
        ):
            raise ValueError("native_policy_route_package_scope_mismatch")
        return self


class _PolicyRouteReceipt(_Record):
    ARTIFACT_KIND: ClassVar[str] = "runtime.quality.native_policy_route"
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = "polisyos.runtime.NativePolicyRoute"
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1.0"

    request: NativePolicyRouteRequest
    branch: Literal["single_native", "package"]
    measure_ids: tuple[str, ...] = Field(min_length=1)
    native_result_ref: ArtifactRef
    composition_ref: ArtifactRef
    trinity_ref: ArtifactRef
    package_ref: ArtifactRef | None = None

    @model_validator(mode="after")
    def _branch(self) -> Self:
        if self.measure_ids != tuple(sorted(set(self.measure_ids))):
            raise ValueError("native_policy_route_measure_roster_invalid")
        if self.branch == "single_native":
            if (
                len(self.measure_ids) != 1
                or self.package_ref is not None
                or (self.request.package_request is not None)
            ):
                raise ValueError("native_policy_route_single_scope_invalid")
        elif (
            len(self.measure_ids) < 2
            or self.package_ref is None
            or (self.request.package_request is None)
        ):
            raise ValueError("native_policy_route_package_scope_invalid")
        if any(
            ref.manifest_profile_sha256 is None
            for ref in (self.native_result_ref, self.composition_ref, self.trinity_ref)
        ) or (self.package_ref is not None and self.package_ref.manifest_profile_sha256 is None):
            raise ValueError("native_policy_route_exact_sources_required")
        return self


class NativePolicyRouteRead(_Record):
    """A fresh candidate reading of a real native single or selected package."""

    result_ref: ArtifactRef
    request: NativePolicyRouteRequest
    branch: Literal["single_native", "package"]
    measure_ids: tuple[str, ...]
    native_result_ref: ArtifactRef
    composition_ref: ArtifactRef
    trinity_ref: ArtifactRef
    package_ref: ArtifactRef | None
    native_trial_status: Literal["feasible", "infeasible", "excluded", "limited", "open"]
    package_full_status: Literal["admissible", "limited", "contested", "blocked"] | None
    model_values: dict[str, FiniteFloat]
    measurement_counts: dict[str, tuple[int, int]]
    native_search_attempts: int = Field(ge=0)
    native_search_work_units: int = Field(ge=0)
    native_search_charge: Decimal | None
    composition_limit: ResolvedLimit | None
    composition_direct_read_limits: CoreJsonReadLimits | None
    accounting_scope: Literal["native_design_search_only"] = "native_design_search_only"
    purpose: Literal["candidate_native_policy_comparison"] = "candidate_native_policy_comparison"
    trust_provenance: Literal["consumer_asserted"] = "consumer_asserted"
    currentness_observation: Literal["recomputed_not_atomic"] = "recomputed_not_atomic"
    may_not_use_for: tuple[str, ...] = (
        "legal_admissibility_of_single_native_trial",
        "population_effect_authority",
        "source_rights_admission",
        "continuous_currentness_or_atomic_snapshot",
        "bounded_nested_source_admission_or_total_memory",
        "publication_authority",
        "policy_recommendation_or_social_ranking",
        "full_package_execution_cost",
        "multi_period_effect_or_capacity_feasibility",
    )

    @model_validator(mode="after")
    def _branch(self) -> Self:
        if self.measure_ids != tuple(sorted(set(self.measure_ids))):
            raise ValueError("native_policy_route_view_measure_roster_invalid")
        exact_refs = (
            self.result_ref,
            self.native_result_ref,
            self.composition_ref,
            self.trinity_ref,
        )
        if any(ref.manifest_profile_sha256 is None for ref in exact_refs) or (
            self.package_ref is not None and self.package_ref.manifest_profile_sha256 is None
        ):
            raise ValueError("native_policy_route_view_exact_sources_required")
        if self.branch == "single_native":
            if (
                len(self.measure_ids) != 1
                or self.package_ref is not None
                or (
                    self.package_full_status is not None or self.request.package_request is not None
                )
            ):
                raise ValueError("native_policy_route_single_view_scope_invalid")
        elif (
            len(self.measure_ids) < 2
            or self.package_ref is None
            or self.package_full_status is None
            or self.request.package_request is None
        ):
            raise ValueError("native_policy_route_package_view_scope_invalid")
        return self


@dataclass(frozen=True, slots=True)
class _RouteBasis:
    measure_ids: tuple[str, ...]
    native_result_ref: ArtifactRef
    composition_ref: ArtifactRef
    trinity_ref: ArtifactRef
    trial_status: Literal["feasible", "infeasible", "excluded", "limited", "open"]
    model_values: dict[str, float]
    measurement_counts: dict[str, tuple[int, int]]
    search_attempts: int
    search_work_units: int
    search_charge: Decimal | None


def _route_basis(
    store: FileSystemCAS, request: NativePolicyRouteRequest, *, trust: PolicyPackageTrust
) -> _RouteBasis:
    request = NativePolicyRouteRequest.model_validate(request.model_dump(mode="python"))
    search = read_design_search_portfolio(
        store,
        request.search_ref,
        trust=trust.search_trust,
        composition_limit=trust.composition_limit,
        direct_read_limits=trust.composition_direct_read_limits,
    )
    search.require_current_comparison()
    trial = next((row for row in search.trials if row.candidate_id == request.candidate_id), None)
    result_ref = search.native_result_refs.get(request.candidate_id, {}).get(request.model_id)
    composition_ref = search.composition_refs.get(request.candidate_id, {}).get(request.model_id)
    if trial is None or result_ref is None or composition_ref is None:
        raise ValueError("native_policy_route_executed_candidate_not_established")
    if request.model_id not in trial.model_values:
        raise ValueError("native_policy_route_model_measurement_not_established")
    execution = admit_execution_source(store, result_ref)
    basis = execution.basis
    if (
        basis is None
        or basis.execution_mode != "single_step"
        or basis.actuation_selection_ref is not None
    ):
        raise ValueError("native_policy_route_native_source_not_established")
    composition = read_executed_composition(
        store,
        composition_ref,
        composition_limit=trust.composition_limit,
        direct_read_limits=trust.composition_direct_read_limits,
    )
    if composition.candidate_ref != request.candidate_id or artifact_ref_identity_key(
        composition.result_ref
    ) != artifact_ref_identity_key(result_ref):
        raise ValueError("native_policy_route_composition_source_mismatch")
    policy = load_trinity_bundle_artifact(
        ensure_ir_artifact_store(store), basis.trinity_bundle_ref
    ).policy_spec
    measures = tuple(
        sorted(action.intervention_id for action in policy.interventions if action.enabled)
    )
    if not measures or len(set(measures)) != len(measures):
        raise ValueError("native_policy_route_measure_roster_unresolved")
    return _RouteBasis(
        measure_ids=measures,
        native_result_ref=ArtifactRef.model_validate(result_ref.model_dump(mode="python")),
        composition_ref=composition_ref,
        trinity_ref=basis.trinity_bundle_ref,
        trial_status=trial.status,
        model_values=dict(trial.model_values[request.model_id]),
        measurement_counts=dict(
            search.measurement_counts.get(request.candidate_id, {}).get(request.model_id, {})
        ),
        search_attempts=search.attempts,
        search_work_units=search.actual_work_units,
        search_charge=search.local_compute_charge,
    )


def _route_inputs(receipt: _PolicyRouteReceipt) -> list[InputRef]:
    edges = [
        input_ref_from_artifact_ref(receipt.request.search_ref, role="selected_search"),
        input_ref_from_artifact_ref(receipt.native_result_ref, role="native_result"),
        input_ref_from_artifact_ref(receipt.composition_ref, role="executed_composition"),
        input_ref_from_artifact_ref(receipt.trinity_ref, role="native_trinity"),
    ]
    if receipt.package_ref is not None:
        edges.append(input_ref_from_artifact_ref(receipt.package_ref, role="selected_package"))
    return edges


def execute_native_policy_route(
    store: FileSystemCAS, request: NativePolicyRouteRequest, *, trust: PolicyPackageTrust
) -> ArtifactRef:
    """Route an executed native single or run a matching multi-measure package.

    Args:
        store: Artifact store for the selected search, native result and receipt.
        request: Exact search, candidate, model and, for a package, its request.
        trust: Trust material for search and package source verification.

    Returns:
        Exact selected reference to the saved candidate-only route.

    Raises:
        ValueError: The native result, branch, or exact package scope is unresolved.
    """
    request = NativePolicyRouteRequest.model_validate(request.model_dump(mode="python"))
    basis = _route_basis(store, request, trust=trust)
    package_ref = None
    if len(basis.measure_ids) == 1:
        if request.package_request is not None:
            raise ValueError("native_policy_route_single_must_not_use_package")
        branch = "single_native"
    else:
        if request.package_request is None:
            raise ValueError("native_policy_route_package_request_required")
        package_ref = execute_policy_package(store, request.package_request, trust=trust)
        package = read_policy_package(store, package_ref, trust=trust)
        if artifact_ref_identity_key(package.policy_ref) != artifact_ref_identity_key(
            basis.trinity_ref
        ):
            raise ValueError("native_policy_route_package_native_policy_mismatch")
        branch = "package"
    receipt = _PolicyRouteReceipt(
        request=request,
        branch=branch,
        measure_ids=basis.measure_ids,
        native_result_ref=basis.native_result_ref,
        composition_ref=basis.composition_ref,
        trinity_ref=basis.trinity_ref,
        package_ref=package_ref,
    )
    return store.put_json(
        receipt.model_dump(mode="json"),
        PutOptions(
            kind=receipt.ARTIFACT_KIND,
            media_type="application/json",
            schema=SchemaInfo(
                name=receipt.ARTIFACT_SCHEMA_NAME, version=receipt.ARTIFACT_SCHEMA_VERSION
            ),
            producer=_PRODUCER,
            inputs=_route_inputs(receipt),
        ),
        return_selected_profile=True,
    )


def read_native_policy_route(
    store: FileSystemCAS,
    ref: ArtifactRef,
    *,
    trust: PolicyPackageTrust,
    limits: CoreJsonReadLimits,
) -> NativePolicyRouteRead:
    """Reopen a routed native result and any matched package from exact inputs.

    Args:
        store: Artifact store containing the route and its selected inputs.
        ref: Exact selected reference to a native route receipt.
        trust: Trust material for search and package source verification.
        limits: Owner-selected bounded reading profile for the route receipt.

    Returns:
        A candidate-only view preserving the native and package statuses.

    Raises:
        ValueError: Source, branch, receipt, or package no longer matches.
    """
    if (
        ref.manifest_profile_sha256 is None
        or ref.kind != _PolicyRouteReceipt.ARTIFACT_KIND
        or ref.media_type != "application/json"
    ):
        raise ValueError("native_policy_route_selected_receipt_required")
    read = read_core_json_artifact_bounded(store, ref, limits=limits)
    receipt = _PolicyRouteReceipt.model_validate(read.value)
    if (
        read.manifest.producer != _PRODUCER
        or read.manifest.artifact_schema
        != SchemaInfo(name=receipt.ARTIFACT_SCHEMA_NAME, version=receipt.ARTIFACT_SCHEMA_VERSION)
        or read.manifest.inputs != _route_inputs(receipt)
    ):
        raise ValueError("native_policy_route_receipt_lineage_mismatch")
    basis = _route_basis(store, receipt.request, trust=trust)
    if (
        basis.measure_ids != receipt.measure_ids
        or artifact_ref_identity_key(basis.native_result_ref)
        != artifact_ref_identity_key(receipt.native_result_ref)
        or artifact_ref_identity_key(basis.composition_ref)
        != artifact_ref_identity_key(receipt.composition_ref)
        or artifact_ref_identity_key(basis.trinity_ref)
        != artifact_ref_identity_key(receipt.trinity_ref)
    ):
        raise ValueError("native_policy_route_native_source_changed")
    package_status = None
    if receipt.package_ref is not None:
        package = read_policy_package(store, receipt.package_ref, trust=trust)
        if package.request != receipt.request.package_request or artifact_ref_identity_key(
            package.policy_ref
        ) != artifact_ref_identity_key(basis.trinity_ref):
            raise ValueError("native_policy_route_package_source_mismatch")
        package_status = package.full.status
        latest = read_policy_package(store, receipt.package_ref, trust=trust)
        if latest != package:
            raise ValueError("native_policy_route_package_changed_during_replay")
    return NativePolicyRouteRead(
        result_ref=ref,
        request=receipt.request,
        branch=receipt.branch,
        measure_ids=receipt.measure_ids,
        native_result_ref=receipt.native_result_ref,
        composition_ref=receipt.composition_ref,
        trinity_ref=receipt.trinity_ref,
        package_ref=receipt.package_ref,
        native_trial_status=basis.trial_status,
        package_full_status=package_status,
        model_values=basis.model_values,
        measurement_counts=basis.measurement_counts,
        native_search_attempts=basis.search_attempts,
        native_search_work_units=basis.search_work_units,
        native_search_charge=basis.search_charge,
        composition_limit=trust.composition_limit,
        composition_direct_read_limits=trust.composition_direct_read_limits,
    )
