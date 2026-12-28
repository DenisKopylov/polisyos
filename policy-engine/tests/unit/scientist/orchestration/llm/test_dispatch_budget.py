"""Tests for shared durable Gateway budget scopes."""

import asyncio
import json
import threading
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from polisyos.core.artifacts import ArtifactID, ArtifactRef, FileSystemCAS
from polisyos.core.contracts import SelectedArtifactRef
from polisyos.core.llm import (
    LLMProducerEvent,
    LLMProducerOperationBinding,
    LLMSettlementOwnershipError,
)
from polisyos.scientist.orchestration.engine.budget import BudgetLimit, BudgetState
from polisyos.scientist.orchestration.engine.budget_ledger import (
    BudgetLedgerComputeProviderDispatch,
    BudgetLedgerPhysicalAttemptPolicy,
    FileBudgetLedger,
)
from polisyos.scientist.orchestration.llm.dispatch_budget import (
    GatewayProviderReceipt,
    GatewayRouteBudget,
    GatewayRouteTariff,
    SignedGatewayProviderReceipt,
    validate_shared_gateway_route_budgets,
)
from polisyos.scientist.orchestration.llm.fallback_router import (
    EndpointConfig,
    FallbackDispatchOutcomeUnknown,
    FallbackDispatchUnrun,
    FallbackRouter,
    GatewayDispatch,
    GatewayRouteUnavailable,
)
from polisyos.scientist.orchestration.llm.gateway_client import GatewayLLMClient
from polisyos.scientist.orchestration.llm.prepared_request import freeze_wire_object
from polisyos.scientist.orchestration.llm.provider_verification import (
    ProviderCapabilityVerification,
    ProviderSyntheticProbeObservation,
    provider_endpoint_fingerprint,
    provider_profile_fingerprint,
)
from polisyos.scientist.orchestration.llm.request_profile import (
    ModelRequestIdentity,
    RequestWireFacts,
)

_ACCOUNT = "run:shared"
_CAP = Decimal("1.00")


def _tariff(
    route: str,
    *,
    maximum: Decimal = Decimal("0.25"),
    receipt_key: str | None = "a" * 64,
) -> GatewayRouteTariff:
    return GatewayRouteTariff(
        tariff_id=f"test:{route}",
        provider_route=route,
        model="fixture-model",
        provider_receipt_public_key=receipt_key,
        max_charge_usd=maximum,
        max_request_bytes=2_000,
        max_completion_tokens=100,
        max_timeout_s=30,
        tools_allowed=False,
        response_format_allowed=False,
    )


def _budget(
    ledger: FileBudgetLedger,
    route: str,
    *,
    maximum: Decimal = Decimal("0.25"),
    key: str = _ACCOUNT,
    operation_binding: LLMProducerOperationBinding | None = None,
) -> GatewayRouteBudget:
    return GatewayRouteBudget(
        ledger,
        object(),
        _tariff(route, maximum=maximum),
        key,
        1,
        operation_binding=operation_binding,
    )  # type: ignore[arg-type]


def _dispatch(
    tariff: GatewayRouteTariff,
    binding: LLMProducerOperationBinding,
    *,
    attempt_id: str,
    payload_sha256: str,
) -> GatewayDispatch:
    return GatewayDispatch(
        url=tariff.provider_route,
        provider=None,
        model=tariff.model,
        primary=True,
        timeout_s=10,
        requires_tools=False,
        requires_response_format=False,
        attempt_id=attempt_id,
        payload_sha256=payload_sha256,
        request_size_bytes=128,
        max_completion_tokens=20,
        operation_binding=binding,
    )


def _binding(
    *,
    spend_identity: str = _ACCOUNT,
    operation_id: str = "operation-1",
) -> LLMProducerOperationBinding:
    def selected_ref(kind: str, value: str) -> SelectedArtifactRef:
        digest = sha256(f"{kind}:{value}".encode()).hexdigest()
        return SelectedArtifactRef(
            artifact_id=ArtifactID.from_sha256_hex(digest),
            kind=kind,
            media_type="application/json",
            manifest_profile_sha256=f"sha256:{digest}",
        )

    return LLMProducerOperationBinding(
        operation_ref=selected_ref("test.operation", "demo"),
        input_refs=(selected_ref("test.input", "source"),),
        input_sha256=f"sha256:{sha256(b'input').hexdigest()}",
        result_schema_ref=selected_ref("test.schema", "result"),
        consumer_ref=selected_ref("test.consumer", "reader"),
        permission_ref=selected_ref("test.permission", "allowed"),
        profile_id="fixture",
        profile_fingerprint=f"sha256:{'c' * 64}",
        endpoint_fingerprint=f"sha256:{'d' * 64}",
        operation_id=operation_id,
        spend_identity=spend_identity,
    )


