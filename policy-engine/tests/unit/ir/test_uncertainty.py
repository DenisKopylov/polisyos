from __future__ import annotations

import math
from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError

from polisyos.core.artifacts import ensure_ir_artifact_store as _ensure_ir_artifact_store
from polisyos.core.artifacts.ids import ArtifactID as CoreArtifactID
from polisyos.core.artifacts.manifest import CanonInfo as CoreCanonInfo
from polisyos.core.artifacts.manifest import SchemaInfo as CoreSchemaInfo
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.artifacts.write_contract import ArtifactWriteOptions
from polisyos.ir.analytics.uncertainty import (
    CertificateKind,
    ComposedFlavour,
    DistributionFamily,
    EnvelopeCombinationMethod,
    ExactnessKind,
    IntervalSemantics,
    MethodOutputBindingIdentity,
    MixtureComponent,
    MixtureDistributionCarrier,
    NumericPolicySpec,
    NumericToleranceMode,
    ParametricFitCarrier,
    PosteriorSamplesCarrier,
    PropagationMethod,
    PullBackNotRepresentableError,
    QuantileSummaryCarrier,
    UncertaintyCompatibilityError,
    UncertaintyEnvelope,
    UncertaintyJoinHandoff,
    UncertaintyJoinSource,
    UncertaintySource,
    _normalized_artifact_reference,
    combine_envelopes,
    compress_envelope,
    envelope_meets_trust_policy,
    join_envelopes,
    load_uncertainty_envelope,
    persist_uncertainty_envelope,
    prepare_uncertainty_join,
    pull_back_envelope,
    push_forward_envelope,
)
from polisyos.ir.artifacts.contracts import ArtifactSelector
from polisyos.ir.kernel.trust import TrustPolicySpec
from polisyos.ir.model_layer.canon import CanonSpec, to_canonical_bytes
from polisyos.ir.registry.refs import ArtifactRefModel, UncertaintyEnvelopeRef

if TYPE_CHECKING:
    from pathlib import Path


def test_uncertainty_envelope_basic_creation() -> None:
    env = UncertaintyEnvelope(
        point_estimate=2.35,
        confidence_interval=(1.92, 2.78),
        source=UncertaintySource.CALIBRATION,
        distribution_family=DistributionFamily.NORMAL,
        propagation_method=PropagationMethod.DELTA_METHOD,
    )
    assert env.schema_version == UncertaintyEnvelope.SCHEMA_VERSION == "1.1"
    assert env.confidence_level == 0.95
    assert env.interval_semantics == IntervalSemantics.CONFIDENCE_INTERVAL
    assert env.ci_width == pytest.approx(0.86)


def test_uncertainty_envelope_rejects_invalid_ci() -> None:
    with pytest.raises(ValidationError):
        UncertaintyEnvelope(
            point_estimate=2.0,
            confidence_interval=(3.0, 1.0),
            source=UncertaintySource.TRUST,
            confidence_level=None,
            interval_semantics=IntervalSemantics.DETERMINISTIC_BOUNDS,
        )


def test_uncertainty_envelope_requires_confidence_level_for_statistical_interval() -> None:
    with pytest.raises(ValidationError):
        UncertaintyEnvelope(
            point_estimate=0.4,
            confidence_interval=(0.2, 0.6),
            source=UncertaintySource.CALIBRATION,
            confidence_level=None,
            interval_semantics=IntervalSemantics.CONFIDENCE_INTERVAL,
        )


def test_uncertainty_envelope_heuristic_gate_constraints() -> None:
    with pytest.raises(ValidationError):
        UncertaintyEnvelope(
            point_estimate=0.7,
            confidence_interval=(0.6, 0.8),
            source=UncertaintySource.CONFLICT_RESOLUTION,
            confidence_level=None,
            interval_semantics=IntervalSemantics.HEURISTIC_RANGE,
            is_heuristic_ci=True,
            gate_eligible=True,
        )


def test_uncertainty_envelope_relative_uncertainty_near_zero() -> None:
    env = UncertaintyEnvelope(
        point_estimate=1e-16,
        confidence_interval=(-0.1, 0.1),
        source=UncertaintySource.MANUAL,
        confidence_level=None,
        interval_semantics=IntervalSemantics.DETERMINISTIC_BOUNDS,
    )
    assert env.relative_uncertainty is None


def test_uncertainty_envelope_cas_roundtrip(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path)
    env = UncertaintyEnvelope(
        point_estimate=42.0,
        confidence_interval=(40.0, 44.0),
        source=UncertaintySource.TRUST,
        confidence_level=None,
        interval_semantics=IntervalSemantics.DETERMINISTIC_BOUNDS,
        metadata={"trust_policy_id": "strict"},
    )

    ref_1 = persist_uncertainty_envelope(_ensure_ir_artifact_store(store), env)
    ref_2 = persist_uncertainty_envelope(_ensure_ir_artifact_store(store), env)
    loaded = load_uncertainty_envelope(_ensure_ir_artifact_store(store), ref_1)

    assert ref_1.kind == "ir.uncertainty_envelope"
    assert ref_1.artifact_id == ref_2.artifact_id
    assert loaded == env


