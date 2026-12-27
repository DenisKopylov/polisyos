"""Distributional truth targets."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import TYPE_CHECKING, Any

import numpy as np

from polisyos.common.hashing import content_hash
from polisyos.ir import CanonSpec, to_canonical_bytes

if TYPE_CHECKING:
    from polisyos.core.artifacts import ArtifactRef, FileSystemCAS


def register_distributional_targets(
    *,
    sample: np.ndarray,
    subgroup_ids: np.ndarray | None = None,
    subgroup_name: str = "group",
) -> dict[str, dict[str, Any]]:
    """Register quantile, CDF, and subgroup distribution targets."""
    arr = np.asarray(sample, dtype=float)
    grid = np.quantile(arr, np.linspace(0.05, 0.95, 7))
    sorted_arr = np.sort(arr)
    empirical_cdf = np.searchsorted(sorted_arr, grid, side="right") / max(sorted_arr.shape[0], 1)
    density, density_edges = np.histogram(
        arr, bins=min(12, max(arr.shape[0] // 8, 4)), density=True
    )
    density_grid = 0.5 * (density_edges[:-1] + density_edges[1:])
    targets: dict[str, dict[str, Any]] = {
        "distributional.quantile.p10": {"value": float(np.quantile(arr, 0.10))},
        "distributional.quantile.p50": {"value": float(np.quantile(arr, 0.50))},
        "distributional.quantile.p90": {"value": float(np.quantile(arr, 0.90))},
        "distributional.cdf": {
            "grid": grid.tolist(),
            "values": empirical_cdf.tolist(),
        },
        "distributional.pdf": {
            "grid": density_grid.tolist(),
            "values": density.tolist(),
        },
        "distributional.tail_risk.cvar90": {
            "value": float(np.mean(arr[arr >= np.quantile(arr, 0.9)])),
        },
    }
    if subgroup_ids is not None:
        subgroup = np.asarray(subgroup_ids)
        subgroup_means: dict[str, float] = {}
        for key in np.unique(subgroup):
            subgroup_means[str(key)] = float(np.mean(arr[subgroup == key]))
        targets["distributional.subgroup_means"] = {
            "values": list(subgroup_means.values()),
            "coords": {subgroup_name: list(subgroup_means.keys())},
        }
    return targets


def register_entity_distributional_targets(
    *,
    store: FileSystemCAS,
    source_refs: Sequence[ArtifactRef],
    batch_ref: ArtifactRef,
    match_id: str,
    override_ref: ArtifactRef | None,
    as_of: date,
    sample_as_of: date,
    samples: Mapping[str, Sequence[float]],
) -> dict[str, dict[str, Any]]:
    """Build distribution targets from a scoped synthetic cohort projection.

    Args:
        store: Artifact store used to resolve the selected cohort evidence.
        source_refs: Selected source records for this synthetic calculation.
        batch_ref: Candidate batch containing the proposed source relationship.
        match_id: Identifier of the proposed relationship to resolve.
        override_ref: Current scoped review artifact, when one exists.
        as_of: Date used to evaluate the source transition window.
        sample_as_of: Declared day for this single-day synthetic sample.
        samples: One numeric sample sequence for each exact source scope ID.

    Returns:
        Distributional targets with the resolved cohort projection attached.
    """
    if not isinstance(samples, Mapping):
        raise ValueError("distributional_cohort_samples_invalid")
    if (
        not isinstance(as_of, date)
        or isinstance(as_of, datetime)
        or not isinstance(sample_as_of, date)
        or isinstance(sample_as_of, datetime)
    ):
        raise ValueError("distributional_cohort_sample_as_of_invalid")
    if sample_as_of != as_of:
        raise ValueError("distributional_cohort_sample_as_of_mismatch")

    from polisyos.fabric.world import resolve_simulation_cohorts

    projection = resolve_simulation_cohorts(
        store=store,
        source_refs=source_refs,
        batch_ref=batch_ref,
        match_id=match_id,
        override_ref=override_ref,
        as_of=as_of,
    )
    groups = projection.groups
    if set(samples) != set(groups):
        raise ValueError("distributional_cohort_sample_scope_mismatch")
    if not groups:
        raise ValueError("distributional_cohort_projection_empty")

    member_samples: dict[str, np.ndarray] = {}
    raw_samples: dict[str, np.ndarray] = {}
    for source_scope_id in sorted(groups):
        values = samples[source_scope_id]
        if isinstance(values, (str, bytes, bytearray)):
            raise ValueError("distributional_cohort_sample_not_numeric")
        try:
            raw = np.asarray(values)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("distributional_cohort_sample_not_numeric") from exc
        if raw.ndim != 1:
            raise ValueError("distributional_cohort_sample_not_1d")
        if raw.size == 0:
            raise ValueError("distributional_cohort_sample_empty")
        if raw.dtype.kind not in {"i", "u", "f"}:
            raise ValueError("distributional_cohort_sample_not_numeric")
        normalized = np.asarray(raw, dtype=float)
        if not np.isfinite(normalized).all():
            raise ValueError("distributional_cohort_sample_non_finite")
        raw_samples[source_scope_id] = raw
        member_samples[source_scope_id] = normalized

    ordered_members = sorted(groups)
    combined_sample = np.concatenate([member_samples[key] for key in ordered_members])
    subgroup_ids = np.concatenate(
        [np.repeat(groups[key], member_samples[key].size) for key in ordered_members]
    )
    targets = register_distributional_targets(
        sample=combined_sample,
        subgroup_ids=subgroup_ids,
        subgroup_name="group",
    )
    subgroup_means = targets["distributional.subgroup_means"]
    subgroup_means["cohort_resolution"] = projection.model_dump(mode="json")
    resolved_group_sample_counts: dict[str, int] = {}
    for source_scope_id in ordered_members:
        resolved_group = groups[source_scope_id]
        resolved_group_sample_counts[resolved_group] = resolved_group_sample_counts.get(
            resolved_group, 0
        ) + int(member_samples[source_scope_id].size)
    subgroup_means["resolved_group_sample_counts"] = {
        key: resolved_group_sample_counts[key] for key in sorted(resolved_group_sample_counts)
    }
    sample_basis_payload = {
        "as_of": as_of.isoformat(),
        "sample_as_of": sample_as_of.isoformat(),
        "members": [
            {"scope_id": scope_id, "values": raw_samples[scope_id].tolist()}
            for scope_id in ordered_members
        ],
    }
    sample_basis_sha256 = content_hash(
        to_canonical_bytes(sample_basis_payload, spec=CanonSpec(forbid_floats=False)),
        prefix=True,
    )
    subgroup_means["sample_basis"] = {
        "as_of": as_of.isoformat(),
        "sample_as_of": sample_as_of.isoformat(),
        "scope_ids": ordered_members,
        "sample_counts": {
            scope_id: int(member_samples[scope_id].size) for scope_id in ordered_members
        },
        "sha256": sample_basis_sha256,
    }
    return targets


__all__ = ["register_distributional_targets", "register_entity_distributional_targets"]
