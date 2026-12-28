from __future__ import annotations

import io
import json
import math
from copy import deepcopy
from dataclasses import asdict, replace
from pathlib import Path

import pytest

from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.artifacts.write_contract import ArtifactWriteOptions
from polisyos.scientist.methods.search.objective import (
    _configured_search_metric_profile_fingerprint,
)
from polisyos.scientist.methods.search.strategies import bayesian as bayesian_module
from polisyos.scientist.methods.search.strategies._deps import fit_gpytorch_mll
from polisyos.scientist.methods.search.strategies.bayesian import (
    BayesianConfig,
    BayesianOptimizer,
    BayesianProposalExhaustedError,
)
from polisyos.scientist.methods.search.strategies.errors import StrategyAttemptLimitError
from polisyos.scientist.methods.search.strategies.resource_arbiter import (
    ProcessMemoryMeasurement,
    ResourceArbiter,
    ResourcePolicy,
)
from polisyos.scientist.methods.search.strategies.space import SearchSpace
from polisyos.scientist.methods.search.strategies.transfer import TransferLearningManager
from polisyos.scientist.methods.search.strategies.types import (
    ParameterBounds,
    ParameterType,
    PolicyCandidate,
    StrategyState,
)

from .conftest import make_evaluation


@pytest.mark.parametrize("cap", [0, -1, True, False, 1.5, 1.0])
def test_bayesian_rejects_invalid_training_cap(cap) -> None:
    with pytest.raises(ValueError, match="max_train_size must be a positive integer"):
        BayesianConfig(max_train_size=cap)


@pytest.mark.skipif(fit_gpytorch_mll is None, reason="BoTorch stack not installed")
@pytest.mark.parametrize("cap", [1, 2, 4, 512])
def test_bayesian_training_cap_is_applied_after_warm_origin_deduplication(
    simple_space: SearchSpace, cap: int
) -> None:
    config = BayesianConfig(
        n_initial=1, max_train_size=cap, num_restarts=2, raw_samples=16, seed=62
    )
    strategy = BayesianOptimizer(simple_space, config)
    compatibility = {
        "search_space_fingerprint": simple_space.sobol_space_fingerprint(),
        "input_transform_fingerprint": "Normalize[0,1]",
        "outcome_transform_fingerprint": "Standardize[m=1]",
        "noise_model_fingerprint": "GaussianLikelihood[inferred]",
        "objective_fingerprint": "scalar_score[minimize]",
        "context_fingerprint": "context/training-cap",
    }
    observations = [
        make_evaluation(
            candidate_id=f"cap-{index}",
            params={"x": float(index - 4)},
            score=float((index - 3) ** 2),
            space=simple_space,
        )
        for index in range(8)
    ]
    for index, row in enumerate(observations):
        row.provenance_ref = f"origin/training-cap/{index}"
        row.metadata["warm_start_compatibility"] = dict(compatibility)
    strategy.warm_start(observations[:4])
    current = [*observations[4:], replace(observations[0], candidate_id="duplicate-origin")]
    corpus = strategy._effective_training_corpus(current)
    assert [row.provenance_ref for row in corpus] == [row.provenance_ref for row in observations]
    selected = strategy._select_training_subset(current)
    assert len(selected) == min(cap, 8)
    if cap == 1:
        assert selected == observations[:1]
    if cap == 4:
        assert selected == [observations[index] for index in (0, 3, 6, 7)]

    torch = strategy._torch
    assert torch is not None
    with torch.random.fork_rng():
        torch.manual_seed(19)
        candidate = strategy.suggest(current)
    if cap < 3:
        assert candidate.source_strategy == "random_insufficient_data"
        assert strategy._model is None
    else:
        assert candidate.source_strategy == "bayesian_acquisition"
        assert strategy._fitted_train_X.shape[0] == len(selected)


@pytest.mark.skipif(fit_gpytorch_mll is None, reason="BoTorch stack not installed")
def test_bayesian_refused_restore_preserves_live_posterior_and_rng(
    simple_space: SearchSpace,
) -> None:
    config = BayesianConfig(
        n_initial=1,
        refit_interval=50,
        num_restarts=2,
        raw_samples=16,
        seed=31,
        fallback_on_failure=False,
    )
    strategy = BayesianOptimizer(simple_space, config)
    corpus = [
        make_evaluation(
            candidate_id=f"checkpoint-row-{index}",
            params={"x": float(index - 4)},
            score=float((index - 2) ** 2),
            space=simple_space,
        )
        for index in range(8)
    ]
    torch = strategy._torch
    assert torch is not None
    with torch.random.fork_rng():
        torch.manual_seed(51)
        assert strategy.suggest(corpus).source_strategy == "bayesian_acquisition"
    original = strategy.get_state()
    model = strategy._model
    query = torch.tensor([[0.18], [0.68]], dtype=torch.float64, device=strategy._device)
    with torch.no_grad():
        prior = model.posterior(query)
        expected_mean = prior.mean.detach().clone()
        expected_covariance = prior.mvn.covariance_matrix.detach().clone()
    model_parameters = {name: param.detach().clone() for name, param in model.named_parameters()}
    assert original.model_state is not None
    alternate_python_rng = (
        BayesianOptimizer(simple_space, BayesianConfig(seed=987)).get_state().rng_state["python"]
    )
    assert alternate_python_rng != original.rng_state["python"]

    def changed_record() -> StrategyState:
        metadata = deepcopy(original.metadata)
        metadata["warm_start_rejections"]["complete"] = False
        rng_state = deepcopy(original.rng_state)
        rng_state["python"] = alternate_python_rng
        rng_state["torch"] = torch.Generator().manual_seed(987).get_state().tolist()
        return replace(original, iteration=12, rng_state=rng_state, metadata=metadata)

    missing = changed_record()
    del missing.metadata["gp_continuation"]["fitted_train_X"]
    malformed = changed_record()
    malformed.metadata["gp_continuation"]["fitted_train_y_bo"][0].append(1.0)
    requested = changed_record()
    requested.metadata["train_X"][0][0] = float("nan")
    foreign = changed_record()
    foreign.metadata["gp_continuation"]["space_fingerprint"] = "foreign"
    live_parameters = model.state_dict()
    del live_parameters["mean_module.raw_constant"]
    unsupported = io.BytesIO()
    torch.save(live_parameters, unsupported)
    failing_load = replace(changed_record(), model_state=unsupported.getvalue())
    bad_rng = changed_record()
    bad_rng.rng_state["torch"] = [0, 1]
    missing_rng = changed_record()
    del missing_rng.rng_state["torch"]
    null_rng = changed_record()
    null_rng.rng_state["torch"] = None

    def nonfinite_checkpoint(name: str) -> StrategyState:
        payload = model.state_dict()
        payload[name] = torch.full_like(payload[name], float("nan"))
        buffer = io.BytesIO()
        torch.save(payload, buffer)
        return replace(changed_record(), model_state=buffer.getvalue())

    nonfinite_model = nonfinite_checkpoint("mean_module.raw_constant")
    nonfinite_transform = nonfinite_checkpoint("outcome_transform.means")

    cases = (
        (missing, "fitted corpus is missing"),
        (malformed, "fitted corpus has invalid shape or values"),
        (requested, "requested corpus has invalid shape or values"),
        (foreign, "search space differs"),
        (failing_load, "state_dict"),
        (nonfinite_model, "fitted model state is invalid"),
        (nonfinite_transform, "fitted model state is invalid"),
        (bad_rng, "Torch random state is incompatible"),
        (missing_rng, "Torch random state is missing"),
        (null_rng, "Torch random state is missing"),
    )
    for bad_state, reason in cases:
        with pytest.raises((ValueError, RuntimeError), match=reason):
            strategy.set_state(bad_state)
        current = strategy.get_state()
        assert (current.iteration, current.rng_state, current.metadata) == (
            original.iteration,
            original.rng_state,
            original.metadata,
        )
        assert strategy._model is model
        assert all(
            torch.equal(param, model_parameters[name])
            for name, param in strategy._model.named_parameters()
        )
        with torch.no_grad():
            posterior = strategy._model.posterior(query)
            assert torch.equal(posterior.mean, expected_mean)
            assert torch.equal(posterior.mvn.covariance_matrix, expected_covariance)

    # A successful restore swaps the complete staged model/RNG and retains
    # the recorded full-refit boundary for the next actual suggestion.
    accepted = changed_record()
    strategy.set_state(accepted)
    assert strategy._model is not model
    assert strategy.get_state().rng_state == accepted.rng_state
    assert strategy._last_refit_iteration == original.iteration
    assert strategy._last_train_size == 8
    with torch.random.fork_rng():
        torch.manual_seed(101)
        proposal = strategy.suggest(corpus, attempted_count=13)
    assert proposal.source_strategy == "bayesian_acquisition"
    assert strategy._last_refit_iteration == original.iteration

    additional = [
        make_evaluation(
            candidate_id=f"continued-{index}",
            params={"x": x},
            score=float(index + 1),
            space=simple_space,
        )
        for index, x in enumerate((3.5, 4.0, 4.3, 4.7))
    ]
    with torch.random.fork_rng():
        torch.manual_seed(103)
        assert strategy.suggest([*corpus, additional[0]], attempted_count=14).source_strategy == (
            "bayesian_acquisition"
        )
    assert strategy._fitted_train_X.shape[0] == 9
    assert strategy._last_train_size == 8
    assert strategy._last_refit_iteration == original.iteration

    with torch.random.fork_rng():
        torch.manual_seed(107)
        assert strategy.suggest([*corpus, *additional], attempted_count=20).source_strategy == (
            "bayesian_acquisition"
        )
    assert strategy._last_train_size == 12
    assert strategy._last_refit_iteration == 20


