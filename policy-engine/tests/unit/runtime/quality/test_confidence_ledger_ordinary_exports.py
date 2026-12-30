"""Prove ordinary source reads identify current bindings, not initializer history."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from polisyos.runtime.quality import confidence_ledger as ledger


def _route(module: str, export: str) -> tuple[str, str, str | None] | None:
    analysis = ledger._IntegrityAnalysisContext()
    active = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    selected = ledger._ORDINARY_SOURCE_READ.set(analysis)
    try:
        result = ledger._source_module_import_route(
            Path(__file__).resolve().parents[4],
            module,
            export,
            directory_entries={},
            source_index=ledger._AuthorityImportClosureSourceIndex({}, {}),
        )
        analysis.assert_sources_unchanged()
        return result
    finally:
        ledger._ORDINARY_SOURCE_READ.reset(selected)
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(active)


def test_current_literal_model_checks_mutable_members_and_purpose(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A frozen outer model cannot hide a change inside its notes."""
    from polisyos.ir.artifacts import transport

    name = transport.__name__
    field = "OBSERVATION_STREAM_TRANSPORT"
    observed = transport.OBSERVATION_STREAM_TRANSPORT
    if "_polisyos_loaded_host_v1" in vars(sys):
        with pytest.raises(ledger.ConfidenceLedgerError):
            _route(name, field)
        return
    assert _route(name, field) == ("symbol", name, field)
    with monkeypatch.context() as change:
        change.setitem(vars(observed), "notes", [*observed.notes[:-1], "different"])
        with pytest.raises(ledger.ConfidenceLedgerError, match="side-effecting direct source"):
            _route(name, field)
    for name_in_model, option, changed in (
        ("family", "exclude", True),
        ("mode", "alias", "shadow"),
        ("wire_format", "annotation", str),
        ("json_media_type", "default", "application/xml"),
        ("notes", "default_factory", dict),
        ("family", "metadata", []),
    ):
        with monkeypatch.context() as change:
            info = transport.TransportDescriptor.model_fields[name_in_model]
            change.setattr(info, option, changed)
            with pytest.raises(ledger.ConfidenceLedgerError, match="side-effecting direct source"):
                _route(name, field)
    with monkeypatch.context() as change:
        info = transport.TransportDescriptor.model_fields["schema_version"]
        change.setattr(info.metadata[0], "pattern", ".*")
        with pytest.raises(ledger.ConfidenceLedgerError, match="side-effecting direct source"):
            _route(name, field)
    for name_in_model, key in (("schema_version", "pattern"), ("family", "min_length")):
        with monkeypatch.context() as change:
            info = transport.TransportDescriptor.model_fields[name_in_model]
            original = info.metadata[0]
            cls = type(original)
            namespace: dict[str, object] = {
                "__module__": cls.__module__,
                "__qualname__": cls.__qualname__,
            }
            if key == "min_length":
                namespace["__slots__"] = (key,)
            other = type(cls.__name__, (), namespace)
            replacement = other()
            setattr(replacement, key, getattr(original, key))
            if key == "min_length":
                change.setattr(sys.modules["annotated_types"], "MinLen", other)
            # Match even the retained original assignment. Names and identical
            # literal constraints cannot stand in for the actual provider.
            change.setattr(info, "metadata", [replacement])
            change.setattr(info._original_assignment, "metadata", [replacement])
            with pytest.raises(ledger.ConfidenceLedgerError, match="side-effecting direct source"):
                _route(name, field)
    for attr, replacement in (
        ("__pydantic_fields_set__", {"notes"}),
        ("__pydantic_private__", {"hidden": 1}),
        ("__pydantic_extra__", {"shadow": True}),
    ):
        previous = object.__getattribute__(observed, attr)
        try:
            object.__setattr__(observed, attr, replacement)
            with pytest.raises(ledger.ConfidenceLedgerError, match="side-effecting direct source"):
                _route(name, field)
        finally:
            object.__setattr__(observed, attr, previous)
    with monkeypatch.context() as change:
        change.setitem(vars(sys), "_polisyos_loaded_host_v1", {})
        with pytest.raises(ledger.ConfidenceLedgerError, match="side-effecting direct source"):
            _route(name, field)
    assert _route(name, field) == ("symbol", name, field)


