"""Behavioral tests for the operationally selected migration route."""

from __future__ import annotations

import concurrent.futures
import json
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from tools.ops_runners.migrations import contracts, migrate

pytestmark = pytest.mark.unit
PRODUCT_ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize("artifact", ["policy_ir", "dataset_manifest", "run_manifest"])
def test_cli_executes_contract_selected_callable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, artifact: str
) -> None:
    """The executable route follows a changed binding, including its selected arguments."""
    from polisyos.fabric.identity import migrations as fabric_migrations
    from polisyos.ir import migrations as ir_migrations
    from polisyos.runtime import manifest_migrations

    modules = {
        "policy_ir": ir_migrations,
        "dataset_manifest": fabric_migrations,
        "run_manifest": manifest_migrations,
    }
    module = modules[artifact]
    calls: list[tuple[dict[str, object], tuple[object, ...], dict[str, object]]] = []

    def selected(data: dict[str, object], *args: object, **kwargs: object) -> dict[str, object]:
        calls.append((dict(data), args, kwargs))
        return {**data, "selected_route": artifact}

    monkeypatch.setattr(module, "e02_selected_test_callable", selected, raising=False)
    original_load = contracts.load_contract

    def changed_contract(root: Path | None = None) -> dict[str, Any]:
        value = original_load(root)
        for item in value["helper_binding"]:
            if item["artifact"] == artifact:
                item["implementation"] = f"{module.__name__}.e02_selected_test_callable"
        return value

    monkeypatch.setattr(contracts, "load_contract", changed_contract)
    input_path, output_path = tmp_path / "source.json", tmp_path / "result.json"
    payload = (
        {"schema_version": "1.0", "value": "input"}
        if artifact == "policy_ir"
        else {"schema_version": "0.9", "value": "input"}
        if artifact == "dataset_manifest"
        else {"artifacts": []}
    )
    input_path.write_text(json.dumps(payload))
    assert migrate.main([artifact, str(input_path), str(output_path)]) == 0
    result = json.loads(output_path.read_text())
    assert result["selected_route"] == artifact
    assert len(calls) == 1
    if artifact == "run_manifest":
        assert calls[0][2]["manifest_path"] == input_path
    if artifact == "dataset_manifest":
        assert result["schema_version"] == "1.0"


