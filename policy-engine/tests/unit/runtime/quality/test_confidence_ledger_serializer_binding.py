"""Check the retained serializer links used by manifest profile readers and writers."""

from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from types import ModuleType

_PROVIDER = "polisyos.common.serialization"
_CONSUMERS = (
    "polisyos.common.canonical_profile",
    "polisyos.core.artifacts._manifest_lifecycle",
    "polisyos.core.artifacts._transfer_ops",
)
_SYMBOL = "fast_json_dumps_bytes"


def _root_relative_module_file(module: ModuleType, root: Path) -> str:
    assert module.__file__ is not None
    return Path(module.__file__).relative_to(root).as_posix()


def test_profile_serializer_route_refuses_second_module_scope_binding(tmp_path: Path) -> None:
    """A second assignment is ambiguous even when it preserves the first value."""
    from polisyos.runtime.quality import confidence_ledger as ledger

    product = Path(__file__).resolve().parents[4]
    relative = Path("src/polisyos/common/serialization/__init__.py")
    original = (product / relative).read_bytes()
    candidate = tmp_path / relative
    candidate.parent.mkdir(parents=True)
    candidate.write_bytes(original)

    def route() -> tuple[str, str, str | None] | None:
        return ledger._source_module_direct_binding_route(
            tmp_path,
            _PROVIDER,
            _SYMBOL,
            directory_entries={},
            source_index=ledger._AuthorityImportClosureSourceIndex({}, {}),
            visited=frozenset(),
        )

    assert route() == ("symbol", _PROVIDER, _SYMBOL)
    candidate.write_bytes(original + f"\n{_SYMBOL} = {_SYMBOL}\n".encode())
    with pytest.raises(
        ledger.ConfidenceLedgerError,
        match=r"rebound direct source export: polisyos\.common\.serialization",
    ):
        route()


@pytest.mark.integration
@pytest.mark.parametrize("consumers_first", [False, True], ids=["ledger-first", "consumers-first"])
def test_retained_profile_serializer_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, consumers_first: bool
) -> None:
    """Read genuine CAS output and require the captured initializer of each consumer."""
    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")

    ledger_name = "polisyos.runtime.quality.confidence_ledger"
    if not consumers_first:
        importlib.import_module(ledger_name)
    provider = importlib.import_module(_PROVIDER)
    consumers = tuple(importlib.import_module(name) for name in _CONSUMERS)
    from polisyos.core.artifacts import FileSystemCAS, PutOptions
    from polisyos.runtime.quality import confidence_ledger as ledger

    host.handoff_if_ready()
    root = ledger._loaded_policy_engine_root()
    analysis = ledger._IntegrityAnalysisContext()
    observed = ledger._n5_locked_optional_imports(root, analysis)
    assert observed is not None, sys.__dict__["_polisyos_loaded_host_v1"]["last_owner_diagnostic"]

    closure = tuple(
        (module.__name__, _root_relative_module_file(module, root))
        for module in (provider, *consumers)
    )
    exported = observed.capture.completed_binding(_PROVIDER, _SYMBOL)
    assert exported is vars(provider)[_SYMBOL]
    assert all(vars(consumer)[_SYMBOL] is exported for consumer in consumers)

    # The admitted source checkout reads the real initializer records before
    # projecting a deployment identity.
    held_bindings: list[tuple[object, ...]] = []
    held, selected = ledger._observed_source_execution_projection(
        root, closure, n5_recorded_optional_imports=observed, retained_bindings=held_bindings
    )
    assert selected == closure
    bindings = json.loads(held)["initializer_bindings"]
    [serializer] = [row for row in bindings if row[:2] == [_PROVIDER, _SYMBOL]]
    assert {tuple(binding) for binding in serializer[3]} == {
        (consumer, _SYMBOL) for consumer in _CONSUMERS
    }
    retained_exports = [row[-2:] for row in held_bindings if row[3] == _SYMBOL]
    assert len(retained_exports) == len(_CONSUMERS)
    assert all(value is exported and original is exported for value, original in retained_exports)

    def project(
        recorded: ledger._N5LockedOptionalImports | None,
    ) -> tuple[str, tuple[tuple[str, str], ...]]:
        return ledger._source_facade_runtime_projection(
            root, closure, n5_recorded_optional_imports=recorded
        )

    token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    try:
        projection, _ = project(observed)
        serializer = next(
            row
            for row in json.loads(projection)["bindings"]
            if row["facade"] == row["provider"] == _PROVIDER and row["attribute"] == _SYMBOL
        )
        assert serializer["selected"] == "true"
        assert {row["module"] for row in serializer["importers"]} == set(_CONSUMERS)
        expected = {
            (consumer, _SYMBOL): ((consumer, _PROVIDER, _SYMBOL, _SYMBOL),)
            for consumer in _CONSUMERS
        }
        assert {
            (consumer, symbol): tuple((edge[0], *edge[3:]) for edge in edges)
            for consumer, symbol, edges in observed.canonical_first_party_direct_rows()
            if symbol == _SYMBOL
        } == expected

        failure = r"unreconciled package initializer effect: polisyos\.common\.serialization"
        with pytest.raises(ledger.ConfidenceLedgerError, match=failure):
            project(None)
        for consumer in _CONSUMERS:
            with monkeypatch.context() as change:
                change.delitem(observed.events, (consumer, _PROVIDER))
                with pytest.raises(ledger.ConfidenceLedgerError, match=failure) as refused:
                    project(observed)
                assert (
                    str(refused.value.__cause__) == "n5_optional_initializer_edge_not_established"
                )
        assert project(observed)[0] == projection
    finally:
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)

    store = FileSystemCAS(tmp_path / "cas")
    payload = b'{"value":11}'
    ref = store.put_bytes(
        payload, PutOptions(kind="test.profile_serializer_binding", media_type="application/json")
    )
    assert FileSystemCAS(tmp_path / "cas").get_bytes(ref) == payload
    manifest = store.get_manifest(ref)
    assert manifest.artifact_id == ref.artifact_id
    assert manifest.kind == "test.profile_serializer_binding"
