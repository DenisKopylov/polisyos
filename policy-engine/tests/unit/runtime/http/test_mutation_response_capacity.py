"""Exercise response capture, decoding and replay through actual ASGI middleware."""

from __future__ import annotations

import gzip
import json
import os
import subprocess
import sys
import threading
import tracemalloc
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.responses import Response, StreamingResponse
from fastapi.testclient import TestClient

from polisyos.runtime.http import mutation_policy
from polisyos.runtime.http.mutation_policy import (
    MutationProtectionMiddleware,
    RuntimeIdempotencyStore,
    RuntimeMutationAuditTrail,
    RuntimeRateLimiter,
    _decode_response_body,
    _ResponseCaptureError,
)

PATH = "/api/v1/control/capacity-probe"
HEADERS = {"X-Idempotency-Key": "capture-boundary"}
REQUEST = {"input": "same"}
BODY = b'{"run_id":"case","value":"abcdefgh"}'


def _client(
    root: Path,
    calls: list[str],
    *,
    body: bytes,
    encoding: str = "",
    stream: bool = False,
    media_type: str = "application/json",
) -> tuple[TestClient, RuntimeIdempotencyStore]:
    store = RuntimeIdempotencyStore(root=root / "idempotency")
    app = FastAPI()
    app.add_middleware(
        MutationProtectionMiddleware,
        rate_limiter=RuntimeRateLimiter(write_limit=100),
        idempotency_store=store,
        audit_trail=RuntimeMutationAuditTrail(path=root / "audit.jsonl"),
    )

    @app.post(PATH)
    def mutate() -> Response:
        calls.append("applied")
        headers = {"content-encoding": encoding} if encoding else {}
        if stream:

            def chunks() -> Iterator[bytes]:
                yield body[:3]
                yield body[3:13]
                yield body[13:]

            return StreamingResponse(chunks(), media_type=media_type, headers=headers)
        return Response(body, media_type=media_type, headers=headers)

    return TestClient(app), store


def _post(client: TestClient):
    return client.post(PATH, headers=HEADERS, json=REQUEST)


@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_streamed_wire_limit_and_restart_prevent_repeated_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, offset: int
) -> None:
    monkeypatch.setenv("POLISYOS_RUNTIME_MUTATION_WIRE_BYTES", str(len(BODY) + offset))
    monkeypatch.setenv("POLISYOS_RUNTIME_MUTATION_DECODED_BYTES", str(len(BODY) + 1))
    calls: list[str] = []
    client, _ = _client(tmp_path, calls, body=BODY, stream=True)
    first = _post(client)
    restarted, _ = _client(tmp_path, calls, body=BODY, stream=True)
    second = _post(restarted)
    assert calls == ["applied"]
    if offset < 0:
        assert first.status_code == second.status_code == 409
        assert first.json()["extensions"]["reason"] == "wire_limit"
        assert second.json()["code"] == "idempotency_request_unresolved"
        assert json.loads((tmp_path / "audit.jsonl").read_text())["capture_issue"] == "wire_limit"
    else:
        assert first.status_code == second.status_code == 200
        assert first.json() == second.json() == json.loads(BODY)
        assert second.headers["X-Idempotent-Replay"] == "true"


@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_gzip_has_independent_decoded_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, offset: int
) -> None:
    wire = gzip.compress(BODY)
    monkeypatch.setenv("POLISYOS_RUNTIME_MUTATION_WIRE_BYTES", str(len(wire)))
    monkeypatch.setenv("POLISYOS_RUNTIME_MUTATION_DECODED_BYTES", str(len(BODY) + offset))
    calls: list[str] = []
    client, _ = _client(tmp_path, calls, body=wire, encoding="gzip", stream=True)
    first = _post(client)
    restarted, _ = _client(tmp_path, calls, body=wire, encoding="gzip", stream=True)
    second = _post(restarted)
    assert calls == ["applied"]
    if offset < 0:
        assert first.status_code == second.status_code == 409
        assert first.json()["extensions"]["reason"] == "decoded_limit"
        assert second.json()["code"] == "idempotency_request_unresolved"
        assert (
            json.loads((tmp_path / "audit.jsonl").read_text())["capture_issue"] == "decoded_limit"
        )
    else:
        assert first.status_code == second.status_code == 200
        assert first.json() == second.json() == json.loads(BODY)
        assert second.headers["X-Idempotent-Replay"] == "true"


