"""Prove issuer-qualified live identity and exact mandates through native consumers."""

from __future__ import annotations

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from time import perf_counter
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from polisyos.core import canon
from polisyos.core.artifacts import FileSystemCAS, PutOptions, SchemaInfo
from polisyos.core.contracts import DataSnapshot
from polisyos.core.contracts.decision_validity import (
    DecisionBasisSection,
    DecisionDependencyKind,
    DecisionDependencyRef,
    DecisionValidityEnvelope,
    DecisionValidityEvaluation,
    DecisionValidityStatus,
)
from polisyos.core.run.context import RunContext
from polisyos.core.security import (
    CellRegistry,
    CellSpec,
    CellTier,
    PolicyOSRole,
    TenantSpec,
    tenant_scope,
)
from polisyos.runtime.http.app import create_runtime_api_app
from polisyos.runtime.http.deployment_security import (
    DeploymentIdentityProvider,
    IdentityVerifierConfig,
)
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.resource_binding import (
    BindingAuthority,
    authorization_resource_digest_inputs,
)
from polisyos.runtime.http.services.control_plane_store import (
    ControlJobExecutionAdmission,
    ControlJobExecutionAdmissionError,
)
from polisyos.runtime.http.services.control_worker import ControlWorker
from polisyos.runtime.http.services.organization_appointments import (
    OrganizationAppointment,
    OrganizationMandateAction,
    SignedOrganizationAppointment,
)
from polisyos.runtime.http.services.organization_authority import (
    MembershipGroupBinding,
    OrganizationAuthorityDenied,
    OrganizationAuthorityLedger,
    OrganizationMembershipEvent,
    OrganizationMembershipSource,
    OrganizationPrincipal,
    SignedOrganizationMembership,
)
from polisyos.runtime.http.step_up import StepUpClass, StepUpVerificationContext
from polisyos.scientist.feedback.core import (
    DecisionFeedbackService,
    build_monitoring_contract_from_packet,
)
from polisyos.scientist.validation.decision_validity import DecisionValidityService
from tests._helpers.control_worker import dispatch_one_control_job, stop_embedded_control_worker
from tests._helpers.organization_mandates import mandate_trust, with_delegation
from tests._helpers.runtime_http import (
    _finalize_fixture_run,
    _put_json,
    build_runtime_api_env,
    close_runtime_api_env,
)
from tests.unit.runtime.http.test_runtime_step_up_authz import (
    _jwt_step_up_verifier,
    _signed_step_up_token,
)
from tests.unit.runtime.http.test_temporary_artifact_grants import _LocalPolicy

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

_AUDIENCE = "polisyos-web"
_GROUP = "groups/immutable-local-analysts"
_ADMIN_GROUP = "groups/immutable-org-administrators"
_PUBLICATION_PATH = "/api/v1/control/decision-validity/events"
_PUBLICATION_KIND = "runtime.decision_validity.event"
_REISSUE_PATH = "/api/v1/control/runs/{run_id}/reissue"
_REISSUE_KIND = "runtime.run.reissue"


