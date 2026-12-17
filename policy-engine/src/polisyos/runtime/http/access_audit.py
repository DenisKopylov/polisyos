"""Append-only audit logging for runtime reads and authorization decisions."""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from functools import partial
from hashlib import sha256
from importlib import import_module
from typing import TYPE_CHECKING, Annotated, Any, Literal, TextIO, cast

from anyio import to_thread
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    StrictBool,
    StrictInt,
    StrictStr,
    StringConstraints,
    model_serializer,
    model_validator,
)

from polisyos.common.serialization import fast_json_dumps
from polisyos.core import artifacts, canon
from polisyos.core.contracts.runtime import (
    CompletedExAnteCandidateSource,
    CompletedExAnteComparisonRequest,
)
from polisyos.runtime.http.services.human_decision_contracts import (
    HUMAN_DECISION_EXPOSURE_EVENT_ARTIFACT_KIND,
    HUMAN_DECISION_EXPOSURE_EVENT_MANIFEST_VERSION,
    HumanDecisionExposureAuditEvent,
)
from polisyos.runtime.quality import GovernanceMetadata

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from contextlib import AbstractContextManager
    from pathlib import Path
    from typing import Protocol

    from fastapi import Request

    from polisyos.runtime.http.services.organization_appointments import OrganizationActionDecision
    from polisyos.runtime.http.services.organization_authority import OrganizationMembership

    class _CasRef(Protocol):
        @property
        def artifact_id(self) -> object: ...

    class _AuthorityWriteResult(Protocol):
        @property
        def cas_ref(self) -> _CasRef: ...

        @property
        def payload_sha256(self) -> str: ...

    class _ExposureSignatureVerification(Protocol):
        status: artifacts.SignatureVerificationStatus
        signer_identity: str | None
        key_id: str | None

    class _ExposureArtifactStore(Protocol):
        def has(self, artifact_ref: str) -> bool: ...

        def ownership_evidence(
            self,
            *,
            tenant_id: str | None,
            cell_id: str | None,
        ) -> Mapping[str, object]: ...

        def get_signature(
            self,
            artifact_ref: artifacts.ArtifactID,
        ) -> object | None: ...

        def sign_artifact(
            self,
            artifact_ref: artifacts.ArtifactID,
            signer: artifacts.Ed25519Signer,
            *,
            signer_identity: str,
        ) -> object: ...

        def verify_signature(
            self,
            artifact_ref: artifacts.ArtifactID,
            verifier: artifacts.Ed25519Verifier,
            *,
            strict_identity: bool,
        ) -> artifacts.SignatureVerificationResult: ...

    class _ExposureAuthoritySink(Protocol):
        def has_artifact(self, artifact_ref: str) -> bool: ...

        def ownership_evidence(
            self,
            *,
            tenant_id: str | None,
            cell_id: str | None,
        ) -> Mapping[str, object]: ...

        def write_authority_artifact(
            self,
            payload: object,
            options: artifacts.ArtifactWriteOptions,
            *,
            authority_fields: Mapping[str, object],
        ) -> _AuthorityWriteResult: ...

        def get_artifact_signature(self, artifact_ref: str) -> object | None: ...

        def sign_artifact(
            self,
            artifact_ref: str,
            signer: artifacts.Ed25519Signer,
            *,
            signer_identity: str,
        ) -> object: ...

        def verify_artifact_signature(
            self,
            artifact_ref: str,
            verifier: object,
            *,
            strict_identity: bool,
        ) -> _ExposureSignatureVerification: ...


logger = logging.getLogger("polisyos.runtime.authorization_audit")

try:  # pragma: no cover - platform import; production and CI are POSIX
    import fcntl
except ModuleNotFoundError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]


_AUDIT_LOCKS_GUARD = threading.Lock()
_AUDIT_LOCKS: dict[str, threading.RLock] = {}
_AUTHORIZATION_EVENT_TYPE = "runtime.authorization.decision"
_AUTHORIZATION_AUDIT_APPEND_SEAL = object()
_OrganizationAppointmentId = Annotated[
    StrictStr,
    StringConstraints(pattern=r"^\S+$", min_length=1, max_length=512),
]
_OrganizationAppointmentRevision = Annotated[
    StrictInt,
    Field(ge=1, le=2**63 - 1),
]
_OrganizationAppointmentRef = tuple[
    _OrganizationAppointmentId,
    _OrganizationAppointmentId,
    _OrganizationAppointmentRevision,
]
_EXPOSURE_EVENT_TYPE = "runtime.human_decision.exposure"
_EXPOSURE_RESERVATION_EVENT_TYPE = "runtime.human_decision.exposure_delivery_reserved"


class RuntimeAuthorizationAuditError(RuntimeError):
    """Signal that a mutation decision could not reach the authority audit."""


class HumanDecisionExposureReplayError(RuntimeAuthorizationAuditError):
    """Signal that a delivery slot is already reserved or completed."""


class RuntimeAuthorizationOutcome(StrEnum):
    """Closed terminal authorization outcomes."""

    ALLOW = "allow"
    DENY = "deny"


@dataclass(frozen=True, slots=True)
class RuntimeAuditScanResult:
    """One read-only census of the existing append-only access trail."""

    entries: tuple[dict[str, object], ...]
    path_exists: bool
    nonblank_line_count: int
    parsed_object_count: int
    malformed_json_line_count: int
    nonobject_line_count: int
    audit_read_error_count: int
    invalid_authorization_event_count: int = 0
    authorization_decisions: tuple[RuntimeAuthorizationAuditEvent, ...] = ()


class RuntimeAuthorizationTargetDecision(BaseModel):
    """One canonical policy result for an exact related bound resource."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    resource_id: str
    resource_digest: str
    permission: str
    outcome: RuntimeAuthorizationOutcome
    opa_policy: str
    opa_reasons: tuple[str, ...]


class RuntimeAuthorizationRunContext(BaseModel):
    """Exact selected-run/Core-attempt context frozen by the canonical binding owner."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    context_version: Literal["runtime.run.method_metric_context.v1"]
    selection_run_id: str = Field(min_length=1)
    core_run_id: str = Field(min_length=1)
    control_job_id: str | None
    core_manifest_ref: artifacts.ArtifactRef | None
    tenant_id: str = Field(min_length=1)
    cell_id: str = Field(min_length=1)


class RuntimeAuthorizationComparisonBasis(BaseModel):
    """Typed immutable comparison owner basis; lookup keys carry no policy authority."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    job_id: str = Field(min_length=1)
    attempt: int = Field(ge=1)
    state_ref: artifacts.ArtifactRef | None
    request: CompletedExAnteComparisonRequest | None


class RuntimeAuthorizationRelatedRunContext(BaseModel):
    """A content-bound source selection and its separately resolved policy target."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source: CompletedExAnteCandidateSource
    run_context: RuntimeAuthorizationRunContext
    source_state_ref: artifacts.ArtifactRef
    vector_ref: artifacts.ArtifactRef
    selection_job_id: str = Field(min_length=1)
    selection_attempt: int = Field(ge=1)
    policy_resource_id: str = Field(min_length=1)


class RuntimeAuthorizationComparisonContext(RuntimeAuthorizationRunContext):
    """Complete bounded member set derived from the actual comparison owner basis."""

    comparison_basis: RuntimeAuthorizationComparisonBasis
    related_run_contexts: tuple[RuntimeAuthorizationRelatedRunContext, ...] = Field(
        min_length=2, max_length=20
    )

    @model_validator(mode="after")
    def _reconcile_owner_members(self) -> RuntimeAuthorizationComparisonContext:
        basis = self.comparison_basis
        if basis.request is None or basis.job_id != self.control_job_id:
            raise ValueError("comparison audit lacks its primary owner basis")
        if tuple(row.source for row in self.related_run_contexts) != basis.request.sources:
            raise ValueError("comparison audit member order differs from the owner basis")
        for row in self.related_run_contexts:
            run = row.run_context
            if (
                run.selection_run_id != row.source.source_run_id
                or run.tenant_id != self.tenant_id
                or run.cell_id != self.cell_id
                or row.selection_job_id != run.control_job_id
            ):
                raise ValueError("comparison audit source selection context differs")
        return self


