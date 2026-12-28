"""Credal reference view over L2, L3, L6, and WorldModelRecord.

This module is a view and lift API, not a second reference store. L2/SKG,
L3/Lex, L6 intervention artifacts, and the WorldModelRecord remain the owners.
The view enumerates grounding-essential edges, derives a status from each
owner's own signals, and exposes scoped symbolic lifts for CGF relation checks.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.metadata
import json
import math
import os
import sqlite3
import stat
import sys
import tempfile
from collections import Counter, defaultdict
from collections.abc import Callable, ItemsView, Iterable, Iterator, Mapping, Sequence, ValuesView
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import (
    TYPE_CHECKING,
    Any,
    Literal,
    Protocol,
    SupportsFloat,
    SupportsIndex,
    cast,
)

import duckdb
from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.core import artifacts
from polisyos.core import contracts as core_contracts
from polisyos.core.canon import CanonSpec
from polisyos.data_forge.read_api.legal import (
    LEGAL_SOURCE_RELATION_REFUSAL,
    LegalSourceRelationVerificationMissingError,
)
from polisyos.pdc import SkgCausalPriorRef, gy_content_hash, gy_content_hash_rows
from polisyos.runtime.quality._duckdb_fts import connect_reference_fts
from polisyos.runtime.quality.intervention_substrate import (
    InterventionLeverRefusal,
    InterventionSubstrateError,
    _production_composed_world_model_record,
    load_l6_intervention_substrate,
    resolve_intervention_lever,
    resolve_law_bound_lever,
    resolve_observation_manifest_routes,
    route_observation_family_method,
)
from polisyos.runtime.quality.substrate_registry import (
    DEFAULT_L2_SCHOLAR_KG_PATH,
    DEFAULT_L3_LEX_KG_PATH,
    current_catalog_serving_source,
    default_substrate_catalog_paths,
)

if TYPE_CHECKING:
    from polisyos.core.artifacts import ArtifactStore
    from polisyos.data_forge.read_api import academic
    from polisyos.data_forge.read_api.academic import (
        PreparedSKGCredalSourceRows,
        PreparedSKGRead,
    )
    from polisyos.lex.knowledge import LegalKnowledgeStore
    from polisyos.pdc import WorldModelRecord
    from polisyos.runtime.quality.intervention_substrate import (
        InterventionSubstrateBundle,
    )

CREDAL_REFERENCE_LEGACY_SCHEMA_VERSION = "policyos.runtime.grounding_credal_reference.v2"
CREDAL_REFERENCE_SCHEMA_VERSION = "policyos.runtime.grounding_credal_reference.v3"
_SUPPORTED_CREDAL_REFERENCE_SCHEMA_VERSIONS = frozenset(
    {
        "policyos.runtime.grounding_credal_reference.v1",
        CREDAL_REFERENCE_LEGACY_SCHEMA_VERSION,
        CREDAL_REFERENCE_SCHEMA_VERSION,
    }
)


@dataclass(frozen=True)
class CredalReferenceIndexStoragePolicy:
    """Resolved process-owned spill strategy for the retained K_ref edge index.

    The byte value bounds the serialized payload retained by the in-memory
    build prefix. It never rejects or truncates an edge. A zero value selects
    the temporary disk-backed mapping immediately.
    """

    memory_payload_bytes: core_contracts.ResolvedLimit

    def __post_init__(self) -> None:
        limit = self.memory_payload_bytes
        if (
            type(limit) is not core_contracts.ResolvedLimit
            or limit.operation != "credal_reference.edge_index"
            or limit.unit != "serialized_payload_bytes"
            or limit.profile_version != _CREDAL_REFERENCE_INDEX_MEMORY_PROFILE_VERSION
            or limit.effective is None
        ):
            raise ValueError("credal_reference_index_storage_policy_invalid")

    @property
    def in_memory_payload_bytes(self) -> int:
        """Return the resolved byte trigger used to select the retained mapping."""

        value = self.memory_payload_bytes.effective
        if value is None:
            raise ValueError("credal_reference_index_storage_policy_unknown")
        return value


def resolve_credal_replay_read_limits() -> artifacts.CoreJsonReadLimits | None:
    """Select a separate, optional deployment budget for each verified replay page."""
    raw = os.environ.get(_CREDAL_REPLAY_PAGE_READ_SETTING)
    if raw is None:
        return None
    try:
        requested = int(raw)
    except ValueError as exc:
        raise ValueError("credal_reference_replay_page_read_limit_invalid") from exc
    if requested <= 0:
        raise ValueError("credal_reference_replay_page_read_limit_invalid")
    selected = core_contracts.resolve_limit(
        operation="credal_reference.replay_page_read",
        unit="serialized_payload_bytes",
        constraints={"deployment": requested},
        profile_version="policyos.runtime.credal_reference.replay_page_read.v1",
    ).effective
    if selected is None:
        raise ValueError("credal_reference_replay_page_read_limit_unknown")
    # Each lexical node occupies at least one byte of a canonical JSON payload.
    return artifacts.CoreJsonReadLimits(
        max_bytes=selected,
        max_depth=CanonSpec(forbid_floats=False, exclude_none=False).max_depth,
        max_elements=selected,
        max_manifest_bytes=selected,
    )


def resolve_credal_reference_index_storage_policy() -> CredalReferenceIndexStoragePolicy:
    """Resolve the deployment-owned K_ref spill threshold.

    ``POLISYOS_RUNTIME_KREF_INDEX_MEMORY_BYTES`` can lower or raise the default
    payload-byte threshold. Zero is valid and selects disk backing immediately.
    This setting controls only storage strategy; it does not change the complete
    edge denominator or the K_ref semantic hash.
    """

    raw_value = os.environ.get(_CREDAL_REFERENCE_INDEX_MEMORY_SETTING)
    try:
        memory_payload_bytes = (
            _CREDAL_REFERENCE_INDEX_MEMORY_DEFAULT_BYTES if raw_value is None else int(raw_value)
        )
    except ValueError as exc:
        raise ValueError("credal_reference_index_memory_limit_invalid") from exc
    if memory_payload_bytes < 0:
        raise ValueError("credal_reference_index_memory_limit_invalid")
    return CredalReferenceIndexStoragePolicy(
        memory_payload_bytes=core_contracts.resolve_limit(
            operation="credal_reference.edge_index",
            unit="serialized_payload_bytes",
            constraints={"deployment": memory_payload_bytes},
            profile_version=_CREDAL_REFERENCE_INDEX_MEMORY_PROFILE_VERSION,
        )
    )


def _credal_reference_schema_admission_error(schema_version: object) -> str | None:
    """Return an admission error for unsupported K_ref schema versions."""

    if (
        not isinstance(schema_version, str)
        or schema_version not in _SUPPORTED_CREDAL_REFERENCE_SCHEMA_VERSIONS
    ):
        return "credal_reference_schema_not_supported"
    return None


GROUNDING_BACKEND_AVAILABILITY_SCHEMA_VERSION = "policyos.runtime.grounding_backend_availability.v1"
DEFAULT_REFERENCE_AS_OF = "2026-06-29"
DEFAULT_DATA_FORGE_CATALOG_PATH = (
    "production_data/datasets_full_phase3full_20260327_183054/dataset_catalog.duckdb"
)
_CREDAL_REPLAY_PAGE_READ_SETTING = "POLISYOS_RUNTIME_KREF_PAGE_READ_BYTES"
_CREDAL_REFERENCE_INDEX_MEMORY_SETTING = "POLISYOS_RUNTIME_KREF_INDEX_MEMORY_BYTES"
_CREDAL_REFERENCE_INDEX_MEMORY_DEFAULT_BYTES = 16 * 1024 * 1024
_CREDAL_REFERENCE_INDEX_MEMORY_PROFILE_VERSION = "policyos.runtime.credal_reference.index_memory.v1"
NUMERIC_SCALING = "basis_points"
ESSENTIAL_EDGE_SCOPE_CRITERION = (
    "An owner edge class is grounding-essential iff a JTCG hard constraint "
    "(slot_exists, allowed_target_type, unit_compatible, lex_applicable, "
    "threshold_satisfied, knob_maps_to, method.treatment/outcome, "
    "admissibility) or an RT1 relation axis (op, target, do_value, sign, "
    "params, unit, scope, population, time, outcome, effect_path, estimand, "
    "admissibility) depends on it."
)
_INCLUDED_EDGE_CLASSES: tuple[dict[str, str], ...] = (
    {
        "modality": "L2_CANONICAL_VARIABLE",
        "owner_table": "ac_skg_variables",
        "dependency": "JTCG target identity; RT1 target/scope/population axes",
        "selection": "all SKG canonical-variable rows",
    },
    {
        "modality": "L2_VARIABLE_HIERARCHY",
        "owner_table": "ac_skg_variables.parent_name/approved_parent_name",
        "dependency": "RT1 specialization/generalization narrower/broader axis",
        "selection": "rows with a parent_name or approved_parent_name signal",
    },
    {
        "modality": "L2_VARIABLE_ALIGNMENT",
        "owner_table": "ac_skg_variable_synonyms",
        "dependency": "JTCG/RT1 synonym and canonical target grounding",
        "selection": "all SKG synonym-alignment rows",
    },
    {
        "modality": "L2_DATA_FORGE_VARIABLE_ALIGNMENT",
        "owner_table": "ds_variable_alignments",
        "dependency": "grounding retrieval and exact raw-to-canonical variable binding",
        "selection": "all production Data Forge variable-alignment rows",
    },
    {
        "modality": "L2_CAUSAL_EDGE",
        "owner_table": "ac_skg_edges",
        "dependency": "RT1 effect_path/sign axes and causal neighbourhood grounding",
        "selection": "all exact SKG causal-edge rows",
    },
    {
        "modality": "L2_FAMILY_EDGE",
        "owner_table": "ac_skg_family_edges",
        "dependency": "RT1 effect_path and specialization/generalization axes",
        "selection": "all SKG family-level causal-edge rows",
    },
    {
        "modality": "L2_MODERATION_EDGE",
        "owner_table": "ac_skg_moderation_edges",
        "dependency": "RT1 estimand/effect_path moderation axis",
        "selection": "all SKG moderation-edge rows",
    },
    {
        "modality": "L2_CAUSAL_CLAIM",
        "owner_table": "ac_causal_claims",
        "dependency": "RT1 sign/effect_path/admissibility axes",
        "selection": "all SKG causal-claim rows",
    },
    {
        "modality": "L2_CONTESTED_EDGE",
        "owner_table": "ac_skg_contested_edges",
        "dependency": "credal ambiguity for conflicting causal directions",
        "selection": "all SKG contested-edge rows",
    },
    {
        "modality": "L3_RULE_THRESHOLD",
        "owner_table": "lex_rule_thresholds joined to lex_normative_ready_facts",
        "dependency": "JTCG lex_applicable/threshold_satisfied/unit_compatible",
        "selection": "all L3 rule-threshold rows",
    },
    {
        "modality": "L3_AMENDMENT",
        "owner_table": "lex_amendments",
        "dependency": "JTCG legal applicability and effective-window status",
        "selection": "all L3 amendment rows",
    },
    {
        "modality": "L3_REFERENCE_EDGE",
        "owner_table": "lex_reference_edges",
        "dependency": "cross-provision admissibility/applicability references",
        "selection": "all resolved and partial L3 cross-reference rows",
    },
    {
        "modality": "L6_KNOB_OPERATOR",
        "owner_table": "intervention_knob_dictionary",
        "dependency": "JTCG knob_maps_to/operator compatibility",
        "selection": "all L6 knob dictionary entries",
    },
    {
        "modality": "L6_KNOB_WORLD_SLOT",
        "owner_table": "intervention_knob_dictionary + WorldModelRecord",
        "dependency": "JTCG allowed target world slots",
        "selection": "all L6 knob-to-world-slot bindings",
    },
    {
        "modality": "L6_LEX_INTERVENTION_MAP",
        "owner_table": "lex_intervention_map",
        "dependency": "JTCG law-to-knob admissibility",
        "selection": "all L6 law-token to knob bindings",
    },
    {
        "modality": "L6_OBSERVATION_CONTRACT_ROUTE",
        "owner_table": "observation_to_contract_manifest",
        "dependency": "JTCG method.treatment/outcome routing",
        "selection": "all observation family routes",
    },
    {
        "modality": "WMR_WORLD_SLOT",
        "owner_table": "WorldModelRecord.policy_slot_map",
        "dependency": "JTCG slot_exists/allowed_target_type/unit_compatible",
        "selection": "all composed WMR policy slots",
    },
    {
        "modality": "WMR_POLICY_SLOT_MAP",
        "owner_table": "WorldModelRecord.policy_slot_map",
        "dependency": "policy-slot map lookup for JTCG target binding",
        "selection": "all composed WMR policy-slot map rows",
    },
)
_EXCLUDED_EDGE_CLASSES: tuple[dict[str, str], ...] = (
    {
        "owner_table": "ds_alignment_audit",
        "criterion_decision": "excluded",
        "reason": (
            "audit trail over ds_variable_alignments; not a separate JTCG/RT1 "
            "edge class once the authoritative alignment row is included"
        ),
    },
    {
        "owner_table": "ds_alignment_hints",
        "criterion_decision": "excluded",
        "reason": (
            "pre-binding hints only; no adopted raw-to-canonical edge and zero "
            "production rows in the current owner store"
        ),
    },
    {
        "owner_table": "ac_claim_adjudications",
        "criterion_decision": "excluded",
        "reason": (
            "claim-quality evidence consumed by L2 claim/edge status derivation, "
            "not a distinct hard-constraint reference edge"
        ),
    },
    {
        "owner_table": "lex_references",
        "criterion_decision": "excluded",
        "reason": (
            "raw reference extraction predecessor; lex_reference_edges is the "
            "resolved/partial cross-provision edge owner"
        ),
    },
    {
        "owner_table": "lex_reference_resolution_audit",
        "criterion_decision": "excluded",
        "reason": (
            "resolution audit trail for lex_reference_edges; not a separate "
            "admissibility edge class"
        ),
    },
)

type CredalReferenceStatus = Literal[
    "confirmed",
    "contested",
    "incomplete",
    "deprecated",
    "out_of_scope",
]
type CompletionKind = Literal[
    "fixed",
    "alternative",
    "may_exist",
    "may_not_exist",
    "partial",
    "excluded",
]
type EdgeKey = tuple[str, str]


def _freeze_reference_text(value: str) -> str:
    """Copy string subclasses to their immutable JSON wire value."""

    return str.__str__(value)


def _freeze_reference_mapping_key(key: object) -> str | int | float | bool | None:
    """Copy every JSON-supported mapping-key subclass to a builtin scalar."""

    if key is None:
        return None
    if type(key) is bool:
        return bool(key)
    if isinstance(key, str):
        return str.__str__(key)
    if isinstance(key, int):
        return int.__int__(key)
    if isinstance(key, float):
        return float.__float__(key)
    raise TypeError("credal_reference_mapping_key_not_json_scalar")


class _FrozenReferenceList(tuple[Any, ...]):
    """Tuple-backed list snapshot with the source list's value equality."""

    __slots__ = ()

    def __eq__(self, other: object) -> bool:
        if isinstance(other, list):
            other = tuple(list.__iter__(other))
        return tuple.__eq__(self, other) is True

    def __ne__(self, other: object) -> bool:
        return not self == other


@dataclass(frozen=True, eq=False, repr=False)
class _FrozenReferenceMapping(Mapping[Any, Any]):
    """Immutable lookup view with a lazily materialized legacy JSON wire."""

    _view: Mapping[Any, Any]
    _wire_is_dict: bool = field(repr=False)
    _wire_items: tuple[tuple[object, object], ...] = field(repr=False)
    _wire_fallback: str | None = field(repr=False)
    _wire_json_cache: str | None = field(default=None, init=False, repr=False, compare=False)

    @property
    def _wire_json(self) -> str:
        """Return the exact legacy wire, serializing this subtree at most once."""

        cached = self._wire_json_cache
        if cached is not None:
            return cached
        wire_json = json.dumps(
            _reference_wire_projection(self),
            ensure_ascii=False,
            sort_keys=False,
            default=str,
        )
        object.__setattr__(self, "_wire_json_cache", wire_json)
        return wire_json

    def __repr__(self) -> str:
        """Keep the prior private representation used by JSON's default=str path."""

        return f"_FrozenReferenceMapping(_view={self._view!r}, _wire_json={self._wire_json!r})"

    def __getitem__(self, key: object) -> object:
        return self._view[key]

    def __iter__(self) -> Iterator[Any]:
        return iter(self._view)

    def __len__(self) -> int:
        return len(self._view)

    def __eq__(self, other: object) -> bool:
        return self._view == other


def _reference_wire_projection(value: object) -> object:
    """Materialize the captured value using the existing JSON-facing rules."""

    if type(value) in (bool, type(None), str, int, float, bytes):
        return value
    if isinstance(value, _FrozenReferenceMapping):
        if not value._wire_is_dict:
            return value._wire_fallback
        return {key: _reference_wire_projection(item) for key, item in value._wire_items}
    if isinstance(value, _FrozenReferenceList | tuple):
        return [_reference_wire_projection(item) for item in value]
    return value


_REFERENCE_JSON_LOAD_FALLBACK = object()


def _reference_json_parsed_projection(value: object) -> object:
    """Project captured string-key JSON directly, or request the legacy wire parser."""

    if type(value) is int:
        max_digits = sys.get_int_max_str_digits()
        if max_digits != 0 and value.bit_length() > max_digits * 3:
            return _REFERENCE_JSON_LOAD_FALLBACK
        return value
    if type(value) in (bool, type(None), str, float):
        return value
    if type(value) is bytes:
        return str(value)
    if isinstance(value, _FrozenReferenceMapping):
        if not value._wire_is_dict:
            return value._wire_fallback
        projected: dict[str, object] = {}
        for key, item in value._wire_items:
            if type(key) is not str:
                return _REFERENCE_JSON_LOAD_FALLBACK
            projected_item = _reference_json_parsed_projection(item)
            if projected_item is _REFERENCE_JSON_LOAD_FALLBACK:
                return _REFERENCE_JSON_LOAD_FALLBACK
            projected[key] = projected_item
        return projected
    if isinstance(value, _FrozenReferenceList | tuple):
        projected_items = []
        for item in value:
            projected_item = _reference_json_parsed_projection(item)
            if projected_item is _REFERENCE_JSON_LOAD_FALLBACK:
                return _REFERENCE_JSON_LOAD_FALLBACK
            projected_items.append(projected_item)
        return projected_items
    return str(value)


def _capture_reference_payload(
    value: object,
    ancestors: set[int] | None = None,
    memo: dict[int, object] | None = None,
    captured_nodes: set[int] | None = None,
) -> object:
    """Freeze a value once per source-container identity without serializing subtrees."""

    if type(value) in (bool, type(None), str, int, float, bytes):
        return value
    if isinstance(value, _FrozenReferenceMapping):
        return value
    active_ancestors = ancestors if ancestors is not None else set()
    captured_by_identity = memo if memo is not None else {}
    newly_captured = captured_nodes if captured_nodes is not None else set()
    if isinstance(value, Mapping | list | tuple):
        marker = id(value)
        if marker in active_ancestors:
            raise ValueError("Circular reference detected")
        if marker in captured_by_identity:
            return captured_by_identity[marker]
        active_ancestors.add(marker)
        try:
            if isinstance(value, Mapping):
                if isinstance(value, dict):
                    source_items = tuple(value.items())
                    captured_by_source_key: dict[object, object] = {}
                    frozen_key_by_source_key: dict[object, object] = {}
                    wire_items: list[tuple[object, object]] = []
                    for key, item in sorted(source_items):
                        frozen_key = _freeze_reference_mapping_key(key)
                        frozen_item = _capture_reference_payload(
                            item,
                            active_ancestors,
                            captured_by_identity,
                            newly_captured,
                        )
                        captured_by_source_key[key] = frozen_item
                        frozen_key_by_source_key[key] = frozen_key
                        wire_items.append((frozen_key, frozen_item))
                    frozen_view = MappingProxyType(
                        {
                            frozen_key_by_source_key[key]: captured_by_source_key[key]
                            for key, _item in source_items
                        }
                    )
                    frozen_mapping = _FrozenReferenceMapping(
                        frozen_view,
                        True,
                        tuple(wire_items),
                        None,
                    )
                else:
                    fallback_text = str(value)
                    frozen_view = MappingProxyType(
                        {
                            _freeze_reference_mapping_key(key): _capture_reference_payload(
                                item,
                                active_ancestors,
                                captured_by_identity,
                                newly_captured,
                            )
                            for key, item in value.items()
                        }
                    )
                    frozen_mapping = _FrozenReferenceMapping(
                        frozen_view,
                        False,
                        (),
                        fallback_text,
                    )
                captured_by_identity[marker] = frozen_mapping
                newly_captured.add(id(frozen_mapping))
                return frozen_mapping
            captured_items = tuple(
                _capture_reference_payload(
                    item,
                    active_ancestors,
                    captured_by_identity,
                    newly_captured,
                )
                for item in value
            )
            frozen_sequence = (
                _FrozenReferenceList(captured_items) if isinstance(value, list) else captured_items
            )
            captured_by_identity[marker] = frozen_sequence
            newly_captured.add(id(frozen_sequence))
            return frozen_sequence
        finally:
            active_ancestors.remove(marker)
    if isinstance(value, str):
        return str.__str__(value)
    if isinstance(value, int):
        return int.__int__(value)
    if isinstance(value, float):
        return float.__float__(value)
    if isinstance(value, bytes):
        return str(value)
    return str(value)