def test_uncertainty_loader_preserves_selected_manifest_profile(tmp_path: Path) -> None:
    root = tmp_path / "cas"
    producer = FileSystemCAS(root)
    env = UncertaintyEnvelope(
        point_estimate=42.0,
        confidence_interval=(40.0, 44.0),
        source=UncertaintySource.TRUST,
        confidence_level=None,
        interval_semantics=IntervalSemantics.DETERMINISTIC_BOUNDS,
    )
    kind = "ir.uncertainty_envelope"
    raw = to_canonical_bytes(
        env.model_dump(mode="python", round_trip=True),
        CanonSpec(forbid_floats=False),
    )
    default_ref = producer.put_bytes(
        raw,
        ArtifactWriteOptions(
            kind=kind,
            media_type="application/json",
            schema=CoreSchemaInfo(name=kind, version="1.1"),
            canon=CoreCanonInfo(forbid_floats=True),
        ),
    )
    selected_ref = producer.put_bytes(
        raw,
        ArtifactWriteOptions(
            kind=kind,
            media_type="application/json",
            schema=CoreSchemaInfo(name=kind, version="1.1"),
            canon=CoreCanonInfo(forbid_floats=False),
        ),
    )
    assert selected_ref.artifact_id == default_ref.artifact_id
    assert selected_ref.manifest_profile_sha256 is not None

    typed_ref = UncertaintyEnvelopeRef.model_validate(selected_ref.model_dump(mode="json"))
    fresh_reader = _ensure_ir_artifact_store(FileSystemCAS(root))

    assert load_uncertainty_envelope(fresh_reader, typed_ref) == env


def test_uncertainty_reference_accepts_core_scalar_id_and_rejects_arbitrary_root(
    tmp_path: Path,
) -> None:
    root = tmp_path / "cas"
    ref = FileSystemCAS(root).put_bytes(
        b"{}",
        ArtifactWriteOptions(kind="foundry.simulation_result", media_type="application/json"),
    )
    reader = _ensure_ir_artifact_store(FileSystemCAS(root))

    class ManifestReader:
        def __init__(self) -> None:
            self.reads: list[ArtifactSelector] = []

        def get_manifest(self, artifact_id: ArtifactSelector) -> object:
            self.reads.append(artifact_id)
            return reader.get_manifest(artifact_id)

    artifact_id = str(ref.artifact_id)
    store = ManifestReader()

    normalized = _normalized_artifact_reference(store, CoreArtifactID(artifact_id))

    assert normalized == {
        "artifact_id": artifact_id,
        "kind": "foundry.simulation_result",
        "media_type": "application/json",
    }
    assert len(store.reads) == 1

    class CoreIDWithClassView(CoreArtifactID):
        @property
        def __class__(self) -> type:
            raise AssertionError("Scalar selectors use their actual types")

    assert _normalized_artifact_reference(store, CoreIDWithClassView(artifact_id)) == normalized
    assert len(store.reads) == 2

    class RootOnlySelector:
        @property
        def root(self) -> str:
            return artifact_id

        def __str__(self) -> str:
            return self.root

    with pytest.raises((TypeError, ValueError)):
        _normalized_artifact_reference(store, RootOnlySelector())
    assert len(store.reads) == 2


def test_numeric_policy_canonicalizes_bounded_floats() -> None:
    env = UncertaintyEnvelope(
        numeric_policy=NumericPolicySpec(
            mode=NumericToleranceMode.HYBRID,
            decimal_places=6,
            absolute_tolerance=1e-6,
        ),
        point_estimate=1.23456789,
        confidence_interval=(-0.0000001, 2.34567891),
        source=UncertaintySource.CAUSAL,
        confidence_level=None,
        interval_semantics=IntervalSemantics.DETERMINISTIC_BOUNDS,
    )

    assert env.point_estimate == pytest.approx(1.234568)
    assert env.confidence_interval[0] == 0.0
    assert env.confidence_interval[1] == pytest.approx(2.345679)


def test_default_numeric_policy_preserves_tiny_normal_scale_through_roundtrip(
    tmp_path: Path,
) -> None:
    env = UncertaintyEnvelope(
        point_estimate=0.0,
        confidence_interval=(-2e-18, 2e-18),
        source=UncertaintySource.CALIBRATION,
        distribution_family=DistributionFamily.NORMAL,
        distribution_payload=ParametricFitCarrier(
            family=DistributionFamily.NORMAL,
            parameters={"mean": 0.0, "std": 1e-18},
        ),
    )

    assert env.numeric_policy.mode is NumericToleranceMode.DECIMAL_EXACT
    assert env.confidence_interval == (-2e-18, 2e-18)
    assert isinstance(env.distribution_payload, ParametricFitCarrier)
    assert env.distribution_payload.parameters["std"] == 1e-18

    store = _ensure_ir_artifact_store(FileSystemCAS(tmp_path))
    ref = persist_uncertainty_envelope(store, env)
    restored = load_uncertainty_envelope(_ensure_ir_artifact_store(FileSystemCAS(tmp_path)), ref)

    assert restored.numeric_policy.mode is NumericToleranceMode.DECIMAL_EXACT
    assert restored.confidence_interval == (-2e-18, 2e-18)
    assert isinstance(restored.distribution_payload, ParametricFitCarrier)
    assert restored.distribution_payload.parameters["std"] == 1e-18


