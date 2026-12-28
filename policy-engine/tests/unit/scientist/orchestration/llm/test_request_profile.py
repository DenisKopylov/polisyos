"""Tests for measured request sizing before any physical send."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from typing import Any

import pytest

from polisyos.scientist.orchestration.llm.request_profile import (
    ModelRequestIdentity,
    ReconciledRequestCapacity,
    RequestBudgetEnvelope,
    RequestProfileRefused,
    RequestWireFacts,
    resolve_request_profile,
)


def _digest(value: object) -> str:
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _identity(profile_id: str, schema: dict[str, Any]) -> ModelRequestIdentity:
    return ModelRequestIdentity(
        profile_id=profile_id,
        provider="provider-test",
        model_id="model-test",
        endpoint_fingerprint="sha256:" + "1" * 64,
        profile_fingerprint="sha256:" + "2" * 64,
        response_format_sha256=_digest(schema),
    )


def _capacity(
    identity: ModelRequestIdentity,
    *,
    input_bytes: int,
    prompt_tokens: int,
    completion_tokens: int,
) -> ReconciledRequestCapacity:
    return ReconciledRequestCapacity(
        identity=identity,
        observed_at=datetime(2026, 12, 28, tzinfo=UTC),
        input_bytes=input_bytes,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        context_tokens=prompt_tokens + completion_tokens,
        evidence_ref="sha256:" + "3" * 64,
        probe_payload_sha256="4" * 64,
        physical_attempt_id="5" * 32,
        producer_event_id="provider-event-1",
    )


def _budget(
    identity: ModelRequestIdentity,
    *,
    max_request_bytes: int = 100_000,
    max_completion_tokens: int = 8_192,
    max_charge_usd: Decimal = Decimal("0.25"),
    available_usd: Decimal | None = Decimal("0.30"),
) -> RequestBudgetEnvelope:
    return RequestBudgetEnvelope(
        identity=identity,
        budget_key=f"budget-{identity.profile_id}",
        tariff_sha256="6" * 64,
        budget_snapshot_sha256="sha256:" + "7" * 64 if available_usd is not None else None,
        max_request_bytes=max_request_bytes,
        max_completion_tokens=max_completion_tokens,
        max_charge_usd=max_charge_usd,
        available_usd=available_usd,
        response_format_allowed=True,
    )


def _inspector(language: str, schema: dict[str, Any]):
    def inspect(max_completion_tokens: int) -> RequestWireFacts:
        request = {
            "max_tokens": max_completion_tokens,
            "messages": [
                {"role": "system", "content": "Draft one bounded evidence candidate."},
                {"role": "user", "content": language},
            ],
            "response_format": schema,
        }
        body = json.dumps(
            request, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode()
        return RequestWireFacts(
            input_bytes=len(body),
            payload_sha256=sha256(body).hexdigest(),
            response_format_sha256=_digest(schema),
        )

    return inspect


def _resolve(
    identity: ModelRequestIdentity,
    capacity: ReconciledRequestCapacity,
    budget: RequestBudgetEnvelope,
    inspect_wire,
    *,
    prompt: int,
    margin: int = 64,
    desired: int = 8_192,
    minimum: int = 128,
    reconcile=lambda _capacity: True,
):
    return resolve_request_profile(
        identity=identity,
        capacity=capacity,
        budget=budget,
        estimated_prompt_tokens=prompt,
        context_margin_tokens=margin,
        desired_completion_tokens=desired,
        minimum_completion_tokens=minimum,
        inspect_wire=inspect_wire,
        reconcile_capacity=reconcile,
    )


def test_selects_two_unfamiliar_sizes_from_distinct_reconciled_measurements() -> None:
    schema = {"type": "json_schema", "json_schema": {"name": "candidate-v1"}}
    small_identity = _identity("model_small", schema)
    large_identity = _identity("model_large", schema)
    small = _resolve(
        small_identity,
        _capacity(
            small_identity,
            input_bytes=12_000,
            prompt_tokens=1_017,
            completion_tokens=777,
        ),
        _budget(small_identity),
        _inspector("¿Qué pruebas sostienen esta afirmación?", schema),
        prompt=1_300,
        margin=83,
    )
    large = _resolve(
        large_identity,
        _capacity(
            large_identity,
            input_bytes=65_536,
            prompt_tokens=3_600,
            completion_tokens=61,
        ),
        _budget(
            large_identity,
            max_request_bytes=65_536,
            max_charge_usd=Decimal("0.40"),
            available_usd=Decimal("0.50"),
        ),
        _inspector("哪些证据支持这项建议", schema),
        prompt=1_000,
        margin=101,
    )

    assert small.completion_tokens == 411
    assert large.completion_tokens == 2_560
    assert large.response_length_evidence == "permitted_unmeasured"
    assert small.response_length_evidence == "demonstrated"
    assert small.request_payload_sha256 != large.request_payload_sha256
    assert small.identity.profile_id == "model_small"
    assert large.identity.profile_id == "model_large"
    assert small.payment_status == large.payment_status == "not_established_before_dispatch"
    assert small.charge_basis == large.charge_basis == "route_tariff_upper_bound"
    assert small.resolution_sha256 != large.resolution_sha256


def test_short_answer_does_not_block_context_covered_but_unmeasured_length() -> None:
    schema = {"type": "json_schema", "json_schema": {"name": "candidate-v1"}}
    identity = _identity("model_short_answer", schema)
    capacity = _capacity(
        identity,
        input_bytes=65_536,
        prompt_tokens=3_600,
        completion_tokens=61,
    )

    resolution = _resolve(
        identity,
        capacity,
        _budget(identity),
        _inspector("Produce the full result.", schema),
        prompt=1_000,
        margin=101,
        desired=8_192,
        minimum=128,
    )

    assert resolution.completion_tokens == 2_560
    assert resolution.observed_completion_tokens == 61
    assert resolution.response_length_evidence == "permitted_unmeasured"


def test_short_answer_does_not_cover_a_request_that_exceeds_context_measurement() -> None:
    schema = {"type": "json_schema", "json_schema": {"name": "candidate-v1"}}
    identity = _identity("model_short_answer", schema)
    capacity = _capacity(
        identity,
        input_bytes=65_536,
        prompt_tokens=100,
        completion_tokens=61,
    )

    with pytest.raises(RequestProfileRefused, match="no_measured_completion_capacity"):
        _resolve(
            identity,
            capacity,
            _budget(identity),
            _inspector("Produce the full result.", schema),
            prompt=1_000,
            margin=101,
            desired=8_192,
            minimum=128,
        )


def test_unknown_or_insufficient_budget_blocks_before_wire_measurement() -> None:
    schema = {"type": "json_schema", "json_schema": {"name": "candidate-v1"}}
    identity = _identity("model_test", schema)
    capacity = _capacity(
        identity,
        input_bytes=65_536,
        prompt_tokens=500,
        completion_tokens=1_000,
    )
    inspected: list[int] = []

    def inspect(size: int) -> RequestWireFacts:
        inspected.append(size)
        return _inspector("question", schema)(size)

    for budget in (
        _budget(identity, available_usd=None),
        _budget(identity, max_charge_usd=Decimal("0.31"), available_usd=Decimal("0.30")),
    ):
        with pytest.raises(RequestProfileRefused, match="budget|charge_exceeds_budget"):
            _resolve(identity, capacity, budget, inspect, prompt=400)

    assert inspected == []


def test_schema_scope_profile_and_reconciliation_fail_closed() -> None:
    schema = {"type": "json_schema", "json_schema": {"name": "candidate-v1"}}
    other_schema = {"type": "json_schema", "json_schema": {"name": "other-v2"}}
    identity = _identity("model_test", schema)
    capacity = _capacity(
        identity,
        input_bytes=65_536,
        prompt_tokens=500,
        completion_tokens=1_000,
    )

    with pytest.raises(RequestProfileRefused, match="tariff_scope_mismatch"):
        _resolve(
            identity,
            capacity,
            _budget(_identity("another_model", schema)),
            _inspector("question", schema),
            prompt=400,
        )
    with pytest.raises(RequestProfileRefused, match="measurement_not_current"):
        _resolve(
            identity,
            capacity,
            _budget(identity),
            _inspector("question", schema),
            prompt=400,
            reconcile=lambda _capacity: False,
        )
    with pytest.raises(RequestProfileRefused, match="wire_schema_mismatch"):
        _resolve(
            identity,
            capacity,
            _budget(identity),
            _inspector("question", other_schema),
            prompt=400,
        )


def test_input_byte_lower_bound_and_route_limit_bound_the_selected_request() -> None:
    schema = {"type": "json_schema", "json_schema": {"name": "candidate-v1"}}
    identity = _identity("model_test", schema)
    inspect_wire = _inspector("¿Qué?", schema)
    request_byte_ceiling = inspect_wire(999).input_bytes
    capacity = _capacity(
        identity,
        input_bytes=request_byte_ceiling,
        prompt_tokens=1_000,
        completion_tokens=1_000,
    )
    resolution = _resolve(
        identity,
        capacity,
        _budget(identity, max_request_bytes=request_byte_ceiling),
        inspect_wire,
        prompt=800,
        margin=100,
    )

    assert resolution.request_bytes == request_byte_ceiling
    assert resolution.completion_tokens == 999

    with pytest.raises(RequestProfileRefused, match="request_bytes_exceed_bound"):
        _resolve(
            identity,
            capacity,
            _budget(identity, max_request_bytes=request_byte_ceiling - 1),
            inspect_wire,
            prompt=800,
            margin=100,
        )
