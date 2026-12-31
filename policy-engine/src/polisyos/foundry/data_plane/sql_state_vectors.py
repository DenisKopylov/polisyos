"""Validate keyed row alignment for candidate registered-SQL state vectors."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING

from polisyos.core.artifacts import ArtifactRef
from polisyos.core.contracts import SelectedEntityAxis

if TYPE_CHECKING:
    from polisyos.core.contracts import FoundryInputBindingRule, ModelInputPort

_INT32_MIN = -(2**31)
_INT32_MAX = 2**31 - 1
_FLOAT32_MAX = 3.4028234663852886e38
NumericStateValue = int | float


@dataclass(frozen=True, slots=True)
class AlignedRegisteredSQLStateVectors:
    """Preserve SQL columns after aligning them to explicit entity IDs."""

    agent_ids: tuple[int, ...]
    values_by_binding_id: Mapping[str, tuple[NumericStateValue, ...]]
    ordered_payload: tuple[Mapping[str, object], ...]
    source_paths_by_binding_id: Mapping[str, str]
    target_slot_ids_by_binding_id: Mapping[str, str]

    def verify_materialized_values(
        self, binding_id: str, port: ModelInputPort, materialized: object
    ) -> None:
        """Compare the keyed source and physical state under the selected precision policy."""
        import numpy as np

        from .selected_tensors import encode_selected_tensor

        encoding = port.physical_encoding
        if (
            encoding is None
            or encoding.shape != (len(self.agent_ids),)
            or self.target_slot_ids_by_binding_id.get(binding_id) != port.slot_id
        ):
            raise ValueError("registered_sql_state_vector_port_binding_mismatch")
        # Never narrow the expected values to a dtype inferred from the result.
        expected = encode_selected_tensor(
            self.values_by_binding_id[binding_id],
            shape=encoding.shape,
            dtype=encoding.dtype,
            max_absolute_error=encoding.max_absolute_error,
        )
        actual = np.asarray(materialized)
        if (
            actual.dtype != expected.dtype
            or actual.shape != expected.shape
            or actual.tobytes(order="C") != expected.tobytes(order="C")
        ):
            raise ValueError("registered_sql_state_vector_physical_value_mismatch")


def align_registered_sql_state_vector_rows(
    payload: object,
    rules: Sequence[FoundryInputBindingRule],
) -> AlignedRegisteredSQLStateVectors:
    """Validate and sort registered-SQL vector rows by their explicit integer key.

    The rule set must use one shared flat key column and distinct flat value
    columns. Defaults and transforms are refused so the returned values retain
    the SQL payload's numeric types and contents.
    """
    if type(payload) is not list or not payload:
        raise ValueError("registered_sql_state_vector_rows_not_established")
    if not isinstance(rules, Sequence) or isinstance(rules, (str, bytes)) or not rules:
        raise ValueError("registered_sql_state_vector_rules_not_established")

    normalized: list[tuple[str, str, str]] = []
    key_paths: set[str] = set()
    source_paths: set[str] = set()
    binding_ids: set[str] = set()
    target_slots: set[str] = set()
    for rule in rules:
        binding_id = getattr(rule, "binding_id", None)
        source_path = getattr(rule, "source_path", None)
        key_path = getattr(rule, "entity_id_source_path", None)
        target_slot_id = getattr(rule, "target_slot_id", None)
        if (
            type(binding_id) is not str
            or not binding_id
            or binding_id != binding_id.strip()
            or type(target_slot_id) is not str
            or not target_slot_id
            or target_slot_id != target_slot_id.strip()
            or not _is_flat_path(source_path)
            or not _is_flat_path(key_path)
        ):
            raise ValueError("registered_sql_state_vector_rule_path_invalid")
        if (
            getattr(rule, "required", None) is not True
            or getattr(rule, "default_value", None) is not None
            or getattr(rule, "transforms", None) not in ([], ())
        ):
            raise ValueError("registered_sql_state_vector_rule_mutates_or_defaults")
        if source_path == key_path:
            raise ValueError("registered_sql_state_vector_key_value_collision")
        key_paths.add(key_path)
        source_paths.add(source_path)
        binding_ids.add(binding_id)
        target_slots.add(target_slot_id)
        normalized.append((binding_id, source_path, target_slot_id))
    if len(key_paths) != 1:
        raise ValueError("registered_sql_state_vector_entity_key_mismatch")
    key_path = next(iter(key_paths))
    if key_path in source_paths or any(
        len(items) != len(normalized) for items in (source_paths, binding_ids, target_slots)
    ):
        raise ValueError("registered_sql_state_vector_alias_not_established")

    rows_by_id: dict[int, dict[str, object]] = {}
    values_by_id: dict[int, dict[str, NumericStateValue]] = {}
    for raw_row in payload:
        if not isinstance(raw_row, Mapping) or any(type(key) is not str for key in raw_row):
            raise ValueError("registered_sql_state_vector_row_invalid")
        row = dict(raw_row)
        if "agents" in row:
            raise ValueError("registered_sql_state_vector_agent_identity_collision")
        entity_id = row.get(key_path)
        if type(entity_id) is not int or not _INT32_MIN <= entity_id <= _INT32_MAX:
            raise ValueError("registered_sql_state_vector_entity_id_invalid")
        if entity_id in rows_by_id:
            raise ValueError("registered_sql_state_vector_entity_id_duplicate")
        selected_values: dict[str, NumericStateValue] = {}
        for binding_id, source_path, _ in normalized:
            value = row.get(source_path, _MISSING)
            if not _is_finite_state_number(value):
                raise ValueError("registered_sql_state_vector_value_invalid")
            selected_values[binding_id] = value
        # This is the selected SQL identity copied into the canonical state
        # input shape, not a generated ID or a row-position assumption.
        row["agents"] = {"agent_id": entity_id}
        rows_by_id[entity_id] = row
        values_by_id[entity_id] = selected_values
    if not rows_by_id:
        raise ValueError("registered_sql_state_vector_rows_not_established")
    ids = tuple(sorted(rows_by_id))
    return _make_result(ids, rows_by_id, values_by_id, normalized)


def align_registered_sql_state_vector_rows_to_axis(
    payload: object,
    rules: Sequence[FoundryInputBindingRule],
    axis_ids: Sequence[int],
) -> AlignedRegisteredSQLStateVectors:
    """Align SQL values to the exact ordered integer IDs of a selected axis."""
    aligned = align_registered_sql_state_vector_rows(payload, rules)
    requested = _validated_int_ids(axis_ids)
    if set(requested) != set(aligned.agent_ids):
        raise ValueError("registered_sql_state_vector_axis_membership_mismatch")
    rows_by_id = {
        int(row["agents"]["agent_id"]): row  # type: ignore[index]
        for row in aligned.ordered_payload
    }
    values_by_binding_id: dict[str, tuple[NumericStateValue, ...]] = {}
    for binding_id, values in aligned.values_by_binding_id.items():
        value_by_id = dict(zip(aligned.agent_ids, values, strict=True))
        values_by_binding_id[binding_id] = tuple(value_by_id[value] for value in requested)
    return AlignedRegisteredSQLStateVectors(
        agent_ids=requested,
        values_by_binding_id=MappingProxyType(values_by_binding_id),
        ordered_payload=tuple(dict(rows_by_id[value]) for value in requested),
        source_paths_by_binding_id=aligned.source_paths_by_binding_id,
        target_slot_ids_by_binding_id=aligned.target_slot_ids_by_binding_id,
    )


def verify_registered_sql_state_vector_axis(
    aligned: AlignedRegisteredSQLStateVectors,
    ports: Mapping[str, ModelInputPort],
    axis: SelectedEntityAxis,
    *,
    axis_ref: ArtifactRef | None = None,
) -> None:
    """Verify the candidate SQL rows match the typed entity axis and ports."""
    if (
        axis.identity_basis != "caller_declared_model_axis"
        or axis.membership_provenance != "consumer_asserted"
        or axis.model_selection_status != "not_established"
        or any(member.kind != "integer" or type(member.value) is not int for member in axis.members)
    ):
        raise ValueError("registered_sql_state_vector_axis_not_candidate_integer_axis")
    axis_ids = _validated_int_ids(tuple(member.value for member in axis.members))
    if aligned.agent_ids != axis_ids:
        raise ValueError("registered_sql_state_vector_axis_membership_mismatch")
    if set(ports) != set(aligned.values_by_binding_id):
        raise ValueError("registered_sql_state_vector_port_inventory_mismatch")

    axis_references: set[tuple[str, str, str | None]] = set()
    for binding_id, port in ports.items():
        reference = getattr(port, "entity_axis_ref", None)
        if (
            getattr(port, "carrier", None) != "state_path"
            or getattr(port, "purpose", None) != "initial_state"
            or type(getattr(port, "state_path", None)) is not str
            or not port.state_path
            or getattr(port, "slot_id", None) != aligned.target_slot_ids_by_binding_id[binding_id]
            or reference is None
            or reference.kind != SelectedEntityAxis.ARTIFACT_KIND
            or reference.media_type != "application/json"
            or reference.manifest_profile_sha256 is None
        ):
            raise ValueError("registered_sql_state_vector_model_port_mismatch")
        reference_key = _artifact_ref_key(reference)
        if axis_ref is not None and reference_key != _artifact_ref_key(axis_ref):
            raise ValueError("registered_sql_state_vector_axis_reference_mismatch")
        axis_references.add(reference_key)
        encoding = getattr(port, "physical_encoding", None)
        if encoding is None or encoding.shape != (len(axis_ids),):
            raise ValueError("registered_sql_state_vector_physical_shape_mismatch")
        if any(
            not _value_fits_dtype(value, encoding.dtype)
            for value in aligned.values_by_binding_id[binding_id]
        ):
            raise ValueError("registered_sql_state_vector_physical_value_mismatch")
    if len(axis_references) != 1:
        raise ValueError("registered_sql_state_vector_axis_reference_mismatch")


_MISSING = object()


def _is_flat_path(value: object) -> bool:
    return type(value) is str and bool(value) and value == value.strip() and "." not in value


def _make_result(
    agent_ids: tuple[int, ...],
    rows_by_id: Mapping[int, dict[str, object]],
    values_by_id: Mapping[int, Mapping[str, NumericStateValue]],
    rules: Sequence[tuple[str, str, str]],
) -> AlignedRegisteredSQLStateVectors:
    values = {
        binding_id: tuple(values_by_id[entity_id][binding_id] for entity_id in agent_ids)
        for binding_id, _, _ in rules
    }
    return AlignedRegisteredSQLStateVectors(
        agent_ids=agent_ids,
        values_by_binding_id=MappingProxyType(values),
        ordered_payload=tuple(dict(rows_by_id[entity_id]) for entity_id in agent_ids),
        source_paths_by_binding_id=MappingProxyType(
            {binding_id: source for binding_id, source, _ in rules}
        ),
        target_slot_ids_by_binding_id=MappingProxyType(
            {binding_id: target for binding_id, _, target in rules}
        ),
    )


def _validated_int_ids(values: Sequence[int]) -> tuple[int, ...]:
    if not isinstance(values, Sequence) or isinstance(values, (str, bytes)) or not values:
        raise ValueError("registered_sql_state_vector_axis_ids_invalid")
    result: list[int] = []
    for value in values:
        if type(value) is not int or not _INT32_MIN <= value <= _INT32_MAX:
            raise ValueError("registered_sql_state_vector_axis_id_invalid")
        result.append(value)
    if len(set(result)) != len(result):
        raise ValueError("registered_sql_state_vector_axis_id_duplicate")
    return tuple(result)


def _is_finite_state_number(value: object) -> bool:
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _value_fits_dtype(value: NumericStateValue, dtype: str) -> bool:
    if dtype == "float64":
        return _is_finite_state_number(value)
    if dtype == "float32":
        try:
            return math.isfinite(value) and abs(value) <= _FLOAT32_MAX
        except OverflowError:
            return False
    return False


def _artifact_ref_key(reference: ArtifactRef) -> tuple[str, str, str | None]:
    return (reference.kind, str(reference.artifact_id), reference.manifest_profile_sha256)
