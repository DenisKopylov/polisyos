"""Tests for SSE streaming parser."""

from __future__ import annotations

import json

import pytest

from polisyos.scientist.orchestration.llm.streaming import (
    StreamAccumulator,
    StreamChunk,
    StreamToolCallDelta,
    parse_sse_stream,
)


def _make_sse_lines(*payloads: dict | str, include_done: bool = True) -> bytes:
    """Build raw SSE bytes from payload dicts or raw strings."""
    lines: list[str] = []
    for p in payloads:
        if isinstance(p, dict):
            lines.append(f"data: {json.dumps(p)}")
        else:
            lines.append(p)
    if include_done:
        lines.append("data: [DONE]")
    return "\n".join(lines).encode("utf-8")


class _FakeResponse:
    """Fake aiohttp response with an async content iterator."""

    def __init__(self, raw: bytes, *, chunks: list[bytes] | None = None) -> None:
        self._raw = raw
        self._chunks = chunks or [raw]

    @property
    def content(self):
        parent = self

        class _Content:
            async def iter_chunks(self):
                for index, chunk in enumerate(parent._chunks):
                    yield chunk, index == len(parent._chunks) - 1

        return _Content()


@pytest.mark.asyncio
async def test_parse_basic_content():
    payload = {
        "choices": [{"delta": {"content": "Hello"}, "finish_reason": None}],
    }
    resp = _FakeResponse(_make_sse_lines(payload))
    chunks = [c async for c in parse_sse_stream(resp)]
    assert len(chunks) == 2
    assert chunks[0].delta_content == "Hello"
    assert chunks[0].finish_reason is None
    assert chunks[-1].stream_terminal is True


@pytest.mark.asyncio
async def test_parse_multiple_chunks():
    p1 = {"choices": [{"delta": {"content": "Hel"}, "finish_reason": None}]}
    p2 = {"choices": [{"delta": {"content": "lo"}, "finish_reason": None}]}
    p3 = {"choices": [{"delta": {}, "finish_reason": "stop"}]}
    resp = _FakeResponse(_make_sse_lines(p1, p2, p3))
    chunks = [c async for c in parse_sse_stream(resp)]
    assert len(chunks) == 4
    assert chunks[0].delta_content == "Hel"
    assert chunks[1].delta_content == "lo"
    assert chunks[2].finish_reason == "stop"
    assert chunks[3].stream_terminal is True


@pytest.mark.asyncio
async def test_parse_error_midstream():
    """Malformed JSON lines surface a degraded parsing envelope."""
    good = {"choices": [{"delta": {"content": "ok"}, "finish_reason": None}]}
    raw = f"data: {json.dumps(good)}\ndata: {{broken json\ndata: [DONE]\n".encode()
    resp = _FakeResponse.__new__(_FakeResponse)
    resp._raw = raw
    resp._chunks = [raw]
    chunks = [c async for c in parse_sse_stream(resp)]
    assert len(chunks) == 3
    assert chunks[0].delta_content == "ok"
    assert chunks[1].error_envelope is not None
    assert chunks[1].error_envelope["reason"] == "json_decode_error"
    assert chunks[2].stream_terminal is True


@pytest.mark.asyncio
async def test_parse_empty_stream():
    resp = _FakeResponse(b"data: [DONE]\n")
    chunks = [c async for c in parse_sse_stream(resp)]
    assert len(chunks) == 1
    assert chunks[0].stream_terminal is True


@pytest.mark.asyncio
async def test_parse_tool_calls():
    payload = {
        "choices": [
            {
                "delta": {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "tc_1",
                            "function": {"name": "search", "arguments": '{"q": "test"}'},
                        }
                    ],
                },
                "finish_reason": None,
            }
        ],
    }
    resp = _FakeResponse(_make_sse_lines(payload))
    chunks = [c async for c in parse_sse_stream(resp)]
    assert len(chunks) == 2
    assert chunks[0].tool_call_name == "search"
    assert chunks[0].tool_call_id == "tc_1"
    assert len(chunks[0].tool_call_deltas) == 1
    assert chunks[1].stream_terminal is True


