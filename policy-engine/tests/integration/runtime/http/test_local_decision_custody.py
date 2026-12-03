"""Exercise signed local custody assignments through production and fresh Runtime reads."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from polisyos.core.artifacts import (
    ArtifactRef,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
    read_core_json_artifact,
)
from polisyos.core.artifacts.manifest import ArtifactTenantContextInfo, ProducerInfo, SchemaInfo
from polisyos.core.artifacts.signing import Ed25519Signer, KeyPair
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.contracts.decision_validity import (
    DecisionTriggerRecord,
    DecisionTriggerType,
    DecisionValidityStatus,
)
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.run.context import RunContext
from polisyos.core.security import (
    AccessScope,
    reset_current_access_scope,
    set_current_access_scope,
    tenant_scope,
)
from polisyos.core.security.cell import CellSpec
from polisyos.core.security.identity import PolicyOSRole
from polisyos.ir.governance.policy_spec import PolicySpec
from polisyos.ir.governance.problem_frame import ConstraintSpec, ProblemFrame
from polisyos.ir.model_layer.model_spec import ModelSpec
from polisyos.ir.trinity import TrinityBundle
from polisyos.ir.trinity.loaders import persist_trinity_bundle_artifact
from polisyos.runtime.http.authorization import DeploymentPrincipalGrantResolver
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.services.temporary_artifact_grants import (
    ArtifactGrantRecipient,
    LocalArtifactGrantStore,
    TemporaryArtifactGrant,
)
from polisyos.runtime.quality.substrate_registry import CatalogServingSourceSelection
from polisyos.scientist.nodes.builtins.decide.build_decision_packet import BuildDecisionPacketNode
from polisyos.scientist.nodes.builtins.governance.run_governance import RunGovernanceNode
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_DECISION_PACKET_REF,
    INPUT_DECISION_CUSTODY_ASSIGNMENT_REF,
    INPUT_REGISTRY_BUNDLE_REF,
    INPUT_TRINITY_BUNDLE_REF,
)
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.executor import WorkflowExecutor
from polisyos.scientist.orchestration.engine.registry import NodeRegistry
from polisyos.scientist.orchestration.engine.state import ExperimentState
from polisyos.scientist.orchestration.workflows.policy_design import policy_design_workflow_spec
from polisyos.scientist.validation.decision_validity import DecisionValidityService
from polisyos.scientist.validation.local_decision_custody import (
    LOCAL_DECISION_CUSTODY_ASSIGNMENT_KIND,
    LOCAL_DECISION_CUSTODY_ASSIGNMENT_SCHEMA,
    LOCAL_DECISION_CUSTODY_PROFILE_ENV,
    LocalDecisionCustodyAssignment,
)
from tests._helpers import runtime_http as _runtime_http
from tests._helpers.runtime_http import _finalize_fixture_run
from tests.unit.runtime.http.test_runtime_api_authz import (
    _AllowOPA,
    _build_secure_client,
    _claims,
    _fixture_bearer,
)
from tests.unit.runtime.http.test_temporary_artifact_grants import _LocalPolicy
from tests.unit.scientist.nodes.builtins.decide.test_phase5_decision_packet_preflight import (
    _passing_judge_verdict,
)

if TYPE_CHECKING:
    import pytest
    from fastapi.testclient import TestClient
    from httpx import Response

    from polisyos.scientist.orchestration.engine.executor import WorkflowExecutionResult

_ISSUER = "fixture-decision-appointment-authority"
_SUBJECT = "programme_17"
_RULE_VERSION = "synthetic-history-rule-v1"
_DISCLOSURE_RULE = "local-fixture-custody-receipt-disclosure-v1"

runtime_api_env = _runtime_http.runtime_api_env
runtime_http_cache_isolation = _runtime_http.runtime_http_cache_isolation


def _produce(
    cas_root: Path,
    assignment: LocalDecisionCustodyAssignment,
    signer: Ed25519Signer,
    *,
    counter: float,
    execution_profile: str = "dev",
) -> tuple[WorkflowExecutionResult, ArtifactRef]:
    """Issue one assignment and run the native governance and packet workflow nodes."""
    tenant, cell = assignment.tenant_id, assignment.cell_id
    scope = AccessScope.for_service(
        tenant_id=tenant, cell_id=cell, spiffe_id=f"spiffe://fixture.invalid/{tenant}/science"
    )
    token = set_current_access_scope(scope)
    try:
        with tenant_scope(None, tenant_id=tenant, cell_id=cell):
            store = FileSystemCAS(cas_root, tenant_id=tenant, cell_id=cell)
            signed_ref = store.put_json(
                assignment.model_dump(mode="json"),
                PutOptions(
                    kind=LOCAL_DECISION_CUSTODY_ASSIGNMENT_KIND,
                    media_type="application/json",
                    schema=SchemaInfo(name=LOCAL_DECISION_CUSTODY_ASSIGNMENT_SCHEMA, version="1.0"),
                ),
                return_selected_profile=True,
            )
            store.sign_artifact(signed_ref, signer, signer_identity=_ISSUER)
            trinity = persist_trinity_bundle_artifact(
                ensure_ir_artifact_store(store),
                _policy_bundle(),
                tenant_context=ArtifactTenantContextInfo(tenant_id=tenant, cell_id=cell),
            )
            registry_bundle = build_default_registry_bundle(
                store, return_selected_profile=True
            ).bundle_ref
            run = RunContext.start(
                store=store,
                registry_bundle=registry_bundle,
                run_dir=cas_root / "runs" / assignment.run_id,
                run_id=assignment.run_id,
                tenant_id=tenant,
                cell_id=cell,
                access_scope=scope,
            )
            run.update_manifest(execution_profile=execution_profile)
            context = ExecutionContext(store=store, run=run, logger=logging.getLogger(__name__))
            registry = NodeRegistry()
            registry.register(RunGovernanceNode())
            registry.register(BuildDecisionPacketNode())
            full_spec = policy_design_workflow_spec()
            nodes = {node.alias: node for node in full_spec.nodes}
            workflow = full_spec.model_copy(
                update={
                    "nodes": [
                        nodes["run_governance"].model_copy(update={"depends_on": []}),
                        nodes["build_decision_packet"].model_copy(
                            update={"depends_on": ["run_governance"]}
                        ),
                    ],
                    "required_binds": ["run_id"],
                }
            )
            judge = _passing_judge_verdict()
            judge["per_judge"]["structural"]["metrics"] = {"fixture_counter": counter}
            state = ExperimentState(
                run_id=assignment.run_id,
                inputs={
                    INPUT_REGISTRY_BUNDLE_REF: registry_bundle,
                    INPUT_TRINITY_BUNDLE_REF: ArtifactRef.model_validate(
                        trinity.model_dump(mode="json")
                    ),
                    INPUT_DECISION_CUSTODY_ASSIGNMENT_REF: signed_ref,
                },
                params={
                    "judge_verdict": judge,
                    "target_context": {"fixture_revision": assignment.revision},
                },
            )
            return WorkflowExecutor(context, registry).execute(workflow, state), signed_ref
    finally:
        reset_current_access_scope(token)


def _policy_bundle() -> TrinityBundle:
    return TrinityBundle(
        problem_frame=ProblemFrame(
            problem_id="local_decision_custody_problem",
            domain="social",
            hard_constraints=[
                ConstraintSpec(constraint_id="fixture_budget", value=1, slot_id="budget")
            ],
        ),
        policy_spec=PolicySpec(policy_id="local_history_fixture_policy"),
        model_spec=ModelSpec(
            model_id="local_decision_custody_model",
            data_snapshot_ref="sha256:" + "0" * 64,
        ),
    )


def _selected_packet(result: WorkflowExecutionResult) -> ArtifactRef:
    assert [node.status for node in result.report.nodes] == ["ok", "ok"], result.report
    selected = ArtifactRef.model_validate(
        result.state.artifacts_index[ARTIFACT_DECISION_PACKET_REF].model_dump(mode="json")
    )
    assert selected.manifest_profile_sha256
    return selected


def _history_get(
    client: TestClient, run_id: str, headers: dict[str, str], **kwargs: Any
) -> dict[str, Any]:
    reply = client.get(
        f"/api/v1/control/runs/{run_id}/decision-validity", headers=headers, **kwargs
    )
    return {
        "status_code": reply.status_code,
        "projection_hash": reply.headers.get("x-policyos-export-projection-hash"),
        "payload": reply.json(),
    }


def _history_headers(tenant: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {_fixture_bearer(f'custody-reader-{tenant}')}",
        "X-Tenant-ID": tenant,
    }


def _install_reader_claims(provider: Any, *, tenants: tuple[str, str], cell_id: str) -> None:
    for tenant in tenants:
        provider.put_claim(
            _fixture_bearer(f"custody-reader-{tenant}"),
            _claims(
                tenant_id=tenant,
                cell_id=cell_id,
                jti=f"custody-reader-{tenant}",
                roles=frozenset({PolicyOSRole.ADMIN}),
            ),
        )


def _read_fresh(config_path: Path, output_path: Path) -> None:
    config = json.loads(config_path.read_text(encoding="utf-8"))
    tenant_a, tenant_b = config["tenants"]
    cas_root = Path(config["cas_root"])
    app_fixture = {"cas_root": cas_root, "tenant_a": tenant_a, "tenant_b": tenant_b}
    client, cell, provider = _build_secure_client(
        app_fixture,
        opa_client=_AllowOPA(),
        claims_by_token={},
        repo_root=Path(config["repo_root"]),
        catalog_source_selection=CatalogServingSourceSelection.model_validate(
            config["catalog_source_selection"]
        ),
        cell_spec=CellSpec.model_validate(config["cell"]),
    )
    _install_reader_claims(provider, tenants=(tenant_a, tenant_b), cell_id=cell.cell_id)
    with client:
        results = {
            "reader_pid": os.getpid(),
            "old": _history_get(client, config["old_run"], _history_headers(tenant_a)),
            "new": _history_get(client, config["new_run"], _history_headers(tenant_a)),
            "other": _history_get(client, config["other_run"], _history_headers(tenant_b)),
            "cross_tenant": _history_get(client, config["old_run"], _history_headers(tenant_b)),
            "old_projection_replay": _history_get(
                client,
                config["old_run"],
                _history_headers(tenant_a),
                params={"export_projection_hash": config["old_projection"]},
            ),
        }
    ref = ArtifactRef.model_validate(config["old_packet_ref"])
    with tenant_scope(None, tenant_id=tenant_a, cell_id=cell.cell_id):
        reader = FileSystemCAS(cas_root, tenant_id=tenant_a, cell_id=cell.cell_id)
        results["old_packet_sha256"] = hashlib.sha256(reader.get_bytes(ref)).hexdigest()
    output_path.write_text(json.dumps(results, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _derive_disclosure_receipt(
    cas_root: Path,
    *,
    tenant_id: str,
    cell_id: str,
    signer: Ed25519Signer,
    packet: ArtifactRef,
    history: dict[str, Any],
) -> tuple[ArtifactRef, bytes]:
    """Persist a local custodian's limited attestation of actual history facts."""
    kind = "surface.local_custody_history_receipt"
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        store = FileSystemCAS(cas_root, tenant_id=tenant_id, cell_id=cell_id)
        registry = build_default_registry_bundle(store, return_selected_profile=True)
        ref = store.put_json(
            {
                "decision_packet_ref": packet.model_dump(mode="json"),
                "history_status": history["payload"]["status"],
                "source_projection_hash": history["projection_hash"],
                "source_run_id": history["payload"]["run_id"],
                "authority_result": "authority",
                "legacy_path_disposition": "authority_path",
                "authority_boundary": {
                    "boundary_id": "boundary://local-fixture/custody-history-receipt",
                    "source_authority": _ISSUER,
                    "posture": "authority",
                    "authoritative_for": ["runtime_closeout_authority"],
                    "may_not_use_for": ["publication", "decision_authority", "scorecard_authority"],
                    "rule_version_refs": [_DISCLOSURE_RULE],
                },
            },
            PutOptions(
                kind=kind,
                media_type="application/json",
                schema=SchemaInfo(name=kind, version="1.0"),
                producer=ProducerInfo(component="local-fixture-custody-receipt", version="1.0"),
                inputs=[input_ref_from_artifact_ref(packet, role="historical_decision_packet")],
            ),
            return_selected_profile=True,
        )
        store.sign_artifact(ref, signer, signer_identity=_ISSUER)
        run = RunContext.start(
            store=store,
            registry_bundle=registry.bundle_ref,
            run_id="R_local_custody_disclosure_receipt",
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        run.add_output(ref)
        _finalize_fixture_run(run, tenant_id=tenant_id, cell_id=cell_id, status="completed")
        return ref, store.get_bytes(ref)


def _read_for_independent_purposes(
    runtime_env: dict[str, Any],
    cell: CellSpec,
    journal: LocalArtifactGrantStore,
    native_packet: ArtifactRef,
    disclosure_receipt: ArtifactRef,
    receipt_bytes: bytes,
) -> dict[str, Any]:
    """Prove that an exact receipt still needs a separately appointed purpose."""
    tenant_id = runtime_env["tenant_a"]
    client, _, provider = _build_secure_client(
        runtime_env, opa_client=_LocalPolicy(), claims_by_token={}, cell_spec=cell
    )
    claims = _claims(
        tenant_id=tenant_id, cell_id=cell.cell_id, jti="custody-receipt-reader", roles=frozenset()
    )
    bearer = _fixture_bearer("custody-receipt-reader")
    provider.put_claim(bearer, claims)
    recipient = ArtifactGrantRecipient(
        issuer=claims.iss,
        audience=claims.aud,
        subject=claims.sub,
        tenant_id=tenant_id,
        cell_id=cell.cell_id,
    )
    client.app.state.runtime_deployment_principal_grants = DeploymentPrincipalGrantResolver(
        [
            (
                (claims.iss, claims.aud, claims.sub, tenant_id, cell.cell_id),
                (RuntimePermission.ARTIFACTS_TEMPORARY_READ,),
            )
        ]
    )
    now = datetime.now(UTC)

    def issue(grant_id: str, purpose: str, ref: ArtifactRef) -> None:
        journal.issue(
            TemporaryArtifactGrant(
                grant_id=grant_id,
                recipient=recipient,
                artifact_ref=ref,
                purpose=purpose,
                issued_at=now - timedelta(seconds=1),
                expires_at=now + timedelta(minutes=5),
                issued_by=_ISSUER,
                appointment_ref=f"local-fixture-custody-appointment:{grant_id}",
            )
        )

    def read(route: str, grant: str, purpose: str, ref: ArtifactRef) -> Response:
        return client.get(
            f"/api/v1/artifacts/{ref.artifact_id}/{route}",
            params={"manifest_profile_sha256": ref.manifest_profile_sha256},
            headers={
                "Authorization": f"Bearer {bearer}",
                "X-Tenant-ID": tenant_id,
                "Accept": "application/json",
                "X-PolicyOS-Artifact-Grant": grant,
                "X-PolicyOS-Artifact-Purpose": purpose,
            },
        )

    issue("native-history", "historical_custody_review", native_packet)
    issue("historical-review", "historical_custody_review", disclosure_receipt)
    assert disclosure_receipt.manifest_profile_sha256 is not None
    profile_query = quote(disclosure_receipt.manifest_profile_sha256, safe="")
    selected_url = f"/api/v1/artifacts/{disclosure_receipt.artifact_id}?manifest_profile_sha256={profile_query}"
    routes = ("content", "download")
    witness: dict[str, Any] = {}
    with client:
        for route in routes:
            native = read(route, "native-history", "historical_custody_review", native_packet)
            assert native.status_code == 409, native.json()
            problem = native.json()
            assert problem["code"] == "authority_surface_admission_blocked"
            approved = read(
                route, "historical-review", "historical_custody_review", disclosure_receipt
            )
            denied = read(
                route, "historical-review", "independent_receipt_review", disclosure_receipt
            )
            assert approved.status_code == 200 and approved.content == receipt_bytes, approved.text
            assert approved.links["self"]["url"] == selected_url
            assert denied.status_code == 403, denied.text
            assert denied.json()["code"] == "temporary_artifact_grant_denied"
            witness[route] = {
                "native_packet_status": native.status_code,
                "native_packet_reason": problem["extensions"]["authority_surface_decision"][
                    "reason"
                ],
                "original_purpose_status": approved.status_code,
                "independent_purpose_before_appointment_status": denied.status_code,
            }
        issue("independent-review", "independent_receipt_review", disclosure_receipt)
        for route in routes:
            opened = read(
                route, "independent-review", "independent_receipt_review", disclosure_receipt
            )
            assert opened.status_code == 200 and opened.content == receipt_bytes, opened.text
            assert opened.links["self"]["url"] == selected_url
            witness[route]["independent_purpose_status"] = opened.status_code
            witness[route]["both_purposes_sha256"] = hashlib.sha256(opened.content).hexdigest()
    return witness


def test_local_decision_history_reopens_verified_revisions(
    tmp_path: Path, runtime_api_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A signed revision links exact packets across runs without extending authority."""
    owner_key = KeyPair.generate()
    signer = Ed25519Signer.from_pem(owner_key.private_pem())
    client, cell, provider = _build_secure_client(
        runtime_api_env, opa_client=_AllowOPA(), claims_by_token={}
    )
    tenant_a, tenant_b = runtime_api_env["tenant_a"], runtime_api_env["tenant_b"]
    _install_reader_claims(provider, tenants=(tenant_a, tenant_b), cell_id=cell.cell_id)
    cas_root = runtime_api_env["cas_root"]
    profile_path = tmp_path / "local-decision-custody-profile.json"
    profile_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "execution_profile": "dev",
                "assigning_system": _ISSUER,
                "trusted_public_key_pem": owner_key.public_pem().decode("ascii"),
                "allowed_scopes": [[tenant_a, cell.cell_id], [tenant_b, cell.cell_id]],
                "rule_version": _RULE_VERSION,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv(LOCAL_DECISION_CUSTODY_PROFILE_ENV, str(profile_path))
    now = datetime.now(UTC).replace(microsecond=0)
    initial = LocalDecisionCustodyAssignment(
        assigning_system=_ISSUER,
        local_subject_id=_SUBJECT,
        tenant_id=tenant_a,
        cell_id=cell.cell_id,
        run_id="R_local_custody_initial",
        rule_version=_RULE_VERSION,
        revision=1,
        issued_at=now - timedelta(minutes=4),
        effective_at=now - timedelta(minutes=3),
        reason="initial",
    )
    first, first_assignment = _produce(cas_root, initial, signer, counter=1.0)
    old_ref = _selected_packet(first)
    with tenant_scope(None, tenant_id=tenant_a, cell_id=cell.cell_id):
        store = FileSystemCAS(cas_root, tenant_id=tenant_a, cell_id=cell.cell_id)
        old_bytes = store.get_bytes(old_ref)
        old_packet = read_core_json_artifact(store, old_ref).value
        assert (
            ArtifactRef.model_validate(
                old_packet["decision_validity_envelope"]["custody_assignment_ref"]
            )
            == first_assignment
        )
    with client:
        previous = _history_get(client, initial.run_id, _history_headers(tenant_a))
    assert previous["status_code"] == 200, previous
    assert previous["payload"]["superseded_by_ref"] is None
    assert previous["projection_hash"]

    revised = initial.model_copy(
        update={
            "run_id": "R_local_custody_revised",
            "revision": 2,
            "predecessor_packet_ref": old_ref,
            "issued_at": now - timedelta(minutes=2),
            "effective_at": now - timedelta(minutes=1),
            "reason": "effective date corrected by the assigning system",
        }
    )
    second, second_assignment = _produce(cas_root, revised, signer, counter=2.0)
    new_ref = _selected_packet(second)
    with tenant_scope(None, tenant_id=tenant_a, cell_id=cell.cell_id):
        store = FileSystemCAS(cas_root, tenant_id=tenant_a, cell_id=cell.cell_id)
        new_packet = read_core_json_artifact(store, new_ref).value
        assert (
            old_packet["decision_validity_envelope"]["policy_fingerprint"]
            != new_packet["decision_validity_envelope"]["policy_fingerprint"]
        )
        assert any(
            row.artifact_id == second_assignment.artifact_id
            and row.manifest_profile_sha256 == second_assignment.manifest_profile_sha256
            for row in store.get_manifest(new_ref).inputs
        )

    other = initial.model_copy(update={"run_id": "R_local_custody_other", "tenant_id": tenant_b})
    third, _ = _produce(cas_root, other, signer, counter=3.0)
    other_ref = _selected_packet(third)
    with tenant_scope(None, tenant_id=tenant_b, cell_id=cell.cell_id):
        owner = DecisionValidityService(
            FileSystemCAS(cas_root, tenant_id=tenant_b, cell_id=cell.cell_id)
        )
        owner.mark_packet_trigger(
            packet_ref=str(other_ref.artifact_id),
            trigger=DecisionTriggerRecord(
                trigger_type=DecisionTriggerType.SOURCE_INVALIDATION,
                status=DecisionValidityStatus.WITHDRAWN,
                reason="earlier restriction from source custodian",
            ),
        )
    other_revised = revised.model_copy(
        update={
            "tenant_id": tenant_b,
            "run_id": "R_local_custody_other_revised",
            "predecessor_packet_ref": other_ref,
        }
    )
    fourth, _ = _produce(cas_root, other_revised, signer, counter=4.0)
    other_new_ref = _selected_packet(fourth)
    with tenant_scope(None, tenant_id=tenant_b, cell_id=cell.cell_id):
        assert (
            owner.read_current_projection(str(other_ref.artifact_id)).status
            is DecisionValidityStatus.WITHDRAWN
        )
        forced = owner.ensure_evaluation(str(other_ref.artifact_id), force=True)
        assert forced.status is DecisionValidityStatus.WITHDRAWN and forced.review_required
    wrong = revised.model_copy(update={"run_id": "R_local_custody_wrong", "revision": 3})
    rejected, _ = _produce(cas_root, wrong, signer, counter=5.0)
    last = rejected.report.nodes[-1]
    assert last.status == "fail" and "decision_validity_expected_head_not_current" in str(last)
    assert ARTIFACT_DECISION_PACKET_REF not in rejected.state.artifacts_index

    config = runtime_api_env["app"].state.runtime_container.config
    config_path = tmp_path / "local-decision-custody-reader.json"
    config_path.write_text(
        json.dumps(
            {
                "tenant_a": tenant_a,
                "tenants": [tenant_a, tenant_b],
                "cell": cell.model_dump(mode="json"),
                "repo_root": str(config.repo_root),
                "catalog_source_selection": config.catalog_source_selection.model_dump(mode="json"),
                "cas_root": str(cas_root),
                "old_run": initial.run_id,
                "new_run": revised.run_id,
                "other_run": other.run_id,
                "old_projection": previous["projection_hash"],
                "old_packet_ref": old_ref.model_dump(mode="json"),
            }
        ),
        encoding="utf-8",
    )
    readback = tmp_path / "fresh-decision-history.json"
    # Open this exact saved workspace from an independent reader process.
    tests_root = Path(__file__).resolve().parents[3]
    python_path = os.pathsep.join(
        (str(tests_root), str(tests_root.parent / "src"), str(tests_root.parent))
    )
    subprocess.run(  # nosec B603
        [sys.executable, "-B", str(Path(__file__).resolve()), str(config_path), str(readback)],
        check=True,
        env={**os.environ, "PYTHONPATH": python_path},
        timeout=120,
    )
    fresh = json.loads(readback.read_text(encoding="utf-8"))
    assert fresh["reader_pid"] != os.getpid()
    assert fresh["old_packet_sha256"] == hashlib.sha256(old_bytes).hexdigest()
    assert fresh["cross_tenant"]["status_code"] in (403, 404)
    assert fresh["old_projection_replay"]["status_code"] == 409
    assert fresh["old_projection_replay"]["payload"]["code"] == "export_replay_pin_mismatch"
    assert fresh["old"]["status_code"] == fresh["new"]["status_code"] == 200, fresh
    assert fresh["other"]["status_code"] == 200, fresh["other"]
    old_history, new_history = fresh["old"]["payload"], fresh["new"]["payload"]
    assert old_history["status"] == "superseded"
    assert old_history["superseded_by_ref"]["artifact_id"] == str(new_ref.artifact_id)
    assert new_history["supersedes_decision_ref"]["artifact_id"] == str(old_ref.artifact_id)
    assert old_history["decision_lineage_key"] == initial.lineage_key()
    assert new_history["decision_lineage_key"] == initial.lineage_key()
    assert old_history["decision_lineage_key"] != fresh["other"]["payload"]["decision_lineage_key"]
    other_history = fresh["other"]["payload"]
    assert other_history["status"] == "withdrawn" and other_history["review_required"]
    assert other_history["superseded_by_ref"]["artifact_id"] == str(other_new_ref.artifact_id)
    [restriction] = old_history["lifecycle"]["events"]
    assert restriction["reason"] == revised.reason
    assert datetime.fromisoformat(restriction["occurred_at"]) == revised.effective_at
    assert datetime.fromisoformat(restriction["recorded_at"]) > revised.effective_at
    assert datetime.fromisoformat(restriction["payload"]["issued_at"]) == revised.issued_at
    assert restriction["payload"]["rule_version"] == _RULE_VERSION
    assert ArtifactRef.model_validate(restriction["payload"]["assignment_ref"]) == second_assignment
    assert ArtifactRef.model_validate(restriction["payload"]["predecessor_packet_ref"]) == old_ref
    assert ArtifactRef.model_validate(restriction["payload"]["successor_packet_ref"]) == new_ref
    [transition] = old_history["lifecycle"]["transitions"]
    assert transition["triggered_by_event_id"] == restriction["event_id"]
    assert datetime.fromisoformat(transition["occurred_at"]) == datetime.fromisoformat(
        restriction["recorded_at"]
    )
    receipt, receipt_bytes = _derive_disclosure_receipt(
        cas_root,
        tenant_id=tenant_a,
        cell_id=cell.cell_id,
        signer=signer,
        packet=old_ref,
        history=fresh["old"],
    )
    journal = LocalArtifactGrantStore(tmp_path / "local-custody-disclosure.sqlite")
    journal.initialize()
    monkeypatch.setenv("POLISYOS_LOCAL_ARTIFACT_GRANTS_DB", str(journal.path))
    monkeypatch.setenv("POLISYOS_ENABLE_DEV_FIXTURE_IDENTITY", "0")
    fresh["disclosure_receipt"] = receipt.model_dump(mode="json")
    fresh["disclosure_purposes"] = _read_for_independent_purposes(
        runtime_api_env, cell, journal, old_ref, receipt, receipt_bytes
    )
    readback.write_text(json.dumps(fresh, indent=2, sort_keys=True) + "\n", encoding="utf-8")


if __name__ == "__main__":
    _read_fresh(Path(sys.argv[1]), Path(sys.argv[2]))
