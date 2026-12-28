"""Operational limits must replay from selected inputs."""

import json

import pytest

from polisyos.core.contracts import (
    CONSTRAINT_STORE_CAPACITY_OPERATION,
    CONSTRAINT_STORE_CAPACITY_PROFILE_VERSION,
    CONSTRAINT_STORE_CAPACITY_UNIT,
    resolve_constraint_store_capacity,
    verify_constraint_store_capacity,
)
from polisyos.core.contracts.resource_policy import (
    ResolvedLimit,
    next_window,
    resolve_limit,
    verify_limit,
)


def test_archived_limit_is_not_fresh_admission(tmp_path):
    old = {
        "operation": "collect.page",
        "unit": "rows",
        "constraints": {"tenant": 44, "provider": 91},
        "requested": 90,
        "profile_version": "v1",
    }
    first = resolve_limit(**old)
    path = tmp_path / "saved.json"
    path.write_text(first.model_dump_json())
    other = {**old, "constraints": {"tenant": 13, "provider": 91}, "profile_version": "v2"}
    assert resolve_limit(**other).effective == 13
    read = ResolvedLimit.model_validate_json(path.read_bytes())
    assert verify_limit(read, **old).effective == 44
    assert read.limiting_sources == ("tenant",)
    for change in [
        other,
        {"operation": "query"},
        {"unit": "bytes"},
        {"constraints": {"provider": 91}},
        {"requested": 89},
    ]:
        with pytest.raises(ValueError, match="mismatch"):
            verify_limit(read, **{**old, **change})
    one = {**old, "requested": 1}
    forged = resolve_limit(**one).model_copy(update={"effective": True})
    with pytest.raises(ValueError):
        verify_limit(forged, **one)
    tampered = json.loads(path.read_bytes())
    tampered.update(effective=90)
    with pytest.raises(ValueError):
        ResolvedLimit.model_validate_json(json.dumps(tampered))


def test_narrowing_unknown_exhaustion_and_governed_units():
    def page(**kw):
        return resolve_limit(
            **{
                "operation": "read",
                "unit": "bytes",
                "constraints": {"user": 40, "executor": 60},
                **kw,
            }
        )

    assert page(requested=2).effective == 2
    assert page(requested=41).effective == 40
    assert page(requested=40).limiting_sources == ("request", "user")
    assert page(requested=0).reason == "exhausted"
    unknown = page(constraints={"worker": None, "user": 3})
    assert (unknown.effective, unknown.reason, unknown.limiting_sources) == (
        None,
        "unknown",
        ("worker",),
    )
    for dimension in ("entries", "values", "characters"):
        declared = {
            "operation": "lever.slice",
            "unit": dimension,
            "constraints": {"worker": 3},
            "profile_version": "v1",
            "requested": 2,
        }
        selected = resolve_limit(**declared)
        assert verify_limit(selected, **declared).effective == 2
        with pytest.raises(ValueError, match="mismatch"):
            verify_limit(resolve_limit(**{**declared, "unit": "mystery"}), **declared)
    for bad in [
        {"constraints": {}},
        {"constraints": {"request": 1}},
        {"requested": True},
        {"unit": " "},
        {"requested": -1},
    ]:
        with pytest.raises(ValueError):
            page(**bad)


def test_growth_requires_stability_and_shrinks_with_capacity():
    current = 10
    path = []
    for ceiling, age, pressure in [
        (5, 0, False),
        (10, 1, False),
        (9, 2, False),
        (6, 3, False),
        (8, 0, True),
        (None, 4, False),
        (8, 3, False),
    ]:
        current = next_window(
            current=current, capacity=ceiling, stable_samples=age, pressured=pressure
        )
        path.append(current)
    assert path == [5, 5, 5, 6, 3, 0, 1]


def test_constraint_store_capacity_is_one_versioned_owner_resolved_policy():
    defaults = resolve_constraint_store_capacity()
    assert (
        defaults.operation,
        defaults.unit,
        defaults.profile_version,
        defaults.effective,
        defaults.limiting_sources,
    ) == (
        CONSTRAINT_STORE_CAPACITY_OPERATION,
        CONSTRAINT_STORE_CAPACITY_UNIT,
        CONSTRAINT_STORE_CAPACITY_PROFILE_VERSION,
        40,
        ("constraint_store_owner",),
    )

    narrowed = resolve_constraint_store_capacity(
        constraints={"workspace_owner": 128, "runtime_capacity": 150}, requested=96
    )
    assert narrowed.effective == 96
    assert narrowed.limiting_sources == ("request",)
    assert (
        verify_constraint_store_capacity(
            narrowed,
            constraints={"workspace_owner": 128, "runtime_capacity": 150},
            requested=96,
        )
        == narrowed
    )

    wider_request = resolve_constraint_store_capacity(
        constraints={"workspace_owner": 128, "runtime_capacity": 150}, requested=256
    )
    assert wider_request.effective == 128
    assert wider_request.limiting_sources == ("workspace_owner",)
    with pytest.raises(ValueError, match="mismatch"):
        verify_constraint_store_capacity(
            wider_request,
            constraints={"workspace_owner": 256, "runtime_capacity": 150},
            requested=256,
        )

    unestablished = resolve_constraint_store_capacity(
        constraints={"workspace_owner": None, "runtime_capacity": 150},
        requested=96,
    )
    assert unestablished.effective is None
    assert unestablished.reason == "unknown"

    tampered = narrowed.model_copy(update={"effective": 128})
    with pytest.raises(ValueError, match="capacity decision does not match inputs"):
        verify_constraint_store_capacity(
            tampered,
            constraints={"workspace_owner": 128, "runtime_capacity": 150},
            requested=96,
        )
