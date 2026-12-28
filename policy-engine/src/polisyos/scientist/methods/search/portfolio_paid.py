"""Durable, candidate-only ownership of one paid portfolio evaluation attempt."""

from __future__ import annotations

import json
from collections.abc import Callable
from copy import deepcopy
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from typing import Any, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts import (
    ArtifactRef,
    ArtifactStore,
    CoreJSONArtifactBoundedMemberReader,
    CoreJsonReadLimits,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    read_core_json_artifact_bounded,
)
from polisyos.core.canon import CanonSpec, to_canonical_bytes
from polisyos.core.contracts import SelectedArtifactRef
from polisyos.scientist.orchestration.engine.budget_ledger import (
    BudgetLedgerComputeReservation,
    BudgetLedgerProducerRunBinding,
    FileBudgetLedger,
)

from .portfolio import PortfolioCombination, PortfolioEvaluationResult, _evaluate_combination

_BINDING_KIND = "search.portfolio.paid_owner_binding"
_RECEIPT_KIND = "search.portfolio.paid_evaluation_receipt"
_PRODUCER = "polisyos.scientist.methods.search.portfolio_paid"
_CANON = CanonSpec(forbid_floats=False)


class PortfolioPaidOutcomeUnknownError(RuntimeError):
    """A previous paid attempt cannot be safely replayed or its result recovered."""


class _PaidBinding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["1.0.0"] = "1.0.0"
    purpose: Literal["candidate_paid_portfolio_evaluation"] = "candidate_paid_portfolio_evaluation"
    charge_basis: Literal["fixed_local_accounting_not_provider_bill"] = (
        "fixed_local_accounting_not_provider_bill"
    )
    run_binding: BudgetLedgerProducerRunBinding
    ledger_owner: list[str] = Field(min_length=3, max_length=3)
    ledger_resource: list[int | str] = Field(min_length=5, max_length=5)
    budget_key: str = Field(min_length=1)
    fixed_charge_usd: str = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_binding(self) -> _PaidBinding:
        if any(not value.strip() or value != value.strip() for value in self.ledger_owner):
            raise ValueError("portfolio paid ledger identity invalid")
        if not all(type(self.ledger_resource[index]) is int for index in (0, 1, 3, 4)) or not (
            isinstance(self.ledger_resource[2], str) and self.ledger_resource[2]
        ):
            raise ValueError("portfolio paid ledger resource invalid")
        if self.budget_key != f"nl-run:{self.run_binding.run_id}":
            raise ValueError("portfolio paid budget key does not match run")
        try:
            charge = Decimal(self.fixed_charge_usd)
        except InvalidOperation as exc:
            raise ValueError("portfolio paid fixed charge invalid") from exc
        if not charge.is_finite() or charge <= 0 or str(charge) != self.fixed_charge_usd:
            raise ValueError("portfolio paid fixed charge invalid")
        return self


class _PaidReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["1.0.0"] = "1.0.0"
    purpose: Literal["candidate_only_paid_portfolio_result"] = (
        "candidate_only_paid_portfolio_result"
    )
    charge_basis: Literal["fixed_local_accounting_not_provider_bill"] = (
        "fixed_local_accounting_not_provider_bill"
    )
    owner_ref: SelectedArtifactRef
    event_id: str = Field(min_length=1)
    request_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    space_fingerprint: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    evaluation_basis: str = Field(min_length=1)
    active_policy_ids: list[str]
    parameter_overrides: dict[str, dict[str, Any]]
    objective_value: float = Field(allow_inf_nan=False)
    metrics: dict[str, Any]
    fixed_charge_usd: str


def _digest(value: object) -> str:
    return sha256(to_canonical_bytes(value, _CANON)).hexdigest()


def _selected(ref: ArtifactRef) -> SelectedArtifactRef:
    return SelectedArtifactRef.model_validate(ref.model_dump(mode="python"), strict=True)


def _read_exact(
    store: CoreJSONArtifactBoundedMemberReader,
    ref: SelectedArtifactRef,
    *,
    kind: str,
    limits: CoreJsonReadLimits,
) -> Any:
    if ref.kind != kind or ref.media_type != "application/json":
        raise ValueError("portfolio paid selected artifact kind mismatch")
    core_ref = ArtifactRef.model_validate(ref.model_dump(mode="python"))
    if core_ref.model_dump(mode="json") != ref.model_dump(mode="json"):
        raise ValueError("portfolio paid selected artifact identity mismatch")
    read = read_core_json_artifact_bounded(store, core_ref, limits=limits)
    manifest = read.manifest
    if (
        manifest.kind != kind
        or manifest.media_type != "application/json"
        or manifest.artifact_schema is None
        or manifest.artifact_schema.name != kind
        or manifest.artifact_schema.version != "1.0.0"
        or manifest.producer is None
        or str(manifest.producer.component) != _PRODUCER
        or manifest.producer.version != "1.0.0"
    ):
        raise ValueError("portfolio paid selected artifact manifest mismatch")
    return read.value