@pytest.mark.parametrize(
    "distribution_payload",
    [
        PosteriorSamplesCarrier(samples=(0.1, 0.1000000000004)),
        QuantileSummaryCarrier(quantiles={"0.05": 0.1, "0.95": 0.1000000000004}),
        ParametricFitCarrier(
            family=DistributionFamily.NORMAL,
            parameters={"mean": 0.5, "std": 0.1},
            support=(0.1, 0.1000000000004),
        ),
        MixtureDistributionCarrier(
            components=(
                MixtureComponent(
                    weight=1.0 - 1e-13,
                    family=DistributionFamily.NORMAL,
                    parameters={"mean": 0.5, "std": 0.1},
                ),
                MixtureComponent(
                    weight=1e-13,
                    family=DistributionFamily.NORMAL,
                    parameters={"mean": 0.5, "std": 0.1},
                ),
            )
        ),
    ],
    ids=["posterior-samples", "quantiles", "parametric-support", "mixture-weight"],
)
def test_default_numeric_policy_preserves_non_gaussian_distribution_support(
    distribution_payload: object,
) -> None:
    env = UncertaintyEnvelope(
        point_estimate=0.5,
        confidence_interval=(0.0, 1.0),
        source=UncertaintySource.CALIBRATION,
        distribution_payload=distribution_payload,
    )

    assert env.numeric_policy.mode is NumericToleranceMode.DECIMAL_EXACT


def test_default_numeric_policy_preserves_parameter_differences_across_mixture_components() -> None:
    env = UncertaintyEnvelope(
        point_estimate=0.5000000000002,
        confidence_interval=(0.4, 0.6),
        source=UncertaintySource.CALIBRATION,
        distribution_payload=MixtureDistributionCarrier(
            components=(
                MixtureComponent(
                    weight=0.5,
                    family=DistributionFamily.NORMAL,
                    parameters={"mean": 0.5, "std": 0.1},
                ),
                MixtureComponent(
                    weight=0.5,
                    family=DistributionFamily.NORMAL,
                    parameters={"mean": 0.5000000000004, "std": 0.1},
                ),
            )
        ),
    )

    assert env.numeric_policy.mode is NumericToleranceMode.DECIMAL_EXACT
    assert isinstance(env.distribution_payload, MixtureDistributionCarrier)
    first, second = env.distribution_payload.components
    assert first.parameters["mean"] != second.parameters["mean"]


def test_default_numeric_policy_preserves_tiny_mixture_component_scales() -> None:
    env = UncertaintyEnvelope(
        point_estimate=0.5,
        confidence_interval=(0.4, 0.6),
        source=UncertaintySource.CALIBRATION,
        distribution_payload=MixtureDistributionCarrier(
            components=(
                MixtureComponent(
                    weight=0.5,
                    family=DistributionFamily.NORMAL,
                    parameters={"mean": 0.5, "std": 1e-13},
                ),
                MixtureComponent(
                    weight=0.5,
                    family=DistributionFamily.NORMAL,
                    parameters={"mean": 0.5, "std": 1e-13},
                ),
            )
        ),
    )

    assert env.numeric_policy.mode is NumericToleranceMode.DECIMAL_EXACT
    assert isinstance(env.distribution_payload, MixtureDistributionCarrier)
    assert all(
        component.parameters["std"] == 1e-13 for component in env.distribution_payload.components
    )


def test_default_numeric_policy_does_not_round_reversed_ci_into_a_point() -> None:
    with pytest.raises(ValidationError, match="confidence_interval lower"):
        UncertaintyEnvelope(
            point_estimate=0.25,
            confidence_interval=(0.2500000000004, 0.2500000000001),
            source=UncertaintySource.CALIBRATION,
        )


def test_combine_envelopes_conservative_union() -> None:
    left = UncertaintyEnvelope(
        point_estimate=1.0,
        confidence_interval=(0.8, 1.2),
        source=UncertaintySource.CAUSAL,
    )
    right = UncertaintyEnvelope(
        point_estimate=1.1,
        confidence_interval=(0.9, 1.3),
        source=UncertaintySource.BOOTSTRAP,
    )

    combined = combine_envelopes(
        [left, right],
        method=EnvelopeCombinationMethod.CONSERVATIVE_UNION,
    )

    assert combined.schema_version == UncertaintyEnvelope.SCHEMA_VERSION == "1.1"
    assert combined.source is UncertaintySource.ENSEMBLE
    assert combined.confidence_interval == (0.8, 1.3)
    assert combined.metadata["combination_method"] == "conservative_union"
    assert combined.composition_provenance is not None
    assert combined.composition_provenance.operator_history[-1].op == "compress"


