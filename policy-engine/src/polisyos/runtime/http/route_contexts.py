"""Inspect the effective routes shared by FastAPI dispatch and OpenAPI."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, cast

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from starlette.routing import Match
    from starlette.types import Scope

try:
    from fastapi import routing
except ModuleNotFoundError:  # pragma: no cover - optional runtime dependency
    routing = None


class RouteDependencyNode(Protocol):
    """The dependency graph attributes used by structural route checks."""

    @property
    def call(self) -> object: ...

    @property
    def dependencies(self) -> Sequence[RouteDependencyNode]: ...


class _MatchableRoute(Protocol):
    def matches(self, scope: Scope) -> tuple[Match, Scope]: ...


class RuntimeAPIRoute(_MatchableRoute, Protocol):
    """The effective route attributes consumed by the HTTP authority boundary."""

    @property
    def dependant(self) -> RouteDependencyNode: ...

    @property
    def methods(self) -> set[str]: ...

    @property
    def path(self) -> str: ...

    @property
    def path_format(self) -> str: ...

    @property
    def name(self) -> str: ...

    @property
    def include_in_schema(self) -> bool: ...


def iter_runtime_route_contexts(
    routes: Sequence[object],
) -> Iterator[tuple[_MatchableRoute, RuntimeAPIRoute | None]]:
    """Yield matchers and their API route contexts in framework order.

    The effective context carries inherited prefixes and dependencies. Older
    FastAPI versions flatten those into the registered routes at inclusion.
    """
    if routing is None:
        raise RuntimeError("runtime route inspection requires FastAPI")
    iter_contexts = getattr(routing, "iter_route_contexts", None)
    if iter_contexts is None:
        for route in routes:
            api_route = (
                cast("RuntimeAPIRoute", route) if isinstance(route, routing.APIRoute) else None
            )
            yield cast("_MatchableRoute", route), api_route
        return
    for context in iter_contexts(routes):
        api_route = (
            cast("RuntimeAPIRoute", context)
            if isinstance(context.original_route, routing.APIRoute)
            else None
        )
        yield cast("_MatchableRoute", context), api_route


def iter_runtime_api_routes(routes: Sequence[object]) -> Iterator[RuntimeAPIRoute]:
    """Yield each effective API registration, including those hidden from OpenAPI."""
    for _, api_route in iter_runtime_route_contexts(routes):
        if api_route is not None:
            yield api_route
