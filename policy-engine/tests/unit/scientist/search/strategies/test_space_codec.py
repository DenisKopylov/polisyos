from __future__ import annotations

import json
import random
import sys

import pytest

from polisyos.scientist.methods.search.strategies import space as space_module
from polisyos.scientist.methods.search.strategies.codec import ScalarParameterCodec
from polisyos.scientist.methods.search.strategies.random import RandomSearchStrategy
from polisyos.scientist.methods.search.strategies.space import SearchSpace
from polisyos.scientist.methods.search.strategies.types import (
    ParameterBounds,
    ParameterType,
    StrategyState,
)


def test_search_space_roundtrip_mixed_types(mixed_space: SearchSpace) -> None:
    params = {"tax_rate": 0.22, "budget_steps": 3, "regime": "B"}
    normalized = mixed_space.normalize(params)
    assert len(normalized) == mixed_space.dim

    restored = mixed_space.denormalize(normalized)
    assert abs(restored["tax_rate"] - 0.22) < 1e-6
    assert restored["budget_steps"] == 3
    assert restored["regime"] == "B"


def test_normalize_execution_accepts_zero_and_mixed_log_endpoints() -> None:
    space = SearchSpace(
        bounds=[
            ParameterBounds(name="n0", lower=0, upper=4, dtype=ParameterType.INTEGER),
            ParameterBounds(name="rate", lower=-1.0, upper=1.0),
            ParameterBounds(
                name="scale",
                lower=0.1,
                upper=10.0,
                dtype=ParameterType.LOG_CONTINUOUS,
            ),
        ]
    )

    assert space.normalize_execution({"n0": 0, "rate": 1.0, "scale": 10.0}) == (
        0.0,
        1.0,
        1.0,
    )
    assert space.normalize_execution({"n0": 2, "rate": 0, "scale": 1}) == pytest.approx(
        (0.5, 0.5, 0.5)
    )
    lower = space.denormalize((0.0, 0.0, 0.0))
    upper = space.denormalize((1.0, 1.0, 1.0))
    assert lower == {"n0": 0, "rate": -1.0, "scale": 0.1}
    assert upper == {"n0": 4, "rate": 1.0, "scale": 10.0}


@pytest.mark.parametrize(
    ("params", "error", "message"),
    [
        ({}, ValueError, "match declared names"),
        ({"x": 0.0, "extra": 1}, ValueError, "match declared names"),
        ({"x": True}, TypeError, "real number"),
        ({"x": -0.1}, ValueError, "outside its bounds"),
        ({"x": 1.1}, ValueError, "outside its bounds"),
        ({"x": float("nan")}, ValueError, "must be finite"),
        ({"x": float("inf")}, ValueError, "must be finite"),
    ],
)
def test_normalize_execution_rejects_invalid_continuous_inputs(
    params: dict[str, object],
    error: type[Exception],
    message: str,
) -> None:
    space = SearchSpace(bounds=[ParameterBounds(name="x", lower=0.0, upper=1.0)])
    with pytest.raises(error, match=message):
        space.normalize_execution(params)


@pytest.mark.parametrize("value", [True, 1.0])
def test_normalize_execution_requires_builtin_integer(value: object) -> None:
    space = SearchSpace(
        bounds=[ParameterBounds(name="n0", lower=0, upper=4, dtype=ParameterType.INTEGER)]
    )
    with pytest.raises(TypeError, match="must be an integer"):
        space.normalize_execution({"n0": value})


def test_normalize_execution_compares_large_integer_bounds_exactly() -> None:
    upper = 2**53
    space = SearchSpace(
        bounds=[ParameterBounds(name="n0", lower=0, upper=upper, dtype=ParameterType.INTEGER)]
    )
    assert space.normalize_execution({"n0": upper}) == (1.0,)
    with pytest.raises(ValueError, match="outside its bounds"):
        space.normalize_execution({"n0": upper + 1})


