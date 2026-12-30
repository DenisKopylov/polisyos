"""Tests for gateway client factory wiring."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256

import pytest

import polisyos.core.llm.traced_client as traced_client_module
from polisyos.core.artifacts import ArtifactID
from polisyos.core.contracts import SelectedArtifactRef
from polisyos.core.llm import (
    LLMProducerEvent,
    LLMProducerOperationBinding,
    LLMProducerSettlement,
    LLMSettledResponse,
    LLMSettlementAck,
    producer_structured_response_digest,
)
from polisyos.core.llm.traced_client import TracedLLMClient
from polisyos.scientist.agent.critic import LLMCriticAgent
from polisyos.scientist.agent.drafter_clients import LLMDrafterAgent
from polisyos.scientist.agent.formalizer import LLMFormalizerAgent
from polisyos.scientist.agent.pi import LLMPIAgent
from polisyos.scientist.orchestration.engine.budget import BudgetLimit, BudgetState
from polisyos.scientist.orchestration.engine.budget_ledger import (
    BudgetLedgerPhysicalAttemptPolicy,
    FileBudgetLedger,
)
from polisyos.scientist.orchestration.llm.dispatch_budget import (
    GatewayRouteBudget,
    GatewayRouteTariff,
)
from polisyos.scientist.orchestration.llm.factory import (
    GatewayLLMConfig,
    create_traced_gateway_client,
    gateway_cache_reuse_scope,
)
from polisyos.scientist.orchestration.llm.fallback_router import FallbackRouter, GatewayDispatch
from polisyos.scientist.orchestration.llm.gateway_client import (
    GatewayLLMClient,
    GatewayLLMResponse,
    GatewayToolCall,
    GatewayUsage,
)
from polisyos.scientist.orchestration.llm.profiles.models import ModelProfile
from polisyos.scientist.orchestration.llm.profiles.registry import ModelProfileRegistry
from polisyos.scientist.orchestration.llm.provider_verification import (
    _load_provider_verification_history,
    is_model_profile_capability_verified,
)
from polisyos.scientist.orchestration.llm.simulated_gateway import SimulatedGatewayLLMClient


class _FakeSpan:
    def set_attribute(self, _name: str, _value: object) -> None:
        return None

    def set_status(self, _status: object) -> None:
        return None

    def record_exception(self, _exc: BaseException) -> None:
        return None


class _FakeTracer:
    @contextmanager
    def start_as_current_span(self, _name: str, *, attributes=None, kind=None):
        _ = attributes, kind
        yield _FakeSpan()


class _FakeMetrics:
    def record_llm_call(self, **_kwargs) -> None:
        return None


@pytest.fixture
def real_gateway_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("POLISYOS_LLM_SIMULATION_MODE", raising=False)


def test_create_traced_gateway_client_uses_plain_gateway_without_fallback_urls(
    real_gateway_mode,
):
    client = create_traced_gateway_client(
        model_name="m",
        config=GatewayLLMConfig(
            base_url="https://api.gonkagate.com/v1",
            api_key="k",
            fallback_urls=(),
        ),
    )

    assert isinstance(client, TracedLLMClient)
    assert isinstance(client.unwrap(), GatewayLLMClient)
    assert client.unwrap().base_url == "https://api.gonkagate.com/v1"


def test_create_traced_gateway_client_applies_preset_plugins_and_first_party_sanitizer(
    real_gateway_mode,
):
    client = create_traced_gateway_client(
        model_name="m",
        config=GatewayLLMConfig(
            base_url="https://api.gonkagate.com/v1",
            api_key="k",
            fallback_urls=(),
            default_preset="agent-stable",
            enable_privacy_sanitization_plugin=True,
            enable_prompt_sanitizer=True,
        ),
    )

    assert isinstance(client, TracedLLMClient)
    raw_client = client.unwrap()
    assert isinstance(raw_client, GatewayLLMClient)
    assert raw_client.preset == "agent-stable"
    assert raw_client.default_plugins == [{"id": "privacy-sanitization"}]
    assert client._prompt_sanitizer is not None


def test_create_traced_gateway_client_wires_fallback_router_when_urls_present(
    real_gateway_mode,
):
    client = create_traced_gateway_client(
        model_name="m",
        provider_hint="gonka",
        config=GatewayLLMConfig(
            base_url="https://primary.example/v1",
            api_key="k",
            fallback_urls=("https://secondary.example/v1",),
            timeout_s=12.0,
            max_retries=2,
        ),
    )

    assert isinstance(client, TracedLLMClient)
    router = client.unwrap()
    assert isinstance(router, FallbackRouter)
    health = router.endpoint_health()
    assert [item["url"] for item in health] == [
        "https://primary.example/v1",
        "https://secondary.example/v1",
    ]


def test_factory_installs_durable_route_attempt_budget(tmp_path, real_gateway_mode):
    route = "https://route.example/v1"
    spend_identity = "run:route-deadline"
    ledger = FileBudgetLedger(tmp_path / "budget.json")
    ledger.load_or_bootstrap(
        BudgetState(
            limits={spend_identity: BudgetLimit(key=spend_identity, max_usd=Decimal("1.00"))}
        )
    )

    def selected_ref(kind: str, value: str) -> SelectedArtifactRef:
        digest = sha256(f"{kind}:{value}".encode()).hexdigest()
        return SelectedArtifactRef(
            artifact_id=ArtifactID.from_sha256_hex(digest),
            kind=kind,
            media_type="application/json",
            manifest_profile_sha256=f"sha256:{digest}",
        )

    binding = LLMProducerOperationBinding(
        operation_ref=selected_ref("test.operation", "route-deadline"),
        input_refs=(selected_ref("test.input", "route-deadline"),),
        input_sha256=f"sha256:{'a' * 64}",
        result_schema_ref=selected_ref("test.schema", "route-deadline"),
        consumer_ref=selected_ref("test.consumer", "route-deadline"),
        permission_ref=selected_ref("test.permission", "route-deadline"),
        profile_id="fixture-profile",
        profile_fingerprint=f"sha256:{'b' * 64}",
        endpoint_fingerprint=f"sha256:{'c' * 64}",
        operation_id="route-deadline",
        spend_identity=spend_identity,
    )
    budget = GatewayRouteBudget(
        ledger=ledger,
        cas=object(),  # type: ignore[arg-type]
        tariff=GatewayRouteTariff(
            tariff_id="route-deadline-tariff",
            provider_route=route,
            model="fixture-model",
            provider_receipt_public_key="d" * 64,
            max_charge_usd=Decimal("0.25"),
            max_request_bytes=2_000,
            max_completion_tokens=100,
            max_timeout_s=30,
            tools_allowed=False,
            response_format_allowed=False,
        ),
        budget_key=spend_identity,
        attempt_number=1,
        operation_binding=binding,
        physical_attempt_policy=BudgetLedgerPhysicalAttemptPolicy(
            scope_id="route-deadline",
            max_attempts=3,
            deadline_utc=datetime.now(UTC) + timedelta(minutes=10),
        ),
    )

    client = create_traced_gateway_client(
        model_name="fixture-model",
        config=GatewayLLMConfig(
            base_url=route,
            api_key="fixture-key",
            enable_prompt_sanitizer=False,
        ),
        allow_simulation=False,
        dispatch_admission=lambda _dispatch: nullcontext(),
        route_budgets={route: budget},
        producer_operation_binding=binding,
    )

    assert isinstance(client, TracedLLMClient)
    router = client.unwrap()
    assert isinstance(router, FallbackRouter)
    assert router._operation_retry_budget is not None
    assert router._operation_retry_budget.max_physical_attempts == 3
    assert 0 < router._operation_retry_budget.remaining_s <= 600


def test_create_traced_gateway_client_accepts_injected_observability(
    monkeypatch,
    real_gateway_mode,
):
    def _fail_get_tracer():
        raise AssertionError("global tracer lookup should not run when tracer is injected")

    def _fail_get_metrics():
        raise AssertionError("global metrics lookup should not run when metrics are injected")

    monkeypatch.setattr(traced_client_module, "get_tracer", _fail_get_tracer)
    monkeypatch.setattr(traced_client_module, "get_metrics", _fail_get_metrics)

    tracer = _FakeTracer()
    metrics = _FakeMetrics()
    client = create_traced_gateway_client(
        model_name="m",
        config=GatewayLLMConfig(
            base_url="https://api.gonkagate.com/v1",
            api_key="k",
            fallback_urls=(),
        ),
        tracer=tracer,
        metrics=metrics,
    )

    assert isinstance(client, TracedLLMClient)
    assert client._tracer is tracer
    assert client._metrics is metrics


def test_gateway_config_from_env_requires_api_key(monkeypatch, real_gateway_mode):
    monkeypatch.setenv("POLISYOS_LLM_GATEWAY_BASE_URL", "https://api.gonkagate.com/v1")
    monkeypatch.setenv("POLISYOS_LLM_GATEWAY_API_KEY", "")

    assert GatewayLLMConfig.from_env() is None
    assert create_traced_gateway_client(model_name="m") is None


def test_gateway_config_from_env_rejects_malformed_proxy_key(monkeypatch, real_gateway_mode):
    monkeypatch.setenv("POLISYOS_LLM_GATEWAY_BASE_URL", "https://proxy.gonka.gg/v1")
    monkeypatch.setenv("POLISYOS_LLM_GATEWAY_API_KEY", "not-a-proxy-key")

    assert GatewayLLMConfig.from_env() is None
    assert create_traced_gateway_client(model_name="m") is None


def test_create_traced_gateway_client_can_use_simulated_llm_mode(monkeypatch):
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")

    client = create_traced_gateway_client(
        model_name="sim-model",
        tracer=_FakeTracer(),
        metrics=_FakeMetrics(),
    )

    assert isinstance(client, TracedLLMClient)
    raw_client = client.unwrap()
    assert isinstance(raw_client, SimulatedGatewayLLMClient)
    assert raw_client.model == "sim-model"


@pytest.mark.asyncio
async def test_simulated_gateway_exposes_deterministic_model_catalog() -> None:
    client = SimulatedGatewayLLMClient(
        model="simulated-qwen",
        supported_model_ids=["simulated-qwen"],
    )

    assert await client.list_model_ids() == ["simulated-qwen"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "schema_version",
    ["policyos.runtime.design_problem.v2", "policyos.runtime.design_problem.v3"],
)
async def test_simulated_gateway_emits_required_schema_version_from_tool_contract(
    schema_version: str,
) -> None:
    client = SimulatedGatewayLLMClient(model="simulated-qwen")
    tools = [
        {
            "type": "function",
            "function": {
                "name": "emit_design_problem",
                "parameters": {
                    "type": "object",
                    "properties": {"schema_version": {"const": schema_version, "type": "string"}},
                    "required": ["schema_version"],
                },
            },
        }
    ]

    response = await client.generate(
        user="Design a policy intervention.",
        tools=tools,
        tool_choice={"type": "function", "function": {"name": "emit_design_problem"}},
    )

    assert response.tool_calls is not None
    assert len(response.tool_calls) == 1
    assert response.tool_calls[0].arguments["schema_version"] == schema_version


@pytest.mark.asyncio
async def test_simulated_factory_injects_selected_model_into_preflight_catalog(monkeypatch):
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    client = create_traced_gateway_client(
        model_name="simulated-qwen",
        tracer=_FakeTracer(),
        metrics=_FakeMetrics(),
    )
    assert client is not None

    assert "simulated-qwen" in await client.list_model_ids()


@pytest.mark.asyncio
async def test_simulated_llm_mode_exercises_agent_json_contracts(monkeypatch):
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    call_events = []
    client = create_traced_gateway_client(
        model_name="simulated-qwen",
        run_id="R_simulated",
        model_variant_id="simulated_qwen_0",
        call_observer=call_events.append,
        tracer=_FakeTracer(),
        metrics=_FakeMetrics(),
    )
    assert client is not None

    pi = LLMPIAgent(llm_client=client, model_name="simulated-qwen")
    problem_frame = await pi.create_problem_frame(
        "Розроби політику підтримки малого та середнього бізнесу України.",
        domain_hint="Ukraine wartime MSME support policy",
    )
    draft = await LLMDrafterAgent(llm_client=client, model_name="simulated-qwen").draft_policy(
        problem_frame,
    )
    bundle = await LLMFormalizerAgent(
        llm_client=client,
        model_name="simulated-qwen",
    ).formalize(draft)
    critique = await LLMCriticAgent(llm_client=client, model_name="simulated-qwen").critique(
        bundle,
        problem_frame,
    )

    assert problem_frame.frame_id == "pf_wartime_msme_support"
    assert draft.interventions
    assert {objective.metric_id for objective in bundle.problem_frame.objectives} == {
        "avg_income",
        "unemployment_rate",
    }
    assert bundle.policy_spec.interventions
    adaptive = next(
        item for item in bundle.policy_spec.interventions if item.kind == "adaptive_agent"
    )
    proposed = next(item for item in draft.interventions if item["kind"] == "adaptive_agent")
    assert proposed["params"]["utility"] == adaptive.params["utility"] == "crra"
    assert "adjustment_trigger" not in adaptive.params
    assert {"observation_space", "action_space", "utility"}.issubset(adaptive.params)
    assert critique.report_id == "critique_simulated_wartime_msme"
    assert critique.verdict == "APPROVE", (critique.metadata, critique.issues)
    assert call_events
    assert {event["provider"] for event in call_events} == {"simulated_gateway"}


@pytest.mark.asyncio
async def test_simulated_mixed_data_context_does_not_change_agent_task() -> None:
    """Data requirements in a draft request cannot change the response producer."""
    from polisyos.scientist.agent.data_need_extractor import LLMDataNeedExtractorAgent

    client = SimulatedGatewayLLMClient(model="simulated-qwen")
    frame = await LLMPIAgent(llm_client=client).create_problem_frame(
        "Compare policy alternatives for unemployment."
    )
    drafter = LLMDrafterAgent(llm_client=client)
    before = await drafter.draft_policy(frame)
    needs = await LLMDataNeedExtractorAgent(client, allow_fallback=False).extract_data_needs(frame)
    after = await drafter.draft_policy(
        frame,
        data_context={
            "data_needs": [item.metric for item in needs],
            "source": "DataNeedExtractor",
        },
    )
    assert [call["response_kind"] for call in client.calls] == [
        "pi",
        "draft",
        "data_needs",
        "draft",
    ]
    assert before.interventions == after.interventions
    assert before.narrative == after.narrative != ""
    assert after.interventions and after.problem_frame_ref == frame.frame_id


def test_stable_scientist_facade_preserves_factory_object_identity() -> None:
    """The public scope is the existing admission owner, not a wrapper copy."""
    from polisyos import scientist
    from polisyos.scientist.orchestration.llm import factory

    assert scientist.GatewayLLMConfig is factory.GatewayLLMConfig
    assert scientist.gateway_cache_reuse_scope is factory.gateway_cache_reuse_scope
    assert scientist.gateway_cache_reuse_scope is factory._gateway_cache_reuse_scope
    assert scientist.is_llm_simulation_mode_enabled is factory.is_llm_simulation_mode_enabled
    before = factory._GATEWAY_CACHE_REUSE_SCOPE.get()
    closed: list[bool] = []
    with scientist.gateway_cache_reuse_scope(
        authorizer=None,
        principal=None,
        context=None,
        cache=None,
        run_id="public-scope-identity-control",
        settlement_store=object(),
        reuse_guard=lambda operation: operation(),
        on_close=closed.append,
    ):
        scope = factory._GATEWAY_CACHE_REUSE_SCOPE.get()
        assert scope is not None and scope.state.active
        assert scope.run_id == "public-scope-identity-control"
    assert factory._GATEWAY_CACHE_REUSE_SCOPE.get() is before
    assert not scope.state.active
    assert closed == [True]


@pytest.mark.parametrize("mode", ["direct", "cached", "fallback", "simulated", "retrying"])
def test_managed_transport_is_issued_only_for_one_direct_gateway(monkeypatch, mode):
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1" if mode == "simulated" else "0")
    config = GatewayLLMConfig(
        base_url="http://fixture.invalid",
        api_key="fixture",
        max_retries=int(mode == "retrying"),
        cache_maxsize=int(mode == "cached"),
        fallback_urls=("http://alternative.invalid",) if mode == "fallback" else (),
        enable_prompt_sanitizer=False,
    )
    with gateway_cache_reuse_scope(
        authorizer=None,
        principal=None,
        context=None,
        cache=None,
        run_id="managed-direct-only-control",
        settlement_store=object(),
        reuse_guard=lambda operation: operation(),
        validate_admission=lambda: None,
        intent_observer=lambda *_: None,
        validate_direct_dispatch=lambda _: None,
    ):
        client = create_traced_gateway_client(model_name="fixture-model", config=config)
        assert client is not None
        handle = client.prepare_producer_input(user="an exact issued request")
        assert client.has_owned_prepared_transport(handle) is (mode == "direct")
        with traced_client_module._producer_route_scope(client._resolve_producer_route()):
            nested = client.prepare_producer_input(user="an ordinary nested request")
            assert not client.has_owned_prepared_transport(nested)
            assert not client.has_owned_prepared_transport(handle)
        foreign = TracedLLMClient(client.unwrap()).prepare_producer_input(user="foreign")
        assert not client.has_owned_prepared_transport(foreign)


@pytest.mark.parametrize(
    ("flag", "expected"),
    [
        (None, False),
        ("", False),
        ("0", False),
        ("false", False),
        ("off", False),
        ("unknown", False),
        ("1", True),
        ("true", True),
        (" yes ", True),
        ("ON", True),
    ],
)
def test_simulation_flag_and_factory_share_current_environment_semantics(
    monkeypatch: pytest.MonkeyPatch,
    flag: str | None,
    expected: bool,
) -> None:
    """A current environment value selects the same real or simulated client."""
    from polisyos import scientist

    if flag is None:
        monkeypatch.delenv("POLISYOS_LLM_SIMULATION_MODE", raising=False)
    else:
        monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", flag)
    assert scientist.is_llm_simulation_mode_enabled() is expected
    client = create_traced_gateway_client(
        model_name="fixture-model",
        config=GatewayLLMConfig(
            base_url="https://fixture.invalid/v1", api_key="fixture-key", cache_maxsize=0
        ),
        tracer=_FakeTracer(),
        metrics=_FakeMetrics(),
    )
    assert client is not None
    expected_type = SimulatedGatewayLLMClient if expected else GatewayLLMClient
    assert type(client.unwrap()) is expected_type


def test_simulation_flag_is_not_frozen_by_lazy_facade_import(monkeypatch) -> None:
    from polisyos import scientist

    monkeypatch.delenv("POLISYOS_LLM_SIMULATION_MODE", raising=False)
    assert scientist.is_llm_simulation_mode_enabled() is False
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", " TRUE ")
    assert scientist.is_llm_simulation_mode_enabled() is True
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "0")
    assert scientist.is_llm_simulation_mode_enabled() is False


@pytest.mark.parametrize("gonka_named", [False, True])
@pytest.mark.asyncio
async def test_selected_tool_probe_failure_is_exact_recoverable_and_not_permission_denial(
    gonka_named: bool,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import polisyos.scientist.orchestration.llm.factory as factory_module
    from polisyos.core.llm import LLMSettlementOwnershipError
    from polisyos.scientist.orchestration.llm.factory import verify_selected_tool
    from polisyos.scientist.orchestration.llm.prepared_request import freeze_wire_object

    provider = "gonka" if gonka_named else "local_fixture"
    model_id = "deepseek-ai/DeepSeek-V4-Flash-0731" if gonka_named else "probe-model"
    base_url = "https://proxy.gonka.gg/v1" if gonka_named else "http://127.0.0.1:19333/v1"
    profile = ModelProfile(
        profile_id="probe_profile",
        display_name="Local probe fixture",
        provider=provider,
        model_id=model_id,
        base_url=base_url,
    )
    registry = ModelProfileRegistry()
    registry.register(profile)
    config = GatewayLLMConfig(
        base_url=base_url,
        api_key="local-fixture-key",
        timeout_s=5,
        max_retries=0,
        default_provider=provider,
        enable_prompt_sanitizer=False,
        profile_registry=registry,
    )
    profile_fingerprint, endpoint_fingerprint = config.profile_fingerprints(profile.profile_id)

    def selected_ref(kind: str, value: str) -> SelectedArtifactRef:
        digest = sha256(f"{kind}:{value}".encode()).hexdigest()
        return SelectedArtifactRef(
            artifact_id=ArtifactID.from_sha256_hex(digest),
            kind=kind,
            media_type="application/json",
            manifest_profile_sha256=f"sha256:{digest}",
        )

    request = config.synthetic_tool_probe()
    binding = LLMProducerOperationBinding(
        operation_ref=selected_ref("scientist.gateway.tool_probe", "tool-v1"),
        input_refs=(selected_ref("test.input", "tool-probe"),),
        input_sha256=config.completion_input_sha256(model_name=model_id, request=request),
        result_schema_ref=selected_ref("test.schema", "tool-result"),
        consumer_ref=selected_ref("test.consumer", "tool-reader"),
        permission_ref=selected_ref("test.permission", "tool-probe"),
        profile_id=profile.profile_id,
        profile_fingerprint=profile_fingerprint,
        endpoint_fingerprint=endpoint_fingerprint,
        operation_id="tool-probe-local-test",
        spend_identity="run:tool-probe-local-test",
    )

    state: dict[str, object] = {"mode": "success", "bind_failure": False}
    observed: list[tuple[GatewayDispatch, LLMProducerEvent]] = []

    class _ProbeBudget:
        operation_binding = binding

        def read_admitted(self, attempt_id: str, payload_sha256: str) -> object:
            assert any(
                dispatch.attempt_id == attempt_id and dispatch.payload_sha256 == payload_sha256
                for dispatch, _event in observed
            )
            return object()

        def bind_capability_observation(self, verification, *, reply) -> None:
            assert reply.settlement.event == observed[-1][1]
            if state["bind_failure"]:
                raise ValueError("fixture_readback_failed")

    budget = _ProbeBudget()

    class _ProbeClient:
        def __init__(self, selected_dispatch_admission) -> None:
            self._dispatch_admission = selected_dispatch_admission

        async def generate(self, **probe_request: object) -> LLMSettledResponse:
            attempt_id = f"{len(observed) + 1:032x}"
            payload = config._completion_bytes(model_id, probe_request)
            payload_sha256 = sha256(payload).hexdigest()
            calls = [
                GatewayToolCall(
                    id=f"call-{attempt_id[-2:]}", name="record_probe", arguments={"value": 7}
                )
            ]
            finish_reason = "stop" if gonka_named else "tool_calls"
            if state["mode"] == "bad_tool":
                calls[0].name = "unapproved_tool"
            response_digest = producer_structured_response_digest("", calls, finish_reason)
            assert response_digest is not None
            dispatch = GatewayDispatch(
                url=base_url,
                provider=provider,
                model=model_id,
                primary=True,
                timeout_s=config.timeout_s,
                requires_tools=True,
                requires_response_format=False,
                attempt_id=attempt_id,
                payload_sha256=payload_sha256,
                request_size_bytes=len(payload),
                max_completion_tokens=request["max_tokens"],
                operation_binding=binding,
                estimated_prompt_tokens=128,
                tools_sha256=sha256(
                    freeze_wire_object(
                        {
                            "tools": probe_request["tools"],
                            "tool_choice": probe_request["tool_choice"],
                        }
                    )
                ).hexdigest(),
            )
            tool_call = calls[0]
            event = LLMProducerEvent(
                event_id=f"llm-provider:{attempt_id}",
                request_digest=sha256(f"request:{attempt_id}".encode()).hexdigest(),
                response_digest=sha256(b"").hexdigest(),
                model=model_id,
                provider=provider,
                amount=Decimal("0.001"),
                cost_origin="reported",
                operation_binding=binding,
                physical_attempt_id=attempt_id,
                physical_payload_sha256=payload_sha256,
                structured_response_digest=response_digest,
            )
            observed.append((dispatch, event))
            fence = self._dispatch_admission(dispatch)
            if fence is not None:
                with fence:
                    pass
            if state["mode"] == "duplicate_dispatch":
                self._dispatch_admission(dispatch)
            ack = LLMSettlementAck(
                event_id=event.event_id,
                payload_digest=event.payload_digest,
                status="committed",
                receipts=(event.event_id,),
                durability="ledger",
            )
            response = GatewayLLMResponse(
                content="",
                usage=GatewayUsage(
                    prompt_tokens=11,
                    completion_tokens=4,
                    total_tokens=15,
                    cost_usd=0.001,
                    cost_status="known",
                    usage_status="known",
                ),
                model=model_id,
                provider=provider,
                raw={"model": model_id, "choices": [{"finish_reason": finish_reason}]},
                tool_calls=[tool_call],
            )
            return LLMSettledResponse(
                response=response,
                settlement=LLMProducerSettlement(event=event, ack=ack),
            )

        async def aclose(self) -> None:
            return None

    def fake_create_client(**kwargs: object) -> _ProbeClient:
        assert kwargs["config"] is config
        assert kwargs["producer_operation_binding"] == binding
        return _ProbeClient(kwargs["dispatch_admission"])

    monkeypatch.setattr(factory_module, "create_traced_gateway_client", fake_create_client)
    monkeypatch.setattr(factory_module, "_require_operation_dispatch", lambda *_args: None)
    monkeypatch.setenv("POLISYOS_PROVIDER_VERIFICATION_DIR", str(tmp_path))

    def capability_is_verified() -> bool:
        return is_model_profile_capability_verified(
            profile_id=profile.profile_id,
            provider=provider,
            model_id=model_id,
            base_url=base_url,
            requested_capabilities=("tool_calling",),
            input_bytes=observed[-1][0].request_size_bytes,
            context_tokens=15,
            tools_sha256=observed[-1][0].tools_sha256,
            reconcile=lambda _verification: True,
            base_dir=tmp_path,
        )

    async def run_probe(*, denied: bool = False) -> LLMSettledResponse:
        def admit(_dispatch: GatewayDispatch):
            if denied:
                raise LLMSettlementOwnershipError("fixture_permission_denied")
            return nullcontext()

        return await verify_selected_tool(
            config=config,
            budget=budget,  # type: ignore[arg-type]
            dispatch_admission=admit,
        )

    await run_probe()
    assert capability_is_verified()

    state["mode"] = "duplicate_dispatch"
    before_duplicate = _load_provider_verification_history(
        provider=provider,
        model_id=model_id,
        profile_id=profile.profile_id,
        base_dir=tmp_path,
    )
    with pytest.raises(LLMSettlementOwnershipError, match="gateway_probe_repetition_refused"):
        await run_probe()
    after_duplicate = _load_provider_verification_history(
        provider=provider,
        model_id=model_id,
        profile_id=profile.profile_id,
        base_dir=tmp_path,
    )
    assert after_duplicate == before_duplicate
    assert capability_is_verified()

    state["mode"] = "bad_tool"
    with pytest.raises(LLMSettlementOwnershipError, match="response_unverified_call"):
        await run_probe()
    assert not capability_is_verified()
    records = _load_provider_verification_history(
        provider=provider,
        model_id=model_id,
        profile_id=profile.profile_id,
        base_dir=tmp_path,
    )
    assert records is not None
    failed = [
        observation for record in records for observation in record.failed_probe_observations or []
    ]
    malformed_attempt = next(
        item for item in failed if item.physical_attempt_id == observed[-1][0].attempt_id
    )
    assert malformed_attempt.producer_event_id == observed[-1][1].event_id
    assert (
        malformed_attempt.structured_response_sha256 == observed[-1][1].structured_response_digest
    )
    assert malformed_attempt.failure_code == "response_unverified_call"

    state["mode"] = "success"
    await run_probe()
    assert capability_is_verified()

    state["bind_failure"] = True
    with pytest.raises(ValueError, match="fixture_readback_failed"):
        await run_probe()
    assert not capability_is_verified()
    records = _load_provider_verification_history(
        provider=provider,
        model_id=model_id,
        profile_id=profile.profile_id,
        base_dir=tmp_path,
    )
    assert records is not None
    failed = [
        observation for record in records for observation in record.failed_probe_observations or []
    ]
    bind_failure = next(
        item for item in failed if item.physical_attempt_id == observed[-1][0].attempt_id
    )
    assert bind_failure.failure_code == "capability_observation_bind_failed"
    assert bind_failure.structured_response_sha256 == observed[-1][1].structured_response_digest

    state["bind_failure"] = False
    await run_probe()
    assert capability_is_verified()

    records = _load_provider_verification_history(
        provider=provider,
        model_id=model_id,
        profile_id=profile.profile_id,
        base_dir=tmp_path,
    )
    assert records is not None
    history_count = len(records)
    with pytest.raises(LLMSettlementOwnershipError, match="fixture_permission_denied"):
        await run_probe(denied=True)
    after_permission_refusal = _load_provider_verification_history(
        provider=provider,
        model_id=model_id,
        profile_id=profile.profile_id,
        base_dir=tmp_path,
    )
    assert after_permission_refusal is not None
    assert len(after_permission_refusal) == history_count
    assert capability_is_verified()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("provider", "other"),
        ("model", "other"),
        ("base_url", "https://fixture.invalid/v1"),
        ("tool_choice", "auto"),
        ("tool_choice", {"type": "function", "function": {"name": "other"}}),
        ("content", "instead of calling"),
        ("finish_reason", "length"),
        ("finish_reason", None),
    ],
)
def test_named_gonka_finish_is_bound_to_the_exact_request(field: str, value: object) -> None:
    from polisyos.scientist.orchestration.llm.gateway_client import _is_complete_tool_finish

    request = dict(
        provider="gonka",
        base_url="https://proxy.gonka.gg/v1",
        model="deepseek-ai/DeepSeek-V4-Flash-0731",
        tool_choice=GatewayLLMConfig.synthetic_tool_probe()["tool_choice"],
        content="",
        expected_name="record_probe",
        finish_reason="stop",
    )
    assert _is_complete_tool_finish(**request)
    request[field] = value
    assert not _is_complete_tool_finish(**request)


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ('{"explanation":"ok","citation_ids":["span-2","span-1"],"difference":"11"}', None),
        ('{"explanation":"ok","citation_ids":["span-1","span-2"],"difference":11}', "json_schema"),
        ('{"explanation":"missing"', "json_syntax"),
        ('{"explanation":"ok","citation_ids":["span-1","span-2"],"difference":"9"}', "calculation"),
        ('{"explanation":"ok","citation_ids":["span-1","span-1"],"difference":"11"}', "citations"),
        ('{"explanation":" ","citation_ids":["span-1","span-2"],"difference":"11"}', "explanation"),
    ],
)
def test_context_probe_requires_typed_complete_answer_and_exact_labels(
    reply: str, expected: str | None
) -> None:
    from polisyos.scientist.orchestration.llm.factory import _probe_answer_failure

    request = GatewayLLMConfig.synthetic_context_probe(("span-1", "span-2"))
    assert _probe_answer_failure(request, reply) == expected


def test_budget_comparison_probe_scores_complete_decision_and_dynamic_citations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    from polisyos.core.llm import ContextProbeProfile
    from polisyos.scientist.orchestration.llm.factory import _probe_answer_failure

    config = GatewayLLMConfig(base_url="https://example.invalid/v1", api_key="")
    spec = ContextProbeProfile(
        max_completion_tokens=128,
        padding_bytes=12,
        padding_pattern="words",
        concise=False,
        response_kind="budget_comparison",
    )
    labels = ("span-2", "span-11")
    request = config.synthetic_context_probe(
        labels,
        profile="parametric",
        spec=spec,
        max_request_bytes=4096,
    )
    assert request["response_format"]["json_schema"]["name"] == "context_budget_comparison_v1"
    request_basis = json.loads(request["user"])["basis_sha256"]
    answer = {
        "basis_sha256": request_basis,
        "citation_ids": list(labels),
        "outcome_unit": "completions",
        "cost_unit": "units",
        "rows": [
            {
                "budget_id": "synthetic",
                "choice": {
                    "option_id": "option-a",
                    "reach": 10,
                    "cost": "4",
                    "shortfall": 2,
                },
            }
        ],
    }
    content = json.dumps(answer, separators=(",", ":"))
    assert _probe_answer_failure(request, content) is None

    bad_choice = json.loads(content)
    bad_choice["rows"][0]["choice"] = {
        "option_id": "option-b",
        "reach": 12,
        "cost": "6",
        "shortfall": 0,
    }
    assert _probe_answer_failure(request, json.dumps(bad_choice)) == "budget_choice"

    bad_shortfall = json.loads(content)
    bad_shortfall["rows"][0]["choice"]["shortfall"] = 0
    assert _probe_answer_failure(request, json.dumps(bad_shortfall)) == "budget_choice"

    bad_basis = json.loads(content)
    bad_basis["basis_sha256"] = "sha256:" + "2" * 64
    assert _probe_answer_failure(request, json.dumps(bad_basis)) == "basis"

    bad_citations = json.loads(content)
    bad_citations["citation_ids"] = ["span-2", "span-2"]
    assert _probe_answer_failure(request, json.dumps(bad_citations)) == "citations"

    duplicate_key = content.replace(
        '"basis_sha256":', '"basis_sha256":"sha256:' + "2" * 64 + '","basis_sha256":', 1
    )
    assert _probe_answer_failure(request, duplicate_key) == "json_syntax"

    from polisyos.core import llm as llm_module

    def reject_nested_response(_raw: str) -> object:
        raise RecursionError("decoder nesting limit")

    with monkeypatch.context() as patcher:
        patcher.setattr(llm_module, "read_context_budget_answer", reject_nested_response)
        assert _probe_answer_failure(request, content) == "json_schema"

    one_label = config.synthetic_context_probe(
        ("span-11",),
        profile="parametric",
        spec=spec,
        max_request_bytes=4096,
    )
    one_label_answer = {
        **answer,
        "basis_sha256": json.loads(one_label["user"])["basis_sha256"],
        "citation_ids": ["span-11"],
    }
    assert _probe_answer_failure(one_label, json.dumps(one_label_answer)) is None


def test_extended_context_probe_preserves_the_closed_schema_and_changes_the_binding() -> None:
    """The fixed trials have distinct wire identities and identical arithmetic checks."""
    import json

    from polisyos.scientist.orchestration.llm.factory import _probe_answer_failure

    config = GatewayLLMConfig(base_url="https://example.invalid/v1", api_key="")
    labels = ("span-1", "span-2")
    standard = config.synthetic_context_probe(labels)
    extended = config.synthetic_context_probe(labels, profile="extended")
    large = config.synthetic_context_probe(labels, profile="large")
    assert standard == config.synthetic_context_probe(labels, profile="standard")
    assert large == config.synthetic_context_probe(labels, profile="large")
    assert (standard["max_tokens"], extended["max_tokens"], large["max_tokens"]) == (
        384,
        2560,
        32768,
    )
    assert standard["response_format"] == extended["response_format"] == large["response_format"]
    old_body, extended_body, large_body = (
        json.loads(item["user"]) for item in (standard, extended, large)
    )
    assert old_body.pop("padding") * 2 == extended_body.pop("padding")
    assert large_body.pop("padding") == "pad " * 36864
    assert old_body == extended_body == large_body
    digests = {
        config.completion_input_sha256(model_name="example", request=request)
        for request in (standard, extended, large)
    }
    assert len(digests) == 3
    concise = config.synthetic_context_probe(labels, profile="concise")
    assert concise["max_tokens"] == 32768
    assert json.loads(concise["user"])["padding"] == "0," * 18_432
    assert config.completion_input_sha256(model_name="example", request=concise) not in digests
    fmt = json.loads(json.dumps(concise["response_format"]))
    explanation = fmt["json_schema"]["schema"]["properties"]["explanation"]
    assert explanation["maxLength"] == 500
    explanation["maxLength"] = 2000
    assert (
        fmt == large["response_format"] == config.synthetic_context_probe(labels)["response_format"]
    )
    answer = {"difference": "11", "citation_ids": labels, "explanation": "a" * 500}
    assert _probe_answer_failure(concise, json.dumps(answer)) is None
    oversized = json.dumps({**answer, "explanation": "a" * 501})
    assert _probe_answer_failure(concise, oversized) == "json_schema"
    assert _probe_answer_failure(large, oversized) is None
    for request in (standard, extended, large, concise):
        assert _probe_answer_failure(request, "") == "json_syntax"
        assert _probe_answer_failure(request, '{"explanation": "truncated') == "json_syntax"
    with pytest.raises(ValueError, match="profile_invalid"):
        config.synthetic_context_probe(labels, profile="unbounded")  # type: ignore[arg-type]


def test_large_chat_probe_is_explicit_and_preserves_default_binding() -> None:
    """The expanded chat ceiling requires a distinct, explicitly selected wire profile."""
    config = GatewayLLMConfig(base_url="https://example.invalid/v1", api_key="")

    standard = config.synthetic_chat_probe()
    explicit_standard = config.synthetic_chat_probe(profile="standard")
    large = config.synthetic_chat_probe(profile="large")

    assert standard == explicit_standard
    assert standard["max_tokens"] == 64
    assert large["max_tokens"] == 2048
    digests = {
        config.completion_input_sha256(model_name="example", request=request)
        for request in (standard, large)
    }
    assert len(digests) == 2


def test_framing_probe_cannot_forward_an_arbitrary_schema() -> None:
    """Refuse caller text in the closed bootstrap before creating any gateway."""
    from polisyos.core.llm import LLMSettlementOwnershipError

    with pytest.raises(LLMSettlementOwnershipError, match="framing_probe_schema_unverified"):
        GatewayLLMConfig.synthetic_framing_probe(
            {
                "tools": [{"function": {"name": "emit_design_problem", "description": "case"}}],
                "tool_choice": {"type": "function", "function": {"name": "emit_design_problem"}},
            }
        )


@pytest.mark.parametrize("value", [True, 1.0, "1", None])
def test_framing_probe_keeps_wire_types_distinct(value: object) -> None:
    """Equal-looking JSON values cannot substitute for the measured argument."""
    from polisyos.scientist.orchestration.llm.factory import _normalize_probe_tool_calls

    name = "emit_design_problem"
    request = {"tool_choice": {"function": {"name": name}}, "user": 'pad\n{"a":1}'}
    correct = GatewayToolCall(id="test", name=name, arguments={"a": 1})
    changed = GatewayToolCall(id="test", name=name, arguments={"a": value})
    assert _normalize_probe_tool_calls([correct], request) is not None
    assert _normalize_probe_tool_calls([changed], request) is None
