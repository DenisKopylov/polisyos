"""Apply current source rights at the use of persisted artifact lineage."""

from __future__ import annotations

from collections import defaultdict, deque
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from sqlite3 import Error as JournalError
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast

from polisyos.core.artifacts import (
    ArtifactID,
    ArtifactRef,
    artifact_manifest_profile_sha256,
    resolve_dependency_graph,
)
from polisyos.core.security import UserIdentityClaims

from ..dependencies import get_access_scope, require_access_scope
from ..errors import forbidden
from .organization_authority import (
    OrganizationAuthorityDenied,
    OrganizationAuthorityLedger,
    OrganizationAuthorityUnavailable,
    OrganizationMembership,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from contextlib import AbstractContextManager

    from starlette.requests import HTTPConnection, Request

    from polisyos.core.artifacts import ArtifactManifest, FileSystemCAS
    from polisyos.core.security import AccessScope
    from polisyos.fabric import HolderComputeReceiver, SourceUseRequest

    _View = tuple[str, str | None]


_SOURCE_EGRESS_STATE = "source_delivery"
REVIEWED_SOURCE_BINDING_COMPONENT = "runtime.http.reviewed_source_claims"
REVIEWED_SOURCE_BINDING_KIND = "runtime.reviewed_factual_measure_input"
_CONTRACTED_SOURCE_COMPONENTS = frozenset(
    {"fabric.private_source", "fabric.holder_compute", REVIEWED_SOURCE_BINDING_COMPONENT}
)
_RequiredEffect = Literal["read", "model", "derive", "release"]


def _source_owned(manifest: ArtifactManifest) -> bool:
    return manifest.kind == REVIEWED_SOURCE_BINDING_KIND or (
        manifest.producer is not None
        and manifest.producer.component in _CONTRACTED_SOURCE_COMPONENTS
    )


class SourceDeliveryRefusedError(RuntimeError):
    """The selected artifact cannot be released on current source rights."""


class _BoundSource(Protocol):
    @property
    def grant_id(self) -> str: ...

    @property
    def source_id(self) -> str: ...

    @property
    def source_sha256(self) -> str: ...

    @property
    def grant_event_sha256(self) -> str: ...


class _GrantExpiry(Protocol):
    @property
    def expires_at(self) -> datetime: ...


class _CurrentSourceHead(Protocol):
    @property
    def grant(self) -> _GrantExpiry: ...

    def job_binding(self) -> dict[str, object]: ...


class SourceCurrentnessJournal(Protocol):
    """Consult the source holder's persisted exact materialization and rights."""

    def source_binding_for_ref(self, ref: ArtifactRef) -> _BoundSource | None:
        """Return the immutable source enrollment for a selected artifact."""
        ...

    def current_head(self, grant_id: str) -> _CurrentSourceHead:
        """Resolve the exact signed grant and its latest revocation."""
        ...

    def hold_source_currentness(
        self,
        grant_ids: tuple[str, ...],
        *,
        scope: AccessScope | None,
        required_effects: tuple[_RequiredEffect, ...],
        purpose: str | None,
        audience: str | None,
    ) -> AbstractContextManager[None]:
        """Serialize current source use with applicable rights revocations."""
        ...


@dataclass(frozen=True, slots=True)
class SourceDeliveryFence:
    """Carry the earliest immutable deadline of a held source admission."""

    expires_at: datetime | None

    def require_current_time(self) -> None:
        """Refuse an expired source before releasing protected bytes."""
        if self.expires_at is not None and datetime.now(UTC) >= self.expires_at:
            raise SourceDeliveryRefusedError("source_grant_expired")


@dataclass(frozen=True, slots=True)
class SourceRetirementService:
    """Resolve exact lineage in one configured local protected scope."""

    cas: FileSystemCAS
    rights: SourceCurrentnessJournal
    served_scopes: frozenset[tuple[str, str]]
    use_purpose: str
    use_audience: str
    holder_receiver: HolderComputeReceiver | None = None

    def __post_init__(self) -> None:
        """Require configured complete tenant and cell coordinates."""
        if not self.served_scopes or any(
            not tenant or tenant.strip() != tenant or not cell or cell.strip() != cell
            for tenant, cell in self.served_scopes
        ):
            raise ValueError("source_retirement_requires_exact_scope")
        if any(
            not value or value.strip() != value for value in (self.use_purpose, self.use_audience)
        ):
            raise ValueError("source_retirement_requires_exact_use")

    def covers(self, scope: AccessScope) -> bool:
        """Return whether this installed local source policy governs the request."""
        return scope.cell_id is not None and (scope.tenant_id, scope.cell_id) in self.served_scopes

    def worker_selected_ref(
        self, candidate: ArtifactRef | str, *, scope: AccessScope
    ) -> ArtifactRef | None:
        """Require an exact profiled snapshot for governed work and keep legacy inputs."""
        if isinstance(candidate, ArtifactRef) and candidate.manifest_profile_sha256:
            return candidate
        if not self.covers(scope) or scope.cell_id is None:
            return None
        try:
            artifact_id = (
                candidate.artifact_id
                if isinstance(candidate, ArtifactRef)
                else ArtifactID(candidate.removeprefix("cas://"))
            )
            manifest = self.cas.for_tenant(scope.tenant_id, scope.cell_id).get_manifest(artifact_id)
        except (FileNotFoundError, ValueError):
            return None
        if _source_owned(manifest):
            raise SourceDeliveryRefusedError("source_retirement_worker_exact_snapshot_required")
        ref = ArtifactRef(
            artifact_id=artifact_id,
            kind=manifest.kind,
            media_type=manifest.media_type,
            manifest_profile_sha256=artifact_manifest_profile_sha256(manifest),
        )
        if self.rights.source_binding_for_ref(ref) is not None:
            raise SourceDeliveryRefusedError("source_retirement_worker_exact_snapshot_required")
        return None

    def original_source_use(
        self, ref: ArtifactRef, *, scope: AccessScope
    ) -> SourceUseRequest | None:
        """Link a selected worker snapshot to the exact original source intent."""
        if not self.covers(scope) or not self.dependencies_for(ref, scope=scope):
            return None
        root = self.rights.source_binding_for_ref(ref)
        if root is None:
            return None
        return cast("SourceUseRequest", self.rights.current_head(root.grant_id).grant)

    def _source_bindings_for(
        self, selected_ref: ArtifactRef, *, scope: AccessScope
    ) -> tuple[_BoundSource, ...]:
        return self._source_lineage(selected_ref, scope=scope)[0]

    def _source_lineage(
        self, selected_ref: ArtifactRef, *, scope: AccessScope
    ) -> tuple[tuple[_BoundSource, ...], tuple[ArtifactRef, ...]]:
        """Resolve source grants and exact producer views in a single lineage walk."""
        if not self.covers(scope) or scope.cell_id is None:
            raise SourceDeliveryRefusedError("source_retirement_scope_not_established")
        root_profile = selected_ref.manifest_profile_sha256
        if root_profile is None:
            raise SourceDeliveryRefusedError("source_retirement_selected_profile_missing")

        store = self.cas.for_tenant(scope.tenant_id, scope.cell_id)
        try:
            graph = resolve_dependency_graph(
                store,
                selected_ref,
                max_depth=32,
                max_nodes=1024,
                verify_integrity=False,
                timeout_seconds=5,
                batch_size=1,
            )
        except (OSError, TypeError, ValueError) as exc:
            raise SourceDeliveryRefusedError("source_retirement_lineage_unavailable") from exc
        if graph.timed_out:
            raise SourceDeliveryRefusedError("source_retirement_lineage_unavailable")

        nodes = {
            (str(node.artifact_id), node.manifest_profile_sha256): node
            for node in graph.nodes.values()
        }
        children: dict[_View, list[_View]] = defaultdict(list)
        for edge in graph.edges:
            children[str(edge.parent_id), edge.parent_manifest_profile_sha256].append(
                (str(edge.child_id), edge.child_manifest_profile_sha256)
            )
        pending: deque[_View] = deque([(str(selected_ref.artifact_id), root_profile)])
        visited: set[_View] = set()
        bindings: dict[str, _BoundSource] = {}
        refs: list[ArtifactRef] = []
        while pending:
            view = pending.popleft()
            if view in visited:
                continue
            visited.add(view)
            node = nodes.get(view)
            if node is None or not node.is_present or node.manifest is None or view[1] is None:
                raise SourceDeliveryRefusedError("source_retirement_dependency_unresolved")
            ref = ArtifactRef(
                artifact_id=node.artifact_id,
                manifest_profile_sha256=view[1],
                kind=node.manifest.kind,
                media_type=node.manifest.media_type,
            )
            refs.append(ref)
            try:
                binding = self.rights.source_binding_for_ref(ref)
            except (JournalError, LookupError, OSError, ValueError) as exc:
                raise SourceDeliveryRefusedError(
                    "source_retirement_source_binding_unavailable"
                ) from exc
            is_holder = (
                node.manifest.producer is not None
                and node.manifest.producer.component == "fabric.holder_compute"
            )
            if is_holder or ref.kind == "fabric.holder_compute_receipt":
                receiver = self.holder_receiver
                if (
                    not is_holder
                    or binding is None
                    or receiver is None
                    or receiver.rights is not self.rights
                ):
                    raise SourceDeliveryRefusedError("holder_disclosure_decision_unavailable")
                try:
                    receiver.require_selected_release(scope, ref, store=store)
                except (JournalError, LookupError, OSError, TypeError, ValueError) as exc:
                    raise SourceDeliveryRefusedError("holder_disclosure_decision_invalid") from exc
            if binding is not None:
                # The journal enrolled this exact view as the boundary of a governed
                # materialization. Its upstream copy can belong to the holder's CAS.
                prior = bindings.get(binding.grant_id)
                if prior is not None and (
                    prior.source_id != binding.source_id
                    or prior.source_sha256 != binding.source_sha256
                    or prior.grant_event_sha256 != binding.grant_event_sha256
                ):
                    raise SourceDeliveryRefusedError("source_retirement_source_binding_conflict")
                bindings[binding.grant_id] = binding
                continue
            if _source_owned(node.manifest):
                raise SourceDeliveryRefusedError("source_retirement_expected_binding_missing")
            pending.extend(children[view])
        return tuple(bindings[grant_id] for grant_id in sorted(bindings)), tuple(refs)

    def dependencies_for(self, selected_ref: ArtifactRef, *, scope: AccessScope) -> tuple[str, ...]:
        """Recompute the source grants from selected CAS manifest inputs."""
        return tuple(
            binding.grant_id for binding in self._source_bindings_for(selected_ref, scope=scope)
        )

    def job_source_binding(
        self, selected_ref: ArtifactRef, *, scope: AccessScope
    ) -> dict[str, Any] | None:
        """Snapshot current, scoped source grant identities for a queued job."""
        bindings = self._source_bindings_for(selected_ref, scope=scope)
        if not bindings:
            return None
        try:
            ids = {binding.grant_id for binding in bindings}
            with self._hold_grants(ids, scope=scope, effect="derive", purpose=None) as fence:
                grants = []
                for binding in bindings:
                    terms = self.rights.current_head(binding.grant_id).job_binding()
                    if any(
                        terms[key] != getattr(binding, key)
                        for key in ("grant_id", "source_id", "source_sha256", "grant_event_sha256")
                    ):
                        raise SourceDeliveryRefusedError(
                            "source_retirement_job_source_binding_mismatch"
                        )
                    grants.append(terms)
                fence.require_current_time()
                return {
                    "selected_ref": selected_ref.model_dump(mode="json"),
                    "grants": grants,
                }
        except SourceDeliveryRefusedError:
            raise
        except (JournalError, LookupError, OSError, TypeError, ValueError) as exc:
            raise SourceDeliveryRefusedError(
                "source_retirement_job_source_binding_unavailable"
            ) from exc

    def hold_current_delivery(
        self,
        selected_ref: ArtifactRef,
        *,
        scope: AccessScope,
        effect: _RequiredEffect = "release",
        purpose: str | None = None,
    ) -> AbstractContextManager[SourceDeliveryFence]:
        """Recheck selected lineage and hold the current source admission."""
        return self.hold_current_deliveries(
            (selected_ref,), scope=scope, effect=effect, purpose=purpose
        )

    @contextmanager
    def hold_current_deliveries(
        self,
        refs: tuple[ArtifactRef, ...],
        *,
        scope: AccessScope,
        effect: _RequiredEffect = "release",
        purpose: str | None = None,
    ) -> Iterator[SourceDeliveryFence]:
        """Hold one source revision fence for all selected response roots."""
        grants = {
            grant
            for selected_ref in refs
            for grant in self.dependencies_for(selected_ref, scope=scope)
        }
        with self._hold_grants(grants, scope=scope, effect=effect, purpose=purpose) as fence:
            yield fence

    @contextmanager
    def _hold_grants(
        self,
        grants: set[str],
        *,
        scope: AccessScope,
        effect: _RequiredEffect,
        purpose: str | None,
    ) -> Iterator[SourceDeliveryFence]:
        with ExitStack() as stack:
            try:
                deadline = min(
                    (self.rights.current_head(grant).grant.expires_at for grant in grants),
                    default=None,
                )
                stack.enter_context(
                    self.rights.hold_source_currentness(
                        tuple(sorted(grants)),
                        scope=scope,
                        required_effects=("read", "derive", "model")
                        if effect == "model"
                        else (effect,),
                        purpose=self.use_purpose if purpose is None else purpose,
                        audience=self.use_audience,
                    )
                )
            except ValueError as exc:
                raise SourceDeliveryRefusedError(str(exc)) from exc
            except (JournalError, LookupError, OSError) as exc:
                raise SourceDeliveryRefusedError(
                    "source_retirement_current_rights_unavailable"
                ) from exc
            fence = SourceDeliveryFence(deadline)
            fence.require_current_time()
            yield fence


@contextmanager
def share_output_memberships(
    request: HTTPConnection, fence: ExitStack, scope: AccessScope, *, required: bool
) -> Iterator[None]:
    """Serialize the creator and recipient with one current directory snapshot."""
    directory = getattr(request.app.state, "runtime_organization_authority", None)
    if not required or type(directory) is not OrganizationAuthorityLedger:
        yield
        return
    try:
        if directory.applies_to(scope.tenant_id, scope.cell_id):
            with directory.share_delivery_reads(fence):
                yield
        else:
            yield
    except (OrganizationAuthorityDenied, OrganizationAuthorityUnavailable) as exc:
        raise SourceDeliveryRefusedError("job_output_membership_unavailable") from exc


def _hold_output_jobs(
    request: HTTPConnection, stack: ExitStack, scope: AccessScope, job_ids: tuple[str, ...]
) -> tuple[tuple[tuple[str, str], ...], tuple[ArtifactRef, ...]]:
    """Return verified job receipts and the source roots to hold through delivery."""
    from ..container import resolve_control_service
    from .control_plane_store import ControlJobExecutionAdmissionError

    control = resolve_control_service(request)
    if control is None:
        raise SourceDeliveryRefusedError("job_output_owner_unavailable")
    receipts = []
    sources = []
    try:
        for job_id in job_ids:
            binding = stack.enter_context(control.hold_job_output(job_id, reader_scope=scope))
            if binding is not None:
                digest, source = binding
                receipts.append((job_id, digest))
                if source is not None:
                    sources.append(source)
    except (KeyError, ControlJobExecutionAdmissionError) as exc:
        raise SourceDeliveryRefusedError("job_output_owner_not_current") from exc
    return tuple(receipts), tuple(sources)


def prepare_job_status_delivery(request: Request, job_id: str, digest: str) -> None:
    """Reopen a protected status selection before any response body is emitted."""
    scope = require_access_scope(request)
    service = getattr(request.app.state, "source_retirement", None)
    if type(service) is not SourceRetirementService or not service.covers(scope):
        service = None
    marker = SourceDeliveryMarker(
        service=service,
        scope=scope,
        selected_refs=(),
        purpose=None,
        recipient_request=request,
        output_receipts=((job_id, digest),),
    )
    setattr(request.state, _SOURCE_EGRESS_STATE, marker)


@dataclass(frozen=True, slots=True)
class SourceDeliveryMarker:
    """Carry a verified request scope and exact artifact to the last-byte fence."""

    service: SourceRetirementService | None
    scope: AccessScope
    selected_refs: tuple[ArtifactRef, ...]
    purpose: str | None
    recipient_request: HTTPConnection | None = None
    output_receipts: tuple[tuple[str, str], ...] = ()
    currentness_checks: tuple[Callable[[], None], ...] = ()

    def admit_egress(self, stack: ExitStack) -> Callable[[], None]:
        """Acquire source rights and return their last-moment deadline check."""
        check_recipient = (
            hold_source_recipient(self.recipient_request, stack, self.scope)
            if self.recipient_request is not None
            else None
        )
        roots: tuple[ArtifactRef, ...] = ()
        if self.output_receipts:
            if self.recipient_request is None:
                raise SourceDeliveryRefusedError("job_output_reader_unavailable")
            current, roots = _hold_output_jobs(
                self.recipient_request,
                stack,
                self.scope,
                tuple(job for job, _ in self.output_receipts),
            )
            if current != self.output_receipts or (roots and self.service is None):
                raise SourceDeliveryRefusedError("job_output_binding_changed")
        fence = (
            stack.enter_context(
                self.service.hold_current_deliveries(
                    (*self.selected_refs, *roots), scope=self.scope, purpose=self.purpose
                )
            )
            if self.service is not None
            else None
        )

        def check_delivery() -> None:
            if check_recipient is not None:
                check_recipient()
            if fence is not None:
                fence.require_current_time()
            for check_currentness in self.currentness_checks:
                check_currentness()

        # Refuse before response headers commit, then keep checking across egress.
        check_delivery()
        return check_delivery


def hold_source_recipient(
    request: HTTPConnection, stack: ExitStack, scope: AccessScope
) -> Callable[[], None]:
    """Hold the authenticated recipient's current membership through source delivery."""
    claims = getattr(request.state, "user_claims", None)
    if type(claims) is not UserIdentityClaims or not scope.user_sub:
        raise SourceDeliveryRefusedError("private_source_recipient_expired")

    def check_recipient() -> None:
        if claims.is_expired:
            raise SourceDeliveryRefusedError("private_source_recipient_expired")

    check_recipient()
    directory = getattr(request.app.state, "runtime_organization_authority", None)
    if (
        type(directory) is OrganizationAuthorityLedger
        and scope.cell_id is not None
        and directory.applies_to(scope.tenant_id, scope.cell_id)
    ):
        admitted_member = getattr(request.state, "organization_membership", None)
        try:
            current_member = stack.enter_context(
                directory.hold_active_subject(scope.tenant_id, scope.cell_id, scope.user_sub)
            )
        except (OrganizationAuthorityDenied, OrganizationAuthorityUnavailable) as exc:
            raise SourceDeliveryRefusedError("private_source_use_denied") from exc
        if type(admitted_member) is not OrganizationMembership or admitted_member != current_member:
            raise SourceDeliveryRefusedError("private_source_recipient_changed")
    return check_recipient


def prepare_source_delivery(
    request: HTTPConnection,
    selected_ref: ArtifactRef,
    *,
    purpose: str | None = None,
    recheck_recipient: bool = False,
    review_audience: str | None = None,
    currentness_check: Callable[[], None] | None = None,
) -> SourceDeliveryMarker | None:
    """Admit selected lineage before loading content and enroll the final fence."""
    from ..container import resolve_runtime_api_context

    service = getattr(request.app.state, "source_retirement", None)
    scope = get_access_scope(request)
    reviewed_binding = selected_ref.kind == REVIEWED_SOURCE_BINDING_KIND
    if scope is None:
        if service is None and not recheck_recipient and not reviewed_binding:
            return None
        scope = require_access_scope(request)
    if service is not None and type(service) is not SourceRetirementService:
        raise forbidden(
            "Artifact source policy is unavailable", code="artifact_source_delivery_refused"
        )
    if service is not None and not service.covers(scope):
        service = None
    if reviewed_binding and service is None:
        raise forbidden(
            "The artifact's source policy is unavailable", code="artifact_source_delivery_refused"
        )
    context = resolve_runtime_api_context(request)
    receipts: tuple[tuple[str, str], ...] = ()
    roots: tuple[ArtifactRef, ...] = ()
    try:
        lineage = (selected_ref,)
        grants: set[str] = set()
        if review_audience is not None and service is None:
            raise SourceDeliveryRefusedError("review_lineage_unavailable")
        if service is not None:
            bindings, lineage = service._source_lineage(selected_ref, scope=scope)
            if review_audience is not None and (not lineage or lineage[0] != selected_ref):
                raise SourceDeliveryRefusedError("review_attachment_view_changed")
            grants = {item.grant_id for item in bindings}
        jobs = ()
        if context is not None and scope.cell_id and selected_ref.manifest_profile_sha256:
            jobs = context.run_index.output_job_ids(
                selected_ref,
                tenant_id=scope.tenant_id,
                cell_id=scope.cell_id,
                dependencies=lineage[1:],
            )
        with (
            ExitStack() as stack,
            share_output_memberships(request, stack, scope, required=bool(jobs)),
        ):
            if jobs:
                receipts, roots = _hold_output_jobs(request, stack, scope, jobs)
                recheck_recipient = recheck_recipient or bool(receipts)
            if service is None and not recheck_recipient:
                return None
            if recheck_recipient:
                hold_source_recipient(request, stack, scope)
            if roots and service is None:
                raise SourceDeliveryRefusedError("job_output_source_unavailable")
            if service is not None:
                for root in roots:
                    if root not in lineage:
                        grants.update(service.dependencies_for(root, scope=scope))
                if (
                    grants
                    and review_audience is not None
                    and review_audience != service.use_audience
                ):
                    raise SourceDeliveryRefusedError("review_source_audience_mismatch")
                stack.enter_context(
                    service._hold_grants(grants, scope=scope, effect="release", purpose=purpose)
                )
    except SourceDeliveryRefusedError as exc:
        raise forbidden(
            "The artifact's source no longer permits this read",
            code="artifact_source_delivery_refused",
        ) from exc
    previous = getattr(request.state, _SOURCE_EGRESS_STATE, None)
    refs: tuple[ArtifactRef, ...] = ()
    recipient_request = request if recheck_recipient else None
    currentness_checks: tuple[Callable[[], None], ...] = ()
    if type(previous) is SourceDeliveryMarker:
        if previous.purpose != purpose:
            raise forbidden(
                "Artifact source purpose cannot be combined",
                code="artifact_source_delivery_refused",
            )
        refs = previous.selected_refs
        receipts = tuple(dict.fromkeys((*previous.output_receipts, *receipts)))
        recipient_request = recipient_request or previous.recipient_request
        currentness_checks = previous.currentness_checks
    if currentness_check is not None and currentness_check not in currentness_checks:
        currentness_checks = (*currentness_checks, currentness_check)
    marker = SourceDeliveryMarker(
        service,
        scope,
        refs if selected_ref in refs else (*refs, selected_ref),
        purpose,
        recipient_request,
        receipts,
        currentness_checks,
    )
    setattr(request.state, _SOURCE_EGRESS_STATE, marker)
    return marker


def source_delivery_marked(request: Request) -> bool:
    """Return whether a currentness receipt governs normal HTTP cache behavior."""
    return type(getattr(request.state, _SOURCE_EGRESS_STATE, None)) is SourceDeliveryMarker
