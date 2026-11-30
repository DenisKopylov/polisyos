"""B200 actual producer-to-CAS-to-fresh-consumer integration witness."""

from __future__ import annotations

from statistics import mean
from typing import TYPE_CHECKING

import pytest

from polisyos.core.artifacts import (
    FileSystemCAS,
    artifact_manifest_profile_sha256,
    ensure_ir_artifact_store,
)
from polisyos.foundry.agent_sim.world import SyntheticWorldDGP, WorldFamily
from polisyos.foundry.uncertainty import (
    persist_synthetic_gaussian_location_estimates,
)
from polisyos.foundry.uncertainty.aggregator import (
    aggregate_envelopes,
    load_aggregated_envelope_fresh,
    persist_aggregated_envelope,
)
from polisyos.foundry.uncertainty.config import PropagationConfig
from polisyos.foundry.uncertainty.covariance import extract_std
from polisyos.foundry.uncertainty.dispatcher import PropagationDispatcher
from polisyos.ir.analytics.uncertainty import (
    CertificateKind,
    DistributionFamily,
    IntervalSemantics,
    PropagationMethod,
    UncertaintyEnvelope,
    UncertaintySource,
    load_uncertainty_envelope,
    persist_uncertainty_envelope,
)
from polisyos.ir.artifacts import (
    ArtifactStore,
    InputRef,
    get_json_artifact,
    put_json_artifact,
)
from polisyos.ir.model_layer.canon import CanonSpec
from polisyos.ir.registry.refs import ArtifactRefModel

if TYPE_CHECKING:
    from pathlib import Path

    from polisyos.ir.registry.refs import UncertaintyEnvelopeRef


pytestmark = pytest.mark.integration


def _ir_store(tmp_path: Path) -> ArtifactStore:
    """Return a Core filesystem CAS through its supported IR bridge."""
    return ensure_ir_artifact_store(FileSystemCAS(tmp_path))