def _bootstrap(path: Path, *, key: str = _ACCOUNT, cap: Decimal = _CAP) -> FileBudgetLedger:
    ledger = FileBudgetLedger(path)
    ledger.load_or_bootstrap(BudgetState(limits={key: BudgetLimit(key=key, max_usd=cap)}))
    return ledger


def test_budget_facade_resolves_paid_unmeasured_size_without_receipt_key(monkeypatch) -> None:
    """Use reconciled context and a firm reserve without claiming receipt settlement."""
    import polisyos.scientist.orchestration.llm.dispatch_budget as dispatch_budget
    import polisyos.scientist.orchestration.llm.provider_verification as provider_verification
    from polisyos.scientist.orchestration.llm.dispatch_budget import _ObservedProbe

    route, model, provider, profile_id = (
        "https://gateway.example/v1",
        "fixture-model",
        "provider-test",
        "large_profile",
    )
    schema = {"type": "json_schema", "json_schema": {"name": "candidate-v1"}}
    format_sha256 = sha256(freeze_wire_object(schema)).hexdigest()
    endpoint = provider_endpoint_fingerprint(route)
    profile = provider_profile_fingerprint(
        profile_id=profile_id, provider=provider, model_id=model, base_url=route
    )
    identity = ModelRequestIdentity(
        profile_id=profile_id,
        provider=provider,
        model_id=model,
        endpoint_fingerprint=endpoint,
        profile_fingerprint=profile,
        response_format_sha256=format_sha256,
    )
    attempt_id, payload_digest, event_id = "a" * 32, "b" * 64, "probe-event-1"
    verification = ProviderCapabilityVerification(
        provider=provider,
        model_id=model,
        base_url=route,
        checked_at=datetime.now(UTC),
        profile_id=profile_id,
        diagnostic_only=False,
        endpoint_fingerprint=endpoint,
        profile_fingerprint=profile,
        model_available_verified=True,
        verified_capabilities=["json_schema"],
        successful_probe_observations=[
            ProviderSyntheticProbeObservation(
                capability="json_schema",
                input_bytes=65_536,
                context_tokens=3_661,
                probe_payload_sha256=payload_digest,
                physical_attempt_id=attempt_id,
                producer_event_id=event_id,
                format_sha256=format_sha256,
            )
        ],
    )
    observed = _ObservedProbe(
        event=LLMProducerEvent(
            event_id=event_id,
            request_digest="c" * 64,
            response_digest="d" * 64,
            model=model,
            provider=provider,
            amount=Decimal("0.01"),
            cost_origin="reported",
            physical_attempt_id=attempt_id,
            physical_payload_sha256=payload_digest,
        ),
        synthetic_answer="short successful answer",
        prompt_tokens=3_600,
        completion_tokens=61,
        verification=verification.model_dump(mode="json"),
    )
    raw = observed.model_dump_json().encode()
    ref = ArtifactRef(
        artifact_id=ArtifactID.from_sha256_hex(sha256(raw).hexdigest()),
        kind="scientist.gateway.capability_observation",
        media_type="application/json",
    )
    record = SimpleNamespace(selected_observation_ref=ref)

    class _CAS:
        def get_bytes(self, _ref: ArtifactRef) -> bytes:
            return raw

    class _Ledger:
        def resolve_compute(self, _event: str) -> SimpleNamespace:
            return record

        def load_for_admission(self, _key: str) -> tuple[BudgetState, Decimal]:
            return (
                BudgetState(limits={_ACCOUNT: BudgetLimit(key=_ACCOUNT, max_usd=Decimal("0.50"))}),
                Decimal("0.50"),
            )

    budget = GatewayRouteBudget(
        ledger=_Ledger(),  # type: ignore[arg-type]
        cas=_CAS(),  # type: ignore[arg-type]
        tariff=GatewayRouteTariff(
            tariff_id="large-profile-route",
            provider_route=route,
            model=model,
            provider_receipt_public_key=None,
            max_charge_usd=Decimal("0.40"),
            max_request_bytes=65_536,
            max_completion_tokens=8_192,
            max_timeout_s=30,
            tools_allowed=False,
            response_format_allowed=True,
        ),
        budget_key=_ACCOUNT,
        attempt_number=1,
    )
    monkeypatch.setattr(
        provider_verification, "load_provider_verification", lambda **_kwargs: verification
    )
    monkeypatch.setattr(
        provider_verification,
        "is_model_profile_capability_verified",
        lambda **kwargs: kwargs["reconcile"](verification),
    )
    monkeypatch.setattr(
        dispatch_budget.GatewayRouteBudget,
        "_reconcile_observation",
        lambda *_args, **_kwargs: True,
    )

    def inspect_wire(size: int) -> RequestWireFacts:
        body = json.dumps(
            {"messages": [{"role": "user", "content": "policy evidence"}], "max_tokens": size},
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        return RequestWireFacts(
            input_bytes=len(body),
            payload_sha256=sha256(body).hexdigest(),
            response_format_sha256=format_sha256,
        )

    resolution = budget.resolve_request_profile(
        identity=identity,
        estimated_prompt_tokens=1_000,
        context_margin_tokens=101,
        desired_completion_tokens=8_192,
        minimum_completion_tokens=128,
        inspect_wire=inspect_wire,
    )

    assert budget.tariff_sha256 == resolution.tariff_sha256
    assert resolution.completion_tokens == 2_560
    assert resolution.observed_completion_tokens == 61
    assert resolution.response_length_evidence == "permitted_unmeasured"
    assert resolution.maximum_attempt_charge_usd == Decimal("0.40")
    assert resolution.available_budget_usd == Decimal("0.50")
    assert resolution.payment_status == "not_established_before_dispatch"


def test_accepts_route_budgets_sharing_one_durable_account(tmp_path: Path) -> None:
    ledger = _bootstrap(tmp_path / "budget.json")
    primary = _budget(ledger, "https://primary.invalid/v1")
    alternate = _budget(FileBudgetLedger(tmp_path / "budget.json"), "https://alternate.invalid/v1")

    validate_shared_gateway_route_budgets(
        {
            primary.tariff.provider_route: primary,
            alternate.tariff.provider_route: alternate,
        }
    )


def test_unbound_request_digest_preserves_existing_ledger_identity(tmp_path: Path) -> None:
    budget = _budget(_bootstrap(tmp_path / "budget.json"), "https://primary.invalid/v1")
    attempt_id = "a" * 32
    payload_sha256 = "b" * 64
    expected = {
        "attempt_id": attempt_id,
        "payload_sha256": payload_sha256,
        "tariff_sha256": budget._profile(),
        "budget_key": _ACCOUNT,
    }

    actual = budget._request_digest(attempt_id, payload_sha256)

    assert (
        actual
        == sha256(
            json.dumps(expected, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        ).hexdigest()
    )


def test_bound_request_digest_commits_to_the_exact_operation(tmp_path: Path) -> None:
    ledger = _bootstrap(tmp_path / "budget.json")
    first = _budget(ledger, "https://primary.invalid/v1", operation_binding=_binding())
    changed = _budget(
        ledger,
        "https://primary.invalid/v1",
        operation_binding=_binding(operation_id="operation-2"),
    )

    first_digest = first._request_digest("a" * 32, "b" * 64)
    changed_digest = changed._request_digest("a" * 32, "b" * 64)

    assert first_digest != changed_digest


def test_route_budget_rejects_mismatched_scope_binding(tmp_path: Path) -> None:
    ledger = _bootstrap(tmp_path / "budget.json")
    binding = _binding()
    policy = BudgetLedgerPhysicalAttemptPolicy(
        scope_id="bound-route",
        max_attempts=1,
        deadline_utc=datetime.now(UTC) + timedelta(minutes=1),
        scope_binding_sha256="f" * 64,
    )

    with pytest.raises(ValueError, match="gateway_route_scope_binding_mismatch"):
        GatewayRouteBudget(
            ledger,
            object(),
            _tariff("https://primary.invalid/v1"),
            _ACCOUNT,
            1,
            operation_binding=binding,
            physical_attempt_policy=policy,
        )  # type: ignore[arg-type]


def test_shared_route_scope_rejects_binding_or_account_identity_mismatch(
    tmp_path: Path,
) -> None:
    ledger = _bootstrap(tmp_path / "budget.json")
    primary = _budget(ledger, "https://primary.invalid/v1", operation_binding=_binding())
    alternate = _budget(
        ledger,
        "https://alternate.invalid/v1",
        operation_binding=_binding(operation_id="operation-2"),
    )

    with pytest.raises(GatewayRouteUnavailable, match="gateway_route_budget_scope_mismatch"):
        validate_shared_gateway_route_budgets(
            {
                primary.tariff.provider_route: primary,
                alternate.tariff.provider_route: alternate,
            }
        )

    wrong_account_binding = _budget(
        ledger,
        "https://primary.invalid/v1",
        operation_binding=_binding(spend_identity="run:other"),
    )
    with pytest.raises(GatewayRouteUnavailable, match="gateway_route_budget_scope_mismatch"):
        validate_shared_gateway_route_budgets(
            {wrong_account_binding.tariff.provider_route: wrong_account_binding}
        )


def test_scoped_attempt_reopens_with_binding_and_cannot_be_downgraded(
    tmp_path: Path,
) -> None:
    ledger_path = tmp_path / "budget.json"
    cas_path = tmp_path / "cas"
    ledger = _bootstrap(ledger_path)
    tariff = _tariff("https://primary.invalid/v1")
    binding = _binding()
    payload_sha256 = "b" * 64
    dispatch = GatewayDispatch(
        url=tariff.provider_route,
        provider=None,
        model=tariff.model,
        primary=True,
        timeout_s=10,
        requires_tools=False,
        requires_response_format=False,
        attempt_id="a" * 32,
        payload_sha256=payload_sha256,
        request_size_bytes=128,
        max_completion_tokens=20,
        operation_binding=binding,
    )
    budget = GatewayRouteBudget(
        ledger,
        FileSystemCAS(cas_path),
        tariff,
        _ACCOUNT,
        1,
        operation_binding=binding,
    )

    budget.admit(dispatch)
    saved = ledger.resolve_compute(budget._event_id(dispatch.attempt_id))
    assert saved is not None and saved.provider_dispatch is not None
    assert saved.provider_dispatch.operation_binding == binding
    assert saved.provider_dispatch.payload_sha256 == payload_sha256

    reopened = GatewayRouteBudget(
        FileBudgetLedger(ledger_path),
        FileSystemCAS(cas_path),
        tariff,
        _ACCOUNT,
        1,
        operation_binding=binding,
    )
    assert reopened.mark_unknown(dispatch).status == "unknown"
    reopened_record = reopened.read_admitted(dispatch.attempt_id, dispatch.payload_sha256)
    assert reopened_record.provider_dispatch is not None
    assert reopened_record.provider_dispatch.operation_binding == binding

    unbound = GatewayRouteBudget(
        FileBudgetLedger(ledger_path),
        FileSystemCAS(cas_path),
        tariff,
        _ACCOUNT,
        1,
    )
    with pytest.raises(ValueError, match="compute_reservation_event_conflict"):
        unbound.ledger.reserve_compute_once(
            unbound._event_id(dispatch.attempt_id),
            budget._request_digest(dispatch.attempt_id, payload_sha256),
            _ACCOUNT,
            tariff.max_charge_usd,
            provider_dispatch=None,
        )
    with pytest.raises(
        LLMSettlementOwnershipError,
        match="gateway_route_budget_attempt_scope_mismatch",
    ):
        unbound.mark_unknown(dispatch)


def test_shared_physical_policy_stops_next_route_after_reopening(tmp_path: Path) -> None:
    path = tmp_path / "budget.json"
    cas = FileSystemCAS(tmp_path / "cas")
    ledger = _bootstrap(path)
    binding = _binding()
    policy = BudgetLedgerPhysicalAttemptPolicy(
        scope_id="whole-search", max_attempts=1, deadline_utc=datetime.now(UTC) + timedelta(hours=1)
    )
    primary_tariff = _tariff("https://primary.invalid/v1")
    primary = GatewayRouteBudget(
        ledger,
        cas,
        primary_tariff,
        _ACCOUNT,
        1,
        operation_binding=binding,
        physical_attempt_policy=policy,
    )
    alternate = replace(
        primary,
        ledger=FileBudgetLedger(path),
        tariff=_tariff("https://alternate.invalid/v1"),
    )
    validate_shared_gateway_route_budgets(
        {primary.tariff.provider_route: primary, alternate.tariff.provider_route: alternate}
    )
    with pytest.raises(GatewayRouteUnavailable, match="scope_mismatch"):
        validate_shared_gateway_route_budgets(
            {
                primary.tariff.provider_route: primary,
                alternate.tariff.provider_route: replace(
                    alternate,
                    physical_attempt_policy=policy.model_copy(update={"max_attempts": 2}),
                ),
            }
        )
    first = _dispatch(primary_tariff, binding, attempt_id="a" * 32, payload_sha256="b" * 64)
    primary.admit(first)
    saved = primary.read_admitted(first.attempt_id, first.payload_sha256)
    assert saved.provider_dispatch is not None
    assert saved.provider_dispatch.physical_attempt_policy == policy
    assert ledger.snapshot().schema_version == "1.10"
    primary.mark_unknown(first)
    second = _dispatch(alternate.tariff, binding, attempt_id="c" * 32, payload_sha256="b" * 64)
    with pytest.raises(FallbackDispatchUnrun, match="physical_attempt_limit"):
        alternate.admit(second)
    snapshot = FileBudgetLedger(path).snapshot()
    assert len(snapshot.compute_reservations) == 1
    assert snapshot.state.reserved[_ACCOUNT] == primary_tariff.max_charge_usd


@pytest.mark.asyncio
async def test_physical_scope_reaches_real_post_boundary_across_pages_and_routes(
    tmp_path: Path,
) -> None:
    observed: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            observed.append(json.loads(body)["messages"][-1]["content"])
            result = json.dumps(
                {"model": "fixture-model", "choices": [{"message": {"content": "ok"}}]}
            ).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(result)))
            self.end_headers()
            self.wfile.write(result)

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    path = tmp_path / "budget.json"
    ledger = _bootstrap(path)
    cas = FileSystemCAS(tmp_path / "cas")
    policy = BudgetLedgerPhysicalAttemptPolicy(
        scope_id="one-search", max_attempts=3, deadline_utc=datetime.now(UTC) + timedelta(hours=1)
    )
    logical_budget = None
    try:
        for index in range(4):
            route = f"http://127.0.0.1:{server.server_port}/{'primary' if index % 2 == 0 else 'alternate'}"
            endpoint = EndpointConfig(url=route, model="fixture-model", timeout_s=10)
            client = GatewayLLMClient(
                base_url=route, api_key="", model="fixture-model", timeout_s=10
            )
            request = client.prepare_cache_request(user=f"page-{index}", max_tokens=20)
            assert request.wire_payload is not None
            binding = _binding(operation_id=f"page-{index}").model_copy(
                update={"input_sha256": f"sha256:{sha256(request.wire_payload).hexdigest()}"}
            )
            budget = GatewayRouteBudget(
                FileBudgetLedger(path),
                cas,
                _tariff(route),
                _ACCOUNT,
                1,
                operation_binding=binding,
                physical_attempt_policy=policy,
            )
            if logical_budget is None:
                logical_budget = budget.operation_retry_budget()

            def admit(dispatch: GatewayDispatch, route_budget: GatewayRouteBudget = budget):
                route_budget.admit(dispatch)
                return nullcontext()

            router = FallbackRouter(
                [endpoint],
                operation_binding=binding,
                dispatch_admission=admit,
                dispatch_unknown=budget.mark_unknown,
            )
            if index < 3:
                async with logical_budget.async_scope():
                    reply = await router.generate(user=f"page-{index}", max_tokens=20)
                assert reply.content == "ok"
            else:
                # A new local scope represents process restart. The durable
                # operation has already consumed all three sends.
                async with budget.operation_retry_budget().async_scope():
                    with pytest.raises(FallbackDispatchUnrun, match="physical_attempt_limit"):
                        await router.generate(user=f"page-{index}", max_tokens=20)
        assert logical_budget is not None and logical_budget.attempts_used == 3
        snapshot = ledger.snapshot()
        assert observed == ["page-0", "page-1", "page-2"]
        assert len(snapshot.compute_reservations) == 3
        assert snapshot.state.reserved[_ACCOUNT] == Decimal("0.75")
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