class RuntimeAuthorizationBindingReceipt(BaseModel):
    """Request bytes omitted from the event, retained as their exact owner digest inputs."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    body_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    query_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")


class _OrganizationDocumentEvidence(BaseModel):
    """Project only the provenance of an applicable order, never its source text."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    appointment_id: _OrganizationAppointmentId
    issuer: _OrganizationAppointmentId
    revision: _OrganizationAppointmentRevision
    source_id: _OrganizationAppointmentId | None
    effect: Literal["allow", "deny"]
    exact_resource: StrictBool
    source_document_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    independent_verifier: _OrganizationAppointmentId | None
    outcome: Literal["verified", "review_required"]
    reason: str = Field(min_length=1)
    cancelled: StrictBool
    recorded_at: AwareDatetime
    effective_at: AwareDatetime
    expires_at: AwareDatetime


class _OrganizationDecisionAudit(BaseModel):
    """Bind the decision to its membership and the selected document revisions."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["polisyos.organization.action_audit.v1"] = (
        "polisyos.organization.action_audit.v1"
    )
    tenant_id: StrictStr = Field(min_length=1)
    cell_id: StrictStr = Field(min_length=1)
    subject: StrictStr = Field(min_length=1)
    identity_issuer: StrictStr = Field(min_length=1)
    membership_revision: _OrganizationAppointmentRevision
    source_revision: StrictInt = Field(ge=0)
    status: Literal["allowed", "denied", "review_required", "contested"]
    reason: StrictStr = Field(min_length=1)
    records: tuple[_OrganizationDocumentEvidence, ...]

    @property
    def verified_refs(self) -> frozenset[tuple[str, str, int]]:
        """Identify the supporting issuer, order and revision for a granted action."""
        return frozenset(
            (r.issuer, r.appointment_id, r.revision)
            for r in self.records
            if r.outcome == "verified"
            and r.independent_verifier
            and not r.cancelled
            and r.effect == "allow"
            and r.exact_resource
        )


def organization_decision_evidence(
    membership: OrganizationMembership,
    decision: OrganizationActionDecision | None,
) -> _OrganizationDecisionAudit:
    """Extract minimal evidence while the authoritative membership and orders are in scope."""
    who = membership.principal
    records = tuple(
        _OrganizationDocumentEvidence(
            issuer=row.appointment.institutional_issuer,
            appointment_id=row.appointment.appointment_id,
            revision=row.appointment.revision,
            source_id=row.appointment.source_id,
            effect=action.effect,
            exact_resource=action.resource_id is not None and action.resource_kind is not None,
            source_document_sha256=row.appointment.source_document_sha256,
            independent_verifier=row.independent_verifier,
            outcome=row.outcome,
            reason=row.reason,
            cancelled=row.appointment.cancelled,
            recorded_at=row.recorded_at,
            effective_at=row.appointment.effective_at,
            expires_at=row.appointment.expires_at,
        )
        for row in (decision.records if decision is not None else ())
        for action in row.appointment.actions
        if decision is not None
        and action.permission == decision.permission
        and (
            action.resource_kind is None
            or (action.resource_kind, action.resource_id)
            == (decision.resource_kind, decision.resource_id)
        )
    )
    return _OrganizationDecisionAudit(
        tenant_id=who.tenant_id,
        cell_id=who.cell_id,
        subject=who.effective_subject,
        identity_issuer=who.issuer,
        membership_revision=membership.revision,
        source_revision=membership.source_revision,
        status=decision.status if decision else "denied",
        reason=decision.reason if decision else "organization_action_unresolved",
        records=records,
    )


class RuntimeAuthorizationAuditEvent(BaseModel):
    """Strict terminal event appended to the existing runtime access audit."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[
        "polisyos.runtime.authorization_audit.v1", "polisyos.runtime.authorization_audit.v2"
    ] = "polisyos.runtime.authorization_audit.v1"
    event_type: Literal["runtime.authorization.decision"] = "runtime.authorization.decision"
    timestamp: float
    request_id: str
    outcome: RuntimeAuthorizationOutcome
    denial_reason: str
    method: str
    route_path: str
    permission: str
    resource_id: str
    resource_digest: str
    resource_kind: str
    binding_authority: str
    step_up_class: str
    step_up_outcome: Literal["not_required", "verified", "denied", "unresolved"]
    subject: str
    tenant_id: str
    principal_type: str
    opa_policy: str
    opa_reasons: list[str]
    bound_context: str | None = None
    related_target_decisions: tuple[RuntimeAuthorizationTargetDecision, ...] = Field(
        default=(), max_length=20
    )

    binding_receipt: RuntimeAuthorizationBindingReceipt | None = None
    receipt_sha256: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    organization_appointments: tuple[_OrganizationAppointmentRef, ...] = Field(default=())
    organization: _OrganizationDecisionAudit | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _validate_target_audit_version(self) -> RuntimeAuthorizationAuditEvent:
        appointment_refs = self.organization_appointments
        if (org := self.organization) is not None:
            if (org.tenant_id, org.subject) != (self.tenant_id, self.subject):
                raise ValueError("organization decision belongs to a different actor or tenant")
            if (org.status == "allowed") != (self.outcome == RuntimeAuthorizationOutcome.ALLOW):
                raise ValueError("organization decision and enforcement disagree")
            if (
                org.status == "allowed"
                and self.method in {"POST", "PUT", "PATCH", "DELETE"}
                and (
                    not self.resource_id
                    or not appointment_refs
                    or not set(appointment_refs) <= org.verified_refs
                )
            ):
                raise ValueError("organization mutation lacks verified supporting orders")
            if org.status != "allowed" and self.denial_reason != org.reason:
                raise ValueError("organization refusal reason differs from its decision")
        if appointment_refs != tuple(sorted(appointment_refs)):
            raise ValueError("organization appointment audit refs must be sorted")
        if len(set(appointment_refs)) != len(appointment_refs):
            raise ValueError("organization appointment audit refs must be unique")
        if self.schema_version == "polisyos.runtime.authorization_audit.v1":
            if (
                self.bound_context is not None
                or self.related_target_decisions
                or self.binding_receipt is not None
                or self.receipt_sha256 is not None
            ):
                raise ValueError("v1 authorization audit cannot carry a target set")
        else:
            from polisyos.runtime.http.errors import RuntimeHTTPError

            try:
                _verify_serialized_authorization_context(self)
            except RuntimeHTTPError as exc:
                raise ValueError("v2 authorization audit canonical binding is invalid") from exc
        return self

    @model_serializer(mode="wrap")
    def _serialize_authorization_version(
        self, handler: SerializerFunctionWrapHandler
    ) -> dict[str, Any]:
        payload = handler(self)
        if self.schema_version == "polisyos.runtime.authorization_audit.v1":
            payload.pop("bound_context", None)
            payload.pop("related_target_decisions", None)
            payload.pop("binding_receipt", None)
            payload.pop("receipt_sha256", None)
        if not self.organization_appointments:
            payload.pop("organization_appointments", None)
        return payload


