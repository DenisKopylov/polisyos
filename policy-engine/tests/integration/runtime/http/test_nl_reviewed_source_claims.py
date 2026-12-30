"""Read an exact reviewed Fabric source through an ordinary candidate attempt."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from polisyos.core import registry, run
from polisyos.core.artifacts import (
    ArtifactRef,
    ArtifactWriteOptions,
    Ed25519Signer,
    Ed25519Verifier,
    FileSystemCAS,
    load_core_json_artifact,
)
from polisyos.core.canon import to_canonical_bytes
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
from polisyos.core.trace import TraceRecord
from polisyos.fabric import SourceAccessRefusal
from polisyos.fabric.data_plane.orchestrator import run_orchestrated_ingestion
from polisyos.fabric.docs import DocumentSpan, DocumentTransport, document_representation_sha256
from polisyos.fabric.docs.library import persist_http_document
from polisyos.fabric.docs.types import DocSourceSpec
from polisyos.fabric.ingestion.ingestion_providers import resolve_ingestion_dependencies
from polisyos.fabric.ingestion.source_rights import (
    SignedSourceUseGrant,
    SignedSourceUseRevocation,
    SourceDateWindow,
    SourceHolder,
    SourceRecipient,
    SourceRightsJournal,
    SourceUseGrant,
    SourceUseRequest,
    SourceUseRevocation,
)
from polisyos.fabric.storage.tenant_cas import TenantSidecarScope
from polisyos.ir.loading.citations import AnchorKind, FragmentLocator
from polisyos.runtime.http.app import create_runtime_api_app
from polisyos.runtime.http.routes.source_claims import (
    SourceClaimReadProfile,
    SourceClaimReadSelection,
)
from polisyos.runtime.http.services.adapters.core_run import (
    derive_control_job_core_run_id,
    load_completed_control_job_core_run_source,
)
from polisyos.runtime.http.services.control_plane_store import ControlJobRecord
from polisyos.runtime.http.services.reviewed_source_claims import (
    ReviewedFactualMeasureRunSelection,
    attach_reviewed_factual_measure,
    require_current_reviewed_source_rights,
    require_reviewed_factual_measure,
)
from polisyos.runtime.http.services.source_retirement import (
    SourceDeliveryRefusedError,
    SourceRetirementService,
)
from polisyos.runtime.quality.design_problem import DesignProblem
from polisyos.runtime.quality.problem_framing import (
    ProblemFramingRepository,
    ProblemFramingSelectionRequest,
    ProblemFramingSubmission,
)
from polisyos.scientist.evidence.claims import hold_reviewed_factual_measure_projection
from polisyos.scientist.evidence.claims.source_semantics import (
    FactualMeasure,
    SourceClaimCandidate,
    SourceClaimReview,
    SourceClaimReviewAppointment,
    SourceClaimTarget,
    persist_source_claim_candidate,
    persist_source_claim_projection,
    persist_source_claim_review,
)
from polisyos.scientist.orchestration.llm._n4_request import _read_payload
from tests._helpers.candidate_cycle_source_profile import (
    build_candidate_cycle_catalog_serving_source,
)
from tests._helpers.control_worker import dispatch_one_control_job, stop_embedded_control_worker
from tests._helpers.controlled_candidate_profile import (
    ControlledCandidateGateway,
    SyntheticCandidateProviderProfile,
    _controlled_procurement_recording,
    _current_compiler_problem,
    synthetic_controlled_candidate_provider_profile,
)
from tests._helpers.generic_n4_served_replay import _RECORDING_ID, REPO_ROOT
from tests._helpers.local_nl_fixture import assert_local_nl_fixture_run, install_local_nl_fixture
from tests.integration.runtime.http.test_control_job_status_audience import _CanonicalPolicy
from tools.quality.validation import check_layer3_gy_design_generation_contract as n4_contract

_TENANT = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
_ISSUER = "https://source-claim-launcher.test"
_SUBJECT = "source-claim-launcher"
_REVIEWER = "independent-source-reader"
_PURPOSE = "bounded-research"
_AUDIENCE = "internal"
_SOURCE = "https://municipal-statistics.example/2025-meter-census.csv"
_QUESTION = "Which local meter coverage question should the municipal office examine?"
_ROW = "registered_households,38,200"
_CSV = f"cohort_id,numerator,denominator\n{_ROW}\n".encode()
_DATE = date(2025, 12, 31)
_WINDOW = SourceDateWindow(start=_DATE, end=_DATE)
_POPULATION = "registered households"


def _library(
    root: Path,
    scope: AccessScope,
    *,
    revision: int = 1,
    raw_bytes: bytes = _CSV,
    previous: tuple[SourceClaimReadProfile, Ed25519PrivateKey] | None = None,
) -> tuple[SourceClaimReadProfile, SourceUseRevocation, Ed25519PrivateKey]:
    now = datetime.now(UTC)
    holder = SourceHolder(issuer_id="municipal-census", tenant_id="municipal", cell_id="census")
    assert scope.cell_id is not None
    if previous is None:
        holder_key = Ed25519PrivateKey.generate()
        verifier = Ed25519Verifier()
        rights = SourceRightsJournal(
            root / "rights.sqlite", holder_keys={holder: holder_key.public_key().public_bytes_raw()}
        )
        library = FileSystemCAS(root / "claim-library").for_tenant(scope.tenant_id, scope.cell_id)
    else:
        prior, holder_key = previous
        verifier, rights, library = prior.verifier, prior.rights, prior.store
    review_key = Ed25519PrivateKey.generate()
    verifier.add_trusted_key(review_key.public_key(), identity=_REVIEWER)
    row = raw_bytes.decode().splitlines()[1]
    capture = persist_http_document(
        cas=library,
        fact_log_root=root / "capture",
        source=DocSourceSpec(
            canonical_url=_SOURCE,
            retrieved_at=now,
            license="synthetic census use",
            source_type="official_statistics",
            publisher=holder.issuer_id,
        ),
        mime="text/csv",
        raw_bytes=raw_bytes,
        transport=DocumentTransport(
            requested_url=_SOURCE,
            final_url=_SOURCE,
            redirect_chain=(),
            status_code=200,
            content_type="text/csv",
            retrieved_at=now,
            byte_size=len(raw_bytes),
            max_bytes=1024,
        ),
        attempt=f"fictional-census-{revision}",
    )
    document = capture.representation
    assert document.normalized_ref is not None
    normalized = load_core_json_artifact(library, document.normalized_ref)["text"]
    start = normalized.index(row)
    source_use = SourceUseRequest(
        grant_id=f"census-revision-{revision}",
        source_id=document.doc_source_id,
        source_sha256=document_representation_sha256(capture.representation_ref),
        purpose=_PURPOSE,
        audience=_AUDIENCE,
        window=_WINDOW,
    )
    grant = SourceUseGrant(
        **source_use.model_dump(mode="python"),
        holder=holder,
        recipient=SourceRecipient(
            tenant_id=scope.tenant_id, cell_id=scope.cell_id, subject=_SUBJECT
        ),
        effects=("read", "derive", "release", "store"),
        rights_revision=1,
        legal_profile="synthetic-census",
        storage_profile="pinned-local",
        issued_at=now - timedelta(minutes=1),
        effective_at=now - timedelta(minutes=1),
        expires_at=now + timedelta(hours=1),
    )
    grant_ref = rights.issue(
        SignedSourceUseGrant(
            grant=grant, signature=holder_key.sign(grant.signature_payload()).hex()
        )
    )
    appointment = SourceClaimReviewAppointment(
        tenant_id=scope.tenant_id,
        cell_id=scope.cell_id,
        holder_issuer_id=holder.issuer_id,
        reviewer_id=_REVIEWER,
        role="factual",
        purpose=_PURPOSE,
        audience=_AUDIENCE,
        valid_until=now + timedelta(hours=1),
    )
    # The independent review reads the registered source's actual selected row.
    _, numerator, denominator = row.split(",")
    measure = FactualMeasure(
        measure="meter coverage",
        population=_POPULATION,
        observation_window=_WINDOW,
        numerator=int(numerator),
        denominator=int(denominator),
        unit="households",
        direction="level",
        applicability="synthetic published census of registered households",
    )
    target = SourceClaimTarget(
        group=_POPULATION, as_of=_DATE, measure=measure.measure, applicability=measure.applicability
    )
    candidate = persist_source_claim_candidate(
        library,
        SourceClaimCandidate(
            claim_id="census-coverage",
            run_id="census-reading",
            revision=revision,
            assertion=measure,
            representation_ref=capture.representation_ref,
            source_request=source_use,
            span=DocumentSpan(
                quote=row,
                locator=FragmentLocator(
                    anchor_kind=AnchorKind.PARAGRAPH,
                    offset_start=start,
                    offset_end=start + len(row),
                ),
            ),
        ),
        rights=rights,
        scope=scope,
    )
    review = persist_source_claim_review(
        library,
        SourceClaimReview(
            candidate_ref=candidate, reviewer_id=_REVIEWER, verdict="support", observed=measure
        ),
        signer=Ed25519Signer(review_key),
        rights=rights,
        scope=scope,
    )
    ledger = persist_source_claim_projection(
        library,
        candidate,
        review_ref=review,
        rights=rights,
        scope=scope,
        verifier=verifier,
        appointments=(appointment,),
    )
    profile = SourceClaimReadProfile(
        store=library,
        rights=rights,
        verifier=verifier,
        appointments=(appointment,),
        selections=(
            SourceClaimReadSelection(
                tenant_id=scope.tenant_id,
                cell_id=scope.cell_id,
                subject=_SUBJECT,
                claim_id="census-coverage",
                candidate_ref=candidate,
                review_ref=review,
                target=target,
                historical_ledger_ref=ledger,
            ),
        ),
    )
    revocation = SourceUseRevocation(
        grant_id=grant.grant_id,
        grant_event_sha256=grant_ref,
        holder=holder,
        rights_revision=2,
        reason="fixture-custodian-withdrawal",
        issued_at=now,
    )
    return profile, revocation, holder_key


def _snapshot(root: Path, source_file: Path, store: FileSystemCAS) -> DataSnapshotRef:
    result = run_orchestrated_ingestion(
        connector_manifest={
            "datasets": [{"connector_id": "files.tabular", "dataset_id": "census"}]
        },
        source=_SOURCE,
        license_name="synthetic census",
        cas_root=root,
        sidecar_scope=TenantSidecarScope.from_current_context(root),
        ingestion_dependencies=resolve_ingestion_dependencies(store_factory=lambda _: store),
        connection_config={"url": source_file.as_uri()},
    )
    assert result.status == "completed" and result.data_snapshot_ref is not None
    return result.data_snapshot_ref


def _frames(
    root: FileSystemCAS, cell: str, base: DesignProblem
) -> dict[str, ProblemFramingSelectionRequest]:
    frame_ids = ("covered", "different_bytes", "foreign_issuer", "unselected")
    submission = ProblemFramingSubmission.model_validate(
        {
            "question": _QUESTION,
            "language": "en",
            "frames": [
                {
                    "frame_id": name,
                    "source_excerpt": _QUESTION,
                    "problem_statement": f"Examine municipal meter coverage for {name}.",
                    "domain": base.domain,
                    "objectives": [
                        {"objective_id": name, "description": name, "metric_id": "coverage"}
                    ],
                    "target_population": [
                        {
                            "population_id": "registered_households",
                            "name": _POPULATION,
                            "eligibility": "Dated registration in the municipal household census.",
                        }
                    ],
                    "jurisdiction_time": {
                        "region": "CA",
                        "valid_time": "2026-01-01",
                        "as_of": "2026-01-01T00:00:00Z",
                        "policy_time": "2026-01-31",
                        "data_time": _DATE.isoformat(),
                    },
                    "outcome": {
                        "target_variable": base.outcome_of_interest.target_variable,
                        "metric_id": "coverage",
                        "estimand": "Observed coverage among registered households",
                    },
                    "measurement_version": name,
                    "candidate_lever_space": base.candidate_lever_space.model_dump(mode="json"),
                    "evidence_needs": [
                        {
                            "need_id": "population_register_completeness",
                            "question": "Is the municipal household register complete for the observation date?",
                            "required_for": "the completeness of the registered-household denominator",
                        }
                    ],
                    "unknowns": [
                        {
                            "unknown_id": "registration_completeness",
                            "question": "Is the municipal household register complete for the observation date?",
                            "next_work": "Compare the dated register against an independent municipal count.",
                            "resolution_kind": "external_fact",
                            "hard": False,
                            "evidence_need_id": "population_register_completeness",
                            "affected_scope_ids": ["registered_households"],
                        }
                    ],
                }
                for name in frame_ids
            ],
        }
    )
    revision = ProblemFramingRepository(root).submit(
        submission, tenant_id=_TENANT, cell_id=cell, actor_subject=_SUBJECT
    )
    return {
        name: ProblemFramingSelectionRequest(
            revision_ref=revision.revision_ref,
            frame_id=name,
            frame_scope_ref=revision.frame_scope_refs[name],
        )
        for name in frame_ids
    }


def _headers(
    signing_key: Ed25519PrivateKey,
    cell: str,
    *,
    subject: str = _SUBJECT,
    role: str = "polisyos_analyst",
) -> dict[str, str]:
    now = datetime.now(UTC)
    bearer = jwt.encode(
        {
            "iss": _ISSUER,
            "aud": "polisyos-web",
            "sub": subject,
            "tenant_id": _TENANT,
            "cell_id": cell,
            "realm_access": {"roles": [role]},
            "amr": ["otp"],
            "iat": now - timedelta(seconds=1),
            "exp": now + timedelta(minutes=10),
            "jti": uuid4().hex,
        },
        signing_key,
        algorithm="EdDSA",
        headers={"kid": "local-test-key"},
    )
    return {
        "Authorization": f"Bearer {bearer}",
        "X-Tenant-ID": _TENANT,
        "Idempotency-Key": uuid4().hex,
    }


@pytest.mark.integration
def test_ordinary_framed_candidate_binds_only_its_current_reviewed_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Read a selected ledger after terminal publication and reject a valid different source."""
    for name, value in {
        "POLISYOS_EXECUTION_PROFILE": "dev",
        "POLISYOS_CONTROL_WORKER_BACKEND": "external",
        "POLISYOS_CONTROL_STATE_STORE_BACKEND": "sqlite",
        "POLISYOS_CONTROL_SQLITE_PATH": str(tmp_path / "control.sqlite"),
        "POLISYOS_CACHE_HOME": str(tmp_path / "cache"),
        "POLISYOS_LLM_GATEWAY_MAX_RETRIES": "0",
        "POLISYOS_LLM_CACHE_TTL_S": "0",
        "POLISYOS_LLM_PROMPT_SANITIZER": "false",
    }.items():
        monkeypatch.setenv(name, value)
    cell = CellSpec(tier=CellTier.SHARED, region="us-gov-west-1", max_tenants=20)
    cells = CellRegistry()
    cells.register_cell(cell)
    cells.register_tenant(
        TenantSpec(tenant_id=_TENANT, name="Municipal census", region=cell.region), cell.cell_id
    )
    signing_key = Ed25519PrivateKey.generate()
    identity = SPIFFEIdentityProvider(
        keycloak_issuer_url=_ISSUER,
        keycloak_jwks_uri=f"{_ISSUER}/jwks",
        expected_audience="polisyos-web",
        allowed_jwt_kids=frozenset({"local-test-key"}),
    )
    picked = SimpleNamespace(key=signing_key.public_key())
    jwks = SimpleNamespace(get_signing_key_from_jwt=lambda _: picked)
    monkeypatch.setattr(identity, "_get_jwks_client", lambda _: jwks)
    actor = AccessScope(
        tenant_id=_TENANT,
        cell_id=cell.cell_id,
        principal_type="user",
        user_sub=_SUBJECT,
        roles=frozenset({PolicyOSRole.ANALYST}),
        max_pii_tier=PIIAccessLevel.NONE,
        mfa_verified=True,
    )

    recording = next(
        row
        for row in n4_contract._load_recordings(REPO_ROOT)
        if row.get("design_problem_id") == _RECORDING_ID
    )
    base = _current_compiler_problem(recording)
    provider_responses = _controlled_procurement_recording(
        recording,
        outcome_variable=base.outcome_of_interest.target_variable,
        new_scope_review=True,
    )
    source_file = tmp_path / "source.csv"
    altered_file = tmp_path / "altered.csv"
    source_file.write_bytes(_CSV)
    updated_bytes = _CSV.replace(b",38,200", b",39,200")
    altered_file.write_bytes(updated_bytes)
    cas = tmp_path / "cas"
    runtime_store = FileSystemCAS(cas).for_tenant(_TENANT, cell.cell_id)
    with tenant_scope(None, tenant_id=_TENANT, cell_id=cell.cell_id):
        profile, revocation, holder_key = _library(tmp_path, actor)
        provided = _snapshot(cas, source_file, runtime_store)
        same_profile_different_bytes = _snapshot(cas, altered_file, runtime_store)
        frames = _frames(runtime_store, cell.cell_id, base)
    assert provided != same_profile_different_bytes
    selected_claim = profile.selections[0]
    exact_issuer = "sha256:" + sha256(_ISSUER.encode()).hexdigest()
    foreign_issuer = "sha256:" + sha256(b"https://separate-launcher.test").hexdigest()
    profile = replace(
        profile,
        run_selections=(
            ReviewedFactualMeasureRunSelection(
                frames["covered"], provided, exact_issuer, selected_claim
            ),
            ReviewedFactualMeasureRunSelection(
                frames["different_bytes"],
                same_profile_different_bytes,
                exact_issuer,
                selected_claim,
            ),
            ReviewedFactualMeasureRunSelection(
                frames["foreign_issuer"], provided, foreign_issuer, selected_claim
            ),
        ),
    )
    assert selected_claim.historical_ledger_ref is not None
    ledger_ref = selected_claim.historical_ledger_ref
    provider_calls: list[dict[str, Any]] = []
    recorded_completion = SyntheticCandidateProviderProfile.completion
    expected_subject: str | None = None

    def observe_model_input(
        self: SyntheticCandidateProviderProfile,
        request: dict[str, Any],
        *,
        raw_request: bytes,
        compiled_problem_ref: str | None,
    ) -> dict[str, Any]:
        del compiled_problem_ref
        nonlocal expected_subject
        owner = _read_payload(request)
        if owner["stage"] == "draft":
            expected_subject = owner["subject_ref"]
            provider_calls.append(request)
        assert _ROW.encode() not in raw_request
        assert b"registered_households,39,200" not in raw_request
        assert str(ledger_ref.artifact_id).encode() not in raw_request
        assert str(selected_claim.candidate_ref.artifact_id).encode() not in raw_request
        return recorded_completion(
            self, request, raw_request=raw_request, compiled_problem_ref=expected_subject
        )

    monkeypatch.setattr(SyntheticCandidateProviderProfile, "completion", observe_model_input)
    catalog, _ = build_candidate_cycle_catalog_serving_source(tmp_path)
    runs = tmp_path / "runs"
    with ControlledCandidateGateway() as gateway:
        for name, value in gateway.environment().items():
            monkeypatch.setenv(name, value)
        controlled_provider = synthetic_controlled_candidate_provider_profile(
            recording, provider_responses, problem=base, evidence_root=tmp_path / "provider"
        )
        gateway.set_fixture(provider_responses, problem=base, provider_profile=controlled_provider)
        app = create_runtime_api_app(
            cas_root=cas,
            core_runs_root=runs,
            repo_root=tmp_path,
            catalog_source_selection=catalog,
            enable_security_middlewares=True,
            allow_fixture_identity=False,
            cell_registry=cells,
            identity_provider=identity,
            opa_client=_CanonicalPolicy(),
            source_claims=profile,
            source_retirement=SourceRetirementService(
                cas=FileSystemCAS(cas),
                rights=profile.rights,
                served_scopes=frozenset({(_TENANT, cell.cell_id)}),
                use_purpose=_PURPOSE,
                use_audience=_AUDIENCE,
            ),
        )

        with TestClient(app) as client:
            service = app.state._control_service
            stop_embedded_control_worker(service)
            profile_id = install_local_nl_fixture(
                service,
                gateway,
                tmp_path,
                model_id=str(recording["model_id"]),
                questions=(_QUESTION,),
                preselected_frame=True,
                include_consolidation=True,
            )

            def launch_request(
                frame: str, snapshot: DataSnapshotRef, *, subject: str = _SUBJECT
            ) -> Any:
                return client.post(
                    "/api/v1/control/runs/nl",
                    headers=_headers(signing_key, cell.cell_id, subject=subject),
                    json={
                        "request": _QUESTION,
                        "llm_profile_ids": [profile_id],
                        "llm_model": recording["model_id"],
                        "max_iterations": 1,
                        "context": {
                            "policy_problem_framing": frames[frame].model_dump(mode="json")
                        },
                        "data_source": {"data_snapshot_ref": snapshot.model_dump(mode="json")},
                    },
                )

            def launch(
                frame: str, snapshot: DataSnapshotRef, *, subject: str = _SUBJECT
            ) -> ControlJobRecord:
                response = launch_request(frame, snapshot, subject=subject)
                assert response.status_code == 200, response.text
                job_id = response.json()["job_id"]
                assert (
                    dispatch_one_control_job(
                        store=service._control_store,
                        handler=service._process_control_job,
                        expected_job_id=job_id,
                    )
                    == job_id
                )
                job = service._control_store.get_job(job_id)
                assert job is not None
                return job

            def completed(job: ControlJobRecord) -> list[ArtifactRef]:
                assert job.state == "completed", job.error_message or job.progress
                assert job.progress.get("candidate_proposal_ref") is not None, job.progress
                assert job.progress["n9_status"] == "not_run"
                assert job.run_id is not None
                with tenant_scope(None, tenant_id=_TENANT, cell_id=cell.cell_id):
                    terminal = load_completed_control_job_core_run_source(
                        store=FileSystemCAS(cas).for_tenant(_TENANT, cell.cell_id),
                        core_runs_root=runs,
                        job=job,
                        expected_control_run_id=job.run_id,
                        tenant_id=_TENANT,
                        cell_id=cell.cell_id,
                    )
                assert ledger_ref not in terminal.manifest.outputs
                assert any(
                    ref.kind == "runtime.quality.n4_candidate_proposal"
                    for ref in terminal.manifest.outputs
                ), job.progress.get("limitation_code")
                return terminal.manifest.inputs

            def reviewed_inputs(inputs: list[ArtifactRef]) -> list[ArtifactRef]:
                return [
                    ref for ref in inputs if ref.kind == "runtime.reviewed_factual_measure_input"
                ]

            def read_claim_receipt(
                job: ControlJobRecord, claim: SourceClaimReadSelection, snapshot: DataSnapshotRef
            ) -> tuple[ArtifactRef, dict[str, Any]]:
                inputs = completed(job)
                assert claim.historical_ledger_ref not in inputs
                (ref,) = reviewed_inputs(inputs)
                assert ref.manifest_profile_sha256
                with tenant_scope(None, tenant_id=_TENANT, cell_id=cell.cell_id):
                    receipt = load_core_json_artifact(runtime_store, ref)
                    binding = profile.rights.source_binding_for_ref(ref)
                assert binding is not None
                assert receipt["grant_event_sha256"] == binding.grant_event_sha256
                assert receipt["authority_purpose"] == "candidate_research_input"
                assert receipt["ledger_ref"] == claim.historical_ledger_ref.model_dump(mode="json")
                assert receipt["review_ref"] == claim.review_ref.model_dump(mode="json")
                assert receipt["data_snapshot_ref"] == snapshot.model_dump(mode="json")
                assert receipt["tenant_id"] == _TENANT and receipt["cell_id"] == cell.cell_id
                assert (
                    receipt["actor_subject"] == _SUBJECT and receipt["as_of"] == _DATE.isoformat()
                )
                assert receipt["actor_issuer_sha256"] == exact_issuer
                assert receipt["job_id"] == job.job_id and receipt["run_id"] == job.run_id
                assert "numerator" not in receipt and "denominator" not in receipt
                return ref, receipt

            def read_receipt(
                ref: ArtifactRef, subject: str = _SUBJECT, *, role: str = "polisyos_admin"
            ) -> Any:
                return client.get(
                    f"/api/v1/artifacts/{ref.artifact_id}/content",
                    headers=_headers(signing_key, cell.cell_id, subject=subject, role=role),
                    params={"manifest_profile_sha256": ref.manifest_profile_sha256},
                )

            def refused_without_input(job: ControlJobRecord) -> None:
                assert job.state == "failed" and job.run_id is not None, job.progress
                attempt_id = derive_control_job_core_run_id(
                    job_id=job.job_id, control_run_id=job.run_id, attempt=job.attempt
                )
                trace = runs / attempt_id / "trace.jsonl"
                if trace.is_file():
                    records = [
                        TraceRecord.model_validate_json(line)
                        for line in trace.read_bytes().splitlines()
                    ]
                    assert all(ledger_ref not in record.refs.inputs for record in records)
                    assert not reviewed_inputs(
                        [ref for record in records for ref in record.refs.inputs]
                    )

            positive = launch("covered", provided)
            local_ref, receipt = read_claim_receipt(positive, selected_claim, provided)
            assert receipt["raw_sha256"] == "sha256:" + sha256(_CSV).hexdigest()
            assert read_receipt(local_ref, role="polisyos_analyst").status_code == 403
            preview = read_receipt(local_ref)
            # The generic content route requires closeout authority. The
            # scoped source reader below serves the current descriptive result.
            assert preview.status_code == 409, preview.text
            assert preview.json()["code"] == "authority_surface_admission_blocked"
            assert _ROW not in preview.text
            assert read_receipt(local_ref, "other-analyst").status_code in (403, 404)
            with monkeypatch.context() as missing_owner:
                missing_owner.setattr(app.state, "source_retirement", None)
                assert read_receipt(local_ref).status_code == 403
            with tenant_scope(None, tenant_id=_TENANT, cell_id=cell.cell_id):
                manifest = runtime_store.get_manifest(local_ref)
                unbound_ref = runtime_store.put_json(
                    {**receipt, "measure_sha256": "sha256:" + "0" * 64},
                    ArtifactWriteOptions(
                        kind=manifest.kind,
                        media_type=manifest.media_type,
                        schema=manifest.artifact_schema,
                        producer=manifest.producer,
                        inputs=manifest.inputs,
                        tenant_context=manifest.tenant_context,
                        governance=manifest.governance,
                    ),
                    return_selected_profile=True,
                )
            assert read_receipt(unbound_ref).status_code == 403
            assert positive.run_id is not None
            assert_local_nl_fixture_run(
                tmp_path,
                str(positive.run_id),
                positive.job_id,
                preselected_frame=True,
                include_consolidation=True,
            )
            assert len(provider_calls) == 1
            reader = f"/api/v1/evidence/source-claims/{selected_claim.claim_id}"
            observed = client.get(reader, headers=_headers(signing_key, cell.cell_id)).json()[
                "scoped_result"
            ]
            assert observed["numerator"] == 38
            assert (
                receipt["measure_sha256"]
                == "sha256:" + sha256(to_canonical_bytes(observed)).hexdigest()
            )
            denied = client.get(
                reader, headers=_headers(signing_key, cell.cell_id, subject="other-analyst")
            )
            assert denied.status_code == 404
            for subject in (_SUBJECT, "other-analyst"):
                generic = client.get(
                    f"/api/v1/artifacts/{ledger_ref.artifact_id}/content",
                    headers=_headers(
                        signing_key, cell.cell_id, subject=subject, role="polisyos_admin"
                    ),
                    params={"manifest_profile_sha256": ledger_ref.manifest_profile_sha256},
                )
                assert generic.status_code in (403, 404)
                assert _ROW not in generic.text

            actor_refusal = launch_request("covered", provided, subject="other-analyst")
            assert actor_refusal.status_code == 422, actor_refusal.text
            assert actor_refusal.json()["code"] == "nl_framing_selection_not_current"
            assert "job_id" not in actor_refusal.json()
            assert len(provider_calls) == 1

            for frame, snapshot, subject in (
                ("covered", same_profile_different_bytes, _SUBJECT),
                ("foreign_issuer", provided, _SUBJECT),
            ):
                refusal = launch(frame, snapshot, subject=subject)
                refused_without_input(refusal)
                assert "reviewed factual input selection" in (refusal.error_message or "")
            assert len(provider_calls) == 1
            raw_refusal = launch("different_bytes", same_profile_different_bytes)
            refused_without_input(raw_refusal)
            assert "reviewed_factual_measure_source_identity_changed" in (
                raw_refusal.error_message or ""
            )
            assert len(provider_calls) == 1
            assert not reviewed_inputs(completed(launch("unselected", provided)))
            assert len(provider_calls) == 2

            profile.rights.revoke(
                SignedSourceUseRevocation(
                    revocation=revocation,
                    signature=holder_key.sign(revocation.signature_payload()).hex(),
                )
            )
            expired = launch("covered", provided)
            refused_without_input(expired)
            response = client.get(reader, headers=_headers(signing_key, cell.cell_id))
            assert response.status_code == 200 and response.json()["scoped_result"] is None
            assert read_receipt(local_ref).status_code == 403
            assert len(provider_calls) == 2

            with tenant_scope(None, tenant_id=_TENANT, cell_id=cell.cell_id):
                updated, _, _ = _library(
                    tmp_path,
                    actor,
                    revision=2,
                    raw_bytes=updated_bytes,
                    previous=(profile, holder_key),
                )
            current_claim = updated.selections[0]
            updated = replace(
                updated,
                run_selections=(
                    ReviewedFactualMeasureRunSelection(
                        frames["covered"], same_profile_different_bytes, exact_issuer, current_claim
                    ),
                ),
            )
            # Model an explicit deployment selection of the independently reviewed revision.
            service._reviewed_source_claims = updated
            app.state.runtime_source_claim_read_profile = updated
            prior_selection = launch("covered", provided)
            refused_without_input(prior_selection)
            assert len(provider_calls) == 2
            current_ref, current_receipt = read_claim_receipt(
                launch("covered", same_profile_different_bytes),
                current_claim,
                same_profile_different_bytes,
            )
            current = client.get(reader, headers=_headers(signing_key, cell.cell_id)).json()[
                "scoped_result"
            ]
            assert current["numerator"] == 39
            current_preview = read_receipt(current_ref)
            assert current_preview.status_code == 409, current_preview.text
            assert current_preview.json()["code"] == "authority_surface_admission_blocked"
            assert current_receipt["raw_sha256"] == "sha256:" + sha256(updated_bytes).hexdigest()
            assert (
                current_receipt["measure_sha256"]
                == "sha256:" + sha256(to_canonical_bytes(current)).hexdigest()
            )
            assert read_receipt(local_ref).status_code == 403
            assert current_receipt["grant_event_sha256"] != receipt["grant_event_sha256"]
            assert len(provider_calls) == 3
        assert gateway.compiler_request_bodies() == ()


