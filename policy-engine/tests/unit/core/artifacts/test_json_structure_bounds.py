"""Raw JSON capacity uses Core's lexical scanner before the caller's decoder."""

from __future__ import annotations

import json

import pytest

from polisyos.core.artifacts.canonical_profile import (
    CoreJsonReadBoundsRefusalError,
    CoreJsonReadLimits,
    enforce_core_json_structure_bounds,
)


def _limits(*, size: int, depth: int, elements: int) -> CoreJsonReadLimits:
    return CoreJsonReadLimits(
        max_bytes=size, max_depth=depth, max_elements=elements, max_manifest_bytes=1
    )


@pytest.mark.parametrize(
    ("size_delta", "depth", "elements", "failure"),
    [(0, 2, 4, None), (-1, 2, 4, "max_bytes"), (0, 1, 4, "max_depth"), (0, 2, 3, "max_elements")],
)
def test_raw_structure_distinguishes_bytes_depth_and_nodes(
    size_delta: int, depth: int, elements: int, failure: str | None
) -> None:
    # Escaped quotes and braces inside a string must not count as structure.
    raw = b'[{"x":"a\\"{b}[c]"}]'
    limits = _limits(size=len(raw) + size_delta, depth=depth, elements=elements)
    if failure is None:
        enforce_core_json_structure_bounds(raw, limits=limits)
        assert json.loads(raw) == [{"x": 'a"{b}[c]'}]
    else:
        with pytest.raises(CoreJsonReadBoundsRefusalError) as error:
            enforce_core_json_structure_bounds(raw, limits=limits)
        assert error.value.limit_name == failure


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16", "utf-32", "utf-16-be", "utf-32-le"])
def test_json_structure_spans_encoded_boundaries(encoding: str) -> None:
    raw = ('{"a":"' + "x" * 8184 + '🌏","b":[[0]]}').encode(encoding)
    enforce_core_json_structure_bounds(raw, limits=_limits(size=len(raw), depth=3, elements=7))
    with pytest.raises(CoreJsonReadBoundsRefusalError) as error:
        enforce_core_json_structure_bounds(raw, limits=_limits(size=len(raw), depth=2, elements=7))
    assert error.value.limit_name == "max_depth"


def test_structure_check_does_not_claim_grammar_validity() -> None:
    raw = b'{"a":}'
    enforce_core_json_structure_bounds(raw, limits=_limits(size=len(raw), depth=1, elements=2))
    with pytest.raises(json.JSONDecodeError):
        json.loads(raw)


def test_string_escape_at_chunk_boundary_does_not_create_false_nodes() -> None:
    raw = b'{"x":"' + b"a" * 16_377 + b'\\"[{}]"}'
    assert raw[16_383] == ord("\\")
    enforce_core_json_structure_bounds(raw, limits=_limits(size=len(raw), depth=1, elements=3))
    assert json.loads(raw)["x"].endswith('"[{}]')