def _reference_wire_validation_roots(
    value: object,
    captured_nodes: set[int],
) -> tuple[_FrozenReferenceMapping, ...]:
    """Return unique dict subtrees whose JSON validity is not covered by an ancestor."""

    roots: dict[int, _FrozenReferenceMapping] = {}
    visited: set[tuple[int, bool]] = set()

    def visit(node: object, inside_dict_wire: bool) -> None:
        if type(node) in (bool, type(None), str, int, float, bytes):
            return
        if isinstance(node, _FrozenReferenceMapping):
            marker = id(node)
            if marker not in captured_nodes:
                return
            state = (marker, inside_dict_wire)
            if state in visited:
                return
            visited.add(state)
            if node._wire_is_dict:
                if not inside_dict_wire:
                    roots.setdefault(marker, node)
                for child in node._view.values():
                    child_is_fallback_mapping = isinstance(child, _FrozenReferenceMapping) and not (
                        child._wire_is_dict
                    )
                    visit(child, not child_is_fallback_mapping)
                return
            for child in node._view.values():
                visit(child, False)
            return
        if isinstance(node, _FrozenReferenceList | tuple):
            state = (id(node), inside_dict_wire)
            if state in visited:
                return
            visited.add(state)
            for child in node:
                visit(child, inside_dict_wire)

    visit(value, False)
    return tuple(roots.values())


def _freeze_reference_payload(value: object) -> object:
    """Return an immutable snapshot while validating each independent legacy JSON subtree."""

    if isinstance(value, _FrozenReferenceMapping):
        return value
    if type(value) is dict and not value:
        empty_snapshot = _FrozenReferenceMapping(MappingProxyType({}), True, (), None)
        object.__setattr__(empty_snapshot, "_wire_json_cache", "{}")
        return empty_snapshot
    captured_nodes: set[int] = set()
    captured = _capture_reference_payload(
        value,
        ancestors=set(),
        memo={},
        captured_nodes=captured_nodes,
    )
    for root in _reference_wire_validation_roots(captured, captured_nodes):
        _ = root._wire_json
    return captured


def _materialize_reference_value(value: object) -> object:
    """Copy a captured lookup tree into detached containers for typed consumers."""

    if isinstance(value, Mapping):
        return _materialize_reference_mapping(value)
    if isinstance(value, _FrozenReferenceList):
        return [_materialize_reference_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_materialize_reference_value(item) for item in value)
    if isinstance(value, list):
        return [_materialize_reference_value(item) for item in value]
    return value


def _materialize_reference_mapping(value: object) -> dict[str, Any]:
    """Return a detached builtin mapping tree for a typed mapping field."""

    if not isinstance(value, Mapping):
        return {}
    return {key: _materialize_reference_value(item) for key, item in value.items()}


@dataclass(frozen=True)
class AdmissibleCompletion:
    """One symbolic reference completion for a credal edge."""

    completion_kind: CompletionKind
    value: Mapping[str, Any] = field(default_factory=dict)
    reason: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.value, Mapping):
            raise TypeError("credal_reference_completion_value_must_be_mapping")
        object.__setattr__(self, "completion_kind", _freeze_reference_text(self.completion_kind))
        object.__setattr__(self, "reason", _freeze_reference_text(self.reason))
        object.__setattr__(self, "value", _freeze_reference_payload(self.value))

    def to_payload(self) -> dict[str, Any]:
        """Return a stable JSON payload."""

        return {
            "completion_kind": self.completion_kind,
            "reason": self.reason,
            "value": _json_ready(self.value),
        }


def _credal_reference_source_profile_content_hash(payload: Mapping[str, Any]) -> str:
    """Hash source identity while keeping transaction time as separate provenance.

    The read timestamp remains in the profile payload and is validated as UTC, but
    an otherwise identical source read must not create a new causal K_ref epoch.
    Source bytes, selected version, query/schema, and status semantics remain bound.
    """
    semantic_payload = {
        key: value
        for key, value in payload.items()
        if key not in {"content_hash", "source_read_prepared_at_utc"}
    }
    return gy_content_hash(semantic_payload)


class CredalReferenceSourceProfile(BaseModel):
    """Candidate-only byte profile for the WMR-selected Academic SKG read."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["runtime.quality.credal_reference_skg_source_profile.v1"] = (
        "runtime.quality.credal_reference_skg_source_profile.v1"
    )
    selection_owner: Literal[
        "world_model_record.skg_causal_prior_ref",
        "legacy.default_l2_source",
    ]
    world_model_record_content_hash: str | None = Field(
        default=None, pattern=r"^sha256:[0-9a-f]{64}$"
    )
    skg_causal_prior_ref: SkgCausalPriorRef | None = None
    source_snapshot_ref: str = Field(min_length=1)
    source_snapshot_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_binding_schema_version: str = Field(min_length=1)
    query_version: str = Field(min_length=1)
    source_read_prepared_at_utc: str = Field(min_length=20)
    authority_band: Literal["candidate"] = "candidate"
    source_snapshot_authenticity: Literal["not_established"] = "not_established"
    currentness_status: Literal["not_established"] = "not_established"
    time_semantics: Literal["read_transaction_opened_at"] = "read_transaction_opened_at"
    content_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _verify_source_selection(self) -> CredalReferenceSourceProfile:
        if self.selection_owner == "world_model_record.skg_causal_prior_ref":
            if self.skg_causal_prior_ref is None or self.world_model_record_content_hash is None:
                raise ValueError("credal_reference_skg_wmr_selector_missing")
        elif (
            self.skg_causal_prior_ref is not None
            or self.world_model_record_content_hash is not None
        ):
            raise ValueError("credal_reference_skg_legacy_selector_mismatch")
        try:
            prepared_at = datetime.fromisoformat(
                self.source_read_prepared_at_utc.replace("Z", "+00:00")
            )
        except ValueError as exc:
            raise ValueError("credal_reference_skg_source_read_time_invalid") from exc
        if (
            prepared_at.tzinfo is None
            or prepared_at.utcoffset() != UTC.utcoffset(prepared_at)
            or not self.source_read_prepared_at_utc.endswith("Z")
        ):
            raise ValueError("credal_reference_skg_source_read_time_unqualified")
        expected = _credal_reference_source_profile_content_hash(
            self.model_dump(mode="json", exclude={"content_hash"})
        )
        if self.content_hash != expected:
            raise ValueError("credal_reference_skg_source_profile_hash_mismatch")
        return self


def _data_forge_catalog_source_profile_content_hash(payload: Mapping[str, Any]) -> str:
    """Hash the selected catalog basis while keeping read time as separate provenance."""

    semantic_payload = {
        key: value
        for key, value in payload.items()
        if key not in {"content_hash", "source_read_prepared_at_utc"}
    }
    return gy_content_hash(semantic_payload)


class CredalReferenceCatalogSourceProfile(BaseModel):
    """Candidate-only profile of the exact catalog rows consumed by K_ref."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal[
        "runtime.quality.credal_reference_data_forge_catalog_source_profile.v1"
    ] = "runtime.quality.credal_reference_data_forge_catalog_source_profile.v1"
    selection_owner: Literal[
        "catalog_serving_source_paths",
        "legacy.default_l1_catalog",
    ]
    source_repo_root: str = Field(min_length=1)
    source_snapshot_root: str = Field(min_length=1)
    source_database_path: str = Field(min_length=1)
    catalog_run_profile: core_contracts.CatalogRunProfile | None = None
    selection_basis: Literal[
        "legacy_default_candidate_only",
        "explicit_path_candidate_only",
    ]
    source_version: str = Field(min_length=1)
    alignment_table: Literal["ds_variable_alignments"] = "ds_variable_alignments"
    alignment_query_version: Literal["full_primary_key_order_v1"] = "full_primary_key_order_v1"
    alignment_row_count: int = Field(ge=0)
    alignment_rows_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    source_read_prepared_at_utc: str = Field(min_length=20)
    authority_band: Literal["candidate"] = "candidate"
    source_snapshot_authenticity: Literal["not_established"] = "not_established"
    currentness_status: Literal["not_established"] = "not_established"
    time_semantics: Literal["read_transaction_opened_at"] = "read_transaction_opened_at"
    content_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _verify_selected_catalog_basis(self) -> CredalReferenceCatalogSourceProfile:
        if not all(
            Path(value).is_absolute()
            for value in (
                self.source_repo_root,
                self.source_snapshot_root,
                self.source_database_path,
            )
        ):
            raise ValueError("credal_reference_catalog_source_paths_must_be_absolute")
        if self.selection_basis == "explicit_path_candidate_only":
            if self.selection_owner != "catalog_serving_source_paths":
                raise ValueError("credal_reference_catalog_source_selector_mismatch")
            if self.catalog_run_profile is None:
                raise ValueError("credal_reference_catalog_source_profile_missing")
        elif self.selection_owner not in {
            "catalog_serving_source_paths",
            "legacy.default_l1_catalog",
        }:
            raise ValueError("credal_reference_catalog_source_selector_mismatch")
        try:
            prepared_at = datetime.fromisoformat(
                self.source_read_prepared_at_utc.replace("Z", "+00:00")
            )
        except ValueError as exc:
            raise ValueError("credal_reference_catalog_source_read_time_invalid") from exc
        if (
            prepared_at.tzinfo is None
            or prepared_at.utcoffset() != UTC.utcoffset(prepared_at)
            or not self.source_read_prepared_at_utc.endswith("Z")
        ):
            raise ValueError("credal_reference_catalog_source_read_time_unqualified")
        expected = _data_forge_catalog_source_profile_content_hash(
            self.model_dump(mode="json", exclude={"content_hash"})
        )
        if self.content_hash != expected:
            raise ValueError("credal_reference_catalog_source_profile_hash_mismatch")
        return self


def credal_reference_l2_source_profile(
    reference: CredalReference,
) -> CredalReferenceSourceProfile | None:
    """Resolve the unique selected-source profile carried by a K_ref snapshot.

    Historical references without the profile remain readable. A newly profiled
    reference must carry the same complete profile on every SKG-owned L2 edge.
    Independent Data Forge alignment edges retain their own provenance, while
    the K_ref component binding must equal the selected profile content hash.
    """

    expected_hash = reference.component_versions.get("L2_SOURCE_PROFILE")
    if expected_hash is None:
        for edge in reference.essential_edges.values():
            if edge.provenance.get("selected_source_profile") is not None:
                raise ValueError("credal_reference_skg_source_profile_component_missing")
        return None
    selected_source_count = 0
    profile_count = 0
    resolved_profile: CredalReferenceSourceProfile | None = None
    for edge in reference.essential_edges.values():
        selected_source_edge = edge.modality.startswith("L2_") and (
            edge.provenance.get("owner") == "L2"
        )
        raw_profile = edge.provenance.get("selected_source_profile")
        if raw_profile is None:
            if selected_source_edge:
                raise ValueError("credal_reference_skg_source_profile_denominator_mismatch")
            continue
        profile_count += 1
        if not selected_source_edge:
            raise ValueError("credal_reference_skg_source_profile_denominator_mismatch")
        selected_source_count += 1
        profile = CredalReferenceSourceProfile.model_validate(_json_ready(raw_profile))
        if profile.content_hash != expected_hash:
            raise ValueError("credal_reference_skg_source_profile_denominator_mismatch")
        resolved_profile = profile
    if (
        selected_source_count == 0
        or profile_count != selected_source_count
        or resolved_profile is None
    ):
        raise ValueError("credal_reference_skg_source_profile_denominator_mismatch")
    return resolved_profile


def credal_reference_data_forge_catalog_source_profile(
    reference: CredalReference,
) -> CredalReferenceCatalogSourceProfile | None:
    """Resolve and verify the full selected Data Forge row basis retained by K_ref.

    Historical v1/v2 references remain readable without a catalog profile. Their
    missing source identity stays unknown; this reader never reconstructs it from
    the current default path.
    """

    expected_hash = reference.component_versions.get("DATA_FORGE_CATALOG_SOURCE_PROFILE")
    profile = reference.data_forge_catalog_source_profile
    if expected_hash is None:
        if profile is not None or any(
            edge.modality == "L2_DATA_FORGE_VARIABLE_ALIGNMENT"
            and "selected_catalog_source_profile_hash" in edge.provenance
            for edge in reference.essential_edges.values()
        ):
            raise ValueError("credal_reference_catalog_source_profile_component_missing")
        return None
    if profile is None:
        raise ValueError("credal_reference_catalog_source_profile_missing")
    validated = CredalReferenceCatalogSourceProfile.model_validate(profile.model_dump(mode="json"))
    data_forge_edge_count = 0
    for edge in reference.essential_edges.values():
        if edge.modality != "L2_DATA_FORGE_VARIABLE_ALIGNMENT":
            continue
        data_forge_edge_count += 1
        if (
            edge.provenance.get("selected_catalog_source_profile_hash") != expected_hash
            or edge.provenance.get("version") != validated.source_version
        ):
            raise ValueError("credal_reference_catalog_source_profile_denominator_mismatch")
    if (
        validated.content_hash != expected_hash
        or validated.alignment_row_count != data_forge_edge_count
    ):
        raise ValueError("credal_reference_catalog_source_profile_denominator_mismatch")
    return validated


class _CredalSourceRowReader(Protocol):
    """Repeatable typed readers used by the complete L2 edge composer."""

    def iter_variables(self) -> Iterator[Any]: ...

    def iter_variable_synonyms(self) -> Iterator[Any]: ...

    def iter_causal_edges(self) -> Iterator[Any]: ...

    def iter_family_edges(self) -> Iterator[Any]: ...

    def iter_moderation_edges(self) -> Iterator[Any]: ...

    def iter_contested_edges(self) -> Iterator[Any]: ...

    def iter_causal_claim_results(self) -> Iterator[Any]: ...


@dataclass(frozen=True)
class _TupleCredalSourceRowReader:
    """Compatibility adapter for the existing full immutable SKG row value."""

    rows: PreparedSKGCredalSourceRows

    def iter_variables(self) -> Iterator[Any]:
        return iter(self.rows.variables)

    def iter_variable_synonyms(self) -> Iterator[Any]:
        return iter(self.rows.variable_synonyms)

    def iter_causal_edges(self) -> Iterator[Any]:
        return iter(self.rows.causal_edges)

    def iter_family_edges(self) -> Iterator[Any]:
        return iter(self.rows.family_edges)

    def iter_moderation_edges(self) -> Iterator[Any]:
        return iter(self.rows.moderation_edges)

    def iter_contested_edges(self) -> Iterator[Any]:
        return iter(self.rows.contested_edges)

    def iter_causal_claim_results(self) -> Iterator[Any]:
        return iter(self.rows.causal_claim_results)


class _CredalSourceFetchManyRows(Protocol):
    """Small result-cursor protocol for the L3 temporal metadata projection."""

    def fetchmany(self, size: int = 1) -> Sequence[Sequence[object]]: ...


class _CredalSourceRowStream(Protocol):
    """Typed, source-bound SKG batches consumed without retaining source tuples."""

    source_snapshot_ref: str
    source_snapshot_sha256: str
    version_id: int

    def iter_variables(self) -> Iterator[Any]: ...

    def iter_variable_synonyms(self) -> Iterator[Any]: ...

    def iter_causal_edges(self) -> Iterator[Any]: ...

    def iter_family_edges(self) -> Iterator[Any]: ...

    def iter_moderation_edges(self) -> Iterator[Any]: ...

    def iter_contested_edges(self) -> Iterator[Any]: ...

    def iter_causal_claim_results(self) -> Iterator[Any]: ...

    def iter_synthetic_values(self) -> Iterator[bool | None]: ...


@dataclass(frozen=True)
class _PreparedL2Source:
    """One WMR-selected source and its owner-held, read-only transaction."""

    prepared_read: PreparedSKGRead
    profile: CredalReferenceSourceProfile
    version: str


@dataclass(frozen=True)
class _PreparedDataForgeCatalogSource:
    """Profile-first catalog reader held open by its DataForge owner."""

    profile: CredalReferenceCatalogSourceProfile
    iter_rows: Callable[[], Iterator[tuple[Any, ...]]]


@dataclass(frozen=True)
class CredalReferenceEdge:
    """Statused, content-addressed grounding edge in the credal reference."""

    modality: str
    edge_id: str
    status: CredalReferenceStatus
    admissible_completions: tuple[AdmissibleCompletion, ...]
    provenance: Mapping[str, Any]
    unit: str | None = None
    scale: str | None = None
    content_hash: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.provenance, Mapping):
            raise TypeError("credal_reference_edge_provenance_must_be_mapping")
        completions = tuple(self.admissible_completions)
        if any(not isinstance(item, AdmissibleCompletion) for item in completions):
            raise TypeError("credal_reference_edge_completion_type_invalid")
        object.__setattr__(self, "modality", _freeze_reference_text(self.modality))
        object.__setattr__(self, "edge_id", _freeze_reference_text(self.edge_id))
        object.__setattr__(self, "status", _freeze_reference_text(self.status))
        if self.unit is not None:
            object.__setattr__(self, "unit", _freeze_reference_text(self.unit))
        if self.scale is not None:
            object.__setattr__(self, "scale", _freeze_reference_text(self.scale))
        object.__setattr__(self, "content_hash", _freeze_reference_text(self.content_hash))
        object.__setattr__(self, "admissible_completions", completions)
        object.__setattr__(self, "provenance", _freeze_reference_payload(self.provenance))

    @property
    def key(self) -> EdgeKey:
        """Return the canonical edge key."""

        return (self.modality, self.edge_id)

    @property
    def is_set_valued(self) -> bool:
        """Return whether the edge exposes more than one admissible completion."""

        return len(self.admissible_completions) > 1

    def with_content_hash(self) -> CredalReferenceEdge:
        """Return the same edge with a stable semantic content hash populated."""

        return replace(
            self,
            content_hash=gy_content_hash(self._hash_payload(semantic_content=True)),
        )

    def to_payload(self) -> dict[str, Any]:
        """Return the full payload, including transaction-time provenance."""

        payload = self._hash_payload()
        payload["content_hash"] = self.content_hash
        return payload

    def _hash_payload(self, *, semantic_content: bool = False) -> dict[str, Any]:
        provenance = _json_ready(self.provenance)
        if semantic_content and isinstance(provenance, dict):
            selected_profile = provenance.get("selected_source_profile")
            if isinstance(selected_profile, dict):
                selected_profile.pop("source_read_prepared_at_utc", None)
        return {
            "admissible_completions": [
                completion.to_payload() for completion in self.admissible_completions
            ],
            "edge_id": self.edge_id,
            "modality": self.modality,
            "provenance": provenance,
            "scale": self.scale,
            "status": self.status,
            "unit": self.unit,
        }


class _CredalReferenceIndexUnavailableError(RuntimeError):
    """A sealed ephemeral edge index is missing, changed, or unreadable."""


class _ImmutableCredalReferenceEdgeMapping(Mapping[EdgeKey, CredalReferenceEdge]):
    """Privately created immutable Mapping implementations used by K_ref."""

    def __eq__(self, other: object) -> bool:
        if self is other:
            return True
        if not isinstance(other, Mapping) or len(self) != len(other):
            return False
        missing = object()
        return all(other.get(key, missing) == edge for key, edge in self.items())

    def __repr__(self) -> str:
        return f"<{type(self).__name__} edge_count={len(self)}>"


class _MemoryCredalReferenceEdgeMapping(_ImmutableCredalReferenceEdgeMapping):
    """Small sealed K_ref mapping backed by one privately owned read-only dict."""

    __slots__ = ("_edges",)

    def __init__(self, edges: dict[EdgeKey, CredalReferenceEdge]) -> None:
        self._edges: Mapping[EdgeKey, CredalReferenceEdge] = MappingProxyType(edges)

    def __getitem__(self, key: EdgeKey) -> CredalReferenceEdge:
        return self._edges[key]

    def __iter__(self) -> Iterator[EdgeKey]:
        return iter(self._edges)

    def __len__(self) -> int:
        return len(self._edges)

    def items(self) -> ItemsView[EdgeKey, CredalReferenceEdge]:
        return self._edges.items()

    def values(self) -> ValuesView[CredalReferenceEdge]:
        return self._edges.values()


class _DiskCredalReferenceEdgeValues(ValuesView[CredalReferenceEdge]):
    """Single-cursor values view for a disk-backed K_ref mapping."""

    def __iter__(self) -> Iterator[CredalReferenceEdge]:
        return self._mapping._iter_values()


class _DiskCredalReferenceEdgeItems(ItemsView[EdgeKey, CredalReferenceEdge]):
    """Single-cursor items view for a disk-backed K_ref mapping."""

    def __iter__(self) -> Iterator[tuple[EdgeKey, CredalReferenceEdge]]:
        return self._mapping._iter_items()


