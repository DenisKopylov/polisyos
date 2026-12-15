from __future__ import annotations

import builtins
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from polisyos.foundry.methods.backends import bayesian_runner
from polisyos.foundry.methods.backends.bayesian_runner import BayesianBackendUnavailableError
from polisyos.foundry.methods.backends.dispatch import MethodDispatcher
from polisyos.foundry.methods.bayesian import ensure_bayesian_methods_registered
from polisyos.foundry.methods.catalog.bayesian.advanced import (
    BayesianHierarchicalRegressionEstimator,
    BayesianHMCRegressionEstimator,
    BayesianNUTSRegressionEstimator,
)
from polisyos.foundry.methods.catalog.bayesian.frontier import (
    BayesianBARTRegressorEstimator,
    SimulationBasedNLEEstimator,
    SimulationBasedNPEEstimator,
    SimulationBasedNREEstimator,
    _coerce_sbi_simulation_prior,
    _record_sbi_prior_declaration,
    _sbi_infer,
)
from polisyos.foundry.methods.catalog.bayesian.protocols import (
    PosteriorResult,
    TruthfulnessEvidence,
    TruthfulnessTier,
)
from polisyos.foundry.methods.catalog.policy import ensure_policy_methods_registered
from polisyos.foundry.methods.catalog.policy.frontier import (
    FoundationModelPolicyAnalysisEstimator,
)
from polisyos.foundry.methods.registry import MethodRegistry


@pytest.fixture(autouse=True)
def _reset_method_runtime() -> Any:
    MethodRegistry.reset_instance()
    MethodDispatcher.reset_instance()
    yield
    MethodRegistry.reset_instance()
    MethodDispatcher.reset_instance()


@pytest.mark.parametrize(
    ("method_class", "required", "optional"),
    (
        (
            BayesianHierarchicalRegressionEstimator,
            ("numpy",),
            ("arviz", "numpyro", "jax", "jaxlib"),
        ),
        (BayesianHMCRegressionEstimator, ("numpy",), ("arviz", "numpyro", "jax", "jaxlib")),
        (BayesianNUTSRegressionEstimator, ("numpy",), ("arviz", "numpyro", "jax", "jaxlib")),
        (FoundationModelPolicyAnalysisEstimator, ("numpy",), ("sentence-transformers",)),
        (SimulationBasedNLEEstimator, ("numpy", "sbi", "torch"), ()),
        (SimulationBasedNPEEstimator, ("numpy", "sbi", "torch"), ()),
        (SimulationBasedNREEstimator, ("numpy", "sbi", "torch"), ()),
        (BayesianBARTRegressorEstimator, ("numpy", "pymc", "pymc-bart"), ("arviz",)),
    ),
)
def test_frontier_dependency_roles_are_explicit_and_disjoint(
    method_class: type,
    required: tuple[str, ...],
    optional: tuple[str, ...],
) -> None:
    assert method_class.metadata.required_deps == required
    assert method_class.metadata.optional_deps == optional
    assert set(method_class.metadata.required_deps).isdisjoint(method_class.metadata.optional_deps)


def test_bayesian_dispatch_uses_numpy_fallback_when_numpyro_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actual_safe_version = bayesian_runner.safe_version
    unavailable_optional = {"arviz", "jax", "jaxlib", "numpyro"}
    monkeypatch.setattr(
        bayesian_runner,
        "safe_version",
        lambda package: None if package in unavailable_optional else actual_safe_version(package),
    )
    ensure_bayesian_methods_registered()
    method_class = MethodRegistry.get_instance().get("bayesian.sampling.hmc@1.0.0")
    state = {
        "features": np.arange(12, dtype=float).reshape(-1, 1),
        "target": np.linspace(0.2, 2.4, 12),
    }
    dispatcher = MethodDispatcher.get_instance()

    result = dispatcher.dispatch(
        method_class=method_class,
        signature=method_class.signature,
        state=state,
        params={"runtime_backend": "auto", "num_warmup": 32, "num_samples": 32, "num_chains": 1},
        seed=901,
    )

    assert result.output["result"].metadata["runtime_backend_used"] == "numpy"
    with pytest.raises(BayesianBackendUnavailableError):
        dispatcher.dispatch(
            method_class=method_class,
            signature=method_class.signature,
            state=state,
            params={"runtime_backend": "numpyro", "num_warmup": 32, "num_samples": 32},
            seed=902,
        )


