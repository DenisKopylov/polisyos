"""Resolve a model request against exact measured capability and spend limits."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
from typing import Annotated, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

_SHA256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
_BOUND_SHA256 = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
_ATTEMPT_ID = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]


class _Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class ModelRequestIdentity(_Contract):
    """Exact provider profile and schema selected for one request."""

    profile_id: str = Field(min_length=1)
    provider: str = Field(min_length=1)
    model_id: str = Field(min_length=1)
    endpoint_fingerprint: _BOUND_SHA256
    profile_fingerprint: _BOUND_SHA256
    response_format_sha256: _SHA256


class ReconciledRequestCapacity(_Contract):
    """Usage observed on one successful, independently reconciled provider probe.

    The observation is a lower bound for the exact model, endpoint, and schema.
    ``reconcile_capacity`` must reopen and verify ``evidence_ref`` and its attempt
    before the resolver relies on this projection. Requested ``max_tokens`` is
    deliberately not stored as generated-token evidence.
    """

    identity: ModelRequestIdentity
    observed_at: datetime
    input_bytes: int = Field(gt=0)
    prompt_tokens: int = Field(gt=0)
    completion_tokens: int = Field(gt=0)
    context_tokens: int = Field(gt=0)
    evidence_ref: _BOUND_SHA256
    probe_payload_sha256: _SHA256
    physical_attempt_id: _ATTEMPT_ID
    producer_event_id: str = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_measurement(self) -> ReconciledRequestCapacity:
        if self.context_tokens != self.prompt_tokens + self.completion_tokens:
            raise ValueError("request_capacity_usage_mismatch")
        if self.observed_at.tzinfo is None or self.observed_at.utcoffset() is None:
            raise ValueError("request_capacity_time_must_be_timezone_aware")
        return self


class RequestBudgetEnvelope(_Contract):
    """Firm route charge bound and currently allocated funds for a request."""

    identity: ModelRequestIdentity
    budget_key: str = Field(min_length=1)
    tariff_sha256: _SHA256
    budget_snapshot_sha256: _BOUND_SHA256 | None
    max_request_bytes: int = Field(gt=0)
    max_completion_tokens: int = Field(gt=0)
    max_charge_usd: Decimal = Field(gt=0, allow_inf_nan=False)
    available_usd: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)
    response_format_allowed: bool


class RequestWireFacts(_Contract):
    """Size and digest from the same canonical serialization used for dispatch."""

    input_bytes: int = Field(gt=0)
    payload_sha256: _SHA256
    response_format_sha256: _SHA256


class RequestWireInspector(Protocol):
    """Measure the exact canonical wire payload for a proposed completion cap."""

    def __call__(self, max_completion_tokens: int, /) -> RequestWireFacts:
        """Return facts from the exact request that would be sent."""
        ...


class RequestProfileResolution(_Contract):
    """Versioned, bounded selection for one exact request schema and body."""

    schema_version: Literal["scientist.gateway.request_profile.v1"] = (
        "scientist.gateway.request_profile.v1"
    )
    identity: ModelRequestIdentity
    tariff_sha256: _SHA256
    budget_snapshot_sha256: _BOUND_SHA256
    evidence_ref: _BOUND_SHA256
    capacity_observed_at: datetime
    budget_key: str
    physical_attempt_id: _ATTEMPT_ID
    producer_event_id: str
    probe_payload_sha256: _SHA256
    request_payload_sha256: _SHA256
    request_bytes: int = Field(gt=0)
    estimated_prompt_tokens: int = Field(gt=0)
    context_margin_tokens: int = Field(ge=0)
    desired_completion_tokens: int = Field(gt=0)
    minimum_completion_tokens: int = Field(gt=0)
    completion_tokens: int = Field(gt=0)
    response_length_evidence: Literal["demonstrated", "permitted_unmeasured"]
    reserved_context_tokens: int = Field(gt=0)
    tariff_max_request_bytes: int = Field(gt=0)
    tariff_max_completion_tokens: int = Field(gt=0)
    observed_input_bytes: int = Field(gt=0)
    observed_prompt_tokens: int = Field(gt=0)
    observed_completion_tokens: int = Field(gt=0)
    observed_context_tokens: int = Field(gt=0)
    maximum_attempt_charge_usd: Decimal = Field(gt=0, allow_inf_nan=False)
    available_budget_usd: Decimal = Field(ge=0, allow_inf_nan=False)
    charge_basis: Literal["route_tariff_upper_bound"] = "route_tariff_upper_bound"
    payment_status: Literal["not_established_before_dispatch"] = "not_established_before_dispatch"

    @model_validator(mode="after")
    def _validate_resolved_bound(self) -> RequestProfileResolution:
        if self.reserved_context_tokens != (
            self.estimated_prompt_tokens + self.context_margin_tokens + self.completion_tokens
        ):
            raise ValueError("request_profile_context_sum_mismatch")
        if self.request_bytes > self.observed_input_bytes:
            raise ValueError("request_profile_input_exceeds_observation")
        if self.request_bytes > self.tariff_max_request_bytes:
            raise ValueError("request_profile_input_exceeds_tariff")
        if self.completion_tokens > self.tariff_max_completion_tokens:
            raise ValueError("request_profile_completion_exceeds_tariff")
        if self.observed_context_tokens < self.reserved_context_tokens:
            raise ValueError("request_profile_context_exceeds_observation")
        if (self.completion_tokens <= self.observed_completion_tokens) != (
            self.response_length_evidence == "demonstrated"
        ):
            raise ValueError("request_profile_response_evidence_mismatch")
        if not (
            self.minimum_completion_tokens
            <= self.completion_tokens
            <= self.desired_completion_tokens
        ):
            raise ValueError("request_profile_completion_outside_requested_bounds")
        if self.maximum_attempt_charge_usd > self.available_budget_usd:
            raise ValueError("request_profile_charge_exceeds_budget")
        if (
            self.capacity_observed_at.tzinfo is None
            or self.capacity_observed_at.utcoffset() is None
        ):
            raise ValueError("request_profile_capacity_time_must_be_timezone_aware")
        return self

    @property
    def resolution_sha256(self) -> str:
        """Return a stable digest binding the selected size to its evidence and limits."""
        payload = self.model_dump(mode="json")
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        return sha256(encoded).hexdigest()


class RequestProfileRefused(ValueError):
    """A request profile that cannot be supported from its exact evidence and budget."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def resolve_request_profile(
    *,
    identity: ModelRequestIdentity,
    capacity: ReconciledRequestCapacity,
    budget: RequestBudgetEnvelope,
    estimated_prompt_tokens: int,
    context_margin_tokens: int,
    desired_completion_tokens: int,
    minimum_completion_tokens: int,
    inspect_wire: RequestWireInspector,
    reconcile_capacity: Callable[[ReconciledRequestCapacity], bool],
) -> RequestProfileResolution:
    """Choose the largest request cap supported by the exact measured profile.

    The permitted completion cap must fit the measured total context, the current
    prompt estimate plus explicit margin, the exact schema, request-byte lower
    bound, route tariff, and known remaining budget. Actual generated output is
    recorded separately. A shorter successful answer can permit a larger request
    ceiling when measured context and the firm budget cover it, while the selected
    size is marked ``permitted_unmeasured``. The route tariff's maximum charge is
    used as a firm reservation bound. This resolver does not infer a price-per-
    token or state that payment settled.

    ``inspect_wire`` must use the same deterministic request projection as the
    eventual dispatch. Its payload size must be monotonic as only
    ``max_completion_tokens`` increases. Capability evidence is consumed only
    after ``reconcile_capacity`` independently reopens its saved observation.

    Args:
        identity: Selected provider, endpoint, model, profile, and schema.
        capacity: Exact measured lower bound for this request purpose.
        budget: Firm route maximum and currently allocated spend.
        estimated_prompt_tokens: Conservative estimate of this exact prompt.
        context_margin_tokens: Explicit spare context budget after prompt and output.
        desired_completion_tokens: Caller-requested upper size before constraints.
        minimum_completion_tokens: Smallest output ceiling still useful to caller.
        inspect_wire: Exact canonical wire inspector for each candidate size.
        reconcile_capacity: Reopens and verifies the evidence, attempt, and ledger.

    Returns:
        RequestProfileResolution: Exact selected size and all deciding bounds.

    Raises:
        RequestProfileRefused: If a binding, measured bound, route, or budget is
            missing or insufficient.
    """
    for name, value in (
        ("estimated_prompt_tokens", estimated_prompt_tokens),
        ("desired_completion_tokens", desired_completion_tokens),
        ("minimum_completion_tokens", minimum_completion_tokens),
    ):
        if type(value) is not int or value <= 0:
            raise RequestProfileRefused(f"request_profile_{name}_invalid")
    if type(context_margin_tokens) is not int or context_margin_tokens < 0:
        raise RequestProfileRefused("request_profile_context_margin_invalid")
    if minimum_completion_tokens > desired_completion_tokens:
        raise RequestProfileRefused("request_profile_minimum_exceeds_desired")
    if not budget.response_format_allowed:
        raise RequestProfileRefused("request_profile_schema_not_permitted")
    if budget.available_usd is None or budget.budget_snapshot_sha256 is None:
        raise RequestProfileRefused("request_profile_budget_not_established")
    if budget.max_charge_usd > budget.available_usd:
        raise RequestProfileRefused("request_profile_charge_exceeds_budget")
    if capacity.identity != identity:
        raise RequestProfileRefused("request_profile_measurement_scope_mismatch")
    if budget.identity != identity:
        raise RequestProfileRefused("request_profile_tariff_scope_mismatch")
    if capacity.identity.response_format_sha256 != identity.response_format_sha256:
        raise RequestProfileRefused("request_profile_schema_mismatch")
    try:
        current = reconcile_capacity(capacity)
    except (OSError, RuntimeError, ValueError, LookupError) as exc:
        raise RequestProfileRefused("request_profile_measurement_reconcile_failed") from exc
    if current is not True:
        raise RequestProfileRefused("request_profile_measurement_not_current")
    upper = min(
        desired_completion_tokens,
        budget.max_completion_tokens,
        capacity.context_tokens - estimated_prompt_tokens - context_margin_tokens,
    )
    if upper < minimum_completion_tokens:
        raise RequestProfileRefused("request_profile_no_measured_completion_capacity")
    byte_ceiling = min(budget.max_request_bytes, capacity.input_bytes)

    def fits(candidate: int) -> RequestWireFacts:
        facts = inspect_wire(candidate)
        if type(facts) is not RequestWireFacts:
            raise RequestProfileRefused("request_profile_wire_facts_untyped")
        if facts.response_format_sha256 != identity.response_format_sha256:
            raise RequestProfileRefused("request_profile_wire_schema_mismatch")
        return facts

    selected: int | None = None
    selected_facts: RequestWireFacts | None = None
    low, high = minimum_completion_tokens, upper
    while low <= high:
        middle = (low + high) // 2
        facts = fits(middle)
        if facts.input_bytes <= byte_ceiling:
            selected, selected_facts = middle, facts
            low = middle + 1
        else:
            high = middle - 1
    if selected is None or selected_facts is None:
        raise RequestProfileRefused("request_profile_request_bytes_exceed_bound")
    if selected_facts.input_bytes > capacity.input_bytes:
        raise RequestProfileRefused("request_profile_input_exceeds_observation")
    reserved = estimated_prompt_tokens + context_margin_tokens + selected
    if reserved > capacity.context_tokens:
        raise RequestProfileRefused("request_profile_context_exceeds_observation")
    return RequestProfileResolution(
        identity=identity,
        budget_key=budget.budget_key,
        tariff_sha256=budget.tariff_sha256,
        budget_snapshot_sha256=budget.budget_snapshot_sha256,
        evidence_ref=capacity.evidence_ref,
        capacity_observed_at=capacity.observed_at,
        physical_attempt_id=capacity.physical_attempt_id,
        producer_event_id=capacity.producer_event_id,
        probe_payload_sha256=capacity.probe_payload_sha256,
        request_payload_sha256=selected_facts.payload_sha256,
        request_bytes=selected_facts.input_bytes,
        estimated_prompt_tokens=estimated_prompt_tokens,
        context_margin_tokens=context_margin_tokens,
        desired_completion_tokens=desired_completion_tokens,
        minimum_completion_tokens=minimum_completion_tokens,
        completion_tokens=selected,
        response_length_evidence=(
            "demonstrated" if selected <= capacity.completion_tokens else "permitted_unmeasured"
        ),
        reserved_context_tokens=reserved,
        tariff_max_request_bytes=budget.max_request_bytes,
        tariff_max_completion_tokens=budget.max_completion_tokens,
        observed_input_bytes=capacity.input_bytes,
        observed_prompt_tokens=capacity.prompt_tokens,
        observed_completion_tokens=capacity.completion_tokens,
        observed_context_tokens=capacity.context_tokens,
        maximum_attempt_charge_usd=budget.max_charge_usd,
        available_budget_usd=budget.available_usd,
    )
