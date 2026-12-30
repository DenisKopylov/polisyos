"""Verify current source for a frozen dataclass constant without constructor calls."""

from __future__ import annotations

import dataclasses
import importlib
import sys
from pathlib import Path

import pytest

from polisyos.runtime.quality import confidence_ledger as ledger

_MODULE = "polisyos.pdc._impl.gy_waist"
_EXPORT = "GY_N11_CONFIDENCE_CONTRACT_PROJECTION_OWNER"
_FAILURE = r"side-effecting direct source assignment is unresolved: .*\.GY_N11_CONFIDENCE_CONTRACT_PROJECTION_OWNER"


def _route(*, ordinary: bool = True) -> tuple[str, str, str | None] | None:
    """Resolve the selected source with the caller's current read context."""
    root = Path(__file__).resolve().parents[4]
    analysis = ledger._IntegrityAnalysisContext()
    active = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    selected = ledger._ORDINARY_SOURCE_READ.set(analysis) if ordinary else None
    try:
        route = ledger._source_module_direct_binding_route(
            root,
            _MODULE,
            _EXPORT,
            directory_entries={},
            source_index=ledger._AuthorityImportClosureSourceIndex({}, {}),
            visited=frozenset(),
        )
        analysis.assert_sources_unchanged()
        return route
    finally:
        if selected is not None:
            ledger._ORDINARY_SOURCE_READ.reset(selected)
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(active)


def test_frozen_owner_constant_reopens_from_current_source() -> None:
    """The exact nested rules and all field values are bound to their source."""
    if "_polisyos_loaded_host_v1" in sys.__dict__:
        pytest.skip("ordinary-source proof is unavailable inside a controlled host")

    assert _route() == ("symbol", _MODULE, _EXPORT)


def test_frozen_owner_constant_refuses_changed_nested_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A matching class cannot conceal changed nested dataclass fields."""
    if "_polisyos_loaded_host_v1" in sys.__dict__:
        pytest.skip("ordinary-source proof is unavailable inside a controlled host")

    module = importlib.import_module(_MODULE)
    original = module.GY_N11_CONFIDENCE_CONTRACT_PROJECTION_OWNER
    first = dataclasses.replace(original.exclusion_rules[0], reason="different_reason")
    replacement = dataclasses.replace(
        original, exclusion_rules=(first, *original.exclusion_rules[1:])
    )
    with monkeypatch.context() as change:
        change.setattr(module, _EXPORT, replacement)
        with pytest.raises(ledger.ConfidenceLedgerError, match=_FAILURE):
            _route()


def test_frozen_owner_constant_refuses_constructor_rebinding_without_calling_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The route fails before a rebound constructor could execute."""
    if "_polisyos_loaded_host_v1" in sys.__dict__:
        pytest.skip("ordinary-source proof is unavailable inside a controlled host")

    module = importlib.import_module(_MODULE)
    calls: list[object] = []

    def forbidden(**kwargs: object) -> object:
        calls.append(kwargs)
        raise AssertionError("constructor_must_not_run")

    with monkeypatch.context() as change:
        change.setattr(module, "GyArtifactProjectionOwner", forbidden)
        with pytest.raises(ledger.ConfidenceLedgerError, match=_FAILURE):
            _route()
    assert calls == []


def test_frozen_owner_constant_refuses_without_an_ordinary_read_context() -> None:
    """Source-shaped values need the active current-read projection boundary."""
    if "_polisyos_loaded_host_v1" in sys.__dict__:
        pytest.skip("ordinary-source proof is unavailable inside a controlled host")

    with pytest.raises(ledger.ConfidenceLedgerError, match=_FAILURE):
        _route(ordinary=False)


def test_frozen_owner_constant_refuses_inside_a_controlled_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A synthetic host marker cannot promote ordinary-source evidence."""
    if "_polisyos_loaded_host_v1" in sys.__dict__:
        pytest.skip("the controlled-host refusal is already active")

    with monkeypatch.context() as change:
        change.setitem(sys.__dict__, "_polisyos_loaded_host_v1", {})
        with pytest.raises(ledger.ConfidenceLedgerError, match=_FAILURE):
            _route()
