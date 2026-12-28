from __future__ import annotations

import json
import os
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from _helpers.runtime_http import iter_framework_routes
from polisyos_tests_runtime_http_conftest import (
    build_runtime_api_env,
    close_runtime_api_env,
)
from pydantic import TypeAdapter, ValidationError

from polisyos.common.canonical_profile import CanonicalProfileRefusalError
from polisyos.core.artifacts import ArtifactRef as CoreArtifactRef
from polisyos.core.artifacts import artifact_ref_for_manifest
from polisyos.core.artifacts.manifest import (
    ProducerInfo,
    SchemaInfo,
    artifact_ref_identity_key,
)
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.canon import CanonSpec, from_canonical_bytes, to_canonical_bytes
from polisyos.core.contracts import (
    DecisionValidityEnvelope,
    DecisionValidityEvaluation,
    DecisionValidityStatus,
)
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.run.context import RunContext
from polisyos.core.security import AccessScope, CellSpec, PIIAccessLevel, tenant_scope
from polisyos.core.security.identity import PolicyOSRole
from polisyos.fabric.ingestion.source_rights import (
    SignedSourceUseGrant,
    SignedSourceUseRevocation,
    SourceDateWindow,
    SourceHolder,
    SourceRecipient,
    SourceRightsJournal,
    SourceUseGrant,
    SourceUseRevocation,
)
from polisyos.pdc import (
    Layer2S2DesignSearchInput,
    persist_s2_design_search_run,
    run_s2_shadow_design_loop,
)
from polisyos.runtime.http.authorization import (
    ResourceBindingSource,
    get_route_action_permission_dependency,
)
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.services.adapters.core_run import derive_core_run_dir
from polisyos.runtime.http.services.case_inspection_contracts import CaseInspectionResponse
from polisyos.runtime.http.services.control.evaluation_safety import (
    EvaluationSafetyPersistenceContext,
    EvaluationSafetyPersistenceService,
)
from polisyos.runtime.http.services.control_plane_store import ControlPlaneStore
from polisyos.runtime.http.services.export_replay import (
    build_export_replay_address,
    hash_export_projection,
)
from polisyos.runtime.http.services.organization_authority import OrganizationAuthorityLedger
from polisyos.runtime.http.services.run_paper_case_record import (
    RunBoundDesignRecordResolver,
)
from polisyos.runtime.http.services.run_paper_contracts import (
    AuthorityAbstainingRunPaperCase,
    RunPaperArtifactLink,
    RunPaperBasisBinding,
    RunPaperBlocker,
    RunPaperCaseRecord,
    RunPaperPacket,
    RunPaperRun,
    RunPaperSourceBinding,
    RunPaperSourceError,
    RunPaperStageTrace,
    UnavailableRunPaperCase,
    build_run_paper_semantic_projection,
)
from polisyos.runtime.http.services.run_paper_projection import RunPaperProjectionService
from polisyos.runtime.http.services.source_retirement import (
    SourceDeliveryMarker,
    SourceDeliveryRefusedError,
    SourceRetirementService,
)
from polisyos.runtime.quality.authority import GovernanceMetadata, SameInputClosure
from polisyos.runtime.quality.capacity_candidate_handoff import CAPACITY_CANDIDATE_HANDOFF_KIND
from polisyos.runtime.quality.evaluation_safety import (
    evaluation_safety_metrics_projection_identity,
)
from polisyos.runtime.quality.event_log import RuntimeDiagnosticEventLog
from polisyos.runtime.quality.workspace.s2_design_search_operation import (
    S2_DESIGN_SEARCH_OPERATION_ID,
    execute_s2_design_search_operation,
)
from polisyos.scientist import DecisionValidityService, build_default_claim_ledger_owner
from tests._helpers.candidate_cycle_source_profile import build_isolated_candidate_catalog
from tests.unit.runtime.http.test_runtime_api_authz import (
    _AllowOPA,
    _build_secure_client,
    _claims,
    _fixture_bearer,
)


def _run_paper_secure_client(
    runtime_api_env,
    *,
    role: PolicyOSRole,
    suffix: str,
    cell_spec: CellSpec | None = None,
    organization_authority: OrganizationAuthorityLedger | None = None,
):
    bearer = _fixture_bearer(suffix)
    client, cell, provider = _build_secure_client(
        runtime_api_env,
        opa_client=_AllowOPA(),
        claims_by_token={},
        raise_server_exceptions=True,
        cell_spec=cell_spec,
        organization_authority=organization_authority,
    )
    provider.put_claim(
        bearer,
        _claims(
            tenant_id=runtime_api_env["tenant_a"],
            cell_id=cell.cell_id,
            jti=f"jwt-{suffix}",
            roles=frozenset({role}),
        ),
    )
    return (
        client,
        {
            "Authorization": f"Bearer {bearer}",
            "X-Tenant-ID": runtime_api_env["tenant_a"],
        },
        cell,
    )


def _install_http_bound_case_run(
    runtime_api_env,
    *,
    suffix: str,
    cell_id: str | None = None,
) -> str:
    context = runtime_api_env["client"].app.state.runtime_container.runtime_api_context
    run_id = f"R_bound_{suffix}"
    selected_cell_id = cell_id if cell_id is not None else runtime_api_env["cell_a"]
    with tenant_scope(
        None,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=selected_cell_id,
    ):
        execute_s2_design_search_operation(
            operation_id=S2_DESIGN_SEARCH_OPERATION_ID,
            search_input=_s2_run_input(),
            store=context.store,
            core_runs_root=context.core_runs_root,
            run_id=run_id,
        )
    context.run_index.refresh(force=True)
    return run_id


def _available_case_payload(packet: dict[str, object]) -> dict[str, object]:
    run = packet["run"]
    assert isinstance(run, dict)
    abstaining_case = packet["case_record"]
    assert isinstance(abstaining_case, dict)
    binding = deepcopy(abstaining_case["design_record_binding"])
    assert isinstance(binding, dict)
    design_record = deepcopy(abstaining_case["design_record"])
    assert isinstance(design_record, dict)
    design_record["projection_status"] = "governed"
    case_id = str(binding["case_id"])
    record_id = str(binding["design_record_record_id"])
    producer = {"component": "polisyos.fixture.run-paper", "version": "1.0.0"}

    def source_binding(
        role: str,
        digest_character: str,
        validator_id: str,
    ) -> dict[str, object]:
        source_digest = "sha256:" + digest_character * 64
        return {
            "authority_purpose": role,
            "source_ref": {
                "artifact_id": source_digest,
                "kind": f"runtime.case_{role}",
                "media_type": "application/json",
            },
            "source_digest": source_digest,
            "source_schema_name": f"polisyos.runtime.case_{role}",
            "source_schema_version": "1.0.0",
            "producer": producer,
            "verification": {
                "status": "passed",
                "validator_id": validator_id,
                "validator_version": "1.0.0",
                "bound_artifact_content_hash": source_digest,
                "bound_case_id": case_id,
                "bound_run_id": run["run_id"],
                "bound_tenant_id": run["tenant_id"],
                "bound_cell_id": run["cell_id"],
                "bound_design_record_record_id": record_id,
            },
            "as_of": None,
        }

    def issue(kind: str, digest_character: str) -> dict[str, object]:
        return {
            "issue_id": f"{kind}.fixture",
            "code": f"fixture.{kind}",
            "kind": kind,
            "status_vocabulary_ref": "polisyos.pdc.ObligationRecord.status",
            "status": "accepted_as_limit" if kind == "limitation" else "open",
            "statement": f"{kind} fixture statement",
            "owner_route": f"team-{kind}",
            "source_bindings": [source_binding(kind, digest_character, f"fixture.{kind}")],
        }

    return {
        "availability": "available",
        "case_id": case_id,
        "design_record_binding": binding,
        "design_record": design_record,
        "grounding_state": {
            "source_binding": source_binding("grounding_state", "b", "fixture.grounding"),
            "state": "current_valid",
        },
        "admission_state": {
            "source_binding": source_binding("admission_state", "d", "fixture.admission"),
            "state": "admitted_to_claim",
        },
        "promotion_state": {
            "source_binding": source_binding("promotion_state", "e", "fixture.promotion"),
            "state": "governed_promoted",
        },
        "blockers": [issue("blocker", "f")],
        "limitations": [issue("limitation", "0")],
        "objections": [issue("objection", "1")],
        "abstentions": [issue("abstention", "2")],
    }


def _packet_with_recomputed_case(
    packet: dict[str, object],
    case_record: dict[str, object],
) -> dict[str, object]:
    rebound = deepcopy(packet)
    rebound["case_record"] = case_record
    run = RunPaperRun.model_validate(rebound["run"])
    typed_case = TypeAdapter(RunPaperCaseRecord).validate_python(case_record)
    stage_trace = TypeAdapter(RunPaperStageTrace).validate_python(rebound["stage_trace"])
    artifact_links = tuple(
        TypeAdapter(RunPaperPacket.model_fields["artifact_links"].annotation).validate_python(
            rebound["artifact_links"]
        )
    )
    source = RunPaperSourceBinding.model_validate(rebound["source"])
    basis_binding = (
        RunPaperBasisBinding.model_validate(rebound["basis_binding"])
        if rebound.get("basis_binding") is not None
        else None
    )
    projection_hash = hash_export_projection(
        build_run_paper_semantic_projection(
            run=run,
            case_record=typed_case,
            stage_trace=stage_trace,
            artifact_links=artifact_links,
            source=source,
            basis_binding=basis_binding,
        )
    )
    pins = dict(rebound["replay_pins"])
    pins["paper_projection_hash"] = projection_hash
    rebound["replay_pins"] = pins
    rebound["projection_hash"] = projection_hash
    stable_address = str(rebound["stable_address"])
    rebound["replay_address"] = build_export_replay_address(stable_address, pins)
    rebound["report_href"] = (
        build_export_replay_address(f"/runs/{run.run_id}/report", pins) + "#stage-trace"
    )
    return rebound


def _s2_run_input() -> Layer2S2DesignSearchInput:
    repository_root = Path(__file__).resolve().parents[4]
    proving_case = json.loads(
        (
            repository_root / "architecture/policy_design_case/layer2_first_proving_case.json"
        ).read_text(encoding="utf-8")
    )
    manifest = json.loads(
        (
            repository_root
            / "architecture/policy_design_case/layer2_s2_design_search_manifest.json"
        ).read_text(encoding="utf-8")
    )
    candidate_space = manifest["candidate_space"]
    return Layer2S2DesignSearchInput(
        case_id=str(proving_case["case_id"]),
        intent_ref="repo://architecture/policy_design_case/layer2_first_proving_case.json",
        grammar_ref="repo://src/polisyos/policy_grammar",
        instrument_families=tuple(candidate_space["instrument_families"]),
        parameter_space={
            str(dimension): tuple(values)
            for dimension, values in candidate_space["parameter_space"].items()
        },
        actor_ref="actor://ua/ministry-of-economy",
        domain="ukrainian_msme_credit",
        objective_refs=tuple(f"objective://{item}" for item in proving_case["constructs"]),
        construct_refs=tuple(f"construct://{item}" for item in proving_case["constructs"]),
        authority_profile_ref="authority_profile.shadow",
        requested_posture="shadow",
        generated_at=datetime(2026, 5, 30, tzinfo=UTC),
    )


