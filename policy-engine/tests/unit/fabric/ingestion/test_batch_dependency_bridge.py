"""Cursor-aware batch execution keeps operation-owned ingestion metadata."""

from __future__ import annotations

from pathlib import Path

from polisyos.fabric.connectors import ConnectionConfig, ConnectorRegistry
from polisyos.fabric.data_plane.modes import _cursor_aware_dependencies
from polisyos.fabric.ingestion import IngestionDependencies
from polisyos.fabric.ingestion.ingestion_providers import (
    RESTIngestionAttemptBinding,
    resolve_ingestion_dependencies,
)
from polisyos.ir.connectors import VersionStrategy
from tests._helpers.source_progress import finite_source_reader


async def _authorize_attempt(
    _tenant_id: str,
    _cell_id: str,
    _health_check: bool,
    _request_digest: str,
    _attempt_id: str | None,
) -> None:
    return None


def test_cursor_aware_batch_view_preserves_operation_bindings_and_source_readers(
    tmp_path: Path,
) -> None:
    reader = finite_source_reader(
        tmp_path / "owner",
        connector_id="owner.finite_history",
        dataset_id="events",
        schema_id="owner.finite_history.events",
        snapshots=[("1", [{"event_id": "event-1", "source_version": "1"}])],
        event_fields=("event_id",),
        version_fields=("source_version",),
        version_strategy=VersionStrategy.REVISION,
    )
    scope_key = ("owner.finite_history", "events")
    binding = RESTIngestionAttemptBinding(
        config=ConnectionConfig(url="https://source.example/events"),
        data_authorizer=_authorize_attempt,
        health_authorizer=_authorize_attempt,
    )
    bindings = {scope_key: binding}
    dependencies: IngestionDependencies = resolve_ingestion_dependencies(
        registry=ConnectorRegistry(),
        source_progress_readers=(reader,),
        rest_attempt_bindings=bindings,
    )

    batch_view = _cursor_aware_dependencies(dependencies, {}, {})

    assert batch_view.source_progress_readers is dependencies.source_progress_readers
    assert batch_view.source_progress_readers == (reader,)
    assert batch_view.rest_attempt_bindings is bindings
    assert batch_view.rest_attempt_bindings[scope_key] is binding
