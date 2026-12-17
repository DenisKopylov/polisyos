from __future__ import annotations

import json

import pytest

from tools.quality.validation.format_python_inventory import inspect_python


def _rows(source: str, path: str = "src/polisyos/sample.py") -> list[dict[str, object]]:
    return inspect_python(path, source.encode("utf-8"))


def _of_kind(rows: list[dict[str, object]], kind: str) -> list[dict[str, object]]:
    return [row for row in rows if row["kind"] == kind]


def test_rows_are_bounded_json_serializable_syntax_facts() -> None:
    rows = _rows("import json\ndef write(payload):\n    return json.dumps(payload)\n")

    assert all(set(row) == {"kind", "line", "detail", "status"} for row in rows)
    assert all(
        row["status"]
        in {"candidate", "legacy", "unresolved_by_construction", "migration_only", "historical"}
        for row in rows
    )
    json.dumps(rows)


def test_aliased_importlib_literal_old_module_is_a_concrete_legacy_edge() -> None:
    rows = _rows(
        "import importlib as il\nreader = il.import_module("
        "'polisyos.common.migrations.manifest')\n",
        "apps/worker.py",
    )

    edge = _of_kind(rows, "reflected_removed_module_import")
    assert len(edge) == 1
    assert edge[0]["status"] == "legacy"
    assert "import_module" in str(edge[0]["detail"])
    assert _of_kind(rows, "direct_module_import")


def test_removed_direct_import_is_visible_even_when_aliased() -> None:
    rows = _rows(
        "import polisyos.common.migrations.manifest as old_manifest\n",
        "workers/legacy_reader.py",
    )

    assert [
        (row["kind"], row["status"]) for row in rows if row["kind"] == "removed_module_import"
    ] == [("removed_module_import", "legacy")]


def test_dynamic_import_with_unknown_name_stays_unresolved() -> None:
    rows = _rows(
        "def resolve(name):\n    return __import__(name)\n",
        "ops/reader.py",
    )

    unresolved = _of_kind(rows, "unknown_dynamic_import")
    assert len(unresolved) == 1
    assert unresolved[0]["status"] == "unresolved_by_construction"


def test_literal_old_module_probes_are_not_lost_as_generic_loader_calls() -> None:
    rows = _rows(
        "from importlib.util import find_spec as probe\n"
        "from runpy import run_module as run\n"
        "probe('polisyos.common.migrations.manifest')\n"
        "run('polisyos.common.migrations.manifest')\n",
        "architecture/old_alias_probe.py",
    )

    targets = _of_kind(rows, "removed_module_loader_target")
    assert len(targets) == 2
    assert {row["status"] for row in targets} == {"legacy"}


@pytest.mark.parametrize(
    "branch",
    [
        "if flag:\n    ref=old\nelse:\n    ref='current'\n",
        "try:\n    ref=old\nexcept ValueError:\n    ref='current'\n",
        "ref=old\nfor _ in records:\n    ref='current'\n",
        "ref=old\nwhile flag:\n    ref='current'\n",
        "match value:\n    case 1: ref=old\n    case _: ref='current'\n",
        "ref=old\nflag and (ref:='current')\n",
        "ref='current'\nfor ref in modules: pass\n",
        "ref='current'\nref+=suffix\n",
    ],
)
def test_loader_argument_is_not_proven_by_the_last_visited_branch(branch: str) -> None:
    rows = _rows(
        "from importlib import import_module as invoke\nold='polisyos.common.migrations.manifest'\n"
        + branch
        + "invoke(ref)\n"
    )
    assert [row["status"] for row in _of_kind(rows, "unknown_dynamic_import")] == [
        "unresolved_by_construction"
    ]


def test_loader_alias_rebound_in_a_branch_cannot_vanish() -> None:
    rows = _rows(
        "import importlib\n"
        "if flag:\n    call=importlib.import_module\nelse:\n    call=safe\n"
        "call('polisyos.common.migrations.manifest')\n"
    )
    assert any(
        row["status"] == "unresolved_by_construction"
        for row in _of_kind(rows, "unknown_dynamic_dispatch")
    )


def test_explicit_file_loaders_do_not_prove_origin() -> None:
    rows = _rows(
        "from importlib.util import spec_from_file_location as load\n"
        "import runpy\n"
        "load('valid_alias', '/outside/legacy.py')\n"
        "runpy.run_path('/outside/legacy.py')\n"
    )
    loaders = _of_kind(rows, "dynamic_module_loader")
    assert len(loaders) == 2
    assert {row["status"] for row in loaders} == {"unresolved_by_construction"}


def test_metadata_and_pkgutil_discovery_are_distinct_unresolved_boundaries() -> None:
    rows = _rows(
        "from importlib import metadata as md\n"
        "import pkgutil as pu\n"
        "points = md.entry_points(group='policyos.serializers')\n"
        "modules = pu.walk_packages(__path__)\n",
    )

    plugin = _of_kind(rows, "plugin_discovery")
    package_scan = _of_kind(rows, "pkgutil_discovery")
    assert plugin and all(row["status"] == "unresolved_by_construction" for row in plugin)
    assert package_scan and all(
        row["status"] == "unresolved_by_construction" for row in package_scan
    )


