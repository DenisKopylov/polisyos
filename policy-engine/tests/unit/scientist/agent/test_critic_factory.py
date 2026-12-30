from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from types import SimpleNamespace

import pytest

import polisyos.scientist.agent.critic as critic_module
import polisyos.scientist.agent.formalizer as formalizer_module
from polisyos.core.llm.settlement import LLMManagedProducerOutcomeError
from polisyos.core.llm.traced_client import has_managed_prepared_producer_request
from polisyos.runtime.quality.design_generation import RecordingLLMClient
from polisyos.scientist.agent.critic import (
    LLMCriticAgent,
    MockCriticAgent,
    create_critic_agent,
    create_mock_problem_frame,
)
from polisyos.scientist.agent.formalizer import (
    FormalizerSchemaValidationError,
    LLMFormalizerAgent,
    MockFormalizerAgent,
    create_mock_draft,
)
from polisyos.scientist.agent.informed_critic import InformedCriticAgent
from polisyos.scientist.agent.protocols import CritiqueSeverity
from polisyos.scientist.orchestration.engine.budget import BudgetLimit, BudgetState
from polisyos.scientist.orchestration.engine.budget_ledger import (
    BudgetLedgerProducerRunBinding,
    FileBudgetLedger,
)
from polisyos.scientist.orchestration.engine.budget_middleware import BudgetMiddleware
from polisyos.scientist.orchestration.llm.factory import (
    GatewayLLMConfig,
    create_traced_gateway_client,
    gateway_cache_reuse_scope,
)
from polisyos.scientist.orchestration.llm.gateway_client import (
    GatewayLLMClient,
    GatewayLLMResponse,
    GatewayUsage,
)


class StubLLM:
    async def generate(self, **kwargs):
        del kwargs
        return type("Resp", (), {"content": "{}"})()


class JSONLLM:
    def __init__(self, payload: dict[str, object] | str) -> None:
        self.payload = payload
        self.calls: list[dict[str, object]] = []

    async def generate(self, **kwargs):
        self.calls.append(dict(kwargs))
        return GatewayLLMResponse(
            content=(self.payload if isinstance(self.payload, str) else json.dumps(self.payload)),
            usage=GatewayUsage(),
            raw={},
        )


class FailingLLM:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    async def generate(self, **kwargs):
        self.calls.append(dict(kwargs))
        raise RuntimeError("provider unavailable")


class BareMarkerJSONLLM(JSONLLM):
    def __init__(
        self,
        payload: dict[str, object] | str,
        *,
        delay_s: float = 0.0,
        error: Exception | None = None,
    ) -> None:
        super().__init__(payload)
        self.delay_s = delay_s
        self.error = error
        self.capability_requests: list[dict[str, object]] = []

    def _has_owned_prepared_transport(self, request_args: dict[str, object]) -> bool:
        self.capability_requests.append(dict(request_args))
        return True

    async def generate(self, **kwargs):
        self.calls.append(dict(kwargs))
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        if self.error is not None:
            raise self.error
        return GatewayLLMResponse(
            content=(self.payload if isinstance(self.payload, str) else json.dumps(self.payload)),
            usage=GatewayUsage(),
            raw={},
        )


def _forbid_outer_wait_for(awaitable: object, *, timeout: float) -> object:
    del timeout
    close = getattr(awaitable, "close", None)
    if callable(close):
        close()
    raise AssertionError("managed critic request used an outer wait_for")


def test_create_critic_agent_returns_base_llm_critic_when_flag_off(monkeypatch) -> None:
    monkeypatch.setenv("POLISYOS_INFORMED_CRITIC_ENABLED", "false")

    critic = create_critic_agent(StubLLM())

    assert isinstance(critic, LLMCriticAgent)


def test_create_critic_agent_wraps_informed_critic_when_flag_on(monkeypatch) -> None:
    monkeypatch.setenv("POLISYOS_INFORMED_CRITIC_ENABLED", "true")

    critic = create_critic_agent(StubLLM())

    assert isinstance(critic, InformedCriticAgent)