@pytest.mark.parametrize(
    ("fqn", "missing_packages"),
    (
        ("bayesian.sbi.npe@1.0.0", {"sbi", "torch"}),
        ("bayesian.nonparametric.bart_regression@1.0.0", {"pymc", "pymc-bart"}),
    ),
)
def test_bayesian_dispatch_blocks_methods_without_required_runtime(
    monkeypatch: pytest.MonkeyPatch,
    fqn: str,
    missing_packages: set[str],
) -> None:
    actual_safe_version = bayesian_runner.safe_version
    monkeypatch.setattr(
        bayesian_runner,
        "safe_version",
        lambda package: None if package in missing_packages else actual_safe_version(package),
    )
    ensure_bayesian_methods_registered()
    method_class = MethodRegistry.get_instance().get(fqn)

    with pytest.raises(BayesianBackendUnavailableError):
        MethodDispatcher.get_instance().dispatch(
            method_class=method_class,
            signature=method_class.signature,
            state={},
            params={"runtime_backend": "auto"},
            seed=903,
        )


def test_policy_dispatch_uses_tfidf_when_sentence_transformers_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_import = builtins.__import__

    def import_without_sentence_transformers(
        name: str,
        globals: dict[str, Any] | None = None,
        locals: dict[str, Any] | None = None,
        fromlist: tuple[str, ...] = (),
        level: int = 0,
    ) -> Any:
        if name == "sentence_transformers" or name.startswith("sentence_transformers."):
            raise ModuleNotFoundError("sentence-transformers is unavailable", name=name)
        return original_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", import_without_sentence_transformers)
    ensure_policy_methods_registered()
    method_class = MethodRegistry.get_instance().get(
        "policy.evaluation.foundation_model_policy_analysis@1.0.0"
    )
    result = MethodDispatcher.get_instance().dispatch(
        method_class=method_class,
        signature=method_class.signature,
        state={
            "policy_options": ["Targeted wage support", "Broad capital tax reduction"],
            "evidence_snippets": [
                "Targeted wage support raised low-income employment.",
                "Broad capital tax reductions mostly benefited higher-income groups.",
            ],
            "policy_query": "Which option raises low-income employment?",
        },
        params={},
        seed=904,
    )

    assert result.output["result"]["runtime_backend"] == "tfidf"


def test_sbi_signatures_expose_prior_only_as_an_explicit_optional_parameter() -> None:
    for method_class in (
        SimulationBasedNLEEstimator,
        SimulationBasedNPEEstimator,
        SimulationBasedNREEstimator,
    ):
        simulation_prior = next(
            parameter
            for parameter in method_class.signature.parameters
            if parameter.name == "simulation_prior"
        )
        assert simulation_prior.default is None


@pytest.mark.parametrize("algorithm", ("nle", "nre"))
def test_sbi_likelihood_and_ratio_require_a_declared_prior_before_import(
    monkeypatch: pytest.MonkeyPatch,
    algorithm: str,
) -> None:
    original_import = builtins.__import__

    def fail_if_backend_is_imported(
        name: str,
        globals: dict[str, Any] | None = None,
        locals: dict[str, Any] | None = None,
        fromlist: tuple[str, ...] = (),
        level: int = 0,
    ) -> Any:
        if name == "torch" or name == "sbi.inference" or name == "sbi.utils":
            raise AssertionError("missing prior must be rejected before backend import")
        return original_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", fail_if_backend_is_imported)
    with pytest.raises(ValueError, match="simulation_prior_required_for_sbi_nle_nre"):
        _sbi_infer(
            algorithm=algorithm,
            parameters=np.array([[0.1], [0.2]], dtype=float),
            simulations=np.array([[1.0], [1.5]], dtype=float),
            observed_summary=np.array([1.2], dtype=float),
            num_posterior_samples=2,
            num_training_epochs=1,
            seed=904,
        )


@pytest.mark.parametrize(
    "declaration",
    (
        {"family": "normal", "low": [0.0, 0.0], "high": [1.0, 1.0], "source_ref": "test:design"},
        {
            "family": "box_uniform",
            "low": [0.0, False],
            "high": [1.0, 1.0],
            "source_ref": "test:design",
        },
        {"family": "box_uniform", "low": [0.0], "high": [1.0], "source_ref": "test:design"},
        {
            "family": "box_uniform",
            "low": [0.0, 1.0],
            "high": [1.0, 1.00000001],
            "source_ref": "test:design",
        },
        {
            "family": "box_uniform",
            "low": [0.0, 0.0],
            "high": [0.3, 1.0],
            "source_ref": "test:design",
        },
        {
            "family": "box_uniform",
            "low": [0.0, 0.0],
            "high": [float("inf"), 1.0],
            "source_ref": "test:design",
        },
        {"family": "box_uniform", "low": [0.0, 0.0], "high": [1.0, 1.0], "source_ref": "  "},
        {
            "family": "box_uniform",
            "low": [0.0, 0.0],
            "high": [1.0, 1.0],
            "source_ref": "test:design",
            "extra": "refused",
        },
    ),
)
def test_sbi_rejects_malformed_or_draw_excluding_prior_declarations(
    declaration: dict[str, Any],
) -> None:
    with pytest.raises(ValueError):
        _coerce_sbi_simulation_prior(
            declaration,
            parameters=np.array([[0.1, 0.2], [0.3, 0.4]], dtype=float),
            required=True,
        )


