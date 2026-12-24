"""Helpers for selecting and subsetting truth targets."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from polisyos.foundry.agent_sim.world.models import TruthQuery, json_safe


def _subset_vector_payload(payload: Mapping[str, Any], subset: Mapping[str, Any]) -> dict[str, Any]:
    if not subset:
        return dict(payload)
    coords = payload.get("coords")
    if not isinstance(coords, Mapping):
        raise ValueError("truth_query_subset_coordinates_unavailable")
    try:
        coord_arrays = {str(key): list(value) for key, value in coords.items()}
    except TypeError as exc:
        raise ValueError("truth_query_subset_coordinates_invalid") from exc
    if not coord_arrays:
        raise ValueError("truth_query_subset_coordinates_unavailable")
    if any(isinstance(value, (str, bytes, bytearray)) for value in coords.values()):
        raise ValueError("truth_query_subset_coordinates_invalid")
    lengths = {len(values) for values in coord_arrays.values()}
    if len(lengths) != 1:
        raise ValueError("truth_query_subset_coordinate_denominator_mismatch")
    if not set(subset).issubset(coord_arrays):
        raise ValueError("truth_query_subset_axis_unavailable")

    vector_fields = (
        "values",
        "lower",
        "upper",
        "mean",
        "std",
        "posterior_predictive_mean",
        "posterior_predictive_std",
    )
    vector_values: dict[str, list[Any]] = {}
    for key in vector_fields:
        if key not in payload:
            continue
        raw_values = payload[key]
        if isinstance(raw_values, (str, bytes, bytearray, Mapping)):
            continue
        try:
            vector_values[key] = list(raw_values)
        except TypeError:
            continue
    size = next(iter(lengths))
    if any(len(values) != size for values in vector_values.values()):
        raise ValueError("truth_query_subset_vector_denominator_mismatch")
    mask = [True] * size
    for key, wanted in subset.items():
        axis_values = coord_arrays[key]
        for idx, axis_value in enumerate(axis_values):
            if mask[idx] and axis_value != wanted:
                mask[idx] = False

    filtered_coords = {
        key: [item for idx, item in enumerate(axis_values) if mask[idx]]
        for key, axis_values in coord_arrays.items()
    }
    filtered_payload = {
        **payload,
        "coords": filtered_coords,
        "query_subset": dict(subset),
    }
    for key, values in vector_values.items():
        filtered_payload[key] = [item for idx, item in enumerate(values) if mask[idx]]
    return filtered_payload


def select_truth_targets(
    available: Mapping[str, Mapping[str, Any]],
    query: TruthQuery,
) -> dict[str, dict[str, Any]]:
    """Select and optionally subset truth payloads for a query."""
    if query.targets:
        missing = [target for target in query.targets if target not in available]
        if missing:
            raise KeyError(f"Unknown truth targets requested: {', '.join(sorted(missing))}")
        selected_keys = list(query.targets)
    elif query.prefixes:
        selected_keys = [
            key
            for key in sorted(available)
            if any(key.startswith(prefix) for prefix in query.prefixes)
        ]
    else:
        selected_keys = sorted(available)

    selected: dict[str, dict[str, Any]] = {}
    for key in selected_keys:
        payload = dict(available[key])
        if query.subset:
            payload = _subset_vector_payload(payload, query.subset)
        selected[key] = json_safe(payload)
    return selected


__all__ = ["select_truth_targets"]
