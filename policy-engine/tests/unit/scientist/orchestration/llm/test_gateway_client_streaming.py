"""Exercise selected streaming dispatch against a real local HTTP gateway."""

from __future__ import annotations

import hashlib
from contextlib import contextmanager
from decimal import Decimal
from typing import Any

import pytest
from aiohttp import web

from polisyos.core.artifacts import ArtifactGovernanceInfo, FileSystemCAS, PutOptions, SchemaInfo
from polisyos.core.contracts import SelectedArtifactRef
from polisyos.core.llm import LLMProducerOperationBinding, LLMSettlementOwnershipError
from polisyos.scientist.orchestration.engine.budget import BudgetLimit, BudgetState
from polisyos.scientist.orchestration.engine.budget_ledger import FileBudgetLedger
from polisyos.scientist.orchestration.llm.dispatch_budget import (
    GatewayRouteBudget,
    GatewayRouteTariff,
)
from polisyos.scientist.orchestration.llm.fallback_router import GatewayDispatch
from polisyos.scientist.orchestration.llm.gateway_client import GatewayLLMClient
from polisyos.scientist.orchestration.llm.prepared_request import freeze_wire_object

_ACCOUNT = "run:local-stream"
_MODEL = "local-stream-fixture"


def _selected_ref(cas: FileSystemCAS, *, kind: str, value: str) -> SelectedArtifactRef:
    ref = cas.put_json(
        {"value": value},
        PutOptions(
            kind=kind,
            media_type="application/json",
            schema=SchemaInfo(name=kind, version="1"),
            governance=ArtifactGovernanceInfo(classification="restricted"),
        ),
        return_selected_profile=True,
    )
    return SelectedArtifactRef.model_validate(ref, from_attributes=True)


def _operation_binding(
    cas: FileSystemCAS,
    *,
    input_sha256: str | None = None,
) -> LLMProducerOperationBinding:
    return LLMProducerOperationBinding(
        operation_ref=_selected_ref(cas, kind="test.stream.operation", value="local"),
        input_refs=(_selected_ref(cas, kind="test.stream.input", value="prompt"),),
        input_sha256=input_sha256 or f"sha256:{hashlib.sha256(b'local-stream-input').hexdigest()}",
        result_schema_ref=_selected_ref(cas, kind="test.stream.schema", value="tool-result"),
        consumer_ref=_selected_ref(cas, kind="test.stream.consumer", value="local-test"),
        permission_ref=_selected_ref(cas, kind="test.stream.permission", value="selected"),
        profile_id="local-stream",
        profile_fingerprint=f"sha256:{'a' * 64}",
        endpoint_fingerprint=f"sha256:{'b' * 64}",
        operation_id="local-stream-operation-1",
        spend_identity=_ACCOUNT,
    )


