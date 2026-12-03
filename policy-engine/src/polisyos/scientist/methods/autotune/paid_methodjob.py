"""Identified budget admission and replay for local autotune MethodJob calls.

This module accounts for a local fixed compute charge selected by the runtime
owner. It does not estimate or claim an external provider bill.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal
from functools import partial
from hashlib import sha256
from inspect import getsource
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts import (
    ArtifactRef,
    ArtifactWriteOptions,
    CoreJSONArtifactStore,
    ProducerInfo,
    SchemaInfo,
    input_ref_from_artifact_ref,
    resolve_manifest_by_profile,
    validate_core_model_json_artifact,
)
from polisyos.core.canon import CanonSpec, fingerprint
from polisyos.core.contracts import SelectedArtifactRef
from polisyos.foundry.methods import ComputeBackend, MethodRegistry, MethodSignature
from polisyos.scientist.compute.job_spec import JobKey, JobResult, JobSpec
from polisyos.scientist.methods.autotune.execution_work import (
    MethodDispatchBinding,
    _recompute_method_dispatch_binding,
)
from polisyos.scientist.orchestration.engine.budget import BudgetLimit
from polisyos.scientist.orchestration.engine.budget_ledger import (
    BudgetLedgerComputeProviderDispatch,
    BudgetLedgerComputeReservation,
    BudgetLedgerProducerRunBinding,
    BudgetLedgerSettlementOutcomeUnknownError,
    FileBudgetLedger,
)
from polisyos.scientist.orchestration.engine.budget_middleware import BudgetMiddleware

from .methodjob_provider import (
    LocalMethodJobProvider,
    LocalMethodJobProviderProfile,
    MethodJobProviderCall,
    SignedMethodJobProviderCharge,
)

_PROFILE_KIND = "scientist.autotune.local_methodjob_tariff"
_PROFILE_SCHEMA = "polisyos.scientist.methods.autotune.LocalMethodJobTariff"
_RECEIPT_KIND = "scientist.autotune.methodjob_compute_receipt"
_RECEIPT_SCHEMA = "polisyos.scientist.methods.autotune.MethodJobComputeReceipt"
_RECEIPT_ARTIFACT_VERSION = "2.0"
_PROVIDER_RECEIPT_ARTIFACT_VERSION = "3.0"
_CANON_SPEC = CanonSpec(forbid_floats=False, forbid_nan_inf=False)
_SAFE_CANON_SPEC = CanonSpec(forbid_floats=False, forbid_nan_inf=True)


def _selected_ref(value: ArtifactRef) -> SelectedArtifactRef:
    """Require a concrete, selected CAS manifest profile."""
    return SelectedArtifactRef.model_validate(value.model_dump(mode="python"), strict=True)


def _signature_and_source(method_fqn: str) -> tuple[type[Any], MethodSignature, str, str]:
    """Resolve one exact registered method ABI and its executable source fingerprint."""
    registry = MethodRegistry.get_instance()
    method_class = registry.get(method_fqn)
    signature = method_class.signature
    if signature.fqn != method_fqn:
        raise ValueError("methodjob_tariff_registered_fqn_mismatch")
    pure_step = getattr(method_class, "pure_step", None)
    if not callable(pure_step):
        raise ValueError("methodjob_tariff_registered_source_unavailable")
    try:
        source = getsource(pure_step)
    except (OSError, TypeError) as exc:
        raise ValueError("methodjob_tariff_registered_source_unavailable") from exc
    signature_digest = sha256(signature.abi_digest().encode("ascii")).hexdigest()
    source_digest = sha256(source.encode("utf-8")).hexdigest()
    return method_class, signature, signature_digest, source_digest


def _validate_registered_tariff(tariff: LocalMethodJobTariff) -> MethodSignature:
    """Require the tariff to match the currently registered ABI and source."""
    method_class, signature, signature_digest, source_digest = _signature_and_source(
        tariff.method_fqn
    )
    if (
        signature.version != tariff.method_version
        or signature.backend.value != tariff.method_backend
        or signature_digest != tariff.method_signature_sha256
        or source_digest != tariff.method_source_sha256
        or getattr(method_class, "signature", None) != signature
    ):
        raise ValueError("methodjob_compute_registered_source_changed")
    return signature


class LocalMethodJobTariff(BaseModel):
    """Owner-selected fixed local charge for one registered physical MethodJob."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["scientist.autotune.local_methodjob_tariff.v1"] = (
        "scientist.autotune.local_methodjob_tariff.v1"
    )
    authority_purpose: Literal["candidate_compute_budget_policy"] = (
        "candidate_compute_budget_policy"
    )
    price_basis: Literal["fixed_usd_per_physical_methodjob_attempt"] = (
        "fixed_usd_per_physical_methodjob_attempt"
    )
    currency: Literal["USD"] = "USD"
    tariff_id: str = Field(min_length=1, max_length=160)
    method_fqn: str = Field(min_length=1, max_length=256)
    method_version: str = Field(min_length=1, max_length=64)
    method_backend: str = Field(min_length=1, max_length=32)
    method_signature_sha256: str = Field(pattern=r"^[0-9a-f]{64}$", strict=True)
    method_source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$", strict=True)
    fixed_charge_usd: Decimal

    @model_validator(mode="after")
    def _validate_contract(self) -> LocalMethodJobTariff:
        if type(self.fixed_charge_usd) is not Decimal:
            raise TypeError("methodjob_tariff_charge_must_be_decimal")
        if not self.fixed_charge_usd.is_finite() or self.fixed_charge_usd <= 0:
            raise ValueError("methodjob_tariff_charge_must_be_positive_and_finite")
        if not self.method_fqn.endswith(f"@{self.method_version}"):
            raise ValueError("methodjob_tariff_fqn_version_mismatch")
        try:
            ComputeBackend(self.method_backend)
        except ValueError as exc:
            raise ValueError("methodjob_tariff_backend_invalid") from exc
        return self


