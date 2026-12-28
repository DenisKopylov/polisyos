"""PI candidates retain unknown and novel domain identity without guessing."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from polisyos.scientist.agent.fabric import _with_problem_context
from polisyos.scientist.agent.pi import LLMPIAgent, PIDomainResolutionError
from polisyos.scientist.orchestration.llm.gateway_client import GatewayLLMResponse, GatewayUsage


class _Client:
    def __init__(self, response: str | dict[str, object]) -> None:
        self.response = response if isinstance(response, str) else json.dumps(response)

    async def generate(self, **_kwargs: object) -> GatewayLLMResponse:
        return GatewayLLMResponse(content=self.response, usage=GatewayUsage(), raw={})


@pytest.mark.asyncio
@pytest.mark.parametrize("raw_domain", [None, "", "custom", "unknown", "unspecified"])
async def test_missing_or_unspecified_domain_stays_explicitly_unknown(raw_domain: object) -> None:
    payload = {"problem_frame": {"problem_statement": "Improve access", "domain": raw_domain}}
    frame = await LLMPIAgent(_Client(payload)).create_problem_frame("Improve access")
    resolution = frame.context["domain_resolution"]
    assert frame.domain == "custom"
    assert resolution["status"] == "unknown"
    assert resolution["source"] == "unresolved"
    assert resolution["authoritative_for"] == []
    assert _with_problem_context(frame, extra_input="selected").context["domain_resolution"] == (
        resolution
    )


@pytest.mark.asyncio
async def test_absent_domain_and_invalid_json_do_not_default_to_economic() -> None:
    request = "Cross-border water planning " * 40
    valid_without_domain = {"problem_frame": {"problem_statement": "Water planning"}}
    frame = await LLMPIAgent(_Client(valid_without_domain)).create_problem_frame(request)
    assert frame.domain == "custom"
    assert frame.context["domain_resolution"]["reason_code"] == "llm_domain_not_supplied"
    assert frame.context["original_request"] == request

    fallback = await LLMPIAgent(_Client("not valid JSON")).create_problem_frame(request)
    assert fallback.domain == "custom"
    assert fallback.problem_statement == request
    assert not fallback.goals
    assert fallback.context["frame_status"] == "unparsed"
    assert fallback.context["domain_resolution"]["status"] == "unknown"
    assert fallback.context["domain_resolution"]["reason_code"] == "llm_frame_unparseable"


@pytest.mark.asyncio
async def test_explicit_and_novel_domain_names_are_preserved_as_candidates() -> None:
    hinted = await LLMPIAgent(_Client("not valid JSON")).create_problem_frame(
        "Reduce poverty", domain_hint="economic"
    )
    assert hinted.domain == "economic"
    assert hinted.context["domain_resolution"]["source"] == "user_hint"
    assert hinted.context["domain_resolution"]["status"] == "candidate"

    novel = "regional coastal logistics"
    payload = {"problem_frame": {"problem_statement": "Plan ports", "domain": novel}}
    frame = await LLMPIAgent(_Client(payload)).create_problem_frame("Plan ports")
    assert frame.domain == novel
    assert frame.context["domain_resolution"]["llm_candidate"] == novel
    assert frame.context["domain_resolution"]["source"] == "llm_candidate"
    assert frame.context["domain_resolution"]["status"] == "candidate"

    partial = await LLMPIAgent(_Client({"problem_frame": {"domain": novel}})).create_problem_frame(
        "Plan ports"
    )
    assert partial.domain == novel
    assert partial.context["frame_status"] == "unparsed"
    assert partial.context["domain_resolution"]["llm_candidate"] == novel


@pytest.mark.asyncio
async def test_conflicting_model_domain_cannot_replace_user_hint() -> None:
    payload = {"problem_frame": {"problem_statement": "Improve access", "domain": "education"}}
    frame = await LLMPIAgent(_Client(payload)).create_problem_frame(
        "Improve access", domain_hint="river mobility"
    )
    assert frame.domain == "river mobility"
    assert frame.context["domain_resolution"]["status"] == "contested"
    assert frame.context["domain_resolution"]["reason_code"] == "domain_candidates_disagree"
    assert frame.context["domain_resolution"]["llm_candidate"] == "education"


@pytest.mark.asyncio
async def test_nontext_model_domain_stays_unknown() -> None:
    payload = {"problem_frame": {"problem_statement": "Improve access", "domain": {"id": "x"}}}
    frame = await LLMPIAgent(_Client(payload)).create_problem_frame("Improve access")
    assert frame.domain == "custom"
    assert frame.context["domain_resolution"]["status"] == "unknown"
    assert frame.context["domain_resolution"]["reason_code"] == "llm_domain_invalid"


@pytest.mark.asyncio
async def test_consumer_reconciles_pi_domain_and_refuses_removed_or_forged_status() -> None:
    payload = {"problem_frame": {"problem_statement": "Improve access"}}
    frame = await LLMPIAgent(_Client(payload)).create_problem_frame("Improve access")
    assert LLMPIAgent.read_domain_resolution(frame)["status"] == "unknown"
    missing = replace(
        frame,
        context={key: value for key, value in frame.context.items() if key != "domain_resolution"},
    )
    with pytest.raises(PIDomainResolutionError, match="pi_domain_resolution_missing"):
        LLMPIAgent.read_domain_resolution(missing)
    with pytest.raises(PIDomainResolutionError, match="pi_domain_resolution_mismatch"):
        LLMPIAgent.read_domain_resolution(replace(frame, domain="economic"))
    forged = {**frame.context["domain_resolution"], "status": "candidate"}
    with pytest.raises(PIDomainResolutionError, match="pi_domain_resolution_mismatch"):
        LLMPIAgent.read_domain_resolution(
            replace(frame, context={**frame.context, "domain_resolution": forged})
        )
