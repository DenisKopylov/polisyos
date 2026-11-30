"""Exact likelihood and packed-evidence checks for ordered interval hits."""

import math

import numpy as np
import pytest

from polisyos.ir.analytics._interval_coverage import (
    _CoverageObservations,
    evaluate_interval_coverage_tests,
)


def test_joint_coverage_reference_excludes_the_transition_between_sequences() -> None:
    hits = np.asarray([True, True, False, False, True, True, False, True, True])
    result = evaluate_interval_coverage_tests(hits, 0.5, sequence_lengths=[5, 4])

    assert result.transition_counts == {"00": 2, "01": 2, "10": 2, "11": 1}
    assert result.unconditional is not None
    assert result.independence is not None
    assert result.conditional is not None
    null_loglik = 9 * math.log(0.5)
    all_hit_loglik = 6 * math.log(2 / 3) + 3 * math.log(1 / 3)
    pooled_loglik = 4 * math.log(4 / 7) + 3 * math.log(3 / 7)
    stratified_loglik = 4 * math.log(0.5) + 2 * math.log(2 / 3) + math.log(1 / 3)
    joint = 2 * ((all_hit_loglik - null_loglik) + (stratified_loglik - pooled_loglik))
    assert result.conditional.degrees_of_freedom == 2
    assert result.conditional.statistic == pytest.approx(joint)
    assert result.conditional.pvalue == pytest.approx(math.exp(-joint / 2))


def test_current_packed_evidence_rejects_a_bit_beyond_the_observed_sequence() -> None:
    hits = np.asarray([True, True, False, False, True, True, False, True, True])
    packed = evaluate_interval_coverage_tests(hits, 0.5, sequence_lengths=[5, 4])
    assert packed.observations is not None
    np.testing.assert_array_equal(packed.observations.hits(9), hits)
    payload = packed.observations.model_dump()
    payload["hit_bits"] = payload["hit_bits"][:-1] + "1"

    with pytest.raises(ValueError, match="trailing bits"):
        _CoverageObservations.model_validate(payload).hits(9)
