from __future__ import annotations

import pytest
from pydantic import ValidationError

from polisyos.core.artifacts import ensure_ir_artifact_store as _ensure_ir_artifact_store
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.ir.analytics.causal_ensemble import (
    CausalModelEnsemble,
    EnsembleMember,
    causal_model_ensemble_schema_version_for_member_count,
    load_causal_model_ensemble,
    persist_causal_model_ensemble,
)
from polisyos.ir.artifacts import get_json_artifact
from polisyos.ir.model_layer.canon import CanonSpec, CanonViolation, to_canonical_bytes
from polisyos.ir.registry.refs import CausalModelEnsembleRef


def _member(idx: int, *, weight: float = 0.5) -> EnsembleMember:
    return EnsembleMember(
        graph_ref=f"sha256:{idx:064x}",
        discovery_method=f"m{idx}",
        weight=weight,
        bootstrap_stability=0.4,
    )


def test_causal_ensemble_selects_exact_version_for_member_count() -> None:
    assert causal_model_ensemble_schema_version_for_member_count(1) == "1.0"
    assert causal_model_ensemble_schema_version_for_member_count(10) == "1.0"
    assert causal_model_ensemble_schema_version_for_member_count(11) == "2.0"
    assert causal_model_ensemble_schema_version_for_member_count(257) == "2.0"

    for invalid_count in (0, -1, True, 1.0, "11"):
        with pytest.raises(ValueError, match="exact positive integer"):
            causal_model_ensemble_schema_version_for_member_count(invalid_count)  # type: ignore[arg-type]


def test_causal_ensemble_version_bounds_are_exact() -> None:
    with pytest.raises(ValidationError):
        CausalModelEnsemble(members=[_member(i) for i in range(11)])
    with pytest.raises(ValidationError):
        CausalModelEnsemble(schema_version="2.0", members=[_member(1, weight=1.0)])
    with pytest.raises(ValidationError):
        CausalModelEnsemble.model_validate(
            {"schema_version": "9.0", "members": [_member(1, weight=1.0).model_dump()]}
        )

    scalable = CausalModelEnsemble(
        schema_version=CausalModelEnsemble.SCALABLE_SCHEMA_VERSION,
        members=[_member(i) for i in range(11)],
    )
    assert scalable.schema_version == "2.0"


def test_causal_ensemble_edge_frequency_validation() -> None:
    ensemble = CausalModelEnsemble(
        members=[_member(1, weight=1.0)],
        edge_inclusion_frequency={"X→Y": 0.75, "Y→Z@lag=1": 0.25},
    )
    assert ensemble.edge_inclusion_frequency["X→Y"] == 0.75
    assert ensemble.edge_inclusion_frequency["Y→Z@lag=1"] == 0.25


def test_causal_ensemble_to_uncertainty_envelope_handles_empty_and_non_empty() -> None:
    ensemble = CausalModelEnsemble(
        members=[_member(1, weight=1.0)],
        edge_inclusion_frequency={"X→Y": 1.0},
    )

    empty_env = ensemble.to_uncertainty_envelope({})
    assert empty_env.gate_eligible is False
    assert empty_env.metadata["empty_estimates"] is True

    env = ensemble.to_uncertainty_envelope({"m1": [1.0, 2.0, 3.0], "m2": [4.0]})
    assert env.gate_eligible is False
    assert env.confidence_level is None
    assert env.distribution_family.value == "unknown"
    assert env.interval_semantics.value == "heuristic_range"
    assert env.is_heuristic_ci is True
    assert env.metadata["aggregation_profile"] == "fixed_model_pooled_draw_range_v1"
    assert env.metadata["member_weights"] == [1.0]
    assert env.confidence_interval == pytest.approx((1.075, 3.925))
    assert env.point_estimate == 2.5
    assert env.confidence_interval[0] <= env.point_estimate <= env.confidence_interval[1]


def test_causal_ensemble_artifact_roundtrip_kind(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    ir_store = _ensure_ir_artifact_store(store)
    ensemble = CausalModelEnsemble(
        members=[_member(1, weight=1.0)],
        consensus_graph_ref="sha256:" + "f" * 64,
        edge_inclusion_frequency={"X→Y": 1.0},
    )

    ref = persist_causal_model_ensemble(ir_store, ensemble)
    loaded = load_causal_model_ensemble(ir_store, ref)

    assert isinstance(ref, CausalModelEnsembleRef)
    assert ref.kind == "ir.causal_model_ensemble"
    assert loaded == ensemble
    assert ir_store.get_manifest(ref).artifact_schema.version == "1.0"
    assert get_json_artifact(ir_store, ref) == ensemble.model_dump(mode="json")
    assert ir_store.get_bytes(ref) == to_canonical_bytes(
        ensemble.model_dump(mode="json"), CanonSpec(forbid_floats=False)
    )


def test_causal_ensemble_large_schema_roundtrips_and_rejects_version_swaps(tmp_path) -> None:
    store = _ensure_ir_artifact_store(FileSystemCAS(tmp_path))
    ensemble = CausalModelEnsemble(
        schema_version=CausalModelEnsemble.SCALABLE_SCHEMA_VERSION,
        members=[_member(i) for i in range(257)],
        consensus_graph_ref="sha256:" + "f" * 64,
    )

    ref = persist_causal_model_ensemble(store, ensemble)
    assert store.get_manifest(ref).artifact_schema.version == "2.0"
    assert get_json_artifact(store, ref)["schema_version"] == "2.0"
    assert load_causal_model_ensemble(store, ref) == ensemble

    with pytest.raises(CanonViolation):
        persist_causal_model_ensemble(store, ensemble, schema_version="1.0")
    with pytest.raises(CanonViolation):
        persist_causal_model_ensemble(store, ensemble, schema_version="9.0")  # type: ignore[arg-type]

    forged = CausalModelEnsemble.model_construct(
        schema_version="2.0",
        members=[_member(1, weight=1.0)],
        consensus_graph_ref=None,
        edge_inclusion_frequency={},
    )
    with pytest.raises(CanonViolation):
        persist_causal_model_ensemble(store, forged)  # type: ignore[arg-type]