def read_organization_authorization_decisions(
    trail: RuntimeDataAccessAuditTrail,
    *,
    tenant_id: str,
    cell_id: str,
    expected: Mapping[str, tuple[str, str, str, str, str, str, str]],
) -> tuple[RuntimeAuthorizationAuditEvent, ...]:
    """Reconcile a caller-held request set against the original access trail.

    Args:
        trail: Existing runtime JSONL audit trail.
        tenant_id: Organization that issued the requests.
        cell_id: Expected organization placement.
        expected: Request IDs mapped to subject, permission, decision status,
            resource kind, resource ID, HTTP method and route path.

    Returns:
        One decision per request, in caller order. Unrelated requests may share the log.

    Raises:
        RuntimeAuthorizationAuditError: A decision is missing, duplicated, malformed or differs.
    """
    scan = trail.scan_read_only()
    if (
        not expected
        or not scan.path_exists
        or scan.audit_read_error_count
        or scan.malformed_json_line_count
        or scan.nonobject_line_count
        or scan.invalid_authorization_event_count
    ):
        raise RuntimeAuthorizationAuditError("organization_audit_incomplete")
    found: dict[str, RuntimeAuthorizationAuditEvent] = {}
    for event in scan.authorization_decisions:
        key = event.request_id
        if key not in expected:
            continue
        evidence = event.organization
        if (
            key in found
            or evidence is None
            or event.tenant_id != tenant_id
            or evidence.cell_id != cell_id
            or (
                event.subject,
                event.permission,
                evidence.status,
                event.resource_kind,
                event.resource_id,
                event.method,
                event.route_path,
            )
            != expected[key]
        ):
            raise RuntimeAuthorizationAuditError("organization_audit_request_mismatch")
        found[key] = event
    if found.keys() != expected.keys():
        raise RuntimeAuthorizationAuditError("organization_audit_request_missing")
    return tuple(found[key] for key in expected)


def verify_runtime_authorization_audit(
    payload: Mapping[str, Any],
    *,
    expected_request_id: str | None = None,
    expected_selection_run_id: str | None = None,
) -> RuntimeAuthorizationAuditEvent:
    """Parse a cold event and reconcile an optional caller-held request/run tuple.

    A caller without a separately held tuple obtains internal content consistency,
    never proof that the trail is an authenticated account of historical events.
    """
    event = RuntimeAuthorizationAuditEvent.model_validate(payload)
    if expected_request_id is not None and event.request_id != expected_request_id:
        raise ValueError("authorization audit belongs to a different request")
    if expected_selection_run_id is not None:
        if event.schema_version == "polisyos.runtime.authorization_audit.v2":
            context = RuntimeAuthorizationComparisonContext.model_validate_json(event.bound_context)
            selection_run_id = context.selection_run_id
        else:
            selection_run_id = event.resource_id
        if selection_run_id != expected_selection_run_id:
            raise ValueError("authorization audit belongs to a different selected run")
    return event


def _authorization_receipt_sha256(payload: Mapping[str, Any]) -> str:
    """Bind the complete serialized request and actual policy results, without a MAC claim."""
    from polisyos.runtime.http.resource_binding import _digest_payload

    return _digest_payload(
        {key: value for key, value in payload.items() if key != "receipt_sha256"}
    )


def _verify_serialized_authorization_context(event: RuntimeAuthorizationAuditEvent) -> None:
    """Cold-verify the whole typed v2 context using the live binding owner's digest law.

    This establishes internal content and request consistency. The local audit
    trail has no authenticated-history owner; rewriting all bytes and recomputing
    this checksum is outside that property and is not asserted impossible.
    """
    from polisyos.runtime.http.resource_binding import (
        _binding_resource_urn,
        _canonical_json,
        _digest_payload,
        _sha256,
        authorization_resource_digest_inputs,
    )

    if event.bound_context is None or event.binding_receipt is None or event.receipt_sha256 is None:
        raise ValueError("v2 authorization audit lacks its content-bound receipt")
    if (
        event.permission != "runs.review"
        or event.resource_kind != "runtime.run.method_metrics.ownership_verified"
        or event.binding_authority != "ownership_verified"
        or event.method != "GET"
        or event.route_path != "/api/v1/runs/{run_id}/method-metric-comparison"
    ):
        raise ValueError("v2 authorization audit differs from its owned comparison action")
    context = RuntimeAuthorizationComparisonContext.model_validate_json(event.bound_context)
    spec = canon.CanonSpec(forbid_floats=False)
    context_bytes = canon.to_canonical_bytes(context.model_dump(mode="json"), spec)
    if context_bytes.decode("utf-8") != event.bound_context or context.tenant_id != event.tenant_id:
        raise ValueError("v2 authorization audit context is not exact canonical scoped content")
    receipt = event.binding_receipt
    if receipt.body_sha256 != _sha256(b""):
        raise ValueError("comparison audit has an unexpected request body")

    def digest(
        run: RuntimeAuthorizationRunContext, content: bytes, targets: tuple[str, ...]
    ) -> str:
        return _digest_payload(
            authorization_resource_digest_inputs(
                permission=event.permission,
                resource_kind="runtime.run.method_metrics",
                authority=event.binding_authority,
                tenant_id=run.tenant_id,
                body_sha256=receipt.body_sha256,
                query_sha256=receipt.query_sha256,
                selectors=(("run_id", _canonical_json(run.core_run_id)),),
                resolved_context=content,
                policy_target_digests=targets,
            )
        )

    target_digests = tuple(
        digest(
            row.run_context,
            canon.to_canonical_bytes(row.run_context.model_dump(mode="json"), spec),
            (),
        )
        for row in context.related_run_contexts
    )
    expected = tuple(_binding_resource_urn(value) for value in target_digests)
    if len(set(expected)) != len(expected) or expected != tuple(
        row.policy_resource_id for row in context.related_run_contexts
    ):
        raise ValueError("v2 authorization audit target digest differs from its full owner context")
    primary_digest = digest(context, context_bytes, target_digests)
    if event.resource_digest != primary_digest or event.resource_id != _binding_resource_urn(
        primary_digest
    ):
        raise ValueError("v2 authorization audit primary run binding differs")
    decisions = event.related_target_decisions
    observed = tuple(row.resource_id for row in decisions)
    if len(observed) > len(expected) or observed != expected[: len(observed)]:
        raise ValueError("v2 authorization audit decisions are not the ordered evaluated prefix")
    for index, decision in enumerate(decisions):
        if (
            decision.resource_digest != target_digests[index]
            or decision.permission != event.permission
        ):
            raise ValueError("v2 authorization audit decision binding or permission differs")
        if decision.outcome is RuntimeAuthorizationOutcome.DENY and index != len(decisions) - 1:
            raise ValueError("v2 authorization audit contains decisions after a denied target")
    if event.outcome is RuntimeAuthorizationOutcome.ALLOW and (
        observed != expected
        or any(row.outcome is not RuntimeAuthorizationOutcome.ALLOW for row in decisions)
        or event.denial_reason
    ):
        raise ValueError("v2 authorization audit ALLOW lacks the complete authorized target set")
    if event.outcome is RuntimeAuthorizationOutcome.DENY and not event.denial_reason:
        raise ValueError("v2 authorization audit DENY lacks its terminal reason")
    payload = event.model_dump(mode="json")
    if event.receipt_sha256 != _authorization_receipt_sha256(payload):
        raise ValueError("v2 authorization audit request/content checksum differs")


