"""Check source and loaded bindings for async context manager decorators."""

from __future__ import annotations

import importlib
from pathlib import Path
from types import ModuleType

import pytest

from polisyos.runtime.quality import confidence_ledger as ledger

_FAILURE = r"decorated direct source binding is unresolved: .*\.async_reserve_work"


def _route(module: ModuleType) -> tuple[str, str, str | None] | None:
    """Resolve the exact repository-owned async context manager export."""
    return ledger._source_module_direct_binding_route(
        ledger._loaded_policy_engine_root(),
        module.__name__,
        "async_reserve_work",
        directory_entries={},
        source_index=ledger._AuthorityImportClosureSourceIndex({}, {}),
        visited=frozenset(),
    )


def test_actual_async_contextmanager_export_has_verified_source_route() -> None:
    """The current reservation helper is bound to its async provider and wrapper."""
    module = importlib.import_module("polisyos.core.resources.reservation")

    assert _route(module) == (
        "symbol",
        module.__name__,
        "async_reserve_work",
    )


@pytest.mark.parametrize("mutation", ["wrapper", "provider"])
def test_actual_async_contextmanager_export_refuses_rebinding(
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
) -> None:
    """A lost wrapper or changed provider cannot retain the source route."""
    module = importlib.import_module("polisyos.core.resources.reservation")
    contextlib = importlib.import_module("contextlib")
    if mutation == "wrapper":
        original = module.async_reserve_work
        replacement = original.__wrapped__
        with monkeypatch.context() as change:
            change.setattr(module, "async_reserve_work", replacement)
            with pytest.raises(ledger.ConfidenceLedgerError, match=_FAILURE):
                _route(module)
    else:
        with monkeypatch.context() as change:
            change.setattr(contextlib, "asynccontextmanager", contextlib.contextmanager)
            with pytest.raises(ledger.ConfidenceLedgerError, match=_FAILURE):
                _route(module)


_SCOPE_OWNER = "open_inventory_scratch_index"


def _scope_owner_inputs() -> tuple[
    ModuleType, Path, ledger._IntegrityAnalysisContext, object, object
]:
    """Index the real decorated local-import owner from exact source bytes."""
    module = importlib.import_module("polisyos.core.artifacts._inventory_scratch")
    source_path = Path(module.__file__).resolve()
    analysis = ledger._IntegrityAnalysisContext()
    tree = analysis.source_tree(source_path)
    _imports, owners, codes = ledger._runtime_import_scope_index(tree, filename=str(source_path))
    return module, source_path, analysis, owners.get(_SCOPE_OWNER), codes.get(_SCOPE_OWNER)


def _read_scope_owner(
    module: ModuleType,
    source_path: Path,
    analysis: ledger._IntegrityAnalysisContext,
    source_node: object,
    expected_code: object,
    *,
    ordinary: bool,
) -> object:
    """Run one live owner check inside the ordinary current-source boundary."""
    active_token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    read_token = ledger._ORDINARY_SOURCE_READ.set(analysis if ordinary else None)
    try:
        return ledger._source_live_scope_owner(
            module,
            module.__name__,
            _SCOPE_OWNER,
            expected_code=expected_code,
            source_node=source_node,
            source_path=source_path,
            recorded=None,
        )
    finally:
        ledger._ORDINARY_SOURCE_READ.reset(read_token)
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(active_token)


def test_current_scope_owner_reconciles_independent_parse_but_not_changed_positions() -> None:
    """A reparsed source node is equivalent only with the same complete declaration."""
    import ast

    module, path, analysis, _, code = _scope_owner_inputs()
    independent = ast.parse(path.read_bytes())
    (node,) = (
        child
        for child in independent.body
        if isinstance(child, ast.FunctionDef) and child.name == _SCOPE_OWNER
    )
    assert _read_scope_owner(module, path, analysis, node, code, ordinary=True) is not None
    node.end_lineno += 1
    assert _read_scope_owner(module, path, analysis, node, code, ordinary=True) is None


def test_current_scope_owner_reconciles_real_contextmanager_without_history() -> None:
    """Current source and exact live objects suffice inside an ordinary read."""
    module, source_path, analysis, source_node, expected_code = _scope_owner_inputs()
    result = _read_scope_owner(
        module, source_path, analysis, source_node, expected_code, ordinary=True
    )

    assert result is not None
    owner, binding, terminal, code_hash = result
    assert owner is module
    assert binding is module.open_inventory_scratch_index
    assert terminal is module.open_inventory_scratch_index.__wrapped__
    assert isinstance(code_hash, str)
    assert (
        _read_scope_owner(module, source_path, analysis, source_node, expected_code, ordinary=False)
        is None
    )


@pytest.mark.parametrize("mutation", ["wrapper", "wrapped", "defaults"])
def test_current_scope_owner_refuses_contextmanager_mutation(
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
) -> None:
    """A wrapper, terminal reference, or default drift breaks the source proof."""
    module, source_path, analysis, source_node, expected_code = _scope_owner_inputs()
    wrapper = module.open_inventory_scratch_index
    terminal = wrapper.__wrapped__
    with monkeypatch.context() as change:
        if mutation == "wrapper":
            change.setattr(module, _SCOPE_OWNER, terminal)
        elif mutation == "wrapped":
            replacement = importlib.import_module("contextlib").suppress
            change.setattr(wrapper, "__wrapped__", replacement)
        else:
            change.setattr(terminal, "__defaults__", (None,))
        assert (
            _read_scope_owner(
                module, source_path, analysis, source_node, expected_code, ordinary=True
            )
            is None
        )


@pytest.mark.integration
def test_recorded_scope_owner_keeps_n5_contextmanager_proof() -> None:
    """Controlled startup still requires the retained import event."""
    host = importlib.import_module("sys").modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")
    host.handoff_if_ready()
    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    recorded = ledger._n5_locked_optional_imports(root, analysis)
    if recorded is None:
        session = importlib.import_module("sys").__dict__.get("_polisyos_loaded_host_v1", {})
        capture = session.get("capture")
        recorder = session.get("recorder")
        completed = None
        if capture is not None and recorder is not None:
            try:
                completed = capture.completed(ledger.__name__).module is ledger
            except recorder.CaptureError as exc:
                completed = exc.args[:1]
        pytest.fail(
            "retained N5 import evidence unavailable: "
            f"completed={completed!r}, "
            f"session_owned={getattr(host, '_HOST_SESSION', None) is session!r}, "
            f"phase={session.get('phase')!r}, "
            f"owner_capture_state={session.get('owner_capture_state')!r}, "
            f"owner_capture_attempted={session.get('owner_capture_attempted')!r}, "
            f"diagnostic={session.get('last_owner_diagnostic')!r}"
        )
    module = importlib.import_module("polisyos.core.artifacts._inventory_scratch")
    source_path = Path(module.__file__).resolve()
    tree = analysis.source_tree(source_path)
    _imports, owners, codes = ledger._runtime_import_scope_index(tree, filename=str(source_path))
    active_token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        result = ledger._source_live_scope_owner(
            module,
            module.__name__,
            _SCOPE_OWNER,
            expected_code=codes.get(_SCOPE_OWNER),
            source_node=owners.get(_SCOPE_OWNER),
            source_path=source_path,
            recorded=recorded,
        )
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(active_token)

    assert result is not None
    assert result[0] is module
    assert result[1] is module.open_inventory_scratch_index
    assert result[2] is module.open_inventory_scratch_index.__wrapped__