def test_current_overload_checks_final_implementation_and_enum_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify the source-bound default, even when the implementation code is unchanged."""
    from polisyos.core.observability import decorators

    name = decorators.__name__
    if "_polisyos_loaded_host_v1" in vars(sys):
        with pytest.raises(ledger.ConfidenceLedgerError):
            _route(name, "traced")
        return
    assert _route(name, "traced") == ("symbol", name, "traced")
    function = vars(decorators)["traced"]
    with monkeypatch.context() as change:
        change.setitem(function.__kwdefaults__, "kind", decorators.SpanKind.CLIENT)
        with pytest.raises(ledger.ConfidenceLedgerError, match="rebound direct source"):
            _route(name, "traced")
    with monkeypatch.context() as change:
        change.setattr(decorators, "traced", decorators.traced_method)
        with pytest.raises(ledger.ConfidenceLedgerError, match="rebound direct source"):
            _route(name, "traced")
    assert _route(name, "traced") == ("symbol", name, "traced")


def test_current_import_group_checks_all_siblings_without_claiming_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bind even an unused sibling, and never combine the fallback and success arms."""
    import ast

    from polisyos.core import observability

    root = Path(__file__).resolve().parents[4]
    name = observability.__name__
    analysis = ledger._IntegrityAnalysisContext()
    tree = analysis.source_tree(Path(observability.__file__))
    node = next(
        item
        for item in ledger._runtime_ast_nodes(tree)
        if isinstance(item, ast.ImportFrom) and item.module == "decorators"
    )
    closure = {
        key: Path(module.__file__).resolve().relative_to(root).as_posix()
        for key, module in tuple(sys.modules.items())
        if (key == name or key.startswith(name + ".")) and getattr(module, "__file__", None)
    }

    def matches() -> bool:
        return ledger._current_repository_import_group_matches(
            name, name, tree, node, node.names[0], closure, root, analysis
        )

    assert not matches()
    active = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    selected = ledger._ORDINARY_SOURCE_READ.set(analysis)
    try:
        if "_polisyos_loaded_host_v1" in vars(sys):
            assert not matches()
            return
        assert matches()
        for sibling in ("traced_method", "get_metrics", "pricing_table"):
            with monkeypatch.context() as change:
                change.setattr(observability, sibling, object())
                assert not matches()
        with monkeypatch.context() as change:
            change.delitem(closure, name + ".logs")
            assert not matches()
        with monkeypatch.context() as change:
            change.setattr(tree, "body", [*tree.body, *ast.parse("traced_method = None").body])
            assert not matches()
        assert matches()
        analysis.assert_sources_unchanged()
    finally:
        ledger._ORDINARY_SOURCE_READ.reset(selected)
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(active)