class MethodJobComputeReceipt(BaseModel):
    """Legacy candidate-only link between a local charge and exact CAS outputs."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["scientist.autotune.methodjob_compute_receipt.v1"] = (
        "scientist.autotune.methodjob_compute_receipt.v1"
    )
    authority_purpose: Literal["candidate_only_compute_accounting"] = (
        "candidate_only_compute_accounting"
    )
    grade: Literal["candidate_only"] = "candidate_only"
    event_id: str = Field(min_length=1, max_length=256)
    request_digest: str = Field(pattern=r"^[0-9a-f]{64}$", strict=True)
    budget_key: str = Field(min_length=1, max_length=256)
    run_binding: BudgetLedgerProducerRunBinding
    method_job_key: str = Field(min_length=1, max_length=256)
    method_fqn: str = Field(min_length=1, max_length=256)
    method_version: str = Field(min_length=1, max_length=64)
    job_spec_sha256: str = Field(pattern=r"^[0-9a-f]{64}$", strict=True)
    request_basis_sha256: str = Field(pattern=r"^[0-9a-f]{64}$", strict=True)
    method_state_sha256: str = Field(pattern=r"^[0-9a-f]{64}$", strict=True)
    method_dispatch_binding: MethodDispatchBinding
    tariff_ref: SelectedArtifactRef
    tariff_id: str = Field(min_length=1, max_length=160)
    fixed_charge_usd: Decimal
    subject_refs: dict[str, SelectedArtifactRef]
    method_result_ref: SelectedArtifactRef
    method_evidence_ref: SelectedArtifactRef
    warnings: tuple[str, ...] = ()
    issues: tuple[dict[str, Any], ...] = ()

    @model_validator(mode="after")
    def _validate_charge(self) -> MethodJobComputeReceipt:
        if (
            type(self.fixed_charge_usd) is not Decimal
            or not self.fixed_charge_usd.is_finite()
            or self.fixed_charge_usd <= 0
        ):
            raise ValueError("methodjob_receipt_charge_invalid")
        if not self.subject_refs:
            raise ValueError("methodjob_receipt_subject_refs_required")
        return self


class MethodJobComputeReceiptV2(MethodJobComputeReceipt):
    """Candidate-only receipt that also binds the originating Control attempt."""

    schema_version: Literal["scientist.autotune.methodjob_compute_receipt.v2"] = (
        "scientist.autotune.methodjob_compute_receipt.v2"
    )
    control_job_attempt: int | None = Field(default=None, ge=1)


class MethodJobComputeReceiptV3(MethodJobComputeReceiptV2):
    """Preserve the original attempt and the independently signed charge receipt."""

    schema_version: Literal["scientist.autotune.methodjob_compute_receipt.v3"] = (
        "scientist.autotune.methodjob_compute_receipt.v3"
    )
    control_job_attempt: int = Field(ge=1)
    provider_charge: SignedMethodJobProviderCharge


_MethodJobComputeReceipt = MethodJobComputeReceipt | MethodJobComputeReceiptV2


@dataclass(frozen=True, slots=True)
class PaidMethodJobOutcome:
    """The exact persisted MethodJob output and local accounting disposition."""

    job_result: JobResult
    receipt_ref: SelectedArtifactRef
    reservation: BudgetLedgerComputeReservation
    replayed: bool
    newly_charged_usd: Decimal


class PaidMethodJobUnresolvedError(RuntimeError):
    """A reserved or settled MethodJob cannot be replayed from selected evidence."""


def persist_local_methodjob_tariff(
    store: CoreJSONArtifactStore,
    *,
    tariff_id: str,
    method_fqn: str,
    fixed_charge_usd: Decimal,
) -> SelectedArtifactRef:
    """Persist a fixed local tariff bound to the current registered method source.

    The caller is the runtime owner's configuration path. The tariff is an
    internal compute-budget contract, not an estimate of an external provider
    charge.
    """
    if type(fixed_charge_usd) is not Decimal:
        raise TypeError("methodjob_tariff_charge_must_be_decimal")
    _method_class, signature, signature_digest, source_digest = _signature_and_source(
        method_fqn
    )
    tariff = LocalMethodJobTariff(
        tariff_id=tariff_id,
        method_fqn=signature.fqn,
        method_version=signature.version,
        method_backend=signature.backend.value,
        method_signature_sha256=signature_digest,
        method_source_sha256=source_digest,
        fixed_charge_usd=fixed_charge_usd,
    )
    ref = store.put_json(
        tariff,
        ArtifactWriteOptions(
            kind=_PROFILE_KIND,
            media_type="application/json",
            schema=SchemaInfo(name=_PROFILE_SCHEMA, version="1.0"),
            producer=ProducerInfo(
                component="polisyos.scientist.methods.autotune.local_methodjob_tariff",
                version="1.0",
            ),
        ),
        canon_spec=_SAFE_CANON_SPEC,
        return_selected_profile=True,
    )
    return _selected_ref(ref)


class PaidMethodJobExecutor:
    """Execute or replay one exact MethodJob under the configured local budget owner."""

    def __init__(
        self,
        *,
        store: CoreJSONArtifactStore,
        fresh_store_factory: Callable[[], CoreJSONArtifactStore],
        ledger: FileBudgetLedger,
        producer_settlement_store: BudgetMiddleware,
        run_binding: BudgetLedgerProducerRunBinding,
        tariff_ref: SelectedArtifactRef,
        provider: LocalMethodJobProvider | None = None,
        provider_profile: LocalMethodJobProviderProfile | None = None,
        verify_live_control_admission: Callable[[], None] | None = None,
        request_limit_usd: Decimal | None = None,
    ) -> None:
        if type(ledger) is not FileBudgetLedger:
            raise TypeError("methodjob_compute_requires_file_budget_ledger")
        if type(producer_settlement_store) is not BudgetMiddleware:
            raise TypeError("methodjob_compute_requires_configured_budget_owner")
        if type(run_binding) is not BudgetLedgerProducerRunBinding:
            raise TypeError("methodjob_compute_requires_typed_run_binding")
        if type(tariff_ref) is not SelectedArtifactRef:
            raise TypeError("methodjob_compute_requires_selected_tariff_ref")
        if not callable(fresh_store_factory):
            raise TypeError("methodjob_compute_requires_fresh_store_factory")
        if provider is not None and (
            type(provider) is not LocalMethodJobProvider
            or provider_profile is not None
            or not callable(verify_live_control_admission)
        ):
            raise TypeError("methodjob_provider_requires_live_control_admission")
        if provider_profile is not None and type(provider_profile) is not (
            LocalMethodJobProviderProfile
        ):
            raise TypeError("methodjob_provider_profile_must_be_typed")
        self._store = store
        self._fresh_store_factory = fresh_store_factory
        self._ledger = ledger
        self._budget_owner = producer_settlement_store
        self._run_binding = run_binding
        self._tariff_ref = tariff_ref
        self._provider = provider
        self._provider_profile = provider.profile if provider is not None else provider_profile
        self._verify_live_control_admission = verify_live_control_admission
        self._request_limit_usd = request_limit_usd

    @property
    def budget_key(self) -> str:
        """Return the selected run's established producer budget key."""
        return f"nl-run:{self._run_binding.run_id}"

    @property
    def run_binding(self) -> BudgetLedgerProducerRunBinding:
        """Return the immutable configured run binding for scoped readers."""
        return self._run_binding

    @property
    def tariff_ref(self) -> SelectedArtifactRef:
        """Return the selected immutable tariff profile used by this owner."""
        return self._tariff_ref

    @property
    def budget_owner(self) -> BudgetMiddleware:
        """Return the exact middleware instance configured for this budget owner."""
        return self._budget_owner

    def uses_budget_owner(self, owner: BudgetMiddleware) -> bool:
        """Return whether lifecycle accounting uses this exact live owner object."""
        return type(owner) is BudgetMiddleware and owner is self._budget_owner

    def run_once(
        self,
        *,
        spec: JobSpec,
        method_state: Mapping[str, Any],
        request_basis: Mapping[str, Any],
        subject_refs: Mapping[str, SelectedArtifactRef],
        cas_root: Path,
        store_factory: Callable[[Path], Any],
        run_job: Callable[..., JobResult] | None = None,
    ) -> PaidMethodJobOutcome:
        """Run exactly once for a selected request, or replay its settled CAS receipt."""
        spec, method_state, request_basis, subject_refs = _snapshot_request_inputs(
            spec=spec,
            method_state=method_state,
            request_basis=request_basis,
            subject_refs=subject_refs,
        )
        tariff, identity, dispatch_binding = self._prepare_request(
            spec=spec,
            method_state=method_state,
            request_basis=request_basis,
            subject_refs=subject_refs,
            cas_root=cas_root,
        )
        event_id = _event_id(self._run_binding, JobKey.from_spec(spec))
        self._require_owner_resource()
        state, _remaining = self._ledger.load_for_admission(self.budget_key)
        limit = state.limits.get(self.budget_key)
        if (
            type(limit) is not BudgetLimit
            or limit.key != self.budget_key
            or type(limit.max_usd) is not Decimal
            or not limit.max_usd.is_finite()
            or limit.max_usd <= 0
        ):
            raise PaidMethodJobUnresolvedError("methodjob_compute_live_budget_cap_unavailable")

        existing = self._ledger.resolve_compute(event_id)
        request_digest = self._bound_request_digest(identity, existing)
        if self._provider is not None:
            return self._run_provider_once(
                provider=self._provider,
                spec=spec,
                method_state=method_state,
                tariff=tariff,
                identity=identity,
                event_id=event_id,
                request_digest=request_digest,
                subject_refs=subject_refs,
                dispatch_binding=dispatch_binding,
                reservation=existing,
            )
        if existing is not None:
            if (
                existing.request_digest != request_digest
                or existing.key != self.budget_key
                or existing.reserved_amount != tariff.fixed_charge_usd
            ):
                raise PaidMethodJobUnresolvedError("methodjob_compute_event_identity_conflict")
            if existing.status == "settled":
                return self._replay_settled(
                    existing,
                    tariff=tariff,
                    identity=identity,
                    spec=spec,
                    request_digest=request_digest,
                )
            raise PaidMethodJobUnresolvedError("methodjob_compute_outcome_unresolved")

        self._require_live_dispatch_capability()
        control_job_attempt = self._budget_owner.current_control_job_attempt_for(
            self._run_binding
        )
        try:
            reservation, created = self._ledger.reserve_compute_once(
                event_id,
                request_digest,
                self.budget_key,
                tariff.fixed_charge_usd,
                request_limit_usd=self._request_limit_usd,
            )
        except BudgetLedgerSettlementOutcomeUnknownError as exc:
            raise PaidMethodJobUnresolvedError(
                "methodjob_compute_reservation_ack_unknown"
            ) from exc
        if not created:
            if reservation.status == "settled":
                return self._replay_settled(
                    reservation,
                    tariff=tariff,
                    identity=identity,
                    spec=spec,
                    request_digest=request_digest,
                )
            raise PaidMethodJobUnresolvedError("methodjob_compute_outcome_unresolved")

        try:
            self._require_live_dispatch_capability()
        except PaidMethodJobUnresolvedError:
            self._mark_unknown(event_id, request_digest)
            raise
        if run_job is None:
            from polisyos.scientist.compute.runner import run_job as selected_run_job

            run_job = selected_run_job
        try:
            job_result = run_job(
                spec,
                cas_root=cas_root,
                method_state=dict(method_state),
                store_factory=store_factory,
                capture_dispatch_binding=True,
            )
        except BaseException:
            self._mark_unknown(event_id, request_digest)
            raise

        try:
            receipt_ref, receipt = self._persist_receipt(
                job_result=job_result,
                tariff=tariff,
                identity=identity,
                spec=spec,
                request_digest=request_digest,
                event_id=event_id,
                subject_refs=subject_refs,
                dispatch_binding=dispatch_binding,
                control_job_attempt=control_job_attempt,
            )
            fresh_reader = self._fresh_reader()
            receipt_manifest = self._require_selected_ref(fresh_reader, receipt_ref)
            self._verify_receipt_links(
                fresh_reader,
                receipt_manifest=receipt_manifest,
                receipt_ref=receipt_ref,
                receipt=receipt,
                tariff=tariff,
                record=reservation,
                require_settled=False,
            )
            settlement_digest = _receipt_digest(receipt)
            settle = partial(
                self._ledger.settle_compute,
                event_id,
                request_digest,
                settlement_digest,
                tariff.fixed_charge_usd,
                selected_receipt_ref=receipt_ref,
            )
            try:
                settled = settle()
            except BudgetLedgerSettlementOutcomeUnknownError as exc:
                if (
                    control_job_attempt is None
                    or (exc.event_id, exc.payload_digest) != (event_id, settlement_digest)
                ):
                    raise
                self._require_owner_resource()
                current_attempt = self._budget_owner.current_control_job_attempt_for(
                    self._run_binding
                )
                if current_attempt != control_job_attempt:
                    raise
                reread_receipt = validate_core_model_json_artifact(
                    MethodJobComputeReceiptV2, self._fresh_reader(), receipt_ref
                )
                if _receipt_digest(reread_receipt) != settlement_digest:
                    raise PaidMethodJobUnresolvedError(
                        "methodjob_compute_selected_receipt_changed"
                    )
                # Confirm or finish the same receipt under its original producer scope.
                with self._budget_owner._hold_live_producer_run_binding(self._run_binding):
                    settled = settle()
            verified = self._replay_settled(
                settled,
                tariff=tariff,
                identity=identity,
                spec=spec,
                request_digest=request_digest,
            )
            return PaidMethodJobOutcome(
                job_result=verified.job_result,
                receipt_ref=verified.receipt_ref,
                reservation=verified.reservation,
                replayed=False,
                newly_charged_usd=tariff.fixed_charge_usd,
            )
        except BaseException as exc:
            reconciled = self._resolve_after_settlement_error(
                event_id=event_id,
                request_digest=request_digest,
                receipt_ref=locals().get("receipt_ref"),
            )
            if reconciled is not None:
                verified = self._replay_settled(
                    reconciled,
                    tariff=tariff,
                    identity=identity,
                    spec=spec,
                    request_digest=request_digest,
                )
                return PaidMethodJobOutcome(
                    job_result=verified.job_result,
                    receipt_ref=verified.receipt_ref,
                    reservation=verified.reservation,
                    replayed=False,
                    newly_charged_usd=tariff.fixed_charge_usd,
                )
            self._mark_unknown(event_id, request_digest)
            raise PaidMethodJobUnresolvedError(
                "methodjob_compute_settlement_or_receipt_unresolved"
            ) from exc

    def _run_provider_once(
        self,
        *,
        provider: LocalMethodJobProvider,
        spec: JobSpec,
        method_state: Mapping[str, Any],
        tariff: LocalMethodJobTariff,
        identity: Mapping[str, Any],
        event_id: str,
        request_digest: str,
        subject_refs: Mapping[str, SelectedArtifactRef],
        dispatch_binding: MethodDispatchBinding,
        reservation: BudgetLedgerComputeReservation | None,
    ) -> PaidMethodJobOutcome:
        """Dispatch only on new admission and recover solely by independent readback."""
        verify_admission = self._verify_live_control_admission
        if verify_admission is None:
            raise PaidMethodJobUnresolvedError("methodjob_provider_control_admission_missing")
        self._require_live_dispatch_capability()
        verify_admission()
        attempt = self._budget_owner.current_control_job_attempt_for(self._run_binding)
        if attempt is None:
            raise PaidMethodJobUnresolvedError("methodjob_provider_control_attempt_missing")

        created = False
        if reservation is None:
            reservation, created = self._ledger.reserve_compute_once(
                event_id,
                request_digest,
                self.budget_key,
                tariff.fixed_charge_usd,
                provider_dispatch=BudgetLedgerComputeProviderDispatch(
                    profile_sha256=provider.profile.sha256,
                    control_job_attempt=attempt,
                ),
                request_limit_usd=self._request_limit_usd,
            )
        dispatch = reservation.provider_dispatch
        if (
            dispatch is None
            or dispatch.profile_sha256 != provider.profile.sha256
            or dispatch.control_job_attempt > attempt
            or reservation.request_digest != request_digest
            or reservation.key != self.budget_key
            or reservation.reserved_amount != tariff.fixed_charge_usd
        ):
            raise PaidMethodJobUnresolvedError("methodjob_provider_reservation_mismatch")
        if reservation.status == "settled":
            return self._replay_settled(
                reservation,
                tariff=tariff,
                identity=identity,
                spec=spec,
                request_digest=request_digest,
            )

        call = MethodJobProviderCall(
            profile_sha256=dispatch.profile_sha256,
            event_id=event_id,
            request_digest=request_digest,
            method_job_key=JobKey.from_spec(spec).value,
            control_job_attempt=dispatch.control_job_attempt,
            charge_usd=tariff.fixed_charge_usd,
        )
        receipt_ref: SelectedArtifactRef | None = None
        try:
            verify_admission()
            charge = (
                provider.execute(call, spec, method_state)
                if created
                else provider.receipt_for(call)
            )
            if type(charge) is not SignedMethodJobProviderCharge:
                raise PaidMethodJobUnresolvedError("methodjob_provider_receipt_unavailable")
            charge.require_verified(provider.profile, call)
            result = JobResult(
                job_key=JobKey(value=call.method_job_key),
                method_result_ref=charge.charge.method_result_ref,
                method_evidence_ref=charge.charge.method_evidence_ref,
                warnings=list(charge.charge.warnings),
            )
            receipt_ref, receipt = self._persist_receipt(
                job_result=result,
                tariff=tariff,
                identity=identity,
                spec=spec,
                request_digest=request_digest,
                event_id=event_id,
                subject_refs=subject_refs,
                dispatch_binding=dispatch_binding,
                control_job_attempt=call.control_job_attempt,
                provider_charge=charge,
            )
            reader = self._fresh_reader()
            self._verify_receipt_links(
                reader,
                receipt_manifest=self._require_selected_ref(reader, receipt_ref),
                receipt_ref=receipt_ref,
                receipt=receipt,
                tariff=tariff,
                record=reservation,
                require_settled=False,
            )
            with self._budget_owner._hold_live_producer_run_binding(self._run_binding):
                verify_admission()
                settled = self._ledger.settle_compute(
                    event_id,
                    request_digest,
                    _receipt_digest(receipt),
                    tariff.fixed_charge_usd,
                    selected_receipt_ref=receipt_ref,
                    reconciled_control_job_attempt=(
                        attempt if attempt > call.control_job_attempt else None
                    ),
                )
        except Exception as exc:
            observed = self._resolve_after_settlement_error(
                event_id=event_id,
                request_digest=request_digest,
                receipt_ref=receipt_ref,
            )
            if observed is None:
                self._mark_unknown(event_id, request_digest)
                raise PaidMethodJobUnresolvedError("methodjob_provider_outcome_unresolved") from exc
            settled = observed
        replay = self._replay_settled(
            settled,
            tariff=tariff,
            identity=identity,
            spec=spec,
            request_digest=request_digest,
        )
        return PaidMethodJobOutcome(
            job_result=replay.job_result,
            receipt_ref=replay.receipt_ref,
            reservation=replay.reservation,
            replayed=not created,
            newly_charged_usd=tariff.fixed_charge_usd if created else Decimal(0),
        )

    def read_settled(
        self,
        *,
        spec: JobSpec,
        method_state: Mapping[str, Any],
        request_basis: Mapping[str, Any],
        subject_refs: Mapping[str, SelectedArtifactRef],
        cas_root: Path,
    ) -> PaidMethodJobOutcome:
        """Fresh-read a previously settled exact request without requiring dispatch scope."""
        spec, method_state, request_basis, subject_refs = _snapshot_request_inputs(
            spec=spec,
            method_state=method_state,
            request_basis=request_basis,
            subject_refs=subject_refs,
        )
        tariff, identity, _dispatch_binding = self._prepare_request(
            spec=spec,
            method_state=method_state,
            request_basis=request_basis,
            subject_refs=subject_refs,
            cas_root=cas_root,
        )
        event_id = _event_id(self._run_binding, JobKey.from_spec(spec))
        self._require_owner_resource()
        record = self._ledger.resolve_compute(event_id)
        if record is None:
            raise PaidMethodJobUnresolvedError("methodjob_compute_settlement_missing")
        request_digest = self._bound_request_digest(identity, record)
        if (
            record.request_digest != request_digest
            or record.key != self.budget_key
            or record.reserved_amount != tariff.fixed_charge_usd
        ):
            raise PaidMethodJobUnresolvedError("methodjob_compute_event_identity_conflict")
        if record.status != "settled":
            raise PaidMethodJobUnresolvedError("methodjob_compute_outcome_unresolved")
        return self._replay_settled(
            record,
            tariff=tariff,
            identity=identity,
            spec=spec,
            request_digest=request_digest,
        )

    def _bound_request_digest(
        self, identity: Mapping[str, Any], record: BudgetLedgerComputeReservation | None
    ) -> str:
        if record is None:
            return _compute_request_digest(identity, self._request_limit_usd)
        # An older record may recover its original effect under its original digest.
        # Only a fresh reservation can gain a new dispatch grant.
        limit = record.request_limit_usd
        if limit is not None and limit != self._request_limit_usd:
            raise PaidMethodJobUnresolvedError("methodjob_compute_request_budget_mismatch")
        return _compute_request_digest(identity, limit)

    def _prepare_request(
        self,
        *,
        spec: JobSpec,
        method_state: Mapping[str, Any],
        request_basis: Mapping[str, Any],
        subject_refs: Mapping[str, SelectedArtifactRef],
        cas_root: Path,
    ) -> tuple[LocalMethodJobTariff, dict[str, Any], MethodDispatchBinding]:
        if spec.job_kind != "method" or not isinstance(spec.method_fqn, str):
            raise ValueError("methodjob_compute_requires_method_spec")
        if not isinstance(spec.method_version, str) or not spec.method_version:
            raise ValueError("methodjob_compute_requires_exact_method_version")
        if not isinstance(method_state, Mapping) or not method_state:
            raise ValueError("methodjob_compute_requires_exact_method_state")
        if not isinstance(request_basis, Mapping):
            raise TypeError("methodjob_compute_request_basis_must_be_mapping")
        if not isinstance(cas_root, Path) or not cas_root.is_absolute():
            raise TypeError("methodjob_compute_requires_absolute_cas_root")
        tariff = self._load_tariff()
        if spec.method_fqn != tariff.method_fqn or spec.method_version != tariff.method_version:
            raise ValueError("methodjob_compute_tariff_request_mismatch")
        _validate_registered_tariff(tariff)
        if set(subject_refs) != set(spec.input_refs):
            raise ValueError("methodjob_compute_selected_subject_set_mismatch")
        normalized_subjects: dict[str, SelectedArtifactRef] = {}
        for name, ref in subject_refs.items():
            if type(ref) is not SelectedArtifactRef:
                raise TypeError("methodjob_compute_subject_ref_must_be_selected")
            input_ref = spec.input_refs.get(name)
            if input_ref is None or input_ref.model_dump(mode="json") != ref.model_dump(
                mode="json"
            ):
                raise ValueError("methodjob_compute_subject_ref_conflicts_with_job_spec")
            self._require_selected_ref(self._store, ref)
            normalized_subjects[name] = ref
        spec_payload = spec.model_dump(mode="json", exclude_none=True)
        if request_basis.get("job_spec") != spec_payload:
            raise ValueError("methodjob_compute_request_basis_job_spec_mismatch")
        candidate_ref = normalized_subjects.get("candidate")
        suite_ref = normalized_subjects.get("benchmark_suite")
        if candidate_ref is None or suite_ref is None:
            raise ValueError("methodjob_compute_selected_candidate_and_suite_required")
        if request_basis.get("candidate_ref") != candidate_ref.model_dump(mode="json"):
            raise ValueError("methodjob_compute_request_candidate_ref_mismatch")
        if request_basis.get("suite_ref") != suite_ref.model_dump(mode="json"):
            raise ValueError("methodjob_compute_request_suite_ref_mismatch")
        method_state_sha256 = fingerprint(dict(method_state), canon_spec=_CANON_SPEC)
        if request_basis.get("method_state_fingerprint") != method_state_sha256:
            raise ValueError("methodjob_compute_method_state_fingerprint_mismatch")
        request_basis_sha256 = fingerprint(dict(request_basis), canon_spec=_CANON_SPEC)
        job_spec_sha256 = fingerprint(spec_payload, canon_spec=_SAFE_CANON_SPEC)
        reader = self._fresh_reader()
        dispatch_binding = _recompute_method_dispatch_binding(
            spec,
            method_state=method_state,
            input_schemas={
                name: self._require_selected_ref(reader, ref).artifact_schema
                for name, ref in sorted(normalized_subjects.items())
            },
        )
        identity = {
            "schema_version": "scientist.autotune.methodjob_request_identity.v1",
            "run_binding": self._run_binding.model_dump(mode="json", exclude_none=True),
            "budget_key": self.budget_key,
            "method_job_key": JobKey.from_spec(spec).value,
            "job_spec_sha256": job_spec_sha256,
            "request_basis_sha256": request_basis_sha256,
            "method_state_sha256": method_state_sha256,
            "tariff_ref": self._tariff_ref.model_dump(mode="json"),
            "tariff_id": tariff.tariff_id,
            "subject_refs": {
                key: ref.model_dump(mode="json") for key, ref in sorted(normalized_subjects.items())
            },
            "method_dispatch_binding": dispatch_binding.model_dump(mode="json"),
        }
        return tariff, identity, dispatch_binding

    def _load_tariff(
        self,
        store: CoreJSONArtifactStore | None = None,
    ) -> LocalMethodJobTariff:
        selected_store = store or self._store
        manifest = self._require_selected_ref(selected_store, self._tariff_ref)
        schema = manifest.artifact_schema
        producer = manifest.producer
        if (
            manifest.kind != _PROFILE_KIND
            or manifest.media_type != "application/json"
            or schema is None
            or schema.name != _PROFILE_SCHEMA
            or schema.version != "1.0"
            or producer is None
            or producer.component
            != "polisyos.scientist.methods.autotune.local_methodjob_tariff"
            or producer.version != "1.0"
            or manifest.inputs
        ):
            raise ValueError("methodjob_compute_selected_tariff_kind_mismatch")
        tariff = validate_core_model_json_artifact(
            LocalMethodJobTariff,
            selected_store,
            self._tariff_ref,
        )
        if not isinstance(tariff, LocalMethodJobTariff):
            raise TypeError("methodjob_compute_tariff_payload_invalid")
        return tariff

    def _persist_receipt(
        self,
        *,
        job_result: JobResult,
        tariff: LocalMethodJobTariff,
        identity: Mapping[str, Any],
        spec: JobSpec,
        request_digest: str,
        event_id: str,
        subject_refs: Mapping[str, SelectedArtifactRef],
        dispatch_binding: MethodDispatchBinding,
        control_job_attempt: int | None,
        provider_charge: SignedMethodJobProviderCharge | None = None,
    ) -> tuple[SelectedArtifactRef, MethodJobComputeReceiptV2]:
        job_key = JobKey.from_spec(spec)
        if job_result.job_key != job_key:
            raise ValueError("methodjob_compute_result_job_key_mismatch")
        if job_result.issues:
            raise ValueError("methodjob_compute_result_has_issues")
        if job_result.method_result_ref is None or job_result.method_evidence_ref is None:
            raise ValueError("methodjob_compute_result_refs_unavailable")
        result_ref = _selected_ref(job_result.method_result_ref)
        evidence_ref = _selected_ref(job_result.method_evidence_ref)
        receipt: MethodJobComputeReceiptV2 = MethodJobComputeReceiptV2(
            event_id=event_id,
            request_digest=request_digest,
            budget_key=self.budget_key,
            run_binding=self._run_binding,
            method_job_key=job_key.value,
            method_fqn=tariff.method_fqn,
            method_version=tariff.method_version,
            job_spec_sha256=str(identity["job_spec_sha256"]),
            request_basis_sha256=str(identity["request_basis_sha256"]),
            method_state_sha256=str(identity["method_state_sha256"]),
            method_dispatch_binding=dispatch_binding,
            tariff_ref=self._tariff_ref,
            tariff_id=tariff.tariff_id,
            fixed_charge_usd=tariff.fixed_charge_usd,
            subject_refs=dict(subject_refs),
            method_result_ref=result_ref,
            method_evidence_ref=evidence_ref,
            control_job_attempt=control_job_attempt,
            warnings=tuple(job_result.warnings),
            issues=tuple(job_result.issues),
        )
        if provider_charge is not None:
            receipt = MethodJobComputeReceiptV3.model_validate(
                {
                    **receipt.model_dump(mode="python", exclude={"schema_version"}),
                    "provider_charge": provider_charge,
                }
            )
        version = _receipt_artifact_version(receipt)
        inputs = [input_ref_from_artifact_ref(self._tariff_ref, role="tariff")]
        inputs.extend(
            input_ref_from_artifact_ref(ref, role=f"subject_{name}")
            for name, ref in sorted(subject_refs.items())
        )
        inputs.extend(
            [
                input_ref_from_artifact_ref(result_ref, role="method_result"),
                input_ref_from_artifact_ref(evidence_ref, role="method_evidence"),
            ]
        )
        receipt_ref = self._store.put_json(
            receipt,
            ArtifactWriteOptions(
                kind=_RECEIPT_KIND,
                media_type="application/json",
                schema=SchemaInfo(name=_RECEIPT_SCHEMA, version=version),
                producer=ProducerInfo(
                    component="polisyos.scientist.methods.autotune.paid_methodjob",
                    version=version,
                ),
                inputs=inputs,
            ),
            canon_spec=_SAFE_CANON_SPEC,
            return_selected_profile=True,
        )
        return _selected_ref(receipt_ref), receipt

    def _replay_settled(
        self,
        record: BudgetLedgerComputeReservation,
        *,
        tariff: LocalMethodJobTariff,
        identity: Mapping[str, Any],
        spec: JobSpec,
        request_digest: str,
    ) -> PaidMethodJobOutcome:
        receipt = self.read_settled_receipt(record)
        receipt_ref = record.selected_receipt_ref
        if receipt_ref is None:
            raise PaidMethodJobUnresolvedError("methodjob_compute_selected_receipt_missing")
        if (
            receipt.request_digest != request_digest
            or receipt.method_job_key != JobKey.from_spec(spec).value
            or receipt.job_spec_sha256 != identity["job_spec_sha256"]
            or receipt.request_basis_sha256 != identity["request_basis_sha256"]
            or receipt.method_state_sha256 != identity["method_state_sha256"]
            or receipt.tariff_ref != self._tariff_ref
            or receipt.tariff_id != tariff.tariff_id
            or receipt.fixed_charge_usd != tariff.fixed_charge_usd
            or receipt.method_dispatch_binding.model_dump(mode="json")
            != identity["method_dispatch_binding"]
            or {
                key: ref.model_dump(mode="json")
                for key, ref in sorted(receipt.subject_refs.items())
            }
            != identity["subject_refs"]
        ):
            raise PaidMethodJobUnresolvedError("methodjob_compute_receipt_request_mismatch")
        job_result = self._job_result_from_receipt(receipt)
        return PaidMethodJobOutcome(
            job_result=job_result,
            receipt_ref=receipt_ref,
            reservation=record,
            replayed=True,
            newly_charged_usd=Decimal("0"),
        )

    def read_settled_receipt(
        self,
        record: BudgetLedgerComputeReservation,
    ) -> _MethodJobComputeReceipt:
        """Verify one settled accounting row and its selected tariff and output links.

        This read-only path needs no live dispatch scope and accepts the row
        supplied by a lifecycle snapshot only when it still equals the durable
        owner's current row.
        """
        if type(record) is not BudgetLedgerComputeReservation:
            raise TypeError("methodjob_compute_record_must_be_typed")
        self._require_owner_resource()
        current = self._ledger.resolve_compute(record.event_id)
        if current != record:
            raise PaidMethodJobUnresolvedError("methodjob_compute_snapshot_row_stale")
        if (
            record.status != "settled"
            or record.key != self.budget_key
            or record.actual_amount is None
            or record.selected_receipt_ref is None
        ):
            raise PaidMethodJobUnresolvedError("methodjob_compute_outcome_unresolved")
        receipt_ref = record.selected_receipt_ref
        reader = self._fresh_reader()
        try:
            tariff = self._load_tariff(reader)
            receipt_manifest = self._require_selected_ref(reader, receipt_ref)
            receipt = validate_core_model_json_artifact(
                _receipt_model(receipt_manifest),
                reader,
                receipt_ref,
            )
        except (OSError, TypeError, ValueError) as exc:
            raise PaidMethodJobUnresolvedError(
                "methodjob_compute_selected_evidence_unavailable"
            ) from exc
        if not isinstance(receipt, (MethodJobComputeReceipt, MethodJobComputeReceiptV2)):
            raise PaidMethodJobUnresolvedError("methodjob_compute_selected_receipt_invalid")
        try:
            self._verify_receipt_links(
                reader,
                receipt_manifest=receipt_manifest,
                receipt_ref=receipt_ref,
                receipt=receipt,
                tariff=tariff,
                record=record,
                require_settled=True,
            )
        except PaidMethodJobUnresolvedError:
            raise
        except (OSError, TypeError, ValueError) as exc:
            raise PaidMethodJobUnresolvedError(
                "methodjob_compute_selected_evidence_unavailable"
            ) from exc
        return receipt

    @classmethod
    def read_receipt_for_control_attempt(
        cls,
        record: BudgetLedgerComputeReservation,
        *,
        store: CoreJSONArtifactStore,
        fresh_store_factory: Callable[[], CoreJSONArtifactStore],
        producer_settlement_store: BudgetMiddleware,
        run_binding: BudgetLedgerProducerRunBinding,
        control_job_attempt: int,
        provider_profile: LocalMethodJobProviderProfile | None = None,
    ) -> MethodJobComputeReceiptV2:
        """Fresh-read one settled receipt bound to the exact admitted Control attempt."""
        if type(record) is not BudgetLedgerComputeReservation:
            raise TypeError("methodjob_compute_record_must_be_typed")
        if type(run_binding) is not BudgetLedgerProducerRunBinding:
            raise TypeError("methodjob_compute_requires_typed_run_binding")
        if type(control_job_attempt) is not int or control_job_attempt < 1:
            raise ValueError("methodjob_compute_control_attempt_invalid")
        if (
            record.status != "settled"
            or record.key != f"nl-run:{run_binding.run_id}"
            or record.selected_receipt_ref is None
        ):
            raise PaidMethodJobUnresolvedError("methodjob_compute_outcome_unresolved")
        reader = fresh_store_factory()
        try:
            receipt_manifest = cls._require_selected_ref(reader, record.selected_receipt_ref)
            selected_receipt = validate_core_model_json_artifact(
                _receipt_model(receipt_manifest),
                reader,
                record.selected_receipt_ref,
            )
        except (OSError, TypeError, ValueError) as exc:
            raise PaidMethodJobUnresolvedError(
                "methodjob_compute_selected_evidence_unavailable"
            ) from exc
        if not isinstance(selected_receipt, MethodJobComputeReceiptV2):
            raise PaidMethodJobUnresolvedError(
                "methodjob_compute_control_attempt_binding_unavailable"
            )
        origin_attempt = selected_receipt.control_job_attempt
        # A verified provider charge belongs to its historical physical attempt.
        # A successor of the same admitted job can include that spend in its run accounting.
        provider_history = (
            type(selected_receipt) is MethodJobComputeReceiptV3
            and origin_attempt is not None
            and origin_attempt <= control_job_attempt
            and (record.reconciled_control_job_attempt or origin_attempt) <= control_job_attempt
        )
        if (
            (origin_attempt != control_job_attempt and not provider_history)
            or selected_receipt.run_binding != run_binding
            or selected_receipt.budget_key != record.key
        ):
            raise PaidMethodJobUnresolvedError(
                "methodjob_compute_control_attempt_binding_mismatch"
            )
        ledger = getattr(producer_settlement_store, "_ledger", None)
        if type(ledger) is not FileBudgetLedger:
            raise PaidMethodJobUnresolvedError("methodjob_compute_budget_owner_unavailable")
        executor = cls(
            store=store,
            fresh_store_factory=fresh_store_factory,
            ledger=ledger,
            producer_settlement_store=producer_settlement_store,
            run_binding=run_binding,
            tariff_ref=selected_receipt.tariff_ref,
            provider_profile=provider_profile,
        )
        verified = executor.read_settled_receipt(record)
        if not isinstance(verified, MethodJobComputeReceiptV2) or verified != selected_receipt:
            raise PaidMethodJobUnresolvedError("methodjob_compute_selected_receipt_changed")
        return verified

    def _verify_receipt_links(
        self,
        reader: CoreJSONArtifactStore,
        *,
        receipt_manifest: Any,
        receipt_ref: SelectedArtifactRef,
        receipt: _MethodJobComputeReceipt,
        tariff: LocalMethodJobTariff,
        record: BudgetLedgerComputeReservation,
        require_settled: bool,
    ) -> None:
        try:
            signature = _validate_registered_tariff(tariff)
        except (TypeError, ValueError) as exc:
            raise PaidMethodJobUnresolvedError(
                "methodjob_compute_registered_source_changed"
            ) from exc
        if require_settled:
            if record.status != "settled" or record.selected_receipt_ref != receipt_ref:
                raise PaidMethodJobUnresolvedError("methodjob_compute_receipt_not_settled")
        elif (
            (
                record.status != "reserved"
                and not (record.status == "unknown" and record.provider_dispatch is not None)
            )
            or record.selected_receipt_ref is not None
            or record.actual_amount is not None
            or record.settlement_digest is not None
        ):
            raise PaidMethodJobUnresolvedError("methodjob_compute_reservation_not_pending")
        try:
            job_key = JobKey(value=receipt.method_job_key)
        except (TypeError, ValueError) as exc:
            raise PaidMethodJobUnresolvedError("methodjob_compute_receipt_job_key_invalid") from exc
        identity = {
            "schema_version": "scientist.autotune.methodjob_request_identity.v1",
            "run_binding": self._run_binding.model_dump(mode="json", exclude_none=True),
            "budget_key": self.budget_key,
            "method_job_key": receipt.method_job_key,
            "job_spec_sha256": receipt.job_spec_sha256,
            "request_basis_sha256": receipt.request_basis_sha256,
            "method_state_sha256": receipt.method_state_sha256,
            "tariff_ref": receipt.tariff_ref.model_dump(mode="json"),
            "tariff_id": receipt.tariff_id,
            "subject_refs": {
                key: ref.model_dump(mode="json")
                for key, ref in sorted(receipt.subject_refs.items())
            },
            "method_dispatch_binding": receipt.method_dispatch_binding.model_dump(
                mode="json"
            ),
        }
        if (
            record.event_id != receipt.event_id
            or record.key != self.budget_key
            or record.event_id != _event_id(self._run_binding, job_key)
            or record.request_digest != receipt.request_digest
            or receipt.request_digest != _compute_request_digest(identity, record.request_limit_usd)
            or record.reserved_amount != tariff.fixed_charge_usd
            or receipt.request_digest == ""
            or (
                require_settled
                and record.actual_amount != tariff.fixed_charge_usd
            )
            or (
                require_settled
                and record.settlement_digest != _receipt_digest(receipt)
            )
            or receipt.budget_key != self.budget_key
            or receipt.run_binding != self._run_binding
            or receipt.tariff_ref != self._tariff_ref
            or receipt.tariff_id != tariff.tariff_id
            or receipt.fixed_charge_usd != tariff.fixed_charge_usd
            or receipt.method_fqn != tariff.method_fqn
            or receipt.method_version != tariff.method_version
            or receipt.issues
            or "candidate" not in receipt.subject_refs
            or "benchmark_suite" not in receipt.subject_refs
        ):
            raise PaidMethodJobUnresolvedError("methodjob_compute_receipt_ledger_mismatch")
        self._require_provider_receipt(receipt, record)
        result_manifest = self._require_selected_ref(reader, receipt.method_result_ref)
        evidence_manifest = self._require_selected_ref(reader, receipt.method_evidence_ref)
        dispatch_binding = receipt.method_dispatch_binding
        selected_input_refs = {
            name: ref.model_dump(mode="json")
            for name, ref in sorted(receipt.subject_refs.items())
        }
        dispatch_input_refs = {
            name: ref.model_dump(mode="json")
            for name, ref in sorted(dispatch_binding.input_refs.items())
        }
        selected_input_schemas = {
            name: self._require_selected_ref(reader, ref).artifact_schema
            for name, ref in sorted(receipt.subject_refs.items())
        }
        dispatch_input_schemas = {
            name: schema.model_dump(mode="json") if schema is not None else None
            for name, schema in sorted(dispatch_binding.input_schemas.items())
        }
        selected_schema_values = {
            name: schema.model_dump(mode="json") if schema is not None else None
            for name, schema in sorted(selected_input_schemas.items())
        }
        if (
            dispatch_binding.method_fqn != receipt.method_fqn
            or dispatch_binding.method_version != signature.version
            or dispatch_input_refs != selected_input_refs
            or dispatch_input_schemas != selected_schema_values
            or result_manifest.kind != f"scientist.method_result.{signature.namespace}"
            or result_manifest.media_type != "application/json"
            or result_manifest.artifact_schema is None
            or result_manifest.artifact_schema.name != "polisyos.scientist.MethodResult"
            or result_manifest.artifact_schema.version != "0.1.0"
            or not _manifest_has_selected_input_edges(
                result_manifest,
                receipt.subject_refs,
            )
            or evidence_manifest.kind != "scientist.method_evidence"
            or evidence_manifest.media_type != "application/json"
            or evidence_manifest.artifact_schema is None
            or evidence_manifest.artifact_schema.name
            != "polisyos.scientist.MethodExecutionEvidence"
            or evidence_manifest.artifact_schema.version != "0.1.0"
            or not _manifest_has_edge(
                evidence_manifest,
                role="method_result",
                ref=receipt.method_result_ref,
            )
            or not _receipt_manifest_matches(receipt_manifest, receipt=receipt)
        ):
            raise PaidMethodJobUnresolvedError("methodjob_compute_output_manifest_mismatch")
        result_payload = _load_json(reader, receipt.method_result_ref)
        evidence_payload = _load_json(reader, receipt.method_evidence_ref)
        if not isinstance(evidence_payload, Mapping):
            raise PaidMethodJobUnresolvedError("methodjob_compute_output_payload_mismatch")
        try:
            evidence_binding = MethodDispatchBinding.model_validate(
                evidence_payload.get("method_dispatch_binding"),
                strict=True,
            )
        except (TypeError, ValueError) as exc:
            raise PaidMethodJobUnresolvedError(
                "methodjob_compute_dispatch_binding_unavailable"
            ) from exc
        if (
            not isinstance(result_payload, Mapping)
            or evidence_payload.get("method_dispatch_binding_status") != "recomputed"
            or evidence_binding.model_dump(mode="json")
            != dispatch_binding.model_dump(mode="json")
            or evidence_payload.get("method_fqn") != tariff.method_fqn
            or evidence_payload.get("backend") != tariff.method_backend
            or evidence_payload.get("result_ref") != str(receipt.method_result_ref.artifact_id)
            or evidence_payload.get("method_result_ref")
            != receipt.method_result_ref.model_dump(mode="json")
        ):
            raise PaidMethodJobUnresolvedError("methodjob_compute_output_payload_mismatch")

    def _require_provider_receipt(
        self, receipt: _MethodJobComputeReceipt, record: BudgetLedgerComputeReservation
    ) -> None:
        dispatch = record.provider_dispatch
        if dispatch is None:
            if type(receipt) is MethodJobComputeReceiptV3:
                raise PaidMethodJobUnresolvedError("methodjob_provider_reservation_missing")
            return
        profile = self._provider_profile
        if not isinstance(receipt, MethodJobComputeReceiptV3) or profile is None:
            raise PaidMethodJobUnresolvedError("methodjob_provider_receipt_not_established")
        charge = receipt.provider_charge
        if (
            receipt.control_job_attempt != dispatch.control_job_attempt
            or charge.charge.method_result_ref != receipt.method_result_ref
            or charge.charge.method_evidence_ref != receipt.method_evidence_ref
            or charge.charge.warnings != receipt.warnings
        ):
            raise PaidMethodJobUnresolvedError("methodjob_provider_charge_output_mismatch")
        charge.require_verified(
            profile,
            MethodJobProviderCall(
                profile_sha256=dispatch.profile_sha256,
                event_id=record.event_id,
                request_digest=record.request_digest,
                method_job_key=receipt.method_job_key,
                control_job_attempt=dispatch.control_job_attempt,
                charge_usd=record.reserved_amount,
            ),
        )

    def _job_result_from_receipt(self, receipt: _MethodJobComputeReceipt) -> JobResult:
        return JobResult(
            job_key=JobKey(value=receipt.method_job_key),
            method_result_ref=receipt.method_result_ref,
            method_evidence_ref=receipt.method_evidence_ref,
            issues=list(receipt.issues),
            warnings=list(receipt.warnings),
        )

    def _fresh_reader(self) -> CoreJSONArtifactStore:
        reader = self._fresh_store_factory()
        root = getattr(reader, "root", None)
        expected_root = getattr(self._store, "root", None)
        if isinstance(expected_root, Path) and isinstance(root, Path):
            if root.resolve() != expected_root.resolve():
                raise PaidMethodJobUnresolvedError("methodjob_compute_fresh_reader_root_mismatch")
        return reader

    @staticmethod
    def _require_selected_ref(store: CoreJSONArtifactStore, ref: SelectedArtifactRef):
        if type(ref) is not SelectedArtifactRef:
            raise TypeError("methodjob_compute_ref_must_be_selected")
        return resolve_manifest_by_profile(
            store,
            ref.artifact_id,
            ref.manifest_profile_sha256,
        )

    def _require_owner_resource(self) -> None:
        try:
            ledger_binding = self._ledger.continuation_binding()
            middleware_binding = self._budget_owner.continuation_binding()
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise PaidMethodJobUnresolvedError(
                "methodjob_compute_budget_owner_unavailable"
            ) from exc
        if ledger_binding != middleware_binding:
            raise PaidMethodJobUnresolvedError("methodjob_compute_budget_owner_mismatch")
        owner_state, remaining = self._ledger.load_for_admission(self.budget_key)
        if self.budget_key not in owner_state.limits or remaining is None:
            raise PaidMethodJobUnresolvedError("methodjob_compute_live_budget_cap_unavailable")

    def _require_live_dispatch_capability(self) -> None:
        require_live = getattr(self._budget_owner, "require_live_producer_run_binding", None)
        if not callable(require_live):
            raise PaidMethodJobUnresolvedError("methodjob_compute_live_run_capability_unavailable")
        try:
            require_live(self._run_binding)
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise PaidMethodJobUnresolvedError(
                "methodjob_compute_live_run_capability_unavailable"
            ) from exc

    def _mark_unknown(self, event_id: str, request_digest: str) -> None:
        try:
            current = self._ledger.resolve_compute(event_id)
            if current is not None and current.status == "reserved":
                self._ledger.mark_compute_unknown(event_id, request_digest)
        except (OSError, RuntimeError, TypeError, ValueError):
            # The unresolved record is still fail-closed in the durable ledger.
            return

    def _resolve_after_settlement_error(
        self,
        *,
        event_id: str,
        request_digest: str,
        receipt_ref: SelectedArtifactRef | None,
    ) -> BudgetLedgerComputeReservation | None:
        try:
            record = self._ledger.resolve_compute(event_id)
        except (OSError, RuntimeError, TypeError, ValueError):
            return None
        if (
            record is None
            or record.request_digest != request_digest
            or record.status != "settled"
            or receipt_ref is None
            or record.selected_receipt_ref != receipt_ref
        ):
            return None
        return record