def test_dataset_cli_uses_contract_fabric_owner_without_common_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real contract-selected Fabric converter works with no global Common edge."""
    from polisyos.common.migrations import base as common_migrations
    from polisyos.common.migrations import migrate_artifact

    monkeypatch.setattr(common_migrations, "_MIGRATIONS", {})
    payload = {"schema_version": "0.9", "datasetName": "baseline", "rawHash": "sha256:abc"}
    with pytest.raises(ValueError, match="No migrator"):
        migrate_artifact(payload, "dataset_manifest", "1.0")

    input_path, output_path = tmp_path / "legacy.json", tmp_path / "current.json"
    input_path.write_text(json.dumps(payload))
    assert migrate.main(["dataset_manifest", str(input_path), str(output_path)]) == 0
    assert json.loads(output_path.read_text()) == {
        "schema_version": "1.0",
        "dataset_name": "baseline",
        "raw_hash": "sha256:abc",
    }
    assert "dataset_manifest" not in common_migrations._MIGRATIONS


@pytest.mark.parametrize(
    "implementation",
    [
        "no.such.module.migrate",
        "polisyos.fabric.identity.migrations.absent_converter",
        "polisyos.fabric.identity.migrations.MANIFEST_CURRENT_VERSION",
        "not-a-qualified-path",
    ],
)
def test_broken_implementation_fails_before_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, implementation: str
) -> None:
    """A missing, invalid or non-callable selected binding cannot write an output."""
    original_load = contracts.load_contract

    def changed_contract(root: Path | None = None) -> dict[str, Any]:
        value = original_load(root)
        for item in value["helper_binding"]:
            if item["artifact"] == "dataset_manifest":
                item["implementation"] = implementation
        return value

    monkeypatch.setattr(contracts, "load_contract", changed_contract)
    source, output = tmp_path / "input.json", tmp_path / "output.json"
    source.write_text('{"schema_version":"0.9"}')
    output.write_text("old output\n")
    with pytest.raises(ValueError, match="implementation"):
        migrate.main(["dataset_manifest", str(source), str(output)])
    assert output.read_text() == "old output\n"


def test_concurrent_dataset_commands_keep_own_selected_converter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Concurrent commands consume their own selected edge, without changing the registry."""
    from polisyos.common.migrations import base as common_migrations
    from polisyos.common.migrations import migrate_artifact, register_migration
    from polisyos.fabric.identity import migrations as fabric_migrations

    selected_thread = threading.local()
    barrier = threading.Barrier(2, timeout=10)
    original_load = contracts.load_contract
    original_migrate = migrate.migrate_common_artifact

    def converter_a(data: dict[str, object]) -> dict[str, object]:
        return {**data, "selected_route": "A"}

    def converter_b(data: dict[str, object]) -> dict[str, object]:
        return {**data, "selected_route": "B"}

    def registry_converter(data: dict[str, object]) -> dict[str, object]:
        return {**data, "selected_route": "registry"}

    monkeypatch.setattr(fabric_migrations, "e02_test_a", converter_a, raising=False)
    monkeypatch.setattr(fabric_migrations, "e02_test_b", converter_b, raising=False)

    def selected_contract(root: Path | None = None) -> dict[str, Any]:
        value = original_load(root)
        for item in value["helper_binding"]:
            if item["artifact"] == "dataset_manifest":
                item["implementation"] = (
                    f"polisyos.fabric.identity.migrations.e02_test_{selected_thread.name}"
                )
        return value

    def interleaved(*args: Any, **kwargs: Any) -> dict[str, object]:
        barrier.wait()
        return original_migrate(*args, **kwargs)

    monkeypatch.setattr(contracts, "load_contract", selected_contract)
    monkeypatch.setattr(migrate, "migrate_common_artifact", interleaved)
    isolated_registry = {key: dict(edges) for key, edges in common_migrations._MIGRATIONS.items()}
    monkeypatch.setattr(common_migrations, "_MIGRATIONS", isolated_registry)
    register_migration("dataset_manifest", "0.9", "1.0")(registry_converter)

    def run(label: str) -> dict[str, object]:
        selected_thread.name = label
        source, output = tmp_path / f"{label}-in.json", tmp_path / f"{label}-out.json"
        source.write_text('{"schema_version":"0.9"}')
        assert migrate.main(["dataset_manifest", str(source), str(output)]) == 0
        return json.loads(output.read_text())

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        first, second = executor.submit(run, "a"), executor.submit(run, "b")
        assert first.result()["selected_route"] == "A"
        assert second.result()["selected_route"] == "B"
    assert (
        migrate_artifact({"schema_version": "0.9"}, "dataset_manifest", "1.0")["selected_route"]
        == "registry"
    )


def test_installed_layout_resolves_contract_without_adding_checkout_imports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Installed modules may use checkout contracts without importing checkout code."""
    installed_file = (
        tmp_path / "site-packages" / "tools" / "ops_runners" / "migrations" / "migrate.py"
    )
    monkeypatch.chdir(PRODUCT_ROOT)
    paths_before = list(sys.path)
    root, source = migrate._resolve_migration_roots(installed_file)
    assert (root, source) == (PRODUCT_ROOT, PRODUCT_ROOT / "src")
    assert sys.path == paths_before
    monkeypatch.setattr(contracts, "__file__", installed_file.with_name("contracts.py"))
    binding = contracts.validate_helper_binding("dataset_manifest")
    assert binding.implementation.endswith("migrate_manifest_0_9_to_1_0")
    assert sys.path == paths_before


def test_unanchored_or_malformed_workspace_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fake sentinel layout or outside CWD does not silently become a workspace."""
    monkeypatch.setattr(contracts, "__file__", tmp_path / "site-packages" / "contracts.py")
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValueError, match="workspace"):
        contracts.validate_helper_binding("dataset_manifest")
    (tmp_path / "pyproject.toml").mkdir()
    (tmp_path / "tools").mkdir()
    (tmp_path / "src").mkdir()
    with pytest.raises(ValueError, match="workspace"):
        contracts.validate_helper_binding("dataset_manifest", tmp_path)


