"""Bound candidate package comparisons against an admitted operational profile."""

from __future__ import annotations

from polisyos.core.contracts import ResolvedLimit

PACKAGE_WORK_OPERATION = "policy_package_native_trials"
PACKAGE_WORK_UNIT = "native_trials"
LEGACY_MAX_PACKAGE_MEASURES = 6


def package_native_trial_upper_bound(measures: int) -> int:
    """Bound native selections without constructing the pair or subset space.

    The current package compares baseline, each singleton and pair, the full
    program, a requested residue, one direct removal per measure and the
    resulting legal residue. The requested residue duplicates either the full
    program or at least one removal, so only one extra legal residue is needed
    in this upper bound. This is not an assertion of causal completeness.
    """
    if type(measures) is not int or measures < 2:
        raise ValueError("package_work_measure_count_invalid")
    return measures * (measures - 1) // 2 + 2 * measures + 3


def require_package_work_profile(profile: ResolvedLimit | None, measures: int) -> ResolvedLimit:
    """Require an owner-selected, internally replayable budget for extended work.

    A profile limits computation; it grants no legal, scientific, resource, or
    publication authority. Candidate content cannot select this profile.
    """
    if profile is None:
        raise ValueError("package_extended_work_profile_required")
    profile = ResolvedLimit.model_validate(profile.model_dump(mode="python"))
    if profile.operation != PACKAGE_WORK_OPERATION or profile.unit != PACKAGE_WORK_UNIT:
        raise ValueError("package_extended_work_profile_scope_mismatch")
    if profile.reason != "bounded" or profile.effective is None:
        raise ValueError("package_extended_work_capacity_not_established")
    required = package_native_trial_upper_bound(measures)
    if required > profile.effective:
        raise ValueError(
            f"package_extended_work_budget_exceeded:required={required}:allowed={profile.effective}"
        )
    return profile
