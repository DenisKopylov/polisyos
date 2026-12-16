"""Integration tests for the Scientist v2 orchestration facade."""

from __future__ import annotations

from decimal import Decimal

import pytest

from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.scholar.search.models import FetchResult, SearchConstraints, WebSearchHit
from polisyos.scholar.search.providers import ProviderFailoverPolicy
from polisyos.scholar.search.service import ScholarDeepSearchService
from polisyos.scientist.agent.critic import MockCriticAgent
from polisyos.scientist.agent.drafter_clients import MockDrafterAgent
from polisyos.scientist.agent.fabric import (
    ScientistAgentFabric,
    ScientistAgentFabricConfig,
    ScientistAgentFabricRequest,
)
from polisyos.scientist.agent.formalizer import MockFormalizerAgent
from polisyos.scientist.agent.pi import MockPIAgent


class _StaticProvider:
    name = "static"

    async def search(self, query, *, constraints, max_results, timeout_s):
        del constraints, timeout_s
        return [
            WebSearchHit(
                url="https://agency.gov/policy",
                title="Agency policy evidence",
                snippet=f"Evidence for {query}",
                provider=self.name,
                query=query,
                rank=1,
                source_type="government",
            )
        ][:max_results]


async def _fake_fetch_open_page(
    url,
    *,
    constraints,
    cache,
    timeout_s,
    user_agent,
    max_bytes,
    source_type_hint,
):
    del constraints, cache, timeout_s, user_agent, max_bytes
    return FetchResult(
        url=url,
        final_url=url,
        title="Agency report",
        text="Targeted support increased earnings and reduced hardship.",
        content_type="text/html",
        status="ok",
        content_sha256="hash-policy",
        source_type=source_type_hint,
    )


@pytest.mark.asyncio
async def test_scientist_agent_fabric_runs_with_web_swarm_and_reflexion(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "polisyos.scholar.search.service.fetch_open_page",
        _fake_fetch_open_page,
    )
    cas = FileSystemCAS(tmp_path / "cas")
    search_service = ScholarDeepSearchService(
        provider_policy=ProviderFailoverPolicy([_StaticProvider()]),
        cas=cas,
    )
    problem_frame = await MockPIAgent().create_problem_frame(
        "Reduce poverty with targeted transfers",
        domain_hint="economic",
    )
    fabric = ScientistAgentFabric(
        config=ScientistAgentFabricConfig(
            enabled=True,
            web_search_enabled=True,
            swarm_enabled=True,
            reflexion_enabled=True,
            max_reflexion_iterations=2,
            max_swarm_budget_usd=Decimal("0.01"),
            memory_index_path=tmp_path / "memory_index.txt",
        )
    )

    result = await fabric.run(
        ScientistAgentFabricRequest(
            run_id="R_test",
            variant_id="variant_1",
            model_name=None,
            llm_client=None,
            problem_frame=problem_frame,
            data_context={"metrics": []},
            drafter=MockDrafterAgent(),
            formalizer=MockFormalizerAgent(),
            critic=MockCriticAgent(default_verdict="APPROVE"),
            artifact_store=cas,
            max_iterations=2,
            search_service=search_service,
            search_constraints=SearchConstraints(allowed_domains=["agency.gov"]),
        )
    )

    assert result.result["verdict"] in {"APPROVE", "NEEDS_REVISION"}
    assert "web_evidence" in result.traces
    assert "supervisor" in result.traces
    assert "memory_index_ref" in result.traces
    assert result.draft.citations
    assert result.critique.citations


