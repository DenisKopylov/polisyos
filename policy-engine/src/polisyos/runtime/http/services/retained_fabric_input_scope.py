"""Read the retained Fabric input scope selected by an owned Workflow run."""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING

from polisyos.core.artifacts import (
    ArtifactRef,
    ArtifactTenantContextInfo,
    CoreJSONArtifactBoundedMemberReader,
    CoreJsonReadLimits,
    ProducerInfo,
    SchemaInfo,
    artifact_ref_identity_key,
    matches_runtime_protocol,
    read_core_json_artifact_bounded,
    validate_core_model_bounded_read,
)
from polisyos.core.contracts import (
    FabricMeasurementOccurrence,
    RetainedFabricInputScopeProjection,
    RunRetainedFabricInputScope,
    scoped_measurement_occurrence_manifest_inputs,
)
from polisyos.core.trace import RunTerminality
from polisyos.runtime.http.services.adapters.core_run import _terminal_workflow_output_refs
from polisyos.scientist.orchestration.engine import ExperimentState

if TYPE_CHECKING:
    from polisyos.core.artifacts import ArtifactStore
    from polisyos.core.security import AccessScope

    from .run_index import IndexedRunRecord


_STATE_READ_LIMITS = CoreJsonReadLimits(
    max_bytes=8 * 1024 * 1024, max_depth=64, max_elements=200_000, max_manifest_bytes=65_536
)
_SCOPE_READ_LIMITS = CoreJsonReadLimits(
    max_bytes=128 * 1024, max_depth=16, max_elements=2048, max_manifest_bytes=65_536
)


def read_retained_fabric_input_scope(
    run: IndexedRunRecord, *, store: ArtifactStore, scope: AccessScope
) -> RunRetainedFabricInputScope | None:
    """Read only the exact scope from the finalized and same-cell Workflow state.

    Args:
        run: Workflow run selected through the normal run index and finalizer.
        store: Server-owned artifact store used for exact profile reads.
        scope: Verified request scope after the standard run review decision.

    Returns:
        The selected historical coordinates, or omission when unavailable.
    """
    state_ref = run.experiment_state_ref
    manifest_ref = run.details.manifest_ref
    if (
        not scope.cell_id
        or (run.details.tenant_id, run.details.cell_id) != (scope.tenant_id, scope.cell_id)
        or run.summary.run_terminality is not RunTerminality.TERMINAL
        or run.workflow_report_ref is None
        or state_ref is None
        or manifest_ref is None
        or not matches_runtime_protocol(store, CoreJSONArtifactBoundedMemberReader)
    ):
        return None
    projection_refs = [
        ref
        for ref in run.details.root_artifacts
        if ref.kind == RetainedFabricInputScopeProjection.ARTIFACT_KIND
    ]
    if len(projection_refs) != 1:
        return None
    (projection_ref,) = projection_refs
    tenant = ArtifactTenantContextInfo(tenant_id=scope.tenant_id, cell_id=scope.cell_id)

    try:
        from polisyos.scientist.compute import MethodMetricSourceReadBudget

        final_state_ref, report_ref, unscoped = _terminal_workflow_output_refs(
            store=store,
            run_dir=run.run_dir,
            run_id=run.run_id,
            tenant_id=tenant.tenant_id,
            cell_id=tenant.cell_id,
            expected_manifest_ref=manifest_ref,
            aggregate_read_budget=MethodMetricSourceReadBudget(max_bytes=16 * 1024 * 1024),
        )
        if unscoped or final_state_ref != state_ref or report_ref != run.workflow_report_ref:
            return None

        state_read = read_core_json_artifact_bounded(store, state_ref, limits=_STATE_READ_LIMITS)
        if (
            not state_read.payload_integrity_verified
            or state_read.manifest.tenant_context != tenant
            or state_read.manifest.artifact_schema
            != SchemaInfo(
                name="polisyos.scientist.orchestration.engine.ExperimentState", version="1.3"
            )
        ):
            return None
        state = ExperimentState.model_validate(state_read.value)
        selected_ref, result_ref, bindings_ref = state.retained_fabric_input_scope_selection()
        if (
            state.run_id != run.run_id
            or selected_ref is None
            or artifact_ref_identity_key(selected_ref) != artifact_ref_identity_key(projection_ref)
            or result_ref is None
            or bindings_ref is None
        ):
            return None
        result_identity = artifact_ref_identity_key(result_ref)
        if (
            sum(
                artifact_ref_identity_key(ref) == result_identity
                for ref in run.details.root_artifacts
            )
            != 1
        ):
            return None

        read = read_core_json_artifact_bounded(store, projection_ref, limits=_SCOPE_READ_LIMITS)
        model = RetainedFabricInputScopeProjection
        if (
            not read.payload_integrity_verified
            or read.manifest.tenant_context != tenant
            or read.manifest.artifact_schema
            != SchemaInfo(name=model.ARTIFACT_SCHEMA_NAME, version=model.ARTIFACT_SCHEMA_VERSION)
            or read.manifest.producer
            != ProducerInfo(
                component=model.ARTIFACT_PRODUCER_COMPONENT, version=model.ARTIFACT_PRODUCER_VERSION
            )
        ):
            return None
        projection = validate_core_model_bounded_read(model, read)
        if (
            projection.run_id != run.run_id
            or read.manifest.inputs != projection.lineage_inputs()
            or artifact_ref_identity_key(projection.simulation_result_ref) != result_identity
            or artifact_ref_identity_key(projection.input_bindings_ref)
            != artifact_ref_identity_key(bindings_ref)
            or not _selected_source_rows_match(store, projection)
        ):
            return None
        return RunRetainedFabricInputScope(projection_ref=projection_ref, projection=projection)
    except (OSError, RuntimeError, TypeError, ValueError):
        return None


def _selected_source_rows_match(
    store: ArtifactStore, projection: RetainedFabricInputScopeProjection
) -> bool:
    for row in projection.observations:
        source = row.source
        if source is None:
            continue
        selected_ref = ArtifactRef.model_validate(source.occurrence_ref.model_dump())
        read = read_core_json_artifact_bounded(store, selected_ref, limits=_SCOPE_READ_LIMITS)
        if not read.payload_integrity_verified:
            return False
        occurrence = validate_core_model_bounded_read(FabricMeasurementOccurrence, read)
        selection = occurrence.source_selection
        if (
            tuple(read.manifest.inputs) != scoped_measurement_occurrence_manifest_inputs(occurrence)
            or occurrence.observation_id != source.observation_id
            or occurrence.source_scope != row.scope
            or occurrence.canonical_unit != row.unit_id
            or Decimal(occurrence.canonical_value) != source.canonical_value
            or selection.snapshot_ref != source.data_snapshot_ref
            or selection.fetch_receipt_ref != source.fetch_receipt_ref
            or selection.measurement_root_ref != source.measurement_root_ref
            or selection.catalog_binding_ref != source.catalog_binding_ref
            or selection.row.index != source.row_index
            or selection.canonical_variable != source.canonical_variable
        ):
            return False
    return True
