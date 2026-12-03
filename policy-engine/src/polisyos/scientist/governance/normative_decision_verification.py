"""Fresh verifier for the selected local metric-backed normative decision."""

from __future__ import annotations

from typing import TYPE_CHECKING

from polisyos.core.artifacts import ensure_ir_artifact_store, validate_core_model_json_artifact
from polisyos.core.contracts import Metrics, SelectedArtifactRef
from polisyos.ir import (
    ArbitrationOption,
    NormativeArbitrationResult,
    NormativeArbitrationResultRef,
    NormativeAuditStatus,
    NormativeModelCompleteness,
    NormativeOutcomeChannel,
    load_normative_arbitration_result,
)
from polisyos.ir.trinity import TrinityBundle, load_trinity_bundle_artifact
from polisyos.scientist.nodes.builtins.governance.normative_arbitration_calculations import (
    TERM_WEIGHTED_WELFARE_RULE,
)
from polisyos.scientist.nodes.builtins.governance.run_normative_arbitration import (
    calculate_normative_arbitration,
)

if TYPE_CHECKING:
    from polisyos.core.artifacts import ArtifactStore, InputRef


def _selected(ref: InputRef, *, kind: str) -> SelectedArtifactRef:
    if ref.manifest_profile_sha256 is None:
        raise ValueError("normative_decision_exact_sources_unavailable")
    return SelectedArtifactRef(
        artifact_id=ref.artifact_id,
        kind=kind,
        media_type="application/json",
        manifest_profile_sha256=ref.manifest_profile_sha256,
    )


def verify_selected_normative_decision(
    store: ArtifactStore,
    ref: SelectedArtifactRef,
    *,
    case_id: str,
) -> NormativeArbitrationResult:
    """Recompute the stored decision from the exact source model and selected observations.

    The supported local profile uses finite metric observations and explicit
    term-weighted arbitration. This is mathematical and scoped feasibility
    verification. Appointment, effective time and revocation are owned by the
    protected consumer.
    """
    ir_store = ensure_ir_artifact_store(store)
    result = load_normative_arbitration_result(
        ir_store, NormativeArbitrationResultRef.model_validate(ref.model_dump())
    )
    inputs = store.get_manifest(ref).inputs
    by_role = {item.role: item for item in inputs}
    if len(inputs) != 2 or by_role.keys() != {"trinity_bundle", "metrics"}:
        raise ValueError("normative_decision_exact_sources_unavailable")
    trinity = _selected(by_role["trinity_bundle"], kind=TrinityBundle.ARTIFACT_KIND)
    metrics_ref = _selected(by_role["metrics"], kind=Metrics.ARTIFACT_KIND)
    if result.metadata.get(
        "utility_rule_version"
    ) != TERM_WEIGHTED_WELFARE_RULE or result.provenance.model_dump(exclude_defaults=True) != {
        "trinity_bundle_ref": str(trinity.artifact_id),
        "metrics_ref": str(metrics_ref.artifact_id),
    }:
        raise ValueError("normative_decision_profile_or_lineage_mismatch")
    problem = load_trinity_bundle_artifact(ir_store, trinity).problem_frame
    frame = problem.normative_frame
    if (
        problem.problem_id != case_id
        or frame is None
        or not frame.stakeholder_bindings
        or any(
            item.channel != NormativeOutcomeChannel.SIMULATION_METRIC
            for item in frame.stakeholder_bindings
        )
        or {item.constraint_id for item in problem.hard_constraints}
        != set(frame.hard_constraint_refs)
    ):
        raise ValueError("normative_decision_model_scope_mismatch")
    metrics = validate_core_model_json_artifact(Metrics, store, metrics_ref)
    expected = calculate_normative_arbitration(
        ctx=None,
        problem_frame=problem,
        metrics=metrics,
        simulation_result=None,
        simulation_result_ref=None,
        distributional_report=None,
        provenance=result.provenance,
    )
    if (
        expected.model_completeness != NormativeModelCompleteness.COMPLETE
        or any(
            row.status != NormativeAuditStatus.SATISFIED for row in expected.hard_constraint_audit
        )
        or any(
            row.status != NormativeAuditStatus.SATISFIED and "soft_right" not in row.notes
            for row in expected.rights_audit
        )
    ):
        raise ValueError("normative_decision_noncompensable_basis_unverified")
    if expected != result or expected.selected_option == ArbitrationOption.INDETERMINATE:
        raise ValueError("normative_decision_recomputed_selection_mismatch")
    return result
