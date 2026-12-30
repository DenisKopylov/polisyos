from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from polisyos.scholar.search.models import (
    ClaimSupportLink,
    QueryGraph,
    QueryNode,
    ResearchBrief,
    SourceMetadata,
    SourceSnippet,
    WebEvidenceBundle,
)
from polisyos.scientist.agent.protocols import CritiqueReport, DraftResult, ProblemFrame
from polisyos.scientist.agent.workers import (
    WorkerBudgetHints,
    WorkerCitation,
    WorkerExecutionMode,
    WorkerSourcePolicy,
    WorkerTaskEnvelope,
    WorkerTaskResult,
    build_critic_worker_handler,
    build_drafter_worker_handler,
    build_reflexion_evaluator_worker_handler,
    build_scholar_search_worker_handler,
    build_sectioned_worker_envelopes,
    build_self_moa_worker_envelopes,
    build_worker_tool_registry,
    critique_from_payload,
    draft_from_payload,
)

_WORKER_PAYLOAD_READERS = (
    pytest.param(
        draft_from_payload,
        {
            "draft_id": "draft-legacy",
            "problem_frame_ref": "frame-1",
            "narrative": "legacy draft",
        },
        id="draft",
    ),
    pytest.param(
        critique_from_payload,
        {
            "report_id": "critique-legacy",
            "ir_ref": "ir-1",
            "problem_frame_ref": "frame-1",
            "verdict": "NEEDS_REVISION",
        },
        id="critique",
    ),
)


@pytest.mark.asyncio
async def test_drafter_and_critic_handlers_share_citation_projection_only() -> None:
    problem_frame = ProblemFrame(
        frame_id="frame-1",
        domain="public_policy",
        problem_statement="Assess this policy proposal.",
    )
    created_at = datetime(2025, 12, 15, 10, 20, 30, tzinfo=UTC)
    raw_citations = [
        {
            "url": "https://alpha.example/source",
            "title": None,
            "snippet": "Alpha evidence",
            "source_id": 7,
            "start_char": "4",
            "end_char": -2,
            "score": "-0.2",
        },
        {"url": "   ", "title": "blank URL must be dropped"},
        {
            "url": "https://beta.example/source",
            "title": "Beta",
            "snippet": "Beta evidence",
            "source_id": "source-beta",
            "start_char": "not-an-integer",
            "end_char": "9",
            "score": "0.75",
        },
        {"url": "https://gamma.example/source", "title": "Beyond the cap"},
    ]
    draft = DraftResult(
        draft_id="draft-1",
        problem_frame_ref=problem_frame.frame_id,
        narrative="A distinct draft narrative.",
        citations=raw_citations,
        claim_supports=[{"claim_id": "claim-1"}],
        grounding_notes=["Candidate evidence remains distinct."],
        confidence=0.64,
        created_at=created_at,
    )
    critique = CritiqueReport(
        report_id="critique-1",
        ir_ref="ir-1",
        problem_frame_ref=problem_frame.frame_id,
        verdict="NEEDS_REVISION",
        reflexion_hint="Recheck cited support.",
        citations=raw_citations,
        overall_quality=0.82,
        created_at=created_at,
    )

    class FakeDrafter:
        async def draft_policy(self, *_args, **_kwargs):
            return draft

    class FakeCritic:
        async def critique(self, *_args, **_kwargs):
            return critique

    draft_handler = build_drafter_worker_handler(FakeDrafter(), problem_frame=problem_frame)
    critique_handler = build_critic_worker_handler(
        FakeCritic(),
        problem_frame=problem_frame,
        trinity_bundle=object(),
    )
    draft_result = await draft_handler(
        WorkerTaskEnvelope(
            task_id="draft-task",
            worker_name="drafter_worker",
            objective="Draft from current evidence.",
            source_policy=WorkerSourcePolicy(max_citations=3),
        )
    )
    critique_result = await critique_handler(
        WorkerTaskEnvelope(
            task_id="critic-task",
            worker_name="critic_worker",
            objective="Critique the proposal.",
            input_payload={"depth": "deep"},
            source_policy=WorkerSourcePolicy(max_citations=3),
        )
    )

    expected_citations = [
        WorkerCitation(
            url="https://alpha.example/source",
            title="",
            snippet="Alpha evidence",
            source_id="7",
            start_char=4,
            end_char=0,
            score=0.0,
        ),
        WorkerCitation(
            url="https://beta.example/source",
            title="Beta",
            snippet="Beta evidence",
            source_id="source-beta",
            start_char=None,
            end_char=9,
            score=0.75,
        ),
    ]
    assert draft_result.citations == expected_citations
    assert critique_result.citations == expected_citations
    assert draft_result.output_text == "A distinct draft narrative."
    assert set(draft_result.output_data) == {"draft", "claim_supports", "grounding_notes"}
    assert draft_result.output_data["claim_supports"] == [{"claim_id": "claim-1"}]
    assert draft_result.output_data["grounding_notes"] == ["Candidate evidence remains distinct."]
    assert draft_result.confidence == 0.64
    assert critique_result.output_text == (
        "Verdict: NEEDS_REVISION\nIssues: 0\nRecheck cited support."
    )
    assert set(critique_result.output_data) == {"critique", "verdict", "issue_count"}
    assert critique_result.output_data["verdict"] == "NEEDS_REVISION"
    assert critique_result.output_data["issue_count"] == 0
    assert critique_result.confidence == 0.82
    assert draft_from_payload(draft_result.output_data["draft"]).created_at == created_at
    assert critique_from_payload(critique_result.output_data["critique"]).created_at == created_at