class _DiskCredalReferenceEdgeMapping(_ImmutableCredalReferenceEdgeMapping):
    """Sealed, per-reference SQLite index whose edge payloads load on demand."""

    __slots__ = (
        "_closed",
        "_content_validated_signature",
        "_path",
        "_row_count",
        "_stat_signature",
        "_temporary_directory",
    )

    def __init__(
        self,
        *,
        path: Path,
        temporary_directory: tempfile.TemporaryDirectory[str],
        row_count: int,
    ) -> None:
        self._path = path
        self._temporary_directory = temporary_directory
        self._row_count = row_count
        self._closed = False
        self._content_validated_signature: tuple[int, int, int, int, int, int] | None = None
        self._stat_signature = self._current_stat_signature()

    def __getitem__(self, key: EdgeKey) -> CredalReferenceEdge:
        self._validate_key(key)
        self._assert_unchanged()
        try:
            with closing(self._open_read_only()) as connection:
                row = connection.execute(
                    "SELECT payload FROM edges WHERE modality = ? AND edge_id = ?",
                    key,
                ).fetchone()
                self._assert_unchanged()
        except _CredalReferenceIndexUnavailableError:
            raise
        except (OSError, sqlite3.Error) as exc:
            raise _CredalReferenceIndexUnavailableError(
                "credal_reference_edge_index_unavailable"
            ) from exc
        if row is None:
            raise KeyError(key)
        return _decode_credal_reference_edge(row[0], expected_key=key)

    def __iter__(self) -> Iterator[EdgeKey]:
        yield from self._iter_keys()

    def __len__(self) -> int:
        self._assert_unchanged()
        try:
            with closing(self._open_read_only()) as connection:
                row = connection.execute("SELECT COUNT(*) FROM edges").fetchone()
                self._assert_unchanged()
        except _CredalReferenceIndexUnavailableError:
            raise
        except (OSError, sqlite3.Error) as exc:
            raise _CredalReferenceIndexUnavailableError(
                "credal_reference_edge_index_unavailable"
            ) from exc
        if row is None or row[0] != self._row_count:
            raise _CredalReferenceIndexUnavailableError(
                "credal_reference_edge_index_denominator_changed"
            )
        return self._row_count

    def __contains__(self, key: object) -> bool:
        if not isinstance(key, tuple) or tuple.__len__(key) != 2:
            return False
        try:
            self._validate_key(key)
        except (TypeError, ValueError):
            return False
        self._assert_unchanged()
        try:
            with closing(self._open_read_only()) as connection:
                row = connection.execute(
                    "SELECT 1 FROM edges WHERE modality = ? AND edge_id = ?",
                    key,
                ).fetchone()
                self._assert_unchanged()
        except _CredalReferenceIndexUnavailableError:
            raise
        except (OSError, sqlite3.Error) as exc:
            raise _CredalReferenceIndexUnavailableError(
                "credal_reference_edge_index_unavailable"
            ) from exc
        return row is not None

    def items(self) -> ItemsView[EdgeKey, CredalReferenceEdge]:
        return _DiskCredalReferenceEdgeItems(self)

    def values(self) -> ValuesView[CredalReferenceEdge]:
        return _DiskCredalReferenceEdgeValues(self)

    def close(self) -> None:
        """Remove this object's temporary index and make all future reads fail."""

        if self._closed:
            return
        self._closed = True
        self._temporary_directory.cleanup()

    def _iter_items(self) -> Iterator[tuple[EdgeKey, CredalReferenceEdge]]:
        self._assert_unchanged()
        try:
            with closing(self._open_read_only()) as connection:
                cursor = connection.execute(
                    "SELECT modality, edge_id, payload FROM edges ORDER BY sequence"
                )
                count = 0
                for modality, edge_id, payload in cursor:
                    self._assert_unchanged()
                    key = (modality, edge_id)
                    edge = _decode_credal_reference_edge(payload, expected_key=key)
                    count += 1
                    yield key, edge
                self._assert_unchanged()
        except _CredalReferenceIndexUnavailableError:
            raise
        except (OSError, sqlite3.Error) as exc:
            raise _CredalReferenceIndexUnavailableError(
                "credal_reference_edge_index_unavailable"
            ) from exc
        if count != self._row_count:
            raise _CredalReferenceIndexUnavailableError(
                "credal_reference_edge_index_denominator_changed"
            )
        self._content_validated_signature = self._stat_signature

    def _iter_sorted_values(
        self,
        order_by: Literal["key", "edge_id", "content_hash"],
    ) -> Iterator[CredalReferenceEdge]:
        """Stream in a stable order after verifying the full sealed payload once."""

        if order_by not in {"key", "edge_id", "content_hash"}:
            raise ValueError("credal_reference_edge_order_invalid")
        self._assert_unchanged()
        if self._content_validated_signature != self._stat_signature:
            for _ in self._iter_items():
                pass
        self._assert_unchanged()
        query = {
            "key": "SELECT modality, edge_id, payload FROM edges "
            "ORDER BY modality COLLATE BINARY, edge_id COLLATE BINARY",
            "edge_id": "SELECT modality, edge_id, payload FROM edges "
            "ORDER BY edge_id COLLATE BINARY, sequence",
            "content_hash": "SELECT modality, edge_id, payload FROM edges "
            "ORDER BY content_hash COLLATE BINARY, sequence",
        }[order_by]
        try:
            with closing(self._open_read_only()) as connection:
                cursor = connection.execute(query)
                count = 0
                for modality, edge_id, payload in cursor:
                    self._assert_unchanged()
                    edge = _decode_credal_reference_edge(
                        payload,
                        expected_key=(modality, edge_id),
                    )
                    count += 1
                    yield edge
                self._assert_unchanged()
        except _CredalReferenceIndexUnavailableError:
            raise
        except (OSError, sqlite3.Error) as exc:
            raise _CredalReferenceIndexUnavailableError(
                "credal_reference_edge_index_unavailable"
            ) from exc
        if count != self._row_count:
            raise _CredalReferenceIndexUnavailableError(
                "credal_reference_edge_index_denominator_changed"
            )

    def _iter_keys(self) -> Iterator[EdgeKey]:
        self._assert_unchanged()
        try:
            with closing(self._open_read_only()) as connection:
                cursor = connection.execute("SELECT modality, edge_id FROM edges ORDER BY sequence")
                count = 0
                for modality, edge_id in cursor:
                    self._assert_unchanged()
                    count += 1
                    yield modality, edge_id
                self._assert_unchanged()
        except _CredalReferenceIndexUnavailableError:
            raise
        except (OSError, sqlite3.Error) as exc:
            raise _CredalReferenceIndexUnavailableError(
                "credal_reference_edge_index_unavailable"
            ) from exc
        if count != self._row_count:
            raise _CredalReferenceIndexUnavailableError(
                "credal_reference_edge_index_denominator_changed"
            )

    def _iter_values(self) -> Iterator[CredalReferenceEdge]:
        for _, edge in self._iter_items():
            yield edge

    def _open_read_only(self) -> sqlite3.Connection:
        self._assert_unchanged()
        connection: sqlite3.Connection | None = None
        try:
            connection = sqlite3.connect(
                f"{self._path.as_uri()}?mode=ro&immutable=1",
                uri=True,
            )
            connection.execute("PRAGMA query_only = ON")
            return connection
        except (OSError, sqlite3.Error) as exc:
            if connection is not None:
                connection.close()
            raise _CredalReferenceIndexUnavailableError(
                "credal_reference_edge_index_unavailable"
            ) from exc

    def _assert_unchanged(self) -> None:
        if self._closed:
            raise _CredalReferenceIndexUnavailableError("credal_reference_edge_index_unavailable")
        try:
            signature = self._current_stat_signature()
        except OSError as exc:
            raise _CredalReferenceIndexUnavailableError(
                "credal_reference_edge_index_unavailable"
            ) from exc
        if signature != self._stat_signature:
            raise _CredalReferenceIndexUnavailableError(
                "credal_reference_edge_index_changed_after_seal"
            )

    def _current_stat_signature(self) -> tuple[int, int, int, int, int, int]:
        metadata = self._path.lstat()
        if not stat.S_ISREG(metadata.st_mode):
            raise OSError("credal_reference_index_not_regular_file")
        return (
            metadata.st_dev,
            metadata.st_ino,
            metadata.st_size,
            metadata.st_mtime_ns,
            metadata.st_ctime_ns,
            stat.S_IMODE(metadata.st_mode),
        )

    @staticmethod
    def _validate_key(key: object) -> None:
        if (
            not isinstance(key, tuple)
            or tuple.__len__(key) != 2
            or not isinstance(tuple.__getitem__(key, 0), str)
            or not isinstance(tuple.__getitem__(key, 1), str)
        ):
            raise TypeError("credal_reference_edge_key_invalid")


def _decode_credal_reference_edge(
    payload_text: str,
    *,
    expected_key: EdgeKey,
) -> CredalReferenceEdge:
    """Decode and content-check one edge read from the sealed temporary index."""

    try:
        payload = json.loads(payload_text)
        completions = tuple(
            AdmissibleCompletion(
                completion_kind=item["completion_kind"],
                value=item["value"],
                reason=item["reason"],
            )
            for item in payload["admissible_completions"]
        )
        edge = CredalReferenceEdge(
            modality=payload["modality"],
            edge_id=payload["edge_id"],
            status=payload["status"],
            admissible_completions=completions,
            provenance=payload["provenance"],
            unit=payload["unit"],
            scale=payload["scale"],
            content_hash=payload["content_hash"],
        )
        if edge.key != expected_key:
            raise ValueError("credal_reference_edge_index_key_mismatch")
        if gy_content_hash(edge._hash_payload(semantic_content=True)) != edge.content_hash:
            raise ValueError("credal_reference_edge_index_content_hash_mismatch")
        return edge
    except (KeyError, TypeError, ValueError) as exc:
        raise _CredalReferenceIndexUnavailableError(
            "credal_reference_edge_index_payload_invalid"
        ) from exc