def test_verified_factual_input_requires_current_review_and_exact_observation(
    tmp_path: Path,
) -> None:
    """Change a real appointment or target while retaining the selected ledger."""
    actor = AccessScope(
        tenant_id=_TENANT,
        cell_id="owned-test-cell",
        principal_type="user",
        user_sub=_SUBJECT,
        roles=frozenset({PolicyOSRole.ANALYST}),
        max_pii_tier=PIIAccessLevel.NONE,
        mfa_verified=True,
    )
    with tenant_scope(None, tenant_id=_TENANT, cell_id=actor.cell_id):
        profile, _, _ = _library(tmp_path, actor)
        selection = profile.selections[0]
        assert selection.historical_ledger_ref and selection.review_ref and selection.target

        def open_measure(
            target: SourceClaimTarget, appointments: tuple[SourceClaimReviewAppointment, ...]
        ):
            return hold_reviewed_factual_measure_projection(
                profile.store,
                selection.candidate_ref,
                review_ref=selection.review_ref,
                ledger_ref=selection.historical_ledger_ref,
                rights=profile.rights,
                scope=actor,
                verifier=profile.verifier,
                appointments=appointments,
                target=target,
            )

        with open_measure(selection.target, profile.appointments) as (_, measured):
            assert (measured.numerator, measured.denominator) == (38, 200)
        for target, appointments in (
            (selection.target.model_copy(update={"as_of": date(2026, 1, 1)}), profile.appointments),
            (selection.target.model_copy(update={"group": "all households"}), profile.appointments),
            (selection.target, ()),
        ):
            with pytest.raises(SourceAccessRefusal), open_measure(target, appointments):
                pytest.fail("An unverified factual scope entered the run.")