@pytest.mark.parametrize(("reader", "payload"), _WORKER_PAYLOAD_READERS)
def test_worker_payload_accepts_an_omitted_legacy_created_at(reader, payload) -> None:
    before = datetime.now(UTC)
    restored = reader(payload)
    after = datetime.now(UTC)

    assert before <= restored.created_at <= after


@pytest.mark.parametrize(("reader", "payload"), _WORKER_PAYLOAD_READERS)
def test_worker_payload_parses_a_supplied_created_at(reader, payload) -> None:
    expected = datetime(2025, 2, 3, 4, 5, 6, tzinfo=UTC)

    restored = reader({**payload, "created_at": expected.isoformat()})

    assert restored.created_at == expected


@pytest.mark.parametrize(("reader", "payload"), _WORKER_PAYLOAD_READERS)
@pytest.mark.parametrize(
    "created_at",
    [
        pytest.param(None, id="explicit-null"),
        pytest.param(123, id="non-string"),
        pytest.param("not-a-timestamp", id="invalid-string"),
    ],
)
def test_worker_payload_rejects_corrupt_supplied_created_at(reader, payload, created_at) -> None:
    with pytest.raises((TypeError, ValueError), match="created_at"):
        reader({**payload, "created_at": created_at})


@pytest.mark.asyncio
async def test_worker_tool_registry_enforces_expected_output_schema() -> None:
    async def worker(task: WorkerTaskEnvelope) -> WorkerTaskResult:
        return WorkerTaskResult(
            task_id=task.task_id,
            worker_name=task.worker_name,
            output_text="done",
            output_data={"wrong_key": True},
        )

    registry = build_worker_tool_registry({"schema_worker": worker})
    result = await registry.aexecute(
        "schema_worker",
        {
            "envelope": WorkerTaskEnvelope(
                task_id="task-1",
                worker_name="schema_worker",
                objective="produce structured output",
                expected_output_schema={
                    "type": "object",
                    "required": ["answer"],
                    "properties": {"answer": {"type": "string"}},
                },
            ).model_dump(mode="json", exclude_none=True)
        },
    )

    assert result.error is None
    payload = WorkerTaskResult.model_validate(result.result)
    assert payload.success is False
    assert payload.error_type == "invalid_worker_output"
    assert payload.error == "output_data missing required keys: answer"


