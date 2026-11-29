from __future__ import annotations

import hashlib
import json
import math
import random
import sys
from decimal import ROUND_UP, Inexact, localcontext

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


def test_integer_normalization_preserves_high_offset_coordinates_exactly() -> None:
    lower = 2**53
    values = [lower + offset for offset in range(5)]
    space = SearchSpace(
        bounds=[
            ParameterBounds(
                name="n0",
                lower=lower,
                upper=lower + 4,
                dtype=ParameterType.INTEGER,
            )
        ]
    )

    normalized = [space.normalize_execution({"n0": value}) for value in values]
    assert normalized == [(0.0,), (0.25,), (0.5,), (0.75,), (1.0,)]
    assert [space.denormalize(vector)["n0"] for vector in normalized] == values
    assert space.denormalize((0.25,)) == {"n0": lower + 1}


def test_integer_normalization_refuses_spans_not_distinguishable_in_float64() -> None:
    upper = 2**53 + 1
    space = SearchSpace(
        bounds=[ParameterBounds(name="n0", lower=0, upper=upper, dtype=ParameterType.INTEGER)]
    )

    with pytest.raises(ValueError, match="exceeds the exact float64 normalized span"):
        space.normalize_execution({"n0": 1})
    with pytest.raises(ValueError, match="exceeds the exact float64 normalized span"):
        space.normalize({"n0": 1})
    with pytest.raises(ValueError, match="exceeds the exact float64 normalized span"):
        space.denormalize((0.5,))


def test_integer_denormalization_stays_inside_fractional_declared_bounds() -> None:
    space = SearchSpace(
        bounds=[
            ParameterBounds(name="n0", lower=0.5, upper=3.5, dtype=ParameterType.INTEGER)
        ]
    )

    assert space.denormalize((0.0,)) == {"n0": 1}
    assert space.denormalize((1.0,)) == {"n0": 3}


@pytest.mark.parametrize("value", [1, 1.0, "1"])
def test_permissive_integer_normalization_rejects_wide_domain_before_coercion(
    value: object,
) -> None:
    space = SearchSpace(
        bounds=[
            ParameterBounds(
                name="n0",
                lower=0,
                upper=2**53 + 1,
                dtype=ParameterType.INTEGER,
            )
        ]
    )

    with pytest.raises(ValueError, match="exceeds the exact float64 normalized span"):
        space.normalize({"n0": value})


def test_log_integer_normalization_and_inverse_preserve_high_offset_values() -> None:
    lower = 2**53
    values = [lower + offset for offset in range(5)]
    space = SearchSpace(
        bounds=[
            ParameterBounds(
                name="n0",
                lower=lower,
                upper=lower + 4,
                dtype=ParameterType.INTEGER,
                log_scale=True,
            )
        ]
    )

    normalized = [space.normalize_execution({"n0": value}) for value in values]
    assert normalized[0] == (0.0,)
    assert normalized[-1] == (1.0,)
    assert [item[0] for item in normalized] == sorted(item[0] for item in normalized)
    assert len({item[0] for item in normalized}) == len(values)
    assert [space.denormalize(vector)["n0"] for vector in normalized] == values
    assert space.denormalize((0.25,)) == {"n0": lower + 1}
    assert space.denormalize((0.5,)) == {"n0": lower + 2}
    assert space.denormalize((0.75,)) == {"n0": lower + 3}


@pytest.mark.parametrize(
    ("lower", "upper", "value"),
    [
        (6_666_666_666_666_667, 10_000_000_000_000_000, 8_716_859_663_933_550),
        (12_009_599_006_321_323, 18_014_398_509_481_984, 18_014_398_509_481_983),
    ],
)
def test_log_integer_lattice_roundtrips_represented_coordinates(
    lower: int,
    upper: int,
    value: int,
) -> None:
    space = SearchSpace(
        bounds=[
            ParameterBounds(
                name="n0",
                lower=lower,
                upper=upper,
                dtype=ParameterType.INTEGER,
                log_scale=True,
            )
        ]
    )

    normalized = space.normalize_execution({"n0": value})
    assert normalized[0] < 1.0
    assert space.denormalize(normalized) == {"n0": value}


def test_log_integer_coordinates_ignore_ambient_decimal_context() -> None:
    lower = 6_666_666_666_666_667
    value = 8_716_859_663_933_550
    space = SearchSpace(
        bounds=[
            ParameterBounds(
                name="n0",
                lower=lower,
                upper=10_000_000_000_000_000,
                dtype=ParameterType.INTEGER,
                log_scale=True,
            )
        ]
    )
    expected = space.normalize_execution({"n0": value})
    expected_inverse = space.denormalize(expected)
    space_module._smallest_log_integer_gap.cache_clear()
    space_module._log_integer_requires_decimal.cache_clear()

    with localcontext() as context:
        context.prec = 7
        context.rounding = ROUND_UP
        context.traps[Inexact] = True
        actual = space.normalize_execution({"n0": value})
        actual_inverse = space.denormalize(actual)

    assert actual == expected
    assert actual_inverse == expected_inverse == {"n0": value}


