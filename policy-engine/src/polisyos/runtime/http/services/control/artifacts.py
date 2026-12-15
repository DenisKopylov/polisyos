"""Runtime control-plane artifact helpers."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NotRequired, TypedDict, Unpack
from uuid import NAMESPACE_URL, uuid5

import polisyos.runtime.http.services._control_contracts as _contracts
from polisyos.core import artifacts as core_artifacts
from polisyos.core.artifacts import read_core_json_artifact, read_core_manifest_profile
from polisyos.core.artifacts import (
    require_return_selected_profile_writer as _require_return_selected_profile_writer,
)
from polisyos.core.artifacts.manifest import (
    ArtifactAuthorityInfo,
    ArtifactGovernanceInfo,
    ArtifactRef,
    ArtifactSameInputClosureInfo,
    ArtifactTenantContextInfo,
    InputRef,
    ProducerInfo,
    SchemaInfo,
)
from polisyos.core.artifacts.write_contract import ArtifactWriteOptions
from polisyos.core.canon import (
    CanonSpec,
    content_hash,
    to_canonical_bytes,
)
from polisyos.runtime.http.resilience import (
    _BlockingDependencyWaitTimeoutError,
    _require_runtime_ambient_ownership,
)
from polisyos.runtime.http.services.control.production_data import (
    PRODUCTION_DATA_ROOT_ENV,
    load_production_data_manifest,
    production_data_bundle_path,
    resolve_production_data_root,
)
from polisyos.runtime.quality import DiagnosticEventPayloadPolicy, RuntimeDiagnosticEventLog
from polisyos.runtime.quality.attestation import (
    ATTESTATION_SCHEMA_VERSION,
    DIAGNOSTIC_ATTESTATION_SCHEMA_VERSION,
    build_diagnostic_attestation_record,
    build_verified_attestation_record,
    serialize_attestation_record,
)
from polisyos.runtime.quality.authority import (
    AUTHORITY_ENVELOPE_CONTRACT_NAME,
    AUTHORITY_ENVELOPE_CONTRACT_VERSION,
    EvidenceAuthorityEnvelope,
    GovernanceMetadata,
    SameInputClosure,
)
from polisyos.runtime.quality.authority_reconciliation import (
    reconcile_authority_ref,
    resolve_authority_diagnostic_event_ref,
)
from polisyos.runtime.quality.diagnostic_events import (
    DIAGNOSTIC_EVENT_ARTIFACT_KIND,
    DIAGNOSTIC_EVENT_SCHEMA_NAME,
    DIAGNOSTIC_EVENT_SCHEMA_VERSION,
    DiagnosticEvent,
    validate_diagnostic_event,
)
from polisyos.runtime.quality.production_data_paths import contained_path

NORMATIVE_APPLICABILITY_REPORT_KIND = "lex.normative_applicability_report"
AUTHORITY_ENVELOPE_ARTIFACT_KIND = core_artifacts.AUTHORITY_ENVELOPE_ARTIFACT_KIND
TRUST_BOUNDARY_ATTESTATION_ARTIFACT_KIND = "runtime_quality.trust_boundary_attestation"


@dataclass(frozen=True, slots=True)
class AuthorityArtifactWriteResult:
    """Return refs produced by one authority-aware runtime CAS write."""

    cas_ref: ArtifactRef
    payload_sha256: str
    manifest_ref: str
    authority_envelope_ref: ArtifactRef
    diagnostic_event_ref: ArtifactRef
    identity_context: AuthorityArtifactIdentityContext


@dataclass(frozen=True, slots=True)
class AuthorityArtifactIdentityContext:
    """Complete caller-declared authority identity for reuse and readback."""

    evidence_id: str
    evidence_class: str
    authority_role: str
    provenance_kind: str
    owner: str
    reader_contract: str
    reader_contract_version: str
    tenant_id: str
    cell_id: str | None
    run_id: str
    job_id: str
    trace_id: str
    span_id: str
    parent_span_id: str | None
    requested_execution_profile: str | None
    effective_execution_profile: str
    phase: str
    generated_at: str
    as_of_time: str
    same_input_closure: SameInputClosure
    manifest_inputs: tuple[InputRef, ...]
    manifest_governance: ArtifactGovernanceInfo | None
    input_refs: tuple[str, ...]
    effective_mode_ref: str
    validation_status: str
    blocking_status: str
    governance: GovernanceMetadata
    degradation_ledger_ref: str | None = None
    schema_compatibility_ref: str | None = None
    semantic_binding_ref: str | None = None
    attestation_ref: str | None = None
    redaction_policy_ref: str | None = None
    event_id: str | None = None
    event_source: str = "polisyos.runtime.cas"
    event_type: str = "polisyos.runtime.diagnostic.cas_write.v1"
    event_subject: str | None = None
    state_before: str | None = None
    state_after: str | None = "persisted"
    manifest_canon: core_artifacts.CanonInfo | None = None


class _AuthorityArtifactWriteFields(TypedDict):
    """Typed keyword boundary for runtime authority artifact writes."""

    evidence_id: str
    evidence_class: str
    authority_role: str
    provenance_kind: str
    owner: str
    reader_contract: str
    reader_contract_version: str
    tenant_id: str
    cell_id: str | None
    run_id: str
    job_id: str
    trace_id: str
    span_id: str
    parent_span_id: str | None
    requested_execution_profile: str | None
    effective_execution_profile: str
    phase: str
    generated_at: str
    as_of_time: str
    same_input_closure: SameInputClosure | Mapping[str, object]
    input_refs: list[str] | tuple[str, ...] | None
    effective_mode_ref: str
    validation_status: str
    blocking_status: str
    governance: GovernanceMetadata | Mapping[str, object]
    degradation_ledger_ref: NotRequired[str | None]
    schema_compatibility_ref: NotRequired[str | None]
    semantic_binding_ref: NotRequired[str | None]
    attestation_ref: NotRequired[str | None]
    redaction_policy_ref: NotRequired[str | None]
    event_id: NotRequired[str | None]
    event_source: NotRequired[str]
    event_type: NotRequired[str]
    event_subject: NotRequired[str | None]
    state_before: NotRequired[str | None]
    state_after: NotRequired[str | None]
    canon_spec: NotRequired[CanonSpec | None]


def _make_artifact_ref(
    ref_str: str,
    *,
    kind: str,
    media_type: str = "application/json",
) -> ArtifactRef:
    return _contracts._make_artifact_ref(ref_str, kind=kind, media_type=media_type)


def _typed_artifact_ref[ArtifactRefModelT: ArtifactRef](
    ref_str: str,
    *,
    kind: str,
    ref_type: type[ArtifactRefModelT],
    media_type: str = "application/json",
) -> ArtifactRefModelT:
    return ref_type.model_validate(
        _make_artifact_ref(ref_str, kind=kind, media_type=media_type).model_dump(mode="json")
    )


def _artifact_ref_from_summary_payload(
    payload: object,
    *,
    kind: str,
    media_type: str = "application/json",
) -> ArtifactRef | None:
    if not isinstance(payload, dict):
        return None
    artifact_id = payload.get("artifact_id")
    if not isinstance(artifact_id, str) or not artifact_id:
        return None
    if payload.get("manifest_profile_sha256") is not None:
        return ArtifactRef.model_validate(
            {
                "artifact_id": artifact_id,
                "kind": kind,
                "media_type": media_type,
                "manifest_profile_sha256": payload["manifest_profile_sha256"],
            }
        )
    return _make_artifact_ref(artifact_id, kind=kind, media_type=media_type)


def _normative_applicability_report_write_options(
    *,
    inputs: list[InputRef] | None = None,
) -> ArtifactWriteOptions:
    return ArtifactWriteOptions(
        kind=NORMATIVE_APPLICABILITY_REPORT_KIND,
        media_type="application/json",
        schema=SchemaInfo(
            name="polisyos.lex.NormativeApplicabilityReport",
            version="1.0",
        ),
        inputs=list(inputs or []),
    )


def write_authority_artifact(
    store: core_artifacts.ArtifactStore,
    payload: object,
    opts: ArtifactWriteOptions,
    *,
    evidence_id: str,
    evidence_class: str,
    authority_role: str,
    provenance_kind: str,
    owner: str,
    reader_contract: str,
    reader_contract_version: str,
    tenant_id: str,
    cell_id: str | None,
    run_id: str,
    job_id: str,
    trace_id: str,
    span_id: str,
    parent_span_id: str | None,
    requested_execution_profile: str | None,
    effective_execution_profile: str,
    phase: str,
    generated_at: str,
    as_of_time: str,
    same_input_closure: SameInputClosure | Mapping[str, Any],
    input_refs: list[str] | tuple[str, ...] | None,
    effective_mode_ref: str,
    validation_status: str,
    blocking_status: str,
    governance: GovernanceMetadata | Mapping[str, Any],
    degradation_ledger_ref: str | None = None,
    schema_compatibility_ref: str | None = None,
    semantic_binding_ref: str | None = None,
    attestation_ref: str | None = None,
    redaction_policy_ref: str | None = None,
    event_id: str | None = None,
    event_source: str = "polisyos.runtime.cas",
    event_type: str = "polisyos.runtime.diagnostic.cas_write.v1",
    event_subject: str | None = None,
    state_before: str | None = None,
    state_after: str | None = "persisted",
    canon_spec: CanonSpec | None = None,
) -> AuthorityArtifactWriteResult:
    """Write a runtime authority artifact plus linked envelope/event records to CAS."""

    if requested_execution_profile is not None and (
        not isinstance(requested_execution_profile, str) or not requested_execution_profile.strip()
    ):
        raise ValueError("authority identity field 'requested_execution_profile' is invalid")
    if canon_spec is None:
        canon_spec = CanonSpec()
    elif not isinstance(canon_spec, CanonSpec):
        raise TypeError("authority canon_spec must be a CanonSpec")
    manifest_canon = _authority_manifest_canon(opts, canon_spec)
    opts = replace(opts, canon=manifest_canon)
    payload_bytes = to_canonical_bytes(payload, canon_spec)
    payload_sha256 = content_hash(payload_bytes)
    cas_ref_value = f"sha256:{payload_sha256}"
    manifest_ref = f"cas-manifest://{cas_ref_value}"
    producer = _require_producer(opts)
    schema = _require_schema(opts)
    closure = SameInputClosure.model_validate(same_input_closure)
    authority_governance = GovernanceMetadata.model_validate(governance)
    manifest_inputs = _coerce_manifest_inputs(opts.inputs)
    envelope_input_refs = tuple(input_refs or _input_ref_values(manifest_inputs))
    expected_context = AuthorityArtifactIdentityContext(
        evidence_id=evidence_id,
        evidence_class=evidence_class,
        authority_role=authority_role,
        provenance_kind=provenance_kind,
        owner=owner,
        reader_contract=reader_contract,
        reader_contract_version=reader_contract_version,
        tenant_id=tenant_id,
        cell_id=cell_id,
        run_id=run_id,
        job_id=job_id,
        trace_id=trace_id,
        span_id=span_id,
        parent_span_id=parent_span_id,
        requested_execution_profile=requested_execution_profile,
        effective_execution_profile=effective_execution_profile,
        phase=phase,
        generated_at=generated_at,
        as_of_time=as_of_time,
        same_input_closure=closure,
        manifest_inputs=tuple(manifest_inputs),
        manifest_governance=_copy_governance(opts),
        input_refs=envelope_input_refs,
        effective_mode_ref=effective_mode_ref,
        validation_status=validation_status,
        blocking_status=blocking_status,
        governance=authority_governance,
        degradation_ledger_ref=degradation_ledger_ref,
        schema_compatibility_ref=schema_compatibility_ref,
        semantic_binding_ref=semantic_binding_ref,
        attestation_ref=attestation_ref,
        redaction_policy_ref=redaction_policy_ref,
        event_id=event_id,
        event_source=event_source,
        event_type=event_type,
        event_subject=event_subject,
        state_before=state_before,
        state_after=state_after,
        manifest_canon=manifest_canon,
    )
    existing = _existing_authority_result_for_visible_views(
        store,
        cas_ref_value=cas_ref_value,
        payload_sha256=payload_sha256,
        opts=opts,
        expected_context=expected_context,
        allow_new_canon_profile=True,
    )
    if existing is not None:
        return existing
    expected_context, attestation_payload = _freeze_cas_writer_attestation_identity(
        expected_context,
        cas_ref_value=cas_ref_value,
        manifest_ref=manifest_ref,
        payload_sha256=payload_sha256,
        schema=schema,
        producer=producer,
    )
    _require_return_selected_profile_writer(store, "put_json")
    effective_attestation_ref = _persist_cas_writer_attestation(
        store,
        payload=attestation_payload,
        expected_ref=expected_context.attestation_ref,
        producer=producer,
        tenant_id=tenant_id,
        cell_id=cell_id,
    )

    diagnostic_event = _build_diagnostic_event(
        event_id=event_id,
        evidence_id=evidence_id,
        cas_ref=cas_ref_value,
        event_source=event_source,
        event_type=event_type,
        event_subject=event_subject,
        event_time=generated_at,
        run_id=run_id,
        job_id=job_id,
        tenant_id=tenant_id,
        cell_id=cell_id,
        trace_id=trace_id,
        span_id=span_id,
        parent_span_id=parent_span_id,
        producer=producer,
        execution_profile=effective_execution_profile,
        phase=phase,
        state_before=state_before,
        state_after=state_after,
        input_refs=envelope_input_refs,
        blocking_status=blocking_status,
        redaction_policy_ref=redaction_policy_ref,
    )
    diagnostic_event_ref = store.put_json(
        diagnostic_event.model_dump(mode="json"),
        _diagnostic_event_write_options(
            opts,
            inputs=manifest_inputs,
            tenant_id=tenant_id,
            cell_id=cell_id,
            same_input_closure=closure,
        ),
        canon_spec,
        return_selected_profile=True,
    )
    if diagnostic_event_ref.manifest_profile_sha256 is None:
        raise ValueError("authority_diagnostic_event_selected_profile_missing")

    authority_envelope = EvidenceAuthorityEnvelope.model_validate(
        {
            "evidence_id": evidence_id,
            "artifact_ref": cas_ref_value,
            "artifact_kind": opts.kind,
            "evidence_class": evidence_class,
            "authority_role": authority_role,
            "provenance_kind": provenance_kind,
            "producer_component": str(producer.component),
            "producer_version": producer.version,
            "owner": owner,
            "runtime_event_ref": str(diagnostic_event_ref.artifact_id),
            "runtime_event_manifest_profile_sha256": (diagnostic_event_ref.manifest_profile_sha256),
            "cas_ref": cas_ref_value,
            "payload_sha256": payload_sha256,
            "schema_name": schema.name,
            "schema_version": schema.version,
            "reader_contract": reader_contract,
            "reader_contract_version": reader_contract_version,
            "tenant_id": tenant_id,
            "cell_id": cell_id,
            "run_id": run_id,
            "job_id": job_id,
            "trace_id": trace_id,
            "span_id": span_id,
            "parent_span_id": parent_span_id,
            "requested_execution_profile": requested_execution_profile,
            "effective_execution_profile": effective_execution_profile,
            "phase": phase,
            "state_before": state_before,
            "state_after": state_after,
            "generated_at": generated_at,
            "as_of_time": as_of_time,
            "same_input_closure": closure.model_dump(mode="json"),
            "input_refs": envelope_input_refs,
            "output_refs": (cas_ref_value,),
            "effective_mode_ref": effective_mode_ref,
            "degradation_ledger_ref": degradation_ledger_ref,
            "schema_compatibility_ref": schema_compatibility_ref,
            "semantic_binding_ref": semantic_binding_ref,
            "attestation_ref": effective_attestation_ref,
            "redaction_policy_ref": redaction_policy_ref,
            "validation_status": validation_status,
            "blocking_status": blocking_status,
            "governance": authority_governance.model_dump(mode="json"),
        }
    )
    authority_envelope_ref = store.put_json(
        authority_envelope.model_dump(mode="json"),
        _authority_envelope_write_options(
            opts,
            inputs=manifest_inputs,
            tenant_id=tenant_id,
            cell_id=cell_id,
            same_input_closure=closure,
        ),
        canon_spec,
        return_selected_profile=True,
    )
    if authority_envelope_ref.manifest_profile_sha256 is None:
        raise ValueError("authority_envelope_selected_profile_missing")

    payload_options = _authority_payload_write_options(
        opts,
        inputs=manifest_inputs,
        tenant_id=tenant_id,
        cell_id=cell_id,
        same_input_closure=closure,
        authority_envelope_ref=authority_envelope_ref,
        diagnostic_event_ref=str(diagnostic_event_ref.artifact_id),
        diagnostic_event_manifest_profile_sha256=diagnostic_event_ref.manifest_profile_sha256,
        manifest_ref=manifest_ref,
        payload_sha256=payload_sha256,
    )
    try:
        cas_ref = store.put_json(payload, payload_options, canon_spec, return_selected_profile=True)
    except _BlockingDependencyWaitTimeoutError as write_timeout:
        if (
            type(write_timeout) is not _BlockingDependencyWaitTimeoutError
            or write_timeout.dependency != "content_addressed_storage"
            or write_timeout.code != "content_addressed_storage_timeout"
        ):
            raise
        # The original worker may have published these bytes. Never repeat the
        # write or use its late response as proof. Reopen the exact stored links.
        try:
            _require_runtime_ambient_ownership(store)
            recovered = _existing_authority_result_for_visible_views(
                store,
                cas_ref_value=cas_ref_value,
                payload_sha256=payload_sha256,
                opts=opts,
                expected_context=expected_context,
            )
        except (OSError, RuntimeError, TypeError, ValueError):
            raise write_timeout from None
        if (
            recovered is None
            or core_artifacts.artifact_ref_identity_key(recovered.authority_envelope_ref)
            != core_artifacts.artifact_ref_identity_key(authority_envelope_ref)
            or core_artifacts.artifact_ref_identity_key(recovered.diagnostic_event_ref)
            != core_artifacts.artifact_ref_identity_key(diagnostic_event_ref)
        ):
            raise
        return recovered
    if cas_ref.manifest_profile_sha256 is None:
        raise ValueError("authority_payload_selected_profile_missing")
    if str(cas_ref.artifact_id) != cas_ref_value:
        raise ValueError(
            "authority payload CAS ref changed during write: "
            f"expected {cas_ref_value}, got {cas_ref.artifact_id}"
        )
    _assert_authority_manifest_linkage(
        store,
        cas_ref=cas_ref,
        authority_envelope_ref=authority_envelope_ref,
        diagnostic_event_ref=diagnostic_event_ref,
        manifest_ref=manifest_ref,
        payload_sha256=payload_sha256,
    )
    verified = _existing_authority_result(
        store,
        cas_ref_value=cas_ref_value,
        payload_sha256=payload_sha256,
        opts=opts,
        expected_context=expected_context,
        selected_ref=cas_ref,
    )
    if verified is None:
        raise ValueError("authority post-write identity readback missing")
    return verified


def _persist_cas_writer_attestation(
    store: core_artifacts.ArtifactStore,
    *,
    payload: dict[str, Any],
    expected_ref: str | None,
    producer: ProducerInfo,
    tenant_id: str,
    cell_id: str | None,
) -> str:
    if expected_ref is None:
        raise ValueError("authority attestation identity missing")
    ref = store.put_json(
        payload,
        _cas_writer_attestation_write_options(
            producer=producer,
            tenant_id=tenant_id,
            cell_id=cell_id,
            schema_version="1.1",
        ),
        CanonSpec(forbid_floats=False),
    )
    if str(ref.artifact_id) != expected_ref:
        raise ValueError("authority attestation identity mismatch")
    return str(ref.artifact_id)


def _cas_writer_attestation_payload(
    *,
    cas_ref_value: str,
    manifest_ref: str,
    payload_sha256: str,
    schema: SchemaInfo,
    producer: ProducerInfo,
    tenant_id: str,
    cell_id: str | None,
    execution_profile: str,
    phase: str,
    generated_at: str,
    schema_version: str = DIAGNOSTIC_ATTESTATION_SCHEMA_VERSION,
) -> dict[str, Any]:
    if schema_version not in {ATTESTATION_SCHEMA_VERSION, DIAGNOSTIC_ATTESTATION_SCHEMA_VERSION}:
        raise ValueError("unsupported CAS writer attestation format")
    builder = (
        build_verified_attestation_record
        if schema_version == ATTESTATION_SCHEMA_VERSION
        else build_diagnostic_attestation_record
    )
    record = builder(
        boundary_id="cas_writer",
        material_refs={
            "payload_bytes": f"sha256:{payload_sha256}",
            "schema_identity": f"{schema.name}@{schema.version}",
            "tenant_identity": tenant_id,
        },
        product_refs={
            "cas_ref": cas_ref_value,
            "artifact_manifest": manifest_ref,
        },
        producer_component=str(producer.component),
        producer_version=producer.version,
        tenant_id=tenant_id,
        cell_id=cell_id,
        execution_profile=execution_profile,
        metadata={
            "phase": phase,
            "source": "runtime.cas",
            "authority_role": "producer_authority",
        },
        generated_at=_event_time(generated_at),
    )
    return serialize_attestation_record(record)


def _cas_writer_attestation_write_options(
    *,
    producer: ProducerInfo,
    tenant_id: str,
    cell_id: str | None,
    schema_version: str = "1.1",
) -> ArtifactWriteOptions:
    return ArtifactWriteOptions(
        kind=TRUST_BOUNDARY_ATTESTATION_ARTIFACT_KIND,
        media_type="application/json",
        schema=SchemaInfo(
            name="polisyos.runtime.quality.AttestationRecord",
            version=schema_version,
        ),
        producer=producer,
        tenant_context=_tenant_context(tenant_id, cell_id),
    )


def _freeze_cas_writer_attestation_identity(
    context: AuthorityArtifactIdentityContext,
    *,
    cas_ref_value: str,
    manifest_ref: str,
    payload_sha256: str,
    schema: SchemaInfo,
    producer: ProducerInfo,
    schema_version: str = DIAGNOSTIC_ATTESTATION_SCHEMA_VERSION,
) -> tuple[AuthorityArtifactIdentityContext, dict[str, Any]]:
    payload = _cas_writer_attestation_payload(
        cas_ref_value=cas_ref_value,
        manifest_ref=manifest_ref,
        payload_sha256=payload_sha256,
        schema=schema,
        producer=producer,
        tenant_id=context.tenant_id,
        cell_id=context.cell_id,
        execution_profile=context.effective_execution_profile,
        phase=context.phase,
        generated_at=context.generated_at,
        schema_version=schema_version,
    )
    spec = CanonSpec(forbid_floats=False)
    expected_ref = f"sha256:{content_hash(to_canonical_bytes(payload, spec))}"
    if context.attestation_ref is not None and context.attestation_ref != expected_ref:
        raise ValueError("authority attestation identity mismatch")
    return replace(context, attestation_ref=expected_ref), payload


def write_runtime_authority_artifact(
    store: core_artifacts.ArtifactStore,
    event_log: RuntimeDiagnosticEventLog,
    payload: object,
    opts: ArtifactWriteOptions,
    **authority_fields: Unpack[_AuthorityArtifactWriteFields],
) -> AuthorityArtifactWriteResult:
    """Write a runtime authority artifact and append its event to the durable log."""

    canon_spec = authority_fields.get("canon_spec")
    if canon_spec is None:
        canon_spec = CanonSpec()
    elif not isinstance(canon_spec, CanonSpec):
        raise TypeError("authority canon_spec must be a CanonSpec")
    opts = replace(opts, canon=_authority_manifest_canon(opts, canon_spec))
    payload_sha256 = content_hash(to_canonical_bytes(payload, canon_spec))
    cas_ref_value = f"sha256:{payload_sha256}"
    expected_context = _identity_context_from_fields(opts, authority_fields, canon_spec)
    existing = _existing_authority_result_for_visible_views(
        store,
        cas_ref_value=cas_ref_value,
        payload_sha256=payload_sha256,
        opts=opts,
        expected_context=expected_context,
        allow_new_canon_profile=True,
    )
    if existing is not None:
        reconcile_authority_ref(
            artifact_store=store,
            event_log=event_log,
            cas_ref=existing.cas_ref,
            expected_tenant_id=authority_fields.get("tenant_id"),
            expected_cell_id=authority_fields.get("cell_id"),
            expected_run_id=authority_fields.get("run_id"),
            expected_job_id=authority_fields.get("job_id"),
        )
        return existing

    result = write_authority_artifact(
        store,
        payload,
        opts,
        **authority_fields,
    )
    event_payload = read_core_json_artifact(store, result.diagnostic_event_ref).value
    event = DiagnosticEvent.model_validate(event_payload)
    event_log.append(
        event,
        payload_policy=DiagnosticEventPayloadPolicy(authority_bearing=True),
    )
    return result


def _recover_candidate_terminal_authority_artifact(
    store: core_artifacts.ArtifactStore,
    event_log: RuntimeDiagnosticEventLog,
    receipt: object,
    opts: ArtifactWriteOptions,
    **authority_fields: Unpack[_AuthorityArtifactWriteFields],
) -> AuthorityArtifactWriteResult:
    """Resume an exact candidate-terminal writer after its caller verifies the fence.

    This low-level writer does not establish a marker, lease, frontier, or action
    authority. Its sink caller must verify those owners before invoking it.
    """
    from polisyos.runtime.http.services.control.run_lifecycle import (
        _acquisition_route_receipt_inputs,
    )
    from polisyos.runtime.quality.acquisition_route_loop import (
        AcquisitionCandidateRouteLoopReceipt,
    )

    if type(receipt) is not AcquisitionCandidateRouteLoopReceipt:
        raise ValueError("candidate_terminal_recovery_writer_identity_invalid")
    inputs = _acquisition_route_receipt_inputs(receipt)
    event_suffix = hashlib.sha256(
        to_canonical_bytes(receipt.model_dump(mode="json"), CanonSpec(forbid_floats=False))
    ).hexdigest()
    closure = SameInputClosure.model_validate(authority_fields.get("same_input_closure"))
    if (
        opts.kind != "runtime_quality.acquisition_route_loop_receipt"
        or opts.media_type != "application/json"
        or opts.schema is None
        or opts.schema.name != "polisyos.runtime.AcquisitionRouteLoopReceipt"
        or opts.schema.version != "3.0"
        or opts.producer is None
        or opts.producer.component != "polisyos.runtime.acquisition_route_loop"
        or opts.producer.version != "2026.08.28+ds15-c02"
        or authority_fields.get("event_type") != "polisyos.runtime.acquisition.route_loop.v3"
        or authority_fields.get("event_source") != "polisyos.runtime.quality.acquisition_route_loop"
        or authority_fields.get("tenant_id") != receipt.tenant_id
        or authority_fields.get("cell_id") != receipt.cell_id
        or authority_fields.get("run_id") != receipt.run_id
        or authority_fields.get("job_id") != receipt.job_id
        or authority_fields.get("generated_at") != receipt.generated_at.isoformat()
        or authority_fields.get("as_of_time") != receipt.generated_at.isoformat()
        or authority_fields.get("evidence_id") != receipt.receipt_id
        or authority_fields.get("phase") != "acquisition_route_loop"
        or authority_fields.get("state_before") != "candidate_input_reentry_pending"
        or authority_fields.get("state_after") != "terminal"
        or authority_fields.get("event_id")
        != f"evt_acquisition_{receipt.action_generation}_loop_terminal_{event_suffix}"
        or authority_fields.get("event_subject")
        != f"run/{receipt.run_id}/job/{receipt.job_id}/acquisition/terminal"
        or tuple(authority_fields.get("input_refs") or ()) != inputs
        or closure.closure_id != f"acquisition-route:{receipt.receipt_id}"
        or closure.status != "closed"
        or (closure.tenant_id, closure.cell_id, closure.run_id, closure.job_id)
        != (receipt.tenant_id, receipt.cell_id, receipt.run_id, receipt.job_id)
        or closure.evidence_input_refs != inputs
        or closure.closure_sha256 != receipt.route_id
        or authority_fields.get("effective_mode_ref") != receipt.route_id
        or authority_fields.get("semantic_binding_ref") != receipt.cost_basis_hash
        or authority_fields.get("requested_execution_profile") != "governed"
        or authority_fields.get("effective_execution_profile") != "governed"
        or authority_fields.get("canon_spec") != CanonSpec(forbid_floats=False)
    ):
        raise ValueError("candidate_terminal_recovery_writer_identity_invalid")
    payload = receipt.model_dump(mode="json")
    result = write_authority_artifact(store, payload, opts, **authority_fields)
    if result.cas_ref.manifest_profile_sha256 is None:
        raise ValueError("candidate_terminal_recovery_writer_profile_missing")
    event_payload = read_core_json_artifact(store, result.diagnostic_event_ref).value
    event = DiagnosticEvent.model_validate(event_payload)
    event_log.append(event, payload_policy=DiagnosticEventPayloadPolicy(authority_bearing=True))
    reconcile_authority_ref(
        artifact_store=store,
        event_log=event_log,
        cas_ref=result.cas_ref,
        expected_tenant_id=receipt.tenant_id,
        expected_cell_id=receipt.cell_id,
        expected_run_id=receipt.run_id,
        expected_job_id=receipt.job_id,
    )
    return result


def _existing_authority_result_for_visible_views(
    store: core_artifacts.ArtifactStore,
    *,
    cas_ref_value: str,
    payload_sha256: str,
    opts: ArtifactWriteOptions,
    expected_context: AuthorityArtifactIdentityContext,
    allow_new_canon_profile: bool = False,
) -> AuthorityArtifactWriteResult | None:
    """Reconcile every inventory-visible authority profile before selecting or writing.

    Default and explicit selectors may name the same verified manifest profile;
    selector spelling is not a second authority view. Distinct canonical profiles
    that both match the requested authority identity remain ambiguous and fail closed.
    Backends without filtered inventory retain the historical exact-default check.
    """
    snapshotter = getattr(store, "inventory_snapshot", None)
    if not callable(snapshotter):
        return _existing_authority_result(
            store,
            cas_ref_value=cas_ref_value,
            payload_sha256=payload_sha256,
            opts=opts,
            expected_context=expected_context,
            allow_new_canon_profile=allow_new_canon_profile,
        )
    artifact_id = core_artifacts.ArtifactID.model_validate(cas_ref_value)
    try:
        snapshot = snapshotter(artifact_id=artifact_id)
    except (OSError, TypeError, ValueError) as exc:
        raise ValueError("authority_profile_inventory_unverified") from exc
    if getattr(snapshot, "verdict", None) != "pass":
        raise ValueError("authority_profile_inventory_unverified")

    selected: AuthorityArtifactWriteResult | None = None
    selected_profile: str | None = None
    selected_projection: dict[str, object] | None = None
    for entry in getattr(snapshot, "entries", ()):
        manifest = getattr(entry, "manifest", None)
        if manifest is None or manifest.artifact_id != artifact_id:
            raise ValueError("authority_profile_inventory_identity_mismatch")
        if manifest.authority is None:
            continue
        candidate_ref = getattr(entry, "artifact_ref", None)
        if core_artifacts.is_artifact_id(candidate_ref):
            candidate_ref = _make_artifact_ref(
                str(candidate_ref),
                kind=manifest.kind,
                media_type=manifest.media_type,
            )
        if not isinstance(candidate_ref, ArtifactRef):
            raise ValueError("authority_profile_inventory_ref_untyped")
        canonical_profile = core_artifacts.artifact_manifest_profile_sha256(manifest)
        if (
            candidate_ref.manifest_profile_sha256 is not None
            and candidate_ref.manifest_profile_sha256 != canonical_profile
        ):
            raise ValueError("authority_profile_inventory_identity_mismatch")
        profile_projection = core_artifacts.artifact_manifest_profile_projection(manifest)
        candidate = _existing_authority_result(
            store,
            cas_ref_value=cas_ref_value,
            payload_sha256=payload_sha256,
            opts=opts,
            expected_context=expected_context,
            selected_ref=candidate_ref,
            allow_new_canon_profile=allow_new_canon_profile,
        )
        if candidate is None:
            continue
        if selected is None:
            selected = candidate
            selected_profile = canonical_profile
            selected_projection = profile_projection
            continue
        if (
            canonical_profile != selected_profile
            or profile_projection != selected_projection
            or replace(candidate, cas_ref=selected.cas_ref) != selected
        ):
            raise ValueError("authority_profile_inventory_multiple_matches")
    return selected


def _existing_authority_result(
    store: core_artifacts.ArtifactStore,
    *,
    cas_ref_value: str,
    payload_sha256: str,
    opts: ArtifactWriteOptions,
    expected_context: AuthorityArtifactIdentityContext,
    selected_ref: ArtifactRef | None = None,
    allow_new_canon_profile: bool = False,
) -> AuthorityArtifactWriteResult | None:
    artifact_id = core_artifacts.ArtifactID.model_validate(cas_ref_value)
    artifact_ref = selected_ref or _make_artifact_ref(cas_ref_value, kind=opts.kind)
    if (
        artifact_ref.artifact_id != artifact_id
        or artifact_ref.kind != opts.kind
        or artifact_ref.media_type != opts.media_type
    ):
        raise ValueError("selected authority artifact ref does not match write options")
    if not store.has(artifact_ref):
        if selected_ref is not None:
            return None
        if store.has(artifact_id):
            default_manifest = read_core_manifest_profile(store, artifact_id)[0]
            if default_manifest.authority is not None:
                raise ValueError("existing authority identity mismatch")
        return None
    manifest = read_core_manifest_profile(store, artifact_ref)[0]
    authority = manifest.authority
    if authority is None:
        return None
    if authority.payload_sha256 != payload_sha256:
        raise ValueError(
            "existing authority manifest payload hash mismatch for "
            f"{cas_ref_value}: expected {payload_sha256}, got {authority.payload_sha256}"
        )
    schema = _require_schema(opts)
    producer = _require_producer(opts)
    manifest_schema = manifest.artifact_schema
    manifest_producer = manifest.producer
    expected_manifest_canon = _authority_manifest_canon(
        opts,
        None,
        expected_context=expected_context,
    )
    stored_manifest_canon = manifest.canon
    if stored_manifest_canon is None:
        raise ValueError("existing authority identity mismatch")
    canon_profile_differs = stored_manifest_canon != expected_manifest_canon
    try:
        verification = store.verify(artifact_ref)
        envelope_ref = core_artifacts.resolve_authority_envelope_ref(store, authority)
        envelope_verification = store.verify(envelope_ref)
        envelope_manifest = read_core_manifest_profile(store, envelope_ref)[0]
        envelope_payload = store.get_bytes(envelope_ref)
        envelope = EvidenceAuthorityEnvelope.model_validate(
            read_core_json_artifact(
                store,
                envelope_ref,
                raw_payload_bytes=envelope_payload,
            ).value
        )
        expected_envelope_opts = _authority_envelope_write_options(
            opts,
            inputs=list(expected_context.manifest_inputs),
            tenant_id=expected_context.tenant_id,
            cell_id=expected_context.cell_id,
            same_input_closure=expected_context.same_input_closure,
        )
        expected_envelope_opts = replace(expected_envelope_opts, canon=stored_manifest_canon)
        expected_envelope_manifest = core_artifacts.expected_artifact_manifest_for_write(
            artifact_id=envelope_ref.artifact_id,
            data=envelope_payload,
            opts=expected_envelope_opts,
            created_at=envelope_manifest.created_at,
        ).model_copy(update={"manifest_schema_version": envelope_manifest.manifest_schema_version})
        if core_artifacts.artifact_manifest_profile_projection(
            envelope_manifest
        ) != core_artifacts.artifact_manifest_profile_projection(expected_envelope_manifest):
            raise ValueError("existing authority envelope manifest identity mismatch")
        diagnostic_event_ref = resolve_authority_diagnostic_event_ref(store, authority)
        diagnostic_event_id = diagnostic_event_ref.artifact_id
        diagnostic_event_manifest = read_core_manifest_profile(store, diagnostic_event_ref)[0]
        diagnostic_event_payload = store.get_bytes(diagnostic_event_ref)
        diagnostic_event = DiagnosticEvent.model_validate(
            read_core_json_artifact(
                store,
                diagnostic_event_ref,
                raw_payload_bytes=diagnostic_event_payload,
            ).value
        )
        expected_event_opts = _diagnostic_event_write_options(
            opts,
            inputs=list(expected_context.manifest_inputs),
            tenant_id=expected_context.tenant_id,
            cell_id=expected_context.cell_id,
            same_input_closure=expected_context.same_input_closure,
        )
        expected_event_opts = replace(expected_event_opts, canon=stored_manifest_canon)
        expected_event_manifest = core_artifacts.expected_artifact_manifest_for_write(
            artifact_id=diagnostic_event_id,
            data=diagnostic_event_payload,
            opts=expected_event_opts,
            created_at=diagnostic_event.event_time,
        ).model_copy(
            update={"manifest_schema_version": diagnostic_event_manifest.manifest_schema_version}
        )
        if core_artifacts.artifact_manifest_profile_projection(
            diagnostic_event_manifest
        ) != core_artifacts.artifact_manifest_profile_projection(expected_event_manifest):
            raise ValueError("existing diagnostic event manifest identity mismatch")
        expected_event_profile = core_artifacts.artifact_manifest_profile_sha256(
            expected_event_manifest
        )
        if (
            authority.diagnostic_event_manifest_profile_sha256 is not None
            and authority.diagnostic_event_manifest_profile_sha256 != expected_event_profile
        ):
            raise ValueError("existing diagnostic event profile identity mismatch")
        diagnostic_event_verification = store.verify(diagnostic_event_ref)
        attestation_id = core_artifacts.ArtifactID.model_validate(envelope.attestation_ref)
        attestation_verification = store.verify(attestation_id)
        attestation_manifest = read_core_manifest_profile(store, attestation_id)[0]
        attestation_payload = read_core_json_artifact(store, attestation_id).value
        attestation_schema = attestation_manifest.artifact_schema
        if (
            attestation_schema is None
            or attestation_schema.name != "polisyos.runtime.quality.AttestationRecord"
            or not isinstance(attestation_payload, dict)
        ):
            raise ValueError("existing attestation format not established")
        selected_format = {
            ("1.0", ATTESTATION_SCHEMA_VERSION): ATTESTATION_SCHEMA_VERSION,
            ("1.1", DIAGNOSTIC_ATTESTATION_SCHEMA_VERSION): DIAGNOSTIC_ATTESTATION_SCHEMA_VERSION,
        }.get((attestation_schema.version, attestation_payload.get("schema_version")))
        if selected_format is None:
            raise ValueError("existing attestation format not supported")
        # The retained selected chain chooses a recipe, never an authority band.
        # Both recipes must reproduce the complete current invocation identity.
        expected_context, expected_attestation_payload = _freeze_cas_writer_attestation_identity(
            expected_context,
            cas_ref_value=cas_ref_value,
            manifest_ref=f"cas-manifest://{cas_ref_value}",
            payload_sha256=payload_sha256,
            schema=schema,
            producer=producer,
            schema_version=selected_format,
        )
        if envelope.attestation_ref != expected_context.attestation_ref:
            raise ValueError("existing authority identity mismatch")
    except (TypeError, ValueError) as exc:
        raise ValueError("existing authority identity mismatch") from exc
    if (
        not verification.ok
        or not envelope_verification.ok
        or not diagnostic_event_verification.ok
        or not attestation_verification.ok
    ):
        raise ValueError("existing authority identity mismatch")
    expected_tenant = _tenant_context(
        expected_context.tenant_id,
        expected_context.cell_id,
    )
    expected_closure = _same_input_closure_summary(expected_context.same_input_closure)
    expected_event_id = expected_context.event_id or _stable_event_id(
        evidence_id=expected_context.evidence_id,
        cas_ref=cas_ref_value,
        trace_id=expected_context.trace_id,
        span_id=expected_context.span_id,
    )
    expected_event_subject = expected_context.event_subject or (
        f"run/{expected_context.run_id}/job/{expected_context.job_id}/"
        f"phase/{expected_context.phase}/artifact/{cas_ref_value}"
    )
    if (
        manifest.kind != opts.kind
        or manifest.media_type != opts.media_type
        or manifest_schema is None
        or manifest_schema.name != schema.name
        or manifest_schema.version != schema.version
        or manifest_producer is None
        or manifest_producer.component != producer.component
        or manifest_producer.version != producer.version
        or manifest.inputs != list(expected_context.manifest_inputs)
        or manifest.tenant_context != expected_tenant
        or manifest.same_input_closure != expected_closure
        or manifest.governance != expected_context.manifest_governance
        or envelope.artifact_ref != cas_ref_value
        or envelope.cas_ref != cas_ref_value
        or envelope.artifact_kind != opts.kind
        or envelope.payload_sha256 != payload_sha256
        or envelope.schema_name != schema.name
        or envelope.schema_version != schema.version
        or envelope.producer_component != str(producer.component)
        or envelope.producer_version != producer.version
        or envelope.evidence_id != expected_context.evidence_id
        or envelope.evidence_class != expected_context.evidence_class
        or envelope.authority_role != expected_context.authority_role
        or envelope.provenance_kind != expected_context.provenance_kind
        or envelope.owner != expected_context.owner
        or envelope.reader_contract != expected_context.reader_contract
        or envelope.reader_contract_version != expected_context.reader_contract_version
        or envelope.tenant_id != expected_context.tenant_id
        or envelope.cell_id != expected_context.cell_id
        or envelope.run_id != expected_context.run_id
        or envelope.job_id != expected_context.job_id
        or envelope.trace_id != expected_context.trace_id
        or envelope.span_id != expected_context.span_id
        or envelope.parent_span_id != expected_context.parent_span_id
        or envelope.requested_execution_profile != expected_context.requested_execution_profile
        or envelope.effective_execution_profile != expected_context.effective_execution_profile
        or envelope.phase != expected_context.phase
        or envelope.generated_at != expected_context.generated_at
        or envelope.as_of_time != expected_context.as_of_time
        or envelope.same_input_closure != expected_context.same_input_closure
        or envelope.input_refs != expected_context.input_refs
        or envelope.output_refs != (cas_ref_value,)
        or envelope.effective_mode_ref != expected_context.effective_mode_ref
        or envelope.validation_status != expected_context.validation_status
        or envelope.blocking_status != expected_context.blocking_status
        or envelope.governance != expected_context.governance
        or envelope.degradation_ledger_ref != expected_context.degradation_ledger_ref
        or envelope.schema_compatibility_ref != expected_context.schema_compatibility_ref
        or envelope.semantic_binding_ref != expected_context.semantic_binding_ref
        or envelope.attestation_ref != expected_context.attestation_ref
        or attestation_manifest.kind != TRUST_BOUNDARY_ATTESTATION_ARTIFACT_KIND
        or attestation_schema is None
        or attestation_schema.name != "polisyos.runtime.quality.AttestationRecord"
        or attestation_schema.version not in {"1.0", "1.1"}
        or attestation_manifest.producer != producer
        or attestation_manifest.tenant_context != expected_tenant
        or attestation_manifest.canon
        != core_artifacts.CanonInfo.from_spec(CanonSpec(forbid_floats=False))
        or attestation_payload != expected_attestation_payload
        or envelope.redaction_policy_ref != expected_context.redaction_policy_ref
        or envelope.state_before != expected_context.state_before
        or envelope.state_after != expected_context.state_after
        or envelope.runtime_event_ref != authority.diagnostic_event_ref
        or envelope.runtime_event_manifest_profile_sha256
        != authority.diagnostic_event_manifest_profile_sha256
        or diagnostic_event.event_id != expected_event_id
        or diagnostic_event.event_source != expected_context.event_source
        or diagnostic_event.event_type != expected_context.event_type
        or diagnostic_event.event_subject != expected_event_subject
        or diagnostic_event.event_time != _event_time(expected_context.generated_at)
        or diagnostic_event.trace_id != expected_context.trace_id
        or diagnostic_event.span_id != expected_context.span_id
        or diagnostic_event.parent_span_id != expected_context.parent_span_id
        or diagnostic_event.run_id != expected_context.run_id
        or diagnostic_event.job_id != expected_context.job_id
        or diagnostic_event.tenant_id != expected_context.tenant_id
        or diagnostic_event.cell_id != (expected_context.cell_id or "")
        or diagnostic_event.producer_component != str(producer.component)
        or diagnostic_event.producer_version != producer.version
        or diagnostic_event.execution_profile != expected_context.effective_execution_profile
        or diagnostic_event.phase != expected_context.phase
        or diagnostic_event.state_before != expected_context.state_before
        or diagnostic_event.state_after != expected_context.state_after
        or diagnostic_event.payload_ref != cas_ref_value
        or diagnostic_event.artifact_refs != (cas_ref_value,)
        or diagnostic_event.input_refs != expected_context.input_refs
        or diagnostic_event.blocking_status != expected_context.blocking_status
        or diagnostic_event.redaction_policy_ref != expected_context.redaction_policy_ref
    ):
        raise ValueError("existing authority identity mismatch")
    if canon_profile_differs:
        if allow_new_canon_profile:
            return None
        raise ValueError("existing authority identity mismatch")
    return AuthorityArtifactWriteResult(
        cas_ref=core_artifacts.artifact_ref_for_manifest(manifest),
        payload_sha256=payload_sha256,
        manifest_ref=authority.manifest_ref,
        authority_envelope_ref=envelope_ref,
        diagnostic_event_ref=diagnostic_event_ref,
        identity_context=expected_context,
    )


def verify_runtime_authority_artifact_identity(
    store: core_artifacts.ArtifactStore,
    *,
    artifact_id: core_artifacts.ArtifactID | ArtifactRef,
    opts: ArtifactWriteOptions,
    expected_context: AuthorityArtifactIdentityContext,
) -> AuthorityArtifactWriteResult:
    """Re-read one authority artifact through the shared strict identity owner."""

    selected_ref = artifact_id if isinstance(artifact_id, ArtifactRef) else None
    typed_id = core_artifacts.ArtifactID.model_validate(
        selected_ref.artifact_id if selected_ref is not None else artifact_id
    )
    result = _existing_authority_result(
        store,
        cas_ref_value=str(typed_id),
        payload_sha256=typed_id.hex,
        opts=opts,
        expected_context=expected_context,
        selected_ref=selected_ref,
    )
    if result is None:
        raise ValueError("authority post-write identity readback missing")
    return result


def _identity_context_from_fields(
    opts: ArtifactWriteOptions,
    values: Mapping[str, Any],
    canon_spec: CanonSpec,
) -> AuthorityArtifactIdentityContext:
    manifest_inputs = _coerce_manifest_inputs(opts.inputs)
    closure = SameInputClosure.model_validate(values.get("same_input_closure"))
    governance = GovernanceMetadata.model_validate(values.get("governance"))
    raw_input_refs = values.get("input_refs")
    input_refs = tuple(raw_input_refs or _input_ref_values(manifest_inputs))

    def required(name: str) -> str:
        value = values.get(name)
        if not isinstance(value, str) or not value:
            raise ValueError(f"authority identity field {name!r} is required")
        return value

    def requested_profile() -> str | None:
        if "requested_execution_profile" not in values:
            raise ValueError("authority identity field 'requested_execution_profile' is required")
        value = values["requested_execution_profile"]
        if value is None:
            return None
        if not isinstance(value, str) or not value.strip():
            raise ValueError("authority identity field 'requested_execution_profile' is invalid")
        return value.strip()

    return AuthorityArtifactIdentityContext(
        evidence_id=required("evidence_id"),
        evidence_class=required("evidence_class"),
        authority_role=required("authority_role"),
        provenance_kind=required("provenance_kind"),
        owner=required("owner"),
        reader_contract=required("reader_contract"),
        reader_contract_version=required("reader_contract_version"),
        tenant_id=required("tenant_id"),
        cell_id=values.get("cell_id"),
        run_id=required("run_id"),
        job_id=required("job_id"),
        trace_id=required("trace_id"),
        span_id=required("span_id"),
        parent_span_id=values.get("parent_span_id"),
        requested_execution_profile=requested_profile(),
        effective_execution_profile=required("effective_execution_profile"),
        phase=required("phase"),
        generated_at=required("generated_at"),
        as_of_time=required("as_of_time"),
        same_input_closure=closure,
        manifest_inputs=tuple(manifest_inputs),
        manifest_governance=_copy_governance(opts),
        manifest_canon=_authority_manifest_canon(opts, canon_spec),
        input_refs=input_refs,
        effective_mode_ref=required("effective_mode_ref"),
        validation_status=required("validation_status"),
        blocking_status=required("blocking_status"),
        governance=governance,
        degradation_ledger_ref=values.get("degradation_ledger_ref"),
        schema_compatibility_ref=values.get("schema_compatibility_ref"),
        semantic_binding_ref=values.get("semantic_binding_ref"),
        attestation_ref=values.get("attestation_ref"),
        redaction_policy_ref=values.get("redaction_policy_ref"),
        event_id=values.get("event_id"),
        event_source=str(values.get("event_source") or "polisyos.runtime.cas"),
        event_type=str(values.get("event_type") or "polisyos.runtime.diagnostic.cas_write.v1"),
        event_subject=values.get("event_subject"),
        state_before=values.get("state_before"),
        state_after=values.get("state_after", "persisted"),
    )


def _authority_manifest_canon(
    opts: ArtifactWriteOptions,
    canon_spec: CanonSpec | None,
    *,
    expected_context: AuthorityArtifactIdentityContext | None = None,
) -> core_artifacts.CanonInfo:
    """Bind one typed manifest profile to the encoder or preserved writer context."""
    option_canon = _coerce_authority_canon_info(opts.canon)
    context_canon = (
        None
        if expected_context is None or expected_context.manifest_canon is None
        else core_artifacts.CanonInfo.model_validate(expected_context.manifest_canon)
    )
    if canon_spec is not None:
        spec_canon = core_artifacts.CanonInfo.from_spec(canon_spec)
        if option_canon is not None and option_canon != spec_canon:
            raise ValueError(
                "authority canon metadata must match the canonicalization spec used for encoding"
            )
        if context_canon is not None and context_canon != spec_canon:
            raise ValueError("authority context canonicalization identity mismatch")
        return spec_canon
    if option_canon is not None and context_canon is not None and option_canon != context_canon:
        raise ValueError("authority manifest canonicalization identity mismatch")
    if context_canon is not None:
        return context_canon
    if option_canon is not None:
        return option_canon
    return core_artifacts.CanonInfo.from_spec(CanonSpec())


def _coerce_authority_canon_info(value: object) -> core_artifacts.CanonInfo | None:
    """Validate a supplied canonical profile without treating invalid input as absence."""
    if value is None:
        return None
    if isinstance(value, core_artifacts.CanonInfo):
        return value
    if isinstance(value, Mapping):
        return core_artifacts.CanonInfo.model_validate(value)
    raise TypeError("authority canon option must be CanonInfo or a mapping")


def _require_producer(opts: ArtifactWriteOptions) -> ProducerInfo:
    producer = opts.producer
    if producer is None:
        raise ValueError("authority writes require ArtifactWriteOptions.producer")
    return ProducerInfo.model_validate(producer)


def _require_schema(opts: ArtifactWriteOptions) -> SchemaInfo:
    schema = opts.schema
    if schema is None:
        raise ValueError("authority writes require ArtifactWriteOptions.schema")
    return SchemaInfo.model_validate(schema)


def _coerce_manifest_inputs(values: list[Any] | None) -> list[InputRef]:
    return [InputRef.model_validate(value) for value in values or []]


def _input_ref_values(inputs: list[InputRef]) -> tuple[str, ...]:
    return tuple(str(input_ref.artifact_id) for input_ref in inputs)


def _tenant_context(tenant_id: str, cell_id: str | None) -> ArtifactTenantContextInfo:
    return ArtifactTenantContextInfo(tenant_id=tenant_id, cell_id=cell_id)


def _same_input_closure_summary(
    closure: SameInputClosure,
) -> ArtifactSameInputClosureInfo:
    return ArtifactSameInputClosureInfo(
        closure_id=closure.closure_id,
        status=closure.status,
        closure_sha256=closure.closure_sha256,
        run_id=closure.run_id,
        job_id=closure.job_id,
        tenant_id=closure.tenant_id,
        cell_id=closure.cell_id,
        evidence_input_refs=closure.evidence_input_refs,
    )


def _copy_governance(
    opts: ArtifactWriteOptions,
) -> ArtifactGovernanceInfo | None:
    governance = getattr(opts, "governance", None)
    if governance is None:
        return None
    return ArtifactGovernanceInfo.model_validate(governance)


def _copy_write_options(
    opts: ArtifactWriteOptions,
    *,
    kind: str,
    schema: SchemaInfo,
    inputs: list[InputRef],
    tenant_id: str,
    cell_id: str | None,
    same_input_closure: SameInputClosure,
    authority: ArtifactAuthorityInfo | None = None,
) -> ArtifactWriteOptions:
    return ArtifactWriteOptions(
        kind=kind,
        media_type="application/json",
        schema=schema,
        producer=_require_producer(opts),
        env=opts.env,
        inputs=inputs,
        canon=opts.canon,
        governance=_copy_governance(opts),
        tenant_context=_tenant_context(tenant_id, cell_id),
        same_input_closure=_same_input_closure_summary(same_input_closure),
        authority=authority,
    )


def _diagnostic_event_write_options(
    opts: ArtifactWriteOptions,
    *,
    inputs: list[InputRef],
    tenant_id: str,
    cell_id: str | None,
    same_input_closure: SameInputClosure,
) -> ArtifactWriteOptions:
    return _copy_write_options(
        opts,
        kind=DIAGNOSTIC_EVENT_ARTIFACT_KIND,
        schema=SchemaInfo(
            name=DIAGNOSTIC_EVENT_SCHEMA_NAME,
            version=DIAGNOSTIC_EVENT_SCHEMA_VERSION,
        ),
        inputs=inputs,
        tenant_id=tenant_id,
        cell_id=cell_id,
        same_input_closure=same_input_closure,
    )


def _authority_envelope_write_options(
    opts: ArtifactWriteOptions,
    *,
    inputs: list[InputRef],
    tenant_id: str,
    cell_id: str | None,
    same_input_closure: SameInputClosure,
) -> ArtifactWriteOptions:
    return _copy_write_options(
        opts,
        kind=AUTHORITY_ENVELOPE_ARTIFACT_KIND,
        schema=SchemaInfo(
            name=AUTHORITY_ENVELOPE_CONTRACT_NAME,
            version=AUTHORITY_ENVELOPE_CONTRACT_VERSION,
        ),
        inputs=inputs,
        tenant_id=tenant_id,
        cell_id=cell_id,
        same_input_closure=same_input_closure,
    )


def _authority_payload_write_options(
    opts: ArtifactWriteOptions,
    *,
    inputs: list[InputRef],
    tenant_id: str,
    cell_id: str | None,
    same_input_closure: SameInputClosure,
    authority_envelope_ref: ArtifactRef,
    diagnostic_event_ref: str,
    diagnostic_event_manifest_profile_sha256: str | None,
    manifest_ref: str,
    payload_sha256: str,
) -> ArtifactWriteOptions:
    return _copy_write_options(
        opts,
        kind=opts.kind,
        schema=_require_schema(opts),
        inputs=inputs,
        tenant_id=tenant_id,
        cell_id=cell_id,
        same_input_closure=same_input_closure,
        authority=ArtifactAuthorityInfo(
            authority_envelope_ref=str(authority_envelope_ref.artifact_id),
            authority_envelope_manifest_profile_sha256=(
                authority_envelope_ref.manifest_profile_sha256
            ),
            diagnostic_event_ref=diagnostic_event_ref,
            diagnostic_event_manifest_profile_sha256=(diagnostic_event_manifest_profile_sha256),
            manifest_ref=manifest_ref,
            payload_sha256=payload_sha256,
        ),
    )


def authority_artifact_cas_write_dedupe_key(*, job_id: str, phase: str, evidence_id: str) -> str:
    """Return the event key for the canonical authority artifact write."""
    return f"{job_id}:{phase}:{evidence_id}:cas_write"


def _build_diagnostic_event(
    *,
    event_id: str | None,
    evidence_id: str,
    cas_ref: str,
    event_source: str,
    event_type: str,
    event_subject: str | None,
    event_time: str,
    run_id: str,
    job_id: str,
    tenant_id: str,
    cell_id: str | None,
    trace_id: str,
    span_id: str,
    parent_span_id: str | None,
    producer: ProducerInfo,
    execution_profile: str,
    phase: str,
    state_before: str | None,
    state_after: str | None,
    input_refs: tuple[str, ...],
    blocking_status: str | None,
    redaction_policy_ref: str | None,
) -> DiagnosticEvent:
    normalized_event_id = event_id or _stable_event_id(
        evidence_id=evidence_id,
        cas_ref=cas_ref,
        trace_id=trace_id,
        span_id=span_id,
    )
    event = DiagnosticEvent.model_validate(
        {
            "event_id": normalized_event_id,
            "event_source": event_source,
            "event_type": event_type,
            "event_time": _event_time(event_time),
            "event_subject": event_subject
            or f"run/{run_id}/job/{job_id}/phase/{phase}/artifact/{cas_ref}",
            "schema_name": DIAGNOSTIC_EVENT_SCHEMA_NAME,
            "schema_version": DIAGNOSTIC_EVENT_SCHEMA_VERSION,
            "trace_id": trace_id,
            "span_id": span_id,
            "parent_span_id": parent_span_id,
            "run_id": run_id,
            "job_id": job_id,
            "tenant_id": tenant_id,
            "cell_id": cell_id or "",
            "producer_component": str(producer.component),
            "producer_version": producer.version,
            "execution_profile": execution_profile,
            "phase": phase,
            "state_before": state_before,
            "state_after": state_after,
            "payload_ref": cas_ref,
            "artifact_refs": (cas_ref,),
            "input_refs": input_refs,
            "blocking_status": blocking_status,
            "redaction_policy_ref": redaction_policy_ref,
            "duplicate_of": None,
            "dedupe_key": authority_artifact_cas_write_dedupe_key(
                job_id=job_id, phase=phase, evidence_id=evidence_id
            ),
            "sampling_decision": "always_record",
            "sampling_rate": None,
        }
    )
    return validate_diagnostic_event(event, expected_artifact_refs=(cas_ref,), now=None)


def _event_time(value: str) -> datetime:
    normalized = value.replace("Z", "+00:00")
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _stable_event_id(
    *,
    evidence_id: str,
    cas_ref: str,
    trace_id: str,
    span_id: str,
) -> str:
    seed = f"policyos:hds:cas-write:{evidence_id}:{cas_ref}:{trace_id}:{span_id}"
    return f"evt-{uuid5(NAMESPACE_URL, seed)}"


def _assert_authority_manifest_linkage(
    store: core_artifacts.ArtifactStore,
    *,
    cas_ref: ArtifactRef,
    authority_envelope_ref: ArtifactRef,
    diagnostic_event_ref: ArtifactRef,
    manifest_ref: str,
    payload_sha256: str,
) -> None:
    manifest = store.get_manifest(cas_ref)
    authority = manifest.authority
    if authority is None:
        raise ValueError(f"authority manifest linkage missing for {cas_ref.artifact_id}")
    expected = ArtifactAuthorityInfo(
        authority_envelope_ref=str(authority_envelope_ref.artifact_id),
        authority_envelope_manifest_profile_sha256=(authority_envelope_ref.manifest_profile_sha256),
        diagnostic_event_ref=str(diagnostic_event_ref.artifact_id),
        diagnostic_event_manifest_profile_sha256=(diagnostic_event_ref.manifest_profile_sha256),
        manifest_ref=manifest_ref,
        payload_sha256=payload_sha256,
    )
    if authority != expected:
        raise ValueError(
            "authority manifest linkage mismatch for "
            f"{cas_ref.artifact_id}: expected {expected}, got {authority}"
        )


def _nested_get(payload: object, key: str) -> object | None:
    if isinstance(payload, Mapping):
        if key in payload:
            matched_value: object = payload[key]
            return matched_value
        for value in payload.values():
            found = _nested_get(value, key)
            if found is not None:
                return found
    elif isinstance(payload, list):
        for value in payload:
            found = _nested_get(value, key)
            if found is not None:
                return found
    return None


def _runtime_quality_evidence_from_payloads(*payloads: object) -> dict[str, Any]:
    """Extract runtime-owned quality reports embedded in job/run/agent payloads."""
    evidence: dict[str, Any] = {}
    for payload in payloads:
        runtime_evidence = _nested_get(payload, "runtime_quality_evidence")
        if isinstance(runtime_evidence, Mapping):
            for key, value in runtime_evidence.items():
                if isinstance(key, str) and isinstance(value, Mapping) and key not in evidence:
                    evidence[key] = dict(value)
        normative_evidence = _nested_get(payload, "normative_evidence")
        if isinstance(normative_evidence, Mapping) and "normative_evidence" not in evidence:
            evidence["normative_evidence"] = dict(normative_evidence)
    return evidence


def _resolve_curated_dir() -> Path:
    configured = os.getenv("POLISYOS_CURATED_DIR") or os.getenv("POLISYOS_FABRIC_CURATED_DIR")
    if configured:
        return Path(configured).expanduser()

    configured_root = os.getenv(PRODUCTION_DATA_ROOT_ENV)
    if configured_root is not None:
        root = resolve_production_data_root(None, allow_default=False)
        curated = production_data_bundle_path("curated", allow_default=False)
        manifest = load_production_data_manifest(root) if root is not None else {}
        bundles = manifest.get("bundles")
        bundle = bundles.get("curated") if isinstance(bundles, Mapping) else None
        required_files = bundle.get("required_files") if isinstance(bundle, Mapping) else None
        if (
            root is None
            or curated is None
            or not isinstance(required_files, list)
            or not _has_curated_catalog(curated, root=root, required_files=required_files)
        ):
            from polisyos.runtime.quality.substrate_registry import SubstrateRegistryError

            raise SubstrateRegistryError(
                "production_data_bundle_missing",
                "curated bundle is missing or invalid under the selected production data root",
            )
        return curated

    root = resolve_production_data_root(None, allow_default=True)
    manifest_candidate = production_data_bundle_path("curated", allow_default=True)
    legacy_root = Path.cwd()
    legacy_candidates = (
        Path("data/curated"),
        Path("policy-engine/data/curated"),
        Path("production_data/canonical/local_data_20260501/policy_engine_data/curated"),
        Path(
            "policy-engine/production_data/canonical/local_data_20260501/policy_engine_data/curated"
        ),
    )
    candidates = ((manifest_candidate,) if manifest_candidate is not None else ()) + tuple(
        candidate for candidate in legacy_candidates if candidate != manifest_candidate
    )
    for candidate in candidates:
        candidate_root = (
            root if candidate == manifest_candidate and root is not None else legacy_root
        )
        if _has_curated_catalog(candidate, root=candidate_root):
            return candidate
    for candidate in candidates:
        if contained_path(legacy_root, candidate) is not None and candidate.exists():
            return candidate
    return candidates[0]


def _has_curated_catalog(
    candidate: Path,
    *,
    root: Path,
    required_files: list[object] | None = None,
) -> bool:
    if contained_path(root, candidate) is None or not candidate.is_dir():
        return False
    if required_files is not None:
        if not required_files:
            return False
        for raw_path in required_files:
            if not isinstance(raw_path, str) or not raw_path.strip():
                return False
            required_path = Path(raw_path)
            if required_path.is_absolute() or ".." in required_path.parts:
                return False
            file_path = candidate / required_path
            if contained_path(root, file_path) is None or not file_path.is_file():
                return False

    has_catalog = False
    for name in ("data_contracts.json", "source_bindings.json"):
        catalog_path = candidate / name
        if catalog_path.exists() or catalog_path.is_symlink():
            if contained_path(root, catalog_path) is None or not catalog_path.is_file():
                return False
            has_catalog = True
    return has_catalog


__all__ = [
    "AUTHORITY_ENVELOPE_ARTIFACT_KIND",
    "DIAGNOSTIC_EVENT_ARTIFACT_KIND",
    "NORMATIVE_APPLICABILITY_REPORT_KIND",
    "TRUST_BOUNDARY_ATTESTATION_ARTIFACT_KIND",
    "AuthorityArtifactIdentityContext",
    "AuthorityArtifactWriteResult",
    "_artifact_ref_from_summary_payload",
    "_make_artifact_ref",
    "_normative_applicability_report_write_options",
    "_resolve_curated_dir",
    "_runtime_quality_evidence_from_payloads",
    "_typed_artifact_ref",
    "verify_runtime_authority_artifact_identity",
    "write_authority_artifact",
    "write_runtime_authority_artifact",
]
