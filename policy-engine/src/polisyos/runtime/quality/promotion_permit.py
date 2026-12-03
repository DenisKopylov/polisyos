"""N9's internal promotion permit and the Runtime owner bridge."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from polisyos.core import artifacts, canon
from polisyos.core.contracts import (
    PromotionDigest,
    PromotionIdentifier,
    ProtectedPromotionEffectReceipt,
    ProtectedPromotionRequest,
    ProtectedPromotionResult,
    ProtectedPromotionScope,
    SelectedArtifactRef,
)
from polisyos.runtime.http.errors import RuntimeDependencyError

if TYPE_CHECKING:
    from polisyos.runtime.http.services.control_plane_store import ControlPlaneStore
    from polisyos.runtime.quality.promotion_sequence import CanonicalN9PromotionPort

_PERMIT_SCHEMA = "polisyos.runtime.n9_protected_promotion_permit.v1"
_PERMIT_SIGNING_DOMAIN = _PERMIT_SCHEMA.encode()
_PERMIT_TTL = timedelta(minutes=5)
SANDBOX_PROMOTION_SELECTION_KIND = "runtime.n9.sandbox_promotion_selection"
CANONICAL_PROMOTION_SELECTION_KIND = "runtime.eval_safety.canonical_promotion_replay"


class _PromotionModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class ProtectedPromotionRefusalError(ValueError):
    """A fail-closed outcome at the protected promotion boundary."""


class N9PromotionAppointment(_PromotionModel):
    """Deployment-owned appointment of an N9 issuer for one scope and requester."""

    scope: ProtectedPromotionScope
    requester_identity: PromotionIdentifier
    issuer_identity: PromotionIdentifier
    issuer_public_key_pem: str = Field(min_length=1, max_length=4096)
    valid_from: AwareDatetime
    expires_at: AwareDatetime

    @model_validator(mode="after")
    def _nonempty_authority_window(self) -> Self:
        if self.valid_from >= self.expires_at:
            raise ValueError("protected_promotion_appointment_window_invalid")
        return self

    def build_verifier(self) -> tuple[artifacts.Ed25519Verifier, str]:
        """Bind signature verification to the exact appointed key and N9 identity."""
        verifier = artifacts.Ed25519Verifier(strict_identity=True)
        key_id = verifier.load_trusted_key_pem(
            self.issuer_public_key_pem.encode(), identity=self.issuer_identity
        )
        return verifier, key_id


class ProtectedPromotionHead(_PromotionModel):
    """Current appointment, source selection and internal status in one SQL row."""

    appointment: N9PromotionAppointment
    authority_generation: int = Field(ge=1)
    revoked: bool = False
    selected_source_ref: SelectedArtifactRef
    candidate_ref: SelectedArtifactRef
    current_effect_ref: PromotionDigest | None = None

    def require_live_request(self, request: ProtectedPromotionRequest, *, now: datetime) -> None:
        """Enforce the current recipient, source and predecessor under the appointment."""
        if request.scope != self.appointment.scope:
            raise ProtectedPromotionRefusalError("protected_promotion_scope_mismatch")
        if request.requester_identity != self.appointment.requester_identity:
            raise ProtectedPromotionRefusalError("protected_promotion_requester_not_appointed")
        if self.revoked:
            raise ProtectedPromotionRefusalError("protected_promotion_appointment_revoked")
        if not self.appointment.valid_from <= now < self.appointment.expires_at:
            raise ProtectedPromotionRefusalError("protected_promotion_appointment_not_current")
        if request.expected_predecessor_ref != self.current_effect_ref:
            raise ProtectedPromotionRefusalError("protected_promotion_predecessor_changed")
        if (
            request.selected_source_ref != self.selected_source_ref
            or request.candidate_ref != self.candidate_ref
        ):
            raise ProtectedPromotionRefusalError("protected_promotion_selected_source_changed")


class _N9PromotionPermitClaims(_PromotionModel):
    schema_version: Literal["polisyos.runtime.n9_protected_promotion_permit.v1"] = _PERMIT_SCHEMA
    request: ProtectedPromotionRequest
    issuer_identity: PromotionIdentifier
    authority_generation: int = Field(ge=1)
    issued_at: AwareDatetime
    expires_at: AwareDatetime

    def signing_bytes(self) -> bytes:
        return canon.to_canonical_bytes(self.model_dump(mode="json"))


class N9ProtectedPromotionPermit(_PromotionModel):
    """Purpose-bound authorization signed by the current N9 appointee."""

    claims: _N9PromotionPermitClaims
    signature: artifacts.DetachedSignature

    @property
    def permit_ref(self) -> str:
        """Return the immutable signed permit identity used for idempotent retries."""
        return canon.fingerprint(self.model_dump(mode="json"), prefix=True)

    def require_current_window(self, *, now: datetime) -> None:
        """Check the signed permit clock at the point of proposed use."""
        if not self.claims.issued_at <= now < self.claims.expires_at:
            raise ProtectedPromotionRefusalError("protected_promotion_permit_not_current")

    def verify_live(
        self, request: ProtectedPromotionRequest, *, head: ProtectedPromotionHead, now: datetime
    ) -> None:
        """Reverify the signed request under Runtime's locked current appointment."""
        claim = self.claims
        head.require_live_request(request, now=now)
        if claim.request != request:
            raise ProtectedPromotionRefusalError("protected_promotion_permit_request_mismatch")
        if claim.authority_generation != head.authority_generation:
            raise ProtectedPromotionRefusalError("protected_promotion_authority_generation_changed")
        self.require_current_window(now=now)
        appointment = head.appointment
        if (
            claim.issuer_identity != appointment.issuer_identity
            or not appointment.valid_from <= claim.issued_at < claim.expires_at
            or claim.expires_at > min(appointment.expires_at, claim.issued_at + _PERMIT_TTL)
        ):
            raise ProtectedPromotionRefusalError("protected_promotion_permit_appointment_mismatch")
        verifier, expected_key_id = appointment.build_verifier()
        content = claim.signing_bytes()
        artifact_id = artifacts.ArtifactID(canon.content_hash(content, prefix=True))
        if (
            self.signature.signer_identity != appointment.issuer_identity
            or self.signature.key_id != expected_key_id
            or not verifier.verify(artifact_id, content, _PERMIT_SIGNING_DOMAIN, self.signature).ok
        ):
            raise ProtectedPromotionRefusalError("protected_promotion_permit_signature_invalid")