def test_current_model_specialization_requires_the_declared_literal_and_parameter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reject an equal-looking replacement origin and another declared unit kind."""
    from polisyos.ir.kernel import units

    name = units.__name__
    symbol = "UnitSpecType"
    if "_polisyos_loaded_host_v1" in vars(sys):
        with pytest.raises(ledger.ConfidenceLedgerError):
            _route(name, symbol)
        return
    assert _route(name, symbol) == ("symbol", name, symbol)
    money = vars(units.MoneyUnit.__bases__[0])["__pydantic_generic_metadata__"]
    rate = vars(units.RateUnit.__bases__[0])["__pydantic_generic_metadata__"]
    for option, value in (
        ("args", rate["args"]),
        ("origin", units.RateUnit),
        ("parameters", (units.UnitKindT,)),
    ):
        with monkeypatch.context() as change:
            change.setitem(money, option, value)
            with pytest.raises(ledger.ConfidenceLedgerError):
                _route(name, symbol)
    with monkeypatch.context() as change:
        change.setattr(units, "UnitKindT", object())
        with pytest.raises(ledger.ConfidenceLedgerError):
            _route(name, symbol)
    assert _route(name, symbol) == ("symbol", name, symbol)


def test_plain_current_binding_never_authorizes_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A loaded identity is insufficient to spend a protected promotion budget."""
    import json
    from types import ModuleType

    from polisyos.common import canonical_profile, serialization
    from polisyos.core.artifacts import _manifest_lifecycle, _transfer_ops

    if "_polisyos_loaded_host_v1" in vars(sys):
        assert not ledger._ordinary_source_read_active()
        return
    root = Path(__file__).resolve().parents[4]
    assert ledger.capture_loaded_deployment_identity().status == "established", (
        ledger._IMPORT_TIME_DEPLOYMENT_IDENTITY_FAILURE
    )
    projection = json.loads(ledger._IMPORT_TIME_FACADE_RUNTIME_PROJECTION)
    assert projection["binding_basis"] == "current_source_only_without_execution_history"
    with pytest.raises(ledger.ConfidenceLedgerError, match="controlled_execution_required"):
        ledger._require_protected_execution_current()
    ledger._assert_loaded_runtime_matches_import_baseline(root)
    symbol = "fast_json_dumps_bytes"
    for module in (canonical_profile, _transfer_ops, _manifest_lifecycle, serialization):
        with monkeypatch.context() as change:
            change.setattr(module, symbol, object())
            with pytest.raises(ledger.ConfidenceLedgerError) as refused:
                ledger._assert_loaded_runtime_matches_import_baseline(root)
            assert refused.value.code == "canonical_loaded_runtime_mismatch"
    from polisyos.ir.registry import registry_fragments

    with monkeypatch.context() as change:
        change.setattr(registry_fragments, "_RegistryValue", str)
        with pytest.raises(ledger.ConfidenceLedgerError, match="unsupported deferred alias"):
            ledger._assert_loaded_runtime_matches_import_baseline(root)
    replacement = ModuleType(serialization.__name__)
    vars(replacement).update(vars(serialization))
    with monkeypatch.context() as change:
        change.setitem(sys.modules, serialization.__name__, replacement)
        with pytest.raises(ledger.ConfidenceLedgerError) as refused:
            ledger._assert_loaded_runtime_matches_import_baseline(root)
        assert refused.value.code == "canonical_loaded_runtime_mismatch"
    ledger._assert_loaded_runtime_matches_import_baseline(root)


def test_current_external_members_require_bound_consumers_and_live_providers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reject changes on either side and never record an ordinary read as initialization."""
    import ast
    import traceback
    from types import ModuleType

    from polisyos.common import async_tools
    from polisyos.core.artifacts import ir_adapter
    from polisyos.core.discovery import base

    if "_polisyos_loaded_host_v1" in vars(sys):
        assert not ledger._ordinary_source_read_active()
        return
    root = Path(__file__).resolve().parents[4]
    analysis = ledger._IntegrityAnalysisContext()

    def read(importer: ModuleType, attribute: str) -> dict[str, object]:
        assert importer.__file__
        path = Path(importer.__file__).resolve()
        tree = analysis.source_tree(path)
        (alias,) = (
            item
            for statement in tree.body
            if isinstance(statement, ast.Import)
            for item in statement.names
            if item.asname == attribute
        )
        references: list[ledger._FacadeRuntimeBindingReference] = []
        row = ledger._current_external_alias_row(
            root, importer.__name__, path.relative_to(root), attribute, alias, analysis, references
        )
        assert row["initializer_history"] == "not_established"
        assert {entry[1] for entry in references} == {"<module>", *row["members"]}
        return row

    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    context = ledger._ORDINARY_SOURCE_READ.set(analysis)
    try:
        for module, local, member in (
            (async_tools, "_inspect", "iscoroutine"),
            (ir_adapter, "_builtins", "str"),
            (base, "traceback_lib", "format_exc"),
            (ledger, "_dataclasses", "replace"),
        ):
            assert member in read(module, local)["members"]
            with monkeypatch.context() as change:
                change.setattr(module, local, ModuleType(vars(module)[local].__name__))
                with pytest.raises(ValueError, match="ordinary_external_alias_not_established"):
                    read(module, local)
        with monkeypatch.context() as change:
            change.setattr(traceback, "format_exc", lambda: "")
            with pytest.raises(ValueError):
                read(base, "traceback_lib")
        with monkeypatch.context() as change:
            change.setitem(vars(sys), "_polisyos_loaded_host_v1", {})
            with pytest.raises(ValueError, match="ordinary_external_alias_not_established"):
                read(async_tools, "_inspect")
        analysis.assert_sources_unchanged()
    finally:
        ledger._ORDINARY_SOURCE_READ.reset(context)
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)
