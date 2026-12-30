"""Prove inline generic dataclasses from the current ordinary source snapshot."""

from __future__ import annotations

import ast
import importlib
import sys
from pathlib import Path
from types import ModuleType

import pytest

from polisyos.runtime.quality import confidence_ledger as ledger

_CASES = (
    ("polisyos.common.migrations._engine", "LinearMigrationProfile"),
    ("polisyos.ir.artifacts.contracts", "ArtifactOwnerDeclaration"),
    ("polisyos.ir.artifacts.contracts", "OwnedArtifactRead"),
)


def _ordinary_inline_dataclass_matches(module: ModuleType, class_name: str) -> bool:
    """Run the full source-derived dataclass check in a fresh local context."""
    root = Path(ledger.__file__).resolve().parents[4]
    source_path = Path(module.__file__).resolve()
    relative = source_path.relative_to(root)
    analysis = ledger._IntegrityAnalysisContext()
    active_token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    read_token = ledger._ORDINARY_SOURCE_READ.set(analysis)
    try:
        assert ledger._ordinary_source_read_active()
        source_bytes = analysis.source_bytes(source_path)
        tree = analysis.source_tree(source_path)
        matches = [
            node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == class_name
        ]
        if len(matches) != 1:
            return False
        return ledger._source_python_dataclass_binding_supported(
            root,
            module.__name__,
            class_name,
            relative,
            tree,
            matches[0],
            expected_source_bytes=source_bytes,
            recorded_imports=None,
        )
    finally:
        ledger._ORDINARY_SOURCE_READ.reset(read_token)
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(active_token)


@pytest.mark.parametrize(("module_name", "class_name"), _CASES)
def test_ordinary_inline_generic_dataclass_replays_current_source(
    module_name: str, class_name: str
) -> None:
    """Accept the exact compiled TypeVars, Generic alias and dataclass fields."""
    if "_polisyos_loaded_host_v1" in sys.__dict__:
        pytest.skip("ordinary-source proof is unavailable inside a controlled host")

    module = importlib.import_module(module_name)
    assert _ordinary_inline_dataclass_matches(module, class_name)


def test_inline_generic_dataclass_refuses_without_active_ordinary_read() -> None:
    """A source-shaped class cannot supply the current-read binding context."""
    if "_polisyos_loaded_host_v1" in sys.__dict__:
        pytest.skip("ordinary-source proof is unavailable inside a controlled host")

    module = importlib.import_module(_CASES[0][0])
    root = Path(ledger.__file__).resolve().parents[4]
    source_path = Path(module.__file__).resolve()
    analysis = ledger._IntegrityAnalysisContext()
    active_token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        tree = analysis.source_tree(source_path)
        statement = next(
            node
            for node in tree.body
            if isinstance(node, ast.ClassDef) and node.name == _CASES[0][1]
        )
        assert not ledger._source_dataclass_inline_type_parameters_match(
            module,
            module.LinearMigrationProfile,
            source_path.relative_to(root),
            tree,
            statement,
            "dataclass",
        )
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(active_token)


def test_inline_generic_dataclass_refuses_when_host_marker_is_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ordinary proof cannot fill in controlled initialization history."""
    if "_polisyos_loaded_host_v1" in sys.__dict__:
        pytest.skip("ordinary-source proof is unavailable inside a controlled host")

    module = importlib.import_module(_CASES[0][0])
    root = Path(ledger.__file__).resolve().parents[4]
    source_path = Path(module.__file__).resolve()
    analysis = ledger._IntegrityAnalysisContext()
    active_token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    read_token = ledger._ORDINARY_SOURCE_READ.set(analysis)
    monkeypatch.setitem(sys.__dict__, "_polisyos_loaded_host_v1", {"test": True})
    try:
        tree = analysis.source_tree(source_path)
        statement = next(
            node
            for node in tree.body
            if isinstance(node, ast.ClassDef) and node.name == _CASES[0][1]
        )
        assert not ledger._ordinary_source_read_active()
        assert not ledger._source_python_dataclass_binding_supported(
            root,
            module.__name__,
            _CASES[0][1],
            source_path.relative_to(root),
            tree,
            statement,
            expected_source_bytes=analysis.source_bytes(source_path),
            recorded_imports=None,
        )
    finally:
        ledger._ORDINARY_SOURCE_READ.reset(read_token)
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(active_token)


@pytest.mark.parametrize(
    ("class_name", "module_name"),
    [
        ("LinearMigrationProfile", "polisyos.common.migrations._engine"),
        ("ArtifactOwnerDeclaration", "polisyos.ir.artifacts.contracts"),
    ],
)
def test_inline_generic_dataclass_refuses_changed_runtime_binding(
    monkeypatch: pytest.MonkeyPatch, class_name: str, module_name: str
) -> None:
    """A changed import or reordered runtime parameter cannot pass source replay."""
    if "_polisyos_loaded_host_v1" in sys.__dict__:
        pytest.skip("ordinary-source proof is unavailable inside a controlled host")

    module = importlib.import_module(module_name)
    if class_name == "LinearMigrationProfile":
        selected = module.LinearMigrationProfile
        monkeypatch.setattr(selected, "__type_params__", tuple(reversed(selected.__type_params__)))
    else:
        monkeypatch.setattr(module, "dataclass", object())

    assert not _ordinary_inline_dataclass_matches(module, class_name)


def test_inline_generic_dataclass_refuses_mutated_source_method_annotation_thunk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tampered method annotation thunk cannot borrow source replay evidence."""
    if "_polisyos_loaded_host_v1" in sys.__dict__:
        pytest.skip("ordinary-source proof is unavailable inside a controlled host")

    module = importlib.import_module("polisyos.ir.artifacts.contracts")
    method = module.ArtifactOwnerDeclaration.__post_init__
    assert method.__annotate__ is not None
    monkeypatch.setattr(method, "__annotate__", lambda _format=None: {})

    assert not _ordinary_inline_dataclass_matches(module, "ArtifactOwnerDeclaration")
