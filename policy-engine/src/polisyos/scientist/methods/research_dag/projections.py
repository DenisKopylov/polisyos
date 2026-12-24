"""Projection adapters from existing Scientist runtime surfaces into Research DAGs."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from typing import Any, Literal

from polisyos.core.artifacts import (
    ArtifactReader,
    load_core_json_artifact,
    resolve_manifest_by_profile,
)
from polisyos.core.artifacts.manifest import ArtifactRef, artifact_ref_identity_key
from polisyos.core.canon import CanonSpec, fingerprint
from polisyos.core.contracts import (
    ExecutionPlan,
    ExecutionPlanRef,
    MethodCatalogSnapshot,
    MethodCatalogSnapshotRef,
    MethodExecutionBundle,
    MethodExecutionBundleRef,
    MethodExecutionOccurrence,
    PreflightReport,
    PreflightReportRef,
    ProgramGraph,
)
from polisyos.foundry.compile import program_graph_input_refs
from polisyos.scientist.methods.research_dag.builder import (
    ResearchDAGBuilder,
    sanitize_public_metadata,
    stable_fingerprint,
)
from polisyos.scientist.methods.research_dag.models import (
    MethodBranchAudit,
    MethodBranchOccurrenceAudit,
    ResearchDAGArtifact,
    ResearchDAGNode,
    ResearchEdgeType,
    ResearchNodeType,
    SearchLedgerAudit,
    SearchLedgerCandidateAudit,
)
from polisyos.scientist.nodes.builtins.state_keys import ARTIFACT_CLAIMS_REF
from polisyos.scientist.orchestration.engine.state import ExperimentState
from polisyos.scientist.orchestration.engine.workflow_spec import WorkflowSpec
from polisyos.scientist.orchestration.memory.contracts import ReflexiveMemoryEvent

RESEARCH_DAG_FEATURE_FLAG = "scientist.best_in_class.wave1.phase1_2.research_dag"
REQUIRE_RESEARCH_DAG_FOR_PUBLICATION_FLAG = (
    "scientist.best_in_class.wave1.phase1_2.require_research_dag_for_publication"
)
SELECTED_RESEARCH_DAG_WORKFLOWS: frozenset[str] = frozenset(
    {
        "scientist_policy_design",
        "scientist_policy_verified",
        "scientist_causal_full",
    }
)


def is_research_dag_enabled(params: dict[str, Any] | None = None) -> bool:
    """Return whether Phase 1.2 sidecar generation is enabled for this run."""

    params = params or {}
    if RESEARCH_DAG_FEATURE_FLAG in params:
        return _truthy(params[RESEARCH_DAG_FEATURE_FLAG])
    if "research_dag_enabled" in params:
        return _truthy(params["research_dag_enabled"])
    env_value = os.getenv("POLISYOS_SCIENTIST_RESEARCH_DAG")
    if env_value is not None:
        return _truthy(env_value)
    return False


def is_research_dag_required_for_publication(params: dict[str, Any] | None = None) -> bool:
    """Return whether publication paths should require research_dag_ref."""

    params = params or {}
    if REQUIRE_RESEARCH_DAG_FOR_PUBLICATION_FLAG in params:
        return _truthy(params[REQUIRE_RESEARCH_DAG_FOR_PUBLICATION_FLAG])
    if "require_research_dag_for_publication" in params:
        return _truthy(params["require_research_dag_for_publication"])
    return False


def project_workflow_execution_to_research_dag(
    *,
    run_id: str,
    workflow_id: str,
    records: list[Any],
    workflow_spec: WorkflowSpec | None = None,
    state: ExperimentState | None = None,
    claim_ledger_ref: ArtifactRef | None = None,
    producer: str = "workflow_executor",
    created_at: datetime | None = None,
) -> ResearchDAGArtifact:
    """Project workflow node outcomes into a replayable high-level research DAG."""

    if claim_ledger_ref is None and state is not None:
        claim_ledger_ref = state.artifacts_index.get(ARTIFACT_CLAIMS_REF)
    builder = ResearchDAGBuilder(
        run_id=run_id,
        workflow_id=workflow_id,
        claim_ledger_ref=claim_ledger_ref,
        created_at=created_at or datetime.now(UTC),
        metadata={
            "projection_source": "workflow_execution",
            "selected_workflow": workflow_id in SELECTED_RESEARCH_DAG_WORKFLOWS,
        },
    )
    question = builder.add_node(
        node_type=ResearchNodeType.QUESTION,
        producer=producer,
        summary=_question_summary(state, workflow_id),
        input_fingerprint=stable_fingerprint(_question_fingerprint_payload(state, workflow_id)),
        metadata={"workflow_id": workflow_id},
    )
    plan = builder.add_node(
        node_type=ResearchNodeType.PLAN,
        producer=producer,
        summary=f"Execute workflow {workflow_id} and preserve research path as a sidecar DAG.",
        metadata={"node_count": len(records)},
    )
    builder.add_edge(
        source_node_id=question.node_id,
        target_node_id=plan.node_id,
        edge_type=ResearchEdgeType.DEPENDS_ON,
    )

    record_by_alias: dict[str, Any] = {}
    for record in records:
        alias = str(getattr(record, "alias", ""))
        if not alias.strip() or alias in record_by_alias:
            raise ValueError("workflow projection record aliases must be unique and non-blank")
        record_by_alias[alias] = record
    if workflow_spec is not None:
        if workflow_spec.workflow_id != workflow_id:
            raise ValueError("workflow projection spec identity mismatch")
        spec_by_alias = {invocation.alias: invocation for invocation in workflow_spec.nodes}
        if len(spec_by_alias) != len(workflow_spec.nodes):
            raise ValueError("workflow projection selected spec aliases must be unique")
        unknown = sorted(set(record_by_alias) - set(spec_by_alias))
        if unknown:
            raise ValueError(f"workflow projection records absent from selected spec: {unknown}")
        for alias, record in record_by_alias.items():
            if str(getattr(record, "node_id", "")) != str(spec_by_alias[alias].node_id):
                raise ValueError(f"workflow projection component identity mismatch for {alias}")
        omitted = sorted(set(spec_by_alias) - set(record_by_alias))
        builder.metadata["record_coverage"] = (
            "missing_spec_aliases" if omitted else "all_spec_aliases_recorded"
        )
        builder.metadata["omitted_record_aliases"] = omitted
        projection_aliases = [
            item.alias for item in workflow_spec.nodes if item.alias in record_by_alias
        ]
    else:
        # Compatibility only: legacy projections remain readable, but are explicitly
        # not eligible as dependency evidence for a new currentness decision.
        spec_by_alias = {}
        projection_aliases = list(record_by_alias)
        builder.metadata["dependency_basis"] = "legacy_chronological_not_currentness_evidence"

    node_by_alias: dict[str, ResearchDAGNode] = {}
    for alias in projection_aliases:
        record = record_by_alias[alias]
        node_type = classify_runtime_step(
            alias=str(getattr(record, "alias", "")),
            node_id=str(getattr(record, "node_id", "")),
        )
        artifact_refs = list(getattr(record, "artifacts", []) or [])
        status = _status_value(getattr(record, "status", "unknown"))
        error = getattr(record, "error", None)
        metadata = {
            "alias": str(getattr(record, "alias", "")),
            "node_id": str(getattr(record, "node_id", "")),
            "status": status,
            "duration_ms": int(getattr(record, "duration_ms", 0) or 0),
            "skip_reason": getattr(record, "skip_reason", None),
        }
        if error is not None:
            metadata["error_code"] = str(getattr(error, "code", ""))
        node = builder.add_node(
            node_type=node_type,
            producer=str(getattr(record, "node_id", "") or producer),
            summary=_record_summary(record, status),
            node_id=f"{workflow_id}:execution:{alias}",
            artifact_refs=artifact_refs,
            metadata=metadata,
            output_fingerprint=stable_fingerprint(
                {
                    "alias": getattr(record, "alias", ""),
                    "status": status,
                    "artifacts": [str(ref.artifact_id) for ref in artifact_refs],
                }
            ),
        )
        node_by_alias[alias] = node
        if node.node_type in {ResearchNodeType.GOVERNANCE, ResearchNodeType.PUBLICATION}:
            builder.add_edge(
                source_node_id=plan.node_id,
                target_node_id=node.node_id,
                edge_type=ResearchEdgeType.GATES,
            )

    if workflow_spec is None:
        previous_node_id = plan.node_id
        for alias in projection_aliases:
            node = node_by_alias[alias]
            builder.add_edge(
                source_node_id=previous_node_id,
                target_node_id=node.node_id,
                edge_type=ResearchEdgeType.DEPENDS_ON,
                metadata={"basis": "legacy_record_order"},
            )
            previous_node_id = node.node_id
    else:
        for alias in projection_aliases:
            invocation = spec_by_alias[alias]
            node = node_by_alias[alias]
            present_dependencies = [dep for dep in invocation.depends_on if dep in node_by_alias]
            missing_dependencies = sorted(set(invocation.depends_on) - set(node_by_alias))
            if missing_dependencies:
                raise ValueError(
                    f"workflow projection dependency records missing for {alias}: "
                    f"{missing_dependencies}"
                )
            if not present_dependencies:
                builder.add_edge(
                    source_node_id=plan.node_id,
                    target_node_id=node.node_id,
                    edge_type=ResearchEdgeType.DEPENDS_ON,
                    metadata={"basis": "selected_workflow_spec_root"},
                )
            for dependency in present_dependencies:
                builder.add_edge(
                    source_node_id=node_by_alias[dependency].node_id,
                    target_node_id=node.node_id,
                    edge_type=ResearchEdgeType.DEPENDS_ON,
                    metadata={"basis": "selected_workflow_spec_depends_on"},
                )
        # Scheduling prerequisites are not an observed or verified read set.
        builder.metadata["dependency_basis"] = "selected_workflow_spec_prerequisites_only"
        builder.metadata["actual_consumed_basis"] = "not_established"

    return builder.artifact(
        metadata={
            "workflow_status": "projected",
            "claim_ledger_status": "available"
            if claim_ledger_ref is not None
            else "legacy_missing",
        }
    )


def project_execution_plan_search_ledger_to_research_audit(
    ledger: Any,
    *,
    search_ledger_ref: ArtifactRef,
    workflow_id: str,
) -> SearchLedgerAudit:
    """Project one persisted plan-search trace into a candidate-only machine audit."""
    from polisyos.scientist.methods.autotune.execution_plan import ExecutionPlanSearchLedger

    if not isinstance(ledger, ExecutionPlanSearchLedger):
        raise TypeError("execution_plan_search_ledger_model_required")
    if search_ledger_ref.kind != "scientist.execution_plan_search_ledger":
        raise ValueError("execution_plan_search_ledger_ref_kind_mismatch")
    if search_ledger_ref.manifest_profile_sha256 is None:
        raise ValueError("execution_plan_search_ledger_ref_profile_required")
    return SearchLedgerAudit(
        ledger_id=ledger.ledger_id,
        run_id=ledger.run_id,
        workflow_id=workflow_id,
        search_ledger_ref=search_ledger_ref,
        search_space_version=ledger.search_space_version,
        generator_version=ledger.generator_version,
        seed=ledger.seed,
        evaluation_budget=ledger.evaluation_budget,
        base_execution_plan_ref=ledger.base_execution_plan_ref,
        base_execution_plan_hash=ledger.base_execution_plan_hash,
        catalog_snapshot_ref=ledger.catalog_snapshot_ref,
        catalog_snapshot_hash=ledger.catalog_snapshot_hash,
        preflight_report_ref=ledger.preflight_report_ref,
        preflight_report_hash=ledger.preflight_report_hash,
        candidate_rows=tuple(
            SearchLedgerCandidateAudit(
                schedule_index=row.schedule_index,
                candidate_id=row.candidate_id,
                status=row.status,
                reason=row.reason,
            )
            for row in ledger.candidate_records
        ),
        frontier_candidate_ids=ledger.frontier_candidate_ids,
        selected_candidate_id=ledger.selected_candidate_id,
        stop_reason=ledger.stop_reason,
        finite_space_declared=ledger.finite_space_declared,
        completion_status=ledger.completion_status,
        selection_status=ledger.selection_status,
        search_space_fingerprint=ledger.search_space_fingerprint,
        trace_fingerprint=ledger.trace_fingerprint,
    )


def project_method_execution_bundle_to_research_dag(
    *,
    run_id: str,
    workflow_id: str,
    execution_plan: ExecutionPlan,
    execution_plan_ref: ExecutionPlanRef,
    catalog_snapshot: MethodCatalogSnapshot,
    catalog_snapshot_ref: MethodCatalogSnapshotRef,
    preflight_report: PreflightReport,
    preflight_report_ref: PreflightReportRef,
    method_execution_bundle: MethodExecutionBundle,
    method_execution_bundle_ref: MethodExecutionBundleRef,
    artifact_store: ArtifactReader | None = None,
    producer: str = "foundry.method_execution_bundle",
    created_at: datetime | None = None,
) -> ResearchDAGArtifact:
    """Project content-bound plan and actual method calls into one research DAG.

    The adapter reconciles plan, catalog, normalized preflight dependencies, and
    Foundry's captured method occurrences. It leaves target and uncertainty
    binding explicitly unestablished because the execution bundle does not own
    those claims. An exact method-plan binding also requires reading the selected
    ProgramGraph manifest from `artifact_store`; callers without that reader get
    a partial audit rather than an inferred lineage claim.
    """

    if method_execution_bundle_ref.kind != MethodExecutionBundle.ARTIFACT_KIND:
        raise ValueError("method branch projection requires a method execution bundle ref")
    content_bound_sources_resolved = True
    for label, ref, value in (
        ("execution plan", execution_plan_ref, execution_plan),
        ("catalog snapshot", catalog_snapshot_ref, catalog_snapshot),
        ("preflight report", preflight_report_ref, preflight_report),
        ("method execution bundle", method_execution_bundle_ref, method_execution_bundle),
    ):
        content_bound_sources_resolved = (
            _require_content_bound_ref(
                ref,
                value,
                label=label,
                artifact_store=artifact_store,
            )
            and content_bound_sources_resolved
        )
    if preflight_report.plan_ref is not None and not _same_artifact_ref(
        preflight_report.plan_ref,
        execution_plan_ref,
    ):
        raise ValueError("method branch preflight plan ref does not match candidate plan")
    if preflight_report.catalog_snapshot_ref is not None and not _same_artifact_ref(
        preflight_report.catalog_snapshot_ref,
        catalog_snapshot_ref,
    ):
        raise ValueError("method branch preflight catalog ref does not match catalog snapshot")

    plan_hash = execution_plan.stable_hash()
    catalog_hash = catalog_snapshot.stable_hash()
    dependencies = preflight_report.normalized_method_dependencies
    dependency_hash: str | None = None
    method_occurrences = [
        occurrence
        for occurrence in method_execution_bundle.occurrences
        if occurrence.node_kind == "method"
    ]
    occurrence_refs = (
        *_method_occurrence_input_refs(method_occurrences),
        *_method_occurrence_output_refs(method_occurrences),
    )
    lineage_refs: tuple[ArtifactRef, ...] = (
        execution_plan_ref,
        catalog_snapshot_ref,
        preflight_report_ref,
        method_execution_bundle.program_graph_ref,
        method_execution_bundle_ref,
        *occurrence_refs,
    ) + (
        (method_execution_bundle.environment_manifest_ref,)
        if method_execution_bundle.environment_manifest_ref is not None
        else ()
    )
    profiles_not_pinned = any(ref.manifest_profile_sha256 is None for ref in lineage_refs)
    selected_manifests_not_resolved = artifact_store is None or not all(
        _selected_manifest_matches(artifact_store, ref) for ref in lineage_refs
    )
    preflight_refs_not_established = (
        preflight_report.plan_ref is None or preflight_report.catalog_snapshot_ref is None
    )
    limitations: list[str] = ["target_binding_not_established"]
    if profiles_not_pinned:
        limitations.append("selected_artifact_profiles_not_established")
    if selected_manifests_not_resolved or not content_bound_sources_resolved:
        limitations.append("selected_artifact_manifests_not_resolved")
    if preflight_refs_not_established:
        limitations.append("preflight_source_refs_not_established")
    execution_plan_binding_reconciled, execution_plan_binding_limitation = (
        _program_graph_execution_plan_lineage(
            artifact_store,
            program_graph_ref=method_execution_bundle.program_graph_ref,
            execution_plan_ref=execution_plan_ref,
            preflight_report_ref=preflight_report_ref,
        )
    )
    if execution_plan_binding_limitation is not None:
        limitations.append(execution_plan_binding_limitation)
    if dependencies is None:
        limitations.append("normalized_method_dependencies_not_established")
        execution_order = tuple(node.node_id for node in execution_plan.method_dag)
        dependency_edges = tuple(
            (edge.src, edge.dst) for edge in execution_plan.normalized_method_edges()
        )
    else:
        if dependencies.plan_hash != plan_hash:
            raise ValueError("method branch preflight plan content hash mismatch")
        if dependencies.catalog_hash != catalog_hash:
            raise ValueError("method branch preflight catalog content hash mismatch")
        dependency_basis = {
            "plan_hash": dependencies.plan_hash,
            "catalog_hash": dependencies.catalog_hash,
            "edges": [row.model_dump(mode="json") for row in dependencies.edges],
            "input_bindings": [row.model_dump(mode="json") for row in dependencies.input_bindings],
            "output_bindings": [
                row.model_dump(mode="json") for row in dependencies.output_bindings
            ],
            "execution_order": list(dependencies.execution_order),
        }
        expected_resolution_hash = fingerprint(
            dependency_basis,
            canon_spec=CanonSpec(forbid_floats=False),
        )
        if dependencies.resolution_hash != expected_resolution_hash:
            raise ValueError("method branch dependency resolution hash mismatch")
        execution_order = dependencies.execution_order
        dependency_edges = tuple((edge.src, edge.dst) for edge in dependencies.edges)
        dependency_hash = dependencies.resolution_hash

    plan_nodes = {node.node_id: node for node in execution_plan.method_dag}
    if set(execution_order) != set(plan_nodes):
        limitations.append("preflight_execution_order_does_not_cover_exact_plan_nodes")
        execution_order = tuple(node.node_id for node in execution_plan.method_dag)
    order_index = {node_id: index for index, node_id in enumerate(execution_order)}
    occurrences_by_node: dict[str, list[MethodExecutionOccurrence]] = {}
    for occurrence in method_occurrences:
        occurrences_by_node.setdefault(occurrence.node_id, []).append(occurrence)

    builder = ResearchDAGBuilder(
        run_id=run_id,
        workflow_id=workflow_id,
        created_at=created_at or datetime.now(UTC),
        metadata={
            "projection_source": "method_execution_bundle",
            "branch_audit_status": "pending_reconciliation",
            "execution_plan_binding_status": "not_established",
            "target_binding_status": "not_established",
            "uncertainty_status": "not_established",
        },
    )
    plan_node = builder.add_node(
        node_type=ResearchNodeType.PLAN,
        producer=producer,
        summary=f"Audit method execution plan {execution_plan.plan_id}.",
        node_id=f"{workflow_id}:method-plan:{execution_plan.plan_id}",
        artifact_refs=[
            execution_plan_ref,
            catalog_snapshot_ref,
            preflight_report_ref,
            method_execution_bundle_ref,
            method_execution_bundle.program_graph_ref,
            *(
                [method_execution_bundle.environment_manifest_ref]
                if method_execution_bundle.environment_manifest_ref is not None
                else []
            ),
        ],
        output_fingerprint=stable_fingerprint(
            {
                "plan_hash": plan_hash,
                "catalog_hash": catalog_hash,
                "dependency_resolution_hash": dependency_hash,
            }
        ),
        metadata={
            "execution_plan_id": execution_plan.plan_id,
            "execution_plan_ref": str(execution_plan_ref.artifact_id),
            "catalog_snapshot_ref": str(catalog_snapshot_ref.artifact_id),
            "preflight_report_ref": str(preflight_report_ref.artifact_id),
            "method_execution_bundle_ref": str(method_execution_bundle_ref.artifact_id),
            "environment_manifest_ref": (
                str(method_execution_bundle.environment_manifest_ref.artifact_id)
                if method_execution_bundle.environment_manifest_ref is not None
                else None
            ),
            "plan_hash": plan_hash,
            "catalog_hash": catalog_hash,
            "dependency_resolution_hash": dependency_hash,
            "execution_order": list(execution_order),
            "execution_plan_binding_status": (
                "reconciled" if execution_plan_binding_reconciled else "not_established"
            ),
            "composition_groups": [
                group.model_dump(mode="json") for group in execution_plan.composition_groups
            ],
            "preflight_ready_to_run": preflight_report.ready_to_run,
        },
    )

    audit_occurrences: list[MethodBranchOccurrenceAudit] = []
    missing_occurrences = False
    mismatched_occurrences = False
    unexecuted_occurrences = False
    unplanned_occurrence_nodes = sorted(set(occurrences_by_node) - set(plan_nodes))
    if unplanned_occurrence_nodes:
        limitations.append(
            "unplanned_method_occurrence_nodes:" + ",".join(unplanned_occurrence_nodes)
        )
    for node_id in execution_order:
        planned = plan_nodes[node_id]
        actual_rows = occurrences_by_node.get(node_id, [])
        identity_matches = all(
            row.method_fqn == planned.method_fqn and row.method_version == planned.method_version
            for row in actual_rows
        )
        if actual_rows and not identity_matches:
            mismatched_occurrences = True
            limitations.append(f"method_identity_mismatch:{node_id}")
        if not actual_rows:
            missing_occurrences = True
            limitations.append(f"actual_method_occurrence_missing:{node_id}")
        statuses = {row.status for row in actual_rows}
        if "planned" in statuses:
            unexecuted_occurrences = True
            limitations.append(f"method_occurrence_not_executed:{node_id}")
        execution_status = (
            "not_observed"
            if not statuses
            else next(iter(statuses))
            if len(statuses) == 1
            else "mixed"
        )
        input_refs = _method_occurrence_input_refs(actual_rows)
        output_refs = _method_occurrence_output_refs(actual_rows)
        input_state_digests = tuple(
            sorted(
                {
                    row.dispatch.input_state_identity_sha256
                    for row in actual_rows
                    if row.dispatch is not None
                    and row.dispatch.input_state_identity_sha256 is not None
                }
            )
        )
        diagnostic_codes = tuple(
            sorted(
                {
                    diagnostic.code
                    for diagnostic in preflight_report.diagnostics
                    if node_id in diagnostic.path or diagnostic.data.get("node_id") == node_id
                }
            )
        )
        prereqs = tuple(sorted(source for source, target in dependency_edges if target == node_id))
        dispatch_elapsed_ms = _sum_optional(
            row.dispatch.dispatch_elapsed_ms if row.dispatch is not None else None
            for row in actual_rows
        )
        runner_wall_time_ms = _sum_optional(
            row.dispatch.runner_wall_time_ms if row.dispatch is not None else None
            for row in actual_rows
        )
        runner_cpu_time_ms = _sum_optional(
            row.dispatch.runner_cpu_time_ms if row.dispatch is not None else None
            for row in actual_rows
        )
        runner_compile_time_ms = _sum_optional(
            row.dispatch.runner_compile_time_ms if row.dispatch is not None else None
            for row in actual_rows
        )
        audit_row = MethodBranchOccurrenceAudit(
            node_id=node_id,
            method_fqn=planned.method_fqn,
            method_version=planned.method_version,
            schedule_index=order_index[node_id],
            prerequisite_node_ids=prereqs,
            input_ports=planned.input_ports,
            occurrence_ids=tuple(sorted(row.occurrence_id for row in actual_rows)),
            observed_method_identities=tuple(
                sorted(
                    {f"{row.method_fqn}@{row.method_version or 'unknown'}" for row in actual_rows}
                )
            ),
            method_abi_digests=tuple(
                sorted({row.method_abi_digest for row in actual_rows if row.method_abi_digest})
            ),
            method_build_digests=tuple(
                sorted({row.method_build_digest for row in actual_rows if row.method_build_digest})
            ),
            actual_backends=tuple(
                sorted(
                    {
                        row.dispatch.actual_backend
                        for row in actual_rows
                        if row.dispatch is not None and row.dispatch.actual_backend is not None
                    }
                )
            ),
            method_seeds=tuple(
                sorted(
                    {
                        row.dispatch.method_seed
                        for row in actual_rows
                        if row.dispatch is not None and row.dispatch.method_seed is not None
                    }
                )
            ),
            method_identity_status=(
                "not_observed" if not actual_rows else "matched" if identity_matches else "mismatch"
            ),
            execution_status=execution_status,
            input_state_refs=tuple(input_refs),
            input_state_digests=input_state_digests,
            output_refs=tuple(output_refs),
            preflight_diagnostic_codes=diagnostic_codes,
            dispatch_elapsed_ms=dispatch_elapsed_ms,
            runner_wall_time_ms=runner_wall_time_ms,
            runner_cpu_time_ms=runner_cpu_time_ms,
            runner_compile_time_ms=runner_compile_time_ms,
            exclusion_reason=(
                ",".join(diagnostic_codes)
                if diagnostic_codes
                else "method occurrence was not captured"
                if not actual_rows
                else None
            ),
        )
        audit_occurrences.append(audit_row)
        node_refs = [
            execution_plan_ref,
            catalog_snapshot_ref,
            preflight_report_ref,
            method_execution_bundle_ref,
            *(
                [method_execution_bundle.environment_manifest_ref]
                if method_execution_bundle.environment_manifest_ref is not None
                else []
            ),
            *input_refs,
            *output_refs,
        ]
        input_fingerprint = stable_fingerprint(
            {
                "input_state_digests": list(input_state_digests),
                "input_state_refs": [str(ref.artifact_id) for ref in input_refs],
            }
        )
        output_fingerprint = stable_fingerprint(
            {
                "output_refs": [str(ref.artifact_id) for ref in output_refs],
                "returned_slots": [
                    slot.model_dump(mode="json")
                    for row in actual_rows
                    for slot in row.returned_slots
                ],
            }
        )
        method_node = builder.add_node(
            node_type=ResearchNodeType.METHOD_EXECUTION,
            producer=planned.method_fqn,
            summary=(
                f"Method {planned.method_fqn} {execution_status.replace('_', ' ')} "
                f"under execution plan {execution_plan.plan_id}."
            ),
            node_id=f"{workflow_id}:method:{node_id}",
            artifact_refs=node_refs,
            input_fingerprint=input_fingerprint,
            output_fingerprint=output_fingerprint,
            safety_labels=[
                "candidate_execution",
                "target_binding_not_established",
                "uncertainty_not_established",
            ],
            metadata={
                "plan_node_id": node_id,
                "method_fqn": planned.method_fqn,
                "method_version": planned.method_version,
                "method_occurrence_ids": [row.occurrence_id for row in actual_rows],
                "method_abi_digests": list(audit_row.method_abi_digests),
                "method_build_digests": list(audit_row.method_build_digests),
                "actual_backends": list(audit_row.actual_backends),
                "method_seeds": list(audit_row.method_seeds),
                "execution_status": execution_status,
                "method_identity_status": audit_row.method_identity_status,
                "prerequisite_node_ids": list(prereqs),
                "input_ports": {
                    key: value.model_dump(mode="json")
                    for key, value in (planned.input_ports or {}).items()
                },
                "preflight_diagnostic_codes": list(diagnostic_codes),
                "dispatch_elapsed_ms": dispatch_elapsed_ms,
                "runner_wall_time_ms": runner_wall_time_ms,
                "runner_cpu_time_ms": runner_cpu_time_ms,
                "runner_compile_time_ms": runner_compile_time_ms,
                "target_binding_status": "not_established",
                "uncertainty_status": "not_established",
            },
        )
        builder.add_edge(
            source_node_id=plan_node.node_id,
            target_node_id=method_node.node_id,
            edge_type=ResearchEdgeType.DEPENDS_ON,
            metadata={"basis": "content_bound_execution_plan"},
        )

    node_id_to_projected = {
        str(node.metadata.get("plan_node_id")): node.node_id
        for node in builder.nodes
        if node.node_type is ResearchNodeType.METHOD_EXECUTION
    }
    for source, target in dependency_edges:
        if source in node_id_to_projected and target in node_id_to_projected:
            builder.add_edge(
                source_node_id=node_id_to_projected[source],
                target_node_id=node_id_to_projected[target],
                edge_type=ResearchEdgeType.DEPENDS_ON,
                metadata={"basis": "content_bound_normalized_dependency"},
            )

    if not preflight_report.ready_to_run:
        audit_status: Literal["reconciled", "partial", "blocked"] = "blocked"
        limitations.append("preflight_report_blocks_execution")
    elif (
        dependencies is None
        or missing_occurrences
        or mismatched_occurrences
        or unexecuted_occurrences
        or profiles_not_pinned
        or selected_manifests_not_resolved
        or not content_bound_sources_resolved
        or preflight_refs_not_established
        or not execution_plan_binding_reconciled
        or bool(unplanned_occurrence_nodes)
    ):
        audit_status = "partial"
    else:
        audit_status = "reconciled"
    audit = MethodBranchAudit(
        audit_id=stable_fingerprint(
            {
                "plan_ref": str(execution_plan_ref.artifact_id),
                "bundle_ref": str(method_execution_bundle_ref.artifact_id),
                "program_graph_ref": str(method_execution_bundle.program_graph_ref.artifact_id),
                "dependency_hash": dependency_hash,
                "environment_manifest_ref": (
                    str(method_execution_bundle.environment_manifest_ref.artifact_id)
                    if method_execution_bundle.environment_manifest_ref is not None
                    else None
                ),
            }
        ),
        run_id=run_id,
        workflow_id=workflow_id,
        execution_plan_ref=execution_plan_ref,
        catalog_snapshot_ref=catalog_snapshot_ref,
        preflight_report_ref=preflight_report_ref,
        program_graph_ref=method_execution_bundle.program_graph_ref,
        method_execution_bundle_ref=method_execution_bundle_ref,
        environment_manifest_ref=method_execution_bundle.environment_manifest_ref,
        plan_hash=plan_hash,
        catalog_hash=catalog_hash,
        dependency_resolution_hash=dependency_hash,
        execution_order=tuple(execution_order),
        composition_groups=execution_plan.composition_groups,
        occurrences=tuple(audit_occurrences),
        audit_status=audit_status,
        limitations=tuple(sorted(set(limitations))),
        execution_plan_binding_status=(
            "reconciled" if execution_plan_binding_reconciled else "not_established"
        ),
    )
    artifact = builder.artifact(
        metadata={
            "branch_audit_status": audit.audit_status,
            "execution_plan_binding_status": audit.execution_plan_binding_status,
            "method_branch_audit_id": audit.audit_id,
        }
    )
    return artifact.model_copy(update={"method_branch_audits": [audit]})


def _program_graph_execution_plan_lineage(
    artifact_store: ArtifactReader | None,
    *,
    program_graph_ref: ArtifactRef,
    execution_plan_ref: ExecutionPlanRef,
    preflight_report_ref: PreflightReportRef,
) -> tuple[bool, str | None]:
    """Reconcile the selected graph manifest with its plan and preflight inputs."""

    if artifact_store is None:
        return False, "program_graph_manifest_reader_not_supplied"
    if any(
        ref.manifest_profile_sha256 is None
        for ref in (program_graph_ref, execution_plan_ref, preflight_report_ref)
    ):
        return False, "program_graph_plan_lineage_profiles_not_pinned"
    try:
        manifest = resolve_manifest_by_profile(
            artifact_store,
            program_graph_ref.artifact_id,
            program_graph_ref.manifest_profile_sha256,
        )
        if (
            manifest.kind != program_graph_ref.kind
            or manifest.media_type != program_graph_ref.media_type
        ):
            return False, "program_graph_manifest_identity_mismatch"
        graph_payload = load_core_json_artifact(artifact_store, program_graph_ref)
        graph = ProgramGraph.model_validate(graph_payload)
        if fingerprint(
            graph.model_dump(mode="json"),
            prefix=True,
            canon_spec=CanonSpec(forbid_floats=False),
        ) != str(program_graph_ref.artifact_id):
            return False, "program_graph_content_identity_mismatch"
        policy_input = next((item for item in manifest.inputs if item.role == "ir"), None)
        if policy_input is None:
            return False, "program_graph_policy_lineage_not_established"
        policy_ref = ArtifactRef(
            artifact_id=policy_input.artifact_id,
            kind="ir.trinity_bundle",
            media_type="application/json",
            manifest_profile_sha256=policy_input.manifest_profile_sha256,
        )
        expected = program_graph_input_refs(
            policy_ref=policy_ref,
            registry_bundle_ref=None,
            link_report_ref=None,
            lowered_ir_ref=None,
            params_refs={},
            method_execution_plan_ref=execution_plan_ref,
            preflight_report_ref=preflight_report_ref,
        )
    except Exception as exc:
        return False, f"program_graph_manifest_read_failed:{type(exc).__name__}"

    source_roles = {"execution_plan_source", "preflight_report"}
    expected_source_inputs = [item for item in expected if item.role in source_roles]
    actual_source_inputs = [item for item in manifest.inputs if item.role in source_roles]
    if expected_source_inputs != actual_source_inputs:
        return False, "program_graph_plan_or_preflight_lineage_mismatch"
    return True, None


def project_tool_call_result_to_research_node(
    tool_call_result: Any,
    *,
    run_id: str,
    workflow_id: str | None = None,
    node_id: str | None = None,
) -> ResearchDAGNode:
    """Project one tool call result without storing raw untrusted result text."""

    tool_name = str(getattr(tool_call_result, "tool_name", "tool"))
    raw_result = getattr(tool_call_result, "result", None)
    raw_error = getattr(tool_call_result, "error", None)
    raw_payload = raw_error if raw_error is not None else raw_result
    raw_text = _safe_json_text(raw_payload)
    call_ref = getattr(tool_call_result, "call_ref", None)
    output_ref = getattr(tool_call_result, "output_ref", None)
    artifact_refs = [ref for ref in (call_ref, output_ref) if isinstance(ref, ArtifactRef)]
    result_status = str(getattr(tool_call_result, "result_status", "not_established"))
    persistence_status = str(getattr(tool_call_result, "persistence_status", "not_configured"))
    metadata = {
        "tool_name": tool_name,
        "status": "error" if raw_error is not None else "ok",
        "result_status": result_status,
        "persistence_status": persistence_status,
        "call_id": getattr(tool_call_result, "call_id", None),
        "result_sha256": getattr(tool_call_result, "result_sha256", None),
        "duration_ms": int(getattr(tool_call_result, "duration_ms", 0) or 0),
        "argument_fingerprint": stable_fingerprint(
            getattr(tool_call_result, "arguments", {}) or {}
        ),
        "error_type": getattr(tool_call_result, "error_type", None),
    }
    builder = ResearchDAGBuilder(
        run_id=run_id,
        workflow_id=workflow_id or "tool_loop",
    )
    return builder.add_node(
        node_type=classify_tool_step(tool_name),
        producer=f"tool:{tool_name}",
        summary=f"Tool {tool_name} returned {'an error' if raw_error is not None else 'untrusted output'}; raw content redacted.",
        node_id=node_id or f"tool:{tool_name}",
        artifact_refs=artifact_refs,
        metadata=metadata,
        untrusted_text=raw_text,
    )


def project_tool_loop_result_to_research_dag(
    tool_loop_result: Any,
    *,
    run_id: str,
    workflow_id: str = "tool_loop",
    claim_ledger_ref: ArtifactRef | None = None,
) -> ResearchDAGArtifact:
    """Project a completed tool loop into a compact research DAG."""

    builder = ResearchDAGBuilder(
        run_id=run_id,
        workflow_id=workflow_id,
        claim_ledger_ref=claim_ledger_ref,
        metadata={"projection_source": "tool_loop"},
    )
    plan = builder.add_node(
        node_type=ResearchNodeType.PLAN,
        producer="agent.tool_loop",
        summary="Run tool loop and record summarized tool evidence nodes.",
        metadata={
            "iterations": int(getattr(tool_loop_result, "iterations", 0) or 0),
            "converged": bool(getattr(tool_loop_result, "converged", False)),
        },
    )
    previous_node_id = plan.node_id
    for index, tool_call in enumerate(getattr(tool_loop_result, "tool_calls_made", []) or []):
        projected = project_tool_call_result_to_research_node(
            tool_call,
            run_id=run_id,
            workflow_id=workflow_id,
            node_id=f"{workflow_id}:tool:{index + 1}:{getattr(tool_call, 'tool_name', 'tool')}",
        )
        builder_node = builder.add_node(
            node_type=projected.node_type,
            producer=projected.producer,
            summary=projected.summary,
            node_id=projected.node_id,
            artifact_refs=projected.artifact_refs,
            claim_ids=projected.claim_ids,
            input_fingerprint=projected.input_fingerprint,
            output_fingerprint=projected.output_fingerprint,
            safety_labels=projected.safety_labels,
            metadata=projected.metadata,
        )
        builder.add_edge(
            source_node_id=previous_node_id,
            target_node_id=builder_node.node_id,
            edge_type=ResearchEdgeType.DEPENDS_ON,
        )
        previous_node_id = builder_node.node_id
    return builder.artifact()


def project_provenance_graph_to_research_dag(
    *,
    run_id: str,
    workflow_id: str,
    provenance_graph: Any,
    claim_ledger_ref: ArtifactRef | None = None,
) -> ResearchDAGArtifact:
    """Project the existing run provenance graph into the Phase 1.2 DAG contract."""

    builder = ResearchDAGBuilder(
        run_id=run_id,
        workflow_id=workflow_id,
        claim_ledger_ref=claim_ledger_ref,
        metadata={"projection_source": "provenance.run_dag"},
    )
    root = builder.add_node(
        node_type=ResearchNodeType.PLAN,
        producer="provenance.run_dag",
        summary=f"Project provenance activities for workflow {workflow_id}.",
    )
    previous_node_id = root.node_id
    activities = getattr(provenance_graph, "activities", {}) or {}
    for index, activity in enumerate(activities.values()):
        label = str(getattr(activity, "label", "provenance activity"))
        node = builder.add_node(
            node_type=classify_runtime_step(
                alias=label, node_id=str(getattr(activity, "activity_type", ""))
            ),
            producer="provenance.run_dag",
            summary=label,
            node_id=f"{workflow_id}:provenance:{index + 1}",
            metadata=sanitize_public_metadata(getattr(activity, "parameters", {}) or {}),
        )
        builder.add_edge(
            source_node_id=previous_node_id,
            target_node_id=node.node_id,
            edge_type=ResearchEdgeType.DEPENDS_ON,
        )
        previous_node_id = node.node_id
    return builder.artifact()


def project_web_evidence_bundle_to_research_dag(
    bundle: Any,
    *,
    run_id: str,
    workflow_id: str = "scientist_deep_research",
    claim_ledger_ref: ArtifactRef | None = None,
) -> ResearchDAGArtifact:
    """Project a Scholar WebEvidenceBundle into query/fetch/extract/verify DAG nodes."""

    builder = ResearchDAGBuilder(
        run_id=run_id,
        workflow_id=workflow_id,
        claim_ledger_ref=claim_ledger_ref,
        metadata={
            "projection_source": "scholar.web_evidence_bundle",
            "bundle_id": str(getattr(bundle, "bundle_id", "")),
        },
    )
    brief = getattr(bundle, "brief", None)
    scoped = bool(getattr(bundle, "is_scoped_discovery", False))
    question_text = str(getattr(brief, "question", "") or "Deep research evidence request.")
    question = builder.add_node(
        node_type=ResearchNodeType.QUESTION,
        producer="scholar.search",
        summary=question_text,
        input_fingerprint=stable_fingerprint(
            getattr(brief, "model_dump", lambda **_: {"question": question_text})(mode="json")
            if brief is not None
            else {"question": question_text}
        ),
    )

    query_node_by_id: dict[str, str] = {}
    graph = getattr(bundle, "query_graph", None)
    for query in getattr(graph, "nodes", []) or []:
        node = builder.add_node(
            node_type=ResearchNodeType.SOURCE_ACQUISITION,
            producer="scholar.query_graph",
            summary=f"Search query: {getattr(query, 'query', '')}",
            node_id=f"{workflow_id}:query:{getattr(query, 'node_id', '')}",
            metadata={
                "query_node_id": getattr(query, "node_id", ""),
                "perspective": getattr(query, "perspective", ""),
                "depth": int(getattr(query, "depth", 0) or 0),
                "status": getattr(query, "status", ""),
                "hit_count": int(getattr(query, "hit_count", 0) or 0),
            },
            input_fingerprint=stable_fingerprint(getattr(query, "query", "")),
        )
        query_node_by_id[str(getattr(query, "node_id", ""))] = node.node_id
        builder.add_edge(
            source_node_id=question.node_id,
            target_node_id=node.node_id,
            edge_type=ResearchEdgeType.DEPENDS_ON,
        )

    source_node_by_id: dict[str, str] = {}
    for source in getattr(bundle, "sources", []) or []:
        node = builder.add_node(
            node_type=ResearchNodeType.SOURCE_READ,
            producer="scholar.fetch",
            summary=f"Fetched source {getattr(source, 'title', '') or getattr(source, 'domain', '')}",
            node_id=f"{workflow_id}:source:{getattr(source, 'source_id', '')}",
            metadata={
                "source_id": getattr(source, "source_id", ""),
                "domain": getattr(source, "domain", ""),
                "source_type": getattr(source, "source_type", ""),
                "fetch_status": getattr(source, "fetch_status", ""),
                "content_type": getattr(source, "content_type", ""),
                "content_sha256": getattr(source, "content_sha256", None),
                "quality_score": str(getattr(source, "quality_score", "")),
                "paywalled": bool(getattr(source, "paywalled", False)),
            },
            output_fingerprint=stable_fingerprint(
                {
                    "source_id": getattr(source, "source_id", ""),
                    "content_sha256": getattr(source, "content_sha256", None),
                }
            ),
        )
        source_node_by_id[str(getattr(source, "source_id", ""))] = node.node_id
        if scoped:
            # One archived source can be selected by several different names.
            # Its original search_query is unrelated to this retrieval.
            parents = {
                query_node_by_id[snippet.query_node_id]
                for snippet in bundle.snippets
                if snippet.source_id == source.source_id
                and snippet.query_node_id in query_node_by_id
            }
        else:
            query_parent = _source_query_parent_node(source, query_node_by_id)
            parents = {query_parent} if query_parent is not None else set()
        for parent_id in sorted(parents):
            builder.add_edge(
                source_node_id=parent_id,
                target_node_id=node.node_id,
                edge_type=ResearchEdgeType.DERIVES,
            )

    snippet_node_by_id: dict[str, str] = {}
    for snippet in getattr(bundle, "snippets", []) or []:
        node = builder.add_node(
            node_type=ResearchNodeType.EXTRACTION,
            producer="scholar.snippet_ledger",
            summary=f"Extracted snippet {getattr(snippet, 'snippet_id', '')}",
            node_id=f"{workflow_id}:snippet:{getattr(snippet, 'snippet_id', '')}",
            metadata={
                "snippet_id": getattr(snippet, "snippet_id", ""),
                "source_id": getattr(snippet, "source_id", ""),
                "query_node_id": getattr(snippet, "query_node_id", ""),
                "start_char": int(getattr(snippet, "start_char", 0) or 0),
                "end_char": int(getattr(snippet, "end_char", 0) or 0),
                "relevance_score": str(getattr(snippet, "relevance_score", "")),
            },
            untrusted_text=str(getattr(snippet, "text", "")),
        )
        snippet_node_by_id[str(getattr(snippet, "snippet_id", ""))] = node.node_id
        parent = source_node_by_id.get(str(getattr(snippet, "source_id", "")))
        if parent is not None:
            builder.add_edge(
                source_node_id=parent,
                target_node_id=node.node_id,
                edge_type=ResearchEdgeType.DERIVES,
            )

    for support in getattr(bundle, "claim_supports", []) or []:
        claim_id = str(getattr(support, "claim_id", ""))
        metadata = getattr(support, "metadata", {}) or {}
        if scoped:
            gap = builder.add_node(
                node_type=ResearchNodeType.VERIFICATION,
                producer="scholar.scoped_discovery",
                summary="Candidate discovery only. The evidence gap remains open.",
                node_id=f"{workflow_id}:gap:{claim_id}",
                claim_ids=[claim_id] if claim_id else [],
                metadata={
                    "claim_id": claim_id,
                    "support_status": "unsupported",
                    "authority_purpose": "candidate_discovery",
                    "candidate_count": len(snippet_node_by_id),
                },
                input_fingerprint=stable_fingerprint(metadata.get("scoped_discovery")),
            )
            for parent_id in list(snippet_node_by_id.values()) or [question.node_id]:
                builder.add_edge(
                    source_node_id=parent_id,
                    target_node_id=gap.node_id,
                    edge_type=ResearchEdgeType.DEPENDS_ON,
                )
            continue
        node = builder.add_node(
            node_type=ResearchNodeType.VERIFICATION,
            producer="scholar.claim_support",
            summary=f"Mapped snippets to claim {claim_id}.",
            node_id=f"{workflow_id}:support:{claim_id}",
            claim_ids=[claim_id] if claim_id else [],
            metadata={
                "claim_id": claim_id,
                "support_score": str(getattr(support, "support_score", "")),
                "conflict_score": str(getattr(support, "conflict_score", "")),
                "support_status": metadata.get("support_status"),
                "claim_id_namespace": metadata.get("claim_id_namespace", "legacy_local"),
                "snippet_count": len(getattr(support, "snippet_ids", []) or []),
            },
            input_fingerprint=stable_fingerprint(
                {
                    "claim_id": claim_id,
                    "snippet_ids": list(getattr(support, "snippet_ids", []) or []),
                    "source_ids": list(getattr(support, "source_ids", []) or []),
                }
            ),
        )
        for snippet_id in getattr(support, "snippet_ids", []) or []:
            parent = snippet_node_by_id.get(str(snippet_id))
            if parent is None:
                continue
            builder.add_edge(
                source_node_id=parent,
                target_node_id=node.node_id,
                edge_type=ResearchEdgeType.REFUTES
                if float(getattr(support, "conflict_score", 0.0) or 0.0) >= 0.5
                else ResearchEdgeType.SUPPORTS,
                claim_ids=[claim_id] if claim_id else [],
            )

    safety_events = list(getattr(bundle, "fetch_safety_events", []) or [])
    if safety_events:
        node = builder.add_node(
            node_type=ResearchNodeType.GOVERNANCE,
            producer="scholar.safe_fetch",
            summary="Recorded fetch safety events for untrusted web evidence.",
            node_id=f"{workflow_id}:fetch-safety",
            metadata={
                "event_count": len(safety_events),
                "event_types": sorted(
                    {str(getattr(event, "event_type", "")) for event in safety_events}
                ),
                "blocked_count": sum(
                    1 for event in safety_events if getattr(event, "severity", "") == "block"
                ),
            },
        )
        builder.add_edge(
            source_node_id=question.node_id,
            target_node_id=node.node_id,
            edge_type=ResearchEdgeType.GATES,
        )

    return builder.artifact(
        metadata={
            "source_count": len(getattr(bundle, "sources", []) or []),
            "snippet_count": len(getattr(bundle, "snippets", []) or []),
            "claim_support_count": 0
            if scoped
            else len(getattr(bundle, "claim_supports", []) or []),
        }
    )


def classify_tool_step(tool_name: str) -> ResearchNodeType:
    """Map a tool name to a research DAG node type."""

    lowered = tool_name.lower()
    if any(token in lowered for token in ("search", "query", "discover", "scholar")):
        return ResearchNodeType.SOURCE_ACQUISITION
    if any(token in lowered for token in ("fetch", "read", "open", "pdf", "url", "load")):
        return ResearchNodeType.SOURCE_READ
    if any(token in lowered for token in ("verify", "freshness", "citation", "check")):
        return ResearchNodeType.VERIFICATION
    return ResearchNodeType.EXTRACTION


def project_reflexive_memory_events_to_research_dag(
    events: list[ReflexiveMemoryEvent],
    *,
    run_id: str,
    workflow_id: str = "scientist_reflexive_memory",
    claim_ledger_ref: ArtifactRef | None = None,
) -> ResearchDAGArtifact:
    """Project reflexive-memory influence into a public, redacted Research DAG."""

    builder = ResearchDAGBuilder(
        run_id=run_id,
        workflow_id=workflow_id,
        claim_ledger_ref=claim_ledger_ref,
        metadata={
            "projection_source": "scientist.reflexive_memory",
            "memory_event_count": len(events),
        },
    )
    plan = builder.add_node(
        node_type=ResearchNodeType.PLAN,
        producer="scientist.memory",
        summary="Evaluate scoped failure lessons as warning-only reflexive memory.",
        metadata={"influence_mode": "warning_anti_pattern"},
    )
    previous_node_id = plan.node_id
    for index, event in enumerate(events):
        applicability = event.applicability
        node = builder.add_node(
            node_type=ResearchNodeType.CRITIQUE,
            producer="scientist.memory",
            summary=(
                f"Memory lesson {event.lesson_id} was {event.action}; "
                "influence is warning-only and scope-checked."
            ),
            node_id=f"{workflow_id}:memory:{index + 1}:{event.lesson_id}",
            metadata={
                "event_id": event.event_id,
                "lesson_id": event.lesson_id,
                "action": event.action,
                "applies": applicability.applies,
                "applicability_reasons": list(applicability.reasons),
                "scope": dict(applicability.scope),
                "memory_influence_visible": True,
                "influence_mode": "warning_anti_pattern",
            },
            input_fingerprint=stable_fingerprint(event.model_dump(mode="json")),
            safety_labels=["reflexive_memory", "warning_only"],
        )
        event.research_dag_node_id = node.node_id
        builder.add_edge(
            source_node_id=previous_node_id,
            target_node_id=node.node_id,
            edge_type=ResearchEdgeType.DEPENDS_ON,
        )
        previous_node_id = node.node_id
    return builder.artifact(
        metadata={
            "memory_influence_status": "visible" if events else "no_memory_events",
            "retrieved_event_count": sum(1 for event in events if event.action == "retrieved"),
            "rejected_event_count": sum(1 for event in events if event.action == "rejected"),
        }
    )


def validate_memory_influence_dag_attribution(
    events: list[ReflexiveMemoryEvent],
    dag: ResearchDAGArtifact,
) -> list[str]:
    """Return violations for memory events that can influence a run without DAG attribution."""

    visible: set[tuple[str, str]] = set()
    for node in dag.nodes:
        event_id = str(node.metadata.get("event_id", ""))
        lesson_id = str(node.metadata.get("lesson_id", ""))
        if node.metadata.get("memory_influence_visible") is True:
            visible.add((event_id, lesson_id))

    violations: list[str] = []
    for event in events:
        if event.action not in {"retrieved", "applied"}:
            continue
        if (event.event_id, event.lesson_id) not in visible:
            violations.append(f"memory_influence_missing_dag_node:{event.event_id}")
    return violations


def project_memory_influence_records_to_research_dag(
    records: list[object],
    *,
    run_id: str,
    workflow_id: str = "scientist_balanced_memory",
    claim_ledger_ref: ArtifactRef | None = None,
) -> ResearchDAGArtifact:
    """Project balanced-memory influence records into a redacted Research DAG."""

    builder = ResearchDAGBuilder(
        run_id=run_id,
        workflow_id=workflow_id,
        claim_ledger_ref=claim_ledger_ref,
        metadata={
            "projection_source": "runtime.quality.memory_influence",
            "memory_influence_record_count": len(records),
        },
    )
    plan = builder.add_node(
        node_type=ResearchNodeType.PLAN,
        producer="runtime.quality.memory_influence",
        summary=(
            "Project balanced memory as future routing, search, review, or "
            "acquisition influence, never as current claim evidence."
        ),
        metadata={
            "influence_boundary": "future_only",
            "evidence_slot_admission": "forbidden",
        },
        safety_labels=["balanced_memory", "historical_prior", "not_evidence"],
    )
    previous_node_id = plan.node_id
    for index, record in enumerate(records):
        payload = _memory_influence_payload(record)
        record_id = _payload_text(
            payload,
            "record_id",
            fallback=f"memory-influence-{index + 1}",
        )
        memory_id = _payload_text(payload, "memory_id", fallback=record_id)
        memory_kind = _payload_text(payload, "memory_kind", fallback="unknown")
        influence_modes = _payload_values(payload.get("influence_modes"))
        may_not_use_for = _payload_values(payload.get("may_not_use_for"))
        node = builder.add_node(
            node_type=ResearchNodeType.CRITIQUE,
            producer="runtime.quality.memory_influence",
            summary=(
                f"Balanced memory {memory_id} ({memory_kind}) influenced future "
                "search/review posture only."
            ),
            node_id=f"{workflow_id}:memory_influence:{index + 1}:{memory_id}",
            metadata={
                "record_id": record_id,
                "memory_id": memory_id,
                "memory_kind": memory_kind,
                "source_run_id": _payload_text(payload, "source_run_id"),
                "source_kind": _payload_text(payload, "source_kind"),
                "source_status": _payload_text(payload, "source_status"),
                "influence_modes": influence_modes,
                "authoritative_for": _payload_values(payload.get("authoritative_for")),
                "may_not_use_for": may_not_use_for,
                "scope": dict(payload.get("scope") or {}),
                "applicability_reasons": _payload_values(payload.get("applicability_reasons")),
                "contamination_status": _payload_text(payload, "contamination_status"),
                "contamination_check_ref": _payload_text(payload, "contamination_check_ref"),
                "memory_influence_visible": True,
                "evidence_slot_admission": "forbidden",
            },
            input_fingerprint=stable_fingerprint(payload),
            safety_labels=["balanced_memory", "historical_prior", "not_evidence"],
        )
        builder.add_edge(
            source_node_id=previous_node_id,
            target_node_id=node.node_id,
            edge_type=ResearchEdgeType.DEPENDS_ON,
            metadata={"evidence_slot_admission": "forbidden"},
        )
        previous_node_id = node.node_id
    return builder.artifact(
        metadata={
            "memory_influence_status": "visible" if records else "no_memory_influence_records",
            "memory_influence_record_count": len(records),
            "evidence_slot_admission": "forbidden",
        }
    )


def validate_memory_influence_record_dag_attribution(
    records: list[object],
    dag: ResearchDAGArtifact,
) -> list[str]:
    """Return violations for memory influence records missing visible DAG nodes."""

    visible: set[tuple[str, str]] = set()
    for node in dag.nodes:
        if node.metadata.get("memory_influence_visible") is not True:
            continue
        visible.add(
            (
                str(node.metadata.get("record_id", "")),
                str(node.metadata.get("memory_id", "")),
            )
        )

    violations: list[str] = []
    for record in records:
        payload = _memory_influence_payload(record)
        record_id = _payload_text(payload, "record_id")
        memory_id = _payload_text(payload, "memory_id", fallback=record_id)
        if (record_id, memory_id) not in visible:
            violations.append(f"memory_influence_record_missing_dag_node:{record_id}")
    return violations


def classify_runtime_step(*, alias: str, node_id: str) -> ResearchNodeType:
    """Map existing workflow/node naming into high-level research node families."""

    text = f"{alias} {node_id}".lower()
    if any(token in text for token in ("decision_packet", "publish", "output_bundle", "brief")):
        return ResearchNodeType.PUBLICATION
    if any(token in text for token in ("governance", "gate", "preflight", "validation", "judge")):
        return ResearchNodeType.GOVERNANCE
    if any(token in text for token in ("critic", "critique", "refute", "stress", "challenge")):
        return ResearchNodeType.CRITIQUE
    if any(token in text for token in ("verify", "validity", "readiness", "freshness", "citation")):
        return ResearchNodeType.VERIFICATION
    if any(token in text for token in ("search", "source", "literature", "query", "acquire")):
        return ResearchNodeType.SOURCE_ACQUISITION
    if any(token in text for token in ("fetch", "read", "load", "extract_pdf", "table")):
        return ResearchNodeType.SOURCE_READ
    if any(token in text for token in ("extract", "compile", "translate", "candidate", "legal")):
        return ResearchNodeType.EXTRACTION
    if any(token in text for token in ("plan", "blueprint", "intent", "frame")):
        return ResearchNodeType.PLAN
    if any(token in text for token in ("causal", "simulate", "synthesis", "recommend", "summary")):
        return ResearchNodeType.SYNTHESIS
    return ResearchNodeType.SYNTHESIS


def _question_summary(state: ExperimentState | None, workflow_id: str) -> str:
    if state is None:
        return f"Research request for {workflow_id}."
    for key in (
        "research_question",
        "policy_question",
        "question",
        "user_request",
        "problem_statement",
        "objective",
    ):
        value = state.params.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return f"Research request for {workflow_id}."


def _same_artifact_ref(left: ArtifactRef, right: ArtifactRef) -> bool:
    return artifact_ref_identity_key(left) == artifact_ref_identity_key(right)


def _selected_manifest_matches(artifact_store: ArtifactReader, ref: ArtifactRef) -> bool:
    """Return whether a ref resolves to its exact selected kind and media type."""

    if ref.manifest_profile_sha256 is None:
        return False
    try:
        manifest = resolve_manifest_by_profile(
            artifact_store,
            ref.artifact_id,
            ref.manifest_profile_sha256,
        )
    except Exception:
        return False
    return manifest.kind == ref.kind and manifest.media_type == ref.media_type


def _require_content_bound_ref(
    ref: ArtifactRef,
    value: Any,
    *,
    label: str,
    artifact_store: ArtifactReader | None,
) -> bool:
    """Validate content identity and, when available, resolve the exact CAS profile."""

    model_dump = getattr(value, "model_dump", None)
    if not callable(model_dump):
        raise TypeError(f"method branch {label} must be a typed artifact")
    expected = fingerprint(
        model_dump(mode="json"),
        prefix=True,
        canon_spec=CanonSpec(forbid_floats=False),
    )
    if str(ref.artifact_id) != expected:
        raise ValueError(f"method branch {label} ref does not match artifact content")
    if artifact_store is None or not _selected_manifest_matches(artifact_store, ref):
        return False
    try:
        stored_value = load_core_json_artifact(artifact_store, ref)
    except Exception:
        return False
    return (
        fingerprint(
            stored_value,
            prefix=True,
            canon_spec=CanonSpec(forbid_floats=False),
        )
        == expected
    )


def _method_occurrence_input_refs(
    occurrences: list[MethodExecutionOccurrence],
) -> list[ArtifactRef]:
    refs: list[ArtifactRef] = []
    seen: set[tuple[str, str, str, str | None]] = set()
    for occurrence in occurrences:
        dispatch = occurrence.dispatch
        if dispatch is None:
            continue
        for ref in (
            dispatch.input_state_ref,
            dispatch.input_state_source_ref,
            dispatch.method_metric_input_capture_ref,
        ):
            if ref is None:
                continue
            identity = artifact_ref_identity_key(ref)
            if identity in seen:
                continue
            seen.add(identity)
            refs.append(ref)
    return refs


def _method_occurrence_output_refs(
    occurrences: list[MethodExecutionOccurrence],
) -> list[ArtifactRef]:
    refs: list[ArtifactRef] = []
    seen: set[tuple[str, str, str, str | None]] = set()
    for occurrence in occurrences:
        candidates = [
            slot.output_ref
            for slot in occurrence.output_slots
            if slot.status == "captured" and slot.output_ref is not None
        ]
        candidates.extend(
            artifact.artifact_ref
            for artifact in occurrence.artifacts
            if artifact.status == "captured" and artifact.artifact_ref is not None
        )
        for ref in candidates:
            identity = artifact_ref_identity_key(ref)
            if identity in seen:
                continue
            seen.add(identity)
            refs.append(ref)
    return refs


def _sum_optional(values: Any) -> float | None:
    present = [float(value) for value in values if value is not None]
    return sum(present) if present else None


def _question_fingerprint_payload(
    state: ExperimentState | None,
    workflow_id: str,
) -> dict[str, Any]:
    if state is None:
        return {"workflow_id": workflow_id}
    return {
        "workflow_id": workflow_id,
        "inputs": sorted(state.inputs),
        "params": {
            key: value
            for key, value in state.params.items()
            if key
            in {
                "research_question",
                "policy_question",
                "question",
                "problem_statement",
                "objective",
            }
        },
    }


def _record_summary(record: Any, status: str) -> str:
    alias = str(getattr(record, "alias", "node"))
    node_id = str(getattr(record, "node_id", ""))
    return f"Workflow node {alias} ({node_id}) completed with status {status}."


def _status_value(status: Any) -> str:
    return str(getattr(status, "value", status))


def _safe_json_text(value: Any) -> str:
    try:
        return json.dumps(value, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return str(value)


def _memory_influence_payload(record: object) -> dict[str, Any]:
    if hasattr(record, "model_dump"):
        return dict(record.model_dump(mode="json"))
    if isinstance(record, dict):
        return dict(record)
    return {
        key: getattr(record, key)
        for key in (
            "record_id",
            "memory_id",
            "memory_kind",
            "source_run_id",
            "source_kind",
            "source_status",
            "influence_modes",
            "authoritative_for",
            "may_not_use_for",
            "scope",
            "applicability_reasons",
            "contamination_status",
            "contamination_check_ref",
        )
        if hasattr(record, key)
    }


def _payload_text(
    payload: dict[str, Any],
    key: str,
    *,
    fallback: str = "",
) -> str:
    value = payload.get(key, fallback)
    raw = getattr(value, "value", value)
    text = str(raw or "").strip()
    return text or fallback


def _payload_values(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, dict):
        return [str(item) for item in value.values() if str(item)]
    if isinstance(value, list | tuple | set):
        return [str(getattr(item, "value", item)) for item in value if str(item)]
    return [str(getattr(value, "value", value))]


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on", "enabled"}
    return bool(value)


def _source_query_parent_node(source: Any, query_node_by_id: dict[str, str]) -> str | None:
    query = str(getattr(source, "search_query", "") or "")
    if not query_node_by_id:
        return None
    for query_id, node_id in query_node_by_id.items():
        if query_id and query_id in query:
            return node_id
    return next(iter(query_node_by_id.values()))


__all__ = [
    "REQUIRE_RESEARCH_DAG_FOR_PUBLICATION_FLAG",
    "RESEARCH_DAG_FEATURE_FLAG",
    "SELECTED_RESEARCH_DAG_WORKFLOWS",
    "classify_runtime_step",
    "classify_tool_step",
    "is_research_dag_enabled",
    "is_research_dag_required_for_publication",
    "project_memory_influence_records_to_research_dag",
    "project_execution_plan_search_ledger_to_research_audit",
    "project_method_execution_bundle_to_research_dag",
    "project_provenance_graph_to_research_dag",
    "project_reflexive_memory_events_to_research_dag",
    "project_tool_call_result_to_research_node",
    "project_tool_loop_result_to_research_dag",
    "project_web_evidence_bundle_to_research_dag",
    "project_workflow_execution_to_research_dag",
    "validate_memory_influence_dag_attribution",
    "validate_memory_influence_record_dag_attribution",
]
