"""Public planning run preflight module API."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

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
    GraphIdentificationOutcome,
    MethodCatalogSnapshot,
    MethodCatalogSnapshotRef,
    PreflightDiagnostic,
    PreflightReport,
)
from polisyos.core.contracts.scientist import (
    DiscoveryTaskProfileRef,
    GraphHypothesisRef,
    GraphHypothesisSetRef,
)
from polisyos.core.registry import RegistryBundleContent
from polisyos.ir.analytics.causal_queries import CausalQuery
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

if TYPE_CHECKING:
    from polisyos.scientist.methods.discovery.schema import GraphHypothesis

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
            graph_hypothesis_binding = _resolve_preflight_graph_hypothesis_binding(
                ctx.store,
                plan_run_id=plan.run_id,
                plan_query=plan.causal_query,
                task_profile_ref=plan.discovery_task_profile_ref,
                hypothesis_set_ref=plan.graph_hypothesis_set_ref,
            )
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
        if graph_hypothesis_binding is not None:
            from polisyos.scientist.methods.discovery.utility_judge import (
                IDENTIFICATION_SOURCE_ALGORITHM_VERSION,
                identify_hypothesis_identification_status,
            )

            (
                task_profile_ref,
                hypothesis_set_ref,
                hypothesis_rows,
                family_coverage,
                skipped_families,
            ) = graph_hypothesis_binding
            identification_outcomes: list[GraphIdentificationOutcome] = []
            for hypothesis_ref, hypothesis in hypothesis_rows:
                try:
                    projection = identify_hypothesis_identification_status(
                        hypothesis,
                        plan.causal_query,
                    )
                    outcome = GraphIdentificationOutcome(
                        graph_hypothesis_ref=hypothesis_ref,
                        hypothesis_id=hypothesis.hypothesis_id,
                        identification_algorithm_version=IDENTIFICATION_SOURCE_ALGORITHM_VERSION,
                        identification_status=projection.identification_status,
                        identifiability_score=projection.identifiability_score,
                        reasons=list(projection.reasons),
                        warnings=list(projection.warnings),
                        blocking_certificates=list(projection.blocking_certificates),
                    )
                except (RuntimeError, TypeError, ValueError):
                    outcome = GraphIdentificationOutcome(
                        graph_hypothesis_ref=hypothesis_ref,
                        hypothesis_id=hypothesis.hypothesis_id,
                        identification_algorithm_version=IDENTIFICATION_SOURCE_ALGORITHM_VERSION,
                        identification_status="verification_error",
                        identifiability_score=0.0,
                        reasons=["identification:verification_error"],
                        blocking_certificates=[
                            "The persisted graph candidate could not be checked by the current "
                            "identification projection."
                        ],
                    )
                identification_outcomes.append(outcome)
            identified_count = sum(
                item.identification_status == "identified" for item in identification_outcomes
            )
            graph_identification_status = (
                "all_retained_candidates_identified"
                if identified_count == len(identification_outcomes)
                else "partially_identified_candidate_set"
                if identified_count
                else "no_retained_candidate_fully_identified"
            )
            candidate_scope_diagnostic = PreflightDiagnostic(
                code="execution_plan.graph_identification_candidate_scope",
                severity="warning",
                message=(
                    "Identification results cover only the exact persisted candidate set. They "
                    "do not establish set completeness or a common estimand across candidates."
                ),
                path=["graph_hypothesis_set_ref"],
                data={
                    "scope": "retained_candidate_hypotheses_only",
                    "aggregate_status": graph_identification_status,
                    "candidate_count": len(identification_outcomes),
                    "identified_count": identified_count,
                    "family_coverage": family_coverage,
                    "skipped_families": skipped_families,
                    "candidate_outcomes": [
                        item.model_dump(mode="json") for item in identification_outcomes
                    ],
                },
            )
            diagnostics = [*report.diagnostics, candidate_scope_diagnostic]
            candidate_set_identified = (
                graph_identification_status == "all_retained_candidates_identified"
            )
            if not candidate_set_identified:
                diagnostics.append(
                    PreflightDiagnostic(
                        code="execution_plan.graph_candidate_identification_limited",
                        severity="error",
                        message=(
                            "At least one retained graph candidate is partial, blocked, or "
                            "uncheckable. The plan is not ready under this candidate set."
                        ),
                        path=["graph_hypothesis_set_ref"],
                        data={
                            "aggregate_status": graph_identification_status,
                            "identified_count": identified_count,
                            "candidate_count": len(identification_outcomes),
                            "limited_candidate_ids": [
                                item.hypothesis_id
                                for item in identification_outcomes
                                if item.identification_status != "identified"
                            ],
                        },
                    )
                )
            report = PreflightReport.model_validate(
                {
                    **report.model_dump(mode="python"),
                    "schema_version": "1.4",
                    "discovery_task_profile_ref": task_profile_ref,
                    "graph_hypothesis_set_ref": hypothesis_set_ref,
                    "graph_identification_status": graph_identification_status,
                    "graph_identification_scope": "retained_candidate_hypotheses_only",
                    "graph_identification_outcomes": identification_outcomes,
                    "ready_to_run": report.ready_to_run and candidate_set_identified,
                    "diagnostics": diagnostics,
                }
            )
        report_inputs = [
            input_ref_from_artifact_ref(plan_ref, role="execution_plan"),
            input_ref_from_artifact_ref(snapshot_ref, role="method_catalog_snapshot"),
        ]
        if graph_hypothesis_binding is not None:
            task_profile_ref, hypothesis_set_ref, hypothesis_rows, _, _ = graph_hypothesis_binding
            report_inputs.extend(
                [
                    input_ref_from_artifact_ref(
                        task_profile_ref,
                        role="discovery_task_profile",
                    ),
                    input_ref_from_artifact_ref(
                        hypothesis_set_ref,
                        role="graph_hypothesis_set",
                    ),
                    *[
                        input_ref_from_artifact_ref(hypothesis_ref, role="graph_hypothesis")
                        for hypothesis_ref, _ in hypothesis_rows
                    ],
                ]
            )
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


def _resolve_preflight_graph_hypothesis_binding(
    store,
    *,
    plan_run_id: str | None,
    plan_query: CausalQuery | None,
    task_profile_ref: DiscoveryTaskProfileRef | None,
    hypothesis_set_ref: GraphHypothesisSetRef | None,
) -> (
    tuple[
        DiscoveryTaskProfileRef,
        GraphHypothesisSetRef,
        list[tuple[GraphHypothesisRef, GraphHypothesis]],
        dict[str, int],
        list[str],
    ]
    | None
):
    """Verify a plan's graph candidates share one exact persisted causal-query profile."""
    if task_profile_ref is None and hypothesis_set_ref is None:
        return None
    if task_profile_ref is None or hypothesis_set_ref is None:
        raise ValueError("preflight_graph_hypothesis_binding_incomplete")

    from polisyos.scientist.methods.discovery.output import (
        DISCOVERY_TASK_PROFILE_SCHEMA_NAME,
        GRAPH_HYPOTHESIS_SET_SCHEMA_NAME,
        load_discovery_task_profile,
        load_graph_hypothesis_set,
    )
    from polisyos.scientist.methods.discovery.schema import (
        GRAPH_HYPOTHESIS_SCHEMA_NAME,
        GRAPH_HYPOTHESIS_SCHEMA_VERSION,
        load_graph_hypothesis,
    )

    exact_task_profile_ref, _ = _require_exact_discovery_artifact_ref(
        store,
        ref=task_profile_ref,
        ref_type=DiscoveryTaskProfileRef,
        expected_kind="scientist.discovery_task_profile",
        expected_media_type="application/json",
        schema_name=DISCOVERY_TASK_PROFILE_SCHEMA_NAME,
        schema_version="1.0",
        error_code="preflight_task_profile",
    )
    exact_hypothesis_set_ref, hypothesis_set_manifest = _require_exact_discovery_artifact_ref(
        store,
        ref=hypothesis_set_ref,
        ref_type=GraphHypothesisSetRef,
        expected_kind="scientist.graph_hypothesis_set",
        expected_media_type="application/json",
        schema_name=GRAPH_HYPOTHESIS_SET_SCHEMA_NAME,
        schema_version="1.0",
        error_code="preflight_graph_hypothesis_set",
    )

    task_profile_edges = [
        item for item in hypothesis_set_manifest.inputs if item.role == "discovery_task_profile"
    ]
    if (
        len(task_profile_edges) != 1
        or task_profile_edges[0].artifact_id != exact_task_profile_ref.artifact_id
        or task_profile_edges[0].manifest_profile_sha256
        != exact_task_profile_ref.manifest_profile_sha256
    ):
        raise ValueError("preflight_graph_hypothesis_set_task_profile_mismatch")

    task_profile = load_discovery_task_profile(store, exact_task_profile_ref)
    if task_profile.causal_query is None:
        raise ValueError("preflight_graph_hypothesis_task_profile_query_missing")
    if plan_query is None or plan_query != task_profile.causal_query:
        raise ValueError("preflight_graph_hypothesis_query_mismatch")
    if plan_run_id != task_profile.run_id:
        raise ValueError("preflight_graph_hypothesis_plan_run_mismatch")
    hypothesis_set = load_graph_hypothesis_set(store, exact_hypothesis_set_ref)
    declared_run_id = hypothesis_set.metadata.get("run_id")
    declared_task_id = hypothesis_set.metadata.get("task_id")
    if (declared_run_id is not None and declared_run_id != task_profile.run_id) or (
        declared_task_id is not None and declared_task_id != task_profile.task_id
    ):
        raise ValueError("preflight_graph_hypothesis_task_profile_identity_mismatch")
    if not hypothesis_set.graph_hypothesis_refs:
        raise ValueError("preflight_graph_hypothesis_set_empty")

    from polisyos.scientist.methods.discovery.schema import GraphHypothesis

    hypothesis_ids: set[str] = set()
    hypothesis_rows: list[tuple[GraphHypothesisRef, GraphHypothesis]] = []
    for hypothesis_ref in hypothesis_set.graph_hypothesis_refs:
        exact_hypothesis_ref, _ = _require_exact_discovery_artifact_ref(
            store,
            ref=hypothesis_ref,
            ref_type=GraphHypothesisRef,
            expected_kind="scientist.graph_hypothesis",
            expected_media_type="application/json",
            schema_name=GRAPH_HYPOTHESIS_SCHEMA_NAME,
            schema_version=GRAPH_HYPOTHESIS_SCHEMA_VERSION,
            error_code="preflight_graph_hypothesis",
        )
        hypothesis = load_graph_hypothesis(store, exact_hypothesis_ref)
        if hypothesis.hypothesis_id in hypothesis_ids:
            raise ValueError("preflight_graph_hypothesis_id_duplicate")
        hypothesis_ids.add(hypothesis.hypothesis_id)
        hypothesis_rows.append((exact_hypothesis_ref, hypothesis))

    declared_count = hypothesis_set.metadata.get("n_hypotheses")
    if declared_count is not None and (
        type(declared_count) is not int or declared_count != len(hypothesis_ids)
    ):
        raise ValueError("preflight_graph_hypothesis_count_mismatch")

    return (
        exact_task_profile_ref,
        exact_hypothesis_set_ref,
        hypothesis_rows,
        dict(hypothesis_set.family_coverage),
        sorted(hypothesis_set.skipped_families),
    )


