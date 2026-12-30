"""Exercise multiple authorized context windows with an in-process gateway."""

from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from polisyos.core.artifacts import ArtifactRef, FileSystemCAS
from polisyos.core.llm import ContextOutputProfile, LLMProducerEvent
from polisyos.core.security import AccessScope
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.fabric.docs.ingestion import ingest_doc_bytes
from polisyos.fabric.docs.library import (
    DocumentSpan,
    document_representation_sha256,
    persist_local_document_representation,
)
from polisyos.fabric.docs.normalize import normalize_doc
from polisyos.fabric.docs.types import DocSourceSpec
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
from polisyos.ir.loading.citations import AnchorKind, FragmentLocator
from polisyos.runtime.http.app import create_runtime_api_app
from polisyos.runtime.http.routes import context_candidates as context_routes
from polisyos.runtime.http.routes.context_candidates import (
    ContextCandidateCase,
    ContextCandidateProfile,
    ContextWindowCase,
    ContextWindowHTTPPolicy,
    ContextWindowPageResponse,
)
from polisyos.runtime.http.services.control import context_windows as context_window_owner
from polisyos.runtime.http.services.control import model_context
from polisyos.runtime.http.services.control.context_windows import (
    ContextWindowPage,
    ContextWindowSource,
    create_context_window_plan,
    hold_context_window_delivery,
    persist_context_window_set,
    produce_context_window,
    read_context_window_set,
)
from polisyos.runtime.http.services.control.model_context import (
    ContextSelection,
    ContextSourceSelection,
)
from polisyos.runtime.http.services.source_retirement import SourceDeliveryRefusedError
from polisyos.scientist.orchestration.engine import BudgetLimit, BudgetState, FileBudgetLedger
from polisyos.scientist.orchestration.llm.dispatch_budget import (
    GatewayRouteBudget,
    GatewayRouteTariff,
)
from polisyos.scientist.orchestration.llm.factory import GatewayLLMConfig
from polisyos.scientist.orchestration.llm.fallback_router import GatewayDispatch
from polisyos.scientist.orchestration.llm.profiles.models import ModelProfile
from polisyos.scientist.orchestration.llm.profiles.registry import ModelProfileRegistry
from polisyos.scientist.orchestration.llm.request_profile import (
    ReconciledRequestCapacity,
    RequestBudgetEnvelope,
    RequestProfileRefused,
    resolve_request_profile,
)
from tests._helpers.candidate_cycle_source_profile import build_isolated_candidate_catalog
from tests.unit.runtime.http import test_evidence_context_routes

authenticated_runtime = test_evidence_context_routes.authenticated_runtime


def _document(cas: FileSystemCAS, root: Path, number: int) -> tuple[ArtifactRef, str, str]:
    text = (
        "Exception: a protected group must never be excluded."
        if number == 12
        else f"Declared evidence fragment {number}."
    )
    source = DocSourceSpec(
        canonical_url=f"https://local.example.test/source/{number}",
        license="local-synthetic-test-only",
        source_type="local-synthetic",
    )
    ingested = ingest_doc_bytes(
        cas=cas,
        fact_log_root=root,
        source=source,
        raw_bytes=text.encode(),
        mime="text/plain",
        segment_name=f"input-{number}",
    )
    assert ingested.raw_artifact_ref is not None
    normalized = normalize_doc(
        cas=cas,
        fact_log_root=root,
        doc_meta_artifact_id=ingested.doc_meta_artifact_id,
        selected_raw_ref=ingested.raw_artifact_ref,
        segment_name=f"normalized-{number}",
    )
    assert normalized.normalized_artifact_ref is not None
    selected = persist_local_document_representation(
        cas=cas,
        raw_ref=ingested.raw_artifact_ref,
        doc_meta_ref=ArtifactRef(
            artifact_id=normalized.doc_meta_artifact_id,
            kind="fabric.world.doc_meta",
            media_type="application/json",
        ),
        source_event_ref=ArtifactRef(
            artifact_id=ingested.world_event_artifact_id,
            kind="fabric.world.event",
            media_type="application/json",
        ),
        normalized_ref=normalized.normalized_artifact_ref,
    )
    return selected, normalized.doc_source_id, text


