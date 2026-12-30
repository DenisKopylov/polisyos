"""Public scientist llm cycle module API."""

from __future__ import annotations

import graphlib
import hashlib
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from polisyos.core.artifacts import artifact_manifest_profile_sha256, artifact_ref_for_manifest
from polisyos.core.artifacts.manifest import (
    ArtifactRef,
    ArtifactTenantContextInfo,
    InputRef,
    SchemaInfo,
    input_ref_from_artifact_ref,
)
from polisyos.core.artifacts.protocol import require_return_selected_profile_writer
from polisyos.core.artifacts.write_contract import ArtifactWriteOptions
from polisyos.core.canon import CanonSpec, fingerprint
from polisyos.core.contracts import (
    MethodOutputInputPortSource,
    RegistrySlotInputPortSource,
    ResolvedLimit,
    verify_limit,
)
from polisyos.core.contracts.execution_plan import (
    DEFAULT_ITERATION_RESUME_PAGE_SIZE,
    BudgetSpec,
    EvaluatorObjection,
    EvaluatorReport,
    EvaluatorReportRef,
    EvaluatorScores,
    EvaluatorVerdict,
    ExecutionPlan,
    ExecutionPlanRef,
    ExpectedOutputSpec,
    GovernanceConstraint,
    IterationDecisionContext,
    IterationObjectionEntry,
    IterationResumeAssessment,
    IterationResumePage,
    IterationResumePageCursor,
    IterationResumeReadProfile,
    IterationState,
    IterationStateRef,
    MethodCatalogEntry,
    MethodCatalogSnapshot,
    MethodDagEdge,
    MethodDagNode,
    MethodPreconditionOutcome,
    NormalizedMethodDependencies,
    NormalizedMethodInputBinding,
    NormalizedMethodOutputBinding,
    PlanDataNeed,
    PreflightDiagnostic,
    PreflightReport,
    PreflightReportRef,
    ReproducibilityManifest,
    ReproducibilityManifestRef,
    StopCriteria,
)
from polisyos.core.registry import RegistryBundleContent
from polisyos.foundry.methods import MethodRegistry, resolve_selected_method_entry
from polisyos.foundry.methods.base import parse_fqn
from polisyos.foundry.methods.selection import (
    method_selection_payload,
    suggest_plan_node_alternatives,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from polisyos.core.artifacts.protocol import ArtifactStore
    from polisyos.core.contracts.control import DataNeed


def build_default_execution_plan(
    *,
    run_id: str,
    data_needs: list[DataNeed],
    method_dag: list[MethodDagNode] | None = None,
    params: dict[str, Any] | None = None,
    max_iterations: int = 3,
    run_budget_usd: float | None = None,
    per_model_budget_usd: float | None = None,
    schema_version: str = "1.0",
    governance_constraints: list[dict[str, Any]] | None = None,
    expected_outputs: list[dict[str, Any]] | None = None,
) -> ExecutionPlan:
    """Build a typed execution plan with an optional explicit wire version.

    Args:
        run_id: Identifier for the planning run.
        data_needs: Data requirements retained with the plan.
        method_dag: Typed method nodes selected for candidate execution.
        params: Additional plan-level parameters.
        max_iterations: Maximum permitted iterations.
        run_budget_usd: Optional overall budget bound.
        per_model_budget_usd: Optional per-model budget bound.
        schema_version: ExecutionPlan version; existing callers default to 1.0.
        governance_constraints: Typed governance constraints as mappings.
        expected_outputs: Expected outputs as mappings.

    Returns:
        A validated execution-plan candidate.
    """
    payload_needs = [
        PlanDataNeed(
            metric=item.metric,
            geography=item.geography,
            time_start=item.time_start,
            time_end=item.time_end,
            granularity=item.granularity,
            quality_min=item.quality_min,
            purpose=item.purpose,
        )
        for item in data_needs
    ]
    return ExecutionPlan(
        schema_version=schema_version,
        plan_id=f"plan_{run_id}_{datetime.now(UTC).strftime('%Y%m%d%H%M%S')}",
        run_id=run_id,
        iteration=1,
        data_needs=payload_needs,
        method_dag=list(method_dag or []),
        params=dict(params or {}),
        budgets=BudgetSpec(
            max_iterations=max(1, int(max_iterations)),
            run_budget_usd=run_budget_usd,
            per_model_budget_usd=per_model_budget_usd,
        ),
        stop_criteria=StopCriteria(),
        governance_constraints=[
            GovernanceConstraint.model_validate(item) for item in list(governance_constraints or [])
        ],
        expected_outputs=[
            ExpectedOutputSpec.model_validate(item) for item in list(expected_outputs or [])
        ],
    )


def _plan_nodes_for_method_selection(plan: ExecutionPlan) -> tuple[MethodDagNode, ...]:
    """Project every persisted plan dependency into the advisor's node view."""
    node_ids = {node.node_id for node in plan.method_dag}
    dependencies = {node.node_id: set(node.depends_on) for node in plan.method_dag}
    try:
        edges = plan.normalized_method_edges()
    except (TypeError, ValueError):
        edges = plan.method_edges
    for edge in edges:
        if edge.relation == "depends_on" and edge.dst in dependencies:
            dependencies[edge.dst].add(edge.src)

    for node in plan.method_dag:
        for source in (node.input_ports or {}).values():
            if (
                isinstance(source, MethodOutputInputPortSource)
                and source.producer_node_id in node_ids
            ):
                dependencies[node.node_id].add(source.producer_node_id)

    return tuple(
        node.model_copy(update={"depends_on": sorted(dependencies[node.node_id])})
        for node in plan.method_dag
    )


def _alternative_preserves_method_output_bindings(
    plan: ExecutionPlan,
    *,
    node: MethodDagNode,
    alternative: MethodCatalogEntry,
    registry: MethodRegistry,
    registry_content: RegistryBundleContent | None,
) -> bool:
    """Check a proposed substitution against the real linked method ABI."""
    selected = resolve_selected_method_entry(alternative.fqn, registry=registry)
    if selected is None:
        return False
    signature = selected.signature
    alternative_node = node.model_copy(
        update={
            "method_fqn": signature.fqn,
            "method_version": signature.version,
            "backend": signature.execution_backend.value,
            "reads_slots": sorted(signature.input_slot_names),
            "writes_slots": sorted(signature.output_slot_names),
        }
    )
    candidate_plan = plan.model_copy(
        update={
            "method_dag": [
                alternative_node if item.node_id == node.node_id else item
                for item in plan.method_dag
            ]
        }
    )
    try:
        from polisyos.foundry.compile import resolve_method_output_input_bindings

        resolve_method_output_input_bindings(
            candidate_plan,
            registry=registry,
            registry_content=registry_content,
            allow_method_output=True,
        )
    except (TypeError, ValueError):
        return False
    return True


def _suggest_preflight_alternatives(
    plan: ExecutionPlan,
    catalog: MethodCatalogSnapshot,
    *,
    node: MethodDagNode,
    target_entry: MethodCatalogEntry | None = None,
    target_fqn: str | None = None,
    limit: int = 3,
    registry: MethodRegistry,
    registry_content: RegistryBundleContent | None,
) -> list[MethodCatalogEntry]:
    """Suggest catalog alternatives that fit the plan's actual dataflow."""
    projected = _plan_nodes_for_method_selection(plan)
    ranked_node = next(item for item in projected if item.node_id == node.node_id)
    explicit_links = any(
        isinstance(source, MethodOutputInputPortSource)
        for item in plan.method_dag
        for source in (item.input_ports or {}).values()
    )
    # A rejected suggestion cannot consume one of the displayed positions.
    # Rank the finite catalog once and stop resolving as soon as the list is full.
    rank_limit = len(catalog.entries) if explicit_links else limit
    candidates = suggest_plan_node_alternatives(
        catalog,
        node=ranked_node,
        plan_nodes=projected,
        target_entry=target_entry,
        target_fqn=target_fqn,
        limit=rank_limit,
        registry=registry,
    )
    if target_fqn is not None:
        candidates = _prepend_namespace_migration_alternatives(
            candidates,
            catalog_entries={item.fqn: item for item in catalog.entries},
            target_fqn=target_fqn,
            limit=rank_limit,
        )
    accepted: list[MethodCatalogEntry] = []
    for candidate in candidates:
        if len(accepted) >= limit:
            break
        if not explicit_links or _alternative_preserves_method_output_bindings(
            plan,
            node=node,
            alternative=candidate,
            registry=registry,
            registry_content=registry_content,
        ):
            accepted.append(candidate)
    return accepted


def preflight_execution_plan(
    plan: ExecutionPlan,
    catalog: MethodCatalogSnapshot,
    *,
    registry: MethodRegistry | None = None,
    registry_provider: Callable[[], MethodRegistry] | None = None,
    registry_content: RegistryBundleContent | None = None,
    registry_bundle_ref: ArtifactRef | None = None,
) -> PreflightReport:
    """Validate method identities and resolve one dependency/port graph."""
    diagnostics: list[PreflightDiagnostic] = []
    if registry is None:
        registry = (
            registry_provider() if registry_provider is not None else MethodRegistry.get_instance()
        )

    if plan.schema_version not in ExecutionPlan.SUPPORTED_SCHEMA_VERSIONS:
        diagnostics.append(
            PreflightDiagnostic(
                code="execution_plan.schema_unsupported",
                severity="blocker",
                message=f"Execution plan schema {plan.schema_version!r} is unsupported",
                path=["schema_version"],
            )
        )

    catalog_entries = {entry.fqn: entry for entry in catalog.entries}
    method_precondition_outcomes: list[MethodPreconditionOutcome] = []
    can_resolve_method_dataflow = True
    if len(catalog_entries) != len(catalog.entries):
        diagnostics.append(
            PreflightDiagnostic(
                code="method_catalog.duplicate_method_fqn",
                severity="blocker",
                message="Method catalog snapshot contains duplicate method FQNs",
                path=["entries"],
            )
        )

    plan_node_ids = {node.node_id for node in plan.method_dag}
    for node in plan.method_dag:
        invalid_skip_targets = (
            set(node.skip_if_failed) - plan_node_ids
            if len(node.skip_if_failed) == len(set(node.skip_if_failed))
            else set(node.skip_if_failed)
        )
        if node.node_id in node.skip_if_failed:
            invalid_skip_targets.add(node.node_id)
        if invalid_skip_targets:
            diagnostics.append(
                PreflightDiagnostic(
                    code="method_plan.skip_if_failed_target_invalid",
                    severity="blocker",
                    message="Method skip-if-failed controls must name distinct other plan nodes",
                    path=["method_dag", node.node_id, "skip_if_failed"],
                    data={"invalid_targets": sorted(invalid_skip_targets)},
                )
            )

    for node in plan.method_dag:
        try:
            _, _, fqn_version = parse_fqn(node.method_fqn)
        except ValueError as exc:
            can_resolve_method_dataflow = False
            diagnostics.append(
                PreflightDiagnostic(
                    code="method_catalog.method_fqn_invalid",
                    severity="error",
                    message=f"Method FQN is not exact and versioned: {exc}",
                    path=["method_dag", node.node_id, "method_fqn"],
                )
            )
            continue
        entry = catalog_entries.get(node.method_fqn)
        if entry is None:
            can_resolve_method_dataflow = False
            alternatives = _suggest_preflight_alternatives(
                plan,
                catalog,
                node=node,
                target_fqn=node.method_fqn,
                limit=3,
                registry=registry,
                registry_content=registry_content,
            )
            diagnostics.append(
                PreflightDiagnostic(
                    code="method_catalog.method_missing",
                    severity="error",
                    message=f"Method '{node.method_fqn}' not found in method catalog snapshot",
                    path=["method_dag", node.node_id, "method_fqn"],
                    replanning_hints=[
                        "Choose an exact method FQN from the bound catalog snapshot",
                    ],
                    data={"alternative_methods": method_selection_payload(alternatives)},
                )
            )
            continue
        if fqn_version != entry.version or (
            node.method_version is not None and node.method_version != entry.version
        ):
            can_resolve_method_dataflow = False
            diagnostics.append(
                PreflightDiagnostic(
                    code="method_catalog.method_version_mismatch",
                    severity="error",
                    message=(
                        f"Plan version for '{node.method_fqn}' does not match the bound catalog "
                        f"version {entry.version!r}"
                    ),
                    path=["method_dag", node.node_id, "method_version"],
                    data={
                        "fqn_version": fqn_version,
                        "plan_method_version": node.method_version,
                        "catalog_method_version": entry.version,
                    },
                )
            )
        if entry.runnable is False:
            alternatives = _suggest_preflight_alternatives(
                plan,
                catalog,
                node=node,
                target_entry=entry,
                limit=3,
                registry=registry,
                registry_content=registry_content,
            )
            diagnostics.append(
                PreflightDiagnostic(
                    code="method_catalog.method_unavailable",
                    severity="error",
                    message=(
                        f"Method '{node.method_fqn}' is not runnable in the current runtime: "
                        f"{entry.disabled_reasons}"
                    ),
                    path=["method_dag", node.node_id, "method_fqn"],
                    data={
                        "disabled_reasons": list(entry.disabled_reasons),
                        "dependency_posture": dict(entry.dependency_posture),
                        "capability_matrix": dict(entry.capability_matrix),
                        "alternative_methods": method_selection_payload(alternatives),
                    },
                )
            )
        if entry.causal_available is False:
            alternatives = _suggest_preflight_alternatives(
                plan,
                catalog,
                node=node,
                target_entry=entry,
                limit=3,
                registry=registry,
                registry_content=registry_content,
            )
            diagnostics.append(
                PreflightDiagnostic(
                    code="method_catalog.causal_capability_unavailable",
                    severity="error",
                    message=(
                        f"Method '{node.method_fqn}' requires unavailable causal runtime "
                        f"capabilities: {entry.causal_capability_requirements}"
                    ),
                    path=["method_dag", node.node_id, "method_fqn"],
                    data={
                        "causal_requirements": list(entry.causal_capability_requirements),
                        "disabled_reasons": list(entry.causal_disabled_reasons),
                        "causal_capability_hash": catalog.causal_capability_hash,
                        "alternative_methods": method_selection_payload(alternatives),
                    },
                )
            )
        try:
            selected_method = resolve_selected_method_entry(
                node.method_fqn,
                version=node.method_version,
                registry=registry,
            )
        except ValueError as exc:
            can_resolve_method_dataflow = False
            diagnostics.append(
                PreflightDiagnostic(
                    code="method_registry.identity_invalid",
                    severity="blocker",
                    message=f"Selected method identity could not be reconciled: {exc}",
                    path=["method_dag", node.node_id, "method_fqn"],
                )
            )
            continue
        if selected_method is None:
            can_resolve_method_dataflow = False
            continue
        signature = selected_method.signature
        if node.backend is not None and node.backend != signature.execution_backend.value:
            can_resolve_method_dataflow = False
            diagnostics.append(
                PreflightDiagnostic(
                    code="method_plan.backend_mismatch",
                    severity="blocker",
                    message="The planned backend does not match the registered method signature",
                    path=["method_dag", node.node_id, "backend"],
                    data={
                        "planned_backend": node.backend,
                        "registered_backend": signature.execution_backend.value,
                    },
                )
            )
        if node.reads_slots and set(node.reads_slots) != set(signature.input_slot_names):
            can_resolve_method_dataflow = False
            diagnostics.append(
                PreflightDiagnostic(
                    code="method_plan.input_slots_mismatch",
                    severity="blocker",
                    message="The planned input ports do not match the registered method signature",
                    path=["method_dag", node.node_id, "reads_slots"],
                    data={
                        "planned_slots": sorted(node.reads_slots),
                        "registered_slots": sorted(signature.input_slot_names),
                    },
                )
            )
        if node.writes_slots and set(node.writes_slots) != set(signature.output_slot_names):
            can_resolve_method_dataflow = False
            diagnostics.append(
                PreflightDiagnostic(
                    code="method_plan.output_slots_mismatch",
                    severity="blocker",
                    message="The planned output ports do not match the registered method signature",
                    path=["method_dag", node.node_id, "writes_slots"],
                    data={
                        "planned_slots": sorted(node.writes_slots),
                        "registered_slots": sorted(signature.output_slot_names),
                    },
                )
            )
        if not _catalog_entry_matches_method_signature(entry, signature):
            can_resolve_method_dataflow = False
            diagnostics.append(
                PreflightDiagnostic(
                    code="method_catalog.signature_projection_mismatch",
                    severity="blocker",
                    message=(
                        "The bound catalog's typed method ports, parameters, or execution "
                        "identity do not match the registered signature"
                    ),
                    path=["method_dag", node.node_id, "method_fqn"],
                    data={"catalog_snapshot_id": catalog.snapshot_id},
                )
            )
        if entry.method_preconditions != list(signature.preconditions):
            diagnostics.append(
                PreflightDiagnostic(
                    code="method_catalog.preconditions_mismatch",
                    severity="blocker",
                    message=(
                        "The bound catalog's typed preconditions do not match the registered "
                        "method signature"
                    ),
                    path=["method_dag", node.node_id, "method_preconditions"],
                )
            )
        for precondition in signature.preconditions:
            method_precondition_outcomes.append(
                MethodPreconditionOutcome(
                    requirement_id=precondition.requirement_id,
                    requirement_version=precondition.version,
                    method_node_id=node.node_id,
                    method_fqn=signature.fqn,
                    method_version=signature.version,
                    method_signature_digest=signature.abi_digest(),
                    status="unknown",
                    reason_code="precondition_evidence_not_reconciled",
                )
            )
            diagnostics.append(
                PreflightDiagnostic(
                    code="method_precondition.evidence_not_reconciled",
                    severity=(
                        "blocker" if precondition.unknown_disposition == "blocked" else "warning"
                    ),
                    message=(
                        f"Precondition '{precondition.requirement_id}@{precondition.version}' "
                        "has no independently reconciled evidence artifact"
                    ),
                    path=["method_dag", node.node_id, "preconditions", precondition.requirement_id],
                    data={
                        "checker_fqn": precondition.checker_fqn,
                        "evidence_kind": precondition.evidence_kind,
                        "unknown_disposition": precondition.unknown_disposition,
                        "violated_disposition": precondition.violated_disposition,
                    },
                )
            )

    normalized_dependencies: NormalizedMethodDependencies | None = None
    normalized_plan: ExecutionPlan | None = None
    try:
        normalized_plan = plan.with_normalized_method_edges()
    except (TypeError, ValueError) as exc:
        reason = str(exc)
        if "endpoint_missing" in reason:
            code = "method_dag.missing_dependency"
        elif "cycle" in reason:
            code = "method_dag.cycle_detected"
        else:
            code = "method_dag.normalization_failed"
        diagnostics.append(
            PreflightDiagnostic(
                code=code,
                severity="blocker",
                message=f"Method dependencies could not be normalized: {reason}",
                path=["method_dag", "method_edges"],
                data={"normalization_error": reason},
            )
        )

    dependency_cycle_detected = False
    if normalized_plan is not None:
        graph = {node.node_id: set() for node in normalized_plan.method_dag}
        for edge in normalized_plan.normalized_method_edges():
            graph[edge.dst].add(edge.src)
        try:
            _ = list(graphlib.TopologicalSorter(graph).static_order())
        except (graphlib.CycleError, ValueError) as exc:
            dependency_cycle_detected = True
            diagnostics.append(
                PreflightDiagnostic(
                    code="method_dag.cycle_detected",
                    severity="blocker",
                    message=f"Method DAG is cyclic: {exc}",
                    path=["method_dag"],
                    replanning_hints=["Break cycles; keep the normalized dependency graph acyclic"],
                )
            )

    if (
        normalized_plan is not None
        and can_resolve_method_dataflow
        and not dependency_cycle_detected
    ):
        try:
            from polisyos.foundry.compile import resolve_method_output_input_bindings

            resolution = resolve_method_output_input_bindings(
                normalized_plan,
                registry=registry,
                registry_content=registry_content,
                allow_method_output=True,
            )
        except (TypeError, ValueError) as exc:
            reason = str(exc)
            code = (
                "method_dag.cycle_detected"
                if "dependency_cycle" in reason
                else "method_dataflow.invalid"
            )
            diagnostics.append(
                PreflightDiagnostic(
                    code=code,
                    severity="blocker",
                    message=f"Method dependency and port checks failed: {reason}",
                    path=["method_dag"],
                    data={"resolution_error": reason},
                )
            )
        else:
            if registry_content is None and any(
                isinstance(source, RegistrySlotInputPortSource)
                for source_map in resolution.input_sources.values()
                for source in source_map.values()
            ):
                diagnostics.append(
                    PreflightDiagnostic(
                        code="method_dataflow.registry_snapshot_unavailable",
                        severity="blocker",
                        message=(
                            "Registry-slot inputs require the exact selected registry bundle "
                            "before the plan can be ready"
                        ),
                        path=["method_dag", "input_ports"],
                    )
                )
            input_bindings = tuple(
                NormalizedMethodInputBinding(
                    consumer_node_id=node_id,
                    input_port=input_port,
                    source=source,
                )
                for node_id, source_map in sorted(resolution.input_sources.items())
                for input_port, source in sorted(source_map.items())
            )
            output_bindings = tuple(
                NormalizedMethodOutputBinding(
                    producer_node_id=row.producer_node_id,
                    producer_method_fqn=row.producer_method_fqn,
                    producer_method_version=row.producer_method_version,
                    producer_signature_digest=row.producer_abi_digest,
                    producer_output_slot_id=row.producer_output_slot_id,
                    consumer_node_id=row.consumer_node_id,
                    consumer_method_fqn=row.consumer_method_fqn,
                    consumer_method_version=row.consumer_method_version,
                    consumer_signature_digest=row.consumer_abi_digest,
                    consumer_input_slot_id=row.consumer_input_slot_id,
                )
                for row in resolution.bindings
            )
            dependency_edges = tuple(
                MethodDagEdge(src=source, dst=target, relation="depends_on")
                for source, target in resolution.dependency_edges
            )
            normalized_dependencies = NormalizedMethodDependencies.from_rows(
                plan_hash=plan.stable_hash(),
                catalog_hash=catalog.stable_hash(),
                edges=dependency_edges,
                input_bindings=input_bindings,
                output_bindings=output_bindings,
                execution_order=tuple(resolution.execution_order),
            )

    ready = not any(item.severity in {"error", "blocker"} for item in diagnostics)
    if plan.method_dag and normalized_dependencies is None:
        ready = False
    notes = [f"diagnostics:{len(diagnostics)}", f"ready:{str(ready).lower()}"]
    if normalized_dependencies is not None:
        notes.append(f"dependency_resolution:{normalized_dependencies.resolution_hash}")
    return PreflightReport(
        schema_version=(
            "1.2"
            if method_precondition_outcomes
            else "1.1"
            if normalized_dependencies is not None
            else "1.0"
        ),
        registry_bundle_ref=registry_bundle_ref,
        normalized_method_dependencies=normalized_dependencies,
        method_precondition_outcomes=method_precondition_outcomes,
        ready_to_run=ready,
        diagnostics=diagnostics,
        notes=notes,
    )


def _prepend_namespace_migration_alternatives(
    alternatives: list[MethodCatalogEntry],
    *,
    catalog_entries: dict[str, MethodCatalogEntry],
    target_fqn: str,
    limit: int,
) -> list[MethodCatalogEntry]:
    """Prefer exact leaf-name moves such as ``optimization`` -> ``optimization.linear``."""
    try:
        namespace, name, version = parse_fqn(target_fqn)
    except ValueError:
        return alternatives[: max(0, int(limit))]

    namespace_prefix = f"{namespace}."
    suffix = f".{name}@{version}"
    promoted = [
        entry
        for entry in catalog_entries.values()
        if entry.runnable is not False
        and entry.variant == name
        and entry.family.startswith(namespace_prefix)
        and entry.fqn.endswith(suffix)
    ]

    ordered: list[MethodCatalogEntry] = []
    seen: set[str] = set()
    for entry in [*promoted, *alternatives]:
        if entry.fqn in seen:
            continue
        seen.add(entry.fqn)
        ordered.append(entry)
    return ordered[: max(0, int(limit))]


def evaluate_iteration(
    *,
    issue_count: int,
    verdict: str,
    retrieval_quality: float = 1.0,
    budget_remaining_ratio: float | None = None,
) -> EvaluatorReport:
    """Evaluate iteration helper."""
    normalized_verdict = str(verdict or "").strip().upper()
    if normalized_verdict == "APPROVE":
        eval_verdict: EvaluatorVerdict = "APPROVE"
    elif budget_remaining_ratio is not None and budget_remaining_ratio <= 0.0:
        eval_verdict = "STOP_BUDGET"
    elif retrieval_quality < 0.35:
        eval_verdict = "REPLAN_DATA"
    elif issue_count > 2:
        eval_verdict = "REPLAN_PARAMS"
    else:
        eval_verdict = "REPLAN_METHOD"
    budget_score = (
        max(0.0, min(1.0, float(budget_remaining_ratio)))
        if budget_remaining_ratio is not None
        else 1.0
    )
    base = max(0.0, min(1.0, retrieval_quality))
    penalty = max(0.0, min(1.0, float(issue_count) / 10.0))
    total = max(0.0, min(1.0, (base * 0.4) + (1.0 - penalty) * 0.4 + budget_score * 0.2))
    scores = EvaluatorScores(
        kpi_score=max(0.0, 1.0 - penalty),
        uncertainty_score=base,
        constraints_score=max(0.0, 1.0 - penalty),
        data_quality_score=base,
        budget_score=budget_score,
        total_score=total,
    )
    reasons = [f"critic_verdict:{normalized_verdict or 'UNKNOWN'}", f"issue_count:{issue_count}"]
    replanning_hints: list[str] = []
    if eval_verdict.startswith("REPLAN"):
        replanning_hints.append("Adjust plan and rerun preflight")
    if eval_verdict == "REPLAN_DATA":
        replanning_hints.append("Refresh data needs and sources before next iteration")
    if eval_verdict == "REPLAN_METHOD":
        replanning_hints.append("Select compatible methods from live catalog")
    if eval_verdict == "REPLAN_PARAMS":
        replanning_hints.append("Tune method params and constraints")
    if eval_verdict == "STOP_BUDGET":
        replanning_hints.append("Budget exhausted, stop execution")
    return EvaluatorReport(
        schema_version="1.1",
        verdict=eval_verdict,
        scores=scores,
        reasons=reasons,
        replanning_hints=replanning_hints,
    )


def persist_execution_plan(
    store: ArtifactStore,
    plan: ExecutionPlan,
    *,
    inputs: list[InputRef] | None = None,
    tenant_context: ArtifactTenantContextInfo | None = None,
) -> ExecutionPlanRef:
    """Persist an execution plan and retain the profile selected by this write."""
    if plan.schema_version not in ExecutionPlan.SUPPORTED_SCHEMA_VERSIONS:
        raise ValueError("execution_plan_schema_unsupported")
    require_return_selected_profile_writer(store, "put_json")
    payload_ref = store.put_json(
        plan,
        ArtifactWriteOptions(
            kind="scientist.execution_plan",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.core.ExecutionPlan", version=plan.schema_version),
            inputs=list(inputs or []),
            tenant_context=tenant_context,
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    if (
        payload_ref.kind != "scientist.execution_plan"
        or payload_ref.media_type != "application/json"
        or payload_ref.manifest_profile_sha256 is None
    ):
        raise ValueError("execution_plan_selected_write_ref_incomplete")
    return ExecutionPlanRef.model_validate(payload_ref.model_dump(mode="python"))


def _catalog_entry_matches_method_signature(entry: MethodCatalogEntry, signature) -> bool:
    """Check that the catalog exposes the registered method's typed execution contract."""

    def slot_projection(slots) -> list[dict[str, Any]]:
        projected = []
        for slot in sorted(slots, key=lambda item: item.name):
            row = {
                "name": slot.name,
                "slot_type": slot.slot_type.name.lower(),
                "unit": slot.unit.symbol,
                "dimension": slot.unit.dimension,
                "contract_id": slot.contract_id,
                "shape": list(slot.shape),
            }
            if slot.contract_capabilities:
                row["contract_capabilities"] = sorted(
                    item.value for item in slot.contract_capabilities
                )
                row["contract_owner"] = slot.contract_owner
            projected.append(row)
        return projected

    def jsonable(value: Any) -> Any:
        if isinstance(value, (str, int, float, bool)) or value is None:
            return value
        if isinstance(value, (list, tuple)):
            return [jsonable(item) for item in value]
        if isinstance(value, dict):
            return {str(key): jsonable(item) for key, item in value.items()}
        return str(value)

    expected_parameters = [
        {
            "name": parameter.name,
            "default": jsonable(parameter.default),
            "is_static": bool(parameter.is_static),
            "bounds": list(parameter.bounds),
            "effect_on_target": parameter.effect_on_target.value,
        }
        for parameter in signature.parameters
    ]
    return (
        entry.fqn == signature.fqn
        and entry.namespace == signature.namespace
        and entry.name == signature.name
        and entry.version == signature.version
        and entry.backend == signature.backend.value
        and entry.execution_backend == signature.execution_backend.value
        and entry.kind == signature.kind.value
        and entry.family == signature.family
        and entry.variant == signature.variant
        and entry.fidelity_tier == signature.fidelity_tier.name.lower()
        and entry.data_modalities == sorted(signature.data_modalities)
        and entry.input_slots == slot_projection(signature.input_slots)
        and entry.output_slots == slot_projection(signature.output_slots)
        and entry.parameters == expected_parameters
        and entry.requires == sorted(str(item) for item in signature.requires)
        and entry.conflicts_with == sorted(str(item) for item in signature.conflicts_with)
    )


def persist_candidate_execution_plan(
    store: ArtifactStore,
    plan: ExecutionPlan,
    candidate_ref: ArtifactRef,
    *,
    source_plan_ref: ExecutionPlanRef | None = None,
) -> tuple[ExecutionPlanRef, ArtifactRef]:
    """Persist the selected plan with exact candidate and optional source lineage."""
    if candidate_ref.kind != "ir.trinity_bundle" or candidate_ref.media_type != "application/json":
        raise ValueError("execution_plan_candidate_ref_kind_invalid")
    candidate_manifest = store.get_manifest(candidate_ref)
    if (
        candidate_manifest.artifact_id != candidate_ref.artifact_id
        or candidate_manifest.kind != "ir.trinity_bundle"
        or candidate_manifest.media_type != "application/json"
    ):
        raise ValueError("execution_plan_candidate_manifest_mismatch")
    exact_candidate_ref = artifact_ref_for_manifest(candidate_manifest)
    if exact_candidate_ref.manifest_profile_sha256 is None:
        raise ValueError("execution_plan_candidate_selected_profile_missing")
    lineage: list[InputRef] = []
    if source_plan_ref is not None:
        if (
            source_plan_ref.kind != "scientist.execution_plan"
            or source_plan_ref.media_type != "application/json"
        ):
            raise ValueError("execution_plan_source_ref_kind_invalid")
        source_manifest = store.get_manifest(source_plan_ref)
        if (
            source_manifest.artifact_id != source_plan_ref.artifact_id
            or source_manifest.kind != "scientist.execution_plan"
            or source_manifest.media_type != "application/json"
        ):
            raise ValueError("execution_plan_source_manifest_mismatch")
        exact_source_ref = artifact_ref_for_manifest(source_manifest)
        if exact_source_ref.manifest_profile_sha256 is None:
            raise ValueError("execution_plan_source_selected_profile_missing")
        lineage.append(input_ref_from_artifact_ref(exact_source_ref, role="source_plan"))
    lineage.append(input_ref_from_artifact_ref(exact_candidate_ref, role="policy_candidate"))
    return persist_execution_plan(store, plan, inputs=lineage), exact_candidate_ref


def persist_preflight_report(
    store: ArtifactStore,
    report: PreflightReport,
    *,
    inputs: list[InputRef] | None = None,
    tenant_context: ArtifactTenantContextInfo | None = None,
) -> PreflightReportRef:
    """Persist preflight report helper."""
    write_inputs = list(inputs or [])
    if report.normalized_method_dependencies is not None or report.method_precondition_outcomes:
        if (
            report.plan_ref is None
            or report.catalog_snapshot_ref is None
            or report.plan_ref.manifest_profile_sha256 is None
            or report.catalog_snapshot_ref.manifest_profile_sha256 is None
        ):
            raise ValueError("preflight_report_normalized_result_requires_exact_source_refs")
        expected_inputs = {
            "execution_plan": input_ref_from_artifact_ref(report.plan_ref, role="execution_plan"),
            "method_catalog_snapshot": input_ref_from_artifact_ref(
                report.catalog_snapshot_ref, role="method_catalog_snapshot"
            ),
        }
        if report.registry_bundle_ref is not None:
            if (
                report.registry_bundle_ref.kind != "core.registry_bundle"
                or report.registry_bundle_ref.media_type != "application/json"
                or report.registry_bundle_ref.manifest_profile_sha256 is None
            ):
                raise ValueError("preflight_report_registry_ref_must_be_exact_selected")
            expected_inputs["registry_bundle"] = input_ref_from_artifact_ref(
                report.registry_bundle_ref, role="registry_bundle"
            )
        for role, expected in expected_inputs.items():
            existing = [item for item in write_inputs if item.role == role]
            if existing and (
                len(existing) != 1
                or existing[0].artifact_id != expected.artifact_id
                or existing[0].manifest_profile_sha256 != expected.manifest_profile_sha256
            ):
                raise ValueError("preflight_report_source_lineage_mismatch")
            if not existing:
                write_inputs.append(expected)
    require_return_selected_profile_writer(store, "put_json")
    payload_ref = store.put_json(
        report,
        ArtifactWriteOptions(
            kind="scientist.preflight_report",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.core.PreflightReport", version=report.schema_version),
            inputs=write_inputs,
            tenant_context=tenant_context,
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    if (
        payload_ref.kind != "scientist.preflight_report"
        or payload_ref.media_type != "application/json"
        or payload_ref.manifest_profile_sha256 is None
    ):
        raise ValueError("preflight_report_selected_write_ref_incomplete")
    return PreflightReportRef.model_validate(payload_ref.model_dump(mode="python"))


def persist_evaluator_report(
    store: ArtifactStore,
    report: EvaluatorReport,
    *,
    inputs: list[InputRef] | None = None,
    tenant_context: ArtifactTenantContextInfo | None = None,
) -> EvaluatorReportRef:
    """Persist evaluator report helper."""
    require_return_selected_profile_writer(store, "put_json")
    payload_ref = store.put_json(
        report,
        ArtifactWriteOptions(
            kind="scientist.evaluator_report",
            media_type="application/json",
            schema=SchemaInfo(
                name="polisyos.core.EvaluatorReport",
                version=report.schema_version,
            ),
            inputs=list(inputs or []),
            tenant_context=tenant_context,
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    if (
        payload_ref.kind != "scientist.evaluator_report"
        or payload_ref.media_type != "application/json"
        or payload_ref.manifest_profile_sha256 is None
    ):
        raise ValueError("evaluator_report_selected_write_ref_incomplete")
    return EvaluatorReportRef.model_validate(payload_ref.model_dump(mode="python"))


def persist_iteration_state(
    store: ArtifactStore,
    state: IterationState,
    *,
    inputs: list[InputRef] | None = None,
    tenant_context: ArtifactTenantContextInfo | None = None,
) -> IterationStateRef:
    """Persist lifecycle state with manifest edges to its decision history."""
    require_return_selected_profile_writer(store, "put_json")
    write_inputs = list(inputs or [])
    if inputs is None:
        linked_refs: list[tuple[ArtifactRef, str]] = []
        if state.plan_ref is not None:
            linked_refs.append((state.plan_ref, "execution_plan"))
        if state.preflight_report_ref is not None:
            linked_refs.append((state.preflight_report_ref, "preflight_report"))
        linked_refs.extend(
            (entry.evaluator_report_ref, f"evaluator_iteration_{entry.iteration}")
            for entry in state.decision_history
        )
        if state.parent_state_ref is not None:
            linked_refs.append((state.parent_state_ref, "prior_iteration_state"))
        seen: set[tuple[str, str]] = set()
        for ref, role in linked_refs:
            key = (str(ref.artifact_id), str(ref.manifest_profile_sha256))
            if key not in seen:
                seen.add(key)
                write_inputs.append(input_ref_from_artifact_ref(ref, role=role))
    payload_ref = store.put_json(
        state,
        ArtifactWriteOptions(
            kind="scientist.iteration_state",
            media_type="application/json",
            schema=SchemaInfo(
                name="polisyos.core.IterationState",
                version=state.schema_version,
            ),
            inputs=write_inputs,
            tenant_context=tenant_context,
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    if (
        payload_ref.kind != "scientist.iteration_state"
        or payload_ref.media_type != "application/json"
        or payload_ref.manifest_profile_sha256 is None
    ):
        raise ValueError("iteration_state_selected_write_ref_incomplete")
    return IterationStateRef.model_validate(payload_ref.model_dump(mode="python"))


def assess_iteration_resume(
    state: IterationState,
    *,
    current_objective_fingerprint: str,
    available_decision_profile_refs: set[tuple[str, str]],
    trusted_original_iteration_limit_profile: ResolvedLimit | None,
    trusted_original_parallel_models_limit_profile: ResolvedLimit | None,
    refreshed_iteration_limit_profile: ResolvedLimit | None,
    refreshed_parallel_models_limit_profile: ResolvedLimit | None,
    missing_decision_refs_offset: int = 0,
    missing_decision_refs_limit: int | None = None,
) -> IterationResumeAssessment:
    """Preserve unresolved history and require a new revision when the goal changes.

    ``available_decision_profile_refs`` must come from exact, permission-checked
    manifest reads by the caller. This helper never assumes that a missing source
    survived because its identifier remains in the stored state.

    The trusted-original profiles must come from the original admitted request;
    refreshed profiles must be newly resolved from current runtime constraints.
    A caller must apply the returned effective counts to any resumed work.
    """
    if type(missing_decision_refs_offset) is not int or missing_decision_refs_offset < 0:
        raise ValueError("iteration_resume_missing_ref_offset_invalid")
    if missing_decision_refs_limit is not None and (
        type(missing_decision_refs_limit) is not int or missing_decision_refs_limit < 1
    ):
        raise ValueError("iteration_resume_missing_ref_limit_invalid")
    if missing_decision_refs_limit is None and missing_decision_refs_offset != 0:
        raise ValueError("iteration_resume_missing_ref_offset_without_limit")
    if len(current_objective_fingerprint) != 64 or any(
        char not in "0123456789abcdef" for char in current_objective_fingerprint
    ):
        raise ValueError("iteration_resume_objective_fingerprint_invalid")
    historical_profiles = (
        (
            state.iteration_limit_profile,
            trusted_original_iteration_limit_profile,
            "nl.iterations",
            "iterations",
        ),
        (
            state.parallel_models_limit_profile,
            trusted_original_parallel_models_limit_profile,
            "nl.parallel",
            "models",
        ),
    )
    try:
        for historical, original, operation, unit in historical_profiles:
            if historical is None or original is None:
                raise ValueError("historical_resource_profile_missing")
            if original.operation != operation or original.unit != unit:
                raise ValueError("trusted_resource_profile_identity_mismatch")
            verified_original = verify_limit(
                historical,
                operation=original.operation,
                unit=original.unit,
                constraints=dict(original.constraints),
                profile_version=original.profile_version,
                requested=original.requested,
            )
            if verified_original != original:
                raise ValueError("historical_resource_profile_mismatch")
    except ValueError:
        return IterationResumeAssessment(
            status="limited",
            run_id=state.run_id,
            next_iteration=state.resume_iteration,
            reasons=["historical_resource_profile_not_reconciled"],
        )
    refreshed_profiles = (
        (refreshed_iteration_limit_profile, "nl.iterations", "iterations"),
        (refreshed_parallel_models_limit_profile, "nl.parallel", "models"),
    )
    if any(
        profile is None
        or profile.operation != operation
        or profile.unit != unit
        or profile.effective is None
        for profile, operation, unit in refreshed_profiles
    ):
        return IterationResumeAssessment(
            status="limited",
            run_id=state.run_id,
            next_iteration=state.resume_iteration,
            reasons=["refreshed_resource_profile_not_established"],
        )
    if state.objective_fingerprint != current_objective_fingerprint:
        return IterationResumeAssessment(
            status="new_revision_required",
            run_id=state.run_id,
            reasons=["objective_changed_start_new_revision"],
        )
    terminal_states = {
        "stopped_budget",
        "stopped_no_delta",
        "stopped_iteration_limit",
        "stopped_cancelled",
    }
    if state.lifecycle_state not in terminal_states or state.resume_iteration is None:
        return IterationResumeAssessment(
            status="not_resumable",
            run_id=state.run_id,
            reasons=["resume_position_not_established"],
        )
    missing_refs: list[EvaluatorReportRef] = []
    missing_refs_total = 0
    for entry in state.decision_history:
        if (
            str(entry.evaluator_report_ref.artifact_id),
            str(entry.evaluator_report_ref.manifest_profile_sha256),
        ) in available_decision_profile_refs:
            continue
        if (
            missing_decision_refs_limit is None
            or missing_decision_refs_offset
            <= (missing_refs_total)
            < missing_decision_refs_offset + missing_decision_refs_limit
        ):
            missing_refs.append(entry.evaluator_report_ref)
        missing_refs_total += 1
    if missing_refs_total:
        return IterationResumeAssessment(
            status="limited",
            run_id=state.run_id,
            next_iteration=state.resume_iteration,
            missing_decision_refs=missing_refs,
            missing_decision_refs_total=missing_refs_total,
            refreshed_iteration_limit_profile=refreshed_iteration_limit_profile,
            refreshed_parallel_models_limit_profile=refreshed_parallel_models_limit_profile,
            reasons=["decision_history_source_unavailable"],
        )
    assert refreshed_iteration_limit_profile is not None
    assert refreshed_parallel_models_limit_profile is not None
    effective_max_iterations = refreshed_iteration_limit_profile.effective
    if state.plan_max_iterations is not None and effective_max_iterations is not None:
        effective_max_iterations = min(effective_max_iterations, state.plan_max_iterations)
    effective_max_parallel_models = refreshed_parallel_models_limit_profile.effective
    if effective_max_iterations is None or effective_max_iterations < state.resume_iteration:
        return IterationResumeAssessment(
            status="limited",
            run_id=state.run_id,
            next_iteration=state.resume_iteration,
            refreshed_iteration_limit_profile=refreshed_iteration_limit_profile,
            refreshed_parallel_models_limit_profile=refreshed_parallel_models_limit_profile,
            effective_max_iterations=effective_max_iterations,
            effective_max_parallel_models=effective_max_parallel_models,
            reasons=["refreshed_iteration_capacity_exhausted"],
        )
    return IterationResumeAssessment(
        status="resumable",
        run_id=state.run_id,
        next_iteration=state.resume_iteration,
        refreshed_iteration_limit_profile=refreshed_iteration_limit_profile,
        refreshed_parallel_models_limit_profile=refreshed_parallel_models_limit_profile,
        effective_max_iterations=effective_max_iterations,
        effective_max_parallel_models=effective_max_parallel_models,
    )


def _iteration_state_from_core_value(value: Any) -> IterationState:
    """Restore strict resource-profile tuples from a declared Core JSON value."""
    if isinstance(value, IterationState):
        return value
    if not isinstance(value, dict):
        raise ValueError("iteration_resume_state_payload_not_object")
    payload = dict(value)
    for field_name in ("iteration_limit_profile", "parallel_models_limit_profile"):
        profile_value = payload.get(field_name)
        if profile_value is None or isinstance(profile_value, ResolvedLimit):
            continue
        if not isinstance(profile_value, dict):
            raise ValueError("iteration_resume_resource_profile_not_object")
        profile_payload = dict(profile_value)
        constraints = profile_payload.get("constraints")
        limiting_sources = profile_payload.get("limiting_sources")
        if not isinstance(constraints, (list, tuple)) or not isinstance(
            limiting_sources, (list, tuple)
        ):
            raise ValueError("iteration_resume_resource_profile_fields_not_sequences")
        profile_payload["constraints"] = tuple(tuple(item) for item in constraints)
        profile_payload["limiting_sources"] = tuple(limiting_sources)
        payload[field_name] = ResolvedLimit.model_validate(profile_payload)
    return IterationState.model_validate(payload)


def _verify_iteration_state_manifest_inputs(
    store: ArtifactStore,
    state_ref: IterationStateRef,
    state: IterationState,
) -> None:
    """Require persisted decision and parent refs to match the selected manifest."""
    if (
        state_ref.kind != "scientist.iteration_state"
        or state_ref.media_type != "application/json"
        or state_ref.manifest_profile_sha256 is None
    ):
        raise ValueError("iteration_state_ref_not_selected")
    manifest = store.get_manifest(state_ref)
    if artifact_manifest_profile_sha256(manifest) != state_ref.manifest_profile_sha256:
        raise ValueError("iteration_state_selected_manifest_mismatch")
    manifest_inputs = {
        (str(item.artifact_id), item.manifest_profile_sha256) for item in manifest.inputs
    }
    expected_inputs = {
        (
            str(entry.evaluator_report_ref.artifact_id),
            entry.evaluator_report_ref.manifest_profile_sha256,
        )
        for entry in state.decision_history
    }
    if state.parent_state_ref is not None:
        expected_inputs.add(
            (
                str(state.parent_state_ref.artifact_id),
                state.parent_state_ref.manifest_profile_sha256,
            )
        )
    if None in {profile for _artifact_id, profile in expected_inputs}:
        raise ValueError("iteration_state_lineage_ref_not_selected")
    if not expected_inputs.issubset(manifest_inputs):
        raise ValueError("iteration_state_manifest_lineage_incomplete")


def _iteration_decision_history_is_complete(state: IterationState) -> bool:
    """Check whether the current state carries every completed decision index."""
    expected_count = (
        state.resume_iteration - 1
        if state.resume_iteration is not None
        else state.decision_history[-1].iteration
        if state.decision_history
        else 0
    )
    return len(state.decision_history) == expected_count and all(
        entry.iteration == index for index, entry in enumerate(state.decision_history, start=1)
    )


def load_iteration_resume_assessment(
    store: ArtifactStore,
    state_ref: IterationStateRef,
    *,
    current_objective_fingerprint: str,
    trusted_original_iteration_limit_profile: ResolvedLimit | None,
    trusted_original_parallel_models_limit_profile: ResolvedLimit | None,
    refreshed_iteration_limit_profile: ResolvedLimit | None,
    refreshed_parallel_models_limit_profile: ResolvedLimit | None,
    history_window_size: int = 2,
    history_page_size: int | None = None,
    history_read_profile: IterationResumeReadProfile | None = None,
    decision_history_offset: int = 0,
    outstanding_objections_offset: int = 0,
    missing_decision_refs_offset: int = 0,
) -> IterationResumeAssessment:
    """Read a selected state and reconcile its reports and resource snapshots.

    The caller supplies original profiles from the admitted request and newly
    refreshed profiles from the current runtime owner. With ``history_page_size``
    unset, this keeps the legacy complete read. A bounded projection preserves
    exact totals and exposes typed read-only continuation cursors. The result is
    an assessment and bound, not an authorization to execute resumed work.
    """
    from polisyos.core.artifacts import read_core_json_artifact

    if type(history_window_size) is not int or history_window_size < 1:
        raise ValueError("iteration_resume_history_window_invalid")
    if history_page_size is not None:
        if (
            type(history_page_size) is not int
            or type(history_read_profile) is not IterationResumeReadProfile
            or not 1 <= history_page_size <= history_read_profile.page_size
            or history_window_size != history_read_profile.history_window_size
        ):
            raise ValueError("iteration_resume_read_profile_mismatch")
    elif history_read_profile is not None:
        raise ValueError("iteration_resume_read_profile_without_page_size")
    read_profile_fingerprint = (
        fingerprint(history_read_profile.model_dump(mode="json"))
        if history_read_profile is not None
        else None
    )
    for value, field in (
        (decision_history_offset, "decision_history"),
        (outstanding_objections_offset, "outstanding_objections"),
        (missing_decision_refs_offset, "missing_decision_refs"),
    ):
        if type(value) is not int or value < 0:
            raise ValueError(f"iteration_resume_{field}_offset_invalid")
        if history_page_size is None and value != 0:
            raise ValueError(f"iteration_resume_{field}_offset_without_page_size")
    if (
        type(current_objective_fingerprint) is not str
        or len(current_objective_fingerprint) != 64
        or any(char not in "0123456789abcdef" for char in current_objective_fingerprint)
    ):
        raise ValueError("iteration_resume_objective_fingerprint_invalid")
    if (
        state_ref.kind != "scientist.iteration_state"
        or state_ref.media_type != "application/json"
        or state_ref.manifest_profile_sha256 is None
    ):
        raise ValueError("iteration_resume_state_ref_not_selected")
    state_read = read_core_json_artifact(store, state_ref)
    state = _iteration_state_from_core_value(state_read.value)
    try:
        _verify_iteration_state_manifest_inputs(store, state_ref, state)
    except (AttributeError, LookupError, OSError, RuntimeError, TypeError, ValueError):
        return IterationResumeAssessment(
            status="limited",
            run_id=state.run_id,
            next_iteration=state.resume_iteration,
            reasons=["iteration_state_manifest_lineage_unverified"],
            history_window_size=history_window_size,
            selected_state_ref=state_ref,
            history_page_size=history_page_size,
        )
    if state.parent_state_ref is not None:
        history_complete = _iteration_decision_history_is_complete(state)
        try:
            parent_ref = state.parent_state_ref
            parent = _iteration_state_from_core_value(
                read_core_json_artifact(store, parent_ref).value
            )
            _verify_iteration_state_manifest_inputs(store, parent_ref, parent)
        except (AttributeError, LookupError, OSError, RuntimeError, TypeError, ValueError):
            parent = None
            if not history_complete:
                return IterationResumeAssessment(
                    status="limited",
                    run_id=state.run_id,
                    next_iteration=state.resume_iteration,
                    refreshed_iteration_limit_profile=refreshed_iteration_limit_profile,
                    refreshed_parallel_models_limit_profile=(
                        refreshed_parallel_models_limit_profile
                    ),
                    reasons=["parent_iteration_state_unavailable"],
                    history_window_size=history_window_size,
                    selected_state_ref=state_ref,
                    history_page_size=history_page_size,
                )
        if parent is not None and parent.run_id != state.run_id:
            return IterationResumeAssessment(
                status="limited",
                run_id=state.run_id,
                next_iteration=state.resume_iteration,
                refreshed_iteration_limit_profile=refreshed_iteration_limit_profile,
                refreshed_parallel_models_limit_profile=refreshed_parallel_models_limit_profile,
                reasons=["parent_iteration_state_run_mismatch"],
                history_window_size=history_window_size,
                selected_state_ref=state_ref,
                history_page_size=history_page_size,
            )
        if parent is not None and parent.objective_fingerprint == state.objective_fingerprint:
            parent_by_iteration = {entry.iteration: entry for entry in parent.decision_history}
            current_by_iteration = {entry.iteration: entry for entry in state.decision_history}
            if (
                parent.decision_history and parent.decision_history[-1].iteration > state.iteration
            ) or any(
                iteration in current_by_iteration and current_by_iteration[iteration] != entry
                for iteration, entry in parent_by_iteration.items()
            ):
                return IterationResumeAssessment(
                    status="limited",
                    run_id=state.run_id,
                    next_iteration=state.resume_iteration,
                    refreshed_iteration_limit_profile=refreshed_iteration_limit_profile,
                    refreshed_parallel_models_limit_profile=(
                        refreshed_parallel_models_limit_profile
                    ),
                    reasons=["decision_history_lineage_conflict"],
                    history_window_size=history_window_size,
                    selected_state_ref=state_ref,
                    history_page_size=history_page_size,
                )
            recovered_history = sorted(
                {**parent_by_iteration, **current_by_iteration}.values(),
                key=lambda entry: entry.iteration,
            )
            recovered_from_parent = len(recovered_history) != len(state.decision_history)
            state = IterationState.model_validate(
                state.model_copy(
                    update={
                        "decision_history": recovered_history,
                        "evaluator_report_ref": (
                            recovered_history[-1].evaluator_report_ref
                            if recovered_history
                            else None
                        ),
                        "last_verdict": (
                            recovered_history[-1].verdict if recovered_history else None
                        ),
                    }
                ).model_dump(mode="python")
            )
        elif parent is not None and not history_complete:
            return IterationResumeAssessment(
                status="limited",
                run_id=state.run_id,
                next_iteration=state.resume_iteration,
                refreshed_iteration_limit_profile=refreshed_iteration_limit_profile,
                refreshed_parallel_models_limit_profile=refreshed_parallel_models_limit_profile,
                reasons=["same_objective_decision_history_unavailable"],
                history_window_size=history_window_size,
                selected_state_ref=state_ref,
                history_page_size=history_page_size,
            )
        else:
            recovered_from_parent = False
    else:
        recovered_from_parent = False
    available_refs: set[tuple[str, str]] = set()
    verified_objections: list[IterationObjectionEntry] = []
    verified_objection_count = 0
    earlier_objection_count = 0
    earlier_missing_report_count = 0
    missing_refs: list[EvaluatorReportRef] = []
    missing_ref_count = 0
    context_reports: dict[int, EvaluatorReport] = {}
    context_start = max(0, len(state.decision_history) - history_window_size)
    history_hasher = hashlib.sha256()
    history_hasher.update(
        fingerprint(
            {
                "selected_state_ref": state_ref.model_dump(mode="json"),
                "run_id": state.run_id,
                "source_objective_fingerprint": state.objective_fingerprint,
            }
        ).encode("ascii")
    )
    for index, entry in enumerate(state.decision_history):
        ref = entry.evaluator_report_ref
        report: EvaluatorReport | None = None
        if (
            ref.kind != "scientist.evaluator_report"
            or ref.media_type != "application/json"
            or ref.manifest_profile_sha256 is None
        ):
            report = None
        else:
            try:
                report_read = read_core_json_artifact(store, ref)
                candidate_report = EvaluatorReport.model_validate(report_read.value)
            except (OSError, RuntimeError, TypeError, ValueError):
                candidate_report = None
            if candidate_report is not None:
                report_objection_ids = [item.objection_id for item in candidate_report.objections]
                if (
                    candidate_report.verdict == entry.verdict
                    and f"issue_count:{entry.issue_count}" in candidate_report.reasons
                    and entry.objection_ids == report_objection_ids
                    and candidate_report.run_id == state.run_id
                    and candidate_report.iteration == entry.iteration
                    and candidate_report.objective_fingerprint == state.objective_fingerprint
                ):
                    report = candidate_report
        report_status = "verified" if report is not None else "unavailable"
        history_hasher.update(
            fingerprint(
                {
                    "iteration": entry.iteration,
                    "artifact_id": str(ref.artifact_id),
                    "manifest_profile_sha256": ref.manifest_profile_sha256,
                    "report_status": report_status,
                }
            ).encode("ascii")
        )
        if report is None:
            if index < context_start:
                earlier_missing_report_count += 1
            if history_page_size is None or missing_decision_refs_offset <= missing_ref_count < (
                missing_decision_refs_offset + history_page_size
            ):
                missing_refs.append(ref)
            missing_ref_count += 1
            continue

        key = (str(ref.artifact_id), str(ref.manifest_profile_sha256))
        available_refs.add(key)
        if index >= context_start:
            context_reports[index] = report
        else:
            earlier_objection_count += len(report.objections)
        for objection in report.objections:
            if (
                history_page_size is None
                or outstanding_objections_offset
                <= (verified_objection_count)
                < outstanding_objections_offset + history_page_size
            ):
                verified_objections.append(
                    IterationObjectionEntry(
                        iteration=entry.iteration,
                        evaluator_report_ref=ref,
                        objection=objection,
                    )
                )
            verified_objection_count += 1

    history_scan_complete = True
    all_report_sources_available = missing_ref_count == 0
    history_snapshot_fingerprint = history_hasher.hexdigest()
    assessment_missing_refs = missing_refs
    assessment = assess_iteration_resume(
        state,
        current_objective_fingerprint=current_objective_fingerprint,
        available_decision_profile_refs=available_refs,
        trusted_original_iteration_limit_profile=trusted_original_iteration_limit_profile,
        trusted_original_parallel_models_limit_profile=(
            trusted_original_parallel_models_limit_profile
        ),
        refreshed_iteration_limit_profile=refreshed_iteration_limit_profile,
        refreshed_parallel_models_limit_profile=refreshed_parallel_models_limit_profile,
        missing_decision_refs_offset=missing_decision_refs_offset,
        missing_decision_refs_limit=history_page_size,
    )
    decision_history = (
        state.decision_history
        if history_page_size is None
        else state.decision_history[
            decision_history_offset : decision_history_offset + history_page_size
        ]
    )
    if all_report_sources_available:
        working_context = [
            IterationDecisionContext(
                iteration=entry.iteration,
                evaluator_report_ref=entry.evaluator_report_ref,
                verdict=entry.verdict,
                objections=context_reports[index].objections,
                objective_fingerprint=context_reports[index].objective_fingerprint,
                budget_snapshot=context_reports[index].budget_snapshot,
            )
            for index, entry in enumerate(state.decision_history)
            if index >= context_start
        ]
    else:
        working_context = []
    if history_page_size is None and not all_report_sources_available:
        # Preserve the legacy all-or-empty objection read. Bounded projections
        # expose the verified subset with an explicit incomplete-source status.
        visible_objections: list[IterationObjectionEntry] = []
        objection_total = 0
    else:
        visible_objections = verified_objections
        objection_total = verified_objection_count
    decision_remaining = max(
        0, len(state.decision_history) - decision_history_offset - len(decision_history)
    )
    objection_remaining = max(
        0, objection_total - outstanding_objections_offset - len(visible_objections)
    )
    missing_total = missing_ref_count
    missing_remaining = max(
        0, missing_total - missing_decision_refs_offset - len(assessment_missing_refs)
    )

    def continuation(
        collection: str, offset: int, remaining: int
    ) -> IterationResumePageCursor | None:
        if history_page_size is None or remaining <= 0:
            return None
        return IterationResumePageCursor(
            run_id=state.run_id,
            selected_state_ref=state_ref,
            current_objective_fingerprint=current_objective_fingerprint,
            source_objective_fingerprint=state.objective_fingerprint,
            history_snapshot_fingerprint=history_snapshot_fingerprint,
            read_profile_fingerprint=read_profile_fingerprint,
            collection=collection,
            offset=offset,
            page_size=history_page_size,
        )

    return assessment.model_copy(
        update={
            "recovered_decision_history": decision_history,
            "missing_decision_refs": assessment_missing_refs,
            "working_context": working_context,
            "outstanding_objections": visible_objections,
            "history_window_size": history_window_size,
            "recovered_from_parent": recovered_from_parent,
            "selected_state_ref": state_ref,
            "source_objective_fingerprint": state.objective_fingerprint,
            "history_snapshot_fingerprint": history_snapshot_fingerprint,
            "read_profile_fingerprint": read_profile_fingerprint,
            "decision_history_offset": decision_history_offset,
            "decision_history_total": len(state.decision_history),
            "decision_history_remaining": decision_remaining,
            "outstanding_objections_offset": outstanding_objections_offset,
            "outstanding_objections_verified_total": objection_total,
            "outstanding_objections_remaining": objection_remaining,
            "outstanding_objections_sources_complete": all_report_sources_available,
            "earlier_unresolved_objections_verified_total": earlier_objection_count,
            "earlier_unresolved_objections_possible": (
                earlier_objection_count > 0 or earlier_missing_report_count > 0
            ),
            "earlier_objection_sources_complete": earlier_missing_report_count == 0,
            "missing_decision_refs_offset": missing_decision_refs_offset,
            "missing_decision_refs_total": missing_total,
            "missing_decision_refs_remaining": missing_remaining,
            "history_source_scan_complete": history_scan_complete,
            "history_page_size": history_page_size,
            "decision_history_continuation": continuation(
                "decision_history",
                decision_history_offset + len(decision_history),
                decision_remaining,
            ),
            "outstanding_objections_continuation": continuation(
                "outstanding_objections",
                outstanding_objections_offset + len(visible_objections),
                objection_remaining,
            ),
            "missing_decision_refs_continuation": continuation(
                "missing_decision_refs",
                missing_decision_refs_offset + len(assessment_missing_refs),
                missing_remaining,
            ),
        }
    )


def read_iteration_resume_page(
    store: ArtifactStore,
    cursor: IterationResumePageCursor,
    *,
    current_objective_fingerprint: str,
    current_read_profile: IterationResumeReadProfile,
) -> IterationResumePage:
    """Reopen a bounded historical page without granting resume authority."""
    if (
        cursor.reader != "polisyos.scientist.orchestration.llm.cycle.read_iteration_resume_page.v1"
        or cursor.purpose != "read_only_history"
        or cursor.collection
        not in {"decision_history", "outstanding_objections", "missing_decision_refs"}
    ):
        raise ValueError("iteration_resume_page_cursor_purpose_invalid")
    if current_objective_fingerprint != cursor.current_objective_fingerprint:
        raise ValueError("iteration_resume_page_current_objective_changed")
    if type(current_read_profile) is not IterationResumeReadProfile:
        raise ValueError("iteration_resume_page_read_profile_not_trusted")
    current_profile_fingerprint = fingerprint(current_read_profile.model_dump(mode="json"))
    if (
        cursor.page_size > current_read_profile.page_size
        or cursor.read_profile_fingerprint != current_profile_fingerprint
    ):
        raise ValueError("iteration_resume_page_read_profile_changed")
    offsets = {
        "decision_history": 0,
        "outstanding_objections": 0,
        "missing_decision_refs": 0,
    }
    offsets[cursor.collection] = cursor.offset
    assessment = load_iteration_resume_assessment(
        store,
        cursor.selected_state_ref,
        current_objective_fingerprint=current_objective_fingerprint,
        trusted_original_iteration_limit_profile=None,
        trusted_original_parallel_models_limit_profile=None,
        refreshed_iteration_limit_profile=None,
        refreshed_parallel_models_limit_profile=None,
        history_window_size=current_read_profile.history_window_size,
        history_page_size=cursor.page_size,
        history_read_profile=current_read_profile,
        decision_history_offset=offsets["decision_history"],
        outstanding_objections_offset=offsets["outstanding_objections"],
        missing_decision_refs_offset=offsets["missing_decision_refs"],
    )
    if (
        assessment.selected_state_ref != cursor.selected_state_ref
        or assessment.run_id != cursor.run_id
        or not assessment.history_source_scan_complete
        or assessment.history_snapshot_fingerprint != cursor.history_snapshot_fingerprint
        or assessment.source_objective_fingerprint != cursor.source_objective_fingerprint
        or assessment.read_profile_fingerprint != cursor.read_profile_fingerprint
    ):
        raise ValueError("iteration_resume_page_history_snapshot_changed")
    if cursor.collection == "decision_history":
        items = assessment.recovered_decision_history
        total_count = assessment.decision_history_total
        next_cursor = assessment.decision_history_continuation
    elif cursor.collection == "outstanding_objections":
        items = assessment.outstanding_objections
        total_count = assessment.outstanding_objections_verified_total
        next_cursor = assessment.outstanding_objections_continuation
    else:
        items = assessment.missing_decision_refs
        total_count = assessment.missing_decision_refs_total
        next_cursor = assessment.missing_decision_refs_continuation
    if total_count is None or cursor.offset >= total_count:
        raise ValueError("iteration_resume_page_cursor_out_of_range")
    visible_count = len(items)
    remaining_count = max(0, total_count - cursor.offset - visible_count)
    if cursor.collection == "decision_history":
        decision_history = items
        objections: list[IterationObjectionEntry] = []
        missing_refs: list[EvaluatorReportRef] = []
    elif cursor.collection == "outstanding_objections":
        decision_history = []
        objections = items
        missing_refs = []
    else:
        decision_history = []
        objections = []
        missing_refs = items
    return IterationResumePage(
        run_id=cursor.run_id,
        selected_state_ref=cursor.selected_state_ref,
        current_objective_fingerprint=current_objective_fingerprint,
        source_objective_fingerprint=cursor.source_objective_fingerprint,
        history_snapshot_fingerprint=cursor.history_snapshot_fingerprint,
        read_profile_fingerprint=cursor.read_profile_fingerprint,
        collection=cursor.collection,
        offset=cursor.offset,
        page_size=cursor.page_size,
        total_count=total_count,
        remaining_count=remaining_count,
        history_source_scan_complete=assessment.history_source_scan_complete,
        all_report_sources_available=assessment.outstanding_objections_sources_complete,
        decision_history=decision_history,
        outstanding_objections=objections,
        missing_decision_refs=missing_refs,
        next_cursor=next_cursor,
    )


def build_reproducibility_manifest(
    *,
    run_id: str,
    iteration: int,
    seed: int,
    plan: ExecutionPlan,
    registry_bundle_ref: str | None,
    method_catalog_snapshot_ref: str | None,
    data_snapshot_ref: str | None,
    input_bindings_ref: str | None,
) -> ReproducibilityManifest:
    """Build reproducibility manifest."""
    return ReproducibilityManifest(
        schema_version="1.0",
        run_id=run_id,
        iteration=iteration,
        seed=seed,
        plan_hash=plan.stable_hash(),
        registry_bundle_ref=registry_bundle_ref,
        registry_hash=fingerprint(registry_bundle_ref or ""),
        method_catalog_snapshot_ref=method_catalog_snapshot_ref,
        method_catalog_hash=fingerprint(method_catalog_snapshot_ref or ""),
        data_snapshot_ref=data_snapshot_ref,
        data_snapshot_hash=fingerprint(data_snapshot_ref or ""),
        input_bindings_ref=input_bindings_ref,
        input_bindings_hash=fingerprint(input_bindings_ref or ""),
    )


def build_causal_execution_plan(
    *,
    run_id: str,
    estimand_ast: Any,
    data_needs: list[Any],
    n_obs: int = 1000,
    covariate_dim: int = 5,
    use_cross_fitting: bool = True,
    knowledge_base: Any | None = None,
    max_iterations: int = 3,
    run_budget_usd: float | None = None,
    per_model_budget_usd: float | None = None,
) -> ExecutionPlan:
    """Build an ExecutionPlan from a Pearl-Bareinboim EstimandAST.

    This is the closed pipeline::

        EstimandAST
            ↓ compile_estimand()
        ExecutorGraph
            ↓ build_default_execution_plan()
        ExecutionPlan

    Parameters
    ----------
    run_id:
        Unique run identifier (passed through to ExecutionPlan).
    estimand_ast:
        An ``EstimandAST`` instance produced by ``id_algorithm`` / ``tr_algorithm``.
    data_needs:
        List of ``DataNeed`` objects describing data requirements.
    n_obs:
        Approximate dataset size — used by ``recommend_estimator`` to choose
        between plug-in and semiparametric strategies.
    covariate_dim:
        Number of pre-treatment covariates — informs DML vs AIPW choice.
    use_cross_fitting:
        If True, wrap the estimation node with K-fold cross-fitting.
    knowledge_base:
        Optional ``DataKnowledgeBase`` for linking ``DistributionRef`` leaves to
        real dataset refs.  When None, a minimal in-memory instance is constructed.
    max_iterations:
        Maximum scientist loop iterations.
    run_budget_usd / per_model_budget_usd:
        Optional budget constraints passed to ``BudgetSpec``.

    Returns
    -------
    ExecutionPlan
        A fully populated ExecutionPlan v1.4 ready for catalog preflight. The explicit adapter
        retains compiler execution controls and warnings and converts the compiler-owned
        method/version pair to an exact versioned FQN.

    Raises
    ------
    ValueError
        If the compiler produces an empty graph or only diagnostic methods.
    """
    from polisyos.foundry.methods.catalog.causal.estimand_compiler import compile_estimand

    _, executor_graph = compile_estimand(
        estimand_ast,
        run_id=run_id,
        n_obs=n_obs,
        covariate_dim=covariate_dim,
        use_cross_fitting=use_cross_fitting,
        knowledge_base=knowledge_base,
    )
    if all(node.method_fqn.startswith("causal.diagnostics.") for node in executor_graph.nodes):
        reason = ", ".join(executor_graph.warnings) or "no_estimation_nodes"
        raise ValueError(f"causal_execution_plan_unavailable: {reason}")

    method_dag = [
        MethodDagNode(**node) for node in executor_graph.to_execution_plan_method_dag_dicts()
    ]
    plan = build_default_execution_plan(
        run_id=run_id,
        data_needs=data_needs,
        method_dag=method_dag,
        max_iterations=max_iterations,
        run_budget_usd=run_budget_usd,
        per_model_budget_usd=per_model_budget_usd,
        schema_version="1.4",
    )
    plan.notes.extend(executor_graph.warnings)
    return plan


def persist_reproducibility_manifest(
    store: ArtifactStore,
    manifest: ReproducibilityManifest,
    *,
    inputs: list[InputRef] | None = None,
    tenant_context: ArtifactTenantContextInfo | None = None,
) -> ReproducibilityManifestRef:
    """Persist reproducibility manifest helper."""
    require_return_selected_profile_writer(store, "put_json")
    payload_ref = store.put_json(
        manifest,
        ArtifactWriteOptions(
            kind="scientist.reproducibility_manifest",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.core.ReproducibilityManifest", version="1.0"),
            inputs=list(inputs or []),
            tenant_context=tenant_context,
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    if (
        payload_ref.kind != "scientist.reproducibility_manifest"
        or payload_ref.media_type != "application/json"
        or payload_ref.manifest_profile_sha256 is None
    ):
        raise ValueError("reproducibility_manifest_selected_write_ref_incomplete")
    return ReproducibilityManifestRef.model_validate(payload_ref.model_dump(mode="python"))


__all__ = [
    "assess_iteration_resume",
    "DEFAULT_ITERATION_RESUME_PAGE_SIZE",
    "build_causal_execution_plan",
    "build_default_execution_plan",
    "build_reproducibility_manifest",
    "evaluate_iteration",
    "load_iteration_resume_assessment",
    "read_iteration_resume_page",
    "persist_evaluator_report",
    "persist_execution_plan",
    "persist_iteration_state",
    "persist_preflight_report",
    "persist_reproducibility_manifest",
    "preflight_execution_plan",
]