def test_combine_envelopes_rejects_incompatible_interval_semantics() -> None:
    left = UncertaintyEnvelope(
        point_estimate=1.0,
        confidence_interval=(0.8, 1.2),
        source=UncertaintySource.CAUSAL,
    )
    right = UncertaintyEnvelope(
        point_estimate=1.1,
        confidence_interval=(0.9, 1.3),
        source=UncertaintySource.CAUSAL,
        confidence_level=None,
        interval_semantics=IntervalSemantics.DETERMINISTIC_BOUNDS,
    )

    with pytest.raises(UncertaintyCompatibilityError):
        combine_envelopes([left, right])


def test_distribution_carriers_validate_and_roundtrip(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path)
    env = UncertaintyEnvelope(
        point_estimate=0.4,
        confidence_interval=(0.2, 0.6),
        source=UncertaintySource.BOOTSTRAP,
        distribution_family=DistributionFamily.BOOTSTRAP,
        distribution_payload=PosteriorSamplesCarrier(samples=(0.2, 0.4, 0.6)),
    )
    quantiles = QuantileSummaryCarrier(quantiles={"0.05": 0.1, "0.95": 0.9})
    mixture = MixtureDistributionCarrier(
        components=(
            MixtureComponent(
                weight=0.6,
                family=DistributionFamily.NORMAL,
                parameters={"mu": 0.4, "sigma": 0.1},
            ),
            MixtureComponent(
                weight=0.4,
                family=DistributionFamily.NORMAL,
                parameters={"mu": 0.5, "sigma": 0.2},
            ),
        )
    )

    ref = persist_uncertainty_envelope(_ensure_ir_artifact_store(store), env)
    loaded = load_uncertainty_envelope(_ensure_ir_artifact_store(store), ref)

    assert loaded.distribution_payload == env.distribution_payload
    assert quantiles.quantiles["0.95"] == pytest.approx(0.9)
    assert len(mixture.components) == 2


def test_envelope_meets_trust_policy_uses_confidence_level() -> None:
    env = UncertaintyEnvelope(
        point_estimate=1.0,
        confidence_interval=(0.8, 1.2),
        source=UncertaintySource.TRUST,
        confidence_level=0.95,
    )
    strict = TrustPolicySpec(policy_id="strict", min_confidence=0.9)
    too_strict = TrustPolicySpec(policy_id="too_strict", min_confidence=0.99)

    assert envelope_meets_trust_policy(env, strict) is True
    assert envelope_meets_trust_policy(env, too_strict) is False


def test_join_envelopes_returns_limited_handoff_for_multiple_branches() -> None:
    left = UncertaintyEnvelope(
        point_estimate=1.0,
        confidence_interval=(0.8, 1.2),
        source=UncertaintySource.CAUSAL,
        distribution_payload=PosteriorSamplesCarrier(samples=(0.8, 1.0, 1.2)),
    )
    right = UncertaintyEnvelope(
        point_estimate=1.3,
        confidence_interval=(1.1, 1.6),
        source=UncertaintySource.BOOTSTRAP,
        propagation_method=PropagationMethod.MONTE_CARLO,
        distribution_payload=PosteriorSamplesCarrier(samples=(1.1, 1.3, 1.6)),
    )

    lineage = tuple(
        UncertaintyJoinSource(
            binding=MethodOutputBindingIdentity(
                producer_node_id=f"producer.{index}",
                producer_method_fqn=f"test.method.producer_{index}@1.0.0",
                producer_method_version="1.0.0",
                producer_abi_digest=f"abi-{index}",
                producer_output_slot_id="result",
                consumer_node_id="consumer.join",
                consumer_method_fqn="test.method.join@1.0.0",
                consumer_method_version="1.0.0",
                consumer_abi_digest="join-abi",
                consumer_input_slot_id=f"input_{index}",
            ),
            envelope_ref=UncertaintyEnvelopeRef(artifact_id=f"sha256:{index + 1:064x}"),
            envelope_schema_version="1.1",
            sample_size=envelope.sample_size,
        )
        for index, envelope in enumerate((left, right))
    )

    joined = join_envelopes((left, right), source_lineage=lineage)

    assert isinstance(joined, UncertaintyJoinHandoff)
    assert joined.status == "limited_unknown_dependence"
    assert joined.representation == "best_available_outer_hull"
    assert tuple(source.envelope_ref for source in joined.sources) == tuple(
        source.envelope_ref for source in lineage
    )
    assert "joint_uncertainty_record_missing" in joined.limitation_codes
    assert "source_envelope_refs_not_resolved" in joined.limitation_codes


