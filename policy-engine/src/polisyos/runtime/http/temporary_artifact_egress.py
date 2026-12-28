"""Bind authenticated artifact reads to current local grants at the ASGI boundary."""

from __future__ import annotations

import hashlib
import logging
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, Literal, cast

from anyio import CancelScope, lowlevel, to_thread
from pydantic import TypeAdapter, ValidationError

from polisyos.core.artifacts import ArtifactUnavailableError, artifact_ref_identity_key
from polisyos.core.security import (
    AccessScope,
    reset_current_access_scope,
    set_current_access_scope,
    tenant_scope,
)
from polisyos.runtime.http.artifact_handoff import (
    ARTIFACT_CENSUS_STATE,
    DECISION_GRADE_PROTECTED_KINDS,
    ArtifactCensusSelection,
    ArtifactHandoff,
    DecisionGradeCensusSelection,
    decision_grade_export_digest,
)
from polisyos.runtime.http.authorization import DeploymentPrincipalGrantResolver
from polisyos.runtime.http.dependencies import record_data_access_audit, require_access_scope
from polisyos.runtime.http.deployment_security_attestation import (
    require_attested_deployment_component,
)
from polisyos.runtime.http.errors import (
    RuntimeDependencyTimeoutError,
    RuntimeDependencyUnavailableError,
    RuntimeHTTPError,
    forbidden,
    not_found,
    problem_response,
    service_unavailable,
)
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.resilience import _apply_guarded_artifact_profile_census
from polisyos.runtime.http.resource_limits import (
    artifact_handoff_timeout_seconds,
    artifact_profile_census_limits,
    decision_grade_read_limits,
    protected_staging_limit,
)
from polisyos.runtime.http.security import UserIdentityClaims, is_fixture_identity_claims
from polisyos.runtime.http.services.organization_authority import (
    OrganizationAuthorityDenied,
    OrganizationAuthorityLedger,
    OrganizationAuthorityUnavailable,
    OrganizationMembership,
    OrganizationPrincipal,
)
from polisyos.runtime.http.services.source_retirement import (
    SourceDeliveryMarker,
    SourceDeliveryRefusedError,
    share_output_memberships,
)
from polisyos.runtime.http.services.temporary_artifact_grants import (
    ArtifactDeliveryBinding,
    ArtifactGrantRecipient,
    GrantSelector,
    LocalArtifactGrantStore,
    TemporaryArtifactGrant,
    TemporaryArtifactGrantRefusedError,
    TemporaryArtifactGrantUnavailableError,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from starlette.requests import Request
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

    from polisyos.core.artifacts import ArtifactID, ArtifactRef
    from polisyos.scientist.evidence.claims import (
        ClaimDeliveryLease,
        ClaimLedgerExport,
        ClaimLedgerOwnerKey,
        ClaimLedgerOwnerPort,
    )
    from polisyos.scientist.publishing import DecisionGradeExport, OutputAudience


_GRANT_HEADER = "X-PolicyOS-Artifact-Grant"
_PURPOSE_HEADER = "X-PolicyOS-Artifact-Purpose"
_DELIVERY_HEADER = b"x-policyos-delivery-id"
_EGRESS_STATE = "temporary_artifact_egress"
_SOURCE_EGRESS_STATE = "source_delivery"
_SELECTOR = TypeAdapter(GrantSelector)
_LOGGER = logging.getLogger(__name__)


def _artifact_route_requires_census(scope: Scope) -> bool:
    route = scope.get("route")
    if getattr(route, "operation_id", None) in {
        "get_artifact_content",
        "download_artifact_content",
        "get_artifact_schema",
        "get_artifact_lineage",
        "render_bureaucratic_artifact",
        "export_bureaucratic_artifact",
        "get_predictive_coverage_diagnostic",
    }:
        return True
    parts = scope.get("path", "").split("/")
    return (
        len(parts) == 6
        and parts[1:4] == ["api", "v1", "artifacts"]
        and parts[5]
        in {
            "content",
            "download",
            "schema",
            "lineage",
            "render",
            "export",
            "predictive-coverage-diagnostic",
        }
    )


def _denied() -> RuntimeHTTPError:
    return forbidden(
        "A current exact temporary grant is required for this artifact read",
        code="temporary_artifact_grant_denied",
    )


def _unavailable() -> RuntimeHTTPError:
    return service_unavailable(
        "The current temporary artifact grant could not be verified",
        code="temporary_artifact_grant_unavailable",
    )


@dataclass(frozen=True, slots=True)
class TemporaryArtifactRead:
    """Bind request identity and the selected appointment through response emission."""

    store: LocalArtifactGrantStore
    grant: TemporaryArtifactGrant
    claims: UserIdentityClaims
    request: Request
    organization: OrganizationAuthorityLedger | None = None
    membership_revision: int | None = None

    def require_ref(self, selected_ref: ArtifactRef) -> None:
        """Check the fully qualified CAS selection before reading bytes."""
        if artifact_ref_identity_key(selected_ref) != artifact_ref_identity_key(
            self.grant.artifact_ref
        ):
            raise _denied()

    def mark_delivery(self, payload: bytes) -> None:
        """Bind the prepared response to the outer application egress check."""
        surface = self.request.url.path.rsplit("/", 1)[-1]
        if surface != "content" and surface != "download":
            raise _denied()
        try:
            binding = self.store.prepare_delivery(
                self.grant,
                surface=surface,
                payload_sha256=hashlib.sha256(payload).hexdigest(),
                membership_revision=self.membership_revision,
            )
        except TemporaryArtifactGrantUnavailableError as exc:
            raise _unavailable() from exc
        setattr(
            self.request.state, _EGRESS_STATE, _PreparedTemporaryDelivery(self, binding, payload)
        )

    def require_current_time(self) -> None:
        """Check grant and JWT time against the current output boundary."""
        now = datetime.now(UTC)
        if now.timestamp() >= self.claims.exp or not (
            self.grant.issued_at <= now < self.grant.expires_at
        ):
            raise _denied()

    def admit_egress(self, stack: ExitStack) -> None:
        """Recheck the sealed appointment and current JWT before release."""
        try:
            if self.organization is not None:
                membership = stack.enter_context(
                    self.organization.hold_active_subject(
                        self.grant.recipient.tenant_id,
                        self.grant.recipient.cell_id,
                        self.claims.sub,
                    )
                )
                if membership.revision != self.membership_revision:
                    raise _denied()
            stack.enter_context(self.store.admit_egress(self.grant))
            self.require_current_time()
        except (TemporaryArtifactGrantRefusedError, OrganizationAuthorityDenied) as exc:
            raise _denied() from exc
        except (TemporaryArtifactGrantUnavailableError, OrganizationAuthorityUnavailable) as exc:
            raise _unavailable() from exc

    def audit_delivery(
        self,
        binding: ArtifactDeliveryBinding,
        *,
        bytes_handed_off: int = 0,
        complete: bool = False,
        send_attempted: bool = False,
    ) -> None:
        """Record local transport acceptance and the authority bound to the attempt."""
        grant = self.grant
        record_data_access_audit(
            self.request,
            resource_id=str(grant.artifact_ref.artifact_id),
            tenant_id=grant.recipient.tenant_id,
            outcome=(
                "success"
                if complete
                else "partial"
                if bytes_handed_off
                else "delivery_unknown"
                if send_attempted
                else "delivery_withheld"
            ),
            metadata={
                "representation": "temporary_artifact_bytes",
                "manifest_profile_sha256": grant.artifact_ref.manifest_profile_sha256,
                "temporary_grant_id": grant.grant_id,
                "delivery_id": binding.delivery_id,
                "delivery_state": "possibly_started",
                "appointment_ref": grant.appointment_ref,
                "issued_by": grant.issued_by,
                "purpose": grant.purpose,
                "expires_at": grant.expires_at.isoformat(),
                "membership_revision": binding.membership_revision,
                "transport_bytes_handed_off": bytes_handed_off,
                "transport_result": (
                    "local_handoff_complete"
                    if complete
                    else "partial_or_unknown"
                    if bytes_handed_off
                    else "withheld_or_unknown"
                ),
            },
        )


@dataclass(frozen=True, slots=True)
class _PreparedTemporaryDelivery:
    authorization: TemporaryArtifactRead
    binding: ArtifactDeliveryBinding
    payload: bytes

    def mark_send_boundary(self, *, may_have_started: bool) -> None:
        try:
            self.authorization.store.mark_send_boundary(
                self.binding, may_have_started=may_have_started
            )
        except TemporaryArtifactGrantRefusedError as exc:
            raise _denied() from exc
        except TemporaryArtifactGrantUnavailableError as exc:
            raise _unavailable() from exc


@dataclass(slots=True)
class SourceReadAudit:
    """Carry a private source selection to the actual response handoff."""

    request: Request
    tenant_id: str
    cell_id: str
    requested_sha256: str
    source_sha256: str | None = None
    purpose: str | None = None
    audience: str | None = None
    grant_event_sha256: str | None = None
    rights_revision: int | None = None
    issuer: str | None = None
    refusal: Literal[
        "source_grant_denied", "profile_denied", "source_unavailable", "delivery_withheld"
    ] = "delivery_withheld"
    reason: str | None = None

    def refuse(self, reason: str) -> None:
        """Retain only bounded domain reasons. Connector messages may contain source data."""
        if reason in {
            "source_grant_revoked",
            "source_holder_unknown",
            "source_authority_signature_invalid",
            "source_grant_issued_in_future",
            "source_revocation_does_not_bind_grant",
            "source_rights_event_conflict",
            "source_grant_not_yet_effective",
            "source_grant_expired",
            "source_grant_unknown",
            "source_grant_recipient_mismatch",
            "source_grant_request_mismatch",
            "source_grant_effect_forbidden",
            "source_grant_journal_mismatch",
            "source_grant_not_current",
        }:
            self.refusal = "source_grant_denied"
        elif reason in {
            "source_organization_profile_excludes_source",
            "source_use_profile_mismatch",
        }:
            self.refusal = "profile_denied"
        else:
            self.refusal = "source_unavailable"
            reason = "source_operation_refused"
        self.reason = reason

    def reserve(self) -> None:
        """Record permission to start sending while the current grant is still held."""
        from polisyos.runtime.http.container import resolve_runtime_access_audit

        if self.grant_event_sha256 is None or not callable(
            getattr(resolve_runtime_access_audit(self.request), "append", None)
        ):
            raise RuntimeError("source_release_not_auditable")
        self.record(delivered=False, preparing=True)

    def record(
        self,
        *,
        delivered: bool,
        preparing: bool = False,
        bytes_handed_off: int = 0,
        send_attempted: bool = False,
    ) -> None:
        """Distinguish a release decision from the later transport result."""
        record_data_access_audit(
            self.request,
            tenant_id=self.tenant_id,
            resource_id=self.source_sha256 or "unverified",
            resource_kind="runtime.fabric.source_release"
            if preparing
            else "runtime.fabric.source_delivery",
            outcome=(
                "admitted"
                if preparing
                else "success"
                if delivered
                else "partial"
                if bytes_handed_off
                else "delivery_unknown"
                if send_attempted
                else self.refusal
            ),
            metadata={
                "cell_id": self.cell_id,
                "requested_source_sha256": self.requested_sha256,
                "source_sha256": self.source_sha256,
                "reason": self.reason,
                "purpose": self.purpose,
                "audience": self.audience,
                "grant_event_sha256": self.grant_event_sha256,
                "rights_revision": self.rights_revision,
                "issuer": self.issuer,
                "transport_bytes_handed_off": bytes_handed_off,
                "transport_result": (
                    "preparing"
                    if preparing
                    else "local_handoff_complete"
                    if delivered
                    else "partial_or_unknown"
                    if send_attempted
                    else "withheld_or_unknown"
                ),
            },
        )


@dataclass(frozen=True, slots=True)
class _PreparedSourceUse:
    admit_egress: Callable[[ExitStack], Callable[[], None]]


def mark_source_use_delivery(
    request: Request, *, admit: Callable[[ExitStack], Callable[[], None]]
) -> None:
    """Attach a direct source-use fence and its held-deadline check to the response."""
    if getattr(request.state, _SOURCE_EGRESS_STATE, None) is not None:
        raise _unavailable()
    setattr(request.state, _SOURCE_EGRESS_STATE, _PreparedSourceUse(admit))


def prepare_temporary_artifact_read(
    request: Request, *, artifact_id: ArtifactID, manifest_profile_sha256: str | None
) -> TemporaryArtifactRead | None:
    """Require an exact current grant for the deployment's limited read permission."""
    scope = require_access_scope(request)
    claims = getattr(request.state, "user_claims", None)
    raw_resolver = getattr(request.app.state, "runtime_deployment_principal_grants", None)
    resolver = require_attested_deployment_component(
        request, component_name="principal_grants", candidate=raw_resolver
    )
    permissions = (
        resolver.resolve_claim_permissions(
            claims,
            effective_subject=scope.user_sub,
            effective_tenant_id=scope.tenant_id,
            effective_cell_id=scope.cell_id,
        )
        if type(resolver) is DeploymentPrincipalGrantResolver
        and isinstance(claims, UserIdentityClaims)
        else None
    )
    has_route_permission = RuntimePermission.ARTIFACTS_TEMPORARY_READ in (permissions or ())
    grant_values = request.headers.getlist(_GRANT_HEADER)
    purposes = request.headers.getlist(_PURPOSE_HEADER)
    if not has_route_permission and not grant_values and not purposes:
        return None
    if (
        not has_route_permission
        or not isinstance(claims, UserIdentityClaims)
        or is_fixture_identity_claims(claims)
        or claims.is_expired
        or scope.principal_type != "user"
        or scope.delegation_jti
        or not scope.cell_id
        or len(grant_values) != 1
        or len(purposes) != 1
        or manifest_profile_sha256 is None
    ):
        raise _denied()
    store = getattr(request.app.state, "local_artifact_grants", None)
    if type(store) is not LocalArtifactGrantStore:
        raise _unavailable()
    organization = getattr(request.app.state, "runtime_organization_authority", None)
    principal = getattr(request.state, "organization_principal", None)
    prepared_membership = getattr(request.state, "organization_membership", None)
    revision: int | None = None
    try:
        if type(organization) is OrganizationAuthorityLedger and organization.applies_to(
            scope.tenant_id, scope.cell_id
        ):
            if (
                type(principal) is not OrganizationPrincipal
                or principal.effective_subject != scope.user_sub
                or principal.tenant_id != scope.tenant_id
                or principal.cell_id != scope.cell_id
                or principal.issuer != claims.iss
                or principal.audience != claims.aud
            ):
                raise _denied()
            membership = organization.require_active_subject(
                scope.tenant_id, scope.cell_id, scope.user_sub
            )
            if (
                type(prepared_membership) is not OrganizationMembership
                or membership != prepared_membership
                or membership.principal != principal
            ):
                raise _denied()
            revision = membership.revision
        else:
            if principal is not None:
                raise _unavailable()
            organization = None
        grant_id = _SELECTOR.validate_python(grant_values[0])
        purpose = _SELECTOR.validate_python(purposes[0])
        recipient = ArtifactGrantRecipient(
            issuer=claims.iss,
            audience=claims.aud,
            subject=principal.subject if principal is not None else scope.user_sub,
            tenant_id=scope.tenant_id,
            cell_id=scope.cell_id,
        )
        grant = store.require_current(grant_id)
    except (
        ValidationError,
        TemporaryArtifactGrantRefusedError,
        OrganizationAuthorityDenied,
    ) as exc:
        raise _denied() from exc
    except (TemporaryArtifactGrantUnavailableError, OrganizationAuthorityUnavailable) as exc:
        raise _unavailable() from exc
    if (
        grant.recipient != recipient
        or grant.purpose != purpose
        or grant.artifact_ref.artifact_id != artifact_id
        or grant.artifact_ref.manifest_profile_sha256 != manifest_profile_sha256
    ):
        raise _denied()
    return TemporaryArtifactRead(
        store=store,
        grant=grant,
        claims=claims,
        request=request,
        organization=organization,
        membership_revision=revision,
    )


class TemporaryArtifactEgressMiddleware:
    """Send selected protected artifact bytes through one live release boundary."""

    def __init__(
        self, app: ASGIApp, *, chunk_bytes: int = 64 * 1024, staging_bytes: int | None = None
    ) -> None:
        if type(chunk_bytes) is not int or chunk_bytes <= 0:
            raise ValueError("chunk_bytes must be a positive integer")
        if staging_bytes is None:
            staging_bytes = protected_staging_limit()
        if type(staging_bytes) is not int or staging_bytes <= 0:
            raise ValueError("staging_bytes must be a positive integer")
        self._app = app
        self._chunk_bytes = chunk_bytes
        self._staging_bytes = staging_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        start: Message | None = None
        delivery: _PreparedTemporaryDelivery | None = None
        source: SourceDeliveryMarker | _PreparedSourceUse | None = None
        census: ArtifactCensusSelection | None = None
        body_buffer: bytes | bytearray = b""
        staged_bytes = 0
        source_gzip = False
        source_audit: SourceReadAudit | None = None
        handed_off = False
        handed_off_bytes = 0
        send_attempted = False
        send_reserved = False
        source_census_reserved = False
        not_sent_recorded = False
        finished = False
        fence = ExitStack()

        async def mark_not_sent() -> None:
            nonlocal not_sent_recorded
            if delivery is not None and not not_sent_recorded:
                try:
                    await to_thread.run_sync(
                        lambda: delivery.mark_send_boundary(may_have_started=False)
                    )
                except RuntimeHTTPError:
                    _LOGGER.exception("Failed to record withheld artifact attempt")
                else:
                    not_sent_recorded = True

        async def refuse_before_start(exc: RuntimeHTTPError) -> None:
            nonlocal finished
            finished = True
            await mark_not_sent()
            response = problem_response(
                status_code=exc.status_code,
                code=exc.code,
                detail=exc.detail,
                request_id=scope.get("state", {}).get("request_id"),
                instance=scope["path"],
                extensions=exc.extensions,
            )
            response.headers["Cache-Control"] = "no-store"
            await response(scope, receive, send)

        async def refuse_response_shape() -> None:
            if delivery is not None:
                await refuse_before_start(_denied())
            else:
                await refuse_before_start(
                    forbidden(
                        "The protected response could not be admitted",
                        code="protected_response_shape_not_admitted",
                    )
                )

        def admit_under(held: ExitStack) -> Callable[[], None] | None:
            try:
                with ExitStack() as checks:
                    if (
                        isinstance(source, SourceDeliveryMarker)
                        and source.recipient_request is not None
                    ):
                        checks.enter_context(
                            share_output_memberships(
                                source.recipient_request,
                                held,
                                source.scope,
                                required=bool(source.output_receipts) or delivery is not None,
                            )
                        )
                    if delivery is not None:
                        delivery.authorization.admit_egress(held)
                    if source is not None:
                        return source.admit_egress(held)
            except SourceDeliveryRefusedError as exc:
                raise forbidden(
                    "A current source-use right is required",
                    code="source_delivery_right_not_current",
                ) from exc
            return None

        def admit() -> Callable[[], None] | None:
            return admit_under(fence)

        async def send_census_payload(payload_size: int) -> None:
            nonlocal finished, handed_off, handed_off_bytes, send_attempted
            nonlocal send_reserved, source_census_reserved
            if start is None or census is None:
                await refuse_response_shape()
                return
            access_scope = scope.get("state", {}).get("access_scope")
            if not isinstance(access_scope, AccessScope):
                await refuse_before_start(
                    service_unavailable(
                        "The artifact recipient scope is unavailable",
                        code="artifact_handoff_owner_unavailable",
                    )
                )
                return
            try:
                max_manifest, max_total, max_entries = artifact_profile_census_limits()
                timeout = artifact_handoff_timeout_seconds()
            except ValueError:
                await refuse_before_start(
                    service_unavailable(
                        "The artifact handoff capacity is misconfigured",
                        code="artifact_handoff_capacity_invalid",
                    )
                )
                return
            handoff = ArtifactHandoff(send, token=lowlevel.current_token(), timeout_seconds=timeout)
            decision = census if type(census) is DecisionGradeCensusSelection else None
            if decision is not None:
                if (
                    delivery is not None
                    or isinstance(source, _PreparedSourceUse)
                    or (
                        isinstance(source, SourceDeliveryMarker)
                        and (
                            source.service is not None
                            or source.output_receipts
                            or source.currentness_checks
                        )
                    )
                ):
                    await refuse_before_start(
                        service_unavailable(
                            "The current decision delivery fences cannot be combined",
                            code="decision_grade_delivery_fence_unavailable",
                        )
                    )
                    return
                if hashlib.sha256(body_buffer).hexdigest() != decision.body_digest:
                    await refuse_before_start(
                        forbidden(
                            "The selected decision representation changed before delivery",
                            code="decision_grade_delivery_binding_changed",
                        )
                    )
                    return
            start["headers"] = [
                (key, value)
                for key, value in start.get("headers", [])
                if key.lower()
                not in (b"content-length", b"cache-control", b"x-policyos-transport-bytes")
                and not (
                    (delivery is not None or (source is not None and decision is None))
                    and key.lower() in (b"etag", b"last-modified")
                )
            ]
            start["headers"].append((b"cache-control", b"no-store"))
            start["headers"].append((b"x-policyos-transport-bytes", str(payload_size).encode()))
            if delivery is not None:
                start["headers"].append((_DELIVERY_HEADER, delivery.binding.delivery_id.encode()))

            async def guarded_dispatch(
                message: Message, lease: ClaimDeliveryLease | None = None
            ) -> None:
                nonlocal send_reserved, source_census_reserved

                def worker() -> None:
                    nonlocal send_reserved, source_census_reserved
                    try:
                        scope_token = set_current_access_scope(access_scope)
                        try:
                            with (
                                tenant_scope(
                                    None,
                                    tenant_id=access_scope.tenant_id,
                                    cell_id=access_scope.cell_id,
                                ),
                                ExitStack() as held,
                            ):
                                source_clock = admit_under(held)
                                if source_clock is not None:
                                    source_clock()
                                if source_audit is not None and not source_census_reserved:
                                    try:
                                        source_audit.reserve()
                                    except (OSError, RuntimeError) as exc:
                                        source_audit.reason = "source_release_audit_unavailable"
                                        raise service_unavailable(
                                            "The source release could not be recorded",
                                            code="source_release_audit_unavailable",
                                        ) from exc
                                    source_census_reserved = True
                                if delivery is not None:
                                    delivery.authorization.require_current_time()
                                    if (
                                        message["type"] == "http.response.body"
                                        and not send_reserved
                                    ):
                                        delivery.mark_send_boundary(may_have_started=True)
                                        send_reserved = True

                                def check_live() -> float:
                                    remaining = timeout
                                    if lease is not None:
                                        remaining = min(remaining, lease())
                                    if source_clock is not None:
                                        source_clock()
                                    if delivery is not None:
                                        delivery.authorization.require_current_time()
                                        remaining = min(
                                            remaining,
                                            (
                                                delivery.authorization.grant.expires_at
                                                - datetime.now(UTC)
                                            ).total_seconds(),
                                        )
                                    return remaining

                                _apply_guarded_artifact_profile_census(
                                    census.store,
                                    census.ref,
                                    protected_kinds=DECISION_GRADE_PROTECTED_KINDS,
                                    allowed_protected_ref=census.ref
                                    if decision is not None
                                    else None,
                                    allowed_same_kind_schema=(
                                        decision.schema if decision is not None else None
                                    ),
                                    max_manifest_bytes=max_manifest,
                                    max_total_manifest_bytes=max_total,
                                    max_scanned_entries=max_entries,
                                    stop_probe=handoff.require_open,
                                    apply=lambda: handoff.send(
                                        message,
                                        check_live=check_live,
                                        checkpoint=lease.checkpoint if lease is not None else None,
                                    ),
                                )
                        finally:
                            reset_current_access_scope(scope_token)
                    except BaseException:
                        handoff.abort()
                        raise

                try:
                    await to_thread.run_sync(worker, abandon_on_cancel=True)
                except BaseException:
                    with CancelScope(shield=True):
                        await to_thread.run_sync(handoff.abort)
                    raise

            async def dispatch(message: Message) -> None:
                if decision is None:
                    await guarded_dispatch(message)
                    return
                from polisyos.scientist.evidence.claims import ClaimLedgerHeadResolutionNonReceipt
                from polisyos.scientist.publishing import apply_current_decision_grade_export_async

                async def current_export(
                    export: DecisionGradeExport,
                    head: object,
                    claim_export: ClaimLedgerExport,
                    lease: ClaimDeliveryLease,
                ) -> bool:
                    if decision_grade_export_digest(export) != decision.export_digest:
                        raise forbidden(
                            "The selected decision generation has changed",
                            code="decision_grade_delivery_binding_changed",
                        )
                    if decision.verify_projection is not None:
                        await decision.verify_projection(export, head, claim_export)
                    await lease.checkpoint()
                    await guarded_dispatch(message, lease)
                    return True

                try:
                    scope_token = set_current_access_scope(access_scope)
                    try:
                        with tenant_scope(
                            None,
                            tenant_id=access_scope.tenant_id,
                            cell_id=access_scope.cell_id,
                        ):
                            result = await apply_current_decision_grade_export_async(
                                decision.store,
                                decision.ref,
                                audience=cast("OutputAudience", decision.audience),
                                claim_owner=cast("ClaimLedgerOwnerPort", decision.claim_owner),
                                claim_owner_key=cast("ClaimLedgerOwnerKey", decision.owner_key),
                                read_limits=decision.read_limits or decision_grade_read_limits(),
                                expected_packet_ref=decision.packet_ref,
                                timeout_seconds=timeout,
                                apply=current_export,
                                segmented_profile=decision.segmented_profile,
                            )
                    finally:
                        reset_current_access_scope(scope_token)
                except (TypeError, ValueError) as exc:
                    raise forbidden(
                        "The selected decision generation cannot be admitted",
                        code="decision_grade_delivery_not_current",
                    ) from exc
                if isinstance(result, ClaimLedgerHeadResolutionNonReceipt) or result is not True:
                    raise forbidden(
                        "The selected decision generation cannot be admitted",
                        code="decision_grade_delivery_not_current",
                    )

            try:
                await dispatch(start)
                offsets = range(0, payload_size, self._chunk_bytes) if payload_size else (0,)
                for offset in offsets:
                    part = bytes(memoryview(body_buffer)[offset : offset + self._chunk_bytes])
                    await dispatch(
                        {
                            "type": "http.response.body",
                            "body": part,
                            "more_body": offset + len(part) < payload_size,
                        }
                    )
            except BaseException as exc:
                with CancelScope(shield=True):
                    observation = await to_thread.run_sync(handoff.abort)
                handed_off_bytes = observation.body_bytes_handed_off
                send_attempted = observation.body_attempted
                if not isinstance(exc, Exception):
                    raise
                if observation.headers_handed_off:
                    finished = True
                    await send({"type": "http.response.body", "body": b"", "more_body": False})
                    return
                if observation.headers_attempted:
                    raise
                if isinstance(exc, ArtifactUnavailableError):
                    problem = not_found(
                        "The selected artifact was not found", code="artifact_not_found"
                    )
                elif isinstance(exc, RuntimeHTTPError):
                    problem = exc
                elif isinstance(exc, SourceDeliveryRefusedError):
                    problem = forbidden(
                        "A current source-use right is required",
                        code="source_delivery_right_not_current",
                    )
                elif isinstance(
                    exc, (RuntimeDependencyTimeoutError, RuntimeDependencyUnavailableError)
                ):
                    problem = service_unavailable(
                        "The artifact admission owner is unavailable",
                        code="artifact_handoff_owner_unavailable",
                    )
                else:
                    raise
                await refuse_before_start(problem)
                return
            observation = await to_thread.run_sync(handoff.observation)
            handed_off_bytes = observation.body_bytes_handed_off
            send_attempted = observation.body_attempted
            handed_off = True
            finished = True

        async def guarded_send(message: Message) -> None:
            nonlocal start, delivery, source, census, source_gzip, finished
            nonlocal body_buffer, staged_bytes
            nonlocal \
                source_audit, \
                handed_off, \
                handed_off_bytes, \
                send_attempted, \
                send_reserved, \
                fence
            if finished:
                return
            if message["type"] == "http.response.start":
                state = scope.get("state", {})
                selected = state.get("source_read_audit")
                if type(selected) is SourceReadAudit:
                    source_audit = selected
                prepared = state.get(_EGRESS_STATE)
                source_marker = state.get(_SOURCE_EGRESS_STATE)
                census_marker = state.get(ARTIFACT_CENSUS_STATE)
                status = message["status"]
                if (
                    200 <= status < 400
                    and _artifact_route_requires_census(scope)
                    and census_marker is None
                ):
                    await refuse_before_start(
                        service_unavailable(
                            "The artifact admission owner is unavailable",
                            code="artifact_handoff_owner_unavailable",
                        )
                    )
                    return
                if 200 <= status < 400 and (
                    prepared is not None or source_marker is not None or census_marker is not None
                ):
                    if type(prepared) is _PreparedTemporaryDelivery:
                        delivery = prepared
                    if type(source_marker) in (SourceDeliveryMarker, _PreparedSourceUse):
                        source = source_marker
                    if type(census_marker) in (
                        ArtifactCensusSelection,
                        DecisionGradeCensusSelection,
                    ):
                        census = census_marker
                    status_admitted = (
                        status == 200
                        if prepared is not None
                        else (200 <= status < 300 and status not in (206, 226))
                        or (status == 304 and census is not None and source_marker is None)
                    )
                    if (
                        not status_admitted
                        or (prepared is not None and delivery is None)
                        or (source_marker is not None and source is None)
                        or (census_marker is not None and census is None)
                    ):
                        await refuse_response_shape()
                        return
                    source_gzip = delivery is None and any(
                        key == b"content-encoding" and value == b"gzip"
                        for key, value in message.get("headers", [])
                    )
                    start = message
                    return
            if delivery is None and source is None and census is None:
                await send(message)
                return
            if start is None or message["type"] != "http.response.body":
                await refuse_response_shape()
                return
            body = message.get("body", b"")
            if type(body) is not bytes:
                await refuse_response_shape()
                return
            more_body = bool(message.get("more_body", False))
            if more_body and not body:
                # Nested BaseHTTP adapters can insert empty continuations. They
                # carry no payload and do not change the protected body boundary.
                return
            if len(body) > self._staging_bytes - staged_bytes:
                # Do not disclose the capacity or observed protected length
                # to a recipient whose release right has just been revoked.
                try:
                    source_clock = await to_thread.run_sync(admit)
                    if source_clock is not None:
                        source_clock()
                except RuntimeHTTPError as exc:
                    await refuse_before_start(exc)
                    return
                except SourceDeliveryRefusedError:
                    await refuse_before_start(
                        forbidden(
                            "A current source-use right is required",
                            code="source_delivery_right_not_current",
                        )
                    )
                    return
                await refuse_before_start(
                    RuntimeHTTPError(
                        status_code=413,
                        error="payload_too_large",
                        code="protected_staging_capacity_exceeded",
                        detail="The protected response exceeds its configured staging capacity",
                        extensions={
                            "limit_bytes": self._staging_bytes,
                            "observed_bytes": staged_bytes + len(body),
                        },
                    )
                )
                return
            if (
                (body_buffer and body and not source_gzip)
                or (not body_buffer and delivery is not None and body != delivery.payload)
                or (start["status"] in (204, 205) and body)
            ):
                await refuse_response_shape()
                return
            if body:
                if not body_buffer:
                    # The ASGI body is immutable bytes; keep the first frame by
                    # reference instead of copying a full response into staging.
                    body_buffer = body
                else:
                    # Gzip may arrive in several bounded frames. The capacity
                    # check above runs before this first copy and each extension.
                    if isinstance(body_buffer, bytes):
                        body_buffer = bytearray(body_buffer)
                    body_buffer.extend(body)
                staged_bytes += len(body)
            if more_body:
                # For generic source projections the native gzip encoder may
                # send its footer in a separate final fragment.
                return
            payload_size = staged_bytes
            if census is not None:
                await send_census_payload(payload_size)
                return
            try:
                source_clock = await to_thread.run_sync(admit)
            except RuntimeHTTPError as exc:
                await refuse_before_start(exc)
                return
            if source_audit is not None:
                try:
                    await to_thread.run_sync(source_audit.reserve)
                except (OSError, RuntimeError):
                    source_audit.reason = "source_release_audit_unavailable"
                    await refuse_before_start(
                        service_unavailable(
                            "The source release could not be recorded",
                            code="source_release_audit_unavailable",
                        )
                    )
                    return
            # An expiry during response-header backpressure must allow an empty close.
            start["headers"] = [
                (key, value)
                for key, value in start.get("headers", [])
                if key.lower()
                not in (
                    b"content-length",
                    b"cache-control",
                    b"etag",
                    b"last-modified",
                    b"x-policyos-transport-bytes",
                )
            ]
            start["headers"].append((b"cache-control", b"no-store"))
            # This is the encoded HTTP body size known at admission. It lets
            # a recipient distinguish an incomplete connection from the
            # already-verified complete representation without asserting a
            # signed recipient confirmation.
            start["headers"].append((b"x-policyos-transport-bytes", str(payload_size).encode()))
            if delivery is not None:
                start["headers"].append((_DELIVERY_HEADER, delivery.binding.delivery_id.encode()))
            await send(start)
            finished = True
            try:
                if source_clock is not None:
                    source_clock()
            except (RuntimeHTTPError, SourceDeliveryRefusedError):
                await mark_not_sent()
                await send({"type": "http.response.body", "body": b"", "more_body": False})
                return
            if delivery is not None:
                bound_delivery = delivery
                try:
                    bound_delivery.authorization.require_current_time()
                except RuntimeHTTPError:
                    await mark_not_sent()
                    await send({"type": "http.response.body", "body": b"", "more_body": False})
                    return
                try:
                    await to_thread.run_sync(
                        lambda: bound_delivery.mark_send_boundary(may_have_started=True)
                    )
                    send_reserved = True
                    bound_delivery.authorization.require_current_time()
                    if source_clock is not None:
                        source_clock()
                except (RuntimeHTTPError, SourceDeliveryRefusedError):
                    await send({"type": "http.response.body", "body": b"", "more_body": False})
                    return
            # The complete payload was admitted above. Each subsequent slice is
            # released under a fresh live fence so a revocation can take effect
            # between slices instead of waiting for the whole response.
            sent_chunk = False
            offsets = range(0, payload_size, self._chunk_bytes) if payload_size else (0,)
            for offset in offsets:
                if sent_chunk:
                    with CancelScope(shield=True):
                        await to_thread.run_sync(fence.close)
                    fence = ExitStack()
                    try:
                        source_clock = await to_thread.run_sync(admit)
                        if source_clock is not None:
                            source_clock()
                        if delivery is not None:
                            delivery.authorization.require_current_time()
                    except (RuntimeHTTPError, SourceDeliveryRefusedError):
                        await send({"type": "http.response.body", "body": b"", "more_body": False})
                        return
                part = bytes(memoryview(body_buffer)[offset : offset + self._chunk_bytes])
                send_attempted = True
                await send(
                    {
                        "type": "http.response.body",
                        "body": part,
                        "more_body": handed_off_bytes + len(part) < payload_size,
                    }
                )
                handed_off_bytes += len(part)
                sent_chunk = True
            handed_off = True

        try:
            await self._app(scope, receive, guarded_send)
        finally:
            with CancelScope(shield=True):
                await to_thread.run_sync(fence.close)
                if delivery is not None and not send_reserved:
                    await mark_not_sent()
                if delivery is not None and send_reserved:
                    try:
                        await to_thread.run_sync(
                            partial(
                                delivery.authorization.audit_delivery,
                                delivery.binding,
                                bytes_handed_off=handed_off_bytes,
                                complete=handed_off,
                                send_attempted=send_attempted,
                            )
                        )
                    except (OSError, RuntimeError):
                        _LOGGER.exception("Failed to record temporary artifact handoff attempt")
                if source_audit is not None:
                    try:
                        await to_thread.run_sync(
                            partial(
                                source_audit.record,
                                delivered=handed_off,
                                bytes_handed_off=handed_off_bytes,
                                send_attempted=send_attempted,
                            )
                        )
                    except (OSError, RuntimeError):
                        # A send cannot be undone. A release without a result is unresolved.
                        _LOGGER.exception("Failed to record the source delivery result")
                if census is not None and scope.get("app") is not None:
                    from starlette.requests import Request

                    try:
                        await to_thread.run_sync(
                            partial(
                                record_data_access_audit,
                                Request(scope),
                                resource_id=str(census.ref.artifact_id),
                                resource_kind="runtime.artifact.profile_delivery",
                                outcome=(
                                    "success"
                                    if handed_off
                                    else "partial"
                                    if handed_off_bytes
                                    else "delivery_unknown"
                                    if send_attempted
                                    else "delivery_withheld"
                                ),
                                metadata={
                                    "transport_bytes_handed_off": handed_off_bytes,
                                    "transport_result": (
                                        "local_handoff_complete"
                                        if handed_off
                                        else "partial_or_unknown"
                                        if send_attempted
                                        else "withheld_or_unknown"
                                    ),
                                },
                            )
                        )
                    except (OSError, RuntimeError):
                        _LOGGER.exception("Failed to record artifact profile handoff")
                elif (
                    source_audit is None
                    and delivery is None
                    and isinstance(source, SourceDeliveryMarker)
                    and not handed_off
                ):
                    # A plain source-protected artifact has no SourceReadAudit.
                    # Preserve an interrupted transport attempt in the same
                    # access journal instead of calling the original pre-send
                    # route audit a confirmed delivery.
                    from starlette.requests import Request

                    try:
                        await to_thread.run_sync(
                            partial(
                                record_data_access_audit,
                                Request(scope),
                                tenant_id=source.scope.tenant_id,
                                resource_kind="runtime.protected.delivery_attempt",
                                outcome=(
                                    "partial"
                                    if handed_off_bytes
                                    else "delivery_unknown"
                                    if send_attempted
                                    else "delivery_withheld"
                                ),
                                metadata={
                                    "transport_bytes_handed_off": handed_off_bytes,
                                    "transport_result": (
                                        "partial_or_unknown"
                                        if send_attempted
                                        else "withheld_or_unknown"
                                    ),
                                },
                            )
                        )
                    except (OSError, RuntimeError):
                        _LOGGER.exception("Failed to record protected partial handoff")
