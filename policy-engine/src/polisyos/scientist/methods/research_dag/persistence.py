"""CAS persistence helpers for ResearchDAGArtifact."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from polisyos.core.artifacts import resolve_manifest_by_profile
from polisyos.core.artifacts.manifest import (
    ArtifactRef,
    InputRef,
    SchemaInfo,
    artifact_ref_identity_key,
    input_ref_from_artifact_ref,
)
from polisyos.core.artifacts.store import PutOptions
from polisyos.core.canon import CanonSpec, fingerprint
from polisyos.scientist.methods.research_dag.models import (
    MethodBranchAudit,
    ResearchDAGArtifact,
)

RESEARCH_DAG_KIND = "scientist.research_dag"
RESEARCH_DAG_SCHEMA_NAME = "polisyos.scientist.methods.research_dag.ResearchDAGArtifact"
RESEARCH_DAG_SCHEMA_VERSION = "1.2"
SEARCH_LEDGER_KIND = "scientist.execution_plan_search_ledger"
SEARCH_LEDGER_SCHEMA_NAME = "polisyos.scientist.methods.autotune.ExecutionPlanSearchLedger"
SEARCH_LEDGER_SCHEMA_VERSION = "1.0"


def research_dag_inputs(
    *,
    node_artifact_refs: Iterable[ArtifactRef] = (),
    claim_ledger_ref: ArtifactRef | None = None,
    method_branch_audits: Iterable[MethodBranchAudit] = (),
) -> list[InputRef]:
    """Build lineage inputs for a persisted research DAG."""

    inputs: list[InputRef] = []
    seen: set[tuple[tuple[str, str, str, str | None], str]] = set()

    def add(ref: ArtifactRef, role: str) -> None:
        key = (artifact_ref_identity_key(ref), role)
        if key in seen:
            return
        seen.add(key)
        inputs.append(input_ref_from_artifact_ref(ref, role=role))

    if claim_ledger_ref is not None:
        add(claim_ledger_ref, "claim_ledger")
    for index, ref in enumerate(node_artifact_refs):
        add(ref, f"research_node_artifact[{index}]")
    for audit_index, audit in enumerate(method_branch_audits):
        for ref_index, ref in enumerate(audit.artifact_refs()):
            add(ref, f"method_branch_audit[{audit_index}].source_ref[{ref_index}]")
    return inputs


def search_ledger_inputs(ledger: Any) -> list[InputRef]:
    """Build CAS lineage inputs for every selected source and result in a SearchLedger."""
    return [
        input_ref_from_artifact_ref(ref, role=f"search_ledger_source[{index}]")
        for index, ref in enumerate(ledger.artifact_refs())
    ]


def persist_execution_plan_search_ledger(store: Any, ledger: Any) -> ArtifactRef:
    """Persist a typed execution-plan SearchLedger with its exact source lineage."""
    from polisyos.scientist.methods.autotune.execution_plan import ExecutionPlanSearchLedger

    if not isinstance(ledger, ExecutionPlanSearchLedger):
        raise TypeError("execution_plan_search_ledger_model_required")
    return store.put_json(
        ledger.model_dump(mode="json"),
        PutOptions(
            kind=SEARCH_LEDGER_KIND,
            media_type="application/json",
            schema=SchemaInfo(name=SEARCH_LEDGER_SCHEMA_NAME, version=SEARCH_LEDGER_SCHEMA_VERSION),
            inputs=search_ledger_inputs(ledger) or None,
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )


def load_execution_plan_search_ledger(store: Any, ref: ArtifactRef) -> Any:
    """Load and recheck a SearchLedger and every profile-pinned source it names."""
    from polisyos.core.artifacts import load_core_json_artifact
    from polisyos.core.contracts import (
        ExecutionPlan,
        MethodCatalogSnapshot,
        PreflightReport,
    )
    from polisyos.scientist.methods.autotune.execution_plan import (
        ExecutionPlanSearchConfig,
        ExecutionPlanSearchLedger,
        execution_plan_search_candidate_id,
    )

    if ref.kind != SEARCH_LEDGER_KIND or ref.manifest_profile_sha256 is None:
        raise ValueError("execution_plan_search_ledger_exact_ref_required")
    manifest = resolve_manifest_by_profile(store, ref.artifact_id, ref.manifest_profile_sha256)
    if manifest.kind != SEARCH_LEDGER_KIND or manifest.media_type != "application/json":
        raise ValueError("execution_plan_search_ledger_manifest_mismatch")
    ledger = ExecutionPlanSearchLedger.model_validate(load_core_json_artifact(store, ref))

    def read_exact(source_ref: ArtifactRef) -> Any | None:
        if source_ref.manifest_profile_sha256 is None:
            return None
        source_manifest = resolve_manifest_by_profile(
            store,
            source_ref.artifact_id,
            source_ref.manifest_profile_sha256,
        )
        if (
            source_manifest.kind != source_ref.kind
            or source_manifest.media_type != source_ref.media_type
        ):
            raise ValueError("execution_plan_search_source_manifest_mismatch")
        return load_core_json_artifact(store, source_ref)

    if ledger.base_execution_plan_ref is not None:
        raw_plan = read_exact(ledger.base_execution_plan_ref)
        if raw_plan is not None:
            plan = ExecutionPlan.model_validate(raw_plan)
            if (
                ledger.base_execution_plan_hash is not None
                and f"sha256:{plan.stable_hash()}" != ledger.base_execution_plan_hash
            ):
                raise ValueError("execution_plan_search_base_plan_hash_mismatch")
    if ledger.catalog_snapshot_ref is not None:
        raw_catalog = read_exact(ledger.catalog_snapshot_ref)
        if raw_catalog is not None:
            catalog = MethodCatalogSnapshot.model_validate(raw_catalog)
            if (
                ledger.catalog_snapshot_hash is not None
                and f"sha256:{catalog.stable_hash()}" != ledger.catalog_snapshot_hash
            ):
                raise ValueError("execution_plan_search_catalog_hash_mismatch")
    if ledger.preflight_report_ref is not None:
        raw_preflight = read_exact(ledger.preflight_report_ref)
        if raw_preflight is not None:
            preflight = PreflightReport.model_validate(raw_preflight)
            preflight_hash = fingerprint(
                preflight.model_dump(mode="json"),
                prefix=True,
                canon_spec=CanonSpec(forbid_floats=False),
            )
            if (
                ledger.preflight_report_hash is not None
                and preflight_hash != ledger.preflight_report_hash
            ):
                raise ValueError("execution_plan_search_preflight_hash_mismatch")
    for row in ledger.candidate_records:
        candidate_refs = (() if row.candidate_ref is None else (row.candidate_ref,)) + tuple(
            row.additional_candidate_refs
        )
        for candidate_ref in candidate_refs:
            raw_candidate = read_exact(candidate_ref)
            if raw_candidate is not None:
                candidate = ExecutionPlanSearchConfig.model_validate(raw_candidate)
                if (
                    candidate != row.config
                    or execution_plan_search_candidate_id(candidate) != row.candidate_id
                ):
                    raise ValueError("execution_plan_search_candidate_content_mismatch")
        if row.evaluation_ref is not None:
            evaluation_refs = (row.evaluation_ref, *row.additional_evaluation_refs)
            if len(candidate_refs) not in {0, len(evaluation_refs)}:
                raise ValueError("execution_plan_search_candidate_evaluation_refs_unaligned")
            for index, evaluation_ref in enumerate(evaluation_refs):
                raw_evaluation = read_exact(evaluation_ref)
                if not isinstance(raw_evaluation, Mapping):
                    raise ValueError("execution_plan_search_evaluation_payload_invalid")
                try:
                    evaluated_candidate_ref = ArtifactRef.model_validate(
                        raw_evaluation.get("candidate_ref")
                    )
                except (TypeError, ValueError) as exc:
                    raise ValueError(
                        "execution_plan_search_evaluation_candidate_ref_missing"
                    ) from exc
                if (
                    evaluated_candidate_ref.manifest_profile_sha256 is None
                    or evaluated_candidate_ref.kind != "scientist.autotune.execution_plan.candidate"
                ):
                    raise ValueError("execution_plan_search_evaluation_candidate_ref_unpinned")
                raw_evaluated_candidate = read_exact(evaluated_candidate_ref)
                if raw_evaluated_candidate is None:
                    raise ValueError("execution_plan_search_evaluation_candidate_unavailable")
                evaluated_candidate = ExecutionPlanSearchConfig.model_validate(
                    raw_evaluated_candidate
                )
                if (
                    evaluated_candidate != row.config
                    or execution_plan_search_candidate_id(evaluated_candidate) != row.candidate_id
                ):
                    raise ValueError("execution_plan_search_evaluation_candidate_content_mismatch")
                if candidate_refs and artifact_ref_identity_key(
                    evaluated_candidate_ref
                ) != artifact_ref_identity_key(candidate_refs[index]):
                    raise ValueError("execution_plan_search_evaluation_candidate_ref_mismatch")
    return ledger


def persist_research_dag(
    store: Any,
    dag: ResearchDAGArtifact,
    *,
    inputs: list[InputRef] | None = None,
) -> ArtifactRef:
    """Persist a ResearchDAGArtifact as a CAS artifact."""

    refs: list[ArtifactRef] = []
    for node in dag.nodes:
        refs.extend(node.artifact_refs)
    manifest_inputs = (
        list(inputs)
        if inputs is not None
        else research_dag_inputs(
            node_artifact_refs=refs,
            claim_ledger_ref=dag.claim_ledger_ref,
            method_branch_audits=dag.method_branch_audits,
        )
        + [
            input_ref_from_artifact_ref(
                audit.search_ledger_ref,
                role=f"execution_plan_search_ledger[{index}]",
            )
            for index, audit in enumerate(dag.search_ledger_audits)
        ]
    )
    if inputs is not None:
        declared = {
            (str(item.artifact_id), item.manifest_profile_sha256) for item in manifest_inputs
        }
        missing = sorted(
            str(ref.artifact_id)
            for audit in dag.method_branch_audits
            for ref in audit.artifact_refs()
            if (str(ref.artifact_id), ref.manifest_profile_sha256) not in declared
        )
        missing.extend(
            str(audit.search_ledger_ref.artifact_id)
            for audit in dag.search_ledger_audits
            if (
                str(audit.search_ledger_ref.artifact_id),
                audit.search_ledger_ref.manifest_profile_sha256,
            )
            not in declared
        )
        if missing:
            raise ValueError(f"explicit Research DAG inputs omit audit lineage refs: {missing}")
    return store.put_json(
        dag,
        PutOptions(
            kind=RESEARCH_DAG_KIND,
            media_type="application/json",
            schema=SchemaInfo(
                name=RESEARCH_DAG_SCHEMA_NAME,
                version=RESEARCH_DAG_SCHEMA_VERSION,
            ),
            inputs=manifest_inputs or None,
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )


def load_research_dag(store: Any, ref: ArtifactRef) -> ResearchDAGArtifact:
    """Load a ResearchDAGArtifact and reconcile all persisted audits from fresh CAS reads."""
    from polisyos.core.artifacts import load_core_json_artifact
    from polisyos.core.contracts import (
        ExecutionPlan,
        MethodCatalogSnapshot,
        MethodExecutionBundle,
        PreflightReport,
    )
    from polisyos.scientist.methods.research_dag.projections import (
        project_execution_plan_search_ledger_to_research_audit,
        project_method_execution_bundle_to_research_dag,
    )

    payload = load_core_json_artifact(store, ref)
    dag = ResearchDAGArtifact.model_validate(payload)
    for audit in dag.search_ledger_audits:
        ledger = load_execution_plan_search_ledger(store, audit.search_ledger_ref)
        expected = project_execution_plan_search_ledger_to_research_audit(
            ledger,
            search_ledger_ref=audit.search_ledger_ref,
            workflow_id=dag.workflow_id,
        )
        if expected != audit:
            raise ValueError("research_dag_search_ledger_projection_mismatch")
    for audit in dag.method_branch_audits:
        for source_ref in audit.artifact_refs():
            _require_exact_selected_ref(store, source_ref, label="method_branch_source")
        execution_plan = _load_exact_selected_model(
            store,
            audit.execution_plan_ref,
            ExecutionPlan,
            label="execution_plan",
        )
        catalog_snapshot = _load_exact_selected_model(
            store,
            audit.catalog_snapshot_ref,
            MethodCatalogSnapshot,
            label="catalog_snapshot",
        )
        preflight_report = _load_exact_selected_model(
            store,
            audit.preflight_report_ref,
            PreflightReport,
            label="preflight_report",
        )
        method_execution_bundle = _load_exact_selected_model(
            store,
            audit.method_execution_bundle_ref,
            MethodExecutionBundle,
            label="method_execution_bundle",
        )
        if artifact_ref_identity_key(method_execution_bundle.program_graph_ref) != (
            artifact_ref_identity_key(audit.program_graph_ref)
        ):
            raise ValueError("research_dag_method_branch_program_graph_ref_mismatch")
        bundle_environment_ref = method_execution_bundle.environment_manifest_ref
        audit_environment_ref = audit.environment_manifest_ref
        if (bundle_environment_ref is None) != (audit_environment_ref is None) or (
            bundle_environment_ref is not None
            and audit_environment_ref is not None
            and artifact_ref_identity_key(bundle_environment_ref)
            != artifact_ref_identity_key(audit_environment_ref)
        ):
            raise ValueError("research_dag_method_branch_environment_ref_mismatch")
        expected_dag = project_method_execution_bundle_to_research_dag(
            run_id=audit.run_id,
            workflow_id=audit.workflow_id,
            execution_plan=execution_plan,
            execution_plan_ref=audit.execution_plan_ref,
            catalog_snapshot=catalog_snapshot,
            catalog_snapshot_ref=audit.catalog_snapshot_ref,
            preflight_report=preflight_report,
            preflight_report_ref=audit.preflight_report_ref,
            method_execution_bundle=method_execution_bundle,
            method_execution_bundle_ref=audit.method_execution_bundle_ref,
            artifact_store=store,
        )
        if expected_dag.method_branch_audits != [audit]:
            raise ValueError("research_dag_method_branch_projection_mismatch")
    return dag


def _require_exact_selected_ref(store: Any, ref: ArtifactRef, *, label: str) -> Any:
    """Resolve a lineage ref by its exact selected profile and validate its identity."""

    if ref.manifest_profile_sha256 is None:
        raise ValueError(f"research_dag_{label}_profile_missing")
    try:
        manifest = resolve_manifest_by_profile(
            store,
            ref.artifact_id,
            ref.manifest_profile_sha256,
        )
    except Exception as exc:
        raise ValueError(f"research_dag_{label}_profile_unavailable") from exc
    if manifest.kind != ref.kind or manifest.media_type != ref.media_type:
        raise ValueError(f"research_dag_{label}_manifest_mismatch")
    return manifest


def _load_exact_selected_model(
    store: Any,
    ref: ArtifactRef,
    model_type: type[Any],
    *,
    label: str,
) -> Any:
    """Load a typed method source only through its exact manifest profile."""

    from polisyos.core.artifacts import load_core_json_artifact

    _require_exact_selected_ref(store, ref, label=label)
    model = model_type.model_validate(load_core_json_artifact(store, ref))
    expected_id = fingerprint(
        model.model_dump(mode="json"),
        prefix=True,
        canon_spec=CanonSpec(forbid_floats=False),
    )
    if str(ref.artifact_id) != expected_id:
        raise ValueError(f"research_dag_{label}_content_mismatch")
    return model


__all__ = [
    "RESEARCH_DAG_KIND",
    "RESEARCH_DAG_SCHEMA_NAME",
    "RESEARCH_DAG_SCHEMA_VERSION",
    "SEARCH_LEDGER_KIND",
    "SEARCH_LEDGER_SCHEMA_NAME",
    "SEARCH_LEDGER_SCHEMA_VERSION",
    "load_execution_plan_search_ledger",
    "load_research_dag",
    "persist_execution_plan_search_ledger",
    "persist_research_dag",
    "research_dag_inputs",
    "search_ledger_inputs",
]