@pytest.mark.parametrize("duplicate", ["helper_binding", "migration_class"])
def test_ambiguous_contract_refuses_before_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, duplicate: str
) -> None:
    """A duplicated selected binding or class cannot be resolved by list order."""
    original_load = contracts.load_contract

    def changed_contract(root: Path | None = None) -> dict[str, Any]:
        value = original_load(root)
        key = "artifact" if duplicate == "helper_binding" else "id"
        wanted = "dataset_manifest" if duplicate == "helper_binding" else "api_schemas"
        item = next(item for item in value[duplicate] if item[key] == wanted)
        value[duplicate].append(dict(item))
        return value

    monkeypatch.setattr(contracts, "load_contract", changed_contract)
    source, output = tmp_path / "input.json", tmp_path / "output.json"
    source.write_text('{"schema_version":"0.9"}')
    output.write_text("old output\n")
    with pytest.raises(ValueError, match="exactly one"):
        migrate.main(["dataset_manifest", str(source), str(output)])
    assert output.read_text() == "old output\n"


def test_contract_target_cannot_escape_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Matching out-of-workspace target and contract paths do not admit a helper."""
    original_load = contracts.load_contract
    external = str(tmp_path.resolve())

    def changed_contract(root: Path | None = None) -> dict[str, Any]:
        value = original_load(root)
        for item in value["helper_binding"]:
            if item["artifact"] == "dataset_manifest":
                item["contract_path"] = external
        for item in value["migration_class"]:
            if item["id"] == "api_schemas":
                item["target_path"] = external
        return value

    monkeypatch.setattr(contracts, "load_contract", changed_contract)
    source, output = tmp_path / "input.json", tmp_path / "output.json"
    source.write_text('{"schema_version":"0.9"}')
    output.write_text("old output\n")
    with pytest.raises(ValueError, match="escapes"):
        migrate.main(["dataset_manifest", str(source), str(output)])
    assert output.read_text() == "old output\n"


def test_binding_and_class_use_same_contract_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A concurrent contract change cannot join a binding from another read."""
    original_load = contracts.load_contract
    reads = 0

    def single_read(root: Path | None = None) -> dict[str, Any]:
        nonlocal reads
        reads += 1
        if reads > 1:
            raise AssertionError("migration contract was read twice")
        return original_load(root)

    monkeypatch.setattr(contracts, "load_contract", single_read)
    source, output = tmp_path / "input.json", tmp_path / "output.json"
    source.write_text('{"schema_version":"0.9","datasetName":"baseline"}')
    assert migrate.main(["dataset_manifest", str(source), str(output)]) == 0
    assert json.loads(output.read_text())["dataset_name"] == "baseline"
    assert reads == 1


