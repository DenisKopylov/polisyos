"""Exercise bounded owner reads before raw artifact surface admission."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from polisyos.core.artifacts import (
    CanonInfo,
    CoreJsonReadBoundsRefusalError,
    FileSystemCAS,
    InputRef,
    PutOptions,
    read_core_manifest_profile_bounded,
)
from polisyos.runtime.http.errors import RuntimeHTTPError
from polisyos.runtime.http.routes.artifacts import _bounded_raw_payload, _BoundedRawAdmissionStore


def _selected(store: FileSystemCAS, payload: bytes):
    ref = store.put_bytes(
        payload,
        PutOptions(kind="test.raw_bounded", media_type="text/plain"),
        return_selected_profile=True,
    )
    return ref, read_core_manifest_profile_bounded(
        store, ref, max_manifest_bytes=1024 * 1024, allow_profile_absent=True
    )


def test_raw_admission_does_not_copy_a_complete_buffer_to_scan_it(tmp_path: Path) -> None:
    """Measure the raw payload including the JSON pre-decode capacity pass."""
    import tracemalloc

    store = FileSystemCAS(tmp_path / "cas")
    payload = b'{"name":"' + b"x" * (3 * 1024**2) + b'"}'
    _, manifest_read = _selected(store, payload)
    owned_trace = not tracemalloc.is_tracing()
    if owned_trace:
        tracemalloc.start()
    try:
        before, _ = tracemalloc.get_traced_memory()
        tracemalloc.reset_peak()
        result, observed = _bounded_raw_payload(store, manifest_read, limit=len(payload))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        if owned_trace:
            tracemalloc.stop()
    assert result == payload and observed == len(payload)
    # Includes file buffers, transient chunks and BytesIO growth slack.
    assert peak - before < len(payload) * 1.6


def test_exact_bounded_read_and_consumer_verifier_do_not_use_get_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    payload = b"artifact data\n" * 20_000
    ref, manifest_read = _selected(store, payload)
    json_ref = store.put_json(
        {"foo": "bar"},
        PutOptions(kind="test.declared", media_type="application/json", canon=CanonInfo()),
        return_selected_profile=True,
    )
    json_payload = store.get_bytes(json_ref)

    def forbid_unbounded(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("unbounded get_bytes must not be used")

    monkeypatch.setattr(store, "get_bytes", forbid_unbounded)
    result, observed = _bounded_raw_payload(store, manifest_read, limit=len(payload))
    assert result == payload and observed == len(payload)

    gate_store = _BoundedRawAdmissionStore(store, limit=len(payload), initial_read_bytes=observed)
    assert gate_store.get_bytes(ref) == payload
    input_ref = InputRef(
        artifact_id=ref.artifact_id,
        role="test",
        manifest_profile_sha256=ref.manifest_profile_sha256,
    )
    with pytest.raises(CoreJsonReadBoundsRefusalError, match="canon_profile_absent"):
        gate_store.get_bytes(input_ref)
    json_input_ref = InputRef(
        artifact_id=json_ref.artifact_id,
        role="test",
        manifest_profile_sha256=json_ref.manifest_profile_sha256,
    )
    assert gate_store.get_bytes(json_input_ref) == json_payload
    assert gate_store.verify(ref).ok  # type: ignore[union-attr]
    assert gate_store.observed_payload_bytes >= 3 * len(payload) + len(json_payload)


def test_oversize_is_refused_before_owner_opens_blob(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    _ref, manifest_read = _selected(store, b"abcd")

    def forbid_open(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("oversize selected blob must not be opened")

    monkeypatch.setattr(store, "open_member_bounded", forbid_open)
    with pytest.raises(RuntimeHTTPError) as refused:
        _bounded_raw_payload(store, manifest_read, limit=3)
    assert refused.value.status_code == 413
    assert refused.value.code == "artifact_raw_admission_capacity_exceeded"
    assert refused.value.extensions is not None
    assert refused.value.extensions["observed_payload_bytes"] == 0


def test_misbehaving_owner_cannot_append_more_than_requested_capacity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    _ref, manifest_read = _selected(store, b"abcd")

    class OverlargeChunk:
        def __enter__(self) -> OverlargeChunk:
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

        def read(self, _size: int) -> bytes:
            return b"abcde"

    monkeypatch.setattr(store, "open_member_bounded", lambda *_a, **_kw: OverlargeChunk())
    with pytest.raises(RuntimeHTTPError) as refused:
        _bounded_raw_payload(store, manifest_read, limit=4)
    assert refused.value.code == "artifact_raw_admission_capacity_exceeded"
    assert refused.value.extensions is not None
    assert refused.value.extensions["observed_payload_bytes"] == 5


@pytest.mark.parametrize(
    ("payload", "setting", "capacity"),
    [
        (b"[[[0]]]", "POLISYOS_RUNTIME_RAW_JSON_MAX_DEPTH", "2"),
        ("[[[0]]]".encode("utf-16"), "POLISYOS_RUNTIME_RAW_JSON_MAX_DEPTH", "2"),
        (b"[0,1,2]", "POLISYOS_RUNTIME_RAW_JSON_MAX_ELEMENTS", "3"),
    ],
)
def test_json_structure_is_limited_before_semantic_decoding(
    payload: bytes,
    setting: str,
    capacity: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    _ref, manifest_read = _selected(store, payload)
    monkeypatch.setenv(setting, capacity)
    with pytest.raises(RuntimeHTTPError) as refused:
        _bounded_raw_payload(store, manifest_read, limit=len(payload))
    assert refused.value.status_code == 413
    assert refused.value.code == "artifact_raw_structure_capacity_exceeded"
    assert refused.value.extensions is not None
    assert refused.value.extensions["observed_payload_bytes"] == len(payload)


def test_non_utf8_bytes_are_not_misrepresented_as_json(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    payload = b"\xff opaque bytes"
    _ref, manifest_read = _selected(store, payload)
    actual, observed = _bounded_raw_payload(store, manifest_read, limit=len(payload))
    assert actual == payload and observed == len(payload)


def test_late_blob_mutation_prevents_any_admitted_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    payload = b"late mutation\n" * 20_000
    ref, manifest_read = _selected(store, payload)
    blob, _manifest = store._paths(ref.artifact_id)
    original_open = store.open_member_bounded

    def mutate_after_first_chunk(*args: Any, **kwargs: Any) -> Any:
        attempt = original_open(*args, **kwargs)

        class Attempt:
            def __enter__(self) -> Any:
                source = attempt.__enter__()
                read = source.read
                changed = False

                def mutate(size: int) -> bytes:
                    nonlocal changed
                    result = read(size)
                    if not changed:
                        changed = True
                        with blob.open("r+b") as writer:
                            writer.seek(-1, 2)
                            writer.write(b"!")
                    return result

                source.read = mutate
                return source

            def __exit__(self, *exit_args: Any) -> Any:
                return attempt.__exit__(*exit_args)

        return Attempt()

    monkeypatch.setattr(store, "open_member_bounded", mutate_after_first_chunk)
    with pytest.raises(RuntimeHTTPError) as refused:
        _bounded_raw_payload(store, manifest_read, limit=len(payload))
    assert refused.value.status_code == 409
    assert refused.value.code == "artifact_raw_integrity_unverified"


@pytest.mark.parametrize("surface", ["content", "download"])
def test_real_raw_route_refuses_before_subject_read_when_over_capacity(
    surface: str, runtime_api_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("POLISYOS_RUNTIME_RAW_ADMISSION_BYTES", "1")
    artifact_id = runtime_api_env["workflow_report_artifact_id"]
    response = runtime_api_env["client"].get(
        f"/api/v1/artifacts/{artifact_id}/{surface}",
        headers={"Accept": "application/octet-stream"},
    )
    assert response.status_code == 413, response.text
    assert response.json()["code"] == "artifact_raw_admission_capacity_exceeded"
    assert response.json()["extensions"]["observed_payload_bytes"] == 0