class _CredalReferenceEdgeIndexBuilder:
    """Build a complete ordered edge index, spilling its prefix when configured."""

    def __init__(self, storage_policy: CredalReferenceIndexStoragePolicy) -> None:
        if type(storage_policy) is not CredalReferenceIndexStoragePolicy:
            raise TypeError("credal_reference_index_storage_policy_invalid")
        self._storage_policy = storage_policy
        self._temporary_directory: tempfile.TemporaryDirectory[str] | None = None
        self._connection: sqlite3.Connection | None = None
        self._path: Path | None = None
        self._next_sequence = 0
        self._row_count = 0
        self._retained_payload_bytes = 0
        self._memory_edges: dict[EdgeKey, CredalReferenceEdge] | None = {}
        self._sealed = False
        try:
            if self._storage_policy.in_memory_payload_bytes == 0:
                self._spill_to_disk()
        except (OSError, sqlite3.Error):
            self.close()
            raise

    def _spill_to_disk(self) -> None:
        """Move the bounded in-memory prefix to this build's private SQLite index."""

        if self._connection is not None:
            return
        temporary_directory = tempfile.TemporaryDirectory(prefix="polisyos-kref-index-")
        path = Path(temporary_directory.name) / "edges.sqlite3"
        connection: sqlite3.Connection | None = None
        try:
            connection = sqlite3.connect(path)
            connection.execute("PRAGMA journal_mode = OFF")
            connection.execute("PRAGMA synchronous = OFF")
            connection.execute(
                """CREATE TABLE edges (
                    sequence INTEGER PRIMARY KEY,
                    modality TEXT NOT NULL,
                    edge_id TEXT NOT NULL,
                    component TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    UNIQUE(modality, edge_id)
                )"""
            )
            connection.execute(
                "CREATE INDEX edge_component_hash_idx ON edges(component, content_hash)"
            )
            connection.execute(
                "CREATE INDEX edge_content_hash_idx ON edges(content_hash, sequence)"
            )
            connection.execute("CREATE INDEX edge_edge_id_sequence_idx ON edges(edge_id, sequence)")
            self._temporary_directory = temporary_directory
            self._path = path
            self._connection = connection
            memory_edges = self._memory_edges
            if memory_edges is not None:
                for sequence, edge in enumerate(memory_edges.values()):
                    payload_text = self._serialize_edge(edge)
                    connection.execute(
                        """INSERT INTO edges(
                            sequence, modality, edge_id, component, content_hash, payload
                        ) VALUES (?, ?, ?, ?, ?, ?)""",
                        (
                            sequence,
                            edge.modality,
                            edge.edge_id,
                            _component_for_modality(edge.modality),
                            edge.content_hash,
                            payload_text,
                        ),
                    )
                self._next_sequence = self._row_count
                connection.commit()
                memory_edges.clear()
                self._memory_edges = None
                self._retained_payload_bytes = 0
        except BaseException:
            if connection is not None:
                connection.close()
            temporary_directory.cleanup()
            self._temporary_directory = None
            self._connection = None
            self._path = None
            raise

    @staticmethod
    def _serialize_edge(edge: CredalReferenceEdge) -> str:
        return json.dumps(
            edge.to_payload(),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )

    def get(
        self,
        key: EdgeKey,
        default: CredalReferenceEdge | None = None,
    ) -> CredalReferenceEdge | None:
        """Return one already-produced edge without materializing the index."""

        self._validate_key(key)
        memory_edges = self._memory_edges
        if memory_edges is not None:
            return memory_edges.get(key, default)
        connection = self._require_open_connection()
        row = connection.execute(
            "SELECT payload FROM edges WHERE modality = ? AND edge_id = ?",
            key,
        ).fetchone()
        return default if row is None else _decode_credal_reference_edge(row[0], expected_key=key)

    def add(
        self,
        edge: CredalReferenceEdge,
        *,
        reject_data_forge_collision: bool = False,
    ) -> None:
        """Append or replace one edge, preserving dict insertion and overwrite order."""

        if not isinstance(edge, CredalReferenceEdge):
            raise TypeError("credal_reference_edge_value_invalid")
        memory_edges = self._memory_edges
        previous = self.get(edge.key) if reject_data_forge_collision else None
        if (
            reject_data_forge_collision
            and edge.modality == "L2_DATA_FORGE_VARIABLE_ALIGNMENT"
            and previous is not None
            and previous.modality == edge.modality
        ):
            raise ValueError("credal_reference_data_forge_alignment_edge_identity_collision")
        payload_text = self._serialize_edge(edge)
        payload_bytes = len(payload_text.encode("utf-8"))
        if memory_edges is not None:
            previous = memory_edges.get(edge.key)
            previous_bytes = (
                0 if previous is None else len(self._serialize_edge(previous).encode("utf-8"))
            )
            retained_bytes = self._retained_payload_bytes - previous_bytes + payload_bytes
            if retained_bytes <= self._storage_policy.in_memory_payload_bytes:
                if previous is None:
                    self._row_count += 1
                memory_edges[edge.key] = edge
                self._retained_payload_bytes = retained_bytes
                return
            self._spill_to_disk()

        connection = self._require_open_connection()
        sequence_row = connection.execute(
            "SELECT sequence FROM edges WHERE modality = ? AND edge_id = ?",
            edge.key,
        ).fetchone()
        if sequence_row is None:
            sequence = self._next_sequence
            self._next_sequence += 1
            self._row_count += 1
            connection.execute(
                """INSERT INTO edges(
                    sequence, modality, edge_id, component, content_hash, payload
                ) VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    sequence,
                    edge.modality,
                    edge.edge_id,
                    _component_for_modality(edge.modality),
                    edge.content_hash,
                    payload_text,
                ),
            )
            return
        connection.execute(
            """UPDATE edges
               SET component = ?, content_hash = ?, payload = ?
               WHERE sequence = ?""",
            (
                _component_for_modality(edge.modality),
                edge.content_hash,
                payload_text,
                sequence_row[0],
            ),
        )

    def component_versions(
        self,
        *,
        world_model_record: WorldModelRecord | None = None,
        world_model_record_hash: str | None = None,
        l2_source_profile_hash: str | None = None,
        data_forge_catalog_profile_hash: str | None = None,
    ) -> dict[str, str]:
        """Hash per-component edge sets in SQL order without an O(edge count) list."""

        memory_edges = self._memory_edges
        if memory_edges is not None:
            return _component_versions(
                memory_edges,
                world_model_record=world_model_record,
                world_model_record_hash=world_model_record_hash,
                l2_source_profile_hash=l2_source_profile_hash,
                data_forge_catalog_profile_hash=data_forge_catalog_profile_hash,
            )
        connection = self._require_open_connection()
        component_versions: dict[str, str] = {}
        current_component: str | None = None
        digest: Any = None
        cursor = connection.execute(
            """SELECT component, content_hash FROM edges
               ORDER BY component COLLATE BINARY, content_hash COLLATE BINARY"""
        )
        for component, content_hash in cursor:
            if component != current_component:
                if current_component is not None:
                    component_versions[current_component] = "sha256:" + digest.hexdigest()
                current_component = component
                digest = hashlib.sha256()
            digest.update(content_hash.encode("utf-8"))
            digest.update(b"\n")
        if current_component is not None:
            component_versions[current_component] = "sha256:" + digest.hexdigest()
        if world_model_record is not None:
            component_versions["WMR"] = world_model_record.content_hash
        elif world_model_record_hash is not None:
            component_versions["WMR"] = world_model_record_hash
        if l2_source_profile_hash is not None:
            component_versions["L2_SOURCE_PROFILE"] = l2_source_profile_hash
        if data_forge_catalog_profile_hash is not None:
            component_versions["DATA_FORGE_CATALOG_SOURCE_PROFILE"] = (
                data_forge_catalog_profile_hash
            )
        return component_versions

    def reference_hash(
        self,
        *,
        component_versions: Mapping[str, str],
        as_of: str,
        schema_version: str,
    ) -> str:
        """Reproduce the v3 canonical hash while streaming sorted edge hashes."""

        memory_edges = self._memory_edges
        if memory_edges is not None:
            return _reference_hash(
                component_versions=component_versions,
                edge_index=memory_edges,
                as_of=as_of,
                schema_version=schema_version,
            )
        connection = self._require_open_connection()
        encoder = json.JSONEncoder(sort_keys=True, separators=(",", ":"), default=str)
        digest = hashlib.sha256()
        digest.update(b'{"as_of":')
        digest.update(encoder.encode(as_of).encode("utf-8"))
        digest.update(b',"component_versions":')
        digest.update(encoder.encode(dict(sorted(component_versions.items()))).encode("utf-8"))
        digest.update(b',"edge_content_hashes":[')
        first = True
        for (content_hash,) in connection.execute(
            "SELECT content_hash FROM edges ORDER BY content_hash COLLATE BINARY"
        ):
            if not first:
                digest.update(b",")
            digest.update(encoder.encode(content_hash).encode("utf-8"))
            first = False
        digest.update(b'],"schema_version":')
        digest.update(encoder.encode(schema_version).encode("utf-8"))
        digest.update(b"}")
        return "sha256:" + digest.hexdigest()

    def seal(self) -> _ImmutableCredalReferenceEdgeMapping:
        """Finish the complete index and return its read-only retained mapping."""

        memory_edges = self._memory_edges
        if memory_edges is not None:
            self._memory_edges = None
            self._sealed = True
            return _MemoryCredalReferenceEdgeMapping(memory_edges)
        connection = self._require_open_connection()
        connection.commit()
        self._close_connection()
        if self._path is None or self._temporary_directory is None:
            raise _CredalReferenceIndexUnavailableError("credal_reference_edge_index_unavailable")
        try:
            self._path.chmod(0o400)
            disk_mapping = _DiskCredalReferenceEdgeMapping(
                path=self._path,
                temporary_directory=self._temporary_directory,
                row_count=self._row_count,
            )
        except (OSError, sqlite3.Error) as exc:
            raise _CredalReferenceIndexUnavailableError(
                "credal_reference_edge_index_unavailable"
            ) from exc
        self._temporary_directory = None
        self._sealed = True
        return disk_mapping

    def close(self) -> None:
        """Close an incomplete build and remove its private temporary directory."""

        self._close_connection()
        memory_edges = self._memory_edges
        self._memory_edges = None
        if memory_edges is not None:
            memory_edges.clear()
        if self._temporary_directory is not None:
            self._temporary_directory.cleanup()
            self._temporary_directory = None

    def _close_connection(self) -> None:
        connection = self._connection
        self._connection = None
        if connection is not None:
            connection.close()

    def _require_open_connection(self) -> sqlite3.Connection:
        if self._sealed or self._connection is None:
            raise RuntimeError("credal_reference_edge_index_builder_closed")
        return self._connection

    @staticmethod
    def _validate_key(key: object) -> None:
        _DiskCredalReferenceEdgeMapping._validate_key(key)


_CredalReferenceEdgeLookup = (
    Mapping[EdgeKey, CredalReferenceEdge] | _CredalReferenceEdgeIndexBuilder
)


@dataclass(frozen=True)
class CredalReference:
    """Content-addressed K_ref view used by CGF relation lifting."""

    schema_version: str
    reference_epoch: str
    reference_hash: str
    as_of: str
    component_versions: Mapping[str, str]
    essential_edges: Mapping[EdgeKey, CredalReferenceEdge]
    data_forge_catalog_source_profile: CredalReferenceCatalogSourceProfile | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "schema_version", _freeze_reference_text(self.schema_version))
        object.__setattr__(self, "reference_epoch", _freeze_reference_text(self.reference_epoch))
        object.__setattr__(self, "reference_hash", _freeze_reference_text(self.reference_hash))
        object.__setattr__(self, "as_of", _freeze_reference_text(self.as_of))
        if not isinstance(self.component_versions, Mapping):
            raise TypeError("credal_reference_component_versions_must_be_mapping")
        if not isinstance(self.essential_edges, Mapping):
            raise TypeError("credal_reference_edges_must_be_mapping")
        internally_sealed_edges = type(self.essential_edges) in {
            _MemoryCredalReferenceEdgeMapping,
            _DiskCredalReferenceEdgeMapping,
        }
        if internally_sealed_edges:
            captured_edges = self.essential_edges
        else:
            copied_edges: dict[EdgeKey, CredalReferenceEdge] = {}
            for source_key, edge in self.essential_edges.items():
                if not isinstance(source_key, tuple) or tuple.__len__(source_key) != 2:
                    raise ValueError("credal_reference_edge_source_key_invalid")
                source_modality = tuple.__getitem__(source_key, 0)
                source_edge_id = tuple.__getitem__(source_key, 1)
                if not isinstance(source_modality, str) or not isinstance(source_edge_id, str):
                    raise ValueError("credal_reference_edge_source_key_invalid")
                captured_key = (
                    _freeze_reference_text(source_modality),
                    _freeze_reference_text(source_edge_id),
                )
                if any(not part.strip() for part in captured_key):
                    raise ValueError("credal_reference_edge_source_key_invalid")
                if not isinstance(edge, CredalReferenceEdge):
                    raise TypeError("credal_reference_edge_value_invalid")
                if captured_key != edge.key:
                    raise ValueError("credal_reference_edge_source_key_mismatch")
                copied_edges[captured_key] = edge
            captured_edges = MappingProxyType(copied_edges)
        object.__setattr__(
            self,
            "component_versions",
            _freeze_reference_payload(self.component_versions),
        )
        object.__setattr__(self, "essential_edges", captured_edges)
        profile = self.data_forge_catalog_source_profile
        if profile is not None and type(profile) is not CredalReferenceCatalogSourceProfile:
            raise TypeError("credal_reference_catalog_source_profile_type_invalid")
        has_catalog_profile = (
            profile is not None
            or "DATA_FORGE_CATALOG_SOURCE_PROFILE" in self.component_versions
            or (
                not internally_sealed_edges
                and any(
                    "selected_catalog_source_profile_hash" in edge.provenance
                    for edge in captured_edges.values()
                )
            )
        )
        schema_admission_error = _credal_reference_schema_admission_error(self.schema_version)
        if schema_admission_error is not None:
            raise ValueError(schema_admission_error)
        if self.schema_version == CREDAL_REFERENCE_SCHEMA_VERSION and not has_catalog_profile:
            raise ValueError("credal_reference_catalog_source_profile_missing")
        if (
            self.schema_version
            in {
                "policyos.runtime.grounding_credal_reference.v1",
                CREDAL_REFERENCE_LEGACY_SCHEMA_VERSION,
            }
            and has_catalog_profile
        ):
            raise ValueError("historical_credal_reference_catalog_profile_not_allowed")
        if has_catalog_profile:
            credal_reference_data_forge_catalog_source_profile(self)

    def iter_edges_sorted(
        self,
        *,
        order_by: Literal["key", "edge_id", "content_hash"] = "key",
    ) -> Iterator[CredalReferenceEdge]:
        """Iterate all edges in a canonical order without a spill-sized list.

        ``key`` uses Python tuple ordering by ``(modality, edge_id)``.
        ``edge_id`` and ``content_hash`` preserve reference insertion order for
        ties, matching Python's stable ``sorted`` behavior over ``values()``.
        A disk-backed mapping verifies its complete payload before the first
        sorted edge is yielded, then verifies every read against the sealed
        file signature and the edge content hash.
        """

        if order_by not in {"key", "edge_id", "content_hash"}:
            raise ValueError("credal_reference_edge_order_invalid")
        if type(self.essential_edges) is _DiskCredalReferenceEdgeMapping:
            return self.essential_edges._iter_sorted_values(order_by)
        sort_key = {
            "key": lambda edge: edge.key,
            "edge_id": lambda edge: edge.edge_id,
            "content_hash": lambda edge: edge.content_hash,
        }[order_by]
        return iter(sorted(self.essential_edges.values(), key=sort_key))

    def reference_lift(
        self,
        edge_scope: Iterable[EdgeKey | str],
    ) -> dict[str, dict[str, Any]]:
        """Return a scoped symbolic lift for the requested edge keys.

        Missing edges fail closed as ``out_of_scope``. The method never
        enumerates reference completions outside the requested scope.
        """

        lifted: dict[str, dict[str, Any]] = {}
        for key in edge_scope:
            normalized = _normalize_edge_key(key)
            edge = self.essential_edges.get(normalized)
            if edge is None:
                edge = out_of_scope_edge(
                    normalized,
                    reason="edge_not_in_credal_reference",
                )
            is_unverified_legal_mapping = edge.modality == "L6_LEX_INTERVENTION_MAP"
            completion_payloads: list[dict[str, Any]] = []
            for completion in edge.admissible_completions:
                payload = completion.to_payload()
                if is_unverified_legal_mapping and completion.completion_kind in {
                    "fixed",
                    "alternative",
                    "partial",
                }:
                    payload["completion_kind"] = "may_exist"
                    payload["reason"] = LEGAL_SOURCE_RELATION_REFUSAL.code
                completion_payloads.append(payload)
            projection: dict[str, Any] = {
                "status": "incomplete" if is_unverified_legal_mapping else edge.status,
                "admissible_completions": completion_payloads,
                "content_hash": edge.content_hash,
                "is_set_valued": edge.is_set_valued,
            }
            if is_unverified_legal_mapping:
                projection["source_relation_refusal"] = LEGAL_SOURCE_RELATION_REFUSAL.to_payload()
            lifted[_edge_key_text(edge.key)] = projection
        return lifted

    def all_essential_confirmed(self, edge_scope: Iterable[EdgeKey | str]) -> bool:
        """Return the CGF bind predicate over a scoped essential edge set."""

        return all(
            projection.get("status") == "confirmed"
            for projection in self.reference_lift(edge_scope).values()
        )

    def denominator_counts(self) -> dict[str, dict[str, int]]:
        """Return total and status counts by modality."""

        counters: dict[str, Counter[str]] = defaultdict(Counter)
        for edge in self.essential_edges.values():
            counters[edge.modality]["total"] += 1
            counters[edge.modality][edge.status] += 1
        return {
            modality: dict(sorted(counter.items()))
            for modality, counter in sorted(counters.items())
        }

    def edge_content_hashes(
        self,
        edge_scope: Iterable[EdgeKey | str],
    ) -> dict[str, str]:
        """Return content hashes for a certificate edge scope."""

        hashes: dict[str, str] = {}
        for key in edge_scope:
            normalized = _normalize_edge_key(key)
            edge = self.essential_edges.get(normalized)
            if edge is None:
                hashes[_edge_key_text(normalized)] = out_of_scope_edge(normalized).content_hash
            else:
                hashes[_edge_key_text(normalized)] = edge.content_hash
        return hashes


@dataclass(frozen=True)
class GroundingCertificateReference:
    """Minimal certificate reference envelope consumed by epoch staling."""

    certificate_id: str
    reference_epoch: str
    reference_hash: str
    edge_scope_hashes: Mapping[str, str]


@dataclass(frozen=True)
class CertificateStalenessDecision:
    """Result of comparing a certificate against a current credal reference."""

    status: Literal["current", "stale", "revalidation_required"]
    reasons: tuple[str, ...]
    stale_edge_keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class GroundingBackendAvailability:
    """Content-addressed availability record for CGF grounding backends."""

    schema_version: str
    solver: Mapping[str, Any]
    milp_fallback: Mapping[str, Any]
    sparse: Mapping[str, Any]
    ann: Mapping[str, Any]
    dense: Mapping[str, Any]
    numeric_scaling: str
    required_backend_status: Literal["available", "unavailable"]
    content_hash: str

    def to_payload(self) -> dict[str, Any]:
        """Return a stable JSON payload."""

        return {
            "ann": _json_ready(self.ann),
            "content_hash": self.content_hash,
            "dense": _json_ready(self.dense),
            "milp_fallback": _json_ready(self.milp_fallback),
            "numeric_scaling": self.numeric_scaling,
            "required_backend_status": self.required_backend_status,
            "schema_version": self.schema_version,
            "solver": _json_ready(self.solver),
            "sparse": _json_ready(self.sparse),
        }


def build_credal_reference(
    repo_root: Path,
    *,
    as_of: str = DEFAULT_REFERENCE_AS_OF,
    world_model_record: WorldModelRecord | None = None,
    storage_policy: CredalReferenceIndexStoragePolicy | None = None,
) -> CredalReference:
    """Build the full K_ref view from real L2, L3, L6, and WMR owners.

    The resolved storage policy selects only the retained Mapping representation.
    Its default comes from ``POLISYOS_RUNTIME_KREF_INDEX_MEMORY_BYTES``; it never
    caps the edge set or participates in the semantic K_ref hash.
    """

    root = repo_root.resolve()
    world_record = world_model_record or _production_world_model_record(root.as_posix())
    resolved_storage_policy = (
        resolve_credal_reference_index_storage_policy()
        if storage_policy is None
        else storage_policy
    )
    index_builder = _CredalReferenceEdgeIndexBuilder(resolved_storage_policy)
    try:
        with _read_data_forge_catalog_source(root) as catalog_source:
            if catalog_source is None:
                raise ValueError("credal_reference_data_forge_catalog_source_missing")
            data_forge_catalog_source_profile = catalog_source.profile
            with _prepared_l2_source(root, world_record) as selected_l2:
                if selected_l2 is not None:
                    selected_l2_edges = _iter_selected_l2_edges(
                        root,
                        selected_l2,
                        catalog_source=catalog_source,
                        existing_edge_index=index_builder,
                    )
                    selected_l2_count = 0
                    for edge in selected_l2_edges:
                        _insert_l2_edge(index_builder, edge)
                        selected_l2_count += 1
                    if not selected_l2_count:
                        raise ValueError("credal_reference_selected_l2_source_empty")
                    l2_source_profile_hash = selected_l2.profile.content_hash
                else:
                    # Keep the complete selected catalog denominator even without SKG rows.
                    # Every canonical endpoint is then explicitly incomplete relative to absent L2.
                    for edge in _iter_data_forge_variable_alignment_edges(
                        root,
                        variable_names=set(),
                        catalog_source=catalog_source,
                        existing_edge_index=index_builder,
                    ):
                        _insert_l2_edge(index_builder, edge)
                    l2_source_profile_hash = None
        for edge in _iter_l3_edges(root, as_of=as_of):
            index_builder.add(edge)
        for edge in _iter_l6_edges(root, world_model_record=world_record):
            index_builder.add(edge)
        for edge in _iter_wmr_edges(world_record):
            index_builder.add(edge)

        data_forge_catalog_profile_hash = (
            data_forge_catalog_source_profile.content_hash
            if data_forge_catalog_source_profile is not None
            else None
        )
        component_versions = index_builder.component_versions(
            world_model_record=world_record,
            l2_source_profile_hash=l2_source_profile_hash,
            data_forge_catalog_profile_hash=data_forge_catalog_profile_hash,
        )
        reference_hash = index_builder.reference_hash(
            component_versions=component_versions,
            as_of=as_of,
            schema_version=CREDAL_REFERENCE_SCHEMA_VERSION,
        )
        edge_index = index_builder.seal()
        try:
            return CredalReference(
                schema_version=CREDAL_REFERENCE_SCHEMA_VERSION,
                reference_epoch=f"kref:{reference_hash.removeprefix('sha256:')[:16]}",
                reference_hash=reference_hash,
                as_of=as_of,
                component_versions=component_versions,
                essential_edges=edge_index,
                data_forge_catalog_source_profile=data_forge_catalog_source_profile,
            )
        except BaseException:
            if type(edge_index) is _DiskCredalReferenceEdgeMapping:
                edge_index.close()
            raise
    finally:
        index_builder.close()


def _insert_l2_edge(
    edge_index: _CredalReferenceEdgeIndexBuilder,
    edge: CredalReferenceEdge,
) -> None:
    """Insert one L2 edge while preserving catalog EdgeKey collision refusal."""
    edge_index.add(edge, reject_data_forge_collision=True)


def reference_lift(
    reference: CredalReference,
    edge_scope: Iterable[EdgeKey | str],
) -> dict[str, dict[str, Any]]:
    """Return the scoped symbolic reference lift used by CGF relation lifting."""

    return reference.reference_lift(edge_scope)


def all_essential_confirmed(
    reference: CredalReference,
    edge_scope: Iterable[EdgeKey | str],
) -> bool:
    """Return whether every scoped essential edge is confirmed."""

    return reference.all_essential_confirmed(edge_scope)


def bind_grounding_certificate_reference(
    reference: CredalReference,
    *,
    certificate_id: str,
    edge_scope: Iterable[EdgeKey | str],
) -> GroundingCertificateReference:
    """Create the epoch/hash binding a GroundingCertificate would carry."""

    return GroundingCertificateReference(
        certificate_id=certificate_id,
        reference_epoch=reference.reference_epoch,
        reference_hash=reference.reference_hash,
        edge_scope_hashes=reference.edge_content_hashes(edge_scope),
    )


def reference_certificate_staleness(
    certificate: GroundingCertificateReference,
    current_reference: CredalReference,
) -> CertificateStalenessDecision:
    """Fail closed when a certificate was computed under an older K_ref epoch."""

    reasons: list[str] = []
    stale_edges: list[str] = []
    if certificate.reference_epoch != current_reference.reference_epoch:
        reasons.append("reference_epoch_changed")
    if certificate.reference_hash != current_reference.reference_hash:
        reasons.append("reference_hash_changed")
    for key_text, old_hash in sorted(certificate.edge_scope_hashes.items()):
        edge = current_reference.essential_edges.get(_normalize_edge_key(key_text))
        new_hash = (
            edge.content_hash
            if edge
            else out_of_scope_edge(_normalize_edge_key(key_text)).content_hash
        )
        if new_hash != old_hash:
            stale_edges.append(key_text)
    if stale_edges:
        reasons.append("scoped_edge_hash_changed")
    return CertificateStalenessDecision(
        status="current" if not reasons else "stale",
        reasons=tuple(reasons),
        stale_edge_keys=tuple(stale_edges),
    )


def replace_reference_edge(
    reference: CredalReference,
    edge: CredalReferenceEdge,
) -> CredalReference:
    """Return a new K_ref epoch with one repaired/revised edge."""

    builder = _CredalReferenceEdgeIndexBuilder(resolve_credal_reference_index_storage_policy())
    try:
        for existing_edge in reference.essential_edges.values():
            builder.add(existing_edge)
        builder.add(edge.with_content_hash())
        component_versions = builder.component_versions(
            world_model_record_hash=reference.component_versions["WMR"],
            l2_source_profile_hash=reference.component_versions.get("L2_SOURCE_PROFILE"),
            data_forge_catalog_profile_hash=reference.component_versions.get(
                "DATA_FORGE_CATALOG_SOURCE_PROFILE"
            ),
        )
        reference_hash = builder.reference_hash(
            component_versions=component_versions,
            as_of=reference.as_of,
            schema_version=reference.schema_version,
        )
        updated = builder.seal()
        try:
            return CredalReference(
                schema_version=reference.schema_version,
                reference_epoch=f"kref:{reference_hash.removeprefix('sha256:')[:16]}",
                reference_hash=reference_hash,
                as_of=reference.as_of,
                component_versions=component_versions,
                essential_edges=updated,
                data_forge_catalog_source_profile=reference.data_forge_catalog_source_profile,
            )
        except BaseException:
            if type(updated) is _DiskCredalReferenceEdgeMapping:
                updated.close()
            raise
    finally:
        builder.close()


def derive_variable_alignment_edge(
    row: Mapping[str, Any],
    *,
    provenance_version: str = "in_memory_free_grow_probe",
) -> CredalReferenceEdge:
    """Derive status for one L2 variable-alignment row from row signals."""

    synonym = str(row.get("synonym") or "").strip()
    canonical = str(row.get("canonical_name") or "").strip()
    confidence = _float(row.get("confidence"), default=0.0)
    approved = bool(row.get("approved"))
    edge_id = f"{synonym}->{canonical}"
    provenance = {
        "owner": "L2",
        "source": "ac_skg_variable_synonyms",
        "version": provenance_version,
        "signals": {
            "approved": approved,
            "confidence": confidence,
            "method": str(row.get("method") or ""),
        },
    }
    if not synonym or not canonical:
        return _edge(
            "L2_VARIABLE_ALIGNMENT",
            edge_id,
            "incomplete",
            _incomplete_completions("alignment_endpoint_missing"),
            provenance,
        )
    if approved and confidence >= 0.8:
        return _confirmed_edge(
            "L2_VARIABLE_ALIGNMENT",
            edge_id,
            {"synonym": synonym, "canonical_name": canonical},
            provenance,
        )
    if confidence >= 0.55:
        return _edge(
            "L2_VARIABLE_ALIGNMENT",
            edge_id,
            "contested",
            (
                AdmissibleCompletion(
                    "alternative",
                    {"synonym": synonym, "canonical_name": canonical},
                    "alignment_candidate_supported",
                ),
                AdmissibleCompletion(
                    "may_not_exist",
                    {"synonym": synonym, "canonical_name": canonical},
                    "alignment_not_owner_approved",
                ),
            ),
            provenance,
        )
    return _edge(
        "L2_VARIABLE_ALIGNMENT",
        edge_id,
        "incomplete",
        _incomplete_completions("alignment_low_confidence_or_unapproved"),
        provenance,
    )


def derive_data_forge_variable_alignment_edge(
    row: Mapping[str, Any],
    *,
    variable_names: set[str],
    provenance_version: str,
) -> CredalReferenceEdge:
    """Derive status for one Data Forge raw-to-canonical variable alignment."""

    return _derive_data_forge_variable_alignment_edge(
        row,
        variable_names=variable_names,
        provenance_version=provenance_version,
        selected_catalog_source_profile_hash=None,
        compute_content_hash=True,
    )


def _derive_data_forge_variable_alignment_edge(
    row: Mapping[str, Any],
    *,
    variable_names: set[str],
    provenance_version: str,
    selected_catalog_source_profile_hash: str | None,
    compute_content_hash: bool,
) -> CredalReferenceEdge:
    """Build one Data Forge edge after final source provenance is known."""

    dataset_id = str(row.get("dataset_id") or "").strip()
    raw_variable = str(row.get("raw_variable") or "").strip()
    canonical = str(row.get("canonical_var") or "").strip()
    method = str(row.get("method") or "").strip()
    confidence = _float(row.get("confidence"), default=0.0)
    is_proxy = bool(row.get("is_proxy"))
    proxy_penalty = _float(row.get("proxy_penalty"), default=0.0)
    edge_id = f"{dataset_id}:{raw_variable}->{canonical}"
    value = {
        "canonical_var": canonical,
        "dataset_id": dataset_id,
        "is_proxy": is_proxy,
        "raw_variable": raw_variable,
    }
    provenance = {
        "owner": "L2/DataForge",
        "source": "ds_variable_alignments",
        "version": provenance_version,
        "signals": {
            "confidence": confidence,
            "evidence": str(row.get("evidence") or ""),
            "is_proxy": is_proxy,
            "method": method,
            "proxy_penalty": proxy_penalty,
        },
    }
    if selected_catalog_source_profile_hash is not None:
        provenance["selected_catalog_source_profile_hash"] = selected_catalog_source_profile_hash
    if not dataset_id or not raw_variable or not canonical:
        return _edge(
            "L2_DATA_FORGE_VARIABLE_ALIGNMENT",
            edge_id,
            "incomplete",
            _incomplete_completions("data_forge_alignment_endpoint_missing"),
            provenance,
            compute_content_hash=compute_content_hash,
        )
    if canonical not in variable_names:
        return _edge(
            "L2_DATA_FORGE_VARIABLE_ALIGNMENT",
            edge_id,
            "incomplete",
            _incomplete_completions("data_forge_alignment_canonical_not_in_l2"),
            provenance,
            compute_content_hash=compute_content_hash,
        )
    if confidence >= 0.8 and not is_proxy and proxy_penalty <= 0.0:
        return _confirmed_edge(
            "L2_DATA_FORGE_VARIABLE_ALIGNMENT",
            edge_id,
            value,
            provenance,
            compute_content_hash=compute_content_hash,
        )
    if confidence >= 0.55:
        return _edge(
            "L2_DATA_FORGE_VARIABLE_ALIGNMENT",
            edge_id,
            "contested",
            (
                AdmissibleCompletion(
                    "alternative",
                    value,
                    "data_forge_alignment_candidate_supported",
                ),
                AdmissibleCompletion(
                    "may_not_exist",
                    value,
                    "data_forge_alignment_proxy_or_not_decisive",
                ),
            ),
            provenance,
            compute_content_hash=compute_content_hash,
        )
    return _edge(
        "L2_DATA_FORGE_VARIABLE_ALIGNMENT",
        edge_id,
        "incomplete",
        _incomplete_completions("data_forge_alignment_low_confidence"),
        provenance,
        compute_content_hash=compute_content_hash,
    )


def out_of_scope_edge(
    key: EdgeKey,
    *,
    reason: str = "edge_not_in_scope",
) -> CredalReferenceEdge:
    """Build a fail-closed synthetic edge for non-existent reference queries."""

    return _edge(
        key[0],
        key[1],
        "out_of_scope",
        (AdmissibleCompletion("excluded", {"edge_key": _edge_key_text(key)}, reason),),
        {"owner": "credal_reference_view", "source": "query_scope"},
    )


def build_grounding_backend_availability() -> GroundingBackendAvailability:
    """Build the content-addressed backend availability gate record."""

    solver = _ortools_cp_sat_status()
    milp = _scipy_milp_status()
    sparse = _duckdb_fts_status()
    ann = _hnswlib_status()
    dense = {
        "status": "deferred",
        "reason": "no local model; gateway /embeddings untested",
        "inclusion_criterion": (
            "enable when CG1 first-pass FTS+alignment recall leaves a measured semantic-analog tail"
        ),
    }
    required_backend_status: Literal["available", "unavailable"] = (
        "available" if solver.get("available") else "unavailable"
    )
    fields = {
        "ann": ann,
        "dense": dense,
        "milp_fallback": milp,
        "numeric_scaling": NUMERIC_SCALING,
        "required_backend_status": required_backend_status,
        "schema_version": GROUNDING_BACKEND_AVAILABILITY_SCHEMA_VERSION,
        "solver": solver,
        "sparse": sparse,
    }
    return GroundingBackendAvailability(
        schema_version=GROUNDING_BACKEND_AVAILABILITY_SCHEMA_VERSION,
        solver=solver,
        milp_fallback=milp,
        sparse=sparse,
        ann=ann,
        dense=dense,
        numeric_scaling=NUMERIC_SCALING,
        required_backend_status=required_backend_status,
        content_hash=gy_content_hash(fields),
    )


def essential_edge_scope_definition() -> dict[str, Any]:
    """Return the explicit CG0 essential-edge scope criterion and decisions."""

    payload = _json_ready(
        {
            "criterion": ESSENTIAL_EDGE_SCOPE_CRITERION,
            "included_edge_classes": list(_INCLUDED_EDGE_CLASSES),
            "excluded_edge_classes": list(_EXCLUDED_EDGE_CLASSES),
        }
    )
    if not isinstance(payload, dict):
        raise TypeError("credal_reference_essential_edge_scope_invalid")
    return payload


def edge_payload_sample(
    reference: CredalReference,
    *,
    statuses: Sequence[str] = ("contested", "deprecated", "incomplete"),
    limit_per_status: int = 1,
) -> dict[str, list[dict[str, Any]]]:
    """Return small evidence samples for contract artifacts."""

    samples: dict[str, list[dict[str, Any]]] = {status: [] for status in statuses}
    for edge in reference.iter_edges_sorted(order_by="key"):
        if edge.status not in samples:
            continue
        if len(samples[edge.status]) >= limit_per_status:
            continue
        samples[edge.status].append(edge.to_payload())
        if all(len(items) >= limit_per_status for items in samples.values()):
            break
    return samples


def _selected_boundary_skg_uri(root: Path, world: WorldModelRecord) -> str:
    """Resolve a portable limited-world prior against its live selected L2 entry.

    The table-count reference alone is never a selector. Keep the original world
    and its content hash on the read profile; the SKG owner emits the local URI.
    """
    import polisyos.runtime.quality.substrate_registry as registry
    from polisyos.runtime.quality.cycle_substrate import (
        _candidate_cycle_bind_current_skg_snapshot,
        _candidate_source_database_path,
    )
    from polisyos.runtime.quality.world_model_record import (
        WorldModelRecordError,
        _resolved_substrate_entry_ref_from_registry_entry,
    )

    prior = world.skg_causal_prior_ref
    serving = current_catalog_serving_source()
    if serving is not None and serving.repo_root != root:
        raise WorldModelRecordError("boundary_skg_registry_mismatch")
    owner_root = (
        root if serving is None or serving.source_owner_root is None else serving.source_owner_root
    )
    if (
        world.authority_status != "limited"
        or world.simulation_model_ref.fidelity_level != "boundary"
        or world.fabric_world_ref.world_query_policy != "selected_substrate_registry_entries"
        or world.producer_ref
        != "polisyos.runtime.quality.generation_cycle._build_boundary_world_model_record"
        or prior.skg_snapshot_ref
        != registry._repo_ref(
            owner_root / DEFAULT_L2_SCHOLAR_KG_PATH, marker="table_counts", repo_root=owner_root
        )
    ):
        raise WorldModelRecordError("skg_prior_ref_unresolved")
    # Check containment before the registry opens even a read-only connection.
    _candidate_source_database_path(owner_root, prior.skg_snapshot_ref)
    live = registry.build_substrate_registry_from_existing_catalogs(root)
    selected = world.substrate_registry_ref
    if (
        selected.content_hash != live.content_hash
        or selected.substrate_version_id != live.substrate_version_id
        or world.fabric_world_ref.snapshot_id != live.substrate_version_id
    ):
        raise WorldModelRecordError("boundary_skg_registry_mismatch")
    by_hash = {entry.entry_content_hash: entry for entry in live.entries}
    entries = []
    for row in selected.resolved_entries:
        entry = by_hash.get(row.entry_content_hash)
        if entry is None or row != _resolved_substrate_entry_ref_from_registry_entry(entry):
            raise WorldModelRecordError("boundary_skg_selected_source_mismatch")
        if (
            entry.layer is registry.SubstrateLayer.L2
            and entry.coverage.coverage_kind == "l2.duckdb.real_store.table_coverage"
        ):
            entries.append(entry)
    if len(entries) != 1:
        raise WorldModelRecordError("boundary_skg_source_not_established")
    entry = entries[0]
    if (
        entry.provenance_refs[:1] != (prior.skg_snapshot_ref,)
        or entry.data_version != prior.skg_version_id
        or entry.source_snapshot_id != prior.source_data_snapshot_id
    ):
        raise WorldModelRecordError("boundary_skg_selected_source_mismatch")
    bound = _candidate_cycle_bind_current_skg_snapshot(owner_root, world)
    return bound.skg_causal_prior_ref.skg_snapshot_ref


@contextmanager
def _prepared_l2_source(
    repo_root: Path,
    world_model_record: WorldModelRecord | None,
) -> Iterator[_PreparedL2Source | None]:
    """Bind one actual SKGQuery transaction to the WMR-selected URI and bytes."""
    from polisyos.data_forge.read_api import academic
    from polisyos.runtime.quality.world_model_record import _parse_skg_snapshot_ref

    prior_ref: SkgCausalPriorRef | None = None
    wmr_content_hash: str | None = None
    if world_model_record is None:
        db_path = repo_root / DEFAULT_L2_SCHOLAR_KG_PATH
        selection_owner: Literal[
            "world_model_record.skg_causal_prior_ref",
            "legacy.default_l2_source",
        ] = "legacy.default_l2_source"
        parsed_ref = None
    else:
        from polisyos.pdc import WorldModelRecord

        verified_world_record = WorldModelRecord.model_validate(
            world_model_record.model_dump(mode="python")
        )
        prior_ref = verified_world_record.skg_causal_prior_ref
        if type(prior_ref) is not SkgCausalPriorRef:
            raise ValueError("credal_reference_skg_wmr_selector_untyped")
        snapshot_uri = prior_ref.skg_snapshot_ref
        if snapshot_uri.startswith("repo://"):
            snapshot_uri = _selected_boundary_skg_uri(repo_root, verified_world_record)
        parsed_ref = _parse_skg_snapshot_ref(snapshot_uri)
        try:
            declared_version = int(prior_ref.skg_version_id)
        except (TypeError, ValueError) as exc:
            raise ValueError("credal_reference_skg_wmr_version_invalid") from exc
        if parsed_ref.version_id != declared_version:
            raise ValueError("credal_reference_skg_wmr_version_mismatch")
        db_path = parsed_ref.db_path
        wmr_content_hash = verified_world_record.content_hash
        selection_owner = "world_model_record.skg_causal_prior_ref"

    if not db_path.is_file():
        if world_model_record is None:
            yield None
            return
        raise FileNotFoundError("credal_reference_wmr_selected_skg_source_missing")

    # Keep the existing vintage gate and then bind the same source bytes through
    # the SKG owner. The prepared connection repeats this check against its own
    # byte digest, so a race cannot turn a supplied historical source into default.
    academic.SKGQuery.require_forwardable_confidence(db_path)
    prepared = academic.SKGQuery.prepare_read(
        db_path=db_path,
        index_dir=db_path.parent / "index",
    )
    completed = False
    try:
        if not prepared.source_generation_matches():
            raise ValueError("credal_reference_skg_source_changed_during_binding")
        latest_version = prepared.query.latest_skg_version_id()
        if latest_version is None:
            raise ValueError("credal_reference_skg_version_missing")
        if parsed_ref is not None:
            if (
                prepared.db_path != parsed_ref.db_path.resolve()
                or latest_version != parsed_ref.version_id
                or not prepared.query.has_skg_version_id(version_id=parsed_ref.version_id)
            ):
                raise ValueError("credal_reference_skg_wmr_selected_source_mismatch")
            selected_ref = prepared.query.skg_snapshot_ref(version_id=parsed_ref.version_id)
            if selected_ref != prepared.source_snapshot_ref:
                raise ValueError("credal_reference_skg_prepared_ref_mismatch")
        else:
            selected_ref = prepared.source_snapshot_ref
        if not prepared.source_generation_matches():
            raise ValueError("credal_reference_skg_prepared_read_unbound")
        payload = {
            "schema_version": "runtime.quality.credal_reference_skg_source_profile.v1",
            "selection_owner": selection_owner,
            "world_model_record_content_hash": wmr_content_hash,
            "skg_causal_prior_ref": (
                prior_ref.model_dump(mode="json") if prior_ref is not None else None
            ),
            "source_snapshot_ref": selected_ref,
            "source_snapshot_sha256": prepared.source_snapshot_sha256,
            "source_binding_schema_version": prepared.source_binding_schema_version,
            "query_version": prepared.query_version,
            "source_read_prepared_at_utc": prepared.prepared_at.astimezone(UTC)
            .isoformat()
            .replace("+00:00", "Z"),
            "authority_band": "candidate",
            "source_snapshot_authenticity": "not_established",
            "currentness_status": "not_established",
            "time_semantics": "read_transaction_opened_at",
        }
        profile = CredalReferenceSourceProfile.model_validate(
            {
                **payload,
                "content_hash": _credal_reference_source_profile_content_hash(payload),
            }
        )
        yield _PreparedL2Source(
            prepared_read=prepared,
            profile=profile,
            version=str(latest_version),
        )
        completed = True
    finally:
        try:
            if completed and not prepared.source_generation_matches():
                raise ValueError("credal_reference_skg_source_changed_during_read")
        finally:
            prepared.close()


def _iter_l2_edges(
    repo_root: Path,
    *,
    world_model_record: WorldModelRecord | None = None,
) -> Iterable[CredalReferenceEdge]:
    """Carry selected source bytes and synthetic ancestry into the complete L2 view."""
    root = repo_root.resolve()
    with _prepared_l2_source(root, world_model_record) as selected:
        if selected is None:
            return
        yield from _iter_selected_l2_edges(root, selected)


def _iter_selected_l2_edges(
    repo_root: Path,
    selected: _PreparedL2Source,
    *,
    catalog_source: _PreparedDataForgeCatalogSource | None = None,
    existing_edge_index: _CredalReferenceEdgeLookup | None = None,
) -> Iterable[CredalReferenceEdge]:
    """Derive L2 edges from typed rows returned by the selected owner transaction."""
    if catalog_source is None:
        with _read_data_forge_catalog_source(repo_root) as prepared_catalog:
            if prepared_catalog is None:
                raise ValueError("credal_reference_data_forge_catalog_source_missing")
            yield from _iter_selected_l2_edges(
                repo_root,
                selected,
                catalog_source=prepared_catalog,
                existing_edge_index=existing_edge_index,
            )
        return

    rows = selected.prepared_read._prepare_credal_source_stream()
    if (
        rows.source_snapshot_ref != selected.profile.source_snapshot_ref
        or rows.source_snapshot_sha256 != selected.profile.source_snapshot_sha256
        or str(rows.version_id) != selected.version
    ):
        raise ValueError("credal_reference_skg_prepared_read_unbound")
    synthetic = any(value is True for value in rows.iter_synthetic_values())
    selected_source_profile_snapshot: object | None = None
    for edge in _iter_l2_source_edges(
        repo_root,
        rows=rows,
        version=selected.version,
        catalog_source=catalog_source,
        existing_edge_index=existing_edge_index,
        defer_data_forge_hash=True,
    ):
        provenance: Mapping[str, Any] = edge.provenance
        provenance_changed = False
        if provenance.get("owner") == "L2":
            if selected_source_profile_snapshot is None:
                selected_source_profile_snapshot = _freeze_reference_payload(
                    selected.profile.model_dump(mode="json")
                )
            if provenance.get("selected_source_profile") != selected_source_profile_snapshot:
                provenance = dict(provenance)
                provenance["selected_source_profile"] = selected_source_profile_snapshot
                provenance_changed = True
        if synthetic:
            synthetic_provenance = {
                "synthetic": True,
                "synthetic_scope": "snapshot_contains_constructed_raw_support",
            }
            if any(provenance.get(key) != value for key, value in synthetic_provenance.items()):
                if not isinstance(provenance, dict):
                    provenance = dict(provenance)
                provenance.update(synthetic_provenance)
                provenance_changed = True
        if provenance_changed:
            edge = replace(edge, provenance=provenance, content_hash="")
        if edge.content_hash:
            yield edge
        else:
            yield edge.with_content_hash()


def _iter_l2_source_edges(
    repo_root: Path,
    *,
    rows: PreparedSKGCredalSourceRows | _CredalSourceRowStream,
    version: str,
    catalog_source: _PreparedDataForgeCatalogSource | None = None,
    existing_edge_index: _CredalReferenceEdgeLookup | None = None,
    defer_data_forge_hash: bool = False,
) -> Iterable[CredalReferenceEdge]:
    """Derive the complete SKG-owned K_ref denominator from guarded row streams."""
    if str(rows.version_id) != version:
        raise ValueError("credal_reference_skg_version_changed_during_read")

    from polisyos.data_forge.read_api.academic import PreparedSKGCredalSourceRows

    if isinstance(rows, PreparedSKGCredalSourceRows):
        row_reader: _CredalSourceRowReader = _TupleCredalSourceRowReader(rows)
    else:
        row_reader = cast("_CredalSourceRowReader", rows)

    variable_names: set[str] = set()
    approved_variables: set[str] = set()
    for variable_row in row_reader.iter_variables():
        if variable_row.canonical_name:
            canonical_name = str(variable_row.canonical_name)
            variable_names.add(canonical_name)
            if bool(variable_row.is_approved_canonical):
                approved_variables.add(canonical_name)

    for variable_row in row_reader.iter_variables():
        yield _derive_l2_variable_edge(variable_row, version=version)
    for variable_row in row_reader.iter_variables():
        parent_edge = _derive_l2_variable_hierarchy_edge(
            variable_row,
            version=version,
            variable_names=variable_names,
            approved_variables=approved_variables,
        )
        if parent_edge is not None:
            yield parent_edge

    for synonym_row in row_reader.iter_variable_synonyms():
        yield derive_variable_alignment_edge(
            {
                "approved": synonym_row.approved,
                "canonical_name": synonym_row.canonical_name,
                "confidence": synonym_row.confidence,
                "method": synonym_row.method,
                "synonym": synonym_row.synonym,
            },
            provenance_version=version,
        )

    yield from _iter_data_forge_variable_alignment_edges(
        repo_root,
        variable_names=variable_names,
        catalog_source=catalog_source,
        existing_edge_index=existing_edge_index,
        defer_hash=defer_data_forge_hash,
    )

    contested_edges, contested_claims = _l2_contested_memberships(row_reader.iter_contested_edges())
    for causal_row in row_reader.iter_causal_edges():
        yield _derive_l2_causal_edge(
            causal_row,
            version=version,
            variable_names=variable_names,
            approved_variables=approved_variables,
            contested_edges=contested_edges,
        )

    for family_row in row_reader.iter_family_edges():
        yield _derive_l2_family_edge(
            family_row,
            version=version,
            variable_names=variable_names,
            contested_edges=contested_edges,
        )

    for moderation_row in row_reader.iter_moderation_edges():
        yield _derive_l2_moderation_edge(
            moderation_row,
            version=version,
            variable_names=variable_names,
        )

    for claim_result in row_reader.iter_causal_claim_results():
        yield _derive_l2_causal_claim(
            claim_result,
            version=version,
            variable_names=variable_names,
            contested_claims=contested_claims,
        )

    for contested_row in row_reader.iter_contested_edges():
        yield _derive_l2_contested_edge(contested_row[:12], version=version)


def _derive_l2_variable_edge(row: Sequence[Any], *, version: str) -> CredalReferenceEdge:
    name = str(row[0] or "").strip()
    approved_name = str(row[1] or "").strip()
    approved = bool(row[2])
    confidence = _float(row[4], default=0.0)
    mention_count = int(row[5] or 0)
    provenance = {
        "owner": "L2",
        "source": "ac_skg_variables",
        "version": version,
        "signals": {
            "approved": approved,
            "approved_canonical_name": approved_name,
            "mention_count": mention_count,
            "resolution_confidence": confidence,
            "resolution_method": str(row[3] or ""),
        },
    }
    if not name:
        return _edge(
            "L2_CANONICAL_VARIABLE",
            "missing",
            "incomplete",
            _incomplete_completions("canonical_variable_name_missing"),
            provenance,
        )
    if approved and confidence >= 0.65:
        return _confirmed_edge(
            "L2_CANONICAL_VARIABLE",
            name,
            {"canonical_name": name, "approved_canonical_name": approved_name or name},
            provenance,
        )
    if approved or approved_name or confidence >= 0.4 or mention_count >= 3:
        return _edge(
            "L2_CANONICAL_VARIABLE",
            name,
            "contested",
            (
                AdmissibleCompletion(
                    "alternative",
                    {"canonical_name": approved_name or name},
                    "candidate_canonical_identity",
                ),
                AdmissibleCompletion(
                    "may_not_exist",
                    {"canonical_name": name},
                    "canonical_identity_not_approved_or_low_confidence",
                ),
            ),
            provenance,
        )
    return _edge(
        "L2_CANONICAL_VARIABLE",
        name,
        "incomplete",
        _incomplete_completions("canonical_variable_unresolved"),
        provenance,
    )


def _derive_l2_variable_hierarchy_edge(
    row: Sequence[Any],
    *,
    version: str,
    variable_names: set[str],
    approved_variables: set[str],
) -> CredalReferenceEdge | None:
    child = str(row[0] or "").strip()
    parent = str((row[6] if len(row) > 6 else "") or "").strip()
    approved_parent = str((row[7] if len(row) > 7 else "") or "").strip()
    target_parent = approved_parent or parent
    if not parent and not approved_parent:
        return None
    confidence = _float(row[4], default=0.0)
    child_approved = bool(row[2])
    value = {
        "approved_parent_name": approved_parent,
        "child": child,
        "parent": target_parent,
        "raw_parent_name": parent,
    }
    provenance = {
        "owner": "L2",
        "source": "ac_skg_variables",
        "version": version,
        "signals": {
            "approved_parent_name": approved_parent,
            "child_approved": child_approved,
            "parent_in_l2": target_parent in variable_names,
            "raw_parent_name": parent,
            "resolution_confidence": confidence,
        },
    }
    edge_id = f"{child}->{target_parent or parent}"
    if not child or not target_parent:
        return _edge(
            "L2_VARIABLE_HIERARCHY",
            edge_id,
            "incomplete",
            _incomplete_completions("variable_hierarchy_endpoint_missing"),
            provenance,
        )
    if target_parent not in variable_names:
        return _edge(
            "L2_VARIABLE_HIERARCHY",
            edge_id,
            "incomplete",
            _incomplete_completions("variable_hierarchy_parent_not_in_l2"),
            provenance,
        )
    if child in approved_variables and target_parent in approved_variables and confidence >= 0.65:
        return _confirmed_edge("L2_VARIABLE_HIERARCHY", edge_id, value, provenance)
    if child_approved or approved_parent or confidence >= 0.4:
        return _edge(
            "L2_VARIABLE_HIERARCHY",
            edge_id,
            "contested",
            (
                AdmissibleCompletion(
                    "alternative",
                    value,
                    "variable_hierarchy_candidate_supported",
                ),
                AdmissibleCompletion(
                    "may_not_exist",
                    value,
                    "variable_hierarchy_not_decisive",
                ),
            ),
            provenance,
        )
    return _edge(
        "L2_VARIABLE_HIERARCHY",
        edge_id,
        "incomplete",
        _incomplete_completions("variable_hierarchy_unresolved"),
        provenance,
    )


def _iter_data_forge_variable_alignment_edges(
    repo_root: Path,
    *,
    variable_names: set[str],
    catalog_source: _PreparedDataForgeCatalogSource | None = None,
    existing_edge_index: _CredalReferenceEdgeLookup | None = None,
    defer_hash: bool = False,
) -> Iterable[CredalReferenceEdge]:
    """Derive all selected catalog rows, checking encoded collisions on insertion."""

    if catalog_source is None:
        with _read_data_forge_catalog_source(repo_root) as selected:
            if selected is None:
                return
            yield from _iter_data_forge_variable_alignment_edges(
                repo_root,
                variable_names=variable_names,
                catalog_source=selected,
                existing_edge_index=existing_edge_index,
                defer_hash=defer_hash,
            )
        return

    seen_keys: set[EdgeKey] | None = None if existing_edge_index is not None else set()
    for row in catalog_source.iter_rows():
        edge = _derive_data_forge_variable_alignment_edge(
            {
                "canonical_var": row[2],
                "confidence": row[4],
                "dataset_id": row[0],
                "evidence": row[5],
                "is_proxy": row[6],
                "method": row[3],
                "proxy_penalty": row[7],
                "raw_variable": row[1],
            },
            variable_names=variable_names,
            provenance_version=catalog_source.profile.source_version,
            selected_catalog_source_profile_hash=catalog_source.profile.content_hash,
            compute_content_hash=not defer_hash,
        )
        if existing_edge_index is not None:
            previous = existing_edge_index.get(edge.key)
            if previous is not None and previous.modality == edge.modality:
                raise ValueError("credal_reference_data_forge_alignment_edge_identity_collision")
        elif seen_keys is not None:
            if edge.key in seen_keys:
                raise ValueError("credal_reference_data_forge_alignment_edge_identity_collision")
            seen_keys.add(edge.key)
        yield edge


def _profile_data_forge_alignment_rows(
    rows: Iterable[Sequence[Any]],
) -> tuple[int, str]:
    """Hash the full historical catalog envelope and reject adjacent PK duplicates."""
    columns = (
        "dataset_id",
        "raw_variable",
        "canonical_var",
        "method",
        "confidence",
        "evidence",
        "is_proxy",
        "proxy_penalty",
    )
    row_count = 0
    previous_key: tuple[Any, Any, Any] | None = None

    def checked_rows() -> Iterator[Sequence[Any]]:
        nonlocal row_count, previous_key
        for row in rows:
            if len(row) != len(columns):
                raise ValueError("credal_reference_data_forge_alignment_row_shape_invalid")
            row_key = (row[0], row[1], row[2])
            if previous_key is not None and row_key == previous_key:
                raise ValueError("credal_reference_data_forge_alignment_primary_key_duplicate")
            previous_key = row_key
            row_count += 1
            yield row

    rows_hash = gy_content_hash_rows(columns, checked_rows())
    return row_count, rows_hash


@contextmanager
def _read_data_forge_catalog_source(
    repo_root: Path,
) -> Iterator[_PreparedDataForgeCatalogSource | None]:
    """Keep selected K_ref source rows inside the canonical read-source guard."""

    active_source = current_catalog_serving_source()
    if (
        active_source is not None
        and active_source.selection_basis == "explicit_path_candidate_only"
    ):
        from polisyos.runtime.quality.substrate_registry import catalog_source_reader

        with (
            catalog_source_reader(repo_root, overlay_path=active_source.overlay_path),
            _prepare_data_forge_catalog_source_in_scope(repo_root) as prepared,
        ):
            yield prepared
    else:
        with _prepare_data_forge_catalog_source_in_scope(repo_root) as prepared:
            yield prepared


@contextmanager
def _prepare_data_forge_catalog_source_in_scope(
    repo_root: Path,
) -> Iterator[_PreparedDataForgeCatalogSource | None]:
    """Prepare the selected catalog profile before replaying rows in one owner txn."""

    root = repo_root.resolve()
    active_source = current_catalog_serving_source()
    paths = default_substrate_catalog_paths(root)
    if active_source is None:
        candidate_path = paths.l1_dcat_path
        if not candidate_path.exists() and not candidate_path.is_symlink():
            yield None
            return
        if not candidate_path.is_file():
            raise ValueError("credal_reference_data_forge_catalog_path_not_file")
        selection_owner: Literal["catalog_serving_source_paths", "legacy.default_l1_catalog"] = (
            "legacy.default_l1_catalog"
        )
        selection_basis: Literal[
            "legacy_default_candidate_only", "explicit_path_candidate_only"
        ] = "legacy_default_candidate_only"
        snapshot_root = root
        catalog_run_profile = None
        try:
            db_path = candidate_path.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise ValueError("credal_reference_data_forge_catalog_source_missing") from exc
    else:
        if active_source.repo_root.resolve() != root:
            raise ValueError("credal_reference_catalog_source_repo_root_mismatch")
        try:
            db_path = active_source.database_path.resolve(strict=True)
            resolved_owner_path = paths.l1_dcat_path.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise ValueError("credal_reference_data_forge_catalog_source_missing") from exc
        if db_path != resolved_owner_path or not db_path.is_file():
            raise ValueError("credal_reference_catalog_source_path_mismatch")
        selection_owner = "catalog_serving_source_paths"
        selection_basis = active_source.selection_basis
        snapshot_root = active_source.snapshot_root
        catalog_run_profile = active_source.catalog_run_profile

    source_version = _data_forge_catalog_version(db_path)
    from polisyos.data_forge.read_api.catalog import DatasetRegistry

    registry = DatasetRegistry(db_path)
    with registry._prepare_kref_alignment_read() as alignment_reader:
        try:
            source_read_prepared_at_utc = datetime.now(UTC).isoformat().replace("+00:00", "Z")
            row_count, rows_hash = _profile_data_forge_alignment_rows(alignment_reader.iter_rows())
            profile_body = {
                "schema_version": (
                    "runtime.quality.credal_reference_data_forge_catalog_source_profile.v1"
                ),
                "selection_owner": selection_owner,
                "source_repo_root": str(root),
                "source_snapshot_root": str(snapshot_root.resolve()),
                "source_database_path": str(db_path),
                "catalog_run_profile": catalog_run_profile,
                "selection_basis": selection_basis,
                "source_version": source_version,
                "alignment_table": "ds_variable_alignments",
                "alignment_query_version": "full_primary_key_order_v1",
                "alignment_row_count": row_count,
                "alignment_rows_sha256": rows_hash,
                "source_read_prepared_at_utc": source_read_prepared_at_utc,
                "authority_band": "candidate",
                "source_snapshot_authenticity": "not_established",
                "currentness_status": "not_established",
                "time_semantics": "read_transaction_opened_at",
            }
            profile = CredalReferenceCatalogSourceProfile.model_validate(
                {
                    **profile_body,
                    "content_hash": _data_forge_catalog_source_profile_content_hash(profile_body),
                }
            )
            prepared = _PreparedDataForgeCatalogSource(
                profile=profile,
                iter_rows=alignment_reader.iter_rows,
            )
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError("credal_reference_data_forge_catalog_read_failed") from exc
        yield prepared


def _derive_l2_causal_edge(
    row: Sequence[Any],
    *,
    version: str,
    variable_names: set[str],
    approved_variables: set[str],
    contested_edges: Mapping[str, Mapping[str, Any]],
) -> CredalReferenceEdge:
    (
        edge_id,
        src,
        dst,
        direction,
        n_articles,
        strength,
        confidence,
        layer,
        quality_json,
    ) = row
    edge_text = str(edge_id or "").strip()
    src_text = str(src or "").strip()
    dst_text = str(dst or "").strip()
    quality = _json_object(quality_json)
    blockers = _string_list(quality.get("publish_blockers"))
    strong = _json_object(quality.get("strong_design_evidence"))
    tiers = [
        int(item)
        for item in _string_list(quality.get("design_quality_tiers"))
        if str(item).isdigit()
    ]
    provenance = {
        "owner": "L2",
        "source": "ac_skg_edges",
        "version": version,
        **({"synthetic": quality["synthetic"]} if "synthetic" in quality else {}),
        "signals": {
            "candidate_layer": str(layer or ""),
            "confidence": _float(confidence),
            "design_quality_tiers": tiers,
            "edge_in_contested_membership": edge_text in contested_edges,
            "evidence_strength": str(strength or ""),
            "n_articles": int(n_articles or 0),
            "publish_blockers": blockers,
            "strong_design_evidence": strong,
        },
    }
    base_value = {"direction": str(direction or ""), "dst": dst_text, "src": src_text}
    if edge_text in contested_edges:
        return _edge(
            "L2_CAUSAL_EDGE",
            edge_text,
            "contested",
            _l2_direction_alternatives(contested_edges[edge_text], fallback=base_value),
            provenance,
        )
    if (
        not edge_text
        or not src_text
        or not dst_text
        or src_text not in variable_names
        or dst_text not in variable_names
    ):
        return _edge(
            "L2_CAUSAL_EDGE",
            edge_text or f"{src_text}->{dst_text}",
            "incomplete",
            _incomplete_completions("causal_edge_endpoint_unresolved"),
            provenance,
        )
    if src_text not in approved_variables or dst_text not in approved_variables:
        return _edge(
            "L2_CAUSAL_EDGE",
            edge_text,
            "incomplete",
            _incomplete_completions("causal_edge_endpoint_not_approved"),
            provenance,
        )
    confidence_value = _float(confidence)
    if confidence_value < 0.35:
        return _edge(
            "L2_CAUSAL_EDGE",
            edge_text,
            "incomplete",
            _incomplete_completions("causal_edge_low_confidence"),
            provenance,
        )
    if blockers or confidence_value < 0.75 or strong.get("any") is False:
        return _edge(
            "L2_CAUSAL_EDGE",
            edge_text,
            "contested",
            (
                AdmissibleCompletion("alternative", base_value, "edge_candidate_supported"),
                AdmissibleCompletion("may_not_exist", base_value, "edge_quality_not_decisive"),
            ),
            provenance,
        )
    return _confirmed_edge("L2_CAUSAL_EDGE", edge_text, base_value, provenance)


def _derive_l2_family_edge(
    row: Sequence[Any],
    *,
    version: str,
    variable_names: set[str],
    contested_edges: Mapping[str, Mapping[str, Any]],
) -> CredalReferenceEdge:
    (
        family_edge_id,
        src_family,
        dst_family,
        direction,
        n_articles,
        n_claims,
        strength,
        confidence,
        _histogram_json,
        tier_histogram_json,
        layer,
        quality_json,
    ) = row
    edge_text = str(family_edge_id or "").strip()
    src_text = str(src_family or "").strip()
    dst_text = str(dst_family or "").strip()
    quality = _json_object(quality_json)
    direction_agreement = _float(quality.get("direction_agreement"), default=0.0)
    conflict_flag = bool(quality.get("conflict_flag"))
    provenance = {
        "owner": "L2",
        "source": "ac_skg_family_edges",
        "version": version,
        "signals": {
            "candidate_layer": str(layer or ""),
            "confidence": _float(confidence),
            "design_tier_histogram": _json_object(tier_histogram_json),
            "direction_agreement": direction_agreement,
            "edge_in_contested_membership": edge_text in contested_edges,
            "evidence_strength": str(strength or ""),
            "n_articles": int(n_articles or 0),
            "n_claims": int(n_claims or 0),
            "quality_signals": quality,
        },
    }
    value = {"direction": str(direction or ""), "dst": dst_text, "src": src_text}
    if edge_text in contested_edges:
        return _edge(
            "L2_FAMILY_EDGE",
            edge_text,
            "contested",
            _l2_direction_alternatives(
                contested_edges[edge_text],
                fallback=value,
            ),
            provenance,
        )
    if (
        not edge_text
        or not src_text
        or not dst_text
        or src_text not in variable_names
        or dst_text not in variable_names
    ):
        return _edge(
            "L2_FAMILY_EDGE",
            edge_text or f"{src_text}->{dst_text}",
            "incomplete",
            _incomplete_completions("family_edge_endpoint_unresolved"),
            provenance,
        )
    confidence_value = _float(confidence)
    if confidence_value < 0.35:
        return _edge(
            "L2_FAMILY_EDGE",
            edge_text,
            "incomplete",
            _incomplete_completions("family_edge_low_confidence"),
            provenance,
        )
    if (
        conflict_flag
        or confidence_value < 0.75
        or direction_agreement < 0.85
        or int(n_claims or 0) < 2
    ):
        return _edge(
            "L2_FAMILY_EDGE",
            edge_text,
            "contested",
            (
                AdmissibleCompletion("alternative", value, "family_edge_candidate_supported"),
                AdmissibleCompletion("may_not_exist", value, "family_edge_quality_not_decisive"),
            ),
            provenance,
        )
    return _confirmed_edge("L2_FAMILY_EDGE", edge_text, value, provenance)


def _derive_l2_moderation_edge(
    row: Sequence[Any],
    *,
    version: str,
    variable_names: set[str],
) -> CredalReferenceEdge:
    (
        moderation_id,
        base_cause,
        base_effect,
        moderator,
        base_claim_id,
        direction_of_mod,
        interaction_coeff,
        interaction_pvalue,
        evidence_count,
        confidence,
        match_quality,
        alignment_source,
        source_refs,
        skg_version,
    ) = row
    edge_text = str(moderation_id or "").strip()
    cause_text = str(base_cause or "").strip()
    effect_text = str(base_effect or "").strip()
    moderator_text = str(moderator or "").strip()
    direction_text = str(direction_of_mod or "").strip()
    pvalue = _float(interaction_pvalue, default=1.0)
    coeff = _float(interaction_coeff, default=0.0)
    confidence_value = _float(confidence)
    value = {
        "base_cause": cause_text,
        "base_claim_id": str(base_claim_id or ""),
        "base_effect": effect_text,
        "direction_of_mod": direction_text,
        "interaction_coeff": coeff,
        "moderator": moderator_text,
    }
    provenance = {
        "owner": "L2",
        "source": "ac_skg_moderation_edges",
        "version": version,
        "signals": {
            "alignment_source": str(alignment_source or ""),
            "confidence": confidence_value,
            "evidence_count": int(evidence_count or 0),
            "interaction_pvalue": pvalue,
            "match_quality": str(match_quality or ""),
            "skg_version": int(skg_version or 0),
            "source_refs": _json_list(source_refs),
        },
    }
    if (
        not edge_text
        or not cause_text
        or not effect_text
        or not moderator_text
        or cause_text not in variable_names
        or effect_text not in variable_names
        or moderator_text not in variable_names
    ):
        return _edge(
            "L2_MODERATION_EDGE",
            edge_text or f"{cause_text}->{effect_text}|{moderator_text}",
            "incomplete",
            _incomplete_completions("moderation_edge_endpoint_unresolved"),
            provenance,
        )
    if confidence_value < 0.35:
        return _edge(
            "L2_MODERATION_EDGE",
            edge_text,
            "incomplete",
            _incomplete_completions("moderation_edge_low_confidence"),
            provenance,
        )
    if (
        direction_text.casefold() in {"", "null", "unknown"}
        or interaction_coeff is None
        or interaction_pvalue is None
        or pvalue > 0.1
        or confidence_value < 0.75
        or str(match_quality or "").casefold() != "exact_claim_ref"
    ):
        return _edge(
            "L2_MODERATION_EDGE",
            edge_text,
            "contested",
            (
                AdmissibleCompletion(
                    "alternative",
                    value,
                    "moderation_effect_candidate_supported",
                ),
                AdmissibleCompletion(
                    "may_not_exist",
                    value,
                    "moderation_effect_not_decisive",
                ),
            ),
            provenance,
        )
    return _confirmed_edge("L2_MODERATION_EDGE", edge_text, value, provenance)


def _derive_l2_causal_claim(
    claim_result: academic.CausalClaimResultV2,
    *,
    version: str,
    variable_names: set[str],
    contested_claims: set[str],
) -> CredalReferenceEdge:
    claim = str(claim_result.id or "").strip()
    cause_text = str(claim_result.cause or "").strip()
    effect_text = str(claim_result.effect or "").strip()
    blocker_list = list(claim_result.publish_blockers)
    trust = _float(claim_result.trust_score)
    tier = int(claim_result.design_quality_tier or 99)
    signals: dict[str, object] = {
        "candidate_layer": str(claim_result.candidate_layer or ""),
        "claim_in_contested_membership": claim in contested_claims,
        "design_quality_tier": tier,
        "publish_blockers": blocker_list,
        "strong_design_evidence": bool(claim_result.strong_design_evidence),
        "trust_score": trust,
        "claim_vocabulary": {
            "design_family_hint": (
                claim_result.design_family_hint.value
                if claim_result.design_family_hint is not None
                else None
            ),
            "design_family_hint_status": claim_result.design_family_hint_status.value,
            "evidence_strength": (
                claim_result.evidence_strength.value
                if claim_result.evidence_strength is not None
                else None
            ),
            "evidence_strength_status": claim_result.evidence_strength_status.value,
            "claim_extraction_confidence": claim_result.claim_extraction_confidence,
            "claim_extraction_confidence_status": (
                claim_result.claim_extraction_confidence_status.value
            ),
            "source_basis": (
                claim_result.source_basis.value if claim_result.source_basis is not None else None
            ),
            "source_basis_status": claim_result.source_basis_status.value,
            "legacy_strength_label": claim_result.legacy_strength_label,
            "limitations": [item.value for item in claim_result.limitations],
            "projection_binding": claim_result.projection_binding.model_dump(mode="json"),
        },
    }
    provenance = {
        "owner": "L2",
        "source": "ac_causal_claims",
        "version": version,
        "signals": signals,
    }
    signals["legal_source_relation_refusal"] = LEGAL_SOURCE_RELATION_REFUSAL.to_payload()
    value = {
        "cause": cause_text,
        "direction": str(claim_result.direction or ""),
        "effect": effect_text,
        "design_family_hint": (
            claim_result.design_family_hint.value
            if claim_result.design_family_hint is not None
            else None
        ),
        "design_family_hint_status": claim_result.design_family_hint_status.value,
        "evidence_strength": (
            claim_result.evidence_strength.value
            if claim_result.evidence_strength is not None
            else None
        ),
        "evidence_strength_status": claim_result.evidence_strength_status.value,
        "claim_extraction_confidence": claim_result.claim_extraction_confidence,
        "claim_extraction_confidence_status": claim_result.claim_extraction_confidence_status.value,
        "source_basis": (
            claim_result.source_basis.value if claim_result.source_basis is not None else None
        ),
        "source_basis_status": claim_result.source_basis_status.value,
    }
    if claim in contested_claims:
        return _edge(
            "L2_CAUSAL_CLAIM",
            claim,
            "contested",
            (
                AdmissibleCompletion("alternative", value, "claim_contested_membership"),
                AdmissibleCompletion("may_not_exist", value, "conflicting_claim_refs"),
            ),
            provenance,
        )
    if not claim or not cause_text or not effect_text:
        return _edge(
            "L2_CAUSAL_CLAIM",
            claim or f"{cause_text}->{effect_text}",
            "incomplete",
            _incomplete_completions("causal_claim_endpoint_missing"),
            provenance,
        )
    if cause_text not in variable_names or effect_text not in variable_names:
        return _edge(
            "L2_CAUSAL_CLAIM",
            claim,
            "incomplete",
            _incomplete_completions("causal_claim_endpoint_unresolved"),
            provenance,
        )
    if trust < 0.35:
        return _edge(
            "L2_CAUSAL_CLAIM",
            claim,
            "incomplete",
            _incomplete_completions("causal_claim_low_trust"),
            provenance,
        )
    if blocker_list or trust < 0.65 or tier > 3 or not bool(claim_result.strong_design_evidence):
        return _edge(
            "L2_CAUSAL_CLAIM",
            claim,
            "contested",
            (
                AdmissibleCompletion("alternative", value, "claim_candidate_supported"),
                AdmissibleCompletion("may_not_exist", value, "claim_quality_not_decisive"),
            ),
            provenance,
        )
    return _confirmed_edge("L2_CAUSAL_CLAIM", claim, value, provenance)


def _derive_l2_contested_edge(row: Sequence[Any], *, version: str) -> CredalReferenceEdge:
    (
        contested_id,
        src_family,
        dst_family,
        dominant_direction,
        resolution_status,
        runtime_support,
        confidence,
        positive_weight,
        negative_weight,
        mixed_weight,
        histogram_json,
        quality_json,
    ) = row
    provenance = {
        "owner": "L2",
        "source": "ac_skg_contested_edges",
        "version": version,
        "signals": {
            "confidence": _float(confidence),
            "dominant_direction": str(dominant_direction or ""),
            "negative_weight": _float(negative_weight),
            "positive_weight": _float(positive_weight),
            "mixed_weight": _float(mixed_weight),
            "resolution_status": str(resolution_status or ""),
            "runtime_support": str(runtime_support or ""),
            "quality_signals": _json_object(quality_json),
        },
    }
    fallback = {
        "direction": str(dominant_direction or ""),
        "dst": str(dst_family or ""),
        "src": str(src_family or ""),
    }
    status: CredalReferenceStatus = (
        "confirmed" if str(resolution_status or "").casefold() == "resolved" else "contested"
    )
    completions = (
        (AdmissibleCompletion("fixed", fallback, "contested_edge_resolved"),)
        if status == "confirmed"
        else _l2_direction_alternatives(
            {"direction_histogram_json": histogram_json},
            fallback=fallback,
        )
    )
    return _edge(
        "L2_CONTESTED_EDGE",
        str(contested_id or ""),
        status,
        completions,
        provenance,
    )


def _l2_contested_memberships(
    contested_rows: Iterable[Any],
) -> tuple[dict[str, Mapping[str, Any]], set[str]]:
    edge_membership: dict[str, Mapping[str, Any]] = {}
    claim_membership: set[str] = set()
    for row in contested_rows:
        contested_id = str(row.contested_edge_id or "")
        for claim_id in _json_list(row.claim_refs):
            claim_membership.add(str(claim_id))
        quality = _json_object(row.quality_signals_json)
        for field_name in ("exact_edge_ids", "family_edge_ids"):
            for edge_id in _json_list(quality.get(field_name)):
                edge_membership[str(edge_id)] = {
                    "contested_edge_id": contested_id,
                    "direction_histogram_json": row.direction_histogram_json,
                    "quality_signals": quality,
                }
    return edge_membership, claim_membership


def _iter_l3_edges(repo_root: Path, *, as_of: str) -> Iterable[CredalReferenceEdge]:
    db_path = repo_root / DEFAULT_L3_LEX_KG_PATH
    con = duckdb.connect(str(db_path), read_only=True)
    transaction_open = False
    try:
        con.execute("BEGIN TRANSACTION")
        transaction_open = True
        version_row = con.execute("SELECT MAX(effective_from) FROM lex_amendments").fetchone()
        if version_row is None:
            raise RuntimeError("credal_reference_l3_version_row_missing")
        version = str(version_row[0] or db_path.parent.name)

        threshold_metadata = con.execute(
            """
            SELECT t.threshold_id, f.doc_family_id, t.metric, t.unit,
                   t.applies_to, f.effective_from
            FROM lex_rule_thresholds t
            LEFT JOIN lex_normative_ready_facts f ON t.fact_id = f.fact_id
            ORDER BY t.threshold_id
            """
        )
        threshold_successors = _temporal_successors(
            threshold_metadata,
            id_index=0,
            group_indexes=(1, 2, 3, 4),
            date_index=5,
            require_nonempty_group_indexes=(),
        )
        try:
            threshold_rows = con.execute(
                """
                SELECT t.threshold_id, t.fact_id, t.metric, t.operator, t.value_decimal,
                       t.value_text, t.unit, t.applies_to,
                       f.doc_family_id, f.effective_from, f.effective_to,
                       f.temporal_state, f.temporal_resolution_status,
                       f.quality_band, f.gate_reason_codes
                FROM lex_rule_thresholds t
                LEFT JOIN lex_normative_ready_facts f ON t.fact_id = f.fact_id
                ORDER BY t.threshold_id
                """
            )
            while batch := threshold_rows.fetchmany(256):
                next_starts = threshold_successors.successors_for_rows(
                    batch,
                    id_index=0,
                    group_indexes=(8, 2, 6, 7),
                    date_index=9,
                    require_nonempty_group_indexes=(),
                )
                for row, next_start in zip(batch, next_starts, strict=True):
                    yield _derive_l3_threshold_edge(
                        row,
                        version=version,
                        as_of=as_of,
                        next_start=next_start,
                    )
        finally:
            threshold_successors.close()

        amendment_metadata = con.execute(
            """
            SELECT amendment_id, amended_doc_id, target_anchor, effective_from
            FROM lex_amendments
            ORDER BY amendment_id
            """
        )
        amendment_successors = _temporal_successors(
            amendment_metadata,
            id_index=0,
            group_indexes=(1, 2),
            date_index=3,
            require_nonempty_group_indexes=(0,),
        )
        try:
            amendment_rows = con.execute(
                """
                SELECT amendment_id, amending_doc_id, amended_doc_id,
                       target_resolution_expected, amendment_type, target_anchor,
                       old_text_uk, new_text_uk, effective_from, confidence,
                       metadata
                FROM lex_amendments
                ORDER BY amendment_id
                """
            )
            while batch := amendment_rows.fetchmany(256):
                next_starts = amendment_successors.successors_for_rows(
                    batch,
                    id_index=0,
                    group_indexes=(2, 5),
                    date_index=8,
                    require_nonempty_group_indexes=(0,),
                )
                for row, next_start in zip(batch, next_starts, strict=True):
                    yield _derive_l3_amendment_edge(
                        row,
                        version=version,
                        as_of=as_of,
                        next_start=next_start,
                    )
        finally:
            amendment_successors.close()

        reference_rows = con.execute(
            """
            SELECT reference_edge_id, source_doc_id, source_doc_family_id,
                   source_anchor, target_doc_id, target_doc_family_id,
                   target_doc_reestr_code, target_doc_number, target_doc_type,
                   target_doc_date_acc, target_doc_status, target_anchor,
                   relation_type, matched_by, resolution_confidence,
                   resolution_status, version_id, metadata
            FROM lex_reference_edges
            ORDER BY reference_edge_id
            """
        )
        while batch := reference_rows.fetchmany(256):
            for row in batch:
                yield _derive_l3_reference_edge(row, version=version)
        con.execute("COMMIT")
        transaction_open = False
    except Exception:
        if transaction_open:
            with suppress(duckdb.Error):
                con.execute("ROLLBACK")
        raise
    finally:
        con.close()


class _TemporalSuccessorIndex(Mapping[tuple[tuple[str, ...], date], date]):
    """Temporary indexed distinct dates for one L3 temporal edge family."""

    __slots__ = ("_connection", "_group_sequence", "_path", "_signature", "_temporary_directory")

    def __init__(self) -> None:
        self._temporary_directory: tempfile.TemporaryDirectory[str] | None = None
        self._connection: sqlite3.Connection | None = None
        self._path: Path | None = None
        self._group_sequence = 0
        self._signature: tuple[int, int, int, int, int, int] | None = None
        try:
            self._temporary_directory = tempfile.TemporaryDirectory(
                prefix="polisyos-l3-successors-"
            )
            self._path = Path(self._temporary_directory.name) / "dates.sqlite3"
            self._connection = sqlite3.connect(self._path)
            self._connection.execute("PRAGMA journal_mode = OFF")
            self._connection.execute("PRAGMA synchronous = OFF")
            self._connection.execute(
                """CREATE TABLE groups (
                    group_key TEXT PRIMARY KEY,
                    sequence INTEGER NOT NULL UNIQUE
                )"""
            )
            self._connection.execute(
                """CREATE TABLE dates (
                    group_key TEXT NOT NULL,
                    start_date TEXT NOT NULL,
                    PRIMARY KEY(group_key, start_date)
                ) WITHOUT ROWID"""
            )
        except (OSError, sqlite3.Error):
            self.close()
            raise

    def add(self, group_key: tuple[str, ...], start: date) -> None:
        """Store one distinct Python-parsed group/date pair."""

        connection = self._require_writer()
        group_text = json.dumps(group_key, ensure_ascii=False, separators=(",", ":"))
        group_insert = connection.execute(
            "INSERT OR IGNORE INTO groups(group_key, sequence) VALUES (?, ?)",
            (group_text, self._group_sequence),
        )
        if group_insert.rowcount == 1:
            self._group_sequence += 1
        connection.execute(
            "INSERT OR IGNORE INTO dates(group_key, start_date) VALUES (?, ?)",
            (group_text, start.isoformat()),
        )

    def seal(self) -> None:
        """Close the writer and retain a read-only private index until close."""

        connection = self._require_writer()
        connection.commit()
        connection.close()
        self._connection = None
        if self._path is None or self._temporary_directory is None:
            raise _CredalReferenceIndexUnavailableError("l3_temporal_index_unavailable")
        try:
            self._path.chmod(0o400)
            self._signature = self._current_signature()
        except OSError as exc:
            raise _CredalReferenceIndexUnavailableError("l3_temporal_index_unavailable") from exc

    def __getitem__(self, key: tuple[tuple[str, ...], date]) -> date:
        self._validate_key(key)
        connection = self._open_reader()
        try:
            successor = self._lookup(connection, key[0], key[1])
            self._assert_unchanged()
        except sqlite3.Error as exc:
            raise _CredalReferenceIndexUnavailableError("l3_temporal_index_unavailable") from exc
        finally:
            connection.close()
        if successor is None:
            raise KeyError(key)
        return successor

    def get(
        self,
        key: tuple[tuple[str, ...], date],
        default: date | None = None,
    ) -> date | None:
        """Return the next strictly later date when one exists."""

        try:
            return self[key]
        except KeyError:
            return default

    def __iter__(self) -> Iterator[tuple[tuple[str, ...], date]]:
        connection = self._open_reader()
        try:
            cursor = connection.execute(
                """SELECT dates.group_key, dates.start_date
                   FROM dates JOIN groups USING(group_key)
                   ORDER BY groups.sequence, dates.start_date"""
            )
            for group_text, start_text in cursor:
                self._assert_unchanged()
                group_key = tuple(json.loads(group_text))
                start = date.fromisoformat(start_text)
                if self._lookup(connection, group_key, start) is not None:
                    yield group_key, start
            self._assert_unchanged()
        except _CredalReferenceIndexUnavailableError:
            raise
        except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
            raise _CredalReferenceIndexUnavailableError("l3_temporal_index_unavailable") from exc
        finally:
            connection.close()

    def __len__(self) -> int:
        connection = self._open_reader()
        try:
            row = connection.execute(
                """SELECT COUNT(*) FROM dates AS current
                   WHERE EXISTS (
                       SELECT 1 FROM dates AS later
                       WHERE later.group_key = current.group_key
                         AND later.start_date > current.start_date
                   )"""
            ).fetchone()
            self._assert_unchanged()
        except sqlite3.Error as exc:
            raise _CredalReferenceIndexUnavailableError("l3_temporal_index_unavailable") from exc
        finally:
            connection.close()
        if row is None:
            raise _CredalReferenceIndexUnavailableError("l3_temporal_index_unavailable")
        return row[0]

    def successors_for_rows(
        self,
        rows: Sequence[Sequence[object]],
        *,
        id_index: int,
        group_indexes: tuple[int, ...],
        date_index: int,
        require_nonempty_group_indexes: tuple[int, ...],
    ) -> tuple[date | None, ...]:
        """Resolve one bounded source batch with a connection local to this call."""

        connection = self._open_reader()
        try:
            results: list[date | None] = []
            for row in rows:
                if not str(row[id_index] or ""):
                    results.append(None)
                    continue
                group_key = tuple(str(row[index] or "") for index in group_indexes)
                if any(not group_key[index] for index in require_nonempty_group_indexes):
                    results.append(None)
                    continue
                start = _parse_date(row[date_index])
                results.append(
                    None if start is None else self._lookup(connection, group_key, start)
                )
            self._assert_unchanged()
            return tuple(results)
        except _CredalReferenceIndexUnavailableError:
            raise
        except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
            raise _CredalReferenceIndexUnavailableError("l3_temporal_index_unavailable") from exc
        finally:
            connection.close()

    def close(self) -> None:
        """Close any writer and remove this family's temporary index."""

        connection = self._connection
        self._connection = None
        if connection is not None:
            connection.close()
        temporary_directory = self._temporary_directory
        self._temporary_directory = None
        if temporary_directory is not None:
            temporary_directory.cleanup()

    def _lookup(
        self,
        connection: sqlite3.Connection,
        group_key: tuple[str, ...],
        start: date,
    ) -> date | None:
        self._assert_unchanged()
        row = connection.execute(
            """SELECT start_date FROM dates
               WHERE group_key = ? AND start_date > ?
               ORDER BY start_date LIMIT 1""",
            (
                json.dumps(group_key, ensure_ascii=False, separators=(",", ":")),
                start.isoformat(),
            ),
        ).fetchone()
        return None if row is None else date.fromisoformat(row[0])

    def _open_reader(self) -> sqlite3.Connection:
        self._assert_unchanged()
        if self._path is None:
            raise _CredalReferenceIndexUnavailableError("l3_temporal_index_unavailable")
        connection: sqlite3.Connection | None = None
        try:
            connection = sqlite3.connect(f"{self._path.as_uri()}?mode=ro&immutable=1", uri=True)
            connection.execute("PRAGMA query_only = ON")
            return connection
        except (OSError, sqlite3.Error) as exc:
            if connection is not None:
                connection.close()
            raise _CredalReferenceIndexUnavailableError("l3_temporal_index_unavailable") from exc

    def _assert_unchanged(self) -> None:
        if self._signature is None:
            raise RuntimeError("l3_temporal_index_not_sealed")
        try:
            signature = self._current_signature()
        except OSError as exc:
            raise _CredalReferenceIndexUnavailableError("l3_temporal_index_unavailable") from exc
        if signature != self._signature:
            raise _CredalReferenceIndexUnavailableError("l3_temporal_index_changed_after_seal")

    def _current_signature(self) -> tuple[int, int, int, int, int, int]:
        if self._path is None:
            raise OSError("l3_temporal_index_unavailable")
        metadata = self._path.lstat()
        if not stat.S_ISREG(metadata.st_mode):
            raise OSError("l3_temporal_index_not_regular_file")
        return (
            metadata.st_dev,
            metadata.st_ino,
            metadata.st_size,
            metadata.st_mtime_ns,
            metadata.st_ctime_ns,
            stat.S_IMODE(metadata.st_mode),
        )

    def _require_writer(self) -> sqlite3.Connection:
        if self._connection is None or self._signature is not None:
            raise RuntimeError("l3_temporal_index_writer_closed")
        return self._connection

    @staticmethod
    def _validate_key(key: object) -> None:
        if (
            not isinstance(key, tuple)
            or tuple.__len__(key) != 2
            or not isinstance(tuple.__getitem__(key, 0), tuple)
            or not isinstance(tuple.__getitem__(key, 1), date)
            or any(not isinstance(item, str) for item in tuple.__getitem__(key, 0))
        ):
            raise TypeError("l3_temporal_successor_key_invalid")


def _temporal_successors(
    result: _CredalSourceFetchManyRows,
    *,
    id_index: int,
    group_indexes: tuple[int, ...],
    date_index: int,
    require_nonempty_group_indexes: tuple[int, ...],
) -> _TemporalSuccessorIndex:
    """Build an indexed distinct-group/date successor view in temporary storage."""

    successors = _TemporalSuccessorIndex()
    try:
        while batch := result.fetchmany(256):
            for row in batch:
                if not str(row[id_index] or ""):
                    continue
                key = tuple(str(row[index] or "") for index in group_indexes)
                start = _parse_date(row[date_index])
                if start is not None and all(
                    key[index] for index in require_nonempty_group_indexes
                ):
                    successors.add(key, start)
        successors.seal()
        return successors
    except BaseException:
        successors.close()
        raise


def _temporal_successor_for_row(
    successors: Mapping[tuple[tuple[str, ...], date], date],
    row: Sequence[object],
    *,
    id_index: int,
    group_indexes: tuple[int, ...],
    date_index: int,
    require_nonempty_group_indexes: tuple[int, ...],
) -> date | None:
    """Look up the legacy next start without retaining one entry per row ID."""
    if not str(row[id_index] or ""):
        return None
    key = tuple(str(row[index] or "") for index in group_indexes)
    if any(not key[index] for index in require_nonempty_group_indexes):
        return None
    start = _parse_date(row[date_index])
    if start is None:
        return None
    return successors.get((key, start))


def _derive_l3_threshold_edge(
    row: Sequence[Any],
    *,
    version: str,
    as_of: str,
    next_start: date | None,
) -> CredalReferenceEdge:
    (
        threshold_id,
        fact_id,
        metric,
        operator,
        value_decimal,
        value_text,
        unit,
        applies_to,
        doc_family_id,
        effective_from,
        effective_to,
        temporal_state,
        temporal_resolution_status,
        quality_band,
        gate_reason_codes,
    ) = row
    threshold = str(threshold_id or "").strip()
    fact = str(fact_id or "").strip()
    provenance = {
        "owner": "L3",
        "source": "lex_rule_thresholds",
        "version": version,
        "signals": {
            "as_of": as_of,
            "candidate_value": {
                "applies_to": str(applies_to or ""),
                "fact_id": fact,
                "metric": str(metric or ""),
                "operator": str(operator or ""),
                "unit": str(unit or ""),
                "value_decimal": str(value_decimal or ""),
                "value_text": str(value_text or ""),
            },
            "doc_family_id": str(doc_family_id or ""),
            "effective_from": str(effective_from or ""),
            "effective_to": str(effective_to or ""),
            "gate_reason_codes": _split_blockers(gate_reason_codes),
            "next_effective_from": _date_text(next_start),
            "quality_band": str(quality_band or ""),
            "temporal_resolution_status": str(temporal_resolution_status or ""),
            "temporal_state": str(temporal_state or ""),
            "source_relation_refusal": LEGAL_SOURCE_RELATION_REFUSAL.to_payload(),
        },
    }
    return _edge(
        "L3_RULE_THRESHOLD",
        threshold or fact or "unresolved",
        "incomplete",
        _incomplete_completions(LEGAL_SOURCE_RELATION_REFUSAL.code),
        provenance,
        unit=str(unit or "") or None,
        scale=_threshold_scale(unit),
    )


def _derive_l3_amendment_edge(
    row: Sequence[Any],
    *,
    version: str,
    as_of: str,
    next_start: date | None,
) -> CredalReferenceEdge:
    (
        amendment_id,
        amending_doc_id,
        amended_doc_id,
        expected,
        amendment_type,
        target_anchor,
        old_text,
        new_text,
        effective_from,
        confidence,
        metadata,
    ) = row
    amendment = str(amendment_id or "").strip()
    as_of_date = _parse_date(as_of)
    start = _parse_date(effective_from)
    provenance = {
        "owner": "L3",
        "source": "lex_amendments",
        "version": version,
        "signals": {
            "as_of": as_of,
            "confidence": _float(confidence),
            "effective_from": str(effective_from or ""),
            "metadata": _json_object(metadata),
            "next_effective_from": _date_text(next_start),
            "target_resolution_expected": bool(expected),
        },
    }
    value = {
        "amended_doc_id": str(amended_doc_id or ""),
        "amending_doc_id": str(amending_doc_id or ""),
        "amendment_type": str(amendment_type or ""),
        "target_anchor": str(target_anchor or ""),
    }
    if not amendment or (bool(expected) and not amended_doc_id):
        return _edge(
            "L3_AMENDMENT",
            amendment or "missing_amendment",
            "incomplete",
            _incomplete_completions("amendment_target_resolution_missing"),
            provenance,
        )
    if start is None:
        return _edge(
            "L3_AMENDMENT",
            amendment,
            "incomplete",
            _incomplete_completions("amendment_effective_from_missing"),
            provenance,
        )
    if as_of_date is None:
        return _edge(
            "L3_AMENDMENT",
            amendment,
            "incomplete",
            _incomplete_completions("as_of_unparseable"),
            provenance,
        )
    if as_of_date < start:
        return _edge(
            "L3_AMENDMENT",
            amendment,
            "out_of_scope",
            (AdmissibleCompletion("excluded", value, "amendment_not_yet_effective_for_asof"),),
            provenance,
        )
    if next_start is not None and as_of_date >= next_start:
        return _edge(
            "L3_AMENDMENT",
            amendment,
            "deprecated",
            (AdmissibleCompletion("excluded", value, "amendment_superseded"),),
            provenance,
        )
    if _float(confidence) < 0.7:
        return _edge(
            "L3_AMENDMENT",
            amendment,
            "contested",
            (
                AdmissibleCompletion("alternative", value, "amendment_low_confidence"),
                AdmissibleCompletion(
                    "partial",
                    {
                        "new_text_present": bool(new_text),
                        "old_text_present": bool(old_text),
                    },
                    "amendment_text_partial",
                ),
            ),
            provenance,
        )
    return _confirmed_edge("L3_AMENDMENT", amendment, value, provenance)


def _derive_l3_reference_edge(row: Sequence[Any], *, version: str) -> CredalReferenceEdge:
    (
        reference_edge_id,
        source_doc_id,
        source_doc_family_id,
        source_anchor,
        target_doc_id,
        target_doc_family_id,
        target_doc_reestr_code,
        target_doc_number,
        target_doc_type,
        target_doc_date_acc,
        target_doc_status,
        target_anchor,
        relation_type,
        matched_by,
        resolution_confidence,
        resolution_status,
        version_id,
        metadata,
    ) = row
    edge_id = str(reference_edge_id or "").strip()
    source_doc = str(source_doc_id or "").strip()
    target_doc = str(target_doc_id or "").strip()
    target_family = str(target_doc_family_id or "").strip()
    relation = str(relation_type or "").strip()
    status_text = str(resolution_status or "").strip().casefold()
    confidence = _float(resolution_confidence)
    metadata_obj = _json_object(metadata)
    value = {
        "relation_type": relation,
        "source_anchor": str(source_anchor or ""),
        "source_doc_family_id": str(source_doc_family_id or ""),
        "source_doc_id": source_doc,
        "target_anchor": str(target_anchor or ""),
        "target_doc_family_id": target_family,
        "target_doc_id": target_doc,
        "target_doc_number": str(target_doc_number or ""),
        "target_doc_reestr_code": str(target_doc_reestr_code or ""),
        "target_doc_status": str(target_doc_status or ""),
        "target_doc_type": str(target_doc_type or ""),
    }
    provenance = {
        "owner": "L3",
        "source": "lex_reference_edges",
        "version": str(version_id or "") or version,
        "signals": {
            "matched_by": str(matched_by or ""),
            "metadata": metadata_obj,
            "resolution_confidence": confidence,
            "resolution_status": status_text,
            "target_doc_date_acc": str(target_doc_date_acc or ""),
        },
    }
    if not edge_id or not source_doc or not relation:
        return _edge(
            "L3_REFERENCE_EDGE",
            edge_id or f"{source_doc}->{target_doc or target_family}",
            "incomplete",
            _incomplete_completions("lex_reference_source_or_relation_missing"),
            provenance,
        )
    if not target_doc and not target_family:
        completion_kind: CompletionKind = "partial" if confidence >= 0.55 else "may_exist"
        return _edge(
            "L3_REFERENCE_EDGE",
            edge_id,
            "contested" if confidence >= 0.55 else "incomplete",
            (
                AdmissibleCompletion(
                    completion_kind,
                    value,
                    "lex_reference_target_partial",
                ),
                AdmissibleCompletion(
                    "may_not_exist",
                    value,
                    "lex_reference_target_unresolved",
                ),
            ),
            provenance,
        )
    if confidence < 0.35:
        return _edge(
            "L3_REFERENCE_EDGE",
            edge_id,
            "incomplete",
            _incomplete_completions("lex_reference_low_confidence"),
            provenance,
        )
    if status_text in {"resolved", "confirmed", "exact"} and confidence >= 0.75:
        return _confirmed_edge("L3_REFERENCE_EDGE", edge_id, value, provenance)
    return _edge(
        "L3_REFERENCE_EDGE",
        edge_id,
        "contested",
        (
            AdmissibleCompletion("alternative", value, "lex_reference_candidate_supported"),
            AdmissibleCompletion("partial", value, "lex_reference_resolution_partial"),
        ),
        provenance,
    )


def _next_starts_for_thresholds(rows: Sequence[Sequence[Any]]) -> dict[str, date]:
    grouped: dict[tuple[str, str, str, str], list[tuple[str, date]]] = defaultdict(list)
    for row in rows:
        threshold_id = str(row[0] or "")
        key = (
            str(row[8] or ""),
            str(row[2] or ""),
            str(row[6] or ""),
            str(row[7] or ""),
        )
        start = _parse_date(row[9])
        if threshold_id and start is not None:
            grouped[key].append((threshold_id, start))
    next_starts: dict[str, date] = {}
    for items in grouped.values():
        ordered = sorted(items, key=lambda item: item[1])
        for index, (threshold_id, start) in enumerate(ordered[:-1]):
            for _, candidate_start in ordered[index + 1 :]:
                if candidate_start > start:
                    next_starts[threshold_id] = candidate_start
                    break
    return next_starts


def _next_starts_for_amendments(rows: Sequence[Sequence[Any]]) -> dict[str, date]:
    grouped: dict[tuple[str, str], list[tuple[str, date]]] = defaultdict(list)
    for row in rows:
        amendment_id = str(row[0] or "")
        key = (str(row[2] or ""), str(row[5] or ""))
        start = _parse_date(row[8])
        if amendment_id and key[0] and start is not None:
            grouped[key].append((amendment_id, start))
    next_starts: dict[str, date] = {}
    for items in grouped.values():
        ordered = sorted(items, key=lambda item: item[1])
        for index, (amendment_id, start) in enumerate(ordered[:-1]):
            for _, candidate_start in ordered[index + 1 :]:
                if candidate_start > start:
                    next_starts[amendment_id] = candidate_start
                    break
    return next_starts


def _iter_l6_edges(
    repo_root: Path,
    *,
    world_model_record: WorldModelRecord,
    bundle: InterventionSubstrateBundle | None = None,
    lex_store: LegalKnowledgeStore | None = None,
    correspondence_store: ArtifactStore | None = None,
) -> Iterable[CredalReferenceEdge]:
    """Project verified candidates and exact refusals from the L6 owner inputs."""
    from polisyos.lex.knowledge import LegalKnowledgeStore

    if bundle is None:
        bundle = load_l6_intervention_substrate(repo_root)
    if lex_store is not None:
        yield from _iter_l6_owned_edges(
            bundle,
            world_model_record,
            lex_store=lex_store,
            correspondence_store=correspondence_store,
        )
        return
    with closing(
        LegalKnowledgeStore(
            repo_root / DEFAULT_L3_LEX_KG_PATH,
            (repo_root / DEFAULT_L3_LEX_KG_PATH).parent,
            canonical_db_ref_path=DEFAULT_L3_LEX_KG_PATH,
        )
    ) as default_lex:
        yield from _iter_l6_owned_edges(
            bundle,
            world_model_record,
            lex_store=default_lex,
            correspondence_store=correspondence_store,
        )


def _iter_l6_owned_edges(
    bundle: InterventionSubstrateBundle,
    world_model_record: WorldModelRecord,
    *,
    lex_store: LegalKnowledgeStore,
    correspondence_store: ArtifactStore | None,
) -> Iterable[CredalReferenceEdge]:
    from polisyos.lex.knowledge import LegalThresholdReviewError

    version = bundle.content_hash
    for knob_id, raw in sorted(bundle.knob_dictionary.items()):
        raw_knob = _mapping(raw)
        provenance = {
            "owner": "L6",
            "source": "intervention_knob_dictionary",
            "version": version,
            "signals": {"knob_id": knob_id, "raw_keys": sorted(raw_knob)},
        }
        if not raw_knob:
            yield _edge(
                "L6_KNOB_OPERATOR",
                str(knob_id),
                "incomplete",
                _incomplete_completions("knob_row_not_object"),
                provenance,
            )
            continue
        value = _representative_knob_value(raw_knob)
        try:
            resolved = resolve_intervention_lever(
                bundle,
                operator_kind=str(knob_id),
                parameter_value=value,
                world_model_record=world_model_record,
            )
        except InterventionSubstrateError as exc:
            yield _edge(
                "L6_KNOB_OPERATOR",
                str(knob_id),
                "incomplete",
                _incomplete_completions(exc.code),
                provenance,
            )
            yield _edge(
                "L6_KNOB_WORLD_SLOT",
                str(knob_id),
                "incomplete",
                _incomplete_completions(exc.code),
                provenance,
            )
            continue
        if isinstance(resolved, InterventionLeverRefusal):
            refusal_provenance = {
                **provenance,
                "resolution_refusal": resolved.model_dump(mode="json"),
            }
            yield _edge(
                "L6_KNOB_OPERATOR",
                str(knob_id),
                "incomplete",
                _incomplete_completions(resolved.reason_code),
                refusal_provenance,
            )
            yield _edge(
                "L6_KNOB_WORLD_SLOT",
                str(knob_id),
                "incomplete",
                _incomplete_completions(resolved.reason_code),
                refusal_provenance,
            )
            continue
        # The range applies to the declared control, not every numeric field
        # accompanying a proposal (for example its separate fiscal budget).
        operator_value: dict[str, Any] = {
            "operator_kind": resolved.operator_kind,
            "parameter_domain": resolved.domain.model_dump(mode="json"),
        }
        if resolved.domain.kind == "range":
            param_path = raw_knob.get("param_path") or raw_knob.get("param_id")
            if isinstance(param_path, str) and param_path.strip():
                operator_value["param_path"] = param_path.strip()
        yield _confirmed_edge(
            "L6_KNOB_OPERATOR",
            str(knob_id),
            operator_value,
            provenance,
            unit=resolved.domain.unit,
        )
        yield _confirmed_edge(
            "L6_KNOB_WORLD_SLOT",
            str(knob_id),
            {
                "operator_kind": resolved.operator_kind,
                "target_world_slots": list(resolved.target_world_slots),
                "world_model_record_id": world_model_record.world_model_record_id,
            },
            provenance,
            unit=resolved.domain.unit,
        )

    for law_token, raw_map in sorted(bundle.lex_intervention_map.items()):
        knob_ids = _knob_ids_from_lex_map(raw_map)
        provenance = {
            "owner": "L6",
            "source": "lex_intervention_map",
            "version": version,
            "signals": {"knob_ids": knob_ids, "law_token": law_token},
        }
        if not knob_ids:
            yield _edge(
                "L6_LEX_INTERVENTION_MAP",
                str(law_token),
                "incomplete",
                _incomplete_completions("lex_map_knob_missing"),
                provenance,
            )
            continue
        completions: list[AdmissibleCompletion] = []
        resolutions: list[dict[str, Any]] = []
        for knob_id in knob_ids:
            raw_knob = _mapping(bundle.knob_dictionary.get(knob_id))
            mapping_value: dict[str, Any] = {"knob_id": knob_id}
            reason: str
            try:
                law_resolution = resolve_law_bound_lever(
                    bundle,
                    law_token=str(law_token),
                    knob_id=knob_id,
                    parameter_value=_representative_knob_value(raw_knob),
                    legal_store=lex_store,
                    world_model_record=world_model_record,
                    correspondence_store=correspondence_store,
                )
            except (
                LegalSourceRelationVerificationMissingError,
                LegalThresholdReviewError,
                InterventionSubstrateError,
            ) as exc:
                if isinstance(exc, LegalSourceRelationVerificationMissingError):
                    reason = exc.refusal.code
                elif isinstance(exc, InterventionSubstrateError):
                    reason = exc.code
                else:
                    reason = "legal_threshold_review_not_established"
                resolutions.append(
                    {
                        "law_token": str(law_token),
                        "knob_id": knob_id,
                        "status": "blocked",
                        "reason": reason,
                        "current_authority_status": "blocked",
                        "numeric_evaluation_status": "not_run",
                    }
                )
            else:
                reason = law_resolution.mapping_reason_code
                mapping_value.update(
                    provision_ref=law_resolution.provision_ref,
                    threshold_id=law_resolution.threshold_id,
                )
                resolutions.append(law_resolution.model_dump(mode="json"))
            # Preserve every declared association, including unresolved ones. Empty
            # completions erase the dependency before the existing CG1 status gate.
            completions.append(AdmissibleCompletion("may_exist", mapping_value, reason))
        completions.append(
            AdmissibleCompletion("may_not_exist", {}, "law_mapping_correspondence_not_established")
        )
        yield _edge(
            "L6_LEX_INTERVENTION_MAP",
            str(law_token),
            "incomplete",
            completions,
            {
                **provenance,
                "mapping_resolutions": resolutions,
                "mapping_predicate_provenance": "consumer_asserted",
                "mapping_reason_code": "law_mapping_correspondence_not_established",
            },
        )

    yield from _iter_l6_observation_route_edges(bundle, version=version)


def _iter_l6_observation_route_edges(
    bundle: InterventionSubstrateBundle,
    *,
    version: str,
) -> Iterator[CredalReferenceEdge]:
    try:
        resolved_routes = {
            route.family: route for route in resolve_observation_manifest_routes(bundle)
        }
    except InterventionSubstrateError:
        # Keep the previous per-row refusal behavior for malformed or ambiguous manifests.
        resolved_routes = None

    for route in _mapping_list(bundle.observation_manifest.get("routes")):
        family = str(route.get("family") or "").strip()
        provenance = {
            "owner": "L6",
            "source": "observation_to_contract_manifest",
            "version": version,
            "signals": {"family": family, "route": route},
        }
        if not family:
            yield _edge(
                "L6_OBSERVATION_CONTRACT_ROUTE",
                "missing_family",
                "incomplete",
                _incomplete_completions("observation_family_missing"),
                provenance,
            )
            continue
        if resolved_routes is None:
            try:
                resolved_route = route_observation_family_method(bundle, family=family)
            except InterventionSubstrateError as exc:
                yield _edge(
                    "L6_OBSERVATION_CONTRACT_ROUTE",
                    family,
                    "incomplete",
                    _incomplete_completions(exc.code),
                    provenance,
                )
                continue
        else:
            resolved_route = resolved_routes[family]
        if resolved_route.status == "routed":
            yield _confirmed_edge(
                "L6_OBSERVATION_CONTRACT_ROUTE",
                family,
                resolved_route.model_dump(mode="json"),
                provenance,
            )
        else:
            yield _edge(
                "L6_OBSERVATION_CONTRACT_ROUTE",
                family,
                "incomplete",
                _incomplete_completions(resolved_route.reason_code or "method_route_blocked"),
                provenance,
            )


def _iter_wmr_edges(
    world_model_record: WorldModelRecord,
) -> Iterable[CredalReferenceEdge]:
    version = world_model_record.content_hash
    for slot in sorted(world_model_record.policy_slot_map, key=lambda item: item.slot_id):
        provenance = {
            "owner": "WMR",
            "source": "WorldModelRecord.policy_slot_map",
            "version": version,
            "signals": {
                "entity_scope": slot.entity_scope,
                "state_path": slot.state_path,
                "temporal_granularity": slot.temporal_granularity,
                "unit": slot.unit,
            },
        }
        value = {
            "entity_scope": slot.entity_scope,
            "slot_id": slot.slot_id,
            "state_path": slot.state_path,
            "temporal_granularity": slot.temporal_granularity,
            "unit": slot.unit,
            "world_model_record_id": world_model_record.world_model_record_id,
        }
        status: CredalReferenceStatus = (
            "confirmed" if slot.slot_id and slot.state_path and slot.entity_scope else "incomplete"
        )
        completions = (
            (AdmissibleCompletion("fixed", value, "world_slot_present_in_wmr"),)
            if status == "confirmed"
            else _incomplete_completions("world_slot_typeless_or_missing")
        )
        yield _edge(
            "WMR_WORLD_SLOT",
            slot.slot_id,
            status,
            completions,
            provenance,
            unit=slot.unit,
        )
        yield _edge(
            "WMR_POLICY_SLOT_MAP",
            f"{world_model_record.world_model_record_id}:{slot.slot_id}",
            status,
            completions,
            provenance,
            unit=slot.unit,
        )


@lru_cache(maxsize=2)
def _production_world_model_record(repo_root: str) -> WorldModelRecord:
    return _production_composed_world_model_record(repo_root)


def _component_versions(
    edge_index: Mapping[EdgeKey, CredalReferenceEdge],
    *,
    world_model_record: WorldModelRecord | None = None,
    world_model_record_hash: str | None = None,
    l2_source_profile_hash: str | None = None,
    data_forge_catalog_profile_hash: str | None = None,
) -> dict[str, str]:
    by_component: dict[str, list[str]] = defaultdict(list)
    for edge in edge_index.values():
        by_component[_component_for_modality(edge.modality)].append(edge.content_hash)
    component_versions = {
        component: _hash_sequence(hashes) for component, hashes in sorted(by_component.items())
    }
    if world_model_record is not None:
        component_versions["WMR"] = world_model_record.content_hash
    elif world_model_record_hash is not None:
        component_versions["WMR"] = world_model_record_hash
    if l2_source_profile_hash is not None:
        component_versions["L2_SOURCE_PROFILE"] = l2_source_profile_hash
    if data_forge_catalog_profile_hash is not None:
        component_versions["DATA_FORGE_CATALOG_SOURCE_PROFILE"] = data_forge_catalog_profile_hash
    return component_versions


def _reference_hash(
    *,
    component_versions: Mapping[str, str],
    edge_index: Mapping[EdgeKey, CredalReferenceEdge],
    as_of: str,
    schema_version: str = CREDAL_REFERENCE_SCHEMA_VERSION,
) -> str:
    return gy_content_hash(
        {
            "as_of": as_of,
            "component_versions": dict(sorted(component_versions.items())),
            "edge_content_hashes": sorted(edge.content_hash for edge in edge_index.values()),
            "schema_version": schema_version,
        }
    )


def _component_for_modality(modality: str) -> str:
    if modality.startswith("L2_"):
        return "L2"
    if modality.startswith("L3_"):
        return "L3"
    if modality.startswith("L6_"):
        return "L6"
    if modality.startswith("WMR_"):
        return "WMR"
    return "UNKNOWN"


def _hash_sequence(items: Iterable[str]) -> str:
    digest = hashlib.sha256()
    for item in sorted(items):
        digest.update(item.encode("utf-8"))
        digest.update(b"\n")
    return "sha256:" + digest.hexdigest()


def _edge(
    modality: str,
    edge_id: str,
    status: CredalReferenceStatus,
    completions: Sequence[AdmissibleCompletion],
    provenance: Mapping[str, Any],
    *,
    unit: str | None = None,
    scale: str | None = None,
    compute_content_hash: bool = True,
) -> CredalReferenceEdge:
    edge = CredalReferenceEdge(
        modality=modality,
        edge_id=str(edge_id),
        status=status,
        admissible_completions=tuple(completions),
        provenance=provenance,
        unit=unit,
        scale=scale,
    )
    return edge.with_content_hash() if compute_content_hash else edge


def _confirmed_edge(
    modality: str,
    edge_id: str,
    value: Mapping[str, Any],
    provenance: Mapping[str, Any],
    *,
    unit: str | None = None,
    scale: str | None = None,
    compute_content_hash: bool = True,
) -> CredalReferenceEdge:
    return _edge(
        modality,
        edge_id,
        "confirmed",
        (AdmissibleCompletion("fixed", value, "owner_signal_confirmed"),),
        provenance,
        unit=unit,
        scale=scale,
        compute_content_hash=compute_content_hash,
    )


def _incomplete_completions(reason: str) -> tuple[AdmissibleCompletion, ...]:
    return (
        AdmissibleCompletion("may_exist", {}, reason),
        AdmissibleCompletion("may_not_exist", {}, reason),
        AdmissibleCompletion("partial", {}, reason),
    )


def _l2_direction_alternatives(
    contested: Mapping[str, Any],
    *,
    fallback: Mapping[str, Any],
) -> tuple[AdmissibleCompletion, ...]:
    histogram = _json_object(contested.get("direction_histogram_json"))
    directions = sorted(str(direction) for direction in histogram if str(direction))
    if not directions:
        direction = str(fallback.get("direction") or "")
        directions = [direction] if direction else ["unknown"]
    completions = [
        AdmissibleCompletion(
            "alternative",
            {**dict(fallback), "direction": direction},
            "contested_direction_alternative",
        )
        for direction in directions
    ]
    completions.append(
        AdmissibleCompletion("may_not_exist", dict(fallback), "contested_edge_may_not_hold")
    )
    return tuple(completions)


def _ortools_cp_sat_status() -> dict[str, Any]:
    try:
        cp_model = importlib.import_module("ortools.sat.python.cp_model")
        version = importlib.metadata.version("ortools")
        model = cp_model.CpModel()
        bool_var = model.NewBoolVar("assumption_probe")
        model.Add(bool_var == 1)
        model.AddAssumption(bool_var)
        solver = cp_model.CpSolver()
        has_unsat_core = hasattr(model, "AddAssumption") and hasattr(
            solver,
            "SufficientAssumptionsForInfeasibility",
        )
        return {
            "available": True,
            "name": "ortools_cp_sat",
            "unsat_core": "assumptions" if has_unsat_core else "unavailable",
            "version": version,
        }
    except Exception as exc:  # pragma: no cover - availability varies by env
        return {
            "available": False,
            "error": type(exc).__name__,
            "name": "ortools_cp_sat",
            "unsat_core": "unavailable",
            "version": None,
        }


def _scipy_milp_status() -> dict[str, Any]:
    try:
        optimize = importlib.import_module("scipy.optimize")
        scipy_version = importlib.metadata.version("scipy")
        return {
            "available": hasattr(optimize, "milp"),
            "name": "scipy.optimize.milp",
            "solver": "HiGHS",
            "version": scipy_version,
        }
    except Exception as exc:  # pragma: no cover
        return {
            "available": False,
            "error": type(exc).__name__,
            "name": "scipy.optimize.milp",
            "solver": "HiGHS",
            "version": None,
        }


def _duckdb_fts_status() -> dict[str, Any]:
    try:
        con = connect_reference_fts()
        try:
            con.execute("LOAD fts")
        finally:
            con.close()
        return {"available": True, "name": "duckdb_fts", "version": duckdb.__version__}
    except Exception as exc:  # pragma: no cover
        return {
            "available": False,
            "error": type(exc).__name__,
            "name": "duckdb_fts",
            "version": getattr(duckdb, "__version__", None),
        }


def _hnswlib_status() -> dict[str, Any]:
    try:
        module = importlib.import_module("hnswlib")
        try:
            version = importlib.metadata.version("hnswlib")
        except importlib.metadata.PackageNotFoundError:
            version = getattr(module, "__version__", "unknown")
        return {"available": True, "name": "hnswlib", "version": version}
    except Exception as exc:  # pragma: no cover
        return {
            "available": False,
            "error": type(exc).__name__,
            "name": "hnswlib",
            "version": None,
        }


def _normalize_edge_key(key: EdgeKey | str) -> EdgeKey:
    if isinstance(key, tuple) and len(key) == 2:
        return (str(key[0]), str(key[1]))
    text = str(key)
    if "::" in text:
        left, right = text.split("::", 1)
        return (left, right)
    if ":" in text:
        left, right = text.split(":", 1)
        return (left, right)
    raise ValueError(f"invalid_edge_key:{text}")


def _edge_key_text(key: EdgeKey) -> str:
    return f"{key[0]}::{key[1]}"


def _parse_date(value: object) -> date | None:
    text = str(value or "").strip()
    if not text:
        return None
    if len(text) >= 10 and text[4:5] == "-" and text[7:8] == "-":
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            return None
    if "." in text:
        pieces = text.split(".")
        if len(pieces) >= 3:
            try:
                day, month, year = int(pieces[0]), int(pieces[1]), int(pieces[2][:4])
                return date(year, month, day)
            except ValueError:
                return None
    return None


def _date_text(value: date | None) -> str | None:
    return value.isoformat() if value is not None else None


def _data_forge_catalog_version(db_path: Path) -> str:
    manifest_path = db_path.parent / "manifest.json"
    if not manifest_path.exists() and not manifest_path.is_symlink():
        return db_path.parent.name
    if not manifest_path.is_file():
        raise ValueError("credal_reference_data_forge_manifest_invalid")
    try:
        parsed = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("credal_reference_data_forge_manifest_invalid") from exc
    if not isinstance(parsed, Mapping):
        raise ValueError("credal_reference_data_forge_manifest_invalid")
    if "published_at" not in parsed:
        return db_path.parent.name
    published_at = parsed["published_at"]
    if not isinstance(published_at, str) or not published_at.strip():
        raise ValueError("credal_reference_data_forge_manifest_version_invalid")
    return published_at.strip()


def _json_object(value: object) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        return dict(parsed) if isinstance(parsed, Mapping) else {}
    return {}


def _json_list(value: object) -> list[Any]:
    if isinstance(value, list):
        return list(value)
    if isinstance(value, tuple):
        return list(value)
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return []
        return list(parsed) if isinstance(parsed, list) else []
    return []


def _json_ready(value: object) -> object:
    if isinstance(value, _FrozenReferenceMapping):
        projected = _reference_json_parsed_projection(value)
        if projected is _REFERENCE_JSON_LOAD_FALLBACK:
            return json.loads(value._wire_json)
        return projected
    if value is None or type(value) in (bool, str):
        return value
    if type(value) is int:
        max_digits = sys.get_int_max_str_digits()
        if max_digits == 0 or value.bit_length() <= max_digits * 3:
            return value
    elif type(value) is float and math.isfinite(value):
        return value
    elif type(value) is dict and not value:
        return {}
    elif type(value) in (list, tuple) and not value:
        return []
    return json.loads(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str))


