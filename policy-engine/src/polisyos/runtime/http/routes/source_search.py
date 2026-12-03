"""Authenticated ingress for bounded open-source discovery."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from fastapi import APIRouter, Depends, Request, Response

from polisyos.runtime.http.authorization import (
    ResourceBindingSource,
    ResourceBindingSpec,
    require_action_permission,
)
from polisyos.runtime.http.container import resolve_control_service
from polisyos.runtime.http.dependencies import (
    RuntimeApiContext,
    ensure_request_id,
    get_runtime_api_context,
    require_access_scope,
)
from polisyos.runtime.http.errors import not_found
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.services.open_source_search import (
    DEFAULT_PUBLIC_SEARCH_FAMILIES,
    OpenSourceSearchRequest,
    OpenSourceSearchResponse,
    OpenSourceSearchService,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from polisyos.core.artifacts import CoreJSONArtifactStore
    from polisyos.core.contracts import CapabilityDiscoveryResponse
    from polisyos.core.security import AccessScope
    from polisyos.runtime.http.services.open_source_search import (
        OpenSourceCandidate,
        PublicSearchFamily,
        PublicSearchGrant,
    )


@dataclass(frozen=True, slots=True)
class SourceSearchProfile:
    """Install the public query grants and local catalog for explicit tenant cells."""

    scopes: frozenset[tuple[str, str]]
    public_grants: tuple[PublicSearchGrant, ...]
    lex_graph_path: Path | None = None
    source_lookup: Callable[[AccessScope, str], OpenSourceCandidate | None] | None = None
    enabled_external_families: tuple[PublicSearchFamily, ...] = DEFAULT_PUBLIC_SEARCH_FAMILIES

    def __post_init__(self) -> None:
        """Require explicit, canonical scope coordinates."""
        if not self.scopes or any(
            not tenant or tenant != tenant.strip() or not cell or cell != cell.strip()
            for tenant, cell in self.scopes
        ):
            raise ValueError("Source search requires explicit tenant and cell scopes.")


router = APIRouter(prefix="/api/v1/evidence", tags=["runtime-evidence"])
_CONTEXT = Depends(get_runtime_api_context)
_DISCOVER = require_action_permission(
    RuntimePermission.EVIDENCE_DISCOVER,
    ResourceBindingSpec(
        source=ResourceBindingSource.TENANT_COLLECTION,
        resource_kind="runtime.evidence.source_search",
    ),
)


def _catalog_lookup(
    request: Request,
) -> Callable[[str, str | None, int], CapabilityDiscoveryResponse] | None:
    control = resolve_control_service(request)
    if control is None:
        return None
    request_id = ensure_request_id(request)

    def lookup(query: str, jurisdiction: str | None, limit: int) -> CapabilityDiscoveryResponse:
        return control.search_data_catalog(
            metric_query=query, geography=jurisdiction, limit=limit, request_id=request_id
        )

    return lookup


@router.post(
    "/source-search",
    response_model=OpenSourceSearchResponse,
    operation_id="search_open_evidence_sources",
    dependencies=[Depends(_DISCOVER)],
)
async def search_open_evidence_sources(
    body: OpenSourceSearchRequest,
    request: Request,
    response: Response,
    ctx: RuntimeApiContext = _CONTEXT,
) -> OpenSourceSearchResponse:
    """Run eligible candidate searches and return the persisted coverage report."""
    scope = require_access_scope(request)
    profile = getattr(request.app.state, "runtime_source_search", None)
    if (
        type(profile) is not SourceSearchProfile
        or scope.cell_id is None
        or (scope.tenant_id, scope.cell_id) not in profile.scopes
    ):
        raise not_found("Open-source discovery is unavailable in this runtime scope.")
    response.headers["Cache-Control"] = "no-store"

    def source_lookup(source_id: str) -> OpenSourceCandidate | None:
        resolver = profile.source_lookup
        return resolver(scope, source_id) if resolver is not None else None

    service = OpenSourceSearchService(
        store=cast("CoreJSONArtifactStore", ctx.store),
        scope=scope,
        public_grants=profile.public_grants,
        lex_graph_path=profile.lex_graph_path,
        catalog_lookup=_catalog_lookup(request),
        source_lookup=source_lookup,
        enabled_external_families=profile.enabled_external_families,
    )
    return await service.search(body)
