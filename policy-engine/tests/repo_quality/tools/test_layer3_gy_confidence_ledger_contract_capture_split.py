"""Verify the N11 adapter keeps source census separate from captured live code."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from polisyos.runtime.quality import confidence_ledger
from tools.quality.validation import layer3_gy_confidence_ledger_contract as adapter


def _write_source(root: Path, relative_path: str, content: bytes = b"# candidate\n") -> None:
    path = root / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


_CAPTURE_UNEXECUTED_PROBE = r"""
import hashlib
import importlib
import pathlib
import sys

sys.path.insert(0, sys.argv[1])
from tools.loaded_execution_capture import CaptureError, ExpectedSource, SourceExecutionCapture

root = pathlib.Path(sys.argv[2])
mode = sys.argv[3]
package = "capture_n11_optional"
consumer = package + ".consumer"
optional = package + ".optional_reset_bank"
files = {
    package: (package + "/__init__.py", b""),
    consumer: (package + "/consumer.py", b"value = 'consumer'\n"),
    optional: (package + "/optional_reset_bank.py", b"value = 'optional'\n"),
}
for relative, content in files.values():
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
expected = {
    name: ExpectedSource(relative, hashlib.sha256(content).hexdigest())
    for name, (relative, content) in files.items()
}
static_census = tuple(sorted(expected.items()))
capture = SourceExecutionCapture(root, expected)
capture.install()
sys.path.insert(0, str(root))

if mode == "unexecuted":
    importlib.import_module(consumer)
    assert optional in dict(static_census)
    assert optional not in sys.modules
    capture.assert_unexecuted(frozenset({optional}))
    assert capture.completed(consumer).module is sys.modules[consumer]
elif mode == "removed":
    imported = importlib.import_module(optional)
    assert capture.completed(optional).module is imported
    sys.modules.pop(optional)
    try:
        capture.assert_unexecuted(frozenset({optional}))
    except CaptureError as exc:
        assert str(exc) == "capture_inactive_module_observed"
    else:
        raise AssertionError("a removed completed importer was accepted as unexecuted")
else:
    raise AssertionError(f"unexpected mode: {mode}")