def test_join_envelopes_requires_source_lineage_for_multiple_branches() -> None:
    left = UncertaintyEnvelope(
        point_estimate=1.0,
        confidence_interval=(0.8, 1.2),
        source=UncertaintySource.CAUSAL,
    )
    right = UncertaintyEnvelope(
        point_estimate=1.3,
        confidence_interval=(1.1, 1.6),
        source=UncertaintySource.BOOTSTRAP,
    )

    with pytest.raises(
        UncertaintyCompatibilityError,
        match="uncertainty_join_exact_source_lineage_required",
    ):
        join_envelopes((left, right))


def test_uncertainty_join_keeps_equal_sample_counts_limited_without_joint_record() -> None:
    def source(index: int) -> UncertaintyJoinSource:
        return UncertaintyJoinSource(
            binding=MethodOutputBindingIdentity(
                producer_node_id=f"producer.{index}",
                producer_method_fqn=f"test.method.producer_{index}@1.0.0",
                producer_method_version="1.0.0",
                producer_abi_digest=f"abi-{index}",
                producer_output_slot_id="result",
                consumer_node_id="consumer.join",
                consumer_method_fqn="test.method.join@1.0.0",
                consumer_method_version="1.0.0",
                consumer_abi_digest="join-abi",
                consumer_input_slot_id=f"input_{index}",
            ),
            envelope_ref=UncertaintyEnvelopeRef(artifact_id=f"sha256:{index + 1:064x}"),
            envelope_schema_version="1.1",
            sample_size=64,
        )

    handoff = prepare_uncertainty_join((source(0), source(1)))

    assert handoff.status == "limited_unknown_dependence"
    assert handoff.joint_record_ref is None
    assert handoff.shared_sample_ids == ()
    assert tuple(source.envelope_ref for source in handoff.sources) == (
        source(0).envelope_ref,
        source(1).envelope_ref,
    )
    assert "equal_sample_size_does_not_establish_dependence" in handoff.limitation_codes
    assert "joint_uncertainty_record_missing" in handoff.limitation_codes

    unresolved = prepare_uncertainty_join(
        (source(0), source(1)),
        joint_record_ref=ArtifactRefModel(
            artifact_id="sha256:" + "a" * 64,
            kind="ir.joint_uncertainty_record",
            media_type="application/json",
        ),
    )
    assert unresolved.status == "limited_unresolved_joint_record"
    assert "joint_uncertainty_record_not_resolved" in unresolved.limitation_codes
    with pytest.raises(ValidationError, match="uncertainty_join_joint_record_ref_kind_invalid"):
        prepare_uncertainty_join(
            (source(0), source(1)),
            joint_record_ref=UncertaintyEnvelopeRef(artifact_id="sha256:" + "b" * 64),
        )


def test_uncertainty_join_retains_shared_ids_without_granting_joint_status() -> None:
    def source(index: int, shock_ids: tuple[str, ...]) -> UncertaintyJoinSource:
        return UncertaintyJoinSource(
            binding=MethodOutputBindingIdentity(
                producer_node_id=f"producer.{index}",
                producer_method_fqn=f"test.method.producer_{index}@1.0.0",
                producer_method_version="1.0.0",
                producer_abi_digest=f"abi-{index}",
                producer_output_slot_id="result",
                consumer_node_id="consumer.join",
                consumer_method_fqn="test.method.join@1.0.0",
                consumer_method_version="1.0.0",
                consumer_abi_digest="join-abi",
                consumer_input_slot_id=f"input_{index}",
            ),
            envelope_ref=UncertaintyEnvelopeRef(artifact_id=f"sha256:{index + 1:064x}"),
            envelope_schema_version="1.1",
            sample_size=3,
            sample_ids=("draw-1", "draw-2", "draw-3"),
            sampling_run_ref="sha256:" + "f" * 64,
            shared_shock_ids=shock_ids,
        )

    handoff = prepare_uncertainty_join(
        (source(0, ("shock:common", "shock:left")), source(1, ("shock:common", "shock:right")))
    )

    assert handoff.shared_sample_ids == ("draw-1", "draw-2", "draw-3")
    assert handoff.shared_shock_ids == ("shock:common",)
    assert handoff.status == "limited_unknown_dependence"
    assert "joint_uncertainty_record_missing" in handoff.limitation_codes
    assert "source_envelope_refs_not_resolved" in handoff.limitation_codes