def test_bayesian_cold_start_uses_sobol(simple_space: SearchSpace) -> None:
    strategy = BayesianOptimizer(simple_space, BayesianConfig(n_initial=3, seed=1))
    c0 = strategy.suggest([])
    c1 = strategy.suggest(
        [make_evaluation(candidate_id="e0", params=c0.params, score=1.0, space=simple_space)]
    )
    assert c0.source_strategy == "sobol_init"
    assert c1.source_strategy == "sobol_init"


def test_bayesian_no_dependency_fallback(simple_space: SearchSpace) -> None:
    strategy = BayesianOptimizer(simple_space, BayesianConfig(n_initial=1, seed=2))
    evaluations = [
        make_evaluation(candidate_id="e0", params={"x": 0.0}, score=1.0, space=simple_space),
        make_evaluation(candidate_id="e1", params={"x": 1.0}, score=0.5, space=simple_space),
        make_evaluation(candidate_id="e2", params={"x": -1.0}, score=0.2, space=simple_space),
    ]
    candidate = strategy.suggest(evaluations)
    if fit_gpytorch_mll is None:
        assert candidate.source_strategy == "random_no_botorch"
    else:
        assert candidate.source_strategy in {
            "bayesian_acquisition",
            "random_fallback",
            "random_hard_limit",
            "random_insufficient_data",
            "random_duplicate_avoidance",
        }


def test_bayesian_state_roundtrip_without_deps(simple_space: SearchSpace) -> None:
    strategy = BayesianOptimizer(simple_space, BayesianConfig(n_initial=1, seed=5))
    evals = [
        make_evaluation(candidate_id="e0", params={"x": 0.0}, score=1.0, space=simple_space),
        make_evaluation(candidate_id="e1", params={"x": 1.0}, score=0.5, space=simple_space),
    ]
    _ = strategy.suggest(evals)
    state = strategy.get_state()

    restored = BayesianOptimizer(simple_space, BayesianConfig(n_initial=1, seed=999))
    restored.set_state(state)
    assert restored.get_state().iteration == state.iteration


def test_warm_start_rejections_survive_public_state_artifact_without_entering_corpus(
    simple_space: SearchSpace,
) -> None:
    strategy = BayesianOptimizer(simple_space, BayesianConfig(seed=19))
    compatibility = {
        "search_space_fingerprint": simple_space.sobol_space_fingerprint(),
        "input_transform_fingerprint": "Normalize[0,1]",
        "outcome_transform_fingerprint": "Standardize[m=1]",
        "noise_model_fingerprint": "GaussianLikelihood[inferred]",
        "objective_fingerprint": "scalar_score[minimize]",
        "context_fingerprint": "context/rejection-audit",
    }
    records = [
        make_evaluation(
            candidate_id=f"full-record-identity/{index}",
            params={"x": float(index - 2)},
            score=float(index),
            space=simple_space,
        )
        for index in range(6)
    ]
    for index, evaluation in enumerate(records):
        evaluation.provenance_ref = f"origin/rejection-audit/{index}"
        evaluation.metadata = {
            "replicate_id": f"replica-{index}",
            "seed": index,
            "warm_start_compatibility": dict(compatibility),
            "payload": {"retained": [index]},
        }
    accepted, *rejected = records
    rejected[0].stage_a_passed = False
    rejected[1].provenance_ref = None
    rejected[2].params_normalized = (0.25, 0.75)
    rejected[3].metadata.pop("warm_start_compatibility")
    rejected[4].metadata["warm_start_compatibility"]["context_fingerprint"] = "foreign"
    reasons = [
        "invalid outcome",
        "missing provenance_ref",
        "incompatible normalized parameters",
        "missing or incompatible warm-start fingerprint",
        "incompatible context fingerprint",
    ]
    expected = json.loads(
        json.dumps(
            [
                {"reason": reason, "evaluation": asdict(evaluation)}
                for reason, evaluation in zip(reasons, rejected, strict=True)
            ],
            default=str,
        )
    )
    assert strategy.warm_start(records) is None
    assert strategy._select_training_subset([]) == [accepted]
    # Retain each rejected occurrence, including repeated complete record identities.
    strategy.warm_start([rejected[1]])
    expected.append(expected[1])
    rejected[0].metadata["payload"]["retained"].append("changed by caller")
    state = StrategyState.from_artifact(strategy.get_state().to_artifact())
    history = state.metadata["warm_start_rejections"]
    assert history["version"] == 1
    assert history["complete"] is True
    assert history["records"] == expected
    assert strategy._select_training_subset([]) == [accepted]
    restored = BayesianOptimizer(simple_space, BayesianConfig(seed=19))
    restored.set_state(state)
    restored_state = StrategyState.from_artifact(restored.get_state().to_artifact())
    assert restored_state.metadata["warm_start_rejections"] == history
    # A checkpoint from before this ledger cannot fabricate its discarded rejections.
    state.metadata.pop("warm_start_rejections")
    restored.set_state(state)
    legacy_history = restored.get_state().metadata["warm_start_rejections"]
    assert legacy_history == {"version": 1, "complete": False, "records": []}
    restored.warm_start([rejected[1]])
    assert restored.get_state().metadata["warm_start_rejections"]["complete"] is False
    assert len(restored.get_state().metadata["warm_start_rejections"]["records"]) == 1