@pytest.mark.asyncio
async def test_scoped_candidate_discovery_stays_non_authoritative_through_fabric(
    monkeypatch,
    tmp_path,
):
    from polisyos.scientist.agent.protocols import ProblemFrame
    from tests.unit.scholar.search.test_scoped_search import build_scoped_search_fixture

    fixture = build_scoped_search_fixture(tmp_path)

    async def unexpected_tool_loop(**kwargs):
        raise AssertionError("scoped candidate discovery must not start an unscoped tool loop")

    monkeypatch.setattr(
        "polisyos.scientist.agent.fabric.run_tool_loop",
        unexpected_tool_loop,
    )

    class CapturingDrafter(MockDrafterAgent):
        last_problem_frame = None

        async def draft_policy(self, problem_frame, **kwargs):
            self.last_problem_frame = problem_frame
            draft = await super().draft_policy(problem_frame, **kwargs)
            draft.citations = [{"source_id": "forged", "url": "https://invalid.test/fake"}]
            draft.claim_supports = [
                {
                    "claim_id": fixture.request.claim_id,
                    "source_ids": ["forged"],
                    "snippet_ids": [fixture.wrong_group_snippet_id],
                    "support_score": 1.0,
                }
            ]
            return draft

    drafter = CapturingDrafter()
    problem_frame = ProblemFrame(
        frame_id="scoped-fabric-frame",
        domain="social_policy",
        problem_statement=fixture.original_question,
        goals=("Identify the responsible public body.",),
        constraints=("Retain the original language and scope.",),
    )

    def fabric(*, enabled=True, swarm=True):
        return ScientistAgentFabric(
            config=ScientistAgentFabricConfig(
                enabled=True,
                web_search_enabled=enabled,
                swarm_enabled=swarm,
                reflexion_enabled=False,
                memory_index_path=tmp_path / "memory_index.txt",
            )
        )

    request = ScientistAgentFabricRequest(
        run_id="scoped-fabric",
        variant_id="scope-1",
        model_name="test-tool-model",
        llm_client=object(),
        problem_frame=problem_frame,
        data_context={},
        drafter=drafter,
        formalizer=MockFormalizerAgent(),
        critic=MockCriticAgent(),
        artifact_store=fixture.cas,
        max_iterations=1,
        search_service=fixture.service,
        search_constraints=SearchConstraints(
            locale="uk",
            scoped_query=fixture.request,
        ),
    )
    with pytest.raises(ValueError, match="scoped_search_disabled"):
        await fabric(enabled=False).run(request)
    assert drafter.last_problem_frame is None

    for swarm in (False, True):
        result = await fabric(swarm=swarm).run(request)
        assert not result.draft.citations
        (link,) = result.draft.claim_supports
        assert link["claim_id"] == fixture.request.claim_id
        assert link["metadata"]["support_status"] == "unsupported"
        assert link["metadata"]["scoped_discovery"]["authority_purpose"] == "candidate_discovery"
        assert not link["source_ids"] and not link["snippet_ids"] and link["support_score"] == 0
        grounding = result.result["grounding"]
        assert not grounding["citations"]
        (projected,) = grounding["claim_links"]
        assert not projected["source_ids"] and not projected["snippet_span"]["snippet_ids"]
        assert projected["support_state"] == "insufficient"
    drafting = result.traces["supervisor"]["drafting"]["worker_results"]
    assert drafting
    for row in drafting:
        assert row["success"] and not row["citations"]
        assert row["output_data"]["claim_supports"] == result.draft.claim_supports
    web_trace = result.traces["web_evidence"]
    assert web_trace["claim_supports"] == 0
    assert web_trace["scoped_search_request"]["original_question"] == fixture.original_question
    assert web_trace["scoped_discovery"]["gap"] == fixture.request.gap
    assert web_trace["claim_gap_remains_open"] is True
    assert result.traces["tool_loop"]["used"] is False
    assert result.result["tool_loop_used"] is False

    worker = result.traces["supervisor"]["search"]["worker_results"][0]
    assert worker["output_data"]["scoped_search_request"] == fixture.request.model_dump(mode="json")
    assert worker["output_data"]["scoped_discovery"]["authority_purpose"] == "candidate_discovery"
    assert worker["confidence"] == 0
    assert all(item["score"] == 0 for item in worker["citations"])
    assert {row["snippet_id"] for row in worker["output_data"]["candidate_snippet_refs"]} == set(
        fixture.expected_snippet_ids
    )
    assert fixture.wrong_group_snippet_id not in {
        row["snippet_id"] for row in worker["output_data"]["candidate_snippet_refs"]
    }

    assert result.metrics["citation_count"] == 0
    assert result.metrics["candidate_snippet_count"] == len(fixture.expected_snippet_ids)
    assert result.metrics["citation_coverage"] == 0
    assert all(
        link["support_state"] == "insufficient"
        for link in result.result["grounding"]["claim_links"]
    )
    captured_frame = drafter.last_problem_frame
    assert captured_frame is not None
    assert captured_frame.goals == problem_frame.goals
    assert captured_frame.constraints == problem_frame.constraints
    assert "Candidate discovery only" in captured_frame.context["web_evidence_context"]
    assert fixture.request.gap in captured_frame.context["web_evidence_context"]
    assert fixture.provider.calls == []