@pytest.mark.asyncio
async def test_worker_tool_registry_enforces_source_policy() -> None:
    async def worker(task: WorkerTaskEnvelope) -> WorkerTaskResult:
        return WorkerTaskResult(
            task_id=task.task_id,
            worker_name=task.worker_name,
            output_text="claim",
            citations=[
                WorkerCitation(
                    url="https://blocked.example/report",
                    snippet="blocked source",
                )
            ],
        )

    registry = build_worker_tool_registry({"policy_worker": worker})
    result = await registry.aexecute(
        "policy_worker",
        {
            "envelope": WorkerTaskEnvelope(
                task_id="task-1",
                worker_name="policy_worker",
                objective="collect evidence",
                source_policy=WorkerSourcePolicy(
                    require_citations=True,
                    min_citations=1,
                    blocked_domains=["blocked.example"],
                ),
            ).model_dump(mode="json", exclude_none=True)
        },
    )

    assert result.error is None
    payload = WorkerTaskResult.model_validate(result.result)
    assert payload.success is False
    assert payload.error_type == "source_policy_violation"
    assert payload.error == "blocked citation domain: blocked.example"


def test_sectioned_and_self_moa_envelope_builders() -> None:
    sectioned = build_sectioned_worker_envelopes(
        worker_name="research_worker",
        objective="parent objective",
        sections={"macro": "macro policy", "legal": "legal policy"},
        shared_constraints=["cite sources"],
        source_policy=WorkerSourcePolicy(require_citations=True),
        budget_hints=WorkerBudgetHints(max_cost_usd=Decimal("0.001")),
    )

    assert [item.section_id for item in sectioned] == ["macro", "legal"]
    assert sectioned[0].mode == WorkerExecutionMode.SECTIONING
    assert sectioned[0].constraints == ["cite sources"]
    assert sectioned[0].budget_hints.max_cost_usd == Decimal("0.001")

    replicas = build_self_moa_worker_envelopes(
        sectioned[0].model_copy(update={"vote_group_id": "policy_vote"}),
        replicas=3,
    )
    assert [item.task_id for item in replicas] == [
        f"{sectioned[0].task_id}__replica_0",
        f"{sectioned[0].task_id}__replica_1",
        f"{sectioned[0].task_id}__replica_2",
    ]
    assert all(item.mode == WorkerExecutionMode.SELF_MOA for item in replicas)
    assert all(item.vote_group_id == "policy_vote" for item in replicas)


@pytest.mark.asyncio
async def test_scholar_search_worker_handler_adapts_web_evidence_bundle() -> None:
    class FakeSearchService:
        async def deep_search(self, **kwargs):
            del kwargs
            brief = ResearchBrief(question="policy question")
            graph = QueryGraph(
                brief=brief,
                nodes=[
                    QueryNode(
                        node_id="q0",
                        query="policy question",
                        perspective="overview",
                    )
                ],
                root_node_ids=["q0"],
            )
            return WebEvidenceBundle(
                bundle_id="bundle-1",
                brief=brief,
                query_graph=graph,
                sources=[
                    SourceMetadata(
                        source_id="src-1",
                        url="https://example.org/report",
                        title="Example Report",
                        domain="example.org",
                    )
                ],
                snippets=[
                    SourceSnippet(
                        snippet_id="sn-1",
                        source_id="src-1",
                        url="https://example.org/report",
                        query_node_id="q0",
                        perspective="overview",
                        text="Observed policy evidence.",
                        start_char=10,
                        end_char=35,
                        relevance_score=0.9,
                    )
                ],
                claim_supports=[
                    ClaimSupportLink(
                        claim_id="claim-1",
                        claim_text="policy question",
                        snippet_ids=["sn-1"],
                        source_ids=["src-1"],
                        support_score=0.9,
                    )
                ],
            )

    handler = build_scholar_search_worker_handler(FakeSearchService())
    result = await handler(
        WorkerTaskEnvelope(
            task_id="task-1",
            worker_name="scholar_worker",
            objective="policy question",
            source_policy=WorkerSourcePolicy(require_citations=True, min_citations=1),
            budget_hints=WorkerBudgetHints(max_tokens=4096, timeout_s=5.0),
        )
    )

    assert result.success is True
    assert result.confidence == 0.9
    assert result.citations == [
        WorkerCitation(
            url="https://example.org/report",
            title="Example Report",
            snippet="Observed policy evidence.",
            source_id="src-1",
            start_char=10,
            end_char=35,
            score=0.9,
        )
    ]
    assert result.output_data["bundle_id"] == "bundle-1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("output_data", "candidate_schema", "schema_score"),
    [
        pytest.param({"answer": "ok"}, {"required": ["answer"]}, 1.0, id="valid"),
        pytest.param({"scorecard": {}}, {"required": ["answer"]}, 0.3, id="missing-answer"),
        pytest.param({"answer": "ok"}, None, 1.0, id="reply-schema-only"),
    ],
)
async def test_reflexion_worker_separates_candidate_and_reply_schemas(
    output_data, candidate_schema, schema_score
) -> None:
    from polisyos.scientist.agent.reflexion_evaluator import RubricReflexionEvaluator

    evaluator = RubricReflexionEvaluator()
    payload = {
        "objective": "Explain subsidy tradeoffs",
        "output_text": "A subsidy can shift investment but needs fiscal caps.",
        "output_data": output_data,
        "citations": [{"url": "https://example.org/policy", "snippet": "Fiscal caps matter."}],
    }
    if candidate_schema is not None:
        payload["expected_output_schema"] = candidate_schema
    task = WorkerTaskEnvelope(
        task_id="eval-task",
        worker_name="reflexion_eval",
        objective="Evaluate a policy answer",
        expected_output_schema={"type": "object", "required": ["scorecard"]},
        input_payload=payload,
    )
    result = (await build_reflexion_evaluator_worker_handler(evaluator)(task)).bound_to(task)
    expected = evaluator.evaluate_candidate(**payload)

    assert result.success is True
    assert result.output_data == {"scorecard": expected.model_dump(mode="json")}
    assert expected.schema_score == pytest.approx(schema_score)


