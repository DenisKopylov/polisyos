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
@pytest.mark.parametrize("limit", ["0.01", "0.044"])
async def test_scientist_agent_fabric_runs_with_web_swarm_and_reflexion(
    monkeypatch, tmp_path, limit
):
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
            max_swarm_budget_usd=Decimal(limit),
            memory_index_path=tmp_path / "memory_index.txt",
        )
    )

    operation = fabric.run(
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

    if limit == "0.01":
        with pytest.raises(ValueError, match="supervised_drafting_skipped") as failed:
            await operation
        refused = failed.value.failure["worker_reservations"]
        assert Decimal(refused["reserved_usd"]) == Decimal("0.009")
        assert {event["worker"] for event in refused["events"] if event["admitted"]} == {
            "scholar_search_worker"
        }
        assert not (tmp_path / "memory_index.txt").exists()
        return

    result = await operation
    events = result.traces["worker_reservations"]["events"]
    assert all(event["admitted"] for event in events)
    assert {event["worker"] for event in events} == {
        "scholar_search_worker",
        "drafter_worker",
        "critic_worker",
        "reflexion_evaluator_worker",
    }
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


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["drafting", "critique"])
@pytest.mark.parametrize("admitted", [False, True], ids=["skipped_for_cost", "all_failed"])
async def test_no_direct_attempt_after_supervised_refusal_or_failure(stage, admitted):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from polisyos.scientist.agent.critic import create_mock_problem_frame
    from polisyos.scientist.agent.formalizer import create_mock_draft

    frame = create_mock_problem_frame()
    bundle = await MockFormalizerAgent().formalize(
        create_mock_draft(problem_frame_ref=frame.frame_id)
    )
    attempt = AsyncMock(side_effect=RuntimeError("provider was called"))
    request = SimpleNamespace(
        run_id="run",
        variant_id="variant",
        model_name="local",
        drafter=SimpleNamespace(draft_policy=attempt),
        critic=SimpleNamespace(critique=attempt),
    )
    fabric = ScientistAgentFabric(
        config=ScientistAgentFabricConfig(
            max_swarm_budget_usd=Decimal("0.01" if admitted else "0.001"),
            drafter_self_moa_replicas=2,
            critic_vote_workers=2,
        )
    )
    traces = {}
    common = dict(
        request=request,
        supervisor=fabric._make_supervisor({}),
        problem_frame=frame,
        traces=traces,
        iteration=0,
    )
    reason = "failed" if admitted else "skipped"
    command = (
        fabric._draft_policy(**common, data_context={}, hint_lines=[])
        if stage == "drafting"
        else fabric._critique_policy(**common, trinity_bundle=bundle)
    )
    with pytest.raises(ValueError, match=f"^supervised_{stage}_{reason}$"):
        await command
    trace = traces["supervisor"][stage]
    assert trace["winner_task_ids"] == []
    assert len(trace["skipped_task_ids"]) == (0 if admitted else 2)
    assert attempt.await_count == len(trace["worker_results"]) == (2 if admitted else 0)
    assert all(not worker["success"] for worker in trace["worker_results"])


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [False, True])
async def test_supervised_draft_consumes_the_elected_representative(partial):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from polisyos.scientist.agent.critic import create_mock_problem_frame
    from polisyos.scientist.agent.formalizer import create_mock_draft

    frame = create_mock_problem_frame()
    drafts = [
        create_mock_draft(draft_id=f"draft_{i}", narrative=text, problem_frame_ref=frame.frame_id)
        for i, text in enumerate(["other", "shared", "shared"])
    ]
    for draft, score in zip(drafts, (0.95, 0.6, 0.9), strict=True):
        draft.confidence = score
    attempts = [*drafts, RuntimeError("failed replica")] if partial else drafts
    attempt = AsyncMock(side_effect=attempts)
    request = SimpleNamespace(
        run_id="run",
        variant_id="variant",
        model_name="local",
        drafter=SimpleNamespace(draft_policy=attempt),
    )
    fabric = ScientistAgentFabric(
        config=ScientistAgentFabricConfig(
            max_parallel_workers=1, drafter_self_moa_replicas=len(attempts)
        )
    )
    traces = {}
    draft = await fabric._draft_policy(
        request=request,
        supervisor=fabric._make_supervisor({}),
        problem_frame=frame,
        traces=traces,
        data_context={},
        hint_lines=[],
    )
    result = traces["supervisor"]["drafting"]
    assert attempt.await_count == len(attempts)
    assert result["status"] == ("partial" if partial else "ok")
    assert len(result["winner_task_ids"]) == 2
    assert (
        draft.draft_id == result["synthesized_data"]["votes"][0]["output_data"]["draft"]["draft_id"]
    )
    assert draft.draft_id == "draft_2"

    from polisyos.scientist.agent.fabric import _selected_worker_output
    from polisyos.scientist.agent.supervisor import SupervisorRunResult

    replay = SupervisorRunResult.model_validate(result)
    assert _selected_worker_output(replay, "drafting")["draft"]["draft_id"] == "draft_2"
    # Replacing the elected result with a real but losing draft must not work.
    replay.synthesized_data["votes"][0]["output_data"] = replay.worker_results[0].output_data
    with pytest.raises(ValueError, match="supervised_drafting_missing_representative"):
        _selected_worker_output(replay, "drafting")
    replay.winner_task_ids.clear()
    with pytest.raises(ValueError, match="supervised_drafting_failed"):
        _selected_worker_output(replay, "drafting")


