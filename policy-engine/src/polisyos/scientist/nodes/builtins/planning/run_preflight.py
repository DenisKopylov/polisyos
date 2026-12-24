"""Public planning run preflight module API."""

from __future__ import annotations

from dataclasses import dataclass

from pydantic import ValidationError

from polisyos.core.artifacts import (
    ArtifactID,
    artifact_ref_for_manifest,
    validate_core_model_json_artifact,
)
from polisyos.core.artifacts.manifest import ArtifactRef, input_ref_from_artifact_ref
from polisyos.core.components import Capability, ComponentId, ComponentKind, ComponentMetadata
from polisyos.core.contracts.execution_plan import (
    ExecutionPlan,
    ExecutionPlanRef,
    MethodCatalogSnapshot,
    MethodCatalogSnapshotRef,
)
from polisyos.core.registry import RegistryBundleContent
from polisyos.scientist.nodes.builtins import errors as node_errors
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_EXECUTION_PLAN_REF,
    ARTIFACT_METHOD_CATALOG_SNAPSHOT_REF,
    ARTIFACT_PREFLIGHT_REPORT_REF,
    INPUT_EXECUTION_PLAN_REF,
    INPUT_REGISTRY_BUNDLE_REF,
    INPUT_TRINITY_BUNDLE_REF,
)
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.protocol import (
    NodeError,
    NodeEvent,
    NodeOutcome,
    NodeSpec,
)
from polisyos.scientist.orchestration.engine.state import ExperimentState
from polisyos.scientist.orchestration.engine.state_branching import branch_state
from polisyos.scientist.orchestration.llm.cycle import (
    persist_preflight_report,
    preflight_execution_plan,
)

_METADATA = ComponentMetadata(
    component_id=ComponentId.parse("scientist.node_run_preflight@1.0.0"),
    kind=ComponentKind.SCIENTIST_NODE,
    abi_targets={"world_abi": "1.x"},
    display_name="Run Preflight",
    description="Validate ExecutionPlan against live method catalog before execute.",
    tags=["builtin", "planning", "preflight"],
    capabilities=Capability.SCIENTIST_NODE,
)

_SPEC = NodeSpec(
    metadata=_METADATA,
    state_reads=[
        f"inputs.{INPUT_EXECUTION_PLAN_REF}",
        f"inputs.{INPUT_REGISTRY_BUNDLE_REF}",
        f"inputs.{INPUT_TRINITY_BUNDLE_REF}",
        f"artifacts_index.{ARTIFACT_EXECUTION_PLAN_REF}",
        f"artifacts_index.{ARTIFACT_METHOD_CATALOG_SNAPSHOT_REF}",
    ],
    state_writes=[
        "params.preflight_ready",
        "params.preflight_diagnostics",
        "params.preflight_report_ref",
        f"artifacts_index.{ARTIFACT_PREFLIGHT_REPORT_REF}",
        "preflight_report_ref",
    ],
    produces=[ARTIFACT_PREFLIGHT_REPORT_REF],
)

_PREFLIGHT_INPUT_LOAD_ERRORS = (
    OSError,
    RuntimeError,
    TypeError,
    ValueError,
    ValidationError,
)