def test_create_critic_agent_honors_mock_mode(monkeypatch) -> None:
    monkeypatch.setenv("POLISYOS_INFORMED_CRITIC_ENABLED", "false")
    monkeypatch.setenv("POLISYOS_CRITIC_MODE", "mock")

    critic = create_critic_agent(StubLLM())

    assert isinstance(critic, MockCriticAgent)


async def _bundle_with_declared_goal():
    """Supply a concrete objective for tests of an otherwise valid review."""
    from polisyos.ir.governance.problem_frame import ObjectiveSpec

    bundle = await MockFormalizerAgent().formalize(create_mock_draft())
    frame = bundle.problem_frame.model_copy(
        update={
            "objectives": [
                ObjectiveSpec(objective_id="income", metric_id="avg_income", direction="maximize")
            ]
        }
    )
    return bundle.model_copy(update={"problem_frame": frame})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "expected"),
    [
        ({"verdict": "NEEDS_REVISION"}, "NEEDS_REVISION"),
        ({"verdict": "REJECT"}, "REJECT"),
        ({"verdict": "unexpected"}, "NEEDS_REVISION"),
        ({"report_id": None}, "NEEDS_REVISION"),
        ({"report_id": " "}, "NEEDS_REVISION"),
        ({"alignment_score": "NaN"}, "NEEDS_REVISION"),
        ({"alignment_score": True}, "NEEDS_REVISION"),
        ({"overall_quality": 1.001}, "NEEDS_REVISION"),
        ({"issues": {}}, "NEEDS_REVISION"),
        ({"issues": [None]}, "NEEDS_REVISION"),
        ({"ir_ref": "sha256:" + "a" * 64}, "NEEDS_REVISION"),
        ({"problem_frame_ref": "foreign"}, "NEEDS_REVISION"),
        ({"ir_ref": None}, "NEEDS_REVISION"),
    ],
)
async def test_critic_cannot_upgrade_or_misbind_a_model_review(response, expected):
    from polisyos.core.canon import content_hash

    bundle = await _bundle_with_declared_goal()
    frame = create_mock_problem_frame()
    client = JSONLLM(
        {
            "verdict": "APPROVE",
            "issues": [],
            "alignment_score": 0.97,
            "ir_ref": content_hash(bundle.model_dump_json(indent=2)),
            "problem_frame_ref": frame.frame_id,
            **response,
        }
    )
    report = await LLMCriticAgent(client).critique(bundle, frame)
    assert report.verdict == expected
    assert report.report_id.strip()
    if "report_id" in response:
        assert report.metadata["degraded_reason"] == "llm_parse_failed"
    assert report.problem_frame_ref == frame.frame_id
    assert report.ir_ref == content_hash(bundle.model_dump_json(indent=2))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("include_ir_ref", "include_problem_frame_ref", "expected_path"),
    [
        (True, True, "model_generated"),
        (True, False, "degraded_mock_fallback"),
        (False, True, "degraded_mock_fallback"),
        (False, False, "degraded_mock_fallback"),
    ],
)
async def test_critic_requires_both_explicit_subject_bindings(
    include_ir_ref: bool,
    include_problem_frame_ref: bool,
    expected_path: str,
) -> None:
    from polisyos.core.canon import content_hash
    from polisyos.scientist.agent.workers import (
        _critique_to_payload,
        critique_from_payload,
    )

    bundle = await _bundle_with_declared_goal()
    frame = create_mock_problem_frame()
    expected_ir_ref = content_hash(bundle.model_dump_json(indent=2))
    payload: dict[str, object] = {
        "verdict": "APPROVE",
        "issues": [],
        "alignment_score": 0.97,
    }
    if include_ir_ref:
        payload["ir_ref"] = expected_ir_ref
    if include_problem_frame_ref:
        payload["problem_frame_ref"] = frame.frame_id

    report = await LLMCriticAgent(JSONLLM(payload)).critique(bundle, frame)

    assert report.metadata["generator_path"] == expected_path
    assert report.ir_ref == expected_ir_ref
    assert report.problem_frame_ref == frame.frame_id
    if expected_path == "model_generated":
        assert report.verdict == "APPROVE"
        restored = critique_from_payload(_critique_to_payload(report))
        assert restored.verdict == report.verdict
        assert restored.ir_ref == expected_ir_ref
        assert restored.problem_frame_ref == frame.frame_id
    else:
        assert report.verdict == "NEEDS_REVISION"
        assert report.metadata["error"] == "critique_subject_mismatch"