def test_failed_receipt_save_leaves_a_durable_unresolved_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    client, store = _client(tmp_path, calls, body=BODY)

    def failed_save(*args, **kwargs):
        raise OSError("out of space")

    monkeypatch.setattr(store, "_atomic_write_json", failed_save)
    first = _post(client)
    assert first.status_code == 409
    assert first.json()["extensions"]["reason"] == "receipt_unavailable"
    restarted, _ = _client(tmp_path, calls, body=BODY)
    second = _post(restarted)
    assert second.status_code == 409
    assert second.json()["code"] == "idempotency_request_unresolved"
    assert calls == ["applied"]
    audit = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert audit[-1]["capture_issue"] == "receipt_unavailable"


def test_invalid_capacity_refuses_before_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("POLISYOS_RUNTIME_MUTATION_WIRE_BYTES", "invalid")
    calls: list[str] = []
    client, _ = _client(tmp_path, calls, body=BODY)
    first = _post(client)
    assert first.status_code == 503
    assert first.json()["code"] == "mutation_response_capacity_unavailable"
    assert calls == []
    monkeypatch.setenv("POLISYOS_RUNTIME_MUTATION_WIRE_BYTES", str(len(BODY)))
    second = _post(client)
    assert second.status_code == 200
    assert calls == ["applied"]


def test_rate_limit_refusal_releases_unstarted_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [0.0]
    monkeypatch.setattr(mutation_policy, "_now_seconds", lambda: clock[0])
    store = RuntimeIdempotencyStore(root=tmp_path / "idempotency")
    app = FastAPI()
    app.add_middleware(
        MutationProtectionMiddleware,
        rate_limiter=RuntimeRateLimiter(write_limit=1, write_window_seconds=1),
        idempotency_store=store,
        audit_trail=RuntimeMutationAuditTrail(path=tmp_path / "audit.jsonl"),
    )
    calls: list[str] = []

    @app.post(PATH)
    def mutate() -> dict[str, bool]:
        calls.append("applied")
        return {"ok": True}

    with TestClient(app) as client:
        assert client.post(PATH, json=REQUEST).status_code == 200
        assert _post(client).status_code == 429
        assert not list((tmp_path / "idempotency").glob("*.json"))
        clock[0] = 2.0
        retried = _post(client)
    assert retried.status_code == 200
    assert calls == ["applied", "applied"]


def test_insufficient_volume_reserve_refuses_before_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    previous = os.environ.get("POLISYOS_RUNTIME_MUTATION_MIN_FREE_BYTES")
    monkeypatch.setenv("POLISYOS_RUNTIME_MUTATION_MIN_FREE_BYTES", str(10**30))
    calls: list[str] = []
    client, _ = _client(tmp_path, calls, body=BODY)
    first = _post(client)
    assert first.status_code == 503
    assert first.json()["code"] == "mutation_response_capacity_unavailable"
    assert calls == []
    if previous is None:
        monkeypatch.delenv("POLISYOS_RUNTIME_MUTATION_MIN_FREE_BYTES")
    else:
        monkeypatch.setenv("POLISYOS_RUNTIME_MUTATION_MIN_FREE_BYTES", previous)
    assert _post(client).status_code == 200
    assert calls == ["applied"]


