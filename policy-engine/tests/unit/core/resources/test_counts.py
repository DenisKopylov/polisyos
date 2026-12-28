"""Distinguish persisted work-space counts across JSON number and parser boundaries."""

import json
import sys

import pytest

from polisyos.core.contracts.resource_policy import JSON_SAFE_INTEGER_MAX
from polisyos.core.resources import decode_exact_count, encode_exact_count


@pytest.mark.parametrize("value", [0, 1, JSON_SAFE_INTEGER_MAX, 1 << 53, (1 << 53) + 1])
def test_count_roundtrip_preserves_adjacent_numbers(value: int) -> None:
    """Legacy safe numbers remain numbers, wide neighboring counts stay distinct."""
    wire = json.loads(json.dumps(encode_exact_count(value)))
    assert isinstance(wire, int) is (value <= JSON_SAFE_INTEGER_MAX)
    assert decode_exact_count(wire) == value
    assert encode_exact_count(value + 1) != wire


def test_count_roundtrip_does_not_need_decimal_parser_changes() -> None:
    """A wide exact integer survives an ordinary JSON reader with its own limits."""
    digits = sys.get_int_max_str_digits()
    count = (1 << 100_001) - 100_002
    text = json.dumps({"omitted": encode_exact_count(count)})
    assert decode_exact_count(json.loads(text)["omitted"]) == count
    assert sys.get_int_max_str_digits() == digits


@pytest.mark.parametrize(
    "value",
    [
        0.0,
        True,
        -1,
        None,
        1 << 53,
        "0x0",
        "123",
        "0x",
        "0x-1",
        "0X20000000000000",
        "0x020000000000000",
        "0x2000000000000A",
        "0x20_000000000000",
    ],
)
def test_count_wire_rejects_aliases_and_unsafe_json_numbers(value: object) -> None:
    """Do not silently normalize ambiguous encodings on read."""
    with pytest.raises(ValueError, match="canonical"):
        decode_exact_count(value)


@pytest.mark.parametrize("value", [True, -1, 1.0])
def test_count_source_must_be_an_exact_nonnegative_integer(value: int) -> None:
    """Reject coercions before persistent work accounting."""
    with pytest.raises(ValueError, match="nonnegative"):
        encode_exact_count(value)