@pytest.mark.asyncio
async def test_parse_usage_accumulation():
    p1 = {"choices": [{"delta": {"content": "a"}, "finish_reason": None}]}
    p_usage = {"usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}
    resp = _FakeResponse(_make_sse_lines(p1, p_usage))
    chunks = [c async for c in parse_sse_stream(resp)]
    assert len(chunks) == 3
    assert chunks[1].usage_delta is not None
    assert chunks[1].usage_delta["total_tokens"] == 15
    assert chunks[2].stream_terminal is True


def test_stream_accumulator():
    acc = StreamAccumulator()
    acc.feed(StreamChunk(delta_content="Hello "))
    acc.feed(StreamChunk(delta_content="world"))
    acc.feed(StreamChunk(finish_reason="stop"))
    acc.feed(
        StreamChunk(usage_delta={"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8})
    )
    assert acc.content == "Hello world"
    assert acc.finish_reason == "stop"
    assert acc.total_tokens == 8


@pytest.mark.asyncio
async def test_accumulates_fragmented_tool_calls_by_index_and_usage():
    first = {
        "choices": [
            {
                "delta": {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_lookup",
                            "function": {"name": "look", "arguments": '{"q":'},
                        },
                        {
                            "index": 1,
                            "id": "call_score",
                            "function": {"name": "score", "arguments": '{"n":'},
                        },
                    ]
                },
                "finish_reason": None,
            }
        ]
    }
    second = {
        "choices": [
            {
                "delta": {
                    "tool_calls": [
                        {"index": 1, "function": {"arguments": "7}"}},
                        {"index": 0, "function": {"name": "up", "arguments": '"jobs"}'}},
                    ]
                },
                "finish_reason": None,
            }
        ]
    }
    finished = {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}
    usage = {"usage": {"prompt_tokens": 19, "completion_tokens": 11, "total_tokens": 30}}
    response = _FakeResponse(_make_sse_lines(first, second, finished, usage))

    chunks = [chunk async for chunk in parse_sse_stream(response)]
    accumulator = StreamAccumulator()
    for chunk in chunks:
        accumulator.feed(chunk)

    calls = accumulator.completed_tool_calls
    assert calls is not None
    assert [call.index for call in calls] == [0, 1]
    assert [(call.id, call.name, call.arguments) for call in calls] == [
        ("call_lookup", "lookup", {"q": "jobs"}),
        ("call_score", "score", {"n": 7}),
    ]
    assert accumulator.prompt_tokens == 19
    assert accumulator.completion_tokens == 11
    assert accumulator.total_tokens == 30
    assert accumulator.is_complete is True


@pytest.mark.asyncio
async def test_incomplete_tool_call_at_eof_is_not_dispatchable():
    payload = {
        "choices": [
            {
                "delta": {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_partial",
                            "function": {"name": "lookup", "arguments": '{"q":"lost"'},
                        }
                    ]
                },
                "finish_reason": "tool_calls",
            }
        ]
    }
    response = _FakeResponse(_make_sse_lines(payload, include_done=False))
    chunks = [chunk async for chunk in parse_sse_stream(response)]
    accumulator = StreamAccumulator()
    for chunk in chunks:
        accumulator.feed(chunk)

    assert accumulator.completed_tool_calls is None
    assert "terminal_event_missing" in accumulator.tool_call_limitations
    assert any(item.startswith("stream_interrupted:") for item in accumulator.tool_call_limitations)


@pytest.mark.asyncio
async def test_malformed_tool_arguments_are_rejected_after_terminal_event():
    payload = {
        "choices": [
            {
                "delta": {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_bad_json",
                            "function": {"name": "lookup", "arguments": '{"q":'},
                        }
                    ]
                },
                "finish_reason": "tool_calls",
            }
        ]
    }
    response = _FakeResponse(_make_sse_lines(payload))
    accumulator = StreamAccumulator()
    for chunk in [chunk async for chunk in parse_sse_stream(response)]:
        accumulator.feed(chunk)

    assert accumulator.completed_tool_calls is None
    assert "tool_call_arguments_invalid_json:0" in accumulator.tool_call_limitations


def test_cancelled_or_ambiguous_tool_call_is_not_dispatchable():
    accumulator = StreamAccumulator()
    accumulator.feed(
        StreamChunk(
            tool_call_deltas=(
                StreamToolCallDelta(
                    index=0,
                    id="same_id",
                    name="lookup",
                    arguments='{"q":"one"}',
                ),
                StreamToolCallDelta(
                    index=1,
                    id="same_id",
                    name="lookup",
                    arguments='{"q":"two"}',
                ),
            ),
            finish_reason="tool_calls",
        )
    )
    accumulator.mark_interrupted("cancelled")
    accumulator.feed(StreamChunk(stream_terminal=True))

    assert accumulator.completed_tool_calls is None
    assert "tool_call_id_ambiguous:same_id" in accumulator.tool_call_limitations
    assert "stream_interrupted:cancelled" in accumulator.tool_call_limitations


@pytest.mark.asyncio
async def test_multiple_choice_stream_is_reported_as_ambiguous():
    payload = {
        "choices": [
            {"delta": {"tool_calls": []}, "finish_reason": None},
            {"delta": {"content": "other"}, "finish_reason": None},
        ]
    }
    response = _FakeResponse(_make_sse_lines(payload))
    accumulator = StreamAccumulator()
    for chunk in [chunk async for chunk in parse_sse_stream(response)]:
        accumulator.feed(chunk)

    assert accumulator.completed_tool_calls is None
    assert "stream_parse_error:ambiguous_choice_count" in accumulator.tool_call_limitations


