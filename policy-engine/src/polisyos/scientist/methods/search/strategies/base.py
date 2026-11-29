"""Base protocols and helpers for search strategies."""

from __future__ import annotations

import math
import random
from abc import ABC, abstractmethod
from collections.abc import Mapping
from typing import Any, Protocol, runtime_checkable

from polisyos.scientist.methods.search.strategies.space import SearchSpace
from polisyos.scientist.methods.search.strategies.types import (
    Evaluation,
    PolicyCandidate,
    StrategyState,
)

_PYTHON_RANDOM_CODEC = "python_random"
_PYTHON_RANDOM_CODEC_VERSION = 1
_PYTHON_RANDOM_STATE_VERSION = random.Random().getstate()[0]
_PYTHON_RANDOM_STATE_LENGTH = len(random.Random().getstate()[1])
_SOBOL_CODEC = "sobol_prefix"
_SOBOL_LEGACY_CODEC_VERSION = 1
_SOBOL_CODEC_VERSION = 2
_SOBOL_ALGORITHM = "scrambled_sobol"
_SOBOL_ALGORITHM_VERSION = 1
_SOBOL_SAMPLER_IDENTITIES = {
    "torch.quasirandom.SobolEngine",
    "scipy.stats.qmc.Sobol",
    "python.random.Random",
}
_SOBOL_FALLBACK_IDENTITY = "python.random.Random"


@runtime_checkable
class SearchStrategy(Protocol):
    """Protocol for strategy implementations."""

    def suggest(
        self,
        evaluations: list[Evaluation],
        pending: list[PolicyCandidate] | None = None,
    ) -> PolicyCandidate:
        """Suggest one candidate."""

    def suggest_batch(
        self,
        evaluations: list[Evaluation],
        batch_size: int,
    ) -> list[PolicyCandidate]:
        """Suggest a batch of candidates for parallel evaluation."""

    def update(self, evaluation: Evaluation) -> None:
        """Update strategy state after receiving a finished evaluation."""

    def get_state(self) -> StrategyState:
        """Serialize strategy state for checkpointing."""

    def set_state(self, state: StrategyState) -> None:
        """Restore strategy state from checkpoint."""