@pytest.mark.asyncio
async def test_route_deadline_cancels_inflight_send_and_retains_one_unknown_reservation(
    tmp_path: Path,
) -> None:
    route = "https://primary.invalid/v1"
    base_client = GatewayLLMClient(base_url=route, api_key="", model="fixture-model")
    request = base_client.prepare_cache_request(user="deadline-bound", max_tokens=20)
    assert request.wire_payload is not None
    binding = _binding().model_copy(
        update={"input_sha256": f"sha256:{sha256(request.wire_payload).hexdigest()}"}
    )
    ledger = _bootstrap(tmp_path / "budget.json")
    policy = BudgetLedgerPhysicalAttemptPolicy(
        scope_id="deadline-bound-operation",
        max_attempts=1,
        deadline_utc=datetime.now(UTC) + timedelta(milliseconds=250),
    )
    budget = GatewayRouteBudget(
        ledger,
        FileSystemCAS(tmp_path / "cas"),
        _tariff(route),
        _ACCOUNT,
        1,
        operation_binding=binding,
        physical_attempt_policy=policy,
    )

    def admit(dispatch: GatewayDispatch):
        budget.admit(dispatch)
        return nullcontext()

    router = FallbackRouter(
        [EndpointConfig(url=route, model="fixture-model", timeout_s=10)],
        operation_binding=binding,
        dispatch_admission=admit,
        dispatch_unknown=budget.mark_unknown,
        operation_retry_budget=budget.operation_retry_budget(),
    )
    post_started = asyncio.Event()

    async def slow_post(**kwargs):
        before_dispatch = kwargs.get("_before_dispatch")
        assert before_dispatch is not None
        before_dispatch()
        post_started.set()
        await asyncio.sleep(1)
        return {}

    with patch(
        "polisyos.scientist.orchestration.llm.fallback_router.GatewayLLMClient._post_json",
        side_effect=slow_post,
    ):
        with pytest.raises(FallbackDispatchOutcomeUnknown):
            await router.generate(user="deadline-bound", max_tokens=20)
        assert post_started.is_set()
        with pytest.raises(FallbackDispatchUnrun):
            await router.generate(user="deadline-bound", max_tokens=20)

    snapshot = ledger.snapshot()
    assert len(snapshot.compute_reservations) == 1
    record = next(iter(snapshot.compute_reservations.values()))
    assert record.status == "unknown"
    assert record.reserved_amount == Decimal("0.25")
    assert snapshot.state.reserved[_ACCOUNT] == Decimal("0.25")


