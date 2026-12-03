"""Exercise actual local review output at both stock Scientist readers."""

from __future__ import annotations

import logging
import os
from hashlib import sha256
from typing import TYPE_CHECKING

import pytest

from polisyos.core.artifacts import (
    FileSystemCAS,
    artifact_manifest_profile_sha256,
    ensure_ir_artifact_store,
)
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.run.context import RunContext
from polisyos.ir.governance.policy_spec import PolicySpec
from polisyos.ir.governance.problem_frame import ObjectiveSpec, ProblemDomain, ProblemFrame
from polisyos.ir.model_layer.model_spec import FidelityLevel, ModelSpec
from polisyos.ir.model_layer.types import OptimizationDirection
from polisyos.ir.trinity import TrinityBundle, persist_trinity_bundle_artifact
from polisyos.scientist.governance.judge_output_binding import (
    CAUSAL_JUDGE_BINDING,
    NORMATIVE_JUDGE_BINDING,
    CandidateJudgeReading,
    produce_candidate_judge_binding,
)
from polisyos.scientist.nodes.builtins.causal.reconcile_causal_graph import ReconcileCausalGraphNode
from polisyos.scientist.nodes.builtins.governance.run_normative_arbitration import (
    RunNormativeArbitrationNode,
)
from polisyos.scientist.nodes.builtins.state_keys import INPUT_TRINITY_BUNDLE_REF
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.state import ExperimentState
from polisyos.scientist.orchestration.llm.factory import GatewayLLMConfig

if TYPE_CHECKING:
    from pathlib import Path


def _state(store: FileSystemCAS, run_id: str) -> ExperimentState:
    bundle = persist_trinity_bundle_artifact(
        ensure_ir_artifact_store(store),
        TrinityBundle(
            problem_frame=ProblemFrame(
                problem_id="review_basis",
                domain=ProblemDomain.SOCIAL,
                objectives=[
                    ObjectiveSpec(
                        objective_id="sites",
                        metric_id="total_sites",
                        direction=OptimizationDirection.MAXIMIZE,
                    ),
                ],
            ),
            policy_spec=PolicySpec(policy_id="site_access", interventions=[]),
            model_spec=ModelSpec(
                model_id="sites",
                data_snapshot_ref="sha256:" + "0" * 64,
                fidelity_level=FidelityLevel.HYBRID,
            ),
        ),
    )
    return ExperimentState(
        run_id=run_id,
        inputs={INPUT_TRINITY_BUNDLE_REF: bundle},
        params={
            "data_causal_graph": {
                "graph_type": "dag",
                "nodes": ["allocation", "sites"],
                "edges": [{"src": "allocation", "dst": "sites"}],
            },
            # This legacy caller marker deliberately stays present.
            "judge_promote": True,
        },
    )