def _mapping(value: object) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _mapping_list(value: object) -> list[dict[str, Any]]:
    if not isinstance(value, Sequence) or isinstance(value, str | bytes | bytearray):
        return []
    return [dict(item) for item in value if isinstance(item, Mapping)]


def _string_list(value: object) -> list[str]:
    if isinstance(value, Sequence) and not isinstance(value, str | bytes | bytearray):
        return [str(item) for item in value]
    return []


def _split_blockers(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, Sequence) and not isinstance(value, str | bytes | bytearray):
        return [str(item) for item in value if str(item)]
    text = str(value).strip()
    if not text:
        return []
    parsed = _json_list(text)
    if parsed:
        return [str(item) for item in parsed if str(item)]
    return [item.strip() for item in text.split(",") if item.strip()]


def _float(value: object, *, default: float = 0.0) -> float:
    if value is None:
        return default
    if isinstance(value, str | bytes | bytearray):
        try:
            return float(value)
        except TypeError, ValueError:
            return default
    if isinstance(value, SupportsFloat | SupportsIndex):
        try:
            return float(value)
        except TypeError, ValueError:
            return default
    return default


def _threshold_scale(unit: object) -> str | None:
    unit_text = str(unit or "").casefold()
    if unit_text in {"percent", "%", "ratio", "basis_points", "bps"}:
        return NUMERIC_SCALING
    return None