@pytest.mark.asyncio
async def test_simulated_critic_binds_the_exact_review_subject() -> None:
    from polisyos.core.canon import content_hash
    from polisyos.scientist.orchestration.llm.simulated_gateway import (
        SimulatedGatewayLLMClient,
        _payload_for_prompt,
    )

    bundle = await _bundle_with_declared_goal()
    frame = create_mock_problem_frame(frame_id="pf_simulated_exact_subject")
    client = SimulatedGatewayLLMClient(
        model="simulated-qwen", supported_model_ids=["simulated-qwen"]
    )
    report = await LLMCriticAgent(client, model_name="simulated-qwen").critique(bundle, frame)

    assert client.calls[-1]["response_kind"] == "critic"
    assert report.metadata["generator_path"] == "model_generated"
    assert report.verdict == "APPROVE"
    assert report.ir_ref == content_hash(bundle.model_dump_json(indent=2))
    assert report.problem_frame_ref == frame.frame_id

    unbound = _payload_for_prompt(
        "TRINITY BUNDLE TO REVIEW (copy ir_ref exactly: sha256:"
        + "a" * 64
        + "):\n{}\n\nREVIEW DEPTH: standard"
    )
    assert unbound["ir_ref"] == "sha256:" + "a" * 64
    assert "problem_frame_ref" not in unbound


@pytest.mark.asyncio
async def test_critic_cannot_approve_an_unbound_goal_after_worker_replay():
    from polisyos.scientist.agent.workers import _critique_to_payload, critique_from_payload

    bundle = await MockFormalizerAgent().formalize(create_mock_draft())
    assert not bundle.problem_frame.objectives
    client = JSONLLM({"verdict": "APPROVE", "issues": [], "alignment_score": 1.0})
    report = await LLMCriticAgent(client).critique(bundle, create_mock_problem_frame())
    restored = critique_from_payload(_critique_to_payload(report))
    assert restored.verdict == "NEEDS_REVISION"
    assert restored.metadata["raw_verdict"] == "APPROVE"
    assert [issue.issue_id for issue in restored.issues] == ["struct_objectives"]
    assert restored.issues[0].location == "problem_frame.objectives"
    from polisyos.scientist.orchestration.llm.cycle import evaluate_iteration

    decision = evaluate_iteration(issue_count=len(restored.issues), verdict=restored.verdict)
    assert decision.verdict == "REPLAN_METHOD"


