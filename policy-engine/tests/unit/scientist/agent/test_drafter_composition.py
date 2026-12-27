"""Keep LLM composition claims typed and candidate-only at the drafter boundary."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import TypeAdapter

from polisyos.scientist.agent.drafter_clients import LLMDrafterAgent, MockDrafterAgent
from polisyos.scientist.agent.drafter_factory import create_drafter_agent
from polisyos.scientist.agent.drafter_models import MultiPassConfig
from polisyos.scientist.agent.protocols import (
    CritiqueReport,
    DraftCompositionProposal,
    DraftResult,
    ProblemFrame,
)
from polisyos.scientist.agent.workers import draft_from_payload


class _WireProvider:
    """Capture one local structured drafter response."""

    model_name = "composition-fixture"

    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload
        self.calls: list[dict[str, Any]] = []

    async def generate(self, **kwargs: Any) -> SimpleNamespace:
        self.calls.append(kwargs)
        return SimpleNamespace(
            content=json.dumps(self.payload),
            model_version="composition-fixture-v1",
            cost_usd=0.0,
            usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1),
        )


def _problem(
    statement: str = "Apply intake and support after it.",
) -> ProblemFrame:
    return ProblemFrame(
        frame_id="composition-frame",
        domain="fixture",
        problem_statement=statement,
        actors=("residents",),
        goals=("improve access",),
        constraints=(),
        success_criteria={},
        assumptions=(),
        created_at=datetime(2026, 12, 27, tzinfo=UTC),
    )


def _action(intervention_id: str, **extra: Any) -> dict[str, Any]:
    return {
        "intervention_id": intervention_id,
        "mechanism_type": "tax_subsidy",
        "target_population": "eligible applicants",
        "parameters": {"rate": "0.1"},
        **extra,
    }


def _draft_payload(composition_proposal: object = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "draft_id": "composition-candidate",
        "problem_frame_ref": "composition-frame",
        "narrative": "Apply intake before support.",
        "interventions": [
            _action("intake_step"),
            _action("support_step"),
        ],
        "rationale": "The relation remains a candidate.",
    }
    if composition_proposal is not None:
        payload["composition_proposal"] = composition_proposal
    return payload


def _composition_input(provider: _WireProvider) -> dict[str, str]:
    user_message = provider.calls[0]["user"]
    marker = "COMPOSITION SOURCE:\n"
    start = user_message.index(marker) + len(marker)
    end = user_message.index("\n\nPRIOR DRAFTS:", start)
    return json.loads(user_message[start:end])


@pytest.mark.parametrize("relation", ["one_of", "all_of"])
def test_real_drafter_parses_typed_candidate_relation_without_changing_actions(
    relation: str,
) -> None:
    source_quote = {
        "one_of": "Choose intake or support.",
        "all_of": "Apply intake and support together.",
    }[relation]
    proposal = {
        "status": "candidate_relation",
        "relation": relation,
        "source_quote": source_quote,
        "member_ids": ["intake_step", "support_step"],
        "limitation": None,
    }
    actions = [_action("intake_step"), _action("support_step")]
    provider = _WireProvider(
        {
            **_draft_payload(proposal),
            "interventions": actions,
        }
    )

    problem = _problem(source_quote)
    result = asyncio.run(LLMDrafterAgent(provider).draft_policy(problem))

    assert result.composition_proposal == DraftCompositionProposal(
        status="candidate_relation",
        relation=relation,
        source_quote=source_quote,
        member_ids=("intake_step", "support_step"),
    )
    assert result.interventions == actions
    assert "composition_proposal" in provider.calls[0]["system"]
    assert "exact substring from COMPOSITION SOURCE.text" in provider.calls[0]["system"]
    assert problem.problem_statement in provider.calls[0]["user"]
    assert _composition_input(provider) == {
        "source_kind": "problem_frame_statement_fallback",
        "text": problem.problem_statement,
    }


@pytest.mark.parametrize("mode", ["direct", "off", "active"])
def test_real_drafter_quotes_from_separate_untrusted_request_when_frame_is_paraphrased(
    mode: str,
) -> None:
    problem = _problem("Assess labor policy options for job stability.")
    request = (
        "For this pilot, choose either a wage supplement or a hiring credit, never both.\n"
        "Leave thresholds open for later review."
    )
    quote = "choose either a wage supplement or a hiring credit, never both"
    provider = _WireProvider(
        {
            **_draft_payload(
                {
                    "status": "candidate_relation",
                    "relation": "one_of",
                    "source_quote": quote,
                    "member_ids": ["wage_support", "hiring_credit"],
                    "limitation": None,
                }
            ),
            "interventions": [
                _action("wage_support"),
                _action("hiring_credit"),
            ],
        }
    )

    if mode == "direct":
        drafter = LLMDrafterAgent(provider, composition_source=request)
    else:
        drafter = create_drafter_agent(
            provider,
            composition_source=request,
            multipass_mode="active" if mode == "active" else "off",
            config=MultiPassConfig(
                max_passes=1,
                rag_enabled=False,
                code_verification_enabled=False,
                constitution_enabled=False,
            ),
        )
    result = asyncio.run(drafter.draft_policy(problem))

    assert result.composition_proposal is not None
    assert result.composition_proposal.source_quote == quote
    assert problem.problem_statement != request
    assert _composition_input(provider) == {
        "source_kind": "caller_supplied_untrusted_request",
        "text": request,
    }
    assert problem.problem_statement in provider.calls[0]["user"]
    assert json.dumps(request, ensure_ascii=False) in provider.calls[0]["user"]


@pytest.mark.parametrize(
    ("status", "limitation"),
    [
        ("conditional", "conditional execution is not represented"),
        ("ambiguous", "the source does not establish the grouping"),
    ],
)
def test_real_drafter_preserves_explicit_limited_composition_status(
    status: str,
    limitation: str,
) -> None:
    source_quote = (
        "Apply support if the queue exceeds ten."
        if status == "conditional"
        else "Apply intake and support."
    )
    marker = source_quote
    existing_marker = "a separate unsupported relation"
    actions = [
        _action(
            "support_step",
            unsupported_composition=[existing_marker, marker],
        )
    ]
    provider = _WireProvider(
        {
            **_draft_payload(
                {
                    "status": status,
                    "relation": None,
                    "source_quote": source_quote,
                    "member_ids": ["support_step"],
                    "limitation": limitation,
                }
            ),
            "interventions": actions,
        }
    )

    result = asyncio.run(LLMDrafterAgent(provider).draft_policy(_problem(source_quote)))

    assert result.composition_proposal is not None
    assert result.composition_proposal.status == status
    assert result.composition_proposal.relation is None
    assert result.composition_proposal.limitation == limitation
    assert result.composition_proposal.member_ids == ("support_step",)
    assert result.interventions == actions
    assert result.interventions[0]["unsupported_composition"] == [existing_marker, marker]


def test_absent_relation_preserves_legacy_draft_wire_and_reopens() -> None:
    provider = _WireProvider(_draft_payload())
    result = asyncio.run(LLMDrafterAgent(provider).draft_policy(_problem()))

    assert result.composition_proposal is None
    wire = TypeAdapter(DraftResult).dump_python(result, mode="json")
    assert "composition_proposal" not in wire
    assert draft_from_payload(wire).composition_proposal is None


def test_candidate_relation_survives_json_and_worker_round_trip() -> None:
    proposal = DraftCompositionProposal.model_validate(
        {
            "status": "candidate_relation",
            "relation": "all_of",
            "source_quote": "Apply intake and support together.",
            "member_ids": ["intake_step", "support_step"],
            "limitation": None,
        }
    )
    draft = DraftResult(
        draft_id="wire-candidate",
        problem_frame_ref="composition-frame",
        narrative="Candidate only.",
        interventions=[_action("intake_step"), _action("support_step")],
        composition_proposal=proposal,
    )

    serialized = TypeAdapter(DraftResult).dump_json(draft)
    reopened = draft_from_payload(json.loads(serialized))

    assert type(reopened.composition_proposal) is DraftCompositionProposal
    assert reopened.composition_proposal == proposal
    assert reopened.interventions == draft.interventions


def test_refinement_preserves_candidate_relation_and_source_binding() -> None:
    proposal = DraftCompositionProposal(
        status="candidate_relation",
        relation="one_of",
        source_quote="Choose intake or support.",
        member_ids=("intake_step", "support_step"),
    )
    draft = DraftResult(
        draft_id="refine-candidate",
        problem_frame_ref="composition-frame",
        narrative="Consider either action.",
        interventions=[_action("intake_step"), _action("support_step")],
        composition_proposal=proposal,
    )
    critique = CritiqueReport(
        report_id="refine-review",
        ir_ref="sha256:" + "a" * 64,
        problem_frame_ref="composition-frame",
        verdict="NEEDS_REVISION",
        reflexion_hint="Clarify the narrative.",
    )

    refined = asyncio.run(MockDrafterAgent().refine_draft(draft, critique))

    assert refined.composition_proposal is proposal


@pytest.mark.parametrize(
    "proposal",
    [
        {
            "status": "candidate_relation",
            "relation": None,
            "source_quote": "A or B",
            "member_ids": ["a", "b"],
            "limitation": None,
        },
        {
            "status": "candidate_relation",
            "relation": "one_of",
            "source_quote": "A or B",
            "member_ids": ["a", "a"],
            "limitation": None,
        },
        {
            "status": "conditional",
            "relation": "all_of",
            "source_quote": "A if condition",
            "member_ids": ["a"],
            "limitation": "branch is unsupported",
        },
        {
            "status": "ambiguous",
            "relation": None,
            "source_quote": "A and B",
            "member_ids": [],
            "limitation": "",
        },
        {
            "status": "candidate_relation",
            "relation": "one_of",
            "source_quote": "A or B",
            "member_ids": ["a", "b"],
            "limitation": None,
            "authority": "publishable",
        },
    ],
)
def test_real_drafter_refuses_malformed_composition_claim(proposal: dict[str, Any]) -> None:
    provider = _WireProvider(_draft_payload(proposal))

    with pytest.raises(ValueError, match="drafter_response_composition_proposal_invalid"):
        asyncio.run(LLMDrafterAgent(provider).draft_policy(_problem()))

    assert len(provider.calls) == 1


def test_real_drafter_refuses_non_object_composition_claim() -> None:
    provider = _WireProvider(_draft_payload(["candidate_relation", "one_of"]))

    with pytest.raises(ValueError, match="drafter_response_composition_proposal_invalid"):
        asyncio.run(LLMDrafterAgent(provider).draft_policy(_problem()))