"""


def _run_capture_unexecuted_probe(tmp_path: Path, mode: str) -> subprocess.CompletedProcess[str]:
    product_root = Path(__file__).resolve().parents[3]
    return subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            "-B",
            "-c",
            _CAPTURE_UNEXECUTED_PROBE,
            str(product_root),
            str(tmp_path),
            mode,
        ],
        capture_output=True,
        check=False,
        text=True,
        timeout=20,
    )


def _retained_projection_fixture(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    closure: tuple[tuple[str, str], ...],
    selected: tuple[tuple[str, str], ...],
) -> tuple[
    list[tuple[tuple[str, str], ...]],
    list[tuple[tuple[str, str], ...]],
    dict[str, tuple[tuple[str, str], ...]],
]:
    """Install the adapter boundary with a capture object and exact source bytes."""

    for _module_name, relative_path in closure:
        _write_source(root, relative_path)

    unexecuted_requests: list[frozenset[str]] = []
    recorder = SimpleNamespace(
        assert_unexecuted=lambda required_modules: unexecuted_requests.append(required_modules)
    )
    captured = SimpleNamespace(
        canonical_first_party_direct_rows=lambda: (("n5", "retained"),),
        capture=recorder,
    )
    live: dict[str, object] = {"selected": selected, "unexecuted_requests": unexecuted_requests}
    manifest_requests: list[tuple[tuple[str, str], ...]] = []
    observed_code_requests: list[tuple[tuple[str, str], ...]] = []

    monkeypatch.setattr(adapter, "_owner_source_closure", lambda _root: closure)
    monkeypatch.setattr(
        confidence_ledger,
        "_n5_locked_optional_imports",
        lambda _root, _analysis: captured,
    )

    def reconcile(
        _root: Path,
        _analysis: object,
        candidate: tuple[tuple[str, str], ...],
        *,
        n5_optional_imports: object,
    ) -> tuple[tuple[tuple[str, str], ...], tuple[dict[str, object], ...]]:
        assert n5_optional_imports is captured
        return candidate, ({"edge": ["n5", "retained"], "proof": {"same_capture": True}},)

    monkeypatch.setattr(adapter, "_reconcile_n11_optional_import_closure", reconcile)

    def observe(
        _root: Path,
        candidate: tuple[tuple[str, str], ...],
        *,
        n5_recorded_optional_imports: object,
    ) -> tuple[str, tuple[tuple[str, str], ...]]:
        assert candidate == closure
        assert n5_recorded_optional_imports is captured
        selected_live = live["selected"]
        assert type(selected_live) is tuple
        unexecuted_sources = sorted(set(dict(closure)).difference(dict(selected_live)))
        if unexecuted_sources:
            n5_recorded_optional_imports.capture.assert_unexecuted(
                frozenset(unexecuted_sources)
            )
        proof = {
            "schema": "test.n11.observed-execution.v1",
            "selected_sources": selected_live,
            "unexecuted_sources": unexecuted_sources,
            "candidates": [
                {
                    "module": module_name,
                    "path": relative_path,
                    "state": "selected"
                    if (module_name, relative_path) in selected_live
                    else "unexecuted",
                    "non_invocation_basis": (
                        None
                        if (module_name, relative_path) in selected_live
                        else "capture_asserted_unexecuted"
                    ),
                }
                for module_name, relative_path in closure
            ],
        }
        live["proof"] = proof
        return json.dumps(proof, sort_keys=True, separators=(",", ":")), selected_live

    monkeypatch.setattr(
        confidence_ledger,
        "_observed_source_execution_projection",
        observe,
        raising=False,
    )
    monkeypatch.setattr(
        confidence_ledger,
        "_import_authority_closure_modules",
        lambda _closure: pytest.fail("retained capture must not import every source candidate"),
    )
    monkeypatch.setattr(
        confidence_ledger,
        "_source_facade_runtime_projection",
        lambda *_args, **_kwargs: pytest.fail("retained capture uses observed binding proof"),
    )

    def loaded_manifest(
        _root: Path,
        runtime_closure: tuple[tuple[str, str], ...],
    ) -> tuple[str, bool]:
        manifest_requests.append(runtime_closure)
        raise AssertionError("retained capture must use independent observed-code reconciliation")

    monkeypatch.setattr(confidence_ledger, "_loaded_code_manifest", loaded_manifest)

    def observed_code_manifest(
        _root: Path,
        runtime_closure: tuple[tuple[str, str], ...],
        _analysis: object,
    ) -> tuple[str, bool]:
        observed_code_requests.append(runtime_closure)
        rows = {
            module_name: {
                "relative_path": relative_path,
                "source_hash": adapter._file_sha256(root / relative_path),
                "identity_rule": "canonical-source-execution/1",
                "compiled_code": "independently_reconciled",
            }
            for module_name, relative_path in runtime_closure
        }
        return json.dumps(rows, sort_keys=True, separators=(",", ":")), True

    monkeypatch.setattr(
        confidence_ledger,
        "_observed_code_manifest",
        observed_code_manifest,
    )
    monkeypatch.setattr(
        confidence_ledger,
        "_python_runtime_manifest",
        lambda: {"profile": "adapter-unit-test"},
    )
    return manifest_requests, observed_code_requests, live


def test_retained_capture_binds_full_source_census_and_selected_live_subset(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unexecuted candidates remain hash-bound while only observed code enters the manifest."""

    closure = (
        ("tools._probe_consumer", "tools/_probe_consumer.py"),
        ("tools._probe_optional", "tools/_probe_optional.py"),
    )
    selected = (closure[0],)
    manifest_requests, observed_code_requests, live = _retained_projection_fixture(
        tmp_path,
        monkeypatch,
        closure,
        selected,
    )

    first_digest, first_census, first_hashes = adapter._owner_source_runtime_projection(tmp_path)
    assert first_census == closure
    assert set(first_hashes) == {module_name for module_name, _path in closure}
    assert first_hashes == {
        module_name: adapter._file_sha256(tmp_path / relative_path)
        for module_name, relative_path in closure
    }
    assert manifest_requests == []
    assert observed_code_requests == [selected]

    # A later selected route must produce a distinct cache identity even when
    # the source census and proof schema are unchanged.
    live["selected"] = closure
    second_digest, second_census, second_hashes = adapter._owner_source_runtime_projection(tmp_path)
    assert second_census == closure
    assert second_hashes == first_hashes
    assert manifest_requests == []
    assert observed_code_requests == [selected, closure]
    assert second_digest != first_digest