@pytest.mark.asyncio
async def test_scoped_search_worker_keeps_candidate_boundary(tmp_path) -> None:
    from tests.unit.scholar.search.test_scoped_search import build_scoped_search_fixture

    fixture = build_scoped_search_fixture(tmp_path)

    class RecordingSearchService:
        persist_bundle = fixture.service.persist_bundle
        load_scoped_result = fixture.service.load_scoped_result

        def __init__(self) -> None:
            self.calls = []

        async def deep_search(self, **kwargs):
            self.calls.append(kwargs)
            return await fixture.service.deep_search(**kwargs)

    search_service = RecordingSearchService()
    handler = build_scholar_search_worker_handler(search_service)
    task = WorkerTaskEnvelope(
        task_id="scoped-worker",
        worker_name="scholar_search_worker",
        objective=fixture.original_question,
        constraints=["This task text must not become a second claim."],
        source_policy=WorkerSourcePolicy(
            require_citations=True,
            require_snippets=True,
            min_citations=1,
            allowed_domains=[fixture.source.domain],
            locale="uk",
            scoped_query=fixture.request,
        ),
    )

    result = await handler(task)

    assert "scoped_query" not in WorkerSourcePolicy().model_dump()
    assert len(search_service.calls) == 1
    assert search_service.calls[0]["question"] == fixture.original_question
    assert search_service.calls[0]["claim_texts"] == [fixture.original_question]
    assert search_service.calls[0]["constraints"].scoped_query == fixture.request
    assert result.success is True
    assert result.confidence == 0
    assert result.warnings == [
        "scoped_candidate_discovery_only",
        "claim_gap_remains_open",
    ]
    assert "Candidate discovery only" in result.output_text
    assert fixture.original_question in result.output_text
    assert fixture.request.gap in result.output_text
    assert "gap remains open" in result.output_text
    assert fixture.wrong_group_snippet_id not in result.output_text
    assert len(result.citations) == len(fixture.expected_snippet_ids)
    assert all(citation.score == 0 for citation in result.citations)

    from polisyos.core.artifacts import ArtifactRef
    from polisyos.fabric.entity_resolution import EntityMatchStore, WeightedEntityMatchResolver

    ref = ArtifactRef.model_validate(result.output_data["scoped_result_ref"])
    assert ref.manifest_profile_sha256
    reopened, stored = fixture.service.load_scoped_result(ref, request=fixture.request)
    assert reopened.bundle_id == result.output_data["bundle_id"]
    assert {row.snippet_id for row in stored} == set(fixture.expected_snippet_ids)
    assert all(row.entity.scope_id != fixture.wrong_group.scope_id for row in stored)
    # A second register with the same name can yield a candidate but has no decision.
    observation = stored[0]
    other = observation.entity.model_copy(
        update={"source": "other-register", "provenance_ref": "fixture:independent-entry"}
    )
    resolver = WeightedEntityMatchResolver()
    matches = resolver.resolve([observation.entity, other])
    assert len(matches) == 1
    store = EntityMatchStore(fixture.cas)
    batch = store.persist_candidates(
        matches,
        method=resolver.method,
        metadata={"scoped_result_ref": ref.model_dump_json(), "snippet_id": observation.snippet_id},
    )
    loaded = store.load_candidates(batch)
    assert ArtifactRef.model_validate_json(loaded.metadata["scoped_result_ref"]) == ref
    assert loaded.candidates == matches
    assert store.latest_override(matches[0].match_id) is None

    support = result.output_data["claim_supports"][0]
    assert support["source_ids"] == []
    assert support["snippet_ids"] == []
    assert support["support_score"] == 0
    assert support["metadata"]["support_status"] == "unsupported"
    discovery = result.output_data["scoped_discovery"]
    assert discovery["authority_purpose"] == "candidate_discovery"
    assert {row["snippet_id"] for row in result.output_data["candidate_snippet_refs"]} == set(
        fixture.expected_snippet_ids
    )
    excluded = [
        row for row in discovery["excluded"] if row["snippet_id"] == fixture.wrong_group_snippet_id
    ]
    assert len(excluded) == 1
    assert {"entity_id_mismatch", "namespace_mismatch"} <= set(excluded[0]["reasons"])
    assert fixture.provider.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("substitution", ["original_corpus", "same_ids_changed_text"])
