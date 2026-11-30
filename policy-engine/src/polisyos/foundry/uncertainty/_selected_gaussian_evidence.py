"""Replay independent Gaussian locations from one selected synthetic-world cohort."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from polisyos.core.artifacts import read_core_manifest_profile
from polisyos.ir import (
    CanonSpec,
    DistributionFamily,
    InputRef,
    IntervalSemantics,
    PropagationMethod,
    UncertaintyEnvelope,
    UncertaintySource,
    get_json_artifact,
    persist_uncertainty_envelope,
    put_json_artifact,
)
from polisyos.ir.registry import ArtifactRefModel

from .protocol import gaussian_uncertainty_envelope

if TYPE_CHECKING:
    from polisyos.foundry.agent_sim.world import SyntheticWorldDGP
    from polisyos.ir import ArtifactStore
    from polisyos.ir.registry import UncertaintyEnvelopeRef


_SOURCE_KIND = "foundry.synthetic_gaussian_location_source"
_SOURCE_VERSION = "1.0"
_SOURCE_ROLE = "synthetic_gaussian_observations"
_UNIT_KEY = "synthetic_observation_unit"


class _GaussianLocationSource(BaseModel):
    """Store the selected data law and the exact replay digest of its observations."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["1.0"] = "1.0"
    world_spec: dict[str, object]
    feature_index: Annotated[int, Field(strict=True, ge=0)]
    observation_count: Annotated[int, Field(strict=True, ge=1)]
    confidence_level: Annotated[float, Field(strict=True, gt=0.0, lt=1.0)]
    observed_sha256: Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]


def _replay_observations(
    world_spec: dict[str, object],
    feature_index: int,
) -> tuple[tuple[float, ...], str]:
    # The cross-sectional owner draws the full feature matrix from IID
    # standard normals before any treatment or outcome logic. A census with
    # untouched observations preserves these units and the variance exactly.
    from polisyos.foundry.agent_sim.world import (
        MeasurementErrorKind,
        MissingnessMechanism,
        SamplingDesignKind,
        SyntheticWorld,
        SyntheticWorldDGP,
        SyntheticWorldSample,
        WorldFamily,
    )

    spec = SyntheticWorldDGP.model_validate(world_spec)
    if (
        spec.family is not WorldFamily.CROSS_SECTIONAL
        or spec.world_spec_version != "1.0.0"
        or spec.sampling.kind is not SamplingDesignKind.CENSUS
        or spec.measurement.kind is not MeasurementErrorKind.NONE
        or spec.missingness.mechanism is not MissingnessMechanism.NONE
        or spec.n_units > 512
        or spec.n_features > 16
        or type(feature_index) is not int
        or not 0 <= feature_index < spec.n_features
    ):
        raise ValueError("synthetic_gaussian_location_source_profile_unsupported")

    world = SyntheticWorld.from_spec(spec)
    sample = world.sample(split="all")
    if not isinstance(sample, SyntheticWorldSample):
        raise TypeError("synthetic_gaussian_location_sample_type_mismatch")
    unit_ids = sample.columns["unit_id"]
    values = tuple(float(value) for value in sample.columns[f"feature_{feature_index}"])
    observed_hash = world.artifact(split="all").observed_hash
    if (
        unit_ids.dtype.kind not in {"i", "u"}
        or tuple(unit_ids.tolist()) != tuple(range(spec.n_units))
        or len(values) != spec.n_units
        or not all(map(math.isfinite, values))
        or observed_hash is None
    ):
        raise ValueError("synthetic_gaussian_location_observation_roster_mismatch")
    return values, observed_hash


def _estimate(
    source: _GaussianLocationSource,
    *,
    unit_id: int,
    value: float,
) -> UncertaintyEnvelope:
    """Estimate a shared location from one observed row without applying a prior."""
    envelope = gaussian_uncertainty_envelope(
        point_estimate=value,
        std=1.0,
        confidence_level=source.confidence_level,
        source=UncertaintySource.CALIBRATION,
        propagation_method=PropagationMethod.ANALYTICAL,
        interval_semantics=IntervalSemantics.CONFIDENCE_INTERVAL,
        gate_eligible=False,
        metadata={
            _UNIT_KEY: unit_id,
            "estimand": f"dgp_feature_mean:feature_{source.feature_index}",
            "subject": f"synthetic_world:{source.world_spec['world_id']}",
            "unit": "dimensionless",
        },
    )
    return UncertaintyEnvelope.model_validate(
        {
            **envelope.model_dump(mode="python", round_trip=True),
            "distribution_payload": {
                "carrier_type": "parametric_fit",
                "family": DistributionFamily.NORMAL,
                "parameters": {"mean": float(envelope.point_estimate), "std": 1.0},
            },
            "sample_size": 1,
        }
    )


