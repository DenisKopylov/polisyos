"""Capture diagnostic collection and phase observations in one explicit pytest child."""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import stat
from collections import Counter
from pathlib import Path, PurePosixPath
from typing import Any

import pytest

from tools.quality.testing.pytest_workload_receipt import normalize_pytest_phase_report

_JSON_DUMPS = json.dumps
_ATTEMPT: dict[str, Any] | None = None
_ATTEMPT_BYTES_SHA256: str | None = None
_DIAGNOSTIC_DIR: Path | None = None
_COLLECTED_ITEMS: list[pytest.Item] | None = None
_SELECTED_ITEMS: list[pytest.Item] | None = None
_DESELECTED: list[str] = []
_COLLECTION_REPORTS: list[dict[str, str | None]] = []
_PHASE_REPORTS: list[dict[str, str | None]] = []
_ERRORS: dict[str, list[dict[str, str]]] = {
    "collection": [],
    "phases": [],
}
_COLLECTION_BYTES: bytes | None = None


def _sha256(payload: bytes) -> str:
    """Return a tagged SHA-256 digest for a byte string."""
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject duplicate JSON object keys in an attempt witness."""
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError(f"duplicate attempt JSON key: {key}")
        value[key] = item
    return value


def _safe_relative_path(value: object) -> bool:
    """Check one parent-selected source path without resolving it."""
    if not isinstance(value, str) or not value or "\\" in value:
        return False
    path = PurePosixPath(value)
    return not path.is_absolute() and all(part not in {"", ".", ".."} for part in path.parts)


def _validate_attempt(path: Path) -> tuple[dict[str, Any], bytes]:
    """Load the coordinator's exclusive, bounded input witness."""
    if not path.is_file() or path.is_symlink() or path.stat().st_nlink != 1:
        raise ValueError("attempt.json must be a regular single-link file")
    raw = path.read_bytes()
    if not raw or len(raw) > 1_048_576:
        raise ValueError("attempt.json must contain between 1 byte and 1 MiB")
    attempt = json.loads(raw, object_pairs_hook=_unique_object)
    if not isinstance(attempt, dict):
        raise ValueError("attempt.json must contain an object")
    required = {"attempt_id", "profile", "job", "repeat", "selected", "input_witness"}
    if not required <= attempt.keys():
        raise ValueError("attempt.json is missing required fields")
    for key in ("attempt_id", "profile", "job"):
        if not isinstance(attempt[key], str) or not attempt[key].strip():
            raise ValueError(f"attempt.json {key} must be a non-empty string")
    if (
        isinstance(attempt["repeat"], bool)
        or not isinstance(attempt["repeat"], int)
        or attempt["repeat"] < 1
    ):
        raise ValueError("attempt.json repeat must be a positive integer")
    selected = attempt["selected"]
    if (
        not isinstance(selected, list)
        or not selected
        or any(not _safe_relative_path(path) for path in selected)
        or len(selected) != len(set(selected))
    ):
        raise ValueError("attempt.json selected must be unique relative source paths")
    if not isinstance(attempt["input_witness"], dict):
        raise ValueError("attempt.json input_witness must be an object")
    return attempt, raw


def _record_error(target: str, code: str, error: BaseException | str) -> None:
    """Retain one bounded observer failure without changing the test outcome."""
    detail = str(error).strip() or type(error).__name__
    _ERRORS[target].append({"code": code, "message": detail[:2000]})


def _as_items(items: list[pytest.Item]) -> list[pytest.Item]:
    """Copy a live list of pytest items without retaining mutable list state."""
    return list(items)


def _node_ids(items: list[pytest.Item]) -> list[str]:
    """Preserve each item occurrence and its order."""
    return [str(item.nodeid) for item in items]


def _capture_identity(session: pytest.Session) -> tuple[dict[str, Any] | None, str | None]:
    """Read the sibling child witness and expose failures as a named limitation."""
    try:
        module = importlib.import_module("tools.quality.testing.pytest_attempt_identity")
        identity = module.child_identity(session)
        if not isinstance(identity, dict):
            raise TypeError("child_identity(session) did not return a dictionary")
        _JSON_DUMPS(identity, sort_keys=True)
        return identity, None
    except Exception as error:
        return None, f"{type(error).__name__}: {error}"