class BaseSearchStrategy(ABC):
    """Common functionality for concrete strategies."""

    def __init__(self, space: SearchSpace, seed: int = 42):
        self._space = space
        self._seed = seed
        self._rng = random.Random(seed)
        self._iteration = 0
        self._sobol_cache: list[tuple[float, ...]] = []
        self._sobol_seed = seed
        self._sobol_cursor = 0
        self._sobol_sampler_identity: str | None = None
        self._sobol_sampler_version: str | None = None
        self._sobol_checkpoint_compatible = True
        self._sobol_stream: Any | None = None
        self._sobol_draw_dtype: str | None = None

    @abstractmethod
    def suggest(
        self,
        evaluations: list[Evaluation],
        pending: list[PolicyCandidate] | None = None,
    ) -> PolicyCandidate:
        """Suggest one candidate."""

    def suggest_batch(
        self,
        evaluations: list[Evaluation],
        batch_size: int,
    ) -> list[PolicyCandidate]:
        candidates: list[PolicyCandidate] = []
        for _ in range(batch_size):
            candidates.append(self.suggest(evaluations, pending=candidates))
        return candidates

    def warm_start(self, evaluations: list[Evaluation]) -> None:
        """Pre-seed the strategy with historical evaluations (default: no-op).

        Subclasses override to incorporate warm-start data into their model.
        """

    def update(self, evaluation: Evaluation) -> None:
        del evaluation

    def get_state(self) -> StrategyState:
        return StrategyState(
            strategy_name=self.__class__.__name__,
            iteration=self._iteration,
            rng_state={
                "python": _encode_python_random_state(self._rng.getstate()),
                "sobol": self._sobol_state(),
            },
            metadata={
                "seed": self._seed,
                "space": self._space.sobol_space_fingerprint(),
            },
        )

    def set_state(self, state: StrategyState) -> None:
        if state.strategy_name != self.__class__.__name__:
            raise ValueError("Strategy checkpoint is incompatible: strategy identity changed")
        if isinstance(state.iteration, bool) or not isinstance(state.iteration, int):
            raise ValueError("Strategy iteration must be an integer")
        if not isinstance(state.rng_state, Mapping):
            raise ValueError("Strategy RNG state must be an object")
        if not isinstance(state.metadata, Mapping):
            raise ValueError("Strategy checkpoint metadata must be an object")
        checkpoint_space = state.metadata.get("space")
        if checkpoint_space is not None and checkpoint_space != (
            self._space.sobol_space_fingerprint()
        ):
            raise ValueError("Strategy checkpoint is incompatible: search space changed")
        checkpoint_seed = state.metadata.get("seed")
        if checkpoint_seed is not None and (
            isinstance(checkpoint_seed, bool) or not isinstance(checkpoint_seed, int)
        ):
            raise ValueError("Strategy checkpoint seed must be an integer")

        rng_state = state.rng_state.get("python")
        if rng_state is None:
            raise ValueError("Python random state is missing")
        decoded_python = _decode_python_random_state(rng_state)

        sobol_state = state.rng_state.get("sobol")
        if sobol_state is None:
            decoded_sobol = None
        else:
            decoded_sobol = self._validated_sobol_state(sobol_state)
        if (
            checkpoint_seed is not None
            and decoded_sobol is not None
            and decoded_sobol[0] != checkpoint_seed
        ):
            raise ValueError("Strategy checkpoint is incompatible: seed metadata changed")

        # Stage the live sampler and validate its exact saved prefix before
        # changing strategy state. The returned stream is already advanced to
        # the cursor, so continuation draws only the missing tail.
        staged_sobol_stream: Any | None = None
        staged_sobol_draw_dtype: str | None = None
        if decoded_sobol is not None and decoded_sobol[2]:
            (
                seed,
                cursor,
                cache,
                sampler_identity,
                sampler_version,
                sampler_draw_dtype,
                codec_version,
            ) = decoded_sobol
            assert sampler_identity is not None
            assert sampler_version is not None
            if not (
                sampler_identity == "torch.quasirandom.SobolEngine"
                and sampler_draw_dtype is None
                and codec_version == _SOBOL_CODEC_VERSION
            ):
                restored_sampler = self._space.restore_sobol_sampler(
                    seed=seed,
                    expected_identity=sampler_identity,
                    expected_version=sampler_version,
                    expected_prefix=cache,
                    expected_draw_dtype_name=sampler_draw_dtype,
                    infer_legacy_draw_dtype=(
                        sampler_identity == "torch.quasirandom.SobolEngine"
                        and codec_version == _SOBOL_LEGACY_CODEC_VERSION
                    ),
                )
                staged_sobol_stream = restored_sampler.sampler
                staged_sobol_draw_dtype = restored_sampler.draw_dtype_name

        # Stage the native state on an isolated RNG.  Random.setstate may
        # update its Gaussian cache before rejecting a malformed MT cursor, so
        # applying an unvalidated tuple to the live RNG can partially restore
        # the strategy even when this method raises.
        staged_rng = random.Random(0)
        try:
            staged_rng.setstate(decoded_python)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("Python random state is incompatible") from exc

        # No validation below this point can fail.  Swap the staged RNG only
        # after every persisted field and sampler identity has been checked.
        self._rng = staged_rng
        if checkpoint_seed is not None:
            self._seed = checkpoint_seed
        self._iteration = state.iteration
        if decoded_sobol is None:
            self._sobol_checkpoint_compatible = False
            self._sobol_cache = []
            self._sobol_cursor = 0
            self._sobol_sampler_identity = None
            self._sobol_sampler_version = None
            self._sobol_stream = None
            self._sobol_draw_dtype = None
        else:
            (
                seed,
                cursor,
                cache,
                sampler_identity,
                sampler_version,
                _,
                _,
            ) = decoded_sobol
            self._sobol_seed = seed
            self._sobol_cursor = cursor
            self._sobol_cache = cache
            self._sobol_sampler_identity = sampler_identity
            self._sobol_sampler_version = sampler_version
            self._sobol_checkpoint_compatible = True
            self._sobol_stream = staged_sobol_stream
            self._sobol_draw_dtype = staged_sobol_draw_dtype

    def _random_candidate(self, source: str = "random") -> PolicyCandidate:
        vector = tuple(self._rng.random() for _ in range(self._space.dim))
        return PolicyCandidate(
            params=self._space.denormalize(vector),
            params_normalized=vector,
            source_strategy=source,
        )

    def _sobol_candidate(self, index: int, source: str = "sobol_init") -> PolicyCandidate:
        if index < 0:
            raise ValueError(f"Sobol index must be non-negative, got {index}")
        if not self._sobol_checkpoint_compatible:
            raise ValueError("Sobol checkpoint is incompatible: versioned sampler state is missing")
        cache_size = len(self._sobol_cache)
        if index >= cache_size:
            missing_count = index + 1 - cache_size
            if self._sobol_stream is None and self._sobol_sampler_identity is None:
                stream, generated = self._space.start_sobol_sampler(
                    seed=self._sobol_seed,
                    n_samples=missing_count,
                )
            else:
                if self._sobol_stream is None:
                    assert self._sobol_sampler_identity is not None
                    assert self._sobol_sampler_version is not None
                    if (
                        self._sobol_sampler_identity == "torch.quasirandom.SobolEngine"
                        and self._sobol_draw_dtype is None
                    ):
                        raise ValueError(
                            "Sobol checkpoint is incompatible: historical Torch draw dtype "
                            "is not established"
                        )
                    restored_sampler = self._space.restore_sobol_sampler(
                        seed=self._sobol_seed,
                        expected_identity=self._sobol_sampler_identity,
                        expected_version=self._sobol_sampler_version,
                        expected_prefix=self._sobol_cache,
                        expected_draw_dtype_name=self._sobol_draw_dtype,
                    )
                    self._sobol_stream = restored_sampler.sampler
                    self._sobol_draw_dtype = restored_sampler.draw_dtype_name
                    if self._sobol_stream is None:
                        raise ValueError("Sobol checkpoint is incompatible: sampler unavailable")
                stream = self._sobol_stream
                try:
                    generated = stream.draw(missing_count)
                except BaseException:
                    # A failed native draw may have advanced its internal
                    # cursor. Recreate only on a later request, pinned to this
                    # identity and validated against the retained prefix.
                    self._sobol_stream = None
                    raise

            try:
                if len(generated) != missing_count:
                    raise ValueError(
                        "Sobol sampler returned an incomplete draw: "
                        f"expected {missing_count}, got {len(generated)}"
                    )
                generated_tail = [tuple(float(value) for value in vector) for vector in generated]
                sampler_identity = stream.identity
                sampler_version = stream.version
                if sampler_identity not in _SOBOL_SAMPLER_IDENTITIES:
                    raise ValueError("Sobol sampler did not report an effective identity")
                if (
                    not isinstance(sampler_version, str)
                    or not sampler_version
                    or sampler_version.lower() == "unknown"
                ):
                    raise ValueError(
                        "Sobol sampler did not report a verified implementation version"
                    )
                if self._sobol_sampler_identity is not None and (
                    sampler_identity != self._sobol_sampler_identity
                    or sampler_version != self._sobol_sampler_version
                ):
                    raise ValueError(
                        "Sobol checkpoint is incompatible: effective sampler identity changed"
                    )
                self._sobol_cache.extend(generated_tail)
            except BaseException:
                self._sobol_stream = None
                raise
            self._sobol_sampler_identity = sampler_identity
            self._sobol_sampler_version = sampler_version
            self._sobol_stream = stream
            self._sobol_draw_dtype = stream.draw_dtype_name
        self._sobol_cursor = max(self._sobol_cursor, index + 1)
        vector = self._sobol_cache[index]
        return PolicyCandidate(
            params=self._space.denormalize(vector),
            params_normalized=vector,
            source_strategy=source,
        )

    def _sobol_state(self) -> dict[str, Any] | None:
        if not self._sobol_checkpoint_compatible:
            # Keep an absent/legacy/incompatible stream absent through every
            # subsequent export.  Emitting the empty initial checkpoint here
            # would falsely claim that its history had been restored.
            return None
        checkpoint_cache = self._sobol_cache
        if len(checkpoint_cache) != self._sobol_cursor:
            raise ValueError("Sobol checkpoint is incompatible: cursor/cache mismatch")
        identity = self._sobol_sampler_identity
        version = self._sobol_sampler_version
        if identity != "torch.quasirandom.SobolEngine" and self._sobol_draw_dtype is not None:
            raise ValueError("Sobol checkpoint is incompatible: dtype without Torch sampler")
        if bool(checkpoint_cache) != (identity is not None):
            raise ValueError("Sobol checkpoint is incompatible: sampler identity/cache mismatch")
        if identity is None:
            if version is not None:
                raise ValueError(
                    "Sobol checkpoint is incompatible: sampler version without identity"
                )
        else:
            if identity not in _SOBOL_SAMPLER_IDENTITIES:
                raise ValueError("Sobol sampler did not report an effective identity")
            if not isinstance(version, str) or not version or version.lower() == "unknown":
                raise ValueError("Sobol sampler did not report a verified implementation version")
        fallback = identity == _SOBOL_FALLBACK_IDENTITY
        return {
            "algorithm": _SOBOL_ALGORITHM,
            "algorithm_version": _SOBOL_ALGORITHM_VERSION,
            "codec": _SOBOL_CODEC,
            "codec_version": _SOBOL_CODEC_VERSION,
            "seed": self._sobol_seed,
            "dimension": self._space.dim,
            "space": self._space.sobol_space_fingerprint(),
            "sampler_identity": identity,
            "sampler_version": version,
            "sampler_draw_dtype": self._sobol_draw_dtype,
            "fallback": fallback,
            "scramble": (None if identity is None else not fallback),
            "cursor": self._sobol_cursor,
            "cache": [list(vector) for vector in checkpoint_cache],
        }

    def _validated_sobol_state(
        self,
        value: Any,
    ) -> tuple[int, int, list[tuple[float, ...]], str | None, str | None, str | None, int]:
        if not isinstance(value, Mapping):
            raise ValueError("Sobol checkpoint is incompatible: state must be an object")
        common_keys = {
            "algorithm",
            "algorithm_version",
            "cache",
            "codec",
            "codec_version",
            "cursor",
            "dimension",
            "fallback",
            "sampler_identity",
            "sampler_version",
            "seed",
            "scramble",
            "space",
        }
        codec_version = value.get("codec_version")
        if isinstance(codec_version, bool) or not isinstance(codec_version, int):
            raise ValueError("Sobol checkpoint is incompatible: unsupported codec version")
        if codec_version == _SOBOL_LEGACY_CODEC_VERSION:
            expected_keys = common_keys
        elif codec_version == _SOBOL_CODEC_VERSION:
            expected_keys = common_keys | {"sampler_draw_dtype"}
        else:
            raise ValueError("Sobol checkpoint is incompatible: unsupported codec version")
        if set(value) != expected_keys:
            raise ValueError("Sobol checkpoint is incompatible: state fields changed")
        if value.get("codec") != _SOBOL_CODEC:
            raise ValueError("Sobol checkpoint is incompatible: unknown codec")
        if value.get("algorithm") != _SOBOL_ALGORITHM:
            raise ValueError("Sobol checkpoint is incompatible: unknown algorithm")
        if value.get("algorithm_version") != _SOBOL_ALGORITHM_VERSION:
            raise ValueError("Sobol checkpoint is incompatible: unsupported algorithm version")

        seed = value.get("seed")
        if isinstance(seed, bool) or not isinstance(seed, int):
            raise ValueError("Sobol checkpoint is incompatible: seed must be an integer")
        if value.get("dimension") != self._space.dim:
            raise ValueError("Sobol checkpoint is incompatible: search-space dimension changed")
        if value.get("space") != self._space.sobol_space_fingerprint():
            raise ValueError("Sobol checkpoint is incompatible: search space changed")

        sampler_identity = value.get("sampler_identity")
        sampler_version = value.get("sampler_version")
        sampler_draw_dtype = value.get("sampler_draw_dtype")
        supported_draw_dtypes = {"torch.float16", "torch.float32", "torch.float64"}
        if sampler_draw_dtype is not None and not isinstance(sampler_draw_dtype, str):
            raise ValueError("Sobol checkpoint is incompatible: invalid Torch draw dtype")
        if sampler_identity is None:
            if sampler_version is not None:
                raise ValueError(
                    "Sobol checkpoint is incompatible: sampler version without identity"
                )
            if value.get("fallback") is not False or value.get("scramble") is not None:
                raise ValueError("Sobol checkpoint is incompatible: uninitialized sampler metadata")
            if sampler_draw_dtype is not None:
                raise ValueError("Sobol checkpoint is incompatible: dtype without sampler")
        else:
            if (
                not isinstance(sampler_identity, str)
                or sampler_identity not in _SOBOL_SAMPLER_IDENTITIES
            ):
                raise ValueError(
                    "Sobol checkpoint is incompatible: effective sampler identity is missing"
                )
            if (
                not isinstance(sampler_version, str)
                or not sampler_version
                or sampler_version.lower() == "unknown"
            ):
                raise ValueError(
                    "Sobol checkpoint is incompatible: sampler version is missing or unknown"
                )
            expected_fallback = sampler_identity == _SOBOL_FALLBACK_IDENTITY
            if value.get("fallback") is not expected_fallback:
                raise ValueError("Sobol checkpoint is incompatible: fallback mode changed")
            expected_scramble = not expected_fallback
            if value.get("scramble") is not expected_scramble:
                raise ValueError("Sobol checkpoint is incompatible: scramble mode changed")
            if sampler_identity == "torch.quasirandom.SobolEngine":
                if (
                    sampler_draw_dtype is not None
                    and sampler_draw_dtype not in supported_draw_dtypes
                ):
                    raise ValueError(
                        "Sobol checkpoint is incompatible: unsupported Torch draw dtype"
                    )
            elif sampler_draw_dtype is not None:
                raise ValueError("Sobol checkpoint is incompatible: dtype without Torch sampler")

        cursor = value.get("cursor")
        if isinstance(cursor, bool) or not isinstance(cursor, int) or cursor < 0:
            raise ValueError("Sobol checkpoint is incompatible: cursor must be non-negative")
        cache_value = value.get("cache")
        if not isinstance(cache_value, list):
            raise ValueError("Sobol checkpoint is incompatible: cache must be a list")

        cache: list[tuple[float, ...]] = []
        for vector in cache_value:
            if not isinstance(vector, list):
                raise ValueError("Sobol checkpoint is incompatible: cache vector must be a list")
            if len(vector) != self._space.dim:
                raise ValueError("Sobol checkpoint is incompatible: cache dimension changed")
            normalized: list[float] = []
            for coordinate in vector:
                if isinstance(coordinate, bool) or not isinstance(coordinate, (int, float)):
                    raise ValueError(
                        "Sobol checkpoint is incompatible: cache coordinate must be numeric"
                    )
                coordinate_float = float(coordinate)
                if not 0.0 <= coordinate_float <= 1.0:
                    raise ValueError(
                        "Sobol checkpoint is incompatible: cache coordinate out of range"
                    )
                normalized.append(coordinate_float)
            cache.append(tuple(normalized))
        if cursor != len(cache):
            raise ValueError("Sobol checkpoint is incompatible: cursor/cache mismatch")

        if bool(cache) != (sampler_identity is not None):
            raise ValueError("Sobol checkpoint is incompatible: sampler identity/cache mismatch")

        return (
            seed,
            cursor,
            cache,
            sampler_identity,
            sampler_version,
            sampler_draw_dtype,
            codec_version,
        )