def test_concrete_legacy_reader_writer_calls_and_signatures_are_retained() -> None:
    rows = _rows(
        "import json\n"
        "def read_manifest(record):\n"
        "    return record.get('datasetName')\n"
        "def write_manifest(raw_hash):\n"
        "    payload = {'rawHash': raw_hash}\n"
        "    return json.dumps(payload)\n",
        "apps/manifest_bridge.py",
    )

    assert {row["status"] for row in _of_kind(rows, "legacy_field_read")} == {"legacy"}
    assert {row["status"] for row in _of_kind(rows, "legacy_field_output")} == {"legacy"}
    signatures = [str(row["detail"]) for row in _of_kind(rows, "reader_writer_signature")]
    assert any("read_manifest(record)" in item for item in signatures)
    assert any("write_manifest(raw_hash)" in item for item in signatures)
    writes = _of_kind(rows, "reader_writer_call")
    assert any("writer json.dumps" in str(row["detail"]) for row in writes)
    assert all(row["status"] == "legacy" for row in writes)


def test_string_marker_alone_is_not_promoted_to_a_legacy_reader() -> None:
    rows = _rows("OLD_KEY = 'datasetName'\n", "apps/constants.py")

    marker = _of_kind(rows, "legacy_marker")
    assert len(marker) == 1
    assert marker[0]["status"] == "candidate"
    assert not any(row["status"] == "legacy" for row in rows)


def test_registered_offline_migration_and_historical_fixture_stay_distinct() -> None:
    migration = _rows(
        "from polisyos.fabric.identity.migrations import "
        "migrate_manifest_0_9_to_1_0 as convert\n"
        "def upgrade(payload):\n    return convert(payload)\n",
        "src/polisyos/fabric/identity/migrations.py",
    )
    fixture = _rows(
        "SOURCE = 'tests/_data/fabric/migrations/record_session_v1.json'\n",
        "tests/unit/example.py",
    )

    assert any(row["kind"] == "registered_offline_migration_call" for row in migration)
    # An aliased call named upgrade does not make a caller the designated converter.
    assert not any(row["status"] == "migration_only" for row in migration)
    path = "src/polisyos/fabric/identity/migrations.py"
    from pathlib import Path

    actual = inspect_python(path, (Path(__file__).resolve().parents[3] / path).read_bytes())
    assert any(
        row["status"] == "migration_only" and row["kind"] == "reader_writer_signature"
        for row in actual
    )
    assert not any(row["status"] == "legacy" for row in actual)
    other = _rows("def other(record): return record.get('rawHash')", path)
    assert any(row["status"] == "legacy" for row in other)
    spoof = _rows(
        "def migrate_manifest_0_9_to_1_0(record): return record.get('rawHash')",
        "ops/migrations/fake.py",
    )
    assert any(row["status"] == "legacy" for row in spoof)
    refs = _of_kind(fixture, "historical_fixture_reference")
    assert len(refs) == 1
    assert refs[0]["status"] == "historical"


def test_invalid_python_bytes_raise_syntax_error() -> None:
    with pytest.raises(SyntaxError):
        inspect_python("src/polisyos/broken.py", b"def (\n")


def test_lambda_local_cannot_hide_the_enclosing_import() -> None:
    rows = _rows(
        "import importlib as m\nname='polisyos.common.migrations.manifest'\n"
        "clear=lambda: (name:='current')\nclear()\nm.import_module(name)"
    )
    assert [r["status"] for r in _of_kind(rows, "reflected_removed_module_import")] == ["legacy"]


def test_lexical_bindings_do_not_prove_runtime_dispatch() -> None:
    rows = _rows(
        "import importlib as m\nname='current'\n"
        "use=lambda name: m.import_module(name)\nm.import_module(name)\n"
        "def future(loader): return loader.import_module('current')"
    )
    for kind in ("unknown_dynamic_import", "reflected_import", "unknown_dynamic_dispatch"):
        assert [r["status"] for r in _of_kind(rows, kind)] == ["unresolved_by_construction"]


@pytest.mark.parametrize(
    "source",
    [
        "def f(dispatch): return dispatch('anything')",
        "f=lambda dispatch: dispatch('anything')",
        "def f(callback): return callback('anything')",
        "def f(actions): return actions['read']('anything')",
        "def f(factory): return factory()('anything')",
        "def f(flag): return (first if flag else second)('anything')",
    ],
)
def test_indirect_calls_do_not_require_a_particular_name(source: str) -> None:
    found = _of_kind(_rows(source), "unknown_dynamic_dispatch")
    assert found and all(row["status"] == "unresolved_by_construction" for row in found)


def test_branch_join_preserves_loader_attributes_through_aliases() -> None:
    rows = _rows(
        "if ready:\n    import importlib as source\nelse:\n    source=other\n"
        "if enabled:\n    action=source.import_module\nelse:\n    action=safe\n"
        "action('polisyos.common.migrations.manifest')"
    )
    assert any(
        row["status"] == "unresolved_by_construction"
        for row in _of_kind(rows, "unknown_dynamic_dispatch")
    )
