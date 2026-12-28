"""Exercise sampling through the HTE producer and its persisted-shaped result."""

from __future__ import annotations

import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import numpy as np
import pytest

from polisyos.core.artifacts import ensure_ir_artifact_store
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.foundry.methods.catalog.causal import cate, causal_bcf, meta_learners
from polisyos.foundry.methods.catalog.causal._permutation_importance import (
    permutation_feature_importances,
)
from polisyos.foundry.methods.catalog.causal.protocols import HTEObservationalData
from polisyos.ir.analytics.causal import CausalMethod
from polisyos.ir.analytics.hte import HTEResult, load_hte_result, persist_hte_result


class _EffectModel:
    def __init__(self, **kwargs: Any) -> None:
        self.rows: list[int] = []

    def fit(self, y: np.ndarray, t: np.ndarray, **kwargs: Any) -> None:
        return None

    def effect(self, x: np.ndarray) -> np.ndarray:
        self.rows.append(len(x))
        return x[:, 0] - 0.5 * x[:, 1]


def _extract(model: Any, x: np.ndarray, **kwargs: Any) -> dict[str, Any]:
    effects = model.effect(x)
    return {
        "cate_values": effects.tolist(),
        "cate_std_values": [],
        "cate_ci_lower_values": [],
        "cate_ci_upper_values": [],
        "ate": float(np.mean(effects)),
        "ate_ci_lower": float(np.mean(effects) - 1),
        "ate_ci_upper": float(np.mean(effects) + 1),
        "ate_p_value": None,
        "feature_importances": [],
        "warnings": [],
    }


@pytest.mark.parametrize("owner", ["forest", "meta"])
def test_sample_scope_reaches_report_and_hte_reader(
    monkeypatch: pytest.MonkeyPatch, owner: str, tmp_path: Path
) -> None:
    model = _EffectModel()
    module = cate if owner == "forest" else meta_learners
    monkeypatch.setattr(module, "require_econml", lambda: None)
    monkeypatch.setattr(module, "extract_cate_from_estimator", _extract)
    if owner == "forest":
        fake_econml = ModuleType("econml")
        fake_dml = ModuleType("econml.dml")
        fake_dml.CausalForestDML = lambda **kwargs: model  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "econml", fake_econml)
        monkeypatch.setitem(sys.modules, "econml.dml", fake_dml)
        producer = cate.CausalForestEstimator
    else:
        monkeypatch.setattr(module, "_select_base_model_name", lambda *args, **kwargs: ("fake", []))
        monkeypatch.setattr(module, "_make_base_model", lambda *args, **kwargs: None)
        monkeypatch.setattr(
            module,
            "_build_learner",
            lambda *args, **kwargs: (model, CausalMethod.X_LEARNER, "test.fake"),
        )
        producer = meta_learners.MetaLearnerEstimator
    rng = np.random.default_rng(7)
    x = rng.normal(size=(48, 2))
    data = HTEObservationalData(
        outcome=rng.normal(size=48),
        treatment=np.arange(48) % 2,
        covariates=x,
        feature_names=["housing", "income"],
    )
    result = producer.pure_step(
        data,
        {"feature_importance_rows": 7, "feature_importance_repeats": 2, "random_state": 13},
    )
    assert {
        parameter.name
        for parameter in producer.signature.parameters
        if parameter.is_static
        and parameter.name in {"feature_importance_rows", "feature_importance_repeats"}
    } == {"feature_importance_rows", "feature_importance_repeats"}
    reread = HTEResult.model_validate_json(result["hte_result"].model_dump_json())
    cas_path = tmp_path / "hte-cas"
    writer = ensure_ir_artifact_store(FileSystemCAS(cas_path))
    ref = persist_hte_result(writer, reread)
    reread = load_hte_result(ensure_ir_artifact_store(FileSystemCAS(cas_path)), ref)
    scope = reread.metadata["feature_importance_evaluation"]
    assert scope["input_rows"] == 48
    assert scope["evaluated_rows"] == 7
    assert scope["sampling"] == "uniform_without_replacement"
    assert scope["status"] == "complete"
    assert scope["completed_repeats_per_feature"] == [2, 2]
    assert reread.n_samples == 48
    assert reread.feature_importances
    feature_scope = reread.feature_importances[0].metadata["evaluation"]
    assert feature_scope["input_rows"] == scope["input_rows"]
    assert feature_scope["evaluated_rows"] == scope["evaluated_rows"]
    assert feature_scope["sampling"] == scope["sampling"]
    assert feature_scope["limitation"] == scope["limitation"]
    assert feature_scope["completed_repeats"] == 2
    assert "completed_repeats_per_feature" not in feature_scope
    assert result["report"].metadata["feature_importance_evaluation"] == scope
    assert any("sample-scoped" in warning for warning in result["warnings"])
    assert model.rows[0] == 48
    assert all(count == 7 for count in model.rows[1:])


def test_partial_permutations_do_not_produce_complete_rankings() -> None:
    class FailingModel(_EffectModel):
        def effect(self, x: np.ndarray) -> np.ndarray:
            if self.rows:
                raise ValueError("cannot evaluate perturbed model")
            return super().effect(x)

    ranks, scope = permutation_feature_importances(
        FailingModel(),
        np.arange(20.0).reshape(10, 2),
        seed=2,
        feature_names=["a", "b"],
        repeats=2,
        max_rows=4,
    )
    assert ranks == []
    assert scope["status"] == "incomplete"
    assert scope["completed_repeats_per_feature"] == [0, 0]
    assert scope["evaluated_rows"] == 4