def test_source_contract_root_does_not_depend_on_current_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An anchored source runner selects its own workspace when called elsewhere."""
    monkeypatch.chdir(tmp_path)
    assert contracts.resolve_contract_root() == PRODUCT_ROOT
    assert contracts.validate_helper_binding("dataset_manifest").artifact == "dataset_manifest"


@pytest.mark.parametrize("artifact", ["policy_ir", "dataset_manifest", "run_manifest"])
def test_selected_converter_non_object_cannot_replace_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, artifact: str
) -> None:
    """Selected converters must return an object before output is published."""
    from polisyos.fabric.identity import migrations as fabric_migrations
    from polisyos.ir import migrations as ir_migrations
    from polisyos.runtime import manifest_migrations

    modules = {
        "policy_ir": ir_migrations,
        "dataset_manifest": fabric_migrations,
        "run_manifest": manifest_migrations,
    }
    module = modules[artifact]

    def invalid_output(*_args: object, **_kwargs: object) -> list[object]:
        return []

    monkeypatch.setattr(module, "e02_invalid_output", invalid_output, raising=False)
    original_load = contracts.load_contract

    def changed_contract(root: Path | None = None) -> dict[str, Any]:
        value = original_load(root)
        for item in value["helper_binding"]:
            if item["artifact"] == artifact:
                item["implementation"] = f"{module.__name__}.e02_invalid_output"
        return value

    monkeypatch.setattr(contracts, "load_contract", changed_contract)
    source, output = tmp_path / "input.json", tmp_path / "output.json"
    source.write_text(json.dumps({"schema_version": "1.0" if artifact == "policy_ir" else "0.9"}))
    output.write_text("old output\n")
    with pytest.raises((ValueError, TypeError), match=r"dict|object"):
        migrate.main([artifact, str(source), str(output)])
    assert output.read_text() == "old output\n"


def test_contract_covers_planes_and_keeps_promotion_fail_closed() -> None:
    """Single-version policy is executable while unverified release evidence blocks promotion."""
    contract = contracts.load_contract(PRODUCT_ROOT)
    policy = contract["migration_contracts"]
    assert policy["runtime_version_policy"] == "single_published_version"
    assert policy["runtime_draft_policy"] == "reject"
    assert policy["runtime_published_legacy_policy"] == (
        "offline_forward_migrator_before_runtime_update"
    )
    assert "baseline_checks" in policy
    assert "required_operator_docs" in policy
    assert "promotion_evidence" not in policy
    classes = {item["id"]: item for item in contract["migration_class"]}
    assert set(classes) == {"db", "runtime_state", "api_schemas", "ir"}
    assert all(item["runtime_policy"] == "published_current_only" for item in classes.values())
    assert all(item["draft_policy"] == "offline_forward_migrator_only" for item in classes.values())
    assert all(
        item["legacy_policy"] == "forward_migrator_before_runtime_update"
        for item in classes.values()
    )
    bindings = {item["artifact"]: item for item in contract["helper_binding"]}
    assert bindings["policy_ir"]["owner"] == bindings["policy_ir"]["version_owner"] == "team-ir"
    assert bindings["dataset_manifest"]["owner"] == "team-fabric"
    assert bindings["run_manifest"]["route_kind"] == "path_only"
    assert bindings["duckdb_to_postgresql"]["route_kind"] == "database_copy"
    assert bindings["duckdb_to_postgresql"]["sequence_role"] == "prerequisite_only"
    assert bindings["duckdb_to_postgresql"]["sequence_ref"] == "forward_sequence"

    decision = contracts.evaluate_promotion_gate(contract)
    assert decision.status == "blocked"
    assert any("content_bound_receipt" in item for item in decision.blockers)
    with pytest.raises(ValueError, match="migration promotion gate is blocked"):
        contracts.validate_helper_binding("dataset_manifest", require_promotion_ready=True)


def test_versioned_route_decision_distinguishes_full_partial_incompatible_and_ambiguous() -> None:
    """The dispatcher selects only one declared source/target pair."""
    from dataclasses import replace

    binding = contracts.validate_helper_binding("dataset_manifest", PRODUCT_ROOT)
    full = contracts.decide_versioned_route(binding, {"schema_version": "0.9"})
    assert (full.status, full.source_version, full.target_version) == ("full", "0.9", "1.0")
    partial = contracts.decide_versioned_route(binding, {"dataset_name": "sample"})
    assert partial.status == "partial"
    incompatible = contracts.decide_versioned_route(binding, {"schema_version": "0.8"})
    assert incompatible.status == "incompatible"
    ambiguous_binding = replace(binding, version_pairs=(*binding.version_pairs, ("0.9", "1.1")))
    ambiguous = contracts.decide_versioned_route(ambiguous_binding, {"schema_version": "0.9"})
    assert ambiguous.status == "ambiguous"


@pytest.mark.parametrize(
    ("payload", "state", "source_label"),
    [
        ({"schema_version": "0.8"}, "incompatible", "'0.8'"),
        ({"dataset_name": "unversioned"}, "partial", "'<missing>'"),
    ],
)
def test_unroutable_draft_fails_before_import_or_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    payload: dict[str, object],
    state: str,
    source_label: str,
) -> None:
    """Parseable but unregistered drafts are refused before converter import and output."""
    monkeypatch.setattr(
        migrate,
        "resolve_helper_implementation",
        lambda _binding: pytest.fail("unsupported input must fail before importing its converter"),
    )
    source, output = tmp_path / "input.json", tmp_path / "output.json"
    source.write_text(json.dumps(payload))
    output.write_text("old output\n")
    with pytest.raises(
        ValueError,
        match=rf"dataset_manifest migration {state}: source version {source_label} -> target version '1.0'",
    ):
        migrate.main(["dataset_manifest", str(source), str(output)])
    assert output.read_text() == "old output\n"


def test_unregistered_target_fails_before_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A caller cannot select a target absent from the owner-bound pair table."""
    monkeypatch.setattr(
        migrate,
        "resolve_helper_implementation",
        lambda _binding: pytest.fail("unsupported target must fail before importing its converter"),
    )
    source, output = tmp_path / "input.json", tmp_path / "output.json"
    source.write_text('{"schema_version":"0.9"}')
    output.write_text("old output\n")
    with pytest.raises(
        ValueError,
        match=r"dataset_manifest migration incompatible: source version '0.9' -> target version '1.1'",
    ):
        migrate.main(["dataset_manifest", str(source), str(output), "--to", "1.1"])
    assert output.read_text() == "old output\n"