def test_canonical_warm_start_rejects_raw_native_profile_before_context_admission(
    simple_space: SearchSpace,
) -> None:
    strategy = BayesianOptimizer(simple_space, BayesianConfig(seed=23))
    evaluation = make_evaluation(
        candidate_id="warm-foreign-context",
        params={"x": 0.25},
        score=0.5,
        space=simple_space,
    )
    evaluation.provenance_ref = "origin/warm-foreign-context"
    evaluation.metadata = {
        "warm_start_compatibility": {
            "profile_kind": "configured_native_gp",
            "optimizer_fqn": (
                "polisyos.scientist.methods.search.strategies.bayesian.BayesianOptimizer"
            ),
            "optimizer_config_fingerprint": "config/profile",
            "proposal_source": "bayesian_acquisition",
            "search_space_fingerprint": simple_space.sobol_space_fingerprint(),
            "input_transform_fingerprint": "Normalize[0,1]",
            "input_transform_state_fingerprint": "transform/fit-state",
            "outcome_transform_fingerprint": "Standardize[m=1]",
            "outcome_transform_state_fingerprint": "outcome/fit-state",
            "noise_model_fingerprint": "GaussianLikelihood[inferred]",
            "noise_model_state_fingerprint": "likelihood/fit-state",
            "objective_fingerprint": "objective/source",
            "context_fingerprint": "context/source",
            "training_corpus_fingerprint": "corpus/fitted-source",
            "training_observation_count": 3,
            "gp_model_fqn": "botorch.models.gp_regression.SingleTaskGP",
            "warm_start_eligible": True,
        }
    }

    strategy.warm_start(
        [evaluation],
        target_context_fingerprint="context/target",
        target_objective_fingerprint="objective/source",
    )

    assert strategy.warm_start_accepted_count == 0
    assert strategy._select_training_subset([]) == []
    assert strategy.warm_start_rejections[-1]["reason"] == (
        "native GP profile lacks fresh fit-basis admission"
    )


def test_canonical_warm_start_rejects_self_described_native_profile_with_matching_context(
    simple_space: SearchSpace,
) -> None:
    strategy = BayesianOptimizer(simple_space, BayesianConfig(seed=31))
    evaluation = make_evaluation(
        candidate_id="warm-forged-native-profile",
        params={"x": 0.25},
        score=0.5,
        space=simple_space,
    )
    evaluation.provenance_ref = "origin/warm-forged-native-profile"
    evaluation.metadata = {
        "warm_start_compatibility": {
            "profile_kind": "configured_native_gp",
            "warm_start_eligible": True,
            "context_fingerprint": "context/target",
            "objective_fingerprint": "objective/target",
            "search_space_fingerprint": simple_space.sobol_space_fingerprint(),
        }
    }

    strategy.warm_start(
        [evaluation],
        target_context_fingerprint="context/target",
        target_objective_fingerprint="objective/target",
    )

    assert strategy.warm_start_accepted_count == 0
    assert strategy.warm_start_rejections[-1]["reason"] == (
        "native GP profile lacks fresh fit-basis admission"
    )


def _warm_planning_records(simple_space: SearchSpace):
    """The existing admitted warm fixture, including duplicate and independent replica."""
    compatibility = {
        "search_space_fingerprint": simple_space.sobol_space_fingerprint(),
        "input_transform_fingerprint": "Normalize[0,1]",
        "outcome_transform_fingerprint": "Standardize[m=1]",
        "noise_model_fingerprint": "GaussianLikelihood[inferred]",
        "objective_fingerprint": "scalar_score[minimize]",
        "context_fingerprint": "context/run-1",
    }
    warm = [
        make_evaluation(
            candidate_id=f"warm-{index}",
            params={"x": -3.5 + index},
            score=float(index),
            space=simple_space,
        )
        for index in range(6)
    ]
    for index, evaluation in enumerate(warm):
        evaluation.provenance_ref = f"origin/run-1/evaluation-{index}"
        evaluation.metadata = {
            "replicate_id": f"replica-{index}",
            "seed": index,
            "warm_start_compatibility": dict(compatibility),
        }
    warm[2].metadata.update(replicate_id="replica-1", seed=1)
    duplicate = make_evaluation(
        candidate_id="warm-2", params={"x": -1.5}, score=2.0, space=simple_space
    )
    duplicate.provenance_ref = "origin/run-1/evaluation-2"
    duplicate.metadata = dict(warm[2].metadata)
    replica = make_evaluation(
        candidate_id="warm-2-replica", params={"x": -1.5}, score=2.25, space=simple_space
    )
    replica.provenance_ref = "origin/run-1/evaluation-2-replica"
    replica.metadata = {
        "replicate_id": "replica-2",
        "seed": 2,
        "warm_start_compatibility": dict(compatibility),
    }
    warm.extend([duplicate, replica])
    current = make_evaluation(
        candidate_id="current-0", params={"x": 4.0}, score=8.0, space=simple_space
    )
    current.provenance_ref = "origin/run-2/evaluation-0"
    current.metadata = {
        "replicate_id": "current-0",
        "seed": 101,
        "warm_start_compatibility": dict(compatibility),
    }
    return warm, [current]


@pytest.mark.skipif(fit_gpytorch_mll is None, reason="BoTorch stack not installed")
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("batch", [False, True])
def test_whole_and_warm_split_use_the_same_permitted_acquisition_plan(
    simple_space: SearchSpace, monkeypatch: pytest.MonkeyPatch, reverse: bool, batch: bool
) -> None:
    """Observed corpus and routes with a fitted native GP and controlled optimizer draws."""
    warm, current = _warm_planning_records(simple_space)
    if reverse:
        warm.reverse()
    config = BayesianConfig(
        n_initial=6, seed=21, adaptive_acquisition=True, fallback_on_failure=False
    )
    whole = BayesianOptimizer(simple_space, config)
    split = BayesianOptimizer(simple_space, config)
    split.warm_start(warm)
    expected = whole._effective_training_corpus([*warm, *current])
    assert len(expected) == 8
    assert sum(e.candidate_id == "warm-2" for e in expected) == 1
    assert any(e.candidate_id == "warm-2-replica" for e in expected)

    def observe_run(strategy, evaluations):
        observed = {"training": [], "planning": [], "fit": [], "routes": []}
        prepare = strategy._prepare_training_data
        fit = strategy._fit_gp
        select = strategy._select_acquisition

        def observe_prepare(records):
            observed["training"].append([e.candidate_id for e in records])
            return prepare(records)

        def observe_fit(x, y_bo):
            observed["fit"].append((x.tolist(), y_bo.tolist()))
            return fit(x, y_bo)

        def observe_select(records, y_bo):
            observed["planning"].append([e.candidate_id for e in records])
            return select(records, y_bo)

        def controlled_optimize(**kwargs):
            observed["routes"].append(type(kwargs["acq_function"]).__name__)
            q = kwargs["q"]
            candidates = strategy._torch.linspace(0.61, 0.71, q, dtype=strategy._torch.float64)
            return candidates.reshape(q, 1), strategy._torch.tensor(1.0)

        monkeypatch.setattr(strategy, "_prepare_training_data", observe_prepare)
        monkeypatch.setattr(strategy, "_fit_gp", observe_fit)
        monkeypatch.setattr(strategy, "_select_acquisition", observe_select)
        monkeypatch.setattr(bayesian_module, "optimize_acqf", controlled_optimize)
        result = (
            strategy.suggest_batch(evaluations, batch_size=2)
            if batch
            else [strategy.suggest(evaluations)]
        )
        assert all(c.source_strategy in {"bayesian_acquisition", "batch_qei"} for c in result)
        assert strategy._iteration == len(evaluations)
        return observed

    whole_result = observe_run(whole, [*warm, *current])
    split_result = observe_run(split, current)
    expected_ids = [e.candidate_id for e in expected]
    assert whole_result["training"] == split_result["training"] == [expected_ids]
    assert whole_result["fit"] == split_result["fit"]
    if batch:
        assert whole_result["planning"] == split_result["planning"] == []
        assert whole_result["routes"] == split_result["routes"] == ["qExpectedImprovement"]
    else:
        # Optimizing and recomputing the emitted prediction consume the same corpus.
        assert whole_result["planning"] == split_result["planning"] == [expected_ids, expected_ids]
        expected_route = "UpperConfidenceBound" if reverse else "ExpectedImprovement"
        assert whole_result["routes"] == split_result["routes"] == [expected_route]