async def _serve(handler: Any) -> tuple[web.AppRunner, str]:
    app = web.Application()
    app.router.add_post("/chat/completions", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    server = site._server
    assert server is not None and server.sockets
    port = server.sockets[0].getsockname()[1]
    return runner, f"http://127.0.0.1:{port}"


def _budget(
    *,
    ledger: FileBudgetLedger,
    cas: FileSystemCAS,
    route: str,
    binding: LLMProducerOperationBinding,
) -> GatewayRouteBudget:
    tariff = GatewayRouteTariff(
        tariff_id="fixture:local-stream-v1",
        provider_route=route,
        model=_MODEL,
        provider_receipt_public_key=None,
        max_charge_usd=Decimal("0.01"),
        max_request_bytes=8_192,
        max_completion_tokens=32,
        max_timeout_s=10,
        tools_allowed=True,
        response_format_allowed=False,
    )
    return GatewayRouteBudget(
        ledger=ledger,
        cas=cas,
        tariff=tariff,
        budget_key=_ACCOUNT,
        attempt_number=1,
        operation_binding=binding,
    )


def _dispatch_fence(binding: LLMProducerOperationBinding, trace: list[GatewayDispatch]):
    @contextmanager
    def fence() -> None:
        if not trace or trace[-1].operation_binding != binding:
            raise LLMSettlementOwnershipError("test_stream_operation_fence_mismatch")
        yield

    def admit(dispatch: GatewayDispatch):
        assert dispatch.operation_binding == binding
        trace.append(dispatch)
        return fence()

    return admit


@pytest.mark.asyncio
async def test_local_stream_accumulates_calls_only_after_terminal_and_keeps_unknown_hold(
    tmp_path,
) -> None:
    received: list[dict[str, Any]] = []
    frames = [
        b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_a","function":{"name":"look","arguments":"{\\"q\\":"}}]},"finish_reason":null}]}\n',
        b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"name":"up","arguments":"\\"local\\"}"}}]},"finish_reason":null}]}\n',
        b'data: {"choices":[{"delta":{},"finish_reason":"tool_calls"}]}\n',
        b'data: {"usage":{"prompt_tokens":8,"completion_tokens":4,"total_tokens":12}}\n',
        b"data: [DONE]\n",
    ]

    async def handler(request: web.Request) -> web.StreamResponse:
        received.append(await request.json())
        response = web.StreamResponse(
            status=200,
            headers={"Content-Type": "text/event-stream; charset=utf-8"},
        )
        await response.prepare(request)
        for frame in frames:
            for part in (frame[:7], frame[7:]):
                await response.write(part)
        await response.write_eof()
        return response

    runner, route = await _serve(handler)
    cas = FileSystemCAS(tmp_path / "cas")
    client = GatewayLLMClient(base_url=route, api_key="", model=_MODEL, timeout_s=5, max_retries=0)
    request_tools = [{"type": "function", "function": {"name": "lookup"}}]
    request_payload = client.completion_request_payload(
        user="find one local fact",
        tools=request_tools,
        stream=True,
        max_tokens=32,
    )
    input_digest = hashlib.sha256(freeze_wire_object(request_payload)).hexdigest()
    ledger = FileBudgetLedger(tmp_path / "budget.json")
    ledger.load_or_bootstrap(
        BudgetState(limits={_ACCOUNT: BudgetLimit(key=_ACCOUNT, max_usd=Decimal("0.05"))})
    )
    binding = _operation_binding(cas, input_sha256=f"sha256:{input_digest}")
    budget = _budget(ledger=ledger, cas=cas, route=route, binding=binding)
    trace: list[GatewayDispatch] = []

    try:
        chunks = [
            chunk
            async for chunk in client.generate_stream(
                user="find one local fact",
                tools=request_tools,
                max_tokens=32,
                operation_binding=binding,
                route_budget=budget,
                dispatch_admission=_dispatch_fence(binding, trace),
            )
        ]
    finally:
        await client.aclose()
        await runner.cleanup()

    assert len(received) == 1
    assert received[0]["stream"] is True
    assert trace and trace[0].payload_sha256
    assert all(not chunk.tool_call_deltas for chunk in chunks)
    result = chunks[-1].final_result
    assert result is not None and result.verified_complete is True
    assert result.completed_tool_calls is not None
    assert [(call.id, call.name, call.arguments) for call in result.completed_tool_calls] == [
        ("call_a", "lookup", {"q": "local"})
    ]
    record = budget.read_admitted(trace[0].attempt_id, trace[0].payload_sha256)
    assert record.status == "unknown"
    assert record.reserved_amount == Decimal("0.01")
    assert record.actual_amount is None


