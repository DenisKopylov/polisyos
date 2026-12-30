"""Prove current protocol bindings without borrowing controlled import history."""

from __future__ import annotations

import ast
import contextlib
import importlib
import sys
from pathlib import Path

import pytest

from polisyos.runtime.quality import confidence_ledger as ledger


def _supports_database_backend(*, ordinary: bool = True) -> bool:
    """Run the finite source projection against the loaded backend protocol."""
    module = importlib.import_module("polisyos.core.security.db_backend")
    source_path = Path(module.__file__).resolve()
    root = Path(ledger.__file__).resolve().parents[4]
    relative = source_path.relative_to(root)
    source = source_path.read_bytes()
    tree = ast.parse(source, filename=str(source_path))
    statement = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "DatabaseBackend"
    )
    analysis = ledger._IntegrityAnalysisContext()
    analysis_token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    read_token = ledger._ORDINARY_SOURCE_READ.set(analysis) if ordinary else None
    try:
        return ledger._source_python_protocol_binding_supported(
            root,
            module.__name__,
            "DatabaseBackend",
            relative,
            tree,
            statement,
        )
    finally:
        if read_token is not None:
            ledger._ORDINARY_SOURCE_READ.reset(read_token)
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(analysis_token)


@pytest.mark.parametrize("ordinary", [True, False], ids=["ordinary-read", "no-read-scope"])
def test_database_backend_requires_current_read_scope(ordinary: bool) -> None:
    """A source-only check needs its explicit per-read integrity context."""
    if "_polisyos_loaded_host_v1" in sys.__dict__:
        pytest.skip("the focused check requires an ordinary process without an early host")

    assert _supports_database_backend(ordinary=ordinary) is ordinary


def test_database_backend_rejects_rebound_contextmanager_import(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The selected decorator must be the source-declared stdlib binding."""
    if "_polisyos_loaded_host_v1" in sys.__dict__:
        pytest.skip("the focused check requires an ordinary process without an early host")
    module = importlib.import_module("polisyos.core.security.db_backend")
    monkeypatch.setattr(module, "contextmanager", contextlib.asynccontextmanager)

    assert not _supports_database_backend()


def test_database_backend_rejects_rebound_runtime_protocol_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The live class must retain its source-derived runtime-checkable flag."""
    if "_polisyos_loaded_host_v1" in sys.__dict__:
        pytest.skip("the focused check requires an ordinary process without an early host")
    module = importlib.import_module("polisyos.core.security.db_backend")
    monkeypatch.setattr(module.DatabaseBackend, "_is_runtime_protocol", False)

    assert not _supports_database_backend()


def test_database_backend_rejects_rebound_contextmanager_method(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A valid wrapper for another method cannot stand in for this source slot."""
    if "_polisyos_loaded_host_v1" in sys.__dict__:
        pytest.skip("the focused check requires an ordinary process without an early host")
    module = importlib.import_module("polisyos.core.security.db_backend")
    monkeypatch.setattr(
        module.DatabaseBackend,
        "transaction",
        vars(module.DatabaseBackend)["tenant_scope"],
    )

    assert not _supports_database_backend()
