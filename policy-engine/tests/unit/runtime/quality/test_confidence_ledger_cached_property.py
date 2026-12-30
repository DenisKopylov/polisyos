"""Bind cached graph projections to the declared loader and property functions."""

from __future__ import annotations

import functools
import json
from pathlib import Path

import pytest

from polisyos.ir.analytics import causal_graph
from polisyos.runtime.quality import confidence_ledger as ledger

_ROOT = Path(__file__).resolve().parents[4]
_CLOSURE = (
    (causal_graph.__name__, Path(causal_graph.__file__).resolve().relative_to(_ROOT).as_posix()),
)


@pytest.mark.parametrize("name", ["_kuzu_node_rows_json", "_kuzu_edge_rows_json"])
def test_cached_graph_property_reopens_exact_source_without_evaluation(name: str) -> None:
    """A cached getter remains visible to both callable and source censuses."""
    manifest, consistent = ledger._loaded_code_manifest(_ROOT, _CLOSURE)
    row = json.loads(manifest)[causal_graph.__name__]
    qualname = f"CausalGraphModel.{name}"
    assert row["loader_owned_callable_slots"][qualname]["matches_loader_slot"]
    assert row["live_defined_code"][qualname]["matches_loader"]
    assert consistent


@pytest.mark.parametrize("mutation", ["name", "getter", "descriptor", "provider", "export"])
def test_unrelated_cached_property_cannot_replace_a_declared_graph_projection(
    monkeypatch: pytest.MonkeyPatch, mutation: str
) -> None:
    """An equivalent public name alone does not prove the owner or its getter."""
    model = causal_graph.CausalGraphModel
    name = "_kuzu_node_rows_json"
    descriptor = vars(model)[name]
    other = vars(model)["_kuzu_edge_rows_json"]

    def forbidden_getter(*_args: object) -> None:
        pytest.fail("an unverified descriptor ran")

    with monkeypatch.context() as change:
        if mutation == "name":
            change.setattr(descriptor, "attrname", other.attrname)
        elif mutation == "getter":
            change.setattr(descriptor, "func", forbidden_getter)
        elif mutation == "descriptor":
            change.setattr(model, name, property(descriptor.func))
        elif mutation == "provider":
            change.setattr(functools.cached_property, "__get__", forbidden_getter)
        else:
            change.setattr(causal_graph, "cached_property", property)
        manifest, consistent = ledger._loaded_code_manifest(_ROOT, _CLOSURE)
    row = json.loads(manifest)[causal_graph.__name__]
    assert not row["loader_owned_callable_slots"][f"CausalGraphModel.{name}"]["matches_loader_slot"]
    assert not consistent
