"""Owner-resolved Data Forge migration graph behavior."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest

from polisyos.data_forge.kernel import DataForgeValidationError
from polisyos.data_forge.kernel.schemas.migrations import (
    SchemaMigrationPlan,
    SchemaMigrationRegistry,
)
from tools.ops_runners.migrations.contracts import (
    owner_route_for,
    resolve_owner_route_implementation,
    validate_migration_binding,
)
from tools.ops_runners.migrations.data_forge import PreparedGraphMigration, prepare_graph

PRODUCT_ROOT = Path(__file__).resolve().parents[3]


def _source() -> dict[str, Any]:
    return {
        "schema_id": "fixture.policy.record",
        "schema_version": "0.1.0",
        "nested": {"items": [1, 2]},
    }


def _increment_version(data: dict[str, Any]) -> dict[str, Any]:
    return {**data, "schema_version": "0.2.0", "nested": {"items": [1, 2, 3]}}


def _alternate_increment(data: dict[str, Any]) -> dict[str, Any]:
    return {**data, "schema_version": "0.2.0", "nested": {"items": [1, 2, 4]}}


def _finish_increment(data: dict[str, Any]) -> dict[str, Any]:
    return {**data, "schema_version": "0.3.0", "nested": {"items": [1, 2, 3, 4]}}


def _labelled_increment(label: str) -> Any:
    def migrate(data: dict[str, Any]) -> dict[str, Any]:
        return {**data, "schema_version": "0.2.0", "label": label}

    return migrate


def _registry(migration: Any = _increment_version) -> SchemaMigrationRegistry:
    registry = SchemaMigrationRegistry()
    registry.register(
        SchemaMigrationPlan(
            schema_id="fixture.policy.record",
            from_version="0.1.0",
            to_version="0.2.0",
            migration_id="fixture.upgrade",
        ),
        migration,
    )
    return registry


def test_owner_routes_bind_record_session_and_empty_data_forge_graph() -> None:
    record = owner_route_for("record_session", PRODUCT_ROOT)
    assert record.owner == record.version_owner == "team-fabric"
    assert record.implementation == (
        "polisyos.fabric.data_plane.record_session_migration.migrate_record_session_1_to_2"
    )
    assert record.version_source == "selected_manifest.artifact_schema.version"
    assert record.version_pairs == (("1.0", "2.0"),)
    assert resolve_owner_route_implementation(record).__name__ == "migrate_record_session_1_to_2"
    from polisyos.runtime.persistence.migration import RECORD_SESSION_RULE

    assert RECORD_SESSION_RULE.converter == record.implementation
    assert (RECORD_SESSION_RULE.source_version, RECORD_SESSION_RULE.target_version) == (
        record.version_pairs[0]
    )
    assert validate_migration_binding("record_session", PRODUCT_ROOT) == record
    with pytest.raises(ValueError, match="migration promotion gate is blocked"):
        validate_migration_binding("record_session", PRODUCT_ROOT, require_promotion_ready=True)
    helper = validate_migration_binding("dataset_manifest", PRODUCT_ROOT)
    assert helper.artifact == "dataset_manifest"

    graph = owner_route_for("data_forge_schema_graph", PRODUCT_ROOT)
    assert graph.owner == graph.version_owner == "team-data-forge"
    assert graph.version_source == "payload.schema_version"
    assert graph.default_registered_edges == ()
    assert resolve_owner_route_implementation(graph) is SchemaMigrationRegistry


def test_default_registry_fails_closed_without_mutating_input() -> None:
    source = _source()
    original = copy.deepcopy(source)
    with pytest.raises(DataForgeValidationError, match="no schema migration path registered"):
        prepare_graph(source, target_version="0.2.0")
    assert source == original


def test_explicit_instance_executes_only_its_validated_path_and_binds_code() -> None:
    source = _source()
    original = copy.deepcopy(source)
    result = prepare_graph(source, target_version="0.2.0", registry=_registry())

    assert isinstance(result, PreparedGraphMigration)
    assert result.source_version == "0.1.0"
    assert result.target_version == "0.2.0"
    assert result.output == {
        "schema_id": "fixture.policy.record",
        "schema_version": "0.2.0",
        "nested": {"items": [1, 2, 3]},
    }
    assert result.output is not source and result.output["nested"] is not source["nested"]
    assert len(result.steps) == 1
    assert result.steps[0].startswith("fixture.upgrade@fixture.policy.record:0.1.0->0.2.0#sha256:")
    assert len(result.steps[0].rsplit("#sha256:", 1)[1]) == 64
    assert source == original


def test_multiple_graph_steps_keep_owner_order_and_each_content_digest() -> None:
    registry = _registry()
    registry.register(
        SchemaMigrationPlan(
            schema_id="fixture.policy.record",
            from_version="0.2.0",
            to_version="0.3.0",
            migration_id="fixture.finish",
        ),
        _finish_increment,
    )
    result = prepare_graph(_source(), target_version="0.3.0", registry=registry)
    assert [step.split("@", 1)[0] for step in result.steps] == [
        "fixture.upgrade",
        "fixture.finish",
    ]
    assert all(len(step.rsplit("#sha256:", 1)[1]) == 64 for step in result.steps)
    assert result.output["schema_version"] == "0.3.0"


def test_callback_content_change_changes_the_versioned_step_digest() -> None:
    first = prepare_graph(_source(), target_version="0.2.0", registry=_registry())
    second = prepare_graph(
        _source(), target_version="0.2.0", registry=_registry(_alternate_increment)
    )
    assert first.steps[0].split("#sha256:", 1)[1] != second.steps[0].split("#sha256:", 1)[1]


def test_callback_closed_over_value_is_bound_to_the_step_digest() -> None:
    first = prepare_graph(
        _source(), target_version="0.2.0", registry=_registry(_labelled_increment("a"))
    )
    second = prepare_graph(
        _source(), target_version="0.2.0", registry=_registry(_labelled_increment("b"))
    )
    assert first.steps[0].split("#sha256:", 1)[1] != second.steps[0].split("#sha256:", 1)[1]


def test_callback_non_object_and_mutation_failure_leave_original_untouched() -> None:
    source = _source()
    original = copy.deepcopy(source)

    def invalid(data: dict[str, Any]) -> list[int]:
        data["nested"]["items"].append(99)
        return []

    registry = _registry(invalid)
    with pytest.raises(DataForgeValidationError, match="non-object"):
        prepare_graph(source, target_version="0.2.0", registry=registry)
    assert source == original


def test_plan_step_and_registry_lookup_must_match(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = _registry()
    changed = SchemaMigrationPlan(
        schema_id="fixture.policy.record",
        from_version="0.1.0",
        to_version="0.2.0",
        migration_id="fixture.changed",
    )
    monkeypatch.setattr(SchemaMigrationRegistry, "plan_path", lambda *_args, **_kwargs: (changed,))
    with pytest.raises(DataForgeValidationError, match="changed after planning"):
        prepare_graph(_source(), target_version="0.2.0", registry=registry)


def test_missing_edge_after_planning_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = _registry()

    def missing_edge(*_args: object, **_kwargs: object) -> Any:
        raise DataForgeValidationError("edge removed")

    monkeypatch.setattr(SchemaMigrationRegistry, "get", missing_edge)
    with pytest.raises(DataForgeValidationError, match="no longer registered"):
        prepare_graph(_source(), target_version="0.2.0", registry=registry)


def test_discontinuous_version_step_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = _registry()
    discontinuous = SchemaMigrationPlan(
        schema_id="fixture.policy.record",
        from_version="0.2.0",
        to_version="0.3.0",
        migration_id="fixture.upgrade",
    )
    monkeypatch.setattr(
        SchemaMigrationRegistry, "plan_path", lambda *_args, **_kwargs: (discontinuous,)
    )
    with pytest.raises(DataForgeValidationError, match="missing or changed step"):
        prepare_graph(_source(), target_version="0.3.0", registry=registry)


def test_callback_must_explicitly_emit_the_planned_target_version() -> None:
    source = _source()
    original = copy.deepcopy(source)

    def unstamped(data: dict[str, Any]) -> dict[str, Any]:
        return {**data, "nested": {"items": [3]}}

    with pytest.raises(DataForgeValidationError, match="output version"):
        prepare_graph(source, target_version="0.2.0", registry=_registry(unstamped))
    assert source == original


def test_plan_rejects_wrong_schema_or_discontinuous_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = _registry()
    wrong = SchemaMigrationPlan(
        schema_id="another.schema",
        from_version="0.1.0",
        to_version="0.2.0",
        migration_id="fixture.upgrade",
    )
    monkeypatch.setattr(SchemaMigrationRegistry, "plan_path", lambda *_args, **_kwargs: (wrong,))
    with pytest.raises(DataForgeValidationError, match="missing or changed step"):
        prepare_graph(_source(), target_version="0.2.0", registry=registry)


def test_invalid_root_and_untrusted_registry_are_refused() -> None:
    with pytest.raises(DataForgeValidationError, match="input must be an object"):
        prepare_graph([], target_version="0.2.0")  # type: ignore[arg-type]

    class ForeignRegistry(SchemaMigrationRegistry):
        pass

    with pytest.raises(DataForgeValidationError, match="exact owner registry type"):
        prepare_graph(_source(), target_version="0.2.0", registry=ForeignRegistry())


def test_same_version_returns_copy_without_inventing_a_step() -> None:
    source = _source()
    original = copy.deepcopy(source)
    result = prepare_graph(source, target_version="0.1.0")
    assert result.output == source and result.output is not source
    assert result.steps == ()
    assert result.source_version == result.target_version == "0.1.0"
    assert source == original
