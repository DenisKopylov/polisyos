"""Fabric ingestion runtime and provider dependencies."""

from __future__ import annotations

from typing import TYPE_CHECKING

import polisyos.fabric.ingestion.ingestion as _ingestion_module
from polisyos.fabric.evidence.evidence import (
    load_provenance_graph,
    verify_live_ingestion_evidence_profile,
)

from ._source_evidence_schema import load_source_evidence_bundle
from .ingestion import (
    ConnectorManifestSpec,
    DatasetFetchSpec,
    PreTransformFetchResultSink,
    RawFetchResultSink,
    run_connectors_ingestion,
)
from .ingestion import _build_connector_provenance_graph as build_connector_provenance_graph
from .ingestion import _canon_scalar as canonicalize_ingestion_scalar
from .ingestion_providers import (
    IngestionDependencies,
    build_filesystem_artifact_store,
    resolve_ingestion_dependencies,
)
from .source_collection import SourceCollection, SourceCollectionMember, load_source_collection
from .source_rights import SourceRightsJournal

if TYPE_CHECKING:
    from .partition_capture import (
        VerifiedPartitionCapture as VerifiedPartitionCapture,
    )
    from .partition_capture import (
        read_verified_partition_capture as read_verified_partition_capture,
    )
    from .partition_capture import (
        require_current_partition_capture as require_current_partition_capture,
    )

__all__ = [
    "ConnectorManifestSpec",
    "DatasetFetchSpec",
    "IngestionDependencies",
    "PreTransformFetchResultSink",
    "RawFetchResultSink",
    "SourceCollection",
    "SourceCollectionMember",
    "SourceRightsJournal",
    "VerifiedPartitionCapture",
    "build_connector_provenance_graph",
    "build_filesystem_artifact_store",
    "canonicalize_ingestion_scalar",
    "load_provenance_graph",
    "load_source_collection",
    "load_source_evidence_bundle",
    "read_verified_partition_capture",
    "require_current_partition_capture",
    "resolve_ingestion_dependencies",
    "run_connectors_ingestion",
    "verify_live_ingestion_evidence_profile",
]


def __getattr__(name: str) -> object:
    if name in {
        "VerifiedPartitionCapture",
        "read_verified_partition_capture",
        "require_current_partition_capture",
    }:
        from . import partition_capture

        value = getattr(partition_capture, name)
        globals()[name] = value
        return value
    value = getattr(_ingestion_module, name)
    globals()[name] = value
    return value