def create_portfolio_paid_owner_binding(
    *,
    store: ArtifactStore,
    ledger: FileBudgetLedger,
    run_binding: BudgetLedgerProducerRunBinding,
    fixed_charge_usd: Decimal,
) -> SelectedArtifactRef:
    """Persist the selected run and ledger before permitting a paid attempt.

    The returned exact reference must survive the process. The fixed amount is
    internal budget accounting, not an independently verified provider bill.
    """
    if (
        type(ledger) is not FileBudgetLedger
        or type(run_binding) is not BudgetLedgerProducerRunBinding
    ):
        raise TypeError("portfolio paid owner requires a file ledger and typed run binding")
    if (
        type(fixed_charge_usd) is not Decimal
        or not fixed_charge_usd.is_finite()
        or fixed_charge_usd <= 0
    ):
        raise ValueError("portfolio paid fixed charge must be positive")
    owner, resource, _anchor = ledger.continuation_binding()
    binding = _PaidBinding(
        run_binding=run_binding,
        ledger_owner=list(owner),
        ledger_resource=list(resource),
        budget_key=f"nl-run:{run_binding.run_id}",
        fixed_charge_usd=str(fixed_charge_usd),
    )
    ref = store.put_json(
        binding.model_dump(mode="json"),
        PutOptions(
            kind=_BINDING_KIND,
            media_type="application/json",
            schema=SchemaInfo(name=_BINDING_KIND, version="1.0.0"),
            producer=ProducerInfo(component=_PRODUCER, version="1.0.0"),
        ),
        canon_spec=_CANON,
        return_selected_profile=True,
    )
    return _selected(ref)