def _snapshot_request_inputs(
    *,
    spec: JobSpec,
    method_state: Mapping[str, Any],
    request_basis: Mapping[str, Any],
    subject_refs: Mapping[str, SelectedArtifactRef],
) -> tuple[JobSpec, dict[str, Any], dict[str, Any], dict[str, SelectedArtifactRef]]:
    """Detach all caller-owned request values before hashing or dispatching."""
    if type(spec) is not JobSpec:
        raise TypeError("methodjob_compute_requires_exact_job_spec")
    if not all(isinstance(value, Mapping) for value in (method_state, request_basis, subject_refs)):
        raise TypeError("methodjob_compute_request_inputs_must_be_mappings")
    try:
        return (
            spec.model_copy(deep=True),
            deepcopy(dict(method_state)),
            deepcopy(dict(request_basis)),
            deepcopy(dict(subject_refs)),
        )
    except (TypeError, ValueError) as exc:
        raise ValueError("methodjob_compute_request_snapshot_failed") from exc


def _event_id(binding: BudgetLedgerProducerRunBinding, job_key: JobKey) -> str:
    """Build one stable event identity for an exact run-bound JobSpec."""
    digest = fingerprint(
        {
            "run_binding": binding.model_dump(mode="json", exclude_none=True),
            "job_key": job_key.value,
        },
        canon_spec=_SAFE_CANON_SPEC,
    )
    return f"autotune-methodjob:{digest}"