@pytest.mark.asyncio
async def test_invalid_utf8_is_reported_and_never_replaced_with_text():
    raw = b'data: {"choices":[{"delta":{"content":"safe"},"finish_reason":"stop"}]}\n'
    response = _FakeResponse(
        raw + b"data: \xff\n" + b"data: [DONE]\n",
        chunks=[raw[:13], raw[13:] + b"data: \xff\n", b"data: [DONE]\n"],
    )

    chunks = [chunk async for chunk in parse_sse_stream(response)]
    accumulator = StreamAccumulator()
    for chunk in chunks:
        accumulator.feed(chunk)

    assert any(
        chunk.error_envelope is not None and chunk.error_envelope.get("reason") == "invalid_utf8"
        for chunk in chunks
    )
    result = accumulator.to_result()
    assert result.content == "safe"
    assert result.verified_complete is False
    assert result.completed_tool_calls is None


@pytest.mark.asyncio
async def test_duplicate_usage_frames_withhold_complete_tool_calls():
    call = {
        "choices": [
            {
                "delta": {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_once",
                            "function": {"name": "lookup", "arguments": '{"q":"x"}'},
                        }
                    ]
                },
                "finish_reason": "tool_calls",
            }
        ]
    }
    usage = {"usage": {"prompt_tokens": 8, "completion_tokens": 4, "total_tokens": 12}}
    response = _FakeResponse(_make_sse_lines(call, usage, usage))

    accumulator = StreamAccumulator()
    for chunk in [chunk async for chunk in parse_sse_stream(response)]:
        accumulator.feed(chunk)

    result = accumulator.to_result()
    assert "duplicate_usage" in result.limitations
    assert result.verified_complete is False
    assert result.completed_tool_calls is None


@pytest.mark.asyncio
async def test_duplicate_usage_in_one_payload_is_rejected():
    payload = {
        "choices": [
            {
                "delta": {"content": "answer"},
                "finish_reason": "stop",
                "usage": {"prompt_tokens": 1},
            }
        ],
        "usage": {"prompt_tokens": 1},
    }
    chunks = [chunk async for chunk in parse_sse_stream(_FakeResponse(_make_sse_lines(payload)))]

    assert chunks[0].error_envelope is not None
    assert chunks[0].error_envelope["reason"] == "usage_duplicated_in_payload"


@pytest.mark.asyncio
async def test_duplicate_usage_json_key_is_rejected():
    raw = (
        b'data: {"choices":[],"usage":{"prompt_tokens":1},'
        b'"usage":{"prompt_tokens":2}}\ndata: [DONE]\n'
    )
    chunks = [chunk async for chunk in parse_sse_stream(_FakeResponse(raw))]

    assert chunks[0].error_envelope is not None
    assert chunks[0].error_envelope["reason"] == "duplicate_json_key"


@pytest.mark.asyncio
async def test_duplicate_tool_argument_keys_are_rejected():
    payload = {
        "choices": [
            {
                "delta": {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_duplicate_arg",
                            "function": {
                                "name": "lookup",
                                "arguments": '{"q":"first","q":"second"}',
                            },
                        }
                    ]
                },
                "finish_reason": "tool_calls",
            }
        ]
    }
    accumulator = StreamAccumulator()
    for chunk in [
        chunk async for chunk in parse_sse_stream(_FakeResponse(_make_sse_lines(payload)))
    ]:
        accumulator.feed(chunk)

    assert accumulator.completed_tool_calls is None
    assert "tool_call_arguments_invalid_json:0" in accumulator.tool_call_limitations


@pytest.mark.asyncio
async def test_response_model_mismatch_withholds_complete_tool_calls():
    payload = {
        "model": "different-model",
        "choices": [
            {
                "delta": {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_wrong_model",
                            "function": {"name": "lookup", "arguments": '{"q":"x"}'},
                        }
                    ]
                },
                "finish_reason": "tool_calls",
            }
        ],
    }
    accumulator = StreamAccumulator(expected_model="selected-model")
    for chunk in [
        chunk async for chunk in parse_sse_stream(_FakeResponse(_make_sse_lines(payload)))
    ]:
        accumulator.feed(chunk)

    assert accumulator.completed_tool_calls is None
    assert "response_model_mismatch" in accumulator.tool_call_limitations


@pytest.mark.asyncio
async def test_duplicate_tool_indexes_in_one_payload_are_rejected():
    payload = {
        "choices": [
            {
                "delta": {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_a",
                            "function": {"name": "lookup", "arguments": '{"q":"a"}'},
                        },
                        {
                            "index": 0,
                            "id": "call_b",
                            "function": {"name": "lookup", "arguments": '{"q":"b"}'},
                        },
                    ]
                },
                "finish_reason": "tool_calls",
            }
        ]
    }
    chunks = [chunk async for chunk in parse_sse_stream(_FakeResponse(_make_sse_lines(payload)))]
    accumulator = StreamAccumulator()
    for chunk in chunks:
        accumulator.feed(chunk)

    assert accumulator.completed_tool_calls is None
    assert "stream_parse_error:tool_call_index_duplicated_in_payload" in (
        accumulator.tool_call_limitations
    )
