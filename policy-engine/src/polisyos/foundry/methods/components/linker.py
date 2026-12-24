"""
Slot Linker - Resolves and validates connections between Foundry methods.

All validation happens at link time (Python layer) before any JAX compilation.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Literal
from uuid import UUID

from polisyos.foundry.methods.base import MethodSignature, SlotSpec
from polisyos.foundry.methods.components.slot_schema import (
    SemanticCompatibilityError,
    is_semantically_compatible,
)
from polisyos.foundry.methods.exceptions import (
    ShapeMismatchError,
    SlotConnectionError,
    UnitMismatchError,
)
from polisyos.foundry.methods.types.checker import (
    IncompatibilityReason,
    ShapeAdapterKind,
    SlotCompatibility,
    TypeAdapterKind,
    UnitAdapterKind,
    check_slot_compatibility,
)

__all__ = [
    "LinkResult",
    "LinkerConfig",
    "SlotBinding",
    "SlotLinker",
    "check_linkable",
    "link_methods",
]

# -----------------------------------------------------------------------------
# Result Types
# -----------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SlotBinding:
    """A validated binding from a source output slot to a target input slot."""

    source_method: str
    source_slot: str
    target_method: str
    target_slot: str
    compatibility: SlotCompatibility
    source_node_id: UUID | None = None
    target_node_id: UUID | None = None

    @property
    def requires_conversion(self) -> bool:
        return self.compatibility.requires_conversion

    @property
    def conversion_factor(self) -> float | None:
        return self.compatibility.conversion_factor

    @property
    def requires_fx_rate(self) -> bool:
        return self.compatibility.requires_fx_rate

    def __repr__(self) -> str:
        conv = ""
        if self.requires_fx_rate:
            conv = " [FX]"
        elif self.requires_conversion:
            factor = self.conversion_factor
            if factor is not None:
                conv = f" [x{factor:.4g}]"
        return (
            f"SlotBinding({self.source_method}:{self.source_slot} -> "
            f"{self.target_method}:{self.target_slot}{conv})"
        )

    def with_node_ids(self, source_id: UUID, target_id: UUID) -> SlotBinding:
        return replace(self, source_node_id=source_id, target_node_id=target_id)


@dataclass(frozen=True, slots=True)
class LinkResult:
    """Result of linking two methods together."""

    source_fqn: str
    target_fqn: str
    bindings: tuple[SlotBinding, ...]
    warnings: tuple[str, ...] = ()
    unconnected_inputs: tuple[str, ...] = ()
    source_id: UUID | None = None
    target_id: UUID | None = None
    link_mode: Literal["explicit", "auto"] = "explicit"

    @property
    def requires_conversions(self) -> bool:
        return any(b.requires_conversion for b in self.bindings)

    @property
    def conversion_count(self) -> int:
        return sum(1 for b in self.bindings if b.requires_conversion)

    @property
    def binding_count(self) -> int:
        return len(self.bindings)

    @property
    def has_warnings(self) -> bool:
        return len(self.warnings) > 0

    @property
    def has_unconnected(self) -> bool:
        return len(self.unconnected_inputs) > 0

    def get_binding(self, target_slot: str) -> SlotBinding | None:
        for binding in self.bindings:
            if binding.target_slot == target_slot:
                return binding
        return None

    def iter_bindings(self) -> Iterator[SlotBinding]:
        return iter(self.bindings)

    def with_node_ids(self, source_id: UUID, target_id: UUID) -> LinkResult:
        if not self.bindings:
            return replace(self, source_id=source_id, target_id=target_id)
        updated = tuple(b.with_node_ids(source_id, target_id) for b in self.bindings)
        return replace(self, bindings=updated, source_id=source_id, target_id=target_id)

    def __repr__(self) -> str:
        return (
            f"LinkResult({self.source_fqn} -> {self.target_fqn}, "
            f"bindings={self.binding_count}, warnings={len(self.warnings)})"
        )


# -----------------------------------------------------------------------------
# Linker Configuration
# -----------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LinkerConfig:
    """Configuration options for the SlotLinker."""

    strict_shape: bool = False
    allow_partial_links: bool = True
    prefer_exact_names: bool = True
    warn_on_conversion: bool = True
    allow_unsafe_shapes: bool = False
    check_semantic_compatibility: bool = True
    """
    When True (default), the linker checks that source and target slots are
    semantically compatible according to ``SLOT_SCHEMA_REGISTRY``.  Slots
    not present in the registry are considered unconstrained (always allowed).
    Set to False to disable semantic checks (e.g. for legacy chains or when
    connecting slots with non-standard names).
    """

    @classmethod
    def strict(cls) -> LinkerConfig:
        return cls(strict_shape=True, allow_partial_links=False, check_semantic_compatibility=True)

    @classmethod
    def permissive(cls) -> LinkerConfig:
        return cls(strict_shape=False, allow_partial_links=True, check_semantic_compatibility=False)

    @classmethod
    def semantic_strict(cls) -> LinkerConfig:
        """Full semantic + shape strictness — use in production pipelines."""
        return cls(
            strict_shape=True,
            allow_partial_links=False,
            check_semantic_compatibility=True,
        )


# -----------------------------------------------------------------------------
# Main Linker Class
# -----------------------------------------------------------------------------


class SlotLinker:
    """Links slots between methods, validating compatibility before JAX."""

    def __init__(self, config: LinkerConfig | None = None):
        self._config = config or LinkerConfig()

    @property
    def config(self) -> LinkerConfig:
        return self._config

    def _check_semantic(self, src_name: str, tgt_name: str) -> None:
        """Raise SemanticCompatibilityError if slots are semantically incompatible."""
        if not self._config.check_semantic_compatibility:
            return
        if not is_semantically_compatible(src_name, tgt_name):
            raise SemanticCompatibilityError(src_name, tgt_name)

    def link(
        self,
        source_sig: MethodSignature,
        target_sig: MethodSignature,
        explicit_mapping: Mapping[str, str] | None = None,
    ) -> LinkResult:
        if explicit_mapping is not None:
            return self._link_explicit(source_sig, target_sig, explicit_mapping)
        return self._link_auto(source_sig, target_sig)

    def _link_composition_edge(
        self,
        source_sig: MethodSignature,
        target_sig: MethodSignature,
        explicit_mapping: Mapping[str, str] | None = None,
    ) -> LinkResult:
        """Check an edge while deferring whole-target completeness to finalization.

        Public ``link`` retains its strict pairwise contract. Only the composer
        uses this builder seam; all type/unit/shape/contract/semantic checks run.
        """
        builder = SlotLinker(replace(self._config, allow_partial_links=True))
        return builder.link(source_sig, target_sig, explicit_mapping)

    def _link_explicit(
        self,
        source_sig: MethodSignature,
        target_sig: MethodSignature,
        mapping: Mapping[str, str],
    ) -> LinkResult:
        source_outputs = _slots_by_name(source_sig.output_slots)
        target_inputs = _slots_by_name(target_sig.input_slots)

        bindings: list[SlotBinding] = []
        warnings: list[str] = []
        connected_inputs: set[str] = set()

        for src_name, tgt_name in mapping.items():
            if src_name not in source_outputs:
                raise SlotConnectionError(
                    f"Source output slot '{src_name}' not found in "
                    f"{source_sig.fqn}. Available: {list(source_outputs.keys())}"
                )
            if tgt_name not in target_inputs:
                raise SlotConnectionError(
                    f"Target input slot '{tgt_name}' not found in "
                    f"{target_sig.fqn}. Available: {list(target_inputs.keys())}"
                )

            src_slot = source_outputs[src_name]
            tgt_slot = target_inputs[tgt_name]

            compat = check_slot_compatibility(
                src_slot,
                tgt_slot,
                strict_shape=self._config.strict_shape,
                allow_unsafe_shapes=self._config.allow_unsafe_shapes,
            )

            if not compat.compatible:
                if compat.reason == IncompatibilityReason.UNIT_DIMENSION_MISMATCH:
                    raise UnitMismatchError(
                        src_name,
                        tgt_name,
                        src_slot.unit.symbol,
                        tgt_slot.unit.symbol,
                    )
                if compat.reason == IncompatibilityReason.SHAPE_MISMATCH:
                    raise ShapeMismatchError(
                        src_name,
                        tgt_name,
                        src_slot.shape,
                        tgt_slot.shape,
                    )
                raise SlotConnectionError(
                    f"Cannot connect {src_name} -> {tgt_name}: "
                    f"{compat.warnings[0] if compat.warnings else 'incompatible'}"
                )

            # Semantic compatibility check (respects config.check_semantic_compatibility)
            self._check_semantic(src_name, tgt_name)

            binding = SlotBinding(
                source_method=source_sig.fqn,
                source_slot=src_name,
                target_method=target_sig.fqn,
                target_slot=tgt_name,
                compatibility=compat,
            )
            bindings.append(binding)
            connected_inputs.add(tgt_name)

            warnings.extend(_conversion_warnings(binding, src_slot, tgt_slot, self._config))
            warnings.extend(compat.warnings)

        unconnected = tuple(name for name in target_inputs.keys() if name not in connected_inputs)

        if unconnected and not self._config.allow_partial_links:
            raise SlotConnectionError(
                f"Unconnected required inputs in {target_sig.fqn}: {list(unconnected)}. "
                f"Available outputs from {source_sig.fqn}: {list(source_outputs.keys())}"
            )

        return LinkResult(
            source_fqn=source_sig.fqn,
            target_fqn=target_sig.fqn,
            bindings=tuple(bindings),
            warnings=tuple(warnings),
            unconnected_inputs=unconnected,
        )

    def _link_auto(
        self,
        source_sig: MethodSignature,
        target_sig: MethodSignature,
    ) -> LinkResult:
        source_outputs = _slots_by_name(source_sig.output_slots)
        target_inputs = _slots_by_name(target_sig.input_slots)

        warnings: list[str] = []
        candidate_edges: dict[str, list[tuple[SlotSpec, SlotCompatibility]]] = {}

        # Build the complete admissible edge set before selecting any source.
        # This keeps matching from making an irrevocable greedy choice and
        # applies the same structural and semantic checks to every edge.
        for tgt_name, tgt_slot in target_inputs.items():
            compatible: list[tuple[SlotSpec, SlotCompatibility]] = []
            semantic_mismatches: list[tuple[str, str]] = []

            for src_name, src_slot in source_outputs.items():
                compat = check_slot_compatibility(
                    src_slot,
                    tgt_slot,
                    strict_shape=self._config.strict_shape,
                    allow_unsafe_shapes=self._config.allow_unsafe_shapes,
                )
                if not compat.compatible:
                    if src_name == tgt_name:
                        warnings.append(
                            f"Slot '{tgt_name}' exists in both but incompatible: "
                            f"{compat.warnings[0] if compat.warnings else 'type mismatch'}"
                        )
                    continue

                try:
                    self._check_semantic(src_name, tgt_name)
                except SemanticCompatibilityError:
                    semantic_mismatches.append((src_name, tgt_name))
                    continue
                compatible.append((src_slot, compat))

            # A structurally compatible but semantically forbidden edge is a
            # real rejection, not an unconnected input.  If no admissible
            # alternative exists, surface the same semantic error as explicit
            # linking; otherwise leave the forbidden edge out of matching.
            if not compatible and semantic_mismatches:
                src_name, rejected_target = semantic_mismatches[0]
                self._check_semantic(src_name, rejected_target)

            candidate_edges[tgt_name] = sorted(
                compatible,
                key=lambda item: _candidate_sort_key(
                    item,
                    tgt_slot,
                    prefer_exact_names=self._config.prefer_exact_names,
                ),
            )

        matched_targets = _optimal_assignment(
            candidate_edges, target_inputs, prefer_exact_names=self._config.prefer_exact_names
        )
        bindings: list[SlotBinding] = []

        for tgt_name, tgt_slot in target_inputs.items():
            matched_source = matched_targets.get(tgt_name)
            if matched_source is None:
                continue

            src_slot, compat = next(
                (slot, edge_compat)
                for slot, edge_compat in candidate_edges[tgt_name]
                if slot.name == matched_source
            )
            binding = SlotBinding(
                source_method=source_sig.fqn,
                source_slot=matched_source,
                target_method=target_sig.fqn,
                target_slot=tgt_name,
                compatibility=compat,
            )
            bindings.append(binding)

            exact_name = self._config.prefer_exact_names and matched_source == tgt_name
            if not exact_name:
                warnings.append(f"Auto-linked: {matched_source} -> {tgt_name}")
            warnings.extend(_conversion_warnings(binding, src_slot, tgt_slot, self._config))
            warnings.extend(compat.warnings)

            if len(candidate_edges[tgt_name]) > 1 and not exact_name:
                others = sorted(
                    slot.name
                    for slot, _ in candidate_edges[tgt_name]
                    if slot.name != matched_source
                )
                if others:
                    warnings.append(
                        f"Multiple compatible sources for '{tgt_name}': used '{matched_source}', "
                        f"also available: {others}"
                    )

        unconnected = tuple(name for name in target_inputs if name not in matched_targets)

        if unconnected and not self._config.allow_partial_links:
            raise SlotConnectionError(
                f"Unconnected required inputs in {target_sig.fqn}: {list(unconnected)}. "
                f"Available outputs from {source_sig.fqn}: {list(source_outputs.keys())}"
            )

        for name in unconnected:
            warnings.append(f"Input slot '{name}' remains unconnected")

        return LinkResult(
            source_fqn=source_sig.fqn,
            target_fqn=target_sig.fqn,
            bindings=tuple(bindings),
            warnings=tuple(warnings),
            unconnected_inputs=unconnected,
            link_mode="auto",
        )

    def _unconnected_chain_inputs(
        self,
        signatures: Mapping[UUID, MethodSignature],
        links: Sequence[LinkResult],
    ) -> dict[UUID, tuple[str, ...]]:
        """Return joint missing slots for data-flow targets, without a status decision."""
        connected: dict[UUID, set[str]] = {}
        for link in links:
            if link.target_id is None or link.target_id not in signatures:
                continue
            supplied = connected.setdefault(link.target_id, set())
            supplied.update(binding.target_slot for binding in link.bindings)
        return {
            target_id: tuple(sorted(signatures[target_id].input_slot_names - supplied))
            for target_id, supplied in connected.items()
            if signatures[target_id].input_slot_names - supplied
        }

    def validate_chain(
        self,
        signatures: Sequence[MethodSignature] | Mapping[UUID, MethodSignature],
        links: Sequence[LinkResult],
    ) -> list[str]:
        """Recheck actual bindings and joint completeness per target occurrence.

        A mapping retains repeated-FQN occurrence identity. Sequence callers keep
        their legacy FQN identity. Roots consume external input; a target with
        incoming data-flow edges must obtain its declared inputs from their union
        when partial links are disabled. SlotSpec defines no optional/default or
        input-alias exemption, so no such exemption is inferred here.
        """
        issues: list[str] = []
        occurrence_signatures = isinstance(signatures, Mapping)
        by_id: dict[UUID | str, MethodSignature] = (
            {node_id: signature for node_id, signature in signatures.items()}
            if isinstance(signatures, Mapping)
            else {signature.fqn: signature for signature in signatures}
        )
        target_signatures: dict[UUID | str, MethodSignature] = {}
        connected: dict[UUID | str, set[str]] = {}
        for link in links:
            target_id = link.target_id if link.target_id is not None else link.target_fqn
            source_id = link.source_id if link.source_id is not None else link.source_fqn
            target_sig = by_id.get(target_id if occurrence_signatures else link.target_fqn)
            source_sig = by_id.get(source_id if occurrence_signatures else link.source_fqn)
            if target_sig is None or source_sig is None:
                issues.append("Binding endpoint is absent from chain signatures")
                continue
            target_signatures[target_id] = target_sig
            target_inputs = connected.setdefault(target_id, set())
            for binding in link.bindings:
                if (
                    binding.target_method != target_sig.fqn
                    or binding.source_method != source_sig.fqn
                    or binding.target_node_id != link.target_id
                    or binding.source_node_id != link.source_id
                ):
                    issues.append("Binding endpoint differs from its owning edge")
                    continue
                if binding.target_slot in target_inputs:
                    issues.append(
                        f"Slot {binding.target_slot} in {target_sig.fqn} connected multiple times"
                    )
                target_inputs.add(binding.target_slot)
                try:
                    replayed_edge = self._link_composition_edge(
                        source_sig,
                        target_sig,
                        {binding.source_slot: binding.target_slot},
                    )
                except (
                    SlotConnectionError,
                    SemanticCompatibilityError,
                    ShapeMismatchError,
                    UnitMismatchError,
                ) as exc:
                    issues.append(f"Invalid binding in {target_sig.fqn}: {exc}")
                else:
                    replayed_bindings = replayed_edge.bindings
                    if len(replayed_bindings) != 1 or (
                        replayed_bindings[0].compatibility != binding.compatibility
                    ):
                        issues.append(
                            f"Binding transfer plan differs from typed slot compatibility in "
                            f"{target_sig.fqn}"
                        )
        if not self._config.allow_partial_links:
            for target_id, supplied in connected.items():
                target_sig = target_signatures[target_id]
                missing = sorted(target_sig.input_slot_names - supplied)
                if missing:
                    issues.append(f"Unconnected required inputs in {target_sig.fqn}: {missing}")
        return issues


# -----------------------------------------------------------------------------
# Convenience Functions
# -----------------------------------------------------------------------------


def link_methods(
    source: MethodSignature,
    target: MethodSignature,
    mapping: Mapping[str, str] | None = None,
    *,
    strict_shape: bool = False,
    allow_unsafe_shapes: bool = False,
) -> LinkResult:
    """Validate slot bindings before accepting a method chain or DAG edge."""
    config = LinkerConfig(
        strict_shape=strict_shape,
        allow_unsafe_shapes=allow_unsafe_shapes,
    )
    linker = SlotLinker(config)
    return linker.link(source, target, explicit_mapping=mapping)


def check_linkable(
    source: MethodSignature,
    target: MethodSignature,
) -> bool:
    """Return whether two method signatures can be chained without linker errors."""
    try:
        result = link_methods(source, target)
        return result.binding_count > 0
    except (SlotConnectionError, SemanticCompatibilityError):
        return False


# -----------------------------------------------------------------------------
# Internal Helpers
# -----------------------------------------------------------------------------


def _slots_by_name(slots: Iterable[SlotSpec]) -> dict[str, SlotSpec]:
    return {slot.name: slot for slot in sorted(slots, key=lambda s: s.name)}


def _conversion_warnings(
    binding: SlotBinding,
    src_slot: SlotSpec,
    tgt_slot: SlotSpec,
    config: LinkerConfig,
) -> list[str]:
    if not config.warn_on_conversion or not binding.requires_conversion:
        return []
    if binding.requires_fx_rate:
        return [
            f"FX rate required: {src_slot.name}({src_slot.unit.symbol}) -> "
            f"{tgt_slot.name}({tgt_slot.unit.symbol})"
        ]
    factor = binding.conversion_factor
    if factor is None:
        return []
    return [
        f"Unit conversion: {src_slot.name}({src_slot.unit.symbol}) -> "
        f"{tgt_slot.name}({tgt_slot.unit.symbol}) factor={factor:.6g}"
    ]


def _candidate_sort_key(
    candidate: tuple[SlotSpec, SlotCompatibility],
    target_slot: SlotSpec,
    *,
    prefer_exact_names: bool,
) -> tuple[int, int, int, int, int, str]:
    """Order compatible edges by preference, then by stable source name."""
    source_slot, compatibility = candidate
    score = _score_candidate(
        source_slot,
        target_slot,
        compatibility,
        prefer_exact_names=prefer_exact_names,
    )
    return (
        -score[0],
        -score[1],
        -score[2],
        -score[3],
        -score[4],
        source_slot.name,
    )


def _optimal_assignment(
    candidate_edges: Mapping[str, Sequence[tuple[SlotSpec, SlotCompatibility]]],
    target_inputs: Mapping[str, SlotSpec],
    *,
    prefer_exact_names: bool,
) -> dict[str, str]:
    """Find maximum coverage, then minimum lexicographic residual-path cost.

    Successive shortest augmenting paths retain maximum cardinality without
    making a local preference irrevocable. Tuple costs preserve the five
    existing score priorities exactly; no floating weighting or dependency is
    required. Final per-target components select sorted(target, source) ties.
    Bellman-Ford admits negative reverse costs when an earlier pair is moved.
    """
    targets = sorted(target_inputs)
    sources = sorted({slot.name for edges in candidate_edges.values() for slot, _ in edges})
    source_ranks = {name: rank for rank, name in enumerate(sources)}
    zero = (0,) * (5 + len(targets))
    costs: dict[tuple[str, str], tuple[int, ...]] = {}
    for index, target in enumerate(targets):
        for source, compatibility in candidate_edges[target]:
            score = _score_candidate(
                source, target_inputs[target], compatibility, prefer_exact_names=prefer_exact_names
            )
            tie = [0] * len(targets)
            tie[index] = source_ranks[source.name] - len(sources) - 1
            costs[target, source.name] = tuple(-part for part in score) + tuple(tie)

    matched_targets: dict[str, str] = {}
    matched_sources: dict[str, str] = {}
    while True:
        target_cost = {target: zero for target in targets if target not in matched_targets}
        source_cost: dict[str, tuple[int, ...]] = {}
        previous_source: dict[str, str] = {}
        for _ in range(len(targets) + len(sources)):
            changed = False
            for (target, source), edge_cost in costs.items():
                if target not in target_cost or matched_targets.get(target) == source:
                    continue
                cost = tuple(a + b for a, b in zip(target_cost[target], edge_cost, strict=True))
                if source not in source_cost or cost < source_cost[source]:
                    source_cost[source] = cost
                    previous_source[source] = target
                    changed = True
            for source, target in matched_sources.items():
                if source not in source_cost:
                    continue
                cost = tuple(
                    a - b for a, b in zip(source_cost[source], costs[target, source], strict=True)
                )
                if target not in target_cost or cost < target_cost[target]:
                    target_cost[target] = cost
                    changed = True
            if not changed:
                break
        available = [source for source in source_cost if source not in matched_sources]
        if not available:
            return matched_targets
        source = min(available, key=lambda name: (source_cost[name], name))
        while True:
            target = previous_source[source]
            old_source = matched_targets.get(target)
            matched_targets[target] = source
            matched_sources[source] = target
            if old_source is None:
                break
            source = old_source


def _select_best_candidate(
    candidates: list[tuple[SlotSpec, SlotCompatibility]],
    target_slot: SlotSpec,
    *,
    prefer_exact_names: bool,
) -> tuple[
    tuple[SlotSpec, SlotCompatibility],
    tuple[int, int, int, int, int],
    list[tuple[SlotSpec, SlotCompatibility]],
]:
    best_score: tuple[int, int, int, int, int] | None = None
    best_candidates: list[tuple[SlotSpec, SlotCompatibility]] = []

    for src_slot, compat in candidates:
        score = _score_candidate(
            src_slot, target_slot, compat, prefer_exact_names=prefer_exact_names
        )
        if best_score is None or score > best_score:
            best_score = score
            best_candidates = [(src_slot, compat)]
        elif score == best_score:
            best_candidates.append((src_slot, compat))

    if best_score is None:
        return candidates[0], (0, 0, 0, 0, 0), candidates

    chosen = min(best_candidates, key=lambda item: item[0].name)
    return chosen, best_score, best_candidates


def _score_candidate(
    source_slot: SlotSpec,
    target_slot: SlotSpec,
    compat: SlotCompatibility,
    *,
    prefer_exact_names: bool,
) -> tuple[int, int, int, int, int]:
    name_score = 1 if prefer_exact_names and source_slot.name == target_slot.name else 0

    unit_kind = compat.adapter_plan.unit.kind
    if unit_kind == UnitAdapterKind.NONE:
        unit_score = 3 if source_slot.unit.symbol == target_slot.unit.symbol else 2
    elif unit_kind == UnitAdapterKind.LINEAR_SCALE:
        unit_score = 1
    else:
        unit_score = 0

    if source_slot.slot_type == target_slot.slot_type:
        type_score = 2
    elif compat.adapter_plan.slot_type.kind == TypeAdapterKind.VECTOR_TO_MATRIX:
        type_score = 0
    else:
        type_score = 1

    shape_kind = compat.adapter_plan.shape.kind
    if shape_kind == ShapeAdapterKind.IDENTITY:
        shape_score = 2
    elif shape_kind == ShapeAdapterKind.BROADCAST_TO:
        shape_score = 1
    elif shape_kind == ShapeAdapterKind.EXPAND_DIMS:
        shape_score = 0
    else:
        shape_score = -1

    warning_score = -len(compat.warnings)

    return (name_score, unit_score, type_score, shape_score, warning_score)
