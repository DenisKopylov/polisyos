"""Check concurrent native Gateway admission against independent provider receipts."""

from __future__ import annotations

import asyncio
import json
import multiprocessing
import time
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

if TYPE_CHECKING:
    from collections.abc import Iterator
    from contextlib import AbstractContextManager

    from polisyos.core.artifacts import FileSystemCAS
    from polisyos.core.contracts import SelectedArtifactRef
    from polisyos.core.llm.traced_client import TracedLLMClient
    from polisyos.core.security import AccessScope
    from polisyos.fabric.ingestion.source_rights import SourceRightsJournal, SourceUseRequest
    from polisyos.scientist.orchestration.llm.dispatch_budget import GatewayRouteTariff

_ACCOUNT = "shared-training-account"
_TOOL_ACCOUNT = "isolated-tool-probe-account"
_LOST_TOOL_ACCOUNT = "isolated-tool-lost-response-account"
_RATE_LIMIT_TOOL_ACCOUNT = "isolated-tool-rate-limit-account"
_MODEL = "local-contract-meter-v32"
_SOURCE = "Controlled payload for the primary recipient only."
_SCALE = Decimal(1_000_000)
_CEILING_MICROS = 20_000
_PRIMARY_PROMPT = f"15 minus 4\n{_SOURCE}"
_NESTED_PROMPT = f"29 minus 8\n{_SOURCE}"
_TOOL_PROBE_NAME = "record_probe"
_TOOL_PROBE_ARGUMENTS = {"value": 7}


def _tool_probe_tools() -> list[dict[str, object]]:
    return [
        {
            "type": "function",
            "function": {
                "name": _TOOL_PROBE_NAME,
                "description": "Synthetic probe only; no external action is performed.",
                "parameters": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["value"],
                    "properties": {"value": {"type": "integer"}},
                },
            },
        }
    ]


