"""Bind Pydantic's model-post-init wrapper to its exact provider and source method."""

from __future__ import annotations

import functools
import sys
import types
from pathlib import Path

import pytest

from polisyos.core.contracts.runtime import AgentPipelineView
from polisyos.runtime.quality import confidence_ledger as ledger

_MODULE = sys.modules[AgentPipelineView.__module__]
_MODULE_NAME = AgentPipelineView.__module__
_SOURCE_PATH = Path(_MODULE.__file__).resolve()
_OWNER = AgentPipelineView


def _matches(function: types.FunctionType) -> bool:
    analysis = ledger._IntegrityAnalysisContext()
    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        slots = tuple(
            slot
            for slot in ledger._loader_owned_callable_slots(_SOURCE_PATH)
            if slot.owner_path == ("AgentPipelineView",) and slot.binding_name == "model_post_init"
        )
        assert len(slots) == 1
        (slot,) = slots
        _compiled, hashes = analysis.compiled_source_index(
            _SOURCE_PATH, optimize=sys.flags.optimize
        )
        expected_firstlineno = dict(slot.source_firstlinenos)["function"]
        _row, matched = ledger._loader_owned_slot_function_matches(
            function,
            slot=slot,
            module_name=_MODULE_NAME,
            source_path=_SOURCE_PATH,
            expected_hashes=hashes[slot.qualname],
            expected_firstlinenos=(expected_firstlineno,),
            module=_MODULE,
            loader_code_hashes=hashes,
        )
        analysis.assert_sources_unchanged()
        return matched
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)


def _cell(value: object) -> types.CellType:
    """Return one closure cell for a controlled wrapper mutation."""
    return (lambda: value).__closure__[0]


def test_real_agent_pipeline_view_post_init_wrapper_matches_its_source() -> None:
    """Pydantic's private-attribute wrapper retains the declared method exactly."""
    wrapper = vars(_OWNER)["model_post_init"]
    assert type(wrapper) is types.FunctionType
    assert _matches(wrapper)


def test_model_post_init_rejects_an_unrelated_wrapping_function(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Matching ``__wrapped__`` metadata cannot replace Pydantic's implementation."""
    wrapper = vars(_OWNER)["model_post_init"]
    terminal = wrapper.__wrapped__

    @functools.wraps(terminal)
    def unrelated(self: object, context: object) -> None:
        terminal(self, context)

    with monkeypatch.context() as change:
        change.setattr(_OWNER, "model_post_init", unrelated)
        assert not _matches(unrelated)


def test_model_post_init_rejects_a_provider_wrapper_with_a_foreign_closure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The provider's code is insufficient when its target cell was replaced."""
    wrapper = vars(_OWNER)["model_post_init"]
    terminal = wrapper.__wrapped__
    replacement = types.FunctionType(
        wrapper.__code__,
        wrapper.__globals__,
        wrapper.__name__,
        wrapper.__defaults__,
        (_cell(object()),),
    )
    functools.update_wrapper(replacement, terminal)
    with monkeypatch.context() as change:
        change.setattr(_OWNER, "model_post_init", replacement)
        assert not _matches(replacement)


def test_model_post_init_rejects_a_replaced_provider_initializer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The wrapper is not accepted when its Pydantic initializer binding drifts."""
    provider = sys.modules["pydantic._internal._model_construction"]

    def unrelated_initializer(*_args: object, **_kwargs: object) -> None:
        return None

    with monkeypatch.context() as change:
        change.setattr(provider, "init_private_attributes", unrelated_initializer)
        wrapper = vars(_OWNER)["model_post_init"]
        assert type(wrapper) is types.FunctionType
        assert not _matches(wrapper)


@pytest.mark.parametrize("clear_attributes", [False, True])
def test_model_post_init_requires_private_attribute_initialization(
    monkeypatch: pytest.MonkeyPatch, clear_attributes: bool
) -> None:
    """A bare source method drops initialization even if its code still matches."""
    terminal = vars(_OWNER)["model_post_init"].__wrapped__
    with monkeypatch.context() as change:
        change.setattr(_OWNER, "model_post_init", terminal)
        if clear_attributes:
            change.setattr(_OWNER, "__private_attributes__", {})
        assert not _matches(terminal)


def test_model_post_init_rejects_a_missing_private_attribute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keeping a real wrapper does not justify a partial private field set."""
    attributes = vars(_OWNER)["__private_attributes__"].copy()
    attributes.pop("_verified_cost_event_basis_sha256")
    with monkeypatch.context() as change:
        change.setattr(_OWNER, "__private_attributes__", attributes)
        assert not _matches(vars(_OWNER)["model_post_init"])