def test_converter_cannot_publish_wrong_target_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A callable that returns the wrong target version cannot replace an existing output."""
    from polisyos.ir import migrations as ir_migrations

    monkeypatch.setattr(
        ir_migrations,
        "migrate_policy_ir",
        lambda _data, _target: {"schema_version": "0.9"},
    )
    source, output = tmp_path / "input.json", tmp_path / "output.json"
    source.write_text('{"schema_version":"1.0"}')
    output.write_text("old output\n")
    with pytest.raises(
        ValueError,
        match=r"policy_ir migration incompatible: source version '1.0' -> target version '1.0'",
    ):
        migrate.main(["policy_ir", str(source), str(output)])
    assert output.read_text() == "old output\n"


def test_run_manifest_rejects_target_version_before_import_or_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Path-only manifests cannot accept an invented schema target."""
    monkeypatch.setattr(
        migrate,
        "resolve_helper_implementation",
        lambda _binding: pytest.fail("path-only --to must fail before importing its converter"),
    )
    source, output = tmp_path / "input.json", tmp_path / "output.json"
    source.write_text('{"artifacts":[]}')
    output.write_text("old output\n")
    with pytest.raises(
        ValueError,
        match=r"run_manifest migration incompatible: source version <path-only> -> target version '2.0'",
    ):
        migrate.main(["run_manifest", str(source), str(output), "--to", "2.0"])
    assert output.read_text() == "old output\n"


