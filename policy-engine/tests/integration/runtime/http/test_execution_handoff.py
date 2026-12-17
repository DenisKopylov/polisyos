"""Open and execute exact work instructions through independent local roles."""

from __future__ import annotations

import base64
import hashlib
import json
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from polisyos.core.artifacts import ArtifactRef, FileSystemCAS
from polisyos.core.contracts import SelectedArtifactRef
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.run.context import RunContext
from polisyos.core.security.cell import CellSpec, CellTier, TenantSpec
from polisyos.core.security.identity import SPIFFEIdentityProvider
from polisyos.core.security.registry import CellRegistry
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.runtime.http import temporary_artifact_egress
from polisyos.runtime.http.app import create_runtime_api_app
from polisyos.runtime.http.authorization import DeploymentPrincipalGrantResolver
from polisyos.runtime.http.deployment_security import ServicePrincipalGrant
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.services import temporary_artifact_grants
from polisyos.runtime.http.services.temporary_artifact_grants import (
    ArtifactDeliveryReceipt,
    ArtifactGrantRecipient,
    LocalArtifactGrantStore,
    TemporaryArtifactGrant,
)
from polisyos.runtime.quality.execution_handoff import (
    ExecutionHandoffApproval,
    ExecutionHandoffDelivery,
    ExecutionHandoffRead,
    ExecutionHandoffRequest,
    ExecutionHandoffTrust,
    ExecutionInstruction,
    persist_execution_handoff_approval,
)
from polisyos.runtime.quality.institutional_event_intake import (
    InstitutionalEventScope,
    InstitutionalExecution,
    execute_institutional_event_intake,
)
from polisyos.runtime.quality.rollout_evaluation import (
    RolloutEvaluationRequest,
    execute_rollout_evaluation,
)
from polisyos.runtime.quality.study_protocol import execute_study_protocol
from tests._helpers.institutional_event_intake import (
    InstitutionalIntakeFixture,
    InstitutionalTestSigner,
)
from tests._helpers.legal_action_applicability import LEGAL_SCOPE
from tests._helpers.runtime_http import _finalize_fixture_run
from tests._helpers.study_protocol import make_study_case
from tests.unit.runtime.http.test_temporary_artifact_grants import _LocalPolicy
from tests.unit.runtime.quality.test_rollout_evaluation import _AS_OF, _basis, _profile
from tools.ops_runners.runtime_cli import main

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx import Response

    from polisyos.runtime.quality.study_protocol import StudyProtocolRequest, StudyProtocolTrust


_REPO = Path(__file__).resolve().parents[4]
_PURPOSE = "execution_handoff"
_PUBLISHER = "local-decision-publisher"
_OPERATOR = "independent-local-grant-operator"
_ORIGINAL = datetime(2026, 1, 31, 8, 45, tzinfo=UTC)
_REVISED = _ORIGINAL + timedelta(days=2)
_WORK_ROWS = (
    {"record": "case-1", "status": "eligible"},
    {"record": "case-2", "status": "eligible"},
    {"record": "case-3", "status": "pending-consent"},
    {"record": "case-4", "status": "ineligible"},
)
_EXCLUSION_RULE = (
    "Discard a row exactly when its status matches a value in exclusions. "
    "Keep every other row in input order. "
)
_EXECUTION_WINDOW = (
    "Execute within [allowed_from, allowed_until). "
    "The planned_on date identifies the source day for the modeled capacity."
)

