"""N9's internal promotion permit and the Runtime owner bridge."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from contextlib import suppress
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import gettempdir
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
_CONTROLLED_PROMOTION_MAX_REQUEST_BYTES = 1024 * 1024
_CONTROLLED_PROMOTION_MAX_RESULT_BYTES = 64 * 1024
_CONTROLLED_PROMOTION_CHILD_TIMEOUT_SECONDS = 300
_CONTROLLED_PROMOTION_CHILD_TERMINATE_SECONDS = 5
_AUTHORITY_HOST_SESSION_SLOT = "_polisyos_loaded_host_v1"
_AUTHORITY_WHEEL_DIRECTORY_ENV = "POLISYOS_AUTHORITY_WHEEL_DIRECTORY"
_AUTHORITY_LOCAL_READ_LIMIT_MIB = 400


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


def _controlled_authority_configuration() -> tuple[Path, Path, int]:
    """Resolve only the existing local authority host and wheel depot."""
    repo_root = Path(__file__).resolve().parents[4]
    authority_tool = repo_root / "tools/authority"
    try:
        if (
            authority_tool.resolve(strict=True) != authority_tool
            or not authority_tool.is_file()
            or not os.access(authority_tool, os.X_OK)
        ):
            raise OSError("authority_tool_unavailable")
    except (OSError, RuntimeError) as exc:
        raise ProtectedPromotionRefusalError(
            "protected_promotion_authority_host_unavailable"
        ) from exc

    wheel_directory: Path | None = None
    read_limit_mib = _AUTHORITY_LOCAL_READ_LIMIT_MIB
    session = sys.__dict__.get(_AUTHORITY_HOST_SESSION_SLOT)
    if (
        type(session) is dict
        and session.get("phase") == "collecting"
        and session.get("pid") == os.getpid()
    ):
        selector = session.get("external_source_selector")
        selected_directory = getattr(selector, "_wheel_directory", None)
        selected_limit = getattr(selector, "_read_limit_bytes", None)
        if selected_directory is not None:
            if not isinstance(selected_directory, Path) or type(selected_limit) is not int:
                raise ProtectedPromotionRefusalError(
                    "protected_promotion_authority_wheel_directory_invalid"
                )
            mib_bytes = 1024 * 1024
            if (
                selected_limit <= 0
                or selected_limit % mib_bytes != 0
                or selected_limit // mib_bytes > _AUTHORITY_LOCAL_READ_LIMIT_MIB
            ):
                raise ProtectedPromotionRefusalError(
                    "protected_promotion_authority_wheel_read_limit_invalid"
                )
            wheel_directory = selected_directory
            read_limit_mib = selected_limit // mib_bytes

    if wheel_directory is None:
        configured_directory = os.environ.get(_AUTHORITY_WHEEL_DIRECTORY_ENV)
        if not configured_directory:
            raise ProtectedPromotionRefusalError(
                "protected_promotion_authority_wheel_directory_unavailable"
            )
        wheel_directory = Path(configured_directory)
        if not wheel_directory.is_absolute():
            raise ProtectedPromotionRefusalError(
                "protected_promotion_authority_wheel_directory_invalid"
            )
    try:
        if wheel_directory.resolve(strict=True) != wheel_directory or not wheel_directory.is_dir():
            raise OSError("authority_wheel_directory_unavailable")
    except (OSError, RuntimeError) as exc:
        raise ProtectedPromotionRefusalError(
            "protected_promotion_authority_wheel_directory_unavailable"
        ) from exc
    return authority_tool, wheel_directory, read_limit_mib


def _controlled_authority_environment() -> dict[str, str]:
    """Pass only the ordinary paths required by the fixed authority launcher."""
    home = os.environ.get("HOME", "/")
    temporary = os.environ.get("TMPDIR", gettempdir())
    return {"PATH": "/usr/bin:/bin", "HOME": home, "TMPDIR": temporary}


def _stop_controlled_authority_process(process: subprocess.Popen[bytes]) -> None:
    """Stop and reap the complete fresh authority process group."""
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)
    try:
        process.wait(timeout=_CONTROLLED_PROMOTION_CHILD_TERMINATE_SECONDS)
    except subprocess.TimeoutExpired:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()
    finally:
        for name in ("stdin", "stdout", "stderr"):
            pipe = getattr(process, name, None)
            if pipe is not None:
                with suppress(OSError):
                    pipe.close()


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
        """Use a fresh controlled child for internal status or the sandbox test path."""
        return self._commit_prepared_request(request)

    def _commit_prepared_request(
        self, request: ProtectedPromotionRequest
    ) -> ProtectedPromotionResult:
        """Resolve exact retries and dispatch through the applicable shared writer path."""
        try:
            receipt = self.get_receipt(request)
            if receipt is not None:
                return ProtectedPromotionResult(
                    status="replayed", reason="protected_promotion_replayed", receipt=receipt
                )
            if request.scope.purpose == "internal_policy_status_promotion":
                if (
                    request.selected_source_ref.kind != CANONICAL_PROMOTION_SELECTION_KIND
                    or request.selected_source_ref.media_type != "application/json"
                ):
                    raise ProtectedPromotionRefusalError("protected_promotion_source_kind_mismatch")
                return self._commit_internal_request_in_child(request)
            return self._commit_sandbox_request(request)
        except ProtectedPromotionRefusalError as exc:
            return ProtectedPromotionResult(status="blocked", reason=str(exc))

    def _commit_internal_request_in_child(
        self, request: ProtectedPromotionRequest
    ) -> ProtectedPromotionResult:
        """Dispatch one exact internal request to a new locked authority child."""
        request_bytes = request.model_dump_json().encode("utf-8")
        if len(request_bytes) > _CONTROLLED_PROMOTION_MAX_REQUEST_BYTES:
            return ProtectedPromotionResult(
                status="blocked", reason="protected_promotion_request_size_invalid"
            )
        try:
            authority_tool, wheel_directory, read_limit_mib = _controlled_authority_configuration()
        except ProtectedPromotionRefusalError as exc:
            return ProtectedPromotionResult(status="blocked", reason=str(exc))
        command = [
            str(authority_tool),
            "--wheel-dir",
            str(wheel_directory),
            "--native-profile",
            "locked-wheel-providers",
            "--local-wheel-read-mib",
            str(read_limit_mib),
            "protected-promotion",
        ]
        process: subprocess.Popen[bytes] | None = None
        try:
            process = subprocess.Popen(  # noqa: S603
                command,
                cwd=str(authority_tool.parent.parent),
                env=_controlled_authority_environment(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
            )
            output, _stderr = process.communicate(
                input=request_bytes,
                timeout=_CONTROLLED_PROMOTION_CHILD_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            if process is not None:
                _stop_controlled_authority_process(process)
            return self._confirmed_child_outcome(request, process_return_code=None, output=None)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            if process is not None:
                _stop_controlled_authority_process(process)
            return self._confirmed_child_outcome(request, process_return_code=None, output=None)
        except BaseException:
            if process is not None:
                _stop_controlled_authority_process(process)
            raise
        if process is None:
            return self._confirmed_child_outcome(request, process_return_code=None, output=None)
        return self._confirmed_child_outcome(
            request,
            process_return_code=process.returncode,
            output=output,
        )

    def _confirmed_child_outcome(
        self,
        request: ProtectedPromotionRequest,
        *,
        process_return_code: int | None,
        output: bytes | None,
    ) -> ProtectedPromotionResult:
        """Accept a child success only after the actual store confirms its receipt."""
        child_result: ProtectedPromotionResult | None = None
        if output is not None and len(output) <= _CONTROLLED_PROMOTION_MAX_RESULT_BYTES:
            try:
                child_result = ProtectedPromotionResult.model_validate_json(output)
            except (TypeError, ValueError):
                child_result = None
        receipt = self.get_receipt(request)
        if receipt is not None:
            if (
                child_result is not None
                and child_result.status != "blocked"
                and child_result.receipt == receipt
                and process_return_code == 0
            ):
                return child_result
            return ProtectedPromotionResult(
                status="replayed",
                reason="protected_promotion_replayed",
                receipt=receipt,
            )
        if child_result is not None and child_result.status == "blocked":
            return child_result
        if process_return_code is None:
            reason = "protected_promotion_child_completion_uncertain"
        elif child_result is None:
            reason = "protected_promotion_child_response_invalid"
        else:
            reason = "protected_promotion_child_receipt_not_confirmed"
        return ProtectedPromotionResult(status="blocked", reason=reason)

    def _commit_sandbox_request(
        self, request: ProtectedPromotionRequest
    ) -> ProtectedPromotionResult:
        """Keep isolated sandbox promotions on their existing genuine owner path."""
        head = self._store.get_protected_promotion_head(request.scope)
        if head is None:
            raise ProtectedPromotionRefusalError("protected_promotion_appointment_unavailable")
        permit = self._n9.issue_protected_promotion_permit(request, head=head)
        return self._store.commit_protected_promotion(
            request, permit=permit, source_store=self._n9.protected_promotion_artifacts
        )

    def get_receipt(
        self, request: ProtectedPromotionRequest
    ) -> ProtectedPromotionEffectReceipt | None:
        """Read an exact historical receipt without invoking the issuer or writer."""
        return self._store.get_protected_promotion_receipt(request)


def _emit_controlled_promotion_result(result: ProtectedPromotionResult) -> None:
    """Emit one typed result without forwarding process configuration or secrets."""
    sys.stdout.write(result.model_dump_json() + "\n")
    sys.stdout.flush()


def controlled_promotion_main(argv: list[str]) -> int:
    """Run one internal promotion request in a fresh controlled child.

    The request is the only transported payload. This entrypoint does not create
    a control database, N9 signer, or appointment; without an existing owner it
    returns a typed blocked result.
    """
    if type(argv) is not list or argv:
        sys.stderr.write("protected_promotion_arguments_invalid\n")
        return 64
    try:
        request_bytes = sys.stdin.buffer.read(_CONTROLLED_PROMOTION_MAX_REQUEST_BYTES + 1)
    except (AttributeError, OSError, RuntimeError):
        sys.stderr.write("protected_promotion_request_transport_unavailable\n")
        return 65
    if not request_bytes or len(request_bytes) > _CONTROLLED_PROMOTION_MAX_REQUEST_BYTES:
        sys.stderr.write("protected_promotion_request_size_invalid\n")
        return 65
    try:
        request = ProtectedPromotionRequest.model_validate_json(request_bytes)
    except (TypeError, ValueError):
        sys.stderr.write("protected_promotion_request_invalid\n")
        return 65
    if request.scope.purpose != "internal_policy_status_promotion":
        _emit_controlled_promotion_result(
            ProtectedPromotionResult(
                status="blocked",
                reason="protected_promotion_internal_purpose_required",
            )
        )
        return 0

    try:
        from polisyos.runtime.quality.confidence_ledger import (
            ConfidenceLedgerError,
            _require_protected_execution_current,
        )
    except (ImportError, OSError, RuntimeError):
        _emit_controlled_promotion_result(
            ProtectedPromotionResult(
                status="blocked",
                reason="protected_execution_capture_unavailable",
            )
        )
        return 78
    try:
        _require_protected_execution_current()
    except ConfidenceLedgerError as exc:
        _emit_controlled_promotion_result(
            ProtectedPromotionResult(
                status="blocked",
                reason=f"confidence_ledger_refused:{exc.code}",
            )
        )
        return 78
    except (OSError, RuntimeError, TypeError, ValueError):
        _emit_controlled_promotion_result(
            ProtectedPromotionResult(
                status="blocked",
                reason="protected_execution_capture_unavailable",
            )
        )
        return 78

    _emit_controlled_promotion_result(
        ProtectedPromotionResult(
            status="blocked",
            reason="protected_promotion_runtime_owner_not_established",
        )
    )
    return 0