def test_linear_integer_legacy_finite_coercions_keep_exact_denominator() -> None:
    lower = 2**53
    space = SearchSpace(
        bounds=[
            ParameterBounds(
                name="n0",
                lower=lower,
                upper=lower + 1,
                dtype=ParameterType.INTEGER,
            )
        ]
    )

    assert space.normalize_execution({"n0": lower}) == (0.0,)
    assert space.normalize_execution({"n0": lower + 1}) == (1.0,)
    assert space.normalize({"n0": float(lower)}) == (0.0,)
    assert space.normalize({"n0": str(lower)}) == (0.0,)


def test_explicit_integer_bounds_preserve_high_offset_values() -> None:
    lower = 2**53
    first = ParameterBounds.explicit(
        name="n0",
        lower=lower,
        upper=lower + 4,
        dtype=ParameterType.INTEGER,
    )
    adjacent = ParameterBounds.explicit(
        name="n0",
        lower=lower + 1,
        upper=lower + 4,
        dtype=ParameterType.INTEGER,
    )
    first_space = SearchSpace(bounds=[first])
    adjacent_space = SearchSpace(bounds=[adjacent])
    float_carrier_space = SearchSpace(
        bounds=[
            ParameterBounds(
                name="n0",
                lower=float(lower),
                upper=float(lower + 4),
                dtype=ParameterType.INTEGER,
            )
        ]
    )

    assert first.lower == lower and type(first.lower) is int
    assert adjacent.lower == lower + 1 and type(adjacent.lower) is int
    assert first_space.sobol_space_fingerprint() == float_carrier_space.sobol_space_fingerprint()
    assert first_space.sobol_space_fingerprint() != adjacent_space.sobol_space_fingerprint()
    assert adjacent_space.normalize_execution({"n0": lower + 1}) == (0.0,)


def test_tiny_relative_log_integer_lattice_keeps_all_exact_steps() -> None:
    lower = 10**324
    values = [lower + offset for offset in range(5)]
    space = SearchSpace(
        bounds=[
            ParameterBounds(
                name="n0",
                lower=lower,
                upper=lower + 4,
                dtype=ParameterType.INTEGER,
                log_scale=True,
            )
        ]
    )

    normalized = [space.normalize_execution({"n0": value}) for value in values]
    assert normalized == [(0.0,), (0.25,), (0.5,), (0.75,), (1.0,)]
    assert [space.denormalize(vector)["n0"] for vector in normalized] == values


def test_permissive_tiny_log_integer_inputs_classify_float_before_clamping() -> None:
    lower = 10**324
    space = SearchSpace(
        bounds=[
            ParameterBounds(
                name="n0",
                lower=lower,
                upper=lower + 4,
                dtype=ParameterType.INTEGER,
                log_scale=True,
            )
        ]
    )

    assert space.normalize({"n0": 1.0}) == (0.0,)
    assert space.normalize({"n0": "1"}) == (0.0,)
    assert space.normalize({"n0": float("inf")}) == (1.0,)
    assert space.normalize({"n0": float("-inf")}) == (0.0,)
    assert math.isnan(space.normalize({"n0": float("nan")})[0])


def test_sobol_fingerprint_versions_integer_coordinate_mapping() -> None:
    spaces = [
        SearchSpace(
            bounds=[ParameterBounds(name="n0", lower=0, upper=4, dtype=ParameterType.INTEGER)]
        ),
        SearchSpace(
            bounds=[
                ParameterBounds.explicit(
                    name="n0",
                    lower=0,
                    upper=4,
                    dtype=ParameterType.INTEGER,
                )
            ]
        ),
    ]
    historical_signature = (("n0", 0.0, 4.0, "integer", False, "None"),)
    historical_fingerprint = hashlib.sha256(
        repr(historical_signature).encode("utf-8")
    ).hexdigest()

    assert spaces[0].sobol_space_fingerprint() == spaces[1].sobol_space_fingerprint()
    assert all(space.sobol_space_fingerprint() != historical_fingerprint for space in spaces)

    continuous = SearchSpace(bounds=[ParameterBounds(name="n0", lower=0, upper=4)])
    continuous_signature = (("n0", 0.0, 4.0, "continuous", False, "None"),)
    continuous_fingerprint = hashlib.sha256(
        repr(continuous_signature).encode("utf-8")
    ).hexdigest()
    assert continuous.sobol_space_fingerprint() == continuous_fingerprint

    categorical = SearchSpace(
        bounds=[
            ParameterBounds(
                name="mode",
                dtype=ParameterType.CATEGORICAL,
                categories=("A", "B"),
            )
        ]
    )
    categorical_signature = (("mode", 0.0, 1.0, "categorical", False, "('A', 'B')"),)
    categorical_fingerprint = hashlib.sha256(
        repr(categorical_signature).encode("utf-8")
    ).hexdigest()
    assert categorical.sobol_space_fingerprint() == categorical_fingerprint