def _encode_python_random_state(state: tuple[Any, ...]) -> dict[str, Any]:
    version, internal_state, gauss_next = _validate_python_random_state(state)
    return {
        "codec": _PYTHON_RANDOM_CODEC,
        "codec_version": _PYTHON_RANDOM_CODEC_VERSION,
        "version": version,
        "state": list(internal_state),
        "gauss_next": gauss_next,
    }


def _decode_python_random_state(value: Any) -> tuple[int, tuple[int, ...], float | None]:
    if isinstance(value, tuple):
        return _validate_python_random_state(value)
    if not isinstance(value, Mapping):
        raise ValueError("Python random state codec is missing; expected a versioned state object")
    expected_keys = {"codec", "codec_version", "gauss_next", "state", "version"}
    if set(value) != expected_keys:
        raise ValueError("Python random state codec fields are incompatible")
    if value.get("codec") != _PYTHON_RANDOM_CODEC:
        raise ValueError("Python random state codec is incompatible")
    if value.get("codec_version") != _PYTHON_RANDOM_CODEC_VERSION:
        raise ValueError("Python random state codec version is unsupported")
    version = value.get("version")
    internal_state = value.get("state")
    gauss_next = value.get("gauss_next")
    if isinstance(version, bool) or not isinstance(version, int):
        raise ValueError("Python random state version is missing or invalid")
    if version != _PYTHON_RANDOM_STATE_VERSION:
        raise ValueError(
            "Python random state version "
            f"{version} is unsupported; expected {_PYTHON_RANDOM_STATE_VERSION}"
        )
    if not isinstance(internal_state, list):
        raise ValueError("Python random state vector must be a JSON list")
    decoded = tuple(internal_state)
    if gauss_next is not None and (
        isinstance(gauss_next, bool) or not isinstance(gauss_next, (int, float))
    ):
        raise ValueError("Python random gaussian state must be numeric or null")
    return _validate_python_random_state((version, decoded, gauss_next))