# The child process receives only its test credential, delivered bytes and a miniature work set.
# The inputs deliberately contain an excluded row. No project modules or owner data are available.
_EXECUTOR = """
import base64
import hashlib
import json
import sys
from datetime import datetime
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()

work = json.load(sys.stdin)
raw = base64.b64decode(work["payload"])
packet = json.loads(raw)
key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(work["receipt_key"]))
receipt = {
    "delivery_id": work["delivery_id"],
    "observed_at": work["observed_at"],
    "payload_sha256": hashlib.sha256(raw).hexdigest(),
}
receipt["signature_hex"] = key.sign(canonical({
    "type": "polisyos.artifact_delivery_receipt.v1", **receipt
})).hex()
completed = {}
evidence = []
for step in packet["steps"] if work["perform"] else []:
    note = step["instruction"]
    operation = work["operations"][note["accountable_role"]]
    code = note["action_id"]
    prior = [completed[dep] for dep in note["depends_on"]]
    when = datetime.fromisoformat(operation["at"])
    assert datetime.fromisoformat(note["allowed_from"]) <= when
    assert when < datetime.fromisoformat(note["allowed_until"])
    assert all(datetime.fromisoformat(dep["at"]) < when for dep in prior)
    pool = prior[-1]["rows"] if prior else work["rows"]
    rows = [row for row in pool if row["status"] not in note["exclusions"]]
    assert len(rows) >= note["minimum_units"]
    completed[code] = {
        "action": code, "at": operation["at"], "rows": rows,
        "units": len(rows), "depends_on": note["depends_on"],
        "role": note["accountable_role"], "separate_decision": note["external_decision"],
        "excluded": len(pool) - len(rows),
    }
    evidence.append(completed[code])
result = {"revision": packet["revision"], "evidence": evidence, "receipt": receipt}
print(json.dumps({
    "result": result, "executor_signature": key.sign(canonical(result)).hex(),
}, sort_keys=True))
"""


class _DeliveryClock(datetime):
    current = _ORIGINAL

    @classmethod
    def now(cls, tz: object = None) -> datetime:
        return cls.current if tz is not None else cls.current.replace(tzinfo=None)


def _selected(ref: ArtifactRef) -> SelectedArtifactRef:
    return SelectedArtifactRef.model_validate(ref.model_dump(mode="json"))


def _cli(
    directory: Path,
    store: FileSystemCAS,
    name: str,
    value: ExecutionHandoffRequest | SelectedArtifactRef,
    trust: ExecutionHandoffTrust,
    capsys: pytest.CaptureFixture[str],
) -> ExecutionHandoffRead:
    source = directory / f"{name}.input.json"
    config = directory / f"{name}.trust.json"
    source.write_text(value.model_dump_json(indent=2), encoding="utf-8")
    config.write_text(trust.model_dump_json(indent=2), encoding="utf-8")
    capsys.readouterr()
    assert (
        main(
            [
                "scientist",
                "review-execution-handoff",
                "--cas-root",
                str(store.root),
                "--trust",
                str(config),
                "--request" if isinstance(value, ExecutionHandoffRequest) else "--read",
                str(source),
            ]
        )
        == 0
    )
    output = capsys.readouterr()
    (directory / f"{name}.output.json").write_text(output.out, encoding="utf-8")
    return ExecutionHandoffRead.model_validate_json(output.out)


def _instructions(delivery_at: datetime, *, revised: bool) -> tuple[ExecutionInstruction, ...]:
    return (
        ExecutionInstruction(
            action_id="a",
            accountable_role="eligibility operator",
            instruction=(
                f"{_EXCLUSION_RULE}Save the selected work-set rows for action b. "
                f"{_EXECUTION_WINDOW}"
            ),
            allowed_from=delivery_at + timedelta(hours=1),
            allowed_until=delivery_at + timedelta(hours=3),
            minimum_units=2,
            external_decision="The institutional owner must adopt the approved eligibility rule.",
            exclusions=("ineligible", "pending-consent") if revised else ("ineligible",),
        ),
        ExecutionInstruction(
            action_id="b",
            accountable_role="fulfillment operator",
            instruction=(
                f"Use the selected rows from action a. {_EXCLUSION_RULE}"
                f"Write the fulfillment register. {_EXECUTION_WINDOW}"
            ),
            depends_on=("a",),
            allowed_from=delivery_at + timedelta(days=1, hours=1),
            allowed_until=delivery_at + timedelta(days=1, hours=3),
            minimum_units=2,
            external_decision="The delivery authority separately permits operational fulfillment.",
            exclusions=("withdrawn",),
        ),
    )