def test_caller_requests_more_receipt_space_within_deployment_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("POLISYOS_RUNTIME_MUTATION_RESERVATION_BYTES", "64")
    monkeypatch.setenv("POLISYOS_RUNTIME_MUTATION_RECORD_BYTES", "1024")
    calls: list[str] = []
    client, _ = _client(tmp_path, calls, body=BODY)
    first = _post(client)
    assert first.status_code == 503
    assert calls == []
    denied = client.post(
        PATH,
        headers={**HEADERS, "X-PolicyOS-Record-Reservation-Bytes": "1025"},
        json=REQUEST,
    )
    assert denied.status_code == 422
    assert denied.json()["code"] == "mutation_response_reservation_invalid"
    assert calls == []
    headers = {**HEADERS, "X-PolicyOS-Record-Reservation-Bytes": "1024"}
    admitted = client.post(PATH, headers=headers, json=REQUEST)
    assert admitted.status_code == 200
    assert calls == ["applied"]
    assert client.post(PATH, headers=headers, json=REQUEST).headers["X-Idempotent-Replay"] == "true"


def test_receipt_is_written_to_the_preallocated_inode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("POLISYOS_RUNTIME_MUTATION_RESERVATION_BYTES", "4096")
    store = RuntimeIdempotencyStore(root=tmp_path / "idempotency")
    app = FastAPI()
    app.add_middleware(
        MutationProtectionMiddleware,
        rate_limiter=RuntimeRateLimiter(write_limit=100),
        idempotency_store=store,
        audit_trail=RuntimeMutationAuditTrail(path=tmp_path / "audit.jsonl"),
    )
    observations: list[tuple[int, int]] = []

    @app.post(PATH)
    def mutate() -> dict[str, bool]:
        active = list((tmp_path / "idempotency" / ".mutation-capacity").glob("*.tmp"))
        assert len(active) == 1
        # Initializing a second store must not clean a live reservation.
        RuntimeIdempotencyStore(root=tmp_path / "idempotency")
        assert active[0].exists()
        metadata = active[0].stat()
        observations.append((metadata.st_ino, metadata.st_blocks * 512))
        return {"ok": True}

    with TestClient(app) as client:
        response = _post(client)
    assert response.status_code == 200
    assert len(observations) == 1
    inode, allocated = observations[0]
    assert allocated >= 4096
    (receipt,) = (tmp_path / "idempotency").glob("*.json")
    assert receipt.stat().st_ino == inode
    assert json.loads(receipt.read_text())["body"] == {"ok": True}
    assert not list((tmp_path / "idempotency" / ".mutation-capacity").glob("*.tmp"))


