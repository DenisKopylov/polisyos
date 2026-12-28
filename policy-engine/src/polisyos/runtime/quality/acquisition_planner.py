"""Evidence acquisition decision-boundary planner.

The planner implements ADR-0166 as a runtime routing artifact: evidence gaps are
mapped to eligible strategies before VOI ranking is considered. The resulting
records are governance and closeout inputs; they do not satisfy domain evidence
slots.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import weakref
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence, Set
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from importlib import import_module
from numbers import Number, Rational, Real
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol, Self, cast

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
    model_validator,
)

from polisyos.common import serialization
from polisyos.core import artifacts, canon
from polisyos.core import errors as core_errors
from polisyos.core.artifacts import (
    ensure_ir_artifact_store as _ensure_ir_artifact_store,
)
from polisyos.data_requirement import (
    CapabilityRequirementResolution,
    DataRequirementBasisResolution,
    DataRequirementCompilationReport,
    DataRequirementSpec,
    data_requirement_compilation_event_ref,
    verify_candidate_scope_occurrence_profile,
)
from polisyos.pdc import (
    SearchTerminalKind,
    SearchTerminalState,
    VOISelectionAudit,
    strip_gy_volatile_fields,
)
from polisyos.runtime.quality.acquisition_measurement_handoff import (
    MeasurementAcquisitionHandoff,
    reopen_measurement_acquisition_handoff,
)
from polisyos.runtime.quality.substrate_registry import (
    SubstrateRegistration,
    SubstrateRegistry,
    SubstrateRegistryError,
    register_substrate_entry,
)

if TYPE_CHECKING:
    from polisyos.core.artifacts import ArtifactStore
    from polisyos.core.contracts.control import DataNeed, FetchPlan
    from polisyos.core.derivations import TransformFamilyRegistry
    from polisyos.data_forge.read_api import academic
    from polisyos.data_forge.read_api.catalog import (
        CanonicalAcquisitionAuthority,
        CatalogRunProfile,
        ResolvedAcquisitionAuthority,
    )
    from polisyos.fabric import FastLaneResolutionPolicy
    from polisyos.fabric.retrieval.service import (
        FetchCapturePostflightView,
        FetchCapturePreflightView,
    )
    from polisyos.runtime.quality.acquisition_executor import LiveCatalogExecutionConstraints
    from polisyos.runtime.quality.cycle_substrate import VerifiedNLJobScope
    from polisyos.runtime.quality.design_problem import DesignProblem
    from polisyos.runtime.quality.production_grounding_calibration import (
        ProductionCG2CalibrationSource,
        SourceGroundingRequest,
    )
    from polisyos.runtime.quality.substrate_registry import CatalogServingSourcePaths

_VERIFIED_SOURCE_EMISSIONS: dict[int, tuple[weakref.ReferenceType, bytes, object]] = {}
_VERIFIED_RECEIPT_EMISSIONS: dict[int, tuple[weakref.ReferenceType, bytes, object]] = {}
_UNSPECIFIED_EMISSION_CONTEXT = object()


def _require_finite_numeric_projection(model: BaseModel) -> None:
    """Reject non-finite or unsupported numerics visible in the Python projection."""
    try:
        pending: list[object] = [model.model_dump(mode="python")]
        visited: set[int] = set()
        while pending:
            value = pending.pop()
            if isinstance(value, Decimal):
                if not value.is_finite():
                    raise AcquisitionPlannerBindingError("acquisition_model_nonfinite_numeric")
            elif isinstance(value, Rational):
                # Integers and fractions are finite without conversion to float.
                continue
            elif isinstance(value, Real):
                try:
                    finite = math.isfinite(value)
                except (OverflowError, TypeError, ValueError) as exc:
                    raise AcquisitionPlannerBindingError(
                        "acquisition_model_numeric_unsupported"
                    ) from exc
                if not finite:
                    try:
                        nonfinite = value != value or value in (math.inf, -math.inf)
                    except (OverflowError, TypeError, ValueError) as exc:
                        raise AcquisitionPlannerBindingError(
                            "acquisition_model_numeric_unsupported"
                        ) from exc
                    if not nonfinite:
                        raise AcquisitionPlannerBindingError(
                            "acquisition_model_numeric_unsupported"
                        )
                    raise AcquisitionPlannerBindingError("acquisition_model_nonfinite_numeric")
            elif isinstance(value, complex):
                if not math.isfinite(value.real) or not math.isfinite(value.imag):
                    raise AcquisitionPlannerBindingError("acquisition_model_nonfinite_numeric")
            elif isinstance(value, Number):
                raise AcquisitionPlannerBindingError("acquisition_model_numeric_unsupported")
            elif isinstance(value, Mapping):
                if id(value) not in visited:
                    visited.add(id(value))
                    pending.extend(value.keys())
                    pending.extend(value.values())
            elif (
                isinstance(value, Sequence | Set)
                and not isinstance(value, str | bytes | bytearray | memoryview)
                and id(value) not in visited
            ):
                visited.add(id(value))
                pending.extend(value)
    except AcquisitionPlannerBindingError:
        raise
    except (TypeError, ValueError) as exc:
        raise AcquisitionPlannerBindingError("acquisition_model_python_projection_invalid") from exc


def _canonical_model_bytes(model: BaseModel) -> bytes:
    _require_finite_numeric_projection(model)
    return json.dumps(
        model.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode()


def _serialize_capability_requirement_resolution_presence(
    model: BaseModel, handler: SerializerFunctionWrapHandler
) -> object:
    """Preserve absence of the additive resolution field on older wire rows.

    The carrier wrappers intentionally omit return annotations so Pydantic can
    infer their JSON Schema from each model rather than collapsing it to object.
    """

    payload = handler(model)
    if isinstance(payload, dict):
        for field_name in (
            "capability_requirement_resolutions",
            "planning_context_hash",
            "planning_binding_hash",
            "planner_report_ref",
            "requirement_basis_binding",
            "basis_limitation_code",
            "cost_estimation_status",
        ):
            if field_name not in model.model_fields_set or (
                field_name != "capability_requirement_resolutions"
                and getattr(model, field_name, None) is None
            ):
                payload.pop(field_name, None)
    return payload


def _seal_emission(model: BaseModel, registry: dict, context: object = None) -> None:
    identity = id(model)

    def release(reference: weakref.ReferenceType) -> None:
        current = registry.get(identity)
        if current is not None and current[0] is reference:
            registry.pop(identity, None)

    registry[identity] = (
        weakref.ref(model, release),
        _canonical_model_bytes(model),
        context,
    )


def _emission_is_sealed(
    model: BaseModel, registry: dict, context: object = _UNSPECIFIED_EMISSION_CONTEXT
) -> bool:
    stored = registry.get(id(model))
    try:
        return bool(
            stored is not None
            and stored[0]() is model
            and stored[1] == _canonical_model_bytes(model)
            and (context is _UNSPECIFIED_EMISSION_CONTEXT or stored[2] == context)
        )
    except (TypeError, ValueError):
        return False


def _validated_catalog_run_profile(value: object | None) -> CatalogRunProfile | None:
    """Validate caller-selected catalog scope without supplying a default."""
    if value is None:
        return None
    from polisyos.data_forge.read_api.catalog import (
        CatalogSelectionError,
        validate_catalog_run_profile,
    )

    if not isinstance(value, str):
        raise CatalogSelectionError("unsupported_run_profile", repr(value))
    return validate_catalog_run_profile(value)


ACQUISITION_PLANNER_SCHEMA_VERSION = "policyos.runtime.acquisition_planner.v1"
ACQUISITION_PLANNER_KIND = "runtime.acquisition_planner_report"
ACQUISITION_PLANNER_SCHEMA_NAME = "polisyos.runtime.quality.AcquisitionPlannerReport"
ACQUISITION_PLANNER_SCHEMA_VERSION_SHORT = "1.1"
ACQUISITION_PLANNER_REPORT_KEY = "acquisition_planner_report"
ACQUISITION_PLANNER_GATE_LAYER = "acquisition_planner"
ACQUISITION_PLANNER_GATE_PHASE = "evidence_acquisition_boundary"
ACQUISITION_RECEIPT_SCHEMA_VERSION = "policyos.runtime.quality.acquisition_receipt.v1"
ACQUISITION_RECEIPT_KIND = "runtime.quality.acquisition_receipt"
DATA_REQUIREMENT_COMPILATION_ARTIFACT_KIND = "runtime.data_requirement_compilation_report"
DATA_REQUIREMENT_COMPILATION_ARTIFACT_SCHEMA = (
    "polisyos.data_requirement.DataRequirementCompilationReport"
)
_UNVERIFIED_W6_OBLIGATION_SOURCE_RULE_REF = (
    "policyos.data_requirement.unverified_obligation_source.v1"
)


class AcquisitionPlannerBindingError(ValueError):
    """Fail-closed mismatch between one N7 plan, its complete input and CAS readback."""

    def __init__(self, *args: object, source_refusal_code: str | None = None) -> None:
        """Keep existing ValueError arguments and an optional actual source cause."""
        self.source_refusal_code = source_refusal_code
        super().__init__(*args)


class _FabricCaptureError(Exception):
    """Carry an internal capture error to the gateway's sole failure classifier."""

    def __init__(self, failure: Exception) -> None:
        self.failure = failure
        super().__init__(str(failure))


ACQUISITION_FAMILY_DENOMINATOR = (
    "ID",
    "CERT",
    "COV",
    "HV",
    "HKG",
    "ADV",
    "AUD",
    "SAFE",
)
DEFAULT_ACQUISITION_TTL_SECONDS = 7 * 24 * 60 * 60

_REPORT_KEYS = (
    "acquisition_planner_report",
    "evidence_acquisition_planner",
    "evidence_acquisition_report",
    "acquisition_planner",
)
_SERIOUS_AUTHORITY_LEVELS = frozenset({"governed", "production", "serious_runtime"})
_LOGGER = logging.getLogger(__name__)
_VOI_PER_COST_THRESHOLD = 0.0001
_SCORED_ACQUISITION_FAMILIES = frozenset({"ID", "CERT", "COV"})
_HOOK_ONLY_ACQUISITION_FAMILIES = frozenset({"HV", "HKG", "ADV", "AUD", "SAFE"})
_REVALIDATION_STAGES = ("identification", "calibration", "value_set", "grounding")
_GROUNDED_STATUSES = frozenset({"current_valid", "grounded_shadow"})
_REAL_OWNER_COMPONENT_PREFIXES = (
    "fabric.retrieval",
    "fabric.ingestion",
    "fabric.data_plane",
    "data_forge.skg",
    "data_forge.openalex",
    "polisyos.fabric",
    "polisyos.data_forge",
)
_FABRIC_CAPTURE_MODE_METADATA_KEY = "fabric_capture_mode"
_FABRIC_CAPTURE_MODE_PERSISTED_PAYLOAD = "persisted_payload"
_ACQUISITION_RATE_BASIS = {
    "enumerator_day_usd": 180.0,
    "expert_hour_usd": 125.0,
    "data_license_day_usd": 60.0,
    "registry_extract_base_usd": 450.0,
}
_ACQUISITION_GAP_BASIS = {
    "local_tourism_site_traffic": {
        "basis_ref": "gap-cost-basis:local_tourism_site_traffic:v1",
        "collection_mode": "site-count intercept survey plus mobile-footfall panel",
        "enumerator_days": 10,
        "expert_hours": 8,
        "data_license_days": 14,
        "calendar_days": 21,
        "authority_gain_base": 0.72,
        "decision_value_base": 0.82,
    },
    "administrative_tax_receipts": {
        "basis_ref": "gap-cost-basis:administrative_tax_receipts:v1",
        "collection_mode": "municipal registry extract plus treasury time-series check",
        "registry_extracts": 1,
        "expert_hours": 5,
        "data_license_days": 3,
        "calendar_days": 9,
        "authority_gain_base": 0.58,
        "decision_value_base": 0.74,
    },
}


class AcquisitionStrategy(StrEnum):
    """Canonical ADR-0166 acquisition strategy values."""

    PUBLIC_REGISTRY = "public_registry"
    AGENCY_REQUEST = "agency_request"
    SURVEY = "survey"
    CONSULTATION = "consultation"
    LEGAL_CORPUS_EXPANSION = "legal_corpus_expansion"
    ACADEMIC_RETRIEVAL = "academic_retrieval"
    PRODUCTION_SNAPSHOT_BUILD = "production_snapshot_build"
    SOURCE_CONTRACT_REMEDIATION = "source_contract_remediation"
    METHOD_REMEDIATION = "method_remediation"
    PROXY_WITH_DEGRADED_AUTHORITY = "proxy_with_degraded_authority"
    ACCEPTED_DEFICIT = "accepted_deficit"
    RERUN = "rerun"
    PUBLISH_WITH_LIMITATION = "publish_with_limitation"
    CLOSEOUT_BLOCK = "closeout_block"


@dataclass(frozen=True, slots=True)
class MeasurementVOIRankingBinding:
    """Select one CAS-backed measurement comparison for one exact acquisition route.

    This binding only chooses which already-persisted Scientist comparison may
    be considered for one named gap. It does not grant source access or action
    authority; the reopened report remains a conditional recommendation.
    """

    store: ArtifactStore
    report_ref: artifacts.ArtifactRef
    gap_id: str
    strategy: AcquisitionStrategy
    objective_id: str

    @staticmethod
    def target_digest(
        *, run_id: str, gap: AcquisitionGap, strategy: AcquisitionStrategy, objective_id: str
    ) -> str:
        """Bind the owner's persisted comparison to the exact normalized routing input."""
        return _stable_content_hash(
            {
                "schema_version": "policyos.runtime.measurement_ranking_target.v1",
                "run_id": run_id,
                "gap": gap.model_dump(mode="json"),
                "strategy": strategy.value,
                "objective_id": objective_id,
            }
        )

    def __post_init__(self) -> None:
        """Reject wildcard or ambiguous routing selections before reading CAS."""
        if (
            type(self.report_ref) is not artifacts.ArtifactRef
            or self.report_ref.manifest_profile_sha256 is None
        ):
            raise ValueError("measurement_voi_report_ref_not_selected")
        if (
            type(self.gap_id) is not str
            or not self.gap_id
            or self.gap_id != self.gap_id.strip()
            or self.gap_id == "*"
        ):
            raise ValueError("measurement_voi_gap_binding_must_be_exact")
        if type(self.strategy) is not AcquisitionStrategy:
            raise ValueError("measurement_voi_strategy_binding_must_be_exact")
        if (
            type(self.objective_id) is not str
            or not self.objective_id
            or self.objective_id != self.objective_id.strip()
        ):
            raise ValueError("measurement_voi_objective_binding_must_be_exact")


class PlannerAcquisitionCostScheduleRow(BaseModel):
    """One named planner-owned acquisition cost basis."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    missing_distribution: str = Field(min_length=1)
    basis_ref: str = Field(min_length=1)
    collection_mode: str = Field(min_length=1)
    enumerator_days: float = Field(default=0.0, ge=0.0)
    registry_extracts: float = Field(default=0.0, ge=0.0)
    expert_hours: float = Field(default=0.0, ge=0.0)
    data_license_days: float = Field(default=0.0, ge=0.0)
    calendar_days: int = Field(ge=0)


class PlannerAcquisitionCostSchedule(BaseModel):
    """Versioned planner-owned schedule for actionable cost records."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["PlannerAcquisitionCostSchedule@1.0"]
    schedule_ref: Literal["planner-acquisition-cost-schedule:1.0"]
    owner_ref: Literal["polisyos.runtime.quality.acquisition_planner"]
    authority_purpose: Literal["costing_and_provenance_only"]
    effective_at: datetime
    rule_version: str
    currency: Literal["USD"]
    rate_basis: dict[str, float]
    rows: tuple[PlannerAcquisitionCostScheduleRow, ...] = Field(min_length=1)
    schedule_content_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _content_hash_is_recomputed(self) -> Self:
        if set(self.rate_basis) != set(_ACQUISITION_RATE_BASIS) or any(
            rate <= 0.0 for rate in self.rate_basis.values()
        ):
            raise ValueError("schedule_rate_basis_invalid")
        distributions = tuple(row.missing_distribution for row in self.rows)
        if len(set(distributions)) != len(distributions):
            raise ValueError("schedule_gap_basis_duplicate")
        payload = self.model_dump(mode="json", exclude={"schedule_content_hash"})
        if self.schedule_content_hash != _stable_content_hash(payload):
            raise ValueError("schedule_content_hash_mismatch")
        return self


class AcquisitionCostLineItem(BaseModel):
    """One quantity-times-rate term in an acquisition cost record."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    line_item_id: str = Field(min_length=1)
    quantity: float = Field(gt=0.0)
    rate_name: str = Field(min_length=1)
    unit_rate: float = Field(gt=0.0)
    amount: float = Field(gt=0.0)

    @model_validator(mode="after")
    def _amount_is_recomputed(self) -> Self:
        if self.amount != round(self.quantity * self.unit_rate, 2):
            raise ValueError("cost_line_item_amount_mismatch")
        return self


class AcquisitionCostBasisRecord(BaseModel):
    """Separate strict planner output that may authorize a displayed cost."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["AcquisitionCostBasisRecord@1.0", "AcquisitionCostBasisRecord@1.1"]
    record_ref: str = Field(min_length=1)
    record_content_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    schedule_ref: str
    schedule_content_hash: str
    basis_ref: str
    missing_distribution: str
    collection_mode: str
    strategy: AcquisitionStrategy
    currency: Literal["USD"]
    effective_at: datetime
    rule_version: str
    calendar_days: int
    expert_hours: float
    line_items: tuple[AcquisitionCostLineItem, ...] = Field(min_length=1)
    total_amount: float = Field(gt=0.0)
    owner_declared_profile_ref: artifacts.ArtifactRef | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _totals_and_hash_are_recomputed(self) -> Self:
        if self.schema_version == "AcquisitionCostBasisRecord@1.0":
            if (
                self.owner_declared_profile_ref is not None
                or "owner_declared_profile_ref" in self.model_fields_set
            ):
                raise ValueError("cost_basis_legacy_profile_field_forbidden")
        elif (
            type(self.owner_declared_profile_ref) is not artifacts.ArtifactRef
            or self.owner_declared_profile_ref.kind != _NATIVE_DERIVATION_LEAF_COST_PROFILE_KIND
            or self.owner_declared_profile_ref.media_type != "application/json"
            or self.owner_declared_profile_ref.manifest_profile_sha256 is None
        ):
            raise ValueError("cost_basis_owner_profile_ref_required")
        if self.total_amount != round(sum(item.amount for item in self.line_items), 2):
            raise ValueError("cost_basis_total_mismatch")
        payload = self.model_dump(mode="json", exclude={"record_content_hash"})
        if self.record_content_hash != _stable_content_hash(payload):
            raise ValueError("cost_basis_content_hash_mismatch")
        return self


class OrdinaryAcquisitionOfferScope(BaseModel):
    """Identity of the one costed N7 source requirement shared by its offers."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tenant_id: str = Field(min_length=1, strict=True)
    cell_id: str = Field(min_length=1, strict=True)
    run_id: str = Field(min_length=1, strict=True)
    source_job_id: str = Field(min_length=1, strict=True)
    design_problem_ref: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    candidate_id: str = Field(min_length=1, strict=True)
    compiled_ref: artifacts.ArtifactRef
    scenario_id: str = Field(min_length=1, strict=True)
    planner_report_ref: artifacts.ArtifactRef
    planner_record_id: str = Field(min_length=1, strict=True)
    compiled_requirement_ref: str = Field(min_length=1, strict=True)
    source_gap_id: str = Field(min_length=1, strict=True)
    canonical_variable_id: str = Field(min_length=1, strict=True)
    canonical_unit: str = Field(min_length=1, strict=True)
    country_code: str = Field(pattern=r"^[A-Z]{3}$")
    year: int = Field(ge=1960, le=2200, strict=True)

    @model_validator(mode="after")
    def _selected_owner_refs(self) -> Self:
        if self.compiled_ref.kind != "runtime.compiled_recursive_generation_cycle" or any(
            ref.media_type != "application/json" or ref.manifest_profile_sha256 is None
            for ref in (self.compiled_ref, self.planner_report_ref)
        ):
            raise ValueError("ordinary_acquisition_offer_scope_ref_unselected")
        return self


class OrdinaryAcquisitionOffer(BaseModel):
    """Deployment selection of a supplier at the owner's cost for one N7 requirement."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["polisyos.runtime.ordinary_acquisition_offer.v1"] = (
        "polisyos.runtime.ordinary_acquisition_offer.v1"
    )
    scope: OrdinaryAcquisitionOfferScope
    supplier_ref: artifacts.ArtifactRef
    cost_basis_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    effective_at: datetime
    expires_at: datetime
    measurement_handoff: MeasurementAcquisitionHandoff | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _selected_supplier_and_window(self) -> Self:
        if (
            self.supplier_ref.kind != "catalog.acquisition_supplier_declaration"
            or self.supplier_ref.media_type != "application/json"
            or self.supplier_ref.manifest_profile_sha256 is None
        ):
            raise ValueError("ordinary_acquisition_offer_supplier_ref_unselected")
        if (
            any(t.utcoffset() is None for t in (self.effective_at, self.expires_at))
            or self.effective_at >= self.expires_at
        ):
            raise ValueError("ordinary_acquisition_offer_window_invalid")
        return self

    @property
    def content_hash(self) -> str:
        """Hash the complete scoped selection for the existing route identity."""
        return _stable_content_hash(self.model_dump(mode="json"))


@dataclass(frozen=True, slots=True)
class VerifiedOrdinaryAcquisitionOffer:
    """Owner-recomputed source and cost available for contextual route selection."""

    declaration: OrdinaryAcquisitionOffer
    source: ResolvedAcquisitionAuthority
    cost_basis: AcquisitionCostBasisRecord


_NATIVE_DERIVATION_LEAF_COST_PROFILE_KIND = "runtime.quality.native_derivation_leaf_cost_profile"
_NATIVE_DERIVATION_LEAF_COST_PROFILE_SCHEMA = (
    "polisyos.runtime.quality.NativeDerivationLeafCostProfile"
)
_NATIVE_DERIVATION_LEAF_COST_SCOPE_REF_KINDS: tuple[tuple[str, str], ...] = (
    ("configured_port_source_ref", "runtime.quality.n7_configured_candidate_port_source"),
    ("planner_report_ref", ACQUISITION_PLANNER_KIND),
    ("derivation_bundle_ref", "runtime.quality.n7_derivation_bundle"),
    ("obligation_set_ref", "runtime.quality.model_input_obligation_set"),
    ("selected_supplier_ref", ""),
)


class NativeDerivationLeafCostProfileScope(BaseModel):
    """Bind one owner-declared cost quote to an exact selected N7 source leaf."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tenant_id: str = Field(min_length=1, strict=True)
    cell_id: str = Field(min_length=1, strict=True)
    run_id: str = Field(min_length=1, strict=True)
    source_job_id: str = Field(min_length=1, strict=True)
    configured_port_source_ref: artifacts.ArtifactRef
    planner_report_ref: artifacts.ArtifactRef
    derivation_bundle_ref: artifacts.ArtifactRef
    obligation_set_ref: artifacts.ArtifactRef
    source_node_id: str = Field(min_length=1, strict=True)
    requirement_gap_id: str = Field(min_length=1, strict=True)
    compiled_requirement_ref: str = Field(min_length=1, strict=True)
    planner_record_id: str = Field(min_length=1, strict=True)
    strategy: AcquisitionStrategy
    selected_supplier_ref: artifacts.ArtifactRef
    missing_distribution: str = Field(min_length=1, strict=True)

    @model_validator(mode="after")
    def _selected_sources_are_exact(self) -> Self:
        for field_name, expected_kind in _NATIVE_DERIVATION_LEAF_COST_SCOPE_REF_KINDS:
            ref = getattr(self, field_name)
            if (
                type(ref) is not artifacts.ArtifactRef
                or (expected_kind and ref.kind != expected_kind)
                or ref.media_type != "application/json"
                or ref.manifest_profile_sha256 is None
            ):
                raise ValueError("native_derivation_leaf_cost_scope_ref_invalid")
        return self


class NativeDerivationLeafCostProfile(BaseModel):
    """Record a selected external quote's owner-declared terms for candidate routing."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["polisyos.runtime.native_derivation_leaf_cost_profile.v1"] = (
        "polisyos.runtime.native_derivation_leaf_cost_profile.v1"
    )
    authority_purpose: Literal["costing_and_provenance_only"] = "costing_and_provenance_only"
    scope: NativeDerivationLeafCostProfileScope
    quote_evidence_ref: artifacts.ArtifactRef
    effective_at: datetime
    expires_at: datetime
    rule_version: str = Field(min_length=1, strict=True)
    collection_mode: str = Field(min_length=1, strict=True)
    currency: Literal["USD"] = "USD"
    line_items: tuple[AcquisitionCostLineItem, ...] = Field(min_length=1)
    quantity_unit_by_line_item: dict[str, str]
    calendar_days: int = Field(ge=0, strict=True)
    expert_hours: float = Field(ge=0.0, strict=True, allow_inf_nan=False)
    content_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")

    @field_validator("quantity_unit_by_line_item", mode="before")
    @classmethod
    def _unit_mapping_is_owner_declared_text(cls, value: object) -> object:
        if not isinstance(value, Mapping) or any(
            type(key) is not str or type(unit) is not str for key, unit in value.items()
        ):
            raise ValueError("native_derivation_leaf_cost_quantity_units_untyped")
        return value

    @model_validator(mode="after")
    def _bind_quote_terms(self) -> Self:
        quote_ref = self.quote_evidence_ref
        if (
            type(quote_ref) is not artifacts.ArtifactRef
            or quote_ref.media_type != "application/json"
            or quote_ref.manifest_profile_sha256 is None
        ):
            raise ValueError("native_derivation_leaf_cost_quote_ref_invalid")
        for timestamp in (self.effective_at, self.expires_at):
            if timestamp.tzinfo is None or timestamp.utcoffset() is None:
                raise ValueError("native_derivation_leaf_cost_profile_time_not_aware")
        if self.expires_at <= self.effective_at:
            raise ValueError("native_derivation_leaf_cost_profile_window_invalid")
        if any(
            not math.isfinite(value)
            for item in self.line_items
            for value in (item.quantity, item.unit_rate, item.amount)
        ):
            raise ValueError("native_derivation_leaf_cost_line_item_nonfinite")
        line_item_ids = tuple(item.line_item_id for item in self.line_items)
        if len(line_item_ids) != len(set(line_item_ids)):
            raise ValueError("native_derivation_leaf_cost_line_item_duplicate")
        unit_items = self.quantity_unit_by_line_item
        if set(unit_items) != set(line_item_ids) or any(
            type(unit) is not str or not unit.strip() or unit != unit.strip()
            for unit in unit_items.values()
        ):
            raise ValueError("native_derivation_leaf_cost_quantity_units_incomplete")
        payload = self.model_dump(mode="json", exclude={"content_hash"})
        if self.content_hash != _stable_content_hash(payload):
            raise ValueError("native_derivation_leaf_cost_profile_content_hash_mismatch")
        return self


class AcquisitionGapType(StrEnum):
    """ADR-0166 evidence-gap categories used for eligibility."""

    LEGAL_CORPUS_COVERAGE = "legal_corpus_coverage"
    LEGAL_COMPETENCE_AUTHORITY = "legal_competence_authority"
    SCENARIO_SOURCE_FAMILY = "scenario_source_family"
    DATA_SNAPSHOT_RELEASE = "data_snapshot_release"
    FACET = "facet"
    METHOD_OBLIGATION = "method_obligation"
    ACADEMIC_SCHOLAR_SUPPORT = "academic_scholar_support"
    PARTICIPATION_AFFECTED_PERSON_CLAIM = "participation_affected_person_claim"
    COUNTEREVIDENCE_REBUTTAL = "counterevidence_rebuttal"
    COST_SLA_RUNTIME_DEGRADATION = "cost_sla_runtime_degradation"


class RequirementGapFamily(StrEnum):
    """Compiled RequirementSpec family that produced an acquisition gap."""

    DATA = "data_requirement"
    LEGAL_AUTHORITY = "legal_authority_requirement"
    METHOD_VALIDITY = "method_validity_requirement"
    SCHOLAR_SUPPORT = "scholar_support_requirement"
    PARTICIPATION_PROVENANCE = "participation_provenance_requirement"


class AuthorityLevel(StrEnum):
    """Authority level for the gap's active claim scope."""

    RESEARCH = "research"
    GOVERNED = "governed"
    PRODUCTION = "production"


class MandatoryGateState(StrEnum):
    """Mandatory-gate state from ADR-0166."""

    NONE = "none"
    OVERRIDABLE_BY_GOVERNED_COMMIT = "overridable_by_governed_commit"
    NON_OVERRIDABLE = "non_overridable"


class AcquisitionDisposition(StrEnum):
    """Planner disposition after eligibility and VOI filtering."""

    ACQUIRE = "acquire"
    RERUN = "rerun"
    PROXY_WITH_LIMITATION = "proxy_with_limitation"
    ACCEPTED_DEFICIT = "accepted_deficit"
    PUBLISH_WITH_LIMITATION = "publish_with_limitation"
    CLOSEOUT_BLOCK = "closeout_block"


class AcquisitionFamily(StrEnum):
    """N7 acquisition-family taxonomy."""

    ID = "ID"
    CERT = "CERT"
    COV = "COV"
    HV = "HV"
    HKG = "HKG"
    ADV = "ADV"
    AUD = "AUD"
    SAFE = "SAFE"


_VALUE_INPUT_WORLD_KNOWLEDGE_SCHEMA_VERSION = "policyos.runtime.value_input_world_knowledge_gap.v1"
_VALUE_INPUT_WORLD_KNOWLEDGE_SOURCE = "n8_value_input_world_knowledge"
_VALUE_INPUT_WORLD_KNOWLEDGE_ALTERNATIVES = (
    "owner_rollout_assignment",
    "certified_skg_identity_bridge",
)
_VALUE_INPUT_WORLD_KNOWLEDGE_CENSUS_REF = (
    "architecture/policy_design_case/layer3_gy_n10_cg1_l2_relation_census.json"
)
_VALUE_INPUT_WORLD_KNOWLEDGE_CENSUS_HASH = (
    "sha256:c6822ee88e9815508799f65e829086ef30e8809c00bca26bfa529dae3deea60c"
)
_VALUE_INPUT_WORLD_KNOWLEDGE_GAP_ID = "requirement-gap:data_requirement:value-input-world-knowledge"
_VALUE_INPUT_WORLD_KNOWLEDGE_COMPILED_REF = "runtime-requirement:value-input-world-knowledge:v1"
_GROUNDING_COVERAGE_SCHEMA_VERSION = "policyos.runtime.grounding_coverage_gap.v1"
_GROUNDING_COVERAGE_SOURCE = "cgf_grounding_coverage"


class _ValueInputWorldKnowledgeAlternative(BaseModel):
    """One still-missing way to satisfy the value-input knowledge gap."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    alternative_id: Literal[
        "owner_rollout_assignment",
        "certified_skg_identity_bridge",
    ]
    satisfaction_status: Literal["unsatisfied"]


class _ValueInputWorldKnowledgeAnyOf(BaseModel):
    """Strict disjunction of the two admissible acquisition alternatives."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    operator: Literal["any_of"]
    alternatives: tuple[_ValueInputWorldKnowledgeAlternative, ...]

    @model_validator(mode="after")
    def _require_exact_alternative_denominator(self) -> _ValueInputWorldKnowledgeAnyOf:
        alternative_ids = tuple(row.alternative_id for row in self.alternatives)
        if alternative_ids != _VALUE_INPUT_WORLD_KNOWLEDGE_ALTERNATIVES:
            raise ValueError("value_input_world_knowledge_any_of_denominator_mismatch")
        return self


class _ValueInputWorldKnowledgeCensusEvidence(BaseModel):
    """Committed Fork-B census receipt used only for costing and provenance."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    artifact_ref: Literal[
        "architecture/policy_design_case/layer3_gy_n10_cg1_l2_relation_census.json"
    ]
    content_hash: Literal["sha256:c6822ee88e9815508799f65e829086ef30e8809c00bca26bfa529dae3deea60c"]
    authority_purpose: Literal["costing_and_provenance_only"]


class _ValueInputWorldKnowledgeGapMetadata(BaseModel):
    """Validated metadata carried by the canonical N8-to-N7 gap bridge."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["policyos.runtime.value_input_world_knowledge_gap.v1"]
    source: Literal["n8_value_input_world_knowledge"]
    acquisition_family: Literal["ID"]
    authority_purpose: Literal["routing_only"]
    requirement: _ValueInputWorldKnowledgeAnyOf
    satisfaction_status: Literal["unsatisfied"]
    census_evidence: _ValueInputWorldKnowledgeCensusEvidence


class _L1VariableCandidateBinding(BaseModel):
    """Candidate and DesignProblem identity bound into an L1 data gap."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    candidate_id: str = Field(min_length=1)
    candidate_content_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    design_problem_ref: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")


class _L1VariableAvailabilityEvidence(BaseModel):
    """Exact unavailable L1 owner result used only for acquisition routing."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    variable_id: str = Field(min_length=1)
    status: Literal["unavailable"]
    dataset_count: Literal[0]
    metric_binding_count: Literal[0]
    observation_count: Literal[0]
    coverage_ref: str = Field(min_length=1)
    availability_content_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _verify_content_hash(self) -> _L1VariableAvailabilityEvidence:
        expected = _stable_content_hash(
            {
                "variable_id": self.variable_id,
                "status": self.status,
                "dataset_count": self.dataset_count,
                "metric_binding_count": self.metric_binding_count,
                "observation_count": self.observation_count,
                "coverage_ref": self.coverage_ref,
            }
        )
        if self.availability_content_hash != expected:
            raise ValueError("l1_variable_availability_hash_mismatch")
        return self


class _L1VariableAvailabilityGapMetadata(BaseModel):
    """Strict owner-evidence bridge from L1 availability into N7 routing."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["policyos.runtime.l1_variable_availability_gap.v1"]
    source: Literal["l1_dcat_variable_availability"]
    authority_purpose: Literal["routing_only"]
    satisfaction_status: Literal["unsatisfied"]
    authority_level: AuthorityLevel
    candidate_binding: _L1VariableCandidateBinding
    availability: _L1VariableAvailabilityEvidence


class _GroundingCoverageCandidateBinding(BaseModel):
    """Candidate and problem identity for one unresolved grounding demand."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    candidate_id: str = Field(min_length=1)
    candidate_content_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    design_problem_ref: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")


class _GroundingCoverageGapMetadata(BaseModel):
    """Strict CGF evidence carried into N7 for routing only."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["policyos.runtime.grounding_coverage_gap.v1"]
    source: Literal["cgf_grounding_coverage"]
    acquisition_family: Literal["COV"]
    authority_purpose: Literal["routing_only"]
    satisfaction_status: Literal["unsatisfied"]
    authority_level: AuthorityLevel
    candidate_binding: _GroundingCoverageCandidateBinding
    issue_codes: tuple[str, ...]
    evidence_refs: tuple[str, ...]
    grounding_report_ref: str = Field(min_length=1)

    @model_validator(mode="after")
    def _require_issue_denominator(self) -> _GroundingCoverageGapMetadata:
        if not self.issue_codes or any(not item.strip() for item in self.issue_codes):
            raise ValueError("grounding_coverage_issue_codes_missing")
        if len(self.issue_codes) != len(set(self.issue_codes)):
            raise ValueError("grounding_coverage_issue_codes_duplicate")
        if len(self.evidence_refs) != len(set(self.evidence_refs)):
            raise ValueError("grounding_coverage_evidence_refs_duplicate")
        return self


class AcquisitionGap(BaseModel):
    """One evidence gap requiring acquisition routing."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["policyos.runtime.acquisition_gap.v1"] = (
        "policyos.runtime.acquisition_gap.v1"
    )
    gap_id: str = Field(min_length=1)
    gap_type: AcquisitionGapType
    claim_ref: str = Field(min_length=1)
    scenario_requirement_refs: tuple[str, ...] = Field(default=())
    requirement_gap_ref: str | None = None
    requirement_family: str | None = None
    compiled_requirement_ref: str | None = None
    requirement_schema_version: str | None = None
    missing_requirement_fields: tuple[str, ...] = Field(default=())
    capability_requirement_resolutions: tuple[CapabilityRequirementResolution, ...] | None = None
    authority_level: AuthorityLevel
    mandatory_gate_state: MandatoryGateState = MandatoryGateState.NONE
    mandatory_gate_refs: tuple[str, ...] = Field(default=())
    limitation_permitted: bool = False
    decision_owner_ref: str | None = None
    producer_output_ref: str | None = None
    calibration_feedback_ref: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    # Omit the return type so Pydantic retains this carrier's JSON Schema.
    @model_serializer(mode="wrap")
    def _serialize_resolution_presence(  # noqa: ANN202
        self, handler: SerializerFunctionWrapHandler
    ):
        return _serialize_capability_requirement_resolution_presence(self, handler)

    @field_validator("gap_id", "claim_ref")
    @classmethod
    def _strip_required_text(cls, value: str) -> str:
        return _required_text(value)

    @field_validator(
        "scenario_requirement_refs",
        "mandatory_gate_refs",
        "missing_requirement_fields",
        mode="before",
    )
    @classmethod
    def _tuple_text(cls, value: object) -> tuple[str, ...]:
        return _text_tuple(value)

    @field_validator(
        "requirement_gap_ref",
        "requirement_family",
        "compiled_requirement_ref",
        "requirement_schema_version",
        "decision_owner_ref",
        "producer_output_ref",
        "calibration_feedback_ref",
    )
    @classmethod
    def _strip_optional_text(cls, value: str | None) -> str | None:
        return _optional_text(value)


class AcquisitionRequirementGap(BaseModel):
    """Typed acquisition gap derived from a compiled RequirementSpec.

    The record is a bridge artifact: it is authoritative for the missing
    requirement fields that need routing, but it is not evidence that the
    requirement is satisfied.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["policyos.runtime.acquisition_requirement_gap.v1"] = (
        "policyos.runtime.acquisition_requirement_gap.v1"
    )
    requirement_gap_id: str = Field(min_length=1)
    requirement_family: RequirementGapFamily
    compiled_requirement_ref: str = Field(min_length=1)
    requirement_schema_version: str | None = None
    gap_type: AcquisitionGapType
    claim_ref: str = Field(min_length=1)
    scenario_requirement_refs: tuple[str, ...] = Field(default=())
    missing_requirement_fields: tuple[str, ...] = Field(default=())
    capability_requirement_resolutions: tuple[CapabilityRequirementResolution, ...] | None = None
    authority_level: AuthorityLevel
    mandatory_gate_state: MandatoryGateState = MandatoryGateState.NONE
    mandatory_gate_refs: tuple[str, ...] = Field(default=())
    limitation_permitted: bool = False
    decision_owner_ref: str | None = None
    producer_output_ref: str | None = None
    calibration_feedback_ref: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    # Omit the return type so Pydantic retains this carrier's JSON Schema.
    @model_serializer(mode="wrap")
    def _serialize_resolution_presence(  # noqa: ANN202
        self, handler: SerializerFunctionWrapHandler
    ):
        return _serialize_capability_requirement_resolution_presence(self, handler)

    @field_validator("requirement_gap_id", "compiled_requirement_ref", "claim_ref")
    @classmethod
    def _strip_required_text(cls, value: str) -> str:
        return _required_text(value)

    @field_validator(
        "scenario_requirement_refs",
        "missing_requirement_fields",
        "mandatory_gate_refs",
        mode="before",
    )
    @classmethod
    def _tuple_text(cls, value: object) -> tuple[str, ...]:
        return _text_tuple(value)

    @field_validator(
        "requirement_schema_version",
        "decision_owner_ref",
        "producer_output_ref",
        "calibration_feedback_ref",
    )
    @classmethod
    def _strip_optional_text(cls, value: str | None) -> str | None:
        return _optional_text(value)

    @model_validator(mode="after")
    def _default_requirement_refs(self) -> AcquisitionRequirementGap:
        if self.scenario_requirement_refs:
            return self
        object.__setattr__(
            self,
            "scenario_requirement_refs",
            (self.compiled_requirement_ref,),
        )
        return self

    @model_validator(mode="after")
    def _validate_value_input_world_knowledge_metadata(
        self,
    ) -> AcquisitionRequirementGap:
        metadata = self.metadata
        if not (
            metadata.get("source") == _VALUE_INPUT_WORLD_KNOWLEDGE_SOURCE
            or metadata.get("schema_version") == _VALUE_INPUT_WORLD_KNOWLEDGE_SCHEMA_VERSION
            or self.requirement_gap_id == _VALUE_INPUT_WORLD_KNOWLEDGE_GAP_ID
            or self.compiled_requirement_ref == _VALUE_INPUT_WORLD_KNOWLEDGE_COMPILED_REF
        ):
            return self
        normalized = _ValueInputWorldKnowledgeGapMetadata.model_validate(metadata)
        if self.requirement_gap_id != _VALUE_INPUT_WORLD_KNOWLEDGE_GAP_ID:
            raise ValueError("value_input_world_knowledge_gap_id_mismatch")
        if self.compiled_requirement_ref != _VALUE_INPUT_WORLD_KNOWLEDGE_COMPILED_REF:
            raise ValueError("value_input_world_knowledge_compiled_ref_mismatch")
        if self.requirement_schema_version != _VALUE_INPUT_WORLD_KNOWLEDGE_SCHEMA_VERSION:
            raise ValueError("value_input_world_knowledge_schema_version_mismatch")
        if self.requirement_family is not RequirementGapFamily.DATA:
            raise ValueError("value_input_world_knowledge_requires_data_gap_family")
        if self.gap_type is not AcquisitionGapType.DATA_SNAPSHOT_RELEASE:
            raise ValueError("value_input_world_knowledge_requires_data_snapshot_gap")
        if self.limitation_permitted:
            raise ValueError("value_input_world_knowledge_limitation_not_permitted")
        object.__setattr__(self, "metadata", normalized.model_dump(mode="json"))
        return self

    @model_validator(mode="after")
    def _validate_l1_variable_availability_metadata(self) -> AcquisitionRequirementGap:
        metadata = self.metadata
        if not (
            metadata.get("source") == "l1_dcat_variable_availability"
            or metadata.get("schema_version") == "policyos.runtime.l1_variable_availability_gap.v1"
            or self.requirement_gap_id.startswith(
                "requirement-gap:data_requirement:l1-variable-availability:"
            )
        ):
            return self
        normalized = _L1VariableAvailabilityGapMetadata.model_validate(metadata)
        binding = normalized.candidate_binding
        availability = normalized.availability
        identity = _stable_content_hash(
            {
                "candidate_id": binding.candidate_id,
                "candidate_content_hash": binding.candidate_content_hash,
                "design_problem_ref": binding.design_problem_ref,
                "variable_id": availability.variable_id,
            }
        ).removeprefix("sha256:")[:16]
        expected_gap_id = f"requirement-gap:data_requirement:l1-variable-availability:{identity}"
        expected_compiled_ref = f"runtime-requirement:l1-variable-availability:{identity}:v1"
        expected_gate = (
            MandatoryGateState.NONE
            if normalized.authority_level is AuthorityLevel.RESEARCH
            else MandatoryGateState.NON_OVERRIDABLE
        )
        expected_claim = f"value-claim:{binding.candidate_id}"
        if (
            self.requirement_gap_id != expected_gap_id
            or self.compiled_requirement_ref != expected_compiled_ref
            or self.requirement_schema_version != "policyos.runtime.l1_variable_availability_gap.v1"
            or self.requirement_family is not RequirementGapFamily.DATA
            or self.gap_type is not AcquisitionGapType.DATA_SNAPSHOT_RELEASE
            or self.claim_ref != expected_claim
            or self.scenario_requirement_refs
            != (binding.design_problem_ref, availability.coverage_ref)
            or self.missing_requirement_fields
            != (f"canonical_variable_observations:{availability.variable_id}",)
            or self.authority_level is not normalized.authority_level
            or self.mandatory_gate_state is not expected_gate
            or self.mandatory_gate_refs != (expected_compiled_ref,)
            or self.limitation_permitted
            or self.decision_owner_ref != "polisyos.runtime.quality.acquisition_planner"
            or self.producer_output_ref != availability.coverage_ref
        ):
            raise ValueError("l1_variable_availability_gap_binding_mismatch")
        object.__setattr__(self, "metadata", normalized.model_dump(mode="json"))
        return self

    @model_validator(mode="after")
    def _validate_grounding_coverage_metadata(self) -> AcquisitionRequirementGap:
        metadata = self.metadata
        if not (
            metadata.get("source") == _GROUNDING_COVERAGE_SOURCE
            or metadata.get("schema_version") == _GROUNDING_COVERAGE_SCHEMA_VERSION
            or self.requirement_gap_id.startswith(
                "requirement-gap:data_requirement:grounding-coverage:"
            )
        ):
            return self
        normalized = _GroundingCoverageGapMetadata.model_validate(metadata)
        binding = normalized.candidate_binding
        identity = _stable_content_hash(
            {
                "candidate_binding": binding.model_dump(mode="json"),
                "issue_codes": normalized.issue_codes,
                "evidence_refs": normalized.evidence_refs,
                "grounding_report_ref": normalized.grounding_report_ref,
            }
        ).removeprefix("sha256:")[:16]
        compiled_ref = f"runtime-requirement:grounding-coverage:{identity}:v1"
        expected_gate = (
            MandatoryGateState.NONE
            if normalized.authority_level is AuthorityLevel.RESEARCH
            else MandatoryGateState.NON_OVERRIDABLE
        )
        if (
            self.requirement_gap_id
            != f"requirement-gap:data_requirement:grounding-coverage:{identity}"
            or self.compiled_requirement_ref != compiled_ref
            or self.requirement_schema_version != _GROUNDING_COVERAGE_SCHEMA_VERSION
            or self.requirement_family is not RequirementGapFamily.DATA
            or self.gap_type is not AcquisitionGapType.DATA_SNAPSHOT_RELEASE
            or self.claim_ref != f"grounding-claim:{binding.candidate_id}"
            or self.scenario_requirement_refs
            != (
                binding.design_problem_ref,
                normalized.grounding_report_ref,
                *normalized.evidence_refs,
            )
            or self.missing_requirement_fields
            != (f"grounding_relation_or_owner_lever:{binding.candidate_id}",)
            or self.authority_level is not normalized.authority_level
            or self.mandatory_gate_state is not expected_gate
            or self.mandatory_gate_refs != (compiled_ref,)
            or self.limitation_permitted
            or self.decision_owner_ref != "polisyos.runtime.quality.acquisition_planner"
            or self.producer_output_ref != normalized.grounding_report_ref
        ):
            raise ValueError("grounding_coverage_gap_binding_mismatch")
        object.__setattr__(self, "metadata", normalized.model_dump(mode="json"))
        return self

    def to_acquisition_gap(self) -> AcquisitionGap:
        """Convert this compiled-requirement gap into the planner's routing input."""

        return AcquisitionGap(
            gap_id=self.requirement_gap_id,
            gap_type=self.gap_type,
            claim_ref=self.claim_ref,
            scenario_requirement_refs=self.scenario_requirement_refs,
            requirement_gap_ref=self.requirement_gap_id,
            requirement_family=self.requirement_family.value,
            compiled_requirement_ref=self.compiled_requirement_ref,
            requirement_schema_version=self.requirement_schema_version,
            missing_requirement_fields=self.missing_requirement_fields,
            capability_requirement_resolutions=self.capability_requirement_resolutions,
            authority_level=self.authority_level,
            mandatory_gate_state=self.mandatory_gate_state,
            mandatory_gate_refs=self.mandatory_gate_refs,
            limitation_permitted=self.limitation_permitted,
            decision_owner_ref=self.decision_owner_ref,
            producer_output_ref=self.producer_output_ref,
            calibration_feedback_ref=self.calibration_feedback_ref,
            metadata={
                "source": "compiled_requirement_gap",
                "requirement_family": self.requirement_family.value,
                "compiled_requirement_ref": self.compiled_requirement_ref,
                **self.metadata,
            },
        )


class AcquisitionNextAction(BaseModel):
    """Machine-actionable next step emitted by the planner."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    action: str = Field(min_length=1)
    strategy: str = Field(min_length=1)
    owner: str = Field(min_length=1)
    message: str = Field(min_length=1)
    producer_expected: str | None = None
    commit_required: bool = False
    blocks_closeout: bool = False
    evidence_ref: str | None = None


class AcquisitionStrategyRecord(BaseModel):
    """Eligibility and VOI facts for one strategy candidate."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    strategy: str = Field(min_length=1)
    eligible: bool
    eligibility_reason: str = Field(min_length=1)
    mandatory_gate_state: MandatoryGateState
    voi_decision_ref: str | None = None
    voi_rank: int | None = None
    voi_expected_value: float | None = None
    voi_expected_cost: float | None = None
    voi_value_unit: str | None = Field(default=None, exclude_if=lambda value: value is None)
    next_action: str | None = None


class AcquisitionActionRecord(BaseModel):
    """ADR-0166 acquisition action record for one gap."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: str = ACQUISITION_PLANNER_SCHEMA_VERSION
    acquisition_id: str = Field(min_length=1)
    gap_id: str = Field(min_length=1)
    gap_type: AcquisitionGapType
    claim_ref: str = Field(min_length=1)
    scenario_requirement_refs: tuple[str, ...] = Field(default=())
    requirement_gap_ref: str | None = None
    requirement_family: str | None = None
    compiled_requirement_ref: str | None = None
    requirement_schema_version: str | None = None
    missing_requirement_fields: tuple[str, ...] = Field(default=())
    capability_requirement_resolutions: tuple[CapabilityRequirementResolution, ...] | None = None
    authority_level: AuthorityLevel
    mandatory_gate_state: MandatoryGateState
    mandatory_gate_refs: tuple[str, ...] = Field(default=())
    eligible_strategies: tuple[AcquisitionStrategy, ...] = Field(default=())
    ineligible_strategies: tuple[str, ...] = Field(default=())
    strategy_records: tuple[AcquisitionStrategyRecord, ...] = Field(default=())
    ineligible_strategy_records: tuple[AcquisitionStrategyRecord, ...] = Field(default=())
    voi_ranking_ref: str | None = None
    recommended_strategy: AcquisitionStrategy
    decision_owner: str = Field(min_length=1)
    decision_owner_ref: str | None = None
    commit_authority: str = Field(min_length=1)
    terminal_disposition: AcquisitionDisposition
    limitation_ref: str | None = None
    accepted_deficit_ref: str | None = None
    blocker_ref: str | None = None
    producer_expected: str | None = None
    producer_output_ref: str | None = None
    calibration_feedback_ref: str | None = None
    public_projection_effect: str = Field(min_length=1)
    next_actions: tuple[AcquisitionNextAction, ...] = Field(default=())
    status: Literal["ready", "limited", "blocked"] = "ready"
    planner_posture: Literal["advisory"] = "advisory"
    runtime_event_ref: str = Field(min_length=1)
    evidence_ref: str = Field(min_length=1)
    authority_boundary: dict[str, tuple[str, ...]] = Field(default_factory=dict)

    # Omit the return type so Pydantic retains this carrier's JSON Schema.
    @model_serializer(mode="wrap")
    def _serialize_resolution_presence(  # noqa: ANN202
        self, handler: SerializerFunctionWrapHandler
    ):
        return _serialize_capability_requirement_resolution_presence(self, handler)

    @model_validator(mode="after")
    def _validate_distinct_terminal_refs(self) -> AcquisitionActionRecord:
        if self.terminal_disposition is AcquisitionDisposition.CLOSEOUT_BLOCK:
            if not self.blocker_ref:
                raise ValueError("closeout_block acquisition records require blocker_ref")
            if self.limitation_ref or self.accepted_deficit_ref:
                raise ValueError("closeout_block cannot also be limitation or deficit")
        if (
            self.terminal_disposition
            in {
                AcquisitionDisposition.PUBLISH_WITH_LIMITATION,
                AcquisitionDisposition.PROXY_WITH_LIMITATION,
            }
            and not self.limitation_ref
        ):
            raise ValueError("limitation acquisition records require limitation_ref")
        if (
            self.terminal_disposition is AcquisitionDisposition.ACCEPTED_DEFICIT
            and not self.accepted_deficit_ref
        ):
            raise ValueError("accepted_deficit acquisition records require accepted_deficit_ref")
        return self


class AcquisitionRequirementBasisBinding(BaseModel):
    """CAS binding to the exact compiler report used by one N7 route."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["policyos.runtime.n7_requirement_basis_binding.v1"] = (
        "policyos.runtime.n7_requirement_basis_binding.v1"
    )
    compiler_report_ref: artifacts.ArtifactRef
    compiler_report_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    scenario_id: str = Field(min_length=1)
    producer_report_ref: str = Field(min_length=1)
    input_content_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    resolution: DataRequirementBasisResolution

    @model_validator(mode="after")
    def _validate_report_ref(self) -> AcquisitionRequirementBasisBinding:
        if self.compiler_report_ref.kind != DATA_REQUIREMENT_COMPILATION_ARTIFACT_KIND:
            raise ValueError("n7_compiler_report_ref_kind_mismatch")
        if self.compiler_report_ref.media_type != "application/json":
            raise ValueError("n7_compiler_report_ref_media_type_mismatch")
        if not self.scenario_id.strip() or not self.producer_report_ref.strip():
            raise ValueError("n7_compiler_report_subject_invalid")
        return self


@dataclass(frozen=True, slots=True)
class AuthoredJointRequirementReportSource:
    """Selected source of a parent candidate report, outside N7 dispatch."""

    relation_ref: artifacts.ArtifactRef
    n4_source_ref: artifacts.ArtifactRef
    context_job_ref: artifacts.ArtifactRef
    profile_ref: artifacts.ArtifactRef
    run_id: str
    job_id: str
    tenant_id: str
    cell_id: str

    def inputs(self) -> tuple[tuple[str, artifacts.ArtifactRef], ...]:
        """Return the roles used to reopen the report's selected source."""
        return (
            ("authored_joint_relation", self.relation_ref),
            ("n4_source", self.n4_source_ref),
            ("parent_context_job", self.context_job_ref),
            ("parent_generic_profile", self.profile_ref),
        )


# Enable only after every reader of v1 planner reports accepts an existing
# candidate-only limitation paired with the stronger blocked status.
_N7_BLOCKED_CANDIDATE_REPORT_EMISSION_ENABLED = False
_N7_CANDIDATE_BASIS_LIMITATION_CODES = frozenset(
    {
        "requirement_basis_not_established_candidate_only",
        "consumer_declared_basis_candidate_only",
        "non_authority_grade_basis_candidate_only",
    }
)
_N7_BLOCKING_BASIS_LIMITATION_CODES = frozenset(
    {
        "requirement_basis_not_established",
        "requirement_gap_not_compiled",
        "unbound_requirement_input_refused",
    }
)


def _n7_candidate_basis_limitation(
    resolution: DataRequirementBasisResolution,
) -> (
    Literal[
        "requirement_basis_not_established_candidate_only",
        "consumer_declared_basis_candidate_only",
        "non_authority_grade_basis_candidate_only",
    ]
    | None
):
    """Retain the actual candidate grade without upgrading the bound basis."""
    if resolution.state == "not_established":
        return "requirement_basis_not_established_candidate_only"
    if resolution.basis_grade == "consumer_asserted":
        return "consumer_declared_basis_candidate_only"
    if resolution.basis_grade in {"institutionally_supplied", "not_established"}:
        return "non_authority_grade_basis_candidate_only"
    return None


class _N7CandidateReportInputBinding(BaseModel):
    """One named report-reference occurrence and its established source role."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    acquisition_id: str = Field(min_length=1)
    role: Literal["voi_ranking", "producer_output", "calibration_feedback"]
    value: str = Field(min_length=1)
    source_kind: Literal[
        "grounding_digest",
        "l1_coverage_locator",
        "n7_derivation_source_request",
        "compiler_declared_locator",
        "planner_generated_locator",
        "selected_artifact",
    ]
    selected_artifact_ref: artifacts.ArtifactRef | None = None

    @model_validator(mode="after")
    def _bind_selected_artifact(self) -> _N7CandidateReportInputBinding:
        ref = self.selected_artifact_ref
        if self.source_kind == "selected_artifact":
            if (
                type(ref) is not artifacts.ArtifactRef
                or ref.manifest_profile_sha256 is None
                or str(ref.artifact_id) != _artifact_id(self.value)
            ):
                raise ValueError("n7_candidate_report_selected_input_invalid")
        elif ref is not None:
            raise ValueError("n7_candidate_report_unexpected_selected_input")
        return self


class _N7CandidateReportLineage(BaseModel):
    """Complete, ordered reference denominator for one configured candidate plan."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    schema_version: Literal[
        "policyos.runtime.n7_candidate_report_lineage.v1",
        "policyos.runtime.n7_candidate_report_lineage.v2",
    ] = "policyos.runtime.n7_candidate_report_lineage.v1"
    port_source_ref: artifacts.ArtifactRef
    bindings: tuple[_N7CandidateReportInputBinding, ...]
    model_input_compilation_ref: artifacts.ArtifactRef | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _model_input_compiler_version(self) -> _N7CandidateReportLineage:
        selected = self.model_input_compilation_ref
        if self.schema_version == "policyos.runtime.n7_candidate_report_lineage.v1":
            if "model_input_compilation_ref" in self.model_fields_set:
                raise ValueError("n7_legacy_lineage_model_input_compiler_forbidden")
        elif (
            type(selected) is not artifacts.ArtifactRef
            or selected.kind != "data_requirement.model_input_compilation"
            or selected.media_type != "application/json"
            or selected.manifest_profile_sha256 is None
        ):
            raise ValueError("n7_model_input_compiler_ref_unselected")
        return self


_N7_CONFIGURED_REPORT_SCHEMA = "policyos.runtime.acquisition_planner.v2"


class N7SourceRouteDiagnostic(BaseModel):
    """Describe the selected source-to-compiler join without claiming source absence."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["policyos.runtime.n7_source_route_diagnostic.v1"] = (
        "policyos.runtime.n7_source_route_diagnostic.v1"
    )
    stage: Literal["selected_source_to_compiled_descriptor_join"] = (
        "selected_source_to_compiled_descriptor_join"
    )
    source_gap_ref: str = Field(min_length=1)
    target_world_slot: str | None = Field(default=None, min_length=1)
    source_origin: Literal[
        "l1_outcome_validation_gap",
        "other_selected_requirement_gap",
    ]
    model_input_obligation_status: Literal["not_established"] = "not_established"
    total_compiled_spec_occurrences: int = Field(ge=0)
    compiler_resolution_rows: int = Field(ge=0)
    non_established_resolution_rows: int = Field(ge=0)
    exact_descriptor_join_occurrences: int = Field(ge=0)
    resolution_carrier_state: Literal["not_supplied", "supplied_empty", "supplied_rows"]
    result: Literal[
        "target_not_established",
        "no_target_spec",
        "no_resolution_rows",
        "resolution_not_established",
        "descriptor_join_not_established",
        "join_evaluation_failed",
        "ambiguous_descriptor_join",
        "descriptor_join_established",
    ]
    source_search_completeness: Literal["not_established"] = "not_established"
    resolution_reason_codes: tuple[str, ...] = ()
    limitation_codes: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _validate_counts(self) -> N7SourceRouteDiagnostic:
        if self.non_established_resolution_rows > self.compiler_resolution_rows:
            raise ValueError("n7_source_route_resolution_count_exceeds_total")
        if self.result == "ambiguous_descriptor_join" and (
            self.exact_descriptor_join_occurrences < 2
        ):
            raise ValueError("n7_source_route_ambiguity_requires_multiple_exact_joins")
        if self.result == "descriptor_join_established" and (
            self.exact_descriptor_join_occurrences != 1
        ):
            raise ValueError("n7_source_route_established_join_must_be_unique")
        return self


class AcquisitionPlannerReport(BaseModel):
    """Run-level acquisition planner report."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: str = ACQUISITION_PLANNER_SCHEMA_VERSION
    run_id: str = Field(min_length=1)
    generated_at: datetime
    acquisition_records: tuple[AcquisitionActionRecord, ...] = Field(default=())
    status: Literal["pass", "warn", "blocked"]
    summary: dict[str, int] = Field(default_factory=dict)
    authority_boundary: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    capability_reality_status: Literal["implemented"] = "implemented"
    pattern_refs: tuple[str, ...] = ("P01", "P09", "P10")
    adr_refs: tuple[str, ...] = ("ADR-0166",)
    planning_context_hash: str | None = Field(
        default=None,
        pattern=r"^sha256:[0-9a-f]{64}$",
    )
    planning_binding_hash: str | None = Field(
        default=None,
        pattern=r"^sha256:[0-9a-f]{64}$",
    )
    requirement_basis_binding: AcquisitionRequirementBasisBinding | None = None
    basis_limitation_code: (
        Literal[
            "requirement_basis_not_established_candidate_only",
            "consumer_declared_basis_candidate_only",
            "non_authority_grade_basis_candidate_only",
            "requirement_basis_not_established",
            "requirement_gap_not_compiled",
            "unbound_requirement_input_refused",
        ]
        | None
    ) = None
    source_route_diagnostic: N7SourceRouteDiagnostic | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    cost_estimation_status: Literal["not_estimated"] | None = None
    candidate_lineage: _N7CandidateReportLineage | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    # Omit additive fields on historical reports that predate this binding.
    @model_serializer(mode="wrap")
    def _serialize_requirement_basis_presence(  # noqa: ANN202
        self, handler: SerializerFunctionWrapHandler
    ):
        return _serialize_capability_requirement_resolution_presence(self, handler)

    @field_validator("run_id")
    @classmethod
    def _strip_run_id(cls, value: str) -> str:
        return _required_text(value)

    @model_validator(mode="after")
    def _validate_unique_records(self) -> AcquisitionPlannerReport:
        record_ids = [record.acquisition_id for record in self.acquisition_records]
        if len(record_ids) != len(set(record_ids)):
            raise ValueError("acquisition_id values must be unique")
        if (self.schema_version == _N7_CONFIGURED_REPORT_SCHEMA) != (
            self.candidate_lineage is not None
        ):
            raise ValueError("n7_candidate_report_lineage_version_mismatch")
        if self.candidate_lineage is not None:
            source = self.candidate_lineage.port_source_ref
            if (
                type(source) is not artifacts.ArtifactRef
                or source.kind != "runtime.quality.n7_configured_candidate_port_source"
                or source.media_type != "application/json"
                or source.manifest_profile_sha256 is None
            ):
                raise ValueError("n7_candidate_report_port_source_ref_invalid")
            expected = tuple(
                (record.acquisition_id, role, value)
                for record in self.acquisition_records
                for role, value in (
                    ("voi_ranking", record.voi_ranking_ref),
                    ("producer_output", record.producer_output_ref),
                    ("calibration_feedback", record.calibration_feedback_ref),
                )
                if value
            )
            actual = tuple(
                (binding.acquisition_id, binding.role, binding.value)
                for binding in self.candidate_lineage.bindings
            )
            if actual != expected:
                raise ValueError("n7_candidate_report_input_denominator_mismatch")
        if (self.planning_context_hash is None) != (self.planning_binding_hash is None):
            raise ValueError("acquisition_planner_report_binding_pair_mismatch")
        if self.basis_limitation_code is not None:
            if self.requirement_basis_binding is None:
                raise ValueError("acquisition_planner_basis_limitation_ref_missing")
            if self.status not in {"warn", "blocked"}:
                raise ValueError("acquisition_planner_basis_limitation_status_mismatch")
            resolution = self.requirement_basis_binding.resolution
            if self.basis_limitation_code in _N7_CANDIDATE_BASIS_LIMITATION_CODES:
                if self.basis_limitation_code != _n7_candidate_basis_limitation(resolution):
                    raise ValueError("acquisition_planner_basis_limitation_grade_mismatch")
                if (
                    self.status not in {"warn", "blocked"}
                    or self.cost_estimation_status is not None
                ):
                    raise ValueError("acquisition_planner_candidate_basis_status_mismatch")
            if self.basis_limitation_code in {
                "requirement_basis_not_established",
                "requirement_gap_not_compiled",
                "unbound_requirement_input_refused",
            }:
                if self.status != "blocked" or self.acquisition_records:
                    raise ValueError("acquisition_planner_basis_refusal_must_block_without_records")
                if self.cost_estimation_status != "not_estimated":
                    raise ValueError("acquisition_planner_basis_cost_must_remain_unestimated")
                if (
                    self.basis_limitation_code == "requirement_basis_not_established"
                    and resolution.state != "not_established"
                ):
                    raise ValueError("acquisition_planner_unestablished_basis_mismatch")
                if self.basis_limitation_code == "requirement_gap_not_compiled" and (
                    resolution.state != "established"
                    or resolution.basis_grade not in {"recomputed", "independently_reconciled"}
                ):
                    raise ValueError("acquisition_planner_empty_gap_basis_mismatch")
        elif self.cost_estimation_status is not None:
            raise ValueError("acquisition_planner_cost_status_without_basis_limitation")
        return self


def _n7_report_basis_issue(report: AcquisitionPlannerReport) -> str | None:
    """Bound older report meanings at consumers without rewriting their bytes."""
    if report.status != "blocked" and any(
        record.status == "blocked" for record in report.acquisition_records
    ):
        return "blocked_record_status_mismatch"
    if not report.acquisition_records and report.status != "blocked":
        return "provided_gap_set_route_unverified"
    binding = report.requirement_basis_binding
    if binding is None or not report.acquisition_records:
        return None
    expected = _n7_candidate_basis_limitation(binding.resolution)
    if expected is not None and report.basis_limitation_code != expected:
        return "candidate_basis_limitation_missing"
    return None


def _n7_report_is_empty_refusal(report: AcquisitionPlannerReport) -> bool:
    """A blocked empty report cannot dispatch or become a completed receipt."""
    return report.status == "blocked" and not report.acquisition_records


class AcquisitionPlan(BaseModel):
    """Costed GY acquisition terminal carrying a reused scientist DataNeedSpec."""

    model_config = ConfigDict(extra="forbid", frozen=True, arbitrary_types_allowed=True)

    workspace_id: str
    data_need_spec: Any
    terminal_state: SearchTerminalState
    costed_plan: dict[str, Any]
    voi_audit: VOISelectionAudit


class RequiredDataGap(BaseModel):
    """Adapter for RequiredDataSpec-like fields consumed by AcquisitionPlanner."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    missing_distributions: tuple[str, ...]
    suggested_experiment: str | None = None
    alternative_identification: str | None = None


class AcquisitionFamilyScore(BaseModel):
    """One N7 family score or honest unscored hook."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    family: AcquisitionFamily
    scored: bool
    score: float | None = Field(default=None, ge=0.0)
    affected_design_count: int = Field(default=0, ge=0)
    frontier_width_shrinkage: float = Field(default=0.0, ge=0.0)
    basis: str = Field(min_length=1)
    status: Literal["scored", "hook_unscored"]

    @model_validator(mode="after")
    def _score_matches_status(self) -> AcquisitionFamilyScore:
        if self.family.value in _HOOK_ONLY_ACQUISITION_FAMILIES:
            if self.scored or self.score is not None or self.status != "hook_unscored":
                raise ValueError("hook_family_must_remain_unscored")
        elif not self.scored or self.score is None or self.status != "scored":
            raise ValueError("scored_family_requires_score")
        return self


class AcquisitionCaptureProvenance(BaseModel):
    """Owner-bound recording provenance for a replayable acquisition artifact."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    owner_component: str = Field(min_length=1)
    owner_endpoint: str = Field(min_length=1)
    owner_request_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    owner_response_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    captured_at: datetime
    capture_mode: Literal["live_owner", "local_substrate_owner"]
    network_call: bool = False
    journal_first: bool = True

    @classmethod
    def from_owner_response(
        cls,
        *,
        owner_component: str,
        owner_endpoint: str,
        owner_request: Mapping[str, Any],
        owner_response: Mapping[str, Any],
        captured_at: datetime | None = None,
        capture_mode: Literal["live_owner", "local_substrate_owner"],
        network_call: bool = False,
    ) -> AcquisitionCaptureProvenance:
        """Build provenance hashes from the actual owner request and response."""

        return cls(
            owner_component=owner_component,
            owner_endpoint=owner_endpoint,
            owner_request_hash=_stable_content_hash(dict(owner_request)),
            owner_response_hash=_stable_content_hash(dict(owner_response)),
            captured_at=_utc(captured_at),
            capture_mode=capture_mode,
            network_call=bool(network_call),
        )


class AcquisitionNetworkCallCounter:
    """Gateway-bound network/owner call counter used by offline validators."""

    def __init__(self) -> None:
        self._calls: list[dict[str, str]] = []

    @property
    def network_calls(self) -> int:
        """Return the number of recorded live owner/network calls."""

        return len(self._calls)

    @property
    def calls(self) -> tuple[dict[str, str], ...]:
        """Return immutable call telemetry."""

        return tuple(dict(item) for item in self._calls)

    def record_call(self, *, owner_component: str, endpoint: str) -> None:
        """Record one live owner/network boundary crossing."""

        self._calls.append(
            {
                "owner_component": str(owner_component),
                "endpoint": str(endpoint),
            }
        )

    def assert_offline_check(self) -> dict[str, Any]:
        """Return a validator issue when a routine offline check leaked I/O."""

        if not self._calls:
            return {"code": "routine_check_network_clean", "network_calls": 0}
        return {
            "code": "routine_check_hit_network",
            "network_calls": len(self._calls),
            "calls": self.calls,
        }


class AcquisitionOwnerArtifact(BaseModel):
    """Content-bound artifact produced by a subordinated acquisition owner."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    owner_component: str = Field(min_length=1)
    requirement_ref: str = Field(min_length=1)
    artifact_ref: str = Field(min_length=1)
    content_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    payload: dict[str, Any] = Field(default_factory=dict)
    cost_usd: float = Field(default=0.0, ge=0.0)
    quality: dict[str, Any] = Field(default_factory=dict)
    rights: dict[str, Any] = Field(default_factory=dict)
    binding_refs: tuple[str, ...] = Field(default=())
    journal_ref: str = Field(min_length=1)
    ingested: bool = True
    capture_provenance: AcquisitionCaptureProvenance | None = None

    @classmethod
    def from_payload(
        cls,
        *,
        owner_component: str,
        requirement_ref: str,
        artifact_ref: str,
        payload: Mapping[str, Any],
        cost_usd: float,
        quality: Mapping[str, Any],
        rights: Mapping[str, Any],
        binding_refs: Sequence[str],
        journal_ref: str,
        ingested: bool = True,
        capture_provenance: AcquisitionCaptureProvenance | Mapping[str, Any] | None = None,
    ) -> AcquisitionOwnerArtifact:
        """Build an owner artifact whose hash is derived from the real payload."""

        payload_dict = dict(payload)
        provenance = (
            capture_provenance
            if isinstance(capture_provenance, AcquisitionCaptureProvenance)
            else AcquisitionCaptureProvenance.model_validate(capture_provenance)
            if capture_provenance is not None
            else None
        )
        return cls(
            owner_component=owner_component,
            requirement_ref=requirement_ref,
            artifact_ref=artifact_ref,
            content_hash=_stable_content_hash(payload_dict),
            payload=payload_dict,
            cost_usd=float(cost_usd),
            quality=dict(quality),
            rights=dict(rights),
            binding_refs=_text_tuple(binding_refs),
            journal_ref=journal_ref,
            ingested=ingested,
            capture_provenance=provenance,
        )


class AcquisitionJournalEntry(BaseModel):
    """Journal-first execution checkpoint for one owner boundary."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    sequence: int = Field(ge=1)
    owner_component: str = Field(min_length=1)
    requirement_ref: str = Field(min_length=1)
    action: str = Field(min_length=1)
    status: Literal["journaled", "failed_closed"]
    journal_ref: str = Field(min_length=1)
    artifact_ref: str | None = None
    artifact_content_hash: str | None = None
    message: str = Field(min_length=1)


class AcquisitionWorldSnapshot(BaseModel):
    """Minimal world graph surface N7 needs for same-cycle affected-region re-entry."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    world_ref: str = Field(min_length=1)
    known_slots: tuple[str, ...] = Field(default=())
    dependency_index: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    design_revalidation_stages: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    substrate_registry: dict[str, Any] | None = None
    world_model_record_ref: str | None = None
    # These optional fields describe a new admitted source relation to the
    # retained real evaluation world. Only the actual Runtime basis owner can
    # establish that relation; this DTO does not grant mutation or retention.
    current_acquisition_basis_ref: artifacts.ArtifactRef | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    current_acquisition_growth_ref: artifacts.ArtifactRef | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    current_acquisition_source_ref: artifacts.ArtifactRef | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    # Candidate sources are not observed admissions. Their separate relation
    # retains the old numerical evaluation world and needs the candidate owner
    # to replay all three exact selected inputs before use.
    current_candidate_basis_ref: artifacts.ArtifactRef | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    current_candidate_action_ref: artifacts.ArtifactRef | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    current_candidate_source_ref: artifacts.ArtifactRef | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )

    @model_validator(mode="after")
    def _current_source_relation_shape(self) -> AcquisitionWorldSnapshot:
        refs = (
            self.current_acquisition_basis_ref,
            self.current_acquisition_growth_ref,
            self.current_acquisition_source_ref,
        )
        candidate_refs = (
            self.current_candidate_basis_ref,
            self.current_candidate_action_ref,
            self.current_candidate_source_ref,
        )
        if any(ref is not None for ref in refs) and any(ref is not None for ref in candidate_refs):
            raise ValueError("acquisition_planner_source_relation_ambiguous")
        if any(ref is not None for ref in refs):
            if any(ref is None or ref.manifest_profile_sha256 is None for ref in refs):
                raise ValueError("acquisition_planner_current_basis_relation_incomplete")
            if self.world_model_record_ref is None or self.world_ref != self.world_model_record_ref:
                raise ValueError("acquisition_planner_retained_world_role_mismatch")
            if (
                self.current_acquisition_basis_ref.kind
                != "runtime_quality.acquisition_evaluation_basis"
            ):
                raise ValueError("acquisition_planner_current_basis_kind_invalid")
            if (
                self.current_acquisition_growth_ref.kind
                != "runtime_quality.acquisition_world_growth_receipt"
            ):
                raise ValueError("acquisition_planner_current_growth_kind_invalid")
        if any(ref is not None for ref in candidate_refs):
            expected = (
                (self.current_candidate_basis_ref, "runtime_quality.acquisition_evaluation_basis"),
                (
                    self.current_candidate_action_ref,
                    "runtime_quality.acquisition_candidate_action_receipt",
                ),
                (self.current_candidate_source_ref, "runtime.quality.candidate_acquisition_source"),
            )
            if any(
                ref is None
                or ref.manifest_profile_sha256 is None
                or ref.kind != kind
                or ref.media_type != "application/json"
                for ref, kind in expected
            ):
                raise ValueError("acquisition_planner_candidate_source_relation_incomplete")
            if self.world_model_record_ref is None or self.world_ref != self.world_model_record_ref:
                raise ValueError("acquisition_planner_retained_world_role_mismatch")
        return self

    @field_validator("known_slots", mode="before")
    @classmethod
    def _slots_tuple(cls, value: object) -> tuple[str, ...]:
        return _text_tuple(value)


class AcquisitionAffectedRegion(BaseModel):
    """Over-approximated R_out(u) and the designs actually rederived."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_slots: tuple[str, ...]
    neighborhood_slots: tuple[str, ...]
    dependency_index: dict[str, tuple[str, ...]]
    design_ids: tuple[str, ...]
    rederived_design_ids: tuple[str, ...]
    revalidation_stages: dict[str, tuple[str, ...]]
    over_approximation_basis: str


class AcquisitionWorldWriteOutcome(BaseModel):
    """Result of applying one captured owner response to the S0 world registry."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    requirement_ref: str = Field(min_length=1)
    artifact_ref: str = Field(min_length=1)
    owner_component: str = Field(min_length=1)
    source_id: str | None = None
    family_id: str | None = None
    status: Literal["written", "rejected", "no_result"]
    reason: str | None = None
    substrate_version_before: str | None = None
    substrate_version_after: str | None = None
    registry_content_hash_before: str | None = None
    registry_content_hash_after: str | None = None
    world_ref_after: str | None = None


class AcquisitionGroundingRederivation(BaseModel):
    """One real grounding-port observation after the acquired world write."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    design_id: str = Field(min_length=1)
    source_slots: tuple[str, ...]
    status: str = Field(min_length=1)
    grounding_score: float = Field(ge=0.0, le=1.0)
    report_ref: str | None = None
    evidence_refs: tuple[str, ...] = ()
    issue_codes: tuple[str, ...] = ()


class AcquisitionStrangleReceipt(BaseModel):
    """Recomputed P28 receipt proving the lossy RequiredData adapter is unreachable."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["strangled", "drift"]
    owner_path: str = "src/polisyos/runtime/quality/acquisition_planner.py"
    predecessor_ref: str = (
        "runtime.quality.acquisition_planner.required_data_single_item_fabrication"
    )
    surviving_callers: tuple[str, ...] = ()
    default_after: str = "all_required_data_gaps_compile_or_fail_closed"
    verified_by: str = "polisyos.runtime.quality.acquisition_planner.acquisition_strangle_receipt"


class AcquisitionReceipt(BaseModel):
    """N7 execution projection; raw/deserialized bytes require current-context replay.

    The private emission seal binds complete bytes to this producer execution.
    It neither authenticates external institutions nor survives serialization.
    Replay recorded artifacts through the configured source owner and current
    request/world to obtain a freshly verified emission before N6 consumption.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: str = ACQUISITION_RECEIPT_SCHEMA_VERSION
    receipt_id: str = Field(min_length=1)
    run_id: str = Field(min_length=1)
    generated_at: datetime
    status: Literal["completed", "completed_no_results", "blocked"]
    source_cycle_index: int = Field(ge=0)
    reentry_cycle_index: int = Field(ge=0)
    acquisition_request: dict[str, Any]
    compiled_requirement_specs: tuple[dict[str, Any], ...]
    capability_requirement_resolutions: tuple[CapabilityRequirementResolution, ...] | None = None
    compiled_spec_count: int = Field(ge=0)
    planner_report: AcquisitionPlannerReport
    planner_report_ref: artifacts.ArtifactRef | None = None
    requirement_basis_binding: AcquisitionRequirementBasisBinding | None = None
    acquisition_family_scores: tuple[AcquisitionFamilyScore, ...]
    owner_artifacts: tuple[AcquisitionOwnerArtifact, ...] = ()
    journal_entries: tuple[AcquisitionJournalEntry, ...] = ()
    grown_world_before_ref: str = Field(min_length=1)
    grown_world_after_ref: str = Field(min_length=1)
    grown_world_added_slots: tuple[str, ...] = ()
    grown_world_delta_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    world_write_outcomes: tuple[AcquisitionWorldWriteOutcome, ...] = ()
    affected_region: AcquisitionAffectedRegion
    grounding_rederivations: tuple[AcquisitionGroundingRederivation, ...] = ()
    useful_design_rate_before: float = Field(ge=0.0, le=1.0)
    useful_design_rate_after: float = Field(ge=0.0, le=1.0)
    real_grounding_result_count: int = Field(ge=0)
    no_result_costed_gap: bool
    cost_summary_usd: float = Field(ge=0.0)
    fail_closed_reasons: tuple[str, ...] = ()
    fallback_strangle_receipt: AcquisitionStrangleReceipt
    compute_economics: dict[str, Any]
    authority_boundary: dict[str, tuple[str, ...]]
    network_call_count: int = Field(default=0, ge=0)
    content_hash: str = ""

    # Omit the return type so Pydantic retains this carrier's JSON Schema.
    @model_serializer(mode="wrap")
    def _serialize_resolution_presence(  # noqa: ANN202
        self, handler: SerializerFunctionWrapHandler
    ):
        return _serialize_capability_requirement_resolution_presence(self, handler)

    @model_validator(mode="after")
    def _set_content_hash(self) -> AcquisitionReceipt:
        if (
            self.planner_report.requirement_basis_binding is not None
            and self.requirement_basis_binding != self.planner_report.requirement_basis_binding
        ):
            raise ValueError("acquisition_receipt_requirement_basis_binding_mismatch")
        if self.planner_report.basis_limitation_code in _N7_BLOCKING_BASIS_LIMITATION_CODES and (
            self.owner_artifacts or self.status != "blocked"
        ):
            raise ValueError("acquisition_receipt_empty_basis_cannot_complete")
        if not self.content_hash:
            object.__setattr__(self, "content_hash", _receipt_content_hash(self))
        return self


class AcquisitionOwnerGateway(Protocol):
    """Thin executor protocol over the real Fabric/OpenAlex/Data Forge owners."""

    def acquire(
        self,
        *,
        record: AcquisitionActionRecord,
        compiled_requirement_spec: Mapping[str, Any],
    ) -> AcquisitionOwnerArtifact | None:
        """Return the earliest journaled owner artifact, or None to fail closed."""


class RecordedAcquisitionOwnerGateway:
    """Record/replay owner gateway used by routine checks without network calls."""

    def __init__(
        self,
        *,
        artifacts_by_requirement: Mapping[str, AcquisitionOwnerArtifact | Mapping[str, Any]],
        skg_calibration_source: ProductionCG2CalibrationSource | None = None,
    ) -> None:
        self._artifacts = {
            str(key): (
                value
                if isinstance(value, AcquisitionOwnerArtifact)
                else AcquisitionOwnerArtifact.model_validate(value)
            )
            for key, value in artifacts_by_requirement.items()
        }
        self._skg_calibration_source = skg_calibration_source

    def acquire(
        self,
        *,
        record: AcquisitionActionRecord,
        compiled_requirement_spec: Mapping[str, Any],
    ) -> AcquisitionOwnerArtifact | None:
        """Replay a recorded owner artifact by compiled requirement ref."""

        ref = record.compiled_requirement_ref or record.requirement_gap_ref or record.gap_id
        artifact = self._artifacts.get(str(ref))
        if artifact is None:
            return None
        return _admit_source_artifact(
            artifact=artifact,
            record=record,
            spec=compiled_requirement_spec,
            source_owner=self._skg_calibration_source,
        )


@dataclass(frozen=True, slots=True)
class _CandidateSnapshotScopeAssessment:
    """Read-only result for matching one declared scope to the selected snapshot."""

    disposition: Literal["matched", "different", "not_established"]
    reason: str
    limitations: tuple[str, ...] = ()


class RealAcquisitionOwnerGateway:
    """Production gateway that records real Fabric/SKG/OpenAlex owner responses.

    Routine validators never instantiate this gateway. The live lane supplies
    the runtime's tenant-bound artifact store, roots, and budget, this gateway
    calls the existing owners, and the returned artifact is then replayed by
    ``RecordedAcquisitionOwnerGateway`` in offline lanes. Standalone callers
    that need persisted SKG capture must supply an explicit artifact store.
    """

    def __init__(
        self,
        *,
        repo_root: Path,
        artifact_store: artifacts.ArtifactStore | None = None,
        network_counter: AcquisitionNetworkCallCounter | None = None,
        allow_openalex_network: bool = False,
        dataset_catalog_factory: Callable[[Path, Path], object] | None = None,
        retrieval_service_factory: Callable[[Path, ArtifactStore | None, object], object]
        | None = None,
        catalog_run_profile: CatalogRunProfile | None = None,
        catalog_serving_source: CatalogServingSourcePaths | None = None,
        fastlane_resolution_policy: FastLaneResolutionPolicy | None = None,
        selected_data_snapshot_ref: object | None = None,
        measurement_root_execution_binding: object | None = None,
        captured_at: datetime | None = None,
        skg_source_snapshot: academic.SourceSnapshot | None = None,
    ) -> None:
        from polisyos.core.contracts import DataSnapshotRef
        from polisyos.fabric import FastLaneResolutionPolicy
        from polisyos.runtime.quality.data_forge_binding import MeasurementRootExecutionBinding

        if fastlane_resolution_policy is None:
            fastlane_resolution_policy = FastLaneResolutionPolicy()
        if type(fastlane_resolution_policy) is not FastLaneResolutionPolicy:
            raise TypeError("n7_fastlane_resolution_policy_invalid")
        if selected_data_snapshot_ref is not None and (
            type(selected_data_snapshot_ref) is not DataSnapshotRef
            or selected_data_snapshot_ref.kind != "fabric.data_snapshot"
            or selected_data_snapshot_ref.media_type != "application/json"
            or selected_data_snapshot_ref.manifest_profile_sha256 is None
        ):
            raise TypeError("n7_selected_measurement_root_snapshot_ref_invalid")
        if measurement_root_execution_binding is not None and (
            type(measurement_root_execution_binding) is not MeasurementRootExecutionBinding
            or not measurement_root_execution_binding.authority_eligible
        ):
            raise TypeError("n7_measurement_root_execution_binding_invalid")
        if selected_data_snapshot_ref is not None and (
            measurement_root_execution_binding is None
            or measurement_root_execution_binding.selected_data_snapshot_ref
            != selected_data_snapshot_ref
        ):
            raise ValueError("n7_selected_snapshot_execution_binding_mismatch")
        self._repo_root = Path(repo_root)
        self._artifact_store = artifact_store
        self._network_counter = network_counter or AcquisitionNetworkCallCounter()
        self._allow_openalex_network = bool(allow_openalex_network)
        self._dataset_catalog_factory = dataset_catalog_factory
        self._retrieval_service_factory = retrieval_service_factory
        self._fastlane_resolution_policy = fastlane_resolution_policy
        self._catalog_run_profile = _validated_catalog_run_profile(catalog_run_profile)
        from polisyos.runtime.quality.substrate_registry import (
            current_catalog_serving_source,
        )

        self._catalog_serving_source = catalog_serving_source or current_catalog_serving_source()
        self._selected_data_snapshot_ref = selected_data_snapshot_ref
        self._measurement_root_execution_binding = measurement_root_execution_binding
        self._captured_at = _utc(captured_at)
        self._skg_source_snapshot = skg_source_snapshot
        self._skg_calibration_source: ProductionCG2CalibrationSource | None = None

    @property
    def network_counter(self) -> AcquisitionNetworkCallCounter:
        """Return the live owner/network counter."""

        return self._network_counter

    @property
    def fastlane_resolution_policy(self) -> FastLaneResolutionPolicy:
        """Return the server-composed FastLane output bounds."""

        return self._fastlane_resolution_policy

    def _new_retrieval_service(self, *, curated_dir: Path, graph: object) -> object:
        """Build the normal service with this gateway's immutable resolution policy."""

        from polisyos.fabric import FastLaneResolutionPolicy
        from polisyos.fabric.retrieval import RetrievalService, resolve_retrieval_providers

        if self._retrieval_service_factory is not None:
            service = self._retrieval_service_factory(
                curated_dir,
                self._artifact_store,
                graph,
            )
            if self._fastlane_resolution_policy != FastLaneResolutionPolicy():
                resolver = getattr(service, "_fastlane", None)
                if getattr(resolver, "resolution_policy", None) != self._fastlane_resolution_policy:
                    raise ValueError("fabric_fastlane_runtime_policy_not_applied")
            return service

        providers = resolve_retrieval_providers()
        return RetrievalService(
            curated_dir=curated_dir,
            artifact_store=self._artifact_store,
            dataset_catalog=graph,
            providers=providers,
            fastlane_resolution_policy=self._fastlane_resolution_policy,
        )

    def _assess_candidate_scope_against_selected_snapshot(
        self,
        *,
        compiled_requirement_spec: Mapping[str, Any],
    ) -> _CandidateSnapshotScopeAssessment:
        """Check one compiled requirement against this job's retained snapshot.

        The assessment reuses the ordinary Fabric projection and selected
        MeasurementRoot reader. It is an in-memory selector only: it does not
        journal an action, persist an owner artifact, or execute a connector.
        The ordinary N7 path still compiles, plans, records, and replays the
        single selected requirement after this check.
        """

        from polisyos.core.contracts import DataSnapshotRef
        from polisyos.runtime.quality.data_forge_binding import (
            MeasurementRootExecutionBinding,
        )

        if (
            type(self._selected_data_snapshot_ref) is not DataSnapshotRef
            or type(self._measurement_root_execution_binding) is not MeasurementRootExecutionBinding
            or not self._measurement_root_execution_binding.authority_eligible
            or self._measurement_root_execution_binding.selected_data_snapshot_ref
            != self._selected_data_snapshot_ref
            or self._artifact_store is None
        ):
            return _CandidateSnapshotScopeAssessment(
                "not_established", "selected_snapshot_execution_binding_invalid"
            )

        before = self._network_counter.network_calls
        try:
            result = self._capture_fabric(
                record=None,
                spec=dict(compiled_requirement_spec),
                candidate_scope_preselection=True,
            )
        except AcquisitionPlannerBindingError as exc:
            assessment = _CandidateSnapshotScopeAssessment(
                "not_established",
                exc.source_refusal_code or "selected_snapshot_scope_refused",
            )
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError) as exc:
            assessment = _CandidateSnapshotScopeAssessment(
                "not_established", f"selected_snapshot_scope_{type(exc).__name__.casefold()}"
            )
        else:
            if type(result) is _CandidateSnapshotScopeAssessment:
                assessment = result
            else:
                assessment = _CandidateSnapshotScopeAssessment(
                    "not_established", "selected_snapshot_scope_response_untyped"
                )
        if self._network_counter.network_calls != before:
            raise AcquisitionPlannerBindingError(
                "n7_candidate_selected_snapshot_provider_call_not_established"
            )
        return assessment

    def acquire(
        self,
        *,
        record: AcquisitionActionRecord,
        compiled_requirement_spec: Mapping[str, Any],
    ) -> AcquisitionOwnerArtifact | None:
        """Call the real owner boundary and journal the raw response."""

        from polisyos.data_forge.read_api import catalog as catalog_read_api
        from polisyos.runtime.quality.substrate_registry import SubstrateRegistryError

        try:
            return self._acquire_from_owner(
                record=record, compiled_requirement_spec=compiled_requirement_spec
            )
        except Exception as exc:
            failure = exc.failure if isinstance(exc, _FabricCaptureError) else exc
            if isinstance(
                failure,
                (
                    catalog_read_api.CatalogReadSourceError,
                    catalog_read_api.BaselineMutationError,
                    catalog_read_api.OverlayAdmissionError,
                    SubstrateRegistryError,
                ),
            ):
                raise AcquisitionPlannerBindingError(
                    str(failure), source_refusal_code=failure.code
                ) from failure
            if isinstance(failure, AcquisitionPlannerBindingError) and (
                failure.source_refusal_code is not None
            ):
                if failure is exc:
                    raise
                raise failure from exc
            if isinstance(exc, _FabricCaptureError):
                _LOGGER.warning("Fabric fetch capture refused: %s", failure)
                return None
            raise

    def _acquire_from_owner(
        self,
        *,
        record: AcquisitionActionRecord,
        compiled_requirement_spec: Mapping[str, Any],
    ) -> AcquisitionOwnerArtifact | None:
        """Dispatch the actual owner only inside the typed source-failure adapter."""

        owner_component = _owner_component_for_record(record, compiled_requirement_spec)
        if owner_component == "data_forge.openalex":
            if not self._allow_openalex_network:
                return None
            return self._capture_openalex(record=record, spec=compiled_requirement_spec)
        if owner_component == "data_forge.skg":
            return self._capture_skg(record=record, spec=compiled_requirement_spec)
        result = self._capture_fabric(record=record, spec=compiled_requirement_spec)
        if result is not None and type(result) is not AcquisitionOwnerArtifact:
            raise AcquisitionPlannerBindingError("n7_candidate_scope_assessment_on_acquire")
        return result

    def _capture_fabric(
        self,
        *,
        record: AcquisitionActionRecord | None,
        spec: Mapping[str, Any],
        candidate_scope_preselection: bool = False,
    ) -> AcquisitionOwnerArtifact | _CandidateSnapshotScopeAssessment | None:
        from polisyos.core.contracts.control import DataResolveRequest
        from polisyos.data_forge.read_api import catalog as catalog_read_api
        from polisyos.data_requirement import DataRequirementSpec
        from polisyos.fabric import (
            project_data_requirement_to_catalog_needs,
            validate_catalog_candidate_fetch_plans,
        )
        from polisyos.fabric.retrieval.service import RetrievalService
        from polisyos.runtime.quality.substrate_registry import (
            default_substrate_catalog_paths,
            require_active_catalog_source,
        )

        capture_fetches = _fabric_fetch_capture_enabled(spec)
        data_needs, requirement_projection = project_data_requirement_to_catalog_needs(
            compiled_requirement_spec=spec,
        )
        if requirement_projection.get("disposition") == "refused":
            if candidate_scope_preselection:
                return _CandidateSnapshotScopeAssessment(
                    "not_established",
                    str(requirement_projection.get("reason") or "catalog_projection_refused"),
                )
            return _fabric_catalog_projection_refusal_artifact(
                record=record,
                spec=spec,
                projection=requirement_projection,
                captured_at=self._captured_at,
            )
        families = tuple(need.metric for need in data_needs)
        require_active_catalog_source(self._catalog_serving_source)
        curated_dir = self._repo_root / "production_data"
        if capture_fetches and self._artifact_store is None:
            _LOGGER.warning(
                "Fabric fetch capture refused: the owner-supplied artifact store is missing"
            )
            return None
        paths = default_substrate_catalog_paths(self._repo_root)
        if self._dataset_catalog_factory is not None:
            graph = self._dataset_catalog_factory(
                paths.l1_dcat_path,
                paths.l1_dcat_path.parent,
            )
        else:
            graph = catalog_read_api.DatasetCatalogGraph(
                paths.l1_dcat_path,
                paths.l1_dcat_path.parent,
                overlay_path=catalog_read_api.default_acquisition_overlay_path(self._repo_root),
            )
        try:
            if self._catalog_serving_source is not None:
                from polisyos.runtime.quality.substrate_registry import (
                    require_catalog_serving_graph_binding,
                )

                require_catalog_serving_graph_binding(graph, self._catalog_serving_source)
            request = DataResolveRequest(
                data_needs=list(data_needs),
                mode="hybrid",
                allow_explore_fallback=False,
            )
            captured_fetches: list[dict[str, Any]] = []
            if capture_fetches:
                try:
                    service = self._new_retrieval_service(
                        curated_dir=curated_dir,
                        graph=graph,
                    )
                    if not callable(getattr(service, "resolve", None)) or not callable(
                        getattr(service, "execute_persisted_fetch_capture", None)
                    ):
                        raise ValueError("fabric_fetch_capture_service_invalid")
                    service_store = getattr(service, "artifact_store", None)
                    if service_store is None:
                        raise ValueError("fabric_fetch_capture_store_missing")
                    if service_store is not self._artifact_store:
                        raise ValueError("fabric_fetch_capture_store_identity_mismatch")
                    response = service.resolve(
                        request,
                        run_profile=self._catalog_run_profile,
                    )
                    validate_catalog_candidate_fetch_plans(
                        requirement_projection=requirement_projection,
                        fetch_plans=response.fetch_plans,
                    )
                    if len(response.fetch_plans) != 1:
                        raise ValueError("fabric_fetch_capture_requires_one_plan")
                    plan = response.fetch_plans[0]
                    if self._selected_data_snapshot_ref is not None:
                        return self._capture_selected_measurement_root_snapshot(
                            record=record,
                            spec=spec,
                            plan=plan,
                            response=response,
                            service=service,
                            graph=graph,
                            data_needs=data_needs,
                            requirement_projection=requirement_projection,
                            candidate_scope_preselection=candidate_scope_preselection,
                        )
                    preflight_views: list[FetchCapturePreflightView] = []

                    def validate_local_route(view: FetchCapturePreflightView) -> None:
                        if preflight_views:
                            raise ValueError("fabric_fetch_capture_preflight_repeated")
                        if (
                            view.plan_id != plan.plan_id
                            or view.metric_id != plan.metric_id
                            or view.connector_id != plan.connector_id
                            or view.profile_id != plan.profile_id
                        ):
                            raise ValueError("fabric_fetch_capture_plan_identity_mismatch")
                        if not isinstance(graph, catalog_read_api.DatasetCatalogGraph):
                            raise ValueError("fabric_fetch_capture_catalog_owner_missing")
                        runtime_binding = graph.bind_fetch_target(
                            metric_id=plan.metric_id,
                            connector_id=plan.connector_id,
                            request_dataset_id=plan.dataset_id,
                            profile_id=plan.profile_id,
                            filters=plan.filters,
                        )
                        runtime_binding_fingerprint = canon.fingerprint(
                            runtime_binding.model_dump(mode="json"),
                            prefix=True,
                            canon_spec=canon.CanonSpec(
                                forbid_floats=False,
                                exclude_none=False,
                            ),
                        )
                        if runtime_binding_fingerprint != view.catalog_binding_fingerprint:
                            raise ValueError("fabric_fetch_capture_catalog_binding_mismatch")
                        RetrievalService.require_bounded_capture_route(
                            service, view, approved_root=self._repo_root
                        )
                        preflight_views.append(view)

                    def validate_persisted_result(view: FetchCapturePostflightView) -> None:
                        if len(preflight_views) != 1:
                            raise ValueError("fabric_fetch_capture_preflight_missing")
                        preflight_view = preflight_views[0]
                        if view.plan_fingerprint != preflight_view.plan_fingerprint:
                            raise ValueError("fabric_fetch_capture_postflight_binding_mismatch")
                        if (
                            view.effective_config_fingerprint
                            != preflight_view.effective_config_fingerprint
                            or view.source_profile_fingerprint
                            != preflight_view.source_profile_fingerprint
                        ):
                            raise ValueError(
                                "fabric_fetch_capture_postflight_config_binding_mismatch"
                            )
                        captured_fetches.extend(
                            _captured_fabric_fetches(
                                plan=plan,
                                postflight=view,
                                store=cast("ArtifactStore", service_store),
                                catalog=graph,
                            )
                        )

                    service.execute_persisted_fetch_capture(
                        response.fetch_plans,
                        preflight=validate_local_route,
                        postflight=validate_persisted_result,
                    )
                    if len(captured_fetches) != 1:
                        raise ValueError("fabric_fetch_capture_postflight_missing")
                except (
                    AttributeError,
                    OSError,
                    RuntimeError,
                    TypeError,
                    ValueError,
                ) as exc:
                    if isinstance(exc, AcquisitionPlannerBindingError):
                        raise
                    # Preserve every failure here. The public owner boundary
                    # alone decides typed source refusal versus the existing
                    # optional non-source capture fallback.
                    raise _FabricCaptureError(exc) from exc
            else:
                service = self._new_retrieval_service(
                    curated_dir=curated_dir,
                    graph=graph,
                )
                response = service.resolve(
                    request,
                    run_profile=self._catalog_run_profile,
                )
                validate_catalog_candidate_fetch_plans(
                    requirement_projection=requirement_projection,
                    fetch_plans=response.fetch_plans,
                )
                if self._selected_data_snapshot_ref is not None:
                    if len(response.fetch_plans) != 1:
                        raise AcquisitionPlannerBindingError(
                            "n7_selected_measurement_root_requires_one_current_plan",
                            source_refusal_code=(
                                "n7_selected_measurement_root_requires_one_current_plan"
                            ),
                        )
                    return self._capture_selected_measurement_root_snapshot(
                        record=record,
                        spec=spec,
                        plan=response.fetch_plans[0],
                        response=response,
                        service=service,
                        graph=graph,
                        data_needs=data_needs,
                        requirement_projection=requirement_projection,
                        candidate_scope_preselection=candidate_scope_preselection,
                    )
        finally:
            close = getattr(graph, "close", None)
            if callable(close):
                close()
        if candidate_scope_preselection or record is None:
            return _CandidateSnapshotScopeAssessment(
                "not_established", "selected_snapshot_owner_response_missing"
            )
        owner_response_kind = (
            "fabric_fetch_capture" if capture_fetches else "fabric_catalog_resolution"
        )
        owner_response = {
            "owner_response_kind": owner_response_kind,
            "mode": response.mode,
            "fetch_plan_count": len(response.fetch_plans),
            "candidate_count": len(response.candidates),
            "warnings": response.warnings,
            "families": list(families),
            "requirement_projection": requirement_projection,
            "compiled_requirement_spec_hash": _stable_content_hash(
                {
                    key: value
                    for key, value in spec.items()
                    if key in DataRequirementSpec.model_fields
                }
            ),
            "data_needs": [need.model_dump(mode="json") for need in data_needs],
            "candidate_only": True,
            "fetch_plans": [plan.model_dump(mode="json") for plan in response.fetch_plans],
            "candidates": [candidate.model_dump(mode="json") for candidate in response.candidates],
        }
        if capture_fetches:
            owner_response.update(
                {
                    "capture_mode": _FABRIC_CAPTURE_MODE_PERSISTED_PAYLOAD,
                    "captured_fetch_count": len(captured_fetches),
                    "captured_fetches": captured_fetches,
                }
            )
        payload = _fabric_response_payload(
            spec=spec,
            response=owner_response,
        )
        return _artifact_from_owner_response(
            owner_component="fabric.retrieval",
            owner_endpoint=(
                "RetrievalService.resolve/execute_persisted_fetch_capture"
                if capture_fetches
                else "RetrievalService.resolve"
            ),
            record=record,
            spec=spec,
            payload=payload,
            captured_at=self._captured_at,
            network_call=False,
            cost_usd=0.0,
        )

    def _capture_selected_measurement_root_snapshot(
        self,
        *,
        record: AcquisitionActionRecord | None,
        spec: Mapping[str, Any],
        plan: object,
        response: object,
        service: object,
        graph: object,
        data_needs: Sequence[DataNeed],
        requirement_projection: Mapping[str, Any],
        candidate_scope_preselection: bool = False,
    ) -> AcquisitionOwnerArtifact | _CandidateSnapshotScopeAssessment:
        """Consume the exact selected snapshot after rejoining current N7 owners.

        This path reads the already persisted result bytes from the admitted
        tenant store. It does not execute the connector or claim that the old
        bytes still match today's external source.
        """

        from polisyos.core.artifacts import load_core_json_artifact
        from polisyos.core.contracts import (
            DataSnapshot,
            DataSnapshotRef,
            MeasurementRootDataSnapshotLineage,
        )
        from polisyos.core.contracts.control import DataNeed, FetchPlan
        from polisyos.data_forge.read_api import catalog as catalog_read_api
        from polisyos.fabric.connectors import resolve_connection_config
        from polisyos.fabric.retrieval import (
            FabricFetchCustodyError,
            RetrievalProviders,
            RetrievalService,
            read_captured_fetch,
        )
        from polisyos.runtime.quality.data_forge_binding import (
            FabricMeasurementRootBindingError,
            FabricMeasurementRootPayload,
            MeasurementRootExecutionBinding,
            _measurement_fetch_result_is_complete,
            _measurement_root_put_options,
            _validate_fabric_measurement_observation_rows,
            _validate_fabric_measurement_source_selection,
            _validate_wdi_requirement_rows,
            _verify_scoped_measurement_root_profile,
        )
        from polisyos.runtime.quality.data_snapshot_lineage import (
            validate_data_snapshot_owner_lineage,
        )

        def refuse(code: str, exc: Exception | None = None) -> None:
            error = AcquisitionPlannerBindingError(code, source_refusal_code=code)
            if exc is None:
                raise error
            raise error from exc

        try:
            selected_ref = self._selected_data_snapshot_ref
            execution_binding = self._measurement_root_execution_binding
            store = self._artifact_store
            if (
                type(selected_ref) is not DataSnapshotRef
                or type(execution_binding) is not MeasurementRootExecutionBinding
                or not execution_binding.authority_eligible
                or execution_binding.selected_data_snapshot_ref != selected_ref
            ):
                refuse("n7_selected_measurement_root_execution_binding_invalid")
            if store is None:
                refuse("n7_selected_measurement_root_store_missing")
            if type(plan) is not FetchPlan:
                refuse("n7_selected_measurement_root_current_plan_invalid")
            if (
                len(data_needs) != 1
                or not getattr(response, "fetch_plans", None)
                or tuple(response.fetch_plans) != (plan,)
                or type(data_needs[0]) is not DataNeed
                or not isinstance(plan.connector_id, str)
                or not plan.connector_id
                or not isinstance(plan.profile_id, str)
                or not plan.profile_id
            ):
                refuse("n7_selected_measurement_root_current_plan_mismatch")

            admission = execution_binding.admission
            current_scope = admission.scope
            consumer_job = admission.job
            if (
                not current_scope.tenant_id
                or not current_scope.cell_id
                or not consumer_job.job_id
                or not consumer_job.run_id
            ):
                refuse("n7_selected_measurement_root_consumer_scope_incomplete")

            snapshot = DataSnapshot.model_validate(load_core_json_artifact(store, selected_ref))
            if type(snapshot.source_lineage) is not MeasurementRootDataSnapshotLineage:
                refuse("n7_selected_measurement_root_lineage_not_selected")
            lineage = snapshot.source_lineage
            validate_data_snapshot_owner_lineage(store, selected_ref, snapshot)

            snapshot_manifest = store.get_manifest_by_profile(
                selected_ref.artifact_id,
                selected_ref.manifest_profile_sha256,
            )
            snapshot_tenant = snapshot_manifest.tenant_context
            # The existing DataSnapshot producer leaves this manifest unscoped;
            # the selected execution binding and rooted closure below carry scope.
            # If the manifest states a tenant, it must agree exactly.
            if (
                snapshot_manifest.kind != DataSnapshot.ARTIFACT_KIND
                or snapshot_manifest.media_type != DataSnapshot.ARTIFACT_MEDIA_TYPE
                or snapshot_manifest.artifact_schema is None
                or snapshot_manifest.artifact_schema.name != DataSnapshot.ARTIFACT_SCHEMA_NAME
                or (
                    snapshot_tenant is not None
                    and (
                        snapshot_tenant.tenant_id != current_scope.tenant_id
                        or snapshot_tenant.cell_id != current_scope.cell_id
                    )
                )
            ):
                refuse("n7_selected_measurement_root_snapshot_scope_mismatch")

            root_manifest = store.get_manifest_by_profile(
                lineage.measurement_root_ref.artifact_id,
                lineage.measurement_root_ref.manifest_profile_sha256,
            )
            root_tenant = root_manifest.tenant_context
            root_closure = root_manifest.same_input_closure
            if (
                root_tenant is None
                or root_tenant.tenant_id != current_scope.tenant_id
                or root_tenant.cell_id != current_scope.cell_id
                or root_closure is None
                or root_closure.status != "closed"
                or root_closure.tenant_id != current_scope.tenant_id
                or root_closure.cell_id != current_scope.cell_id
                or not root_closure.run_id
                or not root_closure.job_id
            ):
                refuse("n7_selected_measurement_root_source_scope_mismatch")
            root_payload = FabricMeasurementRootPayload.model_validate(
                load_core_json_artifact(store, lineage.measurement_root_ref)
            )
            if (
                root_payload.payload_ref != snapshot.data_ref
                or root_payload.fetch_receipt_ref != lineage.fetch_receipt_ref
                or root_payload.catalog_binding_ref != lineage.catalog_binding_ref
                or root_payload.observed_row_count <= 0
            ):
                refuse("n7_selected_measurement_root_source_lineage_mismatch")

            if type(graph) is not catalog_read_api.DatasetCatalogGraph:
                refuse("n7_selected_measurement_root_catalog_owner_missing")
            try:
                captured = read_captured_fetch(
                    store=store,
                    fetch_receipt_ref=lineage.fetch_receipt_ref,
                    catalog=graph,
                )
            except FabricFetchCustodyError as exc:
                if exc.code == "catalog_fetch_plan_changed":
                    refuse("n7_selected_measurement_root_catalog_binding_mismatch", exc)
                refuse("n7_selected_measurement_root_snapshot_invalid", exc)
            fetch_receipt = captured.receipt
            if fetch_receipt.used_plan != plan and candidate_scope_preselection:
                return _CandidateSnapshotScopeAssessment(
                    "different", "current_selected_fetch_plan_differs"
                )
            if (
                fetch_receipt.used_plan != plan
                or fetch_receipt.result.data != snapshot.data_ref
                or fetch_receipt.catalog_binding_ref != lineage.catalog_binding_ref
                or not _measurement_fetch_result_is_complete(
                    fetch_receipt.result,
                    expected_row_count=root_payload.observed_row_count,
                )
            ):
                refuse("n7_selected_measurement_root_receipt_plan_mismatch")
            current_binding = captured.catalog_binding
            if captured.catalog_binding_ref != lineage.catalog_binding_ref:
                refuse("n7_selected_measurement_root_catalog_binding_mismatch")

            if type(service) is not RetrievalService:
                refuse("n7_selected_measurement_root_retrieval_owner_missing")
            executor = service._executor
            execution = executor._bind_execution(plan)
            executor._validate_execution_binding(plan, execution)
            providers = RetrievalProviders(
                registry=service._registry,
                profiles=service._profiles,
                tracer=service._tracer,
                metrics=service._metrics,
            )
            try:
                source_id = _validate_fabric_measurement_source_selection(
                    catalog=graph,
                    catalog_binding=current_binding,
                    connector_id=plan.connector_id,
                    profile_id=plan.profile_id,
                    providers=providers,
                )
            except (OSError, RuntimeError, TypeError, ValueError) as exc:
                refuse("n7_selected_measurement_root_source_profile_not_current", exc)
            profile = providers.profiles.get(plan.profile_id)
            if profile is None:
                refuse("n7_selected_measurement_root_profile_not_current")
            current_config = resolve_connection_config(profile)
            if current_config != execution.connection_config:
                refuse("n7_selected_measurement_root_profile_binding_mismatch")

            stored_result = captured.result
            if stored_result.row_count != root_payload.observed_row_count:
                refuse("n7_selected_measurement_root_payload_row_count_mismatch")
            contract, contract_revision = service._registry.resolve_schema_contract(
                connector_id=plan.connector_id,
                dataset_id=plan.dataset_id,
            )
            validation = service._registry.validate_fetch_result(
                connector_id=plan.connector_id,
                dataset_id=plan.dataset_id,
                result=stored_result,
            )
            if (
                contract is None
                or validation.errors
                or validation.contract_id != contract.contract_id
                or validation.contract_version != str(contract.schema_version)
                or validation.contract_content_hash != contract.content_hash
            ):
                refuse("n7_selected_measurement_root_contract_not_current")
            historical_wdi = (
                contract.connector_id == "worldbank.wdi"
                and contract.contract_id == "worldbank.wdi.generic"
                and contract.model_copy(update={"measurement_observation_roles": None}).content_hash
                == root_payload.connector_contract_content_hash
                and root_payload.connector_contract_id == contract.contract_id
                and root_payload.connector_contract_version == str(contract.schema_version)
            )
            if not historical_wdi and (
                contract.measurement_observation_roles is None
                or contract.contract_id != root_payload.connector_contract_id
                or contract.content_hash != root_payload.connector_contract_content_hash
                or str(contract.schema_version) != root_payload.connector_contract_version
            ):
                refuse("n7_selected_measurement_root_contract_not_current")
            _current_contract, current_revision = service._registry.resolve_schema_contract(
                connector_id=plan.connector_id,
                dataset_id=plan.dataset_id,
            )
            if current_revision != contract_revision or _current_contract != contract:
                refuse("n7_selected_measurement_root_contract_changed")

            active_requirement = DataRequirementSpec.model_validate(
                {key: spec[key] for key in DataRequirementSpec.model_fields if key in spec}
            )
            if historical_wdi:
                need = data_needs[0]
                _validate_wdi_requirement_rows(
                    stored_result.data,
                    requirement=active_requirement,
                    geography=str(getattr(need, "geography", "") or ""),
                    start=str(getattr(need, "time_start", "") or ""),
                    end=str(getattr(need, "time_end", "") or ""),
                    dataset_id=plan.dataset_id,
                )
                observation_match_limitations = (
                    "historical_wdi_role_map_not_established",
                    "model_port_representation_binding_not_established",
                    "model_port_unit_binding_not_established",
                    "model_port_period_basis_binding_not_established",
                )
            else:
                # The current Catalog plan and stored receipt agree on the canonical metric.
                observed_need = data_needs[0].model_copy(update={"metric": plan.metric_id})
                observation_match_limitations = _validate_fabric_measurement_observation_rows(
                    stored_result.data,
                    contract=contract,
                    requirement=active_requirement,
                    need=observed_need,
                    request_dataset_id=plan.dataset_id,
                )

            try:
                _verify_scoped_measurement_root_profile(
                    store=store,
                    selected_ref=lineage.measurement_root_ref,
                    manifest=root_manifest,
                    options=_measurement_root_put_options(
                        fabric_fetch_ref=lineage.fetch_receipt_ref
                    ),
                    expected_run_id=root_closure.run_id,
                    expected_job_id=root_closure.job_id,
                )
            except (OSError, RuntimeError, TypeError, ValueError) as exc:
                refuse("n7_selected_measurement_root_source_authority_invalid", exc)

            consumer = {
                "job_id": consumer_job.job_id,
                "run_id": consumer_job.run_id,
                "tenant_id": current_scope.tenant_id,
                "cell_id": current_scope.cell_id,
            }
            owner_response = {
                "owner_response_kind": "fabric_selected_measurement_root_snapshot",
                "consumer_binding": consumer,
                "source_binding": {
                    "producer_job_id": root_closure.job_id,
                    "producer_run_id": root_closure.run_id,
                    "tenant_id": root_tenant.tenant_id,
                    "cell_id": root_tenant.cell_id,
                },
                "selected_data_snapshot_ref": selected_ref.model_dump(mode="json"),
                "measurement_root_ref": lineage.measurement_root_ref.model_dump(mode="json"),
                "fetch_receipt_ref": lineage.fetch_receipt_ref.model_dump(mode="json"),
                "catalog_binding_ref": lineage.catalog_binding_ref.model_dump(mode="json"),
                "payload_ref": snapshot.data_ref.model_dump(mode="json"),
                "compiled_requirement_spec_hash": _stable_content_hash(
                    {
                        key: value
                        for key, value in spec.items()
                        if key in DataRequirementSpec.model_fields
                    }
                ),
                "data_needs": [need.model_dump(mode="json") for need in data_needs],
                "requirement_projection": dict(requirement_projection),
                "current_plan": plan.model_dump(mode="json"),
                "current_profile_id": profile.profile_id,
                "current_source_id": source_id,
                "connector_contract_id": contract.contract_id,
                "connector_contract_version": str(contract.schema_version),
                "connector_contract_content_hash": contract.content_hash,
                "historical_wdi_role_map": historical_wdi,
                "observation_match_limitations": list(observation_match_limitations),
                "stored_payload_sha256": str(snapshot.data_ref.artifact_id),
                "row_count": stored_result.row_count,
                "source_agreement_status": "not_replayed_at_n7_consumption",
                "authority_scope": "selected_measurement_root_custody_only",
                "candidate_only": True,
            }
            if candidate_scope_preselection:
                raw_profile = active_requirement.metadata.get("scope_profile")
                if not isinstance(raw_profile, Mapping):
                    return _CandidateSnapshotScopeAssessment(
                        "not_established", "candidate_scope_profile_missing"
                    )
                try:
                    occurrence = verify_candidate_scope_occurrence_profile(raw_profile)
                except (TypeError, ValueError):
                    occurrence = None
                if (
                    occurrence is None
                    or not occurrence.measurement_unit
                    or not occurrence.period_basis
                ):
                    return _CandidateSnapshotScopeAssessment(
                        "not_established", "candidate_scope_unit_or_basis_incomplete"
                    )
                if any(
                    limitation in observation_match_limitations
                    for limitation in (
                        "measurement_population_not_established",
                        "measurement_source_unit_not_established",
                    )
                ):
                    return _CandidateSnapshotScopeAssessment(
                        "not_established",
                        "selected_snapshot_scope_coordinate_not_established",
                        tuple(observation_match_limitations),
                    )
                if record is not None:
                    refuse("n7_candidate_scope_assessment_record_unexpected")
                return _CandidateSnapshotScopeAssessment(
                    "matched",
                    "selected_snapshot_scope_matched",
                    tuple(observation_match_limitations),
                )
            if record is None:
                refuse("n7_candidate_scope_assessment_record_missing")
            payload = _fabric_response_payload(spec=spec, response=owner_response)
            return _artifact_from_owner_response(
                owner_component="fabric.retrieval",
                owner_endpoint="selected typed MeasurementRoot DataSnapshot",
                record=record,
                spec=spec,
                payload=payload,
                captured_at=self._captured_at,
                network_call=False,
                cost_usd=0.0,
            )
        except AcquisitionPlannerBindingError:
            raise
        except FabricMeasurementRootBindingError as exc:
            refuse(exc.code, exc)
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError) as exc:
            refuse("n7_selected_measurement_root_snapshot_invalid", exc)

    def _capture_skg(
        self,
        *,
        record: AcquisitionActionRecord,
        spec: Mapping[str, Any],
    ) -> AcquisitionOwnerArtifact | None:
        from polisyos.data_forge.read_api import academic
        from polisyos.runtime.quality.production_grounding_calibration import (
            ProductionCG2CalibrationSource,
        )
        from polisyos.runtime.quality.substrate_registry import (
            DEFAULT_L2_SCHOLAR_KG_PATH,
        )

        store = self._artifact_store
        if store is None:
            # A live owner may write only through the runtime's tenant-bound store.
            # Standalone demonstrations must receive an explicit test-owned store.
            return None

        source = self._skg_source_snapshot
        if source is None:
            path = self._repo_root / DEFAULT_L2_SCHOLAR_KG_PATH
            if path.is_file():
                with path.open("rb") as stream:
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
                source = academic.SourceSnapshot(
                    path=path, reference=f"duckdb://{path.resolve()}", sha256=digest
                )
        request = _source_grounding_request(record, spec)
        owner = ProductionCG2CalibrationSource(
            source=source,
            store=store,
            scratch=self._repo_root / ".n7-live-scratch" / "source-query",
        )
        self._skg_calibration_source = owner
        ref = owner.produce(request)
        resolution = owner.replay(ref=ref, request=request)
        response = {
            "owner_response_kind": "skg_exact_request_source_resolution",
            "resolution_ref": ref.model_dump(mode="json"),
            "resolution": resolution.model_dump(mode="json"),
        }
        payload = {
            "owner_response_kind": "real_owner_capture",
            "owner_response": response,
            "raw_owner_response_hash": _stable_content_hash(response),
            "acquired_substrate_registrations": [],
            "candidate_bindings": [],
        }
        artifact = _artifact_from_owner_response(
            owner_component="data_forge.skg",
            owner_endpoint="ProductionCG2CalibrationSource.produce/replay",
            record=record,
            spec=spec,
            payload=payload,
            captured_at=self._captured_at,
            network_call=False,
            cost_usd=0.0,
        )
        _seal_emission(
            artifact,
            _VERIFIED_SOURCE_EMISSIONS,
            (owner, _canonical_model_bytes(request)),
        )
        return artifact

    def _capture_openalex(
        self,
        *,
        record: AcquisitionActionRecord,
        spec: Mapping[str, Any],
    ) -> AcquisitionOwnerArtifact | None:
        import asyncio

        from polisyos.data_forge.read_api import academic as academic_read_api

        async def _run() -> dict[str, Any]:
            async with academic_read_api.OpenAlexClient(
                max_rps=1,
                max_concurrent=1,
                max_retries=1,
            ) as client:
                return await client.list_works(
                    academic_read_api.OpenAlexRequest(
                        filter_expr='title.search:"policy"',
                        sort="cited_by_count:desc",
                        per_page=1,
                        select="id,title,publication_year,cited_by_count",
                    )
                )

        self._network_counter.record_call(
            owner_component="data_forge.openalex",
            endpoint="OpenAlexClient.list_works",
        )
        response = asyncio.run(_run())
        payload = _fabric_response_payload(
            spec=spec,
            response={
                "owner_response_kind": "openalex_live_response",
                "result_count": len(response.get("results") or []),
                "openalex": response,
                "families": _required_families_for_spec(spec),
            },
        )
        return _artifact_from_owner_response(
            owner_component="data_forge.openalex",
            owner_endpoint="OpenAlexClient.list_works",
            record=record,
            spec=spec,
            payload=payload,
            captured_at=self._captured_at,
            network_call=True,
            cost_usd=0.0,
        )


def _source_grounding_request(
    record: AcquisitionActionRecord, spec: Mapping[str, Any]
) -> SourceGroundingRequest:
    from polisyos.runtime.quality.production_grounding_calibration import (
        SourceGroundingRequest,
    )

    context = spec.get("runtime_grounding_context")
    context = context if isinstance(context, Mapping) else {}
    return SourceGroundingRequest.model_validate_json(
        json.dumps(
            {
                "requirement_ref": str(record.compiled_requirement_ref or record.gap_id),
                "claim_ref": spec.get("claim_ref") or spec.get("claim_id"),
                "compiled_requirement": {
                    key: value for key, value in spec.items() if key != "runtime_grounding_context"
                },
                "design_problem": context.get("design_problem"),
                "world_snapshot": context.get("world_snapshot"),
            },
            allow_nan=False,
        )
    )


def _admit_source_artifact(
    *,
    artifact: AcquisitionOwnerArtifact,
    record: AcquisitionActionRecord,
    spec: Mapping[str, Any],
    source_owner: ProductionCG2CalibrationSource | None,
) -> AcquisitionOwnerArtifact:
    from polisyos.runtime.quality.production_grounding_calibration import (
        ProductionCG2CalibrationSource,
        UnverifiedSourceGroundingRefusal,
    )

    expected_owner = _owner_component_for_record(record, spec)
    if expected_owner != "data_forge.skg" and not artifact.owner_component.startswith(
        "data_forge.skg"
    ):
        return artifact
    request = _source_grounding_request(record, spec)
    context = (source_owner, _canonical_model_bytes(request))
    reasons: list[str] = []
    if artifact.owner_component != "data_forge.skg" or expected_owner != "data_forge.skg":
        reasons.append("source_capture_expected_owner_route_mismatch")
    if type(source_owner) is not ProductionCG2CalibrationSource:
        reasons.append("source_capture_replay_context_unavailable")
    if not reasons:
        try:
            response = artifact.payload["owner_response"]
            ref = artifacts.ArtifactRef.model_validate(response["resolution_ref"])
            current = source_owner.replay(ref=ref, request=request)
            expected_response = {
                "owner_response_kind": "skg_exact_request_source_resolution",
                "resolution_ref": ref.model_dump(mode="json"),
                "resolution": current.model_dump(mode="json"),
            }
            expected_payload = {
                "owner_response_kind": "real_owner_capture",
                "owner_response": expected_response,
                "raw_owner_response_hash": _stable_content_hash(expected_response),
                "acquired_substrate_registrations": [],
                "candidate_bindings": [],
            }
            if artifact.requirement_ref != request.requirement_ref or _stable_content_hash(
                artifact.payload
            ) != _stable_content_hash(expected_payload):
                raise ValueError("source_capture_complete_emission_mismatch")
        except (KeyError, TypeError, ValueError, OSError) as exc:
            reasons.append(f"source_capture_replay_refused:{type(exc).__name__}:{exc}")
    if reasons:
        refusal = UnverifiedSourceGroundingRefusal(
            request=request,
            submitted_artifact_ref=artifact.artifact_ref,
            submitted_content_hash=artifact.content_hash,
            refusal_reasons=tuple(reasons),
        )
        response = {
            "owner_response_kind": "skg_unverified_source_refusal",
            "refusal": refusal.model_dump(mode="json"),
        }
        expected_payload = {
            "owner_response_kind": "real_owner_capture",
            "owner_response": response,
            "raw_owner_response_hash": _stable_content_hash(response),
            "acquired_substrate_registrations": [],
            "candidate_bindings": [],
        }
    emitted = _artifact_from_owner_response(
        owner_component="data_forge.skg",
        owner_endpoint="N7.current_context_source_admission",
        record=record,
        spec=spec,
        payload=expected_payload,
        captured_at=_utc(None),
        network_call=False,
        cost_usd=artifact.cost_usd,
    )
    _seal_emission(emitted, _VERIFIED_SOURCE_EMISSIONS, context)
    return emitted


class _RankedVOI(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    gap_id: str | None
    strategy: str
    decision_ref: str
    expected_value: float
    expected_cost: float
    value_unit: str | None = None


def plan_evidence_acquisition(
    *,
    run_id: str,
    gaps: Sequence[AcquisitionGap | Mapping[str, Any]],
    voi_report: BaseModel | Mapping[str, Any] | None = None,
    measurement_voi_binding: MeasurementVOIRankingBinding | None = None,
    generated_at: datetime | None = None,
    planning_context_hash: str | None = None,
    requirement_basis_binding: AcquisitionRequirementBasisBinding | None = None,
) -> AcquisitionPlannerReport:
    """Plan evidence acquisition actions for runtime gaps.

    Args:
        run_id: Runtime or Scientist run identifier.
        gaps: Evidence gaps that need an ADR-0166 routing decision.
        voi_report: Optional VOI report. Ranking is applied only after the
            eligibility matrix is computed.
        measurement_voi_binding: Optional owner-selected CAS report and exact
            gap/strategy/objective join for one recomputed measurement comparison.
        generated_at: Optional report timestamp.

    Returns:
        An acquisition planner report with one action record per gap.
    """

    normalized_gaps = [
        gap if isinstance(gap, AcquisitionGap) else AcquisitionGap.model_validate(gap)
        for gap in gaps
    ]
    ranking_ref = _voi_ranking_ref(voi_report)
    ranked_by_gap = _ranked_voi_by_gap(voi_report)
    ranking_refs_by_gap: dict[str, str | None] = {}
    if measurement_voi_binding is not None:
        measurement_rank = _measurement_ranked_voi_from_cas(
            measurement_voi_binding,
            run_id=run_id,
            gaps=normalized_gaps,
            at=_utc(generated_at),
        )
        if measurement_rank is not None:
            ranked_by_gap[measurement_voi_binding.gap_id] = (measurement_rank,)
            ranking_refs_by_gap[measurement_voi_binding.gap_id] = str(
                measurement_voi_binding.report_ref.artifact_id
            )
    records = tuple(
        _plan_gap(
            run_id=run_id,
            gap=gap,
            ranked=ranked_by_gap.get(gap.gap_id, ()),
            ranking_ref=ranking_refs_by_gap.get(gap.gap_id, ranking_ref),
        )
        for gap in normalized_gaps
    )
    summary = _report_summary(records)
    status = "blocked" if summary["blocked"] else "warn" if summary["limited"] else "pass"
    limitation = None
    cost_status = None
    boundary = _authority_boundary()
    if not records:
        # The public planner receives a supplied set, not a complete route
        # reconciliation. Its emptiness does not prove a compiler gap absent.
        status = "blocked"
        boundary["authoritative_for"] = ("provided_gap_set_empty",)
        boundary["may_not_use_for"] = (
            *boundary["may_not_use_for"],
            "source_compiler_route_absence",
            "acquisition_dispatch",
        )
        boundary["provided_gap_set"] = (
            "empty",
            "source_compiler_route_completeness_not_established",
        )
        boundary["cost_estimation"] = ("not_estimated",)
        if requirement_basis_binding is not None:
            limitation = "unbound_requirement_input_refused"
            cost_status = "not_estimated"
    elif requirement_basis_binding is not None:
        limitation = _n7_candidate_basis_limitation(requirement_basis_binding.resolution)
        if limitation is not None:
            if status == "blocked" and not _N7_BLOCKED_CANDIDATE_REPORT_EMISSION_ENABLED:
                raise AcquisitionPlannerBindingError(
                    "n7_blocked_candidate_reader_rollout_not_admitted"
                )
            if status == "pass":
                status = "warn"
    report = AcquisitionPlannerReport(
        run_id=run_id,
        generated_at=_utc(generated_at),
        acquisition_records=records,
        status=status,
        summary=summary,
        authority_boundary=boundary,
        requirement_basis_binding=requirement_basis_binding,
        basis_limitation_code=limitation,
        cost_estimation_status=cost_status,
    )
    if planning_context_hash is None:
        return report
    return bind_acquisition_planner_report(
        report,
        planning_context_hash=planning_context_hash,
    )


def plan_requirement_gap_acquisition(
    *,
    run_id: str,
    requirement_gaps: Sequence[AcquisitionRequirementGap | Mapping[str, Any]],
    voi_report: BaseModel | Mapping[str, Any] | None = None,
    measurement_voi_binding: MeasurementVOIRankingBinding | None = None,
    generated_at: datetime | None = None,
    planning_context_hash: str | None = None,
    requirement_basis_binding: AcquisitionRequirementBasisBinding | None = None,
) -> AcquisitionPlannerReport:
    """Plan acquisition from typed gaps derived from compiled RequirementSpecs.

    Args:
        run_id: Runtime or Scientist run identifier.
        requirement_gaps: Typed gaps emitted from compiled requirement specs.
        voi_report: Optional VOI report. It is filtered by the eligibility
            matrix after requirement gaps are normalized.
        measurement_voi_binding: Optional owner-selected CAS report and exact
            gap/strategy/objective join for one recomputed measurement comparison.
        generated_at: Optional report timestamp.

    Returns:
        An acquisition report whose records preserve RequirementSpec refs.
    """

    normalized = [
        gap
        if isinstance(gap, AcquisitionRequirementGap)
        else AcquisitionRequirementGap.model_validate(gap)
        for gap in requirement_gaps
    ]
    return plan_evidence_acquisition(
        run_id=run_id,
        gaps=[gap.to_acquisition_gap() for gap in normalized],
        voi_report=voi_report,
        measurement_voi_binding=measurement_voi_binding,
        generated_at=generated_at,
        planning_context_hash=planning_context_hash,
        requirement_basis_binding=requirement_basis_binding,
    )


class AcquisitionPlanner:
    """Build GY costed acquisition terminals through the canonical planner."""

    def plan_from_required_data(
        self,
        required_data: object,
        *,
        workspace_id: str,
        voi: float | None = None,
    ) -> AcquisitionPlan:
        """Convert one RequiredDataSpec gap into a DataNeedSpec and costed plan."""

        missing_distributions = tuple(getattr(required_data, "missing_distributions", ()) or ())
        if not missing_distributions:
            raise ValueError("required_data_missing_distributions_required")
        if len(missing_distributions) != 1:
            raise ValueError("lossless_multi_gap_planning_required")
        (missing_distribution,) = missing_distributions
        return self._plan_one_required_distribution(
            missing_distribution=str(missing_distribution),
            required_data=required_data,
            workspace_id=workspace_id,
            voi=voi,
        )

    def plans_from_required_data(
        self,
        required_data: object,
        *,
        workspace_id: str,
        voi: float | None = None,
    ) -> tuple[AcquisitionPlan, ...]:
        """Convert every RequiredDataSpec gap into an N7 acquisition plan."""

        missing_distributions = tuple(getattr(required_data, "missing_distributions", ()) or ())
        if not missing_distributions:
            raise ValueError("required_data_missing_distributions_required")
        return tuple(
            self._plan_one_required_distribution(
                missing_distribution=str(distribution),
                required_data=required_data,
                workspace_id=workspace_id,
                voi=voi,
            )
            for distribution in missing_distributions
        )

    def _plan_one_required_distribution(
        self,
        *,
        missing_distribution: str,
        required_data: object,
        workspace_id: str,
        voi: float | None,
    ) -> AcquisitionPlan:
        """Build one costed plan after the caller has preserved the full denominator."""

        suggested_experiment = getattr(required_data, "suggested_experiment", None)
        alternative_identification = getattr(
            required_data,
            "alternative_identification",
            None,
        )
        cost_basis = _cost_basis_for_gap(
            missing_distribution=missing_distribution,
            suggested_experiment=suggested_experiment,
            alternative_identification=alternative_identification,
        )
        authority_gain_basis = _authority_gain_basis_for_gap(
            missing_distribution=missing_distribution,
            cost_basis=cost_basis,
            suggested_experiment=suggested_experiment,
            alternative_identification=alternative_identification,
        )
        decision_value_basis = _decision_value_basis_for_gap(
            missing_distribution=missing_distribution,
            suggested_experiment=suggested_experiment,
            alternative_identification=alternative_identification,
        )
        computed_voi = round(
            float(authority_gain_basis["authority_gain"])
            * float(decision_value_basis["decision_value"]),
            6,
        )
        estimated_voi = max(0.0, float(voi)) if voi is not None else computed_voi
        money_usd = float(cost_basis["money_usd"])
        voi_per_cost = estimated_voi / money_usd if money_usd > 0 else 0.0
        selected = estimated_voi > 0 and voi_per_cost >= _VOI_PER_COST_THRESHOLD
        gap_id = f"gy-required-data-{_slug(workspace_id)}-{_slug(missing_distribution)}"
        requirement_gap = AcquisitionRequirementGap(
            requirement_gap_id=gap_id,
            requirement_family=RequirementGapFamily.DATA,
            compiled_requirement_ref=f"required-data:{_slug(missing_distribution)}",
            requirement_schema_version="policyos.gy.required_data_adapter.v1",
            gap_type=AcquisitionGapType.SCENARIO_SOURCE_FAMILY,
            claim_ref=f"claim:gy:{workspace_id}:required_data",
            scenario_requirement_refs=(missing_distribution,),
            missing_requirement_fields=(f"missing_distribution:{missing_distribution}",),
            authority_level=AuthorityLevel.RESEARCH,
            mandatory_gate_state=MandatoryGateState.NONE,
            limitation_permitted=True,
            decision_owner_ref="gy-slice0-acquisition",
            metadata={
                "source": "gy_required_data_adapter",
                "suggested_experiment": suggested_experiment,
                "alternative_identification": alternative_identification,
                "cost_basis_ref": cost_basis["basis_ref"],
            },
        )
        voi_report = {
            "run_id": f"voi-{_slug(workspace_id)}-acquisition",
            "voi_ranking_ref": f"voi://gy/{_slug(workspace_id)}/acquisition",
            "decisions": [
                {
                    "decision_id": f"voi-decision-{_slug(workspace_id)}-acquisition",
                    "recommended_action": "public_registry",
                    "expected_value": estimated_voi,
                    "expected_cost": money_usd,
                    "metadata": {
                        "requirement_gap_id": gap_id,
                        "acquisition_strategy": "public_registry",
                        "authority_gain_basis": authority_gain_basis,
                        "decision_value_basis": decision_value_basis,
                        "cost_basis": cost_basis,
                    },
                }
            ],
        }
        planner_report = plan_requirement_gap_acquisition(
            run_id=workspace_id,
            requirement_gaps=(requirement_gap,),
            voi_report=voi_report,
        )
        if not planner_report.acquisition_records:
            raise ValueError("canonical acquisition planner emitted no records")
        acquisition_record = planner_report.acquisition_records[0]
        strategy_record = next(
            (
                item
                for item in acquisition_record.strategy_records
                if item.strategy == acquisition_record.recommended_strategy.value
            ),
            None,
        )
        if strategy_record and strategy_record.voi_expected_cost is not None:
            money_usd = float(strategy_record.voi_expected_cost)
        data_need_spec_cls = import_module("polisyos.scientist.agent.protocols").DataNeedSpec
        data_need = data_need_spec_cls(
            metric=missing_distribution,
            geography=None,
            purpose="acquisition_required",
            quality_min=0.7,
        )
        costed_plan = {
            "rung": 7,
            "missing_distribution": missing_distribution,
            "suggested_experiment": suggested_experiment,
            "alternative_identification": alternative_identification,
            "estimated_cost": {
                "money_usd": money_usd,
                "calendar_days": cost_basis["calendar_days"],
                "expert_hours": cost_basis["expert_hours"],
            },
            "cost_basis": cost_basis,
            "producer": (
                acquisition_record.producer_expected
                or "polisyos.runtime.quality.acquisition_planner"
            ),
            "canonical_planner_report": planner_report.model_dump(mode="json"),
            "canonical_acquisition_record_ref": acquisition_record.acquisition_id,
            "recommended_strategy": acquisition_record.recommended_strategy.value,
            "terminal_disposition": acquisition_record.terminal_disposition.value,
            "next_action": (
                acquisition_record.next_actions[0].model_dump(mode="json")
                if acquisition_record.next_actions
                else None
            ),
        }
        terminal_state = SearchTerminalState(
            kind=(
                SearchTerminalKind.ACQUISITION_REQUIRED
                if selected
                else SearchTerminalKind.SEARCH_CEILING_REPAIR_REQUIRED
            ),
            reason=(
                acquisition_record.next_actions[0].message
                if selected and acquisition_record.next_actions
                else "RequiredDataSpec names a missing distribution with positive VOI."
            ),
            blocking_obligations=[],
            costed_plan=costed_plan,
            data_need_spec=data_need_spec_payload(data_need),
        )
        audit = VOISelectionAudit(
            audit_id=f"voi-{_slug(workspace_id)}-acquisition",
            workspace_id=workspace_id,
            selected_terminal=(
                SearchTerminalKind.ACQUISITION_REQUIRED
                if selected
                else SearchTerminalKind.SEARCH_CEILING_REPAIR_REQUIRED
            ),
            candidates=[
                {
                    "operation_proposal_ref": "slice0.acquire.costed_plan",
                    "estimated_voi": estimated_voi,
                    "estimated_cost": costed_plan["estimated_cost"],
                    "voi_per_cost": voi_per_cost,
                    "hard_budgets_allow": False,
                    "authority_gain": authority_gain_basis["authority_gain"],
                    "decision_value": decision_value_basis["decision_value"],
                }
            ],
            selected_action_ref="slice0.acquire.costed_plan" if selected else None,
            continuation_allowed=False,
            decision_rule_ref="policyos.gy.anytime_exit.v1",
            threshold=_VOI_PER_COST_THRESHOLD,
            candidate_actions=[
                {
                    "operation_proposal_ref": "slice0.acquire.costed_plan",
                    "terminal": SearchTerminalKind.ACQUISITION_REQUIRED.value,
                }
            ],
            agent_suggested_scores={},
            normalized_scores={"slice0.acquire.costed_plan": estimated_voi},
            deterministic_voi_inputs={
                "missing_distribution": missing_distribution,
                "estimated_voi": estimated_voi,
                "computed_voi": computed_voi,
                "explicit_voi_override": voi,
                "money_usd": costed_plan["estimated_cost"]["money_usd"],
                "voi_per_cost": voi_per_cost,
            },
            rejected_or_clipped_inputs=[
                {
                    "operation_proposal_ref": "slice0.acquire.costed_plan",
                    "reason": "below_voi_per_cost_threshold_or_zero_voi",
                    "estimated_voi": estimated_voi,
                    "voi_per_cost": voi_per_cost,
                }
            ]
            if not selected
            else [],
            selected_action={
                "operation_proposal_ref": "slice0.acquire.costed_plan",
                "terminal": SearchTerminalKind.ACQUISITION_REQUIRED.value,
            }
            if selected
            else {},
            reason=(
                "Pinned identification gap exceeds deterministic VOI-per-cost threshold."
                if selected
                else (
                    "Pinned identification gap did not exceed deterministic VOI-per-cost threshold."
                )
            ),
            authority_gain_basis=authority_gain_basis,
            decision_value_basis=decision_value_basis,
            cost_basis=cost_basis,
            bias_probe_result={"agent_scores_used": False, "status": "not_applicable"},
        )
        return AcquisitionPlan(
            workspace_id=workspace_id,
            data_need_spec=data_need,
            terminal_state=terminal_state,
            costed_plan=costed_plan,
            voi_audit=audit,
        )


def run_acquisition_closed_loop(
    *,
    run_id: str,
    acquisition_request: Mapping[str, Any],
    data_requirement_specs: Sequence[BaseModel | Mapping[str, Any]],
    world_snapshot: AcquisitionWorldSnapshot | Mapping[str, Any],
    capability_requirement_resolutions: Sequence[
        CapabilityRequirementResolution | Mapping[str, Any]
    ]
    | None = None,
    design_problem: DesignProblem | None = None,
    owner_gateway: AcquisitionOwnerGateway | None = None,
    verified_nl_job_scope: VerifiedNLJobScope | None = None,
    network_counter: AcquisitionNetworkCallCounter | None = None,
    useful_design_rate_before: float = 0.0,
    generated_at: datetime | None = None,
    planner_report: AcquisitionPlannerReport | None = None,
    planner_report_ref: artifacts.ArtifactRef | Mapping[str, Any] | None = None,
    requirement_basis_binding: AcquisitionRequirementBasisBinding | None = None,
    artifact_store: ArtifactStore | None = None,
    require_persisted_planner_report: bool = False,
) -> AcquisitionReceipt:
    """Execute N7 over compiled gaps and return a content-bound re-entry receipt.

    The default path is record/replay-only: callers must explicitly provide a
    gateway for owner artifacts, so routine checks never discover or fetch from
    network owners by accident. Grounding rederivation additionally requires the
    real ``DesignProblem`` authority supplied by the calling cycle; its absence
    fails closed instead of constructing a dict-shaped authority surrogate.
    """

    request = dict(acquisition_request)
    candidate_selected_snapshot_read = request.get(_N7_CANDIDATE_SELECTED_SNAPSHOT_READ_KEY)
    candidate_selected_requirement_ref = request.get(_N7_CANDIDATE_SELECTED_REQUIREMENT_REF_KEY)
    if _N7_CANDIDATE_SELECTED_SNAPSHOT_READ_KEY in request and (
        candidate_selected_snapshot_read is not True
    ):
        raise AcquisitionPlannerBindingError("n7_candidate_selected_snapshot_request_unbound")
    if (
        _N7_CANDIDATE_SELECTED_REQUIREMENT_REF_KEY in request
        and candidate_selected_snapshot_read is not True
    ):
        raise AcquisitionPlannerBindingError("n7_candidate_selected_snapshot_request_unbound")
    candidate_only_retained_read = candidate_selected_snapshot_read is True
    gateway = owner_gateway or RecordedAcquisitionOwnerGateway(artifacts_by_requirement={})
    if candidate_only_retained_read:
        if (
            request.get("n7_source_join_rule") is not None
            or "requirement_gap" in request
            or "n7_derivation_bundle_ref" in request
            or "n7_derivation_bundle" in request
            or planner_report is None
            or planner_report_ref is None
            or requirement_basis_binding is None
            or artifact_store is None
        ):
            raise AcquisitionPlannerBindingError("n7_candidate_selected_snapshot_request_unbound")
        if not isinstance(candidate_selected_requirement_ref, str):
            raise AcquisitionPlannerBindingError(
                "candidate_acquisition_intent_requirement_not_unique"
            )
        _require_candidate_selected_snapshot_gateway(
            owner_gateway=gateway,
            design_problem=design_problem,
            verified_nl_job_scope=verified_nl_job_scope,
            selected_requirement_ref=candidate_selected_requirement_ref,
            artifact_store=artifact_store,
        )
    elif candidate_selected_requirement_ref is not None:
        raise AcquisitionPlannerBindingError("n7_candidate_selected_snapshot_request_unbound")
    if request.get("n7_source_join_rule") == _N7_CANDIDATE_N5_L1_OBLIGATIONS_RULE:
        # This legacy loop dispatches every report row against compiler specs.
        # The accompanying COV row is an independent, still-unsatisfied
        # obligation without such a spec; only the candidate route owner may
        # select the validated L1 row for its own scoped dispatch.
        raise AcquisitionPlannerBindingError("n7_mixed_obligation_dispatch_not_established")
    cycle_index = _cycle_index_from_request(request)
    world = (
        world_snapshot
        if isinstance(world_snapshot, AcquisitionWorldSnapshot)
        else AcquisitionWorldSnapshot.model_validate(world_snapshot)
    )
    spec_rows = tuple(data_requirement_specs)
    specs = tuple(_spec_payload(spec) for spec in spec_rows)
    resolution_rows = (
        None
        if capability_requirement_resolutions is None
        else tuple(
            resolution
            if isinstance(resolution, CapabilityRequirementResolution)
            else CapabilityRequirementResolution.model_validate(resolution)
            for resolution in capability_requirement_resolutions
        )
    )
    planning_generated_at = (
        planner_report.generated_at
        if planner_report is not None and generated_at is None
        else _utc(generated_at)
    )
    planning_context_hash = n7_planner_input_content_hash(
        run_id=run_id,
        acquisition_request=request,
        compiled_requirement_specs=spec_rows,
        world_snapshot=world,
        capability_requirement_resolutions=resolution_rows,
        requirement_basis_binding=requirement_basis_binding,
        design_problem=design_problem,
        generated_at=planning_generated_at,
    )
    complete_gaps = requirement_gaps_from_compiled_specs(
        data_requirement_specs=spec_rows,
        capability_requirement_resolutions=resolution_rows,
    )
    if candidate_only_retained_read:
        gaps = _candidate_selected_snapshot_requirement_gaps(
            data_requirement_specs=spec_rows,
            complete_gap_projection=complete_gaps,
            selected_requirement_ref=candidate_selected_requirement_ref,
        )
    else:
        gaps = complete_gaps
    normalized_planner_ref = (
        planner_report_ref
        if isinstance(planner_report_ref, artifacts.ArtifactRef)
        else artifacts.ArtifactRef.model_validate(planner_report_ref)
        if planner_report_ref is not None
        else None
    )
    planner_report_supplied = planner_report is not None
    if planner_report is None:
        if request.get("n7_source_join_rule") is not None:
            raise AcquisitionPlannerBindingError("n7_candidate_source_not_established")
        planner_report = plan_requirement_gap_acquisition(
            run_id=run_id,
            requirement_gaps=gaps,
            generated_at=planning_generated_at,
            planning_context_hash=(planning_context_hash if artifact_store is not None else None),
            requirement_basis_binding=requirement_basis_binding,
        )
        _n7_require_current_report_input_provenance(planner_report)
        if artifact_store is not None:
            try:
                normalized_planner_ref = persist_and_verify_acquisition_planner_report(
                    artifact_store,
                    planner_report,
                )
            except (OSError, RuntimeError, TypeError, ValueError) as exc:
                raise AcquisitionPlannerBindingError(
                    f"acquisition_planner_report_persistence_refused:{exc}"
                ) from exc
    else:
        _n7_require_current_report_input_provenance(planner_report)
        if planner_report.schema_version == _N7_CONFIGURED_REPORT_SCHEMA:
            # The standalone loop has no selected configured-source/cycle
            # owner. V2 is consumed only by the separately verified route.
            raise AcquisitionPlannerBindingError("n7_configured_candidate_dispatch_not_established")
        if (
            planner_report.run_id != run_id
            or planner_report.requirement_basis_binding != requirement_basis_binding
            or not acquisition_planner_report_matches_context(
                planner_report,
                planning_context_hash=planning_context_hash,
            )
        ):
            raise AcquisitionPlannerBindingError("acquisition_planner_report_binding_mismatch")
        if candidate_only_retained_read:
            expected_candidate_report = plan_requirement_gap_acquisition(
                run_id=run_id,
                requirement_gaps=gaps,
                generated_at=planning_generated_at,
                planning_context_hash=planning_context_hash,
                requirement_basis_binding=requirement_basis_binding,
            )
            if planner_report != expected_candidate_report:
                raise AcquisitionPlannerBindingError("n7_candidate_selected_snapshot_plan_mismatch")
        # Refuse a blocked or inconsistent supplied plan before looking for a
        # dispatch gateway. Denial does not rely on this report as authority.
        if (
            planner_report.status == "blocked"
            or planner_report.basis_limitation_code in _N7_BLOCKING_BASIS_LIMITATION_CODES
            or _n7_report_basis_issue(planner_report) is not None
        ):
            raise AcquisitionPlannerBindingError("n7_basis_refusal_must_not_dispatch_owner")
        expected_records = tuple(
            (gap.requirement_gap_id, gap.compiled_requirement_ref) for gap in gaps
        )
        actual_records = tuple(
            (record.requirement_gap_ref, record.compiled_requirement_ref)
            for record in planner_report.acquisition_records
        )
        compiled_payloads = {_requirement_id(spec): spec for spec in specs}
        source_semantic_row = any(
            row.requirement_schema_version
            in {
                "policyos.runtime.l1_variable_availability_gap.v1",
                "policyos.runtime.grounding_coverage_gap.v1",
            }
            and compiled_payloads.get(str(row.compiled_requirement_ref), {}).get("schema_version")
            == "policyos.data_requirement_spec.v1"
            for row in planner_report.acquisition_records
        )
        source_rule = request.get("n7_source_join_rule")
        if source_rule is not None and source_rule not in _N7_SOURCE_JOIN_RULES:
            raise AcquisitionPlannerBindingError("n7_candidate_source_not_established")
        if candidate_only_retained_read:
            if (
                source_rule is not None
                or actual_records != expected_records
                or len(planner_report.acquisition_records) != 1
            ):
                raise AcquisitionPlannerBindingError("n7_candidate_selected_snapshot_plan_mismatch")
        elif source_rule is not None or actual_records != expected_records or source_semantic_row:
            # A source-semantic candidate action is not a compiled-only gap.
            # It may use a Recorded gateway only after reading the actual
            # candidate port output and cycle checkpoint from this CAS.
            if type(owner_gateway) is not RecordedAcquisitionOwnerGateway:
                raise AcquisitionPlannerBindingError("n7_candidate_recorded_gateway_required")
            if artifact_store is None or design_problem is None:
                raise AcquisitionPlannerBindingError("n7_candidate_source_context_missing")
            try:
                source_ref = artifacts.ArtifactRef.model_validate(
                    request.get("n7_candidate_source_ref")
                )
                _n7_validate_candidate_checkpoint(
                    store=artifact_store,
                    checkpoint_ref=source_ref,
                    request=request,
                    run_id=run_id,
                    problem=design_problem,
                    specs=spec_rows,
                    capability_resolutions=resolution_rows,
                    report=planner_report,
                )
            except Exception as exc:
                raise AcquisitionPlannerBindingError("n7_candidate_source_not_established") from exc
    if request.get("n7_source_join_rule") is None and "requirement_gap" in request:
        try:
            source_gap = AcquisitionRequirementGap.model_validate(request["requirement_gap"])
        except (TypeError, ValueError) as exc:
            raise AcquisitionPlannerBindingError("n7_candidate_source_not_established") from exc
        if source_gap.requirement_schema_version in {
            "policyos.runtime.l1_variable_availability_gap.v1",
            "policyos.runtime.grounding_coverage_gap.v1",
        }:
            # An automatic compiled-only plan has no selected-source route,
            # even if one of its compiler IDs coincides with the source ID.
            if not planner_report_supplied:
                raise AcquisitionPlannerBindingError("n7_candidate_source_not_established")
            typed_specs: list[object] = []
            for spec in spec_rows:
                payload = _spec_payload(spec)
                try:
                    typed_specs.append(DataRequirementSpec.model_validate(payload))
                except (TypeError, ValueError):
                    typed_specs.append(payload)
            routed_gaps, routing_error = _n7_unmarked_current_compiler_gaps(
                source_gap=source_gap,
                specs=typed_specs,
                capability_resolutions=resolution_rows,
            )
            expected_route = tuple(
                (
                    gap.requirement_gap_id,
                    gap.compiled_requirement_ref,
                    gap.scenario_requirement_refs,
                )
                for gap in routed_gaps
            )
            actual_route = tuple(
                (
                    row.requirement_gap_ref,
                    row.compiled_requirement_ref,
                    row.scenario_requirement_refs,
                )
                for row in planner_report.acquisition_records
            )
            if routing_error is not None or actual_route != expected_route:
                raise AcquisitionPlannerBindingError("n7_candidate_source_not_established")
    if require_persisted_planner_report and normalized_planner_ref is None:
        raise AcquisitionPlannerBindingError("acquisition_planner_report_ref_missing")
    if planner_report.planning_context_hash is not None and normalized_planner_ref is None:
        raise AcquisitionPlannerBindingError("acquisition_planner_report_ref_missing")
    if normalized_planner_ref is not None:
        if artifact_store is None:
            raise AcquisitionPlannerBindingError("acquisition_planner_report_store_missing")
        persisted_issues = _validate_persisted_planner_report(
            store=artifact_store,
            ref=normalized_planner_ref,
            report=planner_report,
        )
        if persisted_issues:
            raise AcquisitionPlannerBindingError(json.dumps(persisted_issues, sort_keys=True))
    if requirement_basis_binding is not None:
        if artifact_store is None:
            raise AcquisitionPlannerBindingError("n7_compiler_report_store_missing")
        basis_issues = _validate_persisted_data_requirement_compilation_report(
            store=artifact_store,
            binding=requirement_basis_binding,
        )
        if basis_issues:
            raise AcquisitionPlannerBindingError(json.dumps(basis_issues, sort_keys=True))
        if candidate_only_retained_read:
            from polisyos.core.artifacts import load_core_json_artifact

            try:
                persisted_compiler_report = DataRequirementCompilationReport.model_validate(
                    load_core_json_artifact(
                        artifact_store,
                        requirement_basis_binding.compiler_report_ref,
                    )
                )
                typed_specs = tuple(
                    DataRequirementSpec.model_validate(_spec_payload(spec)) for spec in spec_rows
                )
            except (OSError, RuntimeError, TypeError, ValueError) as exc:
                raise AcquisitionPlannerBindingError(
                    "n7_compiler_report_candidate_projection_refused"
                ) from exc
            if (
                persisted_compiler_report.scenario_id != design_problem.design_problem_id
                or persisted_compiler_report.specs != typed_specs
                or persisted_compiler_report.capability_requirement_resolutions != resolution_rows
            ):
                raise AcquisitionPlannerBindingError(
                    "n7_compiler_report_candidate_projection_mismatch"
                )
    if (
        planner_report.status == "blocked"
        or planner_report.basis_limitation_code in _N7_BLOCKING_BASIS_LIMITATION_CODES
        or _n7_report_basis_issue(planner_report) is not None
    ):
        raise AcquisitionPlannerBindingError("n7_basis_refusal_must_not_dispatch_owner")
    counter = network_counter or getattr(gateway, "network_counter", None)
    if not isinstance(counter, AcquisitionNetworkCallCounter):
        counter = AcquisitionNetworkCallCounter()
    spec_by_ref = {_requirement_id(spec): spec for spec in specs}
    candidate_network_calls_before = counter.network_calls
    if candidate_only_retained_read:
        candidate_record = planner_report.acquisition_records[0]
        candidate_spec = spec_by_ref.get(str(candidate_selected_requirement_ref), {})
        if (
            candidate_record.terminal_disposition is not AcquisitionDisposition.ACQUIRE
            or _owner_component_for_record(candidate_record, candidate_spec) != "fabric.retrieval"
        ):
            raise AcquisitionPlannerBindingError(
                "n7_candidate_selected_snapshot_gateway_not_established"
            )
    owner_artifacts: list[AcquisitionOwnerArtifact] = []
    journal_entries: list[AcquisitionJournalEntry] = []
    fail_closed: list[str] = []
    for sequence, record in enumerate(planner_report.acquisition_records, start=1):
        requirement_ref = str(
            record.compiled_requirement_ref or record.requirement_gap_ref or record.gap_id
        )
        spec = spec_by_ref.get(requirement_ref, {})
        if record.terminal_disposition is not AcquisitionDisposition.ACQUIRE:
            reason = f"owner_not_runnable:{requirement_ref}:{record.terminal_disposition.value}"
            fail_closed.append(reason)
            journal_entries.append(
                _failed_closed_journal_entry(
                    sequence=sequence,
                    record=record,
                    requirement_ref=requirement_ref,
                    reason=reason,
                )
            )
            continue
        owner_spec = dict(spec)
        owner_spec["runtime_grounding_context"] = {
            "design_problem": design_problem.model_dump(mode="json") if design_problem else None,
            "world_snapshot": world.model_dump(mode="json"),
        }
        if _owner_component_for_record(record, spec) == "fabric.retrieval":
            owner_spec["capability_requirement_resolutions"] = [
                resolution.model_dump(mode="json") for resolution in (resolution_rows or ())
            ]
            owner_spec["catalog_request_context"] = _n7_catalog_request_context(request)
        artifact = gateway.acquire(record=record, compiled_requirement_spec=owner_spec)
        if artifact is None:
            reason = f"owner_artifact_missing:{requirement_ref}"
            fail_closed.append(reason)
            journal_entries.append(
                _failed_closed_journal_entry(
                    sequence=sequence,
                    record=record,
                    requirement_ref=requirement_ref,
                    reason=reason,
                )
            )
            continue
        artifact = _admit_source_artifact(
            artifact=artifact,
            record=record,
            spec=owner_spec,
            source_owner=(
                gateway._skg_calibration_source
                if type(gateway) in {RealAcquisitionOwnerGateway, RecordedAcquisitionOwnerGateway}
                else None
            ),
        )
        owner_artifacts.append(artifact)
        journal_entries.append(
            AcquisitionJournalEntry(
                sequence=sequence,
                owner_component=artifact.owner_component,
                requirement_ref=requirement_ref,
                action=record.next_actions[0].action if record.next_actions else "acquire_evidence",
                status="journaled",
                journal_ref=artifact.journal_ref,
                artifact_ref=artifact.artifact_ref,
                artifact_content_hash=artifact.content_hash,
                message="owner artifact journaled before receipt validation",
            )
        )

    if candidate_only_retained_read and counter.network_calls != candidate_network_calls_before:
        raise AcquisitionPlannerBindingError(
            "n7_candidate_selected_snapshot_provider_call_not_established"
        )

    projection = _project_owner_artifacts_into_world(
        world=world,
        specs=specs,
        owner_artifacts=owner_artifacts,
        design_problem=design_problem,
    )
    fail_closed.extend(projection.fail_closed_reasons)
    real_grounding_results = projection.real_grounding_result_count
    no_result_costed_gap = real_grounding_results == 0 and bool(owner_artifacts)
    status: Literal["completed", "completed_no_results", "blocked"]
    if planner_report.status == "blocked":
        status = "blocked"
    elif real_grounding_results:
        status = "completed"
    elif fail_closed and (
        not owner_artifacts
        or any(reason.startswith("owner_artifact_missing:") for reason in fail_closed)
    ):
        status = "blocked"
    else:
        status = "completed_no_results"
    useful_after = (
        max(
            useful_design_rate_before,
            min(1.0, real_grounding_results / max(1, len(specs))),
        )
        if real_grounding_results
        else useful_design_rate_before
    )
    receipt = AcquisitionReceipt(
        receipt_id=f"acquisition-receipt:{_slug(run_id)}:{cycle_index}",
        run_id=run_id,
        generated_at=planning_generated_at,
        status=status,
        source_cycle_index=cycle_index,
        reentry_cycle_index=cycle_index,
        acquisition_request=request,
        compiled_requirement_specs=specs,
        capability_requirement_resolutions=resolution_rows,
        compiled_spec_count=len(specs),
        planner_report=planner_report,
        planner_report_ref=normalized_planner_ref,
        requirement_basis_binding=requirement_basis_binding,
        acquisition_family_scores=_acquisition_family_scores(projection.affected_region),
        owner_artifacts=tuple(owner_artifacts),
        journal_entries=tuple(journal_entries),
        grown_world_before_ref=world.world_ref,
        grown_world_after_ref=projection.world_after_ref,
        grown_world_added_slots=projection.added_slots,
        grown_world_delta_hash=projection.delta_hash,
        world_write_outcomes=projection.world_write_outcomes,
        affected_region=projection.affected_region,
        grounding_rederivations=projection.grounding_rederivations,
        useful_design_rate_before=useful_design_rate_before,
        useful_design_rate_after=useful_after,
        real_grounding_result_count=real_grounding_results,
        no_result_costed_gap=no_result_costed_gap or status == "completed_no_results",
        cost_summary_usd=round(sum(artifact.cost_usd for artifact in owner_artifacts), 6),
        fail_closed_reasons=tuple(fail_closed),
        fallback_strangle_receipt=acquisition_strangle_receipt(),
        compute_economics={
            "e1_reentry_scope": "affected_region_only",
            "full_world_rebuild": False,
            "cached_world_ref_reused": world.world_ref,
            "e6_journal_first": True,
            "journal_entry_count": len(journal_entries),
            "e7_pre_live_gauntlet": "recorded_owner_responses_replayed_before_live_calls",
            "routine_check_network_calls": counter.network_calls,
            "e8_live_attempt_variable_count": 1,
            "bundle_complementarity": (
                "single_step_greedy_is_heuristic; adaptive_submodularity_unverified"
            ),
        },
        authority_boundary={
            "authoritative_for": (
                "compiled_gap_denominator",
                "owner_artifact_content_hashes",
                "cost_quality_rights_binding_receipt",
                "same_cycle_reentry",
                "affected_region_revalidation",
            ),
            "may_not_use_for": (
                "forced_useful_design_rate",
                "domain_evidence_without_ingested_artifact",
                "family_hook_scoring_for_HV_HKG_ADV_AUD_SAFE",
            ),
        },
        network_call_count=counter.network_calls,
    )
    _seal_emission(receipt, _VERIFIED_RECEIPT_EMISSIONS)
    return receipt


def acquisition_receipt_has_verified_emission(receipt: AcquisitionReceipt) -> bool:
    """Require complete bytes from current owner execution, not a self-issued hash.

    This checks our recomputed emission, not an external institutional signature.
    Deserialized receipts must be replayed through ``run_acquisition_closed_loop``
    with the deployment's owner context and current request/world before use.
    """
    return _emission_is_sealed(receipt, _VERIFIED_RECEIPT_EMISSIONS)


def validate_acquisition_receipt(
    receipt: AcquisitionReceipt | Mapping[str, Any],
    *,
    artifact_store: ArtifactStore | None = None,
    require_persisted_planner_report: bool = False,
) -> tuple[dict[str, Any], ...]:
    """Recompute N7 receipt invariants from owner artifact content and CAS readback."""

    try:
        normalized = (
            receipt
            if isinstance(receipt, AcquisitionReceipt)
            else AcquisitionReceipt.model_validate(receipt)
        )
    except ValueError as exc:
        return ({"code": "acquisition_receipt_invalid", "error": str(exc)},)
    issues: list[dict[str, Any]] = []
    basis_issue = _n7_report_basis_issue(normalized.planner_report)
    if basis_issue is not None:
        issues.append({"code": "acquisition_planner_basis_inconsistent", "reason": basis_issue})
    if normalized.planner_report.status == "blocked" and normalized.status != "blocked":
        issues.append({"code": "acquisition_receipt_blocked_report_status_mismatch"})
    if not acquisition_receipt_has_verified_emission(normalized):
        issues.append({"code": "acquisition_receipt_current_context_replay_unavailable"})
    if normalized.planner_report.run_id != normalized.run_id:
        issues.append({"code": "acquisition_planner_report_run_id_mismatch"})
    if normalized.requirement_basis_binding != normalized.planner_report.requirement_basis_binding:
        issues.append({"code": "acquisition_receipt_requirement_basis_binding_mismatch"})
    basis_binding = normalized.requirement_basis_binding
    if basis_binding is not None:
        if artifact_store is None:
            if require_persisted_planner_report:
                issues.append({"code": "n7_compiler_report_store_missing"})
        else:
            issues.extend(
                _validate_persisted_data_requirement_compilation_report(
                    store=artifact_store,
                    binding=basis_binding,
                )
            )
        if (
            basis_binding.resolution.state == "not_established"
            and not normalized.compiled_requirement_specs
            and not normalized.capability_requirement_resolutions
        ):
            issues.append({"code": "n7_unestablished_basis_cannot_be_completed_empty"})
    if require_persisted_planner_report and normalized.planner_report_ref is None:
        issues.append({"code": "acquisition_planner_report_ref_missing"})
    if normalized.planner_report_ref is not None:
        if artifact_store is None:
            if require_persisted_planner_report:
                issues.append({"code": "acquisition_planner_report_store_missing"})
        else:
            issues.extend(
                _validate_persisted_planner_report(
                    store=artifact_store,
                    ref=normalized.planner_report_ref,
                    report=normalized.planner_report,
                )
            )
    elif normalized.planner_report.planning_context_hash is not None:
        issues.append({"code": "acquisition_planner_report_ref_missing"})
    # A joined candidate receipt must retain its source artifact. A fresh
    # read rechecks both stage and cycle bytes; current execution still needs
    # the separate receipt-emission seal and generation-cycle checks.
    raw_source_gap = normalized.acquisition_request.get("requirement_gap")
    try:
        source_gap = (
            AcquisitionRequirementGap.model_validate(raw_source_gap)
            if raw_source_gap is not None
            else None
        )
    except (TypeError, ValueError):
        source_gap = None
        if "n7_candidate_source_ref" in normalized.acquisition_request:
            issues.append({"code": "n7_candidate_receipt_source_gap_invalid"})
    source_rule = normalized.acquisition_request.get("n7_source_join_rule")
    if source_rule is not None and source_rule not in _N7_SOURCE_JOIN_RULES:
        issues.append({"code": "n7_candidate_receipt_source_rule_unsupported"})
    joined = source_rule in _N7_SOURCE_JOIN_RULES or (
        source_gap is not None
        and any(
            row.requirement_gap_ref == source_gap.requirement_gap_id
            and row.compiled_requirement_ref != source_gap.compiled_requirement_ref
            for row in normalized.planner_report.acquisition_records
        )
    )
    if source_gap is None and any(
        row.requirement_schema_version
        in {
            "policyos.runtime.l1_variable_availability_gap.v1",
            "policyos.runtime.grounding_coverage_gap.v1",
        }
        and row.compiled_requirement_ref
        in {spec.get("requirement_id") for spec in normalized.compiled_requirement_specs}
        for row in normalized.planner_report.acquisition_records
    ):
        issues.append({"code": "n7_candidate_receipt_source_gap_missing"})
    verified_mixed_obligation_count = 0
    if joined:
        raw_ref = normalized.acquisition_request.get("n7_candidate_source_ref")
        if raw_ref is None or artifact_store is None:
            issues.append({"code": "n7_candidate_receipt_source_missing"})
        else:
            try:
                from polisyos.runtime.quality.design_problem import DesignProblem

                ref = artifacts.ArtifactRef.model_validate(raw_ref)
                checkpoint = _n7_load_candidate_source(
                    artifact_store, ref, source_type=_N7CandidateCycleCheckpoint
                )
                if type(checkpoint) is not _N7CandidateCycleCheckpoint:
                    raise ValueError("n7_candidate_checkpoint_untyped")
                source = _n7_load_candidate_source(
                    artifact_store, checkpoint.source_ref, source_type=_N7CandidatePortSource
                )
                if type(source) is not _N7CandidatePortSource:
                    raise ValueError("n7_candidate_port_source_untyped")
                _n7_validate_candidate_checkpoint(
                    store=artifact_store,
                    checkpoint_ref=ref,
                    request=normalized.acquisition_request,
                    run_id=normalized.run_id,
                    problem=DesignProblem.model_validate(source.design_problem),
                    specs=normalized.compiled_requirement_specs,
                    capability_resolutions=normalized.capability_requirement_resolutions,
                    report=normalized.planner_report,
                    require_current=False,
                )
                if source_rule == _N7_CANDIDATE_N5_L1_OBLIGATIONS_RULE:
                    # The checkpoint verifier has independently matched this
                    # entire ordered list to the selected cycle's observations.
                    verified_mixed_obligation_count = len(
                        normalized.acquisition_request["accompanying_requirement_gaps"]
                    )
            except Exception as exc:
                issues.append(
                    {
                        "code": "n7_candidate_receipt_source_not_established",
                        "error": type(exc).__name__,
                    }
                )
    if normalized.compiled_spec_count != len(normalized.compiled_requirement_specs):
        issues.append({"code": "acquisition_compiled_first_gap_only"})
    if len(normalized.planner_report.acquisition_records) != (
        len(normalized.compiled_requirement_specs) + verified_mixed_obligation_count
    ):
        issues.append({"code": "acquisition_compiled_first_gap_only"})
    for artifact in normalized.owner_artifacts:
        expected_hash = _stable_content_hash(artifact.payload)
        if artifact.content_hash != expected_hash:
            issues.append(
                {
                    "code": "acquisition_receipt_not_content_bound",
                    "artifact_ref": artifact.artifact_ref,
                    "expected": expected_hash,
                    "actual": artifact.content_hash,
                }
            )
        artifact_issues = _owner_artifact_validation_issues(artifact)
        if artifact_issues:
            issues.append(
                {
                    "code": "acquisition_artifact_not_captured_from_owner",
                    "artifact_ref": artifact.artifact_ref,
                    "issues": artifact_issues,
                }
            )
            if "provenance_not_recomputable_from_real_owner_response" in artifact_issues:
                issues.append(
                    {
                        "code": "acquisition_provenance_not_recomputable_from_real_owner",
                        "artifact_ref": artifact.artifact_ref,
                        "issues": artifact_issues,
                    }
                )
    recomputed_grounding_results = sum(
        1 for row in normalized.grounding_rederivations if row.status in _GROUNDED_STATUSES
    )
    if recomputed_grounding_results != normalized.real_grounding_result_count:
        issues.append(
            {
                "code": "useful_design_rate_forced_without_grounding",
                "expected_grounding_results": recomputed_grounding_results,
                "actual_grounding_results": normalized.real_grounding_result_count,
            }
        )
    if recomputed_grounding_results == 0 and (
        normalized.useful_design_rate_after != normalized.useful_design_rate_before
    ):
        issues.append({"code": "useful_design_rate_forced_without_grounding"})
    if recomputed_grounding_results > 0 and (
        normalized.useful_design_rate_after <= normalized.useful_design_rate_before
    ):
        issues.append({"code": "useful_design_rate_did_not_move_after_grounding"})
    if normalized.source_cycle_index != normalized.reentry_cycle_index:
        issues.append({"code": "acquisition_did_not_reenter_same_cycle"})
    if recomputed_grounding_results > 0 and (
        normalized.grown_world_before_ref == normalized.grown_world_after_ref
        or not normalized.grown_world_added_slots
        or not any(row.status == "written" for row in normalized.world_write_outcomes)
    ):
        issues.append({"code": "world_did_not_grow_after_ingest"})
    expected_designs = _expected_affected_designs(normalized.affected_region)
    if not set(expected_designs).issubset(set(normalized.affected_region.design_ids)):
        issues.append(
            {
                "code": "affected_region_under_approximated",
                "expected": expected_designs,
                "actual": normalized.affected_region.design_ids,
            }
        )
    if not set(normalized.affected_region.design_ids).issubset(
        set(normalized.affected_region.rederived_design_ids)
    ):
        issues.append({"code": "affected_region_not_revalidated"})
    family_rows = {score.family.value: score for score in normalized.acquisition_family_scores}
    if tuple(family_rows) != ACQUISITION_FAMILY_DENOMINATOR:
        issues.append(
            {
                "code": "acquisition_family_denominator_mismatch",
                "expected": ACQUISITION_FAMILY_DENOMINATOR,
                "actual": tuple(family_rows),
            }
        )
    for family in _HOOK_ONLY_ACQUISITION_FAMILIES:
        row = family_rows.get(family)
        if row is None or row.scored or row.status != "hook_unscored":
            issues.append({"code": "acquisition_hook_family_falsely_scored", "family": family})
    if normalized.fallback_strangle_receipt.status != "strangled":
        issues.append({"code": "lossy_fallback_survives"})
    if normalized.status == "blocked" and normalized.fail_closed_reasons:
        issues.append(
            {
                "code": "owner_validation_failed_closed",
                "reasons": normalized.fail_closed_reasons,
            }
        )
    if normalized.content_hash != _receipt_content_hash(normalized):
        issues.append({"code": "acquisition_receipt_content_hash_drift"})
    return tuple(issues)


def rank_acquisition_candidates_by_family(
    candidates: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, Any], ...]:
    """Rank N7 acquisition candidates with ID width shrinkage over request locality."""

    ranked: list[dict[str, Any]] = []
    for candidate in candidates:
        family = AcquisitionFamily(
            str(candidate.get("family") or candidate.get("acquisition_family"))
        )
        widths = {
            str(key): max(0.0, float(value))
            for key, value in (candidate.get("frontier_width_shrinkage_by_design") or {}).items()
        }
        if family is AcquisitionFamily.ID:
            score = round(sum(widths.values()) + 0.01 * len(widths), 6)
            basis = "near_frontier_width_sum_plus_design_count"
        elif family.value in _SCORED_ACQUISITION_FAMILIES:
            score = round(max(0.0, float(candidate.get("score") or 0.0)), 6)
            basis = "declared_family_score"
        else:
            score = 0.0
            basis = "hook_unscored"
        row = dict(candidate)
        row.update(
            {
                "family": family.value,
                "score": score,
                "affected_design_count": len(widths),
                "frontier_width_shrinkage": round(sum(widths.values()), 6),
                "score_basis": basis,
            }
        )
        ranked.append(row)
    return tuple(
        sorted(
            ranked,
            key=lambda row: (
                -float(row["score"]),
                -int(row["affected_design_count"]),
                str(row.get("candidate_id") or ""),
            ),
        )
    )


def acquisition_request_from_world_acquirable(
    completion: Mapping[str, Any],
) -> dict[str, Any]:
    """Compile a CG3 WorldAcquirable completion into an N7 request."""

    blocker_kind = _required_text(completion.get("blocker_kind"))
    if blocker_kind not in {
        "world_slot",
        "measurement",
        "legal_admissibility",
        "mechanism",
        "l2_alignment",
    }:
        raise ValueError("grounding_blocker_not_acquirable")
    target_slot = _required_text(
        completion.get("world_slot")
        or completion.get("target_world_slot")
        or completion.get("measurement")
    )
    return {
        "request_kind": "grounding_acquisition",
        "source_owner": "CG3.WorldAcquirable",
        "completion_id": _required_text(completion.get("completion_id")),
        "blocker_kind": blocker_kind,
        "target_world_slot": target_slot,
        "claim_ref": _required_text(completion.get("claim_ref")),
        "needed_evidence": list(_text_tuple(completion.get("needed_evidence"))),
        "acquisition_family": AcquisitionFamily.CERT.value,
        "compiles_to_n7": True,
        "owner_validation": "required",
    }


def acquisition_strangle_receipt(
    repo_root: Path | None = None,
) -> AcquisitionStrangleReceipt:
    """Recompute the P28 strangle receipt over executable code paths."""

    root = (repo_root or Path(__file__).resolve().parents[4]).resolve()
    scan_roots = (root / "src", root / "tests", root / "tools/quality/validation")
    patterns = (
        "unknown" + "_missing_distribution",
        "missing_distributions" + "[0]",
        "first" + "-gap",
    )
    survivors: list[str] = []
    for scan_root in scan_roots:
        if not scan_root.exists():
            continue
        for path in scan_root.rglob("*.py"):
            try:
                text = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            for pattern in patterns:
                if pattern in text:
                    survivors.append(f"{path.relative_to(root)}:{pattern}")
    return AcquisitionStrangleReceipt(
        status="strangled" if not survivors else "drift",
        surviving_callers=tuple(sorted(survivors)),
    )


@dataclass(frozen=True)
class _WorldProjectionResult:
    added_slots: tuple[str, ...]
    world_after_ref: str
    delta_hash: str
    world_write_outcomes: tuple[AcquisitionWorldWriteOutcome, ...]
    affected_region: AcquisitionAffectedRegion
    grounding_rederivations: tuple[AcquisitionGroundingRederivation, ...]
    real_grounding_result_count: int
    fail_closed_reasons: tuple[str, ...]


def _project_owner_artifacts_into_world(
    *,
    world: AcquisitionWorldSnapshot,
    specs: Sequence[Mapping[str, Any]],
    owner_artifacts: Sequence[AcquisitionOwnerArtifact],
    design_problem: DesignProblem | None,
) -> _WorldProjectionResult:
    registry = _substrate_registry_from_world(world)
    registry_before = registry
    required_by_ref = _required_families_by_requirement_ref(specs)
    outcomes: list[AcquisitionWorldWriteOutcome] = []
    fail_closed: list[str] = []
    written_slots: list[str] = []
    written_artifacts: list[AcquisitionOwnerArtifact] = []
    for artifact in owner_artifacts:
        artifact_issues = _owner_artifact_validation_issues(artifact)
        if artifact_issues:
            for issue in artifact_issues:
                fail_closed.append(f"world_write_rejected:{artifact.requirement_ref}:{issue}")
            outcomes.append(
                AcquisitionWorldWriteOutcome(
                    requirement_ref=artifact.requirement_ref,
                    artifact_ref=artifact.artifact_ref,
                    owner_component=artifact.owner_component,
                    status="rejected",
                    reason=";".join(artifact_issues),
                    substrate_version_before=(
                        registry_before.substrate_version_id if registry_before else None
                    ),
                    registry_content_hash_before=(
                        registry_before.content_hash if registry_before else None
                    ),
                )
            )
            continue
        registrations = _registrations_from_owner_artifact(artifact)
        if not registrations:
            outcomes.append(
                AcquisitionWorldWriteOutcome(
                    requirement_ref=artifact.requirement_ref,
                    artifact_ref=artifact.artifact_ref,
                    owner_component=artifact.owner_component,
                    status="no_result",
                    reason="owner_response_no_substrate_registrations",
                    substrate_version_before=(
                        registry_before.substrate_version_id if registry_before else None
                    ),
                    registry_content_hash_before=(
                        registry_before.content_hash if registry_before else None
                    ),
                )
            )
            continue
        if registry is None:
            fail_closed.append(
                f"world_write_rejected:{artifact.requirement_ref}:world_registry_missing"
            )
            outcomes.append(
                AcquisitionWorldWriteOutcome(
                    requirement_ref=artifact.requirement_ref,
                    artifact_ref=artifact.artifact_ref,
                    owner_component=artifact.owner_component,
                    status="rejected",
                    reason="world_registry_missing",
                )
            )
            continue
        allowed_families = required_by_ref.get(artifact.requirement_ref, ())
        for registration in registrations:
            before = registry
            if allowed_families and registration.family_id not in allowed_families:
                reason = f"family_not_required:{registration.family_id}"
                fail_closed.append(f"world_write_rejected:{artifact.requirement_ref}:{reason}")
                outcomes.append(
                    AcquisitionWorldWriteOutcome(
                        requirement_ref=artifact.requirement_ref,
                        artifact_ref=artifact.artifact_ref,
                        owner_component=artifact.owner_component,
                        source_id=registration.source_id,
                        family_id=registration.family_id,
                        status="rejected",
                        reason=reason,
                        substrate_version_before=before.substrate_version_id,
                        registry_content_hash_before=before.content_hash,
                    )
                )
                continue
            try:
                registry = register_substrate_entry(
                    registry,
                    registration,
                    producer_ref="polisyos.runtime.quality.acquisition_planner.N7",
                )
            except (SubstrateRegistryError, ValueError) as exc:
                reason = str(getattr(exc, "code", None) or exc)
                fail_closed.append(f"world_write_rejected:{artifact.requirement_ref}:{reason}")
                outcomes.append(
                    AcquisitionWorldWriteOutcome(
                        requirement_ref=artifact.requirement_ref,
                        artifact_ref=artifact.artifact_ref,
                        owner_component=artifact.owner_component,
                        source_id=registration.source_id,
                        family_id=registration.family_id,
                        status="rejected",
                        reason=reason,
                        substrate_version_before=before.substrate_version_id,
                        registry_content_hash_before=before.content_hash,
                    )
                )
                continue
            written_slots.append(registration.family_id)
            written_artifacts.append(artifact)
            outcomes.append(
                AcquisitionWorldWriteOutcome(
                    requirement_ref=artifact.requirement_ref,
                    artifact_ref=artifact.artifact_ref,
                    owner_component=artifact.owner_component,
                    source_id=registration.source_id,
                    family_id=registration.family_id,
                    status="written",
                    substrate_version_before=before.substrate_version_id,
                    substrate_version_after=registry.substrate_version_id,
                    registry_content_hash_before=before.content_hash,
                    registry_content_hash_after=registry.content_hash,
                    world_ref_after=_world_ref_for_registry(registry),
                )
            )
    added_slots = _dedupe_text(written_slots)
    world_after_ref = (
        _world_ref_for_registry(registry)
        if registry is not None and added_slots and registry != registry_before
        else world.world_ref
    )
    no_delta_payload = {
        "before": world.world_ref,
        "added_slots": (),
        "artifact_hashes": (),
    }
    delta_hash = (
        registry.content_hash
        if registry is not None and added_slots and registry != registry_before
        else _stable_content_hash(no_delta_payload)
    )
    affected_region = _affected_region_for_slots(world, added_slots)
    grounding = _rederive_grounding_for_affected_region(
        world=world,
        world_after_ref=world_after_ref,
        affected_region=affected_region,
        owner_artifacts=written_artifacts,
        design_problem=design_problem,
    )
    for row in grounding:
        if "design_problem_unavailable_after_world_write" in row.issue_codes:
            fail_closed.append(
                "grounding_rederivation_refused:"
                f"{row.design_id}:design_problem_unavailable_after_world_write"
            )
    return _WorldProjectionResult(
        added_slots=added_slots,
        world_after_ref=world_after_ref,
        delta_hash=delta_hash,
        world_write_outcomes=tuple(outcomes),
        affected_region=affected_region,
        grounding_rederivations=grounding,
        real_grounding_result_count=sum(1 for row in grounding if row.status in _GROUNDED_STATUSES),
        fail_closed_reasons=tuple(fail_closed),
    )


def _substrate_registry_from_world(
    world: AcquisitionWorldSnapshot,
) -> SubstrateRegistry | None:
    if world.substrate_registry is None:
        return None
    return SubstrateRegistry.model_validate(world.substrate_registry)


def _world_ref_for_registry(registry: SubstrateRegistry) -> str:
    return f"s0://substrate-registry/{registry.substrate_version_id}"


def _required_families_by_requirement_ref(
    specs: Sequence[Mapping[str, Any]],
) -> dict[str, tuple[str, ...]]:
    by_ref: dict[str, tuple[str, ...]] = {}
    for spec in specs:
        ref = _requirement_id(spec)
        if ref:
            by_ref[ref] = _text_tuple(spec.get("required_data_families"))
    return by_ref


def _required_families_for_spec(spec: Mapping[str, Any]) -> tuple[str, ...]:
    return _text_tuple(spec.get("required_data_families"))


def _n7_catalog_request_context(request: Mapping[str, Any]) -> dict[str, Any]:
    """Carry request controls unsupported by the N7 Catalog route to its refusal gate."""

    from polisyos.core.contracts.control import DataDiscoverRequest, DataResolveRequest

    # N7 builds a DataResolveRequest, so every discovery-only control is unsupported here.
    # Derive the full set from the existing typed contracts rather than selecting aliases.
    discovery_control_fields = set(DataDiscoverRequest.model_fields) - set(
        DataResolveRequest.model_fields
    )
    budget_keys = discovery_control_fields | {
        "budget",
        "budget_usd",
        "cost_budget_usd",
        "acquisition_budget_usd",
        "max_cost_usd",
    }
    availability_keys = (
        "availability_filters",
        "source_availability_filters",
        "available_sources",
        "source_availability",
    )

    def selected(keys: Iterable[str]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key in sorted(keys):
            if key not in request:
                continue
            value = request[key]
            if value is None or isinstance(value, str | int | float | bool | list | dict):
                result[key] = value
            else:
                result[key] = {"unsupported_value_type": type(value).__name__}
        return result

    return {
        "budget_fields": selected(budget_keys),
        "availability_fields": selected(availability_keys),
    }


def _owner_artifact_validation_issues(
    artifact: AcquisitionOwnerArtifact,
) -> tuple[str, ...]:
    issues: list[str] = []
    expected_hash = _stable_content_hash(artifact.payload)
    if not artifact.ingested:
        issues.append("owner_artifact_not_ingested")
    if artifact.content_hash != expected_hash:
        issues.append("artifact_content_hash_mismatch")
    if not _is_real_owner_component(artifact.owner_component):
        issues.append(f"owner_component_unresolved:{artifact.owner_component}")
    provenance = artifact.capture_provenance
    if provenance is None:
        issues.append("acquisition_artifact_not_captured_from_owner")
    else:
        if provenance.owner_component != artifact.owner_component:
            issues.append("capture_owner_component_mismatch")
        if provenance.owner_response_hash != expected_hash:
            issues.append("capture_response_hash_mismatch")
        if not provenance.journal_first:
            issues.append("capture_not_journal_first")
    raw_owner_response = artifact.payload.get("owner_response")
    raw_owner_response_hash = artifact.payload.get("raw_owner_response_hash")
    owner_response_kind = artifact.payload.get("owner_response_kind")
    raw_response_hash_mismatch = not isinstance(
        raw_owner_response, Mapping
    ) or raw_owner_response_hash != _stable_content_hash(raw_owner_response)
    if _is_real_owner_component(artifact.owner_component) and (
        owner_response_kind != "real_owner_capture" or raw_response_hash_mismatch
    ):
        issues.append("provenance_not_recomputable_from_real_owner_response")
    if artifact.owner_component.startswith("data_forge.skg"):
        # The complete payload must come from current-context source replay.
        # No producer label, renamed response kind or partial DTO grants this.
        if not _emission_is_sealed(artifact, _VERIFIED_SOURCE_EMISSIONS):
            issues.append("skg_source_resolution_not_replayed")
        if (
            isinstance(raw_owner_response, Mapping)
            and raw_owner_response.get("owner_response_kind") == "skg_unverified_source_refusal"
        ):
            issues.append("skg_source_resolution_unverified")
    return tuple(_dedupe_text(issues))


def _is_real_owner_component(owner_component: str) -> bool:
    return any(str(owner_component).startswith(prefix) for prefix in _REAL_OWNER_COMPONENT_PREFIXES)


def _registrations_from_owner_artifact(
    artifact: AcquisitionOwnerArtifact,
) -> tuple[SubstrateRegistration, ...]:
    raw = artifact.payload.get("acquired_substrate_registrations")
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes, bytearray)):
        return ()
    return tuple(
        SubstrateRegistration.model_validate(item) for item in raw if isinstance(item, Mapping)
    )


def _rederive_grounding_for_affected_region(
    *,
    world: AcquisitionWorldSnapshot,
    world_after_ref: str,
    affected_region: AcquisitionAffectedRegion,
    owner_artifacts: Sequence[AcquisitionOwnerArtifact],
    design_problem: DesignProblem | None,
) -> tuple[AcquisitionGroundingRederivation, ...]:
    if not affected_region.design_ids:
        return ()
    bindings = _candidate_bindings_by_design(owner_artifacts)
    rows: list[AcquisitionGroundingRederivation] = []
    for design_id in affected_region.design_ids:
        binding = bindings.get(design_id)
        if binding is None:
            rows.append(
                AcquisitionGroundingRederivation(
                    design_id=design_id,
                    source_slots=affected_region.source_slots,
                    status="grounding_unavailable",
                    grounding_score=0.0,
                    issue_codes=("candidate_binding_missing_after_world_write",),
                )
            )
            continue
        dependency_slots = tuple(
            source_slot
            for source_slot in affected_region.source_slots
            if design_id in affected_region.dependency_index.get(source_slot, ())
        )
        if not dependency_slots:
            rows.append(
                AcquisitionGroundingRederivation(
                    design_id=design_id,
                    source_slots=affected_region.source_slots,
                    status="grounding_unavailable",
                    grounding_score=0.0,
                    issue_codes=("candidate_not_in_dependency_index",),
                )
            )
            continue
        if design_problem is None:
            rows.append(
                AcquisitionGroundingRederivation(
                    design_id=design_id,
                    source_slots=affected_region.source_slots,
                    status="grounding_unavailable",
                    grounding_score=0.0,
                    issue_codes=("design_problem_unavailable_after_world_write",),
                )
            )
            continue
        # The acquired owner artifact establishes a world write, not a
        # source-bound N4 result or CGF disposition for this problem basis.
        # Re-entry can run N4 against the grown world; this local projection
        # must not fabricate grounding from the write itself.
        rows.append(
            AcquisitionGroundingRederivation(
                design_id=design_id,
                source_slots=affected_region.source_slots,
                status="grounding_unavailable",
                grounding_score=0.0,
                issue_codes=("generation_result_problem_scope_unestablished",),
            )
        )
    return tuple(rows)


def _candidate_bindings_by_design(
    owner_artifacts: Sequence[AcquisitionOwnerArtifact],
) -> dict[str, Mapping[str, Any]]:
    bindings: dict[str, Mapping[str, Any]] = {}
    for artifact in owner_artifacts:
        raw = artifact.payload.get("candidate_bindings")
        if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes, bytearray)):
            continue
        for item in raw:
            if isinstance(item, Mapping) and item.get("candidate_id"):
                bindings[str(item["candidate_id"])] = item
    return bindings


def _owner_component_for_record(
    record: AcquisitionActionRecord,
    spec: Mapping[str, Any],
) -> str:
    if spec.get("schema_version") == "policyos.runtime.acquisition_requirement_gap.v1":
        gap = AcquisitionRequirementGap.model_validate(
            {
                key: value
                for key, value in spec.items()
                if key in AcquisitionRequirementGap.model_fields
            }
        )
        if gap.metadata.get("source") == _VALUE_INPUT_WORLD_KNOWLEDGE_SOURCE:
            return "data_forge.skg"
    expected = str(record.producer_expected or "")
    if "scholar" in expected or spec.get("required_publication_tier"):
        return "data_forge.openalex"
    if spec.get("claim_text") or spec.get("required_replication_count"):
        return "data_forge.openalex"
    if spec.get("required_method_families"):
        return "data_forge.skg"
    return "fabric.retrieval"


def _fabric_fetch_capture_enabled(spec: Mapping[str, Any]) -> bool:
    metadata = spec.get("metadata")
    return (
        isinstance(metadata, Mapping)
        and metadata.get(_FABRIC_CAPTURE_MODE_METADATA_KEY)
        == _FABRIC_CAPTURE_MODE_PERSISTED_PAYLOAD
    )


def _captured_fabric_fetches(
    *,
    plan: FetchPlan,
    postflight: FetchCapturePostflightView,
    store: ArtifactStore,
    catalog: object,
) -> list[dict[str, Any]]:
    """Validate the persisted CAS chain and project only its typed references.

    This verifies the actual executor result. It does not manufacture catalog
    registrations, candidate bindings, currentness, or scientific authority.
    """

    from polisyos.fabric.retrieval.service import FetchCapturePostflightView

    if not isinstance(postflight, FetchCapturePostflightView) or len(postflight.metrics) != 1:
        raise ValueError("fabric_fetch_capture_plan_metric_cardinality_mismatch")
    metric = postflight.metrics[0]
    if metric.plan_id != plan.plan_id or metric.metric_id != plan.metric_id:
        raise ValueError("fabric_fetch_capture_plan_metric_identity_mismatch")
    if metric.payload_ref is None or metric.fetch_receipt_ref is None:
        raise ValueError("fabric_fetch_capture_refs_missing")

    from polisyos.core import canon
    from polisyos.core.artifacts import ArtifactRef
    from polisyos.data_forge.read_api import catalog as catalog_read_api
    from polisyos.fabric.api import FabricFetchReceipt

    if not isinstance(catalog, catalog_read_api.DatasetCatalogGraph):
        raise ValueError("fabric_fetch_capture_catalog_owner_missing")

    def restore_ref(view: object) -> ArtifactRef:
        return ArtifactRef.model_validate(
            {
                "artifact_id": getattr(view, "artifact_id", None),
                "kind": getattr(view, "kind", None),
                "media_type": getattr(view, "media_type", None),
                "manifest_profile_sha256": getattr(view, "manifest_profile_sha256", None),
            }
        )

    payload_ref = restore_ref(metric.payload_ref)
    receipt_ref = restore_ref(metric.fetch_receipt_ref)
    _validate_fabric_capture_ref(
        store,
        payload_ref,
        expected_kind="fabric.fetch_payload",
        expected_media_types={
            "application/json",
            "application/vnd.apache.arrow.stream",
        },
    )
    receipt_manifest, receipt_bytes = _validate_fabric_capture_ref(
        store,
        receipt_ref,
        expected_kind="fabric.fetch_receipt",
        expected_media_types={"application/json"},
    )
    receipt = FabricFetchReceipt.model_validate(canon.from_canonical_bytes(receipt_bytes))
    if receipt.used_plan != plan:
        raise ValueError("fabric_fetch_capture_plan_mismatch")
    if receipt.result.data != payload_ref:
        raise ValueError("fabric_fetch_capture_payload_ref_mismatch")
    binding_ref = receipt.catalog_binding_ref
    _, binding_bytes = _validate_fabric_capture_ref(
        store,
        binding_ref,
        expected_kind="fabric.catalog_fetch_binding",
        expected_media_types={"application/json"},
    )
    binding = catalog_read_api.CatalogFetchBinding.model_validate(
        canon.from_canonical_bytes(binding_bytes)
    )
    if catalog.verify_fetch_binding(binding) != catalog.bind_fetch_target(
        metric_id=plan.metric_id,
        connector_id=plan.connector_id,
        request_dataset_id=plan.dataset_id,
        profile_id=plan.profile_id,
        filters=plan.filters,
    ):
        raise ValueError("fabric_fetch_capture_catalog_binding_mismatch")
    expected_inputs = [
        artifacts.input_ref_from_artifact_ref(payload_ref, role="fetched_payload"),
        artifacts.input_ref_from_artifact_ref(binding_ref, role="catalog_binding"),
    ]
    if receipt_manifest.inputs != expected_inputs:
        raise ValueError("fabric_fetch_capture_receipt_lineage_mismatch")
    return [
        {
            "plan": plan.model_dump(mode="json"),
            "metric_id": metric.metric_id,
            "row_count": metric.row_count,
            "completeness": metric.completeness,
            "source_lane": metric.source_lane,
            "payload_ref": payload_ref.model_dump(mode="json"),
            "fetch_receipt_ref": receipt_ref.model_dump(mode="json"),
            "catalog_binding_ref": binding_ref.model_dump(mode="json"),
        }
    ]


def _validate_fabric_capture_ref(
    store: ArtifactStore,
    ref: artifacts.ArtifactRef,
    *,
    expected_kind: str,
    expected_media_types: set[str],
) -> tuple[Any, bytes]:
    if ref.kind != expected_kind or ref.media_type not in expected_media_types:
        raise ValueError("fabric_fetch_capture_ref_metadata_mismatch")
    ir_store = _ensure_ir_artifact_store(store)
    manifest = ir_store.get_manifest(ref)
    if manifest.kind != expected_kind or manifest.media_type != ref.media_type:
        raise ValueError("fabric_fetch_capture_ref_manifest_mismatch")
    return manifest, ir_store.get_bytes(ref)


def _fabric_catalog_projection_refusal_artifact(
    *,
    record: AcquisitionActionRecord,
    spec: Mapping[str, Any],
    projection: Mapping[str, Any],
    captured_at: datetime,
) -> AcquisitionOwnerArtifact:
    """Persist a refusal when the Catalog API cannot represent the full need."""

    response = {
        "owner_response_kind": "fabric_requirement_projection_refusal",
        "candidate_count": 0,
        "fetch_plan_count": 0,
        "reason_codes": list(projection.get("reason_codes", ())),
        "requirement_projection": dict(projection),
    }
    payload = _fabric_response_payload(spec=spec, response=response)
    return _artifact_from_owner_response(
        owner_component="fabric.retrieval",
        owner_endpoint="DataRequirementSpec-to-DataNeed projection refusal",
        record=record,
        spec=spec,
        payload=payload,
        captured_at=captured_at,
        network_call=False,
        cost_usd=0.0,
    )


def _fabric_response_payload(
    *,
    spec: Mapping[str, Any],
    response: Mapping[str, Any],
) -> dict[str, Any]:
    families = (
        _required_families_for_spec(spec) if _owner_response_has_acquired_content(response) else ()
    )
    registrations = [
        {
            "source_id": f"fabric.{family}",
            "family_id": family,
            "layer": "L1",
            "coverage": {
                "coverage_score": 0.7,
                "coverage_kind": "real_owner_capture",
                "coverage_rule_ref": f"owner://coverage/{family}",
                "dataset_count": 1,
                "metric_binding_count": 1,
                "observation_count": 1,
            },
            "trust_tier": {
                "tier": "captured_owner",
                "trust_cap": 0.7,
                "trust_multiplier": 0.7,
                "authority_ref": f"owner://trust/{family}",
            },
            "identification_mode": "owner_captured",
            "schema_regime": {
                "schema_regime_id": f"manifest:{family}",
                "authority_ref": f"owner://schema/{family}",
            },
            "data_version": "owner-capture",
            "snapshot_id": f"owner-capture:{family}",
            "source_snapshot_id": f"owner-capture:{family}",
            "provenance_refs": (f"owner://provenance/{family}",),
            "authority_refs": (f"owner://authority/{family}",),
        }
        for family in families
    ]
    return {
        "owner_response_kind": "real_owner_capture",
        "owner_response": dict(response),
        "raw_owner_response_hash": _stable_content_hash(dict(response)),
        "acquired_substrate_registrations": registrations,
        "candidate_bindings": [
            {
                "candidate_id": f"design:{_slug(family)}",
                "candidate_content_hash": _stable_content_hash({"candidate_id": family}),
                "target_world_slots": (family,),
            }
            for family in families
        ],
    }


def _owner_response_has_acquired_content(response: Mapping[str, Any]) -> bool:
    if response.get("owner_response_kind") in {
        "fabric_catalog_resolution",
        "fabric_fetch_capture",
        "fabric_requirement_projection_refusal",
        "fabric_selected_measurement_root_snapshot",
    }:
        return False
    if "candidate_count" in response or "fetch_plan_count" in response:
        return (
            int(response.get("candidate_count") or 0) > 0
            or int(response.get("fetch_plan_count") or 0) > 0
        )
    if response.get("owner_response_kind") == "skg_local_schema_probe":
        return int(response.get("table_count") or 0) > 0
    if response.get("owner_response_kind") == "openalex_live_response":
        return int(response.get("result_count") or 0) > 0
    return True


def _artifact_from_owner_response(
    *,
    owner_component: str,
    owner_endpoint: str,
    record: AcquisitionActionRecord,
    spec: Mapping[str, Any],
    payload: Mapping[str, Any],
    captured_at: datetime,
    network_call: bool,
    cost_usd: float,
) -> AcquisitionOwnerArtifact:
    requirement_ref = str(
        record.compiled_requirement_ref
        or spec.get("requirement_id")
        or record.requirement_gap_ref
        or record.gap_id
    )
    provenance = AcquisitionCaptureProvenance.from_owner_response(
        owner_component=owner_component,
        owner_endpoint=owner_endpoint,
        owner_request={"record": record.model_dump(mode="json"), "spec": dict(spec)},
        owner_response=dict(payload),
        captured_at=captured_at,
        capture_mode="live_owner" if network_call else "local_substrate_owner",
        network_call=network_call,
    )
    return AcquisitionOwnerArtifact.from_payload(
        owner_component=owner_component,
        requirement_ref=requirement_ref,
        artifact_ref=f"owner-capture://{_slug(owner_component)}/{_slug(requirement_ref)}",
        payload=payload,
        cost_usd=cost_usd,
        quality={"owner_endpoint": owner_endpoint},
        rights={"recording": "owner_response_replay_only"},
        binding_refs=(requirement_ref,),
        journal_ref=f"journal://n7/{_slug(owner_component)}/{_slug(requirement_ref)}",
        capture_provenance=provenance,
    )


def _cycle_index_from_request(request: Mapping[str, Any]) -> int:
    value = request.get("cycle_index")
    if value is None:
        value = request.get("source_cycle_index")
    try:
        index = int(value)
    except (TypeError, ValueError):
        index = 0
    return max(0, index)


def _stable_content_hash(payload: Mapping[str, Any] | Sequence[Any]) -> str:
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def n7_planner_input_content_hash(
    *,
    run_id: str,
    acquisition_request: Mapping[str, Any],
    compiled_requirement_specs: Sequence[BaseModel | Mapping[str, Any]],
    world_snapshot: AcquisitionWorldSnapshot | Mapping[str, Any],
    capability_requirement_resolutions: Sequence[
        CapabilityRequirementResolution | Mapping[str, Any]
    ]
    | None,
    requirement_basis_binding: AcquisitionRequirementBasisBinding | None = None,
    design_problem: BaseModel | None,
    generated_at: datetime | None,
) -> str:
    """Hash the complete candidate-band request basis consumed by one N7 plan."""

    world = (
        world_snapshot
        if isinstance(world_snapshot, AcquisitionWorldSnapshot)
        else AcquisitionWorldSnapshot.model_validate(world_snapshot)
    )
    specs = tuple(_spec_payload(spec) for spec in compiled_requirement_specs)
    resolutions = (
        None
        if capability_requirement_resolutions is None
        else tuple(
            row.model_dump(mode="json")
            if isinstance(row, BaseModel)
            else CapabilityRequirementResolution.model_validate(row).model_dump(mode="json")
            for row in capability_requirement_resolutions
        )
    )
    problem_payload = design_problem.model_dump(mode="json") if design_problem is not None else None
    request_payload = json.loads(
        json.dumps(
            dict(acquisition_request),
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    )
    payload = {
        "schema_version": "policyos.runtime.n7_planner_input_binding.v1",
        "run_id": _required_text(run_id),
        "generated_at": _utc(generated_at).isoformat(),
        "acquisition_request": request_payload,
        "compiled_requirement_specs": specs,
        "capability_requirement_resolutions": resolutions,
        "world_snapshot": world.model_dump(mode="json"),
        "design_problem": problem_payload,
    }
    if requirement_basis_binding is not None:
        payload["requirement_basis_binding"] = requirement_basis_binding.model_dump(mode="json")
    return _stable_content_hash(payload)


def bind_acquisition_planner_report(
    report: AcquisitionPlannerReport,
    *,
    planning_context_hash: str,
) -> AcquisitionPlannerReport:
    """Bind complete report bytes to the exact N7 input-content hash."""

    unbound = report.model_copy(
        update={"planning_context_hash": None, "planning_binding_hash": None}
    )
    report_payload = unbound.model_dump(
        mode="json",
        exclude={"planning_context_hash", "planning_binding_hash"},
    )
    binding_hash = _stable_content_hash(
        {
            "schema_version": "policyos.runtime.n7_planner_output_binding.v1",
            "planning_context_hash": planning_context_hash,
            "planner_report": report_payload,
        }
    )
    return report.model_copy(
        update={
            "planning_context_hash": planning_context_hash,
            "planning_binding_hash": binding_hash,
        }
    )


def acquisition_planner_report_matches_context(
    report: AcquisitionPlannerReport,
    *,
    planning_context_hash: str,
) -> bool:
    """Recompute the stored input-to-plan binding without planning a second time."""

    if report.planning_context_hash != planning_context_hash or not report.planning_binding_hash:
        return False
    expected = bind_acquisition_planner_report(
        report,
        planning_context_hash=planning_context_hash,
    )
    return expected.planning_binding_hash == report.planning_binding_hash


class _N7ConfiguredCandidateSourceValidationError(ValueError):
    """Carry typed source-validation issues through planner report validation."""

    def __init__(self, issues: tuple[dict[str, Any], ...]) -> None:
        self.issues = issues
        super().__init__("n7_candidate_report_source_not_established")


def _validate_persisted_planner_report(
    *,
    store: ArtifactStore,
    ref: artifacts.ArtifactRef,
    report: AcquisitionPlannerReport,
) -> tuple[dict[str, Any], ...]:
    """Resolve the selected fixed-schema CAS object and compare exact report bytes."""

    issues: list[dict[str, Any]] = []
    try:
        if ref.kind != ACQUISITION_PLANNER_KIND or ref.media_type != "application/json":
            return ({"code": "acquisition_planner_report_ref_profile_mismatch"},)
        configured_candidate = report.schema_version == _N7_CONFIGURED_REPORT_SCHEMA
        if configured_candidate and ref.manifest_profile_sha256 is None:
            return ({"code": "n7_candidate_report_selected_profile_missing"},)
        manifest = store.get_manifest(ref)
        schema = manifest.artifact_schema
        if (
            manifest.kind != ACQUISITION_PLANNER_KIND
            or manifest.media_type != "application/json"
            or schema is None
            or schema.name != ACQUISITION_PLANNER_SCHEMA_NAME
            or schema.version
            != ("2.0" if configured_candidate else ACQUISITION_PLANNER_SCHEMA_VERSION_SHORT)
        ):
            return ({"code": "acquisition_planner_report_manifest_profile_mismatch"},)
        if configured_candidate:
            options, spec = _n7_configured_candidate_report_write_profile(report)
            expected = artifacts.expected_artifact_manifest_for_write(
                artifact_id=ref.artifact_id,
                data=canon.to_canonical_bytes(report, spec),
                opts=options,
                created_at=manifest.created_at,
            )
            if artifacts.artifact_manifest_profile_projection(
                manifest
            ) != artifacts.artifact_manifest_profile_projection(
                expected
            ) or ref.manifest_profile_sha256 != artifacts.artifact_manifest_profile_sha256(
                expected
            ):
                return ({"code": "n7_candidate_report_selected_writer_profile_mismatch"},)
            if not store.verify(ref).ok:
                return ({"code": "acquisition_planner_report_readback_failed"},)
            _n7_validate_configured_candidate_report_source(store=store, report=report)
        persisted = load_acquisition_planner_report(store, ref)
    except _N7ConfiguredCandidateSourceValidationError as exc:
        return exc.issues
    except Exception as exc:
        return (
            {
                "code": "acquisition_planner_report_readback_failed",
                "error": str(exc),
            },
        )
    # Pydantic equality does not distinguish an omitted optional field from
    # an explicitly supplied null. The planner binding does, so compare its
    # complete deterministic model quantity instead of value equality.
    try:
        same_report = _canonical_model_bytes(persisted) == _canonical_model_bytes(report)
    except (TypeError, ValueError):
        return ({"code": "acquisition_planner_report_content_invalid"},)
    if not same_report:
        issues.append({"code": "acquisition_planner_report_readback_mismatch"})
    if (
        persisted.planning_context_hash is not None or persisted.planning_binding_hash is not None
    ) and (
        persisted.planning_context_hash is None
        or persisted.planning_binding_hash is None
        or not acquisition_planner_report_matches_context(
            persisted, planning_context_hash=persisted.planning_context_hash
        )
    ):
        issues.append({"code": "acquisition_planner_report_context_binding_missing"})
    if report.requirement_basis_binding is not None:
        issues.extend(
            _validate_persisted_data_requirement_compilation_report(
                store=store,
                binding=report.requirement_basis_binding,
            )
        )
    return tuple(issues)


def validate_persisted_acquisition_planner_report(
    store: ArtifactStore,
    ref: artifacts.ArtifactRef,
    report: AcquisitionPlannerReport,
    *,
    expected_scenario_id: str,
    expected_compiled_requirement_ref: str,
    expected_obligation_set_ref: artifacts.ArtifactRef | None = None,
) -> tuple[dict[str, Any], ...]:
    """Re-resolve a selected plan and its compiler basis for a route consumer.

    The embedded report and deterministic compiler event locator are not
    evidence by themselves. This consumer check resolves both selected CAS
    objects, validates their fixed profiles and content bindings, and joins
    the exact route requirement to the persisted compiler output.
    """

    if type(ref) is not artifacts.ArtifactRef:
        return ({"code": "acquisition_planner_report_ref_untyped"},)
    if type(report) is not AcquisitionPlannerReport:
        return ({"code": "acquisition_planner_report_untyped"},)
    if (
        report.candidate_lineage is not None
        and report.candidate_lineage.schema_version
        == "policyos.runtime.n7_candidate_report_lineage.v2"
    ):
        from polisyos.runtime.quality.n7_input_obligation_source import (
            validate_persisted_pre_numerical_candidate_report,
        )

        return validate_persisted_pre_numerical_candidate_report(
            store,
            ref,
            report,
            expected_design_problem_basis_ref=expected_scenario_id,
            expected_compiled_requirement_ref=expected_compiled_requirement_ref,
            expected_obligation_set_ref=expected_obligation_set_ref,
        )
    issues = list(_validate_persisted_planner_report(store=store, ref=ref, report=report))
    if (
        report.basis_limitation_code in _N7_BLOCKING_BASIS_LIMITATION_CODES
        or _n7_report_is_empty_refusal(report)
    ):
        issues.append({"code": "acquisition_planner_basis_refusal"})
    elif report.status == "blocked":
        issues.append({"code": "acquisition_planner_report_blocked"})
    basis_issue = _n7_report_basis_issue(report)
    if basis_issue is not None:
        issues.append({"code": "acquisition_planner_basis_inconsistent", "reason": basis_issue})
    if (
        report.planning_context_hash is None
        or report.planning_binding_hash is None
        or not acquisition_planner_report_matches_context(
            report,
            planning_context_hash=report.planning_context_hash,
        )
    ):
        issue = {"code": "acquisition_planner_report_context_binding_missing"}
        if issue not in issues:
            issues.append(issue)
    binding = report.requirement_basis_binding
    if binding is None:
        issues.append({"code": "acquisition_requirement_basis_not_established"})
        return tuple(issues)
    if binding.scenario_id != expected_scenario_id:
        issues.append({"code": "acquisition_requirement_basis_subject_mismatch"})
    if (
        not isinstance(expected_compiled_requirement_ref, str)
        or not expected_compiled_requirement_ref
    ):
        issues.append({"code": "acquisition_compiled_requirement_ref_missing"})
        return tuple(issues)
    try:
        from polisyos.core.artifacts import load_core_json_artifact

        compiler_report = DataRequirementCompilationReport.model_validate(
            load_core_json_artifact(store, binding.compiler_report_ref)
        )
    except Exception as exc:
        issues.append(
            {
                "code": "n7_compiler_report_readback_failed",
                "error": str(exc),
            }
        )
        return tuple(issues)
    if compiler_report.scenario_id != expected_scenario_id:
        issues.append({"code": "acquisition_compiler_report_subject_mismatch"})
    if expected_compiled_requirement_ref not in {
        spec.requirement_id for spec in compiler_report.specs
    }:
        issues.append({"code": "acquisition_compiled_requirement_not_in_basis"})
    return tuple(issues)


def load_planner_acquisition_cost_schedule() -> PlannerAcquisitionCostSchedule:
    """Load the exact versioned schedule owned by the acquisition planner."""

    rows = [
        {
            "missing_distribution": missing_distribution,
            "basis_ref": basis["basis_ref"],
            "collection_mode": basis["collection_mode"],
            "enumerator_days": float(basis.get("enumerator_days") or 0.0),
            "registry_extracts": float(basis.get("registry_extracts") or 0.0),
            "expert_hours": float(basis.get("expert_hours") or 0.0),
            "data_license_days": float(basis.get("data_license_days") or 0.0),
            "calendar_days": int(basis.get("calendar_days") or 0),
        }
        for missing_distribution, basis in sorted(_ACQUISITION_GAP_BASIS.items())
    ]
    payload: dict[str, Any] = {
        "schema_version": "PlannerAcquisitionCostSchedule@1.0",
        "schedule_ref": "planner-acquisition-cost-schedule:1.0",
        "owner_ref": "polisyos.runtime.quality.acquisition_planner",
        "authority_purpose": "costing_and_provenance_only",
        "effective_at": "2026-07-20T00:00:00Z",
        "rule_version": "policyos.runtime.acquisition_cost_schedule.v1",
        "currency": "USD",
        "rate_basis": dict(_ACQUISITION_RATE_BASIS),
        "rows": rows,
    }
    return PlannerAcquisitionCostSchedule.model_validate(
        {**payload, "schedule_content_hash": _stable_content_hash(payload)}
    )


def _native_derivation_leaf_cost_profile_refs(
    profile: NativeDerivationLeafCostProfile,
) -> tuple[tuple[artifacts.ArtifactRef, str], ...]:
    scope = profile.scope
    return (
        (scope.configured_port_source_ref, "selected_configured_port_source"),
        (scope.planner_report_ref, "selected_planner_report"),
        (scope.derivation_bundle_ref, "selected_derivation_bundle"),
        (scope.obligation_set_ref, "selected_obligation_set"),
        (scope.selected_supplier_ref, "selected_source_supplier"),
        (profile.quote_evidence_ref, "owner_declared_quote_evidence"),
    )


def _native_derivation_leaf_cost_profile_write_profile(
    profile: NativeDerivationLeafCostProfile,
) -> tuple[artifacts.PutOptions, canon.CanonSpec]:
    spec = canon.CanonSpec(forbid_floats=False, forbid_nan_inf=True)
    inputs = [
        artifacts.input_ref_from_artifact_ref(ref, role=role)
        for ref, role in _native_derivation_leaf_cost_profile_refs(profile)
    ]
    return (
        artifacts.PutOptions(
            kind=_NATIVE_DERIVATION_LEAF_COST_PROFILE_KIND,
            media_type="application/json",
            schema=artifacts.SchemaInfo(
                name=_NATIVE_DERIVATION_LEAF_COST_PROFILE_SCHEMA, version="1.0"
            ),
            producer=artifacts.ProducerInfo(
                component="polisyos.runtime.quality.acquisition_planner", version="1.0"
            ),
            canon=artifacts.CanonInfo.from_spec(spec),
            inputs=inputs,
        ),
        spec,
    )


def _native_derivation_leaf_cost_profile_inputs_are_present(
    store: ArtifactStore,
    profile: NativeDerivationLeafCostProfile,
) -> None:
    for ref, _role in _native_derivation_leaf_cost_profile_refs(profile):
        manifest = store.get_manifest(ref)
        if (
            artifacts.artifact_ref_identity_key(artifacts.artifact_ref_for_manifest(manifest))
            != artifacts.artifact_ref_identity_key(ref)
            or not store.verify(ref).ok
        ):
            raise ValueError("native_derivation_leaf_cost_profile_input_unverified")


def persist_native_derivation_leaf_cost_profile(
    store: ArtifactStore,
    profile: NativeDerivationLeafCostProfile,
) -> artifacts.ArtifactRef:
    """Persist one selected, externally sourced leaf cost profile with exact input lineage.

    This artifact records owner-declared quote terms for candidate routing. It does
    not grant source admission, execution, or publication authority.
    """
    if type(profile) is not NativeDerivationLeafCostProfile:
        raise TypeError("native_derivation_leaf_cost_profile_untyped")
    profile = NativeDerivationLeafCostProfile.model_validate(profile.model_dump(mode="json"))
    _native_derivation_leaf_cost_profile_inputs_are_present(store, profile)
    options, spec = _native_derivation_leaf_cost_profile_write_profile(profile)
    selected = store.put_json(profile, options, canon_spec=spec, return_selected_profile=True)
    loaded = load_native_derivation_leaf_cost_profile(store, selected)
    if _n7_exact_wire(loaded.model_dump(mode="json")) != _n7_exact_wire(
        profile.model_dump(mode="json")
    ):
        raise ValueError("native_derivation_leaf_cost_profile_write_readback_mismatch")
    return selected


def load_native_derivation_leaf_cost_profile(
    store: ArtifactStore,
    ref: artifacts.ArtifactRef,
) -> NativeDerivationLeafCostProfile:
    """Load an exact historical cost profile and verify bytes, manifest, and selected inputs."""
    from polisyos.core.artifacts import load_core_json_artifact

    if (
        type(ref) is not artifacts.ArtifactRef
        or ref.kind != _NATIVE_DERIVATION_LEAF_COST_PROFILE_KIND
        or ref.media_type != "application/json"
        or ref.manifest_profile_sha256 is None
    ):
        raise ValueError("native_derivation_leaf_cost_profile_ref_invalid")
    manifest = store.get_manifest(ref)
    if (
        artifacts.artifact_ref_identity_key(artifacts.artifact_ref_for_manifest(manifest))
        != artifacts.artifact_ref_identity_key(ref)
        or manifest.kind != _NATIVE_DERIVATION_LEAF_COST_PROFILE_KIND
        or manifest.media_type != "application/json"
        or manifest.artifact_schema
        != artifacts.SchemaInfo(name=_NATIVE_DERIVATION_LEAF_COST_PROFILE_SCHEMA, version="1.0")
        or manifest.producer
        != artifacts.ProducerInfo(
            component="polisyos.runtime.quality.acquisition_planner", version="1.0"
        )
        or not store.verify(ref).ok
    ):
        raise ValueError("native_derivation_leaf_cost_profile_unverified")
    profile = NativeDerivationLeafCostProfile.model_validate(load_core_json_artifact(store, ref))
    options, spec = _native_derivation_leaf_cost_profile_write_profile(profile)
    expected = artifacts.expected_artifact_manifest_for_write(
        artifact_id=ref.artifact_id,
        data=canon.to_canonical_bytes(profile, spec),
        opts=options,
        created_at=manifest.created_at,
    )
    if artifacts.artifact_manifest_profile_projection(
        manifest
    ) != artifacts.artifact_manifest_profile_projection(
        expected
    ) or ref.manifest_profile_sha256 != artifacts.artifact_manifest_profile_sha256(expected):
        raise ValueError("native_derivation_leaf_cost_profile_lineage_mismatch")
    _native_derivation_leaf_cost_profile_inputs_are_present(store, profile)
    return profile


def _native_derivation_leaf_cost_scope_identity(
    scope: NativeDerivationLeafCostProfileScope,
) -> str:
    payload = scope.model_dump(mode="json")
    for field_name, _expected_kind in _NATIVE_DERIVATION_LEAF_COST_SCOPE_REF_KINDS:
        ref = getattr(scope, field_name)
        payload[field_name] = artifacts.artifact_ref_identity_key(ref)
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)


def validate_native_derivation_leaf_cost_profile_for_scope(
    profile: NativeDerivationLeafCostProfile,
    *,
    expected_scope: NativeDerivationLeafCostProfileScope,
    now: datetime,
) -> NativeDerivationLeafCostProfile:
    """Require exact leaf scope and a currently effective quote before new use."""
    if (
        type(profile) is not NativeDerivationLeafCostProfile
        or type(expected_scope) is not NativeDerivationLeafCostProfileScope
    ):
        raise TypeError("native_derivation_leaf_cost_profile_scope_untyped")
    if _native_derivation_leaf_cost_scope_identity(profile.scope) != (
        _native_derivation_leaf_cost_scope_identity(expected_scope)
    ):
        raise ValueError("native_derivation_leaf_cost_profile_scope_mismatch")
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("native_derivation_leaf_cost_profile_current_time_not_aware")
    current_time = _utc(now)
    if not (_utc(profile.effective_at) <= current_time < _utc(profile.expires_at)):
        raise ValueError("native_derivation_leaf_cost_profile_not_current")
    return profile


def produce_acquisition_cost_basis_record(
    *,
    missing_distribution: str,
    strategy: AcquisitionStrategy,
    schedule: PlannerAcquisitionCostSchedule | None = None,
    owner_declared_profile_ref: artifacts.ArtifactRef | None = None,
    store: ArtifactStore | None = None,
    expected_scope: NativeDerivationLeafCostProfileScope | None = None,
    now: datetime | None = None,
) -> AcquisitionCostBasisRecord | None:
    """Produce a cost record from the canonical schedule or an exact selected quote profile."""
    if owner_declared_profile_ref is not None:
        if store is None or expected_scope is None or now is None or schedule is not None:
            raise ValueError("native_derivation_leaf_cost_profile_selection_incomplete")
        profile = load_native_derivation_leaf_cost_profile(store, owner_declared_profile_ref)
        validate_native_derivation_leaf_cost_profile_for_scope(
            profile,
            expected_scope=expected_scope,
            now=now,
        )
        if (
            profile.scope.missing_distribution != missing_distribution
            or profile.scope.strategy != strategy
        ):
            raise ValueError("native_derivation_leaf_cost_profile_cost_selection_mismatch")
        profile_identity = json.dumps(
            artifacts.artifact_ref_identity_key(owner_declared_profile_ref),
            separators=(",", ":"),
        )
        quote_identity = json.dumps(
            artifacts.artifact_ref_identity_key(profile.quote_evidence_ref),
            separators=(",", ":"),
        )
        record_payload: dict[str, Any] = {
            "schema_version": "AcquisitionCostBasisRecord@1.1",
            "record_ref": (
                "acquisition-cost-basis:owner-declared:"
                f"{_slug(missing_distribution)}:{strategy.value}:"
                f"{profile.content_hash.removeprefix('sha256:')[:16]}:v1.1"
            ),
            "schedule_ref": f"native-derivation-leaf-cost-profile:{profile_identity}",
            "schedule_content_hash": profile.content_hash,
            "basis_ref": quote_identity,
            "missing_distribution": missing_distribution,
            "collection_mode": profile.collection_mode,
            "strategy": strategy,
            "currency": profile.currency,
            "effective_at": profile.model_dump(mode="json")["effective_at"],
            "rule_version": profile.rule_version,
            "calendar_days": profile.calendar_days,
            "expert_hours": profile.expert_hours,
            "line_items": [item.model_dump(mode="json") for item in profile.line_items],
            "total_amount": round(sum(float(item.amount) for item in profile.line_items), 2),
            "owner_declared_profile_ref": owner_declared_profile_ref.model_dump(mode="json"),
        }
        return AcquisitionCostBasisRecord.model_validate(
            {
                **record_payload,
                "record_content_hash": _stable_content_hash(record_payload),
            }
        )
    if store is not None or expected_scope is not None or now is not None:
        raise ValueError("native_derivation_leaf_cost_profile_selection_incomplete")

    canonical = load_planner_acquisition_cost_schedule()
    supplied = (
        canonical
        if schedule is None
        else PlannerAcquisitionCostSchedule.model_validate(schedule.model_dump(mode="json"))
    )
    if supplied != canonical:
        raise ValueError("cost_schedule_owner_drift")
    row = next(
        (
            candidate
            for candidate in supplied.rows
            if candidate.missing_distribution == missing_distribution
        ),
        None,
    )
    if row is None:
        return None
    quantity_rates = (
        ("enumerator_days", row.enumerator_days, "enumerator_day_usd"),
        ("registry_extracts", row.registry_extracts, "registry_extract_base_usd"),
        ("expert_review", row.expert_hours, "expert_hour_usd"),
        ("data_license_or_panel", row.data_license_days, "data_license_day_usd"),
    )
    line_items = [
        {
            "line_item_id": line_item_id,
            "quantity": quantity,
            "rate_name": rate_name,
            "unit_rate": supplied.rate_basis[rate_name],
            "amount": round(quantity * supplied.rate_basis[rate_name], 2),
        }
        for line_item_id, quantity, rate_name in quantity_rates
        if quantity > 0.0
    ]
    if not line_items:
        return None
    record_payload: dict[str, Any] = {
        "schema_version": "AcquisitionCostBasisRecord@1.0",
        "record_ref": (f"acquisition-cost-basis:{_slug(missing_distribution)}:{strategy.value}:v1"),
        "schedule_ref": supplied.schedule_ref,
        "schedule_content_hash": supplied.schedule_content_hash,
        "basis_ref": row.basis_ref,
        "missing_distribution": missing_distribution,
        "collection_mode": row.collection_mode,
        "strategy": strategy,
        "currency": supplied.currency,
        "effective_at": supplied.model_dump(mode="json")["effective_at"],
        "rule_version": supplied.rule_version,
        "calendar_days": row.calendar_days,
        "expert_hours": row.expert_hours,
        "line_items": line_items,
        "total_amount": round(sum(float(item["amount"]) for item in line_items), 2),
    }
    return AcquisitionCostBasisRecord.model_validate(
        {
            **record_payload,
            "record_content_hash": _stable_content_hash(record_payload),
        }
    )


def verify_ordinary_acquisition_offers(
    store: ArtifactStore,
    *,
    authority: CanonicalAcquisitionAuthority,
    scope: OrdinaryAcquisitionOfferScope,
    planner_report: AcquisitionPlannerReport,
    cost_basis: AcquisitionCostBasisRecord,
    constraints: LiveCatalogExecutionConstraints,
    offers: tuple[OrdinaryAcquisitionOffer, ...],
    now: datetime,
) -> tuple[VerifiedOrdinaryAcquisitionOffer, ...]:
    """Reopen configured live supplier offers for one verified ordinary N7 route.

    The calling route owner supplies the scope of its selected completed job,
    compiler output and planner record. This check qualifies configuration for
    that scope against the live Catalog owner and canonical cost schedule. A
    qualifying offer still requires separate action permission and admission.

    Args:
        store: CAS holding the selected compiler, plan, and supplier artifacts.
        authority: Canonical Catalog owner for current live registrations.
        scope: Subject and need selected by the existing route owner.
        planner_report: Reopened plan for the selected need.
        cost_basis: Cost carried by the selected source cycle.
        constraints: Actual bounded request scope from execution composition.
        offers: Configured supplier selections, in deployment order.
        now: Aware current time for cost and offer applicability.

    Returns:
        Qualifying offers with their recomputed source registration and cost.

    Raises:
        ValueError: Scope, price, currentness, or distinct source checks fail.
        AcquisitionAuthorityError: The selected supplier cannot be reopened.
        LiveAcquisitionExecutionError: The request exceeds the supplier's authority.
    """
    from polisyos.data_forge.read_api import catalog as catalog_read_api
    from polisyos.runtime.quality.acquisition_executor import (
        require_live_catalog_constraints_within_authority_scope,
    )

    if not offers:
        return ()
    if not isinstance(authority, catalog_read_api.CanonicalAcquisitionAuthority):
        raise ValueError("ordinary_acquisition_offer_authority_unestablished")
    if now.utcoffset() is None:
        raise ValueError("ordinary_acquisition_offer_current_time_not_aware")
    if (constraints.country_code, constraints.start_year, constraints.end_year) != (
        scope.country_code,
        scope.year,
        scope.year,
    ):
        raise ValueError("ordinary_acquisition_offer_request_scope_mismatch")
    scope_identity = scope.model_dump(mode="json")
    if any(offer.scope.model_dump(mode="json") != scope_identity for offer in offers):
        raise ValueError("ordinary_acquisition_offer_scope_mismatch")
    manifest_ref = artifacts.artifact_ref_for_manifest(store.get_manifest(scope.compiled_ref))
    if artifacts.artifact_ref_identity_key(manifest_ref) != artifacts.artifact_ref_identity_key(
        scope.compiled_ref
    ):
        raise ValueError("ordinary_acquisition_offer_compiled_ref_mismatch")
    if validate_persisted_acquisition_planner_report(
        store,
        scope.planner_report_ref,
        planner_report,
        expected_scenario_id=scope.scenario_id,
        expected_compiled_requirement_ref=scope.compiled_requirement_ref,
    ):
        raise ValueError("ordinary_acquisition_offer_plan_not_revalidated")
    selected = tuple(
        record
        for record in planner_report.acquisition_records
        if record.acquisition_id == scope.planner_record_id
        and record.compiled_requirement_ref == scope.compiled_requirement_ref
        and scope.source_gap_id in record.scenario_requirement_refs
    )
    if len(selected) != 1:
        raise ValueError("ordinary_acquisition_offer_need_not_selected")
    (record,) = selected
    if (
        record.gap_type is not AcquisitionGapType.DATA_SNAPSHOT_RELEASE
        or record.requirement_family != RequirementGapFamily.DATA
        or record.requirement_schema_version != "policyos.runtime.l1_variable_availability_gap.v1"
        or record.missing_requirement_fields
        != (f"canonical_variable_observations:{scope.canonical_variable_id}",)
        or record.recommended_strategy is not AcquisitionStrategy.PRODUCTION_SNAPSHOT_BUILD
    ):
        raise ValueError("ordinary_acquisition_offer_need_unsupported")
    canonical_cost = produce_acquisition_cost_basis_record(
        missing_distribution=scope.canonical_variable_id,
        strategy=record.recommended_strategy,
    )
    if canonical_cost is None or canonical_cost != cost_basis or now < canonical_cost.effective_at:
        raise ValueError("ordinary_acquisition_offer_cost_not_revalidated")

    target_unit = catalog_read_api.normalize_acquisition_unit(scope.canonical_unit)
    used_sources: set[tuple[str, str]] = set()
    verified: list[VerifiedOrdinaryAcquisitionOffer] = []
    for offer in offers:
        if not offer.effective_at <= now < offer.expires_at:
            raise ValueError("ordinary_acquisition_offer_not_current")
        if offer.cost_basis_hash != canonical_cost.record_content_hash:
            raise ValueError("ordinary_acquisition_offer_cost_mismatch")
        declaration = catalog_read_api.load_acquisition_supplier_declaration(
            store, offer.supplier_ref
        )
        source = authority.resolve(declaration.entry.entry_id)
        registration = source.registration
        if (
            source.entry != declaration.entry
            or registration.connector_id != declaration.connector_id
            or source.authority_provision_id != declaration.authority_provision_id
            or source.authority_provision_content_sha256
            != declaration.authority_provision_content_sha256
            or source.registry_content_sha256 != declaration.registry_content_sha256
            or source.baseline_content_sha256 != declaration.baseline_content_sha256
            or source.upstream_catalog_projection_sha256
            != declaration.upstream_catalog_projection_sha256
            or source.l5_trust.owner_content_sha256 != declaration.l5_owner_content_sha256
            or (
                declaration.source_unit_provision_ref is not None
                and (
                    declaration.source_unit_profile_id != registration.source_profile_id
                    or declaration.source_unit_request_dataset_id != registration.request_dataset_id
                )
            )
        ):
            raise ValueError("ordinary_acquisition_offer_supplier_owner_changed")
        if (
            source.entry.source_lane != "live_fetch"
            or source.entry.target_variable != scope.canonical_variable_id
            or not target_unit
            or catalog_read_api.normalize_acquisition_unit(source.entry.canonical_unit)
            != target_unit
        ):
            raise ValueError("ordinary_acquisition_offer_supplier_scope_mismatch")
        require_live_catalog_constraints_within_authority_scope(source.entry, constraints)
        if offer.measurement_handoff is not None:
            reopen_measurement_acquisition_handoff(
                store,
                handoff=offer.measurement_handoff,
                scope=scope,
                supplier_ref=offer.supplier_ref,
                supplier=declaration,
                cost_basis=canonical_cost,
                at=now,
            )
        # Content-addressed entries and prices can differ for the same fetch.
        source_key = (registration.connector_id, registration.request_dataset_id)
        if source_key in used_sources:
            raise ValueError("ordinary_acquisition_offer_source_not_distinct")
        used_sources.add(source_key)
        verified.append(VerifiedOrdinaryAcquisitionOffer(offer, source, canonical_cost))
    return tuple(verified)


def _receipt_content_hash(receipt: AcquisitionReceipt) -> str:
    payload = serialization.artifact_self_identity_projection(receipt)
    stable_payload = strip_gy_volatile_fields(payload)
    if not isinstance(stable_payload, dict):
        raise TypeError("acquisition_receipt_semantic_projection_not_mapping")
    return _stable_content_hash(stable_payload)


def _failed_closed_journal_entry(
    *,
    sequence: int,
    record: AcquisitionActionRecord,
    requirement_ref: str,
    reason: str,
) -> AcquisitionJournalEntry:
    return AcquisitionJournalEntry(
        sequence=sequence,
        owner_component=record.producer_expected or "owner_unresolved",
        requirement_ref=requirement_ref,
        action=record.next_actions[0].action if record.next_actions else "acquire_evidence",
        status="failed_closed",
        journal_ref=f"journal://n7/{_slug(requirement_ref)}/failed-closed",
        message=reason,
    )


def _dedupe_text(values: Iterable[object]) -> tuple[str, ...]:
    deduped: list[str] = []
    for value in values:
        text = str(value or "").strip()
        if text and text not in deduped:
            deduped.append(text)
    return tuple(deduped)


def _affected_region_for_slots(
    world: AcquisitionWorldSnapshot,
    source_slots: Sequence[str],
) -> AcquisitionAffectedRegion:
    slots = _dedupe_text(source_slots)
    dependency_index = {
        str(slot): tuple(str(item) for item in designs)
        for slot, designs in world.dependency_index.items()
    }
    design_ids = _dedupe_text(
        design_id for slot in slots for design_id in dependency_index.get(slot, ())
    )
    stages = {
        design_id: tuple(world.design_revalidation_stages.get(design_id) or _REVALIDATION_STAGES)
        for design_id in design_ids
    }
    return AcquisitionAffectedRegion(
        source_slots=slots,
        neighborhood_slots=slots,
        dependency_index=dependency_index,
        design_ids=design_ids,
        rederived_design_ids=design_ids,
        revalidation_stages=stages,
        over_approximation_basis="Dep_out(x)_intersects_N_h_S_u_superset",
    )


def _expected_affected_designs(region: AcquisitionAffectedRegion) -> tuple[str, ...]:
    return _dedupe_text(
        design_id
        for slot in region.neighborhood_slots
        for design_id in region.dependency_index.get(slot, ())
    )


def _acquisition_family_scores(
    affected_region: AcquisitionAffectedRegion,
) -> tuple[AcquisitionFamilyScore, ...]:
    affected_count = len(affected_region.design_ids)
    rows: list[AcquisitionFamilyScore] = []
    for family in AcquisitionFamily:
        if family.value == "ID":
            width = round(max(1, affected_count) * 0.25, 6)
            rows.append(
                AcquisitionFamilyScore(
                    family=family,
                    scored=True,
                    score=round(width + affected_count * 0.01, 6),
                    affected_design_count=affected_count,
                    frontier_width_shrinkage=width,
                    basis="near_frontier_width_sum",
                    status="scored",
                )
            )
        elif family.value in {"CERT", "COV"}:
            rows.append(
                AcquisitionFamilyScore(
                    family=family,
                    scored=True,
                    score=0.0,
                    affected_design_count=affected_count,
                    frontier_width_shrinkage=0.0,
                    basis="compiled_gap_family_presence",
                    status="scored",
                )
            )
        else:
            rows.append(
                AcquisitionFamilyScore(
                    family=family,
                    scored=False,
                    score=None,
                    affected_design_count=0,
                    frontier_width_shrinkage=0.0,
                    basis="hook_adopted_scoring_deferred",
                    status="hook_unscored",
                )
            )
    return tuple(rows)


def _cost_basis_for_gap(
    *,
    missing_distribution: str,
    suggested_experiment: str | None,
    alternative_identification: str | None,
) -> dict[str, Any]:
    basis = dict(
        _ACQUISITION_GAP_BASIS.get(
            missing_distribution,
            {
                "basis_ref": f"gap-cost-basis:{_slug(missing_distribution)}:default",
                "collection_mode": "named distribution acquisition",
                "registry_extracts": 1,
                "expert_hours": 4,
                "data_license_days": 5,
                "calendar_days": 10,
                "authority_gain_base": 0.48,
                "decision_value_base": 0.62,
            },
        )
    )
    line_items: dict[str, float] = {}
    if basis.get("enumerator_days"):
        line_items["enumerator_days"] = (
            float(basis["enumerator_days"]) * _ACQUISITION_RATE_BASIS["enumerator_day_usd"]
        )
    if basis.get("registry_extracts"):
        line_items["registry_extracts"] = (
            float(basis["registry_extracts"]) * _ACQUISITION_RATE_BASIS["registry_extract_base_usd"]
        )
    if basis.get("expert_hours"):
        line_items["expert_review"] = (
            float(basis["expert_hours"]) * _ACQUISITION_RATE_BASIS["expert_hour_usd"]
        )
    if basis.get("data_license_days"):
        line_items["data_license_or_panel"] = (
            float(basis["data_license_days"]) * _ACQUISITION_RATE_BASIS["data_license_day_usd"]
        )
    money_usd = round(sum(line_items.values()), 2)
    return {
        "missing_distribution": missing_distribution,
        "basis_ref": basis["basis_ref"],
        "collection_mode": basis["collection_mode"],
        "suggested_experiment": suggested_experiment,
        "alternative_identification": alternative_identification,
        "money_usd": money_usd,
        "calendar_days": int(basis.get("calendar_days") or 0),
        "expert_hours": float(basis.get("expert_hours") or 0),
        "line_items": line_items,
        "rate_basis": dict(_ACQUISITION_RATE_BASIS),
    }


def _authority_gain_basis_for_gap(
    *,
    missing_distribution: str,
    cost_basis: Mapping[str, Any],
    suggested_experiment: str | None,
    alternative_identification: str | None,
) -> dict[str, Any]:
    basis = _ACQUISITION_GAP_BASIS.get(missing_distribution, {})
    base = float(basis.get("authority_gain_base", 0.48))
    experiment_bonus = 0.04 if suggested_experiment else 0.0
    alternative_bonus = 0.03 if alternative_identification else 0.0
    authority_gain = min(1.0, round(base + experiment_bonus + alternative_bonus, 6))
    return {
        "missing_distribution": missing_distribution,
        "basis_ref": cost_basis["basis_ref"],
        "from": "search_ceiling_repair_required",
        "to": SearchTerminalKind.ACQUISITION_REQUIRED.value,
        "authority_gain": authority_gain,
        "components": {
            "base_gap_authority_gain": base,
            "suggested_experiment_bonus": experiment_bonus,
            "alternative_identification_bonus": alternative_bonus,
        },
    }


def _decision_value_basis_for_gap(
    *,
    missing_distribution: str,
    suggested_experiment: str | None,
    alternative_identification: str | None,
) -> dict[str, Any]:
    basis = _ACQUISITION_GAP_BASIS.get(missing_distribution, {})
    base = float(basis.get("decision_value_base", 0.62))
    experiment_bonus = 0.03 if suggested_experiment else 0.0
    alternative_bonus = 0.02 if alternative_identification else 0.0
    decision_value = min(1.0, round(base + experiment_bonus + alternative_bonus, 6))
    return {
        "missing_distribution": missing_distribution,
        "rule": "policyos.gy.anytime_exit.v1",
        "decision_value": decision_value,
        "components": {
            "base_gap_decision_value": base,
            "suggested_experiment_bonus": experiment_bonus,
            "alternative_identification_bonus": alternative_bonus,
        },
    }


def data_need_spec_payload(value: object) -> dict[str, Any]:
    """Return the stable GY JSON projection for a scientist DataNeedSpec."""

    return {
        "metric": getattr(value, "metric", None),
        "geography": getattr(value, "geography", None),
        "time_start": getattr(value, "time_start", None),
        "time_end": getattr(value, "time_end", None),
        "granularity": getattr(value, "granularity", None),
        "quality_min": getattr(value, "quality_min", None),
        "purpose": getattr(value, "purpose", None),
    }


def requirement_gaps_from_compiled_specs(
    *,
    data_requirement_specs: Sequence[BaseModel | Mapping[str, Any]] = (),
    capability_requirement_resolutions: Sequence[
        CapabilityRequirementResolution | Mapping[str, Any]
    ]
    | None = None,
    legal_authority_requirement_specs: Sequence[BaseModel | Mapping[str, Any]] = (),
    method_validity_requirement_specs: Sequence[BaseModel | Mapping[str, Any]] = (),
    scholar_support_requirement_specs: Sequence[BaseModel | Mapping[str, Any]] = (),
    participation_provenance_requirement_specs: Sequence[BaseModel | Mapping[str, Any]] = (),
) -> tuple[AcquisitionRequirementGap, ...]:
    """Build planner-consumable gaps directly from compiled RequirementSpecs.

    The function intentionally consumes the compiled requirement artifacts, not
    post-hoc producer-output failures. Producers may still emit richer blocker
    details later, but the acquisition decision boundary can already route the
    missing requirement itself.
    """

    gaps: list[AcquisitionRequirementGap] = []
    resolution_rows = (
        ()
        if capability_requirement_resolutions is None
        else tuple(
            resolution
            if isinstance(resolution, CapabilityRequirementResolution)
            else CapabilityRequirementResolution.model_validate(resolution)
            for resolution in capability_requirement_resolutions
        )
    )
    represented_resolutions: set[int] = set()
    for spec in data_requirement_specs:
        payload = _spec_payload(spec)
        if payload.get("schema_version") == "policyos.runtime.acquisition_requirement_gap.v1":
            gap = AcquisitionRequirementGap.model_validate(payload)
            attached = gap.capability_requirement_resolutions or ()
            represented_resolutions.update(
                index for index, resolution in enumerate(resolution_rows) if resolution in attached
            )
            gaps.append(gap)
            continue
        gap = _data_requirement_gap(payload)
        families = set(_text_tuple(payload.get("required_data_families")))
        matched = tuple(
            resolution
            for resolution in resolution_rows
            if resolution.query.source_family_alias in families
        )
        if matched:
            gap = gap.model_copy(update={"capability_requirement_resolutions": matched})
            represented_resolutions.update(
                index for index, resolution in enumerate(resolution_rows) if resolution in matched
            )
        gaps.append(gap)
    for index, resolution in enumerate(resolution_rows):
        if index not in represented_resolutions:
            gaps.append(_capability_requirement_resolution_gap(resolution, occurrence=index))
    for spec in legal_authority_requirement_specs:
        payload = _spec_payload(spec)
        if _bool(payload.get("out_of_scope")) or not _bool(payload.get("mandatory"), True):
            continue
        gaps.append(_legal_authority_requirement_gap(payload))
    for spec in method_validity_requirement_specs:
        gaps.append(_method_validity_requirement_gap(_spec_payload(spec)))
    for spec in scholar_support_requirement_specs:
        gaps.append(_scholar_support_requirement_gap(_spec_payload(spec)))
    for spec in participation_provenance_requirement_specs:
        gaps.append(_participation_provenance_requirement_gap(_spec_payload(spec)))
    return tuple(gaps)


def _candidate_selected_snapshot_requirement_gaps(
    *,
    data_requirement_specs: Sequence[BaseModel | Mapping[str, Any]],
    complete_gap_projection: Sequence[AcquisitionRequirementGap],
    selected_requirement_ref: object,
) -> tuple[AcquisitionRequirementGap, ...]:
    """Project one compiler-bound candidate observation from the complete basis.

    This projection is only a dispatch view. Callers retain the complete typed
    compiler report and resolution vector in their planning hash and receipt.
    The caller must independently establish the verified selected-snapshot
    owner before using this read-only route.
    """

    selected_ref = selected_requirement_ref
    if not isinstance(selected_ref, str) or not selected_ref.strip():
        raise AcquisitionPlannerBindingError("candidate_acquisition_intent_requirement_not_unique")
    if len(data_requirement_specs) != 1:
        raise AcquisitionPlannerBindingError("candidate_acquisition_intent_requirement_not_unique")
    try:
        spec = DataRequirementSpec.model_validate(_spec_payload(data_requirement_specs[0]))
    except (TypeError, ValueError) as exc:
        raise AcquisitionPlannerBindingError(
            "candidate_acquisition_intent_requirement_not_unique"
        ) from exc
    if (
        spec.schema_version != "policyos.data_requirement_spec.v1"
        or spec.requirement_id != selected_ref
        or len(spec.required_data_families) != 1
    ):
        raise AcquisitionPlannerBindingError("candidate_acquisition_intent_requirement_not_unique")
    scope_profile = spec.metadata.get("scope_profile")
    if not isinstance(scope_profile, Mapping):
        raise AcquisitionPlannerBindingError("candidate_acquisition_intent_requirement_not_unique")
    try:
        occurrence = verify_candidate_scope_occurrence_profile(scope_profile)
    except (TypeError, ValueError) as exc:
        raise AcquisitionPlannerBindingError(
            "candidate_acquisition_intent_requirement_not_unique"
        ) from exc
    if occurrence is None or not spec.requirement_id.endswith(
        f":candidate:{occurrence.need_id}:{occurrence.scope_content_sha256}"
    ):
        raise AcquisitionPlannerBindingError("candidate_acquisition_intent_requirement_not_unique")

    selected_gaps = tuple(
        gap
        for gap in complete_gap_projection
        if gap.compiled_requirement_ref == selected_ref
        and gap.requirement_schema_version == "policyos.data_requirement_spec.v1"
        and gap.requirement_family is RequirementGapFamily.DATA
    )
    if len(selected_gaps) != 1:
        raise AcquisitionPlannerBindingError("candidate_acquisition_intent_requirement_not_unique")
    return selected_gaps


def _require_candidate_selected_snapshot_gateway(
    *,
    owner_gateway: object,
    design_problem: DesignProblem | None,
    verified_nl_job_scope: VerifiedNLJobScope | None,
    selected_requirement_ref: str,
    artifact_store: ArtifactStore | None,
) -> None:
    """Require the exact current Fabric snapshot owner before subset dispatch."""

    from polisyos.core.contracts import DataSnapshotRef
    from polisyos.runtime.quality.cycle_substrate import (
        VerifiedNLJobScope,
        _current_job_scope,
    )
    from polisyos.runtime.quality.data_forge_binding import (
        MeasurementRootExecutionBinding,
        _require_measurement_root_execution_binding,
    )
    from polisyos.runtime.quality.design_problem import DesignProblem
    from polisyos.runtime.quality.substrate_registry import (
        CatalogServingSourcePaths,
        SubstrateRegistryError,
        require_active_catalog_source,
    )

    if (
        type(owner_gateway) is not RealAcquisitionOwnerGateway
        or type(design_problem) is not DesignProblem
        or type(verified_nl_job_scope) is not VerifiedNLJobScope
        or not verified_nl_job_scope._was_issued_by_verified_nl_execution_owner
        or artifact_store is None
    ):
        raise AcquisitionPlannerBindingError(
            "n7_candidate_selected_snapshot_gateway_not_established"
        )
    gateway = owner_gateway
    binding = gateway._measurement_root_execution_binding
    selected_ref = gateway._selected_data_snapshot_ref
    source = gateway._catalog_serving_source
    if (
        type(binding) is not MeasurementRootExecutionBinding
        or not binding.authority_eligible
        or type(selected_ref) is not DataSnapshotRef
        or selected_ref != binding.selected_data_snapshot_ref
        or selected_ref.kind != "fabric.data_snapshot"
        or selected_ref.media_type != "application/json"
        or selected_ref.manifest_profile_sha256 is None
        or type(source) is not CatalogServingSourcePaths
        or gateway._artifact_store is not artifact_store
    ):
        raise AcquisitionPlannerBindingError(
            "n7_candidate_selected_snapshot_gateway_not_established"
        )
    try:
        _require_measurement_root_execution_binding(binding)
    except (TypeError, ValueError, RuntimeError) as exc:
        raise AcquisitionPlannerBindingError(
            "n7_candidate_selected_snapshot_gateway_not_established"
        ) from exc
    try:
        require_active_catalog_source(source)
    except SubstrateRegistryError as exc:
        raise AcquisitionPlannerBindingError(
            "n7_candidate_selected_snapshot_gateway_not_established"
        ) from exc
    source_context = design_problem.nl_provenance.source_context
    job = binding.admission.job
    scope = binding.admission.scope
    try:
        _current_job_scope(
            current_job=job,
            verified_nl_job_scope=verified_nl_job_scope,
        )
    except (AttributeError, TypeError, ValueError, RuntimeError) as exc:
        raise AcquisitionPlannerBindingError(
            "n7_candidate_selected_snapshot_gateway_not_established"
        ) from exc
    if (
        scope.tenant_id != verified_nl_job_scope.tenant_id
        or scope.cell_id != verified_nl_job_scope.cell_id
        or scope.actor_subject != verified_nl_job_scope.actor_subject
        or scope.actor_authenticated is not True
        or scope.status != "established"
    ):
        raise AcquisitionPlannerBindingError(
            "n7_candidate_selected_snapshot_gateway_not_established"
        )
    if any(
        source_context.get(field_name) != expected
        for field_name, expected in (
            ("job_id", job.job_id),
            ("run_id", job.run_id),
            ("tenant_id", scope.tenant_id),
            ("cell_id", scope.cell_id),
        )
    ):
        raise AcquisitionPlannerBindingError(
            "n7_candidate_selected_snapshot_gateway_not_established"
        )
    if not selected_requirement_ref.strip():
        raise AcquisitionPlannerBindingError("candidate_acquisition_intent_requirement_not_unique")


def _n7_requirement_family(requirement: AcquisitionRequirementGap) -> str | None:
    """Return one exact source-declared family for a typed internal gap."""

    source = requirement.metadata.get("source")
    if source == "l1_dcat_variable_availability":
        availability = requirement.metadata.get("availability")
        if not isinstance(availability, Mapping):
            return None
        variable_id = availability.get("variable_id")
        if not isinstance(variable_id, str) or not variable_id.strip():
            return None
        normalized = variable_id.strip()
        if requirement.missing_requirement_fields != (
            f"canonical_variable_observations:{normalized}",
        ):
            return None
        return normalized
    if source == "cgf_grounding_coverage":
        issue_codes = requirement.metadata.get("issue_codes")
        if not isinstance(issue_codes, Sequence) or isinstance(
            issue_codes, str | bytes | bytearray
        ):
            return None
        families = tuple(
            item.partition(":")[2]
            for item in issue_codes
            if isinstance(item, str) and item.startswith("acquire_data:")
        )
        return families[0] if len(families) == 1 and families[0] else None
    return None


def _n7_compiler_gap_matches_source(
    spec: object,
    requirement: AcquisitionRequirementGap,
    *,
    strict_family: bool,
) -> bool:
    """Match a source to the compiler, preserving the legacy ref-only law."""

    if type(spec) is not DataRequirementSpec:
        return False
    family = _n7_requirement_family(requirement)
    source_refs = set(spec.source_requirement_refs)
    source_ref_matches = bool(
        {
            requirement.requirement_gap_id,
            requirement.compiled_requirement_ref,
        }.intersection(source_refs)
    )
    if strict_family and (family is None or family not in spec.required_data_families):
        return False
    return source_ref_matches or (family is not None and spec.required_data_families == (family,))


def _n7_route_compiler_gaps(
    *,
    source_gap: AcquisitionRequirementGap,
    specs: Sequence[object],
    capability_resolutions: Sequence[CapabilityRequirementResolution] | None,
    strict_family: bool = True,
    require_descriptor_join: bool = False,
) -> tuple[tuple[AcquisitionRequirementGap, ...], str | None]:
    """Preserve all compiler gaps while linking one exact source gap to its spec."""

    matching_specs: tuple[DataRequirementSpec, ...] = ()
    if require_descriptor_join:
        if (
            not strict_family
            or source_gap.metadata.get("source") != "l1_dcat_variable_availability"
        ):
            return (), "requirement_gap_not_compiled"
        world_slot = _n7_requirement_family(source_gap)
        if world_slot is not None:
            from polisyos.data_requirement import compiled_requirements_for_world_slot

            try:
                matching_specs = compiled_requirements_for_world_slot(
                    world_slot=world_slot,
                    specs=tuple(spec for spec in specs if type(spec) is DataRequirementSpec),
                    capability_resolutions=capability_resolutions,
                )
            except (TypeError, ValueError):
                return (), "requirement_gap_not_compiled"
    else:
        # Historical/unmarked family matching remains its own replay law.
        # An inventory row alone cannot appoint a source or broaden that law.
        matching_specs = tuple(
            spec
            for spec in specs
            if _n7_compiler_gap_matches_source(spec, source_gap, strict_family=strict_family)
        )
    if len(matching_specs) != 1:
        return (), "requirement_gap_not_compiled"
    compiled_ref = matching_specs[0].requirement_id
    compiler_gaps = requirement_gaps_from_compiled_specs(
        data_requirement_specs=specs,
        capability_requirement_resolutions=capability_resolutions,
    )
    matching_gaps = tuple(
        gap for gap in compiler_gaps if gap.compiled_requirement_ref == compiled_ref
    )
    if len(matching_gaps) != 1:
        return (), "requirement_gap_not_compiled"
    routed_ref = source_gap.requirement_gap_id
    routed_gaps = tuple(
        gap.model_copy(
            update={
                "scenario_requirement_refs": tuple(
                    dict.fromkeys((*gap.scenario_requirement_refs, routed_ref))
                )
            }
        )
        if gap.compiled_requirement_ref == compiled_ref
        else gap
        for gap in compiler_gaps
    )
    return routed_gaps, None


def _n7_unmarked_current_compiler_gaps(
    *,
    source_gap: AcquisitionRequirementGap,
    specs: Sequence[object],
    capability_resolutions: Sequence[CapabilityRequirementResolution] | None,
) -> tuple[tuple[AcquisitionRequirementGap, ...], str | None]:
    """Admit an unmarked current route only when its historical replay agrees."""
    current = _n7_route_compiler_gaps(
        source_gap=source_gap,
        specs=specs,
        capability_resolutions=capability_resolutions,
        strict_family=True,
    )
    legacy = _n7_route_compiler_gaps(
        source_gap=source_gap,
        specs=specs,
        capability_resolutions=capability_resolutions,
        strict_family=False,
    )
    if current != legacy:
        return (), "requirement_gap_not_compiled"
    return current


def _n7_source_semantic_planning_gaps(
    *,
    source_gap: AcquisitionRequirementGap,
    compiler_gaps: Sequence[AcquisitionRequirementGap],
    specs: Sequence[object],
) -> tuple[AcquisitionGap, ...]:
    """Project one validated source gap into the planner, retaining compiler identity.

    The typed source gap is never rewritten: its runtime ref and the independently
    matched compiler ref remain distinct. Other compiler gaps are unchanged.
    This is a planning projection, not evidence that compiler facets are satisfied.
    """
    source_gap = AcquisitionRequirementGap.model_validate(source_gap.model_dump(mode="json"))
    source_family = _n7_requirement_family(source_gap)
    selected = tuple(
        gap
        for gap in compiler_gaps
        if source_gap.requirement_gap_id in gap.scenario_requirement_refs
    )
    if len(selected) != 1:
        raise ValueError("n7_source_compiler_join_not_unique")
    matched = selected[0]
    if matched.compiled_requirement_ref == source_gap.compiled_requirement_ref:
        raise ValueError("n7_source_compiler_identity_not_distinct")
    matched_specs = tuple(
        spec
        for spec in specs
        if type(spec) is DataRequirementSpec
        and spec.requirement_id == matched.compiled_requirement_ref
    )
    if len(matched_specs) != 1:
        raise ValueError("n7_source_compiler_spec_not_unique")
    # The identifier is an owner-recomputed binding, not a source attestation.
    # It covers the complete typed inputs, including facets and source metadata.
    binding_ref = "runtime-n7-source-compiler-join:v1:" + canon.fingerprint(
        {
            "source_gap": source_gap.model_dump(mode="json"),
            "compiler_gap": matched.model_dump(mode="json"),
            "compiler_spec": matched_specs[0].model_dump(mode="json"),
        },
        prefix=True,
        canon_spec=canon.CanonSpec(forbid_floats=False),
    )
    result: list[AcquisitionGap] = []
    for gap in compiler_gaps:
        if gap is not matched:
            result.append(gap.to_acquisition_gap())
            continue
        payload = source_gap.to_acquisition_gap().model_dump(mode="python")
        payload["compiled_requirement_ref"] = gap.compiled_requirement_ref
        payload["scenario_requirement_refs"] = tuple(
            dict.fromkeys(
                (
                    *source_gap.scenario_requirement_refs,
                    source_gap.requirement_gap_id,
                    source_gap.compiled_requirement_ref,
                    *((source_family,) if source_family is not None else ()),
                    *gap.scenario_requirement_refs,
                    gap.compiled_requirement_ref,
                    binding_ref,
                )
            )
        )
        payload["capability_requirement_resolutions"] = gap.capability_requirement_resolutions
        result.append(AcquisitionGap.model_validate(payload))
    return tuple(result)


def _n7_planner_join_records_match(
    *,
    source_gap: AcquisitionRequirementGap,
    specs: Sequence[object],
    capability_resolutions: Sequence[CapabilityRequirementResolution] | None,
    report: AcquisitionPlannerReport,
    require_descriptor_join: bool = False,
) -> bool:
    """Recompute the full planning records from validated source/compiler inputs.

    This pure join proves neither the source cycle nor its job provenance.
    A dispatch consumer must establish those separately from its actual owner.
    """
    compiler_gaps, routing_error = _n7_route_compiler_gaps(
        source_gap=source_gap,
        specs=specs,
        capability_resolutions=capability_resolutions,
        strict_family=True,
        require_descriptor_join=require_descriptor_join,
    )
    if routing_error is not None:
        return False
    try:
        planning_gaps = _n7_source_semantic_planning_gaps(
            source_gap=source_gap,
            compiler_gaps=compiler_gaps,
            specs=specs,
        )
        expected = plan_evidence_acquisition(
            run_id=report.run_id,
            gaps=planning_gaps,
            generated_at=report.generated_at,
            requirement_basis_binding=report.requirement_basis_binding,
        )
    except (TypeError, ValueError):
        return False
    return expected.acquisition_records == report.acquisition_records


def _n7_candidate_n5_l1_obligation_gaps(
    *,
    source_gap: AcquisitionRequirementGap,
    accompanying_requirement_gaps: Sequence[AcquisitionRequirementGap],
    specs: Sequence[object],
    capability_resolutions: Sequence[CapabilityRequirementResolution] | None,
    derivation_bundle: N7DerivationBundle | None = None,
) -> tuple[AcquisitionGap, ...]:
    """Project the exact L1 descriptor join and preserve a separate COV demand.

    This projection does not establish the source cycle or satisfy either
    obligation. Its caller must reconcile the ordered accompanying list with
    the selected cycle's actual grounding observation.
    """
    if not isinstance(source_gap, AcquisitionRequirementGap):
        raise ValueError("n7_candidate_n5_l1_obligations_invalid")
    source = AcquisitionRequirementGap.model_validate(source_gap.model_dump(mode="json"))
    if (
        source.requirement_schema_version != "policyos.runtime.l1_variable_availability_gap.v1"
        or source.metadata.get("source") != "l1_dcat_variable_availability"
        or isinstance(accompanying_requirement_gaps, str | bytes | bytearray)
        or len(accompanying_requirement_gaps) > 1
    ):
        raise ValueError("n7_candidate_n5_l1_obligations_invalid")
    companions: list[AcquisitionRequirementGap] = []
    for item in accompanying_requirement_gaps:
        if not isinstance(item, AcquisitionRequirementGap):
            raise ValueError("n7_candidate_n5_l1_companion_invalid")
        companion = AcquisitionRequirementGap.model_validate(item.model_dump(mode="json"))
        if (
            companion.requirement_schema_version != _GROUNDING_COVERAGE_SCHEMA_VERSION
            or companion.metadata.get("source") != _GROUNDING_COVERAGE_SOURCE
            or companion.metadata.get("candidate_binding")
            != source.metadata.get("candidate_binding")
            or companion.authority_level != source.authority_level
        ):
            raise ValueError("n7_candidate_n5_l1_companion_invalid")
        companions.append(companion)
    compiler_gaps, routing_error = _n7_route_compiler_gaps(
        source_gap=source,
        specs=specs,
        capability_resolutions=capability_resolutions,
        require_descriptor_join=True,
    )
    if routing_error is not None:
        raise ValueError("n7_candidate_n5_l1_compiler_join_not_established")
    if any(
        companion.requirement_gap_id == gap.requirement_gap_id
        or companion.compiled_requirement_ref == gap.compiled_requirement_ref
        for companion in companions
        for gap in compiler_gaps
    ):
        raise ValueError("n7_candidate_n5_l1_companion_duplicate")
    planning = _n7_source_semantic_planning_gaps(
        source_gap=source,
        compiler_gaps=compiler_gaps,
        specs=specs,
    )
    bundle_gaps = (
        n7_pending_unique_derivation_source_gaps(derivation_bundle)
        if derivation_bundle is not None
        else ()
    )
    source_binding = source.metadata.get("candidate_binding")
    if bundle_gaps and not isinstance(source_binding, Mapping):
        raise ValueError("n7_derivation_source_candidate_binding_missing")
    for gap in bundle_gaps:
        if (
            gap.metadata.get("candidate_binding") != source_binding
            or gap.authority_level != source.authority_level
        ):
            raise ValueError("n7_derivation_source_candidate_binding_mismatch")
    existing_ids = {
        gap.requirement_gap_ref
        for gap in (*planning, *(item.to_acquisition_gap() for item in companions))
    }
    if any(gap.requirement_gap_id in existing_ids for gap in bundle_gaps):
        raise ValueError("n7_derivation_source_request_duplicate")
    return (
        *planning,
        *(gap.to_acquisition_gap() for gap in companions),
        *(gap.to_acquisition_gap() for gap in bundle_gaps),
    )


def _n7_candidate_n5_l1_planner_records_match(
    *,
    source_gap: AcquisitionRequirementGap,
    accompanying_requirement_gaps: Sequence[AcquisitionRequirementGap],
    specs: Sequence[object],
    capability_resolutions: Sequence[CapabilityRequirementResolution] | None,
    report: AcquisitionPlannerReport,
    derivation_bundle: N7DerivationBundle | None = None,
) -> bool:
    """Replay every mixed-obligation planner row from its typed inputs."""
    try:
        planning = _n7_candidate_n5_l1_obligation_gaps(
            source_gap=source_gap,
            accompanying_requirement_gaps=accompanying_requirement_gaps,
            specs=specs,
            capability_resolutions=capability_resolutions,
            derivation_bundle=derivation_bundle,
        )
        expected = plan_evidence_acquisition(
            run_id=report.run_id,
            gaps=planning,
            generated_at=report.generated_at,
            requirement_basis_binding=report.requirement_basis_binding,
        )
        if report.schema_version == _N7_CONFIGURED_REPORT_SCHEMA:
            if report.candidate_lineage is None:
                return False
            expected = AcquisitionPlannerReport.model_validate(
                {
                    **expected.model_dump(mode="python"),
                    "schema_version": _N7_CONFIGURED_REPORT_SCHEMA,
                    "candidate_lineage": report.candidate_lineage,
                }
            )
        excluded_bindings = {"planning_context_hash", "planning_binding_hash"}
        return _n7_exact_wire(expected.model_dump(mode="json", exclude=excluded_bindings)) == (
            _n7_exact_wire(report.model_dump(mode="json", exclude=excluded_bindings))
        )
    except (AttributeError, TypeError, ValueError):
        return False


_N7_SOURCE_JOIN_RULE = "policyos.runtime.n7_source_compiler_join.v1"
_N7_SOURCE_DESCRIPTOR_JOIN_RULE = "policyos.runtime.n7_source_compiler_descriptor_join.v1"
_N7_CANDIDATE_N5_L1_OBLIGATIONS_RULE = "policyos.runtime.n7_candidate_n5_l1_obligations.v1"
_N7_CANDIDATE_INPUT_OBLIGATIONS_RULE = "policyos.runtime.n7_candidate_input_obligations.v1"
_N7_CANDIDATE_SELECTED_SNAPSHOT_READ_KEY = "n7_candidate_selected_snapshot_read"
_N7_CANDIDATE_SELECTED_REQUIREMENT_REF_KEY = "n7_candidate_selected_requirement_ref"
_N7_SOURCE_JOIN_RULES = (
    _N7_SOURCE_JOIN_RULE,
    _N7_SOURCE_DESCRIPTOR_JOIN_RULE,
    _N7_CANDIDATE_N5_L1_OBLIGATIONS_RULE,
    _N7_CANDIDATE_INPUT_OBLIGATIONS_RULE,
)

_N7_DERIVATION_BUDGET_KIND = "runtime.quality.n7_derivation_dag_budget_profile"
_N7_DERIVATION_BUDGET_SCHEMA = "polisyos.runtime.quality.N7DerivationDagBudgetProfile"
_N7_DERIVATION_BUNDLE_KIND = "runtime.quality.n7_derivation_bundle"
_N7_DERIVATION_BUNDLE_SCHEMA = "polisyos.runtime.quality.N7DerivationBundle"
_N7_DERIVATION_OPERATOR_REGISTRY_KIND = "polisyos.runtime.transform_family_registry"
_N7_DERIVATION_SOURCE_SERIES_KIND = "polisyos.runtime.derivation_source_series"
_N7_DERIVATION_OCCURRENCE_KIND = "catalog.scoped_measurement_occurrence"
_N7_DERIVATION_DEFINITION_KIND = "catalog.variable_semantic_definition"
_N7_DERIVATION_REPRESENTATION_KIND = "catalog.variable_representation"
_N7_DERIVATION_BINDING_PROFILE_KIND = "catalog.measurement_binding_profile"
_N7_REGISTERED_RELATION_PROFILE = "ratio_times_denominator.annual_calendar_flow.v1"
_N7_DERIVATION_SOURCE_RECEIPT_KIND = "epoch.activated_overlay_admission_receipt"


def _n7_derivation_selected_ref(value: artifacts.ArtifactRef, field: str) -> None:
    if (
        not isinstance(value, artifacts.ArtifactRef)
        or value.media_type != "application/json"
        or value.manifest_profile_sha256 is None
    ):
        raise ValueError(f"n7_derivation_{field}_ref_unselected")


def _n7_derivation_basis_key(basis: N7DerivationBasis) -> tuple[object, ...]:
    return tuple(
        artifacts.artifact_ref_identity_key(getattr(basis, field))
        for field in (
            "semantic_definition_ref",
            "representation_ref",
            "binding_profile_ref",
        )
    )


class N7DerivationDagBudgetProfile(BaseModel):
    """Caller-selected limits for a candidate derivation graph."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["policyos.runtime.n7_derivation_dag_budget.v1"] = (
        "policyos.runtime.n7_derivation_dag_budget.v1"
    )
    profile_id: str = Field(min_length=1, strict=True)
    max_nodes: int = Field(ge=1, le=128, strict=True)
    max_edges: int = Field(ge=1, le=512, strict=True)
    max_depth: int = Field(ge=1, le=64, strict=True)
    max_unique_sources: int = Field(ge=1, le=128, strict=True)


class N7DerivationBasis(BaseModel):
    """Selected semantic basis expected at one derivation edge."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    semantic_definition_ref: artifacts.ArtifactRef
    representation_ref: artifacts.ArtifactRef
    binding_profile_ref: artifacts.ArtifactRef

    @model_validator(mode="after")
    def _selected_refs(self) -> N7DerivationBasis:
        expected_kinds = {
            "semantic_definition_ref": _N7_DERIVATION_DEFINITION_KIND,
            "representation_ref": _N7_DERIVATION_REPRESENTATION_KIND,
            "binding_profile_ref": _N7_DERIVATION_BINDING_PROFILE_KIND,
        }
        for name, expected_kind in expected_kinds.items():
            _n7_derivation_selected_ref(getattr(self, name), name)
            if getattr(self, name).kind != expected_kind:
                raise ValueError(f"n7_derivation_{name}_kind_mismatch")
        return self


class N7DerivationSupplierAlternative(BaseModel):
    """One OR alternative for supplying a single semantic source leaf."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    supplier_ref: artifacts.ArtifactRef
    source_basis: N7DerivationBasis

    @model_validator(mode="after")
    def _selected_supplier(self) -> N7DerivationSupplierAlternative:
        _n7_derivation_selected_ref(self.supplier_ref, "supplier")
        return self


class N7DerivationSourceNode(BaseModel):
    """One required source leaf with OR suppliers and optional admitted inputs."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    node_id: str = Field(min_length=1, strict=True)
    source_basis: N7DerivationBasis
    supplier_alternatives: tuple[N7DerivationSupplierAlternative, ...] = ()
    selected_supplier_ref: artifacts.ArtifactRef | None = None
    source_series_ref: artifacts.ArtifactRef | None = None
    occurrence_ref: artifacts.ArtifactRef | None = None
    definition_ref: artifacts.ArtifactRef | None = None
    representation_ref: artifacts.ArtifactRef | None = None
    source_receipt_ref: artifacts.ArtifactRef | None = None
    requirement_gap: AcquisitionRequirementGap | None = None

    @model_validator(mode="after")
    def _bind_source_leaf(self) -> N7DerivationSourceNode:
        alternatives = tuple(
            sorted(
                self.supplier_alternatives,
                key=lambda item: artifacts.artifact_ref_identity_key(item.supplier_ref),
            )
        )
        object.__setattr__(self, "supplier_alternatives", alternatives)
        alternatives = self.supplier_alternatives
        alternative_keys = tuple(
            artifacts.artifact_ref_identity_key(item.supplier_ref) for item in alternatives
        )
        if len(alternative_keys) != len(set(alternative_keys)):
            raise ValueError("n7_derivation_supplier_alternative_duplicate")
        if any(
            _n7_derivation_basis_key(item.source_basis)
            != _n7_derivation_basis_key(self.source_basis)
            for item in alternatives
        ):
            raise ValueError("n7_derivation_supplier_basis_mismatch")
        if self.selected_supplier_ref is not None:
            _n7_derivation_selected_ref(self.selected_supplier_ref, "selected_supplier")
            if artifacts.artifact_ref_identity_key(self.selected_supplier_ref) not in set(
                alternative_keys
            ):
                raise ValueError("n7_derivation_selected_supplier_not_alternative")
        refs = (
            self.source_series_ref,
            self.occurrence_ref,
            self.definition_ref,
            self.representation_ref,
            self.source_receipt_ref,
        )
        present = tuple(item is not None for item in refs)
        if any(present) and not all(present):
            raise ValueError("n7_derivation_source_input_set_incomplete")
        if all(present):
            expected_kinds = (
                _N7_DERIVATION_SOURCE_SERIES_KIND,
                _N7_DERIVATION_OCCURRENCE_KIND,
                _N7_DERIVATION_DEFINITION_KIND,
                _N7_DERIVATION_REPRESENTATION_KIND,
                _N7_DERIVATION_SOURCE_RECEIPT_KIND,
            )
            for name, ref, expected_kind in zip(
                (
                    "source_series",
                    "occurrence",
                    "definition",
                    "representation",
                    "source_receipt",
                ),
                refs,
                expected_kinds,
                strict=True,
            ):
                if ref is None:
                    raise ValueError("n7_derivation_source_input_set_incomplete")
                _n7_derivation_selected_ref(ref, name)
                if ref.kind != expected_kind:
                    raise ValueError(f"n7_derivation_{name}_kind_mismatch")
            if self.selected_supplier_ref is None:
                raise ValueError("n7_derivation_source_supplier_not_selected")
            if artifacts.artifact_ref_identity_key(
                self.definition_ref
            ) != artifacts.artifact_ref_identity_key(
                self.source_basis.semantic_definition_ref
            ) or artifacts.artifact_ref_identity_key(
                self.representation_ref
            ) != artifacts.artifact_ref_identity_key(self.source_basis.representation_ref):
                raise ValueError("n7_derivation_source_basis_mismatch")
        elif self.requirement_gap is None:
            raise ValueError("n7_derivation_pending_source_gap_missing")
        return self

    @property
    def inputs_complete(self) -> bool:
        return self.source_series_ref is not None


class N7DerivationRoleInput(BaseModel):
    """One required role edge from an operation to a source or operation node."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    role: str = Field(min_length=1, strict=True, pattern=r"^[A-Za-z][A-Za-z0-9_.-]{0,63}$")
    input_node_id: str = Field(min_length=1, strict=True)
    source_basis: N7DerivationBasis


class N7DerivationOperationNode(BaseModel):
    """Closed operator identity and its required AND-input role edges."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    node_id: str = Field(min_length=1, strict=True)
    operator_ref: artifacts.ArtifactRef
    family_id: str = Field(min_length=1, strict=True)
    method_version: str = Field(
        min_length=1, max_length=128, strict=True, pattern=r"^[A-Za-z0-9][A-Za-z0-9._+-]*$"
    )
    output_basis: N7DerivationBasis
    role_inputs: tuple[N7DerivationRoleInput, ...] = Field(min_length=1)
    registered_profile_ref: artifacts.ArtifactRef | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _selected_operator(self) -> N7DerivationOperationNode:
        _n7_derivation_selected_ref(self.operator_ref, "operator")
        if self.operator_ref.kind != _N7_DERIVATION_OPERATOR_REGISTRY_KIND:
            raise ValueError("n7_derivation_operator_registry_kind_mismatch")
        if self.registered_profile_ref is not None:
            _n7_derivation_selected_ref(self.registered_profile_ref, "registered_profile")
            if self.registered_profile_ref.kind != "catalog.derived_input_profile":
                raise ValueError("n7_derivation_registered_profile_kind_mismatch")
        object.__setattr__(
            self,
            "role_inputs",
            tuple(sorted(self.role_inputs, key=lambda item: (item.role, item.input_node_id))),
        )
        roles = tuple(item.role for item in self.role_inputs)
        if len(roles) != len(set(roles)):
            raise ValueError("n7_derivation_operation_role_duplicate")
        return self


class N7DerivationBundle(BaseModel):
    """Persisted candidate-only AND/OR input closure for one model obligation.

    This artifact records whether required source leaves are available. It does
    not certify an output or satisfy the selected model-input obligation.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[
        "policyos.runtime.n7_derivation_bundle.v1",
        "policyos.runtime.n7_derivation_bundle.v2",
        "policyos.runtime.n7_derivation_bundle.v3",
    ] = "policyos.runtime.n7_derivation_bundle.v1"
    authority_purpose: Literal["candidate_acquisition_routing_only"] = (
        "candidate_acquisition_routing_only"
    )
    obligation_set_ref: artifacts.ArtifactRef
    model_input_obligation_ref: artifacts.ArtifactRef
    target_basis: N7DerivationBasis
    dag_budget_profile_ref: artifacts.ArtifactRef
    dag_budget_profile: N7DerivationDagBudgetProfile
    source_nodes: tuple[N7DerivationSourceNode, ...] = Field(min_length=1)
    operation_nodes: tuple[N7DerivationOperationNode, ...] = Field(min_length=1)
    root_node_id: str = Field(min_length=1, strict=True)
    input_closure_status: Literal["partial", "inputs_complete"]
    target_satisfaction_status: Literal["unsatisfied"] = "unsatisfied"
    registered_profile_ref: artifacts.ArtifactRef | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    model_input_routing_report_ref: artifacts.ArtifactRef | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _replay_graph_and_limits(self) -> N7DerivationBundle:
        semantic_fields = {"registered_profile_ref", "model_input_routing_report_ref"}
        operation_profiles_present = any(
            "registered_profile_ref" in operation.model_fields_set
            for operation in self.operation_nodes
        )
        if self.schema_version == "policyos.runtime.n7_derivation_bundle.v1":
            if semantic_fields.intersection(self.model_fields_set) or operation_profiles_present:
                raise ValueError("n7_derivation_legacy_registered_profile_fields_forbidden")
        else:
            for name, kind in (
                ("registered_profile_ref", "catalog.derived_input_profile"),
                ("model_input_routing_report_ref", "runtime.quality.model_input_routing_report"),
            ):
                ref = getattr(self, name)
                if (
                    type(ref) is not artifacts.ArtifactRef
                    or ref.kind != kind
                    or ref.media_type != "application/json"
                    or ref.manifest_profile_sha256 is None
                ):
                    raise ValueError("n7_derivation_registered_profile_parent_unselected")
            if self.schema_version == "policyos.runtime.n7_derivation_bundle.v2":
                if operation_profiles_present:
                    raise ValueError("n7_derivation_v2_operation_profiles_forbidden")
            else:
                if len(self.operation_nodes) < 2 or any(
                    operation.registered_profile_ref is None for operation in self.operation_nodes
                ):
                    raise ValueError("n7_derivation_v3_operation_profiles_required")
                roots = tuple(
                    operation
                    for operation in self.operation_nodes
                    if operation.node_id == self.root_node_id
                )
                if len(roots) != 1 or artifacts.artifact_ref_identity_key(
                    roots[0].registered_profile_ref
                ) != artifacts.artifact_ref_identity_key(self.registered_profile_ref):
                    raise ValueError("n7_derivation_v3_root_profile_mismatch")
        object.__setattr__(
            self,
            "source_nodes",
            tuple(sorted(self.source_nodes, key=lambda item: item.node_id)),
        )
        object.__setattr__(
            self,
            "operation_nodes",
            tuple(sorted(self.operation_nodes, key=lambda item: item.node_id)),
        )
        _n7_derivation_selected_ref(self.obligation_set_ref, "obligation_set")
        _n7_derivation_selected_ref(self.model_input_obligation_ref, "model_input_obligation")
        _n7_derivation_selected_ref(self.dag_budget_profile_ref, "budget_profile")
        if self.obligation_set_ref.kind != "runtime.quality.model_input_obligation_set":
            raise ValueError("n7_derivation_obligation_set_kind_mismatch")
        if self.model_input_obligation_ref.kind != "runtime.quality.model_input_obligation":
            raise ValueError("n7_derivation_obligation_kind_mismatch")
        if self.dag_budget_profile_ref.kind != _N7_DERIVATION_BUDGET_KIND:
            raise ValueError("n7_derivation_budget_profile_kind_mismatch")
        sources = {item.node_id: item for item in self.source_nodes}
        operations = {item.node_id: item for item in self.operation_nodes}
        if len(sources) != len(self.source_nodes) or len(operations) != len(self.operation_nodes):
            raise ValueError("n7_derivation_node_id_duplicate")
        if set(sources).intersection(operations):
            raise ValueError("n7_derivation_node_id_duplicate")
        nodes = set(sources).union(operations)
        if self.root_node_id not in operations:
            raise ValueError("n7_derivation_root_operation_missing")
        edges = sum(len(item.role_inputs) for item in self.operation_nodes) + sum(
            len(item.supplier_alternatives) for item in self.source_nodes
        )
        budget = self.dag_budget_profile
        if (
            len(nodes) > budget.max_nodes
            or edges > budget.max_edges
            or len(sources) > budget.max_unique_sources
        ):
            raise ValueError("n7_derivation_dag_budget_exceeded")
        source_gap_ids = tuple(
            item.requirement_gap.requirement_gap_id
            for item in self.source_nodes
            if not item.inputs_complete and item.requirement_gap is not None
        )
        if len(source_gap_ids) != len(set(source_gap_ids)):
            raise ValueError("n7_derivation_source_request_duplicate")
        dependency_edges: dict[str, tuple[str, ...]] = {}
        parents: dict[str, list[str]] = {}
        for node_id in nodes:
            parents[node_id] = []
        indegree = dict.fromkeys(nodes, 0)
        for operation in self.operation_nodes:
            dependencies = tuple(item.input_node_id for item in operation.role_inputs)
            if any(item not in nodes for item in dependencies):
                raise ValueError("n7_derivation_input_node_missing")
            dependency_edges[operation.node_id] = dependencies
            indegree[operation.node_id] = len(dependencies)
            for item in operation.role_inputs:
                upstream = sources.get(item.input_node_id)
                upstream_basis = (
                    upstream.source_basis
                    if upstream is not None
                    else operations[item.input_node_id].output_basis
                )
                if _n7_derivation_basis_key(item.source_basis) != _n7_derivation_basis_key(
                    upstream_basis
                ):
                    raise ValueError("n7_derivation_role_source_basis_mismatch")
                parents[item.input_node_id].append(operation.node_id)
        ready = [node_id for node_id, count in indegree.items() if count == 0]
        topo: list[str] = []
        while ready:
            node_id = ready.pop()
            topo.append(node_id)
            for parent in parents[node_id]:
                indegree[parent] -= 1
                if indegree[parent] == 0:
                    ready.append(parent)
        if len(topo) != len(nodes):
            raise ValueError("n7_derivation_cycle_detected")
        reachable: set[str] = set()
        pending = [self.root_node_id]
        while pending:
            node_id = pending.pop()
            if node_id in reachable:
                continue
            reachable.add(node_id)
            pending.extend(dependency_edges.get(node_id, ()))
        if reachable != nodes:
            raise ValueError("n7_derivation_unreachable_node")
        depth: dict[str, int] = {}
        for node_id in topo:
            depth[node_id] = max(
                (depth[item] + 1 for item in dependency_edges.get(node_id, ())), default=0
            )
        if depth[self.root_node_id] > budget.max_depth:
            raise ValueError("n7_derivation_dag_budget_exceeded")
        if _n7_derivation_basis_key(operations[self.root_node_id].output_basis) != (
            _n7_derivation_basis_key(self.target_basis)
        ):
            raise ValueError("n7_derivation_target_basis_mismatch")
        expected_status = (
            "inputs_complete"
            if all(item.inputs_complete for item in self.source_nodes)
            else "partial"
        )
        if self.input_closure_status != expected_status:
            raise ValueError("n7_derivation_input_closure_status_mismatch")
        return self


def n7_pending_unique_derivation_source_gaps(
    bundle: N7DerivationBundle,
) -> tuple[AcquisitionRequirementGap, ...]:
    """Return each pending source-request leaf once for N7 candidate planning."""
    if type(bundle) is not N7DerivationBundle:
        raise TypeError("n7_derivation_bundle_untyped")
    bundle = N7DerivationBundle.model_validate(bundle.model_dump(mode="json"))
    pending: dict[str, AcquisitionRequirementGap] = {}
    for node in bundle.source_nodes:
        if node.inputs_complete:
            continue
        gap = node.requirement_gap
        if gap is None:
            raise ValueError("n7_derivation_pending_source_gap_missing")
        if gap.requirement_gap_id in pending:
            raise ValueError("n7_derivation_source_request_duplicate")
        pending[gap.requirement_gap_id] = gap
    return tuple(pending[key] for key in sorted(pending))


def _n7_derivation_budget_write_profile(
    profile: N7DerivationDagBudgetProfile,
) -> tuple[artifacts.PutOptions, canon.CanonSpec]:
    spec = canon.CanonSpec(forbid_floats=False, forbid_nan_inf=True)
    return (
        artifacts.PutOptions(
            kind=_N7_DERIVATION_BUDGET_KIND,
            media_type="application/json",
            schema=artifacts.SchemaInfo(name=_N7_DERIVATION_BUDGET_SCHEMA, version="1.0"),
            producer=artifacts.ProducerInfo(
                component="polisyos.runtime.quality.acquisition_planner", version="1.0"
            ),
            canon=artifacts.CanonInfo.from_spec(spec),
            inputs=[],
        ),
        spec,
    )


def persist_n7_derivation_dag_budget_profile(
    store: ArtifactStore, profile: N7DerivationDagBudgetProfile
) -> artifacts.ArtifactRef:
    """Persist caller-selected graph limits as a versioned, selected profile."""
    if type(profile) is not N7DerivationDagBudgetProfile:
        raise TypeError("n7_derivation_budget_profile_untyped")
    options, spec = _n7_derivation_budget_write_profile(profile)
    selected = store.put_json(profile, options, canon_spec=spec, return_selected_profile=True)
    if _n7_load_derivation_dag_budget_profile(store, selected) != profile:
        raise ValueError("n7_derivation_budget_profile_write_readback_mismatch")
    return selected


def _n7_load_derivation_dag_budget_profile(
    store: ArtifactStore, ref: artifacts.ArtifactRef
) -> N7DerivationDagBudgetProfile:
    """Reopen a caller-selected graph budget and verify its exact writer profile."""
    from polisyos.core.artifacts import load_core_json_artifact

    if (
        type(ref) is not artifacts.ArtifactRef
        or ref.kind != _N7_DERIVATION_BUDGET_KIND
        or ref.media_type != "application/json"
        or ref.manifest_profile_sha256 is None
    ):
        raise ValueError("n7_derivation_budget_profile_ref_invalid")
    manifest = store.get_manifest(ref)
    if (
        artifacts.artifact_ref_identity_key(artifacts.artifact_ref_for_manifest(manifest))
        != artifacts.artifact_ref_identity_key(ref)
        or manifest.kind != _N7_DERIVATION_BUDGET_KIND
        or manifest.media_type != "application/json"
        or manifest.artifact_schema
        != artifacts.SchemaInfo(name=_N7_DERIVATION_BUDGET_SCHEMA, version="1.0")
        or manifest.producer
        != artifacts.ProducerInfo(
            component="polisyos.runtime.quality.acquisition_planner", version="1.0"
        )
        or not store.verify(ref).ok
    ):
        raise ValueError("n7_derivation_budget_profile_unverified")
    profile = N7DerivationDagBudgetProfile.model_validate(load_core_json_artifact(store, ref))
    options, spec = _n7_derivation_budget_write_profile(profile)
    expected = artifacts.expected_artifact_manifest_for_write(
        artifact_id=ref.artifact_id,
        data=canon.to_canonical_bytes(profile, spec),
        opts=options,
        created_at=manifest.created_at,
    )
    if artifacts.artifact_manifest_profile_projection(
        manifest
    ) != artifacts.artifact_manifest_profile_projection(
        expected
    ) or ref.manifest_profile_sha256 != artifacts.artifact_manifest_profile_sha256(expected):
        raise ValueError("n7_derivation_budget_profile_lineage_mismatch")
    return profile


def _n7_derivation_bundle_input_edges(
    bundle: N7DerivationBundle,
) -> list[tuple[artifacts.ArtifactRef, str]]:
    refs: list[tuple[artifacts.ArtifactRef, str]] = []

    def include(ref: artifacts.ArtifactRef, role: str) -> None:
        _n7_derivation_selected_ref(ref, "input")
        refs.append((ref, role))

    include(bundle.obligation_set_ref, "selected_obligation_set")
    include(bundle.model_input_obligation_ref, "selected_model_input_obligation")
    include(bundle.target_basis.semantic_definition_ref, "target_semantic_definition")
    include(bundle.target_basis.representation_ref, "target_representation")
    include(bundle.target_basis.binding_profile_ref, "target_binding_profile")
    include(bundle.dag_budget_profile_ref, "caller_selected_dag_budget")
    if bundle.schema_version in {
        "policyos.runtime.n7_derivation_bundle.v2",
        "policyos.runtime.n7_derivation_bundle.v3",
    }:
        include(bundle.registered_profile_ref, "selected_registered_semantic_profile")
        include(bundle.model_input_routing_report_ref, "selected_model_input_routing_report")
    for source in bundle.source_nodes:
        include(source.source_basis.semantic_definition_ref, f"source.{source.node_id}.definition")
        include(source.source_basis.representation_ref, f"source.{source.node_id}.representation")
        include(source.source_basis.binding_profile_ref, f"source.{source.node_id}.profile")
        for index, alternative in enumerate(source.supplier_alternatives):
            include(alternative.supplier_ref, f"source.{source.node_id}.supplier.{index}")
        if source.selected_supplier_ref is not None:
            include(source.selected_supplier_ref, f"source.{source.node_id}.selected_supplier")
        for role, ref in (
            ("series", source.source_series_ref),
            ("occurrence", source.occurrence_ref),
            ("definition", source.definition_ref),
            ("representation", source.representation_ref),
            ("receipt", source.source_receipt_ref),
        ):
            if ref is not None:
                include(ref, f"source.{source.node_id}.{role}")
    for operation in bundle.operation_nodes:
        include(operation.operator_ref, f"operation.{operation.node_id}.operator")
        if (
            bundle.schema_version == "policyos.runtime.n7_derivation_bundle.v3"
            and operation.registered_profile_ref is not None
        ):
            include(
                operation.registered_profile_ref,
                f"operation.{operation.node_id}.registered_semantic_profile",
            )
        include(
            operation.output_basis.semantic_definition_ref,
            f"operation.{operation.node_id}.output_definition",
        )
        include(
            operation.output_basis.representation_ref,
            f"operation.{operation.node_id}.output_representation",
        )
        include(
            operation.output_basis.binding_profile_ref,
            f"operation.{operation.node_id}.output_profile",
        )
        for index, edge in enumerate(operation.role_inputs):
            include(
                edge.source_basis.semantic_definition_ref,
                f"operation.{operation.node_id}.input.{index}.definition",
            )
            include(
                edge.source_basis.representation_ref,
                f"operation.{operation.node_id}.input.{index}.representation",
            )
            include(
                edge.source_basis.binding_profile_ref,
                f"operation.{operation.node_id}.input.{index}.profile",
            )
    return refs


def _n7_derivation_bundle_inputs(bundle: N7DerivationBundle) -> list[artifacts.InputRef]:
    return [
        artifacts.input_ref_from_artifact_ref(ref, role=role)
        for ref, role in _n7_derivation_bundle_input_edges(bundle)
    ]


def _n7_derivation_bundle_write_profile(
    bundle: N7DerivationBundle,
) -> tuple[artifacts.PutOptions, canon.CanonSpec]:
    spec = canon.CanonSpec(forbid_floats=False, forbid_nan_inf=True)
    return (
        artifacts.PutOptions(
            kind=_N7_DERIVATION_BUNDLE_KIND,
            media_type="application/json",
            schema=artifacts.SchemaInfo(
                name=_N7_DERIVATION_BUNDLE_SCHEMA,
                version=(
                    "3.0"
                    if bundle.schema_version == "policyos.runtime.n7_derivation_bundle.v3"
                    else (
                        "2.0"
                        if bundle.schema_version == "policyos.runtime.n7_derivation_bundle.v2"
                        else "1.0"
                    )
                ),
            ),
            producer=artifacts.ProducerInfo(
                component="polisyos.runtime.quality.acquisition_planner", version="1.0"
            ),
            canon=artifacts.CanonInfo.from_spec(spec),
            inputs=_n7_derivation_bundle_inputs(bundle),
        ),
        spec,
    )


def _n7_validate_registered_operation_graph_v3(
    store: ArtifactStore,
    bundle: N7DerivationBundle,
    registries: Mapping[tuple[str, str, str, str | None], TransformFamilyRegistry],
) -> None:
    """Replay each v3 operation against its selected registered relation profile."""
    from polisyos.core.contracts import (
        RegisteredDerivedInputProfileRef,
        load_registered_derived_input_profile,
        verify_registered_derived_family,
    )

    sources = {row.node_id: row for row in bundle.source_nodes}
    operations = {row.node_id: row for row in bundle.operation_nodes}
    operator_keys = {
        artifacts.artifact_ref_identity_key(row.operator_ref) for row in bundle.operation_nodes
    }
    if len(operator_keys) != 1:
        raise ValueError("n7_derivation_v3_common_registry_required")

    root = operations[bundle.root_node_id]
    if root.registered_profile_ref is None or artifacts.artifact_ref_identity_key(
        root.registered_profile_ref
    ) != artifacts.artifact_ref_identity_key(bundle.registered_profile_ref):
        raise ValueError("n7_derivation_v3_root_profile_mismatch")

    for operation in bundle.operation_nodes:
        profile_ref = operation.registered_profile_ref
        if profile_ref is None:
            raise ValueError("n7_derivation_v3_operation_profiles_required")
        registered = load_registered_derived_input_profile(
            store,
            RegisteredDerivedInputProfileRef.model_validate(profile_ref.model_dump(mode="python")),
        )
        if (
            registered.relation_profile != _N7_REGISTERED_RELATION_PROFILE
            or artifacts.artifact_ref_identity_key(registered.registry_ref)
            != artifacts.artifact_ref_identity_key(operation.operator_ref)
            or registered.family_id != operation.family_id
            or registered.method_version != operation.method_version
            or _n7_derivation_basis_key(
                N7DerivationBasis.model_validate(registered.output.model_dump(mode="python"))
            )
            != _n7_derivation_basis_key(operation.output_basis)
        ):
            raise ValueError("n7_derivation_v3_operation_profile_mismatch")

        expected_roles = {row.role: row.basis for row in registered.inputs}
        operation_roles = {row.role: row for row in operation.role_inputs}
        if set(expected_roles) != set(operation_roles):
            raise ValueError("n7_derivation_v3_operation_roles_mismatch")

        input_kinds: dict[str, Literal["candidate_source", "certified_derived"]] = {}
        for role, edge in operation_roles.items():
            if _n7_derivation_basis_key(edge.source_basis) != _n7_derivation_basis_key(
                N7DerivationBasis.model_validate(expected_roles[role].model_dump(mode="python"))
            ):
                raise ValueError("n7_derivation_v3_operation_role_basis_mismatch")
            if edge.input_node_id in sources:
                input_kinds[role] = "candidate_source"
            elif edge.input_node_id in operations:
                input_kinds[role] = "certified_derived"
                if role != registered.denominator_role:
                    raise ValueError("n7_derivation_v3_derived_input_role_unsupported")
            else:
                raise ValueError("n7_derivation_input_node_missing")

        registry_key = artifacts.artifact_ref_identity_key(operation.operator_ref)
        registry = registries[registry_key]
        families = tuple(
            family
            for family in registry.families
            if family.family_id == operation.family_id
            and family.method_version == operation.method_version
        )
        if len(families) != 1:
            raise ValueError("n7_derivation_operator_required_roles_mismatch")
        verify_registered_derived_family(
            registered,
            families[0],
            input_kinds=input_kinds,
        )


def _n7_validate_derivation_bundle_dependencies(
    store: ArtifactStore, bundle: N7DerivationBundle
) -> None:
    """Reopen selected target, profile, and every source/operator input."""
    from polisyos.core.contracts import load_model_input_obligation_set
    from polisyos.core.derivations import (
        load_selected_transform_family_registry,
    )

    profile = _n7_load_derivation_dag_budget_profile(store, bundle.dag_budget_profile_ref)
    if profile != bundle.dag_budget_profile:
        raise ValueError("n7_derivation_budget_profile_content_mismatch")
    selected_set, members = load_model_input_obligation_set(store, bundle.obligation_set_ref)
    selected_key = artifacts.artifact_ref_identity_key(bundle.model_input_obligation_ref)
    member_keys = tuple(
        artifacts.artifact_ref_identity_key(ref) for ref in selected_set.obligation_refs
    )
    if selected_key not in member_keys or len(members) != len(member_keys):
        raise ValueError("n7_derivation_target_not_in_selected_obligation_set")
    index = member_keys.index(selected_key)
    obligation = members[index]
    target_candidate_binding = {
        "candidate_id": obligation.context.candidate_id,
        "candidate_content_hash": obligation.context.candidate_content_hash,
        "design_problem_ref": obligation.context.design_problem_ref,
    }
    if any(
        source.requirement_gap is not None
        and source.requirement_gap.metadata.get("candidate_binding") != target_candidate_binding
        for source in bundle.source_nodes
    ):
        raise ValueError("n7_derivation_source_target_binding_mismatch")
    target_basis = N7DerivationBasis(
        semantic_definition_ref=obligation.port.semantic_definition_ref,
        representation_ref=obligation.port.representation_ref,
        binding_profile_ref=obligation.port.binding_profile_ref,
    )
    if _n7_derivation_basis_key(bundle.target_basis) != _n7_derivation_basis_key(target_basis):
        raise ValueError("n7_derivation_target_basis_mismatch")
    registries: dict[tuple[str, str, str, str | None], TransformFamilyRegistry] = {}
    for operation in bundle.operation_nodes:
        operator_key = artifacts.artifact_ref_identity_key(operation.operator_ref)
        registry = registries.get(operator_key)
        if registry is None:
            registry = load_selected_transform_family_registry(store, operation.operator_ref)
            registries[operator_key] = registry
        families = tuple(
            family
            for family in registry.families
            if family.family_id == operation.family_id
            and family.method_version == operation.method_version
        )
        if len(families) != 1 or tuple(
            sorted(item.role for item in families[0].input_specs)
        ) != tuple(item.role for item in operation.role_inputs):
            raise ValueError("n7_derivation_operator_required_roles_mismatch")
    if bundle.schema_version in {
        "policyos.runtime.n7_derivation_bundle.v2",
        "policyos.runtime.n7_derivation_bundle.v3",
    }:
        from polisyos.core.contracts import (
            RegisteredDerivedInputProfileRef,
            load_registered_derived_input_profile,
            verify_registered_derived_family,
        )
        from polisyos.runtime.quality.n7_input_obligation_source import (
            _selected_model_requirements,
        )

        _selected_model_requirements(
            store,
            obligation_set_ref=bundle.obligation_set_ref,
            routing_report_ref=bundle.model_input_routing_report_ref,
            target_obligation_ref=bundle.model_input_obligation_ref,
        )
        registered = load_registered_derived_input_profile(
            store,
            RegisteredDerivedInputProfileRef.model_validate(
                bundle.registered_profile_ref.model_dump(mode="python")
            ),
        )
        if bundle.schema_version == "policyos.runtime.n7_derivation_bundle.v2":
            roots = tuple(
                row for row in bundle.operation_nodes if row.node_id == bundle.root_node_id
            )
            if len(bundle.operation_nodes) != 1 or len(roots) != 1:
                raise ValueError("n7_derivation_registered_profile_graph_unsupported")
            (root,) = roots
            registered_output = N7DerivationBasis.model_validate(
                registered.output.model_dump(mode="python")
            )
            roles = {row.role: row.basis for row in registered.inputs}
            sources = {row.node_id: row for row in bundle.source_nodes}
            if (
                artifacts.artifact_ref_identity_key(root.operator_ref)
                != artifacts.artifact_ref_identity_key(registered.registry_ref)
                or root.family_id != registered.family_id
                or root.method_version != registered.method_version
                or _n7_derivation_basis_key(root.output_basis)
                != _n7_derivation_basis_key(registered_output)
                or set(roles) != {row.role for row in root.role_inputs}
                or any(
                    row.input_node_id not in sources
                    or _n7_derivation_basis_key(row.source_basis)
                    != _n7_derivation_basis_key(
                        N7DerivationBasis.model_validate(roles[row.role].model_dump(mode="python"))
                    )
                    for row in root.role_inputs
                )
            ):
                raise ValueError("n7_derivation_registered_profile_graph_mismatch")
            registry = registries[artifacts.artifact_ref_identity_key(root.operator_ref)]
            family = next(
                item
                for item in registry.families
                if item.family_id == root.family_id and item.method_version == root.method_version
            )
            verify_registered_derived_family(registered, family)
        else:
            _n7_validate_registered_operation_graph_v3(store, bundle, registries)
    for input_ref, _role in _n7_derivation_bundle_input_edges(bundle):
        manifest = store.get_manifest(input_ref)
        selected_ref = artifacts.artifact_ref_for_manifest(manifest)
        if (
            artifacts.artifact_ref_identity_key(selected_ref)
            != artifacts.artifact_ref_identity_key(input_ref)
            or not store.verify(selected_ref).ok
        ):
            raise ValueError("n7_derivation_input_profile_unverified")


def persist_n7_derivation_bundle(
    store: ArtifactStore, bundle: N7DerivationBundle
) -> artifacts.ArtifactRef:
    """Persist and reopen one exact candidate-only N7 derivation bundle."""
    if type(bundle) is not N7DerivationBundle:
        raise TypeError("n7_derivation_bundle_untyped")
    bundle = N7DerivationBundle.model_validate(bundle.model_dump(mode="json"))
    _n7_validate_derivation_bundle_dependencies(store, bundle)
    options, spec = _n7_derivation_bundle_write_profile(bundle)
    selected = store.put_json(bundle, options, canon_spec=spec, return_selected_profile=True)
    if _n7_load_derivation_bundle(store, selected) != bundle:
        raise ValueError("n7_derivation_bundle_write_readback_mismatch")
    return selected


def _n7_load_derivation_bundle(
    store: ArtifactStore, ref: artifacts.ArtifactRef
) -> N7DerivationBundle:
    """Reopen and validate the selected bundle's full AND/OR closure."""
    from polisyos.core.artifacts import load_core_json_artifact

    if (
        type(ref) is not artifacts.ArtifactRef
        or ref.kind != _N7_DERIVATION_BUNDLE_KIND
        or ref.media_type != "application/json"
        or ref.manifest_profile_sha256 is None
    ):
        raise ValueError("n7_derivation_bundle_ref_invalid")
    manifest = store.get_manifest(ref)
    if (
        artifacts.artifact_ref_identity_key(artifacts.artifact_ref_for_manifest(manifest))
        != artifacts.artifact_ref_identity_key(ref)
        or manifest.kind != _N7_DERIVATION_BUNDLE_KIND
        or manifest.media_type != "application/json"
        or manifest.artifact_schema
        not in (
            artifacts.SchemaInfo(name=_N7_DERIVATION_BUNDLE_SCHEMA, version="1.0"),
            artifacts.SchemaInfo(name=_N7_DERIVATION_BUNDLE_SCHEMA, version="2.0"),
            artifacts.SchemaInfo(name=_N7_DERIVATION_BUNDLE_SCHEMA, version="3.0"),
        )
        or manifest.producer
        != artifacts.ProducerInfo(
            component="polisyos.runtime.quality.acquisition_planner", version="1.0"
        )
        or not store.verify(ref).ok
    ):
        raise ValueError("n7_derivation_bundle_unverified")
    bundle = N7DerivationBundle.model_validate(load_core_json_artifact(store, ref))
    _n7_validate_derivation_bundle_dependencies(store, bundle)
    options, spec = _n7_derivation_bundle_write_profile(bundle)
    expected = artifacts.expected_artifact_manifest_for_write(
        artifact_id=ref.artifact_id,
        data=canon.to_canonical_bytes(bundle, spec),
        opts=options,
        created_at=manifest.created_at,
    )
    if artifacts.artifact_manifest_profile_projection(
        manifest
    ) != artifacts.artifact_manifest_profile_projection(
        expected
    ) or ref.manifest_profile_sha256 != artifacts.artifact_manifest_profile_sha256(expected):
        raise ValueError("n7_derivation_bundle_input_lineage_mismatch")
    return bundle


def load_n7_derivation_bundle(
    store: ArtifactStore, ref: artifacts.ArtifactRef
) -> N7DerivationBundle:
    """Reopen one selected N7 bundle and replay its complete AND/OR closure."""
    return _n7_load_derivation_bundle(store, ref)


def _n7_derivation_bundle_from_request(
    store: ArtifactStore, request: Mapping[str, Any]
) -> tuple[artifacts.ArtifactRef | None, N7DerivationBundle | None]:
    """Persist or reopen a bundle only when the N7 request binds its exact target."""
    raw_bundle_ref = request.get("n7_derivation_bundle_ref")
    raw_bundle = request.get("n7_derivation_bundle")
    if raw_bundle_ref is None and raw_bundle is None:
        return None, None
    try:
        set_ref = artifacts.ArtifactRef.model_validate(request["model_input_obligation_set_ref"])
        obligation_ref = artifacts.ArtifactRef.model_validate(request["model_input_obligation_ref"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("n7_derivation_request_target_not_established") from exc
    selected_target = (
        artifacts.artifact_ref_identity_key(set_ref),
        artifacts.artifact_ref_identity_key(obligation_ref),
    )
    if raw_bundle is not None:
        try:
            candidate_bundle = N7DerivationBundle.model_validate(raw_bundle)
        except (TypeError, ValueError) as exc:
            raise ValueError("n7_derivation_request_bundle_invalid") from exc
        if selected_target != (
            artifacts.artifact_ref_identity_key(candidate_bundle.obligation_set_ref),
            artifacts.artifact_ref_identity_key(candidate_bundle.model_input_obligation_ref),
        ):
            raise ValueError("n7_derivation_request_target_mismatch")
        try:
            bundle_ref = persist_n7_derivation_bundle(store, candidate_bundle)
            bundle = _n7_load_derivation_bundle(store, bundle_ref)
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise ValueError("n7_derivation_request_bundle_unverified") from exc
        if raw_bundle_ref is not None:
            try:
                selected_bundle_ref = artifacts.ArtifactRef.model_validate(raw_bundle_ref)
            except (TypeError, ValueError) as exc:
                raise ValueError("n7_derivation_request_bundle_ref_invalid") from exc
            if artifacts.artifact_ref_identity_key(selected_bundle_ref) != (
                artifacts.artifact_ref_identity_key(bundle_ref)
            ):
                raise ValueError("n7_derivation_request_bundle_ref_mismatch")
    else:
        try:
            bundle_ref = artifacts.ArtifactRef.model_validate(raw_bundle_ref)
            bundle = _n7_load_derivation_bundle(store, bundle_ref)
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise ValueError("n7_derivation_request_bundle_unverified") from exc
    if selected_target != (
        artifacts.artifact_ref_identity_key(bundle.obligation_set_ref),
        artifacts.artifact_ref_identity_key(bundle.model_input_obligation_ref),
    ):
        raise ValueError("n7_derivation_request_target_mismatch")
    return bundle_ref, bundle


def _n7_legacy_planner_records_match(
    *,
    source_gap: AcquisitionRequirementGap,
    specs: Sequence[object],
    capability_resolutions: Sequence[CapabilityRequirementResolution] | None,
    report: AcquisitionPlannerReport,
) -> bool:
    """Recompute the previous compiler-family projection from the full inputs."""
    compiler_gaps, error = _n7_route_compiler_gaps(
        source_gap=source_gap,
        specs=specs,
        capability_resolutions=capability_resolutions,
        strict_family=False,
    )
    if error is not None:
        return False
    try:
        expected = plan_requirement_gap_acquisition(
            run_id=report.run_id,
            requirement_gaps=compiler_gaps,
            generated_at=report.generated_at,
            requirement_basis_binding=report.requirement_basis_binding,
        )
    except (TypeError, ValueError):
        return False
    return expected.acquisition_records == report.acquisition_records


class _N7CandidatePortSource(BaseModel):
    """Candidate-only capture of actual generation engine port outputs."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    schema_version: Literal["policyos.runtime.n7_candidate_port_source.v1"] = (
        "policyos.runtime.n7_candidate_port_source.v1"
    )
    authority_purpose: Literal["recorded_candidate_routing_only"] = (
        "recorded_candidate_routing_only"
    )
    execution_scope: Literal["contract_testing"] = "contract_testing"
    source_run_id: str = Field(min_length=1)
    cycle_index: int = Field(ge=0)
    candidate_id: str = Field(min_length=1)
    candidate_atom: dict[str, Any]
    design_problem: dict[str, Any]
    grounding_observation: dict[str, Any]
    value_observation: dict[str, Any]
    source_gap: AcquisitionRequirementGap


class _N7ConfiguredCandidatePortSource(BaseModel):
    """Actual configured N4/N5 routing observations, without admission authority.

    The caller must independently replay the producing ports and selected
    source owners. The artifact is not proof of present catalog absence or of
    grounding and cannot authorize acquisition or publication by itself.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)
    schema_version: Literal[
        "policyos.runtime.n7_configured_candidate_port_source.v1",
        "policyos.runtime.n7_configured_candidate_port_source.v2",
        "policyos.runtime.n7_configured_candidate_port_source.v3",
    ] = "policyos.runtime.n7_configured_candidate_port_source.v1"
    authority_purpose: Literal["recorded_candidate_routing_only"] = (
        "recorded_candidate_routing_only"
    )
    execution_scope: Literal["configured_candidate"] = "configured_candidate"
    tenant_id: str = Field(min_length=1)
    cell_id: str = Field(min_length=1)
    run_id: str = Field(min_length=1)
    source_job_id: str = Field(min_length=1)
    source_generation_run_id: str = Field(min_length=1)
    cycle_index: int = Field(ge=0)
    candidate_id: str = Field(min_length=1)
    candidate_content_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    design_problem_basis_ref: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    n4_source_ref: artifacts.ArtifactRef
    context_job_ref: artifacts.ArtifactRef
    n5_input_ref: artifacts.ArtifactRef
    n5_execution_ref: artifacts.ArtifactRef
    n5_result_ref: artifacts.ArtifactRef | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    numerical_execution_status: Literal["unrun"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    model_input_obligation_set_ref: artifacts.ArtifactRef | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    model_input_obligation_ref: artifacts.ArtifactRef | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    model_input_routing_report_ref: artifacts.ArtifactRef | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    grounding_observation: dict[str, Any]
    value_observation: dict[str, Any]
    grounding_digest_payload: dict[str, Any] | None
    source_gap: AcquisitionRequirementGap
    accompanying_requirement_gaps: tuple[AcquisitionRequirementGap, ...] = ()
    derivation_bundle_ref: artifacts.ArtifactRef | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    observed_admission: Literal[False] = False
    publication_authority: Literal[False] = False

    @model_validator(mode="after")
    def _bind_port_source(self) -> _N7ConfiguredCandidatePortSource:
        from polisyos.pdc import gy_content_hash
        from polisyos.runtime.quality.generation_cycle import (
            CandidateGroundingObservation,
            ValuePortObservation,
        )

        if self.schema_version == "policyos.runtime.n7_configured_candidate_port_source.v3":
            from polisyos.runtime.quality.n7_input_obligation_source import (
                validate_pre_numerical_source_shape,
            )

            validate_pre_numerical_source_shape(self)
            return self
        if {
            "numerical_execution_status",
            "model_input_obligation_set_ref",
            "model_input_obligation_ref",
            "model_input_routing_report_ref",
        }.intersection(self.model_fields_set):
            raise ValueError("n7_legacy_port_source_pre_numerical_fields_forbidden")

        refs = (
            (self.n4_source_ref, "runtime.quality.n4_candidate_scenario_source"),
            (self.context_job_ref, "runtime.quality.cycle_substrate_context_job"),
            (self.n5_input_ref, "runtime.quality.candidate_simulation_n5_input"),
            (self.n5_execution_ref, "runtime.quality.candidate_simulation_execution"),
            (self.n5_result_ref, "polisyos.runtime.joint_simulation_result"),
        )
        if any(
            type(ref) is not artifacts.ArtifactRef
            or ref.kind != kind
            or ref.media_type != "application/json"
            or ref.manifest_profile_sha256 is None
            for ref, kind in refs
        ):
            raise ValueError("n7_configured_port_source_selected_ref_invalid")
        if self.derivation_bundle_ref is None:
            if self.schema_version != "policyos.runtime.n7_configured_candidate_port_source.v1":
                raise ValueError("n7_configured_port_source_version_mismatch")
        elif (
            self.schema_version != "policyos.runtime.n7_configured_candidate_port_source.v2"
            or type(self.derivation_bundle_ref) is not artifacts.ArtifactRef
            or self.derivation_bundle_ref.kind != _N7_DERIVATION_BUNDLE_KIND
            or self.derivation_bundle_ref.media_type != "application/json"
            or self.derivation_bundle_ref.manifest_profile_sha256 is None
        ):
            raise ValueError("n7_configured_port_source_derivation_bundle_ref_invalid")
        grounding = CandidateGroundingObservation.model_validate(self.grounding_observation)
        value = ValuePortObservation.model_validate(self.value_observation)
        routing = value.candidate_n5_l1_routing
        if (
            grounding.candidate_id != self.candidate_id
            or value.candidate_id != self.candidate_id
            or routing is None
            or _n7_exact_wire(routing.requirement_gap.model_dump(mode="json"))
            != _n7_exact_wire(self.source_gap.model_dump(mode="json"))
            or any(
                artifacts.artifact_ref_identity_key(actual)
                != artifacts.artifact_ref_identity_key(expected)
                for actual, expected in (
                    (routing.source_ref, self.n4_source_ref),
                    (routing.context_job_ref, self.context_job_ref),
                    (routing.n5_input_ref, self.n5_input_ref),
                    (routing.n5_execution_ref, self.n5_execution_ref),
                    (routing.n5_result_ref, self.n5_result_ref),
                )
            )
        ):
            raise ValueError("n7_configured_port_source_routing_mismatch")
        expected_companions = (
            (grounding.acquisition_requirement,)
            if grounding.acquisition_requirement is not None
            else ()
        )
        if _n7_exact_wire([gap.model_dump(mode="json") for gap in expected_companions]) != (
            _n7_exact_wire(
                [gap.model_dump(mode="json") for gap in self.accompanying_requirement_gaps]
            )
        ):
            raise ValueError("n7_configured_port_source_companions_mismatch")
        binding = self.source_gap.metadata.get("candidate_binding")
        if binding != {
            "candidate_id": self.candidate_id,
            "candidate_content_hash": self.candidate_content_hash,
            "design_problem_ref": self.design_problem_basis_ref,
        }:
            raise ValueError("n7_configured_port_source_subject_mismatch")
        payload = self.grounding_digest_payload
        if grounding.report_ref is None:
            if payload is not None:
                raise ValueError("n7_configured_port_source_grounding_digest_mismatch")
        elif (
            not isinstance(payload, dict)
            or payload.get("candidate_id") != self.candidate_id
            or payload.get("source") != grounding.grounding_source
            or gy_content_hash(payload) != grounding.report_ref
            or (
                grounding.grounding_source == "grounding_unavailable"
                and _n7_exact_wire(payload)
                != _n7_exact_wire(
                    {
                        "candidate_id": self.candidate_id,
                        "issue_codes": grounding.issue_codes,
                        "source": "grounding_unavailable",
                    }
                )
            )
            or (
                grounding.grounding_source == "cgf_firewall"
                and set(payload) != {"candidate_id", "disposition", "source"}
            )
        ):
            raise ValueError("n7_configured_port_source_grounding_digest_mismatch")
        return self


_N7_CONFIGURED_PORT_KIND = "runtime.quality.n7_configured_candidate_port_source"
_N7_CONFIGURED_PORT_SCHEMA = "polisyos.runtime.N7ConfiguredCandidatePortSource"


def _n7_configured_port_inputs(
    source: _N7ConfiguredCandidatePortSource,
) -> list[artifacts.InputRef]:
    inputs = [
        artifacts.input_ref_from_artifact_ref(ref, role=role)
        for role, ref in (
            ("n4_candidate_source", source.n4_source_ref),
            ("cycle_context", source.context_job_ref),
            ("n5_input", source.n5_input_ref),
            ("n5_execution", source.n5_execution_ref),
            ("n5_result", source.n5_result_ref),
        )
        if ref is not None
    ]
    if source.schema_version == "policyos.runtime.n7_configured_candidate_port_source.v3":
        for role, ref in (
            ("model_input_obligation_set", source.model_input_obligation_set_ref),
            ("selected_model_input_obligation", source.model_input_obligation_ref),
            ("model_input_routing_report", source.model_input_routing_report_ref),
        ):
            if ref is None:
                raise ValueError("n7_pre_numerical_source_input_missing")
            inputs.append(artifacts.input_ref_from_artifact_ref(ref, role=role))
    if source.derivation_bundle_ref is not None:
        inputs.append(
            artifacts.input_ref_from_artifact_ref(
                source.derivation_bundle_ref, role="selected_derivation_bundle"
            )
        )
    return inputs


def _n7_configured_port_write_profile(
    source: _N7ConfiguredCandidatePortSource,
) -> tuple[artifacts.PutOptions, canon.CanonSpec]:
    spec = canon.CanonSpec(forbid_floats=False, forbid_nan_inf=True)
    schema_version = {
        "policyos.runtime.n7_configured_candidate_port_source.v1": "1.0",
        "policyos.runtime.n7_configured_candidate_port_source.v2": "2.0",
        "policyos.runtime.n7_configured_candidate_port_source.v3": "3.0",
    }[source.schema_version]
    return (
        artifacts.PutOptions(
            kind=_N7_CONFIGURED_PORT_KIND,
            media_type="application/json",
            schema=artifacts.SchemaInfo(name=_N7_CONFIGURED_PORT_SCHEMA, version=schema_version),
            producer=artifacts.ProducerInfo(
                component="polisyos.runtime.quality.generation_cycle", version="1.0"
            ),
            canon=artifacts.CanonInfo.from_spec(spec),
            inputs=_n7_configured_port_inputs(source),
        ),
        spec,
    )


def _n7_put_configured_candidate_port_source(
    store: ArtifactStore, source: _N7ConfiguredCandidatePortSource
) -> artifacts.ArtifactRef:
    """Persist a producer-replayed configured port capture under the actual CAS scope."""
    if type(source) is not _N7ConfiguredCandidatePortSource:
        raise TypeError("n7_configured_port_source_untyped")
    options, spec = _n7_configured_port_write_profile(source)
    selected = store.put_json(source, options, canon_spec=spec, return_selected_profile=True)
    loaded = _n7_load_configured_candidate_port_source(store, selected)
    if _n7_exact_wire(loaded.model_dump(mode="json")) != _n7_exact_wire(
        source.model_dump(mode="json")
    ):
        raise ValueError("n7_configured_port_source_write_readback_mismatch")
    return selected


def _n7_load_configured_candidate_port_source(
    store: ArtifactStore, ref: artifacts.ArtifactRef
) -> _N7ConfiguredCandidatePortSource:
    """Reopen the exact selected port capture and its complete manifest inputs."""
    from polisyos.core.artifacts import load_core_json_artifact

    if (
        type(ref) is not artifacts.ArtifactRef
        or ref.kind != _N7_CONFIGURED_PORT_KIND
        or ref.media_type != "application/json"
        or ref.manifest_profile_sha256 is None
    ):
        raise ValueError("n7_configured_port_source_ref_invalid")
    manifest = store.get_manifest(ref)
    schema_info = manifest.artifact_schema
    if (
        artifacts.artifact_ref_identity_key(artifacts.artifact_ref_for_manifest(manifest))
        != artifacts.artifact_ref_identity_key(ref)
        or manifest.kind != _N7_CONFIGURED_PORT_KIND
        or manifest.media_type != "application/json"
        or schema_info is None
        or schema_info.name != _N7_CONFIGURED_PORT_SCHEMA
        or schema_info.version not in {"1.0", "2.0", "3.0"}
        or manifest.producer
        != artifacts.ProducerInfo(
            component="polisyos.runtime.quality.generation_cycle", version="1.0"
        )
        or not store.verify(ref).ok
    ):
        raise ValueError("n7_configured_port_source_profile_unverified")
    source = _N7ConfiguredCandidatePortSource.model_validate(load_core_json_artifact(store, ref))
    expected_schema_version = {
        "policyos.runtime.n7_configured_candidate_port_source.v1": "1.0",
        "policyos.runtime.n7_configured_candidate_port_source.v2": "2.0",
        "policyos.runtime.n7_configured_candidate_port_source.v3": "3.0",
    }[source.schema_version]
    if schema_info != artifacts.SchemaInfo(
        name=_N7_CONFIGURED_PORT_SCHEMA, version=expected_schema_version
    ):
        raise ValueError("n7_configured_port_source_version_mismatch")
    options, spec = _n7_configured_port_write_profile(source)
    expected = artifacts.expected_artifact_manifest_for_write(
        artifact_id=ref.artifact_id,
        data=canon.to_canonical_bytes(source, spec),
        opts=options,
        created_at=manifest.created_at,
    )
    if artifacts.artifact_manifest_profile_projection(
        manifest
    ) != artifacts.artifact_manifest_profile_projection(
        expected
    ) or ref.manifest_profile_sha256 != artifacts.artifact_manifest_profile_sha256(expected):
        raise ValueError("n7_configured_port_source_input_lineage_mismatch")
    return source


def _n7_configured_candidate_input_bindings(
    *,
    report: AcquisitionPlannerReport,
    source: _N7ConfiguredCandidatePortSource,
    specs: Sequence[DataRequirementSpec],
    derivation_bundle: N7DerivationBundle | None = None,
) -> tuple[_N7CandidateReportInputBinding, ...]:
    """Classify every report reference occurrence from its actual typed source.

    A hash-shaped text is never enough to select a CAS artifact. Additional
    compiler-declared locators remain declarations; unclassified hashes and
    unsupported VOI inputs refuse until their producer supplies selected views.
    """
    if type(source) is not _N7ConfiguredCandidatePortSource:
        raise ValueError("n7_candidate_report_source_untyped")
    bindings: list[_N7CandidateReportInputBinding] = []
    for record in report.acquisition_records:
        for role, value in (
            ("voi_ranking", record.voi_ranking_ref),
            ("producer_output", record.producer_output_ref),
            ("calibration_feedback", record.calibration_feedback_ref),
        ):
            if not value:
                continue
            source_kind: str | None = None
            if role == "producer_output":
                if (
                    record.requirement_gap_ref == source.source_gap.requirement_gap_id
                    and value == source.source_gap.producer_output_ref
                ):
                    source_kind = "l1_coverage_locator"
                elif any(
                    record.requirement_gap_ref == gap.requirement_gap_id
                    and value == gap.producer_output_ref
                    for gap in source.accompanying_requirement_gaps
                ):
                    source_kind = "grounding_digest"
                elif derivation_bundle is not None and any(
                    record.requirement_gap_ref == gap.requirement_gap_id
                    and value == gap.producer_output_ref
                    for gap in n7_pending_unique_derivation_source_gaps(derivation_bundle)
                ):
                    source_kind = "n7_derivation_source_request"
            if (
                source_kind is None
                and role == "calibration_feedback"
                and value == f"calibration_feedback:{record.gap_id}"
            ):
                source_kind = "planner_generated_locator"
            if source_kind is None and role in {"producer_output", "calibration_feedback"}:
                matching_specs = tuple(
                    spec for spec in specs if spec.requirement_id == record.compiled_requirement_ref
                )
                field = (
                    "producer_output_ref"
                    if role == "producer_output"
                    else "calibration_feedback_ref"
                )
                if (
                    len(matching_specs) == 1
                    and _metadata(_spec_payload(matching_specs[0])).get(field) == value
                    and _artifact_id(value) is None
                ):
                    source_kind = "compiler_declared_locator"
            if source_kind is None:
                raise ValueError("n7_candidate_report_input_source_not_established")
            bindings.append(
                _N7CandidateReportInputBinding(
                    acquisition_id=record.acquisition_id,
                    role=role,
                    value=value,
                    source_kind=source_kind,
                )
            )
    return tuple(bindings)


def _n7_bind_configured_candidate_report(
    *,
    store: ArtifactStore,
    report: AcquisitionPlannerReport,
    port_source_ref: artifacts.ArtifactRef,
) -> AcquisitionPlannerReport:
    """Bind a mixed plan to selected port/compiler inputs before its CAS write."""
    from polisyos.core.artifacts import load_core_json_artifact

    if (
        type(report) is not AcquisitionPlannerReport
        or report.schema_version != ACQUISITION_PLANNER_SCHEMA_VERSION
        or report.candidate_lineage is not None
        or report.planning_context_hash is not None
        or report.planning_binding_hash is not None
    ):
        raise ValueError("n7_candidate_report_binding_input_invalid")
    source = _n7_load_configured_candidate_port_source(store, port_source_ref)
    if source.schema_version == "policyos.runtime.n7_configured_candidate_port_source.v3":
        from polisyos.runtime.quality.n7_input_obligation_source import (
            bind_pre_numerical_candidate_report,
        )

        return bind_pre_numerical_candidate_report(store, report, port_source_ref, source)
    basis = report.requirement_basis_binding
    if basis is None:
        raise ValueError("n7_candidate_report_compiler_not_established")
    if _validate_persisted_data_requirement_compilation_report(
        store=store, binding=basis, require_selected_writer_profile=True
    ):
        raise ValueError("n7_candidate_report_compiler_not_established")
    compilation = DataRequirementCompilationReport.model_validate(
        load_core_json_artifact(store, basis.compiler_report_ref)
    )
    derivation_bundle = (
        _n7_load_derivation_bundle(store, source.derivation_bundle_ref)
        if source.derivation_bundle_ref is not None
        else None
    )
    if not _n7_candidate_n5_l1_planner_records_match(
        source_gap=source.source_gap,
        accompanying_requirement_gaps=source.accompanying_requirement_gaps,
        specs=compilation.specs,
        capability_resolutions=compilation.capability_requirement_resolutions,
        report=report,
        derivation_bundle=derivation_bundle,
    ):
        raise ValueError("n7_candidate_report_producer_replay_mismatch")
    lineage = _N7CandidateReportLineage(
        port_source_ref=port_source_ref,
        bindings=_n7_configured_candidate_input_bindings(
            report=report,
            source=source,
            specs=compilation.specs,
            derivation_bundle=derivation_bundle,
        ),
    )
    return AcquisitionPlannerReport.model_validate(
        {
            **report.model_dump(mode="python"),
            "schema_version": _N7_CONFIGURED_REPORT_SCHEMA,
            "candidate_lineage": lineage,
        }
    )


def _n7_validate_configured_candidate_report_source(
    *, store: ArtifactStore, report: AcquisitionPlannerReport
) -> None:
    """Replay the complete configured-source and compiler report input map."""
    from polisyos.core.artifacts import load_core_json_artifact

    lineage = report.candidate_lineage
    basis = report.requirement_basis_binding
    if (
        type(report) is not AcquisitionPlannerReport
        or report.schema_version != _N7_CONFIGURED_REPORT_SCHEMA
        or lineage is None
    ):
        raise ValueError("n7_candidate_report_source_not_established")
    source = _n7_load_configured_candidate_port_source(store, lineage.port_source_ref)
    if source.schema_version == "policyos.runtime.n7_configured_candidate_port_source.v3":
        from polisyos.runtime.quality.n7_input_obligation_source import (
            validate_pre_numerical_candidate_report,
        )

        validate_pre_numerical_candidate_report(store, report, source)
        return
    if basis is None:
        raise ValueError("n7_candidate_report_source_not_established")
    compiler_issues = _validate_persisted_data_requirement_compilation_report(
        store=store, binding=basis, require_selected_writer_profile=True
    )
    if compiler_issues:
        raise _N7ConfiguredCandidateSourceValidationError(compiler_issues)
    try:
        compilation = DataRequirementCompilationReport.model_validate(
            load_core_json_artifact(store, basis.compiler_report_ref)
        )
    except Exception as exc:
        raise _N7ConfiguredCandidateSourceValidationError(
            ({"code": "n7_compiler_report_readback_failed", "error": str(exc)},)
        ) from exc
    derivation_bundle = (
        _n7_load_derivation_bundle(store, source.derivation_bundle_ref)
        if source.derivation_bundle_ref is not None
        else None
    )
    if report.run_id != f"n7-cycle:{basis.scenario_id}:{source.cycle_index}":
        raise ValueError("n7_candidate_report_source_scope_mismatch")
    legacy_projection = AcquisitionPlannerReport.model_validate(
        {
            **report.model_dump(mode="python", exclude={"candidate_lineage"}),
            "schema_version": ACQUISITION_PLANNER_SCHEMA_VERSION,
        }
    )
    if not _n7_candidate_n5_l1_planner_records_match(
        source_gap=source.source_gap,
        accompanying_requirement_gaps=source.accompanying_requirement_gaps,
        specs=compilation.specs,
        capability_resolutions=compilation.capability_requirement_resolutions,
        report=legacy_projection,
        derivation_bundle=derivation_bundle,
    ) or lineage.bindings != _n7_configured_candidate_input_bindings(
        report=legacy_projection,
        source=source,
        specs=compilation.specs,
        derivation_bundle=derivation_bundle,
    ):
        raise ValueError("n7_candidate_report_source_replay_mismatch")


def _n7_verify_configured_candidate_report_cycle(
    *,
    artifact_store: ArtifactStore,
    control_store: object,
    report: AcquisitionPlannerReport,
    report_ref: artifacts.ArtifactRef,
    generation_run: object,
    source_cycle: object,
    tenant_id: str,
    cell_id: str,
    run_id: str,
    source_job_id: str,
    design_problem_ref: str,
) -> _N7ConfiguredCandidatePortSource:
    """Join a selected report to its independently reopened candidate N4/N5 cycle.

    The caller must first establish the selected run/action owner. This read-only
    join does not establish present catalog currentness, absence or admission.
    """
    from polisyos.runtime.quality.acquisition_evaluation import (
        resolve_selected_acquisition_evaluation_parts,
    )
    from polisyos.runtime.quality.generation_cycle import GenerationCycleRecord, GenerationCycleRun

    if (
        type(generation_run) is not GenerationCycleRun
        or type(source_cycle) is not GenerationCycleRecord
        or report.candidate_lineage is None
    ):
        raise ValueError("n7_candidate_report_selected_cycle_mismatch")
    pre_numerical = (
        report.candidate_lineage.schema_version == "policyos.runtime.n7_candidate_report_lineage.v2"
    )
    selected_report_ref = (
        source_cycle.model_input_acquisition_report_ref
        if pre_numerical
        else source_cycle.acquisition_routing_report_ref
    )
    if (
        selected_report_ref is None
        or artifacts.artifact_ref_identity_key(selected_report_ref)
        != artifacts.artifact_ref_identity_key(report_ref)
        or (
            not pre_numerical
            and (
                source_cycle.acquisition_routing_report is None
                or _canonical_model_bytes(source_cycle.acquisition_routing_report)
                != _canonical_model_bytes(report)
            )
        )
        or _validate_persisted_planner_report(store=artifact_store, ref=report_ref, report=report)
    ):
        raise ValueError("n7_candidate_report_selected_cycle_mismatch")
    selected_cycles = tuple(
        cycle for cycle in generation_run.cycles if cycle.cycle_index == source_cycle.cycle_index
    )
    if len(selected_cycles) != 1 or _n7_exact_wire(
        selected_cycles[0].model_dump(mode="json")
    ) != _n7_exact_wire(source_cycle.model_dump(mode="json")):
        raise ValueError("n7_candidate_report_cycle_not_selected_in_run")
    source = _n7_load_configured_candidate_port_source(
        artifact_store, report.candidate_lineage.port_source_ref
    )
    if source.schema_version == "policyos.runtime.n7_configured_candidate_port_source.v3":
        from polisyos.runtime.quality.n7_input_obligation_source import (
            verify_pre_numerical_candidate_report_cycle,
        )

        verify_pre_numerical_candidate_report_cycle(
            store=artifact_store,
            source=source,
            report=report,
            generation_run=generation_run,
            source_cycle=source_cycle,
            tenant_id=tenant_id,
            cell_id=cell_id,
            run_id=run_id,
            source_job_id=source_job_id,
            design_problem_ref=design_problem_ref,
        )
        return source
    acquisition_request = source_cycle.revision_request.strategy_payload.get("acquisition_request")
    if source.derivation_bundle_ref is not None:
        if not isinstance(acquisition_request, Mapping):
            raise ValueError("n7_candidate_report_derivation_request_missing")
        request_bundle_ref, _ = _n7_derivation_bundle_from_request(
            artifact_store, acquisition_request
        )
        if request_bundle_ref is None or artifacts.artifact_ref_identity_key(
            request_bundle_ref
        ) != artifacts.artifact_ref_identity_key(source.derivation_bundle_ref):
            raise ValueError("n7_candidate_report_derivation_request_mismatch")
    elif isinstance(acquisition_request, Mapping) and {
        "n7_derivation_bundle_ref",
        "n7_derivation_bundle",
    }.intersection(acquisition_request):
        raise ValueError("n7_candidate_report_derivation_source_missing")
    actual = resolve_selected_acquisition_evaluation_parts(
        artifact_store=artifact_store,
        control_store=control_store,
        tenant_id=tenant_id,
        cell_id=cell_id,
        run_id=run_id,
        generation_run=generation_run,
        source_cycle=source_cycle,
        design_problem_ref=design_problem_ref,
    )
    if (
        (source.tenant_id, source.cell_id, source.run_id, source.source_job_id)
        != (tenant_id, cell_id, run_id, source_job_id)
        or source.source_job_id != actual.source.job_id
        or source.source_generation_run_id != generation_run.run_id
        or source.cycle_index != source_cycle.cycle_index
        or source.candidate_id != source_cycle.selected_candidate_ref
        or source.candidate_content_hash != source_cycle.selected_candidate_content_hash
        or source.design_problem_basis_ref
        != (source_cycle.design_problem_basis_ref or source_cycle.design_problem_ref)
        or _n7_exact_wire(source.grounding_observation)
        != _n7_exact_wire(source_cycle.grounding.model_dump(mode="json"))
        or _n7_exact_wire(source.value_observation)
        != _n7_exact_wire(source_cycle.value_port.model_dump(mode="json"))
        or any(
            artifacts.artifact_ref_identity_key(left) != artifacts.artifact_ref_identity_key(right)
            for left, right in (
                (source.n4_source_ref, actual.selected.n4_source_ref),
                (source.context_job_ref, actual.selected.context_job_ref),
                (source.n5_input_ref, actual.selected.n5_input_ref),
                (source.n5_execution_ref, actual.selected.n5_execution_ref),
                (source.n5_result_ref, actual.selected.n5_result_ref),
            )
        )
    ):
        raise ValueError("n7_candidate_report_source_owner_mismatch")
    if source.grounding_observation.get("grounding_source") == "cgf_firewall":
        # The configured N4/V5 reader does not yet retain the actual full CGF
        # disposition input. A self-consistent preimage is not its owner proof.
        raise ValueError("n7_candidate_report_cgf_source_not_established")
    return source


def _n7_configured_candidate_report_write_profile(
    report: AcquisitionPlannerReport,
) -> tuple[artifacts.PutOptions, canon.CanonSpec]:
    spec = canon.CanonSpec(forbid_floats=False, exclude_none=False)
    return (
        artifacts.PutOptions(
            kind=ACQUISITION_PLANNER_KIND,
            media_type="application/json",
            schema=artifacts.SchemaInfo(name=ACQUISITION_PLANNER_SCHEMA_NAME, version="2.0"),
            producer=artifacts.ProducerInfo(
                component="polisyos.runtime.quality.acquisition_planner", version="2.0"
            ),
            canon=artifacts.CanonInfo.from_spec(spec),
            inputs=acquisition_report_inputs(report),
        ),
        spec,
    )


class _N7CandidateCycleCheckpoint(BaseModel):
    """Actual pre-dispatch cycle tied to its earlier selected port output."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    schema_version: Literal["policyos.runtime.n7_candidate_cycle_checkpoint.v1"] = (
        "policyos.runtime.n7_candidate_cycle_checkpoint.v1"
    )
    authority_purpose: Literal["recorded_candidate_routing_only"] = (
        "recorded_candidate_routing_only"
    )
    source_ref: artifacts.ArtifactRef
    source_run_id: str = Field(min_length=1)
    cycle_index: int = Field(ge=0)
    cycle: dict[str, Any]


_N7_CANDIDATE_PORT_KIND = "runtime.quality.n7_candidate_port_source"
_N7_CANDIDATE_PORT_SCHEMA = "polisyos.runtime.N7CandidatePortSource"
_N7_CANDIDATE_CYCLE_KIND = "runtime.quality.n7_candidate_cycle_checkpoint"
_N7_CANDIDATE_CYCLE_SCHEMA = "polisyos.runtime.N7CandidateCycleCheckpoint"


@dataclass(frozen=True, slots=True)
class _N7CandidateCurrentSelection:
    """Exact actual engine outputs selected during the current candidate run."""

    checkpoint_ref: artifacts.ArtifactRef
    source_ref: artifacts.ArtifactRef
    source_wire: bytes
    cycle_wire: bytes


_N7_CURRENT_CANDIDATE_SOURCE: ContextVar[_N7CandidateCurrentSelection | None] = ContextVar(
    "n7_current_candidate_source", default=None
)


@contextmanager
def _n7_candidate_source_selection(
    selection: _N7CandidateCurrentSelection | None,
) -> Iterator[None]:
    """Bind real engine outputs for comparison, not as an action permission."""
    token = _N7_CURRENT_CANDIDATE_SOURCE.set(selection)
    try:
        yield
    finally:
        _N7_CURRENT_CANDIDATE_SOURCE.reset(token)


def _n7_exact_wire(value: object) -> bytes:
    return canon.to_canonical_bytes(
        value, canon.CanonSpec(forbid_floats=False, forbid_nan_inf=True)
    )


def _n7_put_candidate_source(
    store: ArtifactStore,
    source: _N7CandidatePortSource | _N7CandidateCycleCheckpoint,
) -> artifacts.ArtifactRef:
    """Use the actual Core CAS writer; this capture has no protected authority."""
    if type(source) is _N7CandidatePortSource:
        kind, schema, inputs = _N7_CANDIDATE_PORT_KIND, _N7_CANDIDATE_PORT_SCHEMA, []
    elif type(source) is _N7CandidateCycleCheckpoint:
        kind, schema = _N7_CANDIDATE_CYCLE_KIND, _N7_CANDIDATE_CYCLE_SCHEMA
        inputs = [artifacts.input_ref_from_artifact_ref(source.source_ref, role="port_source")]
    else:
        raise TypeError("n7_candidate_source_untyped")
    ref = store.put_json(
        source,
        artifacts.PutOptions(
            kind=kind,
            media_type="application/json",
            schema=artifacts.SchemaInfo(name=schema, version="1.0"),
            producer=artifacts.ProducerInfo(
                component="polisyos.runtime.quality.generation_cycle", version="1.0"
            ),
            inputs=inputs,
        ),
        canon_spec=canon.CanonSpec(forbid_floats=False, forbid_nan_inf=True),
        return_selected_profile=True,
    )
    loaded = _n7_load_candidate_source(store, ref, source_type=type(source))
    if _n7_exact_wire(loaded.model_dump(mode="json")) != _n7_exact_wire(
        source.model_dump(mode="json")
    ):
        raise ValueError("n7_candidate_source_write_readback_mismatch")
    return ref


def _n7_load_candidate_source(
    store: ArtifactStore,
    ref: artifacts.ArtifactRef,
    *,
    source_type: type[_N7CandidatePortSource] | type[_N7CandidateCycleCheckpoint],
) -> _N7CandidatePortSource | _N7CandidateCycleCheckpoint:
    """Reopen the exact selected profile and, for a cycle, its input edge."""
    from polisyos.core.artifacts import load_core_json_artifact

    if source_type is _N7CandidatePortSource:
        kind, schema = _N7_CANDIDATE_PORT_KIND, _N7_CANDIDATE_PORT_SCHEMA
    elif source_type is _N7CandidateCycleCheckpoint:
        kind, schema = _N7_CANDIDATE_CYCLE_KIND, _N7_CANDIDATE_CYCLE_SCHEMA
    else:
        raise ValueError("n7_candidate_source_kind_unsupported")
    if (
        type(ref) is not artifacts.ArtifactRef
        or ref.kind != kind
        or ref.media_type != "application/json"
        or ref.manifest_profile_sha256 is None
    ):
        raise ValueError("n7_candidate_source_ref_invalid")
    manifest = store.get_manifest(ref)
    schema_info = manifest.artifact_schema
    if (
        artifacts.artifact_ref_identity_key(artifacts.artifact_ref_for_manifest(manifest))
        != artifacts.artifact_ref_identity_key(ref)
        or manifest.kind != kind
        or manifest.media_type != "application/json"
        or schema_info is None
        or schema_info.name != schema
        or schema_info.version != "1.0"
        or manifest.producer is None
        or manifest.producer.component != "polisyos.runtime.quality.generation_cycle"
        or manifest.producer.version != "1.0"
        or not store.verify(ref).ok
    ):
        raise ValueError("n7_candidate_source_profile_unverified")
    source = source_type.model_validate(load_core_json_artifact(store, ref))
    expected_inputs = (
        []
        if type(source) is _N7CandidatePortSource
        else [artifacts.input_ref_from_artifact_ref(source.source_ref, role="port_source")]
    )
    if list(manifest.inputs) != expected_inputs:
        raise ValueError("n7_candidate_source_input_lineage_mismatch")
    return source


def _n7_validate_candidate_checkpoint(
    *,
    store: ArtifactStore,
    checkpoint_ref: artifacts.ArtifactRef,
    request: Mapping[str, Any],
    run_id: str,
    problem: DesignProblem,
    specs: Sequence[BaseModel | Mapping[str, Any]],
    capability_resolutions: Sequence[CapabilityRequirementResolution] | None,
    report: AcquisitionPlannerReport,
    require_current: bool = True,
) -> AcquisitionRequirementGap:
    """Reconcile two independently emitted candidate-stage and cycle artifacts.

    These fixture artifacts authenticate no institution and are never live WDI
    permission. Each input comes from the actual generation engine path; the
    consumer still reopens the selected artifacts and checks their whole join.
    """
    from polisyos.data_requirement import DataRequirementSpec
    from polisyos.pdc import gy_content_hash
    from polisyos.runtime.quality.design_problem import DesignProblem as RuntimeDesignProblem
    from polisyos.runtime.quality.intervention_atom_binding import InterventionAtomBinding

    checkpoint = _n7_load_candidate_source(
        store,
        checkpoint_ref,
        source_type=_N7CandidateCycleCheckpoint,
    )
    if type(checkpoint) is not _N7CandidateCycleCheckpoint:
        raise ValueError("n7_candidate_checkpoint_untyped")
    source = _n7_load_candidate_source(
        store, checkpoint.source_ref, source_type=_N7CandidatePortSource
    )
    if type(source) is not _N7CandidatePortSource:
        raise ValueError("n7_candidate_port_source_untyped")
    if require_current:
        selected = _N7_CURRENT_CANDIDATE_SOURCE.get()
        if (
            selected is None
            or artifacts.artifact_ref_identity_key(selected.checkpoint_ref)
            != artifacts.artifact_ref_identity_key(checkpoint_ref)
            or artifacts.artifact_ref_identity_key(selected.source_ref)
            != artifacts.artifact_ref_identity_key(checkpoint.source_ref)
            or selected.source_wire != _n7_exact_wire(source.model_dump(mode="json"))
            or selected.cycle_wire != _n7_exact_wire(checkpoint.cycle)
        ):
            raise ValueError("n7_candidate_current_producer_selection_mismatch")
    candidate = InterventionAtomBinding.model_validate(source.candidate_atom)
    problem_input = RuntimeDesignProblem.model_validate(source.design_problem)
    problem_ref = gy_content_hash(problem.model_dump(mode="json"))
    gap = AcquisitionRequirementGap.model_validate(source.source_gap.model_dump(mode="json"))
    binding = gap.metadata.get("candidate_binding")
    if (
        not isinstance(binding, Mapping)
        or source.source_run_id != checkpoint.source_run_id
        or source.cycle_index != checkpoint.cycle_index
        or source.candidate_id != binding.get("candidate_id")
        or candidate.content_hash != binding.get("candidate_content_hash")
        or candidate.problem_frame_ref != problem_ref
        or binding.get("design_problem_ref") != problem_ref
        or _n7_exact_wire(problem_input.model_dump(mode="json"))
        != _n7_exact_wire(problem.model_dump(mode="json"))
    ):
        raise ValueError("n7_candidate_source_subject_mismatch")
    cycle = checkpoint.cycle
    stable_subject = cycle.get("design_problem_ref")
    if (
        not isinstance(stable_subject, str)
        or re.fullmatch(r"sha256:[0-9a-f]{64}", stable_subject) is None
        or source.source_run_id != f"generation_cycle_{stable_subject.removeprefix('sha256:')[:16]}"
    ):
        raise ValueError("n7_candidate_source_run_mismatch")
    source_ground = source.grounding_observation
    source_value = source.value_observation
    request_in_cycle = (
        cycle.get("revision_request", {}).get("strategy_payload", {}).get("acquisition_request")
    )
    source_join_rule = (
        request_in_cycle.get("n7_source_join_rule", _N7_SOURCE_JOIN_RULE)
        if isinstance(request_in_cycle, Mapping)
        else None
    )
    if source_join_rule not in _N7_SOURCE_JOIN_RULES:
        raise ValueError("n7_candidate_source_rule_unsupported")
    expected_request = (
        {
            **request_in_cycle,
            "cycle_index": checkpoint.cycle_index,
            "n7_source_join_rule": source_join_rule,
            "n7_candidate_source_ref": checkpoint_ref.model_dump(mode="json"),
        }
        if isinstance(request_in_cycle, Mapping)
        else None
    )
    if (
        cycle.get("cycle_index") != source.cycle_index
        or cycle.get("selected_candidate_ref") != source.candidate_id
        or cycle.get("selected_candidate_content_hash") != candidate.content_hash
        or (cycle.get("design_problem_basis_ref") or cycle.get("design_problem_ref")) != problem_ref
        or cycle.get("terminal_kind") != "acquisition_required"
        or _n7_exact_wire(cycle.get("grounding")) != _n7_exact_wire(source_ground)
        or _n7_exact_wire(cycle.get("value_port")) != _n7_exact_wire(source_value)
        or expected_request is None
        or _n7_exact_wire(dict(request)) != _n7_exact_wire(expected_request)
        or _n7_exact_wire(request_in_cycle.get("requirement_gap"))
        != _n7_exact_wire(gap.model_dump(mode="json"))
    ):
        raise ValueError("n7_candidate_source_cycle_mismatch")
    ground_gap = source_ground.get("acquisition_requirement")
    value_gap = source_value.get("acquisition_requirement")
    mixed_rule = source_join_rule == _N7_CANDIDATE_N5_L1_OBLIGATIONS_RULE
    if source_value.get("candidate_n5_l1_routing") is not None and not mixed_rule:
        raise ValueError("n7_candidate_source_rule_mismatch")
    accompanying: tuple[AcquisitionRequirementGap, ...] = ()
    derivation_bundle: N7DerivationBundle | None = None
    if mixed_rule:
        # The cycle owner validates the selected N4/context/N5 references and
        # reconstructs COV from the actual grounding fields. The request's
        # ordered list is not an independent source of these obligations.
        from polisyos.runtime.quality.generation_cycle import (
            GenerationCycleRecord,
            _n7_cycle_source_gap,
        )

        try:
            selected_cycle = GenerationCycleRecord.model_validate(cycle)
            observed_gap, refusal = _n7_cycle_source_gap(
                problem,
                cycle=selected_cycle,
                acquisition_request=request_in_cycle,
            )
            raw_companions = request_in_cycle.get("accompanying_requirement_gaps")
            if not isinstance(raw_companions, list):
                raise ValueError("n7_candidate_source_companions_untyped")
            accompanying = tuple(
                AcquisitionRequirementGap.model_validate(item) for item in raw_companions
            )
            _, derivation_bundle = _n7_derivation_bundle_from_request(store, request_in_cycle)
        except (TypeError, ValueError) as exc:
            raise ValueError("n7_candidate_source_port_mismatch") from exc
        if (
            refusal is not None
            or observed_gap is None
            or _n7_exact_wire(observed_gap.model_dump(mode="json"))
            != _n7_exact_wire(gap.model_dump(mode="json"))
            or request_in_cycle.get("driver") != "acquire_data:value_panel_data_missing"
        ):
            raise ValueError("n7_candidate_source_port_mismatch")
    else:
        observed_gap = ground_gap if ground_gap is not None else value_gap
        source_issues = (
            *source_ground.get("issue_codes", ()),
            *source_value.get("authority_blockers", ()),
        )
        if (
            _n7_exact_wire(observed_gap) != _n7_exact_wire(gap.model_dump(mode="json"))
            or request_in_cycle.get("driver") not in source_issues
        ):
            raise ValueError("n7_candidate_source_port_mismatch")
    if run_id != f"n7-cycle:{problem.design_problem_id}:{checkpoint.cycle_index}":
        raise ValueError("n7_candidate_source_port_mismatch")
    from polisyos.core.artifacts import load_core_json_artifact

    basis = report.requirement_basis_binding
    if basis is None or _validate_persisted_data_requirement_compilation_report(
        store=store,
        binding=basis,
        require_selected_writer_profile=source_join_rule
        in {_N7_SOURCE_DESCRIPTOR_JOIN_RULE, _N7_CANDIDATE_N5_L1_OBLIGATIONS_RULE},
    ):
        raise ValueError("n7_candidate_source_compiler_basis_missing")
    compiler_report = DataRequirementCompilationReport.model_validate(
        load_core_json_artifact(store, basis.compiler_report_ref)
    )
    typed_specs = tuple(DataRequirementSpec.model_validate(_spec_payload(spec)) for spec in specs)
    records_match = (
        _n7_candidate_n5_l1_planner_records_match(
            source_gap=gap,
            accompanying_requirement_gaps=accompanying,
            specs=compiler_report.specs,
            capability_resolutions=compiler_report.capability_requirement_resolutions,
            report=report,
            derivation_bundle=derivation_bundle,
        )
        if mixed_rule
        else _n7_planner_join_records_match(
            source_gap=gap,
            specs=compiler_report.specs,
            capability_resolutions=compiler_report.capability_requirement_resolutions,
            report=report,
            require_descriptor_join=source_join_rule == _N7_SOURCE_DESCRIPTOR_JOIN_RULE,
        )
    )
    if (
        compiler_report.scenario_id != problem.design_problem_id
        or _n7_exact_wire([spec.model_dump(mode="json") for spec in compiler_report.specs])
        != _n7_exact_wire([spec.model_dump(mode="json") for spec in typed_specs])
        or compiler_report.capability_requirement_resolutions != capability_resolutions
        or not records_match
    ):
        raise ValueError("n7_candidate_source_compiler_projection_mismatch")
    return gap


def l1_variable_availability_requirement_gap(
    *,
    candidate_id: str,
    candidate_content_hash: str,
    design_problem_ref: str,
    availability: object,
    authority_level: AuthorityLevel | str,
) -> AcquisitionRequirementGap:
    """Route one exact unavailable L1 canonical variable through N7.

    The L1 availability owner remains authoritative for the measured absence;
    this bridge is authoritative only for routing that absence. It cannot
    satisfy the requirement or mint a producer artifact.
    """

    from polisyos.runtime.quality.data_state_substrate import (
        L1VariableAvailability,
    )

    verified = (
        availability
        if isinstance(availability, L1VariableAvailability)
        else L1VariableAvailability.model_validate(availability)
    )
    verified = L1VariableAvailability.model_validate(verified.model_dump(mode="python"))
    if verified.status != "unavailable":
        raise ValueError("l1_variable_is_not_an_acquisition_gap")
    level = (
        authority_level
        if isinstance(authority_level, AuthorityLevel)
        else AuthorityLevel(str(authority_level))
    )
    availability_payload = verified.model_dump(mode="json")
    availability_content_hash = _stable_content_hash(availability_payload)
    binding = _L1VariableCandidateBinding(
        candidate_id=candidate_id,
        candidate_content_hash=candidate_content_hash,
        design_problem_ref=design_problem_ref,
    )
    identity = _stable_content_hash(
        {
            **binding.model_dump(mode="json"),
            "variable_id": verified.variable_id,
        }
    ).removeprefix("sha256:")[:16]
    compiled_ref = f"runtime-requirement:l1-variable-availability:{identity}:v1"
    metadata = _L1VariableAvailabilityGapMetadata(
        schema_version="policyos.runtime.l1_variable_availability_gap.v1",
        source="l1_dcat_variable_availability",
        authority_purpose="routing_only",
        satisfaction_status="unsatisfied",
        authority_level=level,
        candidate_binding=binding,
        availability=_L1VariableAvailabilityEvidence(
            **availability_payload,
            availability_content_hash=availability_content_hash,
        ),
    )
    return AcquisitionRequirementGap(
        requirement_gap_id=(
            f"requirement-gap:data_requirement:l1-variable-availability:{identity}"
        ),
        requirement_family=RequirementGapFamily.DATA,
        compiled_requirement_ref=compiled_ref,
        requirement_schema_version=("policyos.runtime.l1_variable_availability_gap.v1"),
        gap_type=AcquisitionGapType.DATA_SNAPSHOT_RELEASE,
        claim_ref=f"value-claim:{candidate_id}",
        scenario_requirement_refs=(
            design_problem_ref,
            verified.coverage_ref,
        ),
        missing_requirement_fields=(f"canonical_variable_observations:{verified.variable_id}",),
        authority_level=level,
        mandatory_gate_state=(
            MandatoryGateState.NONE
            if level is AuthorityLevel.RESEARCH
            else MandatoryGateState.NON_OVERRIDABLE
        ),
        mandatory_gate_refs=(compiled_ref,),
        limitation_permitted=False,
        decision_owner_ref="polisyos.runtime.quality.acquisition_planner",
        producer_output_ref=verified.coverage_ref,
        metadata=metadata.model_dump(mode="json"),
    )


def grounding_coverage_requirement_gap(
    *,
    candidate_id: str,
    candidate_content_hash: str,
    design_problem_ref: str,
    issue_codes: Sequence[str],
    evidence_refs: Sequence[str],
    authority_level: AuthorityLevel | str,
    grounding_report_ref: str,
) -> AcquisitionRequirementGap:
    """Route one unresolved CGF relation/lever demand through canonical N7."""

    level = (
        authority_level
        if isinstance(authority_level, AuthorityLevel)
        else AuthorityLevel(str(authority_level))
    )
    binding = _GroundingCoverageCandidateBinding(
        candidate_id=candidate_id,
        candidate_content_hash=candidate_content_hash,
        design_problem_ref=design_problem_ref,
    )
    normalized_issues = tuple(dict.fromkeys(str(item) for item in issue_codes if str(item)))
    normalized_evidence = tuple(dict.fromkeys(str(item) for item in evidence_refs if str(item)))
    metadata = _GroundingCoverageGapMetadata(
        schema_version=_GROUNDING_COVERAGE_SCHEMA_VERSION,
        source=_GROUNDING_COVERAGE_SOURCE,
        acquisition_family=AcquisitionFamily.COV.value,
        authority_purpose="routing_only",
        satisfaction_status="unsatisfied",
        authority_level=level,
        candidate_binding=binding,
        issue_codes=normalized_issues,
        evidence_refs=normalized_evidence,
        grounding_report_ref=grounding_report_ref,
    )
    identity = _stable_content_hash(
        {
            "candidate_binding": binding.model_dump(mode="json"),
            "issue_codes": normalized_issues,
            "evidence_refs": normalized_evidence,
            "grounding_report_ref": grounding_report_ref,
        }
    ).removeprefix("sha256:")[:16]
    compiled_ref = f"runtime-requirement:grounding-coverage:{identity}:v1"
    return AcquisitionRequirementGap(
        requirement_gap_id=(f"requirement-gap:data_requirement:grounding-coverage:{identity}"),
        requirement_family=RequirementGapFamily.DATA,
        compiled_requirement_ref=compiled_ref,
        requirement_schema_version=_GROUNDING_COVERAGE_SCHEMA_VERSION,
        gap_type=AcquisitionGapType.DATA_SNAPSHOT_RELEASE,
        claim_ref=f"grounding-claim:{candidate_id}",
        scenario_requirement_refs=(
            design_problem_ref,
            grounding_report_ref,
            *normalized_evidence,
        ),
        missing_requirement_fields=(f"grounding_relation_or_owner_lever:{candidate_id}",),
        authority_level=level,
        mandatory_gate_state=(
            MandatoryGateState.NONE
            if level is AuthorityLevel.RESEARCH
            else MandatoryGateState.NON_OVERRIDABLE
        ),
        mandatory_gate_refs=(compiled_ref,),
        limitation_permitted=False,
        decision_owner_ref="polisyos.runtime.quality.acquisition_planner",
        producer_output_ref=grounding_report_ref,
        metadata=metadata.model_dump(mode="json"),
    )


def value_input_world_knowledge_requirement_gap(
    *,
    claim_ref: str,
) -> AcquisitionRequirementGap:
    """Build the unsatisfied N8 value-input world-knowledge acquisition gap.

    The returned record routes one disjunctive requirement through the existing
    N7 planner: either an owner-derived rollout assignment or a certified SKG
    identity bridge may satisfy it later. The committed Fork-B census is bound
    as costing and provenance evidence only; neither its presence nor this gap
    record is evidence that either alternative has been acquired.

    Args:
        claim_ref: Claim whose value solve is blocked on missing world knowledge.

    Returns:
        One production, non-overridable ``AcquisitionRequirementGap`` in the
        ``ID`` acquisition family, with both alternatives still unsatisfied.
    """

    metadata = _ValueInputWorldKnowledgeGapMetadata(
        schema_version=_VALUE_INPUT_WORLD_KNOWLEDGE_SCHEMA_VERSION,
        source=_VALUE_INPUT_WORLD_KNOWLEDGE_SOURCE,
        acquisition_family=AcquisitionFamily.ID.value,
        authority_purpose="routing_only",
        requirement=_ValueInputWorldKnowledgeAnyOf(
            operator="any_of",
            alternatives=tuple(
                _ValueInputWorldKnowledgeAlternative(
                    alternative_id=alternative,
                    satisfaction_status="unsatisfied",
                )
                for alternative in _VALUE_INPUT_WORLD_KNOWLEDGE_ALTERNATIVES
            ),
        ),
        satisfaction_status="unsatisfied",
        census_evidence=_ValueInputWorldKnowledgeCensusEvidence(
            artifact_ref=_VALUE_INPUT_WORLD_KNOWLEDGE_CENSUS_REF,
            content_hash=_VALUE_INPUT_WORLD_KNOWLEDGE_CENSUS_HASH,
            authority_purpose="costing_and_provenance_only",
        ),
    )
    return AcquisitionRequirementGap(
        requirement_gap_id=_VALUE_INPUT_WORLD_KNOWLEDGE_GAP_ID,
        requirement_family=RequirementGapFamily.DATA,
        compiled_requirement_ref=_VALUE_INPUT_WORLD_KNOWLEDGE_COMPILED_REF,
        requirement_schema_version=_VALUE_INPUT_WORLD_KNOWLEDGE_SCHEMA_VERSION,
        gap_type=AcquisitionGapType.DATA_SNAPSHOT_RELEASE,
        claim_ref=claim_ref,
        scenario_requirement_refs=(
            _VALUE_INPUT_WORLD_KNOWLEDGE_COMPILED_REF,
            _VALUE_INPUT_WORLD_KNOWLEDGE_CENSUS_REF,
        ),
        missing_requirement_fields=(
            "world_knowledge:any_of(owner_rollout_assignment,certified_skg_identity_bridge)",
        ),
        authority_level=AuthorityLevel.PRODUCTION,
        mandatory_gate_state=MandatoryGateState.NON_OVERRIDABLE,
        mandatory_gate_refs=(_VALUE_INPUT_WORLD_KNOWLEDGE_COMPILED_REF,),
        limitation_permitted=False,
        decision_owner_ref="polisyos.runtime.quality.acquisition_planner",
        metadata=metadata.model_dump(mode="json"),
    )


def acquisition_gaps_from_capability_failure_modes(
    failure_modes: Sequence[BaseModel | Mapping[str, Any]],
    *,
    claim_ref: str | None = None,
) -> tuple[AcquisitionGap, ...]:
    """Convert capability graph failure nodes into acquisition planner gaps.

    Args:
        failure_modes: Phase 6 ``FailureModeNode`` records from the capability
            index or equivalent mappings.
        claim_ref: Optional claim reference to attach to each acquisition gap.

    Returns:
        Planner-native gaps preserving construct, failure-node, and strategy
        refs in metadata. These gaps remain acquisition routing signals; they do
        not satisfy evidence slots.
    """

    from polisyos.runtime.quality.capability_index import FailureModeNode

    gaps: list[AcquisitionGap] = []
    for item in failure_modes:
        node = item if isinstance(item, FailureModeNode) else FailureModeNode.model_validate(item)
        authority_level = _authority_level_from_capability_posture(node.authority_posture)
        gaps.append(
            AcquisitionGap(
                gap_id=node.failure_id,
                gap_type=_capability_failure_gap_type(node.gap_type, node.status),
                claim_ref=claim_ref or f"claim:{node.construct_id}",
                scenario_requirement_refs=(
                    node.failure_id,
                    f"construct:{node.construct_id}",
                    *node.acquisition_strategy_refs,
                ),
                requirement_gap_ref=node.failure_id,
                requirement_family="capability_failure_mode",
                compiled_requirement_ref=f"construct:{node.construct_id}",
                requirement_schema_version=node.schema_version,
                missing_requirement_fields=(
                    f"construct:{node.construct_id}",
                    f"failure_mode:{node.status}",
                    f"gap_type:{node.gap_type}",
                ),
                authority_level=authority_level,
                mandatory_gate_state=_capability_failure_gate_state(node, authority_level),
                mandatory_gate_refs=(node.failure_id,),
                limitation_permitted=False,
                decision_owner_ref=node.producer_owner or node.owner,
                metadata={
                    "source": "capability_failure_mode",
                    "capability_failure_mode_ref": node.failure_id,
                    "construct": node.construct_id,
                    "domain": list(node.domain),
                    "status": node.status,
                    "gap_type": node.gap_type,
                    "acquisition_strategy_refs": list(node.acquisition_strategy_refs),
                },
            )
        )
    return tuple(gaps)


def _capability_requirement_resolution_gap(
    resolution: CapabilityRequirementResolution,
    *,
    occurrence: int,
) -> AcquisitionRequirementGap:
    """Route a required construct that lacks a compiled data-family projection."""

    binding = resolution.binding
    authority_level = (
        _authority_level_from_capability_posture(binding.authority_level)
        if binding is not None
        else AuthorityLevel.RESEARCH
    )
    missing_fields = ["compiled_data_requirement_spec_missing"]
    if binding is None:
        missing_fields.append("capability_resolution_not_established")
    elif binding.status.startswith("blocked_"):
        missing_fields.append(f"capability_resolution:{binding.status}")
    query = resolution.query
    compiled_ref = query.requirement_id
    gap_prefix = _requirement_gap_id(family=RequirementGapFamily.DATA, requirement_id=compiled_ref)
    gap_id = f"{gap_prefix}:resolution:{occurrence}"
    return AcquisitionRequirementGap(
        requirement_gap_id=gap_id,
        requirement_family=RequirementGapFamily.DATA,
        compiled_requirement_ref=compiled_ref,
        requirement_schema_version=resolution.schema_version,
        gap_type=AcquisitionGapType.SCENARIO_SOURCE_FAMILY,
        claim_ref=f"unbound-claim:{compiled_ref}",
        scenario_requirement_refs=(compiled_ref, f"construct:{query.construct}"),
        missing_requirement_fields=tuple(missing_fields),
        capability_requirement_resolutions=(resolution,),
        authority_level=authority_level,
        mandatory_gate_state=MandatoryGateState.NON_OVERRIDABLE,
        limitation_permitted=False,
        decision_owner_ref="polisyos.runtime.quality.acquisition_planner",
        metadata={
            "source": "data_requirement_capability_resolution",
            "authority_purpose": "routing_only",
            "scope_profile_id": resolution.scope_profile_id,
            "resolution_state": resolution.state,
        },
    )


def _data_requirement_gap(payload: Mapping[str, Any]) -> AcquisitionRequirementGap:
    requirement_id = _requirement_id(payload)
    required_families = _text_tuple(payload.get("required_data_families"))
    mandatory_facets = _text_tuple(payload.get("mandatory_facets"))
    authority_level = _authority_level_from_spec(payload)
    return _compiled_requirement_gap(
        family=RequirementGapFamily.DATA,
        payload=payload,
        requirement_id=requirement_id,
        claim_ref=_claim_ref(payload),
        gap_type=_gap_type_from_payload(
            payload,
            default=AcquisitionGapType.SCENARIO_SOURCE_FAMILY,
        ),
        authority_level=authority_level,
        mandatory_gate_state=_gate_state_from_payload(
            payload,
            default=(
                MandatoryGateState.NON_OVERRIDABLE
                if authority_level is not AuthorityLevel.RESEARCH
                else MandatoryGateState.NONE
            ),
        ),
        limitation_permitted=_limitation_permitted_from_payload(
            payload,
            default=_optional_text(payload.get("transformation_tolerance"))
            == "proxy_with_limitation",
        ),
        scenario_requirement_refs=(requirement_id, *required_families),
        missing_requirement_fields=(
            *(f"required_data_family:{family}" for family in required_families),
            *(f"mandatory_facet:{facet}" for facet in mandatory_facets),
        ),
    )


def _legal_authority_requirement_gap(
    payload: Mapping[str, Any],
) -> AcquisitionRequirementGap:
    requirement_id = _requirement_id(payload)
    authority_types = _text_tuple(payload.get("authority_types"))
    instrument_classes = _text_tuple(payload.get("required_instrument_classes"))
    authority_level = _authority_level_from_spec(payload)
    return _compiled_requirement_gap(
        family=RequirementGapFamily.LEGAL_AUTHORITY,
        payload=payload,
        requirement_id=requirement_id,
        claim_ref=_claim_ref(payload),
        gap_type=_gap_type_from_payload(
            payload,
            default=AcquisitionGapType.LEGAL_COMPETENCE_AUTHORITY,
        ),
        authority_level=authority_level,
        mandatory_gate_state=_gate_state_from_payload(
            payload,
            default=(
                MandatoryGateState.NON_OVERRIDABLE
                if authority_level is not AuthorityLevel.RESEARCH
                else MandatoryGateState.NONE
            ),
        ),
        limitation_permitted=_limitation_permitted_from_payload(payload, default=False),
        scenario_requirement_refs=(requirement_id, *authority_types),
        missing_requirement_fields=(
            *(f"authority_type:{item}" for item in authority_types),
            *(f"instrument_class:{item}" for item in instrument_classes),
            "legal_competence_window",
        ),
    )


def _method_validity_requirement_gap(
    payload: Mapping[str, Any],
) -> AcquisitionRequirementGap:
    requirement_id = _requirement_id(payload)
    method_families = _text_tuple(
        payload.get("required_method_families") or payload.get("method_expectations")
    )
    assumptions = tuple(
        _optional_text(item.get("assumption_id"))
        for item in _mapping_rows(payload.get("assumption_validation_needs"))
    )
    authority_level = _authority_level_from_spec(payload)
    requires_runtime_gate = _bool(payload.get("requires_runtime_assumption_gates"), True)
    return _compiled_requirement_gap(
        family=RequirementGapFamily.METHOD_VALIDITY,
        payload=payload,
        requirement_id=requirement_id,
        claim_ref=_claim_ref(payload),
        gap_type=_gap_type_from_payload(
            payload,
            default=AcquisitionGapType.METHOD_OBLIGATION,
        ),
        authority_level=authority_level,
        mandatory_gate_state=_gate_state_from_payload(
            payload,
            default=(
                MandatoryGateState.NON_OVERRIDABLE
                if authority_level is not AuthorityLevel.RESEARCH and requires_runtime_gate
                else MandatoryGateState.NONE
            ),
        ),
        limitation_permitted=_limitation_permitted_from_payload(
            payload,
            default=not _bool(payload.get("requires_method_output"), True),
        ),
        scenario_requirement_refs=(requirement_id, *method_families),
        missing_requirement_fields=(
            *(f"method_family:{family}" for family in method_families),
            *(f"assumption_gate:{item}" for item in assumptions if item),
            *(("method_output_ref",) if _bool(payload.get("requires_method_output"), True) else ()),
            *(
                ("uncertainty_envelope_ref",)
                if _bool(payload.get("requires_uncertainty_envelope"), True)
                else ()
            ),
        ),
    )


def _scholar_support_requirement_gap(
    payload: Mapping[str, Any],
) -> AcquisitionRequirementGap:
    requirement_id = _requirement_id(payload)
    authority_level = _authority_level_from_spec(payload)
    publication_tier = _optional_text(payload.get("required_publication_tier"))
    mandatory_default = (
        MandatoryGateState.NON_OVERRIDABLE
        if _bool(_metadata(payload).get("scholar_support_mandatory"), False)
        and authority_level is not AuthorityLevel.RESEARCH
        else MandatoryGateState.NONE
    )
    publication_tier_fields = (f"publication_tier:{publication_tier}",) if publication_tier else ()
    return _compiled_requirement_gap(
        family=RequirementGapFamily.SCHOLAR_SUPPORT,
        payload=payload,
        requirement_id=requirement_id,
        claim_ref=_claim_ref(payload),
        gap_type=_gap_type_from_payload(
            payload,
            default=AcquisitionGapType.ACADEMIC_SCHOLAR_SUPPORT,
        ),
        authority_level=authority_level,
        mandatory_gate_state=_gate_state_from_payload(payload, default=mandatory_default),
        limitation_permitted=_limitation_permitted_from_payload(payload, default=False),
        scenario_requirement_refs=(
            requirement_id,
            *publication_tier_fields,
        ),
        missing_requirement_fields=(
            *publication_tier_fields,
            f"replication_count:{_int(payload.get('required_replication_count'))}",
            f"independence_breadth:{_int(payload.get('required_independence_breadth'))}",
        ),
    )


def _participation_provenance_requirement_gap(
    payload: Mapping[str, Any],
) -> AcquisitionRequirementGap:
    requirement_id = _requirement_id(payload)
    authority_level = _authority_level_from_spec(payload)
    required_modes = _text_tuple(payload.get("required_modes"))
    requested_use = _optional_text(payload.get("claim_use_requested")) or ""
    mandatory_default = (
        MandatoryGateState.NON_OVERRIDABLE
        if authority_level is not AuthorityLevel.RESEARCH
        and requested_use in {"prevalence", "legitimacy", "participation_legitimacy"}
        else MandatoryGateState.NONE
    )
    return _compiled_requirement_gap(
        family=RequirementGapFamily.PARTICIPATION_PROVENANCE,
        payload=payload,
        requirement_id=requirement_id,
        claim_ref=_claim_ref(payload),
        gap_type=_gap_type_from_payload(
            payload,
            default=AcquisitionGapType.PARTICIPATION_AFFECTED_PERSON_CLAIM,
        ),
        authority_level=authority_level,
        mandatory_gate_state=_gate_state_from_payload(payload, default=mandatory_default),
        limitation_permitted=_limitation_permitted_from_payload(
            payload,
            default=requested_use not in {"prevalence", "legitimacy"},
        ),
        scenario_requirement_refs=(requirement_id, *required_modes),
        missing_requirement_fields=(
            *(f"required_mode:{mode}" for mode in required_modes),
            f"sampling_frame:{_optional_text(payload.get('required_sampling_frame')) or 'missing'}",
            "representativeness_class",
            "consent_redaction",
            "dissent_handling",
            "sponsor_disclosure",
        ),
    )


def _compiled_requirement_gap(
    *,
    family: RequirementGapFamily,
    payload: Mapping[str, Any],
    requirement_id: str,
    claim_ref: str,
    gap_type: AcquisitionGapType,
    authority_level: AuthorityLevel,
    mandatory_gate_state: MandatoryGateState,
    limitation_permitted: bool,
    scenario_requirement_refs: Sequence[str],
    missing_requirement_fields: Sequence[str],
) -> AcquisitionRequirementGap:
    metadata = _metadata(payload)
    return AcquisitionRequirementGap(
        requirement_gap_id=_requirement_gap_id(family=family, requirement_id=requirement_id),
        requirement_family=family,
        compiled_requirement_ref=requirement_id,
        requirement_schema_version=_optional_text(payload.get("schema_version")),
        gap_type=gap_type,
        claim_ref=claim_ref,
        scenario_requirement_refs=_text_tuple(scenario_requirement_refs),
        missing_requirement_fields=_text_tuple(missing_requirement_fields),
        authority_level=authority_level,
        mandatory_gate_state=mandatory_gate_state,
        mandatory_gate_refs=_text_tuple(metadata.get("mandatory_gate_refs")),
        limitation_permitted=limitation_permitted,
        decision_owner_ref=_optional_text(
            metadata.get("decision_owner_ref") or metadata.get("decision_owner")
        ),
        producer_output_ref=_optional_text(metadata.get("producer_output_ref")),
        calibration_feedback_ref=_optional_text(metadata.get("calibration_feedback_ref")),
        metadata={
            "compiled_requirement_schema_version": _optional_text(payload.get("schema_version")),
            "compiled_requirement_content_hash": _stable_content_hash(payload),
            "requirement_family": family.value,
            "requirement_rule_version": _optional_text(
                payload.get("rule_version_ref") or payload.get("rule_version")
            ),
        },
    )


def acquisition_report_inputs(
    report: AcquisitionPlannerReport,
) -> list[artifacts.InputRef]:
    """Build manifest lineage inputs for a persisted acquisition planner report."""

    if report.candidate_lineage is not None:
        basis = report.requirement_basis_binding
        model_compiler = report.candidate_lineage.model_input_compilation_ref
        if model_compiler is not None:
            if basis is not None:
                raise ValueError("n7_candidate_report_compiler_variants_mixed")
            compiler_ref = model_compiler
            compiler_role = "model_input_compiler_report"
        else:
            if basis is None or basis.compiler_report_ref.manifest_profile_sha256 is None:
                raise ValueError("n7_candidate_report_compiler_not_established")
            compiler_ref = basis.compiler_report_ref
            compiler_role = "data_requirement_compiler_report"
        inputs = [
            artifacts.input_ref_from_artifact_ref(
                report.candidate_lineage.port_source_ref, role="configured_candidate_port_source"
            ),
            artifacts.input_ref_from_artifact_ref(compiler_ref, role=compiler_role),
        ]
        for index, binding in enumerate(report.candidate_lineage.bindings):
            if binding.source_kind == "selected_artifact":
                if binding.selected_artifact_ref is None:
                    raise ValueError("n7_candidate_report_selected_input_invalid")
                inputs.append(
                    artifacts.input_ref_from_artifact_ref(
                        binding.selected_artifact_ref, role=f"n7_input.{index}.{binding.role}"
                    )
                )
        return inputs

    inputs: list[artifacts.InputRef] = []
    seen: set[str] = set()
    for record in report.acquisition_records:
        for role, ref in (
            ("voi_ranking", record.voi_ranking_ref),
            ("producer_output", record.producer_output_ref),
            ("calibration_feedback", record.calibration_feedback_ref),
        ):
            if not ref or ref in seen:
                continue
            artifact_id = _artifact_id(ref)
            if artifact_id is None:
                continue
            seen.add(ref)
            inputs.append(artifacts.InputRef(artifact_id=artifact_id, role=role))
    basis_binding = report.requirement_basis_binding
    if basis_binding is not None:
        artifact_id = str(basis_binding.compiler_report_ref.artifact_id)
        if artifact_id not in seen:
            inputs.append(
                artifacts.input_ref_from_artifact_ref(
                    basis_binding.compiler_report_ref,
                    role="data_requirement_compiler_report",
                )
            )
    return inputs


def _n7_require_current_report_input_provenance(report: AcquisitionPlannerReport) -> None:
    """Refuse ambiguous legacy inputs at a current-use boundary.

    A V1 report has no selected producer view for its SHA-shaped reference
    strings. Their shape, or the existence of a same-ID CAS object, does not
    establish the semantic source for any of the three recorded roles. Other
    locators remain declarations, not evidence of authority. V2 callers must
    separately reopen and reconcile their selected source and report owners;
    passing this guard does not perform that verification.

    Historical V1 reads deliberately do not call this current-use guard.
    """

    if report.schema_version == _N7_CONFIGURED_REPORT_SCHEMA:
        if report.candidate_lineage is None:
            raise AcquisitionPlannerBindingError("n7_candidate_report_lineage_not_established")
        return
    if (
        report.schema_version != ACQUISITION_PLANNER_SCHEMA_VERSION
        or report.candidate_lineage is not None
    ):
        raise AcquisitionPlannerBindingError("n7_current_report_version_not_established")
    for record in report.acquisition_records:
        for ref in (
            record.voi_ranking_ref,
            record.producer_output_ref,
            record.calibration_feedback_ref,
        ):
            if ref and _artifact_id(ref) is not None:
                raise AcquisitionPlannerBindingError(
                    "n7_legacy_current_input_provenance_not_established"
                )


def persist_acquisition_planner_report(
    store: ArtifactStore,
    report: AcquisitionPlannerReport,
    *,
    inputs: list[artifacts.InputRef] | None = None,
) -> artifacts.ArtifactRef:
    """Persist an acquisition planner report as a first-class CAS artifact."""

    if (report.schema_version == _N7_CONFIGURED_REPORT_SCHEMA) != (
        report.candidate_lineage is not None
    ):
        raise ValueError("n7_candidate_report_lineage_version_mismatch")
    if (
        not _N7_BLOCKED_CANDIDATE_REPORT_EMISSION_ENABLED
        and report.status == "blocked"
        and report.basis_limitation_code in _N7_CANDIDATE_BASIS_LIMITATION_CODES
    ):
        raise AcquisitionPlannerBindingError("n7_blocked_candidate_reader_rollout_not_admitted")
    if report.candidate_lineage is not None:
        if inputs is not None:
            raise ValueError("n7_candidate_report_input_override_forbidden")
        _n7_validate_configured_candidate_report_source(store=store, report=report)
        options, spec = _n7_configured_candidate_report_write_profile(report)
        return store.put_json(report, options, canon_spec=spec, return_selected_profile=True)
    return store.put_json(
        report,
        artifacts.PutOptions(
            kind=ACQUISITION_PLANNER_KIND,
            media_type="application/json",
            schema=artifacts.SchemaInfo(
                name=ACQUISITION_PLANNER_SCHEMA_NAME,
                version=ACQUISITION_PLANNER_SCHEMA_VERSION_SHORT,
            ),
            inputs=list(inputs) if inputs is not None else acquisition_report_inputs(report),
        ),
        # The report binding distinguishes an absent resolution from an
        # explicit null. Preserve that quantity through the Core CAS codec.
        canon_spec=canon.CanonSpec(forbid_floats=False, exclude_none=False),
    )


def load_acquisition_planner_report(
    store: ArtifactStore,
    ref: artifacts.ArtifactRef,
) -> AcquisitionPlannerReport:
    """Load a persisted acquisition planner report from CAS."""
    from polisyos.core.artifacts import load_core_json_artifact

    payload = load_core_json_artifact(store, ref)
    return AcquisitionPlannerReport.model_validate(payload)


def data_requirement_compilation_report_digest(
    report: DataRequirementCompilationReport,
) -> str:
    """Hash the complete normalized compiler report payload."""

    return _stable_content_hash(report.model_dump(mode="json"))


def _data_requirement_compilation_write_profile(
    report: DataRequirementCompilationReport,
    *,
    authored_source: AuthoredJointRequirementReportSource | None = None,
    tenant_context: artifacts.ArtifactTenantContextInfo | None = None,
) -> tuple[artifacts.PutOptions, canon.CanonSpec]:
    """Declare the actual compiler-report representation shared by writer/readers."""

    authored_tenant_context = (
        artifacts.ArtifactTenantContextInfo(
            tenant_id=authored_source.tenant_id, cell_id=authored_source.cell_id
        )
        if authored_source is not None
        else None
    )
    if authored_tenant_context is not None and tenant_context not in (
        None,
        authored_tenant_context,
    ):
        raise ValueError("n7_compiler_report_tenant_context_mismatch")
    selected_tenant_context = tenant_context or authored_tenant_context
    spec = canon.CanonSpec(forbid_floats=False)
    return (
        artifacts.PutOptions(
            kind=DATA_REQUIREMENT_COMPILATION_ARTIFACT_KIND,
            media_type="application/json",
            schema=artifacts.SchemaInfo(
                name=DATA_REQUIREMENT_COMPILATION_ARTIFACT_SCHEMA,
                version=report.schema_version,
            ),
            canon=artifacts.CanonInfo.from_spec(spec),
            inputs=(
                [
                    artifacts.input_ref_from_artifact_ref(ref, role=role)
                    for role, ref in authored_source.inputs()
                ]
                if authored_source is not None
                else None
            ),
            tenant_context=selected_tenant_context,
            same_input_closure=(
                artifacts.ArtifactSameInputClosureInfo(
                    closure_id=f"authored-joint-requirements:{authored_source.relation_ref.artifact_id}",
                    status="candidate_only",
                    run_id=authored_source.run_id,
                    job_id=authored_source.job_id,
                    tenant_id=authored_source.tenant_id,
                    cell_id=authored_source.cell_id,
                )
                if authored_source is not None
                else None
            ),
        ),
        spec,
    )


def persist_and_verify_data_requirement_compilation_report(
    store: ArtifactStore,
    report: DataRequirementCompilationReport,
    *,
    expected_scenario_id: str,
    authored_source: AuthoredJointRequirementReportSource | None = None,
    tenant_context: artifacts.ArtifactTenantContextInfo | None = None,
) -> AcquisitionRequirementBasisBinding:
    """Persist and reopen an exact compiler report in its declared scope."""

    if type(report) is not DataRequirementCompilationReport:
        raise TypeError("n7_compiler_report_untyped")
    scenario_id = _required_text(expected_scenario_id)
    if not _compiler_report_source_binding_is_complete(report, scenario_id=scenario_id):
        raise ValueError("n7_compiler_report_subject_or_input_binding_mismatch")
    options, spec = _data_requirement_compilation_write_profile(
        report, authored_source=authored_source, tenant_context=tenant_context
    )
    ref = store.put_json(
        report,
        options,
        canon_spec=spec,
        return_selected_profile=True,
    )
    binding = AcquisitionRequirementBasisBinding(
        compiler_report_ref=ref,
        compiler_report_digest=data_requirement_compilation_report_digest(report),
        scenario_id=scenario_id,
        producer_report_ref=report.producer_report_ref,
        input_content_hash=report.input_content_hash,
        resolution=report.requirement_basis,
    )
    issues = _validate_persisted_data_requirement_compilation_report(
        store=store,
        binding=binding,
        expected_report=report,
        require_selected_writer_profile=True,
        authored_source=authored_source,
        tenant_context=tenant_context,
    )
    if issues:
        raise ValueError(json.dumps(issues, sort_keys=True))
    return binding


def _validate_persisted_data_requirement_compilation_report(
    *,
    store: ArtifactStore,
    binding: AcquisitionRequirementBasisBinding,
    expected_report: DataRequirementCompilationReport | None = None,
    require_selected_writer_profile: bool = False,
    authored_source: AuthoredJointRequirementReportSource | None = None,
    tenant_context: artifacts.ArtifactTenantContextInfo | None = None,
) -> tuple[dict[str, Any], ...]:
    """Resolve a basis CAS ref and compare its complete typed report and digest."""

    ref = binding.compiler_report_ref
    require_selected_writer_profile |= authored_source is not None
    if require_selected_writer_profile and ref.manifest_profile_sha256 is None:
        return ({"code": "n7_compiler_report_selected_writer_profile_missing"},)
    try:
        if (
            ref.kind != DATA_REQUIREMENT_COMPILATION_ARTIFACT_KIND
            or ref.media_type != "application/json"
        ):
            return ({"code": "n7_compiler_report_ref_profile_mismatch"},)
        if require_selected_writer_profile:
            manifest, _declaration = artifacts.read_core_manifest_profile(store, ref)
        else:
            manifest = store.get_manifest(ref)
        schema = manifest.artifact_schema
        if (
            manifest.kind != DATA_REQUIREMENT_COMPILATION_ARTIFACT_KIND
            or manifest.media_type != "application/json"
            or schema is None
            or schema.name != DATA_REQUIREMENT_COMPILATION_ARTIFACT_SCHEMA
        ):
            return ({"code": "n7_compiler_report_manifest_profile_mismatch"},)
        from polisyos.core.artifacts import load_core_json_artifact

        payload = load_core_json_artifact(store, ref)
        report = DataRequirementCompilationReport.model_validate(payload)
        source_issues = _n7_compiler_report_obligation_source_issues(report)
        if source_issues:
            return source_issues
        authored_relation = report.metadata.get("authored_joint_relation_ref")
        closure = manifest.same_input_closure
        if authored_source is None and (
            authored_relation is not None
            or (closure is not None and closure.status == "candidate_only")
        ):
            return ({"code": "authored_joint_report_not_acquisition_basis"},)
        if authored_source is not None:
            if (
                report.run_id != authored_source.run_id
                or authored_relation != authored_source.relation_ref.model_dump(mode="json")
                or report.metadata.get("authority_purpose") != "candidate_only"
            ):
                return ({"code": "authored_joint_requirement_report_source_mismatch"},)
            for role, source_ref in authored_source.inputs():
                if not source_ref.manifest_profile_sha256 or not store.verify(source_ref).ok:
                    return (
                        {
                            "code": "authored_joint_requirement_report_source_unavailable",
                            "role": role,
                        },
                    )
        if require_selected_writer_profile:
            options, spec = _data_requirement_compilation_write_profile(
                report,
                authored_source=authored_source,
                tenant_context=tenant_context,
            )
            expected_manifest = artifacts.expected_artifact_manifest_for_write(
                artifact_id=ref.artifact_id,
                data=canon.to_canonical_bytes(report, spec),
                opts=options,
                created_at=manifest.created_at,
            )
            if artifacts.artifact_manifest_profile_projection(
                manifest
            ) != artifacts.artifact_manifest_profile_projection(
                expected_manifest
            ) or ref.manifest_profile_sha256 != artifacts.artifact_manifest_profile_sha256(
                expected_manifest
            ):
                return ({"code": "n7_compiler_report_selected_writer_profile_mismatch"},)
    except Exception as exc:
        return ({"code": "n7_compiler_report_readback_failed", "error": str(exc)},)
    if schema.version != report.schema_version:
        return ({"code": "n7_compiler_report_schema_version_mismatch"},)
    if (
        report.scenario_id != binding.scenario_id
        or not _compiler_report_source_binding_is_complete(
            report,
            scenario_id=binding.scenario_id,
        )
        or report.producer_report_ref != binding.producer_report_ref
        or report.input_content_hash != binding.input_content_hash
        or report.requirement_basis != binding.resolution
    ):
        return ({"code": "n7_compiler_report_binding_mismatch"},)
    if data_requirement_compilation_report_digest(report) != binding.compiler_report_digest:
        return ({"code": "n7_compiler_report_digest_mismatch"},)
    if expected_report is not None and report.model_dump(mode="json") != expected_report.model_dump(
        mode="json"
    ):
        return ({"code": "n7_compiler_report_readback_content_mismatch"},)
    return ()


def _n7_compiler_report_obligation_source_issues(
    report: DataRequirementCompilationReport,
) -> tuple[dict[str, Any], ...]:
    """Keep unverified W6 inputs from becoming an N7 acquisition basis.

    A typed capability resolver can independently establish a data basis when
    the report explicitly records that W6 selection is unestablished. Reports
    that retain W6 refs, or whose source-rule lineage is missing or inconsistent,
    cannot use those refs as obligation, priority, or cost authority.
    """

    selection = report.metadata.get("obligation_selection")
    if not isinstance(selection, Mapping):
        return ({"code": "n7_compiler_report_obligation_selection_missing"},)

    w6_refs = any(spec.obligation_refs for spec in report.specs) or any(
        isinstance(ref, str) and ref.startswith("obligation:")
        for ref in (*report.subject_refs, *report.requirement_basis.source_refs)
    )
    if w6_refs:
        return ({"code": "n7_compiler_report_w6_obligation_reference_not_admissible"},)

    source_status = selection.get("source_basis_status")
    if source_status != "not_established":
        return ({"code": "n7_compiler_report_w6_source_basis_not_established"},)

    source_rule_ref = selection.get("source_basis_rule_version_ref")
    graph_ref = selection.get("graph_ref")
    candidate_claim_refs = report.metadata.get("candidate_claim_obligation_refs")
    has_w6_source_marker = bool(
        source_rule_ref
        or graph_ref
        or isinstance(candidate_claim_refs, Mapping)
        or any(
            isinstance(rule_ref, str)
            and rule_ref.startswith("policyos.data_requirement.unverified_obligation_source.")
            for rule_ref in report.rule_version_refs
        )
    )
    if has_w6_source_marker and (
        source_rule_ref != _UNVERIFIED_W6_OBLIGATION_SOURCE_RULE_REF
        or _UNVERIFIED_W6_OBLIGATION_SOURCE_RULE_REF not in report.rule_version_refs
    ):
        return ({"code": "n7_compiler_report_w6_source_binding_missing"},)
    return ()


def _compiler_report_source_binding_is_complete(
    report: DataRequirementCompilationReport,
    *,
    scenario_id: str,
) -> bool:
    """Require producer-owned run, scenario, rule, and content references."""

    run_ref = f"run:{report.run_id}"
    scenario_ref = f"scenario:{scenario_id}"
    expected_event_ref = data_requirement_compilation_event_ref(report.run_id)
    return bool(
        report.scenario_id == scenario_id
        and run_ref in report.subject_refs
        and scenario_ref in report.subject_refs
        and report.rule_version_refs
        and isinstance(report.producer_report_ref, str)
        and report.producer_report_ref == expected_event_ref
        and isinstance(report.input_content_hash, str)
        and re.fullmatch(r"sha256:[0-9a-f]{64}", report.input_content_hash)
        and type(report.requirement_basis) is DataRequirementBasisResolution
        and report.requirement_basis.reason_codes
    )


def validate_persisted_data_requirement_compilation_report(
    store: ArtifactStore,
    binding: AcquisitionRequirementBasisBinding,
    *,
    expected_report: DataRequirementCompilationReport | None = None,
    require_selected_writer_profile: bool = False,
    authored_source: AuthoredJointRequirementReportSource | None = None,
    tenant_context: artifacts.ArtifactTenantContextInfo | None = None,
) -> tuple[dict[str, Any], ...]:
    """Validate compiler content and optionally its exact current write representation.

    Historical/default readers retain the existing profile-compatible path.
    New selected-source admission can require the complete producer-owned write
    profile; this proves representation/custody conformity, not producer authenticity
    or authority to use the report's external source as claim evidence.
    """

    return _validate_persisted_data_requirement_compilation_report(
        store=store,
        binding=binding,
        expected_report=expected_report,
        require_selected_writer_profile=require_selected_writer_profile,
        authored_source=authored_source,
        tenant_context=tenant_context,
    )


def persist_and_verify_acquisition_planner_report(
    store: ArtifactStore,
    report: AcquisitionPlannerReport,
) -> artifacts.ArtifactRef:
    """Persist then resolve the exact fixed-profile planner report before execution."""

    ref = persist_acquisition_planner_report(store, report)
    issues = _validate_persisted_planner_report(store=store, ref=ref, report=report)
    if issues:
        raise ValueError(json.dumps(issues, sort_keys=True))
    return ref


def acquisition_planner_reports_from_quality_evidence(
    quality_evidence: Mapping[str, Any],
) -> tuple[AcquisitionPlannerReport, ...]:
    """Extract acquisition planner reports from known runtime quality surfaces."""

    reports: list[AcquisitionPlannerReport] = []
    for payload in _iter_report_payloads(quality_evidence):
        try:
            reports.append(AcquisitionPlannerReport.model_validate(payload))
        except Exception as exc:
            _LOGGER.debug("Skipping invalid acquisition planner report payload: %s", exc)
            continue
    return tuple(reports)


def acquisition_report_deficit_records(
    report: AcquisitionPlannerReport | Mapping[str, Any],
    *,
    ttl_expires_at: datetime | None = None,
) -> list[dict[str, Any]]:
    """Project terminal acquisition dispositions into status-deficit records."""

    normalized = (
        report
        if isinstance(report, AcquisitionPlannerReport)
        else AcquisitionPlannerReport.model_validate(report)
    )
    expires_at = (
        _utc(ttl_expires_at)
        if ttl_expires_at
        else _utc() + timedelta(seconds=DEFAULT_ACQUISITION_TTL_SECONDS)
    )
    rows: list[dict[str, Any]] = []
    for record in normalized.acquisition_records:
        deficit_id = _terminal_deficit_id(record)
        disposition = _deficit_disposition(record.terminal_disposition)
        if deficit_id is None or disposition is None:
            continue
        rows.append(
            {
                "deficit_id": deficit_id,
                "deficit_family": "evidence_acquisition",
                "deficit_code": record.terminal_disposition.value,
                "claim_ids": [record.claim_ref],
                "authority_level": record.authority_level.value,
                "audience_scope": _audience_scope(record),
                "disposition": disposition,
                "support_cap": _support_cap(record.terminal_disposition),
                "readiness_cap": _readiness_cap(record.terminal_disposition),
                "max_audience": _max_audience(record.terminal_disposition),
                "owner": record.decision_owner_ref or record.decision_owner,
                "ttl_expires_at": expires_at.isoformat(),
                "runtime_event_ref": record.runtime_event_ref,
                "evidence_ref": record.evidence_ref,
                "public_limitation_note": _public_limitation_note(record),
                "review_refs": [record.decision_owner_ref] if record.decision_owner_ref else [],
            }
        )
    return rows


def acquisition_planner_scorecard_gates(
    report_or_quality_evidence: AcquisitionPlannerReport | Mapping[str, Any] | None,
    *,
    canary_kind: str,
) -> list[dict[str, Any]]:
    """Project acquisition records into scorecard-readable gates."""

    reports = _coerce_reports(report_or_quality_evidence)
    gates: list[dict[str, Any]] = []
    for report in reports:
        issue = _n7_report_basis_issue(report)
        if issue is not None or report.status == "blocked":
            gates.append(
                {
                    "name": "policy_design_acquisition_planner",
                    "stage": "runtime",
                    "code": (
                        "acquisition_planner_basis_inconsistent"
                        if issue is not None
                        else "acquisition_planner_basis_refusal"
                        if _n7_report_is_empty_refusal(report)
                        else "acquisition_planner_report_blocked"
                    ),
                    "status": "fail",
                    "layer": ACQUISITION_PLANNER_GATE_LAYER,
                    "phase": ACQUISITION_PLANNER_GATE_PHASE,
                    "message": issue
                    or (
                        "No route is established from the provided gap set."
                        if _n7_report_is_empty_refusal(report)
                        else "The acquisition planner report remains blocked."
                    ),
                    # This API receives report content only; the compiler CAS
                    # ref is not evidence of the persisted planner report.
                    "evidence_ref": None,
                    "next_action": "Reconcile the source and compiler route before dispatch.",
                    "blocking": True,
                    "closeout_effect": "closeout_blocked",
                    "publication_effect": "blocked",
                    "owner": "polisyos.runtime.quality.acquisition_planner",
                }
            )
        elif report.basis_limitation_code in _N7_CANDIDATE_BASIS_LIMITATION_CODES:
            gates.append(
                {
                    "name": "policy_design_acquisition_planner",
                    "stage": "runtime",
                    "code": "acquisition_planner_candidate_basis",
                    "status": "warn",
                    "layer": ACQUISITION_PLANNER_GATE_LAYER,
                    "phase": ACQUISITION_PLANNER_GATE_PHASE,
                    "message": "The acquisition basis is candidate-only.",
                    # This API receives report content only; the compiler CAS
                    # ref is not evidence of the persisted planner report.
                    "evidence_ref": None,
                    "next_action": "Keep this route candidate-only until its basis is verified.",
                    "blocking": False,
                    "closeout_effect": "candidate_only",
                    "publication_effect": "candidate_only",
                    "owner": "polisyos.runtime.quality.acquisition_planner",
                }
            )
        for record in report.acquisition_records:
            gates.append(_scorecard_gate(record, canary_kind=canary_kind))
    return gates


def _plan_gap(
    *,
    run_id: str,
    gap: AcquisitionGap,
    ranked: Sequence[_RankedVOI],
    ranking_ref: str | None,
) -> AcquisitionActionRecord:
    eligible = tuple(_eligible_strategies(gap))
    eligible_values = {strategy.value for strategy in eligible}
    ranked_records = _ranked_strategy_records(
        gap=gap,
        eligible_values=eligible_values,
        ranked=ranked,
    )
    recommended = _recommended_strategy(gap=gap, eligible=eligible, ranked_records=ranked_records)
    disposition = _disposition_for_strategy(recommended)
    ineligible = tuple(_ineligible_strategy_values(eligible_values, ranked))
    ineligible_records = tuple(record for record in ranked_records if not record.eligible) or tuple(
        AcquisitionStrategyRecord(
            strategy=strategy,
            eligible=False,
            eligibility_reason=_ineligibility_reason(
                strategy=strategy,
                gap=gap,
                eligible_values=eligible_values,
            ),
            mandatory_gate_state=gap.mandatory_gate_state,
        )
        for strategy in ineligible
    )
    strategy_records = _ordered_strategy_records(
        recommended=recommended,
        eligible=eligible,
        ranked_records=ranked_records,
        mandatory_gate_state=gap.mandatory_gate_state,
    )
    next_action = _next_action(gap=gap, strategy=recommended, disposition=disposition)
    record = AcquisitionActionRecord(
        acquisition_id=f"acquisition:{run_id}:{gap.gap_id}",
        gap_id=gap.gap_id,
        gap_type=gap.gap_type,
        claim_ref=gap.claim_ref,
        scenario_requirement_refs=gap.scenario_requirement_refs,
        requirement_gap_ref=gap.requirement_gap_ref,
        requirement_family=gap.requirement_family,
        compiled_requirement_ref=gap.compiled_requirement_ref,
        requirement_schema_version=gap.requirement_schema_version,
        missing_requirement_fields=gap.missing_requirement_fields,
        capability_requirement_resolutions=gap.capability_requirement_resolutions,
        authority_level=gap.authority_level,
        mandatory_gate_state=gap.mandatory_gate_state,
        mandatory_gate_refs=gap.mandatory_gate_refs,
        eligible_strategies=eligible,
        ineligible_strategies=ineligible,
        strategy_records=strategy_records,
        ineligible_strategy_records=ineligible_records,
        voi_ranking_ref=ranking_ref,
        recommended_strategy=recommended,
        decision_owner=_decision_owner(gap, disposition),
        decision_owner_ref=gap.decision_owner_ref,
        commit_authority=_commit_authority(gap, disposition),
        terminal_disposition=disposition,
        limitation_ref=_limitation_ref(gap, disposition),
        accepted_deficit_ref=_accepted_deficit_ref(gap, disposition),
        blocker_ref=_blocker_ref(gap, disposition),
        producer_expected=_producer_expected(recommended),
        producer_output_ref=gap.producer_output_ref,
        calibration_feedback_ref=(
            gap.calibration_feedback_ref or f"calibration_feedback:{gap.gap_id}"
        ),
        public_projection_effect=_public_projection_effect(disposition),
        next_actions=(next_action,),
        status=_record_status(disposition),
        runtime_event_ref=f"event://runtime/acquisition/{_slug(run_id)}/{_slug(gap.gap_id)}",
        evidence_ref=f"quality_evidence/acquisition_planner/{_slug(gap.gap_id)}.json",
        authority_boundary=_authority_boundary(),
    )
    return record


def _eligible_strategies(gap: AcquisitionGap) -> tuple[AcquisitionStrategy, ...]:
    if gap.mandatory_gate_state is MandatoryGateState.NON_OVERRIDABLE:
        values = (
            *_required_remediation_strategies(gap.gap_type),
            AcquisitionStrategy.CLOSEOUT_BLOCK,
        )
        return _dedupe_strategies(values)
    if gap.mandatory_gate_state is MandatoryGateState.OVERRIDABLE_BY_GOVERNED_COMMIT:
        return _filter_limitation_permission(gap, _overridable_gate_strategies(gap.gap_type))
    if gap.authority_level is AuthorityLevel.RESEARCH:
        return _filter_limitation_permission(gap, _research_no_gate_strategies(gap.gap_type))
    return _filter_limitation_permission(gap, _governed_no_gate_strategies(gap.gap_type))


def _research_no_gate_strategies(
    gap_type: AcquisitionGapType,
) -> tuple[AcquisitionStrategy, ...]:
    matrix = {
        AcquisitionGapType.LEGAL_CORPUS_COVERAGE: (
            AcquisitionStrategy.LEGAL_CORPUS_EXPANSION,
            AcquisitionStrategy.ACADEMIC_RETRIEVAL,
            AcquisitionStrategy.ACCEPTED_DEFICIT,
            AcquisitionStrategy.RERUN,
        ),
        AcquisitionGapType.LEGAL_COMPETENCE_AUTHORITY: (
            AcquisitionStrategy.LEGAL_CORPUS_EXPANSION,
            AcquisitionStrategy.ACCEPTED_DEFICIT,
        ),
        AcquisitionGapType.SCENARIO_SOURCE_FAMILY: (
            AcquisitionStrategy.PUBLIC_REGISTRY,
            AcquisitionStrategy.ACADEMIC_RETRIEVAL,
            AcquisitionStrategy.PROXY_WITH_DEGRADED_AUTHORITY,
            AcquisitionStrategy.ACCEPTED_DEFICIT,
        ),
        AcquisitionGapType.DATA_SNAPSHOT_RELEASE: (
            AcquisitionStrategy.PRODUCTION_SNAPSHOT_BUILD,
            AcquisitionStrategy.RERUN,
            AcquisitionStrategy.ACCEPTED_DEFICIT,
        ),
        AcquisitionGapType.FACET: (
            AcquisitionStrategy.PUBLIC_REGISTRY,
            AcquisitionStrategy.PRODUCTION_SNAPSHOT_BUILD,
            AcquisitionStrategy.PROXY_WITH_DEGRADED_AUTHORITY,
            AcquisitionStrategy.ACCEPTED_DEFICIT,
        ),
        AcquisitionGapType.METHOD_OBLIGATION: (
            AcquisitionStrategy.RERUN,
            AcquisitionStrategy.ACADEMIC_RETRIEVAL,
            AcquisitionStrategy.ACCEPTED_DEFICIT,
        ),
        AcquisitionGapType.ACADEMIC_SCHOLAR_SUPPORT: (
            AcquisitionStrategy.ACADEMIC_RETRIEVAL,
            AcquisitionStrategy.ACCEPTED_DEFICIT,
            AcquisitionStrategy.RERUN,
        ),
        AcquisitionGapType.PARTICIPATION_AFFECTED_PERSON_CLAIM: (
            AcquisitionStrategy.CONSULTATION,
            AcquisitionStrategy.SURVEY,
            AcquisitionStrategy.ACCEPTED_DEFICIT,
        ),
        AcquisitionGapType.COUNTEREVIDENCE_REBUTTAL: (
            AcquisitionStrategy.ACADEMIC_RETRIEVAL,
            AcquisitionStrategy.PUBLIC_REGISTRY,
            AcquisitionStrategy.RERUN,
            AcquisitionStrategy.ACCEPTED_DEFICIT,
        ),
        AcquisitionGapType.COST_SLA_RUNTIME_DEGRADATION: (
            AcquisitionStrategy.RERUN,
            AcquisitionStrategy.ACCEPTED_DEFICIT,
            AcquisitionStrategy.CLOSEOUT_BLOCK,
        ),
    }
    return matrix[gap_type]


def _governed_no_gate_strategies(
    gap_type: AcquisitionGapType,
) -> tuple[AcquisitionStrategy, ...]:
    matrix = {
        AcquisitionGapType.LEGAL_CORPUS_COVERAGE: (
            AcquisitionStrategy.LEGAL_CORPUS_EXPANSION,
            AcquisitionStrategy.AGENCY_REQUEST,
            AcquisitionStrategy.ACCEPTED_DEFICIT,
            AcquisitionStrategy.RERUN,
        ),
        AcquisitionGapType.LEGAL_COMPETENCE_AUTHORITY: (
            AcquisitionStrategy.LEGAL_CORPUS_EXPANSION,
            AcquisitionStrategy.AGENCY_REQUEST,
        ),
        AcquisitionGapType.SCENARIO_SOURCE_FAMILY: (
            AcquisitionStrategy.PUBLIC_REGISTRY,
            AcquisitionStrategy.AGENCY_REQUEST,
            AcquisitionStrategy.PRODUCTION_SNAPSHOT_BUILD,
            AcquisitionStrategy.SOURCE_CONTRACT_REMEDIATION,
            AcquisitionStrategy.PROXY_WITH_DEGRADED_AUTHORITY,
        ),
        AcquisitionGapType.DATA_SNAPSHOT_RELEASE: (
            AcquisitionStrategy.PRODUCTION_SNAPSHOT_BUILD,
            AcquisitionStrategy.RERUN,
            AcquisitionStrategy.AGENCY_REQUEST,
        ),
        AcquisitionGapType.FACET: (
            AcquisitionStrategy.PRODUCTION_SNAPSHOT_BUILD,
            AcquisitionStrategy.AGENCY_REQUEST,
            AcquisitionStrategy.PROXY_WITH_DEGRADED_AUTHORITY,
        ),
        AcquisitionGapType.METHOD_OBLIGATION: (
            AcquisitionStrategy.RERUN,
            AcquisitionStrategy.ACADEMIC_RETRIEVAL,
            AcquisitionStrategy.METHOD_REMEDIATION,
        ),
        AcquisitionGapType.ACADEMIC_SCHOLAR_SUPPORT: (
            AcquisitionStrategy.ACADEMIC_RETRIEVAL,
            AcquisitionStrategy.AGENCY_REQUEST,
            AcquisitionStrategy.ACCEPTED_DEFICIT,
        ),
        AcquisitionGapType.PARTICIPATION_AFFECTED_PERSON_CLAIM: (
            AcquisitionStrategy.CONSULTATION,
            AcquisitionStrategy.SURVEY,
            AcquisitionStrategy.AGENCY_REQUEST,
        ),
        AcquisitionGapType.COUNTEREVIDENCE_REBUTTAL: (
            AcquisitionStrategy.ACADEMIC_RETRIEVAL,
            AcquisitionStrategy.AGENCY_REQUEST,
            AcquisitionStrategy.RERUN,
            AcquisitionStrategy.ACCEPTED_DEFICIT,
        ),
        AcquisitionGapType.COST_SLA_RUNTIME_DEGRADATION: (
            AcquisitionStrategy.RERUN,
            AcquisitionStrategy.ACCEPTED_DEFICIT,
            AcquisitionStrategy.PUBLISH_WITH_LIMITATION,
            AcquisitionStrategy.CLOSEOUT_BLOCK,
        ),
    }
    return matrix[gap_type]


def _overridable_gate_strategies(
    gap_type: AcquisitionGapType,
) -> tuple[AcquisitionStrategy, ...]:
    matrix = {
        AcquisitionGapType.LEGAL_CORPUS_COVERAGE: (
            AcquisitionStrategy.LEGAL_CORPUS_EXPANSION,
            AcquisitionStrategy.AGENCY_REQUEST,
            AcquisitionStrategy.PUBLISH_WITH_LIMITATION,
        ),
        AcquisitionGapType.LEGAL_COMPETENCE_AUTHORITY: (
            AcquisitionStrategy.LEGAL_CORPUS_EXPANSION,
            AcquisitionStrategy.AGENCY_REQUEST,
            AcquisitionStrategy.PUBLISH_WITH_LIMITATION,
        ),
        AcquisitionGapType.SCENARIO_SOURCE_FAMILY: (
            AcquisitionStrategy.SOURCE_CONTRACT_REMEDIATION,
            AcquisitionStrategy.PRODUCTION_SNAPSHOT_BUILD,
            AcquisitionStrategy.PROXY_WITH_DEGRADED_AUTHORITY,
            AcquisitionStrategy.PUBLISH_WITH_LIMITATION,
        ),
        AcquisitionGapType.DATA_SNAPSHOT_RELEASE: (
            AcquisitionStrategy.PRODUCTION_SNAPSHOT_BUILD,
            AcquisitionStrategy.RERUN,
            AcquisitionStrategy.PUBLISH_WITH_LIMITATION,
        ),
        AcquisitionGapType.FACET: (
            AcquisitionStrategy.PRODUCTION_SNAPSHOT_BUILD,
            AcquisitionStrategy.SOURCE_CONTRACT_REMEDIATION,
            AcquisitionStrategy.PROXY_WITH_DEGRADED_AUTHORITY,
            AcquisitionStrategy.ACCEPTED_DEFICIT,
            AcquisitionStrategy.PUBLISH_WITH_LIMITATION,
        ),
        AcquisitionGapType.METHOD_OBLIGATION: (
            AcquisitionStrategy.RERUN,
            AcquisitionStrategy.ACADEMIC_RETRIEVAL,
            AcquisitionStrategy.METHOD_REMEDIATION,
            AcquisitionStrategy.ACCEPTED_DEFICIT,
            AcquisitionStrategy.PUBLISH_WITH_LIMITATION,
        ),
        AcquisitionGapType.ACADEMIC_SCHOLAR_SUPPORT: (
            AcquisitionStrategy.ACADEMIC_RETRIEVAL,
            AcquisitionStrategy.ACCEPTED_DEFICIT,
            AcquisitionStrategy.PUBLISH_WITH_LIMITATION,
        ),
        AcquisitionGapType.PARTICIPATION_AFFECTED_PERSON_CLAIM: (
            AcquisitionStrategy.CONSULTATION,
            AcquisitionStrategy.SURVEY,
            AcquisitionStrategy.AGENCY_REQUEST,
            AcquisitionStrategy.PUBLISH_WITH_LIMITATION,
        ),
        AcquisitionGapType.COUNTEREVIDENCE_REBUTTAL: (
            AcquisitionStrategy.ACADEMIC_RETRIEVAL,
            AcquisitionStrategy.AGENCY_REQUEST,
            AcquisitionStrategy.RERUN,
            AcquisitionStrategy.ACCEPTED_DEFICIT,
            AcquisitionStrategy.PUBLISH_WITH_LIMITATION,
        ),
        AcquisitionGapType.COST_SLA_RUNTIME_DEGRADATION: (
            AcquisitionStrategy.RERUN,
            AcquisitionStrategy.ACCEPTED_DEFICIT,
            AcquisitionStrategy.PUBLISH_WITH_LIMITATION,
            AcquisitionStrategy.CLOSEOUT_BLOCK,
        ),
    }
    return matrix[gap_type]


def _required_remediation_strategies(
    gap_type: AcquisitionGapType,
) -> tuple[AcquisitionStrategy, ...]:
    matrix = {
        AcquisitionGapType.LEGAL_CORPUS_COVERAGE: (
            AcquisitionStrategy.LEGAL_CORPUS_EXPANSION,
            AcquisitionStrategy.AGENCY_REQUEST,
        ),
        AcquisitionGapType.LEGAL_COMPETENCE_AUTHORITY: (
            AcquisitionStrategy.LEGAL_CORPUS_EXPANSION,
            AcquisitionStrategy.AGENCY_REQUEST,
        ),
        AcquisitionGapType.SCENARIO_SOURCE_FAMILY: (
            AcquisitionStrategy.SOURCE_CONTRACT_REMEDIATION,
        ),
        AcquisitionGapType.DATA_SNAPSHOT_RELEASE: (
            AcquisitionStrategy.PRODUCTION_SNAPSHOT_BUILD,
            AcquisitionStrategy.RERUN,
        ),
        AcquisitionGapType.FACET: (
            AcquisitionStrategy.PRODUCTION_SNAPSHOT_BUILD,
            AcquisitionStrategy.SOURCE_CONTRACT_REMEDIATION,
        ),
        AcquisitionGapType.METHOD_OBLIGATION: (
            AcquisitionStrategy.RERUN,
            AcquisitionStrategy.METHOD_REMEDIATION,
        ),
        AcquisitionGapType.ACADEMIC_SCHOLAR_SUPPORT: (AcquisitionStrategy.ACADEMIC_RETRIEVAL,),
        AcquisitionGapType.PARTICIPATION_AFFECTED_PERSON_CLAIM: (
            AcquisitionStrategy.CONSULTATION,
            AcquisitionStrategy.SURVEY,
        ),
        AcquisitionGapType.COUNTEREVIDENCE_REBUTTAL: (
            AcquisitionStrategy.ACADEMIC_RETRIEVAL,
            AcquisitionStrategy.RERUN,
        ),
        AcquisitionGapType.COST_SLA_RUNTIME_DEGRADATION: (AcquisitionStrategy.RERUN,),
    }
    return matrix[gap_type]


def _filter_limitation_permission(
    gap: AcquisitionGap,
    strategies: Sequence[AcquisitionStrategy],
) -> tuple[AcquisitionStrategy, ...]:
    filtered: list[AcquisitionStrategy] = []
    for strategy in strategies:
        if strategy is AcquisitionStrategy.PUBLISH_WITH_LIMITATION and not gap.limitation_permitted:
            continue
        filtered.append(strategy)
    return _dedupe_strategies(filtered)


def _ranked_voi_by_gap(
    voi_report: BaseModel | Mapping[str, Any] | None,
) -> dict[str, tuple[_RankedVOI, ...]]:
    payload = _model_or_mapping(voi_report)
    if not payload:
        return {}
    rows = _rows(payload.get("decisions"))
    ranked: list[_RankedVOI] = []
    for row in rows:
        metadata = row.get("metadata") if isinstance(row.get("metadata"), Mapping) else {}
        if row.get("decision_type") == "measurement" or "measurement_voi" in metadata:
            # This projection is only a cacheable display field. Measurement
            # ranking is admitted below from the CAS-reopened reader result.
            continue
        strategy = (
            _strategy_key(metadata.get("acquisition_strategy"))
            or _strategy_key(metadata.get("strategy"))
            or _strategy_key(row.get("recommended_action"))
        )
        if not strategy:
            continue
        ranked.append(
            _RankedVOI(
                gap_id=_optional_text(
                    metadata.get("requirement_gap_id")
                    or metadata.get("gap_id")
                    or row.get("requirement_gap_id")
                    or row.get("gap_id")
                ),
                strategy=strategy,
                decision_ref=_required_text(row.get("decision_id")),
                expected_value=_float(row.get("expected_value")),
                expected_cost=max(0.0, _float(row.get("expected_cost"))),
                value_unit=_optional_text(metadata.get("voi_value_unit")),
            )
        )
    grouped: dict[str, list[_RankedVOI]] = {}
    wildcard: list[_RankedVOI] = []
    for item in ranked:
        if item.gap_id:
            grouped.setdefault(item.gap_id, []).append(item)
        else:
            wildcard.append(item)
    result: dict[str, tuple[_RankedVOI, ...]] = {}
    for gap_id, items in grouped.items():
        result[gap_id] = tuple(sorted(items, key=_rank_sort_key))
    if wildcard:
        result["*"] = tuple(sorted(wildcard, key=_rank_sort_key))
    return result


def _measurement_ranked_voi_from_cas(
    binding: MeasurementVOIRankingBinding,
    *,
    run_id: str,
    gaps: Sequence[AcquisitionGap],
    at: datetime,
) -> _RankedVOI | None:
    """Reopen and recompute one exact measurement recommendation from CAS."""
    matching_gaps = tuple(gap for gap in gaps if gap.gap_id == binding.gap_id)
    if (
        len(matching_gaps) != 1
        or binding.strategy not in _eligible_strategies(matching_gaps[0])
        or at.utcoffset() is None
    ):
        return None

    try:
        import polisyos.scientist.methods.search as search

        report_ref = binding.report_ref
        if (
            report_ref.kind != search.VOI_RUN_REPORT_KIND
            or report_ref.media_type != "application/json"
            or report_ref.manifest_profile_sha256 is None
            or not binding.store.verify(report_ref).ok
        ):
            return None
        report = search.load_voi_run_report(binding.store, report_ref)
        if report.run_id != run_id:
            return None
        measurement_records = tuple(
            row
            for row in report.decisions
            if row.decision_type is search.VOIDecisionType.MEASUREMENT
        )
        if len(measurement_records) != 1:
            return None
        (measurement,) = measurement_records

        role_by_kind = {
            search.MeasurementDecisionBasis.ARTIFACT_KIND: search.MEASUREMENT_BASIS_REF,
            search.MeasurementExperiment.ARTIFACT_KIND: search.MEASUREMENT_EXPERIMENT_REF,
            search.MeasurementCostBasis.ARTIFACT_KIND: search.MEASUREMENT_COST_REF,
        }
        selected_inputs: dict[str, artifacts.ArtifactRef] = {}
        for ref in measurement.input_refs:
            role = role_by_kind.get(ref.kind)
            if (
                role is None
                or role in selected_inputs
                or ref.media_type != "application/json"
                or ref.manifest_profile_sha256 is None
                or not binding.store.verify(ref).ok
            ):
                return None
            selected_inputs[role] = ref
        if set(selected_inputs) != set(role_by_kind.values()):
            return None

        projection = search.read_measurement_decision(
            binding.store,
            report,
            report_ref=report_ref,
            run_id=report.run_id,
            selected_inputs=selected_inputs,
        )
        if (
            projection is None
            or projection.status != "available"
            or projection.limitation is not None
            or projection.reasons
            or projection.authority != "recommendation_only"
        ):
            return None
        objectives = tuple(
            row for row in projection.objectives if row.objective == binding.objective_id
        )
        if len(objectives) != 1:
            return None
        (objective,) = objectives
        request = objective.request
        cost_basis = projection.cost_basis
        if (
            request is None
            or objective.next_action != "request_measurement"
            or objective.limitation is not None
            or not request.changes
            or cost_basis is None
            or request.cost_unit != objective.loss_unit
            or cost_basis.unit != objective.loss_unit
            or request.cost_ceiling != cost_basis.cost_ceiling
            or not math.isfinite(cost_basis.total)
            or cost_basis.total < 0
            or cost_basis.total > cost_basis.cost_ceiling
            or objective.net_value is None
            or not math.isfinite(objective.net_value)
            or objective.net_value <= 0
            or projection.on_time_probability is None
            or not math.isfinite(projection.on_time_probability)
            or not 0 <= projection.on_time_probability <= 1
            or not request.deadline > at
        ):
            return None
        basis = artifacts.validate_core_model_json_artifact(
            search.MeasurementDecisionBasis,
            binding.store,
            selected_inputs[search.MEASUREMENT_BASIS_REF],
        )
        if basis.decision_id != projection.decision_id or basis.as_of > at:
            return None
        if basis.acquisition_target_digest != binding.target_digest(
            run_id=run_id,
            gap=matching_gaps[0],
            strategy=binding.strategy,
            objective_id=binding.objective_id,
        ):
            return None
        if basis.scope is None or request.scope != basis.scope or projection.scope != basis.scope:
            return None
        if _measurement_request_source_key(request.model_dump(mode="json")) is None:
            return None
        return _RankedVOI(
            gap_id=binding.gap_id,
            strategy=binding.strategy.value,
            decision_ref=f"{measurement.decision_id}:{binding.objective_id}",
            expected_value=objective.net_value,
            expected_cost=cost_basis.total,
            value_unit=objective.loss_unit,
        )
    except (KeyError, TypeError, ValueError, OSError, core_errors.PolicyOSError):
        return None


def _measurement_request_source_key(request: Mapping[str, Any]) -> tuple[str, ...] | None:
    source = _measurement_artifact_identity(request.get("source"))
    if source is None:
        return None
    components = request.get("component_sources")
    if not components:
        return (source,)
    if not isinstance(components, Mapping) or len(components) < 2:
        return None
    identities = tuple(
        identity
        for identity in (_measurement_artifact_identity(ref) for ref in components.values())
        if identity is not None
    )
    if len(identities) != len(components) or len(set(identities)) != len(identities):
        return None
    if source in identities:
        return None
    return tuple(sorted(identities))


def _measurement_artifact_identity(value: object) -> str | None:
    if not isinstance(value, Mapping):
        return None
    artifact_id = _optional_text(value.get("artifact_id"))
    kind = _optional_text(value.get("kind"))
    media_type = _optional_text(value.get("media_type"))
    profile = _optional_text(value.get("manifest_profile_sha256"))
    if not artifact_id or not kind or not media_type or not profile:
        return None
    return "|".join((artifact_id, kind, media_type, profile))


def _ranked_strategy_records(
    *,
    gap: AcquisitionGap,
    eligible_values: set[str],
    ranked: Sequence[_RankedVOI],
) -> tuple[AcquisitionStrategyRecord, ...]:
    records: list[AcquisitionStrategyRecord] = []
    for index, item in enumerate(sorted(ranked, key=_rank_sort_key), start=1):
        eligible = item.strategy in eligible_values
        records.append(
            AcquisitionStrategyRecord(
                strategy=item.strategy,
                eligible=eligible,
                eligibility_reason=(
                    "eligible_after_gap_authority_gate_matrix"
                    if eligible
                    else _ineligibility_reason(
                        strategy=item.strategy,
                        gap=gap,
                        eligible_values=eligible_values,
                    )
                ),
                mandatory_gate_state=gap.mandatory_gate_state,
                voi_decision_ref=item.decision_ref,
                voi_rank=index,
                voi_expected_value=item.expected_value,
                voi_expected_cost=item.expected_cost,
                voi_value_unit=item.value_unit,
                next_action=_action_for_strategy_key(item.strategy) if eligible else None,
            )
        )
    return tuple(records)


def _recommended_strategy(
    *,
    gap: AcquisitionGap,
    eligible: Sequence[AcquisitionStrategy],
    ranked_records: Sequence[AcquisitionStrategyRecord],
) -> AcquisitionStrategy:
    ranked_eligible = [
        AcquisitionStrategy(record.strategy)
        for record in ranked_records
        if record.eligible and record.strategy in {strategy.value for strategy in eligible}
    ]
    if gap.mandatory_gate_state is MandatoryGateState.NON_OVERRIDABLE:
        remediations = set(_required_remediation_strategies(gap.gap_type))
        for strategy in ranked_eligible:
            if strategy in remediations:
                return strategy
        if not ranked_records:
            for strategy in _default_priority(gap.gap_type):
                if strategy in remediations:
                    return strategy
        return AcquisitionStrategy.CLOSEOUT_BLOCK
    if ranked_eligible:
        return ranked_eligible[0]
    for strategy in _default_priority(gap.gap_type):
        if strategy in eligible:
            return strategy
    return AcquisitionStrategy.CLOSEOUT_BLOCK


def _default_priority(gap_type: AcquisitionGapType) -> tuple[AcquisitionStrategy, ...]:
    base = {
        AcquisitionGapType.LEGAL_CORPUS_COVERAGE: (
            AcquisitionStrategy.LEGAL_CORPUS_EXPANSION,
            AcquisitionStrategy.AGENCY_REQUEST,
            AcquisitionStrategy.ACADEMIC_RETRIEVAL,
            AcquisitionStrategy.RERUN,
            AcquisitionStrategy.ACCEPTED_DEFICIT,
            AcquisitionStrategy.PUBLISH_WITH_LIMITATION,
            AcquisitionStrategy.CLOSEOUT_BLOCK,
        ),
        AcquisitionGapType.LEGAL_COMPETENCE_AUTHORITY: (
            AcquisitionStrategy.LEGAL_CORPUS_EXPANSION,
            AcquisitionStrategy.AGENCY_REQUEST,
            AcquisitionStrategy.PUBLISH_WITH_LIMITATION,
            AcquisitionStrategy.ACCEPTED_DEFICIT,
            AcquisitionStrategy.CLOSEOUT_BLOCK,
        ),
        AcquisitionGapType.SCENARIO_SOURCE_FAMILY: (
            AcquisitionStrategy.SOURCE_CONTRACT_REMEDIATION,
            AcquisitionStrategy.PUBLIC_REGISTRY,
            AcquisitionStrategy.AGENCY_REQUEST,
            AcquisitionStrategy.PRODUCTION_SNAPSHOT_BUILD,
            AcquisitionStrategy.PROXY_WITH_DEGRADED_AUTHORITY,
            AcquisitionStrategy.ACCEPTED_DEFICIT,
            AcquisitionStrategy.CLOSEOUT_BLOCK,
        ),
        AcquisitionGapType.DATA_SNAPSHOT_RELEASE: (
            AcquisitionStrategy.PRODUCTION_SNAPSHOT_BUILD,
            AcquisitionStrategy.RERUN,
            AcquisitionStrategy.AGENCY_REQUEST,
            AcquisitionStrategy.ACCEPTED_DEFICIT,
            AcquisitionStrategy.PUBLISH_WITH_LIMITATION,
            AcquisitionStrategy.CLOSEOUT_BLOCK,
        ),
        AcquisitionGapType.FACET: (
            AcquisitionStrategy.PRODUCTION_SNAPSHOT_BUILD,
            AcquisitionStrategy.SOURCE_CONTRACT_REMEDIATION,
            AcquisitionStrategy.AGENCY_REQUEST,
            AcquisitionStrategy.PROXY_WITH_DEGRADED_AUTHORITY,
            AcquisitionStrategy.ACCEPTED_DEFICIT,
            AcquisitionStrategy.PUBLISH_WITH_LIMITATION,
            AcquisitionStrategy.CLOSEOUT_BLOCK,
        ),
        AcquisitionGapType.METHOD_OBLIGATION: (
            AcquisitionStrategy.RERUN,
            AcquisitionStrategy.METHOD_REMEDIATION,
            AcquisitionStrategy.ACADEMIC_RETRIEVAL,
            AcquisitionStrategy.ACCEPTED_DEFICIT,
            AcquisitionStrategy.PUBLISH_WITH_LIMITATION,
            AcquisitionStrategy.CLOSEOUT_BLOCK,
        ),
        AcquisitionGapType.ACADEMIC_SCHOLAR_SUPPORT: (
            AcquisitionStrategy.ACADEMIC_RETRIEVAL,
            AcquisitionStrategy.ACCEPTED_DEFICIT,
            AcquisitionStrategy.PUBLISH_WITH_LIMITATION,
            AcquisitionStrategy.RERUN,
            AcquisitionStrategy.CLOSEOUT_BLOCK,
        ),
        AcquisitionGapType.PARTICIPATION_AFFECTED_PERSON_CLAIM: (
            AcquisitionStrategy.CONSULTATION,
            AcquisitionStrategy.SURVEY,
            AcquisitionStrategy.AGENCY_REQUEST,
            AcquisitionStrategy.PUBLISH_WITH_LIMITATION,
            AcquisitionStrategy.ACCEPTED_DEFICIT,
            AcquisitionStrategy.CLOSEOUT_BLOCK,
        ),
        AcquisitionGapType.COUNTEREVIDENCE_REBUTTAL: (
            AcquisitionStrategy.ACADEMIC_RETRIEVAL,
            AcquisitionStrategy.AGENCY_REQUEST,
            AcquisitionStrategy.PUBLIC_REGISTRY,
            AcquisitionStrategy.RERUN,
            AcquisitionStrategy.ACCEPTED_DEFICIT,
            AcquisitionStrategy.PUBLISH_WITH_LIMITATION,
            AcquisitionStrategy.CLOSEOUT_BLOCK,
        ),
        AcquisitionGapType.COST_SLA_RUNTIME_DEGRADATION: (
            AcquisitionStrategy.RERUN,
            AcquisitionStrategy.PUBLISH_WITH_LIMITATION,
            AcquisitionStrategy.ACCEPTED_DEFICIT,
            AcquisitionStrategy.CLOSEOUT_BLOCK,
        ),
    }
    return base[gap_type]


def _ordered_strategy_records(
    *,
    recommended: AcquisitionStrategy,
    eligible: Sequence[AcquisitionStrategy],
    ranked_records: Sequence[AcquisitionStrategyRecord],
    mandatory_gate_state: MandatoryGateState,
) -> tuple[AcquisitionStrategyRecord, ...]:
    by_strategy = {record.strategy: record for record in ranked_records if record.eligible}
    rows: list[AcquisitionStrategyRecord] = []
    for strategy in (recommended, *eligible):
        if strategy.value in {row.strategy for row in rows}:
            continue
        rows.append(
            by_strategy.get(strategy.value)
            or AcquisitionStrategyRecord(
                strategy=strategy.value,
                eligible=True,
                eligibility_reason="eligible_after_gap_authority_gate_matrix",
                mandatory_gate_state=mandatory_gate_state,
                next_action=_action_for_strategy(strategy),
            )
        )
    return tuple(rows)


def _ineligible_strategy_values(
    eligible_values: set[str],
    ranked: Sequence[_RankedVOI],
) -> list[str]:
    values = {
        strategy.value for strategy in AcquisitionStrategy if strategy.value not in eligible_values
    }
    values.update(item.strategy for item in ranked if item.strategy not in eligible_values)
    return sorted(values)


def _ineligibility_reason(
    *,
    strategy: str,
    gap: AcquisitionGap,
    eligible_values: set[str],
) -> str:
    if strategy not in {item.value for item in AcquisitionStrategy}:
        return "strategy_not_in_adr_0166_taxonomy"
    if gap.mandatory_gate_state is MandatoryGateState.NON_OVERRIDABLE:
        return "non_overridable_mandatory_gate_dominates_voi"
    if (
        strategy == AcquisitionStrategy.PUBLISH_WITH_LIMITATION.value
        and not gap.limitation_permitted
    ):
        return "authority_profile_does_not_permit_public_limitation"
    if strategy not in eligible_values:
        return "strategy_not_eligible_for_gap_authority_gate_matrix"
    return "eligible"


def _dedupe_strategies(
    strategies: Iterable[AcquisitionStrategy],
) -> tuple[AcquisitionStrategy, ...]:
    deduped: list[AcquisitionStrategy] = []
    for strategy in strategies:
        if strategy not in deduped:
            deduped.append(strategy)
    return tuple(deduped)


def _disposition_for_strategy(strategy: AcquisitionStrategy) -> AcquisitionDisposition:
    if strategy is AcquisitionStrategy.CLOSEOUT_BLOCK:
        return AcquisitionDisposition.CLOSEOUT_BLOCK
    if strategy is AcquisitionStrategy.ACCEPTED_DEFICIT:
        return AcquisitionDisposition.ACCEPTED_DEFICIT
    if strategy is AcquisitionStrategy.PUBLISH_WITH_LIMITATION:
        return AcquisitionDisposition.PUBLISH_WITH_LIMITATION
    if strategy is AcquisitionStrategy.PROXY_WITH_DEGRADED_AUTHORITY:
        return AcquisitionDisposition.PROXY_WITH_LIMITATION
    if strategy is AcquisitionStrategy.RERUN:
        return AcquisitionDisposition.RERUN
    return AcquisitionDisposition.ACQUIRE


def _next_action(
    *,
    gap: AcquisitionGap,
    strategy: AcquisitionStrategy,
    disposition: AcquisitionDisposition,
) -> AcquisitionNextAction:
    owner = gap.decision_owner_ref or _decision_owner(gap, disposition)
    return AcquisitionNextAction(
        action=_action_for_strategy(strategy),
        strategy=strategy.value,
        owner=owner,
        message=_next_action_message(gap=gap, strategy=strategy, disposition=disposition),
        producer_expected=_producer_expected(strategy),
        commit_required=_commit_required(disposition),
        blocks_closeout=disposition is AcquisitionDisposition.CLOSEOUT_BLOCK,
        evidence_ref=f"quality_evidence/acquisition_planner/{_slug(gap.gap_id)}.json",
    )


def _action_for_strategy(strategy: AcquisitionStrategy) -> str:
    return _action_for_strategy_key(strategy.value)


def _action_for_strategy_key(strategy: str) -> str:
    actions = {
        AcquisitionStrategy.CLOSEOUT_BLOCK.value: "block_closeout",
        AcquisitionStrategy.ACCEPTED_DEFICIT.value: "accept_deficit",
        AcquisitionStrategy.PUBLISH_WITH_LIMITATION.value: "record_public_limitation",
        AcquisitionStrategy.PROXY_WITH_DEGRADED_AUTHORITY.value: "proxy_with_limitation",
        AcquisitionStrategy.RERUN.value: "rerun",
        AcquisitionStrategy.SOURCE_CONTRACT_REMEDIATION.value: "remediate_source_contract",
        AcquisitionStrategy.PRODUCTION_SNAPSHOT_BUILD.value: "build_production_snapshot",
        AcquisitionStrategy.METHOD_REMEDIATION.value: "remediate_method_obligation",
    }
    return actions.get(strategy, "acquire_evidence")


def _next_action_message(
    *,
    gap: AcquisitionGap,
    strategy: AcquisitionStrategy,
    disposition: AcquisitionDisposition,
) -> str:
    if disposition is AcquisitionDisposition.CLOSEOUT_BLOCK:
        return (
            f"Block closeout for {gap.claim_ref}; non-overridable acquisition "
            "gap cannot be bypassed by VOI ranking."
        )
    if disposition is AcquisitionDisposition.ACCEPTED_DEFICIT:
        return f"Record accepted evidence deficit for {gap.claim_ref}."
    if disposition in {
        AcquisitionDisposition.PUBLISH_WITH_LIMITATION,
        AcquisitionDisposition.PROXY_WITH_LIMITATION,
    }:
        return (
            f"Require governed owner commit and visible limitation before {gap.claim_ref} "
            "can use proxy or limited publication."
        )
    if disposition is AcquisitionDisposition.RERUN:
        return f"Rerun required producer path for {gap.claim_ref}."
    return f"Acquire or remediate evidence via {strategy.value} for {gap.claim_ref}."


def _decision_owner(gap: AcquisitionGap, disposition: AcquisitionDisposition) -> str:
    if disposition is AcquisitionDisposition.CLOSEOUT_BLOCK:
        return "automatic_closeout_block"
    if disposition in {
        AcquisitionDisposition.ACCEPTED_DEFICIT,
        AcquisitionDisposition.PUBLISH_WITH_LIMITATION,
        AcquisitionDisposition.PROXY_WITH_LIMITATION,
    }:
        if gap.authority_level is AuthorityLevel.RESEARCH:
            return "researcher_or_review_owner"
        if gap.authority_level is AuthorityLevel.PRODUCTION:
            return "production_governance_human_decision_owner"
        return "governed_human_decision_owner"
    if gap.authority_level is AuthorityLevel.RESEARCH:
        return "runtime_planner"
    if gap.authority_level is AuthorityLevel.PRODUCTION:
        return "production_governance_owner"
    return "governed_workflow_owner"


def _commit_authority(gap: AcquisitionGap, disposition: AcquisitionDisposition) -> str:
    if disposition is AcquisitionDisposition.CLOSEOUT_BLOCK:
        return "automatic_block"
    if disposition in {
        AcquisitionDisposition.ACCEPTED_DEFICIT,
        AcquisitionDisposition.PUBLISH_WITH_LIMITATION,
        AcquisitionDisposition.PROXY_WITH_LIMITATION,
    }:
        if gap.authority_level is AuthorityLevel.RESEARCH:
            return "researcher_commit_required"
        return "human_governed_commit_required"
    return "advisory_recommendation_only"


def _commit_required(disposition: AcquisitionDisposition) -> bool:
    return disposition in {
        AcquisitionDisposition.ACCEPTED_DEFICIT,
        AcquisitionDisposition.PUBLISH_WITH_LIMITATION,
        AcquisitionDisposition.PROXY_WITH_LIMITATION,
    }


def _producer_expected(strategy: AcquisitionStrategy) -> str | None:
    producers = {
        AcquisitionStrategy.PUBLIC_REGISTRY: "fabric.public_registry",
        AcquisitionStrategy.AGENCY_REQUEST: "fabric.agency_request",
        AcquisitionStrategy.SURVEY: "scientist.participation.survey",
        AcquisitionStrategy.CONSULTATION: "scientist.participation.consultation",
        AcquisitionStrategy.LEGAL_CORPUS_EXPANSION: "lex.normpack",
        AcquisitionStrategy.ACADEMIC_RETRIEVAL: "scholar.search",
        AcquisitionStrategy.PRODUCTION_SNAPSHOT_BUILD: "data_forge.snapshot",
        AcquisitionStrategy.SOURCE_CONTRACT_REMEDIATION: "fabric.source_contract",
        AcquisitionStrategy.METHOD_REMEDIATION: "foundry.method",
        AcquisitionStrategy.RERUN: "scientist.orchestration.rerun",
    }
    return producers.get(strategy)


def _limitation_ref(gap: AcquisitionGap, disposition: AcquisitionDisposition) -> str | None:
    if disposition in {
        AcquisitionDisposition.PUBLISH_WITH_LIMITATION,
        AcquisitionDisposition.PROXY_WITH_LIMITATION,
    }:
        return f"limitation:{gap.gap_id}"
    return None


def _accepted_deficit_ref(
    gap: AcquisitionGap,
    disposition: AcquisitionDisposition,
) -> str | None:
    if disposition is AcquisitionDisposition.ACCEPTED_DEFICIT:
        return f"accepted_deficit:{gap.gap_id}"
    return None


def _blocker_ref(gap: AcquisitionGap, disposition: AcquisitionDisposition) -> str | None:
    if disposition is AcquisitionDisposition.CLOSEOUT_BLOCK:
        return f"blocker:{gap.gap_id}:closeout_block"
    return None


def _record_status(
    disposition: AcquisitionDisposition,
) -> Literal["ready", "limited", "blocked"]:
    if disposition is AcquisitionDisposition.CLOSEOUT_BLOCK:
        return "blocked"
    if disposition in {
        AcquisitionDisposition.ACCEPTED_DEFICIT,
        AcquisitionDisposition.PUBLISH_WITH_LIMITATION,
        AcquisitionDisposition.PROXY_WITH_LIMITATION,
    }:
        return "limited"
    return "ready"


def _public_projection_effect(disposition: AcquisitionDisposition) -> str:
    effects = {
        AcquisitionDisposition.CLOSEOUT_BLOCK: "publication_and_closeout_blocked",
        AcquisitionDisposition.ACCEPTED_DEFICIT: "missing_evidence_explicit",
        AcquisitionDisposition.PUBLISH_WITH_LIMITATION: "public_limitation_required",
        AcquisitionDisposition.PROXY_WITH_LIMITATION: "public_proxy_limitation_required",
        AcquisitionDisposition.RERUN: "pending_rerun_before_publication_change",
        AcquisitionDisposition.ACQUIRE: "no_public_effect_until_producer_output",
    }
    return effects[disposition]


def _terminal_deficit_id(record: AcquisitionActionRecord) -> str | None:
    return record.blocker_ref or record.limitation_ref or record.accepted_deficit_ref


def _deficit_disposition(disposition: AcquisitionDisposition) -> str | None:
    if disposition is AcquisitionDisposition.CLOSEOUT_BLOCK:
        return "hard_block"
    if disposition in {
        AcquisitionDisposition.PUBLISH_WITH_LIMITATION,
        AcquisitionDisposition.PROXY_WITH_LIMITATION,
    }:
        return "publish_with_limitation"
    if disposition is AcquisitionDisposition.ACCEPTED_DEFICIT:
        return "accepted_deficit"
    return None


def _support_cap(disposition: AcquisitionDisposition) -> str | None:
    if disposition is AcquisitionDisposition.CLOSEOUT_BLOCK:
        return "blocked"
    if disposition in {
        AcquisitionDisposition.PUBLISH_WITH_LIMITATION,
        AcquisitionDisposition.PROXY_WITH_LIMITATION,
    }:
        return "proxy_with_limitation"
    if disposition is AcquisitionDisposition.ACCEPTED_DEFICIT:
        return "context_only"
    return None


def _readiness_cap(disposition: AcquisitionDisposition) -> str | None:
    if disposition is AcquisitionDisposition.CLOSEOUT_BLOCK:
        return "blocked"
    if disposition in {
        AcquisitionDisposition.PUBLISH_WITH_LIMITATION,
        AcquisitionDisposition.PROXY_WITH_LIMITATION,
    }:
        return "external_briefing"
    if disposition is AcquisitionDisposition.ACCEPTED_DEFICIT:
        return "analyst_advisory"
    return None


def _max_audience(disposition: AcquisitionDisposition) -> str | None:
    if disposition is AcquisitionDisposition.CLOSEOUT_BLOCK:
        return "none"
    if disposition in {
        AcquisitionDisposition.PUBLISH_WITH_LIMITATION,
        AcquisitionDisposition.PROXY_WITH_LIMITATION,
    }:
        return "public_with_limitation"
    if disposition is AcquisitionDisposition.ACCEPTED_DEFICIT:
        return "internal_or_research"
    return None


def _audience_scope(record: AcquisitionActionRecord) -> str:
    if record.authority_level is AuthorityLevel.RESEARCH:
        return "research"
    if record.terminal_disposition in {
        AcquisitionDisposition.PUBLISH_WITH_LIMITATION,
        AcquisitionDisposition.PROXY_WITH_LIMITATION,
    }:
        return "public_with_limitation"
    if record.terminal_disposition is AcquisitionDisposition.CLOSEOUT_BLOCK:
        return "blocked"
    return "runtime"


def _public_limitation_note(record: AcquisitionActionRecord) -> str | None:
    if record.terminal_disposition in {
        AcquisitionDisposition.PUBLISH_WITH_LIMITATION,
        AcquisitionDisposition.PROXY_WITH_LIMITATION,
    }:
        return (
            "Publication requires an externally visible limitation; the acquisition "
            "record is routing evidence, not domain evidence."
        )
    if record.terminal_disposition is AcquisitionDisposition.ACCEPTED_DEFICIT:
        return "Missing evidence must remain explicit wherever this claim is summarized."
    return None


def _scorecard_gate(
    record: AcquisitionActionRecord,
    *,
    canary_kind: str,
) -> dict[str, Any]:
    serious = _normalized(canary_kind) in _SERIOUS_AUTHORITY_LEVELS
    if record.terminal_disposition is AcquisitionDisposition.CLOSEOUT_BLOCK:
        return _gate(
            record=record,
            status="fail",
            blocking=True,
            code="acquisition_planner_closeout_block",
            message=(
                "Acquisition planner emitted a closeout block; VOI ranking cannot "
                "route around a non-overridable or authority-blocking gap."
            ),
            closeout_effect="closeout_blocked",
        )
    if record.terminal_disposition in {
        AcquisitionDisposition.PUBLISH_WITH_LIMITATION,
        AcquisitionDisposition.PROXY_WITH_LIMITATION,
    }:
        return _gate(
            record=record,
            status="warn" if serious else "pass",
            blocking=False,
            code="acquisition_planner_limitation_requires_commit",
            message=(
                "Acquisition planner recommends proxy or publication limitation; "
                "governed owner commit and visible limitation are required."
            ),
            closeout_effect="limited_closeout",
        )
    if record.terminal_disposition is AcquisitionDisposition.ACCEPTED_DEFICIT:
        return _gate(
            record=record,
            status="pass",
            blocking=False,
            code="acquisition_planner_accepted_deficit_recorded",
            message="Acquisition planner recorded an explicit accepted deficit.",
            closeout_effect="accepted_deficit",
        )
    return _gate(
        record=record,
        status="pass",
        blocking=False,
        code="acquisition_planner_next_action_recorded",
        message="Acquisition planner recorded an eligible next action.",
        closeout_effect="pending_acquisition",
    )


def _gate(
    *,
    record: AcquisitionActionRecord,
    status: Literal["pass", "warn", "fail"],
    blocking: bool,
    code: str,
    message: str,
    closeout_effect: str,
) -> dict[str, Any]:
    return {
        "name": "policy_design_acquisition_planner",
        "stage": "runtime",
        "code": code,
        "status": status,
        "layer": ACQUISITION_PLANNER_GATE_LAYER,
        "phase": ACQUISITION_PLANNER_GATE_PHASE,
        "message": message,
        "evidence_ref": record.evidence_ref,
        "next_action": record.next_actions[0].message if record.next_actions else None,
        "blocking": blocking,
        "claim_ref": record.claim_ref,
        "gap_id": record.gap_id,
        "recommended_strategy": record.recommended_strategy.value,
        "terminal_disposition": record.terminal_disposition.value,
        "closeout_effect": closeout_effect,
        "publication_effect": record.public_projection_effect,
        "owner": record.decision_owner_ref or record.decision_owner,
    }


def _coerce_reports(
    value: AcquisitionPlannerReport | Mapping[str, Any] | None,
) -> tuple[AcquisitionPlannerReport, ...]:
    if value is None:
        return ()
    if isinstance(value, AcquisitionPlannerReport):
        return (value,)
    if not isinstance(value, Mapping):
        return ()
    if "acquisition_records" in value:
        try:
            return (AcquisitionPlannerReport.model_validate(value),)
        except Exception:
            return ()
    return acquisition_planner_reports_from_quality_evidence(value)


def _iter_report_payloads(value: Mapping[str, Any]) -> Iterable[Mapping[str, Any]]:
    for key in _REPORT_KEYS:
        payload = value.get(key)
        if isinstance(payload, Mapping):
            yield payload
        elif isinstance(payload, Sequence) and not isinstance(payload, (str, bytes, bytearray)):
            for item in payload:
                if isinstance(item, Mapping):
                    yield item
    case = value.get("policy_design_case")
    if isinstance(case, Mapping):
        yield from _iter_report_payloads(case)


def _report_summary(records: Sequence[AcquisitionActionRecord]) -> dict[str, int]:
    return {
        "record_count": len(records),
        "eligible_strategy_count": sum(len(record.eligible_strategies) for record in records),
        "ineligible_strategy_count": sum(len(record.ineligible_strategies) for record in records),
        "limited": sum(1 for record in records if record.status == "limited"),
        "blocked": sum(1 for record in records if record.status == "blocked"),
        "accepted_deficit": sum(
            1
            for record in records
            if record.terminal_disposition is AcquisitionDisposition.ACCEPTED_DEFICIT
        ),
        "acquire": sum(
            1 for record in records if record.terminal_disposition is AcquisitionDisposition.ACQUIRE
        ),
        "rerun": sum(
            1 for record in records if record.terminal_disposition is AcquisitionDisposition.RERUN
        ),
    }


def _voi_ranking_ref(voi_report: BaseModel | Mapping[str, Any] | None) -> str | None:
    payload = _model_or_mapping(voi_report)
    if not payload:
        return None
    metadata = payload.get("metadata") if isinstance(payload.get("metadata"), Mapping) else {}
    explicit = _optional_text(
        metadata.get("artifact_ref")
        or metadata.get("voi_ranking_ref")
        or payload.get("voi_ranking_ref")
        or payload.get("artifact_ref")
    )
    if explicit:
        return explicit
    run_id = _optional_text(payload.get("run_id"))
    return f"voi://{run_id}" if run_id else None


def _model_or_mapping(value: BaseModel | Mapping[str, Any] | None) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, Mapping):
        return dict(value)
    return {}


def _spec_payload(value: BaseModel | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, Mapping):
        return dict(value)
    raise TypeError("compiled requirement specs must be mappings or Pydantic models")


def _metadata(payload: Mapping[str, Any]) -> dict[str, Any]:
    metadata = payload.get("metadata")
    return dict(metadata) if isinstance(metadata, Mapping) else {}


def _mapping_rows(value: object) -> list[Mapping[str, Any]]:
    if isinstance(value, Mapping):
        return [value]
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [item for item in value if isinstance(item, Mapping)]
    return []


def _requirement_id(payload: Mapping[str, Any]) -> str:
    return _required_text(
        payload.get("requirement_id")
        or payload.get("data_requirement_id")
        or payload.get("method_requirement_ref")
        or payload.get("legal_requirement_ref")
        or payload.get("compiled_requirement_ref")
    )


def _claim_ref(payload: Mapping[str, Any]) -> str:
    return _required_text(payload.get("claim_ref") or payload.get("claim_id"))


def _authority_level_from_spec(payload: Mapping[str, Any]) -> AuthorityLevel:
    metadata = _metadata(payload)
    tokens = [
        metadata.get("authority_level"),
        payload.get("authority_level"),
        payload.get("authority_profile_ref"),
        payload.get("authority_profile"),
        payload.get("authority_profile_refs"),
    ]
    for token in _flatten_text(tokens):
        normalized = _normalized(token)
        if any(marker in normalized for marker in ("production", "publishable", "regulated")):
            return AuthorityLevel.PRODUCTION
        if any(marker in normalized for marker in ("governed", "official", "serious")):
            return AuthorityLevel.GOVERNED
    return AuthorityLevel.RESEARCH


def _gap_type_from_payload(
    payload: Mapping[str, Any],
    *,
    default: AcquisitionGapType,
) -> AcquisitionGapType:
    metadata = _metadata(payload)
    value = (
        metadata.get("acquisition_gap_type")
        or metadata.get("gap_type")
        or payload.get("acquisition_gap_type")
        or payload.get("gap_type")
    )
    if value is None:
        return default
    return AcquisitionGapType(_strategy_key(value) or str(value))


def _gate_state_from_payload(
    payload: Mapping[str, Any],
    *,
    default: MandatoryGateState,
) -> MandatoryGateState:
    metadata = _metadata(payload)
    value = (
        metadata.get("mandatory_gate_state")
        or metadata.get("acquisition_mandatory_gate_state")
        or payload.get("mandatory_gate_state")
        or payload.get("acquisition_mandatory_gate_state")
    )
    if value is None:
        return default
    return MandatoryGateState(_strategy_key(value) or str(value))


def _limitation_permitted_from_payload(
    payload: Mapping[str, Any],
    *,
    default: bool,
) -> bool:
    metadata = _metadata(payload)
    value = (
        metadata.get("limitation_permitted")
        if "limitation_permitted" in metadata
        else payload.get("limitation_permitted")
        if "limitation_permitted" in payload
        else None
    )
    return _bool(value, default)


def _requirement_gap_id(
    *,
    family: RequirementGapFamily,
    requirement_id: str,
) -> str:
    return f"requirement-gap:{family.value}:{requirement_id}"


def _artifact_id(value: str) -> str | None:
    text = str(value).strip()
    if text.startswith("sha256:"):
        return text
    if text.startswith("cas://sha256:"):
        return text.removeprefix("cas://")
    return None


def _rows(value: object) -> list[dict[str, Any]]:
    if isinstance(value, Mapping):
        return [dict(value)]
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [dict(item) for item in value if isinstance(item, Mapping)]
    return []


def _authority_boundary() -> dict[str, tuple[str, ...]]:
    return {
        "authoritative_for": (
            "gap_detected",
            "eligible_strategies",
            "ineligible_strategies",
            "voi_ranking_considered",
            "decision_owner",
            "terminal_disposition",
            "producer_expected",
            "calibration_feedback_target",
        ),
        "may_not_use_for": (
            "legal_authority",
            "source_family_satisfaction",
            "data_quality",
            "method_validity",
            "participation_representativeness",
            "claim_support",
            "closeout_pass",
        ),
    }


def _rank_sort_key(item: _RankedVOI) -> tuple[float, float, str]:
    return (-item.expected_value, item.expected_cost, item.strategy)


def _strategy_key(value: object) -> str | None:
    text = _optional_text(value)
    if text is None:
        return None
    return text.casefold().replace("-", "_").replace(" ", "_")


def _required_text(value: object) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError("required text value cannot be blank")
    return text


def _optional_text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _flatten_text(values: Iterable[object]) -> tuple[str, ...]:
    flattened: list[str] = []
    for value in values:
        flattened.extend(_text_tuple(value))
    return tuple(flattened)


def _text_tuple(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        values = (value,)
    elif isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        values = tuple(str(item) for item in value)
    else:
        values = (str(value),)
    return tuple(dict.fromkeys(item.strip() for item in values if item.strip()))


def _float(value: object) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _int(value: object) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _bool(value: object, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().casefold()
    if text in {"1", "true", "yes", "y", "on"}:
        return True
    if text in {"0", "false", "no", "n", "off"}:
        return False
    return default


def _utc(value: datetime | None = None) -> datetime:
    if value is None:
        return datetime.now(UTC).replace(microsecond=0)
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _slug(value: object) -> str:
    text = str(value or "").strip().casefold()
    chars = [char if char.isalnum() else "-" for char in text]
    slug = "-".join(part for part in "".join(chars).split("-") if part)
    return slug or "unknown"


def _normalized(value: object) -> str:
    return str(value or "").strip().casefold().replace("-", "_").replace(" ", "_")


def _authority_level_from_capability_posture(value: object) -> AuthorityLevel:
    normalized = _normalized(value)
    if normalized == "production":
        return AuthorityLevel.PRODUCTION
    if normalized in {"governed", "governed_pilot", "serious_runtime"}:
        return AuthorityLevel.GOVERNED
    return AuthorityLevel.RESEARCH


def _capability_failure_gap_type(gap_type: str, status: str) -> AcquisitionGapType:
    normalized_gap = _normalized(gap_type)
    normalized_status = _normalized(status)
    if normalized_gap in {"construct_gap", "source_gap", "acquisition_gap"}:
        return AcquisitionGapType.SCENARIO_SOURCE_FAMILY
    if normalized_gap == "legal_authority_gap":
        return AcquisitionGapType.LEGAL_COMPETENCE_AUTHORITY
    if normalized_gap in {"freshness_gap", "sample_size_gap", "rights_gap"}:
        return AcquisitionGapType.DATA_SNAPSHOT_RELEASE
    if normalized_gap == "construct_validity_gap":
        return AcquisitionGapType.FACET
    if normalized_status == "blocked_rights_boundary":
        return AcquisitionGapType.DATA_SNAPSHOT_RELEASE
    if normalized_status == "blocked_authority_boundary":
        return AcquisitionGapType.LEGAL_COMPETENCE_AUTHORITY
    return AcquisitionGapType.SCENARIO_SOURCE_FAMILY


def _capability_failure_gate_state(
    node: object,
    authority_level: AuthorityLevel,
) -> MandatoryGateState:
    if authority_level is AuthorityLevel.RESEARCH:
        return MandatoryGateState.NONE
    if str(getattr(node, "severity", "")).startswith("blocking"):
        return MandatoryGateState.NON_OVERRIDABLE
    return MandatoryGateState.OVERRIDABLE_BY_GOVERNED_COMMIT


__all__ = [
    "ACQUISITION_FAMILY_DENOMINATOR",
    "ACQUISITION_PLANNER_GATE_LAYER",
    "ACQUISITION_PLANNER_GATE_PHASE",
    "ACQUISITION_PLANNER_KIND",
    "ACQUISITION_PLANNER_REPORT_KEY",
    "ACQUISITION_PLANNER_SCHEMA_NAME",
    "ACQUISITION_PLANNER_SCHEMA_VERSION",
    "ACQUISITION_RECEIPT_KIND",
    "ACQUISITION_RECEIPT_SCHEMA_VERSION",
    "AcquisitionActionRecord",
    "AcquisitionAffectedRegion",
    "AcquisitionCaptureProvenance",
    "AcquisitionCostBasisRecord",
    "AcquisitionCostLineItem",
    "AcquisitionDisposition",
    "AcquisitionFamily",
    "AcquisitionFamilyScore",
    "AcquisitionGap",
    "AcquisitionGapType",
    "AcquisitionGroundingRederivation",
    "AcquisitionJournalEntry",
    "AcquisitionNetworkCallCounter",
    "AcquisitionNextAction",
    "AcquisitionOwnerArtifact",
    "AcquisitionOwnerGateway",
    "AcquisitionPlan",
    "AcquisitionPlanner",
    "AcquisitionPlannerReport",
    "AcquisitionReceipt",
    "AcquisitionRequirementGap",
    "AcquisitionStrangleReceipt",
    "AcquisitionStrategy",
    "AcquisitionStrategyRecord",
    "AcquisitionWorldSnapshot",
    "AcquisitionWorldWriteOutcome",
    "AuthorityLevel",
    "MandatoryGateState",
    "N7DerivationBasis",
    "N7DerivationBundle",
    "N7DerivationDagBudgetProfile",
    "N7DerivationOperationNode",
    "N7DerivationRoleInput",
    "N7DerivationSourceNode",
    "N7DerivationSupplierAlternative",
    "PlannerAcquisitionCostSchedule",
    "PlannerAcquisitionCostScheduleRow",
    "RealAcquisitionOwnerGateway",
    "RecordedAcquisitionOwnerGateway",
    "RequiredDataGap",
    "RequirementGapFamily",
    "acquisition_gaps_from_capability_failure_modes",
    "acquisition_planner_reports_from_quality_evidence",
    "acquisition_planner_scorecard_gates",
    "acquisition_receipt_has_verified_emission",
    "acquisition_report_deficit_records",
    "acquisition_report_inputs",
    "acquisition_request_from_world_acquirable",
    "acquisition_strangle_receipt",
    "data_need_spec_payload",
    "grounding_coverage_requirement_gap",
    "l1_variable_availability_requirement_gap",
    "load_acquisition_planner_report",
    "load_n7_derivation_bundle",
    "load_planner_acquisition_cost_schedule",
    "n7_pending_unique_derivation_source_gaps",
    "persist_acquisition_planner_report",
    "persist_n7_derivation_bundle",
    "persist_n7_derivation_dag_budget_profile",
    "plan_evidence_acquisition",
    "plan_requirement_gap_acquisition",
    "produce_acquisition_cost_basis_record",
    "rank_acquisition_candidates_by_family",
    "requirement_gaps_from_compiled_specs",
    "run_acquisition_closed_loop",
    "validate_acquisition_receipt",
    "value_input_world_knowledge_requirement_gap",
]