def test_sbi_candidate_prior_metadata_preserves_source_and_rejects_override() -> None:
    declaration = _coerce_sbi_simulation_prior(
        {
            "family": "box_uniform",
            "low": [0.0, 0.0],
            "high": [1.0, 1.0],
            "source_ref": "test:actual-simulation-design",
        },
        parameters=np.array([[0.1, 0.2], [0.3, 0.4]], dtype=float),
        required=True,
    )
    assert declaration is not None

    metadata = _record_sbi_prior_declaration({"existing": "candidate"}, declaration)

    assert metadata["simulation_prior_declaration"] == {
        "status": "caller_declared_unverified",
        "declaration": {
            "family": "box_uniform",
            "low": [0.0, 0.0],
            "high": [1.0, 1.0],
            "source_ref": "test:actual-simulation-design",
        },
    }
    with pytest.raises(ValueError, match="sbi_simulation_prior_metadata_conflict"):
        _record_sbi_prior_declaration(metadata, declaration)


def test_sbi_public_algorithm_dispatch_does_not_invent_a_prior(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, Any]] = []

    class FakeTensor:
        def __init__(self, value: Any) -> None:
            self.value = np.asarray(value)

        def detach(self) -> FakeTensor:
            return self

        def cpu(self) -> FakeTensor:
            return self

        def numpy(self) -> np.ndarray:
            return self.value

    class FakePosterior:
        def sample(self, sample_shape: tuple[int, ...], *, x: Any) -> FakeTensor:
            assert x is not None
            return FakeTensor(np.zeros((sample_shape[0], 2), dtype=float))

    class FakeBoxUniform:
        def __init__(self, low: Any, high: Any) -> None:
            self.low = low
            self.high = high
            box_priors.append(self)

    box_priors: list[FakeBoxUniform] = []

    class FakeInference:
        algorithm = ""

        def __init__(self, *, prior: Any) -> None:
            calls.append((self.algorithm, prior))

        def append_simulations(self, theta: Any, x: Any) -> FakeInference:
            assert theta is not None and x is not None
            return self

        def train(self, **kwargs: Any) -> str:
            assert kwargs["max_num_epochs"] >= 1
            return "estimator"

        def build_posterior(self, estimator: str) -> FakePosterior:
            assert estimator == "estimator"
            return FakePosterior()

    def inference_type(algorithm: str) -> type[FakeInference]:
        return type(f"Fake{algorithm.upper()}", (FakeInference,), {"algorithm": algorithm})

    class FakeTorch:
        float32 = object()

        @staticmethod
        def manual_seed(seed: int) -> None:
            assert seed == 905

        @staticmethod
        def as_tensor(value: Any, *, dtype: Any) -> FakeTensor:
            assert dtype is FakeTorch.float32
            return FakeTensor(value)

    public_api = SimpleNamespace(
        NPE=inference_type("npe"),
        NLE=inference_type("nle"),
        NRE=inference_type("nre"),
    )
    public_utils = SimpleNamespace(BoxUniform=FakeBoxUniform)
    original_import = builtins.__import__

    def import_public_sbi_api(
        name: str,
        globals: dict[str, Any] | None = None,
        locals: dict[str, Any] | None = None,
        fromlist: tuple[str, ...] = (),
        level: int = 0,
    ) -> Any:
        if name == "torch":
            return FakeTorch
        if name == "sbi.inference":
            return public_api
        if name == "sbi.utils":
            return public_utils
        return original_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", import_public_sbi_api)
    for algorithm in ("npe", "nle", "nre"):
        samples = _sbi_infer(
            algorithm=algorithm,
            parameters=np.array([[0.1, 0.2], [0.3, 0.4]], dtype=float),
            simulations=np.array([[1.0], [1.5]], dtype=float),
            observed_summary=np.array([1.2], dtype=float),
            num_posterior_samples=2,
            num_training_epochs=1,
            seed=905,
            simulation_prior=(
                None
                if algorithm == "npe"
                else {
                    "family": "box_uniform",
                    "low": [0.0, 0.0],
                    "high": [1.0, 1.0],
                    "source_ref": "test:actual-simulation-design",
                }
            ),
        )
        assert samples.shape == (2, 2)

    assert calls[0] == ("npe", None)
    assert calls[1][0] == "nle" and isinstance(calls[1][1], FakeBoxUniform)
    assert calls[2][0] == "nre" and isinstance(calls[2][1], FakeBoxUniform)
    assert len(box_priors) == 2
    assert np.array_equal(box_priors[0].low.value, np.zeros(2, dtype=np.float32))
    assert np.array_equal(box_priors[0].high.value, np.ones(2, dtype=np.float32))


