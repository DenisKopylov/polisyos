"""Check concurrent native Gateway admission against independent provider receipts."""

from __future__ import annotations

import asyncio
import json
import multiprocessing
import time
from contextlib import suppress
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
    from polisyos.core.security import AccessScope
    from polisyos.fabric.ingestion.source_rights import SourceRightsJournal, SourceUseRequest
    from polisyos.scientist.orchestration.llm.dispatch_budget import GatewayRouteTariff

_ACCOUNT = "shared-training-account"
_MODEL = "local-contract-meter-v32"
_SOURCE = "Controlled payload for the primary recipient only."
_SCALE = Decimal(1_000_000)
_CEILING_MICROS = 20_000
_PRIMARY_PROMPT = f"15 minus 4\n{_SOURCE}"
_NESTED_PROMPT = f"29 minus 8\n{_SOURCE}"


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
            formula, _source = request["messages"][-1]["content"].splitlines()
            left, right = map(int, formula.split(" minus "))
            result = left - right
            assert request["model"] == _MODEL
            stop_at = time.monotonic() + 15
            while route == "primary" and not (root / "release-success").exists():
                if time.monotonic() >= stop_at:
                    raise TimeoutError("local provider completion was not released")
                time.sleep(0.02)

            units = len(str(left)) + len(str(right))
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
            receipt = {
                "attempt_id": attempt,
                "payload_sha256": received_digest,
                "provider_route": f"http://127.0.0.1:{self.server.server_port}/{route}/v1",
                "model": _MODEL,
                "provider_request_id": provider_id,
                "prompt_tokens": units,
                "completion_tokens": len(str(result)),
                "cost_usd": str(Decimal(charged_micros) / _SCALE),
            }
            _publish(
                root / "receipts" / f"{attempt}.json",
                {
                    "receipt": receipt,
                    "signature": signs[route].sign(_json_bytes(receipt)).hex(),
                },
            )
            reply = _json_bytes(
                {
                    "id": provider_id,
                    "model": _MODEL,
                    "choices": [{"message": {"content": str(result)}}],
                    "usage": {"prompt_tokens": units, "completion_tokens": len(str(result))},
                }
            )
            with suppress(BrokenPipeError, ConnectionResetError):
                self.send_response(200)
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
    from polisyos.scientist.orchestration.llm.fallback_router import GatewayRouteUnavailable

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
        ledger.load_or_bootstrap(
            BudgetState(
                limits={
                    _ACCOUNT: BudgetLimit(key=_ACCOUNT, max_usd=tariff.max_charge_usd),
                }
            )
        )
        primary = GatewayRouteBudget(ledger, FileSystemCAS(cas_root), tariff, _ACCOUNT, 1)
        alternate = GatewayRouteBudget(
            ledger,
            primary.cas,
            _route_tariff("alternate", endpoints["alternate"]),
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
            with pytest.raises(
                LLMSettlementOwnershipError, match="source_grant_recipient_mismatch"
            ):
                await pending
        finally:
            if not pending.done():
                pending.cancel()
                with suppress(asyncio.CancelledError, LLMSettlementOwnershipError):
                    await pending
            await child.aclose()
            await parent.aclose()

        _, denied = trace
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
        assert snapshot.state.remaining(_ACCOUNT) == tariff.max_charge_usd - expected_usd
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
