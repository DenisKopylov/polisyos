"""Run one bounded, fixed ruptures operation in its isolated profile."""

from __future__ import annotations

import hashlib
import importlib.metadata
import itertools
import json
import math
import numbers
import re
import sys
import tomllib
from pathlib import Path
from typing import Any

REQUEST_SCHEMA = "polisyos.ruptures.request.v1"
RESPONSE_SCHEMA = "polisyos.ruptures.response.v1"
MAX_BYTES = 8 * 1024 * 1024
MAX_SIGNAL_POINTS = 100_000
_REQUEST_KEYS = {"schema", "operation", "signal", "model", "min_size", "penalty", "breaks"}
_MODELS = {"ar", "l1", "l2", "normal", "rbf"}


class WorkerError(ValueError):
    """A bounded request, profile, or backend failure safe to report to the caller."""


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Build one JSON object while refusing repeated keys."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise WorkerError("duplicate JSON object key")
        result[key] = value
    return result


def _reject_nonfinite_constant(value: str) -> None:
    """Reject JavaScript-style non-finite numeric constants in JSON."""
    raise WorkerError(f"non-finite JSON number: {value}")


def _finite_number(value: object, name: str) -> float:
    """Convert a JSON number to finite float without accepting booleans or strings."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise WorkerError(f"{name} must be a finite JSON number")
    try:
        result = float(value)
    except (OverflowError, ValueError) as exc:
        raise WorkerError(f"{name} must be a finite JSON number") from exc
    if not math.isfinite(result):
        raise WorkerError(f"{name} must be a finite JSON number")
    return result


def decode_request(raw: bytes) -> dict[str, Any]:
    """Decode and validate exactly one bounded protocol request."""
    if not raw or len(raw) > MAX_BYTES:
        raise WorkerError("request must contain between 1 byte and 8 MiB")
    try:
        value = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_nonfinite_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WorkerError("request must be one UTF-8 JSON value") from exc
    return validate_request(value)


def validate_request(value: object) -> dict[str, Any]:
    """Validate the exact request schema and return normalized finite numeric fields."""
    if not isinstance(value, dict) or set(value) != _REQUEST_KEYS:
        raise WorkerError("request must contain exactly the supported fields")
    if value["schema"] != REQUEST_SCHEMA:
        raise WorkerError("unsupported request schema")

    operation = value["operation"]
    if not isinstance(operation, str) or operation not in {"probe", "pelt", "binseg"}:
        raise WorkerError("unsupported operation")
    signal_value = value["signal"]
    if not isinstance(signal_value, list) or len(signal_value) > MAX_SIGNAL_POINTS:
        raise WorkerError("signal must be a list of at most 100000 finite numbers")
    signal = [_finite_number(item, "signal value") for item in signal_value]

    model = value["model"]
    if not isinstance(model, str) or model not in _MODELS:
        raise WorkerError("unsupported ruptures model")
    min_size = value["min_size"]
    if isinstance(min_size, bool) or not isinstance(min_size, int) or min_size < 2:
        raise WorkerError("min_size must be an integer of at least 2")
    penalty = _finite_number(value["penalty"], "penalty")
    if penalty <= 0:
        raise WorkerError("penalty must be greater than zero")
    breaks = value["breaks"]
    if isinstance(breaks, bool) or not isinstance(breaks, int) or breaks < 0:
        raise WorkerError("breaks must be a non-negative integer")

    if operation == "probe":
        if (signal, model, min_size, penalty, breaks) != ([], "l2", 2, 1.0, 0):
            raise WorkerError("probe requires the fixed empty-signal l2 profile")
    else:
        if len(signal) < min_size:
            raise WorkerError("signal length must be at least min_size")
        if operation == "pelt" and breaks != 0:
            raise WorkerError("pelt uses penalty and requires breaks=0")
        if operation == "binseg":
            if penalty != 1.0:
                raise WorkerError("binseg uses breaks and requires penalty=1.0")
            if breaks > len(signal) // min_size - 1:
                raise WorkerError("breaks exceed the signal/min_size bound")

    return {
        "schema": REQUEST_SCHEMA,
        "operation": operation,
        "signal": signal,
        "model": model,
        "min_size": min_size,
        "penalty": penalty,
        "breaks": breaks,
    }


def _canonical_name(name: str) -> str:
    """Normalize a distribution name for lock/metadata identity checks."""
    return re.sub(r"[-_.]+", "-", name).lower()


def locked_distributions(profile_dir: Path) -> dict[str, str]:
    """Read the complete non-project distribution inventory from the adjacent lock."""
    try:
        project = tomllib.loads((profile_dir / "pyproject.toml").read_text(encoding="utf-8"))
        lock = tomllib.loads((profile_dir / "uv.lock").read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise WorkerError("profile project/lock is missing or malformed") from exc

    project_name = project.get("project", {}).get("name")
    packages = lock.get("package")
    if not isinstance(project_name, str) or not isinstance(packages, list):
        raise WorkerError("profile project/lock has no package inventory")
    expected: dict[str, tuple[str, str]] = {}
    for row in packages:
        if not isinstance(row, dict):
            raise WorkerError("lock package row is malformed")
        name, version = row.get("name"), row.get("version")
        if not isinstance(name, str) or not isinstance(version, str):
            raise WorkerError("lock package row has no exact name/version")
        canonical = _canonical_name(name)
        if canonical == _canonical_name(project_name):
            continue
        previous = expected.get(canonical)
        if previous is not None and previous != (name, version):
            raise WorkerError("lock has ambiguous rows for one distribution")
        expected[canonical] = (name, version)

    if "ruptures" not in expected or "numpy" not in expected:
        raise WorkerError("lock must pin ruptures and numpy")
    return dict(sorted(expected.values()))


def installed_versions(profile_dir: Path) -> dict[str, str]:
    """Require every locked non-project distribution to match installed metadata."""
    versions: dict[str, str] = {}
    for name, expected in locked_distributions(profile_dir).items():
        try:
            actual = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError as exc:
            raise WorkerError(f"locked distribution is not installed: {name}") from exc
        if actual != expected:
            raise WorkerError(f"installed version does not match lock: {name}")
        versions[name] = actual
    return versions


def _breakpoints(endpoints: object, signal_length: int) -> list[int]:
    """Validate backend segment ends and omit the required terminal endpoint."""
    if not isinstance(endpoints, (list, tuple)) or not endpoints:
        raise WorkerError("backend returned no segment endpoints")
    if any(isinstance(item, bool) or not isinstance(item, numbers.Integral) for item in endpoints):
        raise WorkerError("backend returned non-integer segment endpoints")
    positions = [int(item) for item in endpoints]
    if positions[-1] != signal_length or any(
        position <= 0 or position > signal_length for position in positions
    ):
        raise WorkerError("backend did not return the terminal signal endpoint")
    if any(left >= right for left, right in itertools.pairwise(positions)):
        raise WorkerError("backend returned unordered segment endpoints")
    return positions[:-1]


def execute(request: dict[str, Any], request_bytes: bytes) -> dict[str, Any]:
    """Run the selected fixed ruptures operation and construct its exact response."""
    if sys.version_info[:2] != (3, 12):
        raise WorkerError("worker profile requires Python 3.12")
    profile_dir = Path(__file__).resolve().parent
    versions = installed_versions(profile_dir)
    try:
        import numpy as np
        import ruptures as rpt
    except ImportError as exc:
        raise WorkerError("locked ruptures backend could not be imported") from exc

    breakpoints: list[int] = []
    if request["operation"] == "pelt":
        endpoints = (
            rpt.Pelt(model=request["model"], min_size=request["min_size"])
            .fit(np.asarray(request["signal"], dtype=float))
            .predict(pen=request["penalty"])
        )
        breakpoints = _breakpoints(endpoints, len(request["signal"]))
    elif request["operation"] == "binseg":
        endpoints = (
            rpt.Binseg(model=request["model"], min_size=request["min_size"])
            .fit(np.asarray(request["signal"], dtype=float))
            .predict(n_bkps=request["breaks"])
        )
        breakpoints = _breakpoints(endpoints, len(request["signal"]))

    response = {
        "schema": RESPONSE_SCHEMA,
        "request_sha256": hashlib.sha256(request_bytes).hexdigest(),
        "python": ".".join(str(part) for part in sys.version_info[:3]),
        "versions": versions,
        "breakpoints": breakpoints,
    }
    encoded = json.dumps(response, allow_nan=False, separators=(",", ":")).encode("utf-8")
    if len(encoded) > MAX_BYTES:
        raise WorkerError("response exceeds 8 MiB")
    return response


def main() -> int:
    """Read one request and emit exactly one success response or a bounded stderr error."""
    raw = sys.stdin.buffer.read(MAX_BYTES + 1)
    try:
        request = decode_request(raw)
        response = execute(request, raw)
        encoded = json.dumps(response, allow_nan=False, separators=(",", ":"))
        sys.stdout.write(encoded + "\n")
        sys.stdout.flush()
    except Exception as exc:
        message = " ".join(str(exc).split())[:240] or type(exc).__name__
        sys.stderr.write(f"ruptures worker error: {message}\n")
        sys.stderr.flush()
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
