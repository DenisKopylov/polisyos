from __future__ import annotations

import json
import sys
from dataclasses import fields
from datetime import UTC, datetime, tzinfo
from pathlib import Path

import pytest

from polisyos.core.contracts.provenance import (
    ActivityType as CoreActivityType,
)
from polisyos.core.contracts.provenance import (
    EntityType as CoreEntityType,
)
from polisyos.core.contracts.provenance import (
    ProvenanceActivity as CoreProvenanceActivity,
)
from polisyos.core.contracts.provenance import (
    ProvenanceCoreGraph as CoreProvenanceCoreGraph,
)
from polisyos.core.contracts.provenance import (
    ProvenanceEntity as CoreProvenanceEntity,
)
from polisyos.fabric.provenance.core import (
    ActivityType as FabricActivityType,
)
from polisyos.fabric.provenance.core import (
    EntityType as FabricEntityType,
)
from polisyos.fabric.provenance.core import (
    ProvenanceActivity as FabricProvenanceActivity,
)
from polisyos.fabric.provenance.core import (
    ProvenanceCoreGraph as FabricProvenanceCoreGraph,
)
from polisyos.fabric.provenance.core import (
    ProvenanceEntity as FabricProvenanceEntity,
)


def test_fabric_provenance_core_is_thin_reexport_of_core_contracts() -> None:
    assert FabricEntityType is CoreEntityType
    assert FabricActivityType is CoreActivityType
    assert FabricProvenanceEntity is CoreProvenanceEntity
    assert FabricProvenanceActivity is CoreProvenanceActivity
    assert FabricProvenanceCoreGraph is CoreProvenanceCoreGraph


def test_provenance_stable_id_is_preserved_via_fabric_compat_path() -> None:
    graph = FabricProvenanceCoreGraph(graph_id="shim-test")
    graph.add_entity(
        FabricProvenanceEntity(
            entity_id="source",
            entity_type=FabricEntityType.DATASET,
            label="Source",
            created_at=datetime(2026, 2, 9, 20, 0, 0),
        )
    )
    graph.add_activity(
        FabricProvenanceActivity(
            activity_id="ingest",
            activity_type=FabricActivityType.INGEST,
            label="Ingest",
            started_at=datetime(2026, 2, 9, 20, 0, 1),
            ended_at=datetime(2026, 2, 9, 20, 0, 2),
        )
    )
    graph.add_generation("source", "ingest")

    stable_id = graph.compute_stable_id()
    rebuilt = CoreProvenanceCoreGraph.from_dict(graph.to_dict())

    assert rebuilt.compute_stable_id() == stable_id
    assert rebuilt.to_dict()["stable_id"] == stable_id


def test_fabric_provenance_defaults_keep_full_utc_precision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.core.contracts import provenance

    expected = datetime(2026, 12, 2, 1, 2, 3, 456789, tzinfo=UTC)
    calls: list[tzinfo | None] = []

    class ControlledClock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            calls.append(tz)
            return expected

    with monkeypatch.context() as mutation:
        mutation.setattr(provenance, "datetime", ControlledClock)
        first = FabricProvenanceCoreGraph(graph_id="first")
        second = FabricProvenanceCoreGraph(graph_id="second")
        explicit = FabricProvenanceCoreGraph(graph_id="explicit", created_at=expected)
    assert calls == [UTC, UTC]
    assert first.created_at is second.created_at is explicit.created_at is expected
    assert first.to_dict()["created_at"] == "2026-12-02T01:02:03.456789+00:00"
    assert CoreProvenanceCoreGraph.from_dict(first.to_dict()).created_at == expected
    for name in ("entities", "activities", "agents", "edges", "metadata"):
        assert getattr(first, name) is not getattr(second, name)
    first.metadata["producer"] = "Fabric"
    assert second.metadata == {}


@pytest.mark.integration
def test_retained_fabric_provenance_uses_the_core_clock_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.core.contracts import provenance
    from polisyos.fabric.provenance import core, lineage
    from polisyos.runtime.quality import confidence_ledger as ledger

    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")

    host.handoff_if_ready()
    root = ledger._loaded_policy_engine_root()
    modules = (provenance, core, lineage)
    closure = tuple(
        (module.__name__, Path(module.__file__).relative_to(root).as_posix()) for module in modules
    )
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None
    capture = observed.capture
    for module, (name, relative) in zip(modules, closure, strict=True):
        assert observed.retains_repository_source(module, name, Path(relative))

    graph = provenance.ProvenanceCoreGraph
    export = graph.__name__
    assert lineage.ProvenanceCoreGraph is core.ProvenanceCoreGraph is graph
    timestamp = datetime(2026, 12, 2, 1, 2, 3, 456789, tzinfo=UTC)
    tracker = lineage.FabricLineageTracker("retained-provenance", created_at=timestamp)
    assert type(tracker.graph) is graph and tracker.graph.created_at is timestamp
    for consumer, provider in ((core, provenance), (lineage, core)):
        [event] = [
            item
            for item in observed.events[(consumer.__name__, provider.__name__)]
            if item.caller_code is capture.completed(consumer.__name__).code
            and export in item.requested_exports
        ]
        capture.assert_import_binding(event, importer_attribute=export, provider_export=export)

    clock = next(item for item in fields(graph) if item.name == "created_at")
    assert clock.default_factory is provenance._utc_now
    assert capture.completed_binding(provenance.__name__, "_utc_now") is clock.default_factory

    def project() -> tuple[str, tuple[tuple[str, str], ...]]:
        return ledger._source_facade_runtime_projection(
            root, closure, n5_recorded_optional_imports=observed
        )

    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        first = project()
        rows = json.loads(first[0])["bindings"]
        assert {
            importer["module"]
            for row in rows
            if row["provider"] == provenance.__name__
            and row["attribute"] == export
            and row["selected"] == "true"
            for importer in row["importers"]
        } == {core.__name__, lineage.__name__}
        refusal = r"decorated direct source binding is unresolved: .*\.ProvenanceCoreGraph"
        with monkeypatch.context() as mutation:
            mutation.delitem(observed.events, (provenance.__name__, "datetime"))
            with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                project()
        with monkeypatch.context() as mutation:
            mutation.delattr(provenance, "UTC")
            with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                project()
        with monkeypatch.context() as mutation:
            mutation.setattr(clock, "default_factory", dict)
            with pytest.raises(ledger.ConfidenceLedgerError, match=refusal):
                project()
        assert project() == first
        analysis.assert_sources_unchanged()
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)