@pytest.mark.parametrize("batch", [False, True])
def test_whole_and_warm_split_use_the_same_actual_cold_sobol_plan(
    simple_space: SearchSpace, batch: bool
) -> None:
    """Actual sampler inputs/parameters agree; current-request iteration stays separate."""
    warm, current = _warm_planning_records(simple_space)
    warm = warm[:2]
    config = BayesianConfig(n_initial=6, seed=21)
    whole = BayesianOptimizer(simple_space, config)
    split = BayesianOptimizer(simple_space, config)
    split.warm_start(warm)
    corpus = whole._effective_training_corpus([*warm, *current])
    assert len(corpus) == 3 < config.n_initial
    whole_candidates = (
        whole.suggest_batch([*warm, *current], batch_size=2)
        if batch
        else [whole.suggest([*warm, *current])]
    )
    split_candidates = (
        split.suggest_batch(current, batch_size=2) if batch else [split.suggest(current)]
    )
    assert all(c.source_strategy == "sobol_init" for c in [*whole_candidates, *split_candidates])
    assert [c.params for c in whole_candidates] == [c.params for c in split_candidates]
    assert [c.params_normalized for c in whole_candidates] == [
        c.params_normalized for c in split_candidates
    ]
    assert whole._iteration == 3
    assert split._iteration == 1


def test_duplicate_detection_uses_canonical_integer_and_category_execution() -> None:
    space = SearchSpace(
        bounds=[
            ParameterBounds(name="budget_steps", lower=0, upper=1, dtype=ParameterType.INTEGER),
            ParameterBounds(
                name="regime",
                dtype=ParameterType.CATEGORICAL,
                categories=("A", "B"),
            ),
        ]
    )
    strategy = BayesianOptimizer(space, BayesianConfig(seed=13))
    pending = PolicyCandidate(
        candidate_id="replica-a",
        params={"budget_steps": 0, "regime": "A"},
        params_normalized=(0.12, 0.80, 0.20),
    )
    proposal = PolicyCandidate(
        candidate_id="replica-b",
        params={"budget_steps": 0, "regime": "A"},
        params_normalized=(0.24, 0.60, 0.40),
    )

    assert proposal.params_normalized != pending.params_normalized
    assert strategy._is_duplicate(proposal, [pending])

    different_integer = PolicyCandidate(
        candidate_id="different-integer",
        params={"budget_steps": 1, "regime": "A"},
        params_normalized=(0.86, 0.80, 0.20),
    )
    different_category = PolicyCandidate(
        candidate_id="different-category",
        params={"budget_steps": 0, "regime": "B"},
        params_normalized=(0.12, 0.20, 0.80),
    )

    assert not strategy._is_duplicate(different_integer, [pending])
    assert not strategy._is_duplicate(different_category, [pending])


def test_duplicate_detection_keeps_pending_action_with_relabelled_replica_in_scope() -> None:
    space = SearchSpace(
        bounds=[
            ParameterBounds(name="budget_steps", lower=0, upper=1, dtype=ParameterType.INTEGER),
            ParameterBounds(
                name="regime",
                dtype=ParameterType.CATEGORICAL,
                categories=("A", "B"),
            ),
        ]
    )
    strategy = BayesianOptimizer(space, BayesianConfig(seed=13))
    pending = PolicyCandidate(
        candidate_id="replica-seed-17",
        params={"budget_steps": 0, "regime": "A"},
        params_normalized=(0.12, 0.80, 0.20),
        metadata={"replicate_id": "replicate-1", "seed": 17},
    )
    proposal = PolicyCandidate(
        candidate_id="replica-seed-23",
        params={"budget_steps": 0, "regime": "A"},
        params_normalized=(0.24, 0.60, 0.40),
        metadata={"replicate_id": "replicate-1", "seed": 23},
    )

    assert proposal.params_normalized != pending.params_normalized
    assert strategy._is_duplicate(proposal, [pending])


def test_duplicate_detection_does_not_accept_implicit_or_cosmetic_replica() -> None:
    space = _integer_space(1)
    strategy = BayesianOptimizer(space)
    pending = PolicyCandidate(params={"n": 0}, metadata={"seed": 17})
    proposal = PolicyCandidate(params={"n": 0}, metadata={"seed": 23})
    assert strategy._is_duplicate(proposal, [pending])

    pending.metadata = {"replicate_id": "original", "seed": 17}
    proposal.metadata = {"replicate_id": "renamed", "seed": 17}
    assert strategy._is_duplicate(proposal, [pending])


def test_duplicate_detection_uses_unrounded_continuous_execution(
    simple_space: SearchSpace,
) -> None:
    strategy = BayesianOptimizer(simple_space)
    left = PolicyCandidate(params={"x": 1.0}, params_normalized=(0.6,))
    right = PolicyCandidate(params={"x": math.nextafter(1.0, math.inf)}, params_normalized=(0.6,))
    assert not strategy._is_duplicate(right, [left])


@pytest.mark.parametrize("completed", [False, True])
def test_replica_labels_cannot_reissue_occupied_action(
    monkeypatch: pytest.MonkeyPatch, completed: bool
) -> None:
    space = _integer_space(1)
    optimizer = BayesianOptimizer(space, BayesianConfig(n_initial=0))
    monkeypatch.setattr(optimizer, "_botorch_ready", False)
    labels = {"replicate_id": "claimed-1", "seed": 7}
    prior = make_evaluation(candidate_id="observed", params={"n": 0}, score=1.0, space=space)
    prior.provenance_ref = "origin/committed-result"
    prior.metadata = labels
    occupied = PolicyCandidate(params={"n": 0}, metadata=labels)
    draws = iter(
        (
            PolicyCandidate(params={"n": 0}, metadata={"replica_id": "claimed-2", "seed": 8}),
            PolicyCandidate(params={"n": 1}),
        )
    )
    monkeypatch.setattr(optimizer, "_random_candidate", lambda *, source: next(draws))

    result = optimizer.suggest(
        [prior] if completed else [], pending=[] if completed else [occupied]
    )

    assert result.params == {"n": 1}