def test_push_forward_particles_preserves_law_object() -> None:
    env = UncertaintyEnvelope(
        point_estimate=2.0,
        confidence_interval=(1.0, 3.0),
        source=UncertaintySource.BOOTSTRAP,
        propagation_method=PropagationMethod.MONTE_CARLO,
        distribution_family=DistributionFamily.BOOTSTRAP,
        distribution_payload=PosteriorSamplesCarrier(samples=(1.0, 2.0, 3.0)),
        sample_size=3,
    )

    pushed = push_forward_envelope(lambda value: value * value, env, map_name="square")

    assert pushed.schema_version == UncertaintyEnvelope.SCHEMA_VERSION == "1.1"
    assert isinstance(pushed.distribution_payload, PosteriorSamplesCarrier)
    assert pushed.distribution_payload.samples == (1.0, 4.0, 9.0)
    assert pushed.composition_provenance is not None
    assert pushed.composition_provenance.certificate_kind == CertificateKind.KOLMOGOROV
    assert pushed.composition_provenance.operator_history[-1].op == "push_forward"
    assert pushed.composition_provenance.composed_flavour == ComposedFlavour.MONTE_CARLO


@pytest.mark.parametrize("absolute_tolerance", [1e-12, 0.0])
@pytest.mark.parametrize("scale_name", ["std", "sigma", "scale"])
def test_push_forward_gaussian_scale_is_independent_of_numeric_tolerance(
    tmp_path: Path,
    absolute_tolerance: float,
    scale_name: str,
) -> None:
    env = UncertaintyEnvelope(
        point_estimate=0.0,
        confidence_interval=(-2e-13, 2e-13),
        confidence_level=None,
        numeric_policy=NumericPolicySpec(
            mode=NumericToleranceMode.DECIMAL_EXACT,
            absolute_tolerance=absolute_tolerance,
        ),
        source=UncertaintySource.CALIBRATION,
        interval_semantics=IntervalSemantics.HEURISTIC_RANGE,
        distribution_family=DistributionFamily.NORMAL,
        distribution_payload=ParametricFitCarrier(
            family=DistributionFamily.NORMAL,
            parameters={"mean": 0.0, scale_name: 1e-13},
        ),
        is_heuristic_ci=True,
        gate_eligible=False,
        metadata={
            "std": 1e-13,
            "covariance_row": [1e-26, 5e-14],
            "covariance_params": ["x", "y"],
            "covariance_source": "calibration_report_projection_v2",
        },
    )
    input_particles = compress_envelope(env, target="particles").distribution_payload
    assert isinstance(input_particles, PosteriorSamplesCarrier)
    assert 1e-13 < max(input_particles.samples) < 1e-12

    pushed = push_forward_envelope(lambda value: 1e13 * value, env)
    store = FileSystemCAS(tmp_path)
    ref = persist_uncertainty_envelope(_ensure_ir_artifact_store(store), pushed)
    restored = load_uncertainty_envelope(_ensure_ir_artifact_store(FileSystemCAS(tmp_path)), ref)

    assert isinstance(restored.distribution_payload, ParametricFitCarrier)
    assert restored.distribution_payload.parameters["std"] == pytest.approx(1.0)
    assert restored.confidence_interval == pytest.approx((-2.0, 2.0))
    assert restored.numeric_policy.absolute_tolerance == absolute_tolerance
    assert restored.interval_semantics is IntervalSemantics.HEURISTIC_RANGE
    assert restored.confidence_level is None
    assert not envelope_meets_trust_policy(restored, TrustPolicySpec(policy_id="calibrated"))
    assert restored.metadata["dependency"] == "not_established"
    assert restored.metadata.keys().isdisjoint(
        {"std", "covariance_row", "covariance_params", "covariance_source"}
    )

    point_mass = push_forward_envelope(lambda _: 5.0, env)
    assert isinstance(point_mass.distribution_payload, ParametricFitCarrier)
    assert point_mass.distribution_payload.parameters == {"mean": 5.0, "std": 0.0}
    assert point_mass.confidence_interval == (5.0, 5.0)
    particles = compress_envelope(point_mass, target="particles")
    assert isinstance(particles.distribution_payload, PosteriorSamplesCarrier)
    assert set(particles.distribution_payload.samples) == {5.0}


def test_push_forward_zero_scale_requires_checked_resolution() -> None:
    std = 1e8
    env = UncertaintyEnvelope(
        point_estimate=0.0,
        confidence_interval=(-2.0 * std, 2.0 * std),
        source=UncertaintySource.CALIBRATION,
        distribution_family=DistributionFamily.NORMAL,
        distribution_payload=ParametricFitCarrier(
            family=DistributionFamily.NORMAL,
            parameters={"mean": 0.0, "std": std},
        ),
    )
    assert env.gate_eligible

    for func in (lambda x: 1e20 + x, lambda x: x**2):
        with pytest.raises(
            UncertaintyCompatibilityError, match="does not resolve mapped variation"
        ):
            push_forward_envelope(func, env)

    point_mass = push_forward_envelope(lambda _: 5.0, env)
    assert point_mass.confidence_interval == (5.0, 5.0)
    assert point_mass.interval_semantics is IntervalSemantics.HEURISTIC_RANGE
    assert not point_mass.gate_eligible
    assert point_mass.composition_provenance is not None
    assert point_mass.composition_provenance.certificate_radius is None
    assert point_mass.composition_provenance.operator_history[-1].assumptions == (
        "constant_on_checked_probes",
    )

    degenerate = env.model_copy(
        update={
            "confidence_interval": (0.0, 0.0),
            "distribution_payload": ParametricFitCarrier(
                family=DistributionFamily.NORMAL, parameters={"mean": 0.0, "std": 0.0}
            ),
        }
    )
    evaluated: list[float] = []

    def map_point(x: float) -> float:
        evaluated.append(x)
        return 2 + x

    assert push_forward_envelope(map_point, degenerate).confidence_interval == (2.0, 2.0)
    assert evaluated == [0.0]