def _candidate_path_rows(
    session: pytest.Session,
    collected: list[pytest.Item],
    selected: list[pytest.Item],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Bind each requested source path to observed pre-filter and retained nodes."""
    assert _ATTEMPT is not None
    root = Path(session.config.rootpath).resolve(strict=True)
    by_selected: dict[Path, list[str]] = {
        (root / relative).resolve(strict=False): [] for relative in _ATTEMPT["selected"]
    }
    by_collected: dict[Path, list[str]] = {
        (root / relative).resolve(strict=False): [] for relative in _ATTEMPT["selected"]
    }
    outside: list[str] = []
    for item in collected:
        path = Path(str(item.path)).resolve(strict=False)
        if path in by_collected:
            by_collected[path].append(str(item.nodeid))
        else:
            outside.append(str(item.nodeid))
    for item in selected:
        path = Path(str(item.path)).resolve(strict=False)
        if path in by_selected:
            by_selected[path].append(str(item.nodeid))
        else:
            outside.append(str(item.nodeid))
    rows: list[dict[str, Any]] = []
    for relative in _ATTEMPT["selected"]:
        candidate = root / relative
        try:
            resolved = candidate.resolve(strict=True)
            if resolved != candidate.absolute() or not resolved.is_file():
                raise ValueError("candidate path resolves through a non-file or symlink")
            raw = resolved.read_bytes()
            state = "read"
            digest = _sha256(raw)
            size = len(raw)
        except (OSError, ValueError) as error:
            state = "unreadable_or_missing"
            digest = None
            size = None
            _record_error("collection", "candidate_source_unavailable", f"{relative}: {error}")
        key = candidate.resolve(strict=False)
        rows.append(
            {
                "path": relative,
                "source_status": state,
                "source_sha256": digest,
                "source_bytes": size,
                "collected_node_ids": by_collected[key],
                "selected_node_ids": by_selected[key],
            }
        )
    return rows, outside


def _collection_payload(session: pytest.Session) -> dict[str, Any]:
    """Build one diagnostic record from the exact collector and retained session."""
    assert _ATTEMPT is not None
    collected = _COLLECTED_ITEMS or []
    selected = _SELECTED_ITEMS if _SELECTED_ITEMS is not None else _as_items(session.items)
    collected_ids = _node_ids(collected)
    selected_ids = _node_ids(selected)
    deselected_ids = list(_DESELECTED)
    removed = Counter(collected_ids) - Counter(selected_ids)
    unreported_counts = removed - Counter(deselected_ids)
    unreported: list[str] = []
    for node_id in collected_ids:
        if unreported_counts[node_id] > 0:
            unreported.append(node_id)
            unreported_counts[node_id] -= 1
    unexpected_counts = Counter(deselected_ids) - removed
    unexpected: list[str] = []
    for node_id in deselected_ids:
        if unexpected_counts[node_id] > 0:
            unexpected.append(node_id)
            unexpected_counts[node_id] -= 1
    added_counts = Counter(selected_ids) - Counter(collected_ids)
    unexpected_selected: list[str] = []
    for node_id in selected_ids:
        if added_counts[node_id] > 0:
            unexpected_selected.append(node_id)
            added_counts[node_id] -= 1
    candidate_rows, outside = _candidate_path_rows(session, collected, selected)
    identity, identity_error = _capture_identity(session)
    if identity_error:
        _record_error("collection", "identity_error", identity_error)
    changed_digest: str | None = None
    assert _DIAGNOSTIC_DIR is not None
    attempt_path = _DIAGNOSTIC_DIR / "attempt.json"
    try:
        changed_digest = _sha256(attempt_path.read_bytes())
        if changed_digest != _ATTEMPT_BYTES_SHA256:
            _record_error(
                "collection", "attempt_changed", "attempt.json bytes changed during collection"
            )
    except OSError as error:
        _record_error("collection", "attempt_changed", error)
    report_failed = any(report["outcome"] == "failed" for report in _COLLECTION_REPORTS)
    collection_status = (
        "collection_error"
        if report_failed
        else "empty_collection"
        if not collected_ids
        else "collected"
    )
    selector_complete = (
        not unreported and not unexpected and not unexpected_selected and not outside
    )
    return {
        "schema_version": "policyos.pytest.diagnostic_collection.v1",
        "attempt_id": _ATTEMPT["attempt_id"],
        "attempt_sha256": _ATTEMPT_BYTES_SHA256,
        "attempt_current_sha256": changed_digest,
        "attempt": {
            key: _ATTEMPT[key]
            for key in ("attempt_id", "profile", "job", "repeat", "selected", "input_witness")
        },
        "pytest_arguments": [str(value) for value in session.config.invocation_params.args],
        "cwd": str(Path.cwd().resolve()),
        "rootpath": str(session.config.rootpath),
        "pytest_version": pytest.__version__,
        "collection_status": collection_status,
        "collected": collected_ids,
        "selected": selected_ids,
        "deselected": deselected_ids,
        "collection_reports": list(_COLLECTION_REPORTS),
        "candidate_paths": candidate_rows,
        "unreported_deselections": unreported,
        "unexpected_deselections": unexpected,
        "unexpected_selected": unexpected_selected,
        "outside_selected_paths": outside,
        "selector_reconciliation": "complete" if selector_complete else "incomplete",
        "child_identity": identity,
        "child_identity_status": "observed" if identity is not None else "not_established",
        "errors": list(_ERRORS["collection"]),
        "unresolved_by_construction": [
            "Parent-selected paths delimit this child; no whole-repository denominator is implied.",
            "External services and mutable inputs outside child_identity and input_witness are not observed.",
        ],
    }


def _serialize(payload: dict[str, Any]) -> bytes:
    """Encode one deterministic JSON line using the import-time serializer."""
    return (
        _JSON_DUMPS(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode("utf-8")


def _write_exclusive(name: str, payload: dict[str, Any]) -> bytes:
    """Persist one receipt without replacing an earlier artifact in this attempt."""
    assert _DIAGNOSTIC_DIR is not None
    destination = _DIAGNOSTIC_DIR / name
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"diagnostic receipt already exists: {destination}")
    raw = _serialize(payload)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(destination, flags, stat.S_IRUSR | stat.S_IWUSR)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    return raw


def _write_collection(session: pytest.Session) -> None:
    """Write the pre-filter, retained, deselected, and collection-error receipt."""
    global _COLLECTION_BYTES  # noqa: PLW0603 - one pytest child owns this plugin.
    if _COLLECTION_BYTES is not None:
        return
    try:
        payload = _collection_payload(session)
        _COLLECTION_BYTES = _write_exclusive("collection.json", payload)
    except Exception as error:
        _record_error("collection", "collection_capture_error", error)


def pytest_addoption(parser: pytest.Parser) -> None:
    """Register an explicit destination for one child diagnostic."""
    parser.addoption("--diagnostic-dir", action="store", default=None, metavar="ABSOLUTE_DIR")


def pytest_configure(config: pytest.Config) -> None:
    """Bind the diagnostic plugin to one parent-created attempt directory."""
    global _ATTEMPT, _ATTEMPT_BYTES_SHA256, _DIAGNOSTIC_DIR  # noqa: PLW0603
    global _COLLECTED_ITEMS, _SELECTED_ITEMS, _DESELECTED, _COLLECTION_REPORTS, _PHASE_REPORTS
    global _ERRORS, _COLLECTION_BYTES
    raw_directory = config.getoption("diagnostic_dir")
    if raw_directory is None:
        raise pytest.UsageError("pytest_diagnostic_observer requires --diagnostic-dir")
    supplied = Path(raw_directory)
    if not supplied.is_absolute():
        raise pytest.UsageError("--diagnostic-dir must be an absolute path")
    try:
        directory = supplied.resolve(strict=True)
        if directory != supplied.absolute() or not directory.is_dir():
            raise ValueError(
                "diagnostic directory must be a real directory without symlink aliases"
            )
        _ATTEMPT, attempt_bytes = _validate_attempt(directory / "attempt.json")
        _ATTEMPT_BYTES_SHA256 = _sha256(attempt_bytes)
    except (OSError, ValueError, json.JSONDecodeError) as error:
        raise pytest.UsageError(f"diagnostic attempt is invalid: {error}") from error
    _DIAGNOSTIC_DIR = directory
    _COLLECTED_ITEMS = None
    _SELECTED_ITEMS = None
    _DESELECTED = []
    _COLLECTION_REPORTS = []
    _PHASE_REPORTS = []
    _ERRORS = {"collection": [], "phases": []}
    _COLLECTION_BYTES = None


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_collection_modifyitems(items: list[pytest.Item]) -> Any:
    """Capture ordered items before ordinary selection hooks and after they finish."""
    global _COLLECTED_ITEMS, _SELECTED_ITEMS  # noqa: PLW0603 - one child owns state.
    try:
        if _COLLECTED_ITEMS is None:
            _COLLECTED_ITEMS = _as_items(items)
    except Exception as error:
        _record_error("collection", "collection_capture_error", error)
    outcome = yield
    del outcome
    try:
        _SELECTED_ITEMS = _as_items(items)
    except Exception as error:
        _record_error("collection", "collection_capture_error", error)


def pytest_deselected(items: list[pytest.Item]) -> None:
    """Record only node IDs emitted by pytest's real deselection hooks."""
    try:
        _DESELECTED.extend(_node_ids(items))
    except Exception as error:
        _record_error("collection", "collection_capture_error", error)


def pytest_collectreport(report: pytest.CollectReport) -> None:
    """Keep passed, skipped, and failed collector reports distinct."""
    try:
        reason = None
        if report.outcome != "passed":
            detail = getattr(report, "longrepr", None)
            reason = str(detail).strip()[:2000] if detail is not None else None
        _COLLECTION_REPORTS.append(
            {
                "node_id": str(report.nodeid),
                "outcome": str(report.outcome),
                "reason": reason or None,
            }
        )
    except Exception as error:
        _record_error("collection", "collection_capture_error", error)


def pytest_collection_finish(session: pytest.Session) -> None:
    """Persist collection evidence before test execution begins."""
    global _SELECTED_ITEMS  # noqa: PLW0603 - one pytest child owns this state.
    try:
        if _SELECTED_ITEMS is None:
            _SELECTED_ITEMS = _as_items(session.items)
        _write_collection(session)
    except Exception as error:
        _record_error("collection", "collection_capture_error", error)


@pytest.hookimpl(trylast=True)
def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    """Retain the normalized setup, call, or teardown outcome."""
    try:
        _PHASE_REPORTS.append(normalize_pytest_phase_report(report))
    except Exception as error:
        _record_error("phases", "phase_capture_error", error)


def pytest_internalerror(excrepr: object, excinfo: object) -> None:
    """Retain pytest internal errors as observer context."""
    del excinfo
    _record_error("phases", "pytest_internal_error", str(excrepr))


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Write observed phases even when the collection artifact is missing."""
    try:
        _write_collection(session)
    except Exception as error:
        _record_error("collection", "collection_capture_error", error)
    collection_digest = _sha256(_COLLECTION_BYTES) if _COLLECTION_BYTES is not None else None
    payload = {
        "schema_version": "policyos.pytest.diagnostic_phases.v1",
        "attempt_id": _ATTEMPT["attempt_id"] if _ATTEMPT is not None else None,
        "attempt_sha256": _ATTEMPT_BYTES_SHA256,
        "collection_sha256": collection_digest,
        "pytest_exit_status": int(exitstatus),
        "phase_reports": list(_PHASE_REPORTS),
        "errors": list(_ERRORS["phases"]),
        "collection_errors": list(_ERRORS["collection"]),
    }
    try:
        _write_exclusive("phases.json", payload)
    except Exception as error:
        _record_error("phases", "phase_capture_error", error)
