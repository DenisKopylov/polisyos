from __future__ import annotations

import hashlib

import pytest
from pydantic import ValidationError

from polisyos.core.contracts import DataNeed, DataNeedSourceRefV1


def _digest(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_data_need_source_ref_is_opaque_and_legacy_serialization_is_stable() -> None:
    source = "Reduce unemployment rate in 2024"
    excerpt = "unemployment rate"
    start = source.index(excerpt)
    source_ref = DataNeedSourceRefV1(
        source_kind="request_text",
        source_sha256=_digest(source),
        span_sha256=_digest(excerpt),
        offset_start=start,
        offset_end=start + len(excerpt),
    )

    assert source_ref.binds_to(source)
    assert not source_ref.binds_to(source.replace("unemployment", "employment"))
    assert not source_ref.binds_to(source + " changed")
    assert source_ref.source_index is None

    legacy = DataNeed(metric="fixture.metric")
    assert "source_ref" not in legacy.model_dump(mode="json")

    bound = DataNeed(metric="fixture.metric", source_ref=source_ref)
    payload = bound.model_dump(mode="json")
    assert "source_text" not in payload
    assert payload["source_ref"]["span_sha256"] == _digest(excerpt)
    assert DataNeed.model_validate(payload).source_ref == source_ref


@pytest.mark.parametrize(
    "payload",
    [
        {
            "source_kind": "goal",
            "source_sha256": _digest("Goal one"),
            "span_sha256": _digest("Goal"),
            "offset_start": 0,
            "offset_end": 4,
        },
        {
            "source_kind": "request_text",
            "source_sha256": _digest("Goal one"),
            "span_sha256": _digest("Goal"),
            "offset_start": 3,
            "offset_end": 3,
        },
    ],
)
def test_data_need_source_ref_rejects_unbound_or_empty_scope(payload: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        DataNeedSourceRefV1.model_validate(payload)
