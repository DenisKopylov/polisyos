"""Consume a retained correction in an explicitly invoked local candidate worker."""

from __future__ import annotations

from hashlib import sha256
from typing import TYPE_CHECKING, Any

from polisyos.core.artifacts import ArtifactRef, FileSystemCAS, load_core_json_artifact
from polisyos.core.canon import to_canonical_bytes
from polisyos.runtime.http.services.run_operation_idempotency import RuntimeOperationIntentKey
from polisyos.runtime.quality.world_feedback import (
    prepare_observed_candidate_recalculation,
    read_observed_candidate_comparison,
)
from polisyos.scientist import DecisionValidityService

if TYPE_CHECKING:
    from polisyos.runtime.http.services.control_plane_store import ControlPlaneStore

_PURPOSE = "observed_candidate.recalculate.v1"
_COMPLETION = "control.observed_candidate.compared"


def consume_observed_correction(
    store: FileSystemCAS,
    control: ControlPlaneStore,
    *,
    predecessor_packet_ref: ArtifactRef,
    delivery_id: str,
) -> ArtifactRef:
    """Run one source-bound correction or return its still-current completed comparison.

    A retry after an uncertain computation must be reconciled, never dispatched again.
    Neither the input delivery nor a completed intent can grant publication authority.
    """
    scope = store.ownership_scope_evidence()
    tenant, cell = scope.get("tenant_id"), scope.get("cell_id")
    if (
        not isinstance(tenant, str)
        or not isinstance(cell, str)
        or not store.has_scoped_read_owner(tenant_id=tenant, cell_id=cell)
    ):
        raise ValueError("observed_candidate_owner_scope_required")
    delivery = control.get_outbox_event(delivery_id)
    packet_id = str(predecessor_packet_ref.artifact_id)
    if (
        delivery is None
        or delivery.topic != "control.decision_validity.event_published"
        or not isinstance(delivery.payload.get("event_id"), str)
        or not isinstance(delivery.payload.get("affected_packets"), list)
        or packet_id not in delivery.payload["affected_packets"]
    ):
        raise ValueError("observed_candidate_delivery_mismatch")
    event = DecisionValidityService(store).read_current_world_model_correction_event(
        predecessor_packet_ref=predecessor_packet_ref, event_id=delivery.payload["event_id"]
    )
    if (
        delivery.event_key != event.dedupe_key
        or delivery.payload.get("dedupe_key") != event.dedupe_key
        or delivery.payload.get("trigger_type") != event.trigger_type.value
        or delivery.payload.get("status") != event.status.value
        or delivery.payload.get("source_ref") != event.source_ref
        or delivery.payload.get("dependency_keys") != event.dependency_keys
    ):
        raise ValueError("observed_candidate_delivery_mismatch")
    packet = load_core_json_artifact(store, predecessor_packet_ref)
    run_id = packet.get("run_id") if isinstance(packet, dict) else None
    if not isinstance(run_id, str) or not run_id.strip():
        raise ValueError("observed_candidate_run_identity_required")
    request = {
        "run_id": run_id,
        "predecessor_packet_ref": predecessor_packet_ref.model_dump(mode="json"),
        "event_id": event.event_id,
        "delivery_id": delivery.event_id,
        "tenant_id": tenant,
        "cell_id": cell,
    }
    key = RuntimeOperationIntentKey(
        purpose=_PURPOSE,
        tenant_id=tenant,
        cell_id=cell,
        actor_subject_sha256=sha256(b"local:observed-candidate-worker").hexdigest(),
        scope_kind="route",
        scope_id=packet_id,
        run_id=run_id,
        intent_id=sha256(event.event_id.encode()).hexdigest(),
        body_sha256=sha256(to_canonical_bytes(request)).hexdigest(),
    )
    execute = prepare_observed_candidate_recalculation(
        store, predecessor_packet_ref=predecessor_packet_ref, event_id=event.event_id
    )
    claim = control.begin_runtime_operation_intent(key)
    if claim.record.run_id != key.run_id:
        raise ValueError("observed_candidate_run_identity_mismatch")

    def completion(ref: ArtifactRef) -> dict[str, Any]:
        return {
            **request,
            "comparison_ref": ref.model_dump(mode="json"),
            "purpose": "candidate_comparison_only",
        }

    def recheck(ref: ArtifactRef) -> ArtifactRef:
        read_observed_candidate_comparison(
            store, ref, predecessor_packet_ref=predecessor_packet_ref, event_id=event.event_id
        )
        return ref

    if claim.disposition == "completed":
        if not claim.record.result_ref_json or not claim.record.event_id:
            raise ValueError("observed_candidate_completion_missing")
        ref = ArtifactRef.model_validate_json(claim.record.result_ref_json)
        completed = control.get_outbox_event(claim.record.event_id)
        if (
            completed is None
            or completed.topic != _COMPLETION
            or completed.event_key != key.body_sha256
            or completed.run_id != run_id
            or completed.job_id is not None
            or completed.payload != completion(ref)
        ):
            raise ValueError("observed_candidate_completion_mismatch")
        return recheck(ref)
    if claim.disposition != "owner" or not claim.owner_token:
        raise ValueError(f"observed_candidate_delivery_{claim.disposition}")
    try:
        result = execute()
        control.complete_runtime_operation_intent_with_outbox(
            key=key,
            owner_token=claim.owner_token,
            result_ref_json=result.model_dump_json(),
            topic=_COMPLETION,
            event_key=key.body_sha256,
            payload=completion(result),
        )
    except Exception:
        control.require_runtime_operation_recovery(
            key=key,
            owner_token=claim.owner_token,
            reason_code="observed_candidate_completion_uncertain",
        )
        raise
    return recheck(result)