async def test_scoped_worker_rejects_misrouted_result(tmp_path, substitution: str) -> None:
    from tests.unit.scholar.search.test_scoped_search import build_scoped_search_fixture

    fixture = build_scoped_search_fixture(tmp_path)

    class MisroutedResult:
        deep_search = fixture.service.deep_search
        load_scoped_result = fixture.service.load_scoped_result

        def persist_bundle(self, bundle):
            assert bundle.is_scoped_discovery
            if substitution == "original_corpus":
                return fixture.corpus_ref
            ref = fixture.service.persist_bundle(bundle)
            # The selected CAS view stays intact. Only the in-memory quote changes.
            bundle.snippets[0] = bundle.snippets[0].model_copy(update={"text": "Approved"})
            return ref

    task = WorkerTaskEnvelope(
        task_id="misrouted-search",
        worker_name="scholar_search_worker",
        objective=fixture.original_question,
        source_policy=WorkerSourcePolicy(scoped_query=fixture.request),
    )
    handler = build_scholar_search_worker_handler(MisroutedResult())
    reason = (
        "scoped_search_result_changed"
        if substitution == "same_ids_changed_text"
        else "not scoped discovery"
    )
    with pytest.raises(ValueError, match=reason):
        await handler(task)
    assert fixture.provider.calls == []


@pytest.mark.asyncio
async def test_scoped_search_worker_rejects_question_mismatch_before_search(
    tmp_path,
) -> None:
    from tests.unit.scholar.search.test_scoped_search import build_scoped_search_fixture

    fixture = build_scoped_search_fixture(tmp_path)
    fixture_request = fixture.request

    class SearchMustNotRun:
        calls = 0

        async def deep_search(self, **kwargs):
            self.calls += 1
            raise AssertionError("mismatched scoped request must not be searched")

    search_service = SearchMustNotRun()
    handler = build_scholar_search_worker_handler(search_service)
    with pytest.raises(ValueError, match="scoped_search_question_mismatch"):
        await handler(
            WorkerTaskEnvelope(
                task_id="mismatched-scoped-worker",
                worker_name="scholar_search_worker",
                objective="A changed question",
                source_policy=WorkerSourcePolicy(
                    scoped_query=fixture_request,
                ),
            )
        )
    assert search_service.calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("valid_review", [True, False])