def _representative_knob_value(raw_knob: Mapping[str, Any]) -> float | int | str | bool:
    values = raw_knob.get("values") or raw_knob.get("allowed_values")
    if isinstance(values, Sequence) and not isinstance(values, str | bytes | bytearray) and values:
        value = values[0]
        return value if isinstance(value, str | int | float | bool) else str(value)
    min_value = _float(raw_knob.get("min", raw_knob.get("min_value")))
    max_value = _float(raw_knob.get("max", raw_knob.get("max_value")))
    return (min_value + max_value) / 2.0


def _knob_ids_from_lex_map(value: object) -> tuple[str, ...]:
    if isinstance(value, Mapping):
        raw = value.get("knobs") or value.get("knob_ids") or value.get("knob_id")
    else:
        raw = value
    if isinstance(raw, str):
        return (raw,)
    if isinstance(raw, Sequence):
        return tuple(str(item) for item in raw if str(item))
    return ()


__all__ = [
    "CREDAL_REFERENCE_LEGACY_SCHEMA_VERSION",
    "CREDAL_REFERENCE_SCHEMA_VERSION",
    "GROUNDING_BACKEND_AVAILABILITY_SCHEMA_VERSION",
    "AdmissibleCompletion",
    "CertificateStalenessDecision",
    "CredalReference",
    "CredalReferenceCatalogSourceProfile",
    "CredalReferenceEdge",
    "GroundingBackendAvailability",
    "GroundingCertificateReference",
    "all_essential_confirmed",
    "bind_grounding_certificate_reference",
    "build_credal_reference",
    "build_grounding_backend_availability",
    "credal_reference_data_forge_catalog_source_profile",
    "derive_data_forge_variable_alignment_edge",
    "derive_variable_alignment_edge",
    "edge_payload_sample",
    "essential_edge_scope_definition",
    "out_of_scope_edge",
    "reference_certificate_staleness",
    "reference_lift",
    "replace_reference_edge",
]