def test_sbi_unverified_prior_limits_public_truthfulness_without_losing_provenance() -> None:
    diagnostics = {
        "observed_neighborhood_count": 32.0,
        "observed_neighborhood_radius_quantile": 0.1,
        "support_quantile": 0.2,
        "knn_radius_mahalanobis": 1.4,
        "effective_local_simulations": 48.0,
        "posterior_sbc_error": 0.02,
        "tarp_coverage_error": 0.02,
        "local_c2st_score": 0.55,
        "ppc_mahalanobis": 1.2,
    }
    metadata = {
        "benchmark_regime": "phase0_suite",
        "coverage_tolerance": 0.05,
        "offline_calibration_passed": True,
        "diagnostic_contract": {"support_required": True},
        "observed_regime": {"calendar_period": "2024Q3", "policy_regime": "benefit-v2"},
        "simulator_diagnostic_ref": "artifact://foundry/sbi/diagnostic/prior-limit",
    }
    no_prior = PosteriorResult(
        method_name="simulation_based_npe",
        diagnostics=diagnostics,
        metadata=metadata,
    )
    assert no_prior.truthfulness_tier is TruthfulnessTier.APPROXIMATE_CALIBRATED

    prior = _coerce_sbi_simulation_prior(
        {
            "family": "box_uniform",
            "low": [0.0, 0.0],
            "high": [1.0, 1.0],
            "source_ref": "test:actual-simulation-design",
        },
        parameters=np.array([[0.1, 0.2], [0.3, 0.4]], dtype=float),
        required=True,
    )
    assert prior is not None
    candidate_metadata = _record_sbi_prior_declaration(metadata, prior)
    prior_result = PosteriorResult(
        method_name="simulation_based_npe",
        diagnostics=diagnostics,
        metadata=candidate_metadata,
    )

    assert prior_result.truthfulness_tier is TruthfulnessTier.APPROXIMATE_UNCALIBRATED
    assert "simulation_prior_declaration_unverified" in prior_result.truthfulness.downgrade_reasons
    assert (
        prior_result.truthfulness.assumptions_checked["simulation_prior_declaration_verified"]
        is False
    )
    assert prior_result.metadata["simulation_prior_declaration"] == {
        "status": "caller_declared_unverified",
        "declaration": {
            "family": "box_uniform",
            "low": [0.0, 0.0],
            "high": [1.0, 1.0],
            "source_ref": "test:actual-simulation-design",
        },
    }
    receipt = prior_result.to_truthfulness_receipt()
    assert receipt is not None
    assert receipt.runtime_truthfulness_tier.value == "unverified"
    assert receipt.effective_truthfulness_tier.value == "unverified"
    assert "simulation_prior_declaration_unverified" in receipt.degradation_reasons

    explicit_claim = PosteriorResult(
        method_name="simulation_based_npe",
        diagnostics=diagnostics,
        metadata=candidate_metadata,
        truthfulness_tier=TruthfulnessTier.APPROXIMATE_CALIBRATED,
        truthfulness=TruthfulnessEvidence(
            tier=TruthfulnessTier.APPROXIMATE_CALIBRATED,
            basis="caller_supplied_claim",
        ),
        truthfulness_receipt={
            "runtime_truthfulness_tier": "approximate_calibrated",
            "effective_truthfulness_tier": "approximate_calibrated",
            "truthfulness_scope": "posterior",
        },
    )
    assert explicit_claim.truthfulness_tier is TruthfulnessTier.APPROXIMATE_UNCALIBRATED
    assert explicit_claim.truthfulness.tier is TruthfulnessTier.APPROXIMATE_UNCALIBRATED
    explicit_receipt = explicit_claim.to_truthfulness_receipt()
    assert explicit_receipt is not None
    assert explicit_receipt.effective_truthfulness_tier.value == "unverified"

    with pytest.raises(ValueError, match="truthfulness_tier must match truthfulness.tier"):
        PosteriorResult(
            method_name="simulation_based_npe",
            diagnostics=diagnostics,
            metadata=candidate_metadata,
            truthfulness_tier=TruthfulnessTier.APPROXIMATE_CALIBRATED,
            truthfulness=TruthfulnessEvidence(
                tier=TruthfulnessTier.APPROXIMATE_UNCALIBRATED,
                basis="contradictory_caller_claim",
            ),
        )