class HumanDecisionExposureDeliveryReservation(BaseModel):
    """Durable, signed-quota-bound claim on one exact evidence delivery."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["polisyos.runtime.human_decision_exposure_delivery_reservation.v1"] = (
        "polisyos.runtime.human_decision_exposure_delivery_reservation.v1"
    )
    event_type: Literal["runtime.human_decision.exposure_delivery_reserved"] = (
        "runtime.human_decision.exposure_delivery_reserved"
    )
    timestamp: float
    reservation_id: str
    event_id: str
    event_receipt_ref: str
    tenant_id: str
    actor_ref: str
    run_id: str
    request_ref: str
    request_digest: str
    basis_digest: str
    session_ref: str
    artifact_id: str
    expected_content_digest: str
    expected_bytes: int
    allowed_multiplicity: int
    verifier_epoch: str


class RuntimeDataAccessAuditTrail:
    """Persist data-access audit events for compliance review."""

    def __init__(self, *, path: Path) -> None:
        self._path = path
        self._path.parent.mkdir(parents=True, exist_ok=True)
        key = str(self._path.resolve())
        with _AUDIT_LOCKS_GUARD:
            self._lock = _AUDIT_LOCKS.setdefault(key, threading.RLock())

    def append(self, entry: dict[str, Any]) -> None:
        if entry.get("event_type") in {
            _AUTHORIZATION_EVENT_TYPE,
            _EXPOSURE_EVENT_TYPE,
            _EXPOSURE_RESERVATION_EVENT_TYPE,
        }:
            raise RuntimeAuthorizationAuditError(
                "Authority audit state requires its dedicated sealed writer"
            )
        self._append_line(entry)

    def _append_authorization_decision(
        self,
        event: RuntimeAuthorizationAuditEvent,
        *,
        seal: object,
    ) -> None:
        """Append only the module-issued terminal authorization event."""

        if (
            seal is not _AUTHORIZATION_AUDIT_APPEND_SEAL
            or type(event) is not RuntimeAuthorizationAuditEvent
        ):
            raise RuntimeAuthorizationAuditError(
                "Authorization audit append lacks its module-issued seal"
            )
        self._append_line(
            event.model_dump(mode="json"),
            authorization_seal=seal,
        )

    def append_completed_exposure(
        self,
        event: HumanDecisionExposureAuditEvent,
        *,
        allowed_multiplicity: int = 1,
    ) -> None:
        """Reject raw completion; verified reserved completion is module-private."""
        del event, allowed_multiplicity
        raise RuntimeAuthorizationAuditError(
            "Completed exposure events require a verified delivery reservation"
        )

    def scan_read_only(self) -> RuntimeAuditScanResult:
        """Read every trail line without creating, truncating, or appending bytes.

        Authority-bearing reservation scans remain fail closed.  This separate
        observability scan instead retains malformed/non-object counts so a
        review-effectiveness projection cannot silently turn omitted bytes into
        complete coverage.
        """

        def _unavailable(*, path_exists: bool, read_error: bool) -> RuntimeAuditScanResult:
            return RuntimeAuditScanResult(
                entries=(),
                path_exists=path_exists,
                nonblank_line_count=0,
                parsed_object_count=0,
                malformed_json_line_count=0,
                nonobject_line_count=0,
                audit_read_error_count=int(read_error),
            )

        try:
            path_exists = self._path.exists()
        except OSError:
            return _unavailable(path_exists=False, read_error=True)
        if not path_exists:
            return _unavailable(path_exists=False, read_error=False)
        if fcntl is None:
            return _unavailable(path_exists=True, read_error=True)
        try:
            with self._lock, self._path.open("rb") as handle:
                fcntl.flock(handle.fileno(), fcntl.LOCK_SH)
                try:
                    lines = tuple(handle)
                finally:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except FileNotFoundError:
            return _unavailable(path_exists=False, read_error=True)
        except OSError:
            return _unavailable(path_exists=True, read_error=True)

        entries: list[dict[str, object]] = []
        nonblank_line_count = 0
        malformed_json_line_count = 0
        nonobject_line_count = 0
        invalid_authorization_event_count = 0
        authorization_decisions: list[RuntimeAuthorizationAuditEvent] = []
        for raw_line in lines:
            if not raw_line.strip():
                continue
            nonblank_line_count += 1
            try:
                parsed = json.loads(raw_line)
            except (TypeError, UnicodeDecodeError, ValueError, json.JSONDecodeError):
                malformed_json_line_count += 1
                continue
            if not isinstance(parsed, dict):
                nonobject_line_count += 1
                continue
            entries.append(cast("dict[str, object]", parsed))
            if parsed.get("event_type") == _AUTHORIZATION_EVENT_TYPE:
                try:
                    authorization_decisions.append(verify_runtime_authorization_audit(parsed))
                except (TypeError, ValueError):
                    invalid_authorization_event_count += 1
        return RuntimeAuditScanResult(
            entries=tuple(entries),
            path_exists=True,
            nonblank_line_count=nonblank_line_count,
            parsed_object_count=len(entries),
            malformed_json_line_count=malformed_json_line_count,
            nonobject_line_count=nonobject_line_count,
            audit_read_error_count=0,
            invalid_authorization_event_count=invalid_authorization_event_count,
            authorization_decisions=tuple(authorization_decisions),
        )

    def _reserve_exposure_delivery(
        self,
        prepared: PreparedHumanDecisionExposureEvent,
    ) -> ReservedHumanDecisionExposureEvent:
        """Reserve one durable delivery slot before any response bytes leave."""
        _validate_prepared_exposure(prepared)
        event = prepared.completed_event
        reservation_id = event.event_id
        with self._locked_handle() as handle:
            handle.seek(0)
            completed = 0
            reserved = 0
            for raw_line in handle:
                parsed = _parse_authority_scan_line(raw_line)
                event_type = parsed.get("event_type")
                if event_type == _EXPOSURE_RESERVATION_EVENT_TYPE:
                    try:
                        prior_reservation = HumanDecisionExposureDeliveryReservation.model_validate(
                            parsed
                        )
                    except ValueError as exc:
                        raise RuntimeAuthorizationAuditError(
                            "Existing human-decision delivery reservation is malformed"
                        ) from exc
                    if (
                        prior_reservation.reservation_id == reservation_id
                        or prior_reservation.event_id == event.event_id
                        or prior_reservation.event_receipt_ref == prepared.receipt_ref
                    ):
                        raise HumanDecisionExposureReplayError(
                            "Human-decision exposure event is already reserved"
                        )
                    if (
                        prior_reservation.session_ref == event.session_ref
                        and prior_reservation.artifact_id == event.artifact_id
                    ):
                        reserved += 1
                    continue
                if (
                    parsed.get("session_ref") != event.session_ref
                    or parsed.get("artifact_id") != event.artifact_id
                ):
                    continue
                if event_type == _EXPOSURE_EVENT_TYPE:
                    completed += 1
            # A non-completed reservation remains consumed: after a transport
            # exception the server cannot prove that zero bytes reached the
            # client. Retrying therefore requires a newly signed session.
            if max(completed, reserved) >= event.allowed_multiplicity:
                raise HumanDecisionExposureReplayError(
                    "Human-decision exposure replay exceeds the signed multiplicity"
                )
            reservation = HumanDecisionExposureDeliveryReservation(
                timestamp=time.time(),
                reservation_id=reservation_id,
                event_id=event.event_id,
                event_receipt_ref=prepared.receipt_ref,
                tenant_id=event.tenant_id,
                actor_ref=event.actor_ref,
                run_id=event.run_id,
                request_ref=event.request_ref,
                request_digest=event.request_digest,
                basis_digest=event.basis_digest,
                session_ref=event.session_ref,
                artifact_id=event.artifact_id,
                expected_content_digest=event.content_digest,
                expected_bytes=event.delivered_bytes,
                allowed_multiplicity=event.allowed_multiplicity,
                verifier_epoch=event.verifier_epoch,
            )
            self._write_locked(handle, reservation.model_dump(mode="json"))
        return ReservedHumanDecisionExposureEvent(
            prepared=prepared,
            reservation_id=reservation_id,
        )

    def _append_reserved_exposure(
        self,
        reserved: ReservedHumanDecisionExposureEvent,
    ) -> None:
        """Append one signature-verified completion against its durable slot."""
        if type(reserved) is not ReservedHumanDecisionExposureEvent:
            raise TypeError("reserved must be a ReservedHumanDecisionExposureEvent")
        _validate_prepared_exposure(reserved.prepared)
        event = reserved.prepared.completed_event
        if reserved.reservation_id != event.event_id:
            raise RuntimeAuthorizationAuditError(
                "Human-decision exposure reservation identity is not content-bound"
            )
        with self._locked_handle() as handle:
            handle.seek(0)
            reservation: HumanDecisionExposureDeliveryReservation | None = None
            completed = 0
            for raw_line in handle:
                parsed = _parse_authority_scan_line(raw_line)
                event_type = parsed.get("event_type")
                if event_type == _EXPOSURE_RESERVATION_EVENT_TYPE:
                    try:
                        candidate = HumanDecisionExposureDeliveryReservation.model_validate(parsed)
                    except ValueError as exc:
                        raise RuntimeAuthorizationAuditError(
                            "Existing human-decision delivery reservation is malformed"
                        ) from exc
                    if candidate.reservation_id == reserved.reservation_id:
                        if reservation is not None:
                            raise RuntimeAuthorizationAuditError(
                                "Human-decision exposure reservation is duplicated"
                            )
                        reservation = candidate
                    continue
                if event_type != _EXPOSURE_EVENT_TYPE:
                    continue
                if (
                    parsed.get("event_id") == event.event_id
                    or parsed.get("event_receipt_ref") == reserved.prepared.receipt_ref
                ):
                    raise HumanDecisionExposureReplayError(
                        "Human-decision exposure reservation is already completed"
                    )
                if (
                    parsed.get("session_ref") == event.session_ref
                    and parsed.get("artifact_id") == event.artifact_id
                ):
                    completed += 1
            if reservation is None:
                raise RuntimeAuthorizationAuditError(
                    "Human-decision exposure completion lacks its durable reservation"
                )
            if not _reservation_matches_prepared(reservation, reserved.prepared):
                raise RuntimeAuthorizationAuditError(
                    "Human-decision exposure reservation differs from its signed receipt"
                )
            if completed >= reservation.allowed_multiplicity:
                raise HumanDecisionExposureReplayError(
                    "Human-decision exposure replay exceeds the signed multiplicity"
                )
            self._write_locked(handle, event.model_dump(mode="json"))

    def _append_line(
        self,
        entry: dict[str, Any],
        *,
        authorization_seal: object | None = None,
    ) -> None:
        if (
            entry.get("event_type") == _AUTHORIZATION_EVENT_TYPE
            and authorization_seal is not _AUTHORIZATION_AUDIT_APPEND_SEAL
        ):
            raise RuntimeAuthorizationAuditError(
                "Authorization audit state requires its dedicated sealed writer"
            )
        with self._locked_handle() as handle:
            self._write_locked(handle, entry)

    def _locked_handle(self) -> AbstractContextManager[TextIO]:
        """Return a process- and host-serialized append/read handle context."""
        from contextlib import contextmanager

        @contextmanager
        def _context() -> Iterator[TextIO]:
            with self._lock, self._path.open("a+", encoding="utf-8") as handle:
                if fcntl is None:
                    raise RuntimeAuthorizationAuditError(
                        "Host-level access-audit locking is unavailable"
                    )
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                try:
                    yield handle
                finally:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

        return _context()

    @staticmethod
    def _write_locked(handle: TextIO, entry: dict[str, Any]) -> None:
        line = fast_json_dumps(entry, sort_keys=False) + "\n"
        handle.seek(0, os.SEEK_END)
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())


def _parse_authority_scan_line(raw_line: str) -> dict[str, Any]:
    """Fail closed when corrupt trail bytes make replay state unknowable."""

    try:
        parsed = json.loads(raw_line)
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise RuntimeAuthorizationAuditError(
            "Runtime access audit corruption makes exposure reservation state unknowable"
        ) from exc
    if not isinstance(parsed, dict):
        raise RuntimeAuthorizationAuditError(
            "Runtime access audit entry must be an object for exposure reservation scans"
        )
    return cast("dict[str, Any]", parsed)


@dataclass(frozen=True, slots=True)
class PreparedHumanDecisionExposureEvent:
    """Unsigned authority receipt prepared before any response bytes are sent."""

    unsigned_event: HumanDecisionExposureAuditEvent
    completed_event: HumanDecisionExposureAuditEvent
    receipt_ref: str


@dataclass(frozen=True, slots=True)
class ReservedHumanDecisionExposureEvent:
    """Prepared receipt plus its durable pre-send delivery reservation."""

    prepared: PreparedHumanDecisionExposureEvent
    reservation_id: str


def _validate_prepared_exposure(
    prepared: PreparedHumanDecisionExposureEvent,
) -> None:
    """Content-bind a prepared value instead of trusting its dataclass shape."""
    if type(prepared) is not PreparedHumanDecisionExposureEvent:
        raise TypeError("prepared must be a PreparedHumanDecisionExposureEvent")
    unsigned = prepared.unsigned_event
    completed = prepared.completed_event
    if (
        type(unsigned) is not HumanDecisionExposureAuditEvent
        or type(completed) is not HumanDecisionExposureAuditEvent
        or unsigned.event_receipt_ref is not None
        or completed != unsigned.model_copy(update={"event_receipt_ref": prepared.receipt_ref})
    ):
        raise RuntimeAuthorizationAuditError(
            "Human-decision exposure prepared receipt is not content-bound"
        )
    expected_ref = (
        "sha256:"
        + sha256(
            canon.to_canonical_bytes(
                unsigned.model_dump(mode="json"),
                canon.CanonSpec(forbid_floats=False),
            )
        ).hexdigest()
    )
    if prepared.receipt_ref != expected_ref:
        raise RuntimeAuthorizationAuditError(
            "Human-decision exposure receipt ref differs from its exact payload"
        )


def _reservation_matches_prepared(
    reservation: HumanDecisionExposureDeliveryReservation,
    prepared: PreparedHumanDecisionExposureEvent,
) -> bool:
    """Compare every authority-bearing reservation field to the signed event."""
    event = prepared.completed_event
    return (
        reservation.reservation_id == event.event_id
        and reservation.event_id == event.event_id
        and reservation.event_receipt_ref == prepared.receipt_ref
        and reservation.tenant_id == event.tenant_id
        and reservation.actor_ref == event.actor_ref
        and reservation.run_id == event.run_id
        and reservation.request_ref == event.request_ref
        and reservation.request_digest == event.request_digest
        and reservation.basis_digest == event.basis_digest
        and reservation.session_ref == event.session_ref
        and reservation.artifact_id == event.artifact_id
        and reservation.expected_content_digest == event.content_digest
        and reservation.expected_bytes == event.delivered_bytes
        and reservation.allowed_multiplicity == event.allowed_multiplicity
        and reservation.verifier_epoch == event.verifier_epoch
    )


def _selected_exposure_owner_cell_id(
    ownership_source: object,
    *,
    expected_tenant_id: str,
) -> str | None:
    """Resolve the selected store owner scope and bind it to the event tenant."""
    ownership_evidence = getattr(ownership_source, "ownership_scope_evidence", None)
    if not callable(ownership_evidence):
        ownership_evidence = getattr(ownership_source, "ownership_evidence", None)
    if not callable(ownership_evidence):
        raise RuntimeAuthorizationAuditError(
            "Human-decision exposure selected owner scope is unavailable"
        )
    try:
        evidence = ownership_evidence(tenant_id=None, cell_id=None)
    except Exception as exc:
        raise RuntimeAuthorizationAuditError(
            "Human-decision exposure selected owner scope is unavailable"
        ) from exc
    if not isinstance(evidence, Mapping) or evidence.get("tenant_id") != expected_tenant_id:
        raise RuntimeAuthorizationAuditError(
            "Human-decision exposure selected tenant owner scope does not match"
        )
    cell_id = evidence.get("cell_id")
    if cell_id is not None and (
        not isinstance(cell_id, str) or not cell_id or cell_id != cell_id.strip()
    ):
        raise RuntimeAuthorizationAuditError(
            "Human-decision exposure selected cell owner scope is invalid"
        )
    return cell_id


def _exposure_authority_write_inputs(
    event: HumanDecisionExposureAuditEvent,
    *,
    has_artifact: Callable[[str], bool],
    cell_id: str | None,
) -> tuple[dict[str, Any], str, artifacts.ArtifactWriteOptions, dict[str, Any]]:
    """Build the one canonical receipt write used by direct and service seams."""
    canon_spec = canon.CanonSpec(forbid_floats=False)
    payload = event.model_dump(mode="json")
    payload_ref = "sha256:" + sha256(canon.to_canonical_bytes(payload, canon_spec)).hexdigest()
    input_refs = tuple(
        ref
        for ref in (
            event.artifact_id,
            event.session_ref,
            event.request_ref,
            event.basis_digest,
        )
        if _is_canonical_artifact_ref(ref) and has_artifact(ref)
    )
    generated_at = datetime.fromtimestamp(event.timestamp, tz=UTC).isoformat()
    closure_digest = (
        "sha256:"
        + sha256(
            canon.to_canonical_bytes(
                {
                    "event_id": event.event_id,
                    "tenant_id": event.tenant_id,
                    "cell_id": cell_id,
                    "run_id": event.run_id,
                    "session_ref": event.session_ref,
                    "artifact_id": event.artifact_id,
                }
            )
        ).hexdigest()
    )
    job_id = f"human-decision-exposure-{event.event_id}"
    options = artifacts.ArtifactWriteOptions(
        kind=HUMAN_DECISION_EXPOSURE_EVENT_ARTIFACT_KIND,
        media_type="application/json",
        schema=artifacts.SchemaInfo(
            name="polisyos.runtime.HumanDecisionExposureAuditEvent",
            version=HUMAN_DECISION_EXPOSURE_EVENT_MANIFEST_VERSION,
        ),
        producer=artifacts.ProducerInfo(
            component="polisyos.runtime.http.access_audit",
            version="1.0",
        ),
        governance=artifacts.ArtifactGovernanceInfo(classification="restricted"),
        inputs=[
            artifacts.InputRef(
                artifact_id=artifacts.ArtifactID.model_validate(ref),
                role="exposure_input",
            )
            for ref in input_refs
        ],
    )
    authority_fields: dict[str, Any] = {
        "evidence_id": event.event_id,
        "evidence_class": "authority_bearing",
        "authority_role": "producer_authority",
        "provenance_kind": "runtime_emitted",
        "owner": "polisyos.runtime.http.human_decision_custody",
        "reader_contract": "runtime.http.human_decision_exposure_event.reader",
        "reader_contract_version": "1.0",
        "tenant_id": event.tenant_id,
        "cell_id": cell_id,
        "run_id": event.run_id,
        "job_id": job_id,
        "trace_id": f"trace-{event.event_id}",
        "span_id": f"span-{event.event_id}",
        "parent_span_id": None,
        "requested_execution_profile": "governed",
        "effective_execution_profile": "governed",
        "phase": "human_decision_evidence_delivery",
        "generated_at": generated_at,
        "as_of_time": generated_at,
        "same_input_closure": {
            "closure_id": f"human-decision-exposure.{closure_digest[7:31]}",
            "status": "closed",
            "run_id": event.run_id,
            "job_id": job_id,
            "tenant_id": event.tenant_id,
            "cell_id": cell_id,
            "effective_mode_ref": "runtime://human-decision/evidence-delivery",
            "degradation_ledger_ref": None,
            "evidence_input_refs": input_refs,
            "closure_sha256": closure_digest,
        },
        "input_refs": input_refs,
        "effective_mode_ref": "runtime://human-decision/evidence-delivery",
        "degradation_ledger_ref": None,
        "semantic_binding_ref": event.session_ref,
        "validation_status": "pass",
        "blocking_status": "non_blocking",
        "governance": GovernanceMetadata(
            classification="restricted",
            authority_boundary="runtime.human_decision_exposure_transport",
            pii="identity_bound",
            retention_policy="runtime-quality-90d",
            review_status="runtime_verified",
            override_policy="none",
            approval_policy="completed_exact_byte_delivery_only",
        ),
        "event_id": f"evt_human_decision_exposure_{closure_digest[7:31]}",
        "event_source": "polisyos.runtime.http.access_audit",
        "event_type": "polisyos.runtime.diagnostic.cas_write.v1",
        "event_subject": (f"run/{event.run_id}/human-decision-exposure/{event.event_id}"),
        "state_after": "prepared",
        "canon_spec": canon_spec,
    }
    return payload, payload_ref, options, authority_fields


def _is_canonical_artifact_ref(value: str) -> bool:
    """Return whether a string is an exact lowercase SHA-256 CAS reference."""

    return (
        len(value) == 71
        and value.startswith("sha256:")
        and all(character in "0123456789abcdef" for character in value[7:])
    )


def _prepared_exposure_from_result(
    event: HumanDecisionExposureAuditEvent,
    *,
    payload_ref: str,
    result: _AuthorityWriteResult,
) -> PreparedHumanDecisionExposureEvent:
    receipt_ref = str(result.cas_ref.artifact_id)
    if receipt_ref != payload_ref or result.payload_sha256 != payload_ref[7:]:
        raise RuntimeAuthorizationAuditError(
            "Human-decision exposure receipt digest changed during persistence"
        )
    return PreparedHumanDecisionExposureEvent(
        unsigned_event=event,
        completed_event=event.model_copy(update={"event_receipt_ref": receipt_ref}),
        receipt_ref=receipt_ref,
    )


def prepare_human_decision_exposure_event(
    *,
    event: HumanDecisionExposureAuditEvent,
    artifact_store: _ExposureArtifactStore,
    event_log: object,
) -> PreparedHumanDecisionExposureEvent:
    """Persist an unsigned receipt; completion remains impossible until delivery."""
    if type(event) is not HumanDecisionExposureAuditEvent:
        raise TypeError("event must be a HumanDecisionExposureAuditEvent")
    if event.event_receipt_ref is not None:
        raise ValueError("an exposure event must be prepared without a receipt ref")
    authority_artifacts = cast(
        "Any", import_module("polisyos.runtime.http.services.control.artifacts")
    )
    writer = authority_artifacts.write_runtime_authority_artifact

    cell_id = _selected_exposure_owner_cell_id(
        artifact_store,
        expected_tenant_id=event.tenant_id,
    )
    payload, payload_ref, options, authority_fields = _exposure_authority_write_inputs(
        event,
        has_artifact=artifact_store.has,
        cell_id=cell_id,
    )
    result = writer(
        artifact_store,
        event_log,
        payload,
        options,
        **authority_fields,
    )
    return _prepared_exposure_from_result(
        event,
        payload_ref=payload_ref,
        result=result,
    )


def prepare_human_decision_exposure_event_through_sink(
    *,
    event: HumanDecisionExposureAuditEvent,
    authority_sink: _ExposureAuthoritySink,
) -> PreparedHumanDecisionExposureEvent:
    """Prepare through the deployed narrow CAS/event sink without exposing internals."""
    if type(event) is not HumanDecisionExposureAuditEvent:
        raise TypeError("event must be a HumanDecisionExposureAuditEvent")
    if event.event_receipt_ref is not None:
        raise ValueError("an exposure event must be prepared without a receipt ref")
    cell_id = _selected_exposure_owner_cell_id(
        authority_sink,
        expected_tenant_id=event.tenant_id,
    )
    payload, payload_ref, options, authority_fields = _exposure_authority_write_inputs(
        event,
        has_artifact=authority_sink.has_artifact,
        cell_id=cell_id,
    )
    result = authority_sink.write_authority_artifact(
        payload,
        options,
        authority_fields=authority_fields,
    )
    return _prepared_exposure_from_result(
        event,
        payload_ref=payload_ref,
        result=result,
    )


def reserve_human_decision_exposure_event(
    *,
    trail: RuntimeDataAccessAuditTrail,
    prepared: PreparedHumanDecisionExposureEvent,
    artifact_store: _ExposureArtifactStore,
    signer: artifacts.Ed25519Signer,
    signer_identity: str,
    verifier: artifacts.Ed25519Verifier,
) -> ReservedHumanDecisionExposureEvent:
    """Verify custody, then claim one signed-quota slot before response bytes."""
    _verify_prepared_exposure_signature(
        prepared=prepared,
        get_signature=lambda ref: artifact_store.get_signature(
            artifacts.ArtifactID.model_validate(ref)
        ),
        sign=lambda ref: artifact_store.sign_artifact(
            artifacts.ArtifactID.model_validate(ref),
            signer,
            signer_identity=signer_identity,
        ),
        verify=lambda ref: artifact_store.verify_signature(
            artifacts.ArtifactID.model_validate(ref),
            verifier,
            strict_identity=True,
        ),
        signer=signer,
        signer_identity=signer_identity,
    )
    return trail._reserve_exposure_delivery(prepared)


def reserve_human_decision_exposure_event_through_sink(
    *,
    trail: RuntimeDataAccessAuditTrail,
    prepared: PreparedHumanDecisionExposureEvent,
    authority_sink: _ExposureAuthoritySink,
    signer: artifacts.Ed25519Signer,
    signer_identity: str,
    verifier: artifacts.Ed25519Verifier,
) -> ReservedHumanDecisionExposureEvent:
    """Verify deployed custody, then claim a slot before response bytes."""
    _verify_prepared_exposure_signature(
        prepared=prepared,
        get_signature=authority_sink.get_artifact_signature,
        sign=lambda ref: authority_sink.sign_artifact(
            ref,
            signer,
            signer_identity=signer_identity,
        ),
        verify=lambda ref: authority_sink.verify_artifact_signature(
            ref,
            verifier,
            strict_identity=True,
        ),
        signer=signer,
        signer_identity=signer_identity,
    )
    return trail._reserve_exposure_delivery(prepared)


def _verify_prepared_exposure_signature(
    *,
    prepared: PreparedHumanDecisionExposureEvent,
    get_signature: Callable[[str], object | None],
    sign: Callable[[str], object],
    verify: Callable[[str], _ExposureSignatureVerification],
    signer: artifacts.Ed25519Signer,
    signer_identity: str,
) -> None:
    """Prove the prepared receipt's exact custody signature before reservation."""
    _validate_prepared_exposure(prepared)
    if get_signature(prepared.receipt_ref) is None:
        sign(prepared.receipt_ref)
    verification = verify(prepared.receipt_ref)
    if (
        verification.status is not artifacts.SignatureVerificationStatus.VALID
        or verification.signer_identity != signer_identity
        or verification.key_id != signer.key_id
    ):
        raise RuntimeAuthorizationAuditError(
            "Human-decision exposure receipt signature did not verify"
        )