def test_reviewed_fabric_input_reopens_from_scoped_core_manifest(tmp_path: Path) -> None:
    """Verify the receipt and current grant independently of provider availability."""
    cell = "reviewed-input-test"
    actor = AccessScope(
        tenant_id=_TENANT,
        cell_id=cell,
        principal_type="user",
        user_sub=_SUBJECT,
        roles=frozenset({PolicyOSRole.ANALYST}),
        max_pii_tier=PIIAccessLevel.NONE,
        mfa_verified=True,
    )
    source = tmp_path / "source.csv"
    source.write_bytes(_CSV)
    other_source = tmp_path / "changed.csv"
    other_source.write_bytes(_CSV.replace(b",38,200", b",39,200"))
    recording = next(
        row
        for row in n4_contract._load_recordings(REPO_ROOT)
        if row.get("design_problem_id") == _RECORDING_ID
    )
    job_id = "reviewed-input-job"
    run_id = "reviewed-input-run"
    core_id = "reviewed-input-core"
    core_path = tmp_path / "core"
    cas = FileSystemCAS(tmp_path / "cas")
    with tenant_scope(None, tenant_id=_TENANT, cell_id=cell):
        profile, revocation, holder_key = _library(tmp_path, actor)
        owner = SourceRetirementService(
            cas=cas,
            rights=profile.rights,
            served_scopes=frozenset({(_TENANT, cell)}),
            use_purpose=_PURPOSE,
            use_audience=_AUDIENCE,
        )
        store = cas.for_tenant(_TENANT, cell)
        snapshot = _snapshot(cas.root, source, store)
        other_snapshot = _snapshot(cas.root, other_source, store)
        frame = _frames(store, cell, _current_compiler_problem(recording))["covered"]
        claim = profile.selections[0]
        selected = ReviewedFactualMeasureRunSelection(
            frame, snapshot, "sha256:" + sha256(_ISSUER.encode()).hexdigest(), claim
        )
        require_reviewed_factual_measure(
            profile, selected, owner=owner, scope=actor, question=_QUESTION
        )
        with pytest.raises(SourceAccessRefusal, match="source_identity_changed"):
            require_reviewed_factual_measure(
                profile,
                replace(selected, data_snapshot_ref=other_snapshot),
                owner=owner,
                scope=actor,
                question=_QUESTION,
            )
        with pytest.raises(SourceAccessRefusal, match="run_scope_changed"):
            require_current_reviewed_source_rights(
                profile, selected, owner=owner, scope=replace(actor, user_sub="other")
            )
        problem = ProblemFramingRepository(store).resolve_for_n4(
            frame,
            question=_QUESTION,
            tenant_id=_TENANT,
            cell_id=cell,
            actor_subject=_SUBJECT,
            job_id=job_id,
            run_id=run_id,
        )
        bundle = registry.build_default_registry_bundle(store, return_selected_profile=True)
        core = run.RunContext.start(
            store,
            bundle.bundle_ref,
            run_dir=core_path,
            run_id=core_id,
            tenant_id=_TENANT,
            cell_id=cell,
            access_scope=actor,
        )
        core.update_manifest(control_job_id=job_id, execution_profile="dev")
        for _ in range(2):
            attach_reviewed_factual_measure(
                profile,
                selected,
                owner=owner,
                scope=actor,
                problem=problem,
                control_run_id=run_id,
                job_id=job_id,
                core=core,
            )
        manifest_ref = core.finalize()
        cold_store = FileSystemCAS(cas.root).for_tenant(_TENANT, cell)
        terminal = run.read_terminal_run(cold_store, core_path, run_id=core_id, access_scope=actor)
        assert terminal.run_ref == manifest_ref
        assert claim.historical_ledger_ref not in terminal.run_manifest.inputs
        (receipt_ref,) = terminal.run_manifest.inputs
        with owner.hold_current_delivery(receipt_ref, scope=actor):
            receipt = load_core_json_artifact(cold_store, receipt_ref)
        assert receipt_ref.kind == "runtime.reviewed_factual_measure_input"
        assert receipt["authority_purpose"] == "candidate_research_input"
        assert receipt["data_snapshot_ref"] == snapshot.model_dump(mode="json")
        assert receipt["raw_sha256"] == "sha256:" + sha256(_CSV).hexdigest()
        binding = profile.rights.source_binding_for_ref(receipt_ref)
        assert binding is not None and receipt["grant_event_sha256"] == binding.grant_event_sha256
        assert claim.review_ref and claim.historical_ledger_ref and claim.target
        with hold_reviewed_factual_measure_projection(
            profile.store,
            claim.candidate_ref,
            review_ref=claim.review_ref,
            ledger_ref=claim.historical_ledger_ref,
            rights=profile.rights,
            scope=actor,
            verifier=profile.verifier,
            appointments=profile.appointments,
            target=claim.target,
        ) as (_, measure):
            assert (measure.numerator, measure.denominator) == (38, 200)
            expected = to_canonical_bytes(measure.model_dump(mode="json"))
            assert receipt["measure_sha256"] == "sha256:" + sha256(expected).hexdigest()
        profile.rights.revoke(
            SignedSourceUseRevocation(
                revocation=revocation,
                signature=holder_key.sign(revocation.signature_payload()).hex(),
            )
        )
        with pytest.raises(SourceAccessRefusal):
            require_current_reviewed_source_rights(profile, selected, owner=owner, scope=actor)
        with (
            pytest.raises(SourceDeliveryRefusedError),
            owner.hold_current_deliveries((snapshot, receipt_ref), scope=actor, effect="derive"),
        ):
            pytest.fail("A revoked input remained available to the terminal publisher.")