@pytest.mark.asyncio
async def test_critic_keeps_unverified_contract_findings_for_review() -> None:
    draft = create_mock_draft(
        interventions=[
            {
                "intervention_id": "adaptive_support",
                "kind": "adaptive_agent",
                "params": {
                    "observation_space": ["agents.income", "agents.skill_level"],
                    "action_space": {
                        "type": "continuous",
                        "dim": 1,
                        "affects": ["agents.income"],
                    },
                    "utility": "crra",
                    "learning_rate": "0.05",
                    "stochastic": True,
                },
            }
        ]
    )
    bundle = await MockFormalizerAgent().formalize(draft)
    llm = JSONLLM(
        {
            "verdict": "REJECT",
            "issues": [
                {
                    "issue_id": "stale_problem_frame_ref",
                    "category": "SCHEMA",
                    "severity": "BLOCKER",
                    "message": "Missing required policy_spec.problem_frame_ref",
                    "location": "policy_spec.problem_frame_ref",
                },
                {
                    "issue_id": "stale_adaptive_agent",
                    "category": "COMPLIANCE",
                    "severity": "BLOCKER",
                    "message": "adaptive_agent is unsupported by the runtime",
                    "location": "policy_spec.interventions[0].kind",
                },
                {
                    "issue_id": "stale_weight",
                    "category": "SCHEMA",
                    "severity": "BLOCKER",
                    "message": "Objective weight must be numeric, not a string",
                    "location": "problem_frame.objectives[0].weight",
                },
                {
                    "issue_id": "stale_target",
                    "category": "SCHEMA",
                    "severity": "BLOCKER",
                    "message": "Objective target cannot be null",
                    "location": "problem_frame.objectives[0].target",
                },
                {
                    "issue_id": "stale_success_criteria",
                    "category": "SCHEMA",
                    "severity": "BLOCKER",
                    "message": "success_criteria is an empty array and must be omitted",
                    "location": "problem_frame.success_criteria",
                },
                {
                    "issue_id": "stale_boundary_assumption",
                    "category": "SCHEMA",
                    "severity": "BLOCKER",
                    "message": "assumption_type boundary is invalid; allowed values are structural",
                    "location": "model_spec.assumptions[2].assumption_type",
                },
                {
                    "issue_id": "stale_tax_subsidy_semantics",
                    "category": "COMPLIANCE",
                    "severity": "BLOCKER",
                    "message": (
                        "Multiple interventions use tax_subsidy for non-tax "
                        "instruments; use direct_transfer."
                    ),
                    "location": "policy_spec.interventions[1].kind",
                },
                {
                    "issue_id": "high_rate",
                    "category": "FEASIBILITY",
                    "severity": "WARNING",
                    "message": "Subsidy rate may be fiscally aggressive",
                    "location": "policy_spec.interventions[0].params.rate",
                },
            ],
            "alignment_score": 0.82,
            "completeness_score": 0.85,
            "overall_quality": 0.8,
            "reflexion_hint": "Fix schema blockers first.",
        }
    )

    report = await LLMCriticAgent(llm).critique(bundle, create_mock_problem_frame())

    assert report.verdict == "REJECT"
    assert report.metadata["suppressed_stale_contract_issue_count"] == 0
    assert [issue.issue_id for issue in report.issues[:8]] == [
        item["issue_id"] for item in llm.payload["issues"]
    ]
    assert sum(issue.severity == CritiqueSeverity.BLOCKER for issue in report.issues) == 7


@pytest.mark.asyncio
async def test_llm_critic_falls_back_when_gateway_fails(monkeypatch) -> None:
    monkeypatch.setenv("POLISYOS_CRITIC_LLM_TIMEOUT_S", "1")
    draft = create_mock_draft()
    bundle = await MockFormalizerAgent().formalize(draft)
    llm = FailingLLM()

    report = await LLMCriticAgent(llm).critique(bundle, create_mock_problem_frame())

    assert llm.calls
    assert llm.calls[0]["timeout"] == 1.0
    assert report.report_id.startswith("critique_")
    assert report.problem_frame_ref
    assert report.metadata["generator_path"] == "degraded_mock_fallback"
    assert report.metadata["degraded_reason"] == "llm_call_failed"


@pytest.mark.asyncio
async def test_critic_ignores_untrusted_client_managed_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle = await _bundle_with_declared_goal()
    client = BareMarkerJSONLLM(
        {
            "report_id": "critique_managed_slow_admission",
            "verdict": "APPROVE",
            "issues": [],
            "alignment_score": 0.9,
            "completeness_score": 0.8,
            "overall_quality": 0.85,
        },
        delay_s=0.02,
    )
    agent = LLMCriticAgent(client)
    agent._timeout_s = 0.001
    observed_outer_timeouts: list[float] = []

    async def _record_outer_wait(awaitable: object, *, timeout: float) -> object:
        observed_outer_timeouts.append(timeout)
        return await awaitable  # type: ignore[misc]

    monkeypatch.setattr(
        critic_module,
        "asyncio",
        SimpleNamespace(wait_for=_record_outer_wait),
    )

    report = await agent.critique(bundle, create_mock_problem_frame())

    assert report.report_id == "critique_managed_slow_admission"
    assert report.verdict == "APPROVE"
    assert len(client.calls) == 1
    assert client.capability_requests == []
    assert client.calls[0]["timeout"] == 0.001
    assert observed_outer_timeouts == [5.001]


