"""Read retained source provenance after an authentic managed candidate interruption."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from polisyos.core.artifacts import FileSystemCAS, artifact_ref_identity_key
from polisyos.core.contracts import DataSnapshotRef
from polisyos.core.security import (
    AccessScope,
    CellRegistry,
    CellSpec,
    CellTier,
    PIIAccessLevel,
    PolicyOSRole,
    SPIFFEIdentityProvider,
    TenantSpec,
    tenant_scope,
)
from polisyos.fabric.ingestion.private_source import PrivateSourceLocation, PrivateSourceService
from polisyos.fabric.ingestion.source_rights import (
    SignedSourceUseGrant,
    SourceDateWindow,
    SourceHolder,
    SourceRecipient,
    SourceRightsJournal,
    SourceUseGrant,
)
from polisyos.runtime.http.app import create_runtime_api_app
from polisyos.runtime.http.services.adapters.core_run import load_terminal_core_run_source
from polisyos.runtime.http.services.source_retirement import SourceRetirementService
from polisyos.scientist.orchestration.llm._n4_request import _read_payload
from tests._helpers.candidate_cycle_source_profile import (
    build_candidate_cycle_catalog_serving_source,
)
from tests._helpers.control_worker import dispatch_one_control_job
from tests._helpers.controlled_candidate_profile import (
    ControlledCandidateGateway,
    SyntheticCandidateProviderProfile,
    _controlled_procurement_recording,
    _current_compiler_problem,
    synthetic_controlled_candidate_provider_profile,
)
from tests._helpers.generic_n4_served_replay import _RECORDING_ID, REPO_ROOT
from tests.integration.runtime.http.test_control_job_status_audience import _CanonicalPolicy
from tests.integration.runtime.http.test_nl_reviewed_source_claims import (
    _ISSUER,
    _QUESTION,
    _SUBJECT,
    _TENANT,
    _frames,
    _headers,
)
from tests.integration.runtime.http.test_source_retirement import _signed_revocation
from tools.quality.validation import check_layer3_gy_design_generation_contract as n4_contract

_SOURCE = b"observed,value\n2025-12-30,78502341\n2025-12-31,78502342\n"
_OUTAGE = ["draft", "drafter_multipass", "drafter_multipass", "formalizer"]
_WARNING = "retained_input_only_after_n4_generation_unavailable"


@pytest.mark.integration
def test_interrupted_candidate_exposes_only_current_retained_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Consume a real failed Core attempt under a signed, revocable recipient grant."""
    for name, value in {
        "POLISYOS_EXECUTION_PROFILE": "dev",
        "POLISYOS_CONTROL_WORKER_BACKEND": "external",
        "POLISYOS_CONTROL_STATE_STORE_BACKEND": "sqlite",
        "POLISYOS_CONTROL_SQLITE_PATH": str(tmp_path / "control.sqlite"),
        "POLISYOS_CACHE_HOME": str(tmp_path / "cache"),
        "POLISYOS_LLM_CACHE_TTL_S": "0",
        "POLISYOS_LLM_PROMPT_SANITIZER": "false",
    }.items():
        monkeypatch.setenv(name, value)

    cell = CellSpec(tier=CellTier.SHARED, region="us-gov-west-1", max_tenants=20)
    other_cell = CellSpec(tier=CellTier.SHARED, region="us-gov-east-1", max_tenants=20)
    cells = CellRegistry()
    cells.register_cell(cell)
    cells.register_cell(other_cell)
    cells.register_tenant(
        TenantSpec(tenant_id=_TENANT, name="Synthetic regional fixture", region=cell.region),
        cell.cell_id,
    )
    identity_key = Ed25519PrivateKey.generate()
    identity = SPIFFEIdentityProvider(
        keycloak_issuer_url=_ISSUER,
        keycloak_jwks_uri=f"{_ISSUER}/jwks",
        expected_audience="polisyos-web",
        allowed_jwt_kids=frozenset({"local-test-key"}),
    )
    jwks = SimpleNamespace(
        get_signing_key_from_jwt=lambda _: SimpleNamespace(key=identity_key.public_key())
    )
    monkeypatch.setattr(identity, "_get_jwks_client", lambda _: jwks)
    actor = AccessScope(
        tenant_id=_TENANT,
        cell_id=cell.cell_id,
        principal_type="user",
        user_sub=_SUBJECT,
        roles=frozenset({PolicyOSRole.ANALYST}),
        max_pii_tier=PIIAccessLevel.MEDIUM,
        mfa_verified=True,
    )
    holder_key = Ed25519PrivateKey.generate()
    holder = SourceHolder(
        issuer_id="project-owned-fixture", tenant_id="source-fixture", cell_id="source-archive"
    )
    rights = SourceRightsJournal(
        tmp_path / "source-rights.sqlite",
        holder_keys={holder: holder_key.public_key().public_bytes_raw()},
    )
    now = datetime.now(UTC)
    grant = SourceUseGrant(
        grant_id="managed-outage-observation",
        source_id="managed-outage-fixture",
        source_sha256=f"sha256:{sha256(_SOURCE).hexdigest()}",
        purpose="bounded-research",
        audience="internal",
        window=SourceDateWindow(start=date(2025, 12, 30), end=date(2025, 12, 31)),
        holder=holder,
        recipient=SourceRecipient(tenant_id=_TENANT, cell_id=cell.cell_id, subject=_SUBJECT),
        effects=("read", "derive", "store", "release", "model"),
        rights_revision=1,
        legal_profile="synthetic-project-owned-source",
        storage_profile="protected-workspace",
        issued_at=now - timedelta(seconds=2),
        effective_at=now - timedelta(seconds=1),
        expires_at=now + timedelta(hours=1),
    )
    grant_event = rights.issue(
        SignedSourceUseGrant(
            grant=grant, signature=holder_key.sign(grant.signature_payload()).hex()
        )
    )
    source_file = tmp_path / "observations.csv"
    source_file.write_bytes(_SOURCE)
    source = PrivateSourceService(
        rights,
        (
            PrivateSourceLocation(
                approved_folder=tmp_path,
                relative_file=Path(source_file.name),
                holder=holder,
                source_id=grant.source_id,
                storage_profile=grant.storage_profile,
                date_column="observed",
                value_column="value",
            ),
        ),
    )
    cas = FileSystemCAS(tmp_path / "cas")
    tenant_store = cas.for_tenant(_TENANT, cell.cell_id)
    selected_snapshot = asyncio.run(source.materialize(actor, grant, store=tenant_store))
    source_binding = rights.source_binding_for_ref(selected_snapshot)
    assert source_binding is not None and source_binding.grant_event_sha256 == grant_event
    receipt = DataSnapshotRef.model_validate(selected_snapshot.model_dump(mode="python"))

    recording = next(
        row
        for row in n4_contract._load_recordings(REPO_ROOT)
        if row.get("design_problem_id") == _RECORDING_ID
    )
    base = _current_compiler_problem(recording)
    responses = _controlled_procurement_recording(
        recording, outcome_variable=base.outcome_of_interest.target_variable
    )
    provider = synthetic_controlled_candidate_provider_profile(
        recording, responses, problem=base, evidence_root=tmp_path / "provider"
    )
    with tenant_scope(None, tenant_id=_TENANT, cell_id=cell.cell_id):
        selection = _frames(tenant_store, cell.cell_id, base)["unselected"]
    calls: list[str] = []
    subject: str | None = None
    complete = SyntheticCandidateProviderProfile.completion

    def interrupt_formalization(
        self: SyntheticCandidateProviderProfile,
        request: dict[str, Any],
        *,
        raw_request: bytes,
        compiled_problem_ref: str | None,
    ) -> dict[str, Any]:
        del compiled_problem_ref
        nonlocal subject
        owner = _read_payload(request)
        stage = owner["stage"]
        calls.append(stage)
        assert b"7850234" not in raw_request
        if stage == "draft":
            subject = owner["subject_ref"]
        if stage == "formalizer":
            raise ConnectionAbortedError("controlled local provider closed the connection")
        return complete(self, request, raw_request=raw_request, compiled_problem_ref=subject)

    monkeypatch.setattr(SyntheticCandidateProviderProfile, "completion", interrupt_formalization)
    catalog, _ = build_candidate_cycle_catalog_serving_source(tmp_path)
    runs = tmp_path / "runs"
    with ControlledCandidateGateway() as gateway:
        for name, value in gateway.environment().items():
            monkeypatch.setenv(name, value)
        gateway.set_fixture(responses, problem=base, provider_profile=provider)
        app = create_runtime_api_app(
            cas_root=cas.root,
            core_runs_root=runs,
            repo_root=tmp_path,
            catalog_source_selection=catalog,
            enable_security_middlewares=True,
            allow_fixture_identity=False,
            identity_provider=identity,
            cell_registry=cells,
            opa_client=_CanonicalPolicy(),
            private_source_service=source,
            source_retirement=SourceRetirementService(
                cas=cas,
                rights=rights,
                served_scopes=frozenset({(_TENANT, cell.cell_id)}),
                use_purpose=grant.purpose,
                use_audience=grant.audience,
            ),
        )
        with TestClient(app) as client:
            control = app.state._control_service

            def launch(snapshot: DataSnapshotRef | None) -> tuple[str, str]:
                calls.clear()
                body = {
                    "request": _QUESTION,
                    "llm_model": recording["model_id"],
                    "max_iterations": 1,
                    "context": {"policy_problem_framing": selection.model_dump(mode="json")},
                }
                if snapshot is not None:
                    body["data_source"] = {"data_snapshot_ref": snapshot.model_dump(mode="json")}
                opened = client.post(
                    "/api/v1/control/runs/nl",
                    headers=_headers(identity_key, cell.cell_id),
                    json=body,
                )
                assert opened.status_code == 200, opened.text
                job_id = opened.json()["job_id"]
                assert (
                    dispatch_one_control_job(
                        store=control._control_store,
                        handler=control._process_control_job,
                        expected_job_id=job_id,
                    )
                    == job_id
                )
                job = control._control_store.get_job(job_id)
                assert job is not None and job.state == "completed" and job.attempt == 1, job
                assert job.run_id is not None
                assert job.progress.get("n4_status") == "generation_unavailable", (
                    job.progress,
                    calls,
                )
                assert calls == _OUTAGE
                core_id = job.progress["core_run_id"]
                with tenant_scope(None, tenant_id=_TENANT, cell_id=cell.cell_id):
                    terminal = load_terminal_core_run_source(
                        store=tenant_store, core_runs_root=runs, run_id=core_id
                    )
                assert terminal.manifest.status == "error" and not terminal.manifest.outputs
                assert terminal.manifest.control_job_id == job_id
                assert terminal.manifest.errors == [{"code": "n4_generation_unavailable"}]
                grounds = [ref for ref in terminal.manifest.inputs if ref.kind == receipt.kind]
                assert list(map(artifact_ref_identity_key, grounds)) == (
                    [artifact_ref_identity_key(snapshot)] if snapshot is not None else []
                )
                ledger = control._llm_producer_settlement_store.snapshot_safe()
                events = [
                    row
                    for row in ledger.producer_settlements.values()
                    if row.run_binding is not None and row.run_binding.control_job_id == job_id
                ]
                assert sorted(row.status for row in events) == ["committed"] * 3 + ["unknown"]
                unknown = next(row for row in events if row.status == "unknown")
                assert unknown.amount is None and unknown.event_id not in ledger.spend_receipts
                return job.run_id, core_id

            control_id, core_id = launch(receipt)
            _, ungrounded_id = launch(None)
            assert control_id != core_id != ungrounded_id
            ctx = app.state.runtime_container.runtime_api_context
            with tenant_scope(None, tenant_id=_TENANT, cell_id=cell.cell_id):
                ctx.run_index.refresh(force=True)
                failed_run = ctx.run_index.get_run(core_id)
                omitted_run = ctx.run_index.get_run(ungrounded_id)
                retained = ctx.debug.retained_nl_generation_failure(failed_run)
                no_source = ctx.debug.retained_nl_generation_failure(omitted_run)
                assert retained is not None and retained.source_ref is not None
                assert artifact_ref_identity_key(retained.source_ref) == artifact_ref_identity_key(
                    receipt
                )
                assert no_source is not None and no_source.source_ref is None
            route = f"/api/v1/runs/{core_id}/evidence-context"
            same_actor = _headers(identity_key, cell.cell_id)
            revoked_before = control._llm_producer_settlement_store.snapshot_safe()
            read = client.get(route, headers=same_actor)
            source_store = control._control_store
            original_outbox = source_store.get_job_completed_outbox_event

            def mismatched_outbox(job_id: str) -> Any:
                event = original_outbox(job_id)
                assert event is not None
                return replace(event, payload={**event.payload, "progress": {}})

            with monkeypatch.context() as changed:
                changed.setattr(source_store, "get_job_completed_outbox_event", mismatched_outbox)
                mismatch = client.get(route, headers=same_actor)
                assert mismatch.status_code == 404, mismatch.text
                assert mismatch.json()["code"] == "run_retained_evidence_not_established", (
                    mismatch.text
                )
                assert str(receipt.artifact_id).encode() not in mismatch.content
            wrong_subject = client.get(
                route, headers=_headers(identity_key, cell.cell_id, subject="ungranted-analyst")
            )
            wrong_cell = client.get(route, headers=_headers(identity_key, other_cell.cell_id))
            expired_claims = jwt.decode(
                same_actor["Authorization"].removeprefix("Bearer "),
                options={"verify_signature": False},
            )
            expired_claims["exp"] = now - timedelta(seconds=1)
            expired_token = jwt.encode(
                expired_claims, identity_key, algorithm="EdDSA", headers={"kid": "local-test-key"}
            )
            expired = client.get(
                route, headers={**same_actor, "Authorization": f"Bearer {expired_token}"}
            )
            omitted = client.get(
                f"/api/v1/runs/{ungrounded_id}/evidence-context", headers=same_actor
            )
            by_control_id = client.get(
                f"/api/v1/runs/{control_id}/evidence-context", headers=same_actor
            )
            paper = client.get(f"/api/v1/runs/{core_id}/paper", headers=same_actor)
            rights.revoke(_signed_revocation(holder_key, grant, grant_event))
            revoked = client.get(route, headers=same_actor)
            assert control._llm_producer_settlement_store.snapshot_safe() == revoked_before

    assert read.status_code == 200, read.text
    context = read.json()["context"]
    assert context["data_snapshot_ref"] == receipt.model_dump(mode="json")
    observed_access = {
        "mismatched_outbox": mismatch.status_code,
        "warning": _WARNING in context["warnings"],
        "no_store": read.headers.get("Cache-Control") == "no-store",
        "wrong_subject": wrong_subject.status_code,
        "wrong_cell": wrong_cell.status_code,
        "expired": expired.status_code,
        "omitted": omitted.status_code,
        "control_id": by_control_id.status_code,
        "paper": paper.status_code,
        "revoked": revoked.status_code,
    }
    assert observed_access["omitted"] == 404, observed_access
    assert omitted.json()["code"] == "run_retained_input_unavailable"
    assert observed_access["warning"] and observed_access["no_store"], observed_access
    assert observed_access["wrong_subject"] in {403, 404}, observed_access
    assert observed_access["wrong_cell"] in {403, 404}, observed_access
    assert observed_access["expired"] == 401, observed_access
    assert observed_access["control_id"] == 404, observed_access
    assert observed_access["paper"] == 409, paper.text
    assert paper.json()["code"] == "run_paper_source_invalid", paper.text
    assert observed_access["revoked"] == 403, observed_access
    assert context["related_artifacts"] == [receipt.model_dump(mode="json")]
    for field in (
        "execution_plan_ref",
        "evidence_bundle_ref",
        "fabric_retrieval_trace_ref",
        "data_view_request_ref",
        "input_bindings_ref",
        "materialization_refs",
        "production_data_evidence_context",
        "promotion_candidates",
        "fetch_plans",
        "data_needs",
    ):
        assert not context[field], field
    assert all(
        b"7850234" not in response.content
        for response in (
            read,
            wrong_subject,
            wrong_cell,
            expired,
            omitted,
            by_control_id,
            paper,
            revoked,
        )
    )
    assert all(
        str(receipt.artifact_id).encode() not in response.content
        for response in (wrong_subject, wrong_cell, expired, omitted, by_control_id, paper, revoked)
    )