def complete_human_decision_exposure_event(
    *,
    trail: RuntimeDataAccessAuditTrail,
    reserved: ReservedHumanDecisionExposureEvent,
    artifact_store: _ExposureArtifactStore,
    signer: artifacts.Ed25519Signer,
    signer_identity: str,
    verifier: artifacts.Ed25519Verifier,
) -> HumanDecisionExposureAuditEvent:
    """Reverify preflight custody after exact bytes, then append completion."""
    if type(reserved) is not ReservedHumanDecisionExposureEvent:
        raise TypeError("reserved must be a ReservedHumanDecisionExposureEvent")
    prepared = reserved.prepared
    _validate_prepared_exposure(prepared)
    receipt_id = artifacts.ArtifactID.model_validate(prepared.receipt_ref)
    if artifact_store.get_signature(receipt_id) is None:
        raise RuntimeAuthorizationAuditError(
            "Reserved human-decision exposure receipt lost its custody signature"
        )
    verification = artifact_store.verify_signature(
        receipt_id,
        verifier,
        strict_identity=True,
    )
    if (
        verification.status is not artifacts.SignatureVerificationStatus.VALID
        or verification.signer_identity != signer_identity
        or verification.key_id != signer.key_id
    ):
        raise RuntimeAuthorizationAuditError(
            "Human-decision exposure receipt signature did not verify"
        )
    trail._append_reserved_exposure(reserved)
    return prepared.completed_event


