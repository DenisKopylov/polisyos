"""Fabric ingestion runtime and provider dependencies."""

from __future__ import annotations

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
from .ingestion import _parse_optional_datetime as parse_optional_datetime
from .ingestion_providers import (
    IngestionDependencies,
    IngestionStoreBindingError,
    RESTIngestionAttemptBinding,
    build_filesystem_artifact_store,
    resolve_ingestion_dependencies,
)
from .source_collection import SourceCollection, SourceCollectionMember, load_source_collection
from .source_rights import SourceRightsJournal

__all__ = [
    "ConnectorManifestSpec",
    "DatasetFetchSpec",
    "IngestionDependencies",
    "IngestionStoreBindingError",
    "PreTransformFetchResultSink",
    "RESTIngestionAttemptBinding",
    "RawFetchResultSink",
    "SourceCollection",
    "SourceCollectionMember",
    "SourceRightsJournal",
    "build_connector_provenance_graph",
    "build_filesystem_artifact_store",
    "canonicalize_ingestion_scalar",
    "load_provenance_graph",
    "load_source_collection",
    "load_source_evidence_bundle",
    "parse_optional_datetime",
    "resolve_ingestion_dependencies",
    "run_connectors_ingestion",
    "verify_live_ingestion_evidence_profile",
]


def __getattr__(name: str) -> object:
    value = getattr(_ingestion_module, name)
    globals()[name] = value
    return value