@pytest.mark.asyncio
async def test_local_stream_refuses_redirect_without_forwarding_selected_request(tmp_path) -> None:
    forwarded: list[bool] = []

    async def target_handler(_request: web.Request) -> web.Response:
        forwarded.append(True)
        return web.Response(status=200, text="unexpected")

    target_runner, target = await _serve(target_handler)

    async def redirect_handler(_request: web.Request) -> web.Response:
        return web.Response(status=302, headers={"Location": f"{target}/chat/completions"})

    redirect_runner, route = await _serve(redirect_handler)
    cas = FileSystemCAS(tmp_path / "cas")
    client = GatewayLLMClient(base_url=route, api_key="", model=_MODEL, timeout_s=5, max_retries=0)
    request_payload = client.completion_request_payload(
        user="redirect must be refused",
        stream=True,
        max_tokens=32,
    )
    input_digest = hashlib.sha256(freeze_wire_object(request_payload)).hexdigest()
    ledger = FileBudgetLedger(tmp_path / "budget.json")
    ledger.load_or_bootstrap(
        BudgetState(limits={_ACCOUNT: BudgetLimit(key=_ACCOUNT, max_usd=Decimal("0.05"))})
    )
    binding = _operation_binding(cas, input_sha256=f"sha256:{input_digest}")
    budget = _budget(ledger=ledger, cas=cas, route=route, binding=binding)
    trace: list[GatewayDispatch] = []

    try:
        with pytest.raises(RuntimeError, match=r"Gateway stream request failed \(302\)"):
            _ = [
                chunk
                async for chunk in client.generate_stream(
                    user="redirect must be refused",
                    max_tokens=32,
                    operation_binding=binding,
                    route_budget=budget,
                    dispatch_admission=_dispatch_fence(binding, trace),
                )
            ]
    finally:
        await client.aclose()
        await redirect_runner.cleanup()
        await target_runner.cleanup()

    assert len(trace) == 1
    assert forwarded == []
    record = budget.read_admitted(trace[0].attempt_id, trace[0].payload_sha256)
    assert record.status == "unknown"
    assert record.reserved_amount == Decimal("0.01")


@pytest.mark.asyncio
async def test_local_stream_requires_budget_operation_and_live_fence_before_network(
    tmp_path, monkeypatch
) -> None:
    calls: list[bool] = []
    client = GatewayLLMClient(base_url="http://127.0.0.1:1", api_key="", model=_MODEL)
    cas = FileSystemCAS(tmp_path / "cas")
    ledger = FileBudgetLedger(tmp_path / "budget.json")
    ledger.load_or_bootstrap(
        BudgetState(limits={_ACCOUNT: BudgetLimit(key=_ACCOUNT, max_usd=Decimal("0.05"))})
    )
    payload = client.completion_request_payload(user="blocked", stream=True, max_tokens=32)
    input_digest = hashlib.sha256(freeze_wire_object(payload)).hexdigest()
    binding = _operation_binding(cas, input_sha256=f"sha256:{input_digest}")
    budget = _budget(
        ledger=ledger,
        cas=cas,
        route="http://127.0.0.1:1",
        binding=binding,
    )

    async def must_not_open_session(_timeout: float):
        calls.append(True)
        raise AssertionError("unadmitted stream reached transport")

    monkeypatch.setattr(client, "_ensure_session", must_not_open_session)
    with pytest.raises(
        LLMSettlementOwnershipError, match="gateway_stream_operation_binding_required"
    ):
        _ = [chunk async for chunk in client.generate_stream(user="blocked", max_tokens=32)]
    with pytest.raises(
        LLMSettlementOwnershipError, match="gateway_stream_route_budget_scope_mismatch"
    ):
        _ = [
            chunk
            async for chunk in client.generate_stream(
                user="blocked",
                max_tokens=32,
                operation_binding=binding,
                dispatch_admission=_dispatch_fence(binding, []),
            )
        ]
    with pytest.raises(
        LLMSettlementOwnershipError,
        match="gateway_stream_dispatch_admission_required",
    ):
        _ = [
            chunk
            async for chunk in client.generate_stream(
                user="blocked",
                max_tokens=32,
                operation_binding=binding,
                route_budget=budget,
            )
        ]
    assert calls == []

    body_calls: list[bool] = []

    class _Session:
        async def post(self, *_args: Any, **_kwargs: Any) -> None:
            body_calls.append(True)
            raise AssertionError("no-op admission reached request body")

    async def open_session(_timeout: float) -> _Session:
        return _Session()

    monkeypatch.setattr(client, "_ensure_session", open_session)

    with pytest.raises(
        LLMSettlementOwnershipError,
        match="gateway_stream_live_fence_missing",
    ):
        _ = [
            chunk
            async for chunk in client.generate_stream(
                user="blocked",
                max_tokens=32,
                operation_binding=binding,
                route_budget=budget,
                dispatch_admission=lambda _dispatch: None,
            )
        ]
    assert calls == []
    assert body_calls == []


