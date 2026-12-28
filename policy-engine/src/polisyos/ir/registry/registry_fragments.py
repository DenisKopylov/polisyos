"""Public IR registry fragments module API."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date
from fractions import Fraction
from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import Field, StrictInt, StrictStr, model_validator

from polisyos.ir.kernel.base import ID_PATTERN, KernelModel
from polisyos.ir.kernel.constraints import ConstraintRegistry
from polisyos.ir.kernel.mechanisms import MechanismTypeRegistry
from polisyos.ir.kernel.merge_rules import MergeRuleRegistry
from polisyos.ir.kernel.metrics import MetricRegistry
from polisyos.ir.kernel.selector_fields import SelectorFieldRegistry
from polisyos.ir.kernel.slots import SlotRegistry
from polisyos.ir.kernel.trust import TrustRegistry
from polisyos.ir.kernel.units import UnitsRegistry
from polisyos.ir.model_layer.canon import content_hash, to_canonical_bytes
from polisyos.ir.model_layer.predicate import PredicateRegistry, PrivacyPolicyRegistry

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from polisyos.ir.api import RegistryItemId
else:
    from polisyos.ir.api import RegistryItemId

SCHEMA_VERSION_PATTERN = r"^\d+\.\d+$"

RESERVED_NAMESPACE_PREFIXES: tuple[str, ...] = ("core.", "world.")


class RegistryFragmentMeta(KernelModel):
    """Registry fragment meta public type."""

    schema_version: str = Field("1.0", pattern=SCHEMA_VERSION_PATTERN)
    fragment_id: str = Field(..., pattern=ID_PATTERN)
    namespace: str = Field(..., pattern=ID_PATTERN)
    priority: int = Field(0)
    depends_on: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class TimeAxisSpec(KernelModel):
    """Time axis spec data model."""

    axis_id: str = Field(..., pattern=ID_PATTERN)
    description: str | None = None
    notes: list[str] = Field(default_factory=list)


class TimeAxisRegistry(KernelModel):
    """Time axis registry implementation."""

    schema_version: str = Field("1.0", pattern=SCHEMA_VERSION_PATTERN)
    axes: dict[str, TimeAxisSpec] = Field(default_factory=dict)
    notes: list[str] = Field(default_factory=list)


class GeoAreaSpec(KernelModel):
    """Geo area spec data model."""

    geo_id: str = Field(..., pattern=ID_PATTERN)
    name: str | None = None
    kind: str | None = None
    edition_id: str | None = Field(
        default=None, pattern=ID_PATTERN, exclude_if=lambda value: value is None
    )
    notes: list[str] = Field(default_factory=list)


class ExactRational(KernelModel):
    """Reduced rational used for auditable geography weights and measures."""

    numerator: StrictInt
    denominator: StrictInt = Field(gt=0)

    @model_validator(mode="after")
    def validate_reduced(self) -> ExactRational:
        if Fraction(self.numerator, self.denominator).as_integer_ratio() != (
            self.numerator,
            self.denominator,
        ):
            raise ValueError("geo_rational_value_must_be_reduced")
        return self

    def as_fraction(self) -> Fraction:
        """Return the exact represented value."""
        return Fraction(self.numerator, self.denominator)

    @classmethod
    def from_fraction(cls, value: Fraction) -> ExactRational:
        """Build a canonical rational from an exact fraction."""
        return cls(numerator=value.numerator, denominator=value.denominator)


class GeoEditionCrosswalkCell(KernelModel):
    """One explicitly evidenced target cell in a versioned territory split."""

    target_geo_id: StrictStr = Field(pattern=ID_PATTERN)
    amount_weight: ExactRational
    denominator_weight: ExactRational
    amount_weight_uncertainty: ExactRational
    denominator_weight_uncertainty: ExactRational

    @model_validator(mode="after")
    def validate_weights(self) -> GeoEditionCrosswalkCell:
        for weight, uncertainty in (
            (self.amount_weight.as_fraction(), self.amount_weight_uncertainty.as_fraction()),
            (
                self.denominator_weight.as_fraction(),
                self.denominator_weight_uncertainty.as_fraction(),
            ),
        ):
            if weight <= 0 or weight > 1 or uncertainty < 0:
                raise ValueError("geo_crosswalk_weight_out_of_range")
            if weight - uncertainty < 0 or weight + uncertainty > 1:
                raise ValueError("geo_crosswalk_weight_uncertainty_out_of_range")
        return self


class GeoEditionTransition(KernelModel):
    """A verified crosswalk for one source territory and two named editions."""

    transition_id: StrictStr = Field(pattern=ID_PATTERN)
    source_edition_id: StrictStr = Field(pattern=ID_PATTERN)
    target_edition_id: StrictStr = Field(pattern=ID_PATTERN)
    source_geo_id: StrictStr = Field(pattern=ID_PATTERN)
    effective_from: date
    effective_through: date
    verification_classification: Literal[
        "recomputed",
        "independently_reconciled",
        "consumer_asserted",
        "institutionally_supplied",
        "not_established",
    ]
    basis_evidence_ref: StrictStr = Field(min_length=1, max_length=512)
    basis_evidence_sha256: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    verifier_id: StrictStr | None = Field(default=None, min_length=1, max_length=256)
    verifier_code_sha256: StrictStr | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    verification_ref: StrictStr | None = Field(default=None, min_length=1, max_length=512)
    verification_sha256: StrictStr | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    cells: tuple[GeoEditionCrosswalkCell, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_transition(self) -> GeoEditionTransition:
        if not self.basis_evidence_ref.strip():
            raise ValueError("geo_transition_basis_evidence_ref_must_be_non_empty")
        if self.source_edition_id == self.target_edition_id:
            raise ValueError("geo_transition_editions_must_differ")
        if self.effective_through < self.effective_from:
            raise ValueError("geo_transition_validity_interval_is_reversed")
        target_ids = [cell.target_geo_id for cell in self.cells]
        if len(target_ids) != len(set(target_ids)):
            raise ValueError("geo_transition_target_cells_must_be_unique")
        if self.verification_classification in {"recomputed", "independently_reconciled"} and (
            self.verifier_id is None
            or self.verifier_code_sha256 is None
            or self.verification_ref is None
            or self.verification_sha256 is None
            or not self.verification_ref.strip()
        ):
            raise ValueError("geo_transition_verified_basis_requires_verifier_provenance")
        amount_weights = [cell.amount_weight.as_fraction() for cell in self.cells]
        denominator_weights = [cell.denominator_weight.as_fraction() for cell in self.cells]
        amount_lower = [
            cell.amount_weight.as_fraction() - cell.amount_weight_uncertainty.as_fraction()
            for cell in self.cells
        ]
        amount_upper = [
            cell.amount_weight.as_fraction() + cell.amount_weight_uncertainty.as_fraction()
            for cell in self.cells
        ]
        denominator_lower = [
            cell.denominator_weight.as_fraction()
            - cell.denominator_weight_uncertainty.as_fraction()
            for cell in self.cells
        ]
        denominator_upper = [
            cell.denominator_weight.as_fraction()
            + cell.denominator_weight_uncertainty.as_fraction()
            for cell in self.cells
        ]
        if sum(amount_weights, Fraction()) != 1 or sum(denominator_weights, Fraction()) != 1:
            raise ValueError("geo_transition_weights_must_preserve_source_total")
        if sum(amount_lower, Fraction()) > 1 or sum(amount_upper, Fraction()) < 1:
            raise ValueError("geo_transition_amount_weight_uncertainty_infeasible")
        if sum(denominator_lower, Fraction()) > 1 or sum(denominator_upper, Fraction()) < 1:
            raise ValueError("geo_transition_denominator_weight_uncertainty_infeasible")
        return self


class GeoPartitionAllocation(KernelModel):
    """Exact target allocation with its crosswalk uncertainty interval."""

    target_geo_id: StrictStr = Field(pattern=ID_PATTERN)
    amount: ExactRational
    amount_lower: ExactRational
    amount_upper: ExactRational
    denominator: ExactRational


class GeoTransitionReconciliation(KernelModel):
    """Numerical reconciliation that remains candidate evidence."""

    status: Literal["recomputed", "limited", "unavailable"]
    authority_status: Literal["candidate"] = "candidate"
    transition_id: StrictStr = Field(pattern=ID_PATTERN)
    source_geo_id: StrictStr | None = Field(default=None, pattern=ID_PATTERN)
    source_edition_id: StrictStr | None = Field(default=None, pattern=ID_PATTERN)
    target_edition_id: StrictStr | None = Field(default=None, pattern=ID_PATTERN)
    verification_classification: Literal["recomputed", "independently_reconciled"] | None = None
    as_of: date | None = None
    transition_digest: StrictStr | None = Field(
        default=None,
        pattern=r"^sha256:[0-9a-f]{64}$",
    )
    source_amount: ExactRational | None = None
    source_denominator: ExactRational | None = None
    source_share: ExactRational | None = None
    weighted_share: ExactRational | None = None
    weighted_share_lower: ExactRational | None = None
    weighted_share_upper: ExactRational | None = None
    allocations: tuple[GeoPartitionAllocation, ...] = ()
    evidence_ref: StrictStr | None = None
    evidence_sha256: StrictStr | None = None
    verification_ref: StrictStr | None = None
    verification_sha256: StrictStr | None = None
    limitation: StrictStr | None = None

    @model_validator(mode="after")
    def validate_reconciliation(self) -> GeoTransitionReconciliation:
        if self.status == "unavailable":
            if (
                self.limitation is None
                or self.source_geo_id is not None
                or self.source_edition_id is not None
                or self.target_edition_id is not None
                or self.verification_classification is not None
                or self.as_of is not None
                or self.transition_digest is not None
                or self.source_amount is not None
                or self.source_denominator is not None
                or self.source_share is not None
                or self.weighted_share is not None
                or self.weighted_share_lower is not None
                or self.weighted_share_upper is not None
                or self.allocations
                or self.evidence_ref is not None
                or self.evidence_sha256 is not None
                or self.verification_ref is not None
                or self.verification_sha256 is not None
            ):
                raise ValueError("unavailable_geo_reconciliation_requires_limitation_only")
        elif (
            self.limitation is not None
            or self.source_geo_id is None
            or self.source_edition_id is None
            or self.target_edition_id is None
            or self.verification_classification is None
            or self.as_of is None
            or self.transition_digest is None
            or self.source_amount is None
            or self.source_denominator is None
            or self.source_share is None
            or self.weighted_share is None
            or self.weighted_share_lower is None
            or self.weighted_share_upper is None
            or not self.allocations
            or self.evidence_ref is None
            or self.evidence_sha256 is None
            or self.verification_ref is None
            or self.verification_sha256 is None
        ):
            raise ValueError("reconciled_geo_transition_requires_provenance_and_values")
        elif (
            self.weighted_share_lower is None
            or self.weighted_share_upper is None
            or self.weighted_share_lower.as_fraction() > self.weighted_share.as_fraction()
            or self.weighted_share.as_fraction() > self.weighted_share_upper.as_fraction()
        ):
            raise ValueError("geo_transition_share_uncertainty_bounds_invalid")
        return self


class GeoRegistry(KernelModel):
    """Geo registry implementation."""

    schema_version: str = Field("1.0", pattern=SCHEMA_VERSION_PATTERN)
    areas: dict[str, GeoAreaSpec] = Field(default_factory=dict)
    transitions: dict[str, GeoEditionTransition] = Field(
        default_factory=dict,
        exclude_if=lambda value: not value,
    )
    notes: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_transitions(self) -> GeoRegistry:
        if self.transitions and self.schema_version != "1.1":
            raise ValueError("geo_transitions_require_geo_registry_schema_1_1")
        for transition_id, transition in self.transitions.items():
            if transition_id != transition.transition_id:
                raise ValueError("geo_transition_key_differs_from_identity")
            source = self.areas.get(transition.source_geo_id)
            if source is None or source.geo_id != transition.source_geo_id:
                raise ValueError("geo_transition_source_area_identity_mismatch")
            if source.edition_id != transition.source_edition_id:
                raise ValueError("geo_transition_source_area_edition_mismatch")
            for cell in transition.cells:
                target = self.areas.get(cell.target_geo_id)
                if target is None or target.geo_id != cell.target_geo_id:
                    raise ValueError("geo_transition_target_area_identity_mismatch")
                if target.edition_id != transition.target_edition_id:
                    raise ValueError("geo_transition_target_area_edition_mismatch")
        return self

    def reconcile_transition(
        self,
        transition_id: str,
        *,
        source_amount: ExactRational,
        source_share: ExactRational,
        source_denominator: ExactRational,
        target_shares: dict[str, ExactRational],
        as_of: date | None,
    ) -> GeoTransitionReconciliation:
        """Recompute amount conservation and denominator-weighted share agreement.

        The method does not establish that a supplied crosswalk matches a real
        territorial authority. It requires verifier provenance in the pinned
        registry and returns only candidate arithmetic evidence.
        """
        transition = self.transitions.get(transition_id)
        if transition is None:
            return _unavailable_geo_reconciliation(transition_id, "geo_transition_not_registered")
        if transition.verification_classification not in {
            "recomputed",
            "independently_reconciled",
        }:
            return _unavailable_geo_reconciliation(
                transition_id,
                "geo_transition_basis_not_established",
            )
        if as_of is None:
            return _unavailable_geo_reconciliation(
                transition_id,
                "geo_transition_time_context_not_established",
            )
        if not transition.effective_from <= as_of <= transition.effective_through:
            return _unavailable_geo_reconciliation(
                transition_id,
                "geo_transition_not_applicable_at_time",
            )
        denominator = source_denominator.as_fraction()
        source_rate = source_share.as_fraction()
        source_value = source_amount.as_fraction()
        if denominator <= 0:
            return _unavailable_geo_reconciliation(
                transition_id,
                "geo_transition_source_denominator_not_established",
            )
        if source_rate < 0 or source_rate > 1:
            return _unavailable_geo_reconciliation(
                transition_id,
                "geo_transition_source_share_out_of_range",
            )
        expected_target_ids = {cell.target_geo_id for cell in transition.cells}
        if set(target_shares) != expected_target_ids:
            return _unavailable_geo_reconciliation(
                transition_id,
                "geo_transition_target_share_inventory_mismatch",
            )
        if any(
            value.as_fraction() < 0 or value.as_fraction() > 1 for value in target_shares.values()
        ):
            return _unavailable_geo_reconciliation(
                transition_id,
                "geo_transition_target_share_out_of_range",
            )
        allocations = tuple(
            GeoPartitionAllocation(
                target_geo_id=cell.target_geo_id,
                amount=ExactRational.from_fraction(source_value * cell.amount_weight.as_fraction()),
                amount_lower=ExactRational.from_fraction(
                    source_value
                    * (
                        cell.amount_weight.as_fraction()
                        - cell.amount_weight_uncertainty.as_fraction()
                        if source_value >= 0
                        else cell.amount_weight.as_fraction()
                        + cell.amount_weight_uncertainty.as_fraction()
                    )
                ),
                amount_upper=ExactRational.from_fraction(
                    source_value
                    * (
                        cell.amount_weight.as_fraction()
                        + cell.amount_weight_uncertainty.as_fraction()
                        if source_value >= 0
                        else cell.amount_weight.as_fraction()
                        - cell.amount_weight_uncertainty.as_fraction()
                    )
                ),
                denominator=ExactRational.from_fraction(
                    denominator * cell.denominator_weight.as_fraction()
                ),
            )
            for cell in transition.cells
        )
        if sum((row.amount.as_fraction() for row in allocations), Fraction()) != source_value:
            return _unavailable_geo_reconciliation(
                transition_id,
                "geo_transition_amount_conservation_failed",
            )
        weighted_share = (
            sum(
                (
                    target_shares[row.target_geo_id].as_fraction() * row.denominator.as_fraction()
                    for row in allocations
                ),
                Fraction(),
            )
            / denominator
        )
        if weighted_share != source_rate:
            return _unavailable_geo_reconciliation(
                transition_id,
                "geo_transition_weighted_share_reconciliation_failed",
            )
        lower_share, upper_share = _weighted_share_uncertainty_bounds(
            transition.cells,
            target_shares,
        )
        has_uncertainty = any(
            cell.amount_weight_uncertainty.as_fraction()
            or cell.denominator_weight_uncertainty.as_fraction()
            for cell in transition.cells
        )
        return GeoTransitionReconciliation(
            status="limited" if has_uncertainty else "recomputed",
            transition_id=transition_id,
            source_geo_id=transition.source_geo_id,
            source_edition_id=transition.source_edition_id,
            target_edition_id=transition.target_edition_id,
            verification_classification=transition.verification_classification,
            as_of=as_of,
            transition_digest=_hash_item(transition),
            source_amount=source_amount,
            source_denominator=source_denominator,
            source_share=source_share,
            weighted_share=ExactRational.from_fraction(weighted_share),
            weighted_share_lower=ExactRational.from_fraction(lower_share),
            weighted_share_upper=ExactRational.from_fraction(upper_share),
            allocations=allocations,
            evidence_ref=transition.basis_evidence_ref,
            evidence_sha256=transition.basis_evidence_sha256,
            verification_ref=transition.verification_ref,
            verification_sha256=transition.verification_sha256,
        )


def _unavailable_geo_reconciliation(
    transition_id: str,
    limitation: str,
) -> GeoTransitionReconciliation:
    return GeoTransitionReconciliation(
        status="unavailable",
        transition_id=transition_id,
        limitation=limitation,
    )


def _weighted_share_uncertainty_bounds(
    cells: tuple[GeoEditionCrosswalkCell, ...],
    target_shares: dict[str, ExactRational],
) -> tuple[Fraction, Fraction]:
    """Find exact share bounds under normalized denominator-weight intervals."""
    shares = {key: value.as_fraction() for key, value in target_shares.items()}
    bounds = {
        cell.target_geo_id: (
            cell.denominator_weight.as_fraction()
            - cell.denominator_weight_uncertainty.as_fraction(),
            cell.denominator_weight.as_fraction()
            + cell.denominator_weight_uncertainty.as_fraction(),
        )
        for cell in cells
    }

    def _bound(order: list[str]) -> Fraction:
        weights = {geo_id: bounds[geo_id][0] for geo_id in bounds}
        remaining = Fraction(1) - sum(weights.values(), Fraction())
        for geo_id in order:
            capacity = bounds[geo_id][1] - weights[geo_id]
            added = min(remaining, capacity)
            weights[geo_id] += added
            remaining -= added
            if remaining == 0:
                break
        if remaining != 0:
            raise ValueError("geo_transition_denominator_weight_uncertainty_infeasible")
        return sum((shares[geo_id] * weights[geo_id] for geo_id in weights), Fraction())

    by_share = sorted(shares, key=lambda geo_id: (shares[geo_id], geo_id))
    return _bound(by_share), _bound(list(reversed(by_share)))


class ActorTypeSpec(KernelModel):
    """Actor type spec data model."""

    actor_type_id: str = Field(..., pattern=ID_PATTERN)
    name: str | None = None
    description: str | None = None
    notes: list[str] = Field(default_factory=list)


class ActorRegistry(KernelModel):
    """Actor registry implementation."""

    schema_version: str = Field("1.0", pattern=SCHEMA_VERSION_PATTERN)
    actor_types: dict[str, ActorTypeSpec] = Field(default_factory=dict)
    notes: list[str] = Field(default_factory=list)


class ConceptSpec(KernelModel):
    """Concept spec data model."""

    concept_id: str = Field(..., pattern=ID_PATTERN)
    name: str | None = None
    description: str | None = None
    notes: list[str] = Field(default_factory=list)


class ConceptRegistry(KernelModel):
    """Concept registry implementation."""

    schema_version: str = Field("1.0", pattern=SCHEMA_VERSION_PATTERN)
    concepts: dict[str, ConceptSpec] = Field(default_factory=dict)
    notes: list[str] = Field(default_factory=list)


class RegistryBundle(KernelModel):
    """Collect the versioned registry sections used by IR fragment composition.

    Each optional field supplies a base registry for one semantic family.
    Fragment composition applies selected items to those base sections and
    returns a new bundle; ``None`` means that no base registry was supplied
    for that family.

    Attributes:
        schema_version: Version of the serialized bundle contract.
        units: Unit definitions.
        trust: Trust policies.
        predicates: Scalar and edge predicates.
        privacy: Privacy policies.
        metrics: Metric definitions.
        mechanisms: Mechanism types.
        slots: Slot definitions.
        selector_fields: Fields available to selectors.
        merge_rules: Rules for merging registry items.
        constraints: Constraint definitions.
        time: Time-axis definitions.
        geo: Geographic areas.
        actors: Actor types.
        concepts: Concept definitions.
        notes: Notes attached to the bundle.
    """

    schema_version: str = Field("1.0", pattern=SCHEMA_VERSION_PATTERN)
    units: UnitsRegistry | None = None
    trust: TrustRegistry | None = None
    predicates: PredicateRegistry | None = None
    privacy: PrivacyPolicyRegistry | None = None
    metrics: MetricRegistry | None = None
    mechanisms: MechanismTypeRegistry | None = None
    slots: SlotRegistry | None = None
    selector_fields: SelectorFieldRegistry | None = None
    merge_rules: MergeRuleRegistry | None = None
    constraints: ConstraintRegistry | None = None
    time: TimeAxisRegistry | None = None
    geo: GeoRegistry | None = None
    actors: ActorRegistry | None = None
    concepts: ConceptRegistry | None = None
    notes: list[str] = Field(default_factory=list)


type _RegistryValue = (
    UnitsRegistry
    | TrustRegistry
    | PredicateRegistry
    | PrivacyPolicyRegistry
    | MetricRegistry
    | MechanismTypeRegistry
    | SlotRegistry
    | SelectorFieldRegistry
    | MergeRuleRegistry
    | ConstraintRegistry
    | TimeAxisRegistry
    | GeoRegistry
    | ActorRegistry
    | ConceptRegistry
)


class UnitsFragment(KernelModel):
    """Units fragment public type."""

    kind: Literal["units"] = "units"
    meta: RegistryFragmentMeta
    payload: UnitsRegistry


class TrustFragment(KernelModel):
    """Trust fragment public type."""

    kind: Literal["trust"] = "trust"
    meta: RegistryFragmentMeta
    payload: TrustRegistry


class PredicatesFragment(KernelModel):
    """Predicates fragment public type."""

    kind: Literal["predicates"] = "predicates"
    meta: RegistryFragmentMeta
    payload: PredicateRegistry


class PrivacyFragment(KernelModel):
    """Privacy fragment public type."""

    kind: Literal["privacy"] = "privacy"
    meta: RegistryFragmentMeta
    payload: PrivacyPolicyRegistry


class MetricsFragment(KernelModel):
    """Metrics fragment public type."""

    kind: Literal["metrics"] = "metrics"
    meta: RegistryFragmentMeta
    payload: MetricRegistry


class MechanismsFragment(KernelModel):
    """Mechanisms fragment public type."""

    kind: Literal["mechanisms"] = "mechanisms"
    meta: RegistryFragmentMeta
    payload: MechanismTypeRegistry


class SlotsFragment(KernelModel):
    """Slots fragment public type."""

    kind: Literal["slots"] = "slots"
    meta: RegistryFragmentMeta
    payload: SlotRegistry


class SelectorFieldsFragment(KernelModel):
    """Selector fields fragment public type."""

    kind: Literal["selector_fields"] = "selector_fields"
    meta: RegistryFragmentMeta
    payload: SelectorFieldRegistry


class MergeRulesFragment(KernelModel):
    """Merge rules fragment public type."""

    kind: Literal["merge_rules"] = "merge_rules"
    meta: RegistryFragmentMeta
    payload: MergeRuleRegistry


class ConstraintsFragment(KernelModel):
    """Constraints fragment public type."""

    kind: Literal["constraints"] = "constraints"
    meta: RegistryFragmentMeta
    payload: ConstraintRegistry


class TimeFragment(KernelModel):
    """Time fragment public type."""

    kind: Literal["time"] = "time"
    meta: RegistryFragmentMeta
    payload: TimeAxisRegistry


class GeoFragment(KernelModel):
    """Geo fragment public type."""

    kind: Literal["geo"] = "geo"
    meta: RegistryFragmentMeta
    payload: GeoRegistry


class ActorsFragment(KernelModel):
    """Actors fragment public type."""

    kind: Literal["actors"] = "actors"
    meta: RegistryFragmentMeta
    payload: ActorRegistry


class ConceptsFragment(KernelModel):
    """Concepts fragment public type."""

    kind: Literal["concepts"] = "concepts"
    meta: RegistryFragmentMeta
    payload: ConceptRegistry


RegistryFragment = Annotated[
    UnitsFragment
    | TrustFragment
    | PredicatesFragment
    | PrivacyFragment
    | MetricsFragment
    | MechanismsFragment
    | SlotsFragment
    | SelectorFieldsFragment
    | MergeRulesFragment
    | ConstraintsFragment
    | TimeFragment
    | GeoFragment
    | ActorsFragment
    | ConceptsFragment,
    Field(discriminator="kind"),
]


class ComposePolicy(KernelModel):
    """Compose policy data model."""

    mode: Literal["error_on_conflict", "prefer_higher_priority"] = "error_on_conflict"


class RegistryComposeRequest(KernelModel):
    """Registry compose request data model."""

    schema_version: str = Field("1.0", pattern=SCHEMA_VERSION_PATTERN)
    fragments: list[RegistryFragment]
    base_registries: RegistryBundle | None = None
    policy: ComposePolicy = Field(default_factory=ComposePolicy)


class RegistryConflict(KernelModel):
    """Registry conflict public type."""

    registry_kind: str
    item_key: RegistryItemId
    conflict_kind: Literal[
        "duplicate_identical",
        "duplicate_different",
        "invalid_item",
        "reserved_prefix",
        "dependency_missing",
        "dependency_cycle",
        "dependency_unresolved",
    ]
    left_fragment_id: str | None = None
    right_fragment_id: str | None = None
    left_value_hash: str | None = None
    right_value_hash: str | None = None
    resolution: Literal["none", "chose_left", "chose_right", "merged"] = "none"
    message: str | None = None


class RegistryComposeResult(KernelModel):
    """Registry compose result data model."""

    schema_version: str = Field("1.0", pattern=SCHEMA_VERSION_PATTERN)
    composed: RegistryBundle | None = None
    conflicts: list[RegistryConflict] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    applied_fragments: list[str] = Field(default_factory=list)
    deterministic_hash: str | None = None


def _hash_item(value: object) -> str:
    canonical = to_canonical_bytes(value)
    return content_hash(canonical, prefix=True)


def _sorted_fragments(fragments: Sequence[RegistryFragment]) -> list[RegistryFragment]:
    return sorted(
        fragments,
        key=lambda frag: (-frag.meta.priority, frag.meta.fragment_id),
    )


def _append_unique_message(
    warnings: list[str],
    seen: set[str],
    message: str,
) -> None:
    if message in seen:
        return
    seen.add(message)
    warnings.append(message)


def _topological_sort_fragments(
    fragments: Sequence[RegistryFragment],
) -> tuple[list[RegistryFragment], dict[str, list[str]]]:
    fragments_by_id = {
        fragment.meta.fragment_id: fragment for fragment in _sorted_fragments(fragments)
    }
    dependency_map = {
        fragment_id: [
            dep for dep in dict.fromkeys(fragment.meta.depends_on) if dep in fragments_by_id
        ]
        for fragment_id, fragment in fragments_by_id.items()
    }
    reverse_dependencies: dict[str, list[str]] = {
        fragment_id: [] for fragment_id in fragments_by_id
    }
    for fragment_id, dependencies in dependency_map.items():
        for dependency in dependencies:
            reverse_dependencies.setdefault(dependency, []).append(fragment_id)

    indegree = {
        fragment_id: len(dependencies) for fragment_id, dependencies in dependency_map.items()
    }
    ready = [
        fragments_by_id[fragment_id] for fragment_id, degree in indegree.items() if degree == 0
    ]
    ready = _sorted_fragments(ready)
    ordered: list[RegistryFragment] = []

    while ready:
        fragment = ready.pop(0)
        ordered.append(fragment)
        fragment_id = fragment.meta.fragment_id
        for dependent_id in sorted(reverse_dependencies.get(fragment_id, [])):
            indegree[dependent_id] -= 1
            if indegree[dependent_id] == 0:
                ready.append(fragments_by_id[dependent_id])
        ready = _sorted_fragments(ready)

    return ordered, dependency_map


def _strongly_connected_components(
    node_ids: set[str],
    dependency_map: dict[str, list[str]],
) -> list[list[str]]:
    index = 0
    indices: dict[str, int] = {}
    lowlinks: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    components: list[list[str]] = []

    def _visit(node_id: str) -> None:
        nonlocal index
        indices[node_id] = index
        lowlinks[node_id] = index
        index += 1
        stack.append(node_id)
        on_stack.add(node_id)

        for dependency in sorted(dep for dep in dependency_map.get(node_id, []) if dep in node_ids):
            if dependency not in indices:
                _visit(dependency)
                lowlinks[node_id] = min(lowlinks[node_id], lowlinks[dependency])
            elif dependency in on_stack:
                lowlinks[node_id] = min(lowlinks[node_id], indices[dependency])

        if lowlinks[node_id] != indices[node_id]:
            return

        component: list[str] = []
        while stack:
            candidate = stack.pop()
            on_stack.remove(candidate)
            component.append(candidate)
            if candidate == node_id:
                break
        components.append(sorted(component))

    for node_id in sorted(node_ids):
        if node_id not in indices:
            _visit(node_id)

    return components


def _registry_items(registry: object | None, *, kind: str) -> list[tuple[str, str, object]]:
    """Return list of (registry_kind, item_key, item_value)."""
    items: list[tuple[str, str, object]] = []
    if registry is None:
        return items

    def _items(attribute: str) -> Iterable[tuple[str, object]]:
        return getattr(registry, attribute).items()

    if kind == "units":
        items.extend(("units", key, value) for key, value in _items("units"))
        items.extend(
            ("units", f"unit-conversion:{key}", value) for key, value in _items("conversions")
        )
    elif kind == "trust":
        items.extend(("trust", key, value) for key, value in _items("policies"))
    elif kind == "predicates":
        items.extend(("predicates.scalars", key, value) for key, value in _items("scalars"))
        items.extend(("predicates.edges", key, value) for key, value in _items("edges"))
    elif kind == "privacy":
        items.extend(("privacy", key, value) for key, value in _items("policies"))
    elif kind == "metrics":
        items.extend(("metrics", key, value) for key, value in _items("metrics"))
    elif kind == "mechanisms":
        items.extend(("mechanisms", key, value) for key, value in _items("mechanisms"))
    elif kind == "slots":
        items.extend(("slots", key, value) for key, value in _items("slots"))
    elif kind == "selector_fields":
        items.extend(("selector_fields", key, value) for key, value in _items("fields"))
    elif kind == "merge_rules":
        items.extend(("merge_rules", key, value) for key, value in _items("rules"))
    elif kind == "constraints":
        items.extend(("constraints", key, value) for key, value in _items("constraints"))
    elif kind == "time":
        items.extend(("time", key, value) for key, value in _items("axes"))
    elif kind == "geo":
        items.extend(("geo", key, value) for key, value in _items("areas"))
        items.extend(
            ("geo", f"geo-transition:{key}", value) for key, value in _items("transitions")
        )
    elif kind == "actors":
        items.extend(("actors", key, value) for key, value in _items("actor_types"))
    elif kind == "concepts":
        items.extend(("concepts", key, value) for key, value in _items("concepts"))

    return items


def _build_composed_bundle(
    *,
    base: RegistryBundle,
    registry_item_buckets: dict[str, dict[str, Any]],
) -> RegistryBundle:
    predicates = base.predicates
    if "predicates.scalars" in registry_item_buckets or "predicates.edges" in registry_item_buckets:
        predicates = PredicateRegistry(
            scalars=registry_item_buckets.get("predicates.scalars", {}),
            edges=registry_item_buckets.get("predicates.edges", {}),
            notes=list(base.predicates.notes) if base.predicates else [],
        )

    return RegistryBundle(
        schema_version=base.schema_version,
        units=_apply_items_to_registry(
            base.units,
            kind="units",
            items=registry_item_buckets["units"],
        )
        if "units" in registry_item_buckets
        else base.units,
        trust=_apply_items_to_registry(
            base.trust,
            kind="trust",
            items=registry_item_buckets["trust"],
        )
        if "trust" in registry_item_buckets
        else base.trust,
        predicates=predicates,
        privacy=_apply_items_to_registry(
            base.privacy,
            kind="privacy",
            items=registry_item_buckets["privacy"],
        )
        if "privacy" in registry_item_buckets
        else base.privacy,
        metrics=_apply_items_to_registry(
            base.metrics,
            kind="metrics",
            items=registry_item_buckets["metrics"],
        )
        if "metrics" in registry_item_buckets
        else base.metrics,
        mechanisms=_apply_items_to_registry(
            base.mechanisms,
            kind="mechanisms",
            items=registry_item_buckets["mechanisms"],
        )
        if "mechanisms" in registry_item_buckets
        else base.mechanisms,
        slots=_apply_items_to_registry(
            base.slots,
            kind="slots",
            items=registry_item_buckets["slots"],
        )
        if "slots" in registry_item_buckets
        else base.slots,
        selector_fields=_apply_items_to_registry(
            base.selector_fields,
            kind="selector_fields",
            items=registry_item_buckets["selector_fields"],
        )
        if "selector_fields" in registry_item_buckets
        else base.selector_fields,
        merge_rules=_apply_items_to_registry(
            base.merge_rules,
            kind="merge_rules",
            items=registry_item_buckets["merge_rules"],
        )
        if "merge_rules" in registry_item_buckets
        else base.merge_rules,
        constraints=_apply_items_to_registry(
            base.constraints,
            kind="constraints",
            items=registry_item_buckets["constraints"],
        )
        if "constraints" in registry_item_buckets
        else base.constraints,
        time=_apply_items_to_registry(
            base.time,
            kind="time",
            items=registry_item_buckets["time"],
        )
        if "time" in registry_item_buckets
        else base.time,
        geo=_apply_items_to_registry(
            base.geo,
            kind="geo",
            items=registry_item_buckets["geo"],
        )
        if "geo" in registry_item_buckets
        else base.geo,
        actors=_apply_items_to_registry(
            base.actors,
            kind="actors",
            items=registry_item_buckets["actors"],
        )
        if "actors" in registry_item_buckets
        else base.actors,
        concepts=_apply_items_to_registry(
            base.concepts,
            kind="concepts",
            items=registry_item_buckets["concepts"],
        )
        if "concepts" in registry_item_buckets
        else base.concepts,
        notes=list(base.notes),
    )


def _apply_items_to_registry(
    registry: _RegistryValue | None, *, kind: str, items: dict[str, Any]
) -> _RegistryValue | None:
    if registry is None:
        registry = _empty_registry_for_kind(kind)
    if registry is None:
        return None
    if kind == "units":
        units = {
            key: value for key, value in items.items() if not key.startswith("unit-conversion:")
        }
        conversions = {
            key.removeprefix("unit-conversion:"): value
            for key, value in items.items()
            if key.startswith("unit-conversion:")
        }
        schema_version = (
            "1.1"
            if conversions
            else (registry.schema_version if isinstance(registry, UnitsRegistry) else "1.0")
        )
        return UnitsRegistry(
            schema_version=schema_version,
            units=units,
            conversions=conversions,
            notes=list(registry.notes),
        )
    if kind == "trust":
        return TrustRegistry(policies=items, notes=list(registry.notes))
    if kind == "predicates":
        scalars = items.get("scalars", {})
        edges = items.get("edges", {})
        return PredicateRegistry(scalars=scalars, edges=edges, notes=list(registry.notes))
    if kind == "privacy":
        return PrivacyPolicyRegistry(policies=items, notes=list(registry.notes))
    if kind == "metrics":
        return MetricRegistry(metrics=items, notes=list(registry.notes))
    if kind == "mechanisms":
        return MechanismTypeRegistry(mechanisms=items, notes=list(registry.notes))
    if kind == "slots":
        return SlotRegistry(slots=items, notes=list(registry.notes))
    if kind == "selector_fields":
        return SelectorFieldRegistry(fields=items, notes=list(registry.notes))
    if kind == "merge_rules":
        return MergeRuleRegistry(rules=items, notes=list(registry.notes))
    if kind == "constraints":
        return ConstraintRegistry(constraints=items, notes=list(registry.notes))
    if kind == "time":
        return TimeAxisRegistry(axes=items, notes=list(registry.notes))
    if kind == "geo":
        areas = {
            key: value for key, value in items.items() if not key.startswith("geo-transition:")
        }
        transitions = {
            key.removeprefix("geo-transition:"): value
            for key, value in items.items()
            if key.startswith("geo-transition:")
        }
        schema_version = (
            "1.1"
            if transitions
            else (registry.schema_version if isinstance(registry, GeoRegistry) else "1.0")
        )
        return GeoRegistry(
            schema_version=schema_version,
            areas=areas,
            transitions=transitions,
            notes=list(registry.notes),
        )
    if kind == "actors":
        return ActorRegistry(actor_types=items, notes=list(registry.notes))
    if kind == "concepts":
        return ConceptRegistry(concepts=items, notes=list(registry.notes))
    return registry


def _empty_registry_for_kind(kind: str) -> _RegistryValue | None:
    if kind == "units":
        return UnitsRegistry()
    if kind == "trust":
        return TrustRegistry()
    if kind == "predicates":
        return PredicateRegistry()
    if kind == "privacy":
        return PrivacyPolicyRegistry()
    if kind == "metrics":
        return MetricRegistry()
    if kind == "mechanisms":
        return MechanismTypeRegistry()
    if kind == "slots":
        return SlotRegistry()
    if kind == "selector_fields":
        return SelectorFieldRegistry()
    if kind == "merge_rules":
        return MergeRuleRegistry()
    if kind == "constraints":
        return ConstraintRegistry()
    if kind == "time":
        return TimeAxisRegistry()
    if kind == "geo":
        return GeoRegistry()
    if kind == "actors":
        return ActorRegistry()
    if kind == "concepts":
        return ConceptRegistry()
    return None


def _apply_fragment_items(
    *,
    base_items: dict[str, Any],
    base_sources: dict[str, str],
    base_priorities: dict[str, int],
    fragment_meta: RegistryFragmentMeta,
    items: Iterable[tuple[str, str, Any]],
    mode: str,
    conflicts: list[RegistryConflict],
    reserved_prefixes: tuple[str, ...],
) -> dict[str, Any]:
    fragment_id = fragment_meta.fragment_id
    fragment_priority = fragment_meta.priority
    is_reserved_namespace = any(
        fragment_meta.namespace.startswith(prefix) for prefix in reserved_prefixes
    )

    for registry_kind, key, value in items:
        scoped_key = (
            key.removeprefix("unit-conversion:")
            if registry_kind == "units" and key.startswith("unit-conversion:")
            else key.removeprefix("geo-transition:")
            if registry_kind == "geo" and key.startswith("geo-transition:")
            else key
        )
        reserved_conversion_endpoint = (
            registry_kind == "units"
            and key.startswith("unit-conversion:")
            and any(
                endpoint.startswith(prefix)
                for endpoint in (
                    getattr(value, "source_unit_id", ""),
                    getattr(value, "target_unit_id", ""),
                )
                for prefix in reserved_prefixes
            )
        )
        reserved_transition_endpoint = (
            registry_kind == "geo"
            and key.startswith("geo-transition:")
            and any(
                endpoint.startswith(prefix)
                for endpoint in (
                    getattr(value, "source_geo_id", ""),
                    *(cell.target_geo_id for cell in getattr(value, "cells", ())),
                )
                for prefix in reserved_prefixes
            )
        )
        if (
            any(scoped_key.startswith(prefix) for prefix in reserved_prefixes)
            or reserved_conversion_endpoint
            or reserved_transition_endpoint
        ) and not is_reserved_namespace:
            conflicts.append(
                RegistryConflict(
                    registry_kind=registry_kind,
                    item_key=key,
                    conflict_kind="reserved_prefix",
                    right_fragment_id=fragment_id,
                    resolution="none",
                    message=f"Item '{key}' uses reserved prefix",
                )
            )
            continue

        existing = base_items.get(key)
        if existing is None:
            base_items[key] = value
            base_sources[key] = fragment_id
            base_priorities[key] = fragment_priority
            continue

        left_hash = _hash_item(existing)
        right_hash = _hash_item(value)
        left_source = base_sources.get(key)
        left_priority = base_priorities.get(key, -1)

        if left_hash == right_hash:
            conflicts.append(
                RegistryConflict(
                    registry_kind=registry_kind,
                    item_key=key,
                    conflict_kind="duplicate_identical",
                    left_fragment_id=left_source,
                    right_fragment_id=fragment_id,
                    left_value_hash=left_hash,
                    right_value_hash=right_hash,
                    resolution="none",
                    message="Duplicate identical item",
                )
            )
            continue

        resolution = "none"
        if mode == "prefer_higher_priority":
            choose_right = False
            if fragment_priority > left_priority:
                choose_right = True
            elif fragment_priority == left_priority and left_source:
                choose_right = fragment_id < left_source

            if choose_right:
                base_items[key] = value
                base_sources[key] = fragment_id
                base_priorities[key] = fragment_priority
                resolution = "chose_right"
            else:
                resolution = "chose_left"

        conflict = RegistryConflict(
            registry_kind=registry_kind,
            item_key=key,
            conflict_kind="duplicate_different",
            left_fragment_id=left_source,
            right_fragment_id=fragment_id,
            left_value_hash=left_hash,
            right_value_hash=right_hash,
            resolution=resolution,
            message="Conflicting registry item",
        )

        conflicts.append(conflict)
        if mode == "prefer_higher_priority":
            continue
    return base_items


def compose_registry_fragments(request: RegistryComposeRequest) -> RegistryComposeResult:
    """Compose registry fragments helper."""
    fragments = _sorted_fragments(request.fragments)
    fragments_by_id = {fragment.meta.fragment_id: fragment for fragment in fragments}
    fragment_ids = set(fragments_by_id)

    conflicts: list[RegistryConflict] = []
    warnings: list[str] = []
    warning_set: set[str] = set()
    applied: list[str] = []

    blocked_missing: dict[str, list[str]] = {}
    for fragment in fragments:
        missing = [dep for dep in fragment.meta.depends_on if dep not in fragment_ids]
        if missing:
            blocked_missing[fragment.meta.fragment_id] = sorted(dict.fromkeys(missing))
            conflicts.append(
                RegistryConflict(
                    registry_kind=fragment.kind,
                    item_key=fragment.meta.fragment_id,
                    conflict_kind="dependency_missing",
                    right_fragment_id=fragment.meta.fragment_id,
                    resolution="none",
                    message=f"Missing dependencies: {', '.join(sorted(missing))}",
                )
            )
            _append_unique_message(
                warnings,
                warning_set,
                f"fragment_skipped:{fragment.meta.fragment_id}:dependency_missing",
            )

    dependency_map = {
        fragment_id: [
            dep for dep in dict.fromkeys(fragment.meta.depends_on) if dep in fragments_by_id
        ]
        for fragment_id, fragment in fragments_by_id.items()
    }

    blocked_unresolved_from_missing: dict[str, list[str]] = {}
    changed = True
    while changed:
        changed = False
        invalid_ids = set(blocked_missing) | set(blocked_unresolved_from_missing)
        for fragment in fragments:
            fragment_id = fragment.meta.fragment_id
            if fragment_id in invalid_ids:
                continue
            bad_deps = sorted(dep for dep in dependency_map[fragment_id] if dep in invalid_ids)
            if not bad_deps:
                continue
            blocked_unresolved_from_missing[fragment_id] = bad_deps
            changed = True

    eligible_ids = fragment_ids - set(blocked_missing) - set(blocked_unresolved_from_missing)
    eligible_fragments = [fragments_by_id[fragment_id] for fragment_id in eligible_ids]
    ordered_fragments, _ = _topological_sort_fragments(eligible_fragments)
    ordered_ids = {fragment.meta.fragment_id for fragment in ordered_fragments}
    unresolved_cycle_candidates = eligible_ids - ordered_ids
    blocked_cycle: dict[str, list[str]] = {}
    if unresolved_cycle_candidates:
        for component in _strongly_connected_components(
            unresolved_cycle_candidates,
            dependency_map,
        ):
            is_self_cycle = len(component) == 1 and component[0] in dependency_map.get(
                component[0], []
            )
            if len(component) == 1 and not is_self_cycle:
                continue
            for fragment_id in component:
                blocked_cycle[fragment_id] = component
                conflicts.append(
                    RegistryConflict(
                        registry_kind=fragments_by_id[fragment_id].kind,
                        item_key=fragment_id,
                        conflict_kind="dependency_cycle",
                        right_fragment_id=fragment_id,
                        resolution="none",
                        message=f"Dependency cycle detected: {', '.join(component)}",
                    )
                )
                _append_unique_message(
                    warnings,
                    warning_set,
                    f"fragment_skipped:{fragment_id}:dependency_cycle",
                )

    blocked_unresolved_from_cycle: dict[str, list[str]] = {}
    changed = True
    while changed:
        changed = False
        invalid_ids = (
            set(blocked_missing)
            | set(blocked_unresolved_from_missing)
            | set(blocked_cycle)
            | set(blocked_unresolved_from_cycle)
        )
        for fragment in fragments:
            fragment_id = fragment.meta.fragment_id
            if fragment_id in invalid_ids:
                continue
            bad_deps = sorted(dep for dep in dependency_map[fragment_id] if dep in invalid_ids)
            if not bad_deps:
                continue
            blocked_unresolved_from_cycle[fragment_id] = bad_deps
            changed = True

    for fragment_id, dependencies in sorted(blocked_unresolved_from_missing.items()):
        conflicts.append(
            RegistryConflict(
                registry_kind=fragments_by_id[fragment_id].kind,
                item_key=fragment_id,
                conflict_kind="dependency_unresolved",
                right_fragment_id=fragment_id,
                resolution="none",
                message=f"Unresolved dependencies: {', '.join(dependencies)}",
            )
        )
        _append_unique_message(
            warnings,
            warning_set,
            f"fragment_skipped:{fragment_id}:dependency_unresolved",
        )
    for fragment_id, dependencies in sorted(blocked_unresolved_from_cycle.items()):
        conflicts.append(
            RegistryConflict(
                registry_kind=fragments_by_id[fragment_id].kind,
                item_key=fragment_id,
                conflict_kind="dependency_unresolved",
                right_fragment_id=fragment_id,
                resolution="none",
                message=f"Unresolved dependencies: {', '.join(dependencies)}",
            )
        )
        _append_unique_message(
            warnings,
            warning_set,
            f"fragment_skipped:{fragment_id}:dependency_unresolved",
        )

    base = request.base_registries or RegistryBundle()

    registry_item_buckets: dict[str, dict[str, Any]] = {}
    registry_item_sources: dict[str, dict[str, str]] = {}
    registry_item_priorities: dict[str, dict[str, int]] = {}

    def _seed_base(kind: str, registry: _RegistryValue | None) -> None:
        for registry_kind, key, value in _registry_items(registry, kind=kind):
            bucket = registry_item_buckets.setdefault(registry_kind, {})
            bucket[key] = value
            sources = registry_item_sources.setdefault(registry_kind, {})
            priorities = registry_item_priorities.setdefault(registry_kind, {})
            sources[key] = "base"
            priorities[key] = -1

    _seed_base("units", base.units)
    _seed_base("trust", base.trust)
    _seed_base("predicates", base.predicates)
    _seed_base("privacy", base.privacy)
    _seed_base("metrics", base.metrics)
    _seed_base("mechanisms", base.mechanisms)
    _seed_base("slots", base.slots)
    _seed_base("selector_fields", base.selector_fields)
    _seed_base("merge_rules", base.merge_rules)
    _seed_base("constraints", base.constraints)
    _seed_base("time", base.time)
    _seed_base("geo", base.geo)
    _seed_base("actors", base.actors)
    _seed_base("concepts", base.concepts)

    for fragment in ordered_fragments:
        applied.append(fragment.meta.fragment_id)
        items = _registry_items(fragment.payload, kind=fragment.kind)
        items_by_registry: dict[str, list[tuple[str, str, Any]]] = {}
        for registry_kind, key, value in items:
            items_by_registry.setdefault(registry_kind, []).append((registry_kind, key, value))
        for registry_kind in sorted(items_by_registry):
            bucket = registry_item_buckets.setdefault(registry_kind, {})
            sources = registry_item_sources.setdefault(registry_kind, {})
            priorities = registry_item_priorities.setdefault(registry_kind, {})
            bucket = _apply_fragment_items(
                base_items=bucket,
                base_sources=sources,
                base_priorities=priorities,
                fragment_meta=fragment.meta,
                items=items_by_registry[registry_kind],
                mode=request.policy.mode,
                conflicts=conflicts,
                reserved_prefixes=RESERVED_NAMESPACE_PREFIXES,
            )
            registry_item_buckets[registry_kind] = bucket

    blocking_conflicts = [
        conflict for conflict in conflicts if conflict.conflict_kind != "duplicate_identical"
    ]

    if blocking_conflicts and request.policy.mode == "error_on_conflict":
        return RegistryComposeResult(
            composed=None,
            conflicts=conflicts,
            warnings=warnings,
            applied_fragments=applied,
        )

    composed = _build_composed_bundle(
        base=base,
        registry_item_buckets=registry_item_buckets,
    )

    deterministic_hash = None
    if composed is not None:
        canonical = to_canonical_bytes(composed.model_dump(mode="json"))
        deterministic_hash = content_hash(canonical, prefix=True)

    return RegistryComposeResult(
        composed=composed,
        conflicts=conflicts,
        warnings=warnings,
        applied_fragments=applied,
        deterministic_hash=deterministic_hash,
    )


__all__ = [
    "RESERVED_NAMESPACE_PREFIXES",
    "ActorRegistry",
    "ActorsFragment",
    "ComposePolicy",
    "ConceptRegistry",
    "ConceptsFragment",
    "ConstraintsFragment",
    "ExactRational",
    "GeoAreaSpec",
    "GeoEditionCrosswalkCell",
    "GeoEditionTransition",
    "GeoFragment",
    "GeoPartitionAllocation",
    "GeoRegistry",
    "GeoTransitionReconciliation",
    "MechanismsFragment",
    "MergeRulesFragment",
    "MetricsFragment",
    "PredicatesFragment",
    "PrivacyFragment",
    "RegistryBundle",
    "RegistryComposeRequest",
    "RegistryComposeResult",
    "RegistryConflict",
    "RegistryFragment",
    "RegistryFragmentMeta",
    "SelectorFieldsFragment",
    "SlotsFragment",
    "TimeAxisRegistry",
    "TimeFragment",
    "TrustFragment",
    "UnitsFragment",
    "compose_registry_fragments",
]