@contextmanager
def _loopback_jwks(keys: tuple[Ed25519PrivateKey, ...]) -> Iterator[tuple[str, ...]]:
    key_documents = {
        f"/issuer-{i}/jwks": json.dumps(
            {
                "keys": [
                    {
                        **jwt.algorithms.OKPAlgorithm.to_jwk(key.public_key(), as_dict=True),
                        "kid": f"local-oidc-{i}",
                    }
                ]
            }
        ).encode()
        for i, key in enumerate(keys)
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            content = key_documents.get(self.path)
            self.send_response(200 if content is not None else 404)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            if content is not None:
                self.wfile.write(content)

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield tuple(f"http://127.0.0.1:{server.server_port}/issuer-{i}" for i in range(len(keys)))
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def _token(
    who: OrganizationPrincipal,
    key: Ed25519PrivateKey,
    key_index: int,
    *,
    now: datetime,
    display_group: str = "Analysts",
) -> dict[str, str]:
    token = jwt.encode(
        {
            "iss": who.issuer,
            "aud": who.audience,
            "sub": who.subject,
            "tenant_id": who.tenant_id,
            "cell_id": who.cell_id,
            "iat": now - timedelta(seconds=1),
            "exp": now + timedelta(hours=1),
            "jti": uuid4().hex,
            "amr": ["mfa"],
            "groups": [display_group],
        },
        key,
        algorithm="EdDSA",
        headers={"kid": f"local-oidc-{key_index}"},
    )
    return {"Authorization": f"Bearer {token}"}


def _member(
    who: OrganizationPrincipal,
    key: Ed25519PrivateKey,
    *,
    revision: int,
    state: str = "active",
    groups: frozenset[str] = frozenset({_GROUP}),
) -> SignedOrganizationMembership:
    event = OrganizationMembershipEvent.model_validate(
        {
            "principal": who,
            "revision": revision,
            "state": state,
            "group_ids": groups,
            "event_at": datetime.now(UTC),
        }
    )
    return SignedOrganizationMembership(
        event=event, signature=key.sign(event.signature_payload()).hex()
    )


def _public_key(key: Ed25519PrivateKey) -> str:
    return key.public_key().public_bytes_raw().hex()


def _canonical_json(value: object) -> bytes:
    return json.dumps(
        value, ensure_ascii=True, allow_nan=False, separators=(",", ":"), sort_keys=True
    ).encode()


def _control_job_admission_for(service: Any, job_id: str) -> ControlJobExecutionAdmission:
    """Build worker admission from the persisted creation envelope."""
    job = service._control_store.get_job(job_id)
    assert job is not None
    scope, manifest_ref, _event = service._control_store._read_control_job_creation_envelope(job)
    pointer_state = (
        "missing_current"
        if job.capability_manifest_ref is None
        else "admission_current"
        if job.capability_manifest_ref == manifest_ref
        else "refreshed_current"
    )
    return ControlJobExecutionAdmission(
        job=job,
        scope=scope,
        admission_capability_manifest_ref=manifest_ref,
        attempt=job.attempt,
        manifest_pointer_state=pointer_state,
    )


def _sign_action(
    principal: OrganizationPrincipal,
    *,
    now: datetime,
    permission: RuntimePermission,
    resource_kind: str,
    authority: BindingAuthority,
    path: str,
    step_up_class: StepUpClass,
    body: bytes,
    selectors: tuple[tuple[str, object], ...],
) -> str:
    def digest(value: bytes) -> str:
        return "sha256:" + hashlib.sha256(value).hexdigest()

    body_digest = digest(body)
    resource_digest = digest(
        _canonical_json(
            authorization_resource_digest_inputs(
                permission=permission.value,
                resource_kind=resource_kind,
                authority=authority.value,
                tenant_id=(
                    principal.tenant_id
                    if authority is BindingAuthority.OWNERSHIP_VERIFIED
                    else None
                ),
                body_sha256=body_digest,
                query_sha256=digest(b""),
                selectors=tuple(
                    (field, _canonical_json(value).decode()) for field, value in selectors
                ),
                resolved_context=None,
            )
        )
    )
    context = StepUpVerificationContext(
        subject=principal.effective_subject,
        tenant_id=principal.tenant_id,
        method="POST",
        route_path=path,
        permission=permission.value,
        resource_id=f"urn:polisyos:runtime-authorization-resource:v1:{resource_digest}",
        resource_digest=resource_digest,
        resource_kind=f"{resource_kind}.{authority.value}",
        binding_authority=authority.value,
        body_sha256=body_digest,
        step_up_class=step_up_class,
        scorecard_ref=None,
        scorecard_sha256=None,
    )
    return _signed_step_up_token(
        context,
        issued_at=int(now.timestamp()) - 1,
        expires_at=int(now.timestamp()) + 120,
        assertion_id=uuid4().hex,
    )


def _mandated_action(
    permission: RuntimePermission,
    effect: Literal["allow", "deny"],
    *,
    resource_kind: str,
    authority: BindingAuthority,
    tenant_id: str | None,
    body: bytes,
    selectors: tuple[tuple[str, object], ...],
    resolved_context: bytes | None = None,
) -> OrganizationMandateAction:
    """Build the exact scoped action ID using the runtime binding digest inputs."""

    def digest(value: bytes) -> str:
        return "sha256:" + hashlib.sha256(value).hexdigest()

    canonical_selectors = tuple(
        sorted((field, _canonical_json(value).decode()) for field, value in selectors)
    )
    payload = authorization_resource_digest_inputs(
        permission=permission.value,
        resource_kind=resource_kind,
        authority=authority.value,
        tenant_id=tenant_id,
        body_sha256=digest(body),
        query_sha256=digest(b""),
        selectors=canonical_selectors,
        resolved_context=resolved_context,
    )
    resource_digest = digest(_canonical_json(payload))
    return OrganizationMandateAction(
        permission=permission,
        effect=effect,
        resource_kind=f"{resource_kind}.{authority.value}",
        resource_id=f"urn:polisyos:runtime-authorization-resource:v1:{resource_digest}",
    )


@pytest.fixture
def organization_runtime_env(tmp_path: Path, pytestconfig: pytest.Config):
    """Use persisted training CAS inputs and skip unrelated catalog harvest at setup."""
    env = build_runtime_api_env(tmp_path, app_kwargs={"repo_root": pytestconfig.rootpath})
    try:
        yield env
    finally:
        close_runtime_api_env(env)


@pytest.mark.parametrize("revoke_at_commit", [False, True], ids=["lifecycle", "membership-commit"])
def test_live_oidc_membership_and_mandates_use_native_http_and_worker(
    organization_runtime_env,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    revoke_at_commit: bool,
) -> None:
    runtime_api_env = organization_runtime_env
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    monkeypatch.setenv("POLISYOS_ENABLE_DEV_FIXTURE_IDENTITY", "0")
    monkeypatch.setenv("POLISYOS_CONTROL_SQLITE_PATH", str(tmp_path / "jobs.sqlite3"))
    monkeypatch.setenv("POLISYOS_CONTROL_STATE_STORE_BACKEND", "sqlite")
    monkeypatch.setenv("POLISYOS_RESEARCH_ALLOW_LOCAL_CONTROL_PLANE", "1")
    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    tenant_id = runtime_api_env["tenant_a"]
    manual_tenant_id = runtime_api_env["tenant_b"]
    cell = CellSpec(tier=CellTier.SHARED, region="us-gov-west-1", max_tenants=5)
    registry = CellRegistry()
    registry.register_cell(cell)
    registry.register_tenant(
        TenantSpec(tenant_id=tenant_id, name="org-test", region=cell.region), cell.cell_id
    )
    registry.register_tenant(
        TenantSpec(tenant_id=manual_tenant_id, name="manual-org-test", region=cell.region),
        cell.cell_id,
    )
    oidc_keys = tuple(Ed25519PrivateKey.generate() for _ in range(4))
    feeds = tuple(Ed25519PrivateKey.generate() for _ in range(3))
    signer = Ed25519PrivateKey.generate()
    verifier = Ed25519PrivateKey.generate()
    now = datetime.now(UTC)
    launch = RuntimePermission.RUNS_LAUNCH
    review = RuntimePermission.RUNS_REVIEW
    reissue = RuntimePermission.RUNS_REISSUE
    edit = RuntimePermission.SCENARIOS_CREATE
    render = RuntimePermission.ARTIFACTS_RENDER
    publish = RuntimePermission.DECISIONS_VALIDITY_PUBLISH
    saved = runtime_api_env["app"].state.runtime_container.config
    baseline_run_id = "R_organization_mandate_baseline"
    store = FileSystemCAS(runtime_api_env["cas_root"], tenant_id=tenant_id, cell_id=cell.cell_id)
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell.cell_id):
        actuals = _put_json(store, {"policy_cost": 180}, kind="fabric.training_actuals")
        snapshot = store.put_json(
            DataSnapshot(data_ref=actuals, stats={"row_count": 1}).model_dump(mode="json"),
            PutOptions(
                kind=DataSnapshot.ARTIFACT_KIND,
                media_type=DataSnapshot.ARTIFACT_MEDIA_TYPE,
                schema=SchemaInfo(
                    name=DataSnapshot.ARTIFACT_SCHEMA_NAME,
                    version=DataSnapshot.ARTIFACT_SCHEMA_VERSION,
                ),
            ),
        )
        previous_packet = {
            "schema_version": "3.4",
            "run_id": baseline_run_id,
            "inputs": {"data_snapshot_ref": str(snapshot.artifact_id)},
            "simulation_results": {"policy_cost": 100},
        }
        monitoring = build_monitoring_contract_from_packet(
            run_id=baseline_run_id,
            decision_lineage_key="mandate-training-source",
            anchor_at=now - timedelta(days=1),
            packet_payload=previous_packet,
        )
        assert monitoring is not None
        monitoring_ref = DecisionFeedbackService(store).persist_monitoring_contract(monitoring)
        previous_packet["feedback_loop"] = {"monitoring_contract_ref": monitoring_ref}
        reissue_packet = _put_json(store, previous_packet, kind="scientist.decision_packet")
        experiment = _put_json(
            store,
            {
                "schema_version": "1.1",
                "run_id": baseline_run_id,
                "inputs": {"data_snapshot_ref": snapshot.model_dump(mode="json")},
                "params": {},
                "budgets": {},
                "execution_profile": "dev",
            },
            kind="scientist.experiment_state",
        )
        baseline = RunContext.start(
            store=store,
            registry_bundle=runtime_api_env["registry_bundle_ref"],
            run_id=baseline_run_id,
            tenant_id=tenant_id,
            cell_id=cell.cell_id,
        )
        baseline.add_output(reissue_packet)
        baseline.add_output(experiment)
        baseline.run_manifest.execution_profile = "dev"
        baseline_ref = _finalize_fixture_run(
            baseline, tenant_id=tenant_id, cell_id=cell.cell_id, status="completed"
        )
    fixture_run = runtime_api_env["core_run_id"]
    quantity = next(
        item
        for item in runtime_api_env["client"]
        .get(f"/api/v1/runs/{fixture_run}/quantities")
        .json()["quantities"]
        if item["metric_id"] == "policy_cost"
    )

    launch_body: dict[str, object] = {
        "request": "Compare two local household cash support proposals.",
        "llm_model": "simulated-qwen",
        "max_iterations": 1,
    }
    launch_payload = _canonical_json(launch_body)
    scenario_body: dict[str, object] = {
        "id": "scn_organization_appointment_draft",
        "policy_question": "What changes when the policy cost is capped?",
        "author": "same-external-sub",
        "interventions": [
            {
                "field": "policy_cost",
                "operator": "set",
                "value": quantity,
                "baseline_value": quantity,
                "constraint_ids": [],
            }
        ],
        "assumptions": [
            {
                "id": "asm_organization_owner_fixture",
                "label": "Unchanged contribution terms",
                "status": "operator_assumption",
                "lineage": {
                    "id": "scenario:organization:assumption",
                    "status": "pending",
                    "freshness": "current",
                    "summary": {"source": "synthetic-local-scope"},
                },
            }
        ],
    }
    scenario_payload = _canonical_json(scenario_body)
    scenario_context = canon.to_canonical_bytes(
        {
            "context_version": "runtime.scenario.target.v1",
            "run_id": baseline_run_id,
            "scenario_id": scenario_body["id"],
            "expected_revision": 0,
        },
        spec=canon.CanonSpec(forbid_floats=False),
    )
    render_path = f"/api/v1/artifacts/{reissue_packet.artifact_id}/render"
    render_body: dict[str, object] = {
        "genre": "analitichna_zapyska",
        "jurisdiction": "ua",
        "language": "uk",
    }
    render_payload = _canonical_json(render_body)
    unproved_render_body = {
        "genre": "postanova_kmu",
        "jurisdiction": "ua",
        "language": "uk",
    }
    unproved_render_payload = _canonical_json(unproved_render_body)
    dependency = "norm::v32-appointment-sandbox"
    publication_body: dict[str, object] = {
        "trigger_type": "law_change",
        "status": "requires_human_review",
        "reason": "sandbox_mandate_reopens_registered_decision",
        "dependency_keys": [dependency],
        "source_ref": "law://sandbox/v32-appointment",
        "occurred_at": now.isoformat(),
        "dedupe_key": "v32-local-mandate-publication",
    }
    publication_payload = _canonical_json(publication_body)

    with _loopback_jwks(oidc_keys) as issuers:
        first, second, third = (
            OrganizationPrincipal(
                issuer=issuer,
                audience=_AUDIENCE,
                subject="same-external-sub",
                tenant_id=tenant_id,
                cell_id=cell.cell_id,
            )
            for issuer in issuers[:3]
        )
        scenario_body["author"] = first.effective_subject
        scenario_payload = _canonical_json(scenario_body)
        launch_allow = _mandated_action(
            launch,
            "allow",
            resource_kind="runtime.run_collection.nl",
            authority=BindingAuthority.TENANT_COLLECTION,
            tenant_id=tenant_id,
            body=launch_payload,
            selectors=(("tenant_id", tenant_id),),
        )
        launch_deny = launch_allow.model_copy(update={"effect": "deny"})
        review_allow = OrganizationMandateAction(
            permission=review,
            effect="allow",
            resource_kind="runtime.review.run",
            resource_id=baseline_run_id,
        )
        reissue_allow = _mandated_action(
            reissue,
            "allow",
            resource_kind="runtime.run.reissue",
            authority=BindingAuthority.OWNERSHIP_VERIFIED,
            tenant_id=tenant_id,
            body=b"",
            selectors=(("run_id", baseline_run_id),),
        )
        reissue_deny = reissue_allow.model_copy(update={"effect": "deny"})
        scenario_allow = _mandated_action(
            edit,
            "allow",
            resource_kind="runtime.run.scenario.candidate",
            authority=BindingAuthority.CANDIDATE,
            tenant_id=tenant_id,
            body=scenario_payload,
            selectors=(
                ("run_id", baseline_run_id),
                ("scenario_id", scenario_body["id"]),
                ("expected_revision", 0),
            ),
            resolved_context=scenario_context,
        )
        render_allow = _mandated_action(
            render,
            "allow",
            resource_kind="runtime.artifact.bureaucratic_render",
            authority=BindingAuthority.OWNERSHIP_VERIFIED,
            tenant_id=tenant_id,
            body=render_payload,
            selectors=(("artifact_id", str(reissue_packet.artifact_id)),),
        )
        unproved_render_action = _mandated_action(
            render,
            "allow",
            resource_kind="runtime.artifact.bureaucratic_render",
            authority=BindingAuthority.OWNERSHIP_VERIFIED,
            tenant_id=tenant_id,
            body=unproved_render_payload,
            selectors=(("artifact_id", str(reissue_packet.artifact_id)),),
        )
        publish_allow = _mandated_action(
            publish,
            "allow",
            resource_kind=_PUBLICATION_KIND,
            authority=BindingAuthority.REQUEST_BOUND,
            tenant_id=None,
            body=publication_payload,
            selectors=tuple(
                (field, publication_body[field])
                for field in ("source_ref", "dependency_keys", "dedupe_key")
            ),
        )
        trust = mandate_trust(
            tenant_id=tenant_id,
            cell_id=cell.cell_id,
            institutional_issuer="training-governance-office",
            issuer_key=_public_key(signer),
            independent_verifier="independent-training-clerk",
            verifier_key=_public_key(verifier),
            actions=(
                launch_allow,
                launch_deny,
                review_allow,
                reissue_allow,
                reissue_deny,
                scenario_allow,
                render_allow,
                unproved_render_action,
                publish_allow,
            ),
        )
        sources = tuple(
            OrganizationMembershipSource(
                tenant_id=tenant_id,
                cell_id=cell.cell_id,
                issuer=who.issuer,
                audience=_AUDIENCE,
                verification_key=_public_key(key),
                group_bindings=(
                    MembershipGroupBinding(group_id=_GROUP, role=PolicyOSRole.ANALYST),
                    MembershipGroupBinding(
                        group_id="groups/immutable-viewers", role=PolicyOSRole.VIEWER
                    ),
                    *(
                        (MembershipGroupBinding(group_id=_ADMIN_GROUP, role=PolicyOSRole.ADMIN),)
                        if who is first
                        else ()
                    ),
                ),
            )
            for who, key in zip((first, second), feeds[:2], strict=True)
        )
        ledger_path = tmp_path / "organizations.sqlite3"
        directory = OrganizationAuthorityLedger(
            ledger_path, membership_sources=sources, mandate_trust=(trust,)
        )
        original = _member(first, feeds[0], revision=1)
        assert directory.apply_membership(original).roles == frozenset({PolicyOSRole.ANALYST})
        directory.apply_membership(_member(second, feeds[1], revision=1))
        owner = first.model_copy(update={"subject": "independent-org-administrator"})
        owner_membership = _member(owner, feeds[0], revision=1, groups=frozenset({_ADMIN_GROUP}))
        assert directory.apply_membership(owner_membership).roles == frozenset({PolicyOSRole.ADMIN})
        directory.create_organization(owner)
        with pytest.raises(OrganizationAuthorityDenied, match="signature_invalid"):
            directory.apply_membership(_member(first, feeds[1], revision=2))

        def appointment(
            who: OrganizationPrincipal,
            name: str,
            action: OrganizationMandateAction,
            *,
            verified: bool = True,
            revision: int = 1,
            future: bool = False,
            cancelled: bool = False,
            expired: bool = False,
            source_fragment: str | None = None,
        ) -> tuple[SignedOrganizationAppointment, str]:
            if source_fragment is None:
                fragment = f"External actor {who.subject} in {who.tenant_id}."
                document = f"Training resolution {name}\n{fragment}\n"
                line = 2
            else:
                fragment = source_fragment
                document = f"# Розпорядження {name}\n\n| Дія та область | Субʼєкт |\n{fragment}\n"
                line = 4
            order = OrganizationAppointment(
                schema_version="polisyos.organization.appointment.v2",
                appointment_id=name,
                revision=revision,
                institutional_issuer=trust.institutional_issuer,
                principal=who,
                source_id=name,
                source_document_sha256=hashlib.sha256(document.encode()).hexdigest(),
                first_line=line,
                last_line=line,
                selected_fragment=fragment,
                delegation_ref=None,
                actions=(action,),
                issued_at=now - timedelta(minutes=2),
                effective_at=now + timedelta(minutes=4) if future else now - timedelta(minutes=1),
                expires_at=(now - timedelta(seconds=30) if expired else now + timedelta(hours=1)),
                cancelled=cancelled,
            )
            if verified:
                order = with_delegation(directory, trust, signer, verifier, order)
            proof = (
                verifier.sign(order.verification_payload(trust.independent_verifier)).hex()
                if verified
                else None
            )
            return SignedOrganizationAppointment(
                appointment=order,
                issuer_signature=signer.sign(order.signature_payload()).hex(),
                verification_signature=proof,
            ), document

        approved, source = appointment(first, "appointment-a-launch", launch_allow)
        assert directory.appointments.record(approved, source_document=source).outcome == "verified"
        with pytest.raises(OrganizationAuthorityDenied, match="source_mismatch"):
            directory.appointments.record(approved, source_document=source + "changed")
        first_review, source = appointment(first, "appointment-a-review", review_allow)
        directory.appointments.record(first_review, source_document=source)
        first_reissue, source = appointment(first, "appointment-a-reissue", reissue_allow)
        directory.appointments.record(first_reissue, source_document=source)
        first_edit, source = appointment(first, "appointment-a-edit", scenario_allow)
        directory.appointments.record(first_edit, source_document=source)
        alternate, source = appointment(first, "appointment-b-reissue-deny", reissue_deny)
        directory.appointments.record(alternate, source_document=source)
        pending, source = appointment(second, "appointment-c-launch", launch_allow, verified=False)
        with pytest.raises(OrganizationAuthorityDenied, match="issuer_untrusted"):
            directory.appointments.record(
                pending.model_copy(update={"issuer_signature": "0" * 128}),
                source_document=source,
            )
        assert (
            directory.appointments.record(pending, source_document=source).outcome
            == "review_required"
        )
        approved_review, source = appointment(second, "appointment-d-review", review_allow)
        directory.appointments.record(approved_review, source_document=source)
        future, source = appointment(
            first,
            "appointment-a-launch",
            launch_deny,
            revision=2,
            future=True,
        )
        directory.appointments.record(future, source_document=source)

        verifier_configs = tuple(
            IdentityVerifierConfig.model_validate(
                {
                    "issuer": issuer,
                    "audience": _AUDIENCE,
                    "algorithms": ["EdDSA"],
                    "jwks_uri": issuer + "/jwks",
                    "allowed_key_ids": [f"local-oidc-{i}"],
                    "provenance": {
                        "source": "training-local-oidc",
                        "reference": f"training-local-oidc-{i}",
                    },
                }
            )
            for i, issuer in enumerate(issuers)
        )

        def runtime(current: OrganizationAuthorityLedger, *, expanded: bool = False):
            return create_runtime_api_app(
                cas_root=runtime_api_env["cas_root"],
                core_runs_root=runtime_api_env["cas_root"] / "runs",
                enable_security_middlewares=True,
                identity_provider=DeploymentIdentityProvider(
                    verifier_configs[0],
                    additional=verifier_configs[1:] if expanded else verifier_configs[1:2],
                ),
                cell_registry=registry,
                opa_client=_LocalPolicy(),
                step_up_verifier=_jwt_step_up_verifier(now=int(now.timestamp())),
                repo_root=saved.repo_root,
                catalog_source_selection=saved.catalog_source_selection,
                organization_authority=current,
            )

        headers_a, headers_b = (
            _token(who, key, i, now=now)
            for i, (who, key) in enumerate(zip((first, second), oidc_keys[:2], strict=True))
        )
        with TestClient(runtime(directory)) as client:
            a = client.get("/api/v1/auth/me", headers=headers_a)
            b = client.get("/api/v1/auth/me", headers=headers_b)
            assert a.status_code == b.status_code == 200, (a.text, b.text)
            assert (
                a.json()["user_id"]
                == first.effective_subject
                != second.effective_subject
                == b.json()["user_id"]
            )
            first_view = a.json()
            second_view = b.json()
            for view, person in ((first_view, first), (second_view, second)):
                access = view["organization_authority"]
                assert access["group_ids"] == [_GROUP]
                assert access["membership_source"] == person.issuer
                assert access["membership_revision"] == access["source_revision"] == 1
                assert view["tenant_id"] == person.tenant_id
                assert view["cell_id"] == person.cell_id
                assert {row["subject"] for row in access["appointments"]} == {
                    person.effective_subject
                }
                assert all("selected_fragment" not in row for row in access["appointments"])
            assert (
                launch.value in first_view["permissions"]
                and launch.value not in second_view["permissions"]
            )
            assert a.json()["organization_authority"]["action_status"] == {
                launch.value: "organization_appointment_verified",
                review.value: "organization_appointment_verified",
                reissue.value: "organization_appointment_conflict",
                edit.value: "organization_appointment_verified",
                render.value: "organization_appointment_not_current",
                publish.value: "organization_appointment_not_current",
            }
            assert (
                b.json()["organization_authority"]["action_status"][launch.value]
                == "organization_appointment_review_required"
            )
            approved_projection = next(
                row
                for row in a.json()["organization_authority"]["appointments"]
                if row["appointment_id"] == approved.appointment.appointment_id
            )
            assert (
                approved_projection["document_sha256"]
                == approved.appointment.source_document_sha256
            )
            assert approved_projection["source_id"] == approved.appointment.source_id
            assert approved_projection["actions"] == [
                {
                    "permission": launch.value,
                    "effect": "allow",
                    "resource_kind": launch_allow.resource_kind,
                    "resource_id": launch_allow.resource_id,
                    "status": "allowed",
                    "reason": "organization_appointment_verified",
                }
            ]
            assert any(
                action["status"] == "contested"
                for order in first_view["organization_authority"]["appointments"]
                for action in order["actions"]
                if action["permission"] == reissue.value
            )
            owner_headers = _token(owner, oidc_keys[0], 0, now=now)
            default_admin = client.get("/api/v1/auth/me", headers=owner_headers)
            assert (
                default_admin.status_code == 200 and "selected_fragment" not in default_admin.text
            )
            assert pending.appointment.appointment_id not in default_admin.text
            admin = client.get(
                "/api/v1/auth/me",
                headers=owner_headers,
                params={"include_appointment_fragments": True},
            )
            assert admin.status_code == 200, admin.text
            assert any(
                row["appointment_id"] == pending.appointment.appointment_id
                and row["status"] == "review_required"
                for row in admin.json()["organization_authority"]["appointments"]
            )
            forged = client.get("/api/v1/auth/me", headers=_token(second, oidc_keys[0], 1, now=now))
            assert forged.status_code == 401, forged.text
            reissue_denied = client.post(
                f"/api/v1/control/runs/{baseline_run_id}/reissue",
                headers=headers_a,
            )
            assert reissue_denied.status_code == 403, reissue_denied.text
            assert reissue_denied.json()["code"] == "organization_appointment_conflict"
            outward_denied = client.post(
                f"/api/v1/artifacts/{baseline_ref.artifact_id}/render",
                headers=headers_a,
                json={},
            )
            assert outward_denied.status_code == 403, outward_denied.text
            assert outward_denied.json()["code"] == "organization_appointment_not_current"
            wrong_scenario_body = {
                **scenario_body,
                "id": "scn_organization_appointment_other",
            }
            wrong_scenario = client.post(
                f"/api/v1/runs/{baseline_run_id}/scenarios",
                content=_canonical_json(wrong_scenario_body),
                headers={**headers_a, "Content-Type": "application/json"},
            )
            assert wrong_scenario.status_code == 403, wrong_scenario.text
            assert wrong_scenario.json()["code"] == "organization_appointment_not_current"
            # A different ledger writer withdraws the mandate after the handler
            # has prepared a valid scenario, immediately before its repository write.
            scenarios = client.app.state.runtime_container.runtime_api_context.scenarios
            repository = scenarios._repository
            save_current = repository.save_if_current
            cancelled_edit, edit_source = appointment(
                first, "appointment-a-edit", scenario_allow, revision=2, cancelled=True
            )
            reached_repository: list[str] = []

            def withdraw_before_save(manifest: Any, *, expected_revision: int) -> Any:
                reached_repository.append(manifest.id)
                with ThreadPoolExecutor(max_workers=1) as writer:
                    writer.submit(
                        directory.appointments.record, cancelled_edit, source_document=edit_source
                    ).result(timeout=15)
                return save_current(manifest, expected_revision=expected_revision)

            with monkeypatch.context() as change:
                change.setattr(repository, "save_if_current", withdraw_before_save)
                withdrawn = client.post(
                    f"/api/v1/runs/{baseline_run_id}/scenarios",
                    content=scenario_payload,
                    headers={**headers_a, "Content-Type": "application/json"},
                )
            assert reached_repository == [scenario_body["id"]], withdrawn.text
            assert withdrawn.status_code == 403, withdrawn.text
            assert withdrawn.json()["code"] == "organization_appointment_not_current"
            assert repository.get_head(str(scenario_body["id"])) is None
            revoked_me = client.get("/api/v1/auth/me", headers=headers_a)
            assert revoked_me.status_code == 200, revoked_me.text
            revoked_view = revoked_me.json()
            assert revoked_view["roles"] == first_view["roles"]
            assert revoked_view["auth_session_revision"] != first_view["auth_session_revision"]
            assert (
                edit.value in first_view["permissions"]
                and edit.value not in revoked_view["permissions"]
            )
            revoked_order = next(
                row
                for row in revoked_view["organization_authority"]["appointments"]
                if row["appointment_id"] == cancelled_edit.appointment.appointment_id
            )
            assert revoked_order["revision"] == 2 and revoked_order["status"] == "revoked"
            assert revoked_order["reason"] == "organization_appointment_revoked"
            assert revoked_order["actions"][0]["status"] == "revoked"
            direct_after_cancel = client.post(
                f"/api/v1/runs/{baseline_run_id}/scenarios",
                content=scenario_payload,
                headers={**headers_a, "Content-Type": "application/json"},
            )
            assert direct_after_cancel.status_code == 403
            assert direct_after_cancel.json()["code"] == "organization_appointment_not_current"
            assert repository.get_head(str(scenario_body["id"])) is None
            restored_edit, edit_source = appointment(
                first, "appointment-a-edit", scenario_allow, revision=3
            )
            directory.appointments.record(restored_edit, source_document=edit_source)
            edited = client.post(
                f"/api/v1/runs/{baseline_run_id}/scenarios",
                content=scenario_payload,
                headers={**headers_a, "Content-Type": "application/json"},
            )
            assert edited.status_code == 200 and edited.json()["scenario"]["status"] == "draft", (
                edited.text
            )
            blocked = client.post(
                "/api/v1/control/runs/nl",
                headers={
                    **headers_b,
                    "Idempotency-Key": uuid4().hex,
                    "Content-Type": "application/json",
                },
                content=launch_payload,
            )
            assert (
                blocked.status_code == 403
                and blocked.json()["code"] == "organization_appointment_review_required"
            ), blocked.text
            mismatched_launch = client.post(
                "/api/v1/control/runs/nl",
                headers={
                    **headers_a,
                    "Idempotency-Key": uuid4().hex,
                    "Content-Type": "application/json",
                },
                content=_canonical_json(
                    {**launch_body, "request": "Use a different policy objective."}
                ),
            )
            assert mismatched_launch.status_code == 403, mismatched_launch.text
            assert mismatched_launch.json()["code"] == "organization_appointment_not_current"
            service = client.app.state._control_service
            stop_embedded_control_worker(service)

            def enqueue_nl() -> str:
                response = client.post(
                    "/api/v1/control/runs/nl",
                    headers={
                        **headers_a,
                        "Idempotency-Key": uuid4().hex,
                        "Content-Type": "application/json",
                    },
                    content=launch_payload,
                )
                assert response.status_code == 200, response.text
                return response.json()["job_id"]

            first_nl = enqueue_nl()
            job_id = enqueue_nl()
            assert first_nl != job_id
            status_url = f"/api/v1/control/jobs/{job_id}"
            current_status = client.get(status_url, headers=headers_a)
            assert current_status.status_code == 200, current_status.text
            assert current_status.json()["state"] == "pending"
            assert current_status.json()["run_id"]
            created_event = service._control_store.get_job_created_event_payload(job_id)
            assert created_event["execution_scope"]["actor_subject"] == first.effective_subject
            assert service._control_store.get_job(job_id).state == "pending"
            service._verify_organization_job_actor(_control_job_admission_for(service, job_id))
            if revoke_at_commit:
                store = service._control_store
                dispatch_one_control_job(
                    store=store, handler=service._process_control_job, expected_job_id=first_nl
                )
                completed = store.get_job(first_nl)
                assert completed is not None and completed.state == "completed", completed
                positive = client.get(f"/api/v1/control/jobs/{first_nl}", headers=headers_a)
                assert positive.status_code == 200 and positive.json()["run_id"], positive.text
                published = store.get_job_completed_outbox_event(first_nl)
                assert published is not None
                complete = store.complete_job
                sequence = ["first_completed"]
                ready, resume = Event(), Event()

                def pause_completion(**kwargs: Any) -> None:
                    assert kwargs["job_id"] == job_id
                    sequence.append("second_preflight")
                    ready.set()
                    assert resume.wait(15)
                    sequence.append("second_commit_attempt")
                    complete(**kwargs)
                    sequence.append("second_completed")

                with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as pool:
                    patch.setattr(store, "complete_job", pause_completion)
                    processing = pool.submit(
                        dispatch_one_control_job,
                        store=store,
                        handler=service._process_control_job,
                        expected_job_id=job_id,
                    )
                    try:
                        assert ready.wait(35), store.get_job(job_id)
                        withdrawn_member = directory.apply_membership(
                            _member(
                                first, feeds[0], revision=2, state="removed", groups=frozenset()
                            )
                        )
                        assert withdrawn_member.state == "removed"
                        sequence.append("member_removed")
                    finally:
                        resume.set()
                    assert processing.result(timeout=25) == job_id
                failed = store.get_job(job_id)
                assert failed is not None and failed.state == "failed", failed
                assert "organization_membership_inactive" in str(failed.error_message), failed
                completion_rows = store._fetchall(
                    "SELECT job_id FROM control_outbox_events WHERE topic = ? AND job_id IN (?, ?)",
                    ("control.job.completed", first_nl, job_id),
                )
                completed_ids = [row[0] for row in completion_rows]
                assert completed_ids == [first_nl]
                assert store.get_job_completed_outbox_event(first_nl) == published
                transitions = store.list_job_state_transitions(job_id)
                assert transitions == ["pending", "running", "failed"]
                blocked_status = client.get(status_url, headers=headers_a)
                blocked_prior = client.get(f"/api/v1/control/jobs/{first_nl}", headers=headers_a)
                assert blocked_status.status_code == blocked_prior.status_code == 403
                assert positive.json()["run_id"] not in blocked_prior.text
                sequence.append("readback_blocked")
                assert sequence == [
                    "first_completed",
                    "second_preflight",
                    "member_removed",
                    "second_commit_attempt",
                    "readback_blocked",
                ]
                return
            cancelled_launch, cancelled_source = appointment(
                first, "appointment-a-launch", launch_allow, revision=3, cancelled=True
            )

            process_admitted = service._process_control_job_admitted
            load_nl = service._load_control_nl_job_payload
            transitions: list[str] = []
            reads: list[str] = []

            def withdraw_nl(**kwargs: Any) -> None:
                assert kwargs["job"].job_id == first_nl
                revoked = directory.appointments.record(
                    cancelled_launch, source_document=cancelled_source
                )
                assert revoked.outcome == "verified"
                transitions.append(first_nl)
                process_admitted(**kwargs)

            def observe_nl(job: Any) -> Any:
                reads.append(job.job_id)
                return load_nl(job)

            with monkeypatch.context() as dispatching:
                dispatching.setattr(service, "_process_control_job_admitted", withdraw_nl)
                dispatching.setattr(service, "_load_control_nl_job_payload", observe_nl)
                dispatch_one_control_job(
                    store=service._control_store,
                    handler=service._process_control_job,
                    expected_job_id=first_nl,
                )
            stopped_nl = service._control_store.get_job(first_nl)
            assert transitions == [first_nl] and not reads
            assert stopped_nl is not None and stopped_nl.state == "failed"
            assert stopped_nl.progress["state"] == "failed"
            assert stopped_nl.progress["phase"] == "job_admission"
            assert stopped_nl.progress["failure_code"] == "organization_appointment_not_current"
            assert stopped_nl.error_message == stopped_nl.progress["failure_code"]
            assert service._control_store.get_job(job_id).state == "pending"
            with pytest.raises(ControlJobExecutionAdmissionError) as withdrawn_worker:
                service._verify_organization_job_actor(_control_job_admission_for(service, job_id))
            assert withdrawn_worker.value.code == "organization_appointment_not_current"
            withdrawn_status = client.get(status_url, headers=headers_a)
            assert withdrawn_status.status_code == 200, withdrawn_status.text
            assert (
                withdrawn_status.json()["error_message"] == "organization_appointment_not_current"
            )
            assert current_status.json()["run_id"] not in withdrawn_status.text
            renewed, renewed_source = appointment(
                first, "appointment-a-launch", launch_allow, revision=4
            )
            renewal = directory.appointments.record(renewed, source_document=renewed_source)
            assert renewal.outcome == "verified"
            with pytest.raises(ControlJobExecutionAdmissionError) as replaced_order:
                service._verify_organization_job_actor(_control_job_admission_for(service, job_id))
            assert replaced_order.value.code == "organization_job_creator_changed"
            renewed_job = enqueue_nl()
            assert renewed_job != job_id
            service._verify_organization_job_actor(_control_job_admission_for(service, renewed_job))
            reopened_event = service._control_store.get_job_created_event_payload(renewed_job)
            assert created_event["creator_evidence"]["appointments"] == [
                [trust.institutional_issuer, "appointment-a-launch", 1]
            ]
            assert reopened_event["creator_evidence"]["appointments"] == [
                [trust.institutional_issuer, "appointment-a-launch", 4]
            ]
            changed = directory.apply_membership(
                _member(first, feeds[0], revision=2, groups=frozenset({"groups/immutable-viewers"}))
            )
            assert directory.apply_membership(original) == changed
            live = client.get("/api/v1/auth/me", headers=headers_a)
            assert live.status_code == 200 and live.json()["roles"] == ["viewer"], live.text
            path = (
                "/api/v1/review/live?channel=review.presence&review_id=training-case"
                f"&run_id={baseline_run_id}"
            )
            with client.websocket_connect(path, headers=headers_a) as old_socket:
                assert old_socket.receive_json()["review_id"] == "training-case"
                removed = directory.apply_membership(
                    _member(first, feeds[0], revision=3, state="removed", groups=frozenset())
                )
                revoked_committed = perf_counter()
                assert directory.apply_membership(original) == removed
                stopped = client.get("/api/v1/auth/me", headers=headers_a)
                seconds_to_denial = perf_counter() - revoked_committed
                assert (
                    stopped.status_code == 403
                    and stopped.json()["code"] == "organization_membership_inactive"
                ), stopped.text
                assert seconds_to_denial < 5
                assert client.get("/api/v1/auth/me", headers=headers_b).status_code == 200
                with client.websocket_connect(path, headers=headers_b) as current_socket:
                    assert current_socket.receive_json()["review_id"] == "training-case"
                    with pytest.raises(WebSocketDisconnect) as closed:
                        old_socket.receive_json()
                    assert closed.value.code == 4403
                    seconds_to_socket_close = perf_counter() - revoked_committed

        reopened = OrganizationAuthorityLedger(
            ledger_path, membership_sources=sources, mandate_trust=(trust,)
        )
        fresh = runtime(reopened)
        with TestClient(fresh):
            service = fresh.state._control_service
            worker = ControlWorker(
                store=service._control_store,
                handler=service._process_control_job,
                worker_id="organization-identity-review",
            )
            try:
                assert worker.dispatch_once()
                seconds_to_worker_denial = perf_counter() - revoked_committed
            finally:
                assert worker.stop()
            record = service._control_store.get_job(job_id)
            assert (
                record.state == "failed"
                and record.progress["failure_code"] == "organization_membership_inactive"
            ), record
            event = service._control_store.get_job_created_event_payload(job_id)
            assert event["execution_scope"]["actor_subject"] == first.effective_subject

        third_group = "groups/third-issuer-analysts"
        third_source = OrganizationMembershipSource(
            tenant_id=tenant_id,
            cell_id=cell.cell_id,
            issuer=third.issuer,
            audience=third.audience,
            verification_key=_public_key(feeds[2]),
            group_bindings=(
                MembershipGroupBinding(group_id=third_group, role=PolicyOSRole.ANALYST),
            ),
        )
        expanded = OrganizationAuthorityLedger(
            ledger_path, membership_sources=(*sources, third_source), mandate_trust=(trust,)
        )
        unmapped_group = _member(third, feeds[2], revision=1)
        wrong_group = expanded.apply_membership(unmapped_group)
        assert PolicyOSRole.ANALYST not in wrong_group.roles
        right_group = _member(third, feeds[2], revision=2, groups=frozenset({third_group}))
        assert expanded.apply_membership(right_group).roles == frozenset({PolicyOSRole.ANALYST})
        assert expanded.apply_membership(unmapped_group).source_revision == 2

        manual = first.model_copy(
            update={
                "issuer": issuers[3],
                "tenant_id": manual_tenant_id,
                "subject": "manually-admitted-workspace-owner",
            }
        )
        expanded.create_organization(manual)
        first_fragment = (
            "| Рецензія, чернетка, перегляд та оприлюднення події чинності рішення дозволені. "
            "| same-external-sub |"
        )
        second_fragment = "| Рецензія дозволена. Перегляд підлягає утриманню. | same-external-sub |"
        localized_optional, source = appointment(
            third,
            "localized-order-unproved-delegation",
            unproved_render_action,
            verified=False,
            source_fragment=first_fragment,
        )
        signed_bad_delegation = localized_optional.model_copy(
            update={"verification_signature": approved.verification_signature}
        )
        assert (
            expanded.appointments.record(signed_bad_delegation, source_document=source).outcome
            == "review_required"
        )
        third_headers = _token(third, oidc_keys[2], 2, now=now)
        envelope = DecisionValidityEnvelope(
            decision_lineage_key="localized-sandbox-mandate",
            policy_fingerprint="localized-sandbox-mandate-v1",
            normative_basis=DecisionBasisSection(
                dependencies=[
                    DecisionDependencyRef(kind=DecisionDependencyKind.NORM_PACK, key=dependency)
                ]
            ),
        )
        evaluation = DecisionValidityEvaluation(
            decision_lineage_key=envelope.decision_lineage_key,
            status=DecisionValidityStatus.ACTIVE,
            dependency_keys=envelope.dependency_keys(),
        )
        validity_packet = _put_json(
            store,
            {
                "schema_version": "3.4",
                "decision_validity_envelope": envelope.model_dump(mode="json"),
                "decision_validity_baseline": evaluation.model_dump(mode="json"),
            },
            kind="scientist.decision_packet",
        )
        store.record_artifact_owner(
            validity_packet.artifact_id,
            tenant_id=tenant_id,
            cell_id=cell.cell_id,
            writer="tests.runtime_http.organization_authority",
        )
        validity = DecisionValidityService(store)
        validity.register_decision_packet(
            packet_ref=str(validity_packet.artifact_id), envelope=envelope, baseline=evaluation
        )
        with TestClient(runtime(expanded, expanded=True)) as client:
            third_me = client.get("/api/v1/auth/me", headers=third_headers)
            assert third_me.status_code == 200, third_me.text
            assert third_me.json()["user_id"] == third.effective_subject
            assert (
                len({first.effective_subject, second.effective_subject, third.effective_subject})
                == 3
            )
            assert third_me.json()["roles"] == ["analyst"]
            assert third_me.json()["organization_authority"]["source_revision"] == 2

            manual_me = client.get(
                "/api/v1/auth/me", headers=_token(manual, oidc_keys[3], 3, now=now)
            )
            assert manual_me.status_code == 200, manual_me.text
            assert manual_me.json()["user_id"] == manual.effective_subject
            assert manual_me.json()["roles"] == ["admin"]
            assert manual_me.json()["organization_authority"]["source_revision"] == 0
            assert manual_me.json()["organization_authority"]["group_ids"] == []
            assert manual_me.json()["organization_authority"]["membership_source"] is None
            assert client.get("/api/v1/auth/me", headers=headers_a).status_code == 403

            pending_render = client.post(
                render_path,
                headers={**third_headers, "Content-Type": "application/json"},
                content=unproved_render_payload,
            )
            assert pending_render.status_code == 403, pending_render.text
            assert pending_render.json()["code"] == "organization_appointment_review_required"
            primary, primary_doc = appointment(
                third,
                "localized-order-primary-review",
                review_allow,
                source_fragment=first_fragment,
            )
            wrong_issuer = primary.model_copy(
                update={
                    "issuer_signature": feeds[2].sign(primary.appointment.signature_payload()).hex()
                }
            )
            with pytest.raises(OrganizationAuthorityDenied, match="issuer_untrusted"):
                expanded.appointments.record(wrong_issuer, source_document=primary_doc)
            assert (
                expanded.appointments.record(primary, source_document=primary_doc).outcome
                == "verified"
            )
            primary_reissue, primary_reissue_doc = appointment(
                third,
                "localized-order-primary-reissue",
                reissue_allow,
                source_fragment=first_fragment,
            )
            assert (
                expanded.appointments.record(
                    primary_reissue, source_document=primary_reissue_doc
                ).outcome
                == "verified"
            )
            primary_render, primary_render_doc = appointment(
                third,
                "localized-order-primary-render",
                render_allow,
                source_fragment=first_fragment,
            )
            assert (
                expanded.appointments.record(
                    primary_render, source_document=primary_render_doc
                ).outcome
                == "verified"
            )
            primary_publish, primary_publish_doc = appointment(
                third,
                "localized-order-primary-publish",
                publish_allow,
                source_fragment=first_fragment,
            )
            assert (
                expanded.appointments.record(
                    primary_publish, source_document=primary_publish_doc
                ).outcome
                == "verified"
            )

            def request_reissue():
                assertion = _sign_action(
                    third,
                    now=now,
                    permission=reissue,
                    resource_kind=_REISSUE_KIND,
                    authority=BindingAuthority.OWNERSHIP_VERIFIED,
                    path=_REISSUE_PATH,
                    step_up_class=StepUpClass.REVOCATION,
                    body=b"",
                    selectors=(("run_id", baseline_run_id),),
                )
                return client.post(
                    _REISSUE_PATH.format(run_id=baseline_run_id),
                    headers={**third_headers, "X-PolicyOS-Step-Up": assertion},
                )

            reissued = request_reissue()
            assert reissued.status_code == 200, reissued.text
            reissue_result = reissued.json()
            assert reissue_result["status"] == "accepted"
            assert reissue_result["reissue_plan_ref"]["kind"] == "scientist.decision_reissue_plan"
            control_store = client.app.state._control_service._control_store
            reissue_job = control_store.get_latest_job_by_run(reissue_result["reissued_run_id"])
            assert reissue_job is not None and reissue_job.state == "pending"
            reissue_event = control_store.get_job_created_event_payload(reissue_job.job_id)
            assert reissue_event["execution_scope"]["actor_subject"] == third.effective_subject
            assert reissue_event["creator_evidence"]["permission"] == reissue.value
            assert reissue_event["reissue_origin"]["source_run_id"] == baseline_run_id
            reissue_service = client.app.state._control_service
            reissue_admission = _control_job_admission_for(reissue_service, reissue_job.job_id)
            reissue_service._verify_organization_job_actor(reissue_admission)
            overlap, overlap_doc = appointment(
                third,
                "localized-order-overlap-reissue",
                reissue_deny,
                source_fragment=second_fragment,
            )
            assert (
                expanded.appointments.record(overlap, source_document=overlap_doc).outcome
                == "verified"
            )
            default_read = client.get("/api/v1/auth/me", headers=third_headers)
            assert default_read.status_code == 200 and "selected_fragment" not in default_read.text
            assert first_fragment not in default_read.text
            approved_read = client.get(
                "/api/v1/auth/me",
                headers=third_headers,
                params={"include_appointment_fragments": True},
            )
            assert approved_read.status_code == 200, approved_read.text
            applicable = approved_read.json()["organization_authority"]
            primary_read = next(
                row
                for row in applicable["appointments"]
                if row["appointment_id"] == primary.appointment.appointment_id
            )
            assert primary_read["selected_fragment"] == first_fragment
            assert (
                primary_read["document_sha256"] == hashlib.sha256(primary_doc.encode()).hexdigest()
            )
            assert primary_read["expires_at"]
            assert applicable["action_status"][review.value] == "organization_appointment_verified"
            assert applicable["action_status"][reissue.value] == "organization_appointment_conflict"
            with client.websocket_connect(path, headers=third_headers) as localized_review:
                assert localized_review.receive_json()["review_id"] == "training-case"
            with pytest.raises(
                ControlJobExecutionAdmissionError, match="organization_appointment_conflict"
            ):
                reissue_service._verify_organization_job_actor(reissue_admission)
            disputed = request_reissue()
            assert disputed.status_code == 403, disputed.text
            assert disputed.json()["code"] == "organization_appointment_conflict"
            rendered = client.post(
                render_path,
                headers={**third_headers, "Content-Type": "application/json"},
                content=render_payload,
            )
            assert rendered.status_code == 200, rendered.text
            rendered_document = rendered.json()["document"]
            assert rendered_document["status"] == "draft"
            assert rendered_document["packet_id"] == str(reissue_packet.artifact_id)

            def publish_correction():
                payload = publication_payload
                assertion = _sign_action(
                    third,
                    now=now,
                    permission=publish,
                    resource_kind=_PUBLICATION_KIND,
                    authority=BindingAuthority.REQUEST_BOUND,
                    path=_PUBLICATION_PATH,
                    step_up_class=StepUpClass.PUBLICATION,
                    body=payload,
                    selectors=tuple(
                        (field, publication_body[field])
                        for field in ("source_ref", "dependency_keys", "dedupe_key")
                    ),
                )
                return client.post(
                    _PUBLICATION_PATH,
                    content=payload,
                    headers={
                        **third_headers,
                        "X-PolicyOS-Step-Up": assertion,
                        "Content-Type": "application/json",
                    },
                )

            published = publish_correction()
            assert published.status_code == 200, published.text
            assert published.json()["affected_packets"] == [str(validity_packet.artifact_id)]
            publish_readback = DecisionValidityService(store).get_summary(
                str(validity_packet.artifact_id), force=True
            )
            assert publish_readback["status"] == "requires_human_review"

            expired_orders = (
                (
                    "localized-order-primary-review",
                    review_allow,
                ),
                (
                    "localized-order-primary-reissue",
                    reissue_allow,
                ),
                (
                    "localized-order-primary-render",
                    render_allow,
                ),
                (
                    "localized-order-primary-publish",
                    publish_allow,
                ),
            )
            for appointment_id, action in expired_orders:
                expired, expired_doc = appointment(
                    third,
                    appointment_id,
                    action,
                    revision=2,
                    expired=True,
                    source_fragment=first_fragment,
                )
                assert (
                    expanded.appointments.record(expired, source_document=expired_doc).outcome
                    == "verified"
                )
            withdrawn, withdrawn_doc = appointment(
                third,
                "localized-order-unproved-delegation",
                unproved_render_action,
                revision=2,
                verified=False,
                cancelled=True,
                source_fragment=first_fragment,
            )
            assert (
                expanded.appointments.record(withdrawn, source_document=withdrawn_doc).outcome
                == "review_required"
            )
            expired_me = client.get("/api/v1/auth/me", headers=third_headers)
            assert expired_me.status_code == 200, expired_me.text
            expired_view = expired_me.json()
            current_orders = {
                row["appointment_id"]: row
                for row in expired_view["organization_authority"]["appointments"]
            }
            for order_id, action in expired_orders:
                row = current_orders[order_id]
                assert row["actions"][0]["permission"] == action.permission.value
                assert row["status"] == "review_required"
                assert row["reason"] == "organization_appointment_expired"
                assert row["actions"][0]["status"] == "review_required"
            assert (
                current_orders["localized-order-unproved-delegation"]["status"] == "review_required"
            )
            assert publish.value not in expired_view["permissions"]
            old_order = client.post(
                render_path,
                headers={**third_headers, "Content-Type": "application/json"},
                content=render_payload,
            )
            assert old_order.status_code == 403, old_order.text
            assert old_order.json()["code"] == "organization_appointment_not_current"
            held_publish = publish_correction()
            assert held_publish.status_code == 403, held_publish.text
            assert held_publish.json()["code"] == "organization_appointment_not_current"
            assert client.get("/api/v1/auth/me", headers=third_headers).status_code == 200
            third_disabled = expanded.apply_membership(
                _member(third, feeds[2], revision=3, state="inactive", groups=frozenset())
            )
            third_committed = perf_counter()
            assert expanded.apply_membership(right_group) == third_disabled
            third_held = client.get("/api/v1/auth/me", headers=third_headers)
            third_denial_seconds = perf_counter() - third_committed
            assert third_held.status_code == 403, third_held.text
            assert third_held.json()["code"] == "organization_membership_inactive"
            third_removed = expanded.apply_membership(
                _member(third, feeds[2], revision=4, state="removed", groups=frozenset())
            )
            assert expanded.apply_membership(right_group) == third_removed
            assert client.get("/api/v1/auth/me", headers=third_headers).status_code == 403
            assert client.get("/api/v1/auth/me", headers=headers_b).status_code == 200

        rotated = OrganizationAuthorityLedger(ledger_path, membership_sources=sources)
        assert launch in rotated.appointments.governed_actions(tenant_id, cell.cell_id)
        old_claim = rotated.appointments.decide(
            tenant_id,
            cell.cell_id,
            first.effective_subject,
            launch,
            resource_kind=launch_allow.resource_kind,
            resource_id=launch_allow.resource_id,
        )
        assert old_claim is not None and old_claim.status == "review_required"
        (tmp_path / "organization-authority-witness.json").write_text(
            json.dumps(
                {
                    "issuer_qualified_subjects": [
                        first.effective_subject,
                        second.effective_subject,
                        third.effective_subject,
                    ],
                    "same_tenant": tenant_id,
                    "cell_id": cell.cell_id,
                    "group_revision": changed.source_revision,
                    "revoked_revision": removed.source_revision,
                    "revocation_recorded_at": removed.recorded_at.isoformat(),
                    "api_revocation_seconds": seconds_to_denial,
                    "websocket_revocation_seconds": seconds_to_socket_close,
                    "worker_revocation_seconds": seconds_to_worker_denial,
                    "websocket_close_code": closed.value.code,
                    "editorial_draft": edited.json()["scenario"]["id"],
                    "outward_render_denial": outward_denied.json()["code"],
                    "reissue_denial": reissue_denied.json()["code"],
                    "job_state": record.state,
                    "worker_revocation_reason": record.progress["failure_code"],
                    "appointment_decisions": a.json()["organization_authority"]["action_status"],
                    "third_issuer": {
                        "issuer": third.issuer,
                        "source_revision": 2,
                        "unmapped_display_group_roles": sorted(wrong_group.roles),
                        "admitted_group_id": third_group,
                        "inactive_revision": third_disabled.source_revision,
                        "removed_revision": third_removed.source_revision,
                        "same_session_denial_seconds": third_denial_seconds,
                        "same_session_refusal": third_held.json()["code"],
                    },
                    "manual_channel": {
                        "tenant": manual_tenant_id,
                        "issuer": manual.issuer,
                        "identity": manual_me.json()["user_id"],
                        "source_revision": 0,
                        "roles": manual_me.json()["roles"],
                    },
                    "changed_order": {
                        "source_sha256": primary_read["document_sha256"],
                        "line": primary.appointment.first_line,
                        "fragment": primary_read["selected_fragment"],
                        "review_presence": "training-case",
                        "reissued_run_id": reissue_result["reissued_run_id"],
                        "reissue_plan": reissue_result["reissue_plan_ref"],
                        "reissue_job_id": reissue_job.job_id,
                        "reissue_job_state": reissue_job.state,
                        "reissue_conflict": disputed.json()["code"],
                        "rendered_draft_packet": rendered_document["packet_id"],
                        "expired_order_hold": old_order.json()["code"],
                        "publication_affected_packets": published.json()["affected_packets"],
                        "publication_readback_status": publish_readback["status"],
                        "expired_publication_hold": held_publish.json()["code"],
                    },
                },
                indent=2,
            ),
            encoding="utf-8",
        )
