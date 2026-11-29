"""Current completed method source reads for candidate Funnel work."""

from __future__ import annotations

from typing import TYPE_CHECKING

from polisyos.core.artifacts.manifest import ArtifactRef, InputRef, input_ref_from_artifact_ref
from polisyos.scientist.nodes.builtins.decide.policy_runtime_method_metrics import (
    _COMPLETED_METHOD_METRIC_PROJECTION_SEAL,
    CompletedMethodMetricProjectionReadResult,
    _completed_projection_metadata,
    _CompletedMethodMetricProjectionBasis,
    _same_selected_ref,
    read_completed_admitted_method_metric_projection,
)

if TYPE_CHECKING:
    from polisyos.scientist.policy_design.objectives import PolicyEvaluationVector


def is_completed_method_metric_basis(basis: object) -> bool:
    """Recognize only the opaque context issued by the completed source reader."""
    return (
        type(basis) is _CompletedMethodMetricProjectionBasis
        and basis._seal is _COMPLETED_METHOD_METRIC_PROJECTION_SEAL
    )


def revalidate_completed_method_metric_basis(
    store: object,
    basis: object,
    *,
    candidate_ref: object,
) -> CompletedMethodMetricProjectionReadResult | None:
    """Reopen a real in-process basis through its current scoped source owner.

    Other objects remain the intake consumer's responsibility. A recognized basis
    cannot be used for a different selected candidate or replaced by a changed
    completed source merely because the original run ID is unchanged.
    """
    if (
        type(basis) is not _CompletedMethodMetricProjectionBasis
        or basis._seal is not _COMPLETED_METHOD_METRIC_PROJECTION_SEAL
    ):
        return None
    if not isinstance(candidate_ref, ArtifactRef) or not _same_selected_ref(
        candidate_ref, basis.candidate_ref
    ):
        return CompletedMethodMetricProjectionReadResult(
            status="invalid", limitations=("completed_method_metric_evaluation_candidate_mismatch",)
        )
    current = read_completed_admitted_method_metric_projection(
        store,
        owner=basis._selection_owner,
        source_run_id=basis.source_run_id,
        candidate_ref=candidate_ref,
        tenant_id=basis._tenant_id,
        cell_id=basis._cell_id,
    )
    selected = current.basis
    if selected is not None and (
        selected.cache_source_identity() != basis.cache_source_identity()
        or _completed_projection_metadata(selected) != _completed_projection_metadata(basis)
    ):
        return CompletedMethodMetricProjectionReadResult(
            status="verification_missing",
            limitations=("completed_method_metric_source_changed_since_admission",),
        )
    return current


def selected_method_metric_work_inputs(
    store: object,
    basis: object,
    *,
    candidate_ref: ArtifactRef,
    evaluation: PolicyEvaluationVector,
) -> tuple[InputRef, ...] | None:
    """Recompute the selected AD01 lineage of a persisted runtime work vector."""
    from polisyos.scientist.methods.search.objective import method_metric_observation_input_refs

    current = revalidate_completed_method_metric_basis(store, basis, candidate_ref=candidate_ref)
    selected = current.basis if current is not None and current.status == "selected" else None
    if (
        selected is None
        or not selected.observations
        or evaluation.metadata.get("completed_method_metric_projection")
        != _completed_projection_metadata(selected)
        or evaluation.method_metric_observations != selected.observations
    ):
        return None
    return (
        input_ref_from_artifact_ref(
            selected.candidate_ref, role="completed_projection_source_candidate"
        ),
        input_ref_from_artifact_ref(
            selected.source_state_ref, role="completed_projection_source_state"
        ),
        input_ref_from_artifact_ref(selected.vector_ref, role="completed_projection_vector"),
        *(
            input_ref_from_artifact_ref(ref, role=role)
            for role, ref in method_metric_observation_input_refs(selected.observations)
        ),
    )