def _exercise_recipient(
    downloaded: Response, key: Ed25519PrivateKey, delivery_at: datetime, *, perform: bool
) -> dict:
    completed = subprocess.run(
        [sys.executable, "-I", "-B", "-c", _EXECUTOR],
        input=json.dumps(
            {
                "payload": base64.b64encode(downloaded.content).decode(),
                "perform": perform,
                "delivery_id": downloaded.headers["X-PolicyOS-Delivery-Id"],
                "observed_at": delivery_at.isoformat().replace("+00:00", "Z"),
                "receipt_key": key.private_bytes_raw().hex(),
                "operations": {
                    "eligibility operator": {"at": (delivery_at + timedelta(hours=2)).isoformat()},
                    "fulfillment operator": {
                        "at": (delivery_at + timedelta(days=1, hours=2)).isoformat()
                    },
                },
                "rows": _WORK_ROWS,
            }
        ),
        text=True,
        capture_output=True,
        check=True,
        timeout=30,
    )
    read = json.loads(completed.stdout)
    key.public_key().verify(
        bytes.fromhex(read["executor_signature"]),
        json.dumps(read["result"], sort_keys=True, separators=(",", ":")).encode(),
    )
    return read


@dataclass(frozen=True)
class _SourceWorld:
    """Exact native program and study request in a scoped local fixture."""

    cell: CellSpec
    store: FileSystemCAS
    trajectory_ref: ArtifactRef
    study_request: StudyProtocolRequest
    study_trust: StudyProtocolTrust


def _source_world(tmp_path: Path, tenant: str) -> _SourceWorld:
    cell = CellSpec(tier=CellTier.SHARED, region="us-gov-west-1")
    store = FileSystemCAS(tmp_path / "handoff-cas", tenant_id=tenant, cell_id=cell.cell_id)
    source_root = tmp_path / "existing-source-program"
    source_root.mkdir()
    _, trajectory_ref, rollout_trust = _basis(source_root, store=store)
    rollout = execute_rollout_evaluation(
        store,
        RolloutEvaluationRequest(trajectory_ref=trajectory_ref, as_of=_AS_OF, profile=_profile()),
        trust=rollout_trust,
    )
    case = make_study_case(store, rollout_ref=rollout, trajectory_trust=rollout_trust.trajectory)
    return _SourceWorld(cell, store, trajectory_ref, case.request, case.trust)


@dataclass(frozen=True)
class _DeliveredHandoff:
    """Protected delivery evidence for two signed editions of the same case."""

    store: FileSystemCAS
    trust: ExecutionHandoffTrust
    original: ExecutionHandoffRead
    revised: ExecutionHandoffRead
    old_receipt: ArtifactDeliveryReceipt
    new_receipt: ArtifactDeliveryReceipt
    old_stages: list[dict]
    new_stages: list[dict]


