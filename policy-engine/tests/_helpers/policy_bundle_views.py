"""Issue small exact policy editions through the native Scientist owners."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

from polisyos.core.artifacts import (
    PutOptions,
    SchemaInfo,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
)
from polisyos.core.contracts.fabric import DataSnapshot
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.run.context import RunContext
from polisyos.core.security import tenant_scope
from polisyos.ir.trinity.loaders import persist_trinity_bundle_artifact
from polisyos.scientist.evidence.claims import (
    CLAIM_LEDGER_V2_FLAG,
    build_default_claim_ledger_owner,
)
from polisyos.scientist.nodes.builtins.decide.build_decision_packet import BuildDecisionPacketNode
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_DECISION_PACKET_REF,
    ARTIFACT_OPTIMIZATION_AMBIGUITY_CERTIFICATE_REF,
    ARTIFACT_POLICY_OUTPUT_BUNDLE_REF,
    ARTIFACT_WELFARE_BUNDLE_REF,
    INPUT_DATA_SNAPSHOT_REF,
    INPUT_REGISTRY_BUNDLE_REF,
    INPUT_TRINITY_BUNDLE_REF,
)
from polisyos.scientist.orchestration.engine.context import ClaimCapableExecutionContext
from polisyos.scientist.orchestration.engine.state import ExperimentState
from polisyos.scientist.policy_design import (
    PolicyArtifactBuilder,
    PolicyArtifactBuildInput,
    load_policy_artifact_bundle,
)
from polisyos.scientist.policy_design.phase3 import resolve_phase3_gate
from tests.unit.scientist.nodes.test_build_policy_output_bundle import (
    _bundle,
    _candidate,
    _evaluation_vector,
    _phase3_ready_refs,
    _policy_brief,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from polisyos.core.artifacts import ArtifactRef, FileSystemCAS
    from polisyos.scientist.evidence.claims import ClaimLedgerOwnerPort


EXPERT_ASSUMPTION = "The structural elasticity assumption is restricted to expert review."
REVIEWER_CONSTRAINT = "Pilot budget ceiling is 100 USD."
LIMITED_UNCERTAINTY = "The pilot covers one fiscal quarter. Extrapolation is unverified."


@dataclass(frozen=True, slots=True)
class PolicyEdition:
    """Retain the exact owned refs of a produced case."""

    packet: ArtifactRef
    bundle: ArtifactRef


def issue_policy_edition(
    store: FileSystemCAS,
    *,
    tenant_id: str,
    cell_id: str,
    run_id: str,
    limited: bool,
    claim_owner_factory: Callable[[FileSystemCAS], ClaimLedgerOwnerPort] | None = None,
) -> PolicyEdition:
    """Persist a native bundle, attached decision packet, validity basis, and run."""
    store = store.for_tenant(tenant_id, cell_id)
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        registry = build_default_registry_bundle(store).bundle_ref
        run = RunContext.start(
            store=store,
            registry_bundle=registry,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        owner = (
            build_default_claim_ledger_owner(store=store)
            if claim_owner_factory is None
            else claim_owner_factory(store)
        )
        context = ClaimCapableExecutionContext(
            store=store, run=run, logger=logging.getLogger(run_id), claim_ledger_owner=owner
        )
        observations = store.put_json(
            {"fixture": "synthetic policy pilot", "run_id": run_id},
            PutOptions(kind="foundry.state_snapshot", media_type="application/json"),
            return_selected_profile=True,
        )
        data = store.put_json(
            DataSnapshot(data_ref=observations),
            PutOptions(
                kind=DataSnapshot.ARTIFACT_KIND,
                media_type=DataSnapshot.ARTIFACT_MEDIA_TYPE,
                schema=SchemaInfo(
                    name=DataSnapshot.ARTIFACT_SCHEMA_NAME,
                    version=DataSnapshot.ARTIFACT_SCHEMA_VERSION,
                ),
                inputs=[input_ref_from_artifact_ref(observations, role="data_ref")],
            ),
            return_selected_profile=True,
        )
        trinity = persist_trinity_bundle_artifact(ensure_ir_artifact_store(store), _bundle())
        welfare, ambiguity = _phase3_ready_refs(store)
        state = ExperimentState(
            run_id=run_id,
            inputs={
                INPUT_TRINITY_BUNDLE_REF: trinity,
                INPUT_REGISTRY_BUNDLE_REF: registry,
                INPUT_DATA_SNAPSHOT_REF: data,
            },
            params={"random_seed": 1, CLAIM_LEDGER_V2_FLAG: claim_owner_factory is not None},
            artifacts_index={
                ARTIFACT_WELFARE_BUNDLE_REF: welfare,
                ARTIFACT_OPTIMIZATION_AMBIGUITY_CERTIFICATE_REF: ambiguity,
            },
        )
        candidate = _candidate()
        phase3 = resolve_phase3_gate(context, state, candidate=candidate)
        assert phase3.gate_passed, phase3.blocking_reasons
        brief = _policy_brief().model_copy(
            update={
                "title": "Fiscal pilot",
                "executive_summary": "The candidate covers the fiscal pilot in the national population.",
                "readiness_level": "research_artifact",
                "surfaced_assumptions": [EXPERT_ASSUMPTION],
                "uncertainty_highlights": [LIMITED_UNCERTAINTY] if limited else [],
                "hard_constraint_notes": [REVIEWER_CONSTRAINT] if limited else [],
            }
        )
        bundle = PolicyArtifactBuilder().build(
            store,
            PolicyArtifactBuildInput(
                run_id=run_id,
                candidate=candidate,
                candidate_hash=candidate.candidate_hash(),
                evaluation_vector=_evaluation_vector(candidate),
                phase3_gate=phase3,
                policy_brief=brief,
                audit_refs=[data],
            ),
            claim_owner=owner,
        )
        state.artifacts_index[ARTIFACT_POLICY_OUTPUT_BUNDLE_REF] = bundle
        output = BuildDecisionPacketNode().execute(context, state)
        assert output.status == "ok", output.error
        packet = output.state.artifacts_index[ARTIFACT_DECISION_PACKET_REF]
        run.add_output(packet)
        run.add_output(bundle)
        run.add_output(load_policy_artifact_bundle(store, bundle).policy_brief_ref)
        run.finalize(status="completed")
    return PolicyEdition(packet=packet, bundle=bundle)