@pytest.mark.integration
def test_context_windows_reopen_complete_set_without_repeating_or_laundering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, authenticated_runtime: SimpleNamespace
) -> None:
    """An exception in the thirteenth fragment survives partition and revocation."""
    tenant, cell, actor = (
        authenticated_runtime.tenant,
        authenticated_runtime.cell,
        "evidence-reader",
    )
    scope = AccessScope.from_dict(
        {"tenant_id": tenant, "cell_id": cell, "user_sub": actor, "roles": ["analyst"]}
    )
    cas = FileSystemCAS(tmp_path / "cas")
    signing_key = Ed25519PrivateKey.generate()
    holder = SourceHolder(issuer_id="local-holder", tenant_id="source", cell_id="authority")
    rights = SourceRightsJournal(
        tmp_path / "rights.sqlite",
        holder_keys={holder: signing_key.public_key().public_bytes_raw()},
    )
    model = "local-fake-model"
    provider = "local-fake-provider"
    url = "http://127.0.0.1:19777/v1"
    recipient = SourceModelRecipient(provider=provider, model=model, url=url)
    sources: list[ContextWindowSource] = []
    now = datetime.now(UTC)
    with tenant_scope(None, tenant_id=tenant, cell_id=cell):
        for number in range(13):
            ref, source_id, text = _document(cas, tmp_path / "facts", number)
            request = SourceUseRequest(
                grant_id=f"source-{number}",
                source_id=source_id,
                source_sha256=document_representation_sha256(ref),
                purpose="case-analysis",
                audience="reviewer",
                window=SourceDateWindow(start=date(2025, 1, 1), end=date(2025, 12, 31)),
            )
            grant = SourceUseGrant(
                **request.model_dump(mode="python"),
                holder=holder,
                recipient=SourceRecipient(tenant_id=tenant, cell_id=cell, subject=actor),
                effects=("read", "model", "derive", "release"),
                model_recipients=(recipient,),
                rights_revision=1,
                legal_profile="local-test-only",
                storage_profile="local-test-cas",
                issued_at=now - timedelta(minutes=1),
                effective_at=now - timedelta(seconds=1),
                expires_at=now + timedelta(hours=1),
            )
            rights.issue(
                SignedSourceUseGrant(
                    grant=grant, signature=signing_key.sign(grant.signature_payload()).hex()
                )
            )
            selection = ContextSourceSelection(
                request=request,
                representation_ref=ref,
                span=DocumentSpan(
                    locator=FragmentLocator(
                        anchor_kind=AnchorKind.PARAGRAPH, offset_start=0, offset_end=len(text)
                    ),
                    quote=text,
                ),
            )
            sources.append(
                ContextWindowSource(
                    source_key=f"fragment-{number}",
                    requirement_id=f"requirement-{number}",
                    role="exception" if number == 12 else "assertion",
                    selection=selection,
                )
            )

        registry = ModelProfileRegistry()
        registry.register(
            ModelProfile(
                profile_id="local_windows",
                display_name="Local in-process test",
                provider=provider,
                model_id=model,
                base_url=url,
                capabilities=["chat", "json_schema"],
            )
        )
        config = GatewayLLMConfig(
            base_url=url,
            api_key="",
            timeout_s=20,
            max_retries=0,
            default_provider=provider,
            profile_registry=registry,
        )
        ledger = FileBudgetLedger(tmp_path / "budget.json")
        ledger.load_or_bootstrap(
            BudgetState(
                limits={"case-budget": BudgetLimit(key="case-budget", max_usd=Decimal("1"))}
            )
        )
        budget = GatewayRouteBudget(
            ledger=ledger,
            cas=cas.for_tenant(tenant, cell),
            tariff=GatewayRouteTariff(
                tariff_id="local-tariff",
                provider_route=url,
                model=model,
                provider_receipt_public_key=None,
                max_charge_usd=Decimal("0.01"),
                max_request_bytes=16384,
                max_completion_tokens=1024,
                max_timeout_s=20,
                tools_allowed=False,
                response_format_allowed=True,
            ),
            budget_key="case-budget",
            attempt_number=1,
        )
        attempts: list[str] = []
        explanations = ["Candidate summarizing selected fragment witnesses."]

        def gateway(*, dispatch_admission, route_budgets, producer_operation_binding, **_kwargs):
            route = route_budgets[url]
            binding = producer_operation_binding

            class InProcessGateway:
                async def generate(self, **request):
                    assert 0 < request["max_tokens"] < budget.tariff.max_completion_tokens
                    attempt = uuid4().hex
                    wire_digest = binding.input_sha256.removeprefix("sha256:")
                    dispatch = GatewayDispatch(
                        url=url,
                        provider=provider,
                        model=model,
                        primary=True,
                        timeout_s=20,
                        requires_tools=False,
                        requires_response_format=True,
                        attempt_id=attempt,
                        payload_sha256=wire_digest,
                        request_size_bytes=2048,
                        max_completion_tokens=request["max_tokens"],
                        operation_binding=binding,
                        estimated_prompt_tokens=100,
                        requires_json_schema=True,
                    )
                    route.admit(dispatch)
                    with dispatch_admission(dispatch):
                        attempts.append(attempt)
                        prompt = json.loads(request["user"])
                        labels = [item["id"] for item in prompt["sources"]]
                        text = explanations[0]
                        content = json.dumps(
                            {"explanation": text, "citation_ids": labels, "difference": None}
                        )
                        event = LLMProducerEvent(
                            event_id="test-" + attempt,
                            request_digest=wire_digest,
                            response_digest=sha256(content.encode()).hexdigest(),
                            model=model,
                            provider=provider,
                            amount=None,
                            cost_origin="unknown",
                            operation_binding=binding,
                            physical_attempt_id=attempt,
                            physical_payload_sha256=wire_digest,
                        )
                        route.mark_unknown(dispatch)
                        return SimpleNamespace(
                            content=content,
                            raw={
                                "id": "local-test",
                                "model": model,
                                "choices": [
                                    {"message": {"content": content}, "finish_reason": "stop"}
                                ],
                                "usage": {
                                    "prompt_tokens": 100,
                                    "completion_tokens": 20,
                                    "total_tokens": 120,
                                },
                            },
                            model=model,
                            provider=provider,
                            request_id=attempt,
                            physical_attempt_id=attempt,
                            physical_payload_sha256=wire_digest,
                            producer_event_id=event.event_id,
                            operation_binding_digest=event.binding_digest,
                            settlement=SimpleNamespace(event=event),
                        )

                async def aclose(self):
                    return None

            return InProcessGateway()

        monkeypatch.setattr(model_context, "create_traced_gateway_client", gateway)
        selected = tuple(sources)

        def plan(parts: int, items=selected, response_profile="concise"):
            return create_context_window_plan(
                cas=cas,
                scope=scope,
                sources=items,
                case_id="case",
                case_edition="edition-1",
                task_role="case-analysis",
                audience="reviewer",
                question="Explain the evidence.",
                max_context_chars=2000,
                max_sources_per_window=parts,
                response_profile=response_profile,
                max_completion_tokens=1024,
                profile_id="local_windows",
                model=model,
                config=config,
                budget=budget,
                deadline_utc=now + timedelta(minutes=30),
            )

        async def generate(ref, count: int, items=selected):
            return tuple(
                [
                    await produce_context_window(
                        cas=cas,
                        rights=rights,
                        scope=scope,
                        plan_ref=ref,
                        sources=items,
                        window_index=i,
                        config=config,
                        budget=budget,
                    )
                    for i in range(count)
                ]
            )

        def make_set(ref, receipts):
            return persist_context_window_set(
                cas=cas, scope=scope, plan_ref=ref, receipt_refs=receipts
            )

        def read(ref, items=selected, page=None):
            if page is None:
                page = ContextWindowPage(start=0, limit=13)
            return read_context_window_set(
                cas=cas,
                rights=rights,
                scope=scope,
                set_ref=ref,
                sources=items,
                budget=budget,
                page=page,
            )

        plan2 = plan(7)
        # No measurement exists for the in-process gateway. The plan's
        # positive ceiling does not itself authorize the first dispatch.
        with pytest.raises(RequestProfileRefused):
            asyncio.run(generate(plan2, 1))
        assert not attempts

        def simulated_capacity(route, *, identity, **request):
            # The in-process gateway supplies measurements. The real resolver
            # still sizes every wire image and persists its own decision.
            capacity = ReconciledRequestCapacity(
                identity=identity,
                observed_at=now,
                input_bytes=route.tariff.max_request_bytes,
                prompt_tokens=request["estimated_prompt_tokens"] + 640,
                completion_tokens=64,
                context_tokens=request["estimated_prompt_tokens"] + 704,
                evidence_ref="sha256:" + "3" * 64,
                probe_payload_sha256="4" * 64,
                physical_attempt_id="5" * 32,
                producer_event_id="local-capacity-observation",
            )
            _, available = route.ledger.load_for_admission(route.budget_key)
            return resolve_request_profile(
                identity=identity,
                capacity=capacity,
                budget=RequestBudgetEnvelope(
                    identity=identity,
                    budget_key=route.budget_key,
                    tariff_sha256=route.tariff_sha256,
                    budget_snapshot_sha256="sha256:" + "7" * 64,
                    max_request_bytes=route.tariff.max_request_bytes,
                    max_completion_tokens=route.tariff.max_completion_tokens,
                    max_charge_usd=route.tariff.max_charge_usd,
                    available_usd=available,
                    response_format_allowed=True,
                ),
                reconcile_capacity=lambda item: item is capacity,
                **request,
            )

        monkeypatch.setattr(GatewayRouteBudget, "resolve_request_profile", simulated_capacity)
        assert b"protected group" not in cas.for_tenant(tenant, cell).get_bytes(plan2)
        receipts2 = asyncio.run(generate(plan2, 2))
        set2 = make_set(plan2, receipts2)
        reading2 = read(set2)
        assert reading2.status == "candidate_unverified" and not reading2.authoritative_for
        assert reading2.expected_fragments == reading2.covered_fragments == 13
        assert len(reading2.windows) == 2 and reading2.maximum_reserved_usd == "0.02"
        assert reading2.verified_billed_usd is None
        evidence2 = {
            item.source_key: (item.role, item.citation.quote)
            for window in reading2.windows
            for item in window.citations
        }
        assert evidence2["fragment-12"][0] == "exception"
        assert "protected group" in evidence2["fragment-12"][1]

        citation_type = context_window_owner.ContextWindowCitation
        created_citations: list[str] = []

        def count_citation(**values):
            created_citations.append(values["source_key"])
            return citation_type(**values)

        with monkeypatch.context() as patch:
            patch.setattr(context_window_owner, "ContextWindowCitation", count_citation)
            first_page2 = read(set2, page=ContextWindowPage(start=0, limit=1))
        assert first_page2.status == "candidate_unverified"
        assert first_page2.expected_fragments == first_page2.covered_fragments == 13
        assert first_page2.total_windows == 2 and len(first_page2.windows) == 1
        assert len(first_page2.windows[0].citations) == len(created_citations) == 7
        assert created_citations == [f"fragment-{index}" for index in range(7)]

        missing = read(make_set(plan2, receipts2[:1]))
        assert missing.status == "blocked" and not missing.windows
        assert "fragment-12" in missing.unresolved_source_keys
        assert missing.maximum_reserved_usd == "0.02"
        assert read(set2, selected[:-1]).status == "blocked"
        changed_role = (*selected[:-1], selected[-1].model_copy(update={"role": "assertion"}))
        assert read(set2, changed_role).status == "blocked"

        first_window_page = ContextWindowPage(start=0, limit=1)
        by_key = {source.source_key: source for source in selected}

        def omit_last_fragment(key: str) -> ContextWindowSource:
            if key == "fragment-12":
                raise LookupError("synthetic missing final fragment")
            return by_key[key]

        missing_last_page = read(set2, omit_last_fragment, first_window_page)
        assert missing_last_page.status == "blocked" and not missing_last_page.windows
        assert missing_last_page.expected_fragments == 13
        assert missing_last_page.covered_fragments == 7 and missing_last_page.total_windows == 2
        assert missing_last_page.unresolved_source_keys == tuple(
            f"fragment-{index}" for index in range(7, 13)
        )
        changed_last_page = read(set2, changed_role, first_window_page)
        assert changed_last_page.status == "blocked" and not changed_last_page.windows
        assert changed_last_page.expected_fragments == 13
        assert changed_last_page.covered_fragments == 7 and changed_last_page.total_windows == 2
        assert changed_last_page.unresolved_source_keys == tuple(
            f"fragment-{index}" for index in range(7, 13)
        )
        with pytest.raises(ValueError, match="receipt_scope_mismatch"):
            make_set(plan2, (receipts2[0], receipts2[0]))
        prior_count = len(attempts)
        reused = asyncio.run(
            produce_context_window(
                cas=cas,
                rights=rights,
                scope=scope,
                plan_ref=plan2,
                sources=selected,
                window_index=0,
                config=config,
                budget=budget,
                prior_receipt=receipts2[0],
            )
        )
        assert reused == receipts2[0] and len(attempts) == prior_count
        repeated = asyncio.run(
            produce_context_window(
                cas=cas,
                rights=rights,
                scope=scope,
                plan_ref=plan2,
                sources=selected,
                window_index=0,
                config=config,
                budget=budget,
            )
        )
        assert len(attempts) == prior_count
        assert read(make_set(plan2, (repeated, receipts2[1]))).status == "blocked"

        plan3 = plan(5)
        with pytest.raises(ValueError, match="receipt_scope_mismatch"):
            make_set(plan3, receipts2)
        receipts3 = asyncio.run(generate(plan3, 3))
        reading3 = read(make_set(plan3, receipts3))
        evidence3 = {
            item.source_key: (item.role, item.citation.quote)
            for window in reading3.windows
            for item in window.citations
        }
        assert reading3.status == "candidate_unverified" and evidence3 == evidence2
        assert len(reading3.windows) == 3 and reading3.maximum_reserved_usd == "0.03"

        requested: list[str] = []

        def resolve_one(key: str) -> ContextWindowSource:
            requested.append(key)
            return by_key[key]

        created_citations.clear()
        with monkeypatch.context() as patch:
            patch.setattr(context_window_owner, "ContextWindowCitation", count_citation)
            paged = read(
                make_set(plan3, receipts3), resolve_one, ContextWindowPage(start=1, limit=1)
            )
        assert paged.status == "candidate_unverified" and paged.covered_fragments == 13
        assert (
            paged.expected_fragments == 13 and paged.total_windows == 3 and paged.next_window == 2
        )
        assert len(paged.windows) == 1 and paged.windows[0].window_index == 1
        assert len(paged.windows[0].citations) == len(created_citations) == 5
        assert created_citations == [f"fragment-{index}" for index in range(5, 10)]
        assert len(requested) == len(set(requested)) == 13 and len(paged.grants) == 13

        single = selected[:1]
        plan1 = plan(7, iter(single))
        single_receipts = asyncio.run(generate(plan1, 1, single))
        single_reading = read(make_set(plan1, single_receipts), single)
        assert single_reading.status == "candidate_unverified"
        assert single_reading.expected_fragments == single_reading.covered_fragments == 1
        assert len(single_reading.windows) == 1 and single_reading.maximum_reserved_usd == "0.01"

        output_profile = ContextOutputProfile(explanation_chars=913)
        with pytest.raises(ValueError):
            plan(7, single, output_profile.model_copy(update={"explanation_chars": 3000}))
        explanations[0] = "Carefully bounded candidate. " + "x" * 550
        profiled_plan = plan(7, single, output_profile)
        profiled_receipts = asyncio.run(generate(profiled_plan, 1, single))
        profiled = read(make_set(profiled_plan, profiled_receipts), single)
        assert profiled.status == "candidate_unverified"
        assert len(profiled.windows[0].explanation) > 500
        assert profiled.windows[0].audit.physical_attempt_id
        assert profiled.windows[0].completion is not None
        assert profiled.windows[0].completion.finish_reason == "stop"
        assert profiled.windows[0].completion.ceiling == "below"
        assert not profiled.windows[0].completion.empty
        explanations[0] = "Candidate summarizing selected fragment witnesses."

        reordered = (selected[-1], *selected[:-1])
        plan_reordered = plan(7, reordered)
        reordered_receipts = asyncio.run(generate(plan_reordered, 2, reordered))
        reordered_reading = read(make_set(plan_reordered, reordered_receipts), reordered)
        assert reordered_reading.status == "candidate_unverified"
        assert {
            item.source_key: (item.role, item.citation.quote)
            for window in reordered_reading.windows
            for item in window.citations
        } == evidence2

        with hold_context_window_delivery(
            cas=cas,
            rights=rights,
            scope=scope,
            set_ref=set2,
            sources=selected,
            budget=budget,
            page=ContextWindowPage(start=0, limit=1),
        ) as (delivery, check_current):
            check_current()
            assert delivery.status == "candidate_unverified"
        grant_id = selected[-1].selection.request.grant_id
        head = rights.current_head(grant_id)
        revocation = SourceUseRevocation(
            grant_id=grant_id,
            grant_event_sha256=head.grant_event_sha256,
            holder=holder,
            rights_revision=2,
            reason="withdrawn",
            issued_at=datetime.now(UTC),
        )
        signed_revocation = SignedSourceUseRevocation(
            revocation=revocation,
            signature=signing_key.sign(revocation.signature_payload()).hex(),
        )
        base_case = ContextCandidateCase(
            tenant_id=tenant,
            cell_id=cell,
            subject=actor,
            selection=ContextSelection(
                case_id="case",
                case_edition="edition-1",
                task_role="case-analysis",
                audience="reviewer",
                question="Explain the evidence.",
                max_context_chars=2000,
                sources=(selected[0].selection,),
                response_profile="concise",
            ),
            gateway=config,
            model=model,
        )
        profile = ContextCandidateProfile(
            cas=cas,
            rights=rights,
            cases=(base_case,),
            window_http_policy=ContextWindowHTTPPolicy(max_page_items=3),
            window_cases=(
                ContextWindowCase(
                    tenant_id=tenant,
                    cell_id=cell,
                    subject=actor,
                    case_id="case",
                    case_edition="edition-1",
                    set_ref=set2,
                    sources=selected,
                    budget=budget,
                ),
            ),
        )
        app = create_runtime_api_app(
            cas_root=tmp_path / "runtime-api",
            catalog_source_selection=build_isolated_candidate_catalog(tmp_path),
            context_candidates=profile,
            **authenticated_runtime.app_args,
        )
        route = "/api/v1/evidence/context-candidates/case/windows"
        grants_before = {
            source.selection.request.grant_id: rights.current_head(
                source.selection.request.grant_id
            ).current_event_sha256
            for source in selected
        }
        audit_path = tmp_path / "rights.access.jsonl"
        audit_before = len(audit_path.read_text().splitlines())
        with TestClient(app) as client:
            headers = authenticated_runtime.headers(actor)
            assert client.get(route, params={"limit": 1}).status_code == 401
            assert (
                client.get(
                    route,
                    params={"limit": 1},
                    headers=authenticated_runtime.headers("other-reader"),
                ).status_code
                == 404
            )
            assert client.get(route, params={"start": 1}, headers=headers).status_code == 400
            assert client.get(route, params={"limit": 4}, headers=headers).status_code == 422
            assert (
                client.get(route, params={"cursor": "x" * 43}, headers=headers).status_code == 409
            )
            first = client.get(route, params={"limit": 1}, headers=headers)
            assert first.status_code == 200, first.text
            first_page = first.json()
            assert "grants" not in ContextWindowPageResponse.model_json_schema()["properties"]
            assert first_page["status"] == "candidate_unverified"
            assert first_page["authoritative_for"] == []
            assert "grants" not in first_page and "next_window" not in first_page
            first_cursor = first_page["next_cursor"]
            assert isinstance(first_cursor, str) and len(first_cursor) == 43
            assert first_page["windows"][0]["audit"]["physical_attempt_id"]
            second = client.get(route, params={"cursor": first_cursor}, headers=headers)
            assert second.status_code == 200, second.text
            second_page = second.json()
            assert second_page["next_cursor"] is None
            assert second_page["authoritative_for"] == []
            assert any(
                item["role"] == "exception" and "protected group" in item["citation"]["quote"]
                for item in second_page["windows"][0]["citations"]
            )
            assert (
                client.get(
                    route, params={"cursor": first_cursor, "limit": 2}, headers=headers
                ).status_code
                == 409
            )
            assert (
                client.get(
                    route,
                    params={"cursor": first_cursor},
                    headers=authenticated_runtime.headers("other-reader"),
                ).status_code
                == 404
            )

            # A refreshed identity with different effective roles cannot continue the old view.
            role_key = Ed25519PrivateKey.generate()
            identity = authenticated_runtime.app_args["identity_provider"]
            issued = datetime.now(UTC)
            role_token = jwt.encode(
                {
                    "iss": "https://evidence-reader.test/oidc",
                    "aud": "polisyos-web",
                    "sub": actor,
                    "tenant_id": tenant,
                    "cell_id": cell,
                    "realm_access": {"roles": ["polisyos_analyst", "polisyos_admin"]},
                    "amr": ["webauthn"],
                    "jti": "different-role",
                    "iat": issued - timedelta(seconds=1),
                    "exp": issued + timedelta(minutes=5),
                },
                role_key,
                algorithm="EdDSA",
                headers={"kid": "local-key"},
            )
            with monkeypatch.context() as patch:
                patch.setattr(
                    identity,
                    "_get_jwks_client",
                    lambda _: SimpleNamespace(
                        get_signing_key_from_jwt=lambda _: SimpleNamespace(
                            key=role_key.public_key()
                        )
                    ),
                )
                changed_role_response = client.get(
                    route,
                    params={"cursor": first_cursor},
                    headers={"Authorization": f"Bearer {role_token}"},
                )
            assert changed_role_response.status_code == 409

            # Changing the selected set at the same position explicitly invalidates a cursor.
            set3 = make_set(plan3, receipts3)
            app.state.runtime_context_candidates = replace(
                profile,
                window_cases=(replace(profile.window_cases[0], set_ref=set3),),
            )
            changed_set = client.get(route, params={"cursor": first_cursor}, headers=headers)
            assert changed_set.status_code == 409 and "start again" in changed_set.text
            edition_case = replace(
                base_case,
                selection=base_case.selection.model_copy(update={"case_edition": "edition-2"}),
            )
            app.state.runtime_context_candidates = replace(
                profile,
                cases=(edition_case,),
                window_cases=(replace(profile.window_cases[0], case_edition="edition-2"),),
            )
            changed_edition = client.get(route, params={"cursor": first_cursor}, headers=headers)
            assert changed_edition.status_code == 409 and "start again" in changed_edition.text
            app.state.runtime_context_candidates = profile
            assert (
                client.get(route, params={"cursor": first_cursor}, headers=headers).status_code
                == 200
            )

            expiring = client.get(route, params={"limit": 1}, headers=headers).json()["next_cursor"]
            saved_cursor = profile._window_cursors.read(expiring)
            assert saved_cursor is not None
            with profile._window_cursors._lock:
                profile._window_cursors._entries[expiring] = replace(saved_cursor, expires_at=0.0)
            expired = client.get(route, params={"cursor": expiring}, headers=headers)
            assert expired.status_code == 409 and "start again" in expired.text

            # Adaptive byte capacity splits a requested two-window page without truncation.
            tight_policy = replace(
                profile.window_http_policy, max_page_bytes=len(first.content) + 64
            )
            app.state.runtime_context_candidates = replace(profile, window_http_policy=tight_policy)
            tight = client.get(route, params={"limit": 2}, headers=headers)
            assert tight.status_code == 200, tight.text
            assert len(tight.content) <= tight_policy.max_page_bytes
            assert len(tight.json()["windows"]) == 1 and tight.json()["next_cursor"]
            tight_cursor = tight.json()["next_cursor"]
            tiny_policy = replace(profile.window_http_policy, max_page_bytes=128)
            app.state.runtime_context_candidates = replace(profile, window_http_policy=tiny_policy)
            assert client.get(route, params={"limit": 1}, headers=headers).status_code == 409
            app.state.runtime_context_candidates = profile
            assert (
                client.get(route, params={"cursor": tight_cursor}, headers=headers).status_code
                == 409
            )

            # Every unresolved key remains accessible through scoped, bounded pages.
            missing_set = make_set(plan2, ())
            missing_profile = replace(
                profile,
                window_cases=(replace(profile.window_cases[0], set_ref=missing_set),),
            )
            app.state.runtime_context_candidates = missing_profile
            assert (
                client.get(route, params={"cursor": first_cursor}, headers=headers).status_code
                == 409
            )
            missing_first = client.get(route, params={"limit": 3}, headers=headers)
            assert missing_first.status_code == 200, missing_first.text
            missing_page = missing_first.json()
            unresolved_cursor = missing_page["next_cursor"]
            normalized_example = {**missing_page, "next_cursor": "x" * 43}
            assert normalized_example == context_routes._CONTEXT_WINDOWS_SUCCESS_EXAMPLE
            missing_keys: list[str] = []
            while True:
                assert (
                    missing_page["status"] == "blocked" and missing_page["unresolved_count"] == 13
                )
                assert len(missing_page["unresolved_source_keys"]) <= 3
                assert missing_page["authoritative_for"] == [] and not missing_page["windows"]
                missing_keys.extend(missing_page["unresolved_source_keys"])
                next_cursor = missing_page["next_cursor"]
                if next_cursor is None:
                    break
                next_page = client.get(route, params={"cursor": next_cursor}, headers=headers)
                assert next_page.status_code == 200, next_page.text
                assert len(next_page.content) <= profile.window_http_policy.max_page_bytes
                missing_page = next_page.json()
            assert missing_keys == [f"fragment-{index}" for index in range(13)]
            app.state.runtime_context_candidates = profile

            assert {
                source.selection.request.grant_id: rights.current_head(
                    source.selection.request.grant_id
                ).current_event_sha256
                for source in selected
            } == grants_before
            new_audit = [
                json.loads(line) for line in audit_path.read_text().splitlines()[audit_before:]
            ]
            assert any(
                event["actor"] == actor
                and event["decision"] == "admitted"
                and event["purpose_of_use"] == "case-analysis"
                for event in new_audit
            )
            original_hold = context_routes.hold_context_window_delivery

            @contextmanager
            def revoke_before_delivery(**kwargs):
                rights.revoke(signed_revocation)
                with original_hold(**kwargs) as value:
                    yield value

            with monkeypatch.context() as patch:
                patch.setattr(
                    context_routes, "hold_context_window_delivery", revoke_before_delivery
                )
                interrupted = client.get(route, params={"limit": 1}, headers=headers)
            assert interrupted.status_code == 403
            assert "Declared evidence fragment" not in interrupted.text
            assert (
                client.get(route, params={"cursor": first_cursor}, headers=headers).status_code
                == 409
            )
            app.state.runtime_context_candidates = missing_profile
            assert (
                client.get(route, params={"cursor": unresolved_cursor}, headers=headers).status_code
                == 409
            )
        before_resume = len(attempts)
        with pytest.raises(ValueError, match="context_windows_receipt_unavailable"):
            asyncio.run(
                produce_context_window(
                    cas=cas,
                    rights=rights,
                    scope=scope,
                    plan_ref=plan2,
                    sources=selected,
                    window_index=1,
                    config=config,
                    budget=budget,
                    prior_receipt=receipts2[1],
                )
            )
        assert len(attempts) == before_resume
        after = read(set2, page=first_window_page)
        assert after.status == "blocked" and "fragment-12" in after.unresolved_source_keys
        assert after.expected_fragments == 13 and after.covered_fragments == 7
        assert after.total_windows == 2
        assert not after.windows and after.maximum_reserved_usd == "0.02"
        with (
            pytest.raises(SourceDeliveryRefusedError),
            hold_context_window_delivery(
                cas=cas,
                rights=rights,
                scope=scope,
                set_ref=set2,
                sources=selected,
                budget=budget,
                page=ContextWindowPage(start=0, limit=1),
            ),
        ):
            pass