def complete_human_decision_exposure_event_through_sink(
    *,
    trail: RuntimeDataAccessAuditTrail,
    reserved: ReservedHumanDecisionExposureEvent,
    authority_sink: _ExposureAuthoritySink,
    signer: artifacts.Ed25519Signer,
    signer_identity: str,
    verifier: artifacts.Ed25519Verifier,
) -> HumanDecisionExposureAuditEvent:
    """Reverify deployed custody after exact bytes, then append completion."""
    if type(reserved) is not ReservedHumanDecisionExposureEvent:
        raise TypeError("reserved must be a ReservedHumanDecisionExposureEvent")
    prepared = reserved.prepared
    _validate_prepared_exposure(prepared)
    if authority_sink.get_artifact_signature(prepared.receipt_ref) is None:
        raise RuntimeAuthorizationAuditError(
            "Reserved human-decision exposure receipt lost its custody signature"
        )
    verification = authority_sink.verify_artifact_signature(
        prepared.receipt_ref,
        verifier,
        strict_identity=True,
    )
    if (
        verification.status is not artifacts.SignatureVerificationStatus.VALID
        or verification.signer_identity != signer_identity
        or verification.key_id != signer.key_id
    ):
        raise RuntimeAuthorizationAuditError(
            "Human-decision exposure receipt signature did not verify"
        )
    trail._append_reserved_exposure(reserved)
    return prepared.completed_event


