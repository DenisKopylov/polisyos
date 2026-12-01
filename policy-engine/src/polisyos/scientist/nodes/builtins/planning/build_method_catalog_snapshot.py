"""Public planning build method catalog snapshot module API."""

from __future__ import annotations

from dataclasses import dataclass

from polisyos.core.artifacts import ArtifactRef, ensure_ir_artifact_store
from polisyos.core.components import Capability, ComponentId, ComponentKind, ComponentMetadata
from polisyos.foundry.methods import build_method_catalog_snapshot, persist_method_catalog_snapshot
from polisyos.foundry.methods.catalog import (
    ensure_all_methods_registered as ensure_causal_methods_registered,
)
from polisyos.foundry.methods.catalog.causal.capabilities import build_causal_capability_contract
from polisyos.ir.analytics.causal_capabilities import persist_causal_capability_contract
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_CAUSAL_CAPABILITY_CONTRACT_REF,
    ARTIFACT_METHOD_CATALOG_SNAPSHOT_REF,
)
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.protocol import NodeEvent, NodeOutcome, NodeSpec
from polisyos.scientist.orchestration.engine.state import ExperimentState
from polisyos.scientist.orchestration.engine.state_branching import branch_state

_METADATA = ComponentMetadata(
    component_id=ComponentId.parse("scientist.node_build_method_catalog_snapshot@1.0.0"),
    kind=ComponentKind.SCIENTIST_NODE,
    abi_targets={"world_abi": "1.x"},
    display_name="Build Method Catalog Snapshot",
    description="Capture live FoundryMethod catalog for prompting and preflight.",
    tags=["builtin", "planning", "methods"],
    capabilities=Capability.SCIENTIST_NODE,
)

_SPEC = NodeSpec(
    metadata=_METADATA,
    state_reads=["run_id"],
    state_writes=[
        "method_catalog_snapshot_ref",
        "causal_capability_contract_ref",
        "params.method_catalog_snapshot_ref",
        "params.causal_capability_hash",
        f"artifacts_index.{ARTIFACT_METHOD_CATALOG_SNAPSHOT_REF}",
        f"artifacts_index.{ARTIFACT_CAUSAL_CAPABILITY_CONTRACT_REF}",
    ],
    produces=[
        ARTIFACT_METHOD_CATALOG_SNAPSHOT_REF,
        ARTIFACT_CAUSAL_CAPABILITY_CONTRACT_REF,
    ],
)


@dataclass(frozen=True)
class BuildMethodCatalogSnapshotNode:
    """Planning DAG node that snapshots causal method capabilities before preflight.

    It writes the method-catalog snapshot and causal capability contract refs used
    to verify that the requested execution plan only targets supported methods.
    """

    @property
    def spec(self) -> NodeSpec:
        return _SPEC

    def execute(self, ctx: ExecutionContext, state: ExperimentState) -> NodeOutcome:
        ensure_causal_methods_registered()
        capability_contract = build_causal_capability_contract()
        ir_capability_ref = persist_causal_capability_contract(
            ensure_ir_artifact_store(ctx.store), capability_contract
        )
        capability_ref = ArtifactRef.model_validate(ir_capability_ref.model_dump(mode="json"))
        snapshot = build_method_catalog_snapshot(
            run_id=state.run_id,
            capability_contract=capability_contract,
        )
        snapshot_ref = persist_method_catalog_snapshot(ctx.store, snapshot)
        new_state = branch_state(state, write_paths=_SPEC.state_writes).state
        new_state.params["method_catalog_snapshot_ref"] = str(snapshot_ref.artifact_id)
        new_state.params["causal_capability_hash"] = capability_contract.dependency_fingerprint
        new_state.artifacts_index[ARTIFACT_METHOD_CATALOG_SNAPSHOT_REF] = snapshot_ref
        new_state.artifacts_index[ARTIFACT_CAUSAL_CAPABILITY_CONTRACT_REF] = capability_ref
        new_state.method_catalog_snapshot_ref = snapshot_ref
        new_state.causal_capability_contract_ref = capability_ref
        return NodeOutcome(
            status="ok",
            state=new_state,
            artifacts=[snapshot_ref, capability_ref],
            events=[
                NodeEvent(
                    level="info",
                    message="Method catalog snapshot captured",
                    attrs={
                        "method_count": len(snapshot.entries),
                        "causal_capability_hash": capability_contract.dependency_fingerprint,
                    },
                )
            ],
        )


__all__ = ["BuildMethodCatalogSnapshotNode"]