def test_recovery_cleans_only_abandoned_capacity_files(tmp_path: Path) -> None:
    root = tmp_path / "idempotency"
    RuntimeIdempotencyStore(root=root)
    child = subprocess.run(
        [
            sys.executable,
            "-IB",
            "-c",
            (
                "import os,sys;from pathlib import Path;"
                "from polisyos.runtime.http.mutation_policy import _reserve_mutation_record;"
                "r=_reserve_mutation_record(Path(sys.argv[1]),size=4096,"
                "memory_bytes=4096,minimum_free=int(os.environ.get("
                "'POLISYOS_RUNTIME_MUTATION_MIN_FREE_BYTES','0')));"
                "print(r.path,flush=True);os._exit(0)"
            ),
            str(root),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    abandoned = Path(child.stdout.strip())
    assert abandoned.is_file()
    assert abandoned.parent == root / ".mutation-capacity"
    assert abandoned.stat().st_blocks * 512 >= 4096
    assert abandoned.with_suffix(".claim").is_file()
    RuntimeIdempotencyStore(root=root)
    assert not abandoned.exists()
    assert not abandoned.with_suffix(".claim").exists()


def test_cleanup_and_restart_preserve_substituted_reservation_path(tmp_path: Path) -> None:
    root = tmp_path / "idempotency"
    RuntimeIdempotencyStore(root=root)
    reservation = mutation_policy._reserve_mutation_record(
        root,
        size=4096,
        memory_bytes=4096,
        minimum_free=int(os.environ.get("POLISYOS_RUNTIME_MUTATION_MIN_FREE_BYTES", "0")),
    )
    original = reservation.path
    original.rename(original.with_suffix(".parked"))
    original.write_bytes(b"unrelated replacement")
    reservation.close()
    assert original.read_bytes() == b"unrelated replacement"
    RuntimeIdempotencyStore(root=root)
    assert original.read_bytes() == b"unrelated replacement"


def test_recovery_does_not_delete_an_unclaimed_matching_filename(tmp_path: Path) -> None:
    root = tmp_path / "idempotency"
    RuntimeIdempotencyStore(root=root)
    directory = mutation_policy._mutation_reservation_directory(root)
    other = directory / ("a" * 32 + ".tmp")
    other.write_bytes(b"not an owned reservation")
    RuntimeIdempotencyStore(root=root)
    assert other.read_bytes() == b"not an owned reservation"


def test_publish_path_substitution_keeps_the_dispatch_unresolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    client, _ = _client(tmp_path, calls, body=BODY)
    real_replace = os.replace
    replaced: list[Path] = []

    def substitute_before_replace(source, destination):
        source_path = Path(source)
        if source_path.parent.name == ".mutation-capacity" and source_path.suffix == ".tmp":
            source_path.rename(source_path.with_suffix(".parked"))
            source_path.write_bytes(b"unrelated replacement")
            replaced.append(Path(destination))
        return real_replace(source, destination)

    with monkeypatch.context() as attack:
        attack.setattr(os, "replace", substitute_before_replace)
        result = _post(client)
    assert result.status_code == 409
    assert result.json()["extensions"]["reason"] == "receipt_unavailable"
    assert len(replaced) == 1
    assert replaced[0].read_bytes() == b"unrelated replacement"
    assert replaced[0].with_suffix(".json.rollback").is_file()
    assert _post(client).json()["code"] == "idempotency_request_unresolved"
    assert calls == ["applied"]


def test_unknown_reservation_directory_is_not_cleaned(tmp_path: Path) -> None:
    root = tmp_path / "idempotency"
    working = root / ".mutation-capacity"
    working.mkdir(parents=True, mode=0o700)
    other = working / ("a" * 32 + ".tmp")
    other.write_bytes(b"user data")
    with pytest.raises(OSError, match="owner is unknown"):
        RuntimeIdempotencyStore(root=root)
    assert other.read_bytes() == b"user data"


@pytest.mark.parametrize(("element_limit", "expected"), [(4, 409), (5, 200), (6, 200)])
def test_json_node_limit_applies_before_parsing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, element_limit: int, expected: int
) -> None:
    # Object, two member names and two scalar values total five JSON nodes.
    monkeypatch.setenv("POLISYOS_RUNTIME_MUTATION_JSON_MAX_ELEMENTS", str(element_limit))
    calls: list[str] = []
    client, _ = _client(tmp_path, calls, body=BODY)
    original_loads = json.loads

    def guarded_loads(value, *args, **kwargs):
        if element_limit < 5 and value == BODY.decode():
            raise AssertionError("response parsed before its node limit")
        return original_loads(value, *args, **kwargs)

    monkeypatch.setattr(json, "loads", guarded_loads)
    response = _post(client)
    assert response.status_code == expected
    if expected == 409:
        assert response.json()["extensions"]["reason"] == "json_max_elements"
        restarted, _ = _client(tmp_path, calls, body=BODY)
        assert _post(restarted).json()["code"] == "idempotency_request_unresolved"
    else:
        assert response.json() == original_loads(BODY)
    assert calls == ["applied"]


@pytest.mark.parametrize(("depth_limit", "expected"), [(1, 409), (2, 200)])
def test_json_depth_limit_is_separate_from_node_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, depth_limit: int, expected: int
) -> None:
    monkeypatch.setenv("POLISYOS_RUNTIME_MUTATION_JSON_MAX_DEPTH", str(depth_limit))
    monkeypatch.setenv("POLISYOS_RUNTIME_MUTATION_JSON_MAX_ELEMENTS", "5")
    calls: list[str] = []
    client, _ = _client(tmp_path, calls, body=b'{"a":[1,2]}')
    response = _post(client)
    assert response.status_code == expected
    if expected == 409:
        assert response.json()["extensions"]["reason"] == "json_max_depth"
    else:
        assert response.json() == {"a": [1, 2]}