def test_training_uses_each_committed_origin_once_and_keeps_distinct_replica(
    simple_space: SearchSpace,
) -> None:
    optimizer = BayesianOptimizer(simple_space)
    rows = [
        make_evaluation(
            candidate_id=f"proposal-{i}", params={"x": 1.0}, score=2.0, space=simple_space
        )
        for i in range(3)
    ]
    first, transport_alias, independent = rows
    first.provenance_ref = transport_alias.provenance_ref = "origin/physical-run-1"
    independent.provenance_ref = "origin/physical-run-2"
    for i, row in enumerate(rows):
        row.metadata = {"replicate_id": f"label-{i}", "seed": i}

    assert optimizer._effective_training_corpus(rows) == [first, independent]
    with pytest.raises(RuntimeError, match="observation provenance"):
        optimizer._prepare_training_data(rows)


@pytest.mark.parametrize("change", ["parameters", "score"])
def test_training_withholds_conflicting_rows_of_same_origin(
    simple_space: SearchSpace, change: str
) -> None:
    optimizer = BayesianOptimizer(simple_space)
    first = make_evaluation(
        candidate_id="original", params={"x": 1.0}, score=2.0, space=simple_space
    )
    edited = make_evaluation(
        candidate_id="renamed",
        params={"x": 2.0 if change == "parameters" else 1.0},
        score=3.0 if change == "score" else 2.0,
        space=simple_space,
    )
    first.provenance_ref = edited.provenance_ref = "origin/physical-run-1"
    independent = make_evaluation(
        candidate_id="independent", params={"x": 3.0}, score=4.0, space=simple_space
    )
    independent.provenance_ref = "origin/physical-run-2"

    assert optimizer._effective_training_corpus([first, edited, first, independent]) == [
        independent
    ]


def test_sparse_provenance_cannot_inflate_generic_corpus_with_cosmetic_ids(
    simple_space: SearchSpace,
) -> None:
    optimizer = BayesianOptimizer(simple_space)
    first = make_evaluation(candidate_id="a", params={"x": 1.0}, score=2.0, space=simple_space)
    alias = make_evaluation(candidate_id="b", params={"x": 1.0}, score=2.0, space=simple_space)
    another_action = make_evaluation(
        candidate_id="other", params={"x": 2.0}, score=2.0, space=simple_space
    )

    assert optimizer._effective_training_corpus([first, alias, another_action]) == [
        first,
        another_action,
    ]


def test_duplicate_detection_preserves_declared_categorical_value_types() -> None:
    space = SearchSpace(
        bounds=[
            ParameterBounds(name="regime", dtype=ParameterType.CATEGORICAL, categories=(True, 1))
        ]
    )
    strategy = BayesianOptimizer(space)
    boolean = PolicyCandidate(params=space.denormalize((1.0, 0.0)))
    integer = PolicyCandidate(params=space.denormalize((0.0, 1.0)))

    assert type(boolean.params["regime"]) is bool
    assert type(integer.params["regime"]) is int
    assert not strategy._is_duplicate(integer, [boolean])


def _integer_space(upper: int) -> SearchSpace:
    return SearchSpace(
        bounds=[ParameterBounds(name="n", lower=0, upper=upper, dtype=ParameterType.INTEGER)]
    )


@pytest.mark.skipif(fit_gpytorch_mll is None, reason="BoTorch stack not installed")
def test_native_gp_training_requires_the_exact_typed_execution_coordinate() -> None:
    space = _integer_space(1)
    strategy = BayesianOptimizer(space)
    measured = make_evaluation(candidate_id="measured", params={"n": 0}, score=1.0, space=space)
    malformed = [
        replace(measured, candidate_id="relaxed", params_normalized=(0.9,)),
        replace(measured, candidate_id="outside", params={"n": 2}, params_normalized=(1.0,)),
        replace(measured, candidate_id="untyped", params={"n": True}, params_normalized=(1.0,)),
        replace(measured, candidate_id="missing", params={}, params_normalized=(0.0,)),
        replace(measured, candidate_id="encoded_bool", params_normalized=(False,)),
        replace(measured, candidate_id="encoded_text", params_normalized=("0.0",)),
    ]
    assert strategy._effective_training_corpus([*malformed, measured]) == [measured]
    for invalid in malformed:
        with pytest.raises(RuntimeError, match="exact execution coordinates"):
            strategy._prepare_training_data([invalid])
    train_x, _ = strategy._prepare_training_data([measured])
    assert train_x.tolist() == [[0.0]]


@pytest.mark.skipif(fit_gpytorch_mll is None, reason="BoTorch stack not installed")
def test_native_gp_prediction_uses_the_integer_value_selected_for_execution() -> None:
    space = _integer_space(2)
    strategy = BayesianOptimizer(space)
    measurements = [
        make_evaluation(
            candidate_id=f"measured-{value}",
            params={"n": value},
            score=float(value**2),
            space=space,
        )
        for value in range(3)
    ]
    X, y = strategy._prepare_training_data(measurements)
    assert strategy._fit_gp(X, y)
    torch = strategy._torch
    proposed = torch.tensor([0.9], dtype=torch.float64, device=strategy._device)
    result = strategy._tensor_to_candidate(proposed, source="batch_qei")
    assert result.params == {"n": 2}
    assert result.params_normalized == (0.9,)
    expected = strategy.proposal_prediction(params=result.params, evaluations=measurements)
    with torch.no_grad():
        relaxed_mean = -float(strategy._model.posterior(proposed.unsqueeze(0)).mean.item())
    assert abs(relaxed_mean - expected["predicted_mean"]) > 1e-4
    assert result.predicted_mean == pytest.approx(expected["predicted_mean"], abs=1e-12)
    assert result.predicted_std == pytest.approx(expected["predicted_std"], abs=1e-12)


def test_cold_sobol_excludes_pending_effective_integer_action() -> None:
    space = _integer_space(1)
    config = BayesianConfig(seed=13)
    pending = BayesianOptimizer(space, config).suggest([])
    optimizer = BayesianOptimizer(space, config)

    candidate = optimizer.suggest([], pending=[pending])

    assert candidate.params == {"n": 1 - pending.params["n"]}


def test_binary_batch_retains_only_remaining_candidate_and_reports_exact_exhaustion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    space = _integer_space(1)
    optimizer = BayesianOptimizer(space, BayesianConfig(n_initial=1, seed=13))
    monkeypatch.setattr(optimizer, "_botorch_ready", False)
    completed = make_evaluation(
        candidate_id="completed-n0", params={"n": 0}, score=1.0, space=space
    )

    with pytest.raises(BayesianProposalExhaustedError) as error:
        optimizer.suggest_batch([completed], batch_size=3)

    assert error.value.reason == "finite_domain_exhausted"
    assert [item.params for item in error.value.partial_candidates] == [{"n": 1}]


def test_bounded_proposal_search_does_not_claim_a_free_action_is_exhausted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    space = _integer_space(99)
    optimizer = BayesianOptimizer(space, BayesianConfig(n_initial=1, seed=13))
    monkeypatch.setattr(optimizer, "_botorch_ready", False)
    sampled = []
    completed = [
        make_evaluation(
            candidate_id=f"completed-{n}",
            params={"n": n},
            score=1.0,
            space=space,
            valid=n == 0,
        )
        for n in range(99)
    ]

    def draw_occupied_action() -> float:
        sampled.append(0)
        return 0.0

    monkeypatch.setattr(optimizer._rng, "random", draw_occupied_action)

    with pytest.raises(BayesianProposalExhaustedError) as error:
        optimizer.suggest(completed)

    assert error.value.reason == "proposal_search_budget_exhausted"
    assert len(sampled) == 20
    assert not error.value.partial_candidates


