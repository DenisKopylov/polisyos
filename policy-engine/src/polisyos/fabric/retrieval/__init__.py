"""Hybrid retrieval package."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

from .executor import ExecutePlanResult, FetchExecutor
from .explore_lane import ExploreLaneDiscoverResult, ExploreLaneDiscovery, ExploreLaneLimits
from .providers import RetrievalProviders, resolve_retrieval_providers
from .service import (
    DiscoverOutcome,
    ExecuteOutcome,
    FetchCaptureArtifactReferenceView,
    FetchCaptureLocatorView,
    FetchCaptureMetricView,
    FetchCapturePostflightView,
    FetchCapturePreflightView,
    ResolveOutcome,
    RetrievalService,
)

if TYPE_CHECKING:
    from .custody import (
        CapturedFabricFetch,
        FabricFetchCustodyError,
        persist_captured_schema_contract,
        read_captured_fetch,
        read_captured_schema_contract,
    )

__all__ = [
    "CapturedFabricFetch",
    "DiscoverOutcome",
    "ExecuteOutcome",
    "ExecutePlanResult",
    "ExploreLaneDiscoverResult",
    "ExploreLaneDiscovery",
    "ExploreLaneLimits",
    "FabricFetchCustodyError",
    "FetchCaptureArtifactReferenceView",
    "FetchCaptureLocatorView",
    "FetchCaptureMetricView",
    "FetchCapturePostflightView",
    "FetchCapturePreflightView",
    "FetchExecutor",
    "ResolveOutcome",
    "RetrievalProviders",
    "RetrievalService",
    "persist_captured_schema_contract",
    "read_captured_fetch",
    "read_captured_schema_contract",
    "resolve_retrieval_providers",
]

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "CapturedFabricFetch": ("polisyos.fabric.retrieval.custody", "CapturedFabricFetch"),
    "FabricFetchCustodyError": (
        "polisyos.fabric.retrieval.custody",
        "FabricFetchCustodyError",
    ),
    "persist_captured_schema_contract": (
        "polisyos.fabric.retrieval.custody",
        "persist_captured_schema_contract",
    ),
    "read_captured_fetch": ("polisyos.fabric.retrieval.custody", "read_captured_fetch"),
    "read_captured_schema_contract": (
        "polisyos.fabric.retrieval.custody",
        "read_captured_schema_contract",
    ),
}


def __getattr__(name: str) -> object:
    """Resolve a retained custody export on first use."""
    if name not in _LAZY_EXPORTS:
        raise AttributeError(name)
    module_name, attribute_name = _LAZY_EXPORTS[name]
    module = importlib.import_module(module_name)
    value = getattr(module, attribute_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    """Include public custody exports in facade introspection."""
    return sorted(set(globals()) | set(__all__))
