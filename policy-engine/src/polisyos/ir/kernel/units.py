"""Unit registry definitions shared by metrics, predicates, slots, and constraints."""

from __future__ import annotations

import hashlib
import json
from collections import deque
from datetime import date
from enum import Enum
from fractions import Fraction
from typing import Annotated, Generic, Literal, TypeVar

from pydantic import Field, StrictInt, StrictStr, model_validator

from .base import ID_PATTERN, KernelModel


class UnitKind(str, Enum):
    """Unit kind public type."""

    MONEY = "money"
    RATE = "rate"
    COUNT = "count"
    DURATION = "duration"
    DIMENSIONLESS = "dimensionless"
    GENERIC = "generic"


UnitKindT = TypeVar(
    "UnitKindT",
    UnitKind,
    Literal["money"],
    Literal["rate"],
    Literal["count"],
    Literal["duration"],
    Literal["dimensionless"],
    Literal["generic"],
    default=UnitKind,
)


class UnitRef(KernelModel):
    """Reference a unit-registry entry from another kernel or IR contract."""

    unit_id: str = Field(..., pattern=ID_PATTERN)


class UnitSpec(KernelModel, Generic[UnitKindT]):
    """Unit spec data model."""

    kind: UnitKindT


class MoneyUnit(UnitSpec[Literal["money"]]):
    """Money unit public type."""

    kind: Literal["money"] = "money"
    currency: str = Field(..., pattern=r"^[A-Z]{3}$")
    nominal_year: int | None = Field(None, ge=1900, le=2100)
    price_base: str | None = Field(None, max_length=64)


class RateUnit(UnitSpec[Literal["rate"]]):
    """Rate unit public type."""

    kind: Literal["rate"] = "rate"
    base: Literal["ratio", "percent"] = "ratio"


class CountUnit(UnitSpec[Literal["count"]]):
    """Count unit public type."""

    kind: Literal["count"] = "count"
    label: str | None = Field(None, max_length=64)


class DurationUnit(UnitSpec[Literal["duration"]]):
    """Duration unit public type."""

    kind: Literal["duration"] = "duration"
    unit: Literal["step", "day", "month", "quarter", "year"] = "step"


class DimensionlessUnit(UnitSpec[Literal["dimensionless"]]):
    """Dimensionless unit public type."""

    kind: Literal["dimensionless"] = "dimensionless"
    label: str | None = Field(None, max_length=64)


class GenericUnit(UnitSpec[Literal["generic"]]):
    """Generic unit public type."""

    kind: Literal["generic"] = "generic"
    label: str = Field(..., max_length=64)
    description: str | None = Field(None, max_length=200)
    dimension_id: str | None = Field(
        default=None, pattern=ID_PATTERN, exclude_if=lambda value: value is None
    )
    base_scale_numerator: StrictInt = Field(default=1, gt=0, exclude_if=lambda value: value == 1)
    base_scale_denominator: StrictInt = Field(default=1, gt=0, exclude_if=lambda value: value == 1)


UnitSpecType = Annotated[
    MoneyUnit | RateUnit | CountUnit | DurationUnit | DimensionlessUnit | GenericUnit,
    Field(discriminator="kind"),
]