@dataclass(frozen=True)
class RunPreflightNode:
    """Planning gate that checks the execution plan against the available method catalog.

    Requires an execution-plan ref and method-catalog snapshot, persists a preflight
    report, and writes readiness diagnostics that determine whether expensive runtime
    stages are allowed to proceed.
    """

    @property
    def spec(self) -> NodeSpec:
        return _SPEC

    def execute(self, ctx: ExecutionContext, state: ExperimentState) -> NodeOutcome:
        from polisyos.core.artifacts import load_core_json_artifact

        plan_ref = _resolve_execution_plan_ref(state)
        snapshot_ref = state.artifacts_index.get(ARTIFACT_METHOD_CATALOG_SNAPSHOT_REF)
        if plan_ref is None or snapshot_ref is None:
            error = NodeError(
                code=node_errors.ERROR_MISSING_INPUT,
                message="Preflight requires execution plan and method catalog snapshot",
                details={
                    "required": [INPUT_EXECUTION_PLAN_REF, ARTIFACT_METHOD_CATALOG_SNAPSHOT_REF],
                },
            )
            return NodeOutcome(status="fail", state=state, error=error)

        try:
            plan_ref = ExecutionPlanRef.model_validate(plan_ref.model_dump(mode="python"))
            snapshot_ref = MethodCatalogSnapshotRef.model_validate(
                snapshot_ref.model_dump(mode="python")
            )
            if (
                plan_ref.manifest_profile_sha256 is None
                or snapshot_ref.manifest_profile_sha256 is None
            ):
                raise ValueError("preflight_requires_exact_selected_plan_and_catalog_refs")
            plan_payload = load_core_json_artifact(ctx.store, plan_ref)
            snapshot_payload = load_core_json_artifact(ctx.store, snapshot_ref)
            plan = ExecutionPlan.model_validate(plan_payload)
            snapshot = MethodCatalogSnapshot.model_validate(snapshot_payload)
            candidate_ref = state.inputs.get(INPUT_TRINITY_BUNDLE_REF)
            if candidate_ref is not None:
                candidate_ref = _validate_preflight_candidate_binding(
                    ctx.store,
                    plan_ref=plan_ref,
                    candidate_ref=candidate_ref,
                )
            elif plan.method_dag:
                raise ValueError("preflight_selected_method_plan_candidate_missing")
            registry_bundle_ref, registry_content = _resolve_preflight_registry(
                ctx.store,
                explicit_ref=state.inputs.get(INPUT_REGISTRY_BUNDLE_REF),
                candidate_ref=candidate_ref,
            )
        except _PREFLIGHT_INPUT_LOAD_ERRORS as exc:
            error = NodeError(
                code=node_errors.ERROR_INVALID_STATE,
                message=f"Failed to load preflight inputs: {exc}",
            )
            return NodeOutcome(status="fail", state=state, error=error)

        report = preflight_execution_plan(
            plan,
            snapshot,
            registry_content=registry_content,
            registry_bundle_ref=registry_bundle_ref,
        )
        report.plan_ref = plan_ref
        report.catalog_snapshot_ref = snapshot_ref
        report_inputs = [
            input_ref_from_artifact_ref(plan_ref, role="execution_plan"),
            input_ref_from_artifact_ref(snapshot_ref, role="method_catalog_snapshot"),
        ]
        if registry_bundle_ref is not None:
            report_inputs.append(
                input_ref_from_artifact_ref(registry_bundle_ref, role="registry_bundle")
            )
        if candidate_ref is not None:
            report_inputs.append(
                input_ref_from_artifact_ref(candidate_ref, role="policy_candidate")
            )
        report_ref = persist_preflight_report(
            ctx.store,
            report,
            inputs=report_inputs,
        )
        new_state = branch_state(state, write_paths=_SPEC.state_writes).state
        new_state.params["preflight_ready"] = bool(report.ready_to_run)
        new_state.params["preflight_diagnostics"] = [
            row.model_dump(mode="json") for row in report.diagnostics
        ]
        new_state.params["preflight_report_ref"] = str(report_ref.artifact_id)
        new_state.artifacts_index[ARTIFACT_PREFLIGHT_REPORT_REF] = report_ref
        new_state.preflight_report_ref = report_ref
        event = NodeEvent(
            level="info" if report.ready_to_run else "warn",
            message=f"Preflight ready={str(report.ready_to_run).lower()}",
            attrs={"diagnostics": len(report.diagnostics)},
        )
        if not report.ready_to_run:
            error = NodeError(
                code=node_errors.ERROR_INVALID_STATE,
                message="Preflight validation failed",
                details={
                    "diagnostics": [item.model_dump(mode="json") for item in report.diagnostics]
                },
            )
            return NodeOutcome(
                status="fail",
                state=new_state,
                artifacts=[report_ref],
                events=[event],
                error=error,
            )
        return NodeOutcome(status="ok", state=new_state, artifacts=[report_ref], events=[event])


