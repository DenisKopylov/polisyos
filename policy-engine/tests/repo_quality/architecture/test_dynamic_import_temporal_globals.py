from __future__ import annotations

import ast
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from tools.quality.validation import decomposition_preflight as preflight


def _scan_temporal_source(
    module: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    source_text: str | None = None,
    use_collector: bool = False,
) -> list[dict[str, Any]]:
    for scope in ("src", "tools", "apps", "packages"):
        (tmp_path / scope).mkdir(exist_ok=True)
    (tmp_path / "architecture/imports").mkdir(parents=True, exist_ok=True)
    package = tmp_path / "src/polisyos"
    package.mkdir(parents=True, exist_ok=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    consumer = package / "consumer.py"
    consumer.write_text(
        source_text
        or """import importlib

def load_hidden() -> None:
    importlib.import_module("polisyos.hidden")

load_hidden()
importlib = None
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(module, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(module, "SRC_ROOT", tmp_path / "src")
    monkeypatch.setattr(
        module, "DYNAMIC_IMPORTS_PATH", tmp_path / "architecture/imports/dynamic.toml"
    )
    if use_collector:
        return module.collect_dynamic_imports()
    source_paths = module._dynamic_source_paths("src")
    source_context = module._dynamic_read_source_context(source_paths)
    source_bindings = module._DynamicImportSourceBindings(
        source_paths,
        source_context=source_context,
    )
    scanner = module._DynamicImportSourceScanner(
        consumer,
        relative_path="src/polisyos/consumer.py",
        source_bindings=source_bindings,
        source_context=source_context,
    )
    tree = ast.parse(consumer.read_text(encoding="utf-8"), filename=str(consumer))
    return scanner.scan(tree)


def test_dynamic_source_context_reparses_only_pinned_bytes_after_eviction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import gc
    from dataclasses import replace

    first = tmp_path / "src/polisyos/first.py"
    second = tmp_path / "src/polisyos/second.py"
    first.parent.mkdir(parents=True)
    first.write_text("def selected():\n    return 7\n", encoding="utf-8")
    second.write_text("VALUE = 2\n", encoding="utf-8")
    monkeypatch.setattr(preflight, "REPO_ROOT", tmp_path)

    context = preflight._dynamic_read_source_context([first, second], tree_cache_limit=1)
    replica = preflight._dynamic_read_source_context([first, second], tree_cache_limit=1)
    assert context.identity == replica.identity
    first_member = context.member_for_path(first)
    replica_member = replica.member_for_path(first)
    second_member = context.member_for_path(second)
    assert first_member is not None
    assert replica_member is not None
    assert second_member is not None

    first_tree = context.tree_for(first_member)
    effect_view = replace(context, type_checking_effects=())
    assert effect_view._tree_cache is context._tree_cache
    assert effect_view.tree_for(first_member) is first_tree
    function = next(node for node in first_tree.body if isinstance(node, ast.FunctionDef))
    locator = context.node_locator(first_member, function)
    assert locator is not None
    replica_function = next(
        node for node in replica.tree_for(replica_member).body if isinstance(node, ast.FunctionDef)
    )
    assert replica.node_locator(replica_member, replica_function) == locator

    del replica_function
    context.activate_tree(first_member, first_tree)
    context.tree_for(second_member)  # Evict first.py from the one-tree cache.
    assert effect_view.tree_for(first_member) is first_tree
    context.deactivate_tree(first_member, first_tree)
    del function, first_tree
    gc.collect()
    first.write_text("def broken(:\n", encoding="utf-8")
    reparsed = context.tree_for(first_member)
    selected = next(node for node in reparsed.body if isinstance(node, ast.FunctionDef))
    assert selected.name == "selected"
    assert context.resolve_node(locator) is not None
    assert len(context._tree_cache) == 1

    invalid = tmp_path / "src/polisyos/invalid.py"
    invalid.write_text("def invalid(:\n", encoding="utf-8")
    unreadable_later = tmp_path / "src/polisyos/missing.py"
    with pytest.raises(preflight.DynamicImportCollectionError) as raised:
        preflight._dynamic_read_source_context([invalid, unreadable_later])
    assert f"{preflight._dynamic_source_label(invalid)}: SyntaxError:" in str(raised.value)


def test_source_statement_boundaries_survive_cache_eviction_with_late_rebinds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import gc

    source_root = tmp_path / "src"
    module_path = source_root / "polisyos/boundary.py"
    other_path = source_root / "polisyos/other.py"
    module_path.parent.mkdir(parents=True)
    module_path.write_text(
        "import importlib as loader\nearlier = loader\nloader = None\nlater = loader\n",
        encoding="utf-8",
    )
    other_path.write_text("VALUE = 1\n", encoding="utf-8")
    monkeypatch.setattr(preflight, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(preflight, "SRC_ROOT", source_root)

    paths = [module_path, other_path]
    context = preflight._dynamic_read_source_context(paths, tree_cache_limit=1)
    bindings = preflight._DynamicImportSourceBindings(paths, source_context=context)
    member = context.member_for_path(module_path)
    other_member = context.member_for_path(other_path)
    assert member is not None
    assert other_member is not None
    tree = context.tree_for(member)
    earlier = tree.body[1]
    later = tree.body[3]
    del tree
    context.tree_for(other_member)
    gc.collect()

    assert (
        bindings._source_import_identity(
            "polisyos.boundary",
            "loader",
            before_statement=earlier,
        )
        == "importlib"
    )
    assert (
        bindings._source_import_identity(
            "polisyos.boundary",
            "loader",
            before_statement=later,
        )
        is None
    )


def test_source_boundary_only_replays_matching_coordinates_and_rejects_changed_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "src"
    path = root / "polisyos/boundary.py"
    path.parent.mkdir(parents=True)
    source = "import importlib as loader\n" + "item = 1\n" * 80 + "end = loader\n"
    path.write_text(source, encoding="utf-8")
    monkeypatch.setattr(preflight, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(preflight, "SRC_ROOT", root)
    context = preflight._dynamic_read_source_context([path], tree_cache_limit=1)
    bindings = preflight._DynamicImportSourceBindings([path], source_context=context)
    target = ast.parse(source).body[-1]
    seen: list[int] = []
    locate = type(context).node_locator

    def observe(owner: Any, member: Any, node: ast.AST) -> Any:
        seen.append(getattr(node, "lineno", -1))
        return locate(owner, member, node)

    monkeypatch.setattr(type(context), "node_locator", observe)
    assert (
        bindings._source_import_identity("polisyos.boundary", "loader", before_statement=target)
        == "importlib"
    )
    assert seen and set(seen) == {target.lineno}
    changed = ast.parse(source.replace("end = loader", "end = forged")).body[-1]
    assert not bindings._same_selected_node("polisyos.boundary", target, changed)


def test_module_call_uses_callsite_globals_before_late_rebinding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entries = _scan_temporal_source(preflight, tmp_path, monkeypatch)
    matches = [entry for entry in entries if entry["pattern"] == "polisyos.hidden"]
    assert len(matches) == 1
    assert matches[0]["source_file"] == "src/polisyos/consumer.py"
    assert matches[0]["line"] == 4


def test_module_call_binds_positional_keyword_and_definition_defaults(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases = (
        """import importlib

def load_hidden(module_name: str) -> None:
    importlib.import_module(module_name)

load_hidden("polisyos.hidden")
importlib = None
""",
        """import importlib

def load_hidden(module_name: str) -> None:
    importlib.import_module(module_name)

load_hidden(module_name="polisyos.hidden")
importlib = None
""",
        """import importlib

def load_hidden(module_name: str = "polisyos.hidden") -> None:
    importlib.import_module(module_name)

load_hidden()
importlib = None
""",
    )
    for index, source_text in enumerate(cases):
        case_path = tmp_path / str(index)
        case_path.mkdir()
        entries = _scan_temporal_source(
            preflight,
            case_path,
            monkeypatch,
            source_text=source_text,
        )
        assert [entry["pattern"] for entry in entries] == ["module_name"]
        assert entries[0]["allowed_targets"] == ["polisyos.hidden"]


def test_module_call_and_deferred_scan_emit_one_site_when_globals_stay_stable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_text = """import importlib

def load_hidden() -> None:
    importlib.import_module("polisyos.hidden")

load_hidden()
"""
    entries = _scan_temporal_source(preflight, tmp_path, monkeypatch, source_text=source_text)
    assert [entry["pattern"] for entry in entries] == ["polisyos.hidden"]


def test_module_call_after_rebinding_does_not_claim_an_import_execution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_text = """import importlib

def load_hidden() -> None:
    importlib.import_module("polisyos.hidden")

importlib = None
load_hidden()
"""
    entries = _scan_temporal_source(preflight, tmp_path, monkeypatch, source_text=source_text)
    assert entries == []


def test_module_time_call_transfers_globals_through_a_known_local_call_chain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_text = """import importlib

def import_hidden() -> None:
    importlib.import_module("polisyos.hidden")

def load_hidden() -> None:
    import_hidden()

load_hidden()
importlib = None
"""
    entries = _scan_temporal_source(preflight, tmp_path, monkeypatch, source_text=source_text)
    assert [entry["pattern"] for entry in entries] == ["polisyos.hidden"]


@pytest.mark.parametrize(
    "receiver_setup",
    [
        "replacement = unknown_receiver\n",
        """class OpaqueImporter:
    @property
    def import_module(self):
        return opaque()

replacement = OpaqueImporter()
""",
    ],
    ids=("unknown", "descriptor"),
)
def test_later_opaque_receiver_vetoes_earlier_module_call_proof(
    receiver_setup: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_text = (
        receiver_setup
        + """import importlib

def load_hidden():
    importlib.import_module("polisyos.hidden")

load_hidden()
importlib = replacement
"""
    )
    entries = _scan_temporal_source(
        preflight,
        tmp_path,
        monkeypatch,
        source_text=source_text,
        use_collector=True,
    )
    assert [entry["pattern"] for entry in entries] == ["polisyos.hidden"]

    with pytest.raises(preflight.DynamicImportCollectionError, match="deferred source effects"):
        _scan_temporal_source(
            preflight,
            tmp_path,
            monkeypatch,
            source_text=source_text + "load_hidden()\n",
            use_collector=True,
        )


def test_native_importer_namespace_survives_unrelated_loop_join(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_text = """import importlib

def load_replay(limits):
    for limit in limits:
        if limit is None:
            continue
    return importlib.import_module("polisyos.scientist.replay.deterministic")
"""
    entries = _scan_temporal_source(
        preflight, tmp_path, monkeypatch, source_text=source_text, use_collector=True
    )
    assert [
        (entry["source_file"], entry["line"], entry["call"], entry["pattern"]) for entry in entries
    ] == [
        (
            "src/polisyos/consumer.py",
            7,
            "importlib.import_module",
            "polisyos.scientist.replay.deterministic",
        )
    ]


@pytest.mark.parametrize(
    ("target", "item"),
    [
        ("library", "{load}"),
        ("library, other", "({load}, 0)"),
        ("*library, other", "({load}, 0)"),
    ],
    ids=("name", "tuple", "starred"),
)
def test_comprehension_target_shadows_module_alias_without_rebinding_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    target: str,
    item: str,
) -> None:
    load = 'library.import_module("polisyos.scientist.replay.backend")'
    source_text = f"""import importlib as library

def load_report():
    return library.import_module("polisyos.scientist.replay.deterministic")

items = (None for {target} in ({item.format(load=load)},))
"""
    entries = _scan_temporal_source(
        preflight, tmp_path, monkeypatch, source_text=source_text, use_collector=True
    )
    assert [entry["pattern"] for entry in entries] == [
        "polisyos.scientist.replay.deterministic",
        "polisyos.scientist.replay.backend",
    ]


def test_comprehension_keeps_external_target_writes_with_their_owner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    package = tmp_path / "src/polisyos"
    package.mkdir(parents=True)
    (package / "preferences.py").write_text('mode = "pending"\ncount = 0\n', encoding="utf-8")
    source_text = """import importlib as library
import polisyos.preferences as settings

def load_report():
    return library.import_module("polisyos.scientist.replay.deterministic")

values = vars(settings)
items = [None for library, settings.mode, values["count"] in ((None, "ready", 1),)]
"""
    recorded: set[tuple[str, str | None]] = set()
    record = preflight._DynamicImportSourceBindings.record_module_namespace_write

    def observe(
        self: preflight._DynamicImportSourceBindings, module: str, name: str | None
    ) -> None:
        record(self, module, name)
        recorded.add((module, name))

    monkeypatch.setattr(
        preflight._DynamicImportSourceBindings, "record_module_namespace_write", observe
    )
    entries = _scan_temporal_source(
        preflight, tmp_path, monkeypatch, source_text=source_text, use_collector=True
    )
    assert [entry["pattern"] for entry in entries] == ["polisyos.scientist.replay.deterministic"]
    assert recorded == {("polisyos.preferences", "mode"), ("polisyos.preferences", "count")}


@pytest.mark.parametrize(
    ("snapshot_source", "collects", "expected_writes"),
    [
        pytest.param("snapshot = list(globals().values())", True, set(), id="immediate-copy"),
        pytest.param(
            "view = globals().values()\nsnapshot = list(view)", False, set(), id="live-view"
        ),
        pytest.param(
            'snapshot = list(globals().values())\nvars(settings)["published_model"] = Token',
            False,
            {("polisyos.preferences", "published_model")},
            id="writable-namespace",
        ),
        pytest.param(
            "snapshot = list(globals().values())\ndef read_snapshot():\n    return snapshot",
            False,
            set(),
            id="guarded-members-escape",
        ),
    ],
)
def test_native_module_values_snapshot_retains_class_proof_and_member_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    snapshot_source: str,
    collects: bool,
    expected_writes: set[tuple[str, str | None]],
) -> None:
    package = tmp_path / "src/polisyos"
    package.mkdir(parents=True)
    (package / "preferences.py").write_text("published_model = None\n", encoding="utf-8")
    source_text = f"""from importlib import import_module
from pydantic import RootModel
import polisyos.preferences as settings

class Token(RootModel[str]):
    pass

{snapshot_source}

def parse(value):
    return Token.model_validate(value)

reader = import_module("polisyos.preferences")
"""
    recorded: set[tuple[str, str | None]] = set()
    record = preflight._DynamicImportSourceBindings.record_module_namespace_write

    def observe(
        self: preflight._DynamicImportSourceBindings, module: str, name: str | None
    ) -> None:
        record(self, module, name)
        recorded.add((module, name))

    monkeypatch.setattr(
        preflight._DynamicImportSourceBindings, "record_module_namespace_write", observe
    )
    if collects:
        entries = _scan_temporal_source(
            preflight, tmp_path, monkeypatch, source_text=source_text, use_collector=True
        )
        assert [(entry["call"], entry["pattern"]) for entry in entries] == [
            ("importlib.import_module", "polisyos.preferences")
        ]
    else:
        with pytest.raises(
            preflight.DynamicImportCollectionError,
            match="guarded importer value escapes through a function return",
        ):
            _scan_temporal_source(
                preflight, tmp_path, monkeypatch, source_text=source_text, use_collector=True
            )
    assert recorded == expected_writes


def test_comprehension_walrus_still_checks_the_surrounding_alias(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_text = """from importlib import import_module as loader

items = [(loader := None) for offset in (0,)]
"""
    with pytest.raises(
        preflight.DynamicImportCollectionError,
        match="comprehension walrus mutates a guarded importer alias",
    ):
        _scan_temporal_source(
            preflight, tmp_path, monkeypatch, source_text=source_text, use_collector=True
        )


def test_module_time_call_with_joined_global_state_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_text = """import importlib

def load_hidden() -> None:
    importlib.import_module("polisyos.hidden")

if unknown_condition:
    importlib = None
load_hidden()
"""
    with pytest.raises(preflight.DynamicImportCollectionError):
        _scan_temporal_source(preflight, tmp_path, monkeypatch, source_text=source_text)


def test_callsite_transfer_removal_keeps_function_marker_and_reopens_regression(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert (
        preflight._DynamicImportBinding("source_function", origin_name="test.function").kind
        == "source_function"
    )

    def without_callsite_transfer(*args: object, **kwargs: object) -> None:
        del args, kwargs
        return None

    with monkeypatch.context() as patch:
        patch.setattr(
            preflight._DynamicImportSourceScanner,
            "_source_function_call",
            without_callsite_transfer,
        )
        with pytest.raises(preflight.DynamicImportCollectionError, match="inventory is incomplete"):
            _scan_temporal_source(preflight, tmp_path, patch)


@pytest.mark.parametrize(
    ("source_text", "expected"),
    [
        (
            'import importlib\nclass Loader:\n    def load(self):\n        importlib.import_module("polisyos.hidden")\nLoader().load()\nimportlib = None\n',
            "incomplete",
        ),
        (
            'import importlib\nclass Loader:\n    def load(self):\n        importlib.import_module("polisyos.hidden")\nimportlib = None\nLoader().load()\n',
            "incomplete",
        ),
        (
            'import importlib\nclass Loader:\n    def load(self):\n        importlib.import_module("polisyos.hidden")\nLoader().load()\n',
            "import",
        ),
        (
            'import importlib\ndef invoke(callback):\n    callback()\ninvoke(lambda: importlib.import_module("polisyos.hidden"))\nimportlib = None\n',
            "incomplete",
        ),
        (
            'import importlib\ndef eager(function):\n    function()\n@eager\ndef load_hidden():\n    importlib.import_module("polisyos.hidden")\nimportlib = None\n',
            "incomplete",
        ),
        (
            'import importlib\nclass Loader:\n    def __init__(self):\n        importlib.import_module("polisyos.hidden")\nLoader()\nimportlib = None\n',
            "incomplete",
        ),
    ],
)
def test_unmodeled_module_time_forms_use_the_same_guarded_temporal_rule(
    source_text: str,
    expected: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if expected == "incomplete":
        with pytest.raises(preflight.DynamicImportCollectionError, match="inventory is incomplete"):
            _scan_temporal_source(preflight, tmp_path, monkeypatch, source_text=source_text)
        return
    entries = _scan_temporal_source(preflight, tmp_path, monkeypatch, source_text=source_text)
    if expected == "import":
        assert [entry["pattern"] for entry in entries] == ["polisyos.hidden"]
    else:
        assert entries == []


def test_unmodeled_method_call_fails_closed_with_scanner_markers_present(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_text = """import importlib
class Loader:
    def load(self):
        importlib.import_module(\"polisyos.hidden\")
Loader().load()
importlib = None
"""
    assert hasattr(preflight._DynamicImportSourceScanner, "_source_function_call")
    assert hasattr(preflight._DynamicImportSourceScanner, "_record_call")
    with pytest.raises(preflight.DynamicImportCollectionError, match="inventory is incomplete"):
        _scan_temporal_source(preflight, tmp_path, monkeypatch, source_text=source_text)


def test_deferred_class_suite_uses_definition_time_importer_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert hasattr(preflight._DynamicImportSourceScanner, "_remember_unmodeled_temporal_invocation")
    assert hasattr(preflight._DynamicImportSourceScanner, "_scan_class")
    source_before_rebind = """import importlib
class Loader:
    target = importlib.import_module(\"polisyos.hidden\")
importlib = None
"""
    with pytest.raises(preflight.DynamicImportCollectionError, match="inventory is incomplete"):
        _scan_temporal_source(preflight, tmp_path, monkeypatch, source_text=source_before_rebind)


def test_deferred_class_suite_after_rebind_does_not_invent_an_execution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_after_rebind = """import importlib
importlib = None
class Loader:
    target = 0
"""
    entries = _scan_temporal_source(
        preflight, tmp_path, monkeypatch, source_text=source_after_rebind
    )
    assert entries == []


def test_deferred_class_suite_stable_importer_keeps_positive_inventory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_stable = """import importlib
class Loader:
    target = importlib.import_module(\"polisyos.hidden\")
"""
    entries = _scan_temporal_source(preflight, tmp_path, monkeypatch, source_text=source_stable)
    assert [entry["pattern"] for entry in entries] == ["polisyos.hidden"]


def test_definition_time_scope_inside_module_function_is_checked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_text = """import importlib
def define_loader():
    class Loader:
        target = importlib.import_module(\"polisyos.hidden\")
define_loader()
importlib = None
"""
    with pytest.raises(preflight.DynamicImportCollectionError, match="inventory is incomplete"):
        _scan_temporal_source(preflight, tmp_path, monkeypatch, source_text=source_text)


def test_proven_importer_alias_rebinding_still_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_text = """from importlib import import_module as load
class Loader:
    def load(self):
        load("polisyos.hidden")
Loader().load()
load = None
"""
    with pytest.raises(preflight.DynamicImportCollectionError, match="inventory is incomplete"):
        _scan_temporal_source(preflight, tmp_path, monkeypatch, source_text=source_text)


def test_joined_importer_alias_keeps_temporal_provenance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert callable(preflight._dynamic_importer_origins)
    assert callable(preflight._DynamicImportSourceScanner._raise_for_unproven_temporal_invocations)
    source_text = """import importlib
import pkgutil
import os
load = importlib.import_module if os.getenv(\"E02_TEMPORAL_PICK\") else pkgutil.iter_modules
class Loader:
    def load(self):
        load(\"polisyos.hidden\")
Loader().load()
load = None
"""
    with pytest.raises(
        preflight.DynamicImportCollectionError,
        match="deferred source effects cross a proven importer rebind",
    ):
        _scan_temporal_source(preflight, tmp_path, monkeypatch, source_text=source_text)


def test_implicit_context_manager_effect_fails_closed_after_importer_rebind(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_text = """import importlib
class Meta(type):
    def __enter__(cls):
        return importlib.import_module(\"polisyos.hidden\")
class Loader(metaclass=Meta):
    pass
with Loader:
    pass
importlib = None
"""
    with pytest.raises(
        preflight.DynamicImportCollectionError,
        match="deferred source effects cross a proven importer rebind",
    ):
        _scan_temporal_source(preflight, tmp_path, monkeypatch, source_text=source_text)


@pytest.mark.parametrize(
    "source_text",
    [
        (
            "from pkgutil import extend_path\n"
            "__path__ = extend_path(__path__, __name__)\n"
            "import importlib\n"
        ),
        ("import pkgutil\n__path__ = pkgutil.extend_path(__path__, __name__)\nimport importlib\n"),
        "opaque()\nimport importlib\n",
    ],
    ids=(
        "direct-imported-path-helper",
        "module-qualified-path-helper",
        "generic-opaque-call",
    ),
)
def test_unmodeled_call_before_first_importer_binding_does_not_taint_first_import(
    source_text: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entries = _scan_temporal_source(
        preflight,
        tmp_path,
        monkeypatch,
        source_text=source_text,
    )
    assert entries == []


def test_unmodeled_call_after_importer_binding_still_rejects_rebind(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_text = "import importlib\nopaque()\nimportlib = None\n"
    with pytest.raises(preflight.DynamicImportCollectionError, match="inventory is incomplete"):
        _scan_temporal_source(preflight, tmp_path, monkeypatch, source_text=source_text)


def test_unmodeled_call_before_first_importer_binding_keeps_later_import_site(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_text = 'opaque()\nimport importlib\nimportlib.import_module("polisyos.hidden")\n'
    entries = _scan_temporal_source(
        preflight,
        tmp_path,
        monkeypatch,
        source_text=source_text,
    )
    assert [entry["pattern"] for entry in entries] == ["polisyos.hidden"]


def test_unmodeled_call_after_unknown_importer_assignment_still_guards_later_change(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_text = "importlib = resolve_importer()\nopaque()\nimport importlib\n"
    with pytest.raises(
        preflight.DynamicImportCollectionError,
        match="unproven module-time dynamic-import namespace",
    ):
        _scan_temporal_source(
            preflight,
            tmp_path,
            monkeypatch,
            source_text=source_text,
        )


@pytest.mark.parametrize(
    ("source_text", "expected"),
    [
        (
            """import importlib as loader_namespace
def safe():
    return 1
loader_namespace = None
""",
            [],
        ),
        (
            """import importlib as loader_namespace
def safe(loader_namespace):
    return 1
loader_namespace = None
""",
            [],
        ),
        (
            """import importlib as used_namespace
import importlib as unused_namespace
def load_hidden():
    used_namespace.import_module("polisyos.hidden")
unused_namespace = None
""",
            ["polisyos.hidden"],
        ),
    ],
    ids=("safe-constant", "local-shadow", "sibling-unused-importer"),
)
def test_deferred_rebind_guard_uses_scope_importer_reads(
    source_text: str,
    expected: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entries = _scan_temporal_source(
        preflight,
        tmp_path,
        monkeypatch,
        source_text=source_text,
    )
    assert [entry["pattern"] for entry in entries] == expected


def test_deferred_rebind_guard_expands_nested_called_helper_and_closure_reads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_text = """import importlib as loader_namespace

def dispatch():
    captured_namespace = loader_namespace

    def load_hidden():
        return captured_namespace.import_module("polisyos.hidden")

    load_hidden()

loader_namespace = None
"""
    with pytest.raises(
        preflight.DynamicImportCollectionError,
        match="deferred source effects cross a proven importer rebind",
    ):
        _scan_temporal_source(preflight, tmp_path, monkeypatch, source_text=source_text)


def test_deferred_read_dependency_expands_known_source_helper(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_text = """import importlib as loader_namespace

def helper():
    return loader_namespace.import_module("polisyos.hidden")

def dispatch():
    helper()
"""
    for scope in ("src", "tools", "apps", "packages"):
        (tmp_path / scope).mkdir(exist_ok=True)
    (tmp_path / "architecture/imports").mkdir(parents=True, exist_ok=True)
    package = tmp_path / "src/polisyos"
    package.mkdir(parents=True, exist_ok=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    consumer = package / "consumer.py"
    consumer.write_text(source_text, encoding="utf-8")
    monkeypatch.setattr(preflight, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(preflight, "SRC_ROOT", tmp_path / "src")
    monkeypatch.setattr(
        preflight, "DYNAMIC_IMPORTS_PATH", tmp_path / "architecture/imports/dynamic.toml"
    )
    source_paths = preflight._dynamic_source_paths("src")
    source_context = preflight._dynamic_read_source_context(source_paths, tree_cache_limit=1)
    source_bindings = preflight._DynamicImportSourceBindings(
        source_paths,
        source_context=source_context,
    )
    scanner = preflight._DynamicImportSourceScanner(
        consumer,
        relative_path="src/polisyos/consumer.py",
        source_bindings=source_bindings,
        source_context=source_context,
    )
    tree = ast.parse(source_text, filename=str(consumer))
    scanner.scan(tree)
    dispatch = next(
        node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "dispatch"
    )
    deferred = preflight._PendingDynamicImportScope(
        dispatch,
        scanner._module_environment.copy(),
        {},
    )
    assert "loader_namespace" in scanner._deferred_scope_importer_names(
        deferred,
        scanner._module_environment,
    )


def test_untransferred_source_call_tracks_aliased_importer_namespace_rebind(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def without_callsite_transfer(*args: object, **kwargs: object) -> None:
        del args, kwargs
        return None

    source_text = """import importlib as loader_namespace

def load_hidden() -> None:
    loader_namespace.import_module("polisyos.hidden")

load_hidden()
loader_namespace = None
"""
    with monkeypatch.context() as patch:
        patch.setattr(
            preflight._DynamicImportSourceScanner,
            "_source_function_call",
            without_callsite_transfer,
        )
        with pytest.raises(preflight.DynamicImportCollectionError, match="inventory is incomplete"):
            _scan_temporal_source(preflight, tmp_path, patch, source_text=source_text)


def test_deferred_safe_scope_rebind_control_uses_public_collector_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for scope in ("src", "tools", "apps", "packages"):
        (tmp_path / scope).mkdir()
    source_root = tmp_path / "src"
    api_path = source_root / "polisyos/scientist/api.py"
    api_path.parent.mkdir(parents=True)
    (source_root / "polisyos/__init__.py").write_text("", encoding="utf-8")
    (source_root / "polisyos/scientist/__init__.py").write_text("", encoding="utf-8")
    source = (
        "import importlib as loader_namespace\ndef safe():\n    return 1\nloader_namespace = None\n"
    )
    api_path.write_text(source, encoding="utf-8")
    monkeypatch.setattr(preflight, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(preflight, "SRC_ROOT", source_root)
    monkeypatch.setattr(
        preflight,
        "DYNAMIC_IMPORTS_PATH",
        tmp_path / "architecture/imports/dynamic.toml",
    )
    source_paths = preflight._dynamic_source_paths("src", "tools", "apps", "packages")
    source_context = preflight._dynamic_read_source_context(source_paths)
    assert any(member.path == api_path for member in source_context.members)
    monkeypatch.setattr(
        preflight,
        "_dynamic_source_paths",
        lambda *_scopes: source_paths,
    )
    monkeypatch.setattr(
        preflight,
        "_dynamic_read_source_context",
        lambda _paths: source_context,
    )

    assert preflight.collect_dynamic_imports() == []