def emit_runtime_authorization_audit(
    request: Request,
    *,
    outcome: RuntimeAuthorizationOutcome,
    denial_reason: str = "",
    step_up_outcome: Literal["verified", "denied", "unresolved"] | None = None,
    raise_on_failure: bool,
) -> bool:
    """Append one idempotent terminal authorization admission to ``access.jsonl``.

    The request body and all bearer/step-up assertion material are deliberately
    absent from this contract. An allow-path append failure raises so a handler
    cannot execute without its authorization receipt. The allow outcome records
    admission under the immutable bound context; it is not a handler-success
    assertion.
    """
    if not isinstance(outcome, RuntimeAuthorizationOutcome):
        raise TypeError("outcome must be a RuntimeAuthorizationOutcome")
    state = request.state
    if getattr(state, "runtime_authorization_audit_terminal", False):
        return bool(getattr(state, "runtime_authorization_audit_emitted", False))
    organization_appointments = getattr(state, "organization_appointments", ())
    if type(organization_appointments) is not tuple:
        raise RuntimeAuthorizationAuditError(
            "Organization appointment audit refs must be an immutable tuple"
        )

    requirement = getattr(state, "authz_route_requirement", None)
    permission_value = getattr(getattr(requirement, "permission", None), "value", "")
    matched_route = getattr(state, "authz_matched_route", None)
    route_path = getattr(matched_route, "path_template", None) or str(request.url.path)
    bound_resource = (
        getattr(state, "authz_bound_resource", None)
        if getattr(state, "authz_resource_frozen", False) is True
        else None
    )
    effective_scope = getattr(state, "authz_effective_scope", None)
    access_scope = effective_scope or getattr(state, "access_scope", None)
    claims = getattr(state, "user_claims", None)
    subject = (
        getattr(access_scope, "user_sub", None)
        or getattr(access_scope, "spiffe_id", None)
        or getattr(claims, "sub", None)
        or "anonymous"
    )
    tenant_id = getattr(access_scope, "tenant_id", None) or getattr(claims, "tenant_id", None) or ""
    principal_type = getattr(access_scope, "principal_type", None) or (
        "user" if claims is not None else "anonymous"
    )
    step_requirement = getattr(state, "authz_step_up_requirement", None)
    step_class = getattr(getattr(step_requirement, "step_up_class", None), "value", "")
    if step_requirement is None:
        resolved_step_outcome = "not_required"
    elif step_up_outcome is not None:
        resolved_step_outcome = step_up_outcome
    elif getattr(state, "step_up_verification", None) is not None:
        resolved_step_outcome = "verified"
    else:
        resolved_step_outcome = "unresolved"
    request_id = getattr(state, "request_id", None)
    if not isinstance(request_id, str) or not request_id:
        request_id = request.headers.get("X-Request-ID", "").strip() or str(uuid.uuid4())
        state.request_id = request_id
    targets = tuple(getattr(bound_resource, "policy_targets", ()))
    decisions = getattr(state, "authz_policy_target_decisions", ())
    if not isinstance(decisions, tuple) or any(
        type(decision) is not RuntimeAuthorizationTargetDecision for decision in decisions
    ):
        raise RuntimeAuthorizationAuditError(
            "Related policy decisions were not issued by the middleware"
        )
    expected = tuple((target.resource_id, target.resource_digest) for target in targets)
    observed = tuple((decision.resource_id, decision.resource_digest) for decision in decisions)
    if observed != expected[: len(observed)] or len(observed) > len(expected):
        raise RuntimeAuthorizationAuditError(
            "Related policy decisions do not match the frozen target set"
        )
    if outcome is RuntimeAuthorizationOutcome.ALLOW and (
        observed != expected
        or any(decision.outcome is not RuntimeAuthorizationOutcome.ALLOW for decision in decisions)
    ):
        raise RuntimeAuthorizationAuditError("The whole related target set was not authorized")
    for decision in decisions:
        if decision.permission != permission_value:
            raise RuntimeAuthorizationAuditError(
                "Related target permission differs from the route action"
            )
    context_bytes = getattr(bound_resource, "resolved_context", None)
    if targets and not isinstance(context_bytes, bytes):
        raise RuntimeAuthorizationAuditError("Related authorization has no frozen owner context")
    event_payload: dict[str, Any] = {
        "schema_version": "polisyos.runtime.authorization_audit.v2"
        if targets
        else "polisyos.runtime.authorization_audit.v1",
        "bound_context": context_bytes.decode("utf-8") if targets else None,
        "related_target_decisions": decisions,
        "timestamp": time.time(),
        "request_id": request_id,
        "outcome": outcome,
        "denial_reason": denial_reason if outcome is RuntimeAuthorizationOutcome.DENY else "",
        "method": request.method.upper(),
        "route_path": route_path,
        "permission": str(permission_value),
        "resource_id": str(getattr(bound_resource, "resource_id", "")),
        "resource_digest": str(getattr(bound_resource, "resource_digest", "")),
        "resource_kind": str(getattr(bound_resource, "resource_kind", "")),
        "binding_authority": str(getattr(getattr(bound_resource, "authority", None), "value", "")),
        "step_up_class": str(step_class),
        "step_up_outcome": resolved_step_outcome,
        "subject": str(subject),
        "tenant_id": str(tenant_id),
        "principal_type": str(principal_type),
        "opa_policy": str(getattr(state, "authz_policy", "") or ""),
        "opa_reasons": [str(reason) for reason in getattr(state, "authz_reasons", ())],
    }
    member = getattr(state, "organization_membership", None)
    if member is not None:
        from polisyos.runtime.http.services.organization_authority import OrganizationMembership

        if type(member) is not OrganizationMembership:
            raise RuntimeAuthorizationAuditError("organization membership evidence is unavailable")
        evidence = getattr(state, "organization_action_evidence", None)
        if evidence is None:
            evidence = organization_decision_evidence(member, None)
        if type(evidence) is not _OrganizationDecisionAudit or (
            evidence.tenant_id,
            evidence.cell_id,
            evidence.subject,
            evidence.membership_revision,
        ) != (
            member.principal.tenant_id,
            member.principal.cell_id,
            member.principal.effective_subject,
            member.revision,
        ):
            raise RuntimeAuthorizationAuditError("organization membership evidence changed")
        details = evidence.model_dump(mode="json")
        if outcome is RuntimeAuthorizationOutcome.DENY:
            if evidence.status == "allowed" or evidence.reason != denial_reason:
                details["status"] = "denied"
            details["reason"] = denial_reason
        elif not evidence.records and not organization_appointments:
            details.update(status="allowed", reason="organization_membership_current")
        event_payload["organization"] = details
    if organization_appointments:
        event_payload["organization_appointments"] = organization_appointments
    if targets:
        event_payload["binding_receipt"] = RuntimeAuthorizationBindingReceipt(
            body_sha256=bound_resource.body_sha256,
            query_sha256=bound_resource.query_sha256,
        ).model_dump(mode="json")
        # Convert nested enums/models exactly as the strict event serializer will.
        event_payload["event_type"] = _AUTHORIZATION_EVENT_TYPE
        event_payload["outcome"] = outcome.value
        event_payload["related_target_decisions"] = [
            decision.model_dump(mode="json") for decision in decisions
        ]
        event_payload["receipt_sha256"] = _authorization_receipt_sha256(event_payload)
    try:
        event = RuntimeAuthorizationAuditEvent.model_validate(event_payload)
    except (TypeError, ValueError) as exc:
        raise RuntimeAuthorizationAuditError(
            "Authorization audit content binding is invalid"
        ) from exc
    app_state = getattr(getattr(request, "app", object()), "state", object())
    container = getattr(app_state, "runtime_container", None)
    audit_trail = getattr(container, "runtime_access_audit", None)
    if audit_trail is None:
        audit_trail = getattr(app_state, "runtime_access_audit", None)
    try:
        if type(audit_trail) is RuntimeDataAccessAuditTrail:
            audit_trail._append_authorization_decision(
                event,
                seal=_AUTHORIZATION_AUDIT_APPEND_SEAL,
            )
        else:
            append = getattr(audit_trail, "append", None)
            if not callable(append):
                raise RuntimeAuthorizationAuditError(
                    "Runtime authorization access-audit trail is unavailable"
                )
            append(event.model_dump(mode="json"))
    except Exception as exc:
        state.runtime_authorization_audit_terminal = True
        state.runtime_authorization_audit_emitted = False
        if raise_on_failure:
            if isinstance(exc, RuntimeAuthorizationAuditError):
                raise
            raise RuntimeAuthorizationAuditError(
                "Runtime authorization access-audit append failed"
            ) from exc
        logger.exception("Authorization denial audit append failed")
        return False
    state.runtime_authorization_audit_terminal = True
    state.runtime_authorization_audit_emitted = True
    return True