def _resolve_execution_plan_ref(state: ExperimentState) -> ArtifactRef | None:
    from_input = state.inputs.get(INPUT_EXECUTION_PLAN_REF)
    if from_input is not None:
        return from_input
    return state.artifacts_index.get(ARTIFACT_EXECUTION_PLAN_REF)


def _resolve_preflight_registry(
    store,
    *,
    explicit_ref: ArtifactRef | None,
    candidate_ref: ArtifactRef | None,
) -> tuple[ArtifactRef | None, RegistryBundleContent | None]:
    """Resolve the same selected registry that the candidate compiler will use."""
    from polisyos.core.registry import load_registry_bundle_content
    from polisyos.ir.trinity import TrinityBundle

    requested = explicit_ref
    if requested is None and candidate_ref is not None:
        candidate = validate_core_model_json_artifact(TrinityBundle, store, candidate_ref)
        registry_id = candidate.model_spec.registry_bundle_ref
        if registry_id is not None:
            requested = ArtifactRef(
                artifact_id=ArtifactID.model_validate(registry_id),
                kind="core.registry_bundle",
                media_type="application/json",
            )
    if requested is None:
        return None, None
    if requested.kind != "core.registry_bundle" or requested.media_type != "application/json":
        raise ValueError("preflight_registry_bundle_ref_invalid")
    manifest = store.get_manifest(requested)
    exact_ref = artifact_ref_for_manifest(manifest)
    if (
        exact_ref.kind != "core.registry_bundle"
        or exact_ref.media_type != "application/json"
        or exact_ref.manifest_profile_sha256 is None
        or (
            requested.manifest_profile_sha256 is not None
            and requested.manifest_profile_sha256 != exact_ref.manifest_profile_sha256
        )
    ):
        raise ValueError("preflight_registry_bundle_selected_profile_mismatch")
    return exact_ref, load_registry_bundle_content(store, exact_ref)


def _validate_preflight_candidate_binding(
    store,
    *,
    plan_ref: ExecutionPlanRef,
    candidate_ref: ArtifactRef,
) -> ArtifactRef:
    """Require the selected plan and candidate to share the exact CAS profiles."""
    from polisyos.core.artifacts import validate_core_model_json_artifact
    from polisyos.ir.trinity import TrinityBundle

    if (
        candidate_ref.kind != "ir.trinity_bundle"
        or candidate_ref.media_type != "application/json"
        or candidate_ref.manifest_profile_sha256 is None
    ):
        raise ValueError("preflight_requires_exact_selected_candidate_ref")
    candidate_manifest = store.get_manifest(candidate_ref)
    exact_candidate_ref = artifact_ref_for_manifest(candidate_manifest)
    if (
        exact_candidate_ref.artifact_id != candidate_ref.artifact_id
        or exact_candidate_ref.kind != candidate_ref.kind
        or exact_candidate_ref.media_type != candidate_ref.media_type
        or exact_candidate_ref.manifest_profile_sha256 != candidate_ref.manifest_profile_sha256
    ):
        raise ValueError("preflight_candidate_selected_profile_mismatch")
    validate_core_model_json_artifact(TrinityBundle, store, exact_candidate_ref)
    plan_manifest = store.get_manifest(plan_ref)
    candidate_edges = [item for item in plan_manifest.inputs if item.role == "policy_candidate"]
    if (
        len(candidate_edges) != 1
        or candidate_edges[0].artifact_id != exact_candidate_ref.artifact_id
        or candidate_edges[0].manifest_profile_sha256 != exact_candidate_ref.manifest_profile_sha256
    ):
        raise ValueError("preflight_plan_candidate_profile_mismatch")
    return exact_candidate_ref


__all__ = ["RunPreflightNode"]
