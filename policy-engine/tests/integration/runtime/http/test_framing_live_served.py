"""Exercise bounded framing over a controlled HTTP endpoint and signed source rights."""

from __future__ import annotations

import json
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from typing import TYPE_CHECKING, Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from polisyos.core.artifacts import FileSystemCAS
from polisyos.core.llm import LLMProducerOperationBinding, LLMSettlementOwnershipError
from polisyos.core.security import AccessScope
from polisyos.core.security.identity import PIIAccessLevel, PolicyOSRole
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.fabric.ingestion.source_rights import (
    SignedSourceUseGrant,
    SignedSourceUseRevocation,
    SourceDateWindow,
    SourceHolder,
    SourceModelRecipient,
    SourceRecipient,
    SourceRightsJournal,
    SourceUseGrant,
    SourceUseRequest,
    SourceUseRevocation,
)
from polisyos.runtime.http.services.control.framing_live import (
    FramingLiveProfile,
    prepare_framing_compiler_request,
)
from polisyos.runtime.http.services.control.model_context import _put_binding_artifact
from polisyos.runtime.quality.problem_framing import (
    ProblemFramingRepository,
    ProblemFramingSelectionRequest,
)
from polisyos.scientist import SimulatedGatewayLLMClient
from polisyos.scientist.orchestration.engine import BudgetLimit, BudgetState, FileBudgetLedger
from polisyos.scientist.orchestration.llm.dispatch_budget import (
    GatewayRouteBudget,
    GatewayRouteTariff,
)
from polisyos.scientist.orchestration.llm.factory import GatewayLLMConfig, verify_selected_tool
from polisyos.scientist.orchestration.llm.profiles.models import ModelProfile
from polisyos.scientist.orchestration.llm.profiles.registry import ModelProfileRegistry

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.asyncio
async def test_live_framing_http_and_job_use_installed_profile_and_current_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real local POST is bound to an issued source grant and durable reservation."""
    question = "From a 40% baseline, increase by 10%. Do not reduce access."
    model = "fixture-framing"
    received: list[bytes] = []
    response: dict[str, Any] = {}
    mode = ["normal"]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            pass

        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            received.append(body)
            payload = json.loads(body)
            actual_response = response
            if payload["max_tokens"] == 2048:
                expected = json.loads(payload["messages"][-1]["content"].rsplit("\n", 1)[-1])
                if mode[0] == "mutated_probe":
                    expected["problem_statement"] = "Changed after the exemplar."
                actual_response = {
                    "model": payload["model"],
                    "provider": "fixture-framing-provider",
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "probe-call",
                                        "type": "function",
                                        "function": {
                                            "name": "emit_design_problem",
                                            "arguments": json.dumps(expected),
                                        },
                                    }
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 180000,
                        "completion_tokens": 500,
                        "total_tokens": 180500,
                    },
                }
            encoded = json.dumps(actual_response).encode()
            self.send_response(502 if response.get("test_failure") else 200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/v1"
        prepared = await prepare_framing_compiler_request(
            question=question, language="en", model=model
        )
        simulated = await SimulatedGatewayLLMClient(model=model).generate(**prepared.arguments)
        [call] = simulated.tool_calls
        response.update(
            {
                "model": model,
                "provider": "fixture-framing-provider",
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": call.id,
                                    "type": "function",
                                    "function": {
                                        "name": call.name,
                                        "arguments": json.dumps(call.arguments),
                                    },
                                }
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
                "usage": {"prompt_tokens": 500, "completion_tokens": 300, "total_tokens": 800},
            }
        )
        registry = ModelProfileRegistry()
        registry.register(
            ModelProfile(
                profile_id="test_framing",
                display_name="Test",
                provider="fixture-framing-provider",
                model_id=model,
                base_url=url,
            )
        )
        config = GatewayLLMConfig(
            base_url=url,
            api_key="sk-synthetic-local-fixture-key",
            default_provider="fixture-framing-provider",
            profile_registry=registry,
            timeout_s=10,
            max_retries=0,
            capture_prompt=False,
            enable_prompt_sanitizer=False,
            cache_maxsize=0,
            cache_ttl_s=0,
        )
        holder = SourceHolder(issuer_id="issuer", tenant_id="institution", cell_id="source")
        key = Ed25519PrivateKey.generate()
        rights = SourceRightsJournal(
            tmp_path / "rights.sqlite", holder_keys={holder: key.public_key().public_bytes_raw()}
        )
        source = SourceUseRequest(
            grant_id="framing-question",
            source_id="question",
            purpose="framing",
            audience="fixture-analyst",
            source_sha256="sha256:" + sha256(question.encode()).hexdigest(),
            window=SourceDateWindow(start=date(2025, 1, 1), end=date(2026, 12, 31)),
        )
        now = datetime.now(UTC)
        grant = SourceUseGrant(
            **source.model_dump(),
            holder=holder,
            recipient=SourceRecipient(
                tenant_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
                cell_id="cell-a",
                subject="fixture-analyst",
            ),
            effects=("read", "model", "derive", "release"),
            model_recipients=(
                SourceModelRecipient(provider="fixture-framing-provider", model=model, url=url),
            ),
            rights_revision=1,
            legal_profile="test",
            storage_profile="test",
            issued_at=now - timedelta(minutes=1),
            effective_at=now - timedelta(seconds=1),
            expires_at=now + timedelta(hours=1),
        )
        rights.issue(
            SignedSourceUseGrant(grant=grant, signature=key.sign(grant.signature_payload()).hex())
        )
        cas = FileSystemCAS(tmp_path / "cas")
        ledger = FileBudgetLedger(tmp_path / "ledger.json")
        ledger.load_or_bootstrap(
            BudgetState(limits={"framing": BudgetLimit(key="framing", max_usd=Decimal("0.10"))})
        )
        tariff = GatewayRouteTariff(
            tariff_id="framing-local",
            provider_route=url,
            model=model,
            provider_receipt_public_key=None,
            max_charge_usd=Decimal("0.001"),
            max_request_bytes=65536,
            max_completion_tokens=8192,
            max_timeout_s=15,
            tools_allowed=True,
            response_format_allowed=False,
        )
        scope = AccessScope(
            tenant_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
            cell_id="cell-a",
            principal_type="user",
            user_sub="fixture-analyst",
            roles=frozenset({PolicyOSRole.ANALYST}),
            max_pii_tier=PIIAccessLevel.HIGH,
            mfa_verified=False,
        )
        profile = FramingLiveProfile(
            cas=cas,
            rights=rights,
            scope=scope,
            source=source,
            gateway=config,
            profile_id="test_framing",
            tariff=tariff,
            ledger=ledger,
            budget_key="framing",
            case_id="access",
        )

        monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "0")
        monkeypatch.setenv("POLISYOS_PROVIDER_VERIFICATION_DIR", str(tmp_path / "verified"))
        schema = {
            "tools": prepared.arguments["tools"],
            "tool_choice": prepared.arguments["tool_choice"],
        }
        stale = deepcopy(schema)
        del stale["tools"][0]["function"]["parameters"]["properties"][
            "candidate_program_composition"
        ]
        with pytest.raises(LLMSettlementOwnershipError, match="framing_probe_schema_unverified"):
            config.synthetic_framing_probe(stale)
        assert received == []
        probe_request = config.synthetic_framing_probe(schema)
        probe_tariff = tariff.model_copy(
            update={
                "tariff_id": "synthetic-framing-probe",
                "max_request_bytes": 250000,
                "max_completion_tokens": 2048,
            }
        )
        fp, ep = config.profile_fingerprints("test_framing")
        scoped = cas.for_tenant("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", "cell-a")

        def put(kind: str, payload: dict[str, object]):
            return _put_binding_artifact(
                store=scoped,
                tenant="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
                cell="cell-a",
                kind=kind,
                payload=payload,
            )

        def binding_for(selected_schema: dict[str, object], operation: str):
            return LLMProducerOperationBinding(
                operation_ref=put("scientist.gateway.framing_probe", {"purpose": operation}),
                input_refs=(put("test.synthetic", {"purpose": "fixture-only"}),),
                input_sha256=config.completion_input_sha256(
                    model_name=model, request=probe_request
                ),
                result_schema_ref=put("test.schema", selected_schema),
                consumer_ref=put("test.consumer", {"purpose": "capability-measurement"}),
                permission_ref=put("test.permission", {"synthetic_only": True, "endpoint": url}),
                profile_id="test_framing",
                profile_fingerprint=fp,
                endpoint_fingerprint=ep,
                operation_id=operation,
                spend_identity="framing",
            )

        async def send_probe(binding: LLMProducerOperationBinding):
            budget = GatewayRouteBudget(ledger, cas, probe_tariff, "framing", 1, binding)
            return await verify_selected_tool(
                config=config, budget=budget, dispatch_admission=lambda _: nullcontext()
            )

        with tenant_scope(None, tenant_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", cell_id="cell-a"):
            measured = await send_probe(binding_for(schema, "valid"))
            assert measured.tool_calls[0].name == "emit_design_problem"
            assert len(received) == 1
        from contextlib import contextmanager

        from fastapi.testclient import TestClient

        from polisyos.runtime.http.app import create_runtime_api_app
        from polisyos.runtime.http.container import RuntimeContainerOverrides
        from polisyos.runtime.http.services.source_retirement import SourceDeliveryRefusedError
        from polisyos.runtime.http.temporary_artifact_egress import (
            TemporaryArtifactEgressMiddleware,
        )
        from polisyos.scientist.orchestration.llm._n4_request import _read_payload
        from tests._helpers.candidate_cycle_source_profile import build_isolated_candidate_catalog
        from tests._helpers.control_worker import dispatch_one_control_job
        from tests._helpers.controlled_candidate_profile import (
            ControlledCandidateGateway,
            SyntheticCandidateProviderProfile,
            _controlled_procurement_recording,
            _current_compiler_problem,
            synthetic_controlled_candidate_provider_profile,
        )
        from tests._helpers.generic_n4_served_replay import _RECORDING_ID, REPO_ROOT
        from tests._helpers.local_nl_fixture import install_local_nl_fixture
        from tests._helpers.runtime_http import _build_registry_providers
        from tools.quality.validation import (
            check_layer3_gy_design_generation_contract as n4_contract,
        )

        for name, value in {
            "POLISYOS_EXECUTION_PROFILE": "dev",
            "POLISYOS_CONTROL_WORKER_BACKEND": "external",
            "POLISYOS_CONTROL_STATE_STORE_BACKEND": "sqlite",
            "POLISYOS_CONTROL_SQLITE_PATH": str(tmp_path / "control.sqlite"),
            "POLISYOS_CACHE_HOME": str(tmp_path / "runtime-cache"),
            "POLISYOS_LLM_CACHE_TTL_S": "0",
            "POLISYOS_LLM_CACHE_MAXSIZE": "0",
            "POLISYOS_LLM_PROMPT_SANITIZER": "false",
        }.items():
            monkeypatch.setenv(name, value)
        providers = replace(
            _build_registry_providers(), model_profiles=registry, framing_live_profiles=(profile,)
        )
        app = create_runtime_api_app(
            cas_root=cas.root,
            core_runs_root=tmp_path / "runs",
            repo_root=tmp_path,
            catalog_source_selection=build_isolated_candidate_catalog(tmp_path),
            allow_fixture_identity=True,
            container_overrides=RuntimeContainerOverrides(control_registry_providers=providers),
        )
        assert any(item.cls is TemporaryArtifactEgressMiddleware for item in app.user_middleware)
        seen: list[object] = []
        original_resolve = ProblemFramingRepository.resolve_for_n4

        def observe_resolve(self, *args, **kwargs):
            problem = original_resolve(self, *args, **kwargs)
            seen.append(problem)
            return problem

        monkeypatch.setattr(ProblemFramingRepository, "resolve_for_n4", observe_resolve)
        with TestClient(app) as client:
            control = app.state._control_service
            assert control._registry_providers.framing_live_profiles == (profile,)

            @contextmanager
            def deny_delivery(_profile, _question):
                raise SourceDeliveryRefusedError("fixture-source-revoked-before-delivery")
                yield lambda: None

            with monkeypatch.context() as temporary:
                temporary.setattr(FramingLiveProfile, "hold_delivery", deny_delivery)
                denied = client.post(
                    "/api/v1/control/runs/nl/framing/proposal",
                    json={"question": question, "case_id": "access", "language": "en"},
                    headers={"Idempotency-Key": "framing-create"},
                )
            assert denied.status_code == 403, denied.text
            assert "compiled_problem" not in denied.text
            assert question not in denied.text
            assert len(received) == 2
            created = client.post(
                "/api/v1/control/runs/nl/framing/proposal",
                json={"question": question, "case_id": "access", "language": "en"},
                headers={"Idempotency-Key": "framing-create"},
            )
            assert created.status_code == 200, created.text
            framing = created.json()
            assert framing["revision"]["submission"]["case_context"]["producer_kind"] == "gateway"
            assert len(received) == 2
            choice = "relative_percent_change"
            answer = client.post(
                "/api/v1/control/runs/nl/framing/answer",
                json={
                    "case_id": "access",
                    "previous_revision_ref": framing["revision_ref"],
                    "frame_id": choice,
                    "frame_scope_ref": framing["frame_scope_refs"][choice],
                    "unknown_id": "percent_interpretation",
                    "action": "select",
                    "option_id": choice,
                },
                headers={"Idempotency-Key": "framing-answer"},
            )
            assert answer.status_code == 200, answer.text
            confirmed = answer.json()
            selection = {
                "revision_ref": confirmed["revision_ref"],
                "frame_id": choice,
                "frame_scope_ref": confirmed["frame_scope_refs"][choice],
            }
            revision = confirmed["revision_ref"]
            readback = client.get(
                f"/api/v1/control/runs/nl/framing/{revision['artifact_id']}",
                params={"manifest_profile_sha256": revision["manifest_profile_sha256"]},
            )
            assert readback.status_code == 200, readback.text
            assert readback.json()["revision_ref"] == revision
            selection_model = ProblemFramingSelectionRequest.model_validate(selection)
            with tenant_scope(
                None, tenant_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", cell_id="cell-a"
            ):
                selected_problem = original_resolve(
                    ProblemFramingRepository(cas),
                    selection_model,
                    question=question,
                    tenant_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
                    cell_id="cell-a",
                    actor_subject="fixture-analyst",
                    job_id="fixture-job",
                    run_id="fixture-run",
                )
            assert selected_problem.nl_provenance.raw_request == question
            assert "44%" in selected_problem.problem_statement
            recording = next(
                item
                for item in n4_contract._load_recordings(REPO_ROOT)
                if item.get("design_problem_id") == _RECORDING_ID
            )
            base = _current_compiler_problem(recording)
            controlled = _controlled_procurement_recording(
                recording,
                outcome_variable=base.outcome_of_interest.target_variable,
                new_scope_review=True,
            )
            provider = synthetic_controlled_candidate_provider_profile(
                recording, controlled, problem=base, evidence_root=tmp_path / "provider"
            )
            stages: list[str] = []
            completion = SyntheticCandidateProviderProfile.completion
            expected_subject: str | None = None

            def observe_n4(self, request, *, raw_request, compiled_problem_ref):
                del compiled_problem_ref
                nonlocal expected_subject
                stage = _read_payload(request)
                stages.append(stage["stage"])
                if stage["stage"] == "draft":
                    expected_subject = stage["subject_ref"]
                return completion(
                    self, request, raw_request=raw_request, compiled_problem_ref=expected_subject
                )

            monkeypatch.setattr(SyntheticCandidateProviderProfile, "completion", observe_n4)
            with ControlledCandidateGateway() as gateway:
                for name, value in gateway.environment().items():
                    monkeypatch.setenv(name, value)
                gateway.set_fixture(controlled, problem=base, provider_profile=provider)
                n4_model = str(recording["model_id"])
                n4_profile = install_local_nl_fixture(
                    control,
                    gateway,
                    tmp_path,
                    model_id=n4_model,
                    questions=(question,),
                    preselected_frame=True,
                )
                assert control._registry_providers.framing_live_profiles == (profile,)
                run_request = {
                    "request": question,
                    "llm_model": n4_model,
                    "llm_profile_ids": [n4_profile],
                    "max_iterations": 1,
                    "context": {"policy_problem_framing": selection},
                }
                launched = client.post(
                    "/api/v1/control/runs/nl",
                    json=run_request,
                    headers={"Idempotency-Key": "run-selected-framing"},
                )
                assert launched.status_code == 200, launched.text
                job_id = launched.json()["job_id"]
                assert (
                    dispatch_one_control_job(
                        store=control._control_store,
                        handler=control._process_control_job,
                        expected_job_id=job_id,
                    )
                    == job_id
                )
                job = control._control_store.get_job(job_id)
                assert job is not None, job_id
                assert seen, {
                    "state": job.state,
                    "error": job.error_message,
                    "progress": job.progress,
                }
                assert seen[-1].nl_provenance.raw_request == question
                assert "44%" in seen[-1].problem_statement
                assert seen[-1].authority_profile.requested_authority_level == "research"
                assert job.state == "completed", {
                    "error": job.error_message,
                    "progress": job.progress,
                }
                assert job.progress.get("candidate_proposal_ref"), job.progress
                assert "draft" in stages
                assert len(received) == 2

                # The queued worker must re-admit the source, not rely on admission
                # observed when the HTTP request first created the job.
                queued = client.post(
                    "/api/v1/control/runs/nl",
                    json=run_request,
                    headers={"Idempotency-Key": "run-then-revoke-source"},
                )
                assert queued.status_code == 200, queued.text
                revoked_job_id = queued.json()["job_id"]
                current = rights.current_head(source.grant_id)
                revocation = SourceUseRevocation(
                    grant_id=source.grant_id,
                    grant_event_sha256=current.grant_event_sha256,
                    holder=holder,
                    rights_revision=current.rights_revision + 1,
                    reason="source-withdrawn",
                    issued_at=datetime.now(UTC),
                )
                rights.revoke(
                    SignedSourceUseRevocation(
                        revocation=revocation,
                        signature=key.sign(revocation.signature_payload()).hex(),
                    )
                )
                n4_count, stage_count = len(seen), len(stages)
                assert (
                    dispatch_one_control_job(
                        store=control._control_store,
                        handler=control._process_control_job,
                        expected_job_id=revoked_job_id,
                    )
                    == revoked_job_id
                )
                revoked_job = control._control_store.get_job(revoked_job_id)
                assert revoked_job is not None and revoked_job.state == "failed", revoked_job
                assert len(seen) == n4_count
                assert len(stages) == stage_count
                assert len(received) == 2
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