class PortfolioPaidEvaluationOwner:
    """Reserve each standalone candidate cell once and replay its exact result.

    This owner controls calls made through it. The selected run binding and the
    active ledger must be retained across restart; replacing either is a new
    operation. This is a candidate-only standalone path. Its callback is
    untrusted: it may perform external operations that this owner neither
    prevents nor measures. Managed workflows must reject this callback path and
    use their own selected producer bridge. The fixed charge is local accounting,
    not an external-spend ceiling. Scientific claims and evaluator identity
    remain unverified.
    """

    def __init__(
        self,
        *,
        store: ArtifactStore,
        ledger: FileBudgetLedger,
        binding_ref: SelectedArtifactRef,
        limits: CoreJsonReadLimits,
    ) -> None:
        if type(ledger) is not FileBudgetLedger or type(binding_ref) is not SelectedArtifactRef:
            raise TypeError("portfolio paid owner requires exact selected ledger and binding")
        if type(limits) is not CoreJsonReadLimits:
            raise TypeError("portfolio paid owner requires selected read limits")
        reader = cast("CoreJSONArtifactBoundedMemberReader", store)
        binding = _PaidBinding.model_validate(
            _read_exact(reader, binding_ref, kind=_BINDING_KIND, limits=limits)
        )
        observed_owner, observed_resource, observed_anchor = ledger.continuation_binding()
        if observed_owner != tuple(binding.ledger_owner) or observed_resource != tuple(
            binding.ledger_resource
        ):
            raise ValueError("portfolio paid ledger owner or resource mismatch")
        active_state = ledger.load_existing(
            observed_owner,
            expected_resource_identity=observed_resource,
            expected_snapshot_anchor=observed_anchor,
        )
        if binding.budget_key not in active_state.limits:
            raise ValueError("portfolio paid run budget is not active in selected ledger")
        self._store = store
        self._reader = reader
        self._ledger = ledger
        self._binding_ref = binding_ref
        self._binding = binding
        self._limits = limits

    @property
    def binding_ref(self) -> SelectedArtifactRef:
        """Return the exact selected owner binding for this execution."""
        return self._binding_ref

    def evaluate_once(
        self,
        combination: PortfolioCombination,
        *,
        space_fingerprint: str,
        evaluation_basis: str,
        evaluator: Callable[[PortfolioCombination], PortfolioEvaluationResult],
    ) -> tuple[PortfolioEvaluationResult, bool]:
        """Return the selected result and whether this call dispatched the attempt."""
        owner, resource, anchor = self._ledger.continuation_binding()
        if owner != tuple(self._binding.ledger_owner) or resource != tuple(
            self._binding.ledger_resource
        ):
            raise ValueError("portfolio paid ledger owner or resource changed")
        active_state = self._ledger.load_existing(
            owner,
            expected_resource_identity=resource,
            expected_snapshot_anchor=anchor,
        )
        if self._binding.budget_key not in active_state.limits:
            raise ValueError("portfolio paid run budget is no longer active")
        selected = deepcopy(combination)
        raw_cell = {
            "active_policy_ids": sorted(selected.active_policy_ids),
            "parameter_overrides": deepcopy(dict(selected.parameter_overrides)),
        }
        cell_bytes = to_canonical_bytes(raw_cell, _CANON)
        cell = json.loads(cell_bytes)
        if to_canonical_bytes(cell, _CANON) != cell_bytes:
            raise ValueError("portfolio paid cell cannot be replayed exactly")
        event_id = "portfolio:" + _digest(
            {"run_id": self._binding.run_binding.run_id, "cell": cell}
        )
        request_digest = _digest(
            {
                "owner_ref": self._binding_ref.model_dump(mode="json"),
                "space_fingerprint": space_fingerprint,
                "evaluation_basis": evaluation_basis,
                "cell": cell,
            }
        )
        amount = Decimal(self._binding.fixed_charge_usd)
        reservation, created = self._ledger.reserve_compute_once(
            event_id, request_digest, self._binding.budget_key, amount
        )
        if not created:
            if reservation.status != "settled":
                self._ledger.mark_compute_unknown(event_id, request_digest)
                raise PortfolioPaidOutcomeUnknownError("portfolio paid attempt outcome unknown")
            return self._read_settled(
                reservation,
                selected,
                space_fingerprint,
                evaluation_basis,
                expected_event_id=event_id,
                expected_request_digest=request_digest,
            ), False
        try:
            result = _evaluate_combination(selected, evaluator)
            receipt = _PaidReceipt(
                owner_ref=self._binding_ref,
                event_id=event_id,
                request_digest=request_digest,
                space_fingerprint=space_fingerprint,
                evaluation_basis=evaluation_basis,
                active_policy_ids=sorted(selected.active_policy_ids),
                parameter_overrides=deepcopy(cell["parameter_overrides"]),
                objective_value=result.objective_value,
                metrics=deepcopy(dict(result.metrics)),
                fixed_charge_usd=self._binding.fixed_charge_usd,
            )
            ref = _selected(
                self._store.put_json(
                    receipt.model_dump(mode="json"),
                    PutOptions(
                        kind=_RECEIPT_KIND,
                        media_type="application/json",
                        schema=SchemaInfo(name=_RECEIPT_KIND, version="1.0.0"),
                        producer=ProducerInfo(component=_PRODUCER, version="1.0.0"),
                    ),
                    canon_spec=_CANON,
                    return_selected_profile=True,
                )
            )
            reread = _PaidReceipt.model_validate(
                _read_exact(self._reader, ref, kind=_RECEIPT_KIND, limits=self._limits)
            )
            if reread != receipt:
                raise ValueError("portfolio paid result readback mismatch")
            settled = self._ledger.settle_compute(
                event_id,
                request_digest,
                str(ref.artifact_id).removeprefix("sha256:"),
                amount,
                selected_receipt_ref=ref,
            )
            return self._read_settled(
                settled,
                selected,
                space_fingerprint,
                evaluation_basis,
                expected_event_id=event_id,
                expected_request_digest=request_digest,
            ), True
        except BaseException:
            try:
                current = self._ledger.resolve_compute(event_id)
                if current is not None and current.status != "settled":
                    self._ledger.mark_compute_unknown(event_id, request_digest)
            except Exception:
                pass
            raise

    def _read_settled(
        self,
        reservation: BudgetLedgerComputeReservation,
        combination: PortfolioCombination,
        space_fingerprint: str,
        evaluation_basis: str,
        *,
        expected_event_id: str,
        expected_request_digest: str,
    ) -> PortfolioEvaluationResult:
        ref = reservation.selected_receipt_ref
        if ref is None or reservation.status != "settled":
            raise PortfolioPaidOutcomeUnknownError("portfolio paid selected result missing")
        try:
            receipt = _PaidReceipt.model_validate(
                _read_exact(self._reader, ref, kind=_RECEIPT_KIND, limits=self._limits)
            )
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise PortfolioPaidOutcomeUnknownError(
                "portfolio paid selected result unavailable"
            ) from exc
        if (
            receipt.owner_ref != self._binding_ref
            or reservation.event_id != expected_event_id
            or reservation.request_digest != expected_request_digest
            or receipt.event_id != reservation.event_id
            or receipt.request_digest != reservation.request_digest
            or reservation.key != self._binding.budget_key
            or reservation.reserved_amount != Decimal(self._binding.fixed_charge_usd)
            or receipt.space_fingerprint != space_fingerprint
            or receipt.evaluation_basis != evaluation_basis
            or receipt.active_policy_ids != sorted(combination.active_policy_ids)
            or to_canonical_bytes(receipt.parameter_overrides, _CANON)
            != to_canonical_bytes(dict(combination.parameter_overrides), _CANON)
            or receipt.fixed_charge_usd != self._binding.fixed_charge_usd
            or reservation.actual_amount != Decimal(self._binding.fixed_charge_usd)
            or reservation.settlement_digest != str(ref.artifact_id).removeprefix("sha256:")
        ):
            raise PortfolioPaidOutcomeUnknownError(
                "portfolio paid selected result binding mismatch"
            )
        return PortfolioEvaluationResult(
            combination=combination,
            objective_value=receipt.objective_value,
            metrics=deepcopy(receipt.metrics),
        )


__all__ = [
    "PortfolioPaidEvaluationOwner",
    "PortfolioPaidOutcomeUnknownError",
    "create_portfolio_paid_owner_binding",
]