def test_tiny_guard_limit_refuses_before_effect_and_allows_later_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("POLISYOS_RUNTIME_MUTATION_RECORD_BYTES", "16")
    calls: list[str] = []
    client, _ = _client(tmp_path, calls, body=BODY)
    first = _post(client)
    assert first.status_code == 503
    assert first.json()["code"] == "mutation_response_capacity_unavailable"
    assert calls == []
    monkeypatch.setenv("POLISYOS_RUNTIME_MUTATION_RECORD_BYTES", "1024")
    assert _post(client).status_code == 200
    assert calls == ["applied"]


def test_record_capacity_stops_retention_after_effect_and_blocks_repeat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The guard fits. The completed response record does not.
    monkeypatch.setenv("POLISYOS_RUNTIME_MUTATION_RECORD_BYTES", "440")
    calls: list[str] = []
    client, _ = _client(tmp_path, calls, body=BODY)
    first = _post(client)
    assert first.status_code == 409
    assert first.json()["extensions"]["reason"] == "record_limit"
    assert not list((tmp_path / "idempotency").glob("*.tmp"))
    (guard_path,) = (tmp_path / "idempotency").glob("*.json")
    guard = json.loads(guard_path.read_text(encoding="utf-8"))
    assert guard["state"] == "unresolved"
    assert guard["response_capacity"]["record_bytes"] == 440
    assert guard["response_capacity"]["schema"] == "policyos.runtime.mutation-response-capacity.v1"
    monkeypatch.setenv("POLISYOS_RUNTIME_MUTATION_RECORD_BYTES", "1024")
    restarted, _ = _client(tmp_path, calls, body=BODY)
    assert _post(restarted).json()["code"] == "idempotency_request_unresolved"
    assert calls == ["applied"]


@pytest.mark.parametrize("axis", ["wire", "decoded", "elements", "record"])
def test_replay_obeys_current_profile_without_new_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, axis: str
) -> None:
    calls: list[str] = []
    client, _ = _client(tmp_path, calls, body=BODY)
    assert _post(client).status_code == 200
    setting, value = {
        "wire": ("POLISYOS_RUNTIME_MUTATION_WIRE_BYTES", str(len(BODY) - 1)),
        "decoded": ("POLISYOS_RUNTIME_MUTATION_DECODED_BYTES", str(len(BODY) - 1)),
        "elements": ("POLISYOS_RUNTIME_MUTATION_JSON_MAX_ELEMENTS", "4"),
        "record": ("POLISYOS_RUNTIME_MUTATION_RECORD_BYTES", "165"),
    }[axis]
    monkeypatch.setenv(setting, value)
    restarted, _ = _client(tmp_path, calls, body=BODY)
    limited = _post(restarted)
    assert limited.status_code == 409
    expected = (
        "idempotency_record_unavailable" if axis == "record" else "idempotency_replay_limited"
    )
    assert limited.json()["code"] == expected
    monkeypatch.delenv(setting)
    restored, _ = _client(tmp_path, calls, body=BODY)
    again = _post(restored)
    assert again.status_code == 200
    assert again.headers["X-Idempotent-Replay"] == "true"
    assert calls == ["applied"]


def test_per_request_response_limit_cannot_be_laundered_by_replay(tmp_path: Path) -> None:
    calls: list[str] = []
    client, _ = _client(tmp_path, calls, body=BODY)
    assert _post(client).status_code == 200
    narrowed = {
        **HEADERS,
        "X-PolicyOS-Response-Wire-Bytes": str(len(BODY) - 1),
    }
    limited = client.post(PATH, headers=narrowed, json=REQUEST)
    assert limited.status_code == 409
    assert limited.json()["code"] == "idempotency_replay_limited"
    assert _post(client).status_code == 200
    assert calls == ["applied"]


