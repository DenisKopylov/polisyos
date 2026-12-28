"""Issue small exact policy editions through the native Scientist owners."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

from polisyos.core.artifacts import (
    PutOptions,
    SchemaInfo,
    artifact_ref_identity_key,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
    read_core_json_artifact,
)
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts.fabric import DataSnapshot
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.run.context import RunContext
from polisyos.core.security import tenant_scope
from polisyos.ir.trinity.loaders import persist_trinity_bundle_artifact
from polisyos.scientist.evidence.claims import (
    CLAIM_LEDGER_V2_FLAG,
    build_default_claim_ledger_owner,
)
from polisyos.scientist.evidence.claims.head_index import (
    ClaimLedgerHeadAdvanced,
    PreparedClaimLedgerInitialization,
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
    from polisyos.scientist.evidence.claims.models import ClaimLedger


EXPERT_ASSUMPTION = "The structural elasticity assumption is restricted to expert review."
REVIEWER_CONSTRAINT = "Pilot budget ceiling is 100 USD."
LIMITED_UNCERTAINTY = "The pilot covers one fiscal quarter. Extrapolation is unverified."


@dataclass(frozen=True, slots=True)
class PolicyEdition:
    """Retain the exact owned refs of a produced case."""

    packet: ArtifactRef
    bundle: ArtifactRef


def _bind_observed_ledger(
    store: FileSystemCAS, packet: ArtifactRef, owner: ClaimLedgerOwnerPort, ledger: ClaimLedger
) -> ArtifactRef:
    """Attach independently assembled observations through the native root owner."""
    source_refs = tuple(
        {
            artifact_ref_identity_key(ref): ref
            for claim in ledger.claims
            for ref in claim.evidence_refs
        }.values()
    )
    base_ref = owner.persist_candidate_ledger(
        ledger=ledger,
        inputs=tuple(
            input_ref_from_artifact_ref(ref, role=f"claim_source[{index}]")
            for index, ref in enumerate(source_refs)
        ),
    )
    prepared = owner.prepare_initial_ledger(
        base_claims_ref=base_ref, source_artifact_refs=source_refs
    )
    assert isinstance(prepared, PreparedClaimLedgerInitialization), prepared
    packet_read = read_core_json_artifact(store, packet)
    manifest = store.get_manifest(packet)
    payload = packet_read.value
    assert isinstance(payload, dict) and payload["run_id"] == ledger.run_id
    attached = {
        "claims_ref": base_ref.model_dump(mode="json"),
        "claim_ledger_v2_ref": prepared.initial_ledger_ref.model_dump(mode="json"),
    }
    payload.update(attached)
    payload["artifacts"].update(attached)
    edges = [
        ref
        for ref in manifest.inputs or ()
        if ref.role not in {"artifact.claims_ref", "artifact.claim_ledger_v2_ref"}
    ]
    selected = store.put_json(
        payload,
        PutOptions(
            kind=packet.kind,
            media_type=packet.media_type,
            schema=manifest.artifact_schema,
            inputs=[
                *edges,
                input_ref_from_artifact_ref(base_ref, role="artifact.claims_ref"),
                input_ref_from_artifact_ref(
                    prepared.initial_ledger_ref, role="artifact.claim_ledger_v2_ref"
                ),
            ],
        ),
        CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    advanced = owner.finalize_initial_root(
        preparation_ref=prepared.preparation_ref, decision_packet_ref=selected
    )
    assert isinstance(advanced, ClaimLedgerHeadAdvanced), advanced
    return selected


def issue_policy_edition(
    store: FileSystemCAS,
    *,
    tenant_id: str,
    cell_id: str,
    run_id: str,
    limited: bool,
    claim_owner_factory: Callable[[FileSystemCAS], ClaimLedgerOwnerPort] | None = None,
    audit_refs: tuple[ArtifactRef, ...] = (),
    observation_ledger: ClaimLedger | None = None,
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
            params={
                "random_seed": 1,
                CLAIM_LEDGER_V2_FLAG: claim_owner_factory is not None
                and observation_ledger is None,
            },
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
        if observation_ledger is not None:
            brief = brief.model_copy(
                update={
                    "title": "District access local observations",
                    "executive_summary": observation_ledger.claims[0].text,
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
                audit_refs=[data, *audit_refs],
            ),
            claim_owner=owner,
        )
        state.artifacts_index[ARTIFACT_POLICY_OUTPUT_BUNDLE_REF] = bundle
        output = BuildDecisionPacketNode().execute(context, state)
        assert output.status == "ok", output.error
        packet = output.state.artifacts_index[ARTIFACT_DECISION_PACKET_REF]
        if observation_ledger is not None:
            assert claim_owner_factory is not None
            packet = _bind_observed_ledger(store, packet, owner, observation_ledger)
        run.add_output(packet)
        run.add_output(bundle)
        run.add_output(load_policy_artifact_bundle(store, bundle).policy_brief_ref)
        run.finalize(status="completed")
    return PolicyEdition(packet=packet, bundle=bundle)
