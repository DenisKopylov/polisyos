"""Classify the bounded SQL witness receipt independently of the test exit."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import stat
from pathlib import Path
from typing import Any

MAX_OBSERVER_RECEIPT_BYTES = 32 * 1024 * 1024


def observer_receipt_status(
    path: Path, *, phase: str, pid: int, exit_code: int, expected_nodes: list[str] | None
) -> dict[str, Any]:
    """Classify one normal-exit observer receipt without inferring a test result.

    The parent-observed PID binds this output to a child process. It does not
    authenticate code origins or substitute for source admission.
    """
    result: dict[str, Any] = {
        "path": str(path),
        "identity_scope": "phase and child PID only; source identity is not established here",
    }
    if os.path.lexists(str(path) + ".failed"):
        return {**result, "status": "writer_failed"}
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(path, flags)
    except FileNotFoundError:
        return {**result, "status": "missing" if exit_code == 0 else "missing_after_nonzero_exit"}
    except OSError as exc:
        return {**result, "status": "unreadable", "error": type(exc).__name__}
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            return {**result, "status": "invalid_path"}
        if info.st_size == 0:
            return {**result, "status": "empty", "bytes": 0}
        if info.st_size > MAX_OBSERVER_RECEIPT_BYTES:
            return {**result, "status": "too_large", "bytes": info.st_size}
        with os.fdopen(descriptor, "rb") as stream:
            descriptor = -1
            raw = stream.read(MAX_OBSERVER_RECEIPT_BYTES + 1)
    except OSError as exc:
        return {**result, "status": "unreadable", "error": type(exc).__name__}
    finally:
        if descriptor >= 0:
            with contextlib.suppress(OSError):
                os.close(descriptor)
    if len(raw) > MAX_OBSERVER_RECEIPT_BYTES:
        return {**result, "status": "too_large", "bytes_at_least": len(raw)}
    identity = {"bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError):
        return {**result, **identity, "status": "invalid_json"}
    if not isinstance(payload, dict):
        return {**result, **identity, "status": "invalid_shape"}
    if (
        payload.get("phase") != phase
        or type(payload.get("pid")) is not int
        or payload["pid"] != pid
    ):
        return {**result, **identity, "status": "identity_mismatch"}
    if type(payload.get("exitstatus")) is not int or payload["exitstatus"] != exit_code:
        return {**result, **identity, "status": "exit_mismatch"}
    collection, reports = payload.get("collection"), payload.get("reports")
    if not isinstance(collection, list) or any(not isinstance(item, str) for item in collection):
        return {**result, **identity, "status": "invalid_collection"}
    if not collection:
        return {**result, **identity, "status": "empty_collection"}
    if collection != expected_nodes or len(set(collection)) != len(collection):
        return {**result, **identity, "status": "collection_mismatch"}
    if not isinstance(reports, list) or any(
        not isinstance(item, dict)
        or not isinstance(item.get("nodeid"), str)
        or item.get("when") not in ("setup", "call", "teardown")
        or item.get("outcome") not in ("passed", "failed", "skipped")
        for item in reports
    ):
        return {**result, **identity, "status": "invalid_reports"}
    comparison = payload.get("collection_comparison")
    if not isinstance(comparison, dict):
        return {**result, **identity, "status": "invalid_collection_comparison"}
    if (
        comparison.get("exact_order_match") is not True
        or comparison.get("missing")
        or comparison.get("unexpected")
        or type(comparison.get("expected_count")) is not int
        or type(comparison.get("actual_count")) is not int
        or comparison.get("expected_count") != len(collection)
        or comparison.get("actual_count") != len(collection)
    ):
        return {**result, **identity, "status": "collection_mismatch"}
    aborted = {
        row["nodeid"] for row in reports if row["when"] == "setup" and row["outcome"] != "passed"
    }
    expected_phases = [
        (node_id, step)
        for node_id in collection
        for step in ("setup", "call", "teardown")
        if step != "call" or node_id not in aborted
    ]
    actual_phases = [(item["nodeid"], item["when"]) for item in reports]
    if actual_phases != expected_phases:
        status = (
            "phase_order_mismatch"
            if len(actual_phases) == len(expected_phases)
            and set(actual_phases) == set(expected_phases)
            else "missing_phase"
        )
        return {**result, **identity, "status": status}
    if exit_code == 0 and any(row["outcome"] == "failed" for row in reports):
        return {**result, **identity, "status": "exit_mismatch"}
    events = payload.get("owner_events")
    if not isinstance(events, list) or any(not isinstance(item, dict) for item in events):
        return {**result, **identity, "status": "invalid_owner_events"}
    if any(item.get("observer_error") for item in events):
        return {**result, **identity, "status": "observer_error"}
    capture = payload.get("bounded_code_capture")
    if not isinstance(capture, dict) or capture.get("completion") != "normal_exit_receipt_required":
        return {**result, **identity, "status": "invalid_capture"}
    return {**result, **identity, "status": "recorded", "setup_prevented_call": sorted(aborted)}