def test_missing_a_rare_group_is_visible_even_if_rankings_are_empty() -> None:
    x = np.zeros((30, 2))
    selected = np.random.default_rng(3).choice(len(x), size=4, replace=False)
    rare = next(index for index in range(len(x)) if index not in selected)
    x[rare, 0] = 10.0
    partial, scope = permutation_feature_importances(
        _EffectModel(), x, seed=3, feature_names=["a", "b"], repeats=2, max_rows=4
    )
    full, full_scope = permutation_feature_importances(
        _EffectModel(), x, seed=3, feature_names=["a", "b"], repeats=2, max_rows=None
    )
    assert partial == []
    assert scope["limitation"] == "sample_may_omit_rare_subgroups"
    assert full[0]["feature_name"] == "a"
    assert full_scope["limitation"] is None


def test_failed_baseline_does_not_claim_rows_were_evaluated() -> None:
    class BadBaseline:
        def effect(self, x: np.ndarray) -> np.ndarray:
            raise ValueError("model unavailable")

    values, scope = permutation_feature_importances(
        BadBaseline(), np.ones((20, 2)), seed=1, feature_names=["a", "b"], max_rows=4
    )
    assert values == []
    assert scope["selected_rows"] == 4
    assert scope["evaluated_rows"] is None
    assert scope["status"] == "baseline_failed"


@pytest.mark.parametrize("predictor_available", [True, False])
def test_bcf_exposes_actual_importance_method_and_sample(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, predictor_available: bool
) -> None:
    model = _EffectModel()

    def fitted(x: np.ndarray, t: np.ndarray, y: np.ndarray, **kwargs: Any) -> tuple[Any, ...]:
        return (
            np.zeros(len(x)),
            x[:, 0],
            np.full(len(x), 0.1),
            np.array([0.0, 1.0, 0.5]),
            [],
            model.effect if predictor_available else None,
            "test_backend",
            "test.backend",
        )

    monkeypatch.setattr(causal_bcf, "_fit_sklearn_pseudo_bcf", fitted)
    rng = np.random.default_rng(19)
    data = HTEObservationalData(
        outcome=rng.normal(size=48),
        treatment=np.arange(48) % 2,
        covariates=rng.normal(size=(48, 2)),
    )
    result = causal_bcf.CausalBCF.pure_step(
        data,
        {
            "backend": "sklearn",
            "permutation_rows": 7,
            "permutation_repeats": 2,
            "random_state": 9,
        },
    )
    assert {
        parameter.name
        for parameter in causal_bcf.CausalBCF.signature.parameters
        if parameter.is_static and parameter.name in {"permutation_rows", "permutation_repeats"}
    } == {"permutation_rows", "permutation_repeats"}
    cas_path = tmp_path / "bcf-cas"
    writer = ensure_ir_artifact_store(FileSystemCAS(cas_path))
    ref = persist_hte_result(writer, result["hte_result"])
    reread = load_hte_result(ensure_ir_artifact_store(FileSystemCAS(cas_path)), ref)
    scope = reread.metadata["feature_importance_evaluation"]
    if predictor_available:
        assert scope["sampling"] == "uniform_without_replacement"
        assert scope["evaluated_rows"] == 7
        assert scope["status"] == "complete"
        assert sum(item.importance_score for item in reread.feature_importances) == pytest.approx(1)
        assert set(model.rows) == {7}
    else:
        assert scope["status"] == "unavailable"
        assert scope["reason"] == "treatment_effect_predictor_missing"
        assert reread.feature_importances == []
        assert "Permutation feature importance is incomplete or unavailable" in result["warnings"]
    assert result["report"].metadata["feature_importance_evaluation"] == scope


def test_overflowed_permutation_is_not_reported_as_a_complete_ranking() -> None:
    class ExtremeEffects:
        calls = 0

        def effect(self, x: np.ndarray) -> np.ndarray:
            self.calls += 1
            return np.full(len(x), 1e308 if self.calls == 1 else -1e308)

    values, scope = permutation_feature_importances(
        ExtremeEffects(), np.ones((20, 2)), seed=1, feature_names=["a", "b"], max_rows=4
    )
    assert values == []
    assert scope["status"] == "incomplete"
    assert scope["completed_repeats_per_feature"] == [0, 0]


def test_small_signal_keeps_each_methods_declared_resolution() -> None:
    class SmallEffect:
        def effect(self, x: np.ndarray) -> np.ndarray:
            return x[:, 0] * 1e-5

    x = np.linspace(0.0, 1.0, 20)[:, None]
    default, _ = permutation_feature_importances(
        SmallEffect(), x, seed=7, feature_names=["x"], repeats=5, max_rows=None
    )
    bcf_resolution, scope = permutation_feature_importances(
        SmallEffect(),
        x,
        seed=7,
        feature_names=["x"],
        repeats=5,
        max_rows=None,
        minimum_total=1e-12,
    )
    assert default == []
    assert bcf_resolution[0]["feature_name"] == "x"
    assert scope["minimum_total"] == 1e-12


@pytest.mark.parametrize("limit", [0, -1, True, 1.5, "8"])
def test_invalid_importance_limit_is_refused(limit: Any) -> None:
    with pytest.raises(ValueError, match="feature_importance_rows"):
        permutation_feature_importances(
            _EffectModel(), np.ones((8, 2)), seed=0, feature_names=["a", "b"], max_rows=limit
        )
