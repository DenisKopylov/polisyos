"""Check the trusted preflight for bounded native package comparisons."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from polisyos.core.contracts.resource_policy import resolve_limit
from polisyos.runtime.quality.policy_package import _denominator
from polisyos.runtime.quality.policy_package_work import (
    PACKAGE_WORK_OPERATION,
    PACKAGE_WORK_UNIT,
    package_native_trial_upper_bound,
    require_package_work_profile,
)


def _profile(*, available: int | None):
    return resolve_limit(
        operation=PACKAGE_WORK_OPERATION,
        unit=PACKAGE_WORK_UNIT,
        constraints={"executor": available},
        profile_version="test.package.profile.v1",
    )


def test_native_package_work_is_bounded_before_subsets_are_built() -> None:
    assert package_native_trial_upper_bound(7) == 38
    assert package_native_trial_upper_bound(1_000_000) == 500_001_500_003
    assert require_package_work_profile(_profile(available=38), 7).effective == 38
    with pytest.raises(ValueError, match="budget_exceeded:required=38:allowed=37"):
        require_package_work_profile(_profile(available=37), 7)
    with pytest.raises(ValueError, match="profile_required"):
        require_package_work_profile(None, 7)
    with pytest.raises(ValueError, match="capacity_not_established"):
        require_package_work_profile(_profile(available=None), 7)
    with pytest.raises(ValueError, match="scope_mismatch"):
        require_package_work_profile(
            resolve_limit(operation="other", unit=PACKAGE_WORK_UNIT, constraints={"executor": 38}),
            7,
        )
    forged = _profile(available=1).model_copy(update={"effective": 38})
    with pytest.raises(ValueError, match="capacity decision does not match inputs"):
        require_package_work_profile(forged, 7)


def test_preflight_bound_covers_the_real_package_denominator() -> None:
    for n in range(2, 9):
        names = tuple(f"p{i}" for i in range(n))
        for chain in (False, True):
            needs = {name: (names[i - 1],) if chain and i else () for i, name in enumerate(names)}
            basis = SimpleNamespace(measure_ids=names, needs=needs)
            for mask in range(1 << n):
                removed = tuple(name for i, name in enumerate(names) if mask & (1 << i))
                request = SimpleNamespace(removed_measures=removed)
                # The additional legal residue can add at most one native arm.
                assert len(_denominator(basis, request)) + 1 <= package_native_trial_upper_bound(n)