@pytest.mark.asyncio
async def test_supervised_draft_refuses_a_different_problem_without_retry():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from polisyos.scientist.agent.critic import create_mock_problem_frame
    from polisyos.scientist.agent.formalizer import create_mock_draft

    attempt = AsyncMock(return_value=create_mock_draft(problem_frame_ref="other"))
    fabric = ScientistAgentFabric(config=ScientistAgentFabricConfig(drafter_self_moa_replicas=1))
    request = SimpleNamespace(
        run_id="run",
        variant_id="variant",
        model_name="local",
        drafter=SimpleNamespace(draft_policy=attempt),
    )
    with pytest.raises(ValueError, match="^inconsistent_worker_draft$"):
        await fabric._draft_policy(
            request=request,
            supervisor=fabric._make_supervisor({}),
            problem_frame=create_mock_problem_frame(frame_id="this"),
            traces={},
            data_context={},
            hint_lines=[],
        )
    assert attempt.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cap", "failed_stage", "counts"),
    [
        ("0", "drafting", (0, 0)),
        ("0.004", "critique", (1, 0)),
        ("0.005", "evaluation", (1, 1)),
        ("0.006", None, (1, 1)),
    ],
)
async def test_swarm_reserves_across_stages_and_never_spends_zero_balance(
    tmp_path,
    cap,
    failed_stage,
    counts,
):
    from unittest.mock import AsyncMock

    from polisyos.scientist.agent.critic import create_mock_problem_frame

    drafter, critic = MockDrafterAgent(), MockCriticAgent()
    drafter.draft_policy = AsyncMock(wraps=drafter.draft_policy)
    critic.critique = AsyncMock(wraps=critic.critique)
    fabric = ScientistAgentFabric(
        config=ScientistAgentFabricConfig(
            enabled=True,
            swarm_enabled=True,
            drafter_self_moa_replicas=1,
            critic_vote_workers=1,
            max_swarm_budget_usd=Decimal(cap),
            memory_index_path=tmp_path / "memory.json",
        )
    )
    request = ScientistAgentFabricRequest(
        run_id="budget",
        variant_id="candidate",
        model_name=None,
        llm_client=None,
        problem_frame=create_mock_problem_frame(),
        data_context={},
        drafter=drafter,
        formalizer=MockFormalizerAgent(),
        critic=critic,
        artifact_store=FileSystemCAS(tmp_path / "cas"),
        max_iterations=1,
    )
    if failed_stage:
        with pytest.raises(ValueError, match=f"^supervised_{failed_stage}_skipped$") as failure:
            await fabric.run(request)
        snapshot = failure.value.failure["worker_reservations"]
        assert snapshot["events"][-1]["reason"] == "limit"
        assert snapshot["events"][-1]["admitted"] is False
    else:
        response = await fabric.run(request)
        snapshot = response.traces["worker_reservations"]
        assert Decimal(snapshot["remaining_usd"]) == 0
        assert [row["worker"] for row in snapshot["events"]] == [
            "drafter_worker",
            "critic_worker",
            "reflexion_evaluator_worker",
        ]
    assert (drafter.draft_policy.await_count, critic.critique.await_count) == counts
    held = sum(
        (Decimal(event["bound_usd"]) for event in snapshot["events"] if event["admitted"]),
        Decimal(0),
    )
    assert held == Decimal(snapshot["reserved_usd"]) <= Decimal(cap)
    assert Decimal(snapshot["remaining_usd"]) + held == Decimal(cap)


@pytest.mark.asyncio
async def test_concurrent_worker_groups_cannot_both_reserve_the_last_attempt():
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from polisyos.scientist.agent.critic import create_mock_problem_frame
    from polisyos.scientist.agent.formalizer import create_mock_draft

    frame = create_mock_problem_frame()
    attempt = AsyncMock(return_value=create_mock_draft(problem_frame_ref=frame.frame_id))
    request = SimpleNamespace(
        run_id="run",
        variant_id="variant",
        model_name=None,
        drafter=SimpleNamespace(draft_policy=attempt),
    )
    fabric = ScientistAgentFabric(
        config=ScientistAgentFabricConfig(
            drafter_self_moa_replicas=1, max_swarm_budget_usd=Decimal("0.003")
        )
    )
    parent = fabric._make_supervisor({})

    async def submit(index):
        return await fabric._draft_policy(
            request=request,
            supervisor=parent,
            problem_frame=frame,
            traces={},
            data_context={},
            hint_lines=[],
            iteration=index,
        )

    outcomes = await asyncio.gather(submit(0), submit(1), return_exceptions=True)
    assert attempt.await_count == 1
    assert [str(r) for r in outcomes if isinstance(r, Exception)] == ["supervised_drafting_skipped"]
    assert len([r for r in outcomes if hasattr(r, "draft_id")]) == 1


@pytest.mark.parametrize("amount", ["NaN", "Infinity", "-Infinity", "-0.0001"])
def test_invalid_execution_budget_is_rejected_before_grounding(monkeypatch, amount):
    monkeypatch.setenv("POLISYOS_SCIENTIST_SWARM_MAX_BUDGET_USD", amount)
    with pytest.raises(ValueError, match="invalid_swarm_budget"):
        ScientistAgentFabricConfig.from_env()