def test_unexecuted_optional_source_stays_in_full_census_with_distinct_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An absent optional importer remains source-bound and is explicitly unexecuted."""

    closure = (
        (
            "polisyos.scientist.methods.search.strategies._deps",
            "src/polisyos/scientist/methods/search/strategies/_deps.py",
        ),
        (
            "polisyos.scientist.methods.search.strategies.bayesian",
            "src/polisyos/scientist/methods/search/strategies/bayesian.py",
        ),
    )
    selected = (closure[0],)
    _manifest_requests, observed_code_requests, live = _retained_projection_fixture(
        tmp_path,
        monkeypatch,
        closure,
        selected,
    )

    _digest, census, source_hashes = adapter._owner_source_runtime_projection(tmp_path)

    assert census == closure
    assert set(source_hashes) == {module_name for module_name, _path in closure}
    assert source_hashes == {
        module_name: adapter._file_sha256(tmp_path / relative_path)
        for module_name, relative_path in closure
    }
    assert live["unexecuted_requests"] == [frozenset({closure[1][0]})]
    proof = live["proof"]
    assert type(proof) is dict
    assert proof["selected_sources"] == selected
    assert proof["unexecuted_sources"] == [closure[1][0]]
    assert proof["candidates"][1]["state"] == "unexecuted"
    assert observed_code_requests == [selected]


def test_observed_source_proof_rejects_missing_unexecuted_complement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A selected subset cannot silently erase absent static candidates."""

    closure = (
        (
            "polisyos.scientist.methods.search.strategies._deps",
            "src/polisyos/scientist/methods/search/strategies/_deps.py",
        ),
        (
            "polisyos.scientist.methods.search.strategies.bayesian",
            "src/polisyos/scientist/methods/search/strategies/bayesian.py",
        ),
    )
    selected = (closure[0],)
    manifest_requests, observed_code_requests, _live = _retained_projection_fixture(
        tmp_path,
        monkeypatch,
        closure,
        selected,
    )

    def incomplete_proof(
        _root: Path,
        candidate: tuple[tuple[str, str], ...],
        *,
        n5_recorded_optional_imports: object,
    ) -> tuple[str, tuple[tuple[str, str], ...]]:
        assert candidate == closure
        assert n5_recorded_optional_imports is not None
        return (
            json.dumps(
                {
                    "schema": "test.n11.observed-execution.v1",
                    "selected_sources": selected,
                    "unexecuted_sources": [],
                },
                sort_keys=True,
                separators=(",", ":"),
            ),
            selected,
        )

    monkeypatch.setattr(
        confidence_ledger,
        "_observed_source_execution_projection",
        incomplete_proof,
    )
    with pytest.raises(adapter.OwnerProjectionError) as failure:
        adapter._owner_source_runtime_projection(tmp_path)

    assert failure.value.code == "owner_source_inactive_complement_invalid"
    assert manifest_requests == []
    assert observed_code_requests == []


def test_capture_distinguishes_never_executed_from_removed_completed_importer(
    tmp_path: Path,
) -> None:
    """Only a positively checked never-started module can be unexecuted."""

    unexecuted = _run_capture_unexecuted_probe(tmp_path / "unexecuted", "unexecuted")
    assert unexecuted.returncode == 0, unexecuted.stderr

    removed = _run_capture_unexecuted_probe(tmp_path / "removed", "removed")
    assert removed.returncode == 0, removed.stderr