def test_recorded_capacity_profile_is_read_and_enforced(tmp_path: Path) -> None:
    calls: list[str] = []
    client, _ = _client(tmp_path, calls, body=BODY)
    assert _post(client).status_code == 200
    (receipt,) = (tmp_path / "idempotency").glob("*.json")
    record = json.loads(receipt.read_text())
    profile = record["response_capacity"]
    assert profile["schema"] == "policyos.runtime.mutation-response-capacity.v1"
    assert profile["record_bytes"] > len(BODY)
    assert profile["estimated_memory_bytes"] > len(BODY)
    # A valid but smaller recorded byte capacity cannot pass the consumer.
    profile["decoded_bytes"] = len(BODY) - 1
    receipt.write_text(json.dumps(record), encoding="utf-8")
    restarted, _ = _client(tmp_path, calls, body=BODY)
    response = _post(restarted)
    assert response.status_code == 409
    assert response.json()["code"] == "idempotency_replay_limited"
    assert calls == ["applied"]


def test_replay_reserves_working_capacity_before_reading_the_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    client, store = _client(tmp_path, calls, body=BODY)
    assert _post(client).status_code == 200
    original_read = store._read_record
    reads: list[str] = []

    def tracked_read(*args, **kwargs):
        reads.append("opened")
        return original_read(*args, **kwargs)

    def unavailable(*args, **kwargs):
        raise mutation_policy.ResourceReservationError("memory_capacity_exhausted")

    monkeypatch.setattr(store, "_read_record", tracked_read)
    with monkeypatch.context() as denied:
        denied.setattr(mutation_policy, "_reserve_mutation_record", unavailable)
        refused = _post(client)
    assert refused.status_code == 409
    assert refused.json()["code"] == "idempotency_record_unavailable"
    assert reads == []
    assert _post(client).status_code == 200
    assert reads == ["opened"]
    assert calls == ["applied"]


def test_replay_refuses_a_receipt_that_grows_after_capacity_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    client, _ = _client(tmp_path, calls, body=BODY)
    assert _post(client).status_code == 200
    (receipt,) = (tmp_path / "idempotency").glob("*.json")
    original_bytes = receipt.read_bytes()
    original_reserve = mutation_policy._reserve_mutation_record

    def reserve_then_grow(*args, **kwargs):
        reservation = original_reserve(*args, **kwargs)
        receipt.write_bytes(original_bytes + b" " * 128)
        return reservation

    with monkeypatch.context() as changed:
        changed.setattr(mutation_policy, "_reserve_mutation_record", reserve_then_grow)
        refused = _post(client)
    assert refused.status_code == 409
    assert refused.json()["code"] == "idempotency_record_unavailable"
    receipt.write_bytes(original_bytes)
    assert _post(client).status_code == 200
    assert calls == ["applied"]


@pytest.mark.parametrize("corruption", ["status", "nonfinite_body", "request_hash", "long_int"])
def test_corrupt_receipt_does_not_assert_a_known_replay(tmp_path: Path, corruption: str) -> None:
    calls: list[str] = []
    client, _ = _client(tmp_path, calls, body=BODY)
    assert _post(client).status_code == 200
    (receipt,) = (tmp_path / "idempotency").glob("*.json")
    original_bytes = receipt.read_bytes()
    record = json.loads(original_bytes)
    if corruption == "long_int":
        digit_limit = sys.get_int_max_str_digits()
        if digit_limit == 0:
            pytest.skip("Python's integer conversion limit is disabled")
        needle = b'"status_code":200'
        assert needle in original_bytes
        receipt.write_bytes(
            original_bytes.replace(needle, b'"status_code":' + b"9" * (digit_limit + 1), 1)
        )
    elif corruption == "status":
        record["status_code"] = "not-an-http-status"
    elif corruption == "request_hash":
        record["request_hash"] = None
    else:
        record["body"] = {"nonfinite": float("nan")}
    if corruption != "long_int":
        receipt.write_text(json.dumps(record), encoding="utf-8")
    refused = _post(client)
    assert refused.status_code == 409
    assert refused.json()["code"] == "idempotency_record_unavailable"
    receipt.write_bytes(original_bytes)
    assert _post(client).status_code == 200
    assert calls == ["applied"]