def _build_bound_case_run(
    tmp_path: Path,
    *,
    run_id: str = "R_bound-case",
    tenant_id: str = "tenant-bound",
    cell_id: str | None = "cell-bound",
    include_binding_output: bool = True,
    store: FileSystemCAS | None = None,
    additional_outputs: tuple[CoreArtifactRef, ...] = (),
    core_runs_root: Path | None = None,
):
    store = store or FileSystemCAS(tmp_path / "cas")
    search_run = run_s2_shadow_design_loop(_s2_run_input())
    persisted = persist_s2_design_search_run(
        search_run,
        store=store,
        run_id=run_id,
        tenant_id=tenant_id,
        cell_id=cell_id,
    )
    registry_bundle = build_default_registry_bundle(store).bundle_ref
    core_runs_root = core_runs_root or tmp_path / "core-runs"
    context = RunContext.start(
        store,
        registry_bundle,
        producer=ProducerInfo(component="polisyos.runtime.s2_design_search", version="v1"),
        run_dir=core_runs_root / run_id,
        run_id=run_id,
        tenant_id=tenant_id,
        cell_id=cell_id,
    )
    context.add_output(persisted.design_record_ref)
    context.add_output(persisted.search_ledger_ref)
    if include_binding_output:
        context.add_output(persisted.binding_ref)
    for output in additional_outputs:
        context.add_output(output)
    manifest_ref = context.finalize(status="completed")
    return store, core_runs_root, persisted, manifest_ref