@pytest.mark.parametrize(
    ("lower", "upper", "log_scale", "coordinate", "historical_action", "current_action"),
    [
        (0, 10, False, 0.35, 4, 3),
        (1, 3, True, 0.36907024642854247, 2, 1),
    ],
)
def test_legacy_integer_checkpoint_is_readable_but_not_resumable(
    lower: int,
    upper: int,
    log_scale: bool,
    coordinate: float,
    historical_action: int,
    current_action: int,
) -> None:
    space = SearchSpace(
        bounds=[
            ParameterBounds(
                name="n0",
                lower=lower,
                upper=upper,
                dtype=ParameterType.INTEGER,
                log_scale=log_scale,
            )
        ]
    )
    assert space.denormalize((coordinate,)) == {"n0": current_action}

    if log_scale:
        old_value = math.exp(
            math.log(lower) + coordinate * (math.log(upper) - math.log(lower))
        )
    else:
        old_value = float(lower) + coordinate * (float(upper) - float(lower))
    assert round(old_value) == historical_action

    legacy_signature = (
        (
            "n0",
            float(lower),
            float(upper),
            ParameterType.INTEGER.value,
            log_scale,
            "None",
        ),
    )
    legacy_fingerprint = hashlib.sha256(repr(legacy_signature).encode("utf-8")).hexdigest()
    assert space.sobol_space_fingerprint() != legacy_fingerprint

    source = RandomSearchStrategy(space=space, seed=13)
    source._sobol_candidate(0)
    current = source.get_state()
    legacy_checkpoint = StrategyState(
        strategy_name=current.strategy_name,
        iteration=current.iteration,
        rng_state=current.rng_state,
        model_state=current.model_state,
        metadata={**current.metadata, "space": legacy_fingerprint},
    )
    readable_legacy = StrategyState.from_artifact(legacy_checkpoint.to_artifact())
    assert readable_legacy.to_artifact() == legacy_checkpoint.to_artifact()

    target = RandomSearchStrategy(space=space, seed=13)
    before = target.get_state().to_artifact()
    with pytest.raises(ValueError, match="search space changed"):
        target.set_state(readable_legacy)
    assert target.get_state().to_artifact() == before


def test_current_integer_checkpoint_restores_matching_quantization_version() -> None:
    space = SearchSpace(
        bounds=[
            ParameterBounds(
                name="n0",
                lower=0,
                upper=10,
                dtype=ParameterType.INTEGER,
            )
        ]
    )
    source = RandomSearchStrategy(space=space, seed=13)
    source._sobol_candidate(0)
    checkpoint = StrategyState.from_artifact(source.get_state().to_artifact())
    expected = source._sobol_candidate(1).params_normalized

    restored = RandomSearchStrategy(space=space, seed=13)
    restored.set_state(checkpoint)
    assert restored._sobol_candidate(1).params_normalized == expected


def test_sobol_checkpoint_rejects_aliased_high_offset_integer_space() -> None:
    lower = 2**53
    source_space = SearchSpace(
        bounds=[
            ParameterBounds(
                name="n0",
                lower=lower,
                upper=lower + 4,
                dtype=ParameterType.INTEGER,
            )
        ]
    )
    target_space = SearchSpace(
        bounds=[
            ParameterBounds(
                name="n0",
                lower=lower + 1,
                upper=lower + 4,
                dtype=ParameterType.INTEGER,
            )
        ]
    )
    source = RandomSearchStrategy(space=source_space, seed=13)
    source._sobol_candidate(0)
    checkpoint = StrategyState.from_artifact(source.get_state().to_artifact())
    target = RandomSearchStrategy(space=target_space, seed=13)

    assert source_space.sobol_space_fingerprint() != target_space.sobol_space_fingerprint()
    with pytest.raises(ValueError, match="search space changed"):
        target.set_state(checkpoint)