def _compute_request_digest(identity: Mapping[str, Any], limit_usd: Decimal | None) -> str:
    if limit_usd is not None:
        identity = {**identity, "request_limit_usd": str(limit_usd)}
    return fingerprint(identity, canon_spec=_SAFE_CANON_SPEC)


def _receipt_digest(receipt: _MethodJobComputeReceipt) -> str:
    """Fingerprint the exact typed receipt used as the ledger settlement digest."""
    return fingerprint(receipt.model_dump(mode="json", exclude_none=True), canon_spec=_SAFE_CANON_SPEC)


def _load_json(store: CoreJSONArtifactStore, ref: SelectedArtifactRef) -> Any:
    """Load one persisted JSON body without applying consumer-specific semantics."""
    from .models import load_json_artifact

    return load_json_artifact(store, ref)


def _receipt_manifest_matches(
    manifest: Any,
    *,
    receipt: _MethodJobComputeReceipt,
) -> bool:
    """Bind receipt bytes to their tariff, subject, output and producer edges."""
    schema = getattr(manifest, "artifact_schema", None)
    producer = getattr(manifest, "producer", None)
    receipt_version = _receipt_artifact_version(receipt)
    expected = {
        ("tariff", str(receipt.tariff_ref.artifact_id), receipt.tariff_ref.manifest_profile_sha256),
        *(
            (f"subject_{name}", str(ref.artifact_id), ref.manifest_profile_sha256)
            for name, ref in receipt.subject_refs.items()
        ),
        (
            "method_result",
            str(receipt.method_result_ref.artifact_id),
            receipt.method_result_ref.manifest_profile_sha256,
        ),
        (
            "method_evidence",
            str(receipt.method_evidence_ref.artifact_id),
            receipt.method_evidence_ref.manifest_profile_sha256,
        ),
    }
    actual = {
        (item.role, str(item.artifact_id), item.manifest_profile_sha256)
        for item in getattr(manifest, "inputs", ())
    }
    return (
        getattr(manifest, "kind", None) == _RECEIPT_KIND
        and getattr(manifest, "media_type", None) == "application/json"
        and schema is not None
        and schema.name == _RECEIPT_SCHEMA
        and schema.version == receipt_version
        and producer is not None
        and producer.component == "polisyos.scientist.methods.autotune.paid_methodjob"
        and producer.version == receipt_version
        and actual == expected
    )


