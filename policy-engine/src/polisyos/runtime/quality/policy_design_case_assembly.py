"""Rebuild the initial Policy Design Case from its exact selected assembly inputs."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from polisyos.core.artifacts import (
    ArtifactRef,
    ArtifactSameInputClosureInfo,
    ArtifactTenantContextInfo,
    load_core_json_artifact,
    read_core_manifest_profile,
    resolve_authority_envelope_ref,
)
from polisyos.core.canon import CanonSpec, to_canonical_bytes
from polisyos.core.security.tenant_context import (
    get_current_access_scope_or_none,
    get_current_cell_id,
    get_current_tenant_id_or_none,
)
from polisyos.runtime.quality.assurance_case import build_policy_design_case_profile
from polisyos.runtime.quality.authority import (
    AuthorityEnvelopeError,
    ClosureCasIdentity,
    ClosureMemberContract,
    ClosureOwnerValueIdentity,
    SameInputClosure,
    SameInputClosureContract,
    _same_input_closure_projection_sha256,
    deserialize_authority_envelope,
    verify_same_input_closure,
)
from polisyos.runtime.quality.authority_reconciliation import (
    resolve_authority_diagnostic_event_ref,
)
from polisyos.runtime.quality.diagnostic_events import DiagnosticEvent
from polisyos.runtime.quality.policy_design_case import (
    compile_policy_design_case_runtime_record_families,
)
from polisyos.runtime.quality.report_registry import (
    RUNTIME_QUALITY_OWNER_MARKER_SCHEMA,
    RUNTIME_QUALITY_OWNER_PRODUCER_VERSION,
)

if TYPE_CHECKING:
    from polisyos.core.artifacts import ArtifactManifest, ArtifactStore, InputRef
    from polisyos.runtime.quality.authority import (
        EvidenceAuthorityEnvelope,
        VerifiedSameInputClosure,
    )

POLICY_DESIGN_CASE_ASSEMBLY_PURPOSE = "policy_design_case_assembly_only"
POLICY_DESIGN_CASE_DOSSIER_PURPOSE = "policy_design_case_dossier_only"
POLICY_DESIGN_CASE_DOSSIER_KIND = "runtime.policy_design_case_dossier"
POLICY_DESIGN_CASE_DOSSIER_SCHEMA = "polisyos.runtime.PolicyDesignCaseDossier"
POLICY_DESIGN_CASE_DOSSIER_REF_KEY = "policy_design_case_dossier_ref"
FINAL_POLICY_CLAIMS_PRODUCER = "polisyos.scientist.final_policy_claims"
_OWNER = "polisyos.runtime.quality.policy_design_case"
_RULE = "policy-design-case-initial-assembly@1.0"
_DOSSIER_RULE = "policy-design-case-claim-dossier@1.0"
_DOSSIER = "policy_design_case_dossier"
_CLAIM_REGISTRY = "runtime_claim_registry"
_FINAL_CLAIMS = "final_policy_claims"
_DOSSIER_SOURCES = ("policy_design_case", _CLAIM_REGISTRY, _FINAL_CLAIMS)
_FINAL_CLAIMS_KIND = "scientist.final_policy_claims"
_FINAL_CLAIMS_SCHEMA = "polisyos.scientist.FinalPolicyClaims"
_FINAL_CLAIMS_PAYLOAD_SCHEMA = "policyos.scientist.final_policy_claims.v1"
_CLAIM_REGISTRY_PAYLOAD_SCHEMA = "policyos.runtime.claim_registry.v1"
_KINDS = {_CLAIM_REGISTRY: "runtime.claim_registry"}
_CASE = "policy_design_case"
_INTENT = "policy_intent_envelope"
_LEDGER = "policy_design_capability_ledger"
_CONCEPT = "policy_design_concept_spine"
_JURISDICTION = "policy_design_jurisdiction_spine"
_SOURCES = (_INTENT, _LEDGER, _CONCEPT, _JURISDICTION)
_SCHEMAS = {
    _CASE: "PolicyDesignCase",
    _DOSSIER: "PolicyDesignCaseDossier",
    _CLAIM_REGISTRY: "RuntimeClaimRegistry",
    _INTENT: "PolicyIntentEnvelope",
    _LEDGER: "PolicyDesignCapabilityLedger",
    _CONCEPT: "PolicyDesignConceptSpine",
    _JURISDICTION: "PolicyDesignJurisdictionSpine",
}
_PHASES = {_CASE: "policy_design_case_profile", _INTENT: "policy_intent"}
_REF_KEYS = {_CONCEPT: "concept_spine_ref", _JURISDICTION: "jurisdiction_spine_ref"}
_SOURCE_MEMBERS = tuple(
    ClosureMemberContract(
        name="policy_intent_ref" if role == _INTENT else role,
        role=role,
        identity_domain="cas",
    )
    for role in _SOURCES
)
_ATTEMPT_MEMBER = ClosureMemberContract(
    name="worker_attempt", role="control_job_scope", identity_domain="owner_value"
)
_CLOSURE = SameInputClosureContract(
    owner=_OWNER,
    purpose=POLICY_DESIGN_CASE_ASSEMBLY_PURPOSE,
    rule_version=_RULE,
    members=(*_SOURCE_MEMBERS, _ATTEMPT_MEMBER),
)
_DOSSIER_CONTRACT = SameInputClosureContract(
    owner=f"polisyos.runtime.quality.{_DOSSIER}",
    purpose=POLICY_DESIGN_CASE_DOSSIER_PURPOSE,
    rule_version=_DOSSIER_RULE,
    members=(
        *(
            ClosureMemberContract(name=role, role=role, identity_domain="cas")
            for role in _DOSSIER_SOURCES
        ),
        _ATTEMPT_MEMBER,
    ),
)


@dataclass(frozen=True, slots=True)
class PolicyDesignCaseAssemblyScope:
    """Owner job, run and effective profile at the initial PDC producer boundary."""

    run_id: str
    job_id: str
    tenant_id: str
    cell_id: str | None
    execution_profile: str
    attempt: int

    def __post_init__(self) -> None:
        if (
            any(
                type(value) is not str or not value or value.strip() != value
                for value in (self.run_id, self.job_id, self.tenant_id)
            )
            or (
                self.cell_id is not None
                and (
                    type(self.cell_id) is not str
                    or not self.cell_id
                    or self.cell_id.strip() != self.cell_id
                )
            )
            or self.execution_profile not in {"dev", "research", "governed", "production"}
            or type(self.attempt) is not int
            or self.attempt < 1
        ):
            raise AuthorityEnvelopeError("policy_design_case_assembly_scope_invalid")


@dataclass(frozen=True, slots=True)
class _SelectedReport:
    manifest: ArtifactManifest
    ref: ArtifactRef
    payload: dict[str, Any]
    envelope: EvidenceAuthorityEnvelope


def _require_access_scope(scope: PolicyDesignCaseAssemblyScope) -> None:
    access = get_current_access_scope_or_none()
    if (
        type(scope) is not PolicyDesignCaseAssemblyScope
        or get_current_tenant_id_or_none() != scope.tenant_id
        or get_current_cell_id() != scope.cell_id
        or (
            access is not None
            and (access.tenant_id, access.cell_id) != (scope.tenant_id, scope.cell_id)
        )
    ):
        raise AuthorityEnvelopeError("policy_design_case_assembly_access_scope_mismatch")


def _read_report(
    store: ArtifactStore,
    *,
    row: str,
    ref: ArtifactRef,
    scope: PolicyDesignCaseAssemblyScope,
) -> _SelectedReport:
    kind = _KINDS.get(row, f"runtime.{row}")
    component = f"polisyos.runtime.quality.{row}"
    schema_name = f"polisyos.runtime.{_SCHEMAS[row]}"
    if (
        type(ref) is not ArtifactRef
        or ref.kind != kind
        or ref.media_type != "application/json"
        or ref.manifest_profile_sha256 is None
    ):
        raise AuthorityEnvelopeError("policy_design_case_assembly_profile_required", row)

    manifest, _ = read_core_manifest_profile(
        store, ref, manifest_profile_sha256=ref.manifest_profile_sha256
    )
    schema, producer, link = manifest.artifact_schema, manifest.producer, manifest.authority
    if (
        schema is None
        or (schema.name, schema.version) != (schema_name, "1.0")
        or producer is None
        or (str(producer.component), producer.version)
        != (component, RUNTIME_QUALITY_OWNER_PRODUCER_VERSION)
        or manifest.tenant_context
        != ArtifactTenantContextInfo(tenant_id=scope.tenant_id, cell_id=scope.cell_id)
        or link is None
        or link.authority_envelope_manifest_profile_sha256 is None
        or link.diagnostic_event_manifest_profile_sha256 is None
    ):
        raise AuthorityEnvelopeError("policy_design_case_assembly_manifest_mismatch", row)

    payload = load_core_json_artifact(store, ref)
    if not isinstance(payload, dict):
        raise AuthorityEnvelopeError("policy_design_case_assembly_payload_invalid", row)
    envelope_ref = resolve_authority_envelope_ref(store, link)
    envelope_manifest, _ = read_core_manifest_profile(
        store, envelope_ref, manifest_profile_sha256=envelope_ref.manifest_profile_sha256
    )
    envelope = deserialize_authority_envelope(load_core_json_artifact(store, envelope_ref))
    artifact_id = str(ref.artifact_id)
    if (
        envelope_manifest.tenant_context != manifest.tenant_context
        or envelope_manifest.inputs != manifest.inputs
        or envelope_manifest.producer != producer
        or envelope_manifest.same_input_closure != manifest.same_input_closure
        or envelope.evidence_id != f"runtime_quality_ref#{_REF_KEYS.get(row, row + '_ref')}"
        or envelope.reader_contract != f"runtime_quality.{row}.v1"
        or envelope.reader_contract_version != "1.0"
        or envelope.owner != "team-runtime"
        or envelope.output_refs != (artifact_id,)
        or (envelope.artifact_ref, envelope.cas_ref, envelope.payload_sha256)
        != (artifact_id, artifact_id, ref.artifact_id.hex)
        or envelope.artifact_kind != kind
        or (envelope.schema_name, envelope.schema_version) != (schema_name, "1.0")
        or (envelope.producer_component, envelope.producer_version) != (component, producer.version)
        or envelope.phase != _PHASES.get(row, row)
        or envelope.effective_execution_profile != scope.execution_profile
        or (envelope.run_id, envelope.job_id, envelope.tenant_id, envelope.cell_id)
        != (scope.run_id, scope.job_id, scope.tenant_id, scope.cell_id)
        or envelope.input_refs != tuple(str(edge.artifact_id) for edge in manifest.inputs)
        or envelope.runtime_event_ref != link.diagnostic_event_ref
        or envelope.runtime_event_manifest_profile_sha256
        != link.diagnostic_event_manifest_profile_sha256
        or link.payload_sha256 != ref.artifact_id.hex
        or link.manifest_ref != f"cas-manifest://{artifact_id}"
        or manifest.same_input_closure
        != ArtifactSameInputClosureInfo(
            closure_id=envelope.same_input_closure.closure_id,
            status=envelope.same_input_closure.status,
            closure_sha256=envelope.same_input_closure.closure_sha256,
            run_id=scope.run_id,
            job_id=scope.job_id,
            tenant_id=scope.tenant_id,
            cell_id=scope.cell_id,
            evidence_input_refs=envelope.same_input_closure.evidence_input_refs,
        )
    ):
        raise AuthorityEnvelopeError("policy_design_case_assembly_envelope_mismatch", row)
    event_ref = resolve_authority_diagnostic_event_ref(store, link)
    event_manifest, _ = read_core_manifest_profile(
        store, event_ref, manifest_profile_sha256=event_ref.manifest_profile_sha256
    )
    event = DiagnosticEvent.model_validate(load_core_json_artifact(store, event_ref))
    if (
        event_manifest.inputs != manifest.inputs
        or event_manifest.producer != producer
        or event_manifest.tenant_context != manifest.tenant_context
        or event_manifest.same_input_closure != manifest.same_input_closure
        or event.event_type != "polisyos.runtime.diagnostic.cas_write.v1"
        or event.event_source != "polisyos.runtime.cas"
        or event.event_time != datetime.fromisoformat(envelope.generated_at)
        or event.payload_ref != artifact_id
        or event.artifact_refs != envelope.output_refs
        or event.input_refs != envelope.input_refs
        or event.phase != envelope.phase
        or event.trace_id != envelope.trace_id
        or event.span_id != envelope.span_id
        or event.blocking_status != envelope.blocking_status
        or (event.producer_component, event.producer_version) != (component, producer.version)
        or event.execution_profile != scope.execution_profile
        or (event.run_id, event.job_id, event.tenant_id, event.cell_id)
        != (scope.run_id, scope.job_id, scope.tenant_id, scope.cell_id or "")
    ):
        raise AuthorityEnvelopeError("policy_design_case_assembly_event_mismatch", row)
    return _SelectedReport(manifest, ref, payload, envelope)


def _source_payload(row: str, report: _SelectedReport) -> dict[str, Any]:
    marker = report.payload.get("runtime_authority_payload")
    if marker != {
        "schema_version": RUNTIME_QUALITY_OWNER_MARKER_SCHEMA,
        "report_key": row,
        "ref_key": _REF_KEYS.get(row, row + "_ref"),
        "projection": False,
    }:
        raise AuthorityEnvelopeError("policy_design_case_assembly_source_marker_mismatch", row)
    return {
        key: value for key, value in report.payload.items() if key != "runtime_authority_payload"
    }


def _spine_view(row: str, report: _SelectedReport) -> dict[str, Any]:
    """Reconstruct the production spine view from its linked Core records."""
    link = report.manifest.authority
    if link is None:
        raise AuthorityEnvelopeError("policy_design_case_assembly_manifest_mismatch", row)
    key = _REF_KEYS[row]
    return {
        **_source_payload(row, report),
        key: str(report.ref.artifact_id),
        "runtime_quality_artifact_refs": {key: report.ref.model_dump(mode="json")},
        "runtime_event_ref": link.diagnostic_event_ref,
        "runtime_event_manifest_profile_sha256": link.diagnostic_event_manifest_profile_sha256,
        "authority_envelope_ref": link.authority_envelope_ref,
        "authority_envelope": report.envelope.model_dump(mode="json"),
        "manifest_ref": link.manifest_ref,
        "payload_sha256": link.payload_sha256,
    }


def prepare_policy_design_case_assembly(
    store: ArtifactStore,
    *,
    inputs: Sequence[InputRef],
    scope: PolicyDesignCaseAssemblyScope,
) -> tuple[dict[str, Any], SameInputClosure]:
    """Resolve the four exact source profiles and rebuild the initial case and closure."""

    _require_access_scope(scope)
    if tuple(edge.role for edge in inputs) != _SOURCES:
        raise AuthorityEnvelopeError("policy_design_case_assembly_input_roles_mismatch")

    selected = {
        row: _read_report(
            store,
            row=row,
            ref=ArtifactRef(
                artifact_id=edge.artifact_id,
                kind=f"runtime.{row}",
                media_type="application/json",
                manifest_profile_sha256=edge.manifest_profile_sha256,
            ),
            scope=scope,
        )
        for row, edge in zip(_SOURCES, inputs, strict=True)
    }
    if selected[_INTENT].manifest.inputs or any(
        selected[row].manifest.inputs != [inputs[0]] for row in _SOURCES[1:]
    ):
        raise AuthorityEnvelopeError("policy_design_case_assembly_source_lineage_mismatch")
    intent = _source_payload(_INTENT, selected[_INTENT])
    ledger = _source_payload(_LEDGER, selected[_LEDGER])
    concept = _spine_view(_CONCEPT, selected[_CONCEPT])
    jurisdiction = _spine_view(_JURISDICTION, selected[_JURISDICTION])
    intent_id = str(selected[_INTENT].ref.artifact_id)
    if (
        any(
            (source.get("run_id"), source.get("job_id"), source.get("tenant_id"))
            != (scope.run_id, scope.job_id, scope.tenant_id)
            for source in (intent, concept, jurisdiction)
        )
        or any(source.get("policy_intent_ref") != intent_id for source in (concept, jurisdiction))
        or ledger.get("ledger_ref") != f"policy-design-capability-ledger:{scope.run_id}"
        or not isinstance(ledger.get("duties"), list)
        or any(
            not isinstance(duty, Mapping) or duty.get("evidence_ref") != intent_id
            for duty in ledger["duties"]
        )
    ):
        raise AuthorityEnvelopeError("policy_design_case_assembly_source_scope_mismatch")

    timestamps = [
        datetime.fromisoformat(report.envelope.generated_at) for report in selected.values()
    ]
    if any(value.utcoffset() is None for value in timestamps):
        raise AuthorityEnvelopeError("policy_design_case_assembly_source_time_invalid")
    profile = "research" if scope.execution_profile == "dev" else scope.execution_profile
    ledger_envelope = selected[_LEDGER].envelope
    # The ledger records producer duties. It conveys none of their outcome permissions.
    runtime_authority = {
        "authority_role": "runtime_blocker",
        "provenance_kind": "runtime_blocker",
        "cas_ref": str(selected[_LEDGER].ref.artifact_id),
        "runtime_event_ref": ledger_envelope.runtime_event_ref,
        "effective_mode_ref": ledger_envelope.effective_mode_ref,
    }
    case = compile_policy_design_case_runtime_record_families(
        build_policy_design_case_profile(
            case_id=f"pdc-{scope.run_id}",
            run_id=scope.run_id,
            job_id=scope.job_id,
            tenant_id=scope.tenant_id,
            effective_execution_profile=profile,
            runtime_authority=runtime_authority,
            capability_ledger=ledger,
            intent_envelope=intent,
            jurisdiction_spine=jurisdiction,
            nodes=[concept],
            generated_at=max(timestamps),
        ),
        observed_at=max(timestamps),
    )
    source_members = tuple(
        _cas_member(spec, selected[spec.role].ref, selected[spec.role].manifest)
        for spec in _SOURCE_MEMBERS
    )
    return case, _seal_case_inputs(
        scope=scope,
        inputs=inputs,
        source_members=source_members,
        contract=_CLOSURE,
        purpose_key="policy_design_case_assembly",
        intent_id=intent_id,
    )


def _cas_member(
    spec: ClosureMemberContract, ref: ArtifactRef, manifest: ArtifactManifest
) -> ClosureCasIdentity:
    schema, producer = manifest.artifact_schema, manifest.producer
    if schema is None or producer is None:
        raise AuthorityEnvelopeError("policy_design_case_source_owner_missing", spec.role)
    return ClosureCasIdentity(
        name=spec.name,
        role=spec.role,
        artifact_ref=ref,
        schema_name=schema.name,
        schema_version=schema.version,
        producer_component=str(producer.component),
        producer_version=producer.version,
    )


def _seal_case_inputs(
    *,
    scope: PolicyDesignCaseAssemblyScope,
    inputs: Sequence[InputRef],
    source_members: tuple[ClosureCasIdentity, ...],
    contract: SameInputClosureContract,
    purpose_key: str,
    intent_id: str | None = None,
) -> SameInputClosure:
    members = (
        *source_members,
        ClosureOwnerValueIdentity(
            name=_ATTEMPT_MEMBER.name,
            role=_ATTEMPT_MEMBER.role,
            owner="polisyos.runtime.http.control_job",
            rule_version=contract.rule_version,
            value={"attempt": scope.attempt},
        ),
    )
    edges = tuple(
        json.dumps(edge.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        for edge in inputs
    )
    closure = SameInputClosure(
        schema_version="2.0",
        closure_id=f"{scope.run_id}:attempt:{scope.attempt}:{purpose_key}",
        status="closed",
        policy_intent_ref=intent_id,
        run_id=scope.run_id,
        job_id=scope.job_id,
        tenant_id=scope.tenant_id,
        cell_id=scope.cell_id,
        evidence_input_refs=edges,
        members=members,
    )
    digest = _same_input_closure_projection_sha256(
        closure=closure, contract=contract, resolved_members=members, observed_refs=edges
    )
    return closure.model_copy(update={"closure_sha256": digest})


def _claim_rows_by_id(payload: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    rows = payload.get("claims")
    if not isinstance(rows, list):
        raise AuthorityEnvelopeError("policy_design_case_dossier_claim_rows_invalid")
    by_id: dict[str, Mapping[str, Any]] = {}
    for row in rows:
        claim_id = row.get("claim_id") if isinstance(row, Mapping) else None
        if (
            not isinstance(claim_id, str)
            or not claim_id
            or claim_id.strip() != claim_id
            or claim_id in by_id
        ):
            raise AuthorityEnvelopeError("policy_design_case_dossier_claim_id_invalid")
        by_id[claim_id] = row
    return by_id


def _claim_evidence_graph(
    *,
    claims: Mapping[str, Mapping[str, Any]],
    registry: Mapping[str, Mapping[str, Any]],
    source_status: str,
) -> dict[str, Any]:
    """Expose the recorded claim edges with their unresolved evidentiary standing."""
    nodes = [
        {
            "claim_id": claim_id,
            "major": claim.get("major") is True,
            "status": "candidate",
        }
        for claim_id, claim in claims.items()
    ]
    roles = (
        "data_refs",
        "candidate_norm_refs",
        "method_output_refs",
        "counter_evidence_refs",
        "limitation_refs",
    )
    edges = [
        {
            "claim_id": claim_id,
            "role": role,
            "reference": ref,
            "verification_status": "not_established",
        }
        for claim_id, row in registry.items()
        for role in roles
        for refs in (row.get(role),)
        if isinstance(refs, list)
        for ref in refs
        if isinstance(ref, str) and ref.strip()
    ]
    return {
        "schema_version": "policyos.runtime.policy_design_case.claim_evidence_graph.v1",
        "status": "incomplete",
        "source_case_status": source_status,
        "nodes": nodes,
        "edges": edges,
        "issues": [
            "policy_design_case_evidence_relations_not_established",
            "policy_design_case_portfolio_source_not_established",
            "policy_design_case_lifecycle_source_not_established",
            "policy_design_case_publication_source_not_established",
        ],
    }


def prepare_policy_design_case_dossier(
    store: ArtifactStore,
    *,
    inputs: Sequence[InputRef],
    scope: PolicyDesignCaseAssemblyScope,
) -> tuple[dict[str, Any], SameInputClosure]:
    """Reconcile the selected initial case, claim rows and registry under one attempt."""
    _require_access_scope(scope)
    if tuple(edge.role for edge in inputs) != _DOSSIER_SOURCES:
        raise AuthorityEnvelopeError("policy_design_case_dossier_input_roles_mismatch")
    initial_edge, _, final_edge = inputs
    initial_ref, registry_ref, final_ref = (
        ArtifactRef(
            artifact_id=edge.artifact_id,
            kind=kind,
            media_type="application/json",
            manifest_profile_sha256=edge.manifest_profile_sha256,
        )
        for edge, kind in zip(
            inputs,
            ("runtime.policy_design_case", "runtime.claim_registry", _FINAL_CLAIMS_KIND),
            strict=True,
        )
    )
    verify_policy_design_case_assembly(store, initial_ref, scope=scope)
    initial = _read_report(store, row=_CASE, ref=initial_ref, scope=scope)
    registry = _read_report(store, row=_CLAIM_REGISTRY, ref=registry_ref, scope=scope)
    if [edge for edge in registry.manifest.inputs if edge.role == _CASE] != [initial_edge] or [
        edge for edge in registry.manifest.inputs if edge.role == _FINAL_CLAIMS
    ] != [final_edge]:
        raise AuthorityEnvelopeError("policy_design_case_dossier_registry_lineage_mismatch")
    if final_edge.manifest_profile_sha256 is None:
        raise AuthorityEnvelopeError("policy_design_case_dossier_claim_profile_required")
    final_manifest, _ = read_core_manifest_profile(
        store, final_ref, manifest_profile_sha256=final_edge.manifest_profile_sha256
    )
    final_schema, final_producer = final_manifest.artifact_schema, final_manifest.producer
    if (
        final_schema is None
        or (final_schema.name, final_schema.version) != (_FINAL_CLAIMS_SCHEMA, "1.0")
        or final_producer is None
        or (str(final_producer.component), final_producer.version)
        != (FINAL_POLICY_CLAIMS_PRODUCER, RUNTIME_QUALITY_OWNER_PRODUCER_VERSION)
        or final_manifest.tenant_context != initial.manifest.tenant_context
    ):
        raise AuthorityEnvelopeError("policy_design_case_dossier_claim_manifest_mismatch")

    final_claims = load_core_json_artifact(store, final_ref)
    registry_payload = _source_payload(_CLAIM_REGISTRY, registry)
    if (
        not isinstance(final_claims, Mapping)
        or final_claims.get("schema_version") != _FINAL_CLAIMS_PAYLOAD_SCHEMA
        or final_claims.get("extraction_status") not in {"pass", "review_required", "fail"}
        or registry_payload.get("schema_version") != _CLAIM_REGISTRY_PAYLOAD_SCHEMA
        or registry_payload.get("status") not in {"pass", "warn", "fail"}
    ):
        raise AuthorityEnvelopeError("policy_design_case_dossier_claim_payload_invalid")
    claims = _claim_rows_by_id(final_claims)
    registry_rows = _claim_rows_by_id(registry_payload)
    if claims.keys() != registry_rows.keys():
        raise AuthorityEnvelopeError("policy_design_case_dossier_claim_membership_mismatch")
    status = (
        "blocked"
        if final_claims["extraction_status"] == "fail" or registry_payload["status"] == "fail"
        else "limited"
    )
    dossier = {
        **_source_payload(_CASE, initial),
        "status": status,
        "initial_policy_design_case_selected_ref": initial_ref.model_dump(mode="json"),
        "claim_registry": registry_payload,
        "claim_evidence_graph": _claim_evidence_graph(
            claims=claims, registry=registry_rows, source_status=status
        ),
    }
    source_members = tuple(
        _cas_member(spec, ref, manifest)
        for spec, (ref, manifest) in zip(
            _DOSSIER_CONTRACT.members[:-1],
            (
                (initial_ref, initial.manifest),
                (registry_ref, registry.manifest),
                (final_ref, final_manifest),
            ),
            strict=True,
        )
    )
    return dossier, _seal_case_inputs(
        scope=scope,
        inputs=inputs,
        source_members=source_members,
        contract=_DOSSIER_CONTRACT,
        purpose_key=_DOSSIER,
    )


@dataclass(frozen=True, slots=True)
class _PolicyDesignCaseAssemblyOwner:
    """Replay from the selected case and its direct profiled manifest lineage."""

    store: ArtifactStore
    reference_json: str
    scope: PolicyDesignCaseAssemblyScope
    dossier: bool = False

    @property
    def row(self) -> str:
        return _DOSSIER if self.dossier else _CASE

    def selected_report(self) -> _SelectedReport:
        _require_access_scope(self.scope)
        return _read_report(
            self.store,
            row=self.row,
            ref=ArtifactRef.model_validate_json(self.reference_json),
            scope=self.scope,
        )

    def replay(self) -> tuple[SameInputClosureContract, SameInputClosure]:
        report = self.selected_report()
        envelope = report.envelope
        if envelope.same_input_closure.schema_version != "2.0":
            raise AuthorityEnvelopeError("same_input_closure_legacy_not_authoritative")
        if (
            envelope.authority_role != "runtime_blocker"
            or envelope.provenance_kind != "runtime_blocker"
            or envelope.blocking_status != "blocking"
        ):
            raise AuthorityEnvelopeError("policy_design_case_assembly_authority_outside_purpose")
        prepare = (
            prepare_policy_design_case_dossier
            if self.dossier
            else prepare_policy_design_case_assembly
        )
        case, closure = prepare(self.store, inputs=report.manifest.inputs, scope=self.scope)
        spec = CanonSpec(forbid_floats=False)
        if to_canonical_bytes(_source_payload(self.row, report), spec) != to_canonical_bytes(
            case, spec
        ):
            raise AuthorityEnvelopeError("policy_design_case_assembly_output_mismatch")
        return (_DOSSIER_CONTRACT if self.dossier else _CLOSURE), closure


def verify_policy_design_case_assembly(
    store: ArtifactStore,
    selected_ref: ArtifactRef,
    *,
    scope: PolicyDesignCaseAssemblyScope,
) -> VerifiedSameInputClosure:
    """Reopen the selected case and verify its assembly-only consumed input identity."""

    return _verify_selected_case(store, selected_ref, scope=scope, dossier=False)


def verify_policy_design_case_dossier(
    store: ArtifactStore,
    selected_ref: ArtifactRef,
    *,
    scope: PolicyDesignCaseAssemblyScope,
) -> VerifiedSameInputClosure:
    """Reopen a diagnostic dossier and independently replay its selected claim graph."""
    return _verify_selected_case(store, selected_ref, scope=scope, dossier=True)


def _verify_selected_case(
    store: ArtifactStore,
    selected_ref: ArtifactRef,
    *,
    scope: PolicyDesignCaseAssemblyScope,
    dossier: bool,
) -> VerifiedSameInputClosure:
    if type(selected_ref) is not ArtifactRef:
        raise AuthorityEnvelopeError("policy_design_case_assembly_profile_required")
    owner = _PolicyDesignCaseAssemblyOwner(store, selected_ref.model_dump_json(), scope, dossier)
    closure = owner.selected_report().envelope.same_input_closure
    return verify_same_input_closure(
        closure,
        contract=_DOSSIER_CONTRACT if dossier else _CLOSURE,
        resolver=owner,
        expected_run_id=scope.run_id,
        expected_job_id=scope.job_id,
        expected_tenant_id=scope.tenant_id,
        expected_cell_id=scope.cell_id,
    )
