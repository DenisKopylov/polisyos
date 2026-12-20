"""Exercise a consistency law through the engine and an actual captured Fabric source."""

from __future__ import annotations

from typing import TYPE_CHECKING

from polisyos.core.artifacts import ensure_ir_artifact_store
from polisyos.foundry.methods.catalog.causal.causal_engine import CausalEngine
from polisyos.foundry.methods.catalog.causal.id_engine.counterfactual import CtfQuery
from polisyos.foundry.methods.causal import ensure_causal_methods_registered
from polisyos.foundry.methods.registry import MethodRegistry
from polisyos.ir import (
    BlockingType,
    load_causal_evidence_bundle,
    load_proof_bundle,
)
from polisyos.ir.analytics.causal_graph import CausalEdge, CausalGraphModel, GraphType
from polisyos.ir.analytics.knowledge_base import DataKnowledgeBase
from tests.unit.fabric.test_retrieval_fetch_custody import build_real_fetch_owner

if TYPE_CHECKING:
    from pathlib import Path

    from polisyos.core.artifacts import ArtifactRef


def _consistency_query(x: float) -> CtfQuery:
    return CtfQuery(
        outcome="Y",
        intervention=(("X", x),),
        evidence=(("X", x),),
        conditioning=("Z",),
        kind="ett",
    )


def test_observed_conditional_law_is_audited_against_its_selected_capture(tmp_path: Path) -> None:
    ensure_causal_methods_registered()
    graph = CausalGraphModel(
        graph_type=GraphType.ADMG,
        nodes=["X", "Y", "Z"],
        edges=[CausalEdge(src="X", dst="Y"), CausalEdge(src="Z", dst="Y")],
    )
    with build_real_fetch_owner(tmp_path) as owner:

        def capture(outcomes: list[float]) -> ArtifactRef:
            owner.payload["value"] = [
                {"Z": z, "X": x, "Y": y}
                for (z, x), y in zip(
                    [(0, 0), (0, 1), (0, 1), (1, 1), (1, 1)],
                    outcomes,
                    strict=True,
                )
            ]
            executed = owner.service.execute_fetch_plans([owner.plan], persist_payload=True)
            ref = executed.previews[0].metric.fetch_receipt_ref
            assert ref is not None and ref.manifest_profile_sha256 is not None
            return ref

        selected = capture([10.0, 0.0, 2.0, 1.0, 1.0])
        other = capture([10.0, 1.0, 1.0, 1.0, 1.0])
        assert other.artifact_id != selected.artifact_id
        engine = CausalEngine(
            registry=MethodRegistry.get_instance(),
            knowledge_base=DataKnowledgeBase.from_dataset_refs(
                source_ref=str(selected.artifact_id),
                source_vars=("Z", "X", "Y"),
            ),
            artifact_store=owner.store,
        )
        call = {"treatment": "X", "outcome": "Y", "graph": graph}
        matched = {"counterfactual_query": _consistency_query(1.0)}
        requests = tuple(owner.requests)

        effect, bundle, block = engine.run(**call, **matched, observational_fetch_ref=selected)
        assert effect is None
        assert block is None
        projection = bundle.method_config["observed_conditional_law"]
        assert projection["status"] == "candidate"
        assert projection["policy_authority"] is False
        assert projection["evidence_scope"] == "retained_observational_sample"
        assert projection["fetch_receipt_ref"] == selected.model_dump(mode="json")
        assert projection["conditioning_values"] == [["X", 1.0]]
        assert projection["columns"] == ["outcome:Y", "mass", "Z"]
        assert projection["source_row_count"] == 5
        assert projection["atoms"] == [
            [0.0, 0.5, 0.0],
            [2.0, 0.5, 0.0],
            [1.0, 0.5, 1.0],
            [1.0, 0.5, 1.0],
        ]
        ir_store = ensure_ir_artifact_store(owner.store)
        assert bundle.proof_bundle_ref is not None
        proof = load_proof_bundle(ir_store, bundle.proof_bundle_ref)
        assert proof.proof_trace_ref is not None
        recorded = load_causal_evidence_bundle(ir_store, proof.proof_trace_ref)
        assert recorded.method_config["observed_conditional_law"] == projection
        inputs = ir_store.get_manifest(proof.proof_trace_ref).inputs
        observation_inputs = [source for source in inputs if source.role == "observational_fetch"]
        assert len(observation_inputs) == 1
        assert str(observation_inputs[0].artifact_id) == str(selected.artifact_id)
        assert observation_inputs[0].manifest_profile_sha256 == selected.manifest_profile_sha256

        for options, reason, blocking_type in (
            ({}, "observed_conditional_source_unavailable", BlockingType.MISSING_DISTRIBUTION),
            (
                {"observational_fetch_ref": other},
                "observed_conditional_source_selection_mismatch",
                BlockingType.MISSING_DISTRIBUTION,
            ),
            (
                {
                    "observational_fetch_ref": selected.model_copy(
                        update={"manifest_profile_sha256": "f" * 64}
                    )
                },
                "observed_conditional_source_unverified",
                BlockingType.MISSING_DISTRIBUTION,
            ),
            (
                {"observational_fetch_ref": selected, "data_dict": {"X": [[1]], "outcome": [99]}},
                "observed_conditional_requires_captured_rows",
                BlockingType.MISSING_DISTRIBUTION,
            ),
            (
                {
                    "observational_fetch_ref": selected,
                    "counterfactual_query": _consistency_query(2.0),
                },
                "observed_conditional_no_support",
                BlockingType.POSITIVITY_VIOLATION,
            ),
        ):
            effect, audit, block = engine.run(**(call | matched | options))
            assert effect is None
            assert block is not None
            assert block.blocking_type is blocking_type
            assert block.quantitative_diagnostics["reason"] == reason
            assert audit.negative_certificate_ref is not None
            assert "observed_conditional_law" not in audit.method_config
        assert tuple(owner.requests) == requests