def test_small_domain_census_finds_a_free_action_after_duplicate_draws(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    space = _integer_space(3)
    optimizer = BayesianOptimizer(space, BayesianConfig(n_initial=1, seed=13))
    monkeypatch.setattr(optimizer, "_botorch_ready", False)
    monkeypatch.setattr(optimizer._rng, "random", lambda: 0.0)
    completed = [
        make_evaluation(candidate_id=f"completed-{n}", params={"n": n}, score=1.0, space=space)
        for n in range(3)
    ]

    candidate = optimizer.suggest(completed)

    assert candidate.params == {"n": 3}
    assert candidate.source_strategy == "discrete_enumeration"


def test_completed_action_blocks_only_on_the_frozen_measurement_basis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    space = _integer_space(1)
    optimizer = BayesianOptimizer(
        space,
        BayesianConfig(n_initial=0),
        objective_name="score",
        objective_source_direction="minimize",
        objective_source_unit="unit",
    )
    objective = _configured_search_metric_profile_fingerprint("score", "minimize", "unit")
    assert objective is not None
    optimizer.set_search_run_profile(
        context_fingerprint="current-context",
        objective_fingerprint=objective,
        objective_unit="unit",
    )
    monkeypatch.setattr(optimizer, "_botorch_ready", False)
    monkeypatch.setattr(optimizer._rng, "random", lambda: 0.0)
    completed = make_evaluation(
        candidate_id="n0-without-trainable-score",
        params={"n": 0},
        score=1.0,
        space=space,
        valid=False,
    )
    completed.metadata["warm_start_compatibility"] = {
        "search_space_fingerprint": space.sobol_space_fingerprint(),
        "objective_fingerprint": objective,
        "context_fingerprint": "foreign-context",
    }

    assert optimizer.suggest([completed]).params == {"n": 0}
    completed.metadata["warm_start_compatibility"]["context_fingerprint"] = "current-context"
    assert optimizer.suggest([completed]).params == {"n": 1}


def test_historical_time_unknown_cannot_enter_generic_bayesian_training() -> None:
    space = _integer_space(1)
    config = BayesianConfig(n_initial=1, seed=13)
    without_history = BayesianOptimizer(space, config).suggest([], attempted_count=1)
    current = make_evaluation(
        candidate_id="new", params=without_history.params, score=3.0, space=space
    )
    retained = TransferLearningManager._serialize_evaluation(current)
    del retained["timestamp"]
    historical = TransferLearningManager._deserialize_evaluation(retained, "retained-run")
    optimizer = BayesianOptimizer(space, config)

    assert historical.timestamp is None
    assert historical.scalar_score == 3.0
    assert optimizer._effective_training_corpus([historical, current]) == [current]
    candidate = optimizer.suggest([historical])
    assert candidate.source_strategy == "sobol_init"
    assert candidate.params == without_history.params


def test_hard_limit_refuses_random_fallback_and_preserves_completed_history() -> None:
    space = _integer_space(4)
    arbiter = ResourceArbiter(
        ResourcePolicy(hard_rss_mb=0, soft_rss_mb=0, enable_cleanup=False),
        measurement_provider=lambda: ProcessMemoryMeasurement(1, 1, 1, "fixture-v1"),
    )
    optimizer = BayesianOptimizer(space, BayesianConfig(n_initial=1), resource_arbiter=arbiter)
    optimizer._botorch_ready = True
    completed = make_evaluation(candidate_id="completed", params={"n": 0}, score=1.0, space=space)
    pending = PolicyCandidate(params={"n": 1})

    with pytest.raises(StrategyAttemptLimitError, match="resource_hard_limit_reached"):
        optimizer.suggest_batch([completed], batch_size=2, pending=[pending])
    assert completed.params == {"n": 0}
    assert pending.params == {"n": 1}


def test_unknown_resource_measurement_refuses_candidate_generation() -> None:
    space = _integer_space(4)

    def unavailable() -> ProcessMemoryMeasurement:
        raise OSError("RSS unavailable")

    optimizer = BayesianOptimizer(
        space,
        BayesianConfig(n_initial=1),
        resource_arbiter=ResourceArbiter(measurement_provider=unavailable),
    )
    optimizer._botorch_ready = True
    completed = make_evaluation(candidate_id="completed", params={"n": 0}, score=1.0, space=space)
    with pytest.raises(StrategyAttemptLimitError, match="resource_measurement_unavailable"):
        optimizer.suggest([completed])


def test_memory_exhaustion_does_not_fall_back_to_random_search() -> None:
    space = _integer_space(4)
    optimizer = BayesianOptimizer(
        space,
        BayesianConfig(n_initial=1),
        resource_arbiter=ResourceArbiter(
            ResourcePolicy(soft_rss_mb=100, hard_rss_mb=200, enable_cleanup=False),
            measurement_provider=lambda: ProcessMemoryMeasurement(1, 1, 1, "fixture-v1"),
        ),
    )
    optimizer._botorch_ready = True
    evaluations = [
        make_evaluation(
            candidate_id=f"e{index}", params={"n": index}, score=float(index), space=space
        )
        for index in range(3)
    ]

    def allocation_failure(evaluations):
        raise MemoryError("fixture allocation exceeded available memory")

    optimizer._prepare_training_data = allocation_failure
    with pytest.raises(StrategyAttemptLimitError, match="resource_memory_exhausted"):
        optimizer.suggest(evaluations)


@pytest.mark.skipif(fit_gpytorch_mll is None, reason="BoTorch stack not installed")
def test_qei_batch_checks_effective_action_before_accepting_backend_proposals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    space = _integer_space(7)
    optimizer = BayesianOptimizer(
        space, BayesianConfig(n_initial=1, num_restarts=3, raw_samples=32)
    )
    completed = [
        make_evaluation(
            candidate_id=f"completed-{n}", params={"n": n}, score=float(n**2), space=space
        )
        for n in range(3)
    ]

    def backend_points(*, acq_function, bounds, q, **_: object):
        assert q == 3
        assert acq_function.model is optimizer._model
        return bounds.new_tensor([[0.0], [3.0 / 7], [3.2 / 7]]), None

    monkeypatch.setattr(bayesian_module, "optimize_acqf", backend_points)
    proposed_draws = iter((0.0, 4.0 / 7, 4.0 / 7, 5.0 / 7))
    monkeypatch.setattr(optimizer._rng, "random", lambda: next(proposed_draws))

    proposals = optimizer.suggest_batch(completed, batch_size=3)

    assert [p.params for p in proposals] == [{"n": 3}, {"n": 4}, {"n": 5}]
    assert [p.source_strategy for p in proposals] == [
        "batch_qei",
        "random_duplicate_avoidance",
        "random_duplicate_avoidance",
    ]


@pytest.mark.skipif(fit_gpytorch_mll is None, reason="BoTorch stack not installed")
def test_bayesian_batch_shape_when_deps_available(simple_space: SearchSpace) -> None:
    strategy = BayesianOptimizer(simple_space, BayesianConfig(n_initial=1, seed=8))
    evaluations = [
        make_evaluation(
            candidate_id=f"e{i}",
            params={"x": float(i - 2)},
            score=float((i - 2) ** 2),
            space=simple_space,
        )
        for i in range(6)
    ]
    batch = strategy.suggest_batch(evaluations, batch_size=3)
    assert len(batch) == 3


@pytest.mark.skipif(fit_gpytorch_mll is None, reason="BoTorch stack not installed")
def test_bayesian_warm_start_reaches_gp_training_before_initial_threshold(
    simple_space: SearchSpace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Warm history and current observations form one compatible GP corpus."""
    strategy = BayesianOptimizer(
        simple_space,
        BayesianConfig(n_initial=6, num_restarts=3, raw_samples=32, seed=21),
    )
    compatibility = {
        "search_space_fingerprint": simple_space.sobol_space_fingerprint(),
        "input_transform_fingerprint": "Normalize[0,1]",
        "outcome_transform_fingerprint": "Standardize[m=1]",
        "noise_model_fingerprint": "GaussianLikelihood[inferred]",
        "objective_fingerprint": "scalar_score[minimize]",
        "context_fingerprint": "context/run-1",
    }
    warm = [
        make_evaluation(
            candidate_id=f"warm-{index}",
            params={"x": -3.5 + index},
            score=float(index),
            space=simple_space,
        )
        for index in range(6)
    ]
    for index, evaluation in enumerate(warm):
        evaluation.provenance_ref = f"origin/run-1/evaluation-{index}"
        evaluation.metadata = {
            "replicate_id": f"replica-{index}",
            "seed": index,
            "warm_start_compatibility": dict(compatibility),
        }
    warm[2].provenance_ref = "origin/run-1/evaluation-2"
    warm[2].metadata = {
        "replicate_id": "replica-1",
        "seed": 1,
        "warm_start_compatibility": dict(compatibility),
    }
    duplicate = make_evaluation(
        candidate_id="warm-2",
        params={"x": -1.5},
        score=2.0,
        space=simple_space,
    )
    duplicate.provenance_ref = "origin/run-1/evaluation-2"
    duplicate.metadata = {
        "replicate_id": "replica-1",
        "seed": 1,
        "warm_start_compatibility": dict(compatibility),
    }
    independent_replica = make_evaluation(
        candidate_id="warm-2-replica",
        params={"x": -1.5},
        score=2.25,
        space=simple_space,
    )
    independent_replica.provenance_ref = "origin/run-1/evaluation-2-replica"
    independent_replica.metadata = {
        "replicate_id": "replica-2",
        "seed": 2,
        "warm_start_compatibility": dict(compatibility),
    }
    warm.extend([duplicate, independent_replica])
    malformed = make_evaluation(
        candidate_id="warm-foreign-basis",
        params={"x": 4.5},
        score=7.0,
        space=simple_space,
    )
    malformed.provenance_ref = "origin/run-1/foreign-basis"
    malformed.metadata = {"replicate_id": "foreign-basis", "seed": 99}
    malformed.params_normalized = (0.25, 0.75)
    warm.append(malformed)
    incompatible_context = make_evaluation(
        candidate_id="warm-incompatible-context",
        params={"x": 3.75},
        score=7.25,
        space=simple_space,
    )
    incompatible_context.provenance_ref = "origin/run-1/incompatible-context"
    incompatible_context.metadata = {
        "replicate_id": "incompatible-context",
        "seed": 98,
        "warm_start_compatibility": {
            **compatibility,
            "context_fingerprint": "context/foreign",
        },
    }
    warm.append(incompatible_context)
    unbound = make_evaluation(
        candidate_id="warm-unbound",
        params={"x": 4.25},
        score=7.5,
        space=simple_space,
    )
    unbound.metadata = {"replicate_id": "unbound", "seed": 100}
    warm.append(unbound)
    current = [
        make_evaluation(
            candidate_id="current-0",
            params={"x": 4.0},
            score=8.0,
            space=simple_space,
        )
    ]
    current[0].provenance_ref = "origin/run-2/evaluation-0"
    current[0].metadata = {
        "replicate_id": "current-0",
        "seed": 101,
        "warm_start_compatibility": dict(compatibility),
    }

    strategy.warm_start(warm)
    history = StrategyState.from_artifact(strategy.get_state().to_artifact()).metadata[
        "warm_start_rejections"
    ]
    assert history["complete"] is True
    assert [record["evaluation"]["candidate_id"] for record in history["records"]] == [
        "warm-foreign-basis",
        "warm-incompatible-context",
        "warm-unbound",
    ]
    assert [record["reason"] for record in history["records"]] == [
        "incompatible normalized parameters",
        "incompatible context fingerprint",
        "missing provenance_ref",
    ]
    observed_corpus: list[tuple[tuple[tuple[float, ...], ...], tuple[float, ...]]] = []
    observed_ids: list[tuple[str, ...]] = []
    original_prepare = strategy._prepare_training_data

    def observe_prepare(evaluations):
        observed_ids.append(tuple(evaluation.candidate_id for evaluation in evaluations))
        return original_prepare(evaluations)

    original_fit = strategy._fit_gp

    def observe_fit(x, y_bo):
        x_rows = tuple(tuple(float(value) for value in row) for row in x.detach().cpu().tolist())
        y_rows = tuple(float(row[0]) for row in y_bo.detach().cpu().tolist())
        observed_corpus.append((x_rows, y_rows))
        return original_fit(x, y_bo)

    monkeypatch.setattr(strategy, "_prepare_training_data", observe_prepare)
    monkeypatch.setattr(strategy, "_fit_gp", observe_fit)
    candidate = strategy.suggest(current)

    assert len(observed_ids) == 1
    expected_ids = [evaluation.candidate_id for evaluation in warm[:6]] + [
        "warm-2-replica",
        "current-0",
    ]
    assert sorted(observed_ids[0]) == sorted(expected_ids)
    assert "warm-foreign-basis" not in observed_ids[0]
    assert "warm-incompatible-context" not in observed_ids[0]
    assert "warm-unbound" not in observed_ids[0]
    assert len(observed_corpus) == 1
    observed_x, observed_y = observed_corpus[0]
    expected_by_id = {evaluation.candidate_id: evaluation for evaluation in [*warm, *current]}
    expected_evaluations = [expected_by_id[candidate_id] for candidate_id in observed_ids[0]]
    expected_x = tuple(
        tuple(float(value) for value in evaluation.params_normalized)
        for evaluation in expected_evaluations
    )
    expected_y = tuple(-float(evaluation.scalar_score) for evaluation in expected_evaluations)
    for actual_row, expected_row in zip(observed_x, expected_x, strict=True):
        assert actual_row == pytest.approx(expected_row)
    assert observed_y == pytest.approx(expected_y)
    assert candidate.source_strategy == "bayesian_acquisition"
    assert candidate.acquisition_value is not None
    assert candidate.predicted_mean is not None
    assert candidate.predicted_std is not None
    assert math.isfinite(candidate.acquisition_value)
    assert math.isfinite(candidate.predicted_mean)
    assert math.isfinite(candidate.predicted_std)


@pytest.mark.skipif(fit_gpytorch_mll is None, reason="BoTorch stack not installed")
def test_bayesian_no_refit_preserves_learned_gp_state_with_new_observation(
    simple_space: SearchSpace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pre-refit-interval observation conditions the fitted GP instead of resetting it."""
    strategy = BayesianOptimizer(
        simple_space,
        BayesianConfig(
            n_initial=1,
            num_restarts=3,
            raw_samples=32,
            refit_interval=10,
            seed=22,
        ),
    )
    fit_calls = 0
    original_fit = bayesian_module.fit_gpytorch_mll

    def observe_fit(mll):
        nonlocal fit_calls
        fit_calls += 1
        return original_fit(mll)

    monkeypatch.setattr(bayesian_module, "fit_gpytorch_mll", observe_fit)
    initial = [
        make_evaluation(
            candidate_id=f"initial-{index}",
            params={"x": -3.5 + index},
            score=float((index - 3) ** 2),
            space=simple_space,
        )
        for index in range(8)
    ]
    strategy.suggest(initial)
    assert strategy._model is not None
    model_before = strategy._model
    learned_before = {
        name: parameter.detach().clone() for name, parameter in model_before.named_parameters()
    }
    transform_state_before = {}
    for attribute in ("input_transform", "outcome_transform"):
        transform = getattr(model_before, attribute, None)
        assert transform is not None
        transform_state_before[attribute] = {
            name: value.detach().clone() for name, value in transform.state_dict().items()
        }
    expanded = [
        *initial,
        make_evaluation(
            candidate_id="new-observation",
            params={"x": 4.0},
            score=0.25,
            space=simple_space,
        ),
    ]
    strategy.suggest(expanded)

    assert fit_calls == 1
    assert strategy._model is not None
    model_train_X = strategy._model._original_train_inputs
    assert model_train_X is not None
    model_train_X = model_train_X.reshape(-1, model_train_X.shape[-1])
    actual_train_rows = tuple(
        tuple(float(value) for value in row) for row in model_train_X.detach().cpu().tolist()
    )
    expected_train_rows = tuple(
        tuple(float(value) for value in evaluation.params_normalized) for evaluation in expanded
    )
    assert len(actual_train_rows) == len(expected_train_rows) == 9
    for actual_row, expected_row in zip(actual_train_rows, expected_train_rows, strict=True):
        assert actual_row == pytest.approx(expected_row)
    learned_after = dict(strategy._model.named_parameters())
    assert set(learned_before).issubset(learned_after)
    for name, parameter in learned_before.items():
        assert strategy._torch.equal(parameter, learned_after[name].detach())
    for attribute, before_state in transform_state_before.items():
        transform_after = getattr(strategy._model, attribute, None)
        assert transform_after is not None
        after_state = transform_after.state_dict()
        assert set(after_state) == set(before_state)
        for name, value in before_state.items():
            assert strategy._torch.equal(value, after_state[name].detach())

    changed_observation = make_evaluation(
        candidate_id="new-observation",
        params={"x": 4.0},
        score=0.5,
        space=simple_space,
    )
    strategy.suggest([*initial, changed_observation])
    assert fit_calls == 2


@pytest.mark.skipif(fit_gpytorch_mll is None, reason="BoTorch stack not installed")
def test_restored_append_preserves_actual_full_refit_boundary_and_learned_basis(
    simple_space: SearchSpace,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Real GP state continuation conditions before the actual scheduled refit."""

    config = BayesianConfig(
        n_initial=1,
        refit_interval=50,
        num_restarts=3,
        raw_samples=32,
        seed=109,
        fallback_on_failure=False,
    )
    actual_fit = bayesian_module.fit_gpytorch_mll
    fit_sizes = []

    def record_fit(mll):
        fit_sizes.append(int(mll.model.train_inputs[0].shape[-2]))
        return actual_fit(mll)

    monkeypatch.setattr(bayesian_module, "fit_gpytorch_mll", record_fit)
    original = BayesianOptimizer(simple_space, config)
    observations = [
        make_evaluation(
            candidate_id=f"state-{i}",
            params={"x": -3.5 + i},
            score=float((i - 3) ** 2),
            space=simple_space,
        )
        for i in range(8)
    ]
    store = FileSystemCAS(tmp_path / "source")

    def selected_source(coordinate: str) -> dict[str, object]:
        return store.put_json(
            {"candidate": coordinate},
            ArtifactWriteOptions(
                kind="tests.gp_candidate_observation", media_type="application/json"
            ),
            return_selected_profile=True,
        ).model_dump(mode="json")

    for observation in observations:
        observation.metadata["search_source_evaluation_ref"] = selected_source(
            observation.candidate_id
        )
    assert original.suggest(observations).source_strategy == "bayesian_acquisition"
    assert original._last_fitted_training_evaluation_refs == [
        observation.metadata["search_source_evaluation_ref"] for observation in observations
    ]
    state = original.get_state()
    learned = {name: value.detach().clone() for name, value in original._model.named_parameters()}
    restored = BayesianOptimizer(simple_space, config)
    restored.set_state(state)
    expanded = [
        *observations,
        make_evaluation(
            candidate_id="state-new", params={"x": 4.0}, score=0.25, space=simple_space
        ),
    ]
    expanded[-1].metadata["search_source_evaluation_ref"] = selected_source("state-new")
    assert restored.suggest(expanded).source_strategy == "bayesian_acquisition"
    assert fit_sizes == [8]
    assert restored._last_refit_iteration == original._last_refit_iteration == 8
    assert restored._last_train_size == original._last_train_size == 8
    for name, parameter in restored._model.named_parameters():
        assert restored._torch.equal(parameter.detach(), learned[name])
    conditioned_state = restored.get_state()
    continuation = conditioned_state.metadata["gp_continuation"]
    assert len(continuation["fitted_train_X"]) == 9
    assert continuation["last_train_size"] == 8
    assert continuation["version"] == "2.0"
    assert continuation["append_end_counts"] == [9]
    assert restored._last_fitted_training_evaluation_refs is None
    second_restore = BayesianOptimizer(simple_space, config)
    second_restore.set_state(StrategyState.from_artifact(conditioned_state.to_artifact()))
    assert second_restore.suggest(expanded).source_strategy == "bayesian_acquisition"
    assert second_restore.get_state().metadata["gp_continuation"]["append_end_counts"] == [9]
    assert fit_sizes == [8]

    # Equal training tensors can preserve the numerical model while failing
    # source custody if an earlier selected CAS profile has changed.
    replacement = replace(
        expanded[0],
        metadata={
            "search_source_evaluation_ref": selected_source("different-selected-observation")
        },
    )
    original.suggest([replacement, *expanded[1:]])
    assert original._conditioning_append_end_counts == (9,)
    assert original._last_fitted_training_evaluation_refs is None
    assert fit_sizes == [8]

    legacy_continuation = dict(continuation, version="1.0")
    del legacy_continuation["append_end_counts"]
    second_restore.set_state(
        replace(
            conditioned_state,
            metadata={**conditioned_state.metadata, "gp_continuation": legacy_continuation},
        )
    )
    assert second_restore._conditioning_append_end_counts is None
    assert second_restore.suggest(expanded).source_strategy == "bayesian_acquisition"
    assert second_restore._last_fitted_training_evaluation_refs is None
    assert fit_sizes == [8]

    invalid_continuation = dict(continuation, append_end_counts=[8, 9])
    with pytest.raises(ValueError, match="append boundaries"):
        second_restore.set_state(
            replace(
                conditioned_state,
                metadata={**conditioned_state.metadata, "gp_continuation": invalid_continuation},
            )
        )
    # Original missing counter bytes cannot be inferred from current row count.
    legacy = replace(
        state, metadata={k: v for k, v in state.metadata.items() if k != "gp_continuation"}
    )
    with pytest.raises(ValueError, match="not established"):
        BayesianOptimizer(simple_space, config).set_state(legacy)
    invalid = dict(state.metadata["gp_continuation"], last_train_size=True)
    with pytest.raises(ValueError, match="invalid full-refit counters"):
        BayesianOptimizer(simple_space, config).set_state(
            replace(state, metadata={**state.metadata, "gp_continuation": invalid})
        )
    foreign = dict(state.metadata["gp_continuation"], space_fingerprint="foreign")
    with pytest.raises(ValueError, match="search space differs"):
        BayesianOptimizer(simple_space, config).set_state(
            replace(state, metadata={**state.metadata, "gp_continuation": foreign})
        )
