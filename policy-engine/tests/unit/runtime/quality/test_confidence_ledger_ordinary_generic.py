"""Ordinary source reads validate a narrow set of current generic dataclass bindings."""

from __future__ import annotations

import ast
import importlib
from pathlib import Path
from types import ModuleType

import pytest

from polisyos.runtime.quality import confidence_ledger as ledger

_TARGETS = (
    ("polisyos.core.discovery.base", "SourceBatch"),
    ("polisyos.core.registry.generic", "GenericRegistrySnapshot"),
)


def _read_current_source_binding(module: ModuleType, export: str) -> bool:
    """Check one source-owned dataclass inside the ordinary read context."""
    root = ledger._loaded_policy_engine_root()
    relative = Path(module.__file__).resolve().relative_to(root).as_posix()
    source_path = root / relative
    analysis = ledger._IntegrityAnalysisContext()
    tree = analysis.source_tree(source_path)
    declarations = ledger._module_scope_direct_binding_sites(tree, export)
    if len(declarations) != 1 or declarations[0][0] != "local":
        return False
    statement = declarations[0][1]
    if not isinstance(statement, ast.ClassDef):
        return False
    analysis_token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    ordinary_token = ledger._ORDINARY_SOURCE_READ.set(analysis)
    try:
        return ledger._source_python_dataclass_binding_supported(
            root,
            module.__name__,
            export,
            Path(relative),
            tree,
            statement,
            expected_source_bytes=analysis.source_bytes(source_path),
            recorded_imports=None,
        )
    finally:
        ledger._ORDINARY_SOURCE_READ.reset(ordinary_token)
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(analysis_token)


@pytest.mark.parametrize(("module_name", "export"), _TARGETS)
def test_ordinary_source_read_recomputes_supported_generic_dataclass(
    module_name: str, export: str
) -> None:
    """Both approved public generic dataclasses have complete source/runtime matches."""
    module = importlib.import_module(module_name)
    assert ledger._ordinary_source_read_active() is False
    assert _read_current_source_binding(module, export)


@pytest.mark.parametrize(("module_name", "export"), _TARGETS)
def test_ordinary_source_read_rejects_without_its_bound_read_context(
    module_name: str, export: str
) -> None:
    """The current binding proof cannot be entered outside its one ordinary read."""
    module = importlib.import_module(module_name)
    root = ledger._loaded_policy_engine_root()
    relative = Path(module.__file__).resolve().relative_to(root)
    analysis = ledger._IntegrityAnalysisContext()
    tree = analysis.source_tree(root / relative)
    [(kind, statement, _)] = ledger._module_scope_direct_binding_sites(tree, export)
    assert kind == "local"
    assert not ledger._source_python_dataclass_binding_supported(
        root,
        module_name,
        export,
        relative,
        tree,
        statement,
        expected_source_bytes=analysis.source_bytes(root / relative),
        recorded_imports=None,
    )


def test_ordinary_source_read_rejects_rebound_generic_parameters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A module-scope TypeVar substitution cannot match the class alias arguments."""
    module = importlib.import_module("polisyos.core.discovery.base")
    with monkeypatch.context() as change:
        change.setattr(module, "T", type(module.T)("T"))
        assert not _read_current_source_binding(module, "SourceBatch")


def test_ordinary_source_read_rejects_rebound_generic_import(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The class must retain the source-selected native typing Generic object."""
    module = importlib.import_module("polisyos.core.registry.generic")
    with monkeypatch.context() as change:
        change.setattr(module, "Generic", object)
        assert not _read_current_source_binding(module, "GenericRegistrySnapshot")


def _project_indexer_alias(*, ordinary: bool) -> tuple[object, object, ModuleType, bool]:
    """Project the real registry callable alias under the selected read mode."""
    module_name = "polisyos.core.registry.generic"
    module = importlib.import_module(module_name)
    root = ledger._loaded_policy_engine_root()
    relative = Path(module.__file__).resolve().relative_to(root)
    analysis = ledger._IntegrityAnalysisContext()
    tree = analysis.source_tree(root / relative)
    [(kind, declaration, _)] = ledger._module_scope_direct_binding_sites(tree, "Indexer")
    assert kind == "assignment" and isinstance(declaration, ast.Assign)
    analysis_token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    ordinary_token = ledger._ORDINARY_SOURCE_READ.set(analysis) if ordinary else None
    try:
        expected = ledger._source_type_expression_projection(
            declaration.value,
            repo_root=root,
            tree=tree,
            module=module,
            module_name=module_name,
        )
        actual = vars(module)["Indexer"]
        matches = bool(
            type(expected) is ledger._SourceResolvedAnnotation
            and ledger._source_resolved_annotation_matches(
                actual,
                expected,
                selected_export=(module_name, "Indexer"),
            )
        )
        return expected, actual, module, matches
    finally:
        if ordinary_token is not None:
            ledger._ORDINARY_SOURCE_READ.reset(ordinary_token)
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(analysis_token)


def test_ordinary_source_read_projects_indexer_typevar_and_matches_runtime_alias() -> None:
    """The callable's bounded key TypeVar is attached through ordinary source projection."""
    expected, _actual, module, matches = _project_indexer_alias(ordinary=True)

    assert ledger._ordinary_source_read_active() is False
    assert type(expected) is ledger._SourceResolvedAnnotation
    assert expected.type_state is not None

    def contains_index_key(state: ledger._SourceTypeState) -> bool:
        return (state.kind == "typevar" and state.reference is module.IndexKey) or any(
            contains_index_key(item) for item in state.arguments
        )

    assert contains_index_key(expected.type_state)
    assert matches


def test_ordinary_source_read_rejects_indexer_projection_without_scope() -> None:
    """A Callable alias candidate cannot retain its TypeVars outside ordinary read."""
    expected, _actual, _module, matches = _project_indexer_alias(ordinary=False)

    assert expected is ledger._SOURCE_DERIVATION_FAILED
    assert not matches


def test_ordinary_source_read_rejects_rebound_indexer_typevar(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An IndexKey replacement cannot be attached to the retained Callable alias."""
    module = importlib.import_module("polisyos.core.registry.generic")
    with monkeypatch.context() as change:
        change.setattr(module, "IndexKey", type(module.IndexKey)("IndexKey"))
        expected, _actual, _module, matches = _project_indexer_alias(ordinary=True)

    assert expected is ledger._SOURCE_DERIVATION_FAILED
    assert not matches