class UnitConversion(KernelModel):
    """An exact, evidence-bound conversion between two registered units."""

    conversion_id: StrictStr = Field(pattern=ID_PATTERN)
    source_unit_id: StrictStr = Field(pattern=ID_PATTERN)
    target_unit_id: StrictStr = Field(pattern=ID_PATTERN)
    factor_numerator: StrictInt = Field(gt=0)
    factor_denominator: StrictInt = Field(gt=0)
    evidence_ref: StrictStr = Field(min_length=1, max_length=512)
    evidence_sha256: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    valid_from: date | None = None
    valid_through: date | None = None
    geography_id: StrictStr | None = Field(
        default=None, pattern=ID_PATTERN, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def validate_conversion(self) -> UnitConversion:
        if not self.evidence_ref.strip():
            raise ValueError("unit_conversion_evidence_ref_must_be_non_empty")
        if (self.valid_from is None) != (self.valid_through is None):
            raise ValueError("unit_conversion_validity_requires_both_bounds")
        if self.valid_from is not None and self.valid_through < self.valid_from:
            raise ValueError("unit_conversion_validity_interval_is_reversed")
        if Fraction(self.factor_numerator, self.factor_denominator).as_integer_ratio() != (
            self.factor_numerator,
            self.factor_denominator,
        ):
            raise ValueError("unit_conversion_factor_must_be_reduced")
        return self


class UnitConversionContext(KernelModel):
    """Time and geography needed to apply a context-limited conversion."""

    as_of: date | None = None
    geography_id: StrictStr | None = Field(default=None, pattern=ID_PATTERN)


class UnitConversionResolution(KernelModel):
    """Deterministic conversion path reconstructed from one registry version."""

    status: Literal["available", "unavailable"]
    factor_numerator: StrictInt | None = Field(default=None, gt=0)
    factor_denominator: StrictInt | None = Field(default=None, gt=0)
    conversion_ids: tuple[StrictStr, ...] = ()
    evidence_refs: tuple[StrictStr, ...] = ()
    evidence_sha256s: tuple[StrictStr, ...] = ()
    registry_digest: StrictStr | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    limitation: StrictStr | None = None

    @model_validator(mode="after")
    def validate_resolution(self) -> UnitConversionResolution:
        if self.status == "available":
            if (
                self.factor_numerator is None
                or self.factor_denominator is None
                or not self.conversion_ids
                or len(self.conversion_ids) != len(self.evidence_refs)
                or len(self.conversion_ids) != len(self.evidence_sha256s)
                or self.registry_digest is None
                or self.limitation is not None
            ):
                raise ValueError("available_unit_conversion_requires_complete_path")
        elif (
            self.limitation is None
            or self.conversion_ids
            or self.evidence_refs
            or self.evidence_sha256s
            or any(
                value is not None
                for value in (
                    self.factor_numerator,
                    self.factor_denominator,
                    self.registry_digest,
                )
            )
        ):
            raise ValueError("unavailable_unit_conversion_requires_limitation_only")
        return self


class UnitsRegistry(KernelModel):
    """Registry of unit definitions that becomes stable once a registry bundle is composed."""

    schema_version: str = Field("1.0", pattern=r"^\d+\.\d+$")
    units: dict[str, UnitSpecType] = Field(default_factory=dict)
    conversions: dict[str, UnitConversion] = Field(
        default_factory=dict,
        exclude_if=lambda value: not value,
    )
    notes: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_units(self) -> UnitsRegistry:
        for key in self.units:
            if not key or not isinstance(key, str):
                raise ValueError("unit_id must be a non-empty string")
            if not _valid_id(key):
                raise ValueError(f"unit_id '{key}' does not match {ID_PATTERN}")
        if self.conversions and self.schema_version != "1.1":
            raise ValueError("unit_conversions_require_units_registry_schema_1_1")
        for key, conversion in self.conversions.items():
            if key != conversion.conversion_id:
                raise ValueError("unit_conversion_key_differs_from_identity")
            source = self.units.get(conversion.source_unit_id)
            target = self.units.get(conversion.target_unit_id)
            if source is None or target is None:
                raise ValueError("unit_conversion_endpoint_missing_from_registry")
            if not _compatible_unit_specs(source, target):
                raise ValueError("unit_conversion_endpoints_have_incompatible_dimensions")
            if (
                isinstance(source, MoneyUnit)
                and isinstance(target, MoneyUnit)
                and (
                    source.currency != target.currency
                    or source.nominal_year != target.nominal_year
                    or source.price_base != target.price_base
                )
                and conversion.valid_from is None
            ):
                raise ValueError("money_unit_conversion_requires_time_bounds")
        return self

    def unit_ids_for_method_descriptor(
        self, *, dimension: str, symbol: str, scale: int | float
    ) -> tuple[str, ...]:
        """Return units whose registered descriptor exactly matches a method ABI unit."""
        declared_scale = Fraction(scale) if isinstance(scale, int) else Fraction(str(scale))
        matches = []
        for unit_id, unit in self.units.items():
            descriptor = _method_descriptor(unit)
            if descriptor is not None and descriptor == (dimension, symbol, declared_scale):
                matches.append(unit_id)
        return tuple(sorted(matches))

    def resolve_conversion(
        self,
        source_unit_id: str,
        target_unit_id: str,
        *,
        context: UnitConversionContext | None = None,
    ) -> UnitConversionResolution:
        """Resolve applicable paths and bind the chosen registry and scope context."""
        if source_unit_id not in self.units or target_unit_id not in self.units:
            return _unavailable_conversion("unit_conversion_endpoint_not_registered")
        if not self.conversions:
            return _unavailable_conversion("unit_conversion_path_not_registered")
        adjacency: dict[str, list[tuple[str, Fraction, UnitConversion]]] = {}
        unrestricted_adjacency: dict[str, list[tuple[str, UnitConversion]]] = {}
        blocked_conversion_reasons: dict[str, str] = {}
        for conversion in self.conversions.values():
            factor = Fraction(conversion.factor_numerator, conversion.factor_denominator)
            unrestricted_adjacency.setdefault(conversion.source_unit_id, []).append(
                (conversion.target_unit_id, conversion)
            )
            unrestricted_adjacency.setdefault(conversion.target_unit_id, []).append(
                (conversion.source_unit_id, conversion)
            )
            if not _conversion_applies(conversion, context):
                blocked_conversion_reasons[conversion.conversion_id] = (
                    "not_established"
                    if _conversion_requires_missing_context(conversion, context)
                    else "inapplicable"
                )
                continue
            adjacency.setdefault(conversion.source_unit_id, []).append(
                (conversion.target_unit_id, factor, conversion)
            )
            adjacency.setdefault(conversion.target_unit_id, []).append(
                (conversion.source_unit_id, 1 / factor, conversion)
            )
        for edges in adjacency.values():
            edges.sort(key=lambda edge: (edge[2].conversion_id, edge[0]))
        if source_unit_id == target_unit_id:
            return _unavailable_conversion("identity_does_not_require_registered_conversion")

        factors = {source_unit_id: Fraction(1)}
        # FIFO discovery over sorted edges picks the shortest path with the
        # lexicographically first conversion IDs. Keep just one link per unit.
        parents: dict[str, tuple[str, UnitConversion]] = {}
        queue = deque([source_unit_id])
        inconsistent = False
        while queue:
            current = queue.popleft()
            for neighbor, factor, conversion in adjacency.get(current, ()):
                candidate_factor = factors[current] * factor
                known = factors.get(neighbor)
                if known is None:
                    factors[neighbor] = candidate_factor
                    parents[neighbor] = (current, conversion)
                    queue.append(neighbor)
                elif known != candidate_factor:
                    inconsistent = True
        if inconsistent:
            return _unavailable_conversion("unit_conversion_paths_conflict")
        resolved = factors.get(target_unit_id)
        if resolved is None:
            blocked_context_reason = _blocked_conversion_path_reason(
                source_unit_id,
                target_unit_id,
                unrestricted_adjacency,
                blocked_conversion_reasons,
            )
            limitation = (
                f"unit_conversion_context_{blocked_context_reason}"
                if blocked_context_reason is not None
                else "unit_conversion_path_not_registered"
            )
            return _unavailable_conversion(limitation)
        selected_path: list[UnitConversion] = []
        selected_unit_ids = [target_unit_id]
        while selected_unit_ids[-1] != source_unit_id:
            prior, link = parents[selected_unit_ids[-1]]
            selected_path.append(link)
            selected_unit_ids.append(prior)
        selected_path.reverse()
        selected_unit_ids.reverse()
        unit_records = [
            (unit_id, self.units[unit_id].model_dump(mode="json")) for unit_id in selected_unit_ids
        ]
        conversion_records = [item.model_dump(mode="json") for item in selected_path]
        context_record = (
            None
            if context is None
            else {
                "as_of": None if context.as_of is None else context.as_of.isoformat(),
                "geography_id": context.geography_id,
            }
        )
        digest = hashlib.sha256(
            json.dumps(
                [self.schema_version, unit_records, conversion_records, context_record],
                ensure_ascii=True,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("ascii")
        ).hexdigest()
        return UnitConversionResolution(
            status="available",
            factor_numerator=resolved.numerator,
            factor_denominator=resolved.denominator,
            conversion_ids=tuple(item.conversion_id for item in selected_path),
            evidence_refs=tuple(item.evidence_ref for item in selected_path),
            evidence_sha256s=tuple(item.evidence_sha256 for item in selected_path),
            registry_digest=digest,
        )


def _unavailable_conversion(limitation: str) -> UnitConversionResolution:
    return UnitConversionResolution(status="unavailable", limitation=limitation)


def _conversion_applies(conversion: UnitConversion, context: UnitConversionContext | None) -> bool:
    if conversion.valid_from is not None and (
        context is None
        or context.as_of is None
        or context.as_of < conversion.valid_from
        or context.as_of > conversion.valid_through
    ):
        return False
    return conversion.geography_id is None or (
        context is not None and context.geography_id == conversion.geography_id
    )


def _conversion_requires_missing_context(
    conversion: UnitConversion, context: UnitConversionContext | None
) -> bool:
    return (conversion.valid_from is not None and (context is None or context.as_of is None)) or (
        conversion.geography_id is not None and (context is None or context.geography_id is None)
    )


def _blocked_conversion_path_reason(
    source_unit_id: str,
    target_unit_id: str,
    adjacency: dict[str, list[tuple[str, UnitConversion]]],
    blocked_reasons: dict[str, str],
) -> str | None:
    pending = deque([(source_unit_id, False)])
    visited = {(source_unit_id, False)}
    target_has_missing_context = False
    target_has_inapplicable_context = False
    while pending:
        current, path_has_missing_context = pending.popleft()
        for neighbor, conversion in adjacency.get(current, ()):
            edge_reason = blocked_reasons.get(conversion.conversion_id)
            candidate_has_missing_context = (
                path_has_missing_context or edge_reason == "not_established"
            )
            if neighbor == target_unit_id:
                if candidate_has_missing_context:
                    target_has_missing_context = True
                else:
                    target_has_inapplicable_context = True
                continue
            state = (neighbor, candidate_has_missing_context)
            if state not in visited:
                visited.add(state)
                pending.append(state)
    if target_has_missing_context:
        return "not_established"
    if target_has_inapplicable_context:
        return "inapplicable"
    return None


def _unit_dimension(unit: UnitSpecType) -> str | None:
    if isinstance(unit, RateUnit):
        return "ratio"
    if isinstance(unit, MoneyUnit):
        return "currency"
    if isinstance(unit, CountUnit):
        return "count"
    if isinstance(unit, DurationUnit):
        return "duration"
    if isinstance(unit, DimensionlessUnit):
        return "dimensionless"
    if isinstance(unit, GenericUnit):
        return unit.dimension_id
    return None


def _compatible_unit_specs(source: UnitSpecType, target: UnitSpecType) -> bool:
    source_dimension = _unit_dimension(source)
    target_dimension = _unit_dimension(target)
    if source_dimension is None or source_dimension != target_dimension:
        return False
    # A generic dimension called "currency" has no currency, price base
    # or nominal year to reconcile. Enforce this in both directions.
    return isinstance(source, MoneyUnit) == isinstance(target, MoneyUnit)


def _method_descriptor(unit: UnitSpecType) -> tuple[str, str, Fraction] | None:
    if isinstance(unit, RateUnit):
        return "ratio", unit.base, Fraction(1) if unit.base == "ratio" else Fraction(1, 100)
    if isinstance(unit, MoneyUnit) and unit.nominal_year is None and unit.price_base is None:
        return "currency", unit.currency, Fraction(1)
    if isinstance(unit, CountUnit):
        return "count", unit.label or "count", Fraction(1)
    if isinstance(unit, DurationUnit):
        return "duration", unit.unit, Fraction(1)
    if isinstance(unit, DimensionlessUnit):
        return "dimensionless", unit.label or "1", Fraction(1)
    if isinstance(unit, GenericUnit) and unit.dimension_id is not None:
        return (
            unit.dimension_id,
            unit.label,
            Fraction(unit.base_scale_numerator, unit.base_scale_denominator),
        )
    return None


def _valid_id(value: str) -> bool:
    import re

    return bool(re.match(ID_PATTERN, value))


DEFAULT_UNITS_REGISTRY = UnitsRegistry(
    units={
        "ratio": RateUnit(base="ratio"),
        "percent": RateUnit(base="percent"),
        "usd": MoneyUnit(currency="USD"),
        "uah": MoneyUnit(currency="UAH"),
        "year": DurationUnit(unit="year"),
        "month": DurationUnit(unit="month"),
        "index": GenericUnit(
            label="index",
            description="generic measured index level",
        ),
        "per_step": GenericUnit(label="per_step", description="per simulation step"),
    }
)