async def test_worker_forwards_incomplete_review_through_readback_and_refinement(
    valid_review: bool,
) -> None:
    from polisyos.scientist.agent.drafter import (
        MockDrafterAgent,
        MultiPassConfig,
        MultiPassLLMDrafter,
    )
    from polisyos.scientist.agent.fabric import _grounding_contract
    from tests.unit.scientist.agent.test_multipass_drafter import SequenceLLM, _problem_frame

    original = MockDrafterAgent()
    review = '{"findings":[]}' if valid_review else '{"interventions":[]}'
    handler = build_drafter_worker_handler(
        MultiPassLLMDrafter(
            original,
            config=MultiPassConfig(max_passes=2, constitution_enabled=False),
            llm_client=SequenceLLM([review]),
        ),
        problem_frame=_problem_frame(),
    )
    issued = await handler(
        WorkerTaskEnvelope(task_id="review", worker_name="drafter_worker", objective="Propose")
    )
    restored = WorkerTaskResult.model_validate_json(issued.model_dump_json())
    assert restored.success and restored.output_text
    draft = draft_from_payload(restored.output_data["draft"])
    assert restored.warnings == (
        [] if valid_review else ["draft_review_unresolved:side_effects_check:parse_failed"]
    )
    assert [(check.stage, check.reason) for check in draft.unresolved_checks] == (
        [] if valid_review else [("side_effects_check", "parse_failed")]
    )
    assert ("unresolved_checks" in restored.output_data["draft"]) is not valid_review
    revised = await original.refine_draft(
        draft,
        CritiqueReport(
            report_id="review",
            ir_ref="ir",
            problem_frame_ref=draft.problem_frame_ref,
            verdict="NEEDS_REVISION",
            reflexion_hint="Clarify the wording.",
        ),
    )
    assert revised.unresolved_checks == draft.unresolved_checks
    assert _grounding_contract(revised).get("unresolved_checks", []) == (
        [] if valid_review else [{"stage": "side_effects_check", "reason": "parse_failed"}]
    )


@pytest.mark.asyncio
async def test_critic_worker_rechecks_review_and_consumed_issue_set():
    from copy import deepcopy

    from polisyos.scientist.agent.critic import MockCriticAgent, create_mock_problem_frame
    from polisyos.scientist.agent.fabric import _read_worker_critique
    from polisyos.scientist.agent.formalizer import MockFormalizerAgent, create_mock_draft
    from polisyos.scientist.agent.protocols import CritiqueSeverity

    bundle = await MockFormalizerAgent().formalize(create_mock_draft())
    frame = create_mock_problem_frame()
    handler = build_critic_worker_handler(
        MockCriticAgent(), problem_frame=frame, trinity_bundle=bundle
    )
    result = await handler(
        WorkerTaskEnvelope(task_id="review", worker_name="critic_worker", objective="Review")
    )
    delivered = WorkerTaskResult.model_validate_json(result.model_dump_json()).output_data
    actual = _read_worker_critique(delivered, frame, bundle)
    assert actual.verdict != "APPROVE"
    assert any(issue.severity is CritiqueSeverity.WARNING for issue in actual.issues)
    assert len(actual.issues) == delivered["issue_count"] > 0

    for change in (
        {"ir_ref": "another"},
        {"report_id": "  "},
        {"report_id": None},
        {"problem_frame_ref": "another"},
        {"issues": []},
        {"issues": [None]},
        {"issues": {}},
        {"verdict": "APPROVE"},
    ):
        modified = deepcopy(delivered)
        modified["critique"].update(change)
        with pytest.raises(ValueError):
            _read_worker_critique(modified, frame, bundle)
    for change in ({"issue_count": True}, {"verdict": "APPROVE"}, {"critique": None}):
        with pytest.raises(ValueError):
            _read_worker_critique({**delivered, **change}, frame, bundle)
    corrupted = deepcopy(delivered)
    corrupted["critique"]["issues"][0] = "not an issue"
    with pytest.raises(ValueError):
        critique_from_payload(corrupted["critique"])
    corrupted = deepcopy(delivered)
    corrupted["critique"]["issues"][0]["severity"] = "blocker"
    corrupted["verdict"] = corrupted["critique"]["verdict"] = "APPROVE"
    with pytest.raises(ValueError):
        _read_worker_critique(corrupted, frame, bundle)


@pytest.mark.parametrize("invalid", [None, {}, 0, ["lost blocker"], [None]])
def test_critique_reader_never_discards_a_malformed_issue_set(invalid):
    payload = {
        "report_id": "critique",
        "ir_ref": "ir",
        "problem_frame_ref": "frame",
        "verdict": "APPROVE",
        "issues": invalid,
    }
    with pytest.raises(ValueError):
        critique_from_payload(payload)
