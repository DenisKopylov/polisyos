"""Public planning expand legal source pack module API."""

from __future__ import annotations

from dataclasses import dataclass

from polisyos.core.artifacts.manifest import InputRef
from polisyos.core.components import Capability, ComponentId, ComponentKind, ComponentMetadata
from polisyos.core.contracts.scientist import LegalCandidatePackRef, PolicyRequestFrameRef
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_LEGAL_CANDIDATE_PACK_REF,
    ARTIFACT_LEGAL_SOURCE_PACK_REF,
    ARTIFACT_POLICY_REQUEST_FRAME_REF,
)
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.protocol import NodeEvent, NodeOutcome, NodeSpec
from polisyos.scientist.orchestration.engine.state import ExperimentState
from polisyos.scientist.orchestration.engine.state_branching import branch_state
from polisyos.scientist.validation.policy_verified import (
    load_legal_candidate_pack,
    load_policy_request_frame,
    persist_legal_source_pack,
)
from polisyos.scientist.validation.policy_verified.currentness import (
    artifact_manifest_inputs_match,
)
from polisyos.scientist.validation.policy_verified.service import expand_legal_source_pack

_METADATA = ComponentMetadata(
    component_id=ComponentId.parse("scientist.node_expand_legal_source_pack@1.0.0"),
    kind=ComponentKind.SCIENTIST_NODE,
    abi_targets={"world_abi": "1.x"},
    display_name="Expand Legal Source Pack",
    description="Resolve candidate hits into source bundles with references, version chain, and appendix context.",
    tags=["builtin", "planning", "policy_verified", "legal"],
    capabilities=Capability.SCIENTIST_NODE,
)

_SPEC = NodeSpec(
    metadata=_METADATA,
    state_reads=[
        "legal_candidate_pack_ref",
        "policy_request_ref",
        f"artifacts_index.{ARTIFACT_LEGAL_CANDIDATE_PACK_REF}",
        f"artifacts_index.{ARTIFACT_POLICY_REQUEST_FRAME_REF}",
        f"artifacts_index.{ARTIFACT_LEGAL_SOURCE_PACK_REF}",
        "params.max_source_docs",
        "params.max_reference_hops",
    ],
    state_writes=[
        "legal_source_pack_ref",
        f"artifacts_index.{ARTIFACT_LEGAL_SOURCE_PACK_REF}",
    ],
    produces=[ARTIFACT_LEGAL_SOURCE_PACK_REF],
)


@dataclass(frozen=True)
class ExpandLegalSourcePackNode:
    """Planning DAG node that expands legal candidates into source bundles ready for verification.

    Requires a candidate pack, respects source-depth params, and writes the
    `legal_source_pack_ref` artifact that later verification and gap-review nodes reuse.
    """

    @property
    def spec(self) -> NodeSpec:
        return _SPEC

    def execute(self, ctx: ExecutionContext, state: ExperimentState) -> NodeOutcome:
        raw_ref = state.legal_candidate_pack_ref or state.artifacts_index.get(
            ARTIFACT_LEGAL_CANDIDATE_PACK_REF
        )
        if raw_ref is None:
            return NodeOutcome(
                status="skip",
                state=state,
                events=[
                    NodeEvent(
                        level="warn",
                        message="Missing legal candidate pack; source expansion skipped.",
                    )
                ],
            )
        pack = load_legal_candidate_pack(
            ctx.store, LegalCandidatePackRef.model_validate(raw_ref.model_dump())
        )
        raw_frame_ref = state.policy_request_ref or state.artifacts_index.get(
            ARTIFACT_POLICY_REQUEST_FRAME_REF
        )
        frame_ref = (
            PolicyRequestFrameRef.model_validate(raw_frame_ref.model_dump())
            if raw_frame_ref is not None
            else None
        )
        raw_source_ref = state.legal_source_pack_ref or state.artifacts_index.get(
            ARTIFACT_LEGAL_SOURCE_PACK_REF
        )
        if (
            raw_source_ref is not None
            and frame_ref is not None
            and artifact_manifest_inputs_match(
                ctx.store,
                raw_source_ref,
                {
                    "legal_candidate_pack": raw_ref,
                    "policy_request_frame": frame_ref,
                },
            )
        ):
            return NodeOutcome(status="ok", state=state)
        frame = load_policy_request_frame(ctx.store, frame_ref) if frame_ref is not None else None
        source_pack = expand_legal_source_pack(ctx, state, pack, frame)
        source_inputs = [
            InputRef(
                artifact_id=raw_ref.artifact_id,
                manifest_profile_sha256=raw_ref.manifest_profile_sha256,
                role="legal_candidate_pack",
            )
        ]
        if frame_ref is not None:
            source_inputs.append(
                InputRef(
                    artifact_id=frame_ref.artifact_id,
                    manifest_profile_sha256=frame_ref.manifest_profile_sha256,
                    role="policy_request_frame",
                )
            )
        pack_ref = persist_legal_source_pack(
            ctx.store,
            source_pack,
            inputs=source_inputs,
        )
        new_state = branch_state(state, write_paths=_SPEC.state_writes).state
        new_state.legal_source_pack_ref = pack_ref
        new_state.artifacts_index[ARTIFACT_LEGAL_SOURCE_PACK_REF] = pack_ref
        return NodeOutcome(
            status="ok",
            state=new_state,
            artifacts=[pack_ref],
            events=[
                NodeEvent(
                    level="info",
                    message="Legal source pack expanded.",
                    attrs={"source_bundles": len(source_pack.source_bundles)},
                )
            ],
        )


__all__ = ["ExpandLegalSourcePackNode"]