async def emit_runtime_authorization_audit_async(
    request: Request,
    *,
    outcome: RuntimeAuthorizationOutcome,
    denial_reason: str = "",
    step_up_outcome: Literal["verified", "denied", "unresolved"] | None = None,
    raise_on_failure: bool,
) -> bool:
    """Append one decision without running durable audit I/O on the ASGI loop."""
    return await to_thread.run_sync(
        partial(
            emit_runtime_authorization_audit,
            request,
            outcome=outcome,
            denial_reason=denial_reason,
            step_up_outcome=step_up_outcome,
            raise_on_failure=raise_on_failure,
        )
    )


__all__ = [
    "HUMAN_DECISION_EXPOSURE_EVENT_ARTIFACT_KIND",
    "HUMAN_DECISION_EXPOSURE_EVENT_MANIFEST_VERSION",
    "HumanDecisionExposureAuditEvent",
    "HumanDecisionExposureReplayError",
    "PreparedHumanDecisionExposureEvent",
    "ReservedHumanDecisionExposureEvent",
    "RuntimeAuditScanResult",
    "RuntimeAuthorizationAuditError",
    "RuntimeAuthorizationAuditEvent",
    "RuntimeAuthorizationBindingReceipt",
    "RuntimeAuthorizationComparisonBasis",
    "RuntimeAuthorizationComparisonContext",
    "RuntimeAuthorizationOutcome",
    "RuntimeAuthorizationRelatedRunContext",
    "RuntimeAuthorizationRunContext",
    "RuntimeAuthorizationTargetDecision",
    "RuntimeDataAccessAuditTrail",
    "complete_human_decision_exposure_event",
    "complete_human_decision_exposure_event_through_sink",
    "emit_runtime_authorization_audit",
    "emit_runtime_authorization_audit_async",
    "prepare_human_decision_exposure_event",
    "prepare_human_decision_exposure_event_through_sink",
    "reserve_human_decision_exposure_event",
    "reserve_human_decision_exposure_event_through_sink",
    "verify_runtime_authorization_audit",
]