def _sign_n9_permit(
    *,
    request: ProtectedPromotionRequest,
    head: ProtectedPromotionHead,
    signer: artifacts.Ed25519Signer,
    now: datetime,
) -> N9ProtectedPromotionPermit:
    """Sign the already-resolved decision once through the canonical N9 issuer."""
    head.require_live_request(request, now=now)
    appointment = head.appointment
    _, key_id = appointment.build_verifier()
    if signer.key_id != key_id:
        raise ProtectedPromotionRefusalError("protected_promotion_n9_issuer_not_appointed")
    claims = _N9PromotionPermitClaims(
        request=request,
        issuer_identity=appointment.issuer_identity,
        authority_generation=head.authority_generation,
        issued_at=now,
        expires_at=min(now + _PERMIT_TTL, appointment.expires_at),
    )
    content = claims.signing_bytes()
    signature = signer.sign(
        artifacts.ArtifactID(canon.content_hash(content, prefix=True)),
        content,
        _PERMIT_SIGNING_DOMAIN,
        signer_identity=appointment.issuer_identity,
    )
    return N9ProtectedPromotionPermit(claims=claims, signature=signature)


class SandboxPromotionSelection(_PromotionModel):
    """Owner-selected candidate for an isolated, purpose-scoped rehearsal."""

    schema_version: Literal["polisyos.runtime.n9.sandbox_promotion_selection.v1"] = (
        "polisyos.runtime.n9.sandbox_promotion_selection.v1"
    )
    scope: ProtectedPromotionScope
    candidate_ref: SelectedArtifactRef

    @model_validator(mode="after")
    def _scope_is_sandbox(self) -> Self:
        if self.scope.purpose != "sandbox_internal_policy_status_promotion":
            raise ValueError("protected_promotion_sandbox_scope_required")
        return self