def test_database_runner_identity_is_checked_before_database_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A redirected database binding fails before the DB runner opens any connection."""
    from tools.ops_runners.migrations import migrate_duckdb_to_pg

    original_load = contracts.load_contract

    def changed_contract(root: Path | None = None) -> dict[str, Any]:
        value = original_load(root)
        for item in value["helper_binding"]:
            if item["artifact"] == "duckdb_to_postgresql":
                item["implementation"] = "tools.ops_runners.migrations.other_runner"
        return value

    monkeypatch.setattr(contracts, "load_contract", changed_contract)
    monkeypatch.setattr(
        migrate_duckdb_to_pg.duckdb,
        "connect",
        lambda *_args, **_kwargs: pytest.fail("identity failure must precede DB connect"),
    )
    with pytest.raises(ValueError, match="expected runner identity"):
        migrate_duckdb_to_pg.main(
            [
                "--duckdb-path",
                "/missing/source.duckdb",
                "--pg-dsn",
                "postgresql://unused",
                "--tenant-id",
                "11111111-1111-1111-1111-111111111111",
                "--dry-run",
            ]
        )


def test_dataset_manifest_partial_draft_conversion_remains_format_only(
    tmp_path: Path,
) -> None:
    """A one-sided partial 0.9 profile converts without fabricating admission fields."""
    source, output = tmp_path / "input.json", tmp_path / "output.json"
    payload = {"schema_version": "0.9", "datasetName": "source-name"}
    source.write_text(json.dumps(payload))
    assert migrate.main(["dataset_manifest", str(source), str(output)]) == 0
    converted = json.loads(output.read_text())
    assert converted == {"schema_version": "1.0", "dataset_name": "source-name"}
    assert "raw_hash" not in converted
    assert "created_at" not in converted


def test_dataset_manifest_current_identity_rejects_draft_aliases_before_output(
    tmp_path: Path,
) -> None:
    """An artifact labeled current cannot smuggle old draft spellings through a no-op route."""
    source, output = tmp_path / "input.json", tmp_path / "output.json"
    source.write_text(
        '{"schema_version":"1.0","dataset_name":"canonical",'
        '"datasetName":"draft","raw_hash":"sha256:1","rawHash":"sha256:2"}'
    )
    output.write_text("old output\n")
    with pytest.raises(ValueError, match="current-version identity contains draft aliases"):
        migrate.main(["dataset_manifest", str(source), str(output)])
    assert output.read_text() == "old output\n"


def test_dataset_manifest_canonical_identity_noop_is_preserved(tmp_path: Path) -> None:
    """A clean current identity follows the exact 1.0-to-1.0 no-op route."""
    source, output = tmp_path / "input.json", tmp_path / "output.json"
    payload = {"schema_version": "1.0", "dataset_name": "canonical", "raw_hash": "sha256:1"}
    source.write_text(json.dumps(payload))
    assert migrate.main(["dataset_manifest", str(source), str(output)]) == 0
    assert json.loads(output.read_text()) == payload


def test_registered_dataset_source_field_must_match_actual_owner_field(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A misleading version field cannot redirect a Fabric owner route."""
    original_load = contracts.load_contract

    def changed_contract(root: Path | None = None) -> dict[str, Any]:
        value = original_load(root)
        for item in value["helper_binding"]:
            if item["artifact"] == "dataset_manifest":
                item["source_version_field"] = "manifest_version"
        return value

    monkeypatch.setattr(contracts, "load_contract", changed_contract)
    monkeypatch.setattr(
        migrate,
        "resolve_helper_implementation",
        lambda _binding: pytest.fail("misregistered field must fail before converter import"),
    )
    source, output = tmp_path / "input.json", tmp_path / "output.json"
    source.write_text('{"schema_version":"0.8","manifest_version":"0.9"}')
    output.write_text("old output\n")
    with pytest.raises(ValueError, match="source field 'manifest_version' disagrees"):
        migrate.main(["dataset_manifest", str(source), str(output)])
    assert output.read_text() == "old output\n"


def test_json_duplicate_schema_keys_are_rejected_before_output(tmp_path: Path) -> None:
    """The JSON parser cannot silently choose the last schema_version declaration."""
    source, output = tmp_path / "input.json", tmp_path / "output.json"
    source.write_text('{"schema_version":"0.9","schema_version":"1.0"}')
    output.write_text("old output\n")
    with pytest.raises(ValueError, match="duplicate mapping key 'schema_version'"):
        migrate.main(["dataset_manifest", str(source), str(output)])
    assert output.read_text() == "old output\n"


def test_yaml_duplicate_schema_keys_are_rejected_before_output(tmp_path: Path) -> None:
    """The YAML parser rejects duplicate version keys instead of using last-wins."""
    if migrate.yaml is None:
        pytest.skip("PyYAML is not installed")
    source, output = tmp_path / "input.yaml", tmp_path / "output.yaml"
    source.write_text("schema_version: '0.9'\nschema_version: '1.0'\n")
    output.write_text("old output\n")
    with pytest.raises(ValueError, match="duplicate mapping key 'schema_version'"):
        migrate.main(["dataset_manifest", str(source), str(output)])
    assert output.read_text() == "old output\n"