def persist_synthetic_gaussian_location_estimates(
    store: ArtifactStore,
    spec: SyntheticWorldDGP,
    *,
    feature_index: int,
    confidence_level: float,
    observation_count: int | None = None,
) -> tuple[UncertaintyEnvelopeRef, ...]:
    """Write the complete selected prefix of a bounded Gaussian census.

    Args:
        store: Selected-profile CAS for the owner source and its estimates.
        spec: Versioned cross-sectional synthetic world with untouched features.
        feature_index: Position in the owner's standard normal feature matrix.
        confidence_level: Common confidence level for the Gaussian estimates.
        observation_count: Prefix length in owner order, or the full census.

    Returns:
        Exact non-gating envelope views in the world owner's observation order.
    """
    world_spec = spec.model_dump(mode="json")
    size = world_spec.get("n_units")
    count = size if observation_count is None else observation_count
    if type(size) is not int or type(count) is not int or not 1 <= count <= size:
        raise ValueError("synthetic_gaussian_location_observation_count_invalid")
    values, observed_hash = _replay_observations(world_spec, feature_index)
    source = _GaussianLocationSource(
        world_spec=world_spec,
        feature_index=feature_index,
        observation_count=count,
        confidence_level=confidence_level,
        observed_sha256=observed_hash,
    )
    estimates = tuple(
        _estimate(source, unit_id=unit_id, value=value)
        for unit_id, value in enumerate(values[:count])
    )
    source_ref = ArtifactRefModel.from_selected_write(
        put_json_artifact(
            store,
            source.model_dump(mode="json"),
            kind=_SOURCE_KIND,
            schema_name=_SOURCE_KIND,
            schema_version=_SOURCE_VERSION,
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
    )
    source_edge = InputRef(
        artifact_id=source_ref.artifact_id,
        role=_SOURCE_ROLE,
        manifest_profile_sha256=source_ref.manifest_profile_sha256,
    )
    return tuple(
        persist_uncertainty_envelope(store, estimate, inputs=(source_edge,))
        for estimate in estimates
    )


def reconcile_gaussian_location_evidence(
    store: ArtifactStore,
    views: tuple[tuple[UncertaintyEnvelope, list[InputRef]], ...],
) -> float | None:
    """Recompute a single prior-free source and each exact, disjoint estimate."""
    # Only the complete single-edge source profile is eligible. An attached
    # prior, other source, missing edge or unprofiled evidence cannot qualify.
    edges: list[InputRef] = []
    for _, inputs in views:
        if (
            len(inputs) != 1
            or inputs[0].role != _SOURCE_ROLE
            or inputs[0].manifest_profile_sha256 is None
        ):
            return None
        edges.append(inputs[0])
    source_edge = edges[0]
    if any(edge != source_edge for edge in edges[1:]):
        return None
    source_ref = ArtifactRefModel(
        artifact_id=source_edge.artifact_id,
        kind=_SOURCE_KIND,
        media_type="application/json",
        manifest_profile_sha256=source_edge.manifest_profile_sha256,
    )
    manifest, _ = read_core_manifest_profile(store, source_ref)
    schema = manifest.artifact_schema
    if (
        manifest.kind != _SOURCE_KIND
        or manifest.media_type != "application/json"
        or schema is None
        or (schema.name, schema.version) != (_SOURCE_KIND, _SOURCE_VERSION)
        or manifest.inputs
    ):
        raise ValueError("synthetic_gaussian_location_source_manifest_mismatch")
    source = _GaussianLocationSource.model_validate(get_json_artifact(store, source_ref))
    values, observed_hash = _replay_observations(source.world_spec, source.feature_index)
    if source.observed_sha256 != observed_hash or source.observation_count > len(values):
        raise ValueError("synthetic_gaussian_location_source_does_not_recompute")

    seen_units: set[int] = set()
    for envelope, _ in views:
        unit_id = envelope.metadata.get(_UNIT_KEY)
        if (
            type(unit_id) is not int
            or not 0 <= unit_id < source.observation_count
            or envelope != _estimate(source, unit_id=unit_id, value=values[unit_id])
        ):
            raise ValueError("synthetic_gaussian_location_estimate_does_not_recompute")
        if unit_id in seen_units:
            return None
        seen_units.add(unit_id)
    # A single estimate can be read independently. Confidence for a combined
    # estimate belongs only to the source's full declared prefix.
    if len(seen_units) > 1 and len(seen_units) != source.observation_count:
        return None
    return source.confidence_level