def test_legacy_compute_dispatch_serialization_omits_new_optional_fields() -> None:
    legacy = BudgetLedgerComputeProviderDispatch(profile_sha256="c" * 64, control_job_attempt=1)

    assert legacy.model_dump(mode="json") == {
        "profile_sha256": "c" * 64,
        "control_job_attempt": 1,
    }


def test_missing_receipt_key_must_be_explicitly_declared() -> None:
    tariff = _tariff("https://primary.invalid/v1", receipt_key=None)
    values = tariff.model_dump(mode="python")
    values.pop("provider_receipt_public_key")

    with pytest.raises(ValidationError):
        GatewayRouteTariff.model_validate(values)


def test_bound_diagnostic_without_receipt_key_keeps_full_hold_and_refuses_settlement(
    tmp_path: Path,
) -> None:
    ledger = _bootstrap(tmp_path / "budget.json")
    cas = FileSystemCAS(tmp_path / "cas")
    tariff = _tariff("https://primary.invalid/v1", receipt_key=None)
    binding = _binding()
    dispatch = GatewayDispatch(
        url=tariff.provider_route,
        provider=None,
        model=tariff.model,
        primary=True,
        timeout_s=10,
        requires_tools=False,
        requires_response_format=False,
        attempt_id="a" * 32,
        payload_sha256="b" * 64,
        request_size_bytes=128,
        max_completion_tokens=20,
        operation_binding=binding,
    )
    budget = GatewayRouteBudget(
        ledger,
        cas,
        tariff,
        _ACCOUNT,
        1,
        operation_binding=binding,
    )

    budget.admit(dispatch)
    unknown = budget.mark_unknown(dispatch)
    assert unknown.status == "unknown"
    assert ledger.snapshot().state.reserved[_ACCOUNT] == tariff.max_charge_usd
    assert ledger.snapshot().state.spent.get(_ACCOUNT, Decimal(0)) == Decimal(0)

    signed = SignedGatewayProviderReceipt(
        receipt=GatewayProviderReceipt(
            attempt_id=dispatch.attempt_id,
            payload_sha256=dispatch.payload_sha256,
            provider_route=tariff.provider_route,
            model=tariff.model,
            provider_request_id="unverified",
            prompt_tokens=2,
            completion_tokens=1,
            cost_usd="0.01",
        ),
        signature="0" * 128,
    )
    with pytest.raises(ValueError, match="gateway_provider_receipt_verification_key_missing"):
        budget.settle(signed)
    with pytest.raises(ValueError, match="gateway_provider_receipt_verification_key_missing"):
        budget.read_settled(dispatch.attempt_id)

    unbound = GatewayRouteBudget(ledger, cas, tariff, _ACCOUNT, 1)
    unbound_dispatch = GatewayDispatch(
        url=tariff.provider_route,
        provider=None,
        model=tariff.model,
        primary=True,
        timeout_s=10,
        requires_tools=False,
        requires_response_format=False,
        attempt_id="c" * 32,
        payload_sha256="d" * 64,
        request_size_bytes=128,
        max_completion_tokens=20,
    )
    with pytest.raises(GatewayRouteUnavailable, match="gateway_route_tariff_not_admitted"):
        unbound.admit(unbound_dispatch)