def test_invalid_gzip_does_not_repeat_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    client, _ = _client(tmp_path, calls, body=gzip.compress(BODY)[:-2], encoding="gzip")
    bad = _post(client)
    assert bad.status_code == 409
    assert bad.json()["extensions"]["reason"] == "invalid_encoding"
    restarted, _ = _client(tmp_path, calls, body=BODY)
    assert _post(restarted).json()["code"] == "idempotency_request_unresolved"
    assert calls == ["applied"]


def test_text_result_replays_the_same_content(tmp_path: Path) -> None:
    calls: list[str] = []
    client, _ = _client(tmp_path, calls, body=b"completed", media_type="text/plain")
    first = _post(client)
    restarted, _ = _client(tmp_path, calls, body=b"completed", media_type="text/plain")
    replay = _post(restarted)
    assert first.status_code == replay.status_code == 200
    assert first.text == replay.text == "completed"
    assert replay.headers["content-type"] == first.headers["content-type"]
    assert replay.headers["X-Idempotent-Replay"] == "true"
    assert calls == ["applied"]


def test_gzip_replay_fits_same_small_wire_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = b'{"value":"' + b"x" * 10_000 + b'"}'
    wire = gzip.compress(body, mtime=0)
    assert len(wire) < len(body) // 10
    monkeypatch.setenv("POLISYOS_RUNTIME_MUTATION_WIRE_BYTES", str(len(wire)))
    monkeypatch.setenv("POLISYOS_RUNTIME_MUTATION_DECODED_BYTES", str(len(body)))
    calls: list[str] = []
    client, _ = _client(tmp_path, calls, body=wire, encoding="gzip")
    first = _post(client)
    restarted, _ = _client(tmp_path, calls, body=wire, encoding="gzip")
    replay = _post(restarted)
    assert first.status_code == replay.status_code == 200
    assert first.json() == replay.json()
    assert replay.headers["content-encoding"] == "gzip"
    assert int(replay.headers["content-length"]) <= len(wire)
    assert calls == ["applied"]


def test_gzip_expansion_stops_at_the_decoded_limit() -> None:
    wire = gzip.compress(b"x" * 2_000_000)
    tracemalloc.start()
    try:
        with pytest.raises(_ResponseCaptureError, match="decoded_limit"):
            _decode_response_body(wire, content_encoding="gzip", ceiling=1_024)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    # A full two-megabyte decompression would cross this bound.
    assert peak < 512_000


def test_large_configured_capacity_does_not_preallocate_the_ceiling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A very large allowed capacity must not become one huge read allocation.
    monkeypatch.setenv("POLISYOS_RUNTIME_MUTATION_DECODED_BYTES", str(10**30))
    monkeypatch.setenv("POLISYOS_RUNTIME_MUTATION_RECORD_BYTES", str(10**30))
    wire = gzip.compress(BODY)
    calls: list[str] = []
    client, _ = _client(tmp_path, calls, body=wire, encoding="gzip")
    # An unbounded requested working set is refused before the handler.
    assert _post(client).status_code == 503
    assert calls == []
    headers = {
        **HEADERS,
        "X-PolicyOS-Response-Wire-Bytes": str(len(wire)),
        "X-PolicyOS-Response-Decoded-Bytes": str(len(BODY)),
        "X-PolicyOS-Response-JSON-Elements": "5",
    }
    assert client.post(PATH, headers=headers, json=REQUEST).status_code == 200
    restarted, _ = _client(tmp_path, calls, body=wire, encoding="gzip")
    replay = restarted.post(PATH, headers=headers, json=REQUEST)
    assert replay.status_code == 200
    assert replay.json() == json.loads(BODY)
    assert calls == ["applied"]