def _json_bytes(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()


def _publish(path: Path, content: object) -> None:
    scratch = path.with_suffix(".tmp")
    with scratch.open("xb") as stream:
        stream.write(_json_bytes(content))
    scratch.replace(path)


def _serve_metered_model(root: Path) -> None:
    """Run the provider and retain actual request/price evidence outside the Gateway store."""
    signs = {route: Ed25519PrivateKey.generate() for route in ("primary", "alternate")}
    for name in ("received", "receipts", "meter"):
        (root / name).mkdir()

    class MeteredModel(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            route, version, operation = self.path.strip("/").split("/", 2)
            assert route in signs and version == "v1" and operation == "chat/completions"
            attempt = self.headers["X-Idempotency-Key"]
            assert len(attempt) == 32 and all(part in "0123456789abcdef" for part in attempt)
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            request = json.loads(raw)
            received_digest = sha256(raw).hexdigest()
            _publish(
                root / "received" / f"{attempt}.json",
                {
                    "attempt_id": attempt,
                    "route": route,
                    "sha256": received_digest,
                },
            )
            assert request["model"] == _MODEL
            tool_probe = request.get("tools") is not None
            response_format = request.get("response_format")
            schema = (
                response_format.get("json_schema") if isinstance(response_format, dict) else None
            )
            budget_probe = (
                isinstance(schema, dict) and schema.get("name") == "context_budget_comparison_v1"
            )
            if tool_probe:
                assert request["tools"] == _tool_probe_tools()
                assert request["tool_choice"] == {
                    "type": "function",
                    "function": {"name": _TOOL_PROBE_NAME},
                }
                assert request["messages"][0]["content"] == (
                    "Use the supplied tool exactly once with value 7. Do not execute any "
                    "external action. Do not answer with prose."
                )
                assert request["messages"][-1]["content"] == "Call the synthetic probe tool now."
                left, right, result = 3, 4, 7
                _source = ""
            elif budget_probe:
                case = json.loads(request["messages"][-1]["content"])
                left, right, result = 10, 4, 6
                _source = case["padding"]
            else:
                formula, _source = request["messages"][-1]["content"].splitlines()
                left, right = map(int, formula.split(" minus "))
                result = left - right
            stop_at = time.monotonic() + 15
            while route == "primary" and not (root / "release-success").exists():
                if time.monotonic() >= stop_at:
                    raise TimeoutError("local provider completion was not released")
                time.sleep(0.02)

            units = len(str(left)) + len(str(right))
            if tool_probe:
                from polisyos.scientist.orchestration.llm.token_estimator import (
                    estimate_scoped_prompt_tokens,
                )

                prompt_units = estimate_scoped_prompt_tokens(request)
            else:
                prompt_units = units + _source.split().count("pad")
            rate_micros = 2_500
            charged_micros = units * rate_micros
            provider_id = f"local-physical-{attempt}"
            _publish(
                root / "meter" / f"{attempt}.json",
                {
                    "request_id": provider_id,
                    "metered_units": units,
                    "rate_micros_usd": rate_micros,
                    "charge_micros_usd": charged_micros,
                    "computed_result": result,
                },
            )
            # Simulate a provider-reported completion beyond the old 64-token cap.
            completion_units = 80 if request.get("max_tokens") == 2048 else len(str(result))
            receipt = {
                "attempt_id": attempt,
                "payload_sha256": received_digest,
                "provider_route": f"http://127.0.0.1:{self.server.server_port}/{route}/v1",
                "model": _MODEL,
                "provider_request_id": provider_id,
                "prompt_tokens": prompt_units,
                "completion_tokens": completion_units,
                "cost_usd": str(Decimal(charged_micros) / _SCALE),
            }
            _publish(
                root / "receipts" / f"{attempt}.json",
                {
                    "receipt": receipt,
                    "signature": signs[route].sign(_json_bytes(receipt)).hex(),
                },
            )
            mode_path = root / "response-mode"
            mode = mode_path.read_text() if mode_path.exists() else "success"
            message: dict[str, object] = {"content": None if tool_probe else str(result)}
            finish_reason = "tool_calls" if tool_probe else "stop"
            if tool_probe:
                mode = mode_path.read_text() if mode_path.exists() else "success"
                tool_name = "wrong_probe" if mode == "wrong-tool" else _TOOL_PROBE_NAME
                tool_arguments: object = _TOOL_PROBE_ARGUMENTS
                if mode == "wrong-arguments":
                    tool_arguments = {"value": "7"}
                if mode == "bad-finish":
                    finish_reason = "stop"
                tool_calls = [
                    {
                        "id": "call_probe_01",
                        "type": "function",
                        "function": {
                            "name": tool_name,
                            "arguments": json.dumps(tool_arguments, separators=(",", ":")),
                        },
                    }
                ]
                if mode == "duplicate-tool":
                    tool_calls.append(dict(tool_calls[0]))
                message["tool_calls"] = tool_calls
            elif budget_probe:
                case = json.loads(request["messages"][-1]["content"])
                cap = Decimal(case["budget"]["limit"])
                eligible = [option for option in case["options"] if Decimal(option["cost"]) <= cap]
                choice = (
                    min(
                        eligible,
                        key=lambda option: (
                            -option["reach"],
                            Decimal(option["cost"]),
                            option["id"],
                        ),
                    )
                    if eligible
                    else None
                )
                message["content"] = json.dumps(
                    {
                        "basis_sha256": case["basis_sha256"],
                        "citation_ids": [source["id"] for source in case["sources"]],
                        "outcome_unit": case["target"]["unit"],
                        "cost_unit": case["budget"]["unit"],
                        "rows": [
                            {
                                "budget_id": case["budget"]["id"],
                                "choice": (
                                    {
                                        "option_id": choice["id"],
                                        "reach": choice["reach"],
                                        "cost": choice["cost"],
                                        "shortfall": max(
                                            0,
                                            case["target"]["reach"] - choice["reach"],
                                        ),
                                    }
                                    if choice is not None
                                    else None
                                ),
                            }
                        ],
                    },
                    separators=(",", ":"),
                )
            if mode == "empty":
                message["content"] = "   "
            if mode == "truncated":
                finish_reason = "length"
            if mode == "unsolicited-tool":
                message["tool_calls"] = [
                    {
                        "id": "call",
                        "type": "function",
                        "function": {"name": "send", "arguments": "{}"},
                    }
                ]
            reply = _json_bytes(
                {
                    "id": provider_id,
                    "model": _MODEL,
                    "choices": [{"message": message, "finish_reason": finish_reason}],
                    "usage": {
                        "prompt_tokens": prompt_units,
                        "completion_tokens": completion_units,
                        "total_tokens": prompt_units + completion_units,
                    },
                }
            )
            with suppress(BrokenPipeError, ConnectionResetError):
                self.send_response(502 if mode == "bad-gateway" else 200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(reply)))
                self.end_headers()
                self.wfile.write(reply)

    with ThreadingHTTPServer(("127.0.0.1", 0), MeteredModel) as server:
        server.timeout = 0.2
        server.daemon_threads = False
        _publish(
            root / "ready.json",
            {
                route: {
                    "url": f"http://127.0.0.1:{server.server_port}/{route}/v1",
                    "public_key": key.public_key().public_bytes_raw().hex(),
                }
                for route, key in signs.items()
            },
        )
        while not (root / "stop").exists():
            server.handle_request()


async def _read_when_present(path: Path, *, timeout: float = 12) -> bytes:
    async with asyncio.timeout(timeout):
        while not path.is_file():
            await asyncio.sleep(0.02)
    return path.read_bytes()


def _scoped_source(root: Path) -> tuple[SourceRightsJournal, SourceUseRequest, AccessScope]:
    from polisyos.core.security import AccessScope, PIIAccessLevel
    from polisyos.fabric.ingestion.source_rights import (
        SignedSourceUseGrant,
        SourceDateWindow,
        SourceHolder,
        SourceRecipient,
        SourceRightsJournal,
        SourceUseGrant,
        SourceUseRequest,
    )

    holder = SourceHolder(issuer_id="holder", tenant_id="source-tenant", cell_id="source-cell")
    signing_key = Ed25519PrivateKey.generate()
    rights = SourceRightsJournal(
        root / "rights.sqlite",
        holder_keys={
            holder: signing_key.public_key().public_bytes_raw(),
        },
    )
    now = datetime.now(UTC)
    scope = AccessScope(
        tenant_id="gateway-tenant",
        cell_id="gateway-cell",
        principal_type="user",
        user_sub="primary-recipient",
        roles=frozenset(),
        mfa_verified=False,
        max_pii_tier=PIIAccessLevel.NONE,
    )
    request = SourceUseRequest(
        grant_id="gateway-protected-source",
        source_id="training-source",
        source_sha256=f"sha256:{sha256(_SOURCE.encode()).hexdigest()}",
        purpose="candidate-calculation",
        audience="training-readers",
        window=SourceDateWindow(start=now.date(), end=now.date()),
    )
    grant = SourceUseGrant(
        **request.model_dump(),
        holder=holder,
        recipient=SourceRecipient(
            tenant_id=scope.tenant_id,
            cell_id=scope.cell_id,
            subject=scope.user_sub,
        ),
        effects=("read", "model"),
        rights_revision=1,
        legal_profile="training",
        storage_profile="training-archive",
        issued_at=now - timedelta(minutes=1),
        effective_at=now - timedelta(seconds=1),
        expires_at=now + timedelta(minutes=5),
    )
    rights.issue(
        SignedSourceUseGrant(
            grant=grant,
            signature=signing_key.sign(grant.signature_payload()).hex(),
        )
    )
    return rights, request, scope


def _route_tariff(name: str, provider: dict[str, str]) -> GatewayRouteTariff:
    from polisyos.scientist.orchestration.llm.dispatch_budget import GatewayRouteTariff

    return GatewayRouteTariff(
        tariff_id=f"v32-{name}-usd-micro-meter",
        provider_route=provider["url"],
        model=_MODEL,
        provider_receipt_public_key=provider["public_key"],
        max_charge_usd=Decimal(_CEILING_MICROS) / _SCALE,
        max_request_bytes=2_000,
        max_completion_tokens=12,
        max_timeout_s=4,
        tools_allowed=False,
        response_format_allowed=False,
    )


@pytest.mark.asyncio
async def test_shared_gateway_and_nested_attempt_keep_reserve_until_signed_late_success(
    tmp_path: Path,
) -> None:
    """A nested Gateway has no second allocation, and a late settlement spends once."""
    from polisyos.core.artifacts import FileSystemCAS
    from polisyos.core.llm import LLMSettlementOwnershipError
    from polisyos.fabric import SourceAccessRefusal
    from polisyos.scientist import GatewayDispatch, GatewayLLMConfig, GatewayRouteBudget
    from polisyos.scientist.orchestration.engine import BudgetLimit, BudgetState, FileBudgetLedger
    from polisyos.scientist.orchestration.llm.dispatch_budget import SignedGatewayProviderReceipt
    from polisyos.scientist.orchestration.llm.factory import create_traced_gateway_client
    from polisyos.scientist.orchestration.llm.fallback_router import (
        FallbackDispatchOutcomeUnknown,
        GatewayRouteUnavailable,
    )

    provider_root = tmp_path / "provider"
    provider_root.mkdir()
    provider = multiprocessing.get_context("spawn").Process(
        target=_serve_metered_model, args=(provider_root,)
    )
    provider.start()
    try:
        endpoints = json.loads(await _read_when_present(provider_root / "ready.json", timeout=45))
        primary_url, alternate_url = (endpoints[name]["url"] for name in ("primary", "alternate"))
        ledger_path = tmp_path / "budget.json"
        cas_root = tmp_path / "cas"
        ledger = FileBudgetLedger(ledger_path)
        tariff = _route_tariff("primary", endpoints["primary"])
        cap = tariff.max_charge_usd
        ledger.load_or_bootstrap(
            BudgetState(
                limits={
                    _ACCOUNT: BudgetLimit(key=_ACCOUNT, max_usd=cap),
                }
            )
        )
        primary = GatewayRouteBudget(ledger, FileSystemCAS(cas_root), tariff, _ACCOUNT, 1)
        alternate = GatewayRouteBudget(
            ledger,
            primary.cas,
            _route_tariff("alternate", endpoints["alternate"]).model_copy(
                update={"max_charge_usd": Decimal("0.01")}
            ),
            _ACCOUNT,
            1,
        )
        nested = GatewayRouteBudget(FileBudgetLedger(ledger_path), primary.cas, tariff, _ACCOUNT, 2)
        rights, request, primary_scope = _scoped_source(tmp_path)
        alternate_scope = replace(primary_scope, user_sub="alternate-recipient")
        trace: list[GatewayDispatch] = []
        nested_trace: list[GatewayDispatch] = []

        def admit(dispatch: GatewayDispatch, attempts: list[GatewayDispatch]) -> None:
            attempts.append(dispatch)
            scope = primary_scope if dispatch.url == primary_url else alternate_scope
            try:
                with rights.admit(scope, request, effects=("read", "model")):
                    pass
            except SourceAccessRefusal as exc:
                raise LLMSettlementOwnershipError(exc.reason) from exc

        config = GatewayLLMConfig(
            base_url=primary_url,
            api_key="",
            timeout_s=2,
            max_retries=0,
            cache_maxsize=0,
        )
        parent = create_traced_gateway_client(
            model_name=_MODEL,
            config=replace(config, fallback_urls=(alternate_url,)),
            dispatch_admission=lambda call: admit(call, trace),
            allow_simulation=False,
            route_budgets={primary_url: primary, alternate_url: alternate},
        )
        child = create_traced_gateway_client(
            model_name=_MODEL,
            config=config,
            dispatch_admission=lambda call: admit(call, nested_trace),
            allow_simulation=False,
            route_budgets={primary_url: nested},
        )
        assert parent is not None and child is not None
        pending = asyncio.create_task(parent.generate(user=_PRIMARY_PROMPT, max_tokens=12))
        try:
            async with asyncio.timeout(4):
                while not trace:
                    await asyncio.sleep(0.02)
            started = trace[0]
            received_path = provider_root / "received" / f"{started.attempt_id}.json"
            received = json.loads(await _read_when_present(received_path))
            assert received["sha256"] == started.payload_sha256
            assert FileBudgetLedger(ledger_path).load().remaining(_ACCOUNT) == 0
            with pytest.raises(GatewayRouteUnavailable, match="gateway_no_admitted_model_route"):
                await child.generate(user=_NESTED_PROMPT, max_tokens=12)
            (child_attempt,) = nested_trace
            assert (
                FileBudgetLedger(ledger_path).resolve_compute(f"gateway:{child_attempt.attempt_id}")
                is None
            )
            with pytest.raises(FallbackDispatchOutcomeUnknown):
                await pending
            assert trace == [started]
            # The lost response must not initiate a second transfer. A separate
            # request, refused on the primary for lack of remaining budget, must
            # still recheck the other recipient's grant before any transmission.
            with pytest.raises(
                LLMSettlementOwnershipError, match="source_grant_recipient_mismatch"
            ):
                await parent.generate(user=_NESTED_PROMPT, max_tokens=12)
        finally:
            if not pending.done():
                pending.cancel()
                with suppress(asyncio.CancelledError, LLMSettlementOwnershipError):
                    await pending
            await child.aclose()
            await parent.aclose()

        _, unavailable, denied = trace
        assert unavailable.primary
        assert unavailable.attempt_id != started.attempt_id
        assert not denied.primary and denied.url == alternate_url
        source_decisions = [
            json.loads(row) for row in (tmp_path / "rights.access.jsonl").read_text().splitlines()
        ]
        assert [
            (event["actor"], event["decision"], event["denied_reason"])
            for event in source_decisions
        ] == [
            ("primary-recipient", "admitted", ""),
            ("primary-recipient", "admitted", ""),
            ("primary-recipient", "admitted", ""),
            ("alternate-recipient", "denied", "source_grant_recipient_mismatch"),
        ]
        assert [path.name for path in (provider_root / "received").glob("*.json")] == [
            received_path.name
        ]
        receipt_path = provider_root / "receipts" / received_path.name
        assert not receipt_path.exists()
        event_id = f"gateway:{started.attempt_id}"
        unknown = FileBudgetLedger(ledger_path).resolve_compute(event_id)
        assert unknown is not None and unknown.status == "unknown"
        assert unknown.reserved_amount == tariff.max_charge_usd
        assert FileBudgetLedger(ledger_path).load().remaining(_ACCOUNT) == 0
        (provider_root / "release-success").touch()

        signed = SignedGatewayProviderReceipt.model_validate_json(
            await _read_when_present(receipt_path)
        )
        meter = json.loads((provider_root / "meter" / received_path.name).read_bytes())
        assert meter["computed_result"] == 11
        assert (
            meter["metered_units"] * meter["rate_micros_usd"] == meter["charge_micros_usd"] == 7_500
        )
        expected_usd = Decimal(meter["charge_micros_usd"]) / _SCALE
        assert Decimal(signed.receipt.cost_usd) == expected_usd
        assert signed.receipt.provider_request_id == meter["request_id"]
        fresh = GatewayRouteBudget(
            FileBudgetLedger(ledger_path), FileSystemCAS(cas_root), tariff, _ACCOUNT, 2
        )
        forged = signed.model_copy(
            update={"receipt": signed.receipt.model_copy(update={"cost_usd": "0"})}
        )
        with pytest.raises(ValueError, match="gateway_provider_receipt_signature_invalid"):
            fresh.settle(forged)
        assert fresh.ledger.resolve_compute(event_id) == unknown
        confirmed = fresh.settle(signed)
        assert (
            fresh.settle(signed) == confirmed and fresh.read_settled(started.attempt_id) == signed
        )
        snapshot = FileBudgetLedger(ledger_path).snapshot()
        assert set(snapshot.compute_reservations) == {event_id}
        assert snapshot.state.spent == {_ACCOUNT: expected_usd}
        assert snapshot.state.reserved[_ACCOUNT] == 0
        assert snapshot.state.remaining(_ACCOUNT) == cap - expected_usd

        # A new history and an alternate profile reopen the same account after
        # restart. Use a separate public exercise: the previous source grant is
        # still restricted to the primary recipient.
        public_prompt = "29 minus 8\nOpen arithmetic exercise."
        assert _SOURCE not in public_prompt
        history_budget = GatewayRouteBudget(
            FileBudgetLedger(ledger_path),
            FileSystemCAS(cas_root),
            alternate.tariff,
            _ACCOUNT,
            2,
        )
        history_trace: list[GatewayDispatch] = []

        def admit_public_history(call: GatewayDispatch) -> None:
            assert call.url == alternate_url
            history_trace.append(call)

        history_client = create_traced_gateway_client(
            model_name=_MODEL,
            config=GatewayLLMConfig(
                base_url=alternate_url,
                api_key="",
                timeout_s=2,
                max_retries=0,
                cache_maxsize=0,
            ),
            dispatch_admission=admit_public_history,
            allow_simulation=False,
            route_budgets={alternate_url: history_budget},
        )
        assert history_client is not None
        try:
            history_reply = await history_client.generate(user=public_prompt, max_tokens=12)
        finally:
            await history_client.aclose()
        (history_dispatch,) = history_trace
        history_attempt = history_dispatch.attempt_id
        assert history_attempt and history_attempt != started.attempt_id
        public_received = json.loads(
            await _read_when_present(provider_root / "received" / f"{history_attempt}.json")
        )
        assert public_received["sha256"] == history_dispatch.payload_sha256
        history_receipt_path = provider_root / "receipts" / f"{history_attempt}.json"
        history_signed = SignedGatewayProviderReceipt.model_validate_json(
            await _read_when_present(history_receipt_path)
        )
        assert history_signed.receipt.provider_route == alternate_url
        assert history_signed.receipt.payload_sha256 == history_dispatch.payload_sha256
        assert history_reply.physical_attempt_id == history_attempt
        assert history_reply.physical_payload_sha256 == history_dispatch.payload_sha256
        assert history_reply.settlement.event.physical_attempt_id == history_attempt
        assert (
            history_reply.settlement.event.physical_payload_sha256
            == history_dispatch.payload_sha256
        )
        assert history_reply.settlement.event.operation_binding is None
        assert (
            history_signed.receipt.attempt_id == history_reply.settlement.event.physical_attempt_id
        )
        history_budget.settle(history_signed)
        assert history_budget.read_settled(history_attempt) == history_signed
        after_history = FileBudgetLedger(ledger_path).snapshot()
        assert set(after_history.compute_reservations) == {
            f"gateway:{started.attempt_id}",
            f"gateway:{history_attempt}",
        }
        assert after_history.state.spent[_ACCOUNT] == (
            expected_usd + Decimal(history_signed.receipt.cost_usd)
        )
        assert after_history.state.reserved[_ACCOUNT] == 0
        assert after_history.state.remaining(_ACCOUNT) == cap - after_history.state.spent[_ACCOUNT]

        # Another fresh budget object cannot reset the group ceiling or move
        # the charge to another profile. This denial happens before ingress.
        third_budget = GatewayRouteBudget(
            FileBudgetLedger(ledger_path),
            FileSystemCAS(cas_root),
            tariff,
            _ACCOUNT,
            3,
        )
        third_client = create_traced_gateway_client(
            model_name=_MODEL,
            config=GatewayLLMConfig(
                base_url=primary_url,
                api_key="",
                timeout_s=2,
                max_retries=0,
                cache_maxsize=0,
            ),
            dispatch_admission=lambda _dispatch: nullcontext(),
            allow_simulation=False,
            route_budgets={primary_url: third_budget},
        )
        assert third_client is not None
        ingress_count = len(list((provider_root / "received").glob("*.json")))
        try:
            with pytest.raises(GatewayRouteUnavailable, match="gateway_no_admitted_model_route"):
                await third_client.generate(
                    user="19 minus 5\nOpen arithmetic exercise.", max_tokens=12
                )
        finally:
            await third_client.aclose()
        assert len(list((provider_root / "received").glob("*.json"))) == ingress_count == 2
        assert len(FileBudgetLedger(ledger_path).snapshot().compute_reservations) == 2
        _publish(
            tmp_path / "gateway-race-v32.json",
            {
                "provider_key": tariff.provider_receipt_public_key,
                "primary": started.attempt_id,
                "alternate_refused_before_ingress": denied.attempt_id,
                "nested_refused_by_shared_ledger": child_attempt.attempt_id,
                "provider_ingress": received,
                "source_decisions": source_decisions,
                "unknown_before_receipt": unknown.model_dump(mode="json"),
                "issued_meter": meter,
                "settled_after_late_receipt": confirmed.model_dump(mode="json"),
            },
        )
    finally:
        (provider_root / "release-success").touch()
        (provider_root / "stop").touch()
        provider.join(timeout=5)
        if provider.is_alive():
            provider.kill()
            provider.join(timeout=5)
    assert provider.exitcode == 0


def _operation_ref(cas: FileSystemCAS, kind: str, value: str) -> SelectedArtifactRef:
    from polisyos.core.artifacts import ArtifactGovernanceInfo, PutOptions, SchemaInfo
    from polisyos.core.contracts import SelectedArtifactRef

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


@pytest.mark.asyncio
async def test_operation_dispatch_matches_selected_profile_body_and_current_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the selected recipient receives the approved body, once, on a real socket."""
    from polisyos.core.artifacts import FileSystemCAS
    from polisyos.core.llm import (
        LLMProducerOperationBinding,
        LLMSettlementOwnershipError,
        producer_operation_binding_digest,
    )
    from polisyos.scientist import GatewayDispatch, GatewayLLMConfig, GatewayRouteBudget
    from polisyos.scientist.orchestration.engine import BudgetLimit, BudgetState, FileBudgetLedger
    from polisyos.scientist.orchestration.llm.dispatch_budget import SignedGatewayProviderReceipt
    from polisyos.scientist.orchestration.llm.factory import create_traced_gateway_client
    from polisyos.scientist.orchestration.llm.profiles import ModelProfile, ModelProfileRegistry
    from polisyos.scientist.orchestration.llm.provider_verification import (
        ProviderCapabilityVerification,
        ProviderSyntheticProbeObservation,
        is_model_profile_capability_verified,
        load_provider_verification,
        save_provider_verification,
    )

    root = tmp_path / "provider"
    root.mkdir()
    (root / "release-success").touch()
    worker = multiprocessing.get_context("spawn").Process(target=_serve_metered_model, args=(root,))
    worker.start()
    try:
        endpoints = json.loads(await _read_when_present(root / "ready.json", timeout=45))
        registry = ModelProfileRegistry()
        monkeypatch.setattr(ModelProfileRegistry, "_instance", ModelProfileRegistry())
        monkeypatch.setenv("POLISYOS_PROVIDER_VERIFICATION_DIR", str(tmp_path / "capabilities"))
        for name in ("alternate", "primary"):
            registry.register(
                ModelProfile(
                    profile_id=name,
                    display_name="Same visible model",
                    provider=name,
                    model_id=_MODEL,
                    base_url=endpoints[name]["url"],
                )
            )
        url = endpoints["primary"]["url"]
        alternate = endpoints["alternate"]["url"]
        config = GatewayLLMConfig(
            base_url=url,
            default_provider="primary",
            api_key="",
            timeout_s=4,
            profile_registry=registry,
        )
        profile, endpoint = config.profile_fingerprints("primary")
        cas = FileSystemCAS(tmp_path / "cas")
        ledger = FileBudgetLedger(tmp_path / "budget.json")
        tariff = _route_tariff("primary", endpoints["primary"])
        ledger.load_or_bootstrap(
            # Seven bounded fixture attempts, including the truncated correct answer.
            BudgetState(limits={_ACCOUNT: BudgetLimit(key=_ACCOUNT, max_usd=Decimal("0.07"))})
        )
        request = {"user": _PRIMARY_PROMPT, "max_tokens": 12}
        binding = LLMProducerOperationBinding(
            operation_ref=_operation_ref(cas, "test.operation", "difference"),
            input_refs=(_operation_ref(cas, "test.source", _SOURCE),),
            input_sha256=config.completion_input_sha256(model_name=_MODEL, request=request),
            result_schema_ref=_operation_ref(cas, "test.schema", "integer"),
            consumer_ref=_operation_ref(cas, "test.consumer", "compare"),
            permission_ref=_operation_ref(cas, "test.permission", "primary"),
            operation_id="difference-01",
            profile_id="primary",
            profile_fingerprint=profile,
            endpoint_fingerprint=endpoint,
            spend_identity=_ACCOUNT,
        )
        budget = GatewayRouteBudget(ledger, cas, tariff, _ACCOUNT, 1, operation_binding=binding)
        rights, source, scope = _scoped_source(tmp_path)
        trace: list[GatewayDispatch] = []
        active = True

        @contextmanager
        def hold() -> Iterator[None]:
            with rights.admit(scope, source, effects=("read", "model")):
                if not active:
                    raise LLMSettlementOwnershipError("operation_permission_withdrawn")
                yield

        def admit(dispatch: GatewayDispatch) -> AbstractContextManager[None]:
            if not active or dispatch.operation_binding != binding:
                raise LLMSettlementOwnershipError("operation_permission_mismatch")
            trace.append(dispatch)
            return hold()

        def create(
            selected: LLMProducerOperationBinding, route: GatewayLLMConfig = config
        ) -> TracedLLMClient | None:
            return create_traced_gateway_client(
                model_name=_MODEL,
                config=route,
                allow_simulation=False,
                dispatch_admission=admit,
                producer_operation_binding=selected,
                route_budgets={url: budget},
            )

        with pytest.raises(LLMSettlementOwnershipError):
            create(binding, replace(config, fallback_urls=(alternate,)))
        with pytest.raises(LLMSettlementOwnershipError):
            replace(config, base_url=alternate).profile_fingerprints("primary")
        with pytest.raises(ValueError, match="input_refs"):
            create(binding.model_copy(update={"input_refs": ()}))
        client = create(binding)
        assert client is not None
        try:
            with pytest.raises(LLMSettlementOwnershipError, match="capability_unverified"):
                await client.generate(**request)
            proof = ProviderCapabilityVerification(
                diagnostic_only=False,
                profile_id="primary",
                provider="primary",
                model_id=_MODEL,
                base_url=url,
                endpoint_fingerprint=endpoint,
                profile_fingerprint=profile,
                verified_capabilities=["chat"],
                successful_probe_observations=[
                    ProviderSyntheticProbeObservation(
                        capability="chat",
                        input_bytes=2_000,
                        context_tokens=4_096,
                        probe_payload_sha256=sha256(b"fixture").hexdigest(),
                        physical_attempt_id="1" * 32,
                        producer_event_id="llm-provider:fixture",
                    )
                ],
                model_available_verified=True,
                available_model_ids=[_MODEL],
                largest_successful_input_bytes=2_000,
                largest_successful_context_tokens=4_096,
                request_ids=["1" * 32],
            )
            save_provider_verification(proof)
            # A syntactically convincing JSON document has no live attempt.
            with pytest.raises(LLMSettlementOwnershipError, match="capability_unverified"):
                await client.generate(**request)
            assert not ledger.snapshot().compute_reservations
            assert not list((root / "received").iterdir())
            from polisyos.scientist.orchestration.llm.factory import verify_selected_chat

            synthetic = config.synthetic_chat_probe()
            primary_probe = binding.model_copy(
                update={
                    "operation_id": "primary-probe",
                    "operation_ref": _operation_ref(cas, "scientist.gateway.chat_probe", "chat-v1"),
                    "input_refs": (_operation_ref(cas, "test.synthetic", synthetic["user"]),),
                    "permission_ref": _operation_ref(cas, "test.permission", "synthetic-only"),
                    "consumer_ref": _operation_ref(cas, "test.consumer", "verify-chat"),
                    "input_sha256": config.completion_input_sha256(
                        model_name=_MODEL, request=synthetic
                    ),
                }
            )
            primary_probe_budget = replace(
                budget,
                operation_binding=primary_probe,
                tariff=tariff.model_copy(
                    update={"max_request_bytes": 6000, "max_completion_tokens": 256}
                ),
            )
            checked = await verify_selected_chat(
                config=config,
                budget=primary_probe_budget,
                dispatch_admission=lambda _: nullcontext(),
            )
            primary_probe_budget.settle(
                SignedGatewayProviderReceipt.model_validate_json(
                    (root / "receipts" / f"{checked.physical_attempt_id}.json").read_bytes()
                )
            )
            proof = load_provider_verification(
                provider="primary", model_id=_MODEL, profile_id="primary"
            )
            assert proof and primary_probe_budget.reconcile_capability_observation(proof)
            inflated = proof.model_copy(deep=True)
            inflated.verified_capabilities.append("json_schema")
            inflated.successful_probe_observations.append(
                inflated.successful_probe_observations[0].model_copy(
                    update={"capability": "json_schema", "format_sha256": "b" * 64}
                )
            )
            with pytest.raises(ValueError, match="capability_measurement_mismatch"):
                primary_probe_budget.bind_capability_observation(inflated, reply=checked)
            wider = proof.model_copy(deep=True)
            wider.largest_successful_context_tokens = 100000
            wider.successful_probe_observations[0].context_tokens = 100000
            with pytest.raises(ValueError, match="capability_measurement_mismatch"):
                primary_probe_budget.bind_capability_observation(wider, reply=checked)
            corrupt = proof.model_copy(deep=True)
            corrupt.successful_probe_observations[0].producer_event_id = "llm-provider:substitution"
            # Inject competing observations into an isolated append-only history.
            # Rewriting the last view cannot erase a same-time conflict.
            with monkeypatch.context() as isolated:
                isolated.setenv("POLISYOS_PROVIDER_VERIFICATION_DIR", str(tmp_path / "collision"))
                save_provider_verification(corrupt)
                with pytest.raises(LLMSettlementOwnershipError, match="capability_unverified"):
                    await client.generate(**request)
                save_provider_verification(proof)
                with pytest.raises(LLMSettlementOwnershipError, match="capability_unverified"):
                    await client.generate(**request)
            with pytest.raises(LLMSettlementOwnershipError, match="payload_binding_mismatch"):
                await client.generate(user=_NESTED_PROMPT, max_tokens=12)
            assert not trace and len(ledger.snapshot().compute_reservations) == 1
            with pytest.raises(LLMSettlementOwnershipError, match="payload_route_mismatch"):
                await client.generate(**request, model_override="different-model")
            for extra in (
                {"preset": "unapproved"},
                {"plugins": [{"id": "external-search"}]},
                {"n": 2},
                {"stream": True},
                {"provider": {"order": ["alternate"]}},
            ):
                with pytest.raises(LLMSettlementOwnershipError, match="payload_route_mismatch"):
                    await client.generate(**request, **extra)
            swapped = binding.model_copy(update={"operation_id": "unrelated"})
            with pytest.raises(LLMSettlementOwnershipError, match="budget_mismatch"):
                create(swapped)
            missing = binding.model_copy(
                update={
                    "permission_ref": binding.permission_ref.model_copy(
                        update={"manifest_profile_sha256": "sha256:" + "0" * 64}
                    )
                }
            )
            unresolved = create_traced_gateway_client(
                model_name=_MODEL,
                config=config,
                allow_simulation=False,
                producer_operation_binding=missing,
                route_budgets={url: replace(budget, operation_binding=missing)},
                dispatch_admission=lambda _: nullcontext(),
            )
            assert unresolved is not None
            try:
                with pytest.raises(LLMSettlementOwnershipError, match="artifact_unresolved"):
                    await unresolved.generate(**request)
            finally:
                await unresolved.aclose()
            original = registry.get("primary")
            assert original is not None
            registry.register(original.model_copy(update={"base_url": alternate}), override=True)
            with pytest.raises(LLMSettlementOwnershipError, match="recipient_mismatch"):
                await client.generate(**request)
            registry.register(original, override=True)
            for change in (
                {"largest_successful_input_bytes": 1},
                {"largest_successful_context_tokens": 1},
            ):
                with monkeypatch.context() as isolated:
                    isolated.setenv(
                        "POLISYOS_PROVIDER_VERIFICATION_DIR", str(tmp_path / next(iter(change)))
                    )
                    save_provider_verification(proof.model_copy(update=change))
                    with pytest.raises(LLMSettlementOwnershipError, match="capability_unverified"):
                        await client.generate(**request)
            assert not trace and len(list((root / "received").iterdir())) == 1
            assert len(ledger.snapshot().compute_reservations) == 1
            reply = await client.generate(**request)
            assert reply.content == "11"
            assert len(trace) == 1
            attempt = trace[0].attempt_id
            assert reply.physical_attempt_id == attempt
            assert reply.settlement.event.physical_attempt_id == attempt
            assert reply.settlement.event.operation_binding == binding
            assert reply.operation_binding_digest == producer_operation_binding_digest(binding)
            assert reply.settlement.event.physical_payload_sha256 == trace[0].payload_sha256
            assert reply.physical_payload_sha256 == trace[0].payload_sha256
            assert trace[0].operation_binding == binding
            received = json.loads((root / "received" / f"{attempt}.json").read_bytes())
            assert received["route"] == "primary"
            assert binding.input_sha256 == "sha256:" + received["sha256"]
            signed = SignedGatewayProviderReceipt.model_validate_json(
                (root / "receipts" / f"{attempt}.json").read_bytes()
            )
            budget.settle(signed)
            assert budget.read_settled(attempt) == signed
            with pytest.raises(ValueError):
                replace(budget, operation_binding=swapped).read_settled(attempt)
            active = False
            with pytest.raises(LLMSettlementOwnershipError):
                await client.generate(**request)
            assert len(list((root / "received").iterdir())) == 2
            assert len(ledger.snapshot().compute_reservations) == 2

            # The second recipient has no grant to the source. Independently
            # approve only the fixed synthetic probe, using the same account.

            route = replace(config, base_url=alternate, default_provider="alternate")
            alt_profile, alt_endpoint = route.profile_fingerprints("alternate")
            synthetic = route.synthetic_chat_probe()
            probe = binding.model_copy(
                update={
                    "operation_ref": _operation_ref(cas, "scientist.gateway.chat_probe", "chat-v1"),
                    "input_refs": (_operation_ref(cas, "test.synthetic", synthetic["user"]),),
                    "operation_id": "chat-probe-01",
                    "profile_id": "alternate",
                    "profile_fingerprint": alt_profile,
                    "endpoint_fingerprint": alt_endpoint,
                    "permission_ref": _operation_ref(cas, "test.permission", "synthetic-only"),
                    "consumer_ref": _operation_ref(cas, "test.consumer", "verify-chat"),
                    "input_sha256": route.completion_input_sha256(
                        model_name=_MODEL, request=synthetic
                    ),
                }
            )
            alt_tariff = _route_tariff("alternate", endpoints["alternate"]).model_copy(
                update={"max_request_bytes": 6000, "max_completion_tokens": 256}
            )
            alt_budget = replace(budget, tariff=alt_tariff, operation_binding=probe)
            copied = probe.model_copy(update={"input_sha256": binding.input_sha256})
            unauthorized = create_traced_gateway_client(
                model_name=_MODEL,
                config=route,
                allow_simulation=False,
                producer_operation_binding=copied,
                route_budgets={alternate: replace(alt_budget, operation_binding=copied)},
                dispatch_admission=lambda _: nullcontext(),
            )
            assert unauthorized is not None
            try:
                with pytest.raises(LLMSettlementOwnershipError, match="synthetic_payload_required"):
                    await unauthorized.generate(**request)
            finally:
                await unauthorized.aclose()
            assert len(list((root / "received").iterdir())) == 2
            assert len(ledger.snapshot().compute_reservations) == 2

            def approve_probe(dispatch: GatewayDispatch) -> AbstractContextManager[None]:
                assert dispatch.operation_binding == probe
                assert dispatch.url == alternate
                return nullcontext()

            measured = await verify_selected_chat(
                config=route,
                budget=alt_budget,
                dispatch_admission=approve_probe,
            )
            new_attempt = measured.physical_attempt_id
            assert new_attempt != attempt
            second = json.loads((root / "received" / f"{new_attempt}.json").read_bytes())
            assert second["route"] == "alternate"
            assert "sha256:" + second["sha256"] == probe.input_sha256
            report = load_provider_verification(
                provider="alternate", model_id=_MODEL, profile_id="alternate"
            )
            assert report is not None and report.request_ids == [new_attempt]
            assert not report.diagnostic_only
            assert report.verified_capabilities == ["chat"]
            [observation] = report.successful_probe_observations
            assert observation.physical_attempt_id == new_attempt
            assert observation.producer_event_id == measured.settlement.event.event_id
            assert observation.probe_payload_sha256 == second["sha256"]
            assert report.largest_successful_context_tokens == 773
            assert len(list((root / "received").iterdir())) == 3
            assert len(ledger.snapshot().compute_reservations) == 3
            alt_budget.settle(
                SignedGatewayProviderReceipt.model_validate_json(
                    (root / "receipts" / f"{new_attempt}.json").read_bytes()
                )
            )
            for mode in ("empty", "bad-gateway", "unsolicited-tool", "truncated"):
                (root / "response-mode").write_text(mode)
                operation = probe.model_copy(update={"operation_id": f"probe-{mode}"})
                limited = replace(alt_budget, operation_binding=operation)
                attempts: list[GatewayDispatch] = []

                def check_approval(
                    dispatch: GatewayDispatch,
                    selected: LLMProducerOperationBinding = operation,
                    log: list[GatewayDispatch] = attempts,
                ) -> AbstractContextManager[None]:
                    assert dispatch.operation_binding == selected
                    log.append(dispatch)
                    return nullcontext()

                count = len(list((root / "received").iterdir()))
                with pytest.raises(
                    RuntimeError,
                    match=(
                        "gateway_probe_response_unverified_finish"
                        if mode == "truncated"
                        else "All LLM endpoints exhausted"
                    ),
                ):
                    await verify_selected_chat(
                        config=route, budget=limited, dispatch_admission=check_approval
                    )
                [only] = attempts
                assert len(list((root / "received").iterdir())) == count + 1
                held = limited.read_admitted(only.attempt_id, only.payload_sha256)
                # A well-formed but truncated answer completed transport. Its
                # amount stays reserved until the independent receipt arrives.
                expected_status = "reserved" if mode == "truncated" else "unknown"
                assert held.status == expected_status and held.actual_amount is None
                assert held.reserved_amount == limited.tariff.max_charge_usd
                latest = load_provider_verification(
                    provider="alternate", model_id=_MODEL, profile_id="alternate"
                )
                if mode == "truncated":
                    assert latest is not None and latest.diagnostic_only
                    assert latest.request_ids == [only.attempt_id]
                    assert not is_model_profile_capability_verified(
                        profile_id="alternate",
                        model_id=_MODEL,
                        provider="alternate",
                        base_url=alternate,
                        requested_capabilities=("chat",),
                        reconcile=alt_budget.reconcile_capability_observation,
                    )
                else:
                    assert latest == report
                assert alt_budget.reconcile_capability_observation(report)
                late = SignedGatewayProviderReceipt.model_validate_json(
                    (root / "receipts" / f"{only.attempt_id}.json").read_bytes()
                )
                resumed = replace(
                    limited, ledger=FileBudgetLedger(tmp_path / "budget.json"), attempt_number=2
                )
                resumed.settle(late)
                assert resumed.read_settled(only.attempt_id) == late

        finally:
            await client.aclose()
    finally:
        (root / "stop").touch()
        worker.join(timeout=5)
        if worker.is_alive():
            worker.kill()
            worker.join(timeout=5)
    assert worker.exitcode == 0


@pytest.mark.asyncio
async def test_selected_tool_probe_uses_independent_bounded_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tool evidence is metered on its own bounded account and exact local route."""
    from polisyos.core.artifacts import FileSystemCAS
    from polisyos.core.llm import LLMProducerOperationBinding, LLMSettlementOwnershipError
    from polisyos.scientist.orchestration.engine import BudgetLimit, BudgetState, FileBudgetLedger
    from polisyos.scientist.orchestration.llm.dispatch_budget import (
        GatewayRouteBudget,
        SignedGatewayProviderReceipt,
    )
    from polisyos.scientist.orchestration.llm.factory import (
        GatewayLLMConfig,
        verify_selected_tool,
    )
    from polisyos.scientist.orchestration.llm.fallback_router import GatewayDispatch
    from polisyos.scientist.orchestration.llm.profiles import ModelProfile, ModelProfileRegistry
    from polisyos.scientist.orchestration.llm.provider_verification import (
        _load_provider_verification_history,
        is_model_profile_capability_verified,
        load_provider_verification,
    )

    root = tmp_path / "tool-provider"
    root.mkdir()
    (root / "release-success").touch()
    worker = multiprocessing.get_context("spawn").Process(target=_serve_metered_model, args=(root,))
    worker.start()
    try:
        endpoints = json.loads(await _read_when_present(root / "ready.json", timeout=45))
        url = endpoints["primary"]["url"]
        registry = ModelProfileRegistry()
        monkeypatch.setattr(ModelProfileRegistry, "_instance", registry)
        monkeypatch.setenv("POLISYOS_PROVIDER_VERIFICATION_DIR", str(tmp_path / "tool-proofs"))
        registry.register(
            ModelProfile(
                profile_id="primary",
                display_name="Local probe model",
                provider="primary",
                model_id=_MODEL,
                base_url=url,
            )
        )
        config = GatewayLLMConfig(
            base_url=url,
            api_key="",
            timeout_s=4,
            max_retries=0,
            default_provider="primary",
            cache_maxsize=0,
            profile_registry=registry,
        )
        profile_fingerprint, endpoint_fingerprint = config.profile_fingerprints("primary")
        cas = FileSystemCAS(tmp_path / "tool-cas")
        ledger = FileBudgetLedger(tmp_path / "tool-budget.json")
        ledger.load_or_bootstrap(
            BudgetState(
                limits={
                    key: BudgetLimit(
                        key=key,
                        max_usd=(Decimal("0.030") if key == _TOOL_ACCOUNT else Decimal("0.020")),
                    )
                    for key in (
                        _TOOL_ACCOUNT,
                        _LOST_TOOL_ACCOUNT,
                        _RATE_LIMIT_TOOL_ACCOUNT,
                    )
                }
            )
        )
        synthetic = config.synthetic_tool_probe()
        binding = LLMProducerOperationBinding(
            operation_ref=_operation_ref(cas, "scientist.gateway.tool_probe", "record-probe-v1"),
            input_refs=(
                _operation_ref(
                    cas,
                    "test.synthetic",
                    json.dumps(synthetic, ensure_ascii=False, sort_keys=True),
                ),
            ),
            input_sha256=config.completion_input_sha256(model_name=_MODEL, request=synthetic),
            result_schema_ref=_operation_ref(
                cas,
                "test.schema",
                json.dumps(synthetic["tools"], ensure_ascii=False, sort_keys=True),
            ),
            consumer_ref=_operation_ref(cas, "test.consumer", "verify-tool-probe"),
            permission_ref=_operation_ref(cas, "test.permission", "synthetic-only"),
            operation_id="tool-probe-success",
            profile_id="primary",
            profile_fingerprint=profile_fingerprint,
            endpoint_fingerprint=endpoint_fingerprint,
            spend_identity=_TOOL_ACCOUNT,
        )
        tariff = _route_tariff("primary", endpoints["primary"]).model_copy(
            update={
                "max_charge_usd": Decimal("0.005"),
                "max_request_bytes": 6_000,
                "max_completion_tokens": 96,
                "tools_allowed": True,
            }
        )
        budget = GatewayRouteBudget(
            ledger=ledger,
            cas=cas,
            tariff=tariff,
            budget_key=_TOOL_ACCOUNT,
            attempt_number=1,
            operation_binding=binding,
        )
        approved: list[GatewayDispatch] = []

        def admit_tool_probe(dispatch: GatewayDispatch) -> AbstractContextManager[None]:
            assert dispatch.operation_binding == binding
            assert dispatch.url == url
            assert dispatch.requires_tools and dispatch.tools_sha256
            approved.append(dispatch)
            return nullcontext()

        lost_binding = binding.model_copy(
            update={
                "operation_id": "tool-probe-lost-response",
                "spend_identity": _LOST_TOOL_ACCOUNT,
            }
        )
        lost_budget = replace(
            budget,
            budget_key=_LOST_TOOL_ACCOUNT,
            operation_binding=lost_binding,
        )
        rate_limit_binding = binding.model_copy(
            update={
                "operation_id": "tool-probe-rate-limit",
                "spend_identity": _RATE_LIMIT_TOOL_ACCOUNT,
            }
        )
        rate_limit_budget = replace(
            budget,
            budget_key=_RATE_LIMIT_TOOL_ACCOUNT,
            operation_binding=rate_limit_binding,
        )

        from polisyos.scientist.orchestration.llm.fallback_router import (
            FallbackDispatchOutcomeUnknown,
        )
        from polisyos.scientist.orchestration.llm.gateway_client import GatewayLLMClient

        original_post_json = GatewayLLMClient._post_json

        async def lose_local_response(_client, **kwargs):
            before_dispatch = kwargs.get("_before_dispatch")
            assert before_dispatch is not None
            fence = before_dispatch()
            if fence is not None:
                with fence:
                    pass
            raise RuntimeError("local_fixture_response_lost")

        original_budget_admit = GatewayRouteBudget.admit

        def refuse_budget_admission(_budget, _dispatch):
            raise RuntimeError("local_fixture_budget_admission_refused")

        reservation_ids_before_refusal = set(ledger.snapshot().compute_reservations)
        monkeypatch.setattr(GatewayRouteBudget, "admit", refuse_budget_admission)
        with pytest.raises(RuntimeError) as refused:
            await verify_selected_tool(
                config=config,
                budget=budget,
                dispatch_admission=admit_tool_probe,
            )
        assert not isinstance(refused.value, FallbackDispatchOutcomeUnknown)
        assert set(ledger.snapshot().compute_reservations) == reservation_ids_before_refusal
        monkeypatch.setattr(GatewayRouteBudget, "admit", original_budget_admit)
        approved.clear()

        lost_attempts: list[GatewayDispatch] = []

        def admit_lost_probe(dispatch: GatewayDispatch) -> AbstractContextManager[None]:
            assert dispatch.operation_binding == lost_binding
            lost_attempts.append(dispatch)
            return nullcontext()

        monkeypatch.setattr(GatewayLLMClient, "_post_json", lose_local_response)
        with pytest.raises(FallbackDispatchOutcomeUnknown) as unknown:
            await verify_selected_tool(
                config=config,
                budget=lost_budget,
                dispatch_admission=admit_lost_probe,
            )
        assert unknown.value.status == "unknown"
        [lost_dispatch] = lost_attempts
        unresolved = lost_budget.read_admitted(
            lost_dispatch.attempt_id,
            lost_dispatch.payload_sha256,
        )
        assert unresolved.status == "unknown"
        assert unresolved.reserved_amount == tariff.max_charge_usd
        assert ledger.snapshot().state.reserved[_LOST_TOOL_ACCOUNT] == tariff.max_charge_usd

        from polisyos.scientist.orchestration.llm.gateway_client import _HTTPError

        async def known_429_response(_client, **kwargs):
            before_dispatch = kwargs.get("_before_dispatch")
            assert before_dispatch is not None
            fence = before_dispatch()
            if fence is not None:
                with fence:
                    pass
            raise RuntimeError("local_fixture_http_response") from _HTTPError(
                "local fixture rate limit", 429, retry_after_s=0
            )

        rate_limit_attempts: list[GatewayDispatch] = []

        def admit_rate_limited_probe(dispatch: GatewayDispatch) -> AbstractContextManager[None]:
            assert dispatch.operation_binding == rate_limit_binding
            rate_limit_attempts.append(dispatch)
            return nullcontext()

        monkeypatch.setattr(GatewayLLMClient, "_post_json", known_429_response)
        with pytest.raises(
            LLMSettlementOwnershipError,
            match="gateway_probe_provider_response_http_429",
        ) as rate_limited:
            await verify_selected_tool(
                config=config,
                budget=rate_limit_budget,
                dispatch_admission=admit_rate_limited_probe,
            )
        assert not isinstance(rate_limited.value, FallbackDispatchOutcomeUnknown)
        [rate_limit_dispatch] = rate_limit_attempts
        rate_limit_record = rate_limit_budget.read_admitted(
            rate_limit_dispatch.attempt_id,
            rate_limit_dispatch.payload_sha256,
        )
        assert rate_limit_record.status == "unknown"
        assert rate_limit_record.reserved_amount == tariff.max_charge_usd
        assert ledger.snapshot().state.reserved[_RATE_LIMIT_TOOL_ACCOUNT] == tariff.max_charge_usd
        monkeypatch.setattr(GatewayLLMClient, "_post_json", original_post_json)

        measured = await verify_selected_tool(
            config=config,
            budget=budget,
            dispatch_admission=admit_tool_probe,
        )
        [dispatch] = approved
        assert measured.tool_calls is not None
        assert measured.tool_calls[0].name == _TOOL_PROBE_NAME
        assert measured.tool_calls[0].arguments == _TOOL_PROBE_ARGUMENTS
        record = budget.read_admitted(dispatch.attempt_id, dispatch.payload_sha256)
        assert record.selected_observation_ref is not None
        stored_probe = json.loads(cas.get_bytes(record.selected_observation_ref))
        assert stored_probe["finish_reason"] == "tool_calls"
        assert stored_probe["tool_calls"] == [
            {
                "id": "call_probe_01",
                "name": _TOOL_PROBE_NAME,
                "arguments": _TOOL_PROBE_ARGUMENTS,
            }
        ]
        proof = load_provider_verification(
            provider="primary",
            model_id=_MODEL,
            profile_id="primary",
        )
        assert proof is not None and proof.verified_capabilities == ["chat", "tool_calling"]
        assert proof.successful_probe_observations[1].tools_sha256 == dispatch.tools_sha256
        assert budget.reconcile_capability_observation(proof)

        from polisyos.scientist.orchestration.llm.factory import _require_operation_dispatch
        from polisyos.scientist.orchestration.llm.prepared_request import freeze_wire_object

        consumer_request = {**synthetic, "max_tokens": 1}

        def consumer_dispatch(
            request: dict[str, object],
        ) -> tuple[LLMProducerOperationBinding, GatewayDispatch]:
            wire = config._completion_bytes(_MODEL, request)
            request_json = json.dumps(request, ensure_ascii=False, sort_keys=True)
            binding_for_request = binding.model_copy(
                update={
                    "operation_ref": _operation_ref(
                        cas,
                        "test.policy_operation",
                        "selected-tool-consumer",
                    ),
                    "input_refs": (_operation_ref(cas, "test.consumer_input", request_json),),
                    "input_sha256": "sha256:" + sha256(wire).hexdigest(),
                    "result_schema_ref": _operation_ref(
                        cas,
                        "test.consumer_schema",
                        json.dumps(
                            {
                                "tools": request["tools"],
                                "tool_choice": request.get("tool_choice"),
                            },
                            ensure_ascii=False,
                            sort_keys=True,
                        ),
                    ),
                    "consumer_ref": _operation_ref(cas, "test.consumer", "selected-tool-consumer"),
                    "permission_ref": _operation_ref(
                        cas, "test.permission", "selected-tool-consumer-local"
                    ),
                    "operation_id": "selected-tool-consumer",
                    "spend_identity": "policy-case-budget",
                }
            )
            tools_sha256 = sha256(
                freeze_wire_object(
                    {"tools": request["tools"], "tool_choice": request.get("tool_choice")}
                )
            ).hexdigest()
            return binding_for_request, GatewayDispatch(
                url=url,
                provider="primary",
                model=_MODEL,
                primary=True,
                timeout_s=4,
                requires_tools=True,
                requires_response_format=False,
                attempt_id="f" * 32,
                payload_sha256=sha256(wire).hexdigest(),
                request_size_bytes=len(wire),
                max_completion_tokens=request["max_tokens"],
                operation_binding=binding_for_request,
                estimated_prompt_tokens=proof.largest_successful_context_tokens - 1,
                tools_sha256=tools_sha256,
            )

        consumer_binding, selected_dispatch = consumer_dispatch(consumer_request)
        consumer_budget = replace(
            budget,
            operation_binding=consumer_binding,
        )
        _require_operation_dispatch(config, consumer_binding, selected_dispatch, consumer_budget)
        for changed_request in (
            {
                **consumer_request,
                "tool_choice": "auto",
            },
            {
                **consumer_request,
                "tools": [
                    {
                        **consumer_request["tools"][0],
                        "function": {
                            **consumer_request["tools"][0]["function"],
                            "name": "different_tool",
                        },
                    }
                ],
            },
        ):
            changed_binding, changed_dispatch = consumer_dispatch(changed_request)
            with pytest.raises(
                LLMSettlementOwnershipError,
                match="gateway_operation_capability_unverified",
            ):
                _require_operation_dispatch(
                    config,
                    changed_binding,
                    changed_dispatch,
                    replace(consumer_budget, operation_binding=changed_binding),
                )
        wrong_request = {**consumer_request, "user": "a different bound request"}
        _wrong_binding, wrong_dispatch = consumer_dispatch(wrong_request)
        with pytest.raises(
            LLMSettlementOwnershipError, match="gateway_operation_dispatch_mismatch"
        ):
            _require_operation_dispatch(config, consumer_binding, wrong_dispatch, consumer_budget)
        other_operation_binding = consumer_binding.model_copy(
            update={"operation_id": "another-operation"}
        )
        with pytest.raises(
            LLMSettlementOwnershipError, match="gateway_operation_dispatch_mismatch"
        ):
            _require_operation_dispatch(
                config,
                consumer_binding,
                replace(selected_dispatch, operation_binding=other_operation_binding),
                consumer_budget,
            )

        from polisyos.scientist.orchestration.llm.factory import create_traced_gateway_client

        actual_consumer_budget = replace(
            consumer_budget,
            operation_binding=consumer_binding.model_copy(update={"spend_identity": _TOOL_ACCOUNT}),
        )
        actual_consumer_binding = actual_consumer_budget.operation_binding
        assert actual_consumer_binding is not None
        actual_consumer_dispatches: list[GatewayDispatch] = []

        def admit_actual_consumer(dispatch: GatewayDispatch) -> AbstractContextManager[None]:
            assert dispatch.operation_binding == actual_consumer_binding
            actual_consumer_dispatches.append(dispatch)
            return nullcontext()

        actual_consumer = create_traced_gateway_client(
            model_name=_MODEL,
            config=config,
            dispatch_admission=admit_actual_consumer,
            allow_simulation=False,
            route_budgets={url: actual_consumer_budget},
            producer_operation_binding=actual_consumer_binding,
        )
        assert actual_consumer is not None
        received_before_consumer = len(list((root / "received").glob("*.json")))
        try:
            consumer_reply = await actual_consumer.generate(**consumer_request)
        finally:
            await actual_consumer.aclose()
        [actual_dispatch] = actual_consumer_dispatches
        assert consumer_reply.tool_calls is not None
        assert consumer_reply.tool_calls[0].name == _TOOL_PROBE_NAME
        assert consumer_reply.tool_calls[0].arguments == _TOOL_PROBE_ARGUMENTS
        received_after_consumer = len(list((root / "received").glob("*.json")))
        assert received_after_consumer == received_before_consumer + 1
        actual_record = actual_consumer_budget.read_admitted(
            actual_dispatch.attempt_id,
            actual_dispatch.payload_sha256,
        )
        assert actual_record.status == "reserved"
        assert actual_record.reserved_amount == tariff.max_charge_usd
        actual_consumer_budget.settle(
            SignedGatewayProviderReceipt.model_validate_json(
                (root / "receipts" / f"{actual_dispatch.attempt_id}.json").read_bytes()
            )
        )
        assert ledger.snapshot().state.reserved[_TOOL_ACCOUNT] == tariff.max_charge_usd

        async def refuse_unqualified_consumer(
            request: dict[str, object], operation_id: str
        ) -> None:
            wire = config._completion_bytes(_MODEL, request)
            unqualified_binding = actual_consumer_binding.model_copy(
                update={
                    "operation_ref": _operation_ref(cas, "test.policy_operation", operation_id),
                    "input_refs": (
                        _operation_ref(
                            cas,
                            "test.consumer_input",
                            json.dumps(request, ensure_ascii=False, sort_keys=True),
                        ),
                    ),
                    "input_sha256": "sha256:" + sha256(wire).hexdigest(),
                    "result_schema_ref": _operation_ref(
                        cas,
                        "test.consumer_schema",
                        json.dumps(
                            {
                                "tools": request["tools"],
                                "tool_choice": request.get("tool_choice"),
                            },
                            ensure_ascii=False,
                            sort_keys=True,
                        ),
                    ),
                    "operation_id": operation_id,
                }
            )
            unqualified_budget = replace(
                actual_consumer_budget,
                operation_binding=unqualified_binding,
            )
            unqualified_client = create_traced_gateway_client(
                model_name=_MODEL,
                config=config,
                dispatch_admission=lambda _dispatch: nullcontext(),
                allow_simulation=False,
                route_budgets={url: unqualified_budget},
                producer_operation_binding=unqualified_binding,
            )
            assert unqualified_client is not None
            before = len(list((root / "received").glob("*.json")))
            before_reservations = set(ledger.snapshot().compute_reservations)
            try:
                with pytest.raises(
                    LLMSettlementOwnershipError,
                    match="gateway_operation_capability_unverified",
                ):
                    await unqualified_client.generate(**request)
            finally:
                await unqualified_client.aclose()
            assert len(list((root / "received").glob("*.json"))) == before
            assert set(ledger.snapshot().compute_reservations) == before_reservations

        await refuse_unqualified_consumer(
            {**consumer_request, "tool_choice": "auto"},
            "selected-tool-consumer-auto",
        )
        different_tool_request = {
            **consumer_request,
            "tools": [
                {
                    **consumer_request["tools"][0],
                    "function": {
                        **consumer_request["tools"][0]["function"],
                        "name": "different_tool",
                    },
                }
            ],
        }
        await refuse_unqualified_consumer(
            different_tool_request,
            "selected-tool-consumer-different-tool",
        )

        # Even another valid identifier changes what the provider returned.
        # A pinned content-only event cannot establish a structured action.
        [original_call] = measured.tool_calls
        event = measured.settlement.event
        assert event.structured_response_digest
        for altered_response in (
            replace(measured.response, tool_calls=[replace(original_call, id="other-call")]),
            replace(measured.response, tool_calls=[replace(original_call, name="other")]),
            replace(measured.response, tool_calls=[replace(original_call, arguments={"value": 8})]),
            replace(measured.response, tool_calls=[original_call, original_call]),
            replace(measured.response, tool_calls=[]),
            replace(measured.response, raw={"choices": [{"finish_reason": "stop"}]}),
        ):
            assert altered_response.content == measured.content
            with pytest.raises(ValueError, match="gateway_capability"):
                budget.bind_capability_observation(
                    proof, reply=replace(measured, response=altered_response)
                )
        legacy = replace(event, structured_response_digest=None)
        legacy_ack = replace(measured.settlement.ack, payload_digest=legacy.payload_digest)
        legacy_settlement = replace(measured.settlement, event=legacy, ack=legacy_ack)
        with pytest.raises(ValueError, match="gateway_capability"):
            budget.bind_capability_observation(
                proof, reply=replace(measured, settlement=legacy_settlement)
            )
        assert budget.reconcile_capability_observation(proof)
        budget.settle(
            SignedGatewayProviderReceipt.model_validate_json(
                (root / "receipts" / f"{dispatch.attempt_id}.json").read_bytes()
            )
        )

        wrong_schema = proof.model_copy(deep=True)
        wrong_schema.successful_probe_observations[1].tools_sha256 = "d" * 64
        with pytest.raises(ValueError, match="capability_measurement_mismatch"):
            budget.bind_capability_observation(wrong_schema, reply=measured)

        def current_tool_capability() -> bool:
            return is_model_profile_capability_verified(
                profile_id="primary",
                provider="primary",
                model_id=_MODEL,
                base_url=url,
                requested_capabilities=("tool_calling",),
                input_bytes=dispatch.request_size_bytes,
                context_tokens=proof.largest_successful_context_tokens,
                tools_sha256=dispatch.tools_sha256,
                reconcile=budget.reconcile_capability_observation,
            )

        assert current_tool_capability()
        for mode in ("wrong-tool", "wrong-arguments", "bad-finish", "duplicate-tool"):
            (root / "response-mode").write_text(mode)
            wrong_binding = binding.model_copy(update={"operation_id": f"tool-probe-{mode}"})
            wrong_budget = replace(budget, operation_binding=wrong_binding)
            malformed: list[GatewayDispatch] = []

            def reject_malformed_probe(
                selected_dispatch: GatewayDispatch,
                selected_binding: LLMProducerOperationBinding = wrong_binding,
                log: list[GatewayDispatch] = malformed,
            ) -> AbstractContextManager[None]:
                assert selected_dispatch.operation_binding == selected_binding
                log.append(selected_dispatch)
                return nullcontext()

            reason = (
                "finish"
                if mode == "bad-finish"
                else "count"
                if mode == "duplicate-tool"
                else "call"
            )
            with pytest.raises(
                LLMSettlementOwnershipError, match=f"probe_response_unverified_{reason}$"
            ):
                await verify_selected_tool(
                    config=config,
                    budget=wrong_budget,
                    dispatch_admission=reject_malformed_probe,
                )
            [malformed_dispatch] = malformed
            # Retain the old event for audit. Its exact capability must lose
            # admission after a later malformed answer for the same purpose.
            latest = load_provider_verification(
                provider="primary", model_id=_MODEL, profile_id="primary"
            )
            assert latest is not None and latest.diagnostic_only
            assert not current_tool_capability()
            history = _load_provider_verification_history(
                provider="primary", model_id=_MODEL, profile_id="primary", base_dir=None
            )
            assert history is not None
            assert any(row.verification == proof for row in history)
            assert budget.reconcile_capability_observation(proof)
            assert any(
                item.physical_attempt_id == malformed_dispatch.attempt_id
                and item.failure_code == f"response_unverified_{reason}"
                and item.tools_sha256 == dispatch.tools_sha256
                for row in history
                for item in row.failed_probe_observations or []
            )
            wrong_budget.settle(
                SignedGatewayProviderReceipt.model_validate_json(
                    (root / "receipts" / f"{malformed_dispatch.attempt_id}.json").read_bytes()
                )
            )

        snapshot = FileBudgetLedger(tmp_path / "tool-budget.json").snapshot()
        assert snapshot.state.spent[_TOOL_ACCOUNT] == Decimal("0.030")
        assert snapshot.state.reserved[_TOOL_ACCOUNT] == 0
        assert snapshot.state.reserved[_LOST_TOOL_ACCOUNT] == Decimal("0.005")
        assert snapshot.state.reserved[_RATE_LIMIT_TOOL_ACCOUNT] == Decimal("0.005")
        assert len(snapshot.compute_reservations) == 8
    finally:
        (root / "stop").touch()
        worker.join(timeout=5)
        if worker.is_alive():
            worker.kill()
            worker.join(timeout=5)
    assert worker.exitcode == 0


@pytest.mark.asyncio
async def test_budget_comparison_schema_probe_roundtrips_bound_profile_and_answer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify the new finite response through the selected local provider route."""
    from polisyos.core.artifacts import (
        ArtifactGovernanceInfo,
        FileSystemCAS,
        PutOptions,
        SchemaInfo,
    )
    from polisyos.core.contracts import SelectedArtifactRef
    from polisyos.core.llm import ContextProbeProfile, LLMProducerOperationBinding
    from polisyos.scientist.orchestration.engine import BudgetLimit, BudgetState, FileBudgetLedger
    from polisyos.scientist.orchestration.llm.dispatch_budget import (
        GatewayRouteBudget,
        SignedGatewayProviderReceipt,
    )
    from polisyos.scientist.orchestration.llm.factory import (
        GatewayLLMConfig,
        _probe_answer_failure,
        verify_selected_chat,
    )
    from polisyos.scientist.orchestration.llm.fallback_router import GatewayDispatch
    from polisyos.scientist.orchestration.llm.prepared_request import freeze_wire_object
    from polisyos.scientist.orchestration.llm.profiles import ModelProfile, ModelProfileRegistry
    from polisyos.scientist.orchestration.llm.provider_verification import (
        load_provider_verification,
    )

    root = tmp_path / "budget-context-provider"
    root.mkdir()
    (root / "release-success").touch()
    worker = multiprocessing.get_context("spawn").Process(target=_serve_metered_model, args=(root,))
    worker.start()
    try:
        endpoints = json.loads(await _read_when_present(root / "ready.json", timeout=45))
        url = endpoints["primary"]["url"]
        registry = ModelProfileRegistry()
        monkeypatch.setattr(ModelProfileRegistry, "_instance", registry)
        monkeypatch.setenv("POLISYOS_PROVIDER_VERIFICATION_DIR", str(tmp_path / "budget-proofs"))
        registry.register(
            ModelProfile(
                profile_id="primary",
                display_name="Local budget-probe model",
                provider="primary",
                model_id=_MODEL,
                base_url=url,
            )
        )
        config = GatewayLLMConfig(
            base_url=url,
            api_key="",
            timeout_s=4,
            max_retries=0,
            default_provider="primary",
            cache_maxsize=0,
            profile_registry=registry,
        )
        profile_fingerprint, endpoint_fingerprint = config.profile_fingerprints("primary")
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
            max_request_bytes=6_000,
        )
        cas = FileSystemCAS(tmp_path / "budget-context-cas")

        def put(kind: str, value: object) -> SelectedArtifactRef:
            ref = cas.put_json(
                value,
                PutOptions(
                    kind=kind,
                    media_type="application/json",
                    schema=SchemaInfo(name=kind, version="1"),
                    governance=ArtifactGovernanceInfo(classification="restricted"),
                ),
                return_selected_profile=True,
            )
            return SelectedArtifactRef.model_validate(ref, from_attributes=True)

        account = "budget-context-schema-probe-account"
        operation = put(
            "scientist.gateway.schema_probe",
            {"context_probe": spec.model_dump(mode="json")},
        )
        binding = LLMProducerOperationBinding(
            operation_ref=operation,
            input_refs=(put("test.synthetic_context_input", {"source_ids": labels}),),
            input_sha256=config.completion_input_sha256(model_name=_MODEL, request=request),
            result_schema_ref=put("test.synthetic_context_schema", request["response_format"]),
            consumer_ref=put("test.synthetic_context_consumer", {"role": "probe"}),
            permission_ref=put("test.synthetic_context_permission", {"purpose": "local_probe"}),
            operation_id="context-budget-probe-v1",
            profile_id="primary",
            profile_fingerprint=profile_fingerprint,
            endpoint_fingerprint=endpoint_fingerprint,
            spend_identity=account,
        )
        ledger = FileBudgetLedger(tmp_path / "budget-context-ledger.json")
        ledger.load_or_bootstrap(
            BudgetState(limits={account: BudgetLimit(key=account, max_usd=Decimal("0.020"))})
        )
        tariff = _route_tariff("primary", endpoints["primary"]).model_copy(
            update={
                "max_charge_usd": Decimal("0.010"),
                "max_request_bytes": 6_000,
                "max_completion_tokens": spec.max_completion_tokens,
                "response_format_allowed": True,
            }
        )
        budget = GatewayRouteBudget(
            ledger=ledger,
            cas=cas,
            tariff=tariff,
            budget_key=account,
            attempt_number=1,
            operation_binding=binding,
        )
        admitted: list[GatewayDispatch] = []

        def admit(dispatch: GatewayDispatch):
            assert dispatch.operation_binding == binding
            assert dispatch.requires_json_schema
            assert (
                dispatch.format_sha256
                == sha256(freeze_wire_object(request["response_format"])).hexdigest()
            )
            admitted.append(dispatch)
            return nullcontext()

        reply = await verify_selected_chat(
            config=config,
            budget=budget,
            dispatch_admission=admit,
        )
        [dispatch] = admitted
        assert _probe_answer_failure(request, reply.content) is None
        proof = load_provider_verification(
            provider="primary",
            model_id=_MODEL,
            profile_id="primary",
        )
        assert proof is not None and proof.verified_capabilities == ["chat", "json_schema"]
        assert proof.successful_probe_observations[1].format_sha256 == dispatch.format_sha256
        assert budget.reconcile_capability_observation(proof)
        budget.settle(
            SignedGatewayProviderReceipt.model_validate_json(
                (root / "receipts" / f"{dispatch.attempt_id}.json").read_bytes()
            )
        )
    finally:
        (root / "stop").touch()
        worker.join(timeout=5)
        if worker.is_alive():
            worker.kill()
            worker.join(timeout=5)
    assert worker.exitcode == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("large_chat", [False, True])
async def test_two_stage_probe_grant_is_reopened_before_each_physical_send(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    large_chat: bool,
) -> None:
    """Exercise both permission stages through actual HTTP and a fresh ledger owner."""
    from polisyos.core.artifacts import (
        ArtifactGovernanceInfo,
        FileSystemCAS,
        PutOptions,
        SchemaInfo,
    )
    from polisyos.core.contracts import SelectedArtifactRef
    from polisyos.core.llm import LLMProducerOperationBinding, LLMSettlementOwnershipError
    from polisyos.scientist.orchestration.engine import BudgetLimit, BudgetState, FileBudgetLedger
    from polisyos.scientist.orchestration.llm.dispatch_budget import GatewayRouteBudget
    from polisyos.scientist.orchestration.llm.factory import (
        GatewayLLMConfig,
        verify_selected_chat,
        verify_selected_tool,
    )
    from polisyos.scientist.orchestration.llm.probe_admission import (
        GRANT_KIND,
        LiveProbeGrant,
        ProbeSelection,
    )
    from polisyos.scientist.orchestration.llm.profiles import ModelProfile, ModelProfileRegistry
    from polisyos.scientist.orchestration.llm.provider_verification import (
        load_provider_verification,
    )

    root = tmp_path / "provider"
    root.mkdir()
    (root / "release-success").touch()
    worker = multiprocessing.get_context("spawn").Process(target=_serve_metered_model, args=(root,))
    worker.start()
    try:
        endpoints = json.loads(await _read_when_present(root / "ready.json", timeout=45))
        url = endpoints["primary"]["url"]
        registry = ModelProfileRegistry()
        monkeypatch.setattr(ModelProfileRegistry, "_instance", registry)
        monkeypatch.setenv("POLISYOS_PROVIDER_VERIFICATION_DIR", str(tmp_path / "proofs"))
        registry.register(
            ModelProfile(
                profile_id="primary",
                display_name="Local",
                provider="primary",
                model_id=_MODEL,
                base_url=url,
            )
        )
        selection = tmp_path / "operator-selection.json"
        monkeypatch.setenv("POLISYOS_LLM_GATEWAY_API_KEY", "sk-local-only-probe-fixture")
        configured = GatewayLLMConfig.from_env(probe_selection_path=selection)
        assert configured is not None and configured.current_probe_grant is not None
        config = GatewayLLMConfig(
            base_url=url,
            default_provider="primary",
            api_key="",
            timeout_s=4,
            max_retries=0,
            profile_registry=registry,
            current_probe_grant=configured.current_probe_grant,
        )
        fp, ep = config.profile_fingerprints("primary")
        cas = FileSystemCAS(tmp_path / "scoped-cas")
        ledger = FileBudgetLedger(tmp_path / "scoped-ledger.json")
        cap = Decimal("0.02")
        ledger.load_or_bootstrap(
            BudgetState(
                limits={key: BudgetLimit(key=key, max_usd=cap) for key in (_ACCOUNT, _TOOL_ACCOUNT)}
            )
        )
        now = datetime.now(UTC)

        def prepare(*, prior: str | None = None, **override: object) -> GatewayRouteBudget:
            account = _ACCOUNT if prior is None else _TOOL_ACCOUNT
            request = (
                config.synthetic_chat_probe(profile="large" if large_chat else "standard")
                if prior is None
                else config.synthetic_tool_probe()
            )
            op = "scientist.gateway.chat_probe" if prior is None else "scientist.gateway.tool_probe"
            operation_id = op + ("-large" if large_chat else "")
            tariff = _route_tariff("primary", endpoints["primary"]).model_copy(
                update={
                    "max_charge_usd": Decimal("0.01"),
                    "max_request_bytes": 6000,
                    "max_completion_tokens": request["max_tokens"],
                    "tools_allowed": prior is not None,
                }
            )
            proposed = GatewayRouteBudget(ledger, cas, tariff, account, 1)
            digest = config.completion_input_sha256(model_name=_MODEL, request=request)
            row = ProbeSelection(
                operation_kind=op,
                operation_id=operation_id,
                profile_id="primary",
                input_sha256=digest,
                profile_fingerprint=fp,
                endpoint_fingerprint=ep,
                tariff_sha256=proposed._profile(),
                connection_attempt=prior,
            )
            grant = LiveProbeGrant(
                schema_version=GRANT_KIND,
                issuer="operator",
                purpose="connection" if prior is None else "functional",
                issued_at=datetime.now(UTC) if prior else now - timedelta(minutes=1),
                expires_at=now + timedelta(minutes=5),
                ledger_id=ledger.snapshot().ledger_id,
                spend_identity=account,
                max_usd=cap,
                selections=(row,),
            ).model_dump(mode="json")
            for field in ("endpoint_fingerprint", "input_sha256"):
                if field in override:
                    grant["selections"][0][field] = override.pop(field)
            grant.update(override)
            ref = cas.put_json(
                grant,
                PutOptions(
                    kind=GRANT_KIND,
                    media_type="application/json",
                    schema=SchemaInfo(name=GRANT_KIND, version="1"),
                    governance=ArtifactGovernanceInfo(classification="restricted"),
                ),
                return_selected_profile=True,
            )
            active = SelectedArtifactRef.model_validate(ref, from_attributes=True)
            selection.write_text(active.model_dump_json())
            binding = LLMProducerOperationBinding(
                operation_ref=_operation_ref(cas, op, "test"),
                input_refs=(_operation_ref(cas, "test.input", digest),),
                input_sha256=digest,
                result_schema_ref=_operation_ref(cas, "test.schema", "synthetic"),
                consumer_ref=_operation_ref(cas, "test.consumer", op),
                permission_ref=active,
                operation_id=operation_id,
                profile_id="primary",
                profile_fingerprint=fp,
                endpoint_fingerprint=ep,
                spend_identity=account,
            )
            return replace(proposed, operation_binding=binding)

        def count() -> int:
            return len(list((root / "received").glob("*.json")))

        def admit(_dispatch):
            return nullcontext()

        for override in (
            {"expires_at": (now - timedelta(seconds=1)).isoformat()},
            {"expires_at": (now + timedelta(hours=2)).isoformat()},
            {"endpoint_fingerprint": "sha256:" + "1" * 64},
            {"input_sha256": "sha256:" + "2" * 64},
            {"max_usd": "0.04"},
            {"ledger_id": "unrelated"},
            {"purpose": "functional"},
        ):
            budget = prepare(**override)
            with pytest.raises(
                LLMSettlementOwnershipError, match="gateway_probe_grant_not_admitted"
            ):
                await verify_selected_chat(config=config, budget=budget, dispatch_admission=admit)
        budget = prepare()
        if large_chat:
            from polisyos.scientist.orchestration.engine.budget_ledger import (
                BudgetLedgerPhysicalAttemptPolicy,
            )

            budget = replace(
                budget,
                physical_attempt_policy=BudgetLedgerPhysicalAttemptPolicy(
                    scope_id="chat-probe-physical",
                    max_attempts=2,
                    deadline_utc=datetime.now(UTC) + timedelta(minutes=5),
                ),
            )
        saved = selection.read_bytes()
        selection.unlink()
        with pytest.raises(LLMSettlementOwnershipError, match="gateway_probe_grant_not_current"):
            await verify_selected_chat(config=config, budget=budget, dispatch_admission=admit)
        selection.write_text("{}")
        with pytest.raises(LLMSettlementOwnershipError, match="gateway_probe_grant_not_current"):
            await verify_selected_chat(config=config, budget=budget, dispatch_admission=admit)
        selection.write_bytes(saved)
        changed = replace(budget, tariff=budget.tariff.model_copy(update={"tariff_id": "other"}))
        with pytest.raises(LLMSettlementOwnershipError, match="gateway_probe_grant_not_admitted"):
            await verify_selected_chat(config=config, budget=changed, dispatch_admission=admit)
        assert count() == 0 and not ledger.snapshot().compute_reservations

        from polisyos.scientist.orchestration.llm.probe_admission import require_probe_grant

        assert budget.operation_binding is not None
        with pytest.raises(LLMSettlementOwnershipError, match="gateway_probe_https_required"):
            require_probe_grant(
                replace(
                    budget,
                    tariff=budget.tariff.model_copy(
                        update={"provider_route": "http://example.invalid/v1"}
                    ),
                ),
                budget.operation_binding,
                current=budget.operation_binding.permission_ref,
                completion_ceiling=64,
            )
        assert config.synthetic_chat_probe()["max_tokens"] == 64
        assert config.synthetic_chat_probe(profile="large")["max_tokens"] == 2048
        selected_ceiling = 2048 if large_chat else 64
        wrong_digest = replace(
            budget,
            operation_binding=budget.operation_binding.model_copy(
                update={"input_sha256": "sha256:" + "9" * 64}
            ),
        )
        with pytest.raises(
            LLMSettlementOwnershipError, match="gateway_operation_payload_binding_mismatch"
        ):
            await verify_selected_chat(config=config, budget=wrong_digest, dispatch_admission=admit)
        with pytest.raises(LLMSettlementOwnershipError, match="gateway_probe_grant_not_admitted"):
            require_probe_grant(
                budget,
                budget.operation_binding,
                current=budget.operation_binding.permission_ref,
                completion_ceiling=64 if large_chat else 2048,
            )
        assert count() == 0
        reply = await verify_selected_chat(config=config, budget=budget, dispatch_admission=admit)
        attempt = reply.settlement.event.physical_attempt_id
        assert attempt and count() == 1
        assert reply.content == "11"
        assert reply.usage.completion_tokens == (80 if large_chat else 2)
        assert reply.settlement.event.operation_binding == budget.operation_binding
        assert reply.settlement.event.physical_payload_sha256 == (
            budget.operation_binding.input_sha256.removeprefix("sha256:")
        )
        assert budget.tariff.max_completion_tokens == selected_ceiling
        assert (
            load_provider_verification(provider="primary", model_id=_MODEL, profile_id="primary")
            is None
        )
        ledger = FileBudgetLedger(tmp_path / "scoped-ledger.json")
        with pytest.raises(LLMSettlementOwnershipError, match="gateway_probe_grant_not_admitted"):
            await verify_selected_tool(
                config=config, budget=prepare(prior="e" * 32), dispatch_admission=admit
            )
        with pytest.raises(LLMSettlementOwnershipError, match="gateway_probe_grant_not_admitted"):
            await verify_selected_tool(
                config=config,
                budget=prepare(prior=attempt, issued_at=now.isoformat()),
                dispatch_admission=admit,
            )
        selection.write_bytes(saved)
        with pytest.raises(LLMSettlementOwnershipError, match="gateway_route_budget_inconsistent"):
            await verify_selected_chat(config=config, budget=budget, dispatch_admission=admit)
        assert count() == 1
        tool = prepare(prior=attempt)
        from tools.ops_runners.runtime_cli import main

        assert tool.operation_binding is not None
        (tmp_path / "operator.lock").touch()
        (tmp_path / "operation.json").write_text(tool.operation_binding.model_dump_json())
        (tmp_path / "tariff.json").write_text(tool.tariff.model_dump_json())
        for key, value in {
            "BASE_URL": url,
            "PROVIDER": "primary",
            "MAX_RETRIES": "0",
            "TIMEOUT_S": "4",
            "FALLBACK_URLS": "",
            "PRESET": "",
            "PRIVACY_SANITIZATION": "0",
        }.items():
            monkeypatch.setenv("POLISYOS_LLM_GATEWAY_" + key, value)
        argv = [
            "scientist",
            "provider-verify",
            "--probe-workspace",
            str(tmp_path),
            "--base-url",
            url,
            "--model-id",
            _MODEL,
            "--verification-dir",
            str(tmp_path / "proofs"),
            "--no-web-search",
        ]
        wrong = [("other" if value == _MODEL else value) for value in argv]
        assert await asyncio.to_thread(main, wrong) == 1
        assert count() == 1
        capsys.readouterr()
        code = await asyncio.to_thread(main, argv)
        captured = capsys.readouterr()
        assert code == 0, captured.err
        result = json.loads(captured.out)
        assert result["stage"] == "functional"
        assert result["reservation_status"] == "reserved"
        assert result["charge_status"] == "unknown" and result["charge_usd"] is None
        assert "sk-local-only" not in captured.out
        assert "prompt" not in captured.out
        assert count() == 2
        record = ledger.resolve_compute(tool._event_id(result["attempt_id"]))
        assert record and record.selected_observation_ref
        assert result["observation"] == record.selected_observation_ref.model_dump(mode="json")
        observed = json.loads(cas.get_bytes(record.selected_observation_ref))
        assert observed["tool_calls"][0]["arguments"] == {"value": 7}
        proof = load_provider_verification(
            provider="primary", model_id=_MODEL, profile_id="primary"
        )
        assert proof and tool.reconcile_capability_observation(proof)
        # A consumer with a separate spending account must select the exact
        # functional budget. It cannot borrow proof from another stage.
        consumer = replace(tool, budget_key="case-budget", operation_binding=None)
        assert not consumer.reconcile_capability_observation(proof)
        assert not replace(
            consumer, functional_probe_key=_ACCOUNT
        ).reconcile_capability_observation(proof)
        assert replace(
            consumer, functional_probe_key=_TOOL_ACCOUNT
        ).reconcile_capability_observation(proof)
        assert {r.key for r in ledger.snapshot().compute_reservations.values()} == {
            _ACCOUNT,
            _TOOL_ACCOUNT,
        }
    finally:
        (root / "stop").touch()
        worker.join(timeout=5)
        if worker.is_alive():
            worker.kill()
            worker.join(timeout=5)
    assert worker.exitcode == 0