def test_distinct_scoped_operations_can_hold_concurrent_reservations_within_cap(
    tmp_path: Path,
) -> None:
    ledger = _bootstrap(tmp_path / "budget.json")
    cas = FileSystemCAS(tmp_path / "cas")
    primary_tariff = _tariff("https://primary.invalid/v1", maximum=Decimal("0.40"))
    alternate_tariff = _tariff("https://alternate.invalid/v1", maximum=Decimal("0.40"))
    primary_binding = _binding(operation_id="operation-primary")
    alternate_binding = _binding(operation_id="operation-alternate")
    primary = GatewayRouteBudget(
        ledger, cas, primary_tariff, _ACCOUNT, 1, operation_binding=primary_binding
    )
    alternate = GatewayRouteBudget(
        FileBudgetLedger(tmp_path / "budget.json"),
        cas,
        alternate_tariff,
        _ACCOUNT,
        1,
        operation_binding=alternate_binding,
    )

    primary.admit(
        _dispatch(primary_tariff, primary_binding, attempt_id="a" * 32, payload_sha256="b" * 64)
    )
    alternate.admit(
        _dispatch(
            alternate_tariff,
            alternate_binding,
            attempt_id="c" * 32,
            payload_sha256="d" * 64,
        )
    )

    snapshot = ledger.snapshot()
    assert snapshot.state.reserved[_ACCOUNT] == Decimal("0.80")
    assert len(snapshot.compute_reservations) == 2


