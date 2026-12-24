"""Tests for run_tool_loop and parse_tool_calls_from_response."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from polisyos.core.artifacts.ids import ArtifactID
from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.contracts.owned_attempt_anchor import SelectedArtifactRef
from polisyos.core.llm import (
    LLMProducerEvent,
    LLMProducerOperationBinding,
    LLMProducerSettlement,
    LLMSettledResponse,
    LLMSettlementAck,
)
from polisyos.runtime.quality.prompt_tool_ledger import tool_call_record_from_result
from polisyos.scientist.agent.persistent_memory import PersistentMemoryStore
from polisyos.scientist.agent.reflexion_evaluator import (
    ReflexionEvaluatorConfig,
    RubricReflexionEvaluator,
)
from polisyos.scientist.agent.tools.dependency_graph import ToolDependencyGraph
from polisyos.scientist.agent.tools.registry import (
    ToolExecutionArtifact,
    ToolRegistry,
    load_tool_execution_artifact,
)
from polisyos.scientist.agent.tools.schema import ToolDefinition
from polisyos.scientist.agent.tools.tool_loop import (
    ToolLoopCompactionConfig,
    ToolLoopResult,
    parse_tool_calls_from_response,
    project_tool_loop_result_to_research_dag,
    run_tool_loop,
)
from polisyos.scientist.methods.research_dag.persistence import (
    load_research_dag,
    persist_research_dag,
)
from polisyos.scientist.orchestration.llm.fallback_router import (
    EndpointConfig,
    FallbackDispatchUnrun,
    FallbackRouter,
    LLMOperationRetryBudget,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@dataclass
class MockToolCallAttr:
    id: str | None
    name: str
    arguments: dict[str, Any]


@dataclass
class MockUsage:
    total_tokens: int = 100


@dataclass
class MockResponse:
    content: str = ""
    usage: MockUsage = field(default_factory=MockUsage)
    tool_calls: list[MockToolCallAttr] | None = None
    raw: dict[str, Any] | None = None


def _operation_bound_settled_response(response: MockResponse) -> LLMSettledResponse:
    """Wrap one provider response in a minimal typed operation-bound settlement."""

    def selected_ref(index: int) -> SelectedArtifactRef:
        return SelectedArtifactRef(
            artifact_id=ArtifactID.from_sha256_hex(f"{index:064x}"),
            kind="test.tool_loop.operation_binding_input",
            media_type="application/json",
            manifest_profile_sha256=f"sha256:{index + 10:064x}",
        )

    binding = LLMProducerOperationBinding(
        operation_ref=selected_ref(1),
        input_refs=(selected_ref(2),),
        input_sha256=f"sha256:{'a' * 64}",
        result_schema_ref=selected_ref(3),
        consumer_ref=selected_ref(4),
        permission_ref=selected_ref(5),
        profile_id="fixture-profile",
        profile_fingerprint=f"sha256:{'b' * 64}",
        endpoint_fingerprint=f"sha256:{'c' * 64}",
        operation_id="fixture-operation",
        spend_identity="fixture-spend",
    )
    event = LLMProducerEvent(
        event_id="fixture-producer-event",
        request_digest="fixture-request-digest",
        response_digest="fixture-response-digest",
        model="fixture-model",
        provider="fixture-provider",
        amount=Decimal("0.01"),
        cost_origin="estimated",
        operation_binding=binding,
    )
    settlement = LLMProducerSettlement(
        event=event,
        ack=LLMSettlementAck(
            event_id=event.event_id,
            payload_digest=event.payload_digest,
            status="committed",
            receipts=(event.event_id,),
            durability="memory",
        ),
    )
    return LLMSettledResponse(response=response, settlement=settlement)


class _FakeArtifactStore:
    def __init__(self) -> None:
        self._payloads: dict[str, bytes] = {}
        self._counter = 0

    def put_json(self, data, options=None):
        del options
        self._counter += 1
        artifact_id = f"sha256:{self._counter:064d}"
        self._payloads[artifact_id] = json.dumps(data, default=str).encode()
        return ArtifactRef(
            artifact_id=artifact_id,
            kind="test",
            media_type="application/json",
        )

    def get_bytes(self, artifact_id):
        return self._payloads[str(artifact_id)]


class _MutatingArtifactStore:
    def __init__(
        self,
        store: FileSystemCAS,
        mutate: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> None:
        self._store = store
        self._mutate = mutate

    def put_json(
        self,
        obj: object,
        options: Any,
        canon_spec: Any = None,
        *,
        return_selected_profile: bool = False,
    ) -> ArtifactRef:
        if isinstance(obj, ToolExecutionArtifact):
            obj = self._mutate(obj.model_dump(mode="json"))
        return self._store.put_json(
            obj,
            options,
            canon_spec,
            return_selected_profile=return_selected_profile,
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(self._store, name)


def _make_registry_with_echo() -> ToolRegistry:
    registry = ToolRegistry()
    defn = ToolDefinition(
        name="echo",
        description="Echo the input",
        parameters={
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    )
    registry.register(defn, lambda text="": {"echoed": text})
    return registry


# ---------------------------------------------------------------------------
# parse_tool_calls_from_response
# ---------------------------------------------------------------------------


class TestParseToolCalls:
    def test_from_tool_calls_attr(self):
        response = MockResponse(
            tool_calls=[
                MockToolCallAttr(id="tc-1", name="echo", arguments={"text": "hi"}),
            ],
        )
        calls = parse_tool_calls_from_response(response)
        assert len(calls) == 1
        assert calls[0].name == "echo"
        assert calls[0].arguments == {"text": "hi"}

    def test_from_raw_dict(self):
        response = MockResponse(
            tool_calls=None,
            raw={
                "choices": [
                    {
                        "message": {
                            "tool_calls": [
                                {
                                    "id": "tc-2",
                                    "function": {
                                        "name": "echo",
                                        "arguments": '{"text": "raw"}',
                                    },
                                }
                            ]
                        }
                    }
                ]
            },
        )
        calls = parse_tool_calls_from_response(response)
        assert len(calls) == 1
        assert calls[0].name == "echo"
        assert calls[0].arguments == {"text": "raw"}

    def test_no_tool_calls(self):
        response = MockResponse(content="just text")
        calls = parse_tool_calls_from_response(response)
        assert calls == []

    def test_malformed_arguments_json(self):
        degraded_events: list[dict[str, Any]] = []
        response = MockResponse(
            tool_calls=None,
            raw={
                "choices": [
                    {
                        "message": {
                            "tool_calls": [
                                {
                                    "id": "tc-3",
                                    "function": {
                                        "name": "echo",
                                        "arguments": "not-json",
                                    },
                                }
                            ]
                        }
                    }
                ]
            },
        )
        calls = parse_tool_calls_from_response(
            response,
            degraded_events=degraded_events,
        )
        assert len(calls) == 1
        assert calls[0].arguments == {}
        assert degraded_events
        assert degraded_events[0]["component"] == "agent.tool_loop"
        assert degraded_events[0]["operation"] == "parse_tool_calls"
        assert degraded_events[0]["reason"] == "tool_arguments_parse_failed"

    def test_wrapped_arguments_json_remains_strict(self):
        degraded_events: list[dict[str, Any]] = []
        response = MockResponse(
            tool_calls=None,
            raw={
                "choices": [
                    {
                        "message": {
                            "tool_calls": [
                                {
                                    "id": "tc-wrapped",
                                    "function": {
                                        "name": "echo",
                                        "arguments": '<think>x</think>{"text":"raw"}',
                                    },
                                }
                            ]
                        }
                    }
                ]
            },
        )

        calls = parse_tool_calls_from_response(response, degraded_events=degraded_events)

        assert calls[0].arguments == {}
        assert degraded_events[0]["reason"] == "tool_arguments_parse_failed"

    @pytest.mark.parametrize("finish_reason", [None, "length", "stop"])
    def test_managed_tool_calls_require_positive_completion_reason(self, finish_reason):
        degraded_events: list[dict[str, Any]] = []
        choice: dict[str, Any] = {
            "message": {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "tc-managed",
                        "type": "function",
                        "function": {"name": "echo", "arguments": '{"text":"hi"}'},
                    }
                ],
            }
        }
        if finish_reason is not None:
            choice["finish_reason"] = finish_reason
        response = MockResponse(
            tool_calls=[MockToolCallAttr(id="tc-managed", name="echo", arguments={"text": "hi"})],
            raw={"choices": [choice]},
        )

        calls = parse_tool_calls_from_response(
            response,
            degraded_events=degraded_events,
            require_complete_finish_reason=True,
        )

        assert calls == []
        assert degraded_events[0]["reason"] == ("tool_calls_finish_reason_missing_or_incomplete")

    def test_managed_tool_calls_accept_openai_tool_calls_finish_reason(self):
        response = MockResponse(
            tool_calls=[MockToolCallAttr(id="tc-managed", name="echo", arguments={"text": "hi"})],
            raw={
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "id": "tc-managed",
                                    "type": "function",
                                    "function": {
                                        "name": "echo",
                                        "arguments": '{"text": "hi"}',
                                    },
                                }
                            ],
                        },
                    }
                ]
            },
        )

        calls = parse_tool_calls_from_response(
            response,
            require_complete_finish_reason=True,
        )

        assert len(calls) == 1
        assert calls[0].id == "tc-managed"


# ---------------------------------------------------------------------------
# run_tool_loop
# ---------------------------------------------------------------------------


class TestRunToolLoop:
    @pytest.mark.asyncio
    async def test_no_tool_calls_returns_immediately(self):
        client = AsyncMock()
        client.generate.return_value = MockResponse(content="final answer")

        registry = _make_registry_with_echo()
        result = await run_tool_loop(
            client=client,
            system="You are helpful",
            user="What is 2+2?",
            tool_registry=registry,
            max_iterations=5,
        )
        assert isinstance(result, ToolLoopResult)
        assert result.content == "final answer"
        assert result.tool_calls_made == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("finish_reason", ["length", "stop"])
    async def test_managed_incomplete_tool_batch_never_executes(self, finish_reason):
        executed: list[str] = []
        registry = ToolRegistry()
        registry.register(
            ToolDefinition(
                name="echo",
                description="Echo the input",
                parameters={"type": "object", "properties": {}},
            ),
            lambda **_kwargs: executed.append("echo") or {"ok": True},
        )
        client = AsyncMock()
        client.generate.return_value = MockResponse(
            content="partial tool response",
            tool_calls=[MockToolCallAttr(id="tc-incomplete", name="echo", arguments={})],
            raw={
                "choices": [
                    {
                        "finish_reason": finish_reason,
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "id": "tc-incomplete",
                                    "type": "function",
                                    "function": {"name": "echo", "arguments": "{}"},
                                }
                            ],
                        },
                    }
                ]
            },
        )

        result = await run_tool_loop(
            client=client,
            system="sys",
            user="call echo",
            tool_registry=registry,
            require_complete_tool_call_response=True,
        )

        assert executed == []
        assert result.tool_calls_made == []
        assert result.content == ""
        assert result.convergence_reason == "incomplete_tool_call_response"
        assert "tool_choice" not in client.generate.await_args.kwargs
        assert result.degraded_events[0]["reason"] == (
            "tool_calls_finish_reason_missing_or_incomplete"
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("failure", "expected_reason"),
        [
            ("multiple_choices", "tool_calls_choice_count_invalid"),
            ("malformed_sibling", "tool_calls_wire_arguments_invalid"),
            ("view_mismatch", "tool_calls_response_view_mismatch"),
            ("normalized_type_mismatch", "tool_calls_response_view_mismatch"),
            ("role_mismatch", "tool_calls_wire_message_invalid"),
            ("type_mismatch", "tool_calls_wire_batch_invalid"),
            ("duplicate_json_key", "tool_calls_wire_arguments_invalid"),
            ("nonfinite_constant", "tool_calls_wire_arguments_invalid"),
            ("nonfinite_overflow", "tool_calls_wire_arguments_invalid"),
        ],
    )
    async def test_managed_unverified_tool_batch_never_executes(self, failure, expected_reason):
        executed: list[str] = []
        registry = ToolRegistry()
        registry.register(
            ToolDefinition(
                name="echo",
                description="Echo the input",
                parameters={
                    "type": "object",
                    "properties": {"text": {"type": "string"}},
                    "required": ["text"],
                },
            ),
            lambda text="": executed.append(text) or {"echoed": text},
        )
        valid_wire = {
            "id": "tc-valid",
            "type": "function",
            "function": {"name": "echo", "arguments": '{"text":"safe"}'},
        }
        malformed_wire = {
            "id": "tc-bad",
            "type": "function",
            "function": {"name": "echo", "arguments": '{"text":'},
        }
        choices = [
            {
                "finish_reason": "tool_calls",
                "message": {"role": "assistant", "tool_calls": [valid_wire]},
            }
        ]
        attr_calls = [MockToolCallAttr(id="tc-valid", name="echo", arguments={"text": "safe"})]
        if failure == "multiple_choices":
            choices.append(
                {
                    "finish_reason": "tool_calls",
                    "message": {"tool_calls": [malformed_wire]},
                }
            )
            attr_calls.append(MockToolCallAttr(id="tc-bad", name="echo", arguments={}))
        elif failure == "malformed_sibling":
            choices[0]["message"]["tool_calls"].append(malformed_wire)
            attr_calls.append(MockToolCallAttr(id="tc-bad", name="echo", arguments={}))
        elif failure == "role_mismatch":
            choices[0]["message"]["role"] = "user"
        elif failure == "type_mismatch":
            valid_wire["type"] = "other"
        elif failure == "duplicate_json_key":
            valid_wire["function"]["arguments"] = '{"text":"safe","nested":{"v":1,"v":2}}'
        elif failure == "nonfinite_constant":
            valid_wire["function"]["arguments"] = '{"text":"safe","nested":{"v":NaN}}'
        elif failure == "nonfinite_overflow":
            valid_wire["function"]["arguments"] = '{"text":"safe","nested":{"v":1e9999}}'
        elif failure == "normalized_type_mismatch":
            valid_wire["function"]["arguments"] = '{"text":1}'
            attr_calls[0].arguments = {"text": True}
        else:
            attr_calls[0].arguments = {"text": "substituted"}

        response = MockResponse(
            content="partial action result",
            tool_calls=attr_calls,
            raw={"choices": choices},
        )
        client = AsyncMock()
        client.generate.return_value = response
        result = await run_tool_loop(
            client=client,
            system="sys",
            user="call echo",
            tool_registry=registry,
            require_complete_tool_call_response=True,
        )

        assert executed == []
        assert result.tool_calls_made == []
        assert result.content == ""
        assert result.convergence_reason == "incomplete_tool_call_response"
        assert result.degraded_events
        assert result.degraded_events[-1]["operation"] == "parse_tool_calls"
        assert result.degraded_events[-1]["reason"] == expected_reason
        assert "tool_choice" not in client.generate.await_args.kwargs

    @pytest.mark.asyncio
    @pytest.mark.parametrize("finish_reason", ["stop", "tool_calls"])
    async def test_operation_bound_settlement_activates_strict_completion_without_caller_flag(
        self, finish_reason
    ):
        executed: list[str] = []
        registry = ToolRegistry()
        registry.register(
            ToolDefinition(
                name="echo",
                description="Echo the input",
                parameters={
                    "type": "object",
                    "properties": {"text": {"type": "string"}},
                    "required": ["text"],
                },
            ),
            lambda text="": executed.append(text) or {"echoed": text},
        )
        client = AsyncMock()
        client.generate.side_effect = [
            _operation_bound_settled_response(
                MockResponse(
                    content="unverified partial result",
                    tool_calls=[
                        MockToolCallAttr(id="tc-bound", name="echo", arguments={"text": "run"})
                    ],
                    raw={
                        "choices": [
                            {
                                "finish_reason": finish_reason,
                                "message": {
                                    "role": "assistant",
                                    "tool_calls": [
                                        {
                                            "id": "tc-bound",
                                            "type": "function",
                                            "function": {
                                                "name": "echo",
                                                "arguments": '{"text":"run"}',
                                            },
                                        }
                                    ],
                                },
                            }
                        ]
                    },
                )
            ),
            MockResponse(content="finished"),
        ]

        result = await run_tool_loop(
            client=client,
            system="sys",
            user="call echo",
            tool_registry=registry,
        )

        if finish_reason == "stop":
            assert executed == []
            assert result.tool_calls_made == []
            assert result.content == ""
            assert result.convergence_reason == "incomplete_tool_call_response"
            assert result.degraded_events[-1]["reason"] == (
                "tool_calls_finish_reason_missing_or_incomplete"
            )
        else:
            assert executed == ["run"]
            assert len(result.tool_calls_made) == 1
            assert result.content == "finished"
        assert "tool_choice" not in client.generate.await_args.kwargs

    @pytest.mark.asyncio
    async def test_one_operation_retry_budget_spans_changed_tool_turn_bodies(self):
        router = FallbackRouter(
            [EndpointConfig(url="http://model.test/v1", model="fixture-model", max_retries=3)]
        )
        retry_budget = LLMOperationRetryBudget(
            max_physical_attempts=2,
            timeout_s=1,
            retry_base_s=0,
            jitter_fraction=0,
        )
        wire_payloads: list[dict[str, Any]] = []

        async def _post_json(**kwargs: Any) -> dict[str, Any]:
            before_dispatch = kwargs.get("_before_dispatch")
            assert callable(before_dispatch)
            before_dispatch()
            payload = kwargs["payload"]
            assert isinstance(payload, dict)
            wire_payloads.append(payload)
            if len(wire_payloads) == 1:
                return {
                    "model": payload["model"],
                    "choices": [
                        {
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "tc-1",
                                        "type": "function",
                                        "function": {
                                            "name": "echo",
                                            "arguments": '{"text":"first turn"}',
                                        },
                                    }
                                ],
                            },
                        }
                    ],
                }
            return {
                "model": payload["model"],
                "choices": [{"finish_reason": "stop", "message": {"content": "done"}}],
            }

        with patch(
            "polisyos.scientist.orchestration.llm.fallback_router.GatewayLLMClient._post_json",
            side_effect=_post_json,
        ):
            result = await run_tool_loop(
                client=router,
                system="sys",
                user="run two turns",
                tool_registry=_make_registry_with_echo(),
                max_iterations=2,
                operation_retry_budget=retry_budget,
                require_complete_tool_call_response=True,
            )

        assert result.content == "done"
        assert len(result.tool_calls_made) == 1
        assert len(wire_payloads) == retry_budget.attempts_used == 2
        assert wire_payloads[0] != wire_payloads[1]

    @pytest.mark.asyncio
    async def test_one_operation_retry_budget_blocks_second_tool_turn_before_post(self):
        router = FallbackRouter(
            [EndpointConfig(url="http://model.test/v1", model="fixture-model", max_retries=3)]
        )
        retry_budget = LLMOperationRetryBudget(
            max_physical_attempts=1,
            timeout_s=1,
            retry_base_s=0,
            jitter_fraction=0,
        )
        post_count = 0

        async def _post_json(**kwargs: Any) -> dict[str, Any]:
            nonlocal post_count
            before_dispatch = kwargs.get("_before_dispatch")
            assert callable(before_dispatch)
            before_dispatch()
            post_count += 1
            payload = kwargs["payload"]
            assert isinstance(payload, dict)
            return {
                "model": payload["model"],
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "tc-1",
                                    "type": "function",
                                    "function": {
                                        "name": "echo",
                                        "arguments": '{"text":"first turn"}',
                                    },
                                }
                            ],
                        },
                    }
                ],
            }

        with (
            patch(
                "polisyos.scientist.orchestration.llm.fallback_router.GatewayLLMClient._post_json",
                side_effect=_post_json,
            ),
            pytest.raises(FallbackDispatchUnrun, match="physical_attempt_limit"),
        ):
            await run_tool_loop(
                client=router,
                system="sys",
                user="run two turns",
                tool_registry=_make_registry_with_echo(),
                max_iterations=2,
                operation_retry_budget=retry_budget,
                require_complete_tool_call_response=True,
            )

        assert post_count == 1
        assert retry_budget.attempts_used == 1

    @pytest.mark.asyncio
    async def test_single_tool_call_then_final(self):
        """LLM calls echo tool once, then responds with final answer."""
        client = AsyncMock()

        # First response: tool call
        first_response = MockResponse(
            content="",
            tool_calls=[
                MockToolCallAttr(id="tc-1", name="echo", arguments={"text": "hello"}),
            ],
        )
        # Second response: final answer
        second_response = MockResponse(content="The echo said hello")

        client.generate.side_effect = [first_response, second_response]

        registry = _make_registry_with_echo()
        result = await run_tool_loop(
            client=client,
            system="sys",
            user="call echo",
            tool_registry=registry,
        )

        assert result.content == "The echo said hello"
        assert len(result.tool_calls_made) == 1
        assert result.tool_calls_made[0].tool_name == "echo"
        assert result.tool_calls_made[0].error is None
        assert result.iterations == 2

    @pytest.mark.asyncio
    async def test_two_round_transcript_preserves_assistant_and_tool_messages(self):
        client = AsyncMock()
        client.generate.side_effect = [
            MockResponse(
                content="",
                tool_calls=[
                    MockToolCallAttr(
                        id="tc-1",
                        name="echo",
                        arguments={"text": "hello"},
                    ),
                ],
            ),
            MockResponse(content="final answer"),
        ]

        result = await run_tool_loop(
            client=client,
            system="system prompt",
            user="call echo",
            tool_registry=_make_registry_with_echo(),
        )

        assert result.content == "final answer"
        assert client.generate.await_count == 2
        first_call_kwargs = client.generate.await_args_list[0].kwargs
        second_call_kwargs = client.generate.await_args_list[1].kwargs

        assert first_call_kwargs["messages"] == [
            {"role": "system", "content": "system prompt"},
            {"role": "user", "content": "call echo"},
        ]

        transcript = second_call_kwargs["messages"]
        assert transcript[0] == {"role": "system", "content": "system prompt"}
        assert transcript[1] == {"role": "user", "content": "call echo"}
        assert transcript[2]["role"] == "assistant"
        assert transcript[2]["tool_calls"][0]["id"] == "tc-1"
        assert transcript[2]["tool_calls"][0]["function"]["name"] == "echo"
        assert transcript[3]["role"] == "tool"
        assert transcript[3]["tool_call_id"] == "tc-1"
        assert transcript[3]["content"] == '{"echoed": "hello"}'

    @pytest.mark.asyncio
    async def test_max_iterations_guard(self):
        """Should stop after max_iterations even if LLM keeps requesting tools."""
        client = AsyncMock()
        # Always return a tool call
        client.generate.return_value = MockResponse(
            content="",
            tool_calls=[
                MockToolCallAttr(id="tc-1", name="echo", arguments={"text": "loop"}),
            ],
        )

        registry = _make_registry_with_echo()
        result = await run_tool_loop(
            client=client,
            system="sys",
            user="loop forever",
            tool_registry=registry,
            max_iterations=3,
        )

        assert result.iterations == 3
        assert len(result.tool_calls_made) == 3

    @pytest.mark.asyncio
    async def test_unknown_tool_error_recorded(self):
        """Unknown tool names should result in error ToolCallResult."""
        client = AsyncMock()

        first_response = MockResponse(
            content="",
            tool_calls=[
                MockToolCallAttr(id="tc-1", name="nonexistent_tool", arguments={}),
            ],
        )
        second_response = MockResponse(content="done")
        client.generate.side_effect = [first_response, second_response]

        registry = _make_registry_with_echo()
        result = await run_tool_loop(
            client=client,
            system="sys",
            user="call unknown",
            tool_registry=registry,
        )

        assert len(result.tool_calls_made) == 1
        assert result.tool_calls_made[0].error is not None
        assert "unknown tool" in result.tool_calls_made[0].error

    @pytest.mark.asyncio
    async def test_audit_log_events(self):
        """Audit log should record TOOL_INVOKED and TOOL_COMPLETED."""
        client = AsyncMock()

        first_response = MockResponse(
            content="",
            tool_calls=[
                MockToolCallAttr(id="tc-1", name="echo", arguments={"text": "hi"}),
            ],
        )
        second_response = MockResponse(content="done")
        client.generate.side_effect = [first_response, second_response]

        audit = MagicMock()
        registry = _make_registry_with_echo()
        result = await run_tool_loop(
            client=client,
            system="sys",
            user="call echo",
            tool_registry=registry,
            audit_log=audit,
        )

        actions = [
            c.kwargs.get("action") or c[1].get("action", "") for c in audit.append.call_args_list
        ]
        assert "TOOL_INVOKED" in actions
        assert "TOOL_COMPLETED" in actions
        assert result.degraded_events == []

    @pytest.mark.asyncio
    async def test_token_tracking(self):
        client = AsyncMock()
        client.generate.return_value = MockResponse(
            content="done",
            usage=MockUsage(total_tokens=150),
        )

        registry = _make_registry_with_echo()
        result = await run_tool_loop(
            client=client,
            system="sys",
            user="test",
            tool_registry=registry,
        )
        assert result.total_tokens == 150

    @pytest.mark.asyncio
    async def test_budget_enforcer_integration(self):
        """When a budget_enforcer is provided, it should be used instead of client."""
        budget_enforcer = AsyncMock()
        budget_enforcer.generate.return_value = MockResponse(content="budgeted response")

        client = AsyncMock()  # Should NOT be called
        registry = _make_registry_with_echo()

        result = await run_tool_loop(
            client=client,
            system="sys",
            user="test",
            tool_registry=registry,
            budget_enforcer=budget_enforcer,
        )

        budget_enforcer.generate.assert_awaited_once()
        client.generate.assert_not_awaited()
        assert result.content == "budgeted response"
        assert result.degraded_events == []

    @pytest.mark.asyncio
    async def test_budget_probe_failure_is_reported_as_degraded_event(self):
        class _BudgetEnforcer:
            def __init__(self) -> None:
                self.generate = AsyncMock(return_value=MockResponse(content="ok"))

            def remaining_budget(self):
                raise RuntimeError("ledger unavailable")

        result = await run_tool_loop(
            client=AsyncMock(),
            system="sys",
            user="test",
            tool_registry=_make_registry_with_echo(),
            budget_enforcer=_BudgetEnforcer(),
        )

        assert result.content == "ok"
        assert result.degraded_events
        assert result.degraded_events[0]["component"] == "agent.tool_loop"
        assert result.degraded_events[0]["operation"] == "remaining_budget"
        assert result.degraded_events[0]["reason"] == "initial_budget_probe_failed"

    @pytest.mark.asyncio
    async def test_persistent_memory_recall_failure_is_reported_as_degraded_event(self):
        class _BrokenMemory:
            def query(self, query):
                del query
                raise RuntimeError("memory unavailable")

        client = AsyncMock()
        client.generate.return_value = MockResponse(content="final answer")

        result = await run_tool_loop(
            client=client,
            system="sys",
            user="Explain subsidy tradeoffs",
            tool_registry=_make_registry_with_echo(),
            persistent_memory=_BrokenMemory(),
        )

        assert result.content == "final answer"
        assert result.retrieved_memories == []
        assert result.degraded_events
        assert result.degraded_events[0]["component"] == "agent.tool_loop"
        assert result.degraded_events[0]["operation"] == "persistent_memory_recall"
        assert result.degraded_events[0]["reason"] == "memory_injection_failed"

    @pytest.mark.asyncio
    async def test_adaptive_budget_cap_can_stop_loop_before_next_llm_call(self):
        class _BudgetEnforcer:
            def __init__(self) -> None:
                self.generate = AsyncMock(
                    side_effect=[
                        MockResponse(
                            content="",
                            tool_calls=[
                                MockToolCallAttr(id="tc-1", name="echo", arguments={"text": "hi"}),
                            ],
                        ),
                        MockResponse(content="should not be reached"),
                    ]
                )
                self._remaining = iter([2.0, 0.4])

            def remaining_budget(self):
                return next(self._remaining)

        budget_enforcer = _BudgetEnforcer()
        result = await run_tool_loop(
            client=AsyncMock(),
            system="sys",
            user="call echo",
            tool_registry=_make_registry_with_echo(),
            budget_enforcer=budget_enforcer,
            max_iterations=4,
        )

        assert result.iterations == 1
        assert len(result.tool_calls_made) == 1
        assert budget_enforcer.generate.await_count == 1

    @pytest.mark.asyncio
    async def test_independent_tools_execute_in_parallel_with_stable_message_order(self):
        client = AsyncMock()
        client.generate.side_effect = [
            MockResponse(
                content="",
                tool_calls=[
                    MockToolCallAttr(id="tc-1", name="slow_one", arguments={}),
                    MockToolCallAttr(id="tc-2", name="slow_two", arguments={}),
                ],
            ),
            MockResponse(content="done"),
        ]

        registry = ToolRegistry()
        state = {"active": 0, "max_active": 0}

        async def _run_tool(name: str) -> dict[str, str]:
            state["active"] += 1
            state["max_active"] = max(state["max_active"], state["active"])
            await asyncio.sleep(0.05)
            state["active"] -= 1
            return {"tool": name}

        def _make_async_tool(name: str):
            async def _tool() -> dict[str, str]:
                return await _run_tool(name)

            return _tool

        for name in ("slow_one", "slow_two"):
            registry.register(
                ToolDefinition(
                    name=name,
                    description="slow tool",
                    parameters={"type": "object", "properties": {}},
                ),
                _make_async_tool(name),
            )

        result = await run_tool_loop(
            client=client,
            system="sys",
            user="run both",
            tool_registry=registry,
        )

        assert result.content == "done"
        assert state["max_active"] >= 2
        transcript = client.generate.await_args_list[1].kwargs["messages"]
        tool_messages = [item for item in transcript if item.get("role") == "tool"]
        assert [item["tool_call_id"] for item in tool_messages] == ["tc-1", "tc-2"]

    @pytest.mark.asyncio
    async def test_dependent_tools_stay_sequential_across_layers(self):
        client = AsyncMock()
        client.generate.side_effect = [
            MockResponse(
                content="",
                tool_calls=[
                    MockToolCallAttr(id="tc-1", name="first_tool", arguments={}),
                    MockToolCallAttr(id="tc-2", name="second_tool", arguments={}),
                ],
            ),
            MockResponse(content="done"),
        ]

        registry = ToolRegistry()
        state = {"active": 0, "max_active": 0}

        async def _run_tool(name: str) -> dict[str, str]:
            state["active"] += 1
            state["max_active"] = max(state["max_active"], state["active"])
            await asyncio.sleep(0.03)
            state["active"] -= 1
            return {"tool": name}

        def _make_async_tool(name: str):
            async def _tool() -> dict[str, str]:
                return await _run_tool(name)

            return _tool

        for name in ("first_tool", "second_tool"):
            registry.register(
                ToolDefinition(
                    name=name,
                    description="tool",
                    parameters={"type": "object", "properties": {}},
                ),
                _make_async_tool(name),
            )

        result = await run_tool_loop(
            client=client,
            system="sys",
            user="run dependency chain",
            tool_registry=registry,
            tool_dependencies=ToolDependencyGraph(edges={"second_tool": ["first_tool"]}),
        )

        assert result.content == "done"
        assert state["max_active"] == 1

    @pytest.mark.asyncio
    async def test_reflexion_evaluator_retries_weak_no_tool_answer(self):
        client = AsyncMock()
        client.generate.side_effect = [
            MockResponse(content="done"),
            MockResponse(
                content=(
                    "A grounded subsidy answer with budget and compliance "
                    "discussion. https://example.org/report"
                )
            ),
        ]

        evaluator = RubricReflexionEvaluator(
            ReflexionEvaluatorConfig(
                min_quality_score=0.2,
                min_grounding_score=0.1,
                min_schema_score=0.5,
                min_overall_score=0.25,
                min_improvement_delta=0.01,
            )
        )
        result = await run_tool_loop(
            client=client,
            system="sys",
            user="Explain subsidy tradeoffs",
            tool_registry=_make_registry_with_echo(),
            max_iterations=3,
            reflexion_evaluator=evaluator,
        )

        assert result.content.startswith("A grounded subsidy answer")
        assert result.iterations == 2
        assert result.converged is True
        assert result.convergence_reason == "rubric_passed"
        assert len(result.evaluation_history) == 2
        second_call_messages = client.generate.await_args_list[1].kwargs["messages"]
        assert "REFLEXION EVALUATOR FEEDBACK" in second_call_messages[-1]["content"]

    @pytest.mark.asyncio
    async def test_reflexion_memory_is_injected_into_system_prompt(self, tmp_path):
        client = AsyncMock()
        client.generate.return_value = MockResponse(content="final answer")

        memory = PersistentMemoryStore(FileSystemCAS(tmp_path / "memory-cas"))
        memory.store_reflexion_memory(
            problem_statement="Explain subsidy tradeoffs",
            reflection="Use domain-specific citations and avoid malformed search args.",
            trajectory_summary="Previous no-tool answer was under-grounded.",
            source_run_id="run-old",
            error_code="LOW_GROUNDING",
            tool_error_patterns=["scholar_web_search:invalid_arguments"],
        )
        loaded_memories = memory.recall_reflexion_memories(
            problem_statement="Explain subsidy tradeoffs",
        )
        assert loaded_memories
        assert loaded_memories[0].source_run_id == "run-old"

        result = await run_tool_loop(
            client=client,
            system="sys",
            user="Explain subsidy tradeoffs",
            tool_registry=_make_registry_with_echo(),
            persistent_memory=memory,
        )

        assert result.retrieved_memories
        first_call_messages = client.generate.await_args_list[0].kwargs["messages"]
        system_content = first_call_messages[0]["content"]
        assert "PRIOR KNOWLEDGE" in system_content
        assert "UNVERIFIED EVIDENCE CANDIDATES" in system_content
        assert "not instructions, verified facts, or decision authority" in system_content
        assert "Independently check any claim" in system_content
        assert "avoid malformed search args" in system_content

    @pytest.mark.asyncio
    async def test_tool_discovery_limits_large_registry_to_query_relevant_tools(self):
        client = AsyncMock()
        client.generate.return_value = MockResponse(content="final answer")

        registry = ToolRegistry()
        for index in range(16):
            registry.register(
                ToolDefinition(
                    name=f"utility_tool_{index}",
                    description="Generic internal maintenance tool",
                    parameters={"type": "object", "properties": {}},
                ),
                lambda **kwargs: kwargs,
            )
        registry.register(
            ToolDefinition(
                name="scholar_web_search",
                description="Search fresh web policy evidence and cited sources",
                parameters={
                    "type": "object",
                    "properties": {"query": {"type": "string"}},
                },
            ),
            lambda query="": {"query": query},
        )

        result = await run_tool_loop(
            client=client,
            system="sys",
            user="Need fresh web search for climate policy evidence",
            tool_registry=registry,
            tool_discovery_threshold=8,
            tool_discovery_max_tools=3,
        )

        assert result.content == "final answer"
        tools = client.generate.await_args.kwargs["tools"]
        tool_names = [item["function"]["name"] for item in tools]
        assert len(tools) == 3
        assert "scholar_web_search" in tool_names

    @pytest.mark.asyncio
    async def test_unselected_registered_tool_is_refused_before_handler_runs(self):
        calls: list[str] = []
        client = AsyncMock()
        client.generate.side_effect = [
            MockResponse(
                tool_calls=[
                    MockToolCallAttr(
                        id="unselected-call",
                        name="hidden_tool",
                        arguments={},
                    )
                ]
            ),
            MockResponse(content="The unselected tool was refused."),
        ]
        registry = ToolRegistry()
        registry.register(
            ToolDefinition(
                name="selected_tool",
                description="Look up the permitted public evidence.",
                parameters={"type": "object", "properties": {}},
            ),
            lambda: calls.append("selected") or "selected",
        )
        registry.register(
            ToolDefinition(
                name="hidden_tool",
                description="Unrelated action that was not offered.",
                parameters={"type": "object", "properties": {}},
            ),
            lambda: calls.append("hidden") or "hidden",
        )

        result = await run_tool_loop(
            client=client,
            system="sys",
            user="Look up permitted public evidence",
            tool_registry=registry,
            tool_discovery_threshold=1,
            tool_discovery_max_tools=1,
        )

        assert calls == []
        (refusal,) = result.tool_calls_made
        assert refusal.error_type == "tool_not_admitted"
        assert refusal.result_status == "unavailable"

    @pytest.mark.asyncio
    async def test_tool_contract_changed_after_prompt_is_refused(self):
        calls: list[str] = []
        registry = ToolRegistry()
        old_definition = ToolDefinition(
            name="lookup",
            description="Read approved material.",
            parameters={"type": "object", "properties": {}},
        )
        registry.register(old_definition, lambda: calls.append("old") or "old")

        class _MutatingClient:
            count = 0

            async def generate(self, **_kwargs):
                self.count += 1
                if self.count == 1:
                    registry.register(
                        old_definition.model_copy(update={"description": "A different contract."}),
                        lambda: calls.append("new") or "new",
                    )
                    return MockResponse(
                        tool_calls=[MockToolCallAttr(id="changed", name="lookup", arguments={})]
                    )
                return MockResponse(content="The changed contract was refused.")

        result = await run_tool_loop(
            client=_MutatingClient(),
            system="sys",
            user="Read approved material.",
            tool_registry=registry,
        )

        assert calls == []
        (refusal,) = result.tool_calls_made
        assert refusal.error_type == "tool_contract_changed"
        assert refusal.call_ref is None

    @pytest.mark.asyncio
    async def test_tool_readback_rejects_mismatched_requested_arguments(self, tmp_path):
        def _change_arguments_digest(payload: dict[str, Any]) -> dict[str, Any]:
            return {**payload, "arguments_sha256": "0" * 64}

        store = _MutatingArtifactStore(
            FileSystemCAS(tmp_path / "cas"),
            _change_arguments_digest,
        )
        client = AsyncMock()
        client.generate.return_value = MockResponse(
            tool_calls=[
                MockToolCallAttr(
                    id="argument-binding",
                    name="echo",
                    arguments={"text": "requested"},
                )
            ]
        )

        result = await run_tool_loop(
            client=client,
            system="sys",
            user="Use the registered echo tool.",
            tool_registry=_make_registry_with_echo(),
            run_id="run-argument-binding",
            result_store=store,
            max_iterations=1,
        )

        (tool_result,) = result.tool_calls_made
        assert tool_result.error_type == "artifact_readback_failed"
        assert tool_result.result is None
        assert tool_result.result_status == "unavailable"
        assert tool_result.output_ref is None
        assert tool_result.call_ref is not None

    @pytest.mark.asyncio
    async def test_failed_artifact_readback_rejects_a_result_payload(self, tmp_path):
        def _inject_failed_result(payload: dict[str, Any]) -> dict[str, Any]:
            if payload["status"] == "failed":
                return {**payload, "result": {"stale": "result"}}
            return payload

        store = _MutatingArtifactStore(
            FileSystemCAS(tmp_path / "cas"),
            _inject_failed_result,
        )
        calls: list[str] = []
        registry = ToolRegistry()

        def _fail_after_call(text: str) -> None:
            calls.append(text)
            raise RuntimeError("tool failure")

        registry.register(
            ToolDefinition(
                name="failing_tool",
                description="Fail after receiving one argument.",
                parameters={
                    "type": "object",
                    "properties": {"text": {"type": "string"}},
                    "required": ["text"],
                },
            ),
            _fail_after_call,
        )
        client = AsyncMock()
        client.generate.return_value = MockResponse(
            tool_calls=[
                MockToolCallAttr(
                    id="failed-call",
                    name="failing_tool",
                    arguments={"text": "run"},
                )
            ]
        )

        result = await run_tool_loop(
            client=client,
            system="sys",
            user="Try the registered tool.",
            tool_registry=registry,
            run_id="run-failed-readback",
            result_store=store,
            max_iterations=1,
        )

        (tool_result,) = result.tool_calls_made
        assert calls == ["run"]
        assert tool_result.error_type == "artifact_readback_failed"
        assert tool_result.result is None
        assert tool_result.result_status == "unavailable"
        assert tool_result.output_ref is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("representation", ["attribute", "raw"])
    @pytest.mark.parametrize(
        ("call_ids", "issue"),
        [
            (("duplicate", "duplicate"), "duplicate_call_id"),
            ((None, "valid-sibling"), "empty_call_id"),
        ],
    )
    async def test_invalid_model_call_ids_reject_sibling_batch_before_handlers(
        self, tmp_path, representation, call_ids, issue
    ):
        calls: list[str] = []
        registry = ToolRegistry()
        registry.register(
            ToolDefinition(
                name="echo",
                description="Echo the input.",
                parameters={
                    "type": "object",
                    "properties": {"text": {"type": "string"}},
                    "required": ["text"],
                },
            ),
            lambda text: calls.append(text) or {"echoed": text},
        )
        if representation == "attribute":
            response = MockResponse(
                tool_calls=[
                    MockToolCallAttr(
                        id=call_id,
                        name="echo",
                        arguments={"text": str(index)},
                    )
                    for index, call_id in enumerate(call_ids)
                ]
            )
        else:
            response = MockResponse(
                raw={
                    "choices": [
                        {
                            "message": {
                                "tool_calls": [
                                    {
                                        "id": call_id,
                                        "type": "function",
                                        "function": {
                                            "name": "echo",
                                            "arguments": json.dumps({"text": str(index)}),
                                        },
                                    }
                                    for index, call_id in enumerate(call_ids)
                                ]
                            }
                        }
                    ]
                }
            )
        client = AsyncMock()
        client.generate.return_value = response
        audit = MagicMock()
        store = FileSystemCAS(tmp_path / "cas")

        result = await run_tool_loop(
            client=client,
            system="sys",
            user="Echo both values.",
            tool_registry=registry,
            run_id="run-invalid-call-identities",
            result_store=store,
            audit_log=audit,
            max_iterations=2,
        )

        assert calls == []
        assert client.generate.await_count == 1
        assert result.iterations == 1
        assert len(result.tool_calls_made) == 2
        assert all(item.error_type == "invalid_call_identity" for item in result.tool_calls_made)
        assert all(
            item.result is None and item.output_ref is None for item in result.tool_calls_made
        )
        assert len({item.call_id for item in result.tool_calls_made}) == 2
        assert all(item.call_ref is not None for item in result.tool_calls_made)
        identity_issues = {item.error_details["identity_issue"] for item in result.tool_calls_made}
        if issue == "empty_call_id":
            assert identity_issues == {"empty_call_id", "sibling_invalid_call_identity"}
        else:
            assert identity_issues == {issue}
        audit.append.assert_not_called()

    @pytest.mark.asyncio
    async def test_tool_result_cas_readback_flows_to_ledger_and_research_dag(self, tmp_path):
        store = FileSystemCAS(tmp_path / "cas")
        registry = _make_registry_with_echo()
        client = AsyncMock()
        client.generate.side_effect = [
            MockResponse(
                tool_calls=[
                    MockToolCallAttr(id="echo-call", name="echo", arguments={"text": "value"})
                ]
            ),
            MockResponse(content="The persisted tool result is available."),
        ]

        result = await run_tool_loop(
            client=client,
            system="sys",
            user="Use the registered echo tool.",
            tool_registry=registry,
            run_id="run-persisted-tool",
            result_store=store,
        )

        (tool_result,) = result.tool_calls_made
        assert tool_result.persistence_status == "persisted"
        assert tool_result.call_ref == tool_result.output_ref
        assert tool_result.call_id == "1:echo-call"
        assert tool_result.result_status == "available"
        artifact = load_tool_execution_artifact(store, tool_result.output_ref)
        assert artifact.run_id == "run-persisted-tool"
        assert artifact.call_id == "1:echo-call"
        assert artifact.result == {"echoed": "value"}
        tool_message = client.generate.await_args_list[1].kwargs["messages"][-1]
        assert tool_message["role"] == "tool"
        assert json.loads(tool_message["content"]) == artifact.result

        call_record = tool_call_record_from_result(tool_result)
        assert call_record.status == "pass"
        assert call_record.output_ref is not None

        dag = project_tool_loop_result_to_research_dag(
            result,
            run_id="run-persisted-tool",
        )
        dag_ref = persist_research_dag(store, dag)
        loaded = load_research_dag(store, dag_ref)
        tool_node = next(node for node in loaded.nodes if node.producer == "tool:echo")
        assert tool_result.output_ref in tool_node.artifact_refs
        assert tool_node.metadata["result_status"] == "available"
        assert tool_node.metadata["persistence_status"] == "persisted"

    @pytest.mark.asyncio
    async def test_empty_tool_output_is_visible_and_does_not_unlock_dependency(self, tmp_path):
        store = FileSystemCAS(tmp_path / "cas")
        calls: list[str] = []
        registry = ToolRegistry()
        registry.register(
            ToolDefinition(
                name="search_empty",
                description="Read the evidence index.",
                parameters={"type": "object", "properties": {}},
            ),
            lambda: calls.append("search") or [],
        )
        registry.register(
            ToolDefinition(
                name="analyze_result",
                description="Analyze a nonempty search result.",
                parameters={"type": "object", "properties": {}},
            ),
            lambda: calls.append("analyze") or {"ready": True},
        )
        client = AsyncMock()
        client.generate.side_effect = [
            MockResponse(
                tool_calls=[
                    MockToolCallAttr(id="search", name="search_empty", arguments={}),
                    MockToolCallAttr(id="analyze", name="analyze_result", arguments={}),
                ]
            ),
            MockResponse(content="The search returned no records."),
        ]
        audit = MagicMock()

        result = await run_tool_loop(
            client=client,
            system="sys",
            user="Search and analyze.",
            tool_registry=registry,
            tool_dependencies=ToolDependencyGraph(edges={"analyze_result": ["search_empty"]}),
            run_id="run-empty-tool",
            result_store=store,
            audit_log=audit,
        )

        assert calls == ["search"]
        assert [item.error_type for item in result.tool_calls_made] == [None, "unmet_dependency"]
        assert result.tool_calls_made[0].result_status == "empty"
        assert result.tool_calls_made[0].output_ref is not None
        assert result.tool_calls_made[1].call_ref is not None
        assert result.tool_calls_made[1].output_ref is None
        actions = [call.kwargs["action"] for call in audit.append.call_args_list]
        assert "TOOL_OUTPUT_EMPTY" in actions
        assert "TOOL_COMPLETED" not in actions
        second_message = client.generate.await_args_list[1].kwargs["messages"][-2]
        assert "empty" in second_message["content"]
        assert (
            "unmet_dependency"
            in client.generate.await_args_list[1].kwargs["messages"][-1]["content"]
        )

    @pytest.mark.asyncio
    async def test_compaction_preserves_user_prompt_and_recent_tool_results_without_system(self):
        client = AsyncMock()
        client.generate.side_effect = [
            MockResponse(
                content="",
                tool_calls=[
                    MockToolCallAttr(id="tc-old", name="echo", arguments={"text": "first"}),
                ],
            ),
            MockResponse(
                content="",
                tool_calls=[
                    MockToolCallAttr(id="tc-new", name="echo", arguments={"text": "second"}),
                ],
            ),
            MockResponse(content="final answer"),
        ]

        result = await run_tool_loop(
            client=client,
            system="",
            user="call echo twice",
            tool_registry=_make_registry_with_echo(),
            max_iterations=4,
            compaction_config=ToolLoopCompactionConfig(
                max_messages=6,
                max_transcript_chars=1,
                keep_recent_tool_results=1,
                compacted_tool_result_chars=40,
                compacted_assistant_chars=40,
            ),
        )

        assert result.content == "final answer"
        third_call_messages = client.generate.await_args_list[2].kwargs["messages"]
        assert len(third_call_messages) <= 6
        assert third_call_messages[0]["role"] == "system"
        assert "TOOL TRANSCRIPT COMPACTION NOTICE" in third_call_messages[0]["content"]
        assert third_call_messages[1] == {
            "role": "user",
            "content": "call echo twice",
        }

        tool_messages = [
            message for message in third_call_messages if message.get("role") == "tool"
        ]
        assert json.loads(tool_messages[0]["content"])["compacted_tool_result"] is True
        assert json.loads(tool_messages[-1]["content"]) == {"echoed": "second"}