def test_normalize_execution_is_stable_for_wide_finite_linear_bounds() -> None:
    space = SearchSpace(bounds=[ParameterBounds(name="x", lower=-1e308, upper=1e308)])
    assert space.normalize_execution({"x": 0}) == pytest.approx((0.5,))
    assert space.normalize_execution({"x": -1e308}) == (0.0,)
    assert space.normalize_execution({"x": 1e308}) == (1.0,)
    assert space.denormalize((0.5,)) == {"x": 0.0}
    assert space.denormalize((0.0,)) == {"x": -1e308}
    assert space.denormalize((1.0,)) == {"x": 1e308}


def test_normalize_execution_uses_typed_boolean_and_integer_categories() -> None:
    space = SearchSpace(
        bounds=[
            ParameterBounds(
                name="kind",
                dtype=ParameterType.CATEGORICAL,
                categories=(True, 1),
            )
        ]
    )

    assert space.normalize_execution({"kind": True}) == (1.0, 0.0)
    assert space.normalize_execution({"kind": 1}) == (0.0, 1.0)
    assert space.normalize({"kind": True}) == (1.0, 0.0)
    assert space.normalize({"kind": 1}) == (0.0, 1.0)
    with pytest.raises(ValueError, match="same type"):
        space.normalize_execution({"kind": 1.0})


def test_normalize_execution_rejects_duplicate_declared_names() -> None:
    space = SearchSpace(
        bounds=[
            ParameterBounds(name="x", lower=0.0, upper=1.0),
            ParameterBounds(name="x", lower=0.0, upper=2.0),
        ]
    )
    with pytest.raises(ValueError, match="must be unique"):
        space.normalize_execution({"x": 0.5})


def test_normalize_execution_rejects_non_mapping_input() -> None:
    space = SearchSpace(bounds=[ParameterBounds(name="x", lower=0.0, upper=1.0)])
    with pytest.raises(TypeError, match="must be a mapping"):
        space.normalize_execution([("x", 0.5)])  # type: ignore[arg-type]


def test_sobol_sampling_is_deterministic(simple_space: SearchSpace) -> None:
    samples_a = simple_space.sample_sobol(5, seed=123)
    samples_b = simple_space.sample_sobol(5, seed=123)
    assert samples_a == samples_b
    assert len(samples_a) == 5


def test_sobol_stream_is_stable_across_request_shape_and_checkpoint(
    simple_space: SearchSpace,
) -> None:
    incremental = RandomSearchStrategy(space=simple_space, seed=123)
    incremental_points = [
        incremental._sobol_candidate(index).params_normalized for index in range(4)
    ]

    batched = RandomSearchStrategy(space=simple_space, seed=123)
    _ = batched._sobol_candidate(3)
    batched_points = [batched._sobol_candidate(index).params_normalized for index in range(4)]
    assert incremental_points == batched_points

    resumed = RandomSearchStrategy(space=simple_space, seed=123)
    _ = [resumed._sobol_candidate(index) for index in range(3)]
    state = resumed.get_state()
    restored = RandomSearchStrategy(space=simple_space, seed=999)
    restored.set_state(StrategyState.from_artifact(state.to_artifact()))
    assert (
        resumed._sobol_candidate(3).params_normalized
        == restored._sobol_candidate(3).params_normalized
    )


def _record_sobol_draws(monkeypatch: pytest.MonkeyPatch) -> tuple[list[int], list[int]]:
    requests: list[int] = []
    prepared: list[int] = []
    original_draw = space_module._SobolSampler.draw

    def count_draw(sampler: space_module._SobolSampler, n_samples: int):
        generated = original_draw(sampler, n_samples)
        requests.append(n_samples)
        prepared.append(len(generated))
        return generated

    monkeypatch.setattr(space_module._SobolSampler, "draw", count_draw)
    return requests, prepared