@pytest.mark.asyncio
async def test_critic_propagates_managed_settlement_failure_without_fallback() -> None:
    bundle = await MockFormalizerAgent().formalize(create_mock_draft())
    expected_error = LLMManagedProducerOutcomeError("managed_settlement_not_committed")
    client = BareMarkerJSONLLM("{}", error=expected_error)

    with pytest.raises(LLMManagedProducerOutcomeError) as exc_info:
        await LLMCriticAgent(client).critique(bundle, create_mock_problem_frame())

    assert exc_info.value is expected_error
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_formalizer_and_critic_use_exact_managed_owner_and_ledger_ack(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "0")
    draft = create_mock_draft(draft_id="draft_exact_managed_owner")
    expected_bundle = await MockFormalizerAgent().formalize(draft)
    response_texts = [
        expected_bundle.model_dump_json(),
        json.dumps(
            {
                "report_id": "critique_exact_managed_owner",
                "verdict": "APPROVE",
                "issues": [],
                "alignment_score": 0.9,
                "completeness_score": 0.8,
                "overall_quality": 0.85,
            }
        ),
        "not a JSON object",
        "not a JSON object",
    ]
    raw_calls: list[dict[str, object]] = []

    async def _single_managed_dispatch(self, request_args, *, before_dispatch):
        del self
        await asyncio.sleep(0.02)
        before_dispatch()
        raw_calls.append(dict(request_args))
        response_index = len(raw_calls) - 1
        return GatewayLLMResponse(
            content=response_texts[response_index],
            usage=GatewayUsage(
                prompt_tokens=5,
                completion_tokens=7,
                cost_usd=0.001,
                cost_status="known",
                usage_status="known",
            ),
            model="managed-fixture-model",
            provider="declared-fixture",
            raw={},
        )

    monkeypatch.setattr(GatewayLLMClient, "_generate_single_dispatch", _single_managed_dispatch)
    run_id = "n4-managed-owner-test"
    budget_key = f"nl-run:{run_id}"
    ledger = FileBudgetLedger(tmp_path / "managed-owner-ledger.json")
    settlement_store = BudgetMiddleware(
        BudgetState(limits={budget_key: BudgetLimit(key=budget_key, max_usd=Decimal("10"))}),
        ledger=ledger,
    )
    run_binding = BudgetLedgerProducerRunBinding(
        run_id=run_id,
        tenant_id="tenant-managed-test",
        cell_id="cell-managed-test",
        profile_id="profile-managed-test",
        control_job_id="job-managed-test",
    )
    observed_events: list[dict[str, object]] = []
    verifier_results: list[bool] = []

    def _observe_exact_verifier(client: object, request: object) -> bool:
        result = has_managed_prepared_producer_request(client, request)
        verifier_results.append(result)
        return result

    monkeypatch.setattr(
        formalizer_module,
        "has_managed_prepared_producer_request",
        _observe_exact_verifier,
    )
    monkeypatch.setattr(
        critic_module,
        "has_managed_prepared_producer_request",
        _observe_exact_verifier,
    )
    monkeypatch.setattr(
        formalizer_module,
        "asyncio",
        SimpleNamespace(wait_for=_forbid_outer_wait_for),
    )
    monkeypatch.setattr(
        critic_module,
        "asyncio",
        SimpleNamespace(wait_for=_forbid_outer_wait_for),
    )

    inner = None
    with settlement_store.producer_run_binding_scope(run_binding, control_job_attempt=1):
        with gateway_cache_reuse_scope(
            authorizer=None,
            principal=None,
            context=None,
            cache=None,
            run_id=run_id,
            settlement_store=settlement_store,
            reuse_guard=lambda operation: operation(),
            validate_admission=lambda: None,
            intent_observer=lambda *_: None,
            validate_direct_dispatch=lambda _: None,
        ):
            inner = create_traced_gateway_client(
                model_name="managed-fixture-model",
                call_observer=observed_events.append,
                config=GatewayLLMConfig(
                    base_url="http://fixture.invalid/v1",
                    api_key="fixture-key",
                    timeout_s=30.0,
                    max_retries=0,
                    cache_maxsize=0,
                    enable_prompt_sanitizer=False,
                ),
            )
            assert inner is not None
            recorder = RecordingLLMClient(
                inner,
                model_id="managed-fixture-model",
                producer_problem_ref="sha256:" + "a" * 64,
            )
            formalizer = LLMFormalizerAgent(recorder, model_name="managed-fixture-model")
            formalizer._timeout_s = 0.001
            formalized = await formalizer.formalize(draft)
            assert formalized == expected_bundle

            critic = LLMCriticAgent(recorder, model_name="managed-fixture-model")
            critic._timeout_s = 0.001
            report = await critic.critique(formalized, create_mock_problem_frame())
            assert report.report_id == "critique_exact_managed_owner"
            assert report.metadata["generator_path"] == "model_generated"

            conservative_report = await critic.critique(formalized, create_mock_problem_frame())
            assert conservative_report.verdict == "NEEDS_REVISION"
            assert [issue.issue_id for issue in conservative_report.issues] == ["parse_error"]
            assert conservative_report.metadata["degraded_reason"] == "llm_parse_failed"

            with pytest.raises(FormalizerSchemaValidationError) as exc_info:
                await formalizer.formalize(draft)
            assert exc_info.value.failure["retryable"] is False
            assert len(recorder.calls) == 4
            await inner.aclose()

    assert verifier_results == [True, True, True, True]
    assert len(raw_calls) == 4
    assert all(call["timeout"] == 0.001 for call in raw_calls)
    assert len(observed_events) == 4
    for event in observed_events:
        event_id = str(event["event_id"])
        assert event["settlement_status"] == "committed"
        assert event["durability"] == "ledger"
        assert event["receipts"] == [event_id]
        durable = settlement_store.resolve_producer_event_safe(event_id)
        assert durable is not None
        assert durable.status == "committed"
    durable_events = settlement_store.list_producer_events_for_run_safe(run_binding)
    assert len(durable_events) == 4
    assert all(event.status == "committed" for event in durable_events)


