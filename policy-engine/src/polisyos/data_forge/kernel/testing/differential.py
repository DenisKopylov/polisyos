"""Differential comparison helpers for Data Forge migration gates."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, cast

from pydantic import Field

from polisyos.data_forge.kernel._base import DataForgeModel
from polisyos.data_forge.kernel.io import sha256_file

if TYPE_CHECKING:
    from collections.abc import Iterator


class DifferentialComparison(DataForgeModel):
    """Result of comparing one legacy artifact with its Data Forge candidate."""

    name: str = Field(min_length=1)
    passed: bool
    expected_path: str = ""
    observed_path: str = ""
    expected_sha256: str = Field(default="", pattern=r"^$|[0-9a-f]{64}$")
    observed_sha256: str = Field(default="", pattern=r"^$|[0-9a-f]{64}$")
    message: str = ""


def compare_file_sha256(
    expected_path: str | Path,
    observed_path: str | Path,
    *,
    name: str | None = None,
) -> DifferentialComparison:
    """Compare two files by SHA-256 digest."""
    expected = Path(expected_path)
    observed = Path(observed_path)
    comparison_name = name or expected.name or "artifact"
    if not expected.exists() or not observed.exists():
        return DifferentialComparison(
            name=comparison_name,
            passed=False,
            expected_path=str(expected),
            observed_path=str(observed),
            message="expected and observed files must both exist",
        )

    expected_hash = sha256_file(expected)
    observed_hash = sha256_file(observed)
    return DifferentialComparison(
        name=comparison_name,
        passed=expected_hash == observed_hash,
        expected_path=str(expected),
        observed_path=str(observed),
        expected_sha256=expected_hash,
        observed_sha256=observed_hash,
        message="" if expected_hash == observed_hash else "sha256 mismatch",
    )


def compare_json_files(
    expected_path: str | Path,
    observed_path: str | Path,
    *,
    ignored_top_level_keys: tuple[str, ...] = (),
    name: str | None = None,
) -> DifferentialComparison:
    """Compare JSON object files, optionally ignoring volatile top-level keys."""
    expected = Path(expected_path)
    observed = Path(observed_path)
    comparison_name = name or expected.name or "json"
    if not expected.exists() or not observed.exists():
        return DifferentialComparison(
            name=comparison_name,
            passed=False,
            expected_path=str(expected),
            observed_path=str(observed),
            message="expected and observed JSON files must both exist",
        )

    expected_payload = _without_ignored_keys(_read_json_object(expected), ignored_top_level_keys)
    observed_payload = _without_ignored_keys(_read_json_object(observed), ignored_top_level_keys)
    expected_bytes = _canonical_json_bytes(expected_payload)
    observed_bytes = _canonical_json_bytes(observed_payload)
    expected_hash = _sha256_bytes(expected_bytes)
    observed_hash = _sha256_bytes(observed_bytes)
    return DifferentialComparison(
        name=comparison_name,
        passed=expected_payload == observed_payload,
        expected_path=str(expected),
        observed_path=str(observed),
        expected_sha256=expected_hash,
        observed_sha256=observed_hash,
        message="" if expected_payload == observed_payload else "json payload mismatch",
    )


def compare_nested_metric_deltas(
    baseline: dict[str, object],
    candidate: dict[str, object],
) -> dict[str, int | float]:
    """Subtract matching numeric leaves, treating absent leaves as zero.

    Dots separate path segments. Literal dots and backslashes inside a segment
    are escaped with a backslash, preserving existing ordinary metric names.
    Integer counters retain exact arithmetic and boolean leaves are ignored.
    """
    baseline_metrics = dict(_numeric_metric_leaves(baseline, ()))
    candidate_metrics = dict(_numeric_metric_leaves(candidate, ()))
    deltas: dict[str, int | float] = {}
    for key in sorted(baseline_metrics.keys() | candidate_metrics.keys()):
        old = baseline_metrics.get(key)
        new = candidate_metrics.get(key)
        if old is None:
            delta = new
        elif new is None:
            delta = -old
        elif old == new:
            continue
        else:
            delta = _subtract_metrics(new, old)
        if delta is not None and delta != 0:
            deltas[key] = delta
    return deltas


def _numeric_metric_leaves(
    value: object, path: tuple[str, ...]
) -> Iterator[tuple[str, int | float]]:
    if isinstance(value, bool):
        return
    if isinstance(value, int | float):
        yield ".".join(path), value
    elif isinstance(value, dict):
        for key, item in cast("dict[object, object]", value).items():
            segment = str(key).replace("\\", "\\\\").replace(".", r"\.")
            yield from _numeric_metric_leaves(item, (*path, segment))


def _subtract_metrics(new: int | float, old: int | float) -> int | float:
    if isinstance(new, int) and isinstance(old, float) and old.is_integer():
        exact_delta = new - int(old)
    elif isinstance(old, int) and isinstance(new, float) and new.is_integer():
        exact_delta = int(new) - old
    else:
        return new - old
    return float(exact_delta) if abs(exact_delta) <= 2**53 else exact_delta


def _read_json_object(path: Path) -> dict[str, object]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"expected JSON object at {path}")
    return {str(key): value for key, value in payload.items()}


def _without_ignored_keys(
    payload: dict[str, object],
    ignored_top_level_keys: tuple[str, ...],
) -> dict[str, object]:
    ignored = set(ignored_top_level_keys)
    return {key: value for key, value in payload.items() if key not in ignored}


def _canonical_json_bytes(payload: dict[str, object]) -> bytes:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )


def _sha256_bytes(payload: bytes) -> str:
    from polisyos.data_forge.kernel.io import sha256_bytes

    return sha256_bytes(payload)


__all__ = [
    "DifferentialComparison",
    "compare_file_sha256",
    "compare_json_files",
    "compare_nested_metric_deltas",
]
