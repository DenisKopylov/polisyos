"""Verify the N11 adapter keeps source census separate from captured live code."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from polisyos.runtime.quality import confidence_ledger
from tools.quality.validation import layer3_gy_confidence_ledger_contract as adapter


def _write_source(root: Path, relative_path: str, content: bytes = b"# candidate\n") -> None:
    path = root / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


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

    captured = SimpleNamespace(canonical_first_party_direct_rows=lambda: (("n5", "retained"),))
    live = {"selected": selected}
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
        proof = {
            "schema": "test.n11.observed-execution.v1",
            "candidates": [
                {
                    "module": module_name,
                    "path": relative_path,
                    "state": "selected"
                    if (module_name, relative_path) in live["selected"]
                    else "not_invoked",
                    "non_invocation_basis": (
                        None
                        if (module_name, relative_path) in live["selected"]
                        else "owner_condition_and_complete_capture"
                    ),
                }
                for module_name, relative_path in closure
            ],
        }
        return json.dumps(proof, sort_keys=True, separators=(",", ":")), live["selected"]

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
    """Dormant candidates remain hash-bound while only observed code enters the manifest."""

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
            json.dumps({"schema": "test.n11.observed-execution.v1"}, sort_keys=True),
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