@pytest.mark.asyncio
async def test_stream_refuses_external_ip_route_before_opening_transport(
    tmp_path, monkeypatch
) -> None:
    client = GatewayLLMClient(
        base_url="http://203.0.113.27:8765", api_key="", model=_MODEL, max_retries=0
    )
    cas = FileSystemCAS(tmp_path / "cas")
    ledger = FileBudgetLedger(tmp_path / "budget.json")
    ledger.load_or_bootstrap(
        BudgetState(limits={_ACCOUNT: BudgetLimit(key=_ACCOUNT, max_usd=Decimal("0.05"))})
    )
    payload = client.completion_request_payload(user="must stay local", stream=True, max_tokens=32)
    input_digest = hashlib.sha256(freeze_wire_object(payload)).hexdigest()
    binding = _operation_binding(cas, input_sha256=f"sha256:{input_digest}")
    budget = _budget(
        ledger=ledger,
        cas=cas,
        route="http://203.0.113.27:8765",
        binding=binding,
    )
    opened: list[bool] = []

    async def must_not_open_session(_timeout: float):
        opened.append(True)
        raise AssertionError("external stream route reached transport setup")

    monkeypatch.setattr(client, "_ensure_session", must_not_open_session)
    with pytest.raises(
        LLMSettlementOwnershipError,
        match="gateway_stream_synthetic_loopback_only",
    ):
        _ = [
            chunk
            async for chunk in client.generate_stream(
                user="must stay local",
                max_tokens=32,
                operation_binding=binding,
                route_budget=budget,
                dispatch_admission=_dispatch_fence(binding, []),
            )
        ]
    assert opened == []


@pytest.mark.asyncio
async def test_stream_revalidates_route_binding_after_session_setup(tmp_path, monkeypatch) -> None:
    client = GatewayLLMClient(
        base_url="http://127.0.0.1:17865", api_key="", model=_MODEL, max_retries=0
    )
    cas = FileSystemCAS(tmp_path / "cas")
    ledger = FileBudgetLedger(tmp_path / "budget.json")
    ledger.load_or_bootstrap(
        BudgetState(limits={_ACCOUNT: BudgetLimit(key=_ACCOUNT, max_usd=Decimal("0.05"))})
    )
    payload = client.completion_request_payload(user="scope changed", stream=True, max_tokens=32)
    input_digest = hashlib.sha256(freeze_wire_object(payload)).hexdigest()
    binding = _operation_binding(cas, input_sha256=f"sha256:{input_digest}")
    budget = _budget(
        ledger=ledger,
        cas=cas,
        route="http://127.0.0.1:17865",
        binding=binding,
    )
    admissions: list[GatewayDispatch] = []

    async def mutate_route_during_setup(_timeout: float):
        client.base_url = "http://127.0.0.1:17866"
        return object()

    monkeypatch.setattr(client, "_ensure_session", mutate_route_during_setup)
    with pytest.raises(
        LLMSettlementOwnershipError,
        match="gateway_stream_scope_changed_during_setup",
    ):
        _ = [
            chunk
            async for chunk in client.generate_stream(
                user="scope changed",
                max_tokens=32,
                operation_binding=binding,
                route_budget=budget,
                dispatch_admission=_dispatch_fence(binding, admissions),
            )
        ]
    assert admissions == []
