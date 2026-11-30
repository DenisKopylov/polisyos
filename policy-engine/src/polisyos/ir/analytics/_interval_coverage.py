"""Likelihood-ratio diagnostics for observed forecast interval hits."""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from collections.abc import Sequence

INTERVAL_COVERAGE_TEST_RULE = "christoffersen_uc_all_n_plus_ind_within_sequences_v1"


@dataclass(frozen=True, slots=True)
class _LikelihoodRatio:
    statistic: float
    degrees_of_freedom: int
    pvalue: float


class _CoverageObservations(BaseModel):
    """Packed ordered observations under an exact test rule."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    rule: Literal["christoffersen_uc_all_n_plus_ind_within_sequences_v1"] = (
        INTERVAL_COVERAGE_TEST_RULE
    )
    nominal_coverage: float = Field(gt=0.0, lt=1.0)
    hit_bits: str = Field(pattern=r"^[0-9a-f]+$")
    sequence_lengths: list[int]

    def hits(self, observation_count: int) -> np.ndarray:
        if (
            len(self.hit_bits) != 2 * ((observation_count + 7) // 8)
            or any(length <= 0 for length in self.sequence_lengths)
            or sum(self.sequence_lengths) != observation_count
        ):
            raise ValueError("coverage evidence does not partition the observations")
        packed = np.frombuffer(bytes.fromhex(self.hit_bits), dtype=np.uint8)
        fine_bits = np.unpackbits(packed)
        if fine_bits[observation_count:].any():
            raise ValueError("coverage evidence contains trailing bits")
        return fine_bits[:observation_count]


@dataclass(frozen=True, slots=True)
class IntervalCoverageTests:
    """Separate asymptotic likelihood-ratio tests and their observed sample bases."""

    observation_count: int
    sequence_count: int
    transition_counts: dict[str, int] | None = None
    unconditional: _LikelihoodRatio | None = None
    independence: _LikelihoodRatio | None = None
    conditional: _LikelihoodRatio | None = None
    conditional_on_first: _LikelihoodRatio | None = None
    unavailable_reason: str | None = None
    observations: _CoverageObservations | None = None

    def to_diagnostic(self) -> dict[str, Any]:
        """Return the diagnostic consumed by forecast summaries and their readers."""
        diagnostic = asdict(self)
        del diagnostic["observations"]
        return {
            "rule": INTERVAL_COVERAGE_TEST_RULE,
            "pvalue_reference": "asymptotic_chi_square",
            "null": "independent_bernoulli_misses_at_the_nominal_rate",
            **diagnostic,
        }

    def observed_evidence(self) -> dict[str, Any] | None:
        """Return compact, versioned source bytes for a consumer to recompute."""
        return self.observations.model_dump(mode="json") if self.observations is not None else None


def _bernoulli_mle_log_likelihood(misses: int, observations: int) -> float:
    hits = observations - misses
    if misses == 0 or hits == 0:
        return 0.0
    return misses * math.log(misses / observations) + hits * math.log(hits / observations)


def _nominal_log_likelihood(misses: int, observations: int, nominal_coverage: float) -> float:
    return misses * math.log1p(-nominal_coverage) + (observations - misses) * math.log(
        nominal_coverage
    )


def _test(statistic: float, df: int) -> _LikelihoodRatio:
    # Nesting makes each LR nonnegative in exact arithmetic.
    statistic = max(0.0, statistic)
    pvalue = math.erfc(math.sqrt(statistic / 2.0)) if df == 1 else math.exp(-statistic / 2.0)
    return _LikelihoodRatio(statistic=statistic, degrees_of_freedom=df, pvalue=pvalue)


def evaluate_interval_coverage_tests(
    covered: np.ndarray,
    nominal_coverage: float,
    *,
    sequence_lengths: Sequence[int] | None = None,
) -> IntervalCoverageTests:
    """Evaluate UC, IND and joint CC on ordered hits at one nominal coverage.

    Args:
        covered: One boolean hit per observed trial, in sequence order.
        nominal_coverage: Null probability of a hit for each trial.
        sequence_lengths: Optional partition into contiguous sequences. Gaps
            between sequences never contribute Markov transitions.

    Returns:
        UC uses all observations. IND compares Bernoulli and first-order
        Markov likelihoods within sequences. The primary joint test uses
        LRuc + LRind (df=2). The transition-only comparison conditions on
        each sequence's first observation. When either predecessor or
        successor state is absent, only unconditional coverage is identified.
        P-values use asymptotic reference distributions.

    Raises:
        ValueError: The nominal coverage or the sequence partition is invalid.
    """
    if not 0.0 < nominal_coverage < 1.0:
        raise ValueError("nominal_coverage must stay inside (0, 1)")
    hits = np.asarray(covered, dtype=bool)
    if hits.ndim != 1:
        raise ValueError("coverage tests require one ordered hit per trial")
    n_obs = hits.size
    lengths = sequence_lengths if sequence_lengths is not None else ([n_obs] if n_obs else [])
    if any(length <= 0 for length in lengths) or sum(lengths) != n_obs:
        raise ValueError("coverage sequence lengths must partition the observations")
    if not n_obs:
        return IntervalCoverageTests(0, 0, unavailable_reason="no_observations")

    observations = _CoverageObservations(
        nominal_coverage=nominal_coverage,
        hit_bits=np.packbits(hits).tobytes().hex(),
        sequence_lengths=list(lengths),
    )
    misses = (~hits).astype(np.intp)
    n_miss = int(misses.sum())
    all_null = _nominal_log_likelihood(n_miss, n_obs, nominal_coverage)
    lr_uc = _test(2.0 * (_bernoulli_mle_log_likelihood(n_miss, n_obs) - all_null), 1)

    counts = np.zeros(4, dtype=np.intp)
    start = 0
    for length in lengths:
        end = start + length
        counts += np.bincount(2 * misses[start : end - 1] + misses[start + 1 : end], minlength=4)
        start = end
    n00, n01, n10, n11 = map(int, counts)
    transitions = dict(zip(("00", "01", "10", "11"), (n00, n01, n10, n11), strict=True))
    n_from_hit, n_from_miss = n00 + n01, n10 + n11
    n_to_hit, n_to_miss = n00 + n10, n01 + n11
    if min(n_from_hit, n_from_miss, n_to_hit, n_to_miss) == 0:
        return IntervalCoverageTests(
            n_obs,
            len(lengths),
            transition_counts=transitions,
            unconditional=lr_uc,
            unavailable_reason="insufficient_transition_variation",
            observations=observations,
        )

    transition_n = n_from_hit + n_from_miss
    independent = _bernoulli_mle_log_likelihood(n_to_miss, transition_n)
    markov = _bernoulli_mle_log_likelihood(n01, n_from_hit) + _bernoulli_mle_log_likelihood(
        n11, n_from_miss
    )
    transition_null = _nominal_log_likelihood(n_to_miss, transition_n, nominal_coverage)
    lr_ind = _test(2.0 * (markov - independent), 1)
    return IntervalCoverageTests(
        n_obs,
        len(lengths),
        transition_counts=transitions,
        unconditional=lr_uc,
        independence=lr_ind,
        conditional=_test(lr_uc.statistic + lr_ind.statistic, 2),
        conditional_on_first=_test(2.0 * (markov - transition_null), 2),
        observations=observations,
    )