def test_retained_capture_rejects_live_member_outside_full_source_census(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A forged selected subset cannot add code outside the exact candidate denominator."""

    closure = (("tools._probe_consumer", "tools/_probe_consumer.py"),)
    manifest_requests, observed_code_requests, _live = _retained_projection_fixture(
        tmp_path,
        monkeypatch,
        closure,
        (("tools._outside", "tools/_outside.py"),),
    )

    with pytest.raises(adapter.OwnerProjectionError) as failure:
        adapter._owner_source_runtime_projection(tmp_path)

    assert failure.value.code == "owner_source_execution_member_outside_census"
    assert manifest_requests == []
    assert observed_code_requests == []


def test_retained_capture_refusal_preserves_unresolved_binding_as_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A capture that cannot establish execution never becomes a dormant-source pass."""

    closure = (("tools._probe_consumer", "tools/_probe_consumer.py"),)
    _retained_projection_fixture(
        tmp_path,
        monkeypatch,
        closure,
        closure,
    )

    def unresolved(
        _root: Path,
        _closure: tuple[tuple[str, str], ...],
        *,
        n5_recorded_optional_imports: object,
    ) -> tuple[str, tuple[tuple[str, str], ...]]:
        del n5_recorded_optional_imports
        raise confidence_ledger.ConfidenceLedgerError(
            "n11_source_execution_not_established",
            "the candidate has no complete non-invocation discriminator",
        )

    monkeypatch.setattr(
        confidence_ledger,
        "_observed_source_execution_projection",
        unresolved,
    )
    with pytest.raises(adapter.OwnerProjectionError) as failure:
        adapter._owner_source_runtime_projection(tmp_path)

    assert failure.value.code == "owner_source_runtime_binding_mismatch"
    assert failure.value.detail == (
        "n11_source_execution_not_established: "
        "the candidate has no complete non-invocation discriminator"
    )


def test_retained_capture_refuses_source_change_before_projection_returns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A source mutation after census discovery invalidates the whole pass."""

    closure = (("tools._probe_consumer", "tools/_probe_consumer.py"),)
    _retained_projection_fixture(
        tmp_path,
        monkeypatch,
        closure,
        closure,
    )

    def changed_source(
        _root: Path,
        _candidate: tuple[tuple[str, str], ...],
        *,
        n5_recorded_optional_imports: object,
    ) -> tuple[str, tuple[tuple[str, str], ...]]:
        assert n5_recorded_optional_imports is not None
        _write_source(tmp_path, closure[0][1], b"# changed during projection\n")
        return (
            json.dumps(
                {
                    "schema": "test.n11.observed-execution.v1",
                    "selected_sources": closure,
                    "unexecuted_sources": [],
                },
                sort_keys=True,
            ),
            closure,
        )

    monkeypatch.setattr(
        confidence_ledger,
        "_observed_source_execution_projection",
        changed_source,
    )
    with pytest.raises(adapter.OwnerProjectionError) as failure:
        adapter._owner_source_runtime_projection(tmp_path)

    assert failure.value.code == "owner_source_runtime_binding_mismatch"
    assert "repository source changed during integrity analysis" in failure.value.detail


def test_retained_observed_code_mismatch_blocks_projection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A false independent code reconciliation refuses before an owner result exists."""

    closure = (("tools._probe_consumer", "tools/_probe_consumer.py"),)
    manifest_requests, observed_code_requests, _live = _retained_projection_fixture(
        tmp_path,
        monkeypatch,
        closure,
        closure,
    )
    monkeypatch.setattr(
        confidence_ledger,
        "_observed_code_manifest",
        lambda *_args: ("{}", False),
    )

    with pytest.raises(adapter.OwnerProjectionError) as failure:
        adapter._owner_source_runtime_projection(tmp_path)

    assert failure.value.code == "owner_source_runtime_code_mismatch"
    assert manifest_requests == []
    assert observed_code_requests == []


def test_deferred_capture_failure_never_falls_back_to_cold_imports(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing deferred host capture cannot trigger eager source-census imports."""

    closure = (("tools._probe_consumer", "tools/_probe_consumer.py"),)
    manifest_requests, observed_code_requests, _live = _retained_projection_fixture(
        tmp_path,
        monkeypatch,
        closure,
        closure,
    )
    calls: list[str] = []
    monkeypatch.setattr(confidence_ledger, "_IMPORT_TIME_HOST_CAPTURE_DEFERRED", True)
    monkeypatch.setattr(
        confidence_ledger,
        "_require_import_time_identity_snapshot",
        lambda: calls.append("identity"),
    )
    monkeypatch.setattr(
        confidence_ledger,
        "_handoff_completed_owner",
        lambda: calls.append("handoff"),
    )
    monkeypatch.setattr(
        confidence_ledger,
        "_n5_locked_optional_imports",
        lambda _root, _analysis: (calls.append("n5"), None)[1],
    )

    with pytest.raises(adapter.OwnerProjectionError) as failure:
        adapter._owner_source_runtime_projection(tmp_path)

    assert failure.value.code == "owner_source_execution_capture_unavailable"
    assert calls == ["identity", "handoff", "n5"]
    assert manifest_requests == []
    assert observed_code_requests == []