def read_promotion_selection(
    store: artifacts.ArtifactStore, request: ProtectedPromotionRequest
) -> object:
    """Resolve the selected source and candidate by actual content for issuer and writer."""
    source = request.selected_source_ref
    sandbox = request.scope.purpose == "sandbox_internal_policy_status_promotion"
    expected_kind = (
        SANDBOX_PROMOTION_SELECTION_KIND if sandbox else CANONICAL_PROMOTION_SELECTION_KIND
    )
    if source.kind != expected_kind or source.media_type != "application/json":
        raise ProtectedPromotionRefusalError("protected_promotion_source_kind_mismatch")
    try:
        artifacts.load_core_json_artifact(store, request.candidate_ref)
        payload = artifacts.load_core_json_artifact(store, source)
    except (RuntimeDependencyError, OSError, KeyError, TypeError, ValueError) as exc:
        raise ProtectedPromotionRefusalError("protected_promotion_source_unresolved") from exc
    if sandbox:
        try:
            selection = SandboxPromotionSelection.model_validate(payload)
        except ValueError as exc:
            raise ProtectedPromotionRefusalError(
                "protected_promotion_source_binding_invalid"
            ) from exc
        if selection.scope != request.scope or selection.candidate_ref != request.candidate_ref:
            raise ProtectedPromotionRefusalError("protected_promotion_source_binding_invalid")
        if request.candidate_ref.kind == "ir.normative_arbitration_result":
            from polisyos.scientist.policy_design import verify_selected_normative_decision

            try:
                verify_selected_normative_decision(
                    store, request.candidate_ref, case_id=request.scope.subject_id
                )
            except (
                ArithmeticError,
                RuntimeDependencyError,
                OSError,
                KeyError,
                TypeError,
                ValueError,
            ) as exc:
                raise ProtectedPromotionRefusalError(
                    "protected_promotion_normative_decision_unverified"
                ) from exc
    return payload


class RuntimeProtectedPromotion:
    """Runtime's default consumer of a prepared action from the L6 adapter."""

    def __init__(self, *, store: ControlPlaneStore, n9: CanonicalN9PromotionPort) -> None:
        self._store = store
        self._n9 = n9

    def uses_control_store(self, store: ControlPlaneStore) -> bool:
        """Confirm that the installed writer shares the admitting job's SQL owner."""
        return self._store is store

    def uses_artifact_store(self, store: artifacts.ArtifactStore) -> bool:
        """Confirm that the issuer reads the worker's actual selected-source owner."""
        try:
            return self._n9.protected_promotion_artifacts is store
        except ProtectedPromotionRefusalError:
            return False

    def prepare(
        self,
        *,
        scope: ProtectedPromotionScope,
        requester_identity: str,
        attempt_id: str,
        candidate_ref: SelectedArtifactRef,
    ) -> ProtectedPromotionRequest | None:
        """Prepare the current selection from the actual owner state without effects."""
        head = self._store.get_protected_promotion_head(scope)
        past = self._store.get_protected_promotion_attempt(scope, attempt_id=attempt_id)
        if past is not None:
            if (
                past.request.requester_identity != requester_identity
                or past.request.candidate_ref != candidate_ref
            ):
                return None
            return past.request
        if (
            head is None
            or head.appointment.requester_identity != requester_identity
            or head.candidate_ref != candidate_ref
        ):
            return None
        return ProtectedPromotionRequest(
            scope=scope,
            requester_identity=requester_identity,
            attempt_id=attempt_id,
            expected_predecessor_ref=head.current_effect_ref,
            candidate_ref=candidate_ref,
            selected_source_ref=head.selected_source_ref,
        )

    def __call__(self, request: ProtectedPromotionRequest) -> ProtectedPromotionResult:
        """Use one N9-issued permit or report an exact blocked or replayed outcome."""
        try:
            receipt = self.get_receipt(request)
            if receipt is not None:
                return ProtectedPromotionResult(
                    status="replayed", reason="protected_promotion_replayed", receipt=receipt
                )
            head = self._store.get_protected_promotion_head(request.scope)
            if head is None:
                raise ProtectedPromotionRefusalError("protected_promotion_appointment_unavailable")
            permit = self._n9.issue_protected_promotion_permit(request, head=head)
            return self._store.commit_protected_promotion(
                request, permit=permit, source_store=self._n9.protected_promotion_artifacts
            )
        except ProtectedPromotionRefusalError as exc:
            return ProtectedPromotionResult(status="blocked", reason=str(exc))

    def get_receipt(
        self, request: ProtectedPromotionRequest
    ) -> ProtectedPromotionEffectReceipt | None:
        """Read an exact historical receipt without invoking the issuer or writer."""
        return self._store.get_protected_promotion_receipt(request)
