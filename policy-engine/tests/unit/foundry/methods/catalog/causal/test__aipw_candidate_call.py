"""Check the Foundry-owned preparation of the canonical AIPW call."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Never

import numpy as np
import pytest

from polisyos.foundry.methods.backends import NumpyRunner
from polisyos.foundry.methods.causal import (
    AIPWEstimator,
    HTEObservationalData,
    validate_aipw_candidate_call_parameters,
)

if TYPE_CHECKING:
    from polisyos.foundry.methods.backends.numpy_runner import PreparedNumpyMethodCall


@pytest.fixture
def candidate_panel(monkeypatch: pytest.MonkeyPatch) -> HTEObservationalData:
    def unexpected_fit(*_args: object, **_kwargs: object) -> Never:
        raise AssertionError("AIPW candidate preparation must never fit the method")

    monkeypatch.setattr(AIPWEstimator, "pure_step", staticmethod(unexpected_fit))
    treatment = np.tile(np.asarray([0.0, 1.0]), 24)
    return HTEObservationalData(
        outcome=np.linspace(0.5, 4.0, treatment.size),
        treatment=treatment,
        covariates=np.linspace(-2.0, 2.0, treatment.size).reshape(-1, 1),
        feature_names=["baseline_covariate"],
    )


def test_candidate_prepares_exact_selected_arrays_and_resolves_native_defaults(
    monkeypatch: pytest.MonkeyPatch,
    candidate_panel: HTEObservationalData,
) -> None:
    prepare_call = NumpyRunner.prepare_call
    calls: list[PreparedNumpyMethodCall] = []

    def observe(runner: NumpyRunner, **kwargs: Any) -> PreparedNumpyMethodCall:
        prepared = prepare_call(runner, **kwargs)
        calls.append(prepared)
        return prepared

    monkeypatch.setattr(NumpyRunner, "prepare_call", observe)
    params = {"direct_model_type": "linear"}
    seed = 71
    validate_aipw_candidate_call_parameters(panel=candidate_panel, params=params, seed=seed)

    (prepared,) = calls
    assert prepared.method_class is AIPWEstimator
    assert prepared.signature is AIPWEstimator.signature
    assert set(prepared.state) == {"outcome", "treatment", "X"}
    assert prepared.state["outcome"] is candidate_panel.outcome
    assert prepared.state["treatment"] is candidate_panel.treatment
    assert prepared.state["X"] is candidate_panel.covariates
    assert prepared.original_params == params
    assert prepared.declared_params == {
        "estimation_backend": "custom",
        "direct_model_type": "linear",
        "confidence_level": 0.95,
    }
    assert prepared.seed == seed
    assert prepared.rng_state == np.random.default_rng(seed).bit_generator.state


@pytest.mark.parametrize(
    ("params", "message"),
    [
        ({"confidence_level": 0.90}, "aipw_candidate_confidence_level_unsupported"),
        ({"confidence_level": True}, "aipw_candidate_confidence_level_unsupported"),
        ({"unknown_setting": 0.95}, r"Unknown parameters.*unknown_setting"),
    ],
)
def test_candidate_refuses_unsupported_parameters(
    candidate_panel: HTEObservationalData, params: dict[str, object], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        validate_aipw_candidate_call_parameters(panel=candidate_panel, params=params, seed=71)