@pytest.mark.parametrize("operation", ["delta", "particles"])
@pytest.mark.parametrize(
    ("interval", "metadata"),
    [((0.249999999999, 0.250000000001), {}), ((0.25, 0.25), {"std": 3e-13})],
    ids=["non-singleton-calibration-interval", "retained-positive-scale"],
)
def test_historical_normal_zero_scale_refuses_contradictory_dispersion(
    tmp_path: Path,
    interval: tuple[float, float],
    metadata: dict[str, float],
    operation: str,
) -> None:
    env = UncertaintyEnvelope(
        point_estimate=0.25,
        confidence_interval=interval,
        source=UncertaintySource.CALIBRATION,
        distribution_family=DistributionFamily.NORMAL,
        distribution_payload=ParametricFitCarrier(
            family=DistributionFamily.NORMAL, parameters={"mean": 0.25, "std": 0.0}
        ),
        metadata=metadata,
    )
    ref = persist_uncertainty_envelope(_ensure_ir_artifact_store(FileSystemCAS(tmp_path)), env)
    restored = load_uncertainty_envelope(_ensure_ir_artifact_store(FileSystemCAS(tmp_path)), ref)

    if operation == "delta":
        with pytest.raises(UncertaintyCompatibilityError, match="zero scale.*point mass"):
            push_forward_envelope(lambda x: 1e13 * x, restored)
    else:
        with pytest.raises(UncertaintyCompatibilityError, match="zero scale.*point mass"):
            compress_envelope(restored, target="particles")


@pytest.mark.parametrize(
    ("parameters", "metadata", "support"),
    [
        ({"mean": 0.25, "std": 0.0, "sigma": 1e-13}, {}, None),
        ({"mean": 0.25, "mu": 0.25, "std": 0.0}, {"sigma": 1e-13}, None),
        ({"mean": 0.25, "std": 0.0}, {"scale": -1e-13}, None),
        ({"mean": 0.25, "std": 0.0}, {"sigma": True}, None),
        ({"mean": 0.25, "std": 0.0}, {"scale": "0"}, None),
        ({"mean": 0.25, "mu": 0.2500000000004, "std": 0.0}, {}, None),
        ({"mean": 0.25, "std": 0.0, "low": 0.2499999999996}, {}, None),
        ({"mean": 0.25, "std": 0.0}, {}, (0.24, 0.26)),
    ],
    ids=[
        "alternate-fit-scale",
        "alternate-diagnostic-scale",
        "invalid-diagnostic-scale",
        "boolean-diagnostic-scale",
        "string-diagnostic-scale",
        "rounded-away-mu",
        "rounded-away-lower-bound",
        "non-point-fit-support",
    ],
)
def test_point_mass_validation_rejects_contradictory_scale_aliases(
    parameters: dict[str, float],
    metadata: dict[str, object],
    support: tuple[float, float] | None,
) -> None:
    env = UncertaintyEnvelope(
        point_estimate=0.25,
        confidence_interval=(0.25, 0.25),
        source=UncertaintySource.CALIBRATION,
        distribution_family=DistributionFamily.NORMAL,
        distribution_payload=ParametricFitCarrier(
            family=DistributionFamily.NORMAL,
            parameters=parameters,
            support=support,
        ),
        metadata=metadata,
    )

    with pytest.raises(UncertaintyCompatibilityError, match="zero scale.*point mass"):
        env.require_consistent_point_mass()

    with pytest.raises(UncertaintyCompatibilityError, match="zero scale.*point mass"):
        compress_envelope(env, target="particles")


@pytest.mark.parametrize(
    "distribution_payload",
    [
        {"carrier_type": "quantile_summary", "quantiles": []},
        {"carrier_type": "parametric_fit", "family": "normal", "parameters": []},
        {"carrier_type": "mixture_distribution", "components": 1},
    ],
    ids=["quantiles-list", "parameters-list", "components-scalar"],
)
def test_malformed_distribution_shape_raises_validation_error(
    distribution_payload: object,
) -> None:
    with pytest.raises(ValidationError):
        UncertaintyEnvelope(
            point_estimate=0.5,
            confidence_interval=(0.0, 1.0),
            source=UncertaintySource.CALIBRATION,
            distribution_payload=distribution_payload,
        )