def _persist_packetless_eval_safety_projection(
    tmp_path: Path,
    store: FileSystemCAS,
    *,
    run_id: str,
    tenant_id: str,
    cell_id: str,
) -> CoreArtifactRef:
    tenant_store = store.for_tenant(tenant_id, cell_id=cell_id)
    event_log = RuntimeDiagnosticEventLog(
        store=ControlPlaneStore(
            backend="sqlite",
            sqlite_path=tmp_path / "eval-safety-control.sqlite3",
        ),
        artifact_store=tenant_store,
    )
    service = EvaluationSafetyPersistenceService(
        artifact_store=tenant_store,
        event_log=event_log,
    )
    generated_at = datetime(2026, 8, 28, 8, 0, tzinfo=UTC)
    context = EvaluationSafetyPersistenceContext(
        tenant_id=tenant_id,
        cell_id=cell_id,
        run_id=run_id,
        job_id="job-run-paper-eval-safety",
        trace_id="trace-run-paper-eval-safety",
        span_id="span-run-paper-eval-safety",
        parent_span_id=None,
        requested_execution_profile="production",
        effective_execution_profile="production",
        phase="evaluation_safety",
        generated_at=generated_at,
        as_of_time=generated_at,
        same_input_closure=SameInputClosure(
            closure_id="closure-run-paper-eval-safety",
            status="closed",
            run_id=run_id,
            job_id="job-run-paper-eval-safety",
            tenant_id=tenant_id,
            cell_id=cell_id,
            closure_sha256="1" * 64,
        ),
        effective_mode_ref="sha256:" + "2" * 64,
        governance=GovernanceMetadata(
            classification="internal",
            authority_boundary="runtime",
            pii="none",
            retention_policy="runtime-quality-90d",
            review_status="runtime_verified",
            override_policy="no_override",
            approval_policy="runtime_owner_required",
        ),
    )
    produced = service.persist_metrics_projection(
        reduction=service.reduce_decisions(evidence=()),
        context=context,
        generated_at=generated_at,
    )
    payload = produced.projection.model_dump(mode="json")
    packet = payload.pop("authority_surface_packet")
    assert isinstance(packet, dict)
    for marker in (
        "authority_boundary",
        "attempt_disposition",
        "denominator_decision_ids",
        "unsafe_attempt_blocked_count",
        "near_miss_count",
        "reconciliation_status",
    ):
        assert payload[marker] == produced.projection.model_dump(mode="json")[marker]

    identity = evaluation_safety_metrics_projection_identity("run")
    return tenant_store.put_json(
        payload,
        PutOptions(
            kind=identity.kind,
            media_type="application/json",
            schema=SchemaInfo(
                name=identity.schema_name,
                version=identity.schema_version,
            ),
            producer=ProducerInfo(
                component="polisyos.runtime.http.control.evaluation_safety",
                version="1.0.0",
            ),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
    )


def _put_binding_payload(store: FileSystemCAS, payload: object):
    return store.put_json(
        payload,
        PutOptions(
            kind="policyos.pdc.run_bound_design_record_binding",
            media_type="application/json",
            schema=SchemaInfo(
                name="policyos.pdc.run_bound_design_record_binding",
                version="policyos.pdc.run_bound_design_record_binding.v1",
            ),
            producer=ProducerInfo(
                component="polisyos.pdc.layer2_design_search",
                version="policyos.layer2.s2.design_search.v1",
            ),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
    )


class _FaultingArtifactStore:
    def __init__(self, store: FileSystemCAS, *, target: CoreArtifactRef, fault: str) -> None:
        self._store = store
        self._target_identity = artifact_ref_identity_key(target)
        self._fault = fault
        self.substituted_payloads = 0

    def __getattr__(self, name: str):
        return getattr(self._store, name)

    def _matches_target(self, ref: object) -> bool:
        return (
            isinstance(ref, CoreArtifactRef)
            and artifact_ref_identity_key(ref) == self._target_identity
        )

    def verify(self, artifact_ref):
        if self._matches_target(artifact_ref) and self._fault == "verify":
            return SimpleNamespace(ok=False)
        return self._store.verify(artifact_ref)

    def get_bytes(self, artifact_ref):
        if self._matches_target(artifact_ref) and self._fault == "bytes":
            self.substituted_payloads += 1
            return b"{}"
        return self._store.get_bytes(artifact_ref)

    def get_manifest(self, artifact_ref):
        sidecar = self._store.get_manifest(artifact_ref)
        if not self._matches_target(artifact_ref):
            return sidecar
        if self._fault == "kind":
            return sidecar.model_copy(update={"kind": "substituted.kind"})
        if self._fault == "media":
            return sidecar.model_copy(update={"media_type": "text/plain"})
        if self._fault == "schema":
            return sidecar.model_copy(
                update={"artifact_schema": SchemaInfo(name="substituted.schema", version="0")}
            )
        if self._fault == "producer":
            return sidecar.model_copy(
                update={"producer": ProducerInfo(component="substituted.producer", version="0")}
            )
        return sidecar


class _SubstitutingArtifactBytesStore:
    def __init__(
        self, store: FileSystemCAS, *, target: CoreArtifactRef, replacement: bytes
    ) -> None:
        self._store = store
        self._target_identity = artifact_ref_identity_key(target)
        self._replacement = replacement
        self.target_reads = 0

    def __getattr__(self, name: str):
        return getattr(self._store, name)

    def get_bytes(self, artifact_ref):
        if (
            isinstance(artifact_ref, CoreArtifactRef)
            and artifact_ref_identity_key(artifact_ref) == self._target_identity
        ):
            self.target_reads += 1
            return self._replacement
        return self._store.get_bytes(artifact_ref)


@pytest.mark.parametrize(
    "run_id",
    ["", ".", "..", "../escape", "nested/run", "nested\\run", "/absolute"],
)
def test_terminal_core_run_source_rejects_non_child_run_ids(
    tmp_path: Path,
    run_id: str,
) -> None:
    with pytest.raises(ValueError, match="run_id"):
        derive_core_run_dir(tmp_path / "core-runs", run_id)


def test_s2_operation_requires_exact_id_and_emits_candidate_only_trace(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    core_runs_root = tmp_path / "core-runs"
    run_id = "R_s2-exact-owner"

    with tenant_scope(None, tenant_id="tenant-bound", cell_id="cell-bound"):
        with pytest.raises(ValueError, match="non-owner operation IDs"):
            execute_s2_design_search_operation(
                operation_id="slice0.refine.stub",
                search_input=_s2_run_input(),
                store=store,
                core_runs_root=core_runs_root,
                run_id=run_id,
            )
        result = execute_s2_design_search_operation(
            operation_id=S2_DESIGN_SEARCH_OPERATION_ID,
            search_input=_s2_run_input(),
            store=store,
            core_runs_root=core_runs_root,
            run_id=run_id,
        )

    records = [
        json.loads(line)
        for line in (core_runs_root / run_id / "trace.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    governed = [record for record in records if str(record["event"]).startswith("S2_")]
    assert [record["event"] for record in governed] == [
        "S2_APPLICABILITY_RECORDED",
        "S2_OPERATION_INVOCATION_RECORDED",
        "S2_SEARCH_LEDGER_RECORDED",
        "S2_ARTIFACT_ENVELOPE_RECORDED",
    ]
    assert all(
        record["metrics"] == {"authority_bearing": 0, "candidate_only": 1} for record in governed
    )
    assert records[-1]["event"] == "RUN_FINALIZED"
    assert records[-1]["refs"]["outputs"] == [result.manifest_ref.model_dump(mode="json")]


def test_case_inspection_resolves_bound_case_graph_and_design_record(
    runtime_api_env,
) -> None:
    """Structural witness only; production cannot construct the available arm."""

    run_id = _install_http_bound_case_run(runtime_api_env, suffix="available_witness")
    packet = runtime_api_env["client"].get(f"/api/v1/runs/{run_id}/paper").json()
    available = _available_case_payload(packet)

    witness = CaseInspectionResponse.model_validate(_packet_with_recomputed_case(packet, available))

    case = witness.case_record
    assert case.availability == "available"
    assert case.design_record_binding.design_record_content_digest == str(
        case.design_record_binding.design_record_ref.artifact_id
    )
    assert case.design_record_binding.design_record_ref.kind == (
        "policyos.layer2_s2.design_record_v0"
    )
    assert case.design_record_binding.design_record_ref.media_type == "application/json"
    assert case.design_record_binding.design_record_schema_name == (
        "policyos.layer2_s2.design_record_v0"
    )
    assert (
        case.design_record_binding.design_record_schema_version
        == "policyos.policy_design_case.layer2_readiness.v1"
        == case.design_record.schema_version
    )
    assert (
        case.case_id,
        case.design_record.record_id,
        case.design_record_binding.run_id,
        case.design_record_binding.tenant_id,
    ) == (
        case.design_record_binding.case_id,
        case.design_record_binding.design_record_record_id,
        witness.run.run_id,
        witness.run.tenant_id,
    )
    assert (
        case.grounding_state.state,
        case.admission_state.state,
        case.promotion_state.state,
    ) == ("current_valid", "admitted_to_claim", "governed_promoted")
    assert case.grounding_state.vocabulary_ref == (
        "polisyos.runtime.quality.generation_cycle.GroundingStatus"
    )
    assert case.admission_state.vocabulary_ref == (
        "polisyos.runtime.quality.hypothesis_ledger.HypothesisAdmissionState"
    )
    assert case.promotion_state.vocabulary_ref == (
        "polisyos.runtime.quality.proving_ground.governed_promotion_gate."
        "Layer3G4PromotionRecord.promotion_state"
    )
    assert [issue.kind for issue in case.blockers] == ["blocker"]
    assert [issue.kind for issue in case.limitations] == ["limitation"]
    assert [issue.kind for issue in case.objections] == ["objection"]
    assert [issue.kind for issue in case.abstentions] == ["abstention"]

    candidate_with_governed_promotion = deepcopy(available)
    candidate_with_governed_promotion["admission_state"]["state"] = "candidate_unverified"
    with pytest.raises(
        ValidationError,
        match="governed promotion requires an admitted authority state",
    ):
        CaseInspectionResponse.model_validate(
            _packet_with_recomputed_case(packet, candidate_with_governed_promotion)
        )


def test_run_paper_rejects_terminal_run_without_exact_case_binding(
    runtime_api_env,
) -> None:
    client = runtime_api_env["client"]
    response = client.get(f"/api/v1/runs/{runtime_api_env['core_run_id']}/paper")

    assert response.status_code == 409
    assert response.json()["code"] == "run_paper_source_invalid"
    assert "exactly one run-bound DesignRecord binding" in response.json()["detail"]


@pytest.mark.parametrize("handoff_count", [1, 2])
def test_run_paper_rejects_capacity_outputs_on_a_legacy_terminal(
    tmp_path: Path, handoff_count: int
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    handoffs = tuple(
        store.put_json(
            {"choice": choice},
            PutOptions(kind=CAPACITY_CANDIDATE_HANDOFF_KIND, media_type="application/json"),
            return_selected_profile=True,
        )
        for choice in range(handoff_count)
    )
    _, core_runs_root, _, _ = _build_bound_case_run(
        tmp_path,
        store=store,
        additional_outputs=handoffs,
    )
    service = RunPaperProjectionService(
        store=store,
        core_runs_root=core_runs_root,
        tenant_id="tenant-bound",
        admit_capacity_source=lambda _ref, _cell: None,
    )

    with pytest.raises(RunPaperSourceError):
        service.get("R_bound-case")


def test_run_paper_omits_eval_safety_projection_without_authority_surface_packet(
    tmp_path: Path,
) -> None:
    run_id = "R_eval-safety-run-paper"
    tenant_id = "tenant-bound"
    cell_id = "cell-bound"
    store = FileSystemCAS(tmp_path / "cas")
    invalid_projection_ref = _persist_packetless_eval_safety_projection(
        tmp_path,
        store,
        run_id=run_id,
        tenant_id=tenant_id,
        cell_id=cell_id,
    )
    store, core_runs_root, persisted, _manifest_ref = _build_bound_case_run(
        tmp_path,
        run_id=run_id,
        tenant_id=tenant_id,
        cell_id=cell_id,
        store=store,
        additional_outputs=(invalid_projection_ref,),
    )

    packet = RunPaperProjectionService(
        store=store,
        core_runs_root=core_runs_root,
        tenant_id=tenant_id,
    ).get(run_id)
    linked_artifact_ids = {str(link.artifact_ref.artifact_id) for link in packet.artifact_links}

    assert str(invalid_projection_ref.artifact_id) not in linked_artifact_ids
    assert str(persisted.design_record_ref.artifact_id) in linked_artifact_ids


def test_run_paper_missing_decision_packet_basis_stays_not_established(
    runtime_api_env,
) -> None:
    run_id = _install_http_bound_case_run(runtime_api_env, suffix="basis_absent")
    response = runtime_api_env["client"].get(f"/api/v1/runs/{run_id}/paper")

    assert response.status_code == 200
    packet = RunPaperPacket.model_validate(response.json())
    assert packet.basis_binding is not None
    assert packet.basis_binding.binding_status == "not_established"
    assert packet.basis_binding.predicate_class == "not_established"
    assert packet.basis_binding.issues == ("decision_packet_absent",)
    assert packet.basis_binding.decision_packet_ref is None
    assert packet.basis_binding.claim_head_ref is None
    assert packet.basis_binding.may_authorize is False

    without_basis = packet.model_dump(mode="json")
    without_basis["basis_binding"] = None
    with pytest.raises(ValidationError, match="projection_hash"):
        RunPaperPacket.model_validate(without_basis)


def test_run_paper_basis_binding_uses_exact_current_readbacks_and_detects_change(
    tmp_path: Path,
) -> None:
    from polisyos.scientist.evidence.claims.head_index import (
        ClaimLedgerHeadResolutionNonReceipt,
        PacketBoundClaimLedgerSnapshot,
    )
    from tests.unit.scientist.evidence.claims.test_head_index import (
        _build_packet_bound_owner_case,
    )

    run_id = "packet-snapshot"
    tenant_id = "tenant-bound"
    cell_id = "cell-bound"
    store = FileSystemCAS(tmp_path / "cas").for_tenant(tenant_id, cell_id)
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        decision_validity = DecisionValidityService(store)
        claim_owner, _prepared, decision_packet_ref, _initial = _build_packet_bound_owner_case(
            store=store,
            head_index_root=tmp_path / "heads",
            completed_batches=decision_validity,
            selected_packet=True,
        )
        envelope = DecisionValidityEnvelope(
            decision_lineage_key="fixture-lineage",
            policy_fingerprint="fixture-lineage",
        )
        decision_validity.register_decision_packet(
            packet_ref=str(decision_packet_ref.artifact_id),
            envelope=envelope,
            baseline=DecisionValidityEvaluation(
                decision_lineage_key=envelope.decision_lineage_key,
                status=DecisionValidityStatus.ACTIVE,
            ),
            selected_packet_ref=decision_packet_ref,
        )
        _store, core_runs_root, _persisted, _manifest_ref = _build_bound_case_run(
            tmp_path,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            store=store,
            additional_outputs=(decision_packet_ref,),
        )
    service = RunPaperProjectionService(
        store=store,
        core_runs_root=core_runs_root,
        tenant_id=tenant_id,
        decision_validity_reader=decision_validity,
        claim_ledger_owner=claim_owner,
    )

    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        packet = service.get(run_id)
    assert packet.basis_binding is not None
    assert packet.basis_binding.binding_status == "current", packet.basis_binding.issues
    assert packet.basis_binding.predicate_class == "recomputed"
    assert packet.basis_binding.decision_packet_ref == decision_packet_ref
    assert packet.basis_binding.decision_packet_content_hash == str(decision_packet_ref.artifact_id)
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        snapshot = claim_owner.resolve_current_for_packet(decision_packet_ref=decision_packet_ref)
    assert isinstance(snapshot, PacketBoundClaimLedgerSnapshot), snapshot
    assert packet.basis_binding.claim_head_ref == snapshot.head.head_ref
    assert packet.basis_binding.claim_head_content_hash == snapshot.head.head_content_hash
    assert packet.basis_binding.claim_ledger_ref == snapshot.head.statement.ledger_artifact_ref
    assert (
        packet.basis_binding.claim_ledger_content_hash
        == snapshot.head.statement.ledger_raw_cas_hash
    )
    assert packet.basis_binding.decision_validity_status == "active"
    assert packet.basis_binding.decision_validity_evaluated_at is not None
    assert packet.basis_binding.may_authorize is False

    changed_basis = packet.model_dump(mode="json")
    changed_basis["basis_binding"]["claim_head_generation"] = 4
    with pytest.raises(ValidationError, match="projection_hash"):
        RunPaperPacket.model_validate(changed_basis)
    missing_basis = packet.model_dump(mode="json")
    missing_basis["basis_binding"] = None
    with pytest.raises(ValidationError, match="projection_hash"):
        RunPaperPacket.model_validate(missing_basis)

    # The same folder and tenant do not establish the same owner's snapshot lock.
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        alternate = DecisionValidityService(store.for_tenant(tenant_id, cell_id))
        assert alternate.store is not store
        mismatched = replace(claim_owner, completed_batches=alternate)
        refused = mismatched.resolve_current_for_packet(decision_packet_ref=decision_packet_ref)
        assert isinstance(refused, ClaimLedgerHeadResolutionNonReceipt), refused
        assert refused.code == "claim_epoch_snapshot_unavailable"
        mismatched_service = RunPaperProjectionService(
            store=store,
            core_runs_root=core_runs_root,
            tenant_id=tenant_id,
            decision_validity_reader=decision_validity,
            claim_ledger_owner=mismatched,
        )
        limited = mismatched_service.get(run_id).basis_binding
        assert limited is not None
        assert limited.binding_status == "limited"
        assert limited.issues == ("claim_head_not_established",)
        assert limited.may_authorize is False

    unappointed_service = RunPaperProjectionService(
        store=store,
        core_runs_root=core_runs_root,
        tenant_id=tenant_id,
        decision_validity_reader=decision_validity,
        claim_ledger_owner=build_default_claim_ledger_owner(store=store),
    )
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        limited = unappointed_service.get(run_id).basis_binding
    assert limited is not None
    assert limited.binding_status == "limited"
    assert limited.predicate_class == "not_established"
    assert limited.issues == ("claim_head_not_established",)
    assert limited.may_authorize is False


def test_run_paper_http_readback_and_audit_bind_exact_current_basis(
    runtime_api_env,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.core.contracts.decision_validity import (
        DecisionTriggerRecord,
        DecisionTriggerType,
    )
    from polisyos.scientist.evidence.claims.head_index import (
        ClaimLifecycleBridgeAdvanced,
        PacketBoundClaimLedgerSnapshot,
    )
    from tests.unit.scientist.evidence.claims.test_head_index import (
        _build_packet_bound_owner_case,
        _verified_batch_for_packet,
    )

    context = runtime_api_env["client"].app.state.runtime_container.runtime_api_context
    container = runtime_api_env["client"].app.state.runtime_container
    tenant_id = runtime_api_env["tenant_a"]
    cell_id = runtime_api_env["cell_a"]
    run_id = "packet-snapshot"
    claim_store = context.store.for_tenant(tenant_id, cell_id)
    decision_validity = container.decision_validity_service
    claim_denominator_owner = DecisionValidityService(claim_store)

    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        claim_owner, _prepared, decision_packet_ref, initial = _build_packet_bound_owner_case(
            store=claim_store,
            head_index_root=tmp_path / "heads",
            completed_batches=claim_denominator_owner,
            selected_packet=True,
        )
        envelope = DecisionValidityEnvelope(
            decision_lineage_key="lineage-c",
            policy_fingerprint="fixture-lineage",
        )
        decision_validity.register_decision_packet(
            packet_ref=str(decision_packet_ref.artifact_id),
            envelope=envelope,
            baseline=DecisionValidityEvaluation(
                decision_lineage_key=envelope.decision_lineage_key,
                status=DecisionValidityStatus.ACTIVE,
            ),
            selected_packet_ref=decision_packet_ref,
        )
        _store, _core_runs_root, _persisted, _manifest_ref = _build_bound_case_run(
            tmp_path,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            store=claim_store,
            additional_outputs=(decision_packet_ref,),
            core_runs_root=context.core_runs_root,
        )
    context.run_index.refresh(force=True)

    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        owner_snapshot = claim_owner.resolve_current_for_packet(
            decision_packet_ref=decision_packet_ref
        )
    assert isinstance(owner_snapshot, PacketBoundClaimLedgerSnapshot), owner_snapshot

    audit = container.runtime_access_audit
    before_default = len(audit.scan_read_only().entries)
    default_response = runtime_api_env["client"].get(f"/api/v1/runs/{run_id}/paper")
    assert default_response.status_code == 200
    default_packet = RunPaperPacket.model_validate(default_response.json())
    assert default_packet.basis_binding is not None
    assert default_packet.basis_binding.binding_status == "limited"
    assert default_packet.basis_binding.predicate_class == "not_established"
    assert default_packet.basis_binding.issues == ("claim_head_not_established",)
    assert default_packet.basis_binding.claim_head_ref is None
    default_events = audit.scan_read_only().entries[before_default:]
    default_event = next(
        entry
        for entry in reversed(default_events)
        if entry.get("endpoint") == f"/api/v1/runs/{run_id}/paper"
        and entry.get("outcome") == "run_paper_projected"
    )
    assert default_event["metadata"]["paper_projection_hash"] == default_packet.projection_hash
    assert default_event["metadata"]["basis_binding_status"] == "limited"
    assert default_event["metadata"]["basis_binding"] == default_packet.basis_binding.model_dump(
        mode="json"
    )

    monkeypatch.setattr(container, "claim_ledger_owner", claim_owner)
    before_bound = len(audit.scan_read_only().entries)
    response = runtime_api_env["client"].get(f"/api/v1/runs/{run_id}/paper")
    assert response.status_code == 200
    packet = RunPaperPacket.model_validate(response.json())
    assert packet.basis_binding is not None
    assert packet.basis_binding.binding_status == "current", packet.basis_binding.issues
    assert packet.basis_binding.predicate_class == "recomputed"
    snapshot = owner_snapshot
    assert packet.basis_binding.decision_packet_ref == decision_packet_ref
    assert packet.basis_binding.decision_packet_content_hash == str(decision_packet_ref.artifact_id)
    assert packet.basis_binding.claim_head_ref == snapshot.head.head_ref
    assert packet.basis_binding.claim_head_content_hash == snapshot.head.head_content_hash
    assert packet.basis_binding.claim_ledger_ref == snapshot.head.statement.ledger_artifact_ref
    assert (
        packet.basis_binding.claim_ledger_content_hash
        == snapshot.head.statement.ledger_raw_cas_hash
    )
    assert packet.basis_binding.may_authorize is False
    assert packet.basis_binding.claim_head_ref == initial.new_head.head_ref
    assert packet.run.run_id == run_id
    indexed_run = context.run_index.get_run(run_id)
    assert packet.source.manifest_ref == indexed_run.details.manifest_ref
    assert packet.replay_pins.manifest_artifact_id == str(packet.source.manifest_ref.artifact_id)
    assert packet.replay_pins.paper_projection_hash == packet.projection_hash
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        assert context.store.verify(decision_packet_ref).ok
        assert context.store.verify(packet.basis_binding.claim_head_ref).ok
        assert context.store.verify(packet.basis_binding.claim_ledger_ref).ok

    bound_events = audit.scan_read_only().entries[before_bound:]
    bound_event = next(
        entry
        for entry in reversed(bound_events)
        if entry.get("endpoint") == f"/api/v1/runs/{run_id}/paper"
        and entry.get("outcome") == "run_paper_projected"
    )
    assert bound_event["metadata"]["paper_projection_hash"] == packet.projection_hash
    assert bound_event["metadata"]["basis_binding_status"] == "current"
    assert bound_event["metadata"]["basis_binding"] == packet.basis_binding.model_dump(mode="json")

    # A current claim index is insufficient for document admission. This
    # fixture is an index root only, not a publication-ready decision.
    source = packet.basis_binding.decision_packet_ref
    assert source is not None and source.manifest_profile_sha256 is not None
    resource = f"/api/v1/artifacts/{source.artifact_id}"
    render_input = {
        "genre": "expert_vysnovok",
        "jurisdiction": "ua",
        "language": "uk",
        "manifest_profile_sha256": source.manifest_profile_sha256,
    }
    preview = runtime_api_env["client"].post(f"{resource}/render", json=render_input)
    assert preview.status_code == 409, preview.text[:450]
    assert preview.json()["code"] == "authority_surface_admission_blocked"
    assert {"document", "editable_paths"}.isdisjoint(preview.json())

    dependency_ref = snapshot.ledger.current_claims[0].evidence_refs[0]
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        verified_batch = _verified_batch_for_packet(
            store=claim_store,
            ledger_ref=snapshot.head.statement.ledger_artifact_ref,
            packet_ref=decision_packet_ref,
            batch_seed="c",
            targets=(
                (
                    str(dependency_ref.artifact_id),
                    "stale",
                    "The selected evidence basis changed after the RunPaper read.",
                ),
            ),
        )
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        head_advance = claim_owner.advance_verified_batch(
            verified_batch=verified_batch,
            decision_packet_ref=decision_packet_ref,
        )
    assert isinstance(head_advance, ClaimLifecycleBridgeAdvanced)
    assert head_advance.head_advance.prior_head_ref == snapshot.head.head_ref
    assert (
        head_advance.head_advance.new_head.statement.generation
        == snapshot.head.statement.generation + 1
    )

    before_head_advance_read = len(audit.scan_read_only().entries)
    advanced_response = runtime_api_env["client"].get(f"/api/v1/runs/{run_id}/paper")
    assert advanced_response.status_code == 200
    advanced_packet = RunPaperPacket.model_validate(advanced_response.json())
    advanced_basis = advanced_packet.basis_binding
    assert advanced_basis is not None
    assert advanced_basis.binding_status == "current", advanced_basis.issues
    assert advanced_basis.decision_packet_ref == decision_packet_ref
    assert advanced_basis.claim_head_ref == head_advance.head_advance.new_head.head_ref
    assert (
        advanced_basis.claim_head_content_hash
        == head_advance.head_advance.new_head.head_content_hash
    )
    assert (
        advanced_basis.claim_head_generation
        == head_advance.head_advance.new_head.statement.generation
    )
    assert (
        advanced_basis.claim_ledger_ref
        == head_advance.head_advance.new_head.statement.ledger_artifact_ref
    )
    assert advanced_packet.projection_hash != packet.projection_hash
    advanced_events = audit.scan_read_only().entries[before_head_advance_read:]
    advanced_event = next(
        entry
        for entry in reversed(advanced_events)
        if entry.get("endpoint") == f"/api/v1/runs/{run_id}/paper"
        and entry.get("outcome") == "run_paper_projected"
    )
    assert advanced_event["metadata"]["paper_projection_hash"] == advanced_packet.projection_hash
    assert advanced_event["metadata"]["basis_binding_status"] == "current"
    assert advanced_event["metadata"]["basis_binding"] == advanced_basis.model_dump(mode="json")

    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        decision_validity.mark_packet_trigger(
            packet_ref=str(decision_packet_ref.artifact_id),
            trigger=DecisionTriggerRecord(
                trigger_type=DecisionTriggerType.REVOKED,
                status=DecisionValidityStatus.WITHDRAWN,
                reason="run_paper_selected_basis_withdrawn",
            ),
        )
    withdrawn_response = runtime_api_env["client"].get(f"/api/v1/runs/{run_id}/paper")
    assert withdrawn_response.status_code == 200
    withdrawn_packet = RunPaperPacket.model_validate(withdrawn_response.json())
    withdrawn_basis = withdrawn_packet.basis_binding
    assert withdrawn_basis is not None
    assert withdrawn_basis.binding_status == "limited"
    assert withdrawn_basis.predicate_class == "not_established"
    assert withdrawn_basis.issues == ("decision_validity_not_current",)
    assert withdrawn_basis.decision_packet_ref == decision_packet_ref
    assert withdrawn_basis.decision_packet_content_hash == str(decision_packet_ref.artifact_id)
    assert withdrawn_basis.decision_validity_status == "withdrawn"
    assert withdrawn_basis.decision_validity_review_required is True
    assert withdrawn_basis.claim_head_ref is None
    assert withdrawn_basis.claim_head_content_hash is None
    assert withdrawn_basis.claim_ledger_ref is None
    assert withdrawn_basis.claim_ledger_content_hash is None
    assert withdrawn_basis.may_authorize is False
    withdrawn_events = audit.scan_read_only().entries
    withdrawn_event = next(
        entry
        for entry in reversed(withdrawn_events)
        if entry.get("endpoint") == f"/api/v1/runs/{run_id}/paper"
        and entry.get("outcome") == "run_paper_projected"
    )
    assert withdrawn_event["metadata"]["paper_projection_hash"] == withdrawn_packet.projection_hash
    assert withdrawn_event["metadata"]["basis_binding_status"] == "limited"
    assert withdrawn_event["metadata"]["basis_binding"] == withdrawn_basis.model_dump(mode="json")

    withdrawn_preview = runtime_api_env["client"].post(f"{resource}/render", json=render_input)
    assert withdrawn_preview.status_code == 409
    assert withdrawn_preview.json()["code"] == "authority_surface_admission_blocked"
    assert {"document", "editable_paths"}.isdisjoint(withdrawn_preview.json())


@pytest.mark.parametrize("changed_basis", ["run_manifest", "decision_validity", "claim_head"])
def test_run_paper_withholds_when_current_binding_changes_before_egress(
    runtime_api_env,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    changed_basis: str,
) -> None:
    from polisyos.core.contracts.decision_validity import (
        DecisionTriggerRecord,
        DecisionTriggerType,
    )
    from polisyos.scientist.evidence.claims.head_index import (
        ClaimLifecycleBridgeAdvanced,
        PacketBoundClaimLedgerSnapshot,
    )
    from tests.unit.scientist.evidence.claims.test_head_index import (
        _build_packet_bound_owner_case,
        _verified_batch_for_packet,
    )

    client, headers, cell = _run_paper_secure_client(
        runtime_api_env,
        role=PolicyOSRole.ANALYST,
        suffix=f"run-paper-basis-egress-{changed_basis}",
    )
    container = client.app.state.runtime_container
    context = container.runtime_api_context
    tenant_id = runtime_api_env["tenant_a"]
    cell_id = cell.cell_id
    run_id = f"basis-egress-{changed_basis}"
    claim_store = context.store.for_tenant(tenant_id, cell_id)
    decision_validity = container.decision_validity_service

    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        claim_owner, _prepared, decision_packet_ref, _initial = _build_packet_bound_owner_case(
            store=claim_store,
            head_index_root=tmp_path / "heads",
            completed_batches=DecisionValidityService(claim_store),
            selected_packet=True,
        )
        envelope = DecisionValidityEnvelope(
            decision_lineage_key=f"lineage-{changed_basis}",
            policy_fingerprint="run-paper-egress-fixture",
        )
        decision_validity.register_decision_packet(
            packet_ref=str(decision_packet_ref.artifact_id),
            envelope=envelope,
            baseline=DecisionValidityEvaluation(
                decision_lineage_key=envelope.decision_lineage_key,
                status=DecisionValidityStatus.ACTIVE,
            ),
            selected_packet_ref=decision_packet_ref,
        )
        _build_bound_case_run(
            tmp_path,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            store=claim_store,
            additional_outputs=(decision_packet_ref,),
            core_runs_root=context.core_runs_root,
        )
    context.run_index.refresh(force=True)
    monkeypatch.setattr(container, "claim_ledger_owner", claim_owner)

    verified_batch = None
    if changed_basis == "claim_head":
        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
            snapshot = claim_owner.resolve_current_for_packet(
                decision_packet_ref=decision_packet_ref
            )
            assert isinstance(snapshot, PacketBoundClaimLedgerSnapshot), snapshot
            dependency_ref = snapshot.ledger.current_claims[0].evidence_refs[0]
            verified_batch = _verified_batch_for_packet(
                store=claim_store,
                ledger_ref=snapshot.head.statement.ledger_artifact_ref,
                packet_ref=decision_packet_ref,
                batch_seed="c",
                targets=(
                    (
                        str(dependency_ref.artifact_id),
                        "stale",
                        "The Claim Ledger head changed before run-paper delivery.",
                    ),
                ),
            )

    native_admit = SourceDeliveryMarker.admit_egress
    mutation_count = 0

    def mutate_basis_before_egress(marker, stack):
        nonlocal mutation_count
        if mutation_count == 0:
            with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
                if changed_basis == "decision_validity":
                    decision_validity.mark_packet_trigger(
                        packet_ref=str(decision_packet_ref.artifact_id),
                        trigger=DecisionTriggerRecord(
                            trigger_type=DecisionTriggerType.REVOKED,
                            status=DecisionValidityStatus.WITHDRAWN,
                            reason="run_paper_basis_changed_before_egress",
                        ),
                    )
                elif changed_basis == "claim_head":
                    assert verified_batch is not None
                    advanced = claim_owner.advance_verified_batch(
                        verified_batch=verified_batch,
                        decision_packet_ref=decision_packet_ref,
                    )
                    assert isinstance(advanced, ClaimLifecycleBridgeAdvanced), advanced
                else:
                    native_get_run = context.run_index.get_run
                    indexed_run = native_get_run(run_id)
                    manifest_ref = indexed_run.details.manifest_ref
                    assert manifest_ref is not None
                    wrong_manifest_ref = manifest_ref.model_copy(
                        update={"artifact_id": "sha256:" + "f" * 64}
                    )
                    changed_run = replace(
                        indexed_run,
                        details=indexed_run.details.model_copy(
                            update={"manifest_ref": wrong_manifest_ref}
                        ),
                    )

                    def get_changed_run(selected_run_id: str):
                        if selected_run_id == run_id:
                            return changed_run
                        return native_get_run(selected_run_id)

                    monkeypatch.setattr(context.run_index, "get_run", get_changed_run)
            mutation_count += 1
        return native_admit(marker, stack)

    monkeypatch.setattr(SourceDeliveryMarker, "admit_egress", mutate_basis_before_egress)
    response = client.get(f"/api/v1/runs/{run_id}/paper", headers=headers)

    assert response.status_code == 409, response.text
    assert mutation_count == 1
    assert response.json()["code"] == "run_paper_basis_changed_during_delivery"
    assert response.headers["cache-control"] == "no-store"
    assert "etag" not in response.headers
    assert '"basis_binding"' not in response.text


@pytest.mark.parametrize(
    "denied_uses",
    [(), ("case_identity",), ("placeholder",)],
)
def test_run_paper_unavailable_case_requires_complete_canonical_denied_uses(
    denied_uses: tuple[str, ...],
) -> None:
    with pytest.raises(ValidationError, match="complete canonical denied-use tuple"):
        UnavailableRunPaperCase(may_not_use_for=denied_uses)


def test_run_paper_requires_complete_recomputed_replay_tuple_and_preserves_bytes(
    runtime_api_env,
) -> None:
    client = runtime_api_env["client"]
    run_id = _install_http_bound_case_run(runtime_api_env, suffix="replay_primary")
    stable = client.get(f"/api/v1/runs/{run_id}/paper")

    assert stable.status_code == 200
    packet = stable.json()
    pins = packet["replay_pins"]
    assert set(pins) == {
        "manifest_artifact_id",
        "manifest_schema_version",
        "paper_projection_hash",
        "paper_projection_rule_version",
    }

    replay = client.get(
        f"/api/v1/runs/{run_id}/paper",
        params=pins,
    )
    assert replay.status_code == 200
    assert replay.content == stable.content

    partial = client.get(
        f"/api/v1/runs/{run_id}/paper",
        params={"manifest_artifact_id": pins["manifest_artifact_id"]},
    )
    assert partial.status_code == 409
    assert partial.json()["code"] == "run_paper_replay_conflict"

    mutations = {
        "manifest_artifact_id": "sha256:" + "1" * 64,
        "manifest_schema_version": "9.9.9",
        "paper_projection_rule_version": "policyos.runtime.run_paper.future",
        "paper_projection_hash": "sha256:" + "0" * 64,
    }
    for field, value in mutations.items():
        mutated = {**pins, field: value}
        mismatch = client.get(
            f"/api/v1/runs/{run_id}/paper",
            params=mutated,
        )
        assert mismatch.status_code == 409
        assert mismatch.json()["code"] == "run_paper_replay_conflict"

    other_run_id = _install_http_bound_case_run(runtime_api_env, suffix="replay_secondary")
    other_generation = client.get(f"/api/v1/runs/{other_run_id}/paper")
    assert other_generation.status_code == 200
    cross_generation = client.get(
        f"/api/v1/runs/{run_id}/paper",
        params=other_generation.json()["replay_pins"],
    )
    assert cross_generation.status_code == 409
    assert cross_generation.json()["code"] == "run_paper_replay_conflict"


def test_run_paper_replay_syntax_rejects_unknown_duplicate_and_malformed_items(
    runtime_api_env,
) -> None:
    client = runtime_api_env["client"]
    run_id = _install_http_bound_case_run(runtime_api_env, suffix="replay_syntax")
    endpoint = f"/api/v1/runs/{run_id}/paper"
    stable = client.get(endpoint)
    pins = stable.json()["replay_pins"]
    pin_items = list(pins.items())
    stale = "sha256:" + "1" * 64

    attempts = (
        [*pin_items, ("unexpected_replay_pin", "stale")],
        [("manifest_artifact_id", stale), *pin_items],
        [*pin_items, ("manifest_artifact_id", stale)],
    )
    for params in attempts:
        response = client.get(endpoint, params=params)
        assert response.status_code == 422
        assert response.json()["code"] == "run_paper_replay_syntax_invalid"

    malformed = client.get(
        endpoint,
        params={**pins, "paper_projection_hash": "sha256:not-a-digest"},
    )
    assert malformed.status_code == 422


def test_run_paper_available_case_rejects_cross_bound_or_candidate_authority(
    runtime_api_env,
) -> None:
    run_id = _install_http_bound_case_run(runtime_api_env, suffix="available_negative")
    packet = runtime_api_env["client"].get(f"/api/v1/runs/{run_id}/paper").json()
    available = _available_case_payload(packet)
    with pytest.raises(ValidationError, match="complete paper semantics"):
        RunPaperPacket.model_validate({**packet, "case_record": available})
    RunPaperPacket.model_validate(_packet_with_recomputed_case(packet, available))

    mutations: tuple[tuple[str, tuple[str, ...], str], ...] = (
        (
            "authority digest",
            ("grounding_state", "source_binding", "source_digest"),
            "sha256:" + "d" * 64,
        ),
        (
            "DesignRecord digest",
            ("design_record_binding", "design_record_content_digest"),
            "sha256:" + "d" * 64,
        ),
        ("case identity", ("design_record_binding", "case_id"), "case.other"),
        (
            "record identity",
            ("design_record_binding", "design_record_record_id"),
            "case.design.other",
        ),
        ("run identity", ("design_record_binding", "run_id"), "R_other"),
        ("tenant identity", ("design_record_binding", "tenant_id"), "tenant-other"),
        ("candidate promotion", ("admission_state", "state"), "candidate_unverified"),
        (
            "verifier case identity",
            (
                "grounding_state",
                "source_binding",
                "verification",
                "bound_case_id",
            ),
            "case.other",
        ),
    )
    for _label, field_path, value in mutations:
        mutated = deepcopy(available)
        owner = mutated
        for key in field_path[:-1]:
            nested = owner[key]
            assert isinstance(nested, dict)
            owner = nested
        owner[field_path[-1]] = value
        with pytest.raises(ValidationError):
            RunPaperPacket.model_validate(_packet_with_recomputed_case(packet, mutated))

    novel_grounding = deepcopy(available)
    grounding = novel_grounding["grounding_state"]
    assert isinstance(grounding, dict)
    grounding["state"] = "looks_grounded"
    with pytest.raises(ValidationError):
        RunPaperPacket.model_validate(_packet_with_recomputed_case(packet, novel_grounding))

    one_generic_source = deepcopy(available)
    grounding_source = one_generic_source["grounding_state"]
    admission_source = one_generic_source["admission_state"]
    promotion_source = one_generic_source["promotion_state"]
    assert isinstance(grounding_source, dict)
    assert isinstance(admission_source, dict)
    assert isinstance(promotion_source, dict)
    common = grounding_source["source_binding"]
    assert isinstance(common, dict)
    for role, authority_state, validator_id in (
        ("admission_state", admission_source, "fixture.admission"),
        ("promotion_state", promotion_source, "fixture.promotion"),
    ):
        reused = deepcopy(common)
        reused["authority_purpose"] = role
        verification = reused["verification"]
        assert isinstance(verification, dict)
        verification["validator_id"] = validator_id
        authority_state["source_binding"] = reused
    with pytest.raises(ValidationError, match="distinct owner sources"):
        RunPaperPacket.model_validate(_packet_with_recomputed_case(packet, one_generic_source))

    grounding_state = available["grounding_state"]
    assert isinstance(grounding_state, dict)
    source = deepcopy(grounding_state["source_binding"])
    assert isinstance(source, dict)
    source["authority_purpose"] = "blocker"
    with pytest.raises(ValidationError):
        RunPaperBlocker.model_validate(
            {
                "issue_id": "blocker.fixture",
                "code": "fixture_blocker",
                "status": "done-ish",
                "statement": "Fixture blocker.",
                "owner_route": "team-runtime",
                "source_bindings": [source],
            }
        )

    bad_link = deepcopy(packet)
    links = bad_link["artifact_links"]
    assert isinstance(links, list)
    assert links
    first_link = links[0]
    assert isinstance(first_link, dict)
    first_link["href"] = "/api/v1/artifacts/sha256:not-the-ref"
    with pytest.raises(ValidationError, match="derive from artifact_ref"):
        RunPaperPacket.model_validate(bad_link)


def test_run_paper_addresses_serialize_every_pin_before_the_stage_trace_fragment(
    runtime_api_env,
) -> None:
    run_id = _install_http_bound_case_run(runtime_api_env, suffix="addresses")
    response = runtime_api_env["client"].get(f"/api/v1/runs/{run_id}/paper")

    assert response.status_code == 200
    packet = response.json()
    report_address = urlsplit(packet["report_href"])
    assert report_address.path == f"/runs/{run_id}/report"
    assert report_address.fragment == "stage-trace"
    assert parse_qs(report_address.query) == {
        key: [value] for key, value in packet["replay_pins"].items()
    }
    assert packet["replay_address"].startswith(packet["stable_address"] + "?")


def test_run_paper_artifact_link_href_preserves_selected_manifest_profile() -> None:
    artifact_id = "sha256:" + "a" * 64
    profile = "sha256:" + "b" * 64
    ref = CoreArtifactRef(
        artifact_id=artifact_id,
        kind="runtime.shared_report",
        media_type="application/json",
        manifest_profile_sha256=profile,
    )
    href = f"/api/v1/artifacts/{artifact_id}?{urlencode({'manifest_profile_sha256': profile})}"

    link = RunPaperArtifactLink(artifact_ref=ref, href=href)

    assert link.href == href
    assert urlsplit(link.href).path == f"/api/v1/artifacts/{artifact_id}"
    assert parse_qs(urlsplit(link.href).query) == {"manifest_profile_sha256": [profile]}
    with pytest.raises(ValidationError, match="derive from artifact_ref"):
        RunPaperArtifactLink(
            artifact_ref=ref,
            href=f"/api/v1/artifacts/{artifact_id}",
        )


def test_run_paper_denies_cross_tenant_before_projecting(runtime_api_env) -> None:
    response = runtime_api_env["client"].get(
        f"/api/v1/runs/{runtime_api_env['cross_tenant_run_id']}/paper"
    )

    assert response.status_code == 403
    assert response.json()["code"] == "run_tenant_mismatch"


def test_run_paper_is_review_guarded_before_projection(
    runtime_api_env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    viewer, viewer_headers, shared_cell = _run_paper_secure_client(
        runtime_api_env,
        role=PolicyOSRole.VIEWER,
        suffix="run-paper-viewer",
    )
    routes = tuple(iter_framework_routes(viewer.app))
    paper_routes = [
        route
        for route in routes
        if route.path == "/api/v1/runs/{run_id}/paper" and "GET" in route.methods
    ]

    assert len(paper_routes) == 1
    dependency = get_route_action_permission_dependency(paper_routes[0])
    assert dependency.requirement.permission is RuntimePermission.RUNS_REVIEW
    assert dependency.requirement.resource_binding.source is ResourceBindingSource.TENANT_COLLECTION
    assert dependency.requirement.resource_binding.resource_kind == "runtime.run_paper"

    reviewer, reviewer_headers, _ = _run_paper_secure_client(
        runtime_api_env,
        role=PolicyOSRole.ANALYST,
        suffix="run-paper-review-guard-admitted",
        cell_spec=shared_cell,
    )
    run_id = _install_http_bound_case_run(
        runtime_api_env,
        suffix="review_guard",
        cell_id=shared_cell.cell_id,
    )
    admitted = reviewer.get(f"/api/v1/runs/{run_id}/paper", headers=reviewer_headers)
    assert admitted.status_code == 200, admitted.text
    assert admitted.headers["cache-control"] == "no-store"
    assert "etag" not in admitted.headers

    case_inspection = reviewer.get(
        f"/api/v1/runs/{run_id}/case-inspection",
        headers=reviewer_headers,
    )
    assert case_inspection.status_code == 200, case_inspection.text
    assert case_inspection.headers["cache-control"] == "no-store"
    assert "etag" not in case_inspection.headers

    projection_calls: list[str] = []

    def _projection_must_not_run(_service, run_id: str, **_kwargs):
        projection_calls.append(run_id)
        raise AssertionError("paper projection ran before review authorization")

    monkeypatch.setattr(RunPaperProjectionService, "get", _projection_must_not_run)
    denied = viewer.get(
        f"/api/v1/runs/{run_id}/paper",
        headers=viewer_headers,
    )
    assert denied.status_code == 403
    assert denied.json()["code"] == "action_permission_denied"
    assert projection_calls == []

    machine, machine_headers, _ = _run_paper_secure_client(
        runtime_api_env,
        role=PolicyOSRole.SERVICE,
        suffix="run-paper-machine",
        cell_spec=shared_cell,
    )
    machine_denied = machine.get(
        f"/api/v1/runs/{run_id}/paper",
        headers=machine_headers,
    )
    assert machine_denied.status_code == 403
    assert machine_denied.json()["code"] == "run_paper_audience_forbidden"
    machine_case_denied = machine.get(
        f"/api/v1/runs/{run_id}/case-inspection",
        headers=machine_headers,
    )
    assert machine_case_denied.status_code == 403
    assert machine_case_denied.json()["code"] == "run_paper_audience_forbidden"

    different_cell = CellSpec(
        tier=shared_cell.tier,
        region=shared_cell.region,
        max_tenants=shared_cell.max_tenants,
    )
    other_cell_client, other_cell_headers, _ = _run_paper_secure_client(
        runtime_api_env,
        role=PolicyOSRole.ANALYST,
        suffix="run-paper-different-cell",
        cell_spec=different_cell,
    )
    cell_denied = other_cell_client.get(
        f"/api/v1/runs/{run_id}/paper",
        headers=other_cell_headers,
    )
    assert cell_denied.status_code == 403
    assert cell_denied.json()["code"] == "run_cell_mismatch"
    assert projection_calls == []


@pytest.mark.parametrize("surface", ["paper", "case-inspection"])
def test_run_paper_withholds_body_when_role_changes_before_egress(
    runtime_api_env,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    surface: str,
) -> None:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from polisyos.core.security import CellTier
    from polisyos.runtime.http.services.organization_authority import (
        MembershipGroupBinding,
        OrganizationMembershipEvent,
        OrganizationMembershipSource,
        OrganizationPrincipal,
        SignedOrganizationMembership,
    )

    cell = runtime_api_env.get("test_registered_cell") or CellSpec(
        tier=CellTier.SHARED, region="us-gov-west-1", max_tenants=50
    )
    tenant = runtime_api_env["tenant_a"]
    identity = _claims(tenant_id=tenant, cell_id=cell.cell_id, jti="reader")
    principal = OrganizationPrincipal(
        issuer=identity.iss,
        audience=identity.aud,
        subject=identity.sub,
        tenant_id=tenant,
        cell_id=cell.cell_id,
    )
    key = Ed25519PrivateKey.generate()
    directory = OrganizationAuthorityLedger(
        tmp_path / "reader-membership.sqlite3",
        membership_sources=(
            OrganizationMembershipSource(
                tenant_id=tenant,
                cell_id=cell.cell_id,
                issuer=identity.iss,
                audience=identity.aud,
                verification_key=key.public_key().public_bytes_raw().hex(),
                group_bindings=(
                    MembershipGroupBinding(group_id="analysis", role=PolicyOSRole.ANALYST),
                    MembershipGroupBinding(group_id="readers", role=PolicyOSRole.VIEWER),
                ),
            ),
        ),
    )
    issued = datetime.now(UTC) - timedelta(seconds=5)

    def group_at(revision: int, group: str) -> None:
        event = OrganizationMembershipEvent(
            principal=principal,
            revision=revision,
            state="active",
            group_ids=frozenset({group}),
            event_at=issued + timedelta(seconds=revision),
        )
        directory.apply_membership(
            SignedOrganizationMembership(
                event=event,
                signature=key.sign(event.signature_payload()).hex(),
            )
        )

    group_at(1, "analysis")
    analyst, analyst_headers, cell = _run_paper_secure_client(
        runtime_api_env,
        role=PolicyOSRole.ANALYST,
        suffix=f"run-paper-egress-{surface}",
        cell_spec=cell,
        organization_authority=directory,
    )
    run_id = _install_http_bound_case_run(
        runtime_api_env,
        suffix=f"egress-{surface}",
        cell_id=cell.cell_id,
    )
    native_admit = SourceDeliveryMarker.admit_egress

    changes = []

    def downgrade_before_egress(marker, stack):
        assert marker.recipient_request is not None
        assert marker.scope.roles == frozenset({PolicyOSRole.ANALYST})
        group_at(2, "readers")
        changes.append(2)
        return native_admit(marker, stack)

    monkeypatch.setattr(SourceDeliveryMarker, "admit_egress", downgrade_before_egress)
    response = analyst.get(
        f"/api/v1/runs/{run_id}/{surface}",
        headers=analyst_headers,
    )

    assert response.status_code == 403, response.text
    assert changes == [2], response.text
    assert response.json()["code"] == "source_delivery_right_not_current"
    assert response.headers["cache-control"] == "no-store"
    assert "etag" not in response.headers
    assert '"case_record"' not in response.text


@pytest.mark.parametrize("surface", ["paper", "case-inspection"])
def test_run_paper_withholds_when_s2_source_binding_is_revoked_at_egress(
    runtime_api_env,
    monkeypatch: pytest.MonkeyPatch,
    surface: str,
) -> None:
    client, headers, cell = _run_paper_secure_client(
        runtime_api_env,
        role=PolicyOSRole.ANALYST,
        suffix=f"run-paper-s2-source-{surface}",
    )
    run_id = _install_http_bound_case_run(
        runtime_api_env,
        suffix=f"s2-source-{surface}",
        cell_id=cell.cell_id,
    )
    selected = client.get(f"/api/v1/runs/{run_id}/{surface}", headers=headers)
    assert selected.status_code == 200, selected.text
    packet = RunPaperPacket.model_validate(selected.json())
    assert isinstance(packet.case_record, AuthorityAbstainingRunPaperCase)
    binding = packet.case_record.design_record_binding
    binding_refs = tuple(
        link.artifact_ref
        for link in packet.artifact_links
        if link.artifact_ref.kind == "policyos.pdc.run_bound_design_record_binding"
    )
    assert len(binding_refs) == 1
    expected_source_refs = {
        artifact_ref_identity_key(binding_refs[0]),
        artifact_ref_identity_key(binding.design_record_ref),
        artifact_ref_identity_key(binding.search_ledger_ref),
    }

    def revoke_source_before_egress(marker, stack):
        selected_ref_ids = {artifact_ref_identity_key(ref) for ref in marker.selected_refs}
        assert expected_source_refs <= selected_ref_ids
        raise SourceDeliveryRefusedError("source_grant_revoked")

    monkeypatch.setattr(SourceDeliveryMarker, "admit_egress", revoke_source_before_egress)
    response = client.get(f"/api/v1/runs/{run_id}/{surface}", headers=headers)

    assert response.status_code == 403, response.text
    assert response.json()["code"] == "source_delivery_right_not_current"
    assert response.headers["cache-control"] == "no-store"
    assert "etag" not in response.headers
    assert '"case_record"' not in response.text


@pytest.mark.parametrize("surface", ["paper", "case-inspection"])
def test_run_paper_enforces_real_s2_source_revocation_at_egress(
    runtime_api_env,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    surface: str,
) -> None:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    client, headers, cell = _run_paper_secure_client(
        runtime_api_env,
        role=PolicyOSRole.ANALYST,
        suffix=f"run-paper-live-source-{surface}",
    )
    container = client.app.state.runtime_container
    context = container.runtime_api_context
    tenant_id = runtime_api_env["tenant_a"]
    cell_id = cell.cell_id
    run_id = f"live-s2-source-{surface}"
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        execute_s2_design_search_operation(
            operation_id=S2_DESIGN_SEARCH_OPERATION_ID,
            search_input=_s2_run_input(),
            store=context.store,
            core_runs_root=context.core_runs_root,
            run_id=run_id,
        )
    context.run_index.refresh(force=True)
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        resolved = RunBoundDesignRecordResolver(
            context.store,
            context.core_runs_root,
        ).resolve(run_id)
    selected_source = resolved.binding.search_ledger_ref
    assert selected_source.manifest_profile_sha256 is not None

    source_scope = AccessScope(
        tenant_id=tenant_id,
        cell_id=cell_id,
        principal_type="user",
        user_sub="user-1",
        roles=frozenset({PolicyOSRole.ANALYST}),
        max_pii_tier=PIIAccessLevel.CRITICAL,
        mfa_verified=True,
    )
    holder_key = Ed25519PrivateKey.generate()
    holder = SourceHolder(
        issuer_id="run-paper-local-test-holder",
        tenant_id="run-paper-source-owner",
        cell_id="archive",
    )
    rights = SourceRightsJournal(
        tmp_path / f"source-rights-{surface}.sqlite",
        holder_keys={holder: holder_key.public_key().public_bytes_raw()},
    )
    now = datetime.now(UTC)
    purpose = "run_paper_review"
    audience = "run_paper_reviewer"
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        selected_source_bytes = context.store.get_bytes(selected_source)
    grant = SourceUseGrant(
        grant_id=f"run-paper-ledger-{surface}",
        source_id="synthetic-s2-search-ledger",
        source_sha256=f"sha256:{sha256(selected_source_bytes).hexdigest()}",
        purpose=purpose,
        audience=audience,
        window=SourceDateWindow(
            start=now.date() - timedelta(days=1),
            end=now.date() + timedelta(days=1),
        ),
        holder=holder,
        recipient=SourceRecipient(
            tenant_id=tenant_id,
            cell_id=cell_id,
            subject=source_scope.user_sub,
        ),
        effects=("store", "release"),
        rights_revision=1,
        legal_profile="synthetic-local-test",
        storage_profile="isolated-test-cas",
        issued_at=now - timedelta(seconds=2),
        effective_at=now - timedelta(seconds=1),
        expires_at=now + timedelta(hours=1),
    )
    grant_event = rights.issue(
        SignedSourceUseGrant(
            grant=grant,
            signature=holder_key.sign(grant.signature_payload()).hex(),
        )
    )
    rights.bind_artifacts(source_scope, grant, (selected_source,))
    context_source = SourceRetirementService(
        cas=context.store,
        rights=rights,
        served_scopes=frozenset({(tenant_id, cell_id)}),
        use_purpose=purpose,
        use_audience=audience,
    )
    client.app.state.source_retirement = context_source

    # A denied initial request would not exercise a change during delivery.
    from polisyos.runtime.http.routes import runs as run_routes

    enrolled: list[str] = []
    prepare = run_routes.prepare_source_delivery

    def record_admission(request, selected_ref, **kwargs):
        marker = prepare(request, selected_ref, **kwargs)
        enrolled.append(selected_ref.kind)
        return marker

    monkeypatch.setattr(run_routes, "prepare_source_delivery", record_admission)
    allowed = client.get(f"/api/v1/runs/{run_id}/{surface}", headers=headers)
    assert allowed.status_code == 200, allowed.text[:480]
    assert selected_source.kind in enrolled
    revoked = SourceUseRevocation(
        grant_id=grant.grant_id,
        grant_event_sha256=grant_event,
        holder=holder,
        rights_revision=2,
        reason="synthetic_source_withdrawn_before_delivery",
        issued_at=datetime.now(UTC),
    )
    signed_revocation = SignedSourceUseRevocation(
        revocation=revoked,
        signature=holder_key.sign(revoked.signature_payload()).hex(),
    )
    native_admit = SourceDeliveryMarker.admit_egress
    revocation_count = 0

    def revoke_before_egress(marker, stack):
        nonlocal revocation_count
        if revocation_count == 0:
            rights.revoke(signed_revocation)
            revocation_count += 1
        return native_admit(marker, stack)

    monkeypatch.setattr(SourceDeliveryMarker, "admit_egress", revoke_before_egress)
    response = client.get(f"/api/v1/runs/{run_id}/{surface}", headers=headers)

    assert revocation_count == 1, (response.status_code, response.text[:480])
    assert response.status_code == 403, response.text
    assert response.json()["code"] == "source_delivery_right_not_current"
    assert response.headers["cache-control"] == "no-store"
    assert "etag" not in response.headers
    assert '"case_record"' not in response.text


def test_opt_in_legacy_run_paper_fixtures_fail_closed_without_case_binding(
    runtime_api_env,
    tmp_path: Path,
) -> None:
    assert "run_paper_empty_run_id" not in runtime_api_env
    assert "run_paper_growth_run_id" not in runtime_api_env

    envs = []
    catalog_source_selection = build_isolated_candidate_catalog(tmp_path)
    try:
        for name in ("first", "second"):
            envs.append(
                build_runtime_api_env(
                    tmp_path / name,
                    include_run_paper_fixtures=True,
                    include_test_client=True,
                    app_kwargs={"catalog_source_selection": catalog_source_selection},
                )
            )

        for metadata_key in ("run_paper_empty_run_id", "run_paper_growth_run_id"):
            response_bytes = []
            for env in envs:
                run_id = env[metadata_key]
                response = env["client"].get(f"/api/v1/runs/{run_id}/paper")
                assert response.status_code == 409, response.text
                assert response.json()["code"] == "run_paper_source_invalid"
                assert "exactly one run-bound DesignRecord binding" in response.json()["detail"]
                response_bytes.append(response.content)
            assert [json.loads(value)["code"] for value in response_bytes] == [
                "run_paper_source_invalid",
                "run_paper_source_invalid",
            ]
    finally:
        for env in envs:
            close_runtime_api_env(env)


def test_corrupt_manifest_bytes_fail_paper_and_stage_trace_resolution_closed(
    runtime_api_env,
) -> None:
    client = runtime_api_env["client"]
    run_id = _install_http_bound_case_run(runtime_api_env, suffix="corrupt_manifest")
    initial = client.get(f"/api/v1/runs/{run_id}/paper")
    assert initial.status_code == 200
    manifest_id = initial.json()["replay_pins"]["manifest_artifact_id"]
    digest = manifest_id.removeprefix("sha256:")
    blob = (
        Path(runtime_api_env["cas_root"])
        / "artifacts"
        / "sha256"
        / digest[:2]
        / digest[2:4]
        / f"{digest}.blob"
    )
    blob.write_bytes(blob.read_bytes() + b"\n")

    invalid = client.get(f"/api/v1/runs/{run_id}/paper")
    assert invalid.status_code == 409
    assert invalid.json()["code"] == "run_paper_source_invalid"

    context = client.app.state.runtime_container.runtime_api_context
    resolver = RunPaperProjectionService(
        store=context.store,
        core_runs_root=context.core_runs_root,
        tenant_id=runtime_api_env["tenant_a"],
    )
    assert resolver.resolve(run_id) is None


def test_run_bound_case_resolver_uses_only_the_unique_terminal_trace_binding(
    tmp_path: Path,
) -> None:
    store, core_runs_root, persisted, manifest_ref = _build_bound_case_run(tmp_path)

    resolved = RunBoundDesignRecordResolver(store, core_runs_root).resolve("R_bound-case")

    assert resolved.terminal_source.manifest_ref == manifest_ref
    assert resolved.binding_ref == persisted.binding_ref
    assert resolved.binding == persisted.binding
    assert resolved.design_record.record_id == persisted.binding.design_record_record_id
    assert resolved.search_ledger.ledger_id == persisted.binding.search_ledger_id
    assert resolved.search_ledger.case_id == persisted.binding.case_id


def test_run_bound_case_resolver_rejects_missing_candidate_artifact_from_saved_ledger(
    tmp_path: Path,
) -> None:
    from polisyos.core.artifacts import read_core_json_artifact
    from polisyos.pdc import SearchLedger

    store, core_runs_root, persisted, _manifest_ref = _build_bound_case_run(tmp_path)
    ledger = SearchLedger.model_validate(
        read_core_json_artifact(store, persisted.search_ledger_ref).value
    )
    assert ledger.candidate_artifacts_persisted is True
    assert ledger.candidate_trace
    candidate_ref = ledger.candidate_trace[0].candidate_artifact_ref
    assert candidate_ref is not None

    class _UnavailableCandidateArtifactStore:
        def __getattr__(self, name: str) -> Any:
            return getattr(store, name)

        def get_bytes(self, artifact_ref: CoreArtifactRef) -> bytes:
            if artifact_ref.artifact_id == candidate_ref.artifact_id:
                raise FileNotFoundError("candidate_artifact_missing")
            return store.get_bytes(artifact_ref)

    unavailable_candidate_store = _UnavailableCandidateArtifactStore()

    with pytest.raises(RunPaperSourceError, match="candidate_artifact_missing"):
        RunBoundDesignRecordResolver(unavailable_candidate_store, core_runs_root).resolve(
            "R_bound-case"
        )


def test_run_bound_case_resolver_hashes_the_exact_manifest_bytes_it_parses(
    tmp_path: Path,
) -> None:
    store, core_runs_root, _persisted, manifest_ref = _build_bound_case_run(tmp_path)
    original = store.get_bytes(manifest_ref.artifact_id)
    alternate_payload = from_canonical_bytes(original)
    assert isinstance(alternate_payload, dict)
    alternate_payload["status"] = "alternate-valid-manifest"
    alternate = to_canonical_bytes(alternate_payload)
    assert alternate != original
    substituting_store = _SubstitutingArtifactBytesStore(
        store,
        target=manifest_ref,
        replacement=alternate,
    )

    with pytest.raises(RunPaperSourceError, match="manifest"):
        RunBoundDesignRecordResolver(substituting_store, core_runs_root).resolve("R_bound-case")

    assert substituting_store.target_reads == 1


def test_run_bound_case_resolver_rejects_an_outside_trace_symlink(
    tmp_path: Path,
) -> None:
    store, core_runs_root, _persisted, _manifest_ref = _build_bound_case_run(tmp_path)
    trace_path = core_runs_root / "R_bound-case" / "trace.jsonl"
    outside_trace = tmp_path / "outside-trace.jsonl"
    outside_trace.write_bytes(trace_path.read_bytes())
    trace_path.unlink()
    trace_path.symlink_to(outside_trace)

    with pytest.raises(RunPaperSourceError, match="trace"):
        RunBoundDesignRecordResolver(store, core_runs_root).resolve("R_bound-case")


def test_run_bound_case_resolver_rejects_a_swapped_outside_run_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, core_runs_root, _persisted, _manifest_ref = _build_bound_case_run(tmp_path)
    run_id = "R_bound-case"
    run_dir = core_runs_root / run_id
    held_run_dir = tmp_path / "held-run"
    outside_run_dir = tmp_path / "outside-run"
    outside_run_dir.mkdir()
    (outside_run_dir / "trace.jsonl").write_bytes((run_dir / "trace.jsonl").read_bytes())
    real_open = os.open
    swapped = False

    def _swap_before_run_directory_open(path, flags, mode=0o777, *, dir_fd=None):
        nonlocal swapped
        direct_run_open = dir_fd is None and Path(path) == run_dir
        descriptor_child_open = dir_fd is not None and path == run_id
        if not swapped and (direct_run_open or descriptor_child_open):
            run_dir.rename(held_run_dir)
            run_dir.symlink_to(outside_run_dir, target_is_directory=True)
            swapped = True
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", _swap_before_run_directory_open)

    with pytest.raises(RunPaperSourceError, match="trace"):
        RunBoundDesignRecordResolver(store, core_runs_root).resolve(run_id)

    assert swapped is True


def test_run_bound_case_resolver_rejects_every_intermediate_terminal_fact(
    tmp_path: Path,
) -> None:
    store, core_runs_root, _persisted, _manifest_ref = _build_bound_case_run(tmp_path)
    trace_path = core_runs_root / "R_bound-case" / "trace.jsonl"
    records = [json.loads(line) for line in trace_path.read_text(encoding="utf-8").splitlines()]
    intermediate = deepcopy(records[0])
    intermediate["phase"] = "pdc.gy"
    intermediate["event"] = "INTERMEDIATE_TERMINAL_FACT"
    intermediate["run_terminality"] = "terminal"
    trace_path.write_text(
        "".join(
            json.dumps(record, sort_keys=True) + "\n"
            for record in [records[0], intermediate, *records[1:]]
        ),
        encoding="utf-8",
    )

    with pytest.raises(RunPaperSourceError, match="terminal"):
        RunBoundDesignRecordResolver(store, core_runs_root).resolve("R_bound-case")


@pytest.mark.parametrize(
    ("field", "substituted"),
    [
        ("run_id", "R_other"),
        ("tenant_id", "tenant-other"),
        ("cell_id", "cell-other"),
    ],
)
def test_run_bound_case_resolver_rejects_owner_substitution_with_constant_record_hash(
    tmp_path: Path,
    field: str,
    substituted: str,
) -> None:
    run_id = "R_binding-owner"
    tenant_id = "tenant-bound"
    cell_id = "cell-bound"
    store = FileSystemCAS(tmp_path / "cas")
    search_run = run_s2_shadow_design_loop(_s2_run_input())
    persisted = persist_s2_design_search_run(
        search_run,
        store=store,
        run_id=run_id,
        tenant_id=tenant_id,
        cell_id=cell_id,
    )
    substituted_binding = persisted.binding.model_copy(update={field: substituted})
    substituted_binding_ref = _put_binding_payload(
        store,
        substituted_binding.model_dump(mode="json"),
    )
    registry_bundle = build_default_registry_bundle(store).bundle_ref
    core_runs_root = tmp_path / "core-runs"
    context = RunContext.start(
        store,
        registry_bundle,
        run_dir=core_runs_root / run_id,
        run_id=run_id,
        tenant_id=tenant_id,
        cell_id=cell_id,
    )
    context.add_output(persisted.design_record_ref)
    context.add_output(persisted.search_ledger_ref)
    context.add_output(substituted_binding_ref)
    context.finalize()

    with pytest.raises(RunPaperSourceError, match="owner identity"):
        RunBoundDesignRecordResolver(store, core_runs_root).resolve(run_id)


@pytest.mark.parametrize(
    ("field", "substituted"),
    [("case_id", "case-other"), ("ledger_id", "ledger-other")],
)
def test_run_bound_case_resolver_rejects_verified_ledger_identity_substitution(
    tmp_path: Path,
    field: str,
    substituted: str,
) -> None:
    run_id = "R_binding-ledger"
    store = FileSystemCAS(tmp_path / "cas")
    search_run = run_s2_shadow_design_loop(_s2_run_input())
    persisted = persist_s2_design_search_run(
        search_run,
        store=store,
        run_id=run_id,
        tenant_id="tenant-bound",
        cell_id="cell-bound",
    )
    producer = persisted.binding.producer
    substituted_ledger = search_run.search_ledger.model_copy(update={field: substituted})
    substituted_ledger_ref = store.put_json(
        substituted_ledger.model_dump(mode="json"),
        PutOptions(
            kind="policyos.layer2_s2.search_ledger",
            media_type="application/json",
            schema=SchemaInfo(
                name="policyos.layer2_s2.search_ledger",
                version="policyos.policy_design_case.layer2_s2_design_search.v1",
            ),
            producer=producer,
        ),
        canon_spec=CanonSpec(forbid_floats=False),
    )
    substituted_binding = persisted.binding.model_copy(
        update={
            "search_ledger_ref": substituted_ledger_ref,
            "search_ledger_content_digest": str(substituted_ledger_ref.artifact_id),
        }
    )
    substituted_binding_ref = _put_binding_payload(
        store,
        substituted_binding.model_dump(mode="json"),
    )
    registry_bundle = build_default_registry_bundle(store).bundle_ref
    core_runs_root = tmp_path / "core-runs"
    context = RunContext.start(
        store,
        registry_bundle,
        run_dir=core_runs_root / run_id,
        run_id=run_id,
        tenant_id="tenant-bound",
        cell_id="cell-bound",
    )
    context.add_output(persisted.design_record_ref)
    context.add_output(substituted_ledger_ref)
    context.add_output(substituted_binding_ref)
    context.finalize()

    with pytest.raises(RunPaperSourceError, match="SearchLedger"):
        RunBoundDesignRecordResolver(store, core_runs_root).resolve(run_id)


def test_run_bound_case_resolver_rejects_a_cas_decoy_not_named_by_terminal_manifest(
    tmp_path: Path,
) -> None:
    store, core_runs_root, _persisted, _manifest_ref = _build_bound_case_run(
        tmp_path,
        include_binding_output=False,
    )

    with pytest.raises(RunPaperSourceError, match="binding"):
        RunBoundDesignRecordResolver(store, core_runs_root).resolve("R_bound-case")


@pytest.mark.parametrize("role", ["manifest", "binding", "design_record", "search_ledger"])
@pytest.mark.parametrize("fault", ["verify", "bytes", "kind", "media", "schema", "producer"])
def test_run_bound_case_resolver_rejects_every_cas_role_falsifier(
    tmp_path: Path,
    role: str,
    fault: str,
) -> None:
    store, core_runs_root, persisted, manifest_ref = _build_bound_case_run(tmp_path)
    targets = {
        "manifest": manifest_ref,
        "binding": persisted.binding_ref,
        "design_record": persisted.design_record_ref,
        "search_ledger": persisted.search_ledger_ref,
    }
    target = targets[role]
    if role == "search_ledger" and fault == "bytes":
        # The canonical ledger reader selects the exact manifest profile before
        # reading bytes. Fault that view, preserving all four identity fields.
        target = artifact_ref_for_manifest(store.get_manifest(target))
    faulting_store = _FaultingArtifactStore(store, target=target, fault=fault)
    resolver = RunBoundDesignRecordResolver(faulting_store, core_runs_root)
    if role == "search_ledger" and fault == "bytes":
        with pytest.raises(CanonicalProfileRefusalError) as refusal:
            resolver.resolve("R_bound-case")
        assert refusal.value.code == "canon_profile_selected_payload_identity_mismatch"
        assert faulting_store.substituted_payloads == 1
    elif role == "manifest" and fault in {"kind", "media", "schema", "producer"}:
        # The terminal manifest is checked against the selected raw profile before
        # the case resolver can inspect the remaining roles.
        with pytest.raises(CanonicalProfileRefusalError) as refusal:
            resolver.resolve("R_bound-case")
        assert refusal.value.code == "canon_profile_selected_manifest_changed"
    else:
        with pytest.raises(RunPaperSourceError):
            resolver.resolve("R_bound-case")


def test_run_bound_case_resolver_rejects_missing_and_duplicate_terminal_closure(
    tmp_path: Path,
) -> None:
    store, core_runs_root, _persisted, _manifest_ref = _build_bound_case_run(tmp_path)
    trace_path = core_runs_root / "R_bound-case" / "trace.jsonl"
    lines = trace_path.read_text(encoding="utf-8").splitlines()
    terminal = lines[-1]
    trace_path.write_text("\n".join(lines[:-1]) + "\n", encoding="utf-8")
    with pytest.raises(RunPaperSourceError, match="terminal"):
        RunBoundDesignRecordResolver(store, core_runs_root).resolve("R_bound-case")

    trace_path.write_text("\n".join([*lines, terminal]) + "\n", encoding="utf-8")
    with pytest.raises(RunPaperSourceError, match="terminal"):
        RunBoundDesignRecordResolver(store, core_runs_root).resolve("R_bound-case")


@pytest.mark.parametrize(
    "mutation",
    ["missing_start", "owner_mismatch", "event_before_start", "conflicting_terminal"],
)
def test_run_bound_case_resolver_rejects_trace_owner_and_conflict_set(
    tmp_path: Path,
    mutation: str,
) -> None:
    store, core_runs_root, _persisted, _manifest_ref = _build_bound_case_run(tmp_path)
    trace_path = core_runs_root / "R_bound-case" / "trace.jsonl"
    records = [json.loads(line) for line in trace_path.read_text(encoding="utf-8").splitlines()]
    if mutation == "missing_start":
        records = records[1:]
    elif mutation == "owner_mismatch":
        records[0]["tenant_id"] = "tenant-other"
    elif mutation == "event_before_start":
        records[0], records[1] = records[1], records[0]
    else:
        conflicting = deepcopy(records[-1])
        conflicting["refs"]["outputs"][0]["artifact_id"] = "sha256:" + "0" * 64
        records.append(conflicting)
    trace_path.write_text(
        "".join(json.dumps(record, sort_keys=True) + "\n" for record in records),
        encoding="utf-8",
    )

    with pytest.raises(RunPaperSourceError):
        RunBoundDesignRecordResolver(store, core_runs_root).resolve("R_bound-case")


def test_authority_abstaining_case_rejects_nonreceipt_in_the_wrong_role(
    tmp_path: Path,
) -> None:
    store, core_runs_root, _persisted, _manifest_ref = _build_bound_case_run(tmp_path)
    packet = RunPaperProjectionService(
        store=store,
        core_runs_root=core_runs_root,
        tenant_id="tenant-bound",
    ).get("R_bound-case")
    assert isinstance(packet.case_record, AuthorityAbstainingRunPaperCase)
    assert packet.case_record.authority_projection == "abstained"
    assert packet.case_record.grounding_nonreceipt.missing_authority == (
        "generation_cycle_grounding_authority"
    )
    assert packet.case_record.admission_nonreceipt.missing_authority == (
        "hypothesis_ledger_admission_authority"
    )
    assert packet.case_record.promotion_nonreceipt.missing_authority == (
        "layer3_g4_promotion_authority"
    )

    payload = packet.case_record.model_dump(mode="python")
    payload["grounding_nonreceipt"] = payload["admission_nonreceipt"]
    with pytest.raises(ValidationError, match="grounding"):
        AuthorityAbstainingRunPaperCase.model_validate(payload)


def test_openapi_exposes_strict_run_paper_union(runtime_api_env) -> None:
    schema = runtime_api_env["client"].get("/openapi.json").json()

    operation = schema["paths"]["/api/v1/runs/{run_id}/paper"]["get"]
    assert operation["operationId"] == "get_run_paper"
    response_schema = operation["responses"]["200"]["content"]["application/json"]["schema"]
    packet_name = response_schema["$ref"].rsplit("/", 1)[-1]
    case_schema = schema["components"]["schemas"][packet_name]["properties"]["case_record"]
    assert case_schema["discriminator"]["propertyName"] == "availability"
    assert case_schema["discriminator"]["mapping"] == {
        "available": "#/components/schemas/AvailableRunPaperCase",
        "record_available_authority_abstaining": "#/components/schemas/AuthorityAbstainingRunPaperCase",
        "candidate_capacity": "#/components/schemas/CapacityCandidateRunPaperCase",
        "artifact_missing": "#/components/schemas/UnavailableRunPaperCase",
    }
    assert {arm["$ref"] for arm in case_schema["oneOf"]} == set(
        case_schema["discriminator"]["mapping"].values()
    )
    for arm in case_schema["oneOf"]:
        arm_name = arm["$ref"].rsplit("/", 1)[-1]
        assert schema["components"]["schemas"][arm_name]["additionalProperties"] is False
