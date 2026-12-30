from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest

from polisyos.core.artifacts import CanonInfo, ProducerInfo, SchemaInfo
from polisyos.core.canon import CanonSpec, to_canonical_bytes
from polisyos.runtime.quality.multi_region_program import (
    _RESULT_CANON,
    _RESULT_PRODUCER,
    _RESULT_SCHEMA,
    _compose_program_status,
    _newly_completed_member_keys,
    _resource_interval_result,
    _validate_result_manifest,
)


def test_member_completion_reconciles_positional_permutation_by_stable_id() -> None:
    newly_completed = _newly_completed_member_keys(
        baseline_keys=("int:101", "int:203", "int:307"),
        full_keys=("int:307", "int:101", "int:203"),
        baseline_values=np.asarray([0.0, 2.0, 0.0]),
        full_values=np.asarray([2.0, 0.0, 2.0]),
        threshold=1.0,
    )

    assert newly_completed == ("int:307",)


@pytest.mark.parametrize(
    ("baseline_keys", "full_keys", "error_code"),
    [
        (
            ("int:1", "int:1"),
            ("int:1", "int:2"),
            "multi_region_member_identity_not_unique",
        ),
        (
            ("int:1", "int:2"),
            ("int:1", "int:3"),
            "multi_region_member_roster_changed_between_baseline_and_full",
        ),
    ],
)
def test_member_completion_rejects_duplicate_or_changed_membership(
    baseline_keys: tuple[str, ...], full_keys: tuple[str, ...], error_code: str
) -> None:
    with pytest.raises(ValueError, match=error_code):
        _newly_completed_member_keys(
            baseline_keys=baseline_keys,
            full_keys=full_keys,
            baseline_values=np.asarray([0.0, 0.0]),
            full_values=np.asarray([1.0, 1.0]),
            threshold=1.0,
        )


def test_result_numeric_canon_rejects_nonfinite_values() -> None:
    for value in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError):
            to_canonical_bytes({"threshold": value}, _RESULT_CANON)


def test_result_reader_rejects_a_changed_canonical_profile() -> None:
    selected_manifest = SimpleNamespace(
        producer=_RESULT_PRODUCER,
        artifact_schema=_RESULT_SCHEMA,
        canon=CanonInfo.from_spec(_RESULT_CANON),
        inputs=[],
    )
    _validate_result_manifest(selected_manifest, [])

    changed_manifest = SimpleNamespace(
        producer=_RESULT_PRODUCER,
        artifact_schema=_RESULT_SCHEMA,
        canon=CanonInfo.from_spec(CanonSpec(forbid_floats=False, exclude_none=False)),
        inputs=[],
    )

    with pytest.raises(ValueError, match="multi_region_result_owner_or_inputs_mismatch"):
        _validate_result_manifest(changed_manifest, [])


def test_result_reader_rejects_mismatched_producer_schema_and_inputs() -> None:
    expected_inputs = ["program-input"]
    manifest = SimpleNamespace(
        producer=_RESULT_PRODUCER,
        artifact_schema=_RESULT_SCHEMA,
        canon=CanonInfo.from_spec(_RESULT_CANON),
        inputs=expected_inputs,
    )
    _validate_result_manifest(manifest, expected_inputs)

    changed_manifests = (
        SimpleNamespace(
            producer=ProducerInfo(component="another.producer", version="1.0"),
            artifact_schema=_RESULT_SCHEMA,
            canon=CanonInfo.from_spec(_RESULT_CANON),
            inputs=expected_inputs,
        ),
        SimpleNamespace(
            producer=_RESULT_PRODUCER,
            artifact_schema=SchemaInfo(name=_RESULT_SCHEMA.name, version="2.0"),
            canon=CanonInfo.from_spec(_RESULT_CANON),
            inputs=expected_inputs,
        ),
        SimpleNamespace(
            producer=_RESULT_PRODUCER,
            artifact_schema=_RESULT_SCHEMA,
            canon=CanonInfo.from_spec(_RESULT_CANON),
            inputs=["another-input"],
        ),
    )
    for changed_manifest in changed_manifests:
        with pytest.raises(ValueError, match="multi_region_result_owner_or_inputs_mismatch"):
            _validate_result_manifest(changed_manifest, expected_inputs)


@pytest.mark.parametrize(
    ("service_limit", "expected_state", "expected_reason", "expected_status"),
    [
        (109, "exceeded", "whole_program_shared_operator_pool_exceeded", "blocked"),
        (
            110,
            "unavailable",
            "whole_program_shared_operator_pool_interval_crosses_limit",
            "contested",
        ),
        (
            115,
            "unavailable",
            "whole_program_shared_operator_pool_interval_crosses_limit",
            "contested",
        ),
        (120, "within_limit", None, "contested"),
    ],
)
def test_repeated_service_interval_requires_both_bounds_and_preserves_overlap_status(
    service_limit: int,
    expected_state: str,
    expected_reason: str | None,
    expected_status: str,
) -> None:
    resource_state, reason = _resource_interval_result(110, 120, service_limit)
    status = _compose_program_status(
        resource_state,
        ("locally_consistent",) * 3,
        ("limited",) * 3,
        has_cross_region_overlap=True,
    )

    assert (resource_state, reason, status) == (expected_state, expected_reason, expected_status)


def test_uncertain_shared_resource_without_a_stronger_gate_is_limited() -> None:
    resource_state, reason = _resource_interval_result(None, 120, 115)

    status = _compose_program_status(
        resource_state,
        ("locally_consistent",) * 3,
        ("admissible",) * 3,
        has_cross_region_overlap=False,
    )

    assert (resource_state, reason, status) == (
        "unavailable",
        "whole_program_shared_operator_pool_unverified",
        "limited",
    )


def test_shared_resource_interval_refuses_missing_or_inverted_bounds() -> None:
    assert _resource_interval_result(None, 120, 115) == (
        "unavailable",
        "whole_program_shared_operator_pool_unverified",
    )
    with pytest.raises(ValueError, match="multi_region_resource_bounds_inverted"):
        _resource_interval_result(121, 120, 115)


@pytest.mark.parametrize(
    ("lower_bound", "upper_bound", "service_limit", "expected"),
    [
        (116, None, 115, ("exceeded", "whole_program_shared_operator_pool_exceeded")),
        (None, 115, 115, ("within_limit", None)),
        (114, None, 115, ("unavailable", "whole_program_shared_operator_pool_unverified")),
        (None, 116, 115, ("unavailable", "whole_program_shared_operator_pool_unverified")),
    ],
)
def test_one_sided_resource_bound_proves_only_decisive_outcomes(
    lower_bound: int | None,
    upper_bound: int | None,
    service_limit: int,
    expected: tuple[str, str | None],
) -> None:
    assert _resource_interval_result(lower_bound, upper_bound, service_limit) == expected