def _receipt_artifact_version(receipt: _MethodJobComputeReceipt) -> str:
    if type(receipt) is MethodJobComputeReceiptV3:
        return _PROVIDER_RECEIPT_ARTIFACT_VERSION
    if type(receipt) is MethodJobComputeReceiptV2:
        return _RECEIPT_ARTIFACT_VERSION
    return "1.0"


def _receipt_model(manifest: Any) -> type[MethodJobComputeReceipt]:
    schema = getattr(manifest, "artifact_schema", None)
    if schema is None or schema.name != _RECEIPT_SCHEMA:
        raise ValueError("methodjob_compute_selected_receipt_schema_invalid")
    receipt_type = {
        "1.0": MethodJobComputeReceipt,
        _RECEIPT_ARTIFACT_VERSION: MethodJobComputeReceiptV2,
        _PROVIDER_RECEIPT_ARTIFACT_VERSION: MethodJobComputeReceiptV3,
    }.get(schema.version)
    if receipt_type is None:
        raise ValueError("methodjob_compute_selected_receipt_version_unsupported")
    return receipt_type


def _manifest_has_edge(
    manifest: Any,
    *,
    role: str,
    ref: SelectedArtifactRef,
) -> bool:
    """Require one exact selected profile edge while allowing additional lineage."""
    matching = [item for item in getattr(manifest, "inputs", ()) if item.role == role]
    return len(matching) == 1 and (
        str(matching[0].artifact_id), matching[0].manifest_profile_sha256
    ) == (str(ref.artifact_id), ref.manifest_profile_sha256)


def _manifest_has_selected_input_edges(
    manifest: Any,
    refs: Mapping[str, SelectedArtifactRef],
) -> bool:
    """Require the MethodResult to cite each exact selected request input once."""
    actual = [item for item in getattr(manifest, "inputs", ()) if item.role.startswith("input:")]
    expected = {
        f"input:{name}": (str(ref.artifact_id), ref.manifest_profile_sha256)
        for name, ref in refs.items()
    }
    observed = {item.role: (str(item.artifact_id), item.manifest_profile_sha256) for item in actual}
    return len(actual) == len(observed) == len(expected) and observed == expected


__all__ = [
    "LocalMethodJobTariff",
    "MethodJobComputeReceipt",
    "MethodJobComputeReceiptV2",
    "MethodJobComputeReceiptV3",
    "PaidMethodJobExecutor",
    "PaidMethodJobOutcome",
    "PaidMethodJobUnresolvedError",
    "persist_local_methodjob_tariff",
]
