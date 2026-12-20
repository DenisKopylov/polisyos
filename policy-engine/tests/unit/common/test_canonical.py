from __future__ import annotations

import math

import pytest

from polisyos.common.canonical import CanonSpec, from_canonical_bytes, to_canonical_bytes


class ConsumerProfileError(ValueError):
    """Error selected by a caller-specific canonical tag profile."""


def test_caller_profile_round_trips_nested_bytes_and_rejects_other_tags() -> None:
    allowed_tags = frozenset({"bytes"})
    payload = {"records": [{"raw": b"\x00\xff"}]}

    encoded = to_canonical_bytes(
        payload,
        canonical_types=allowed_tags,
        violation_type=ConsumerProfileError,
    )

    assert encoded == (b'{"records":[{"raw":{"_type":"bytes","data":"AP8=","encoding":"base64"}}]}')
    assert (
        from_canonical_bytes(
            encoded,
            canonical_types=allowed_tags,
            violation_type=ConsumerProfileError,
        )
        == payload
    )

    with pytest.raises(
        ConsumerProfileError, match="Unknown canonical _type: 'date'"
    ) as encode_error:
        to_canonical_bytes(
            {"outer": [{"_type": "date", "iso": "2026-10-10"}]},
            canonical_types=allowed_tags,
            violation_type=ConsumerProfileError,
        )
    assert type(encode_error.value) is ConsumerProfileError

    with pytest.raises(
        ConsumerProfileError, match="Unknown canonical _type: 'date'"
    ) as decode_error:
        from_canonical_bytes(
            b'{"outer":[{"_type":"date","iso":"2026-10-10"}]}',
            canonical_types=allowed_tags,
            violation_type=ConsumerProfileError,
        )
    assert type(decode_error.value) is ConsumerProfileError


@pytest.mark.parametrize(("version", "leaf_depth"), [("0.2.0", 3), ("0.3.0", 2)])
def test_native_json_leaves_obey_depth_tags_and_numeric_identity(
    version: str, leaf_depth: int
) -> None:
    """Plain leaves still pass depth checks, including below an ordinary map."""
    payload = {"values": [None, True, 1, "1"]}
    raw = b'{"values":[null,true,1,"1"]}'
    assert to_canonical_bytes(payload, spec=CanonSpec(version=version, max_depth=leaf_depth)) == raw
    decoded = from_canonical_bytes(raw, version=version, max_depth=2)
    assert [type(v) for v in decoded["values"]] == [type(None), bool, int, str]
    with pytest.raises(ConsumerProfileError, match="recursion depth"):
        to_canonical_bytes(
            payload,
            spec=CanonSpec(version=version, max_depth=leaf_depth - 1),
            violation_type=ConsumerProfileError,
        )
    with pytest.raises(ConsumerProfileError, match="recursion depth"):
        from_canonical_bytes(raw, version=version, max_depth=1, violation_type=ConsumerProfileError)
    with pytest.raises(ConsumerProfileError, match="float forbidden"):
        to_canonical_bytes(
            {"values": [0.0]},
            spec=CanonSpec(version=version, forbid_floats=True),
            violation_type=ConsumerProfileError,
        )
    decoded = from_canonical_bytes(b'{"values":[-0.0]}', version=version)
    assert type(decoded["values"][0]) is float
    assert math.copysign(1.0, decoded["values"][0]) == -1.0
