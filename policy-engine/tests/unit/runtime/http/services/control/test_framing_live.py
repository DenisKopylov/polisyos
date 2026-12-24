"""Exercise bounded framing over a controlled HTTP endpoint and signed source rights."""

from __future__ import annotations

import json
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from typing import TYPE_CHECKING, Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import ValidationError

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
    read_framing_compiler_response,
)
from polisyos.runtime.http.services.control.framing_proposals import (
    FramingProposalRequest,
    FramingProposals,
)
from polisyos.runtime.http.services.control.model_context import _put_binding_artifact
from polisyos.runtime.http.services.control_plane_store import ControlPlaneStore
from polisyos.runtime.http.services.source_retirement import SourceDeliveryRefusedError
from polisyos.runtime.quality.design_problem import DesignProblemAuthorityError
from polisyos.runtime.quality.framing_case import FramingAnswer, framing_compiler_turn_sha256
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
async def test_selected_framing_route_persists_reconciles_and_refuses_tampering(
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
            audience="analyst",
            source_sha256="sha256:" + sha256(question.encode()).hexdigest(),
            window=SourceDateWindow(start=date(2025, 1, 1), end=date(2026, 12, 31)),
        )
        now = datetime.now(UTC)
        grant = SourceUseGrant(
            **source.model_dump(),
            holder=holder,
            recipient=SourceRecipient(tenant_id="tenant", cell_id="cell", subject="analyst"),
            effects=("read", "model", "derive", "release"),
            model_recipients=(
                SourceModelRecipient(provider="fixture-framing-provider", model=model, url=url),
            ),
            rights_revision=1,
            legal_profile="test",
            storage_profile="test",
            issued_at=now - timedelta(minutes=1),
            effective_at=now - timedelta(seconds=1),
            expires_at=now + timedelta(minutes=10),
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
            tenant_id="tenant",
            cell_id="cell",
            principal_type="user",
            user_sub="analyst",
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
        probe_request = config.synthetic_framing_probe(schema)
        probe_tariff = tariff.model_copy(
            update={
                "tariff_id": "synthetic-framing-probe",
                "max_request_bytes": 250000,
                "max_completion_tokens": 2048,
            }
        )
        fp, ep = config.profile_fingerprints("test_framing")
        scoped = cas.for_tenant("tenant", "cell")

        def put(kind: str, payload: dict[str, object]):
            return _put_binding_artifact(
                store=scoped, tenant="tenant", cell="cell", kind=kind, payload=payload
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

        with tenant_scope(None, tenant_id="tenant", cell_id="cell"):
            drifted = json.loads(json.dumps(schema))
            drifted["tools"][0]["function"]["description"] += " modified"
            with pytest.raises(LLMSettlementOwnershipError):
                await send_probe(binding_for(drifted, "drifted"))
            assert received == []
            mode[0] = "mutated_probe"
            with pytest.raises(LLMSettlementOwnershipError, match="response_unverified_call"):
                await send_probe(binding_for(schema, "mutated"))
            assert len(received) == 1
            mode[0] = "normal"
            measured = await send_probe(binding_for(schema, "valid"))
            assert measured.tool_calls[0].name == "emit_design_problem"
            assert len(received) == 2
        service = FramingProposals(
            ProblemFramingRepository(cas),
            ControlPlaneStore(backend="sqlite", sqlite_path=tmp_path / "control.sqlite"),
            "tenant",
            "cell",
            "analyst",
            (profile,),
            recipient_guard=lambda: nullcontext(lambda: None),
        )
        body = FramingProposalRequest(question=question, case_id="access", language="en")
        with tenant_scope(None, tenant_id="tenant", cell_id="cell"):
            result = await service.submit(body, key="one")
            case = result.revision.submission.case_context
            assert case is not None and case.producer_kind == "gateway"
            assert case.billing_status == "unconfirmed" and case.compiler_live_evidence_ref
            assert case.compiled_problem.nl_provenance.raw_request == question
            forged_revision = result.revision.model_dump(mode="json")
            forged_case = forged_revision["submission"]["case_context"]
            forged_case["compiler_actor_subject"] = "another-actor"
            forged_case["compiler_turn_sha256"] = framing_compiler_turn_sha256(
                case_id=case.case_id,
                question_sha256=case.question_sha256,
                actor_subject="another-actor",
                language=case.compiler_language,
                parent_revision_ref=case.compiler_parent_revision_ref,
                completed_at=case.compiler_completed_at,
                model=case.compiler_model,
                input_sha256=case.compiler_input_sha256,
                output_sha256=case.compiler_output_sha256,
                producer_kind=case.producer_kind,
                billing_status=case.billing_status,
                live_evidence_ref=case.compiler_live_evidence_ref,
            )
            with pytest.raises(ValidationError, match="compiler_turn_owner_mismatch"):
                type(result.revision).model_validate(forged_revision)
            assert await service.submit(body, key="one") == result
            assert len(received) == 3
            assert json.loads(received[-1])["model"] == model
            profile.verify_case(case)
            choice = "relative_percent_change"
            selection = ProblemFramingSelectionRequest(
                revision_ref=result.revision_ref,
                frame_id=choice,
                frame_scope_ref=result.frame_scope_refs[choice],
            )
            with pytest.raises(DesignProblemAuthorityError):
                service.require_current(selection, question=question)
            answer = FramingAnswer(
                case_id="access",
                previous_revision_ref=result.revision_ref,
                frame_id=choice,
                frame_scope_ref=result.frame_scope_refs[choice],
                unknown_id="percent_interpretation",
                action="select",
                option_id=choice,
            )
            confirmed = await service.submit(answer, key="choose")
            selection = selection.model_copy(update={"revision_ref": confirmed.revision_ref})
            service.require_current(selection, question=question)
            selected_problem = service.repository.resolve_for_n4(
                selection,
                question=question,
                tenant_id="tenant",
                cell_id="cell",
                actor_subject="analyst",
                job_id="job",
                run_id="run",
            )
            assert "44%" in selected_problem.problem_statement
            assert selected_problem.authority_profile.requested_authority_level == "research"
            with pytest.raises(DesignProblemAuthorityError, match="scope_mismatch"):
                replace(profile, case_id="different").verify_case(case)
            empty = FileBudgetLedger(tmp_path / "empty.json")
            empty.load_or_bootstrap(
                BudgetState(limits={"framing": BudgetLimit(key="framing", max_usd=Decimal("0.10"))})
            )
            with pytest.raises((ValueError, RuntimeError)):
                replace(profile, ledger=empty).verify_case(case)
            altered = replace(prepared, arguments={**prepared.arguments, "tool_choice": "auto"})
            test_reply = replace(simulated, raw={"choices": [{"finish_reason": "stop"}]})
            with pytest.raises(DesignProblemAuthorityError, match="incomplete"):
                await read_framing_compiler_response(altered, test_reply)

            changed_arguments = dict(call.arguments)
            changed_arguments["jurisdiction_time"] = {
                **changed_arguments["jurisdiction_time"],
                "region": "Atlantis",
            }
            ungrounded = replace(
                simulated,
                raw={"choices": [{"finish_reason": "tool_calls"}]},
                tool_calls=[replace(call, arguments=changed_arguments)],
            )
            with pytest.raises(DesignProblemAuthorityError, match="unstated_geography"):
                await read_framing_compiler_response(prepared, ungrounded)
            asserted_authority = dict(call.arguments)
            asserted_authority["authority_profile"] = {
                "requester_authority": "King",
                "requested_authority_level": "production",
                "mandate": "approved",
                "authority_refs": ["unknown"],
            }
            asserted = replace(
                simulated,
                raw={"choices": [{"finish_reason": "tool_calls"}]},
                tool_calls=[replace(call, arguments=asserted_authority)],
            )
            normalized = await read_framing_compiler_response(prepared, asserted)
            assert normalized.authority_profile.requested_authority_level == "research"
            assert not normalized.authority_profile.authority_refs
            assert normalized.authority_profile.mandate == "candidate interpretation only"
            with profile.hold_delivery(question) as check_source:
                check_source()

            @contextmanager
            def revoked_recipient():
                raise ValueError("recipient no longer active")
                yield lambda: None

            with pytest.raises((RuntimeError, ValueError)):
                await profile.compile(
                    question=question,
                    language="en",
                    parent=confirmed.revision_ref,
                    request_key="recipient-revoked",
                    recipient_guard=revoked_recipient,
                )
            assert len(received) == 3

            response.clear()
            response["test_failure"] = True
            edit = body.model_copy(update={"previous_revision_ref": confirmed.revision_ref})
            with pytest.raises((RuntimeError, ValueError)):
                await service.submit(edit, key="provider-failure")
            assert len(received) == 4
            head = service.store.get_framing_proposal_head(
                tenant_id="tenant", cell_id="cell", actor_subject="analyst", case_id="access"
            )
            assert head.proposal_ref == confirmed.revision_ref
            with pytest.raises(DesignProblemAuthorityError):
                await service.submit(edit, key="provider-failure")
            assert len(received) == 4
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
            with pytest.raises(DesignProblemAuthorityError, match="source_or_recipient"):
                profile.verify_case(case)
            with pytest.raises(DesignProblemAuthorityError, match="source_or_recipient"):
                await service.submit(body, key="one")
            with pytest.raises(DesignProblemAuthorityError, match="source_or_recipient"):
                service.require_current(selection, question=question)
            with pytest.raises(SourceDeliveryRefusedError), profile.hold_delivery(question):
                pass
            assert len(received) == 4
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