def test_same_scoped_operation_cannot_retry_while_prior_attempt_is_unresolved(
    tmp_path: Path,
) -> None:
    ledger = _bootstrap(tmp_path / "budget.json")
    tariff = _tariff("https://primary.invalid/v1", maximum=Decimal("0.40"))
    binding = _binding(operation_id="operation-retry")
    budget = GatewayRouteBudget(
        ledger,
        FileSystemCAS(tmp_path / "cas"),
        tariff,
        _ACCOUNT,
        1,
        operation_binding=binding,
    )
    budget.admit(_dispatch(tariff, binding, attempt_id="a" * 32, payload_sha256="b" * 64))

    with pytest.raises(GatewayRouteUnavailable, match="gateway_route_budget_not_admitted"):
        budget.admit(_dispatch(tariff, binding, attempt_id="c" * 32, payload_sha256="d" * 64))

    snapshot = ledger.snapshot()
    assert snapshot.state.reserved[_ACCOUNT] == Decimal("0.40")
    assert len(snapshot.compute_reservations) == 1


def test_distinct_scoped_operation_is_denied_when_aggregate_holds_exceed_cap(
    tmp_path: Path,
) -> None:
    ledger = _bootstrap(tmp_path / "budget.json")
    cas = FileSystemCAS(tmp_path / "cas")
    first_tariff = _tariff("https://primary.invalid/v1", maximum=Decimal("0.60"))
    second_tariff = _tariff("https://alternate.invalid/v1", maximum=Decimal("0.50"))
    first_binding = _binding(operation_id="operation-first")
    second_binding = _binding(operation_id="operation-second")
    first = GatewayRouteBudget(
        ledger, cas, first_tariff, _ACCOUNT, 1, operation_binding=first_binding
    )
    second = GatewayRouteBudget(
        FileBudgetLedger(tmp_path / "budget.json"),
        cas,
        second_tariff,
        _ACCOUNT,
        1,
        operation_binding=second_binding,
    )
    first.admit(
        _dispatch(first_tariff, first_binding, attempt_id="a" * 32, payload_sha256="b" * 64)
    )

    with pytest.raises(GatewayRouteUnavailable, match="gateway_route_budget_not_admitted"):
        second.admit(
            _dispatch(
                second_tariff,
                second_binding,
                attempt_id="c" * 32,
                payload_sha256="d" * 64,
            )
        )

    snapshot = ledger.snapshot()
    assert snapshot.state.reserved[_ACCOUNT] == Decimal("0.60")
    assert len(snapshot.compute_reservations) == 1