def test_promotion_readiness_cli_requires_no_data_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The normal operator command exposes the release gate without opening data files."""
    monkeypatch.setattr(
        migrate,
        "_load",
        lambda _path: pytest.fail("promotion readiness must not read artifact data"),
    )
    with pytest.raises(ValueError, match="migration promotion gate is blocked"):
        migrate.main(["dataset_manifest", "--require-promotion-ready"])


@pytest.mark.parametrize("bad_path", ["missing.sql", "../../README.md"])
def test_database_copy_requires_existing_contained_sequence_paths_before_connection(
    monkeypatch: pytest.MonkeyPatch, bad_path: str
) -> None:
    """A database copy route verifies every prerequisite SQL path but does not execute it."""
    from tools.ops_runners.migrations import migrate_duckdb_to_pg

    original_load = contracts.load_contract

    def changed_contract(root: Path | None = None) -> dict[str, Any]:
        value = original_load(root)
        value["migration_contracts"]["forward_sequence"][0] = bad_path
        return value

    monkeypatch.setattr(contracts, "load_contract", changed_contract)
    monkeypatch.setattr(
        migrate_duckdb_to_pg.duckdb,
        "connect",
        lambda *_args, **_kwargs: pytest.fail("invalid sequence path must fail before DB connect"),
    )
    with pytest.raises(ValueError, match="invalid SQL migration"):
        migrate_duckdb_to_pg.main(
            [
                "--duckdb-path",
                "/missing/source.duckdb",
                "--pg-dsn",
                "postgresql://unused",
                "--tenant-id",
                "11111111-1111-1111-1111-111111111111",
                "--dry-run",
            ]
        )


@pytest.mark.parametrize(
    ("legacy_key", "current_key", "legacy_value", "current_value"),
    [
        ("datasetName", "dataset_name", "legacy-name", "current-name"),
        ("rawHash", "raw_hash", "legacy-hash", "current-hash"),
    ],
)
def test_dataset_manifest_0_9_alias_pair_is_not_published(
    tmp_path: Path,
    legacy_key: str,
    current_key: str,
    legacy_value: str,
    current_value: str,
) -> None:
    """An ambiguous 0.9 pair cannot produce a 1.0 CLI artifact."""
    source, output = tmp_path / "input.json", tmp_path / "output.json"
    payload = {
        "schema_version": "0.9",
        "dataset_name": "baseline",
        "raw_hash": "sha256:base",
        legacy_key: legacy_value,
        current_key: current_value,
    }
    source.write_text(json.dumps(payload))
    output.write_text("old output\n")
    with pytest.raises(ValueError, match="converter output retains draft aliases"):
        migrate.main(["dataset_manifest", str(source), str(output)])
    assert output.read_text() == "old output\n"


def test_dataset_manifest_converter_output_with_legacy_alias_is_not_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Post-conversion validation catches an owner callable that leaves a draft key behind."""

    def residual_alias(
        data: dict[str, Any],
        _artifact: str,
        target: str,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        return {**data, "schema_version": target, "datasetName": "stale"}

    monkeypatch.setattr(migrate, "migrate_common_artifact", residual_alias)
    source, output = tmp_path / "input.json", tmp_path / "output.json"
    source.write_text('{"schema_version":"0.9","dataset_name":"canonical"}')
    output.write_text("old output\n")
    with pytest.raises(ValueError, match="converter output retains draft aliases"):
        migrate.main(["dataset_manifest", str(source), str(output)])
    assert output.read_text() == "old output\n"


@pytest.mark.parametrize("alias_kind", ["same_path", "symlink", "hardlink"])
def test_cli_refuses_input_output_path_aliases(tmp_path: Path, alias_kind: str) -> None:
    """The documented separate-output rule covers path, symlink, and inode aliases."""
    import os

    source = tmp_path / "input.json"
    source.write_text('{"schema_version":"0.9","datasetName":"baseline"}')
    if alias_kind == "same_path":
        output = source
    else:
        output = tmp_path / "output.json"
        if alias_kind == "symlink":
            output.symlink_to(source)
        else:
            os.link(source, output)
    before = source.read_bytes()
    with pytest.raises(ValueError, match="input and output must be separate files"):
        migrate.main(["dataset_manifest", str(source), str(output)])
    assert source.read_bytes() == before
    assert output.read_bytes() == before