def _deliver_handoff(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> _DeliveredHandoff:
    """Release, download and execute two signed editions using their appointed recipient."""
    journal = LocalArtifactGrantStore(tmp_path / "L10.05-grants.sqlite")
    journal.initialize()
    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    monkeypatch.setenv("POLISYOS_LOCAL_ARTIFACT_GRANTS_DB", str(journal.path))
    monkeypatch.setenv("POLISYOS_ENABLE_DEV_FIXTURE_IDENTITY", "0")
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
    monkeypatch.setenv("POLISYOS_CONTROL_STATE_STORE_BACKEND", "sqlite")
    monkeypatch.setenv("POLISYOS_CONTROL_SQLITE_PATH", str(tmp_path / "control.sqlite"))
    monkeypatch.setenv("POLISYOS_RESEARCH_ALLOW_LOCAL_CONTROL_PLANE", "1")
    monkeypatch.setattr(temporary_artifact_grants, "datetime", _DeliveryClock)
    monkeypatch.setattr(temporary_artifact_egress, "datetime", _DeliveryClock)
    issuer, audience, kid = "https://local-identity.test/issuer", "polisyos-web", "issuer-key"
    identity_key = Ed25519PrivateKey.generate()
    provider = SPIFFEIdentityProvider(
        keycloak_issuer_url=issuer,
        keycloak_jwks_uri=f"{issuer}/jwks",
        expected_audience=audience,
        allowed_jwt_kids=frozenset({kid}),
    )
    local_jwks = SimpleNamespace(
        get_signing_key_from_jwt=lambda _: SimpleNamespace(key=identity_key.public_key())
    )
    monkeypatch.setattr(provider, "_get_jwks_client", lambda _: local_jwks)
    tenant = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    world = _source_world(tmp_path, tenant)
    cell, store, trajectory_ref = world.cell, world.store, world.trajectory_ref
    registry = CellRegistry()
    registry.register_cell(cell)
    registry.register_tenant(
        TenantSpec(tenant_id=tenant, name="executor-tenant", region=cell.region), cell.cell_id
    )
    recipient = ArtifactGrantRecipient(
        issuer=issuer,
        audience=audience,
        subject="local-independent-executor",
        tenant_id=tenant,
        cell_id=cell.cell_id,
    )
    study_ref = execute_study_protocol(
        store,
        world.study_request.model_copy(
            update={
                "exposure_ref": None,
                "outcome_refs": (),
                "known_at": _ORIGINAL - timedelta(minutes=3),
            }
        ),
        trust=world.study_trust,
    )
    publisher = InstitutionalTestSigner(_PUBLISHER)
    trust = ExecutionHandoffTrust(
        recipient=recipient,
        publisher_id=publisher.identity,
        publisher_public_key_pem=publisher.pem,
        publisher_from=_ORIGINAL - timedelta(days=1),
        publisher_until=_REVISED + timedelta(days=30),
        study=world.study_trust,
        grant_operator_id=_OPERATOR,
        delivery_journal=journal.path,
    )
    subjects = (recipient.subject, "unappointed-local-reader")
    role_grants = [
        ServicePrincipalGrant(
            issuer=issuer,
            audience=audience,
            subject=subject,
            tenant_id=tenant,
            cell_id=cell.cell_id,
            permissions=frozenset({RuntimePermission.ARTIFACTS_TEMPORARY_READ}),
        )
        for subject in subjects
    ]

    def prepare_app() -> FastAPI:
        app = create_runtime_api_app(
            cas_root=store.root,
            core_runs_root=store.root / "runs",
            enable_security_middlewares=True,
            identity_provider=provider,
            cell_registry=registry,
            opa_client=_LocalPolicy(),
            repo_root=_REPO,
        )
        app.state.runtime_deployment_principal_grants = DeploymentPrincipalGrantResolver(
            (grant.identity_key, grant.permissions) for grant in role_grants
        )
        return app

    def release(
        label: str,
        at: datetime,
        revision: int,
        previous: SelectedArtifactRef | None,
        instructions: tuple[ExecutionInstruction, ...] | None = None,
    ) -> ExecutionHandoffRead:
        approval = ExecutionHandoffApproval(
            handoff_id="district-access-execution-order-control",
            revision=revision,
            previous_ref=previous,
            recipient=recipient,
            jurisdiction=LEGAL_SCOPE.jurisdiction,
            population="district-access-participants",
            trajectory_ref=_selected(trajectory_ref),
            study_ref=_selected(study_ref),
            issued_at=at - timedelta(minutes=2),
            instructions=_instructions(at, revised=revision > 1)
            if instructions is None
            else instructions,
        )
        signed_ref = publisher.sign(store, persist_execution_handoff_approval(store, approval))
        return _cli(
            tmp_path,
            store,
            label,
            ExecutionHandoffRequest(approval_ref=_selected(signed_ref)),
            trust,
            capsys,
        )

    original = release("01-original", _ORIGINAL, 1, None)
    revised = release("02-revised", _REVISED, 2, original.result_ref)
    revised_instructions = _instructions(_REVISED, revised=True)
    with pytest.raises(ValueError, match="execution_handoff_action_order_or_window_mismatch"):
        release(
            "02-reversed-order",
            _REVISED,
            2,
            original.result_ref,
            tuple(reversed(revised_instructions)),
        )
    assert original.package.revised_actions == ()
    assert revised.package.revised_actions == ("a", "b")
    assert revised.package.previous_ref == original.result_ref
    assert revised.package.steps[0].instruction.exclusions == ("ineligible", "pending-consent")
    assert (
        revised.package.steps[0].instruction.allowed_from
        > original.package.steps[0].instruction.allowed_until
    )
    assert revised.package.steps[1].instruction.depends_on == ("a",)
    assert tuple(step.planned_on for step in revised.package.steps) == tuple(
        step.planned_on for step in original.package.steps
    )
    assert all(
        step.planned_on < step.instruction.allowed_from.date() for step in revised.package.steps
    )
    assert all(
        step.planned_people_for_group > 0 and step.shared_operator_minutes > 0
        for step in revised.package.steps
    )
    with tenant_scope(None, tenant_id=tenant, cell_id=cell.cell_id):
        registry_bundle = build_default_registry_bundle(store, return_selected_profile=True)
        run = RunContext.start(
            store=store,
            registry_bundle=registry_bundle.bundle_ref,
            run_id=f"R_l10_executor_handoff_{revised.result_ref.artifact_id.hex[:12]}",
            tenant_id=tenant,
            cell_id=cell.cell_id,
        )
        run.add_output(original.result_ref)
        run.add_output(revised.result_ref)
        _finalize_fixture_run(run, tenant_id=tenant, cell_id=cell.cell_id, status="completed")

    def receive(
        client: TestClient,
        package_ref: SelectedArtifactRef,
        at: datetime,
        grant_id: str,
        *,
        check_identity: bool = False,
        perform: bool = True,
    ) -> tuple[ArtifactDeliveryReceipt, list[dict]]:
        _DeliveryClock.current = at
        key = Ed25519PrivateKey.generate()
        journal.issue(
            TemporaryArtifactGrant(
                grant_id=grant_id,
                recipient=recipient,
                artifact_ref=package_ref,
                purpose=_PURPOSE,
                issued_at=at - timedelta(minutes=1),
                expires_at=at + timedelta(minutes=30),
                issued_by=_OPERATOR,
                appointment_ref=f"independent-appointment:{grant_id}",
                recipient_receipt_key_hex=key.public_key().public_bytes_raw().hex(),
            )
        )
        path = f"/api/v1/artifacts/{package_ref.artifact_id}/download"
        params = {"manifest_profile_sha256": package_ref.manifest_profile_sha256}

        def get(actor: str) -> Response:
            now = datetime.now(UTC)
            token = jwt.encode(
                {
                    "iss": issuer,
                    "aud": audience,
                    "sub": actor,
                    "tenant_id": tenant,
                    "cell_id": cell.cell_id,
                    "jti": f"{grant_id}-{actor}",
                    "iat": now - timedelta(seconds=1),
                    "exp": now + timedelta(minutes=5),
                },
                identity_key,
                algorithm="EdDSA",
                headers={"kid": kid},
            )
            return client.get(
                path,
                params=params,
                headers={
                    "Accept": "application/json",
                    "Authorization": f"Bearer {token}",
                    "X-Tenant-ID": tenant,
                    "X-PolicyOS-Artifact-Grant": grant_id,
                    "X-PolicyOS-Artifact-Purpose": _PURPOSE,
                },
            )

        if check_identity:
            assert get(subjects[1]).status_code in {403, 404}
        response = get(recipient.subject)
        assert response.status_code == 200, response.content
        assert response.headers["Cache-Control"] == "no-store"
        assert hashlib.sha256(response.content).hexdigest() == package_ref.artifact_id.hex
        trace = _exercise_recipient(response, key, at, perform=perform)
        receipt = ArtifactDeliveryReceipt.model_validate(trace["result"]["receipt"])
        _DeliveryClock.current = at + timedelta(seconds=1)
        journal.reconcile_receipt(receipt)
        journal.reconcile_receipt(receipt)
        binding, history = journal.read_delivery_history(receipt.delivery_id)
        assert binding.grant.recipient == recipient
        assert binding.grant.issued_by == _OPERATOR
        assert [event.phase for event in history] == ["prepared", "possibly_started", "confirmed"]
        assert history[-1].receipt == receipt
        assert (
            history[0].recorded_at
            <= history[1].recorded_at
            <= receipt.observed_at
            < history[2].recorded_at
        )
        (tmp_path / f"{grant_id}.packet.json").write_bytes(response.content)
        (tmp_path / f"{grant_id}.executor.json").write_text(
            json.dumps(trace, indent=2), encoding="utf-8"
        )
        (tmp_path / f"{grant_id}.journal.json").write_text(
            json.dumps(
                {
                    "binding": binding.model_dump(mode="json"),
                    "events": [event.model_dump(mode="json") for event in history],
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        return receipt, trace["result"]["evidence"]

    with TestClient(prepare_app()) as client:
        old_receipt, old_stages = receive(
            client, original.result_ref, _ORIGINAL, "original-operator"
        )
    # The recipient's fresh process also sees the original under a separate exact appointment.
    with TestClient(prepare_app()) as client:
        new_receipt, new_stages = receive(
            client, revised.result_ref, _REVISED, "revised-operator", check_identity=True
        )
        audit_receipt, audit_stages = receive(
            client, original.result_ref, _REVISED, "historical-operator", perform=False
        )
    assert audit_receipt.payload_sha256 == old_receipt.payload_sha256
    assert len({audit_receipt.delivery_id, old_receipt.delivery_id, new_receipt.delivery_id}) == 3
    assert not audit_stages
    assert old_receipt.observed_at < new_receipt.observed_at == audit_receipt.observed_at
    assert [stage["action"] for stage in old_stages] == ["a", "b"]
    assert [stage["action"] for stage in new_stages] == ["a", "b"]
    assert [stage["units"] for stage in old_stages] == [3, 3]
    assert [stage["units"] for stage in new_stages] == [2, 2]
    assert [[row["record"] for row in stage["rows"]] for stage in old_stages] == [
        ["case-1", "case-2", "case-3"],
        ["case-1", "case-2", "case-3"],
    ]
    assert [[row["record"] for row in stage["rows"]] for stage in new_stages] == [
        ["case-1", "case-2"],
        ["case-1", "case-2"],
    ]
    assert new_stages[1]["depends_on"] == ["a"]
    assert new_stages[0]["separate_decision"] and new_stages[1]["separate_decision"]
    (tmp_path / "task-rows.json").write_text(json.dumps(_WORK_ROWS, indent=2), encoding="utf-8")
    return _DeliveredHandoff(
        store, trust, original, revised, old_receipt, new_receipt, old_stages, new_stages
    )


def test_external_executor_receipt_and_stage_evidence_stay_distinct_across_reissue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Vary substantive institutional facts after delivering two signed editions."""
    delivered = _deliver_handoff(tmp_path, monkeypatch, capsys)
    store, trust = delivered.store, delivered.trust
    recipient = trust.recipient

    # Scope is rebuilt from the verified grant, even if an injected store
    # advertises a recipient factory that ignores the requested ownership.
    from polisyos.runtime.quality.execution_handoff import read_execution_handoff

    unscoped = FileSystemCAS(store.root)

    def shadow_scope(*args, **kwargs):
        pytest.fail("handoff delegated ownership to an instance override")

    monkeypatch.setattr(unscoped, "for_tenant", shadow_scope)
    reopened = read_execution_handoff(unscoped, delivered.revised.result_ref, trust=trust)
    assert reopened.package == delivered.revised.package

    def assess(
        label: str,
        result: ExecutionHandoffRead,
        receipt: ArtifactDeliveryReceipt,
        stages: list[dict] | None,
        *,
        wrong_stage: bool = False,
        reopen: bool = False,
    ) -> ExecutionHandoffRead:
        selected = result.result_ref
        packet = result.package
        basis_ref = None
        assessment_trust = trust
        if stages is not None:
            intake_scope = InstitutionalEventScope(
                tenant_id=recipient.tenant_id,
                cell_id=recipient.cell_id,
                case_id=packet.case_id,
                policy_ref=ArtifactRef.model_validate(selected.model_dump(mode="json")),
                action_id=packet.handoff_id,
                jurisdiction=packet.jurisdiction,
                territory=packet.territory,
                population=packet.population,
                purpose=_PURPOSE,
                recipient=recipient.subject,
                audience="executor",
            )
            intake = InstitutionalIntakeFixture(
                store,
                intake_scope,
                start=receipt.observed_at - timedelta(minutes=5),
            )
            source = intake.add_source(f"{label}-operations")
            time = receipt.observed_at + timedelta(minutes=1)
            act = source.record(
                source.act(time, norm_id="fixture-adoption", provision_id="1"), received_at=time
            )
            for stage in stages:
                event_at = datetime.fromisoformat(stage["at"])
                action = "c" if wrong_stage and stage["action"] == "a" else stage["action"]
                source.record(
                    InstitutionalExecution(
                        operation_code=action, units=stage["units"], act_ref=act
                    ),
                    received_at=event_at,
                )
            cutoff = datetime.fromisoformat(stages[-1]["at"]) + timedelta(minutes=1)
            source.seal(cutoff)
            institution_trust = intake.trust()
            basis_ref = _selected(
                execute_institutional_event_intake(
                    store,
                    intake.request(cutoff),
                    trust=institution_trust,
                )
            )
            assessment_trust = trust.model_copy(update={"institutional": institution_trust})
        proof = _cli(
            tmp_path,
            store,
            label,
            ExecutionHandoffRequest(
                delivery=ExecutionHandoffDelivery(
                    package_ref=selected,
                    delivery_id=receipt.delivery_id,
                    institutional_intake_ref=basis_ref,
                )
            ),
            assessment_trust,
            capsys,
        )
        if reopen:
            assert (
                _cli(tmp_path, store, f"{label}-reopen", proof.result_ref, assessment_trust, capsys)
                == proof
            )
        assert proof.review is not None
        assert proof.review.receipt_status == "confirmed_delivery"
        assert proof.review.request.delivery_id == receipt.delivery_id
        return proof

    historic = assess(
        "03-historic-confirmed", delivered.original, delivered.old_receipt, delivered.old_stages
    )
    current = assess(
        "04-revised-confirmed",
        delivered.revised,
        delivered.new_receipt,
        delivered.new_stages,
        reopen=True,
    )
    delivery_only = assess(
        "05-revised-receipt-alone", delivered.revised, delivered.new_receipt, None
    )
    wrong_stage = assess(
        "06-revised-wrong-stage",
        delivered.revised,
        delivered.new_receipt,
        delivered.new_stages,
        wrong_stage=True,
    )
    assert historic.review and current.review and delivery_only.review and wrong_stage.review
    assert all(
        step.status == "verified_local_execution" and step.execution_ref
        for proof in (historic, current)
        for step in proof.review.steps
    )
    assert [step.status for step in delivery_only.review.steps] == ["execution_not_established"] * 2
    assert [(step.status, step.reason) for step in wrong_stage.review.steps] == [
        ("execution_not_established", "independently_signed_execution_required"),
        ("execution_not_established", "prerequisite_execution_unverified"),
    ]
    assert current.review.request.delivery_id == delivery_only.review.request.delivery_id
    assert wrong_stage.review.request.delivery_id == delivery_only.review.request.delivery_id
    with pytest.raises(ValueError, match="execution_handoff_delivery_subject_mismatch"):
        _cli(
            tmp_path,
            store,
            "07-revised-using-original-receipt",
            ExecutionHandoffRequest(
                delivery=ExecutionHandoffDelivery(
                    package_ref=delivered.revised.result_ref,
                    delivery_id=delivered.old_receipt.delivery_id,
                ),
            ),
            trust,
            capsys,
        )