def test_lost_audit_does_not_repeat_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    client, _ = _client(tmp_path, calls, body=BODY)
    original_append = RuntimeMutationAuditTrail.append

    def fail_append(*args, **kwargs):
        raise OSError("audit unavailable")

    monkeypatch.setattr(RuntimeMutationAuditTrail, "append", fail_append)
    failed = _post(client)
    assert failed.status_code == 409
    assert failed.json()["extensions"]["reason"] == "audit_unavailable"
    monkeypatch.setattr(RuntimeMutationAuditTrail, "append", original_append)
    restarted, _ = _client(tmp_path, calls, body=BODY)
    assert _post(restarted).json()["code"] == "idempotency_request_unresolved"
    assert calls == ["applied"]


def test_failed_directory_sync_fences_published_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    client, _ = _client(tmp_path, calls, body=BODY)
    real_sync = mutation_policy.fsync_directory
    sync_count = 0

    def fail_after_replace(path: Path) -> None:
        nonlocal sync_count
        sync_count += 1
        if sync_count == 2:
            raise OSError("directory sync failed after replace")
        real_sync(path)

    monkeypatch.setattr(mutation_policy, "fsync_directory", fail_after_replace)
    first = _post(client)
    assert first.status_code == 409
    assert first.json()["extensions"]["reason"] == "receipt_unavailable"
    (marker,) = (tmp_path / "idempotency").glob("*.json.rollback")
    # The completed pathname exists, but its durable rollback marker fences it.
    receipt = marker.with_suffix("")
    assert json.loads(receipt.read_text())["body"] == json.loads(BODY)
    monkeypatch.setattr(mutation_policy, "fsync_directory", real_sync)
    restarted, _ = _client(tmp_path, calls, body=BODY)
    assert _post(restarted).json()["code"] == "idempotency_request_unresolved"
    # Even losing the visible pathname cannot bypass the remaining guard.
    receipt.unlink()
    restarted_again, _ = _client(tmp_path, calls, body=BODY)
    assert _post(restarted_again).json()["code"] == "idempotency_request_unresolved"
    assert calls == ["applied"]


def test_two_store_instances_do_not_expose_unsynced_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    producer = RuntimeIdempotencyStore(root=tmp_path)
    reader = RuntimeIdempotencyStore(root=tmp_path)
    keys = {
        "tenant_id": "a",
        "method": "POST",
        "path": "/api/v1/control/example",
        "idempotency_key": "key",
        "request_hash": "hash",
    }
    assert producer.begin(**keys)[0] == "started"
    assert producer._protect_http_dispatch(**keys)[0] == "started"
    entered = threading.Event()
    release = threading.Event()
    reader_started = threading.Event()
    real_sync = mutation_policy.fsync_directory
    sync_count = 0

    def fail_after_reader_is_waiting(path: Path) -> None:
        nonlocal sync_count
        sync_count += 1
        if sync_count == 2:
            entered.set()
            assert release.wait(5)
            raise OSError("directory sync failed after replace")
        real_sync(path)

    monkeypatch.setattr(mutation_policy, "fsync_directory", fail_after_reader_is_waiting)

    def attempt_read():
        reader_started.set()
        return reader.begin(**keys)

    with ThreadPoolExecutor(max_workers=2) as pool:
        writing = pool.submit(
            producer.complete,
            **keys,
            status_code=200,
            media_type="application/json",
            body={"ok": True},
            max_record_bytes=2_048,
        )
        assert entered.wait(5)
        reading = pool.submit(attempt_read)
        assert reader_started.wait(5)
        with pytest.raises(TimeoutError):
            reading.result(timeout=0.05)
        release.set()
        with pytest.raises(OSError):
            writing.result(timeout=5)
        assert reading.result(timeout=5)[0] == "unresolved"
