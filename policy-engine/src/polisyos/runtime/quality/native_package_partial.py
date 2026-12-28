"""Persist candidate pages without inventing values for unmeasured combinations.

This bridge reuses the portfolio subset enumerator and native package reader.
An open page or receipt is not an execution, a complete ranking, source-use
permission, or an atomic view of changing evidence.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any, ClassVar, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

from polisyos.core import canon
from polisyos.core.artifacts import (
    ArtifactRef,
    CoreJsonReadLimits,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    input_ref_from_artifact_ref,
    read_core_json_artifact_bounded,
)
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts import ResolvedLimit, verify_limit
from polisyos.runtime.quality.native_package_sweep import (
    NativePackageSweepCursor,
    NativePackageSweepSelection,
    _contains_count_encoding,
    _decode_exact_count_fields,
    _encode_exact_count_fields,
    _expected,
    _normalize_resolved_limit_wire,
    _prepare,
    _require_same_scope,
    _verify_exact_count_wire,
)
from polisyos.runtime.quality.policy_package import PackageArmReading, PackageLegalReading
from polisyos.scientist import PortfolioSearchSpace

if TYPE_CHECKING:
    from polisyos.core.artifacts import FileSystemCAS, InputRef
    from polisyos.runtime.quality.native_package_sweep import _Prepared
    from polisyos.runtime.quality.policy_package import PolicyPackageTrust
    from polisyos.scientist import PortfolioCombination

NATIVE_PARTIAL_PAGE_KIND = "runtime.quality.native_package_partial_page"
NATIVE_PARTIAL_SWEEP_KIND = "runtime.quality.native_package_partial_sweep"
_PRODUCER = ProducerInfo(component=__name__, version="1.0")
_BASIS = "policyos.native_package_partial.service_slots.v1"
_PARTIAL_OUTCOME_COUNT_FIELDS = ("service_slots_used",)
_PARTIAL_PAGE_COUNT_FIELDS = (
    "page_size",
    "inspection_limit",
    "start_index",
    "inspected_subsets",
    "total_subsets",
    "next_index",
)
_PARTIAL_READ_COUNT_FIELDS = (
    "inspected_subsets",
    "total_subsets",
    "measured_candidate_rows",
    "unresolved_candidate_rows",
    "native_search_attempts",
    "native_search_work_units",
    "native_search_work_limit",
)
PARTIAL_PAGE_OPERATION = "native_package_partial_candidate_page"
PARTIAL_PAGE_UNIT = "candidate_rows"
PARTIAL_INSPECTION_OPERATION = "native_package_partial_subset_inspection"
PARTIAL_INSPECTION_UNIT = "subsets"
PARTIAL_REPLAY_OPERATION = "native_package_partial_replay"
PARTIAL_REPLAY_UNIT = "subsets"
type _Status = Literal["admissible", "limited", "contested", "blocked", "open"]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class NativePackagePartialOutcome(_Record):
    """One exact selected subset, with an explicit unresolved observation."""

    measures: tuple[str, ...]
    observation: Literal["measured", "unresolved"]
    scenario_status: _Status
    scenario_resource_state: Literal["within_limit", "exceeded", "not_established"]
    service_slots_used: int | None = Field(ge=0, strict=True)
    reason: str | None
    legal_basis: tuple[PackageLegalReading, ...]
    package_arm: PackageArmReading | None

    @model_validator(mode="before")
    @classmethod
    def _decode_count_wire(cls, value: object) -> object:
        payload = _decode_exact_count_fields(
            value, _PARTIAL_OUTCOME_COUNT_FIELDS, owner="native_package_partial_outcome"
        )
        if isinstance(payload, dict) and isinstance(payload.get("package_arm"), dict):
            payload["package_arm"] = _decode_exact_count_fields(
                payload["package_arm"],
                _PARTIAL_OUTCOME_COUNT_FIELDS,
                owner="native_package_partial_package_arm",
            )
        return payload

    @model_serializer(mode="wrap")
    def _serialize_count_wire(self, handler: SerializerFunctionWrapHandler) -> object:
        payload = _encode_exact_count_fields(handler(self), _PARTIAL_OUTCOME_COUNT_FIELDS)
        if isinstance(payload, dict) and isinstance(payload.get("package_arm"), dict):
            payload["package_arm"] = _encode_exact_count_fields(
                payload["package_arm"], _PARTIAL_OUTCOME_COUNT_FIELDS
            )
        return payload

    @model_validator(mode="after")
    def _meaning(self) -> Self:
        if self.measures != tuple(sorted(set(self.measures))):
            raise ValueError("native_package_partial_measure_roster_invalid")
        if tuple(item.measure_id for item in self.legal_basis) != self.measures:
            raise ValueError("native_package_partial_legal_denominator_mismatch")
        if self.package_arm is not None and frozenset(self.package_arm.measures) != frozenset(
            self.measures
        ):
            raise ValueError("native_package_partial_arm_scope_mismatch")
        if self.observation == "measured":
            if (
                self.package_arm is None
                or self.package_arm.composition_ref is None
                or self.service_slots_used is None
                or self.package_arm.service_slots_used != self.service_slots_used
                or self.scenario_resource_state == "not_established"
                or self.scenario_status == "open"
                or self.reason is not None
            ):
                raise ValueError("native_package_partial_measurement_invalid")
        elif (
            self.service_slots_used is not None
            or self.scenario_resource_state != "not_established"
            or self.reason is None
        ):
            raise ValueError("native_package_partial_unknown_value_invalid")
        elif self.scenario_status != (
            "open"
            if self.package_arm is None or self.package_arm.status == "admissible"
            else self.package_arm.status
        ):
            raise ValueError("native_package_partial_unknown_status_invalid")
        return self


class _PartialPage(_Record):
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = "polisyos.runtime.NativePackagePartialPage"
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1.0"

    selection: NativePackageSweepSelection
    basis_fingerprint: str = Field(min_length=1)
    page_limit: ResolvedLimit
    inspection_work_limit: ResolvedLimit
    page_size: int = Field(ge=1, strict=True)
    inspection_limit: int = Field(ge=1, strict=True)
    start_index: int = Field(ge=0, strict=True)
    inspected_subsets: int = Field(ge=1, strict=True)
    total_subsets: int = Field(ge=1, strict=True)
    next_index: int | None = Field(ge=0, strict=True)
    outcomes: tuple[NativePackagePartialOutcome, ...] = Field(min_length=1)

    @model_validator(mode="before")
    @classmethod
    def _decode_count_wire(cls, value: object) -> object:
        payload = _decode_exact_count_fields(
            value, _PARTIAL_PAGE_COUNT_FIELDS, owner="native_package_partial_page"
        )
        if isinstance(payload, dict):
            for name in ("page_limit", "inspection_work_limit"):
                if name in payload:
                    payload[name] = _normalize_resolved_limit_wire(payload[name])
        return payload

    @model_serializer(mode="wrap")
    def _serialize_count_wire(self, handler: SerializerFunctionWrapHandler) -> object:
        return _encode_exact_count_fields(handler(self), _PARTIAL_PAGE_COUNT_FIELDS)

    @model_validator(mode="after")
    def _interval(self) -> Self:
        end = self.start_index + self.inspected_subsets
        if (
            len(self.outcomes) != self.inspected_subsets
            or self.inspected_subsets > self.page_size
            or self.inspected_subsets > self.inspection_limit
            or end > self.total_subsets
            or self.next_index != (end if end < self.total_subsets else None)
        ):
            raise ValueError("native_package_partial_page_interval_invalid")
        require_partial_work_limits(
            self.page_limit,
            self.inspection_work_limit,
            page_size=self.page_size,
            inspection_count=self.inspection_limit,
        )
        for outcome in self.outcomes:
            if outcome.observation == "measured":
                if outcome.service_slots_used is None or outcome.package_arm is None:
                    raise ValueError("native_package_partial_measurement_invalid")
                exceeded = outcome.service_slots_used > self.selection.scenario_capacity
                if outcome.scenario_resource_state != (
                    "exceeded" if exceeded else "within_limit"
                ) or outcome.scenario_status != (
                    "blocked" if exceeded else outcome.package_arm.status
                ):
                    raise ValueError("native_package_partial_scenario_status_mismatch")
        return self


class _PartialReceipt(_Record):
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = "polisyos.runtime.NativePackagePartialSweep"
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1.0"

    selection: NativePackageSweepSelection
    page_refs: tuple[ArtifactRef, ...] = Field(min_length=1)
    page_limit: ResolvedLimit
    inspection_work_limit: ResolvedLimit
    replay_work_limit: ResolvedLimit

    @model_validator(mode="after")
    def _pages(self) -> Self:
        if any(
            ref.kind != NATIVE_PARTIAL_PAGE_KIND or ref.manifest_profile_sha256 is None
            for ref in self.page_refs
        ):
            raise ValueError("native_package_partial_selected_pages_required")
        identities = [(str(ref.artifact_id), ref.manifest_profile_sha256) for ref in self.page_refs]
        if len(identities) != len(set(identities)):
            raise ValueError("native_package_partial_duplicate_page")
        return self


class NativePackagePartialRead(_Record):
    """A replayed partial candidate traversal without a fabricated ranking."""

    result_ref: ArtifactRef
    selection: NativePackageSweepSelection
    page_refs: tuple[ArtifactRef, ...]
    inspected_subsets: int = Field(ge=0, strict=True)
    total_subsets: int = Field(ge=1, strict=True)
    measured_candidate_rows: int = Field(ge=0, strict=True)
    unresolved_candidate_rows: int = Field(ge=0, strict=True)
    enumeration_coverage: Literal["complete_selected_space", "open_selected_space"]
    coverage: Literal["open_selected_space"] = "open_selected_space"
    verified_evaluation_count: Literal[0] = 0
    ranking: None = None
    ranking_status: Literal["not_established"] = "not_established"
    next_cursor: NativePackageSweepCursor | None
    partial_page_limit: ResolvedLimit
    partial_inspection_limit: ResolvedLimit
    partial_replay_limit: ResolvedLimit
    work_profile_provenance: Literal["consumer_asserted"] = "consumer_asserted"
    native_search_attempts: int = Field(ge=0, strict=True)
    native_search_work_units: int = Field(ge=0, strict=True)
    native_search_work_limit: int = Field(ge=0, strict=True)
    native_search_charge: Decimal | None
    composition_limit: ResolvedLimit | None
    composition_direct_read_limits: CoreJsonReadLimits | None
    accounting_scope: Literal["native_design_search_only"] = "native_design_search_only"
    purpose: Literal["candidate_package_search"] = "candidate_package_search"
    trust_provenance: Literal["consumer_asserted"] = "consumer_asserted"
    currentness_observation: Literal["two_nonatomic_reads"] = "two_nonatomic_reads"
    may_not_use_for: tuple[str, ...] = (
        "complete_ranking_or_social_recommendation",
        "population_effect_authority",
        "independently_verified_resource_capacity",
        "source_rights_admission",
        "continuous_currentness_or_atomic_snapshot",
        "bounded_nested_source_admission_or_total_memory",
        "independent_deployment_authorization_or_total_memory",
        "publication_authority",
        "full_package_execution_cost",
        "native_sweep_inline_roster_beyond_portfolio_capacity",
    )

    @model_validator(mode="before")
    @classmethod
    def _decode_count_wire(cls, value: object) -> object:
        payload = _decode_exact_count_fields(
            value, _PARTIAL_READ_COUNT_FIELDS, owner="native_package_partial_read"
        )
        if isinstance(payload, dict):
            for name in (
                "partial_page_limit",
                "partial_inspection_limit",
                "partial_replay_limit",
                "composition_limit",
            ):
                if name in payload:
                    payload[name] = _normalize_resolved_limit_wire(payload[name])
        return payload

    @model_serializer(mode="wrap")
    def _serialize_count_wire(self, handler: SerializerFunctionWrapHandler) -> object:
        return _encode_exact_count_fields(handler(self), _PARTIAL_READ_COUNT_FIELDS)

    @model_validator(mode="after")
    def _denominator(self) -> Self:
        if self.measured_candidate_rows + self.unresolved_candidate_rows != self.inspected_subsets:
            raise ValueError("native_package_partial_outcome_denominator_mismatch")
        if (
            self.inspected_subsets > self.total_subsets
            or (self.enumeration_coverage == "complete_selected_space")
            != (self.inspected_subsets == self.total_subsets)
            or (self.next_cursor is None) != (self.inspected_subsets == self.total_subsets)
            or self.result_ref.manifest_profile_sha256 is None
        ):
            raise ValueError("native_package_partial_coverage_mismatch")
        if self.next_cursor is not None and self.next_cursor.next_index != self.inspected_subsets:
            raise ValueError("native_package_partial_cursor_position_mismatch")
        return self


def _require_limit(
    selected: ResolvedLimit | None,
    *,
    operation: str,
    unit: str,
    recorded: ResolvedLimit | None = None,
    requested_amount: int | None = None,
) -> ResolvedLimit:
    if selected is None:
        raise ValueError("native_package_partial_executor_work_limit_required")
    chosen = ResolvedLimit.model_validate(selected.model_dump(mode="python"))
    if chosen.operation != operation or chosen.unit != unit:
        raise ValueError("native_package_partial_executor_work_scope_mismatch")
    verified = verify_limit(
        recorded if recorded is not None else chosen,
        operation=operation,
        unit=unit,
        constraints=dict(chosen.constraints),
        profile_version=chosen.profile_version,
        requested=chosen.requested,
    )
    if verified.reason != "bounded" or verified.effective is None:
        raise ValueError("native_package_partial_executor_work_capacity_unavailable")
    if requested_amount is not None:
        if type(requested_amount) is not int or requested_amount < 1:
            raise ValueError("native_package_partial_requested_work_invalid")
        if requested_amount > verified.effective:
            raise ValueError("native_package_partial_executor_work_limit_exceeded")
    return verified


def require_partial_work_limits(
    page_limit: ResolvedLimit | None,
    inspection_work_limit: ResolvedLimit | None,
    *,
    recorded_page_limit: ResolvedLimit | None = None,
    recorded_inspection_limit: ResolvedLimit | None = None,
    page_size: int | None = None,
    inspection_count: int | None = None,
) -> tuple[ResolvedLimit, ResolvedLimit]:
    """Verify separately selected output and inspection caps against the executor."""
    return (
        _require_limit(
            page_limit,
            operation=PARTIAL_PAGE_OPERATION,
            unit=PARTIAL_PAGE_UNIT,
            recorded=recorded_page_limit,
            requested_amount=page_size,
        ),
        _require_limit(
            inspection_work_limit,
            operation=PARTIAL_INSPECTION_OPERATION,
            unit=PARTIAL_INSPECTION_UNIT,
            recorded=recorded_inspection_limit,
            requested_amount=inspection_count,
        ),
    )


def require_partial_replay_limit(
    selected: ResolvedLimit | None,
    *,
    recorded: ResolvedLimit | None = None,
    requested_amount: int | None = None,
) -> ResolvedLimit:
    """Verify the selected aggregate subset budget for one replay operation."""
    return _require_limit(
        selected,
        operation=PARTIAL_REPLAY_OPERATION,
        unit=PARTIAL_REPLAY_UNIT,
        recorded=recorded,
        requested_amount=requested_amount,
    )


def _fingerprint(
    selection: NativePackageSweepSelection,
    prepared: _Prepared,
    trust: PolicyPackageTrust,
    page_limit: ResolvedLimit,
    inspection_work_limit: ResolvedLimit,
) -> str:
    payload = {
        "basis": _BASIS,
        "order": "portfolio_cardinality_lexicographic_v1",
        "selection": selection.model_dump(mode="json"),
        "trust": trust.model_dump(mode="json"),
        "page_limit": page_limit.model_dump(mode="json"),
        "inspection_work_limit": inspection_work_limit.model_dump(mode="json"),
        "direct_read_limits": (
            asdict(prepared.composition_direct_read_limits)
            if prepared.composition_direct_read_limits is not None
            else None
        ),
        "portfolio": prepared.config.portfolio.model_dump(mode="json"),
        "case_id": prepared.case_id,
        "district": prepared.district,
        "capacity_limit": prepared.capacity_limit,
        "arms": [
            {"measures": sorted(key), "arm": arm.model_dump(mode="json")}
            for key, arm in sorted(prepared.arms.items(), key=lambda item: sorted(item[0]))
        ],
        "legal": [prepared.legal[key].model_dump(mode="json") for key in sorted(prepared.legal)],
    }
    return canon.content_hash(
        canon.to_canonical_bytes(payload, canon.CanonSpec(forbid_floats=False)), prefix=True
    )


def _outcome(
    store: FileSystemCAS, prepared: _Prepared, combination: PortfolioCombination
) -> NativePackagePartialOutcome:
    measures = tuple(sorted(combination.active_policy_ids))
    arm = prepared.arms.get(combination.active_policy_ids)
    legal = tuple(prepared.legal[measure] for measure in measures)
    if arm is None:
        return NativePackagePartialOutcome(
            measures=measures,
            observation="unresolved",
            scenario_status="open",
            scenario_resource_state="not_established",
            service_slots_used=None,
            reason="native_combination_not_calculated",
            legal_basis=legal,
            package_arm=None,
        )
    if arm.service_slots_used is not None and arm.composition_ref is None:
        raise ValueError("native_package_partial_measurement_source_missing")
    if arm.service_slots_used is None or arm.composition_ref is None:
        return NativePackagePartialOutcome(
            measures=measures,
            observation="unresolved",
            scenario_status="open" if arm.status == "admissible" else arm.status,
            scenario_resource_state="not_established",
            service_slots_used=None,
            reason="native_combination_measurement_not_established",
            legal_basis=legal,
            package_arm=arm,
        )
    result = _expected(store, prepared, combination)
    return NativePackagePartialOutcome(
        measures=measures,
        observation="measured",
        scenario_status=result.metrics["scenario_status"],
        scenario_resource_state=result.metrics["scenario_resource_state"],
        service_slots_used=arm.service_slots_used,
        reason=None,
        legal_basis=legal,
        package_arm=arm,
    )


def _page_inputs(page: _PartialPage) -> list[InputRef]:
    result = [input_ref_from_artifact_ref(page.selection.package_ref, role="native_package")]
    for index, outcome in enumerate(page.outcomes):
        if outcome.package_arm is not None and outcome.package_arm.composition_ref is not None:
            result.append(
                input_ref_from_artifact_ref(
                    outcome.package_arm.composition_ref, role=f"composition_{index:08d}"
                )
            )
    return result


def _receipt_inputs(receipt: _PartialReceipt) -> list[InputRef]:
    return [
        input_ref_from_artifact_ref(receipt.selection.package_ref, role="native_package"),
        *(
            input_ref_from_artifact_ref(ref, role=f"page_{index:08d}")
            for index, ref in enumerate(receipt.page_refs)
        ),
    ]


def _verify_page_count_wire(value: object) -> None:
    """Reject unsafe or untagged counts in a versioned page artifact."""
    if not isinstance(value, dict):
        raise ValueError("native_package_partial_page_mapping_required")
    _verify_exact_count_wire(value, _PARTIAL_PAGE_COUNT_FIELDS, owner="native_package_partial_page")
    selection = value.get("selection")
    _verify_exact_count_wire(
        selection, ("scenario_capacity",), owner="native_package_partial_selection"
    )
    outcomes = value.get("outcomes")
    if not isinstance(outcomes, list):
        raise ValueError("native_package_partial_outcomes_required")
    for outcome in outcomes:
        _verify_exact_count_wire(
            outcome, _PARTIAL_OUTCOME_COUNT_FIELDS, owner="native_package_partial_outcome"
        )
        arm = outcome.get("package_arm") if isinstance(outcome, dict) else None
        if arm is not None:
            _verify_exact_count_wire(
                arm, _PARTIAL_OUTCOME_COUNT_FIELDS, owner="native_package_partial_package_arm"
            )


def _verify_receipt_count_wire(value: object) -> None:
    """Reject untagged wide selection capacity in a versioned receipt."""
    if not isinstance(value, dict):
        raise ValueError("native_package_partial_receipt_mapping_required")
    _verify_exact_count_wire(
        value.get("selection"),
        ("scenario_capacity",),
        owner="native_package_partial_selection",
    )


def _save(store: FileSystemCAS, value: _PartialPage | _PartialReceipt) -> ArtifactRef:
    is_page = isinstance(value, _PartialPage)
    payload = value.model_dump(mode="json")
    schema_version = "1.1" if _contains_count_encoding(payload) else value.ARTIFACT_SCHEMA_VERSION
    return store.put_json(
        payload,
        PutOptions(
            kind=NATIVE_PARTIAL_PAGE_KIND if is_page else NATIVE_PARTIAL_SWEEP_KIND,
            media_type="application/json",
            schema=SchemaInfo(name=value.ARTIFACT_SCHEMA_NAME, version=schema_version),
            producer=_PRODUCER,
            inputs=_page_inputs(value) if is_page else _receipt_inputs(value),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )


def _read(
    store: FileSystemCAS, ref: ArtifactRef, *, limits: CoreJsonReadLimits, page: bool
) -> _PartialPage | _PartialReceipt:
    kind = NATIVE_PARTIAL_PAGE_KIND if page else NATIVE_PARTIAL_SWEEP_KIND
    model = _PartialPage if page else _PartialReceipt
    if (
        ref.kind != kind
        or ref.media_type != "application/json"
        or ref.manifest_profile_sha256 is None
    ):
        raise ValueError("native_package_partial_selected_ref_required")
    read = read_core_json_artifact_bounded(store, ref, limits=limits)
    schema = read.manifest.artifact_schema
    if schema.name != model.ARTIFACT_SCHEMA_NAME or schema.version not in ("1.0", "1.1"):
        raise ValueError("native_package_partial_schema_version_unsupported")
    if schema.version == "1.1":
        if page:
            _verify_page_count_wire(read.value)
        else:
            _verify_receipt_count_wire(read.value)
        if not _contains_count_encoding(read.value):
            raise ValueError("native_package_partial_wide_schema_requires_exact_count_tag")
    elif _contains_count_encoding(read.value):
        raise ValueError("native_package_partial_legacy_schema_has_count_encoding_tag")
    # The bounded artifact reader returns decoded Python containers. Strict
    # tuple fields in nested ResolvedLimit records must be validated from the
    # JSON wire representation, where arrays are the corresponding sequence.
    value = model.model_validate_json(json.dumps(read.value))
    expected_inputs = (
        _page_inputs(value) if isinstance(value, _PartialPage) else _receipt_inputs(value)
    )
    if (
        read.manifest.producer != _PRODUCER
        or read.manifest.artifact_schema
        != SchemaInfo(name=value.ARTIFACT_SCHEMA_NAME, version=schema.version)
        or read.manifest.inputs != expected_inputs
    ):
        raise ValueError("native_package_partial_lineage_mismatch")
    return value


def produce_prepared_native_package_partial_page(
    store: FileSystemCAS,
    selection: NativePackageSweepSelection,
    *,
    prepared: _Prepared,
    trust: PolicyPackageTrust,
    page_size: int,
    inspection_limit: int,
    continuation: NativePackageSweepCursor | None,
    page_limit: ResolvedLimit | None,
    inspection_work_limit: ResolvedLimit | None,
) -> ArtifactRef:
    """Save one bounded page, representing unavailable outcomes without a score."""
    selected_page, selected_inspection = require_partial_work_limits(
        page_limit,
        inspection_work_limit,
        page_size=page_size,
        inspection_count=inspection_limit,
    )
    fingerprint = _fingerprint(selection, prepared, trust, selected_page, selected_inspection)
    start = 0
    if continuation is not None:
        if continuation.space_fingerprint != fingerprint or continuation.evaluation_basis != _BASIS:
            raise ValueError("native_package_partial_continuation_basis_mismatch")
        start = continuation.next_index
    space = PortfolioSearchSpace(prepared.config.portfolio)
    page = space.enumerate_page(
        start_index=start, max_combinations=page_size, inspection_limit=inspection_limit
    )
    if not page.combinations or len(page.combinations) != page.inspected:
        raise ValueError("native_package_partial_subset_coverage_not_established")
    value = _PartialPage(
        selection=selection,
        basis_fingerprint=fingerprint,
        page_limit=selected_page,
        inspection_work_limit=selected_inspection,
        page_size=page_size,
        inspection_limit=inspection_limit,
        start_index=start,
        inspected_subsets=page.inspected,
        total_subsets=page.total_subsets,
        next_index=page.next_index,
        outcomes=tuple(_outcome(store, prepared, combination) for combination in page.combinations),
    )
    _require_same_scope(store, prepared, selection=selection, trust=trust)
    return _save(store, value)


def read_native_package_partial_page_raw(
    store: FileSystemCAS, ref: ArtifactRef, *, limits: CoreJsonReadLimits
) -> dict[str, Any]:
    """Read a bounded candidate page without claiming source currentness."""
    value = _read(store, ref, limits=limits, page=True)
    if not isinstance(value, _PartialPage):
        raise ValueError("native_package_partial_page_required")
    payload = _encode_exact_count_fields(
        {
            "page_ref": ref.model_dump(mode="json"),
            "purpose": "candidate_page_only",
            "trust_provenance": "not_applied_to_page_read",
            "currentness": "not_rechecked_by_page_reader",
            "coverage": "open_selected_space",
            "ranking": None,
            "ranking_status": "not_established",
            "verified_evaluation_count": 0,
            "selection": value.selection.model_dump(mode="json"),
            "partial_page_limit": value.page_limit.model_dump(mode="json"),
            "partial_inspection_limit": value.inspection_work_limit.model_dump(mode="json"),
            "work_profile_provenance": "consumer_asserted",
            "page_size": value.page_size,
            "inspection_limit": value.inspection_limit,
            "start_index": value.start_index,
            "inspected_subsets": value.inspected_subsets,
            "total_subsets": value.total_subsets,
            "next_cursor": (
                NativePackageSweepCursor.from_exact_index(
                    space_fingerprint=value.basis_fingerprint,
                    evaluation_basis=_BASIS,
                    next_index=value.next_index,
                ).model_dump(mode="json")
                if value.next_index is not None
                else None
            ),
            "results": [row.model_dump(mode="json") for row in value.outcomes],
        },
        _PARTIAL_PAGE_COUNT_FIELDS,
    )
    if not isinstance(payload, dict):
        raise TypeError("native_package_partial_raw_page_projection_invalid")
    return payload


@dataclass(frozen=True, slots=True)
class _PartialSummary:
    inspected: int
    total: int
    measured: int
    unresolved: int
    next_cursor: NativePackageSweepCursor | None
    native_search_attempts: int
    native_search_work_units: int
    native_search_work_limit: int
    native_search_charge: Decimal | None
    composition_limit: ResolvedLimit | None
    composition_direct_read_limits: CoreJsonReadLimits | None


def _verify_pages(
    store: FileSystemCAS,
    receipt: _PartialReceipt,
    *,
    trust: PolicyPackageTrust,
    limits: CoreJsonReadLimits,
    page_limit: ResolvedLimit | None,
    inspection_work_limit: ResolvedLimit | None,
    replay_work_limit: ResolvedLimit | None,
) -> _PartialSummary:
    selected_page, selected_inspection = require_partial_work_limits(
        page_limit,
        inspection_work_limit,
        recorded_page_limit=receipt.page_limit,
        recorded_inspection_limit=receipt.inspection_work_limit,
    )
    selected_replay = require_partial_replay_limit(
        replay_work_limit,
        recorded=receipt.replay_work_limit,
        requested_amount=len(receipt.page_refs),
    )
    prepared = _prepare(
        store,
        receipt.selection,
        trust=trust,
        page_size=1,
        inspection_limit=1,
        allow_partial=True,
    )
    fingerprint = _fingerprint(
        receipt.selection, prepared, trust, selected_page, selected_inspection
    )
    space = PortfolioSearchSpace(prepared.config.portfolio)
    next_index = 0
    total = None
    measured = 0
    unresolved = 0
    for ref in receipt.page_refs:
        page = _read(store, ref, limits=limits, page=True)
        if not isinstance(page, _PartialPage):
            raise ValueError("native_package_partial_page_required")
        require_partial_work_limits(
            selected_page,
            selected_inspection,
            recorded_page_limit=page.page_limit,
            recorded_inspection_limit=page.inspection_work_limit,
            page_size=page.page_size,
            inspection_count=page.inspection_limit,
        )
        if (
            page.selection != receipt.selection
            or page.basis_fingerprint != fingerprint
            or page.start_index != next_index
        ):
            raise ValueError("native_package_partial_page_basis_or_sequence_mismatch")
        require_partial_replay_limit(
            selected_replay, requested_amount=next_index + page.inspected_subsets
        )
        expected_page = space.enumerate_page(
            start_index=page.start_index,
            max_combinations=page.page_size,
            inspection_limit=page.inspection_limit,
        )
        if (
            expected_page.inspected != page.inspected_subsets
            or expected_page.total_subsets != page.total_subsets
            or expected_page.next_index != page.next_index
            or tuple(_outcome(store, prepared, item) for item in expected_page.combinations)
            != page.outcomes
        ):
            raise ValueError("native_package_partial_saved_outcome_mismatch")
        measured += sum(item.observation == "measured" for item in page.outcomes)
        unresolved += sum(item.observation == "unresolved" for item in page.outcomes)
        total = page.total_subsets
        next_index = page.start_index + page.inspected_subsets
    if total is None:
        raise ValueError("native_package_partial_pages_required")
    _require_same_scope(store, prepared, selection=receipt.selection, trust=trust)
    return _PartialSummary(
        inspected=next_index,
        total=total,
        measured=measured,
        unresolved=unresolved,
        next_cursor=(
            NativePackageSweepCursor.from_exact_index(
                space_fingerprint=fingerprint, evaluation_basis=_BASIS, next_index=next_index
            )
            if next_index < total
            else None
        ),
        native_search_attempts=prepared.attempts,
        native_search_work_units=prepared.work_units,
        native_search_work_limit=prepared.work_limit,
        native_search_charge=prepared.charge,
        composition_limit=prepared.composition_limit,
        composition_direct_read_limits=prepared.composition_direct_read_limits,
    )


def persist_native_package_partial_sweep(
    store: FileSystemCAS,
    selection: NativePackageSweepSelection,
    page_refs: tuple[ArtifactRef, ...],
    *,
    trust: PolicyPackageTrust,
    limits: CoreJsonReadLimits,
    page_limit: ResolvedLimit | None,
    inspection_work_limit: ResolvedLimit | None,
    replay_work_limit: ResolvedLimit | None,
) -> ArtifactRef:
    """Verify and persist ordered pages without presenting unresolved values as zero."""
    selected_page, selected_inspection = require_partial_work_limits(
        page_limit, inspection_work_limit
    )
    selected_replay = require_partial_replay_limit(
        replay_work_limit, requested_amount=len(page_refs)
    )
    receipt = _PartialReceipt(
        selection=selection,
        page_refs=page_refs,
        page_limit=selected_page,
        inspection_work_limit=selected_inspection,
        replay_work_limit=selected_replay,
    )
    _verify_pages(
        store,
        receipt,
        trust=trust,
        limits=limits,
        page_limit=selected_page,
        inspection_work_limit=selected_inspection,
        replay_work_limit=selected_replay,
    )
    return _save(store, receipt)


def read_native_package_partial_sweep(
    store: FileSystemCAS,
    ref: ArtifactRef,
    *,
    trust: PolicyPackageTrust,
    limits: CoreJsonReadLimits,
    page_limit: ResolvedLimit | None,
    inspection_work_limit: ResolvedLimit | None,
    replay_work_limit: ResolvedLimit | None,
) -> NativePackagePartialRead:
    """Reopen and reconcile a saved partial sweep against its current native basis."""
    receipt = _read(store, ref, limits=limits, page=False)
    if not isinstance(receipt, _PartialReceipt):
        raise ValueError("native_package_partial_receipt_required")
    selected_page, selected_inspection = require_partial_work_limits(
        page_limit,
        inspection_work_limit,
        recorded_page_limit=receipt.page_limit,
        recorded_inspection_limit=receipt.inspection_work_limit,
    )
    selected_replay = require_partial_replay_limit(
        replay_work_limit,
        recorded=receipt.replay_work_limit,
        requested_amount=len(receipt.page_refs),
    )
    summary = _verify_pages(
        store,
        receipt,
        trust=trust,
        limits=limits,
        page_limit=selected_page,
        inspection_work_limit=selected_inspection,
        replay_work_limit=selected_replay,
    )
    return NativePackagePartialRead(
        result_ref=ref,
        selection=receipt.selection,
        page_refs=receipt.page_refs,
        inspected_subsets=summary.inspected,
        total_subsets=summary.total,
        measured_candidate_rows=summary.measured,
        unresolved_candidate_rows=summary.unresolved,
        enumeration_coverage=(
            "complete_selected_space"
            if summary.inspected == summary.total
            else "open_selected_space"
        ),
        next_cursor=summary.next_cursor,
        partial_page_limit=selected_page,
        partial_inspection_limit=selected_inspection,
        partial_replay_limit=selected_replay,
        native_search_attempts=summary.native_search_attempts,
        native_search_work_units=summary.native_search_work_units,
        native_search_work_limit=summary.native_search_work_limit,
        native_search_charge=summary.native_search_charge,
        composition_limit=summary.composition_limit,
        composition_direct_read_limits=summary.composition_direct_read_limits,
    )
