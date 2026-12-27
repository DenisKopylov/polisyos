"""Public scientist llm cycle module API."""

from __future__ import annotations

import graphlib
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from polisyos.core.artifacts import artifact_ref_for_manifest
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
from polisyos.core.contracts import MethodOutputInputPortSource, RegistrySlotInputPortSource
from polisyos.core.contracts.execution_plan import (
    BudgetSpec,
    EvaluatorReport,
    EvaluatorReportRef,
    EvaluatorScores,
    EvaluatorVerdict,
    ExecutionPlan,
    ExecutionPlanRef,
    ExpectedOutputSpec,
    GovernanceConstraint,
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
        schema_version="1.0",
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
            schema=SchemaInfo(name="polisyos.core.EvaluatorReport", version="1.0"),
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
    """Persist iteration state helper."""
    require_return_selected_profile_writer(store, "put_json")
    payload_ref = store.put_json(
        state,
        ArtifactWriteOptions(
            kind="scientist.iteration_state",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.core.IterationState", version="1.0"),
            inputs=list(inputs or []),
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
        list[MethodDagNode]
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
        retains compiler execution controls and converts only the compiler-owned method/version
        pair to an exact versioned FQN; the legacy dict adapter remains unchanged.
    """
    from polisyos.foundry.methods.catalog.causal.estimand_compiler import compile_estimand

    _recommendation, nodes_dicts = compile_estimand(
        estimand_ast,
        run_id=run_id,
        n_obs=n_obs,
        covariate_dim=covariate_dim,
        use_cross_fitting=use_cross_fitting,
        knowledge_base=knowledge_base,
    )

    method_dag = [MethodDagNode(**nd) for nd in nodes_dicts.to_execution_plan_method_dag_dicts()]
    plan = build_default_execution_plan(
        run_id=run_id,
        data_needs=data_needs,
        method_dag=method_dag,
        max_iterations=max_iterations,
        run_budget_usd=run_budget_usd,
        per_model_budget_usd=per_model_budget_usd,
        schema_version="1.4",
    )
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
    "build_causal_execution_plan",
    "build_default_execution_plan",
    "build_reproducibility_manifest",
    "evaluate_iteration",
    "persist_evaluator_report",
    "persist_execution_plan",
    "persist_iteration_state",
    "persist_preflight_report",
    "persist_reproducibility_manifest",
    "preflight_execution_plan",
]