def test_unknown_reservation_survives_restart_and_binds_the_next_history_to_same_cap(
    tmp_path: Path,
) -> None:
    ledger_path = tmp_path / "budget.json"
    ledger = _bootstrap(ledger_path)
    cas = FileSystemCAS(tmp_path / "cas")
    first_tariff = _tariff("https://primary.invalid/v1", maximum=Decimal("0.60"))
    next_tariff = _tariff("https://alternate.invalid/v1", maximum=Decimal("0.50"))
    first_binding = _binding(operation_id="history-search")
    next_binding = _binding(operation_id="history-review")
    first = GatewayRouteBudget(
        ledger, cas, first_tariff, _ACCOUNT, 1, operation_binding=first_binding
    )
    first_dispatch = _dispatch(
        first_tariff, first_binding, attempt_id="a" * 32, payload_sha256="b" * 64
    )

    first.admit(first_dispatch)
    unresolved = first.mark_unknown(first_dispatch)
    resumed = GatewayRouteBudget(
        FileBudgetLedger(ledger_path),
        cas,
        next_tariff,
        _ACCOUNT,
        2,
        operation_binding=next_binding,
    )
    next_dispatch = _dispatch(
        next_tariff, next_binding, attempt_id="c" * 32, payload_sha256="d" * 64
    )

    with pytest.raises(GatewayRouteUnavailable, match="gateway_route_budget_not_admitted"):
        resumed.admit(next_dispatch)

    snapshot = FileBudgetLedger(ledger_path).snapshot()
    assert unresolved.status == "unknown"
    assert snapshot.compute_reservations == {f"gateway:{first_dispatch.attempt_id}": unresolved}
    assert snapshot.state.reserved[_ACCOUNT] == first_tariff.max_charge_usd
    assert snapshot.state.spent.get(_ACCOUNT, Decimal(0)) == 0


