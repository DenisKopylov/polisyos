"""Apply current source rights at the use of persisted artifact lineage."""

from __future__ import annotations

from collections import defaultdict, deque
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from sqlite3 import Error as JournalError
from typing import TYPE_CHECKING, Literal, Protocol, cast

from polisyos.core.artifacts import (
    ArtifactID,
    ArtifactRef,
    artifact_manifest_profile_sha256,
    resolve_dependency_graph,
)

from ..dependencies import require_access_scope
from ..errors import forbidden

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from contextlib import AbstractContextManager

    from starlette.requests import Request

    from polisyos.core.artifacts import ArtifactManifest, FileSystemCAS
    from polisyos.core.security import AccessScope
    from polisyos.fabric import SourceUseRequest

    _View = tuple[str, str | None]


_SOURCE_EGRESS_STATE = "source_delivery"
_CONTRACTED_SOURCE_COMPONENTS = frozenset({"fabric.private_source", "fabric.holder_compute"})
_RequiredEffect = Literal["read", "model", "derive", "release"]


def _source_owned(manifest: ArtifactManifest) -> bool:
    return (
        manifest.producer is not None
        and manifest.producer.component in _CONTRACTED_SOURCE_COMPONENTS
    )


class SourceDeliveryRefusedError(RuntimeError):
    """The selected artifact cannot be released on current source rights."""


class _BoundSource(Protocol):
    @property
    def grant_id(self) -> str: ...


class _GrantExpiry(Protocol):
    @property
    def expires_at(self) -> datetime: ...


class _CurrentSourceHead(Protocol):
    @property
    def grant(self) -> _GrantExpiry: ...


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

    def dependencies_for(self, selected_ref: ArtifactRef, *, scope: AccessScope) -> tuple[str, ...]:
        """Recompute the source grants from selected CAS manifest inputs."""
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
        grants: set[str] = set()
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
            try:
                binding = self.rights.source_binding_for_ref(ref)
            except (JournalError, LookupError, OSError, ValueError) as exc:
                raise SourceDeliveryRefusedError(
                    "source_retirement_source_binding_unavailable"
                ) from exc
            if binding is not None:
                # The journal enrolled this exact view as the boundary of a governed
                # materialization. Its upstream copy can belong to the holder's CAS.
                grants.add(binding.grant_id)
                continue
            if _source_owned(node.manifest):
                raise SourceDeliveryRefusedError("source_retirement_expected_binding_missing")
            pending.extend(children[view])
        return tuple(sorted(grants))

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


@dataclass(frozen=True, slots=True)
class SourceDeliveryMarker:
    """Carry a verified request scope and exact artifact to the last-byte fence."""

    service: SourceRetirementService
    scope: AccessScope
    selected_refs: tuple[ArtifactRef, ...]
    purpose: str | None

    def admit_egress(self, stack: ExitStack) -> Callable[[], None]:
        """Acquire source rights and return their last-moment deadline check."""
        fence = stack.enter_context(
            self.service.hold_current_deliveries(
                self.selected_refs, scope=self.scope, purpose=self.purpose
            )
        )
        return fence.require_current_time


def prepare_source_delivery(
    request: Request, selected_ref: ArtifactRef, *, purpose: str | None = None
) -> SourceDeliveryMarker | None:
    """Admit selected lineage before loading content and enroll the final fence."""
    service = getattr(request.app.state, "source_retirement", None)
    if service is None:
        return None
    scope = require_access_scope(request)
    if type(service) is not SourceRetirementService:
        raise forbidden(
            "Artifact source policy is unavailable", code="artifact_source_delivery_refused"
        )
    if not service.covers(scope):
        return None
    try:
        with service.hold_current_delivery(selected_ref, scope=scope, purpose=purpose):
            pass
    except SourceDeliveryRefusedError as exc:
        raise forbidden(
            "The artifact's source no longer permits this read",
            code="artifact_source_delivery_refused",
        ) from exc
    previous = getattr(request.state, _SOURCE_EGRESS_STATE, None)
    refs = previous.selected_refs if type(previous) is SourceDeliveryMarker else ()
    if type(previous) is SourceDeliveryMarker and previous.purpose != purpose:
        raise forbidden(
            "Artifact source purpose cannot be combined", code="artifact_source_delivery_refused"
        )
    marker = SourceDeliveryMarker(
        service, scope, refs if selected_ref in refs else (*refs, selected_ref), purpose
    )
    setattr(request.state, _SOURCE_EGRESS_STATE, marker)
    return marker


def source_delivery_marked(request: Request) -> bool:
    """Return whether a currentness receipt governs normal HTTP cache behavior."""
    return type(getattr(request.state, _SOURCE_EGRESS_STATE, None)) is SourceDeliveryMarker