@pytest.mark.asyncio
async def test_llm_critic_parses_think_prefixed_json() -> None:
    bundle = await _bundle_with_declared_goal()
    raw = "<think>critic reasoning</think>" + json.dumps(
        {
            "report_id": "critique_think_prefixed",
            "verdict": "APPROVE",
            "issues": [],
            "alignment_score": 0.9,
            "completeness_score": 0.8,
            "overall_quality": 0.85,
        }
    )

    report = await LLMCriticAgent(JSONLLM(raw)).critique(
        bundle,
        create_mock_problem_frame(),
    )

    assert report.report_id == "critique_think_prefixed"
    assert report.verdict == "APPROVE"
    assert report.metadata["generator_path"] == "model_generated"
    assert report.metadata["raw_llm_response"] == raw


@pytest.mark.asyncio
async def test_llm_critic_invalid_json_returns_conservative_parse_error() -> None:
    bundle = await MockFormalizerAgent().formalize(create_mock_draft())

    report = await LLMCriticAgent(JSONLLM("no object exists")).critique(
        bundle,
        create_mock_problem_frame(),
    )

    assert report.verdict == "NEEDS_REVISION"
    assert [issue.issue_id for issue in report.issues] == ["parse_error"]
    assert report.metadata["generator_path"] == "degraded_mock_fallback"
    assert report.metadata["degraded_reason"] == "llm_parse_failed"
    assert report.metadata["raw_llm_response"] == "no object exists"