@pytest.mark.parametrize("mismatch", ["ledger", "key"])
def test_rejects_route_budgets_that_cannot_enforce_one_shared_cap(
    tmp_path: Path,
    mismatch: str,
) -> None:
    first_ledger = _bootstrap(tmp_path / "first.json")
    primary = _budget(first_ledger, "https://primary.invalid/v1")
    if mismatch == "ledger":
        other_ledger = _bootstrap(tmp_path / "other.json")
        alternate = _budget(other_ledger, "https://alternate.invalid/v1")
    elif mismatch == "key":
        alternate = _budget(first_ledger, "https://alternate.invalid/v1", key="run:separate")
    else:
        raise AssertionError("test parameter is not covered")

    with pytest.raises(GatewayRouteUnavailable, match="gateway_route_budget_scope_mismatch"):
        validate_shared_gateway_route_budgets(
            {
                primary.tariff.provider_route: primary,
                alternate.tariff.provider_route: alternate,
            }
        )


def test_rejects_a_per_call_ceiling_above_the_shared_account_cap(tmp_path: Path) -> None:
    ledger = _bootstrap(tmp_path / "budget.json")
    primary = _budget(ledger, "https://primary.invalid/v1")
    alternate = GatewayRouteBudget(
        ledger,
        object(),
        _tariff("https://alternate.invalid/v1", maximum=Decimal("1.01")),
        _ACCOUNT,
        1,
    )  # type: ignore[arg-type]

    with pytest.raises(GatewayRouteUnavailable, match="gateway_route_budget_scope_mismatch"):
        validate_shared_gateway_route_budgets(
            {
                primary.tariff.provider_route: primary,
                alternate.tariff.provider_route: alternate,
            }
        )