def test_sobol_checkpoint_refuses_ambiguous_legacy_high_offset_fingerprint() -> None:
    lower = 2**53
    space = SearchSpace(
        bounds=[
            ParameterBounds(
                name="n0",
                lower=lower,
                upper=lower + 4,
                dtype=ParameterType.INTEGER,
            )
        ]
    )
    source = RandomSearchStrategy(space=space, seed=13)
    source._sobol_candidate(0)
    legacy_signature = (
        ("n0", float(lower), float(lower + 4), "integer", False, "None"),
    )
    legacy_fingerprint = hashlib.sha256(repr(legacy_signature).encode("utf-8")).hexdigest()
    current = source.get_state()
    checkpoint = StrategyState(
        strategy_name=current.strategy_name,
        iteration=current.iteration,
        rng_state=current.rng_state,
        model_state=current.model_state,
        metadata={**current.metadata, "space": legacy_fingerprint},
    )

    target = RandomSearchStrategy(space=space, seed=13)
    with pytest.raises(ValueError, match="search space changed"):
        target.set_state(checkpoint)


def test_log_integer_uses_feasible_values_inside_fractional_bounds() -> None:
    space = SearchSpace(
        bounds=[
            ParameterBounds(
                name="n0",
                lower=0.5,
                upper=3.5,
                dtype=ParameterType.INTEGER,
                log_scale=True,
            )
        ]
    )

    assert space.normalize_execution({"n0": 1}) == (0.0,)
    assert space.normalize_execution({"n0": 3}) == (1.0,)
    assert space.denormalize((0.0,)) == {"n0": 1}
    assert space.denormalize((0.5,)) == {"n0": 2}
    assert space.denormalize((1.0,)) == {"n0": 3}
    with pytest.raises(ValueError, match="outside its bounds"):
        space.normalize_execution({"n0": 4})


@pytest.mark.parametrize("log_scale", [False, True])
def test_fractional_integer_bounds_version_changed_checkpoint_coordinates(
    log_scale: bool,
) -> None:
    space = SearchSpace(
        bounds=[
            ParameterBounds(
                name="n0",
                lower=0.5,
                upper=3.5,
                dtype=ParameterType.INTEGER,
                log_scale=log_scale,
            )
        ]
    )
    historical_signature = (
        ("n0", 0.5, 3.5, "integer", log_scale, "None"),
    )
    historical_fingerprint = hashlib.sha256(
        repr(historical_signature).encode("utf-8")
    ).hexdigest()

    assert space.sobol_space_fingerprint() != historical_fingerprint

    source = RandomSearchStrategy(space=space, seed=13)
    source._sobol_candidate(0)
    current = source.get_state()
    legacy_checkpoint = StrategyState(
        strategy_name=current.strategy_name,
        iteration=current.iteration,
        rng_state=current.rng_state,
        model_state=current.model_state,
        metadata={**current.metadata, "space": historical_fingerprint},
    )
    target = RandomSearchStrategy(space=space, seed=13)
    with pytest.raises(ValueError, match="search space changed"):
        target.set_state(legacy_checkpoint)


def test_log_integer_single_feasible_value_has_stable_coordinates() -> None:
    space = SearchSpace(
        bounds=[
            ParameterBounds(
                name="n0",
                lower=0.5,
                upper=1.5,
                dtype=ParameterType.INTEGER,
                log_scale=True,
            )
        ]
    )

    assert space.normalize_execution({"n0": 1}) == (0.0,)
    assert space.denormalize((0.0,)) == {"n0": 1}
    assert space.denormalize((0.5,)) == {"n0": 1}
    assert space.denormalize((1.0,)) == {"n0": 1}


def test_log_integer_refuses_ranges_with_colliding_float64_coordinates() -> None:
    space = SearchSpace(
        bounds=[
            ParameterBounds(
                name="n0",
                lower=1,
                upper=10**18,
                dtype=ParameterType.INTEGER,
                log_scale=True,
            )
        ]
    )

    with pytest.raises(ValueError, match="cannot retain distinct selectable values"):
        space.normalize_execution({"n0": 10})
    with pytest.raises(ValueError, match="cannot retain distinct selectable values"):
        space.normalize({"n0": 10})
    with pytest.raises(ValueError, match="cannot retain distinct selectable values"):
        space.denormalize((0.5,))


def test_ordinary_log_integer_coordinates_remain_supported() -> None:
    space = SearchSpace(
        bounds=[
            ParameterBounds(
                name="n0",
                lower=1,
                upper=100,
                dtype=ParameterType.INTEGER,
                log_scale=True,
            )
        ]
    )

    assert space.normalize_execution({"n0": 1}) == (0.0,)
    assert space.normalize_execution({"n0": 10}) == pytest.approx((0.5,))
    assert space.normalize_execution({"n0": 100}) == (1.0,)
    assert space.denormalize((0.5,)) == {"n0": 10}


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