@pytest.mark.asyncio
async def test_explicit_mock_critic_is_stamped_non_promotable() -> None:
    bundle = await MockFormalizerAgent().formalize(create_mock_draft())

    report = await MockCriticAgent().critique(bundle, create_mock_problem_frame())

    assert report.metadata["generator_path"] == "degraded_mock_fallback"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("issue", "raw_verdict", "expected_verdict"),
    [
        (None, "APPROVE", "APPROVE"),
        (
            {
                "issue_id": "objective_alignment_open",
                "severity": "warning",
                "category": "alignment",
                "message": "The objective comparison is not established",
                "location": "problem_frame.objectives[0].metric_id",
            },
            "APPROVE",
            "NEEDS_REVISION",
        ),
        (
            {
                "issue_id": "prohibition_open",
                "severity": "warning",
                "category": "compliance",
                "message": "The claimed prohibition has no verified rule basis",
                "location": "policy_spec.interventions[0].kind",
            },
            "APPROVE",
            "NEEDS_REVISION",
        ),
        (
            {
                "issue_id": "unsupported_blocker",
                "severity": "blocker",
                "category": "compliance",
                "message": "The claimed prohibition has no verified rule basis",
                "location": "policy_spec.interventions[0].kind",
            },
            "REJECT",
            "NEEDS_REVISION",
        ),
        (
            {
                "issue_id": "unsupported_rejection",
                "severity": "warning",
                "category": "compliance",
                "message": "The claimed prohibition has no verified rule basis",
                "location": "policy_spec.interventions[0].kind",
            },
            "REJECT",
            "NEEDS_REVISION",
        ),
        (
            {
                "issue_id": "objective_scope_missing",
                "severity": "warning",
                "category": "alignment",
                "message": "The objective comparison could not be bound to a field",
                "location": "unrelated free text",
            },
            "APPROVE",
            "NEEDS_REVISION",
        ),
        (
            {
                "issue_id": "objective_note",
                "severity": "info",
                "category": "alignment",
                "message": "Objective wording note",
                "location": "problem_frame.objectives[0].metric_id",
            },
            "APPROVE",
            "APPROVE",
        ),
        (
            {
                "issue_id": "non_decision_note",
                "severity": "warning",
                "category": "completeness",
                "message": "A non-decision-bearing note",
                "location": "review.notes",
            },
            "APPROVE",
            "APPROVE",
        ),
    ],
)
async def test_selected_review_preserves_both_approval_and_contradictory_objection(
    issue,
    raw_verdict,
    expected_verdict,
):
    from polisyos.scientist.agent.fabric import ScientistAgentFabric, ScientistAgentFabricConfig
    from polisyos.scientist.orchestration.llm.cycle import evaluate_iteration

    bundle = await _bundle_with_declared_goal()
    frame = create_mock_problem_frame()
    issues = [] if issue is None else [issue]
    client = JSONLLM({"verdict": raw_verdict, "issues": issues, "alignment_score": 0.92})
    fabric = ScientistAgentFabric(config=ScientistAgentFabricConfig(critic_vote_workers=2))
    traces = {}
    report = await fabric._critique_policy(
        request=SimpleNamespace(
            run_id="run",
            variant_id="variant",
            model_name="local",
            critic=LLMCriticAgent(client),
        ),
        supervisor=fabric._make_supervisor({}),
        problem_frame=frame,
        trinity_bundle=bundle,
        traces=traces,
        iteration=0,
    )
    vote = traces["supervisor"]["critique"]
    assert vote["winner_task_ids"]
    assert len(client.calls) == len(vote["worker_results"]) == 2
    assert report.metadata["raw_verdict"] == raw_verdict
    assert report.verdict == expected_verdict
    assert [item.issue_id for item in report.issues] == (
        [] if issue is None else [issue["issue_id"]]
    )

    from polisyos.scientist.agent.workers import _critique_to_payload, critique_from_payload

    payload = _critique_to_payload(report)
    restored = critique_from_payload(payload)
    assert restored.verdict == expected_verdict
    assert [item.issue_id for item in restored.issues] == (
        [] if issue is None else [issue["issue_id"]]
    )
    if issue is not None:
        assert restored.issues[0].requires_review == (expected_verdict == "NEEDS_REVISION")
    if expected_verdict == "NEEDS_REVISION":
        with pytest.raises(ValueError, match="inconsistent_critique_approval"):
            critique_from_payload({**payload, "verdict": "APPROVE"})
        if issue is not None:
            changed_location = {
                **payload,
                "verdict": "APPROVE",
                "issues": [{**payload["issues"][0], "location": "arbitrary"}],
            }
            with pytest.raises(ValueError, match="inconsistent_critique_approval"):
                critique_from_payload(changed_location)

    decision = evaluate_iteration(issue_count=len(restored.issues), verdict=restored.verdict)
    assert decision.verdict == (
        "REPLAN_METHOD" if expected_verdict == "NEEDS_REVISION" else "APPROVE"
    )