def _validate_python_random_state(state: Any) -> tuple[int, tuple[int, ...], float | None]:
    if not isinstance(state, tuple) or len(state) != 3:
        raise ValueError("Python random state must be a three-item tuple")
    version, internal_state, gauss_next = state
    if isinstance(version, bool) or not isinstance(version, int):
        raise ValueError("Python random state version is missing or invalid")
    if version != _PYTHON_RANDOM_STATE_VERSION:
        raise ValueError(
            "Python random state version "
            f"{version} is unsupported; expected {_PYTHON_RANDOM_STATE_VERSION}"
        )
    if not isinstance(internal_state, tuple) or len(internal_state) != _PYTHON_RANDOM_STATE_LENGTH:
        raise ValueError("Python random state vector has an incompatible shape")
    if any(
        isinstance(item, bool) or not isinstance(item, int) or not 0 <= item < 2**32
        for item in internal_state
    ):
        raise ValueError("Python random state vector contains an invalid value")
    if gauss_next is not None and (
        isinstance(gauss_next, bool) or not isinstance(gauss_next, (int, float))
    ):
        raise ValueError("Python random gaussian state must be numeric or null")
    if gauss_next is not None:
        try:
            gaussian_is_finite = math.isfinite(gauss_next)
        except OverflowError:
            gaussian_is_finite = False
        if not gaussian_is_finite:
            raise ValueError("Python random gaussian state must be finite or null")
    cursor = internal_state[-1]
    if cursor >= len(internal_state):
        raise ValueError("Python random state cursor is incompatible")
    return version, internal_state, gauss_next