def _require_exact_discovery_artifact_ref(
    store,
    *,
    ref: ArtifactRef,
    ref_type: type[ArtifactRef],
    expected_kind: str,
    expected_media_type: str,
    schema_name: str,
    schema_version: str,
    error_code: str,
) -> tuple[ArtifactRef, object]:
    """Require a discovered artifact's canonical resource type and exact CAS profile."""
    if ref.kind != expected_kind or ref.media_type != expected_media_type:
        raise ValueError(f"{error_code}_type_mismatch")
    if ref.manifest_profile_sha256 is None:
        raise ValueError(f"{error_code}_profile_missing")
    manifest = store.get_manifest(ref)
    if manifest.kind != expected_kind or manifest.media_type != expected_media_type:
        raise ValueError(f"{error_code}_type_mismatch")
    exact_ref = ref_type.model_validate(
        artifact_ref_for_manifest(manifest).model_dump(mode="python")
    )
    if (
        exact_ref.artifact_id != ref.artifact_id
        or exact_ref.kind != ref.kind
        or exact_ref.media_type != ref.media_type
        or exact_ref.manifest_profile_sha256 != ref.manifest_profile_sha256
    ):
        raise ValueError(f"{error_code}_profile_mismatch")
    declared_schema = manifest.artifact_schema
    if (
        declared_schema is None
        or declared_schema.name != schema_name
        or declared_schema.version != schema_version
    ):
        raise ValueError(f"{error_code}_schema_mismatch")
    return exact_ref, manifest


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