@pytest.mark.asyncio
async def test_unavailable_critic_cannot_approve_by_matching_the_metric_name():
    from polisyos.scientist.agent.workers import _critique_to_payload, critique_from_payload

    bundle = await _bundle_with_declared_goal()
    frame = create_mock_problem_frame(problem_statement="avg_income")
    assert (await MockCriticAgent().critique(bundle, frame)).verdict == "APPROVE"
    failed = await LLMCriticAgent(FailingLLM()).critique(bundle, frame)
    restored = critique_from_payload(_critique_to_payload(failed))
    assert restored.verdict == "NEEDS_REVISION"
    assert restored.metadata["degraded_reason"] == "llm_call_failed"
    assert any(issue.issue_id == "critic_unavailable" for issue in restored.issues)
    with pytest.raises(ValueError):
        critique_from_payload({**_critique_to_payload(failed), "verdict": "APPROVE"})


@pytest.mark.asyncio
async def test_critic_disagreement_consumes_exact_report_selected_by_supervisor():
    from polisyos.scientist.agent.fabric import ScientistAgentFabric, ScientistAgentFabricConfig

    class Reviews(JSONLLM):
        async def generate(self, **kwargs):
            index = len(self.calls)
            self.payload = {
                "report_id": f"review-{index}",
                "verdict": ("APPROVE", "NEEDS_REVISION", "NEEDS_REVISION")[index],
                "issues": [],
                "alignment_score": 0.95,
                "overall_quality": (0.99, 0.65, 0.85)[index],
            }
            return await super().generate(**kwargs)

    client = Reviews({})
    frame = create_mock_problem_frame()
    fabric = ScientistAgentFabric(
        config=ScientistAgentFabricConfig(critic_vote_workers=3, max_parallel_workers=1)
    )
    traces = {}
    report = await fabric._critique_policy(
        request=SimpleNamespace(
            run_id="run", variant_id="variant", model_name="local", critic=LLMCriticAgent(client)
        ),
        supervisor=fabric._make_supervisor({}),
        problem_frame=frame,
        trinity_bundle=await _bundle_with_declared_goal(),
        traces=traces,
        iteration=0,
    )
    trace = traces["supervisor"]["critique"]
    assert len(client.calls) == 3
    assert len(trace["winner_task_ids"]) == 2
    assert trace["worker_results"][0]["output_data"]["verdict"] == "APPROVE"
    elected = trace["synthesized_data"]["votes"][0]["output_data"]["critique"]
    assert report.report_id == elected["report_id"] == "review-2"
    assert report.verdict == elected["verdict"] == "NEEDS_REVISION"