@pytest.mark.asyncio
async def test_actual_judge_output_is_required_by_fresh_scientist_readers(tmp_path: Path) -> None:
    endpoint = os.getenv("POLISYOS_L04_LOCAL_GATEWAY")
    model = os.getenv("POLISYOS_L04_LOCAL_MODEL")
    if not endpoint or not model:
        pytest.skip("Requires the pinned, authorized loopback inference profile")
    store = FileSystemCAS(tmp_path / "cas")
    registry = build_default_registry_bundle(store).bundle_ref
    registry = registry.model_copy(
        update={
            "manifest_profile_sha256": artifact_manifest_profile_sha256(
                store.get_manifest(registry)
            ),
        }
    )
    run = RunContext.start(store=store, registry_bundle=registry, run_id="l04-actual-judge-output")
    context = ExecutionContext(store=store, run=run, logger=logging.getLogger(__name__))
    state = _state(store, run.run_manifest.run_id)
    all_probes = []
    for node, key in (
        (RunNormativeArbitrationNode(), NORMATIVE_JUDGE_BINDING),
        (ReconcileCausalGraphNode(), CAUSAL_JUDGE_BINDING),
    ):
        baseline = node.execute(context, state)
        assert baseline.status == "ok"
        (basis,) = baseline.artifacts
        assert basis.manifest_profile_sha256 is not None
        run.add_output(basis)
        admitted = []

        binding = await produce_candidate_judge_binding(
            run=run,
            basis_ref=basis,
            config=GatewayLLMConfig(base_url=endpoint, api_key="", timeout_s=20),
            model=model,
            admit_basis=admitted.append,
        )
        assert admitted == [basis]
        candidate_state = state.model_copy(update={"artifacts_index": {key: binding}})
        live_context = ExecutionContext(
            store=FileSystemCAS(store.root), run=run, logger=context.logger
        )
        positive = node.execute(live_context, candidate_state)
        assert positive.status == "ok"
        assert positive.artifacts[0] == basis
        reading = CandidateJudgeReading.model_validate_json(store.get_bytes(positive.artifacts[-1]))
        assert reading.binding_ref == binding
        assert reading.basis_ref == basis
        assert reading.output_ref is not None
        actual_output = store.get_bytes(reading.output_ref)
        assert f"sha256:{sha256(actual_output).hexdigest()}" == str(reading.output_ref.artifact_id)
        assert reading.verdict in {"retain_candidate", "requires_review"}
        assert reading.authoritative_for == ()
        output_path, _layout = store._paths(reading.output_ref.artifact_id)
        hidden_output = output_path.with_suffix(".test-removed")
        output_path.rename(hidden_output)
        try:
            removed = node.execute(live_context, candidate_state)
            failure = CandidateJudgeReading.model_validate_json(
                store.get_bytes(removed.artifacts[-1])
            )
            assert removed.status == "ok" and removed.artifacts[0] == basis
            assert candidate_state.params["judge_promote"] is True
            assert candidate_state.artifacts_index[key] == binding
            assert failure.verdict == "unresolved" and failure.output_ref is None
            all_probes.append(
                (
                    key,
                    positive.artifacts[-1],
                    removed.artifacts[-1],
                    actual_output,
                    reading.verdict,
                )
            )
        finally:
            hidden_output.rename(output_path)
        replay = node.execute(live_context, candidate_state)
        assert replay.artifacts[-1] == positive.artifacts[-1]

    # The other reader holds the same caller marker and a genuine, owner-registered
    # model binding, but that binding belongs to another governed input and role.
    normative_ref = CandidateJudgeReading.model_validate_json(
        store.get_bytes(all_probes[0][1])
    ).binding_ref
    cross_case = state.model_copy(update={"artifacts_index": {CAUSAL_JUDGE_BINDING: normative_ref}})
    rejected = ReconcileCausalGraphNode().execute(context, cross_case)
    wrong = CandidateJudgeReading.model_validate_json(store.get_bytes(rejected.artifacts[-1]))
    assert wrong.verdict == "unresolved"
    assert wrong.authoritative_for == ()
    stale_case = candidate_state.model_copy(
        update={
            "params": {
                **candidate_state.params,
                "data_causal_graph": {
                    "graph_type": "dag",
                    "nodes": ["allocation", "sites"],
                    "edges": [{"src": "sites", "dst": "allocation"}],
                },
            }
        }
    )
    stale = ReconcileCausalGraphNode().execute(context, stale_case)
    stale_reading = CandidateJudgeReading.model_validate_json(store.get_bytes(stale.artifacts[-1]))
    assert stale_reading.verdict == "unresolved"
    assert stale_case.params["judge_promote"] is True
    assert (
        stale_case.artifacts_index[CAUSAL_JUDGE_BINDING]
        == candidate_state.artifacts_index[CAUSAL_JUDGE_BINDING]
    )
    report_lines = [
        f"{key}: positive={positive.artifact_id} removed={removed.artifact_id} "
        f"verdict={verdict} model_output={raw.decode()}"
        for key, positive, removed, raw, verdict in all_probes
    ]
    report_lines.append(f"cross_case={rejected.artifacts[-1].artifact_id} verdict={wrong.verdict}")
    report_lines.append(
        f"stale_case={stale.artifacts[-1].artifact_id} verdict={stale_reading.verdict}"
    )
    (tmp_path / "judge-binding-proof.txt").write_text(
        "\n".join(report_lines) + "\n", encoding="utf-8"
    )