def test_push_forward_gaussian_preserves_representable_tiny_output_or_refuses_absorption() -> None:
    env = UncertaintyEnvelope(
        point_estimate=0.0,
        confidence_interval=(-2.0, 2.0),
        source=UncertaintySource.CALIBRATION,
        distribution_family=DistributionFamily.NORMAL,
        distribution_payload=ParametricFitCarrier(
            family=DistributionFamily.NORMAL,
            parameters={"mean": 0.0, "std": 1.0},
        ),
    )
    pushed = push_forward_envelope(lambda value: 1e-13 * value, env)
    assert isinstance(pushed.distribution_payload, ParametricFitCarrier)
    assert pushed.distribution_payload.parameters["std"] == pytest.approx(1e-13, abs=0.0)
    assert pushed.ci_lower < 0.0 < pushed.ci_upper

    with pytest.raises(UncertaintyCompatibilityError, match="cannot represent"):
        push_forward_envelope(lambda value: 1e20 + 1e10 * value, pushed)


@pytest.mark.parametrize("use_particles", [False, True])
def test_heuristic_push_forward_retains_approximate_support(use_particles: bool) -> None:
    env = UncertaintyEnvelope(
        point_estimate=0.0,
        confidence_interval=(-2.0, 2.0),
        confidence_level=None,
        source=UncertaintySource.CALIBRATION,
        interval_semantics=IntervalSemantics.HEURISTIC_RANGE,
        distribution_payload=PosteriorSamplesCarrier(samples=(-2.0, 0.0, 2.0))
        if use_particles
        else None,
        is_heuristic_ci=True,
        gate_eligible=False,
    )

    pushed = push_forward_envelope(lambda value: value * value, env)

    assert pushed.confidence_interval == (0.0, 4.0)
    assert pushed.interval_semantics is IntervalSemantics.HEURISTIC_RANGE
    assert pushed.is_heuristic_ci
    assert not pushed.gate_eligible


def test_compress_envelope_to_moments_marks_approximation() -> None:
    env = UncertaintyEnvelope(
        point_estimate=0.4,
        confidence_interval=(0.2, 0.6),
        source=UncertaintySource.BOOTSTRAP,
        propagation_method=PropagationMethod.MONTE_CARLO,
        distribution_family=DistributionFamily.BOOTSTRAP,
        distribution_payload=PosteriorSamplesCarrier(samples=(0.2, 0.4, 0.6)),
        sample_size=3,
    )

    compressed = compress_envelope(env, target="moments")

    assert isinstance(compressed.distribution_payload, ParametricFitCarrier)
    assert compressed.distribution_payload.family == DistributionFamily.NORMAL
    assert compressed.composition_provenance is not None
    assert compressed.composition_provenance.exactness == ExactnessKind.APPROXIMATION
    assert compressed.composition_provenance.operator_history[-1].op == "compress"


def test_compress_envelope_to_particles_from_parametric_fit() -> None:
    env = UncertaintyEnvelope(
        point_estimate=0.0,
        confidence_interval=(-1.96, 1.96),
        source=UncertaintySource.CALIBRATION,
        distribution_family=DistributionFamily.NORMAL,
        distribution_payload=ParametricFitCarrier(
            family=DistributionFamily.NORMAL,
            parameters={"mean": 0.0, "std": 1.0},
        ),
        sample_size=16,
    )

    compressed = compress_envelope(env, target="particles")

    assert isinstance(compressed.distribution_payload, PosteriorSamplesCarrier)
    assert compressed.sample_size == 16
    assert len(compressed.distribution_payload.samples) == 16
    assert compressed.composition_provenance is not None
    assert compressed.composition_provenance.operator_history[-1].op == "compress"


def test_pull_back_requires_extra_structure() -> None:
    env = UncertaintyEnvelope(
        point_estimate=4.0,
        confidence_interval=(3.0, 5.0),
        source=UncertaintySource.CAUSAL,
    )

    with pytest.raises(PullBackNotRepresentableError):
        pull_back_envelope(lambda value: value * value, env)


def test_pull_back_with_local_inverse_returns_constraint_envelope() -> None:
    env = UncertaintyEnvelope(
        point_estimate=6.25,
        confidence_interval=(4.0, 9.0),
        source=UncertaintySource.CAUSAL,
        confidence_level=None,
        interval_semantics=IntervalSemantics.DETERMINISTIC_BOUNDS,
    )

    pulled = pull_back_envelope(
        lambda value: value * value,
        env,
        local_inverse=math.sqrt,
        map_name="square",
    )

    assert pulled.schema_version == UncertaintyEnvelope.SCHEMA_VERSION == "1.1"
    assert pulled.interval_semantics == IntervalSemantics.DETERMINISTIC_BOUNDS
    assert pulled.confidence_level is None
    assert pulled.gate_eligible is False
    assert pulled.composition_provenance is not None
    assert pulled.composition_provenance.exactness == ExactnessKind.CONSTRAINT_ONLY
    assert pulled.composition_provenance.operator_history[-1].op == "pull_back"