def test_sobol_live_sampler_draws_only_missing_tail(
    simple_space: SearchSpace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sample_requests, prepared_points = _record_sobol_draws(monkeypatch)

    incremental = RandomSearchStrategy(space=simple_space, seed=123)
    incremental_points = [
        incremental._sobol_candidate(index).params_normalized for index in range(32)
    ]
    assert sample_requests == [1] * 32
    assert sum(prepared_points) == 32
    assert incremental._sobol_cursor == len(incremental._sobol_cache) == 32
    assert incremental._sobol_sampler_identity is not None
    assert incremental._sobol_sampler_version is not None

    sample_requests.clear()
    prepared_points.clear()
    batch = RandomSearchStrategy(space=simple_space, seed=123)
    _ = batch._sobol_candidate(31)
    batch_points = [batch._sobol_candidate(index).params_normalized for index in range(32)]
    assert batch_points == incremental_points
    assert sample_requests == [32]
    assert sum(prepared_points) == 32

    sample_requests.clear()
    prepared_points.clear()
    source = RandomSearchStrategy(space=simple_space, seed=123)
    for index in range(3):
        source._sobol_candidate(index)
    checkpoint = StrategyState.from_artifact(source.get_state().to_artifact())
    assert checkpoint.rng_state["sobol"]["cursor"] == 3
    assert len(checkpoint.rng_state["sobol"]["cache"]) == 3
    source_next = source._sobol_candidate(3).params_normalized
    assert source_next == incremental_points[3]
    assert sample_requests == [1, 1, 1, 1]

    sample_requests.clear()
    prepared_points.clear()
    restored = RandomSearchStrategy(space=simple_space, seed=999)
    restored.set_state(checkpoint)
    assert sample_requests == [3]
    restored_next = restored._sobol_candidate(3).params_normalized
    assert restored_next == source_next
    assert sample_requests == [3, 1]
    assert sum(prepared_points) == 4
    assert restored._sobol_cursor == len(restored._sobol_cache) == 4


def test_sobol_live_sampler_preserves_true_random_fallback(
    simple_space: SearchSpace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(space_module, "torch", None)
    monkeypatch.setitem(sys.modules, "scipy", None)
    sample_requests, prepared_points = _record_sobol_draws(monkeypatch)
    fallback = RandomSearchStrategy(space=simple_space, seed=123)
    points = [fallback._sobol_candidate(index).params_normalized for index in range(8)]
    expected_rng = random.Random(123)  # noqa: S311 - deterministic test fixture
    expected_points = [
        tuple(expected_rng.random() for _ in range(simple_space.dim)) for _ in range(8)
    ]
    assert points == expected_points
    assert fallback._sobol_sampler_identity == "python.random.Random"
    assert fallback._sobol_sampler_version is not None
    assert sample_requests == [1] * 8
    assert sum(prepared_points) == 8

    sample_requests.clear()
    prepared_points.clear()
    source = RandomSearchStrategy(space=simple_space, seed=123)
    for index in range(3):
        source._sobol_candidate(index)
    checkpoint = StrategyState.from_artifact(source.get_state().to_artifact())
    source_next = source._sobol_candidate(3).params_normalized

    sample_requests.clear()
    prepared_points.clear()
    restored = RandomSearchStrategy(space=simple_space, seed=999)
    restored.set_state(checkpoint)
    assert sample_requests == [3]
    restored_next = restored._sobol_candidate(3).params_normalized
    assert restored_next == source_next
    assert sample_requests == [3, 1]
    assert sum(prepared_points) == 4


def test_sobol_restore_refuses_actual_backend_drift_without_mutating_state(
    simple_space: SearchSpace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = RandomSearchStrategy(space=simple_space, seed=123)
    source._sobol_candidate(0)
    if source._sobol_sampler_identity == "python.random.Random":
        pytest.skip("the current profile has no alternate Sobol backend to drift from")
    checkpoint = StrategyState.from_artifact(source.get_state().to_artifact())

    target = RandomSearchStrategy(space=simple_space, seed=999)
    target._iteration = 5
    target._rng.gauss(0.0, 1.0)
    before = target.get_state().to_artifact()
    with monkeypatch.context() as fallback_profile:
        fallback_profile.setattr(space_module, "torch", None)
        fallback_profile.setitem(sys.modules, "scipy", None)
        with pytest.raises(ValueError, match="effective sampler identity changed"):
            target.set_state(checkpoint)
    assert target.get_state().to_artifact() == before


def test_interrupted_native_sobol_draw_discards_advanced_stream(
    simple_space: SearchSpace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if space_module.torch is None:
        pytest.skip("the current profile has no native Torch Sobol backend")

    expected = RandomSearchStrategy(space=simple_space, seed=123)
    expected_points = [expected._sobol_candidate(index).params_normalized for index in range(3)]
    target = RandomSearchStrategy(space=simple_space, seed=123)
    target._sobol_candidate(0)
    before = target.get_state().to_artifact()
    stream = target._sobol_stream
    assert stream is not None
    engine = stream.engine
    native_draw = engine.draw

    def advance_then_interrupt(*args, **kwargs):
        result = native_draw(*args, **kwargs)
        monkeypatch.setattr(engine, "draw", native_draw)
        raise KeyboardInterrupt("cancel after native sampler advanced")

    monkeypatch.setattr(engine, "draw", advance_then_interrupt)
    with pytest.raises(KeyboardInterrupt, match="native sampler advanced"):
        target._sobol_candidate(1)

    assert target.get_state().to_artifact() == before
    assert target._sobol_stream is None
    assert target._sobol_cache == [expected_points[0]]
    assert target._sobol_candidate(1).params_normalized == expected_points[1]


def test_torch_sobol_dtype_persists_across_ambiguous_prefix_and_restore() -> None:
    torch = space_module.torch
    if torch is None:
        pytest.skip("the current profile has no native Torch Sobol backend")

    one_dimensional_space = SearchSpace(bounds=[ParameterBounds(name="x", lower=0.0, upper=1.0)])
    original_dtype = torch.get_default_dtype()
    try:
        torch.set_default_dtype(torch.float32)
        source = RandomSearchStrategy(space=one_dimensional_space, seed=13)
        source_prefix = source._sobol_candidate(0).params_normalized
        checkpoint = StrategyState.from_artifact(source.get_state().to_artifact())
        expected_tail = [source._sobol_candidate(index).params_normalized for index in (1, 2)]
        serialized_sobol = json.loads(checkpoint.to_artifact())["rng_state"]["sobol"]
        assert serialized_sobol["codec_version"] == 2
        assert serialized_sobol["sampler_draw_dtype"] == "torch.float32"

        torch.set_default_dtype(torch.float64)
        ambient_alias = RandomSearchStrategy(space=one_dimensional_space, seed=13)
        assert ambient_alias._sobol_candidate(0).params_normalized == source_prefix

        reader = RandomSearchStrategy(space=one_dimensional_space, seed=999)
        reader.set_state(checkpoint)
        assert reader._sobol_candidate(1).params_normalized == expected_tail[0]
        resumed_checkpoint = StrategyState.from_artifact(reader.get_state().to_artifact())
        assert (
            json.loads(resumed_checkpoint.to_artifact())["rng_state"]["sobol"]["sampler_draw_dtype"]
            == "torch.float32"
        )

        second_reader = RandomSearchStrategy(space=one_dimensional_space, seed=888)
        second_reader.set_state(resumed_checkpoint)
        assert second_reader._sobol_candidate(2).params_normalized == expected_tail[1]

        source64 = RandomSearchStrategy(space=one_dimensional_space, seed=123)
        source64._sobol_candidate(0)
        checkpoint64 = StrategyState.from_artifact(source64.get_state().to_artifact())
        expected_tail64 = [source64._sobol_candidate(index).params_normalized for index in (1, 2)]

        torch.set_default_dtype(torch.float32)
        reader32 = RandomSearchStrategy(space=one_dimensional_space, seed=777)
        reader32.set_state(checkpoint64)
        assert reader32._sobol_candidate(1).params_normalized == expected_tail64[0]
        checkpoint64_continued = StrategyState.from_artifact(reader32.get_state().to_artifact())
        second_reader32 = RandomSearchStrategy(space=one_dimensional_space, seed=555)
        second_reader32.set_state(checkpoint64_continued)
        assert second_reader32._sobol_candidate(2).params_normalized == expected_tail64[1]
    finally:
        torch.set_default_dtype(original_dtype)


def test_ambiguous_legacy_torch_dtype_remains_readable_but_not_extendable() -> None:
    torch = space_module.torch
    if torch is None:
        pytest.skip("the current profile has no native Torch Sobol backend")

    one_dimensional_space = SearchSpace(bounds=[ParameterBounds(name="x", lower=0.0, upper=1.0)])
    original_dtype = torch.get_default_dtype()
    try:
        torch.set_default_dtype(torch.float32)
        source = RandomSearchStrategy(space=one_dimensional_space, seed=13)
        prefix = source._sobol_candidate(0).params_normalized
        payload = json.loads(source.get_state().to_artifact())
        legacy_sobol = payload["rng_state"]["sobol"]
        legacy_sobol["codec_version"] = 1
        legacy_sobol.pop("sampler_draw_dtype")
        legacy = StrategyState.from_artifact(json.dumps(payload, sort_keys=True).encode())

        torch.set_default_dtype(torch.float64)
        restored = RandomSearchStrategy(space=one_dimensional_space, seed=999)
        restored.set_state(legacy)
        assert restored._sobol_stream is None
        assert restored._sobol_draw_dtype is None
        assert restored._sobol_candidate(0).params_normalized == prefix
        with pytest.raises(ValueError, match="historical Torch draw dtype is not established"):
            restored._sobol_candidate(1)

        explicit_absence = StrategyState.from_artifact(restored.get_state().to_artifact())
        explicit_sobol = json.loads(explicit_absence.to_artifact())["rng_state"]["sobol"]
        assert explicit_sobol["codec_version"] == 2
        assert explicit_sobol["sampler_draw_dtype"] is None

        reread = RandomSearchStrategy(space=one_dimensional_space, seed=777)
        reread.set_state(explicit_absence)
        assert reread._sobol_candidate(0).params_normalized == prefix
        with pytest.raises(ValueError, match="historical Torch draw dtype is not established"):
            reread._sobol_candidate(1)
    finally:
        torch.set_default_dtype(original_dtype)


def test_unique_legacy_torch_dtype_is_inferred_and_reemitted() -> None:
    torch = space_module.torch
    if torch is None:
        pytest.skip("the current profile has no native Torch Sobol backend")

    one_dimensional_space = SearchSpace(bounds=[ParameterBounds(name="x", lower=0.0, upper=1.0)])
    original_dtype = torch.get_default_dtype()
    try:
        torch.set_default_dtype(torch.float32)
        source = RandomSearchStrategy(space=one_dimensional_space, seed=123)
        source._sobol_candidate(0)
        checkpoint = json.loads(source.get_state().to_artifact())
        expected_tail = source._sobol_candidate(1).params_normalized
        legacy_sobol = checkpoint["rng_state"]["sobol"]
        legacy_sobol["codec_version"] = 1
        legacy_sobol.pop("sampler_draw_dtype")
        legacy = StrategyState.from_artifact(json.dumps(checkpoint, sort_keys=True).encode())

        torch.set_default_dtype(torch.float64)
        restored = RandomSearchStrategy(space=one_dimensional_space, seed=999)
        restored.set_state(legacy)
        assert restored._sobol_draw_dtype == "torch.float32"
        assert restored._sobol_candidate(1).params_normalized == expected_tail
        current = json.loads(restored.get_state().to_artifact())["rng_state"]["sobol"]
        assert current["codec_version"] == 2
        assert current["sampler_draw_dtype"] == "torch.float32"

        source64 = RandomSearchStrategy(space=one_dimensional_space, seed=123)
        source64._sobol_candidate(0)
        payload64 = json.loads(source64.get_state().to_artifact())
        expected_tail64 = source64._sobol_candidate(1).params_normalized
        legacy_sobol64 = payload64["rng_state"]["sobol"]
        legacy_sobol64["codec_version"] = 1
        legacy_sobol64.pop("sampler_draw_dtype")
        legacy64 = StrategyState.from_artifact(json.dumps(payload64, sort_keys=True).encode())

        torch.set_default_dtype(torch.float32)
        restored64 = RandomSearchStrategy(space=one_dimensional_space, seed=888)
        restored64.set_state(legacy64)
        assert restored64._sobol_draw_dtype == "torch.float64"
        assert restored64._sobol_candidate(1).params_normalized == expected_tail64
    finally:
        torch.set_default_dtype(original_dtype)


def test_legacy_sobol_checkpoint_fails_closed_with_exact_reason(
    simple_space: SearchSpace,
) -> None:
    restored = RandomSearchStrategy(space=simple_space, seed=123)
    legacy = StrategyState(
        strategy_name="RandomSearchStrategy",
        iteration=1,
        # Seeded PRNG state is deterministic fixture data, never a security token.
        rng_state={"python": random.Random(123).getstate()},  # noqa: S311
    )

    restored.set_state(legacy)
    with pytest.raises(ValueError, match="Sobol checkpoint is incompatible"):
        restored._sobol_candidate(0)

    serialized = restored.get_state().to_artifact()
    assert json.loads(serialized)["rng_state"]["sobol"] is None

    reloaded = RandomSearchStrategy(space=simple_space, seed=999)
    reloaded.set_state(StrategyState.from_artifact(serialized))
    with pytest.raises(ValueError, match="Sobol checkpoint is incompatible"):
        reloaded._sobol_candidate(0)

    # A genuinely new, unused strategy still has a compatible empty stream.
    fresh = RandomSearchStrategy(space=simple_space, seed=321)
    fresh_reader = RandomSearchStrategy(space=simple_space, seed=999)
    fresh_reader.set_state(StrategyState.from_artifact(fresh.get_state().to_artifact()))
    assert fresh_reader._sobol_candidate(0).params_normalized is not None


@pytest.mark.parametrize(
    ("corruption", "value", "expected_error"),
    [
        ("cursor", 625, "Python random state cursor is incompatible"),
        ("gauss_nan", float("nan"), "Python random gaussian state must be finite or null"),
        ("gauss_positive_inf", float("inf"), "Python random gaussian state must be finite or null"),
        (
            "gauss_negative_inf",
            float("-inf"),
            "Python random gaussian state must be finite or null",
        ),
        (
            "gauss_unrepresentable_int",
            10**400,
            "Python random gaussian state must be finite or null",
        ),
    ],
)
def test_malformed_python_rng_restore_is_atomic(
    simple_space: SearchSpace,
    corruption: str,
    value: int | float,
    expected_error: str,
) -> None:
    target = RandomSearchStrategy(space=simple_space, seed=999)
    target._iteration = 5
    target._rng.gauss(0.0, 1.0)
    control = RandomSearchStrategy(space=simple_space, seed=999)
    control._iteration = 5
    control._rng.gauss(0.0, 1.0)
    original_artifact = target.get_state().to_artifact()

    source = RandomSearchStrategy(space=simple_space, seed=123)
    payload = json.loads(source.get_state().to_artifact())
    python_state = payload["rng_state"]["python"]
    if corruption == "cursor":
        # 625 is a valid uint32 word but not a valid MT state cursor.  The
        # native setter assigns gauss_next before rejecting this cursor.
        python_state["state"][-1] = value
        python_state["gauss_next"] = 777.0
    else:
        python_state["gauss_next"] = value
    payload["iteration"] = 99
    payload["metadata"]["seed"] = 1234
    payload["rng_state"]["sobol"]["seed"] = 1234
    malformed = StrategyState.from_artifact(json.dumps(payload, sort_keys=True).encode("utf-8"))

    with pytest.raises(ValueError, match=expected_error):
        target.set_state(malformed)

    assert target.get_state().to_artifact() == original_artifact
    assert target._rng.random() == control._rng.random()
    assert target._rng.gauss(0.0, 1.0) == control._rng.gauss(0.0, 1.0)


def test_sobol_checkpoint_rejects_same_dimension_space_change(
    simple_space: SearchSpace,
) -> None:
    strategy = RandomSearchStrategy(space=simple_space, seed=123)
    strategy._sobol_candidate(1)
    state = strategy.get_state()
    different_space = SearchSpace(bounds=[ParameterBounds(name="x", lower=-10.0, upper=10.0)])

    restored = RandomSearchStrategy(space=different_space, seed=999)
    with pytest.raises(ValueError, match="search space changed"):
        restored.set_state(StrategyState.from_artifact(state.to_artifact()))


def test_sobol_checkpoint_rejects_cursor_cache_mismatch(
    simple_space: SearchSpace,
) -> None:
    strategy = RandomSearchStrategy(space=simple_space, seed=123)
    strategy._sobol_candidate(1)
    state = strategy.get_state()
    state.rng_state["sobol"]["cursor"] += 1

    restored = RandomSearchStrategy(space=simple_space, seed=999)
    with pytest.raises(ValueError, match="cursor/cache mismatch"):
        restored.set_state(StrategyState.from_artifact(state.to_artifact()))


def test_sobol_checkpoint_rejects_saved_prefix_divergence(
    simple_space: SearchSpace,
) -> None:
    strategy = RandomSearchStrategy(space=simple_space, seed=123)
    strategy._sobol_candidate(2)
    state = strategy.get_state()
    original = state.rng_state["sobol"]["cache"][1][0]
    state.rng_state["sobol"]["cache"][1][0] = 0.0 if original != 0.0 else 1.0

    restored = RandomSearchStrategy(space=simple_space, seed=999)
    with pytest.raises(ValueError, match="cached prefix diverges"):
        restored.set_state(StrategyState.from_artifact(state.to_artifact()))


def test_sobol_checkpoint_rejects_unknown_sampler_version(
    simple_space: SearchSpace,
) -> None:
    strategy = RandomSearchStrategy(space=simple_space, seed=123)
    strategy._sobol_candidate(0)
    state = strategy.get_state()
    state.rng_state["sobol"]["sampler_version"] = "unknown"

    restored = RandomSearchStrategy(space=simple_space, seed=999)
    with pytest.raises(ValueError, match="sampler version is missing or unknown"):
        restored.set_state(StrategyState.from_artifact(state.to_artifact()))


def test_checkpoint_rejects_missing_python_rng_without_mutating_iteration(
    simple_space: SearchSpace,
) -> None:
    restored = RandomSearchStrategy(space=simple_space, seed=999)
    legacy = StrategyState(
        strategy_name="RandomSearchStrategy",
        iteration=99,
        rng_state={},
    )

    with pytest.raises(ValueError, match="Python random state is missing"):
        restored.set_state(legacy)
    assert restored._iteration == 0


def test_checkpoint_rejects_foreign_strategy_before_mutating_state(
    simple_space: SearchSpace,
) -> None:
    restored = RandomSearchStrategy(space=simple_space, seed=999)
    foreign = StrategyState(
        strategy_name="GridSearchStrategy",
        iteration=99,
        # Seeded PRNG state is deterministic fixture data, never a security token.
        rng_state={"python": random.Random(123).getstate()},  # noqa: S311
    )

    with pytest.raises(ValueError, match="strategy identity changed"):
        restored.set_state(foreign)
    assert restored._iteration == 0


def test_scalar_codec_path_encode_decode() -> None:
    codec = ScalarParameterCodec(
        parameter_paths={
            "tax_rate": "semantic.interventions.0.parameters.tax_rate",
            "capex": "semantic.interventions.0.parameters.capex",
        }
    )
    candidate = {
        "semantic": {
            "interventions": [
                {"parameters": {"tax_rate": 0.18, "capex": 120.0}},
            ]
        }
    }
    encoded = codec.encode(candidate)
    assert encoded["tax_rate"] == 0.18
    assert encoded["capex"] == 120.0

    decoded = codec.decode(encoded)
    params = decoded["semantic"]["interventions"][0]["parameters"]
    assert params["tax_rate"] == 0.18
    assert params["capex"] == 120.0


def test_categorical_requires_categories() -> None:
    try:
        ParameterBounds(name="kind", dtype=ParameterType.CATEGORICAL)
    except ValueError as exc:
        assert "requires at least two categories" in str(exc)
    else:
        raise AssertionError("Expected ValueError for categorical without categories")