def _persist_dispatched_envelope(
    store: ArtifactStore,
    *,
    source_label: str,
) -> UncertaintyEnvelopeRef:
    source = ArtifactRefModel.model_validate(
        put_json_artifact(
            store,
            {"fixture": source_label},
            kind="research.controlled_uncertainty_source",
            schema_name="research.ControlledUncertaintySource",
            schema_version="0.1",
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
    )
    seed = UncertaintyEnvelope(
        point_estimate=10.0,
        confidence_interval=(8.04, 11.96),
        confidence_level=0.95,
        distribution_family=DistributionFamily.NORMAL,
        source=UncertaintySource.CALIBRATION,
        propagation_method=PropagationMethod.ANALYTICAL,
        interval_semantics=IntervalSemantics.CONFIDENCE_INTERVAL,
        gate_eligible=True,
        metadata={
            "envelope_id": "sha256:" + "d" * 64,
            "independence": True,
            "unit": "index_points",
        },
    )
    seed_ref = persist_uncertainty_envelope(
        store,
        seed,
        inputs=[
            InputRef(
                artifact_id=source.artifact_id,
                role="measurement_source",
                manifest_profile_sha256=source.manifest_profile_sha256,
            )
        ],
        return_selected_profile=True,
    )
    seed_payload = load_uncertainty_envelope(store, seed_ref)
    produced = PropagationDispatcher(PropagationConfig(preferred_method="analytical")).propagate(
        simulation_fn=lambda **params: {"estimate": params["measurement"]},
        nominal_params={"measurement": seed_payload.point_estimate},
        input_envelopes={"measurement": seed_payload},
        output_metric_ids=["estimate"],
        is_jax_differentiable=True,
        weights={"measurement": 1.0},
    )
    assert len(produced) == 1
    result = produced[0]
    assert result.method_used is PropagationMethod.ANALYTICAL
    assert result.envelope.point_estimate == seed_payload.point_estimate
    return persist_uncertainty_envelope(
        store,
        result.envelope,
        inputs=[
            InputRef(
                artifact_id=seed_ref.artifact_id,
                role="propagation_input",
                manifest_profile_sha256=seed_ref.manifest_profile_sha256,
            )
        ],
        return_selected_profile=True,
    )


def test_real_dispatcher_source_views_are_persisted_aggregated_and_fresh_read(
    tmp_path: Path,
) -> None:
    producer = _ir_store(tmp_path)
    left = _persist_dispatched_envelope(producer, source_label="source-a")
    right = _persist_dispatched_envelope(producer, source_label="source-b")

    assert left.artifact_id == right.artifact_id
    assert left.manifest_profile_sha256 != right.manifest_profile_sha256
    left_envelope = load_uncertainty_envelope(producer, left)
    right_envelope = load_uncertainty_envelope(producer, right)
    assert left_envelope.metadata == right_envelope.metadata
    assert left_envelope.metadata.get("unit") is None

    # Keeping the producer's sha-shaped composition origins must not restore narrowing.
    assert left_envelope.composition_provenance is not None
    assert "sha256:" + "d" * 64 in left_envelope.composition_provenance.origin_envelope_ids
    direct = aggregate_envelopes(
        (left_envelope, right_envelope),
        method="precision_weighted",
    )
    assert direct.interval_semantics is IntervalSemantics.DETERMINISTIC_BOUNDS
    assert direct.confidence_level is None
    assert direct.gate_eligible is False
    assert direct.metadata["duplicate_source_count"] == 0

    combined_ref = persist_aggregated_envelope(
        producer,
        (left, right),
        method="precision_weighted",
    )
    fresh = _ir_store(tmp_path)
    combined = load_aggregated_envelope_fresh(
        fresh,
        combined_ref,
        source_refs=(left, right),
        method="precision_weighted",
    )

    assert combined.metadata["input_envelope_view_count"] == 2
    assert combined.metadata["unique_selected_view_count"] == 2
    assert combined.metadata["relation_status"] == "not_established"
    assert combined.metadata["common_estimand_status"] == "not_established"
    assert combined.metadata["unit_binding_status"] == "not_established"
    assert combined.metadata["effective_information_count"] is None
    assert combined.metadata["common_estimand_status"] == "not_established"
    assert combined.metadata["common_subject_status"] == "not_established"
    assert combined.metadata["unit_binding_status"] == "not_established"
    assert combined.metadata["aggregation_context_assumption"].startswith(
        "candidate_only_conditional_hull:"
    )
    source_intervals = (left_envelope.confidence_interval, right_envelope.confidence_interval)
    source_hull = (
        min(interval[0] for interval in source_intervals),
        max(interval[1] for interval in source_intervals),
    )
    assert combined.confidence_interval == source_hull
    # The analytical producer casts covariance to JAX float32 before recomputing
    # the interval. Half an ULP in the [8, 16) float32 binade is 2**-21;
    # this nominal check is separate from the exact source-hull assertion above.
    assert combined.confidence_interval == pytest.approx(
        (8.04, 11.96),
        rel=0.0,
        abs=2.0**-21,
    )
    assert combined.interval_semantics is IntervalSemantics.DETERMINISTIC_BOUNDS
    assert combined.confidence_level is None
    assert combined.gate_eligible is False
    manifest = fresh.get_manifest(combined_ref)
    assert len(manifest.inputs) == 2
    assert tuple(item.role for item in manifest.inputs) == (
        "source_uncertainty_envelope",
        "source_uncertainty_envelope",
    )
    assert all(item.manifest_profile_sha256 for item in manifest.inputs)
    assert artifact_manifest_profile_sha256(manifest) == combined_ref.manifest_profile_sha256


def _write_census_estimates(
    store: ArtifactStore,
    *,
    seed: int = 47,
) -> tuple[UncertaintyEnvelopeRef, ...]:
    return persist_synthetic_gaussian_location_estimates(
        store,
        SyntheticWorldDGP(
            world_id="gaussian-location-census",
            family=WorldFamily.CROSS_SECTIONAL,
            n_units=16,
            n_features=2,
            seed=seed,
        ),
        feature_index=0,
        confidence_level=0.8,
        observation_count=4,
    )


def test_source_bound_gaussian_census_precision_and_repeat_survive_fresh_read(
    tmp_path: Path,
) -> None:
    """Actual owner rows narrow one estimand, and repeated views retain one estimate."""
    store = _ir_store(tmp_path)
    inputs = _write_census_estimates(store)
    assert len(inputs) == 4
    four = persist_aggregated_envelope(store, inputs, method="precision_weighted")
    one = persist_aggregated_envelope(store, (inputs[0],), method="precision_weighted")
    duplicates = (inputs[0],) * 4
    repeated = persist_aggregated_envelope(store, duplicates, method="precision_weighted")

    fresh = _ir_store(tmp_path)
    observations = [load_uncertainty_envelope(fresh, ref) for ref in inputs]
    distinct = load_aggregated_envelope_fresh(
        fresh, four, source_refs=inputs, method="precision_weighted"
    )
    single = load_aggregated_envelope_fresh(
        fresh, one, source_refs=(inputs[0],), method="precision_weighted"
    )
    duplicate = load_aggregated_envelope_fresh(
        fresh, repeated, source_refs=duplicates, method="precision_weighted"
    )

    assert distinct.point_estimate == pytest.approx(
        mean(float(value.point_estimate) for value in observations), rel=0.0, abs=1e-12
    )
    assert extract_std(distinct) == pytest.approx(0.5, rel=0.0, abs=1e-12)
    assert distinct.metadata["combined_std"] == 0.5
    assert distinct.metadata["effective_information_count"] == 4
    assert distinct.metadata["relation_status"] == "recomputed"
    assert distinct.metadata["common_estimand_status"] == "recomputed"
    assert distinct.metadata["unit_binding_status"] == "recomputed"
    assert distinct.metadata["estimand"] == "dgp_feature_mean:feature_0"
    assert distinct.metadata["subject"] == "synthetic_world:gaussian-location-census"
    assert distinct.metadata["unit"] == "dimensionless"
    assert distinct.composition_provenance is not None
    assert distinct.composition_provenance.certificate_kind is CertificateKind.EXACT
    assert distinct.composition_provenance.certificate_radius is None
    assert distinct.composition_provenance.confidence_level is None
    assert distinct.composition_provenance.operator_history[-1].assumptions == (
        "selected_synthetic_iid_gaussian_unit_variance",
        "no_prior",
    )
    assert distinct.gate_eligible is False
    assert distinct.confidence_level == 0.8
    assert distinct.interval_semantics is IntervalSemantics.CONFIDENCE_INTERVAL
    assert extract_std(single) == extract_std(duplicate) == 1.0
    assert single.confidence_level == duplicate.confidence_level == 0.8
    assert single.interval_semantics is duplicate.interval_semantics is distinct.interval_semantics
    assert single.metadata["effective_information_count"] == 1
    assert duplicate.metadata["effective_information_count"] == 1
    assert duplicate.metadata["repeated_selected_view_count"] == 3
    assert duplicate.confidence_interval == single.confidence_interval
    assert duplicate.gate_eligible is False


@pytest.mark.parametrize(
    "change", ["shared_prior", "missing_basis", "different_cohort", "incomplete_cohort"]
)
def test_gaussian_census_precision_withholds_unproved_relation(
    tmp_path: Path,
    change: str,
) -> None:
    """Withhold narrowing for prior-linked, missing or different cohort evidence."""
    store = _ir_store(tmp_path)
    inputs = _write_census_estimates(store)
    original = inputs[-1]
    if change == "incomplete_cohort":
        unproved_views = inputs[:-1]
    elif change == "different_cohort":
        unproved = _write_census_estimates(store, seed=3)[3]
        unproved_views = (*inputs[:-1], unproved)
    elif change == "shared_prior":
        prior_ref = ArtifactRefModel.from_selected_write(
            put_json_artifact(
                store,
                {"family": "normal", "mean": 0.0, "std": 5.0},
                kind="research.controlled_gaussian_prior",
                schema_name="research.ControlledGaussianPrior",
                schema_version="1.0",
                canon_spec=CanonSpec(forbid_floats=False),
                return_selected_profile=True,
            )
        )
        prior = InputRef(
            artifact_id=prior_ref.artifact_id,
            role="prior",
            manifest_profile_sha256=prior_ref.manifest_profile_sha256,
        )
        unproved_views = tuple(
            persist_uncertainty_envelope(
                store,
                load_uncertainty_envelope(store, ref),
                inputs=(*store.get_manifest(ref).inputs, prior),
            )
            for ref in inputs
        )
        assert [ref.artifact_id for ref in unproved_views] == [ref.artifact_id for ref in inputs]
        assert all(left != right for left, right in zip(unproved_views, inputs, strict=True))
    else:
        payload = load_uncertainty_envelope(store, original)
        unproved = persist_uncertainty_envelope(store, payload)
        assert unproved.artifact_id == original.artifact_id
        assert unproved.manifest_profile_sha256 != original.manifest_profile_sha256
        unproved_views = (*inputs[:-1], unproved)

    aggregate = persist_aggregated_envelope(store, unproved_views, method="precision_weighted")
    fresh = _ir_store(tmp_path)
    result = load_aggregated_envelope_fresh(
        fresh, aggregate, source_refs=unproved_views, method="precision_weighted"
    )
    assert result.interval_semantics is IntervalSemantics.DETERMINISTIC_BOUNDS
    assert result.metadata["unique_selected_view_count"] == len(unproved_views)
    assert result.metadata["relation_status"] == "not_established"
    assert result.metadata["effective_information_count"] is None
    assert "combined_std" not in result.metadata
    assert result.gate_eligible is False


def test_gaussian_census_rejects_a_changed_membership_with_original_source(
    tmp_path: Path,
) -> None:
    """An unchanged source edge cannot validate an envelope relabelled as another unit."""
    store = _ir_store(tmp_path)
    inputs = _write_census_estimates(store)
    aggregate = persist_aggregated_envelope(store, inputs, method="precision_weighted")
    original = inputs[-1]
    payload = load_uncertainty_envelope(store, original)
    relabelled = persist_uncertainty_envelope(
        store,
        payload.model_copy(
            update={"metadata": {**payload.metadata, "synthetic_observation_unit": 0}}
        ),
        inputs=store.get_manifest(original).inputs,
    )
    fresh = _ir_store(tmp_path)
    with pytest.raises(ValueError, match="synthetic_gaussian_location_estimate_does_not_recompute"):
        persist_aggregated_envelope(fresh, (*inputs[:-1], relabelled), method="precision_weighted")
    assert (
        load_aggregated_envelope_fresh(
            fresh, aggregate, source_refs=inputs, method="precision_weighted"
        ).metadata["combined_std"]
        == 0.5
    )


def test_gaussian_census_rejects_a_new_source_view_with_wrong_digest(tmp_path: Path) -> None:
    """A new well-formed, content-addressed source still needs actual observations."""
    store = _ir_store(tmp_path)
    inputs = _write_census_estimates(store)
    source_edge = store.get_manifest(inputs[0]).inputs[0]
    source_ref = ArtifactRefModel(
        artifact_id=source_edge.artifact_id,
        kind="foundry.synthetic_gaussian_location_source",
        media_type="application/json",
        manifest_profile_sha256=source_edge.manifest_profile_sha256,
    )
    source = get_json_artifact(store, source_ref)
    assert isinstance(source, dict)
    changed_ref = ArtifactRefModel.from_selected_write(
        put_json_artifact(
            store,
            {**source, "observed_sha256": "sha256:" + "0" * 64},
            kind=source_ref.kind,
            schema_name=source_ref.kind,
            schema_version="1.0",
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
    )
    changed_edge = InputRef(
        artifact_id=changed_ref.artifact_id,
        role=source_edge.role,
        manifest_profile_sha256=changed_ref.manifest_profile_sha256,
    )
    changed_views = tuple(
        persist_uncertainty_envelope(
            store, load_uncertainty_envelope(store, ref), inputs=(changed_edge,)
        )
        for ref in inputs
    )
    assert tuple(ref.artifact_id for ref in changed_views) == tuple(
        ref.artifact_id for ref in inputs
    )
    fresh = _ir_store(tmp_path)
    with pytest.raises(ValueError, match="synthetic_gaussian_location_source_does_not_recompute"):
        persist_aggregated_envelope(fresh, changed_views, method="precision_weighted")


def test_unbound_singleton_preserves_existing_arbitrary_source_metadata(tmp_path: Path) -> None:
    """A generic historical producer's metadata stays independent of the new verifier."""
    store = _ir_store(tmp_path)
    payload = UncertaintyEnvelope(
        point_estimate=1.0,
        confidence_interval=(0.0, 2.0),
        source=UncertaintySource.MANUAL,
        metadata={"relation_scope": "existing_producer_specific_audit_scope"},
    )
    original = persist_uncertainty_envelope(store, payload)
    selected = persist_aggregated_envelope(store, (original,), method="precision_weighted")
    read = load_aggregated_envelope_fresh(
        _ir_store(tmp_path), selected, source_refs=(original,), method="precision_weighted"
    )
    assert read.metadata["relation_scope"] == "existing_producer_specific_audit_scope"
    assert read.metadata["relation_status"] == "not_established"
