"""Ordinary source reads bind NumPy classes to their installed native provider."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from types import ModuleType

import pytest

from polisyos.runtime.quality import confidence_ledger as ledger

_IMPORTER_NAME = "polisyos.ir.artifacts.io"


def _current_numpy_alias(provider: ModuleType) -> tuple[str, ...]:
    """Run the NumPy proof against the exact current importer source bytes."""
    importer = importlib.import_module(_IMPORTER_NAME)
    source_path = Path(vars(importer)["__file__"])
    analysis = ledger._IntegrityAnalysisContext()
    tree = analysis.source_tree(source_path)
    analysis_token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    ordinary_token = ledger._ORDINARY_SOURCE_READ.set(analysis)
    try:
        return ledger._current_numpy_alias(provider, tree, "np", _IMPORTER_NAME, analysis)
    finally:
        ledger._ORDINARY_SOURCE_READ.reset(ordinary_token)
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(analysis_token)


def test_ordinary_source_read_binds_selected_numpy_types() -> None:
    """The importer's bounded array and scalar reads resolve to native NumPy types."""
    if "_polisyos_loaded_host_v1" in sys.__dict__:
        pytest.skip("ordinary-source proof is unavailable inside a controlled host")

    numpy = importlib.import_module("numpy")
    assert ledger._ordinary_source_read_active() is False
    assert _current_numpy_alias(numpy) == ("generic", "ndarray")


def test_numpy_proof_refuses_without_an_ordinary_source_read() -> None:
    """A matching module and AST do not replace the live ordinary-read gate."""
    importer = importlib.import_module(_IMPORTER_NAME)
    numpy = importlib.import_module("numpy")
    analysis = ledger._IntegrityAnalysisContext()
    tree = analysis.source_tree(Path(vars(importer)["__file__"]))

    with pytest.raises(ValueError, match="ordinary_current_context_required"):
        ledger._current_numpy_alias(numpy, tree, "np", _IMPORTER_NAME, analysis)


def test_numpy_proof_refuses_mutated_provider_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    """A changed current module path cannot borrow the native module's identity."""
    if "_polisyos_loaded_host_v1" in sys.__dict__:
        pytest.skip("ordinary-source proof is unavailable inside a controlled host")

    numpy = importlib.import_module("numpy")
    with monkeypatch.context() as change:
        change.setattr(numpy, "__file__", str(Path(numpy.__file__).with_name("other.py")))
        with pytest.raises(ValueError, match="ordinary_numpy_install_boundary_not_established"):
            _current_numpy_alias(numpy)


@pytest.mark.parametrize("member", ["generic", "ndarray"])
def test_numpy_proof_refuses_mutated_selected_member(
    member: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each selected class must be the exact object exported by NumPy's extension."""
    if "_polisyos_loaded_host_v1" in sys.__dict__:
        pytest.skip("ordinary-source proof is unavailable inside a controlled host")

    numpy = importlib.import_module("numpy")
    with monkeypatch.context() as change:
        change.setattr(numpy, member, object())
        with pytest.raises(ValueError, match="ordinary_numpy_member_identity_not_established"):
            _current_numpy_alias(numpy)
