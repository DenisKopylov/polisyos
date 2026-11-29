"""Tests for CandidateGenerator protocol compliance."""

from __future__ import annotations

from polisyos.scientist.methods.autotune.bayesian_generator import (
    BayesianCandidateGenerator,
    SearchSpace,
)
from polisyos.scientist.methods.autotune.runtime import SequenceCandidateGenerator


class TestCandidateProtocol:
    def test_sequence_generator_complies(self):
        gen = SequenceCandidateGenerator([{"x": 1}, {"x": 2}])
        result = gen.generate([], None, {})
        assert isinstance(result, dict)
        assert "x" in result

    def test_bayesian_generator_complies(self):
        gen = BayesianCandidateGenerator(
            search_space=SearchSpace([{"name": "x", "lower": 0.0, "upper": 1.0}]),
            n_initial=1,
        )
        result = gen.generate([], None, {})
        assert isinstance(result, dict)
        assert 0.0 <= result["x"] <= 1.0
        assert result["_strategy_metadata"]["source"] == "sobol_init"
