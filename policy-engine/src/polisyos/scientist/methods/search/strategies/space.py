"""Search-space definition and parameter normalization helpers."""

from __future__ import annotations

import hashlib
import math
import platform
import random
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import (
    MAX_EMAX,
    MIN_EMIN,
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    localcontext,
)
from fractions import Fraction
from functools import lru_cache
from typing import Any

from polisyos.scientist.methods.search.strategies._deps import require_torch, torch
from polisyos.scientist.methods.search.strategies.types import (
    NormalizedVector,
    ParameterBounds,
    ParameterType,
)


@dataclass(slots=True)
class _SobolSampler:
    """One live, versioned sampler stream for a search-space seed."""

    identity: str
    version: str
    dimension: int
    engine: Any
    draw_dtype: Any | None = None

    @property
    def draw_dtype_name(self) -> str | None:
        """Return the stable serialized name for native Torch precision."""

        return None if self.draw_dtype is None else str(self.draw_dtype)

    def draw(self, n_samples: int) -> list[NormalizedVector]:
        """Draw the next points from this sampler without rebuilding its prefix."""

        if n_samples <= 0:
            return []
        if self.identity == "torch.quasirandom.SobolEngine":
            if self.draw_dtype is None:
                raise ValueError("Torch Sobol stream has no pinned draw dtype")
            rows = self.engine.draw(n_samples, dtype=self.draw_dtype).tolist()
        elif self.identity == "scipy.stats.qmc.Sobol":
            rows = self.engine.random(n=n_samples).tolist()
        elif self.identity == "python.random.Random":
            rows = [[self.engine.random() for _ in range(self.dimension)] for _ in range(n_samples)]
        else:
            raise ValueError(f"Unknown Sobol sampler identity: {self.identity}")
        vectors = [tuple(float(value) for value in row) for row in rows]
        if len(vectors) != n_samples or any(len(row) != self.dimension for row in vectors):
            raise ValueError("Sobol sampler returned an incomplete or malformed draw")
        return vectors


@dataclass(frozen=True, slots=True)
class _SobolSamplerRestore:
    """A verified restored stream, or an explicit unestablished dtype."""

    sampler: _SobolSampler | None
    draw_dtype_name: str | None


def _normalized_linear_ratio(value: float, lower: float, upper: float) -> float:
    """Normalize a finite linear value without overflowing a wide span."""

    span = upper - lower
    if math.isfinite(span):
        return (value - lower) / span
    scale = max(abs(value), abs(lower), abs(upper))
    if scale == 0.0:
        raise ValueError("Search-space bounds must have a non-zero span")
    scaled_lower = lower / scale
    scaled_upper = upper / scale
    scaled_value = value / scale
    return (scaled_value - scaled_lower) / (scaled_upper - scaled_lower)


_MAX_EXACT_INTEGER_SPAN = 1 << 53
_LOG_INTEGER_FAST_PATH_MIN_GAP = Decimal("1e-8")
_LOG_INTEGER_MIN_GAP = Fraction(1, _MAX_EXACT_INTEGER_SPAN) * Fraction(
    1_000_000_000_001,
    1_000_000_000_000,
)


def _exact_fraction(value: Any) -> Fraction:
    """Return the exact represented value of a finite numeric bound."""

    if type(value) is int:
        return Fraction(value)
    try:
        numeric = float(value)
    except (OverflowError, TypeError, ValueError) as exc:
        raise ValueError("Integer search-space bounds must be finite numbers") from exc
    if not math.isfinite(numeric):
        raise ValueError("Integer search-space bounds must be finite numbers")
    return Fraction.from_float(numeric)


def _feasible_integer_domain(
    bound: ParameterBounds,
) -> tuple[int, int, Fraction, Fraction]:
    """Return the feasible integer endpoints and exact declared bounds."""
    lower = _exact_fraction(bound.lower)
    upper = _exact_fraction(bound.upper)
    if lower >= upper:
        raise ValueError(f"Invalid integer bounds for '{bound.name}'")
    minimum = math.ceil(lower)
    maximum = math.floor(upper)
    if minimum > maximum:
        raise ValueError(f"Integer bounds for '{bound.name}' contain no feasible value")
    return minimum, maximum, lower, upper


def _linear_integer_domain(
    bound: ParameterBounds,
) -> tuple[int, int, Fraction, Fraction]:
    """Return an exactly representable linear integer domain.

    A normalized float cannot distinguish every integer coordinate when the
    declared linear span exceeds 2**53. Refuse that domain instead of silently
    mapping distinct physical values to the same normalized point.
    """

    minimum, maximum, lower, upper = _feasible_integer_domain(bound)
    if upper - lower > _MAX_EXACT_INTEGER_SPAN:
        raise ValueError(
            f"Integer parameter '{bound.name}' exceeds the exact float64 normalized span"
        )
    return minimum, maximum, lower, upper


def _positive_log_ratio(lower: Fraction, upper: Fraction) -> float:
    """Compute ``log(upper / lower)`` without subtracting nearby logarithms."""

    if lower <= 0 or upper < lower:
        raise ValueError("Logarithmic integer coordinates require positive ordered values")
    if upper == lower:
        return 0.0
    relative = (upper - lower) / lower
    try:
        relative_float = float(relative)
    except OverflowError:
        relative_float = math.inf
    if math.isfinite(relative_float):
        return math.log1p(relative_float)
    return (math.log(upper.numerator) - math.log(upper.denominator)) - (
        math.log(lower.numerator) - math.log(lower.denominator)
    )


def _decimal_log_precision(*values: Fraction) -> int:
    """Return enough precision to retain close exact integer ratios."""

    digits = max(
        (
            (abs(component).bit_length() * 30_103) // 100_000 + 1
            for value in values
            for component in (value.numerator, value.denominator)
        ),
        default=1,
    )
    return max(80, digits + 32)


def _integer_decimal_context(precision: int) -> Context:
    """Build a decimal context independent of process-global precision/traps."""

    context = Context(
        prec=precision,
        rounding=ROUND_HALF_EVEN,
        Emin=MIN_EMIN,
        Emax=MAX_EMAX,
        capitals=1,
        clamp=0,
    )
    trapped_signals = {DivisionByZero, InvalidOperation, Overflow}
    for signal in context.traps:
        context.traps[signal] = signal in trapped_signals
    context.clear_flags()
    return context


def _decimal_log_ratio(lower: Fraction, upper: Fraction) -> Decimal:
    """Compute ``log(upper / lower)`` from an exact relative ratio."""

    if lower <= 0 or upper < lower:
        raise ValueError("Logarithmic integer coordinates require positive ordered values")
    if upper == lower:
        return Decimal(0)
    relative = (upper - lower) / lower
    precision = _decimal_log_precision(relative)
    with localcontext(_integer_decimal_context(precision)) as context:
        relative_decimal = Decimal(relative.numerator) / Decimal(relative.denominator)
        if relative_decimal.adjusted() < -precision + 8:
            # log(1 + x) differs from x by less than the active precision here.
            return +relative_decimal
        return (Decimal(1) + relative_decimal).ln()


@lru_cache(maxsize=1024)
def _smallest_log_integer_gap(minimum: int, maximum: int) -> Decimal:
    """Return the smallest exact-lattice log gap before float conversion."""

    span = maximum - minimum
    if span <= 1:
        return Decimal(1)
    precision = _decimal_log_precision(Fraction(minimum), Fraction(maximum))
    with localcontext(_integer_decimal_context(precision)) as context:
        log_span = _decimal_log_ratio(Fraction(minimum), Fraction(maximum))
        smallest_step = _decimal_log_ratio(Fraction(maximum - 1), Fraction(maximum))
        if log_span == 0:
            return +(Decimal(1) / Decimal(span))
        return +(smallest_step / log_span)


@lru_cache(maxsize=1024)
def _log_integer_requires_decimal(minimum: int, maximum: int) -> bool:
    """Select high precision near the float lattice or subnormal relative span."""

    if _smallest_log_integer_gap(minimum, maximum) <= _LOG_INTEGER_FAST_PATH_MIN_GAP:
        return True
    relative_span = Fraction(maximum - minimum, minimum)
    try:
        relative_float = float(relative_span)
    except OverflowError:
        return False
    return relative_float == 0.0 or relative_float < sys.float_info.min


def _log_integer_domain(bound: ParameterBounds) -> tuple[int, int, Fraction, Fraction]:
    """Return a log-integer domain whose selectable coordinates remain distinct.

    The smallest normalized gap occurs at the largest adjacent integer pair.
    Requiring that gap to exceed the largest binary64 spacing on ``[0, 1]``
    proves that rounding cannot collapse two selectable physical values.
    """

    minimum, maximum, lower, upper = _feasible_integer_domain(bound)
    if lower <= 0 or minimum <= 0:
        raise ValueError(f"Logarithmic integer bounds for '{bound.name}' must be positive")
    span = maximum - minimum
    if span <= 1:
        return minimum, maximum, lower, upper

    smallest_gap = _smallest_log_integer_gap(minimum, maximum)
    if Fraction(smallest_gap) <= _LOG_INTEGER_MIN_GAP:
        raise ValueError(
            f"Integer parameter '{bound.name}' cannot retain distinct selectable values "
            "in float64 log coordinates"
        )
    return minimum, maximum, lower, upper


def _normalized_integer_log_coordinate(
    value: Fraction,
    lower: int,
    upper: int,
) -> float:
    """Normalize a log-integer value with stable relative logs and exact ends."""

    if lower == upper or value <= lower:
        return 0.0
    if value >= upper:
        return 1.0

    if _log_integer_requires_decimal(lower, upper):
        precision = _decimal_log_precision(Fraction(lower), Fraction(upper), value)
        with localcontext(_integer_decimal_context(precision)) as context:
            log_span = _decimal_log_ratio(Fraction(lower), Fraction(upper))
            log_value = _decimal_log_ratio(Fraction(lower), value)
            if log_span == 0 or log_value == 0:
                coordinate = (value - lower) / (upper - lower)
                return float(min(max(coordinate, 0), 1))
            coordinate = float(log_value / log_span)
        return float(min(max(coordinate, 0.0), 1.0))

    lower_fraction = Fraction(lower)
    upper_fraction = Fraction(upper)
    value_fraction = value
    log_span = _positive_log_ratio(lower_fraction, upper_fraction)
    log_value = _positive_log_ratio(lower_fraction, value_fraction)
    if log_span == 0.0 or log_value == 0.0:
        # When both relative increments are below binary64's subnormal floor,
        # their ratio is still a representable exact rational coordinate.
        coordinate = float((value_fraction - lower_fraction) / (upper_fraction - lower_fraction))
    else:
        coordinate = log_value / log_span
    return float(min(max(coordinate, 0.0), 1.0))


@dataclass(slots=True)
class SearchSpace:
    """
    Multi-dimensional search space with normalization support.

    Categorical parameters are expanded to one-hot dimensions for surrogate compatibility.
    """

    bounds: list[ParameterBounds] = field(default_factory=list)
    _expanded: list[tuple[ParameterBounds, int | None]] = field(
        init=False,
        repr=False,
        default_factory=list,
    )
    _last_sobol_sampler_identity: str | None = field(
        init=False,
        repr=False,
        default=None,
    )
    _last_sobol_sampler_version: str | None = field(
        init=False,
        repr=False,
        default=None,
    )

    def __post_init__(self) -> None:
        if not self.bounds:
            raise ValueError("SearchSpace must contain at least one parameter")
        self._expanded.clear()
        for bound in self.bounds:
            if bound.dtype == ParameterType.CATEGORICAL:
                assert bound.categories is not None
                for idx in range(len(bound.categories)):
                    self._expanded.append((bound, idx))
            else:
                self._expanded.append((bound, None))

    @property
    def dim(self) -> int:
        return len(self._expanded)

    @property
    def names(self) -> list[str]:
        output: list[str] = []
        for bound, cat_idx in self._expanded:
            if cat_idx is None:
                output.append(bound.name)
            else:
                output.append(f"{bound.name}__{cat_idx}")
        return output

    def normalize(self, params: dict[str, Any]) -> NormalizedVector:
        values: list[float] = []
        for bound in self.bounds:
            if bound.dtype == ParameterType.CATEGORICAL:
                assert bound.categories is not None
                raw = params.get(bound.name)
                exact_matches = [
                    index
                    for index, category in enumerate(bound.categories)
                    if type(raw) is type(category) and raw == category
                ]
                if exact_matches:
                    selected_index = exact_matches[0]
                else:
                    equality_matches = [
                        index for index, category in enumerate(bound.categories) if raw == category
                    ]
                    if not equality_matches:
                        raise ValueError(
                            f"Unknown category '{raw}' for parameter '{bound.name}'. "
                            f"Allowed: {bound.categories}"
                        )
                    # Keep permissive legacy aliases deterministic when their
                    # runtime type differs from the declared category type.
                    selected_index = equality_matches[0]
                if not 0 <= selected_index < len(bound.categories):
                    raise ValueError(
                        f"Unknown category '{raw}' for parameter '{bound.name}'. "
                        f"Allowed: {bound.categories}"
                    )
                values.extend(
                    1.0 if index == selected_index else 0.0
                    for index in range(len(bound.categories))
                )
                continue
            raw_value = params.get(bound.name, bound.lower)
            if bound.dtype == ParameterType.INTEGER and bound.log_scale:
                minimum, maximum, _, _ = _log_integer_domain(bound)
                if type(raw_value) is int:
                    physical = Fraction(min(max(raw_value, minimum), maximum))
                else:
                    raw = float(raw_value)
                    if math.isnan(raw):
                        values.append(math.nan)
                        continue
                    if math.isinf(raw):
                        physical = Fraction(minimum if raw < 0 else maximum)
                    else:
                        physical = Fraction.from_float(raw)
                        physical = min(max(physical, Fraction(minimum)), Fraction(maximum))
                raw_norm = _normalized_integer_log_coordinate(physical, minimum, maximum)
                values.append(raw_norm)
                continue

            if bound.dtype == ParameterType.INTEGER:
                _, _, lower_exact, upper_exact = _linear_integer_domain(bound)
                if type(raw_value) is int:
                    physical = min(max(Fraction(raw_value), lower_exact), upper_exact)
                else:
                    raw = float(raw_value)
                    if math.isnan(raw):
                        values.append(math.nan)
                        continue
                    if math.isinf(raw):
                        physical = lower_exact if raw < 0 else upper_exact
                    else:
                        physical = Fraction.from_float(raw)
                        physical = min(max(physical, lower_exact), upper_exact)
                raw_norm = float((physical - lower_exact) / (upper_exact - lower_exact))
                values.append(float(min(max(raw_norm, 0.0), 1.0)))
                continue

            raw = float(raw_value)
            if bound.log_scale or bound.dtype == ParameterType.LOG_CONTINUOUS:
                log_lower = math.log(bound.lower)
                log_upper = math.log(bound.upper)
                raw = min(max(raw, bound.lower), bound.upper)
                raw_norm = (math.log(raw) - log_lower) / (log_upper - log_lower)
            else:
                raw_clipped = min(max(raw, bound.lower), bound.upper)
                raw_norm = _normalized_linear_ratio(
                    raw_clipped,
                    float(bound.lower),
                    float(bound.upper),
                )
            values.append(float(min(max(raw_norm, 0.0), 1.0)))
        return tuple(values)

    def normalize_execution(self, params: Mapping[str, Any]) -> NormalizedVector:
        """Normalize one complete, strict physical execution parameter mapping.

        Args:
            params: Values keyed by every declared search-space parameter name.

        Returns:
            The canonical normalized vector for the validated values.

        Raises:
            TypeError: If the mapping or a parameter value has an unsupported type.
            ValueError: If names, declarations, categories, or numeric bounds are invalid.
        """

        if not isinstance(params, Mapping):
            raise TypeError("Execution parameters must be a mapping")
        declared_names = [bound.name for bound in self.bounds]
        if any(type(name) is not str or not name for name in declared_names):
            raise ValueError("Search-space parameter names must be non-empty strings")
        if len(set(declared_names)) != len(declared_names):
            raise ValueError("Search-space parameter names must be unique for execution")

        provided_names = list(params)
        if any(type(name) is not str for name in provided_names):
            raise TypeError("Execution parameter names must be strings")
        expected = set(declared_names)
        provided = set(provided_names)
        if provided != expected:
            missing = sorted(expected - provided)
            extra = sorted(provided - expected)
            raise ValueError(
                "Execution parameters must match declared names exactly "
                f"(missing={missing}, extra={extra})"
            )

        for bound in self.bounds:
            raw = params[bound.name]
            if bound.dtype == ParameterType.CATEGORICAL:
                assert bound.categories is not None
                matches = [
                    category
                    for category in bound.categories
                    if type(raw) is type(category) and raw == category
                ]
                if len(matches) != 1:
                    raise ValueError(
                        f"Execution category for '{bound.name}' must match one declared "
                        "category with the same type"
                    )
                continue

            if bound.dtype == ParameterType.INTEGER:
                if type(raw) is not int:
                    raise TypeError(f"Execution parameter '{bound.name}' must be an integer")
                if bound.log_scale:
                    _log_integer_domain(bound)
                    lower = _exact_fraction(bound.lower)
                    upper = _exact_fraction(bound.upper)
                else:
                    _, _, lower, upper = _linear_integer_domain(bound)
                exact_raw = Fraction(raw)
                if exact_raw < lower or exact_raw > upper:
                    raise ValueError(f"Execution parameter '{bound.name}' is outside its bounds")
                continue
            elif type(raw) not in (int, float):
                raise TypeError(f"Execution parameter '{bound.name}' must be a real number")

            try:
                lower = float(bound.lower)
                upper = float(bound.upper)
            except (OverflowError, TypeError, ValueError) as exc:
                raise ValueError(f"Execution bounds for '{bound.name}' must be finite") from exc
            if not math.isfinite(lower) or not math.isfinite(upper):
                raise ValueError(f"Execution bounds for '{bound.name}' must be finite")
            try:
                numeric = float(raw)
            except (OverflowError, TypeError, ValueError) as exc:
                raise ValueError(
                    f"Execution parameter '{bound.name}' must be representable as a float"
                ) from exc
            if not math.isfinite(numeric):
                raise ValueError(f"Execution parameter '{bound.name}' must be finite")
            try:
                outside_bounds = raw < bound.lower or raw > bound.upper
            except TypeError as exc:
                raise ValueError(f"Execution bounds for '{bound.name}' are invalid") from exc
            if outside_bounds:
                raise ValueError(f"Execution parameter '{bound.name}' is outside its bounds")

        return self.normalize(dict(params))

    def denormalize(self, vector: NormalizedVector) -> dict[str, Any]:
        if len(vector) != self.dim:
            raise ValueError(f"Expected vector length {self.dim}, got {len(vector)}")

        params: dict[str, Any] = {}
        cursor = 0
        for bound in self.bounds:
            if bound.dtype == ParameterType.CATEGORICAL:
                assert bound.categories is not None
                chunk = vector[cursor : cursor + len(bound.categories)]
                if not chunk:
                    raise ValueError(f"Empty categorical chunk for '{bound.name}'")
                idx = max(range(len(chunk)), key=lambda i: chunk[i])
                params[bound.name] = bound.categories[idx]
                cursor += len(bound.categories)
                continue

            normalized = float(min(max(vector[cursor], 0.0), 1.0))
            if bound.dtype == ParameterType.INTEGER and not bound.log_scale:
                minimum, maximum, lower_exact, upper_exact = _linear_integer_domain(bound)
                exact_normalized = Fraction.from_float(normalized)
                physical = lower_exact + exact_normalized * (upper_exact - lower_exact)
                params[bound.name] = min(max(round(physical), minimum), maximum)
                cursor += 1
                continue
            if bound.dtype == ParameterType.INTEGER and bound.log_scale:
                minimum, maximum, _, _ = _log_integer_domain(bound)
                if minimum == maximum or normalized == 0.0:
                    physical = Fraction(minimum)
                elif normalized == 1.0:
                    physical = Fraction(maximum)
                elif _log_integer_requires_decimal(minimum, maximum):
                    precision = _decimal_log_precision(Fraction(minimum), Fraction(maximum))
                    with localcontext(_integer_decimal_context(precision)) as context:
                        log_span = _decimal_log_ratio(
                            Fraction(minimum), Fraction(maximum)
                        )
                        decimal_normalized = Decimal.from_float(normalized)
                        decimal_value = Decimal(minimum) * (
                            decimal_normalized * log_span
                        ).exp()
                        rounded_value = int(decimal_value.to_integral_value())
                    params[bound.name] = min(max(rounded_value, minimum), maximum)
                    cursor += 1
                    continue
                else:
                    log_span = _positive_log_ratio(Fraction(minimum), Fraction(maximum))
                    if log_span == 0.0:
                        physical = Fraction(minimum) + Fraction.from_float(normalized) * (
                            maximum - minimum
                        )
                    else:
                        relative_delta = math.expm1(normalized * log_span)
                        if not math.isfinite(relative_delta):
                            raise ValueError(
                                f"Integer parameter '{bound.name}' cannot be inverted "
                                "in float64 log coordinates"
                            )
                        physical = Fraction(minimum) * (
                            1 + Fraction.from_float(relative_delta)
                        )
                params[bound.name] = min(max(round(physical), minimum), maximum)
                cursor += 1
                continue

            if bound.log_scale or bound.dtype == ParameterType.LOG_CONTINUOUS:
                log_lower = math.log(bound.lower)
                log_upper = math.log(bound.upper)
                if normalized == 0.0:
                    value = bound.lower
                elif normalized == 1.0:
                    value = bound.upper
                else:
                    value = math.exp(log_lower + normalized * (log_upper - log_lower))
            else:
                lower = float(bound.lower)
                upper = float(bound.upper)
                if normalized == 0.0:
                    value = lower
                elif normalized == 1.0:
                    value = upper
                else:
                    span = upper - lower
                    if math.isfinite(span):
                        value = lower + normalized * span
                    else:
                        scale = max(abs(lower), abs(upper))
                        value = scale * (
                            (lower / scale) * (1.0 - normalized) + (upper / scale) * normalized
                        )
            if bound.dtype == ParameterType.INTEGER:
                params[bound.name] = int(round(value))
            else:
                params[bound.name] = float(value)
            cursor += 1
        return params

    def sobol_backend(self) -> str:
        """Return the import-time backend preference for diagnostics only.

        Checkpoints persist the effective implementation recorded by
        :meth:`sample_sobol`, never this availability probe.
        """

        if torch is not None:  # pragma: no cover - environment dependent
            return "torch"
        try:
            from scipy.stats.qmc import Sobol  # type: ignore[import-not-found]
        except Exception:
            return "python"
        return "scipy"

    def sobol_space_fingerprint(self) -> str:
        """Return an identity for the bounds used by the Sobol stream.

        Continuous and categorical bounds retain their historical identity.
        Every integer axis carries a coordinate-law version so a checkpoint
        produced with the historical float quantizer cannot resume under the
        exact current quantizer. Large declared integer endpoints use a tagged
        exact representation because projecting them to float can alias
        distinct physical spaces.
        """

        def bound_identity(
            bound: ParameterBounds,
            value: Any,
        ) -> float | tuple[str, ...]:
            if bound.dtype == ParameterType.INTEGER:
                try:
                    exact_value = _exact_fraction(value)
                except ValueError:
                    return float(value)
                if (
                    exact_value.denominator == 1
                    and abs(exact_value.numerator) >= _MAX_EXACT_INTEGER_SPAN
                ):
                    return ("exact_integer_bound_v1", str(exact_value.numerator))
                if exact_value.denominator != 1:
                    return (
                        "integer_feasible_bound_v1",
                        str(exact_value.numerator),
                        str(exact_value.denominator),
                    )
            return float(value)

        def bound_signature(bound: ParameterBounds) -> tuple[Any, ...]:
            identity: tuple[Any, ...] = (
                bound.name,
                bound_identity(bound, bound.lower),
                bound_identity(bound, bound.upper),
                bound.dtype.value,
                bool(bound.log_scale),
                repr(bound.categories),
            )
            if bound.dtype == ParameterType.INTEGER:
                return (*identity, "integer_exact_coordinate_v2")
            return identity

        signature = tuple(bound_signature(bound) for bound in self.bounds)
        return hashlib.sha256(repr(signature).encode("utf-8")).hexdigest()

    @property
    def last_sobol_sampler_identity(self) -> str | None:
        """Return the implementation that produced the most recent samples."""

        return self._last_sobol_sampler_identity

    @property
    def last_sobol_sampler_version(self) -> str | None:
        """Return the implementation version for the most recent samples."""

        return self._last_sobol_sampler_version

    def validate_sobol_sampler(
        self,
        *,
        seed: int,
        expected_identity: str,
        expected_version: str,
        expected_prefix: list[NormalizedVector],
    ) -> None:
        """Validate the effective sampler before resuming a persisted prefix.

        Backend availability is not sufficient here: a library can import while
        its runtime path fails and falls back to the standard-library stream.
        Generate the complete persisted prefix once so both the identity and
        every cached point reflect the implementation that actually executed.
        """

        restored = self.restore_sobol_sampler(
            seed=seed,
            expected_identity=expected_identity,
            expected_version=expected_version,
            expected_prefix=expected_prefix,
            expected_draw_dtype_name=None,
            infer_legacy_draw_dtype=expected_identity == "torch.quasirandom.SobolEngine",
        )
        if restored.sampler is None:
            raise ValueError("Sobol checkpoint is incompatible: draw precision is not established")

    def start_sobol_sampler(
        self,
        *,
        seed: int,
        n_samples: int,
    ) -> tuple[_SobolSampler, list[NormalizedVector]]:
        """Start a fresh stream, falling back only before its first draw is accepted."""

        if n_samples <= 0:
            raise ValueError("A fresh Sobol sampler requires a positive initial draw")

        failures: list[Exception] = []
        for identity in (
            "torch.quasirandom.SobolEngine",
            "scipy.stats.qmc.Sobol",
            "python.random.Random",
        ):
            try:
                sampler = self._new_sobol_sampler(identity=identity, seed=seed)
                generated = sampler.draw(n_samples)
                if not sampler.version or sampler.version.lower() == "unknown":
                    raise ValueError(
                        "Sobol sampler did not report a verified implementation version"
                    )
            except Exception as exc:
                failures.append(exc)
                continue
            self._record_sobol_sampler(sampler.identity, sampler.version)
            return sampler, generated

        raise RuntimeError("No Sobol sampler backend could produce its initial draw") from failures[
            -1
        ]

    def restore_sobol_sampler(
        self,
        *,
        seed: int,
        expected_identity: str,
        expected_version: str,
        expected_prefix: list[NormalizedVector],
        expected_draw_dtype_name: str | None = None,
        infer_legacy_draw_dtype: bool = False,
    ) -> _SobolSamplerRestore:
        """Validate a saved prefix and return its advanced, pinned sampler."""

        if expected_identity != "torch.quasirandom.SobolEngine":
            sampler = self._new_sobol_sampler(identity=expected_identity, seed=seed)
            if sampler.version != expected_version:
                raise ValueError(
                    "Sobol checkpoint is incompatible: effective sampler identity changed"
                )
            if not self._sobol_prefix_matches(sampler, expected_prefix):
                raise ValueError("Sobol checkpoint is incompatible: cached prefix diverges")
            self._record_sobol_sampler(sampler.identity, sampler.version)
            return _SobolSamplerRestore(sampler=sampler, draw_dtype_name=None)

        if expected_draw_dtype_name is not None:
            dtype_names = [expected_draw_dtype_name]
        elif infer_legacy_draw_dtype:
            dtype_names = self._supported_torch_draw_dtypes()
        else:
            return _SobolSamplerRestore(sampler=None, draw_dtype_name=None)

        matches: list[tuple[_SobolSampler, str]] = []
        profile_failures: list[Exception] = []
        for dtype_name in dtype_names:
            try:
                sampler = self._new_sobol_sampler(
                    identity=expected_identity,
                    seed=seed,
                    draw_dtype_name=dtype_name,
                )
            except Exception as exc:
                if infer_legacy_draw_dtype:
                    profile_failures.append(exc)
                    continue
                raise ValueError(
                    "Sobol checkpoint is incompatible: effective sampler identity changed"
                ) from exc
            if sampler.version != expected_version:
                raise ValueError(
                    "Sobol checkpoint is incompatible: effective sampler identity changed"
                )
            try:
                prefix_matches = self._sobol_prefix_matches(sampler, expected_prefix)
            except Exception as exc:
                if infer_legacy_draw_dtype:
                    profile_failures.append(exc)
                    continue
                raise ValueError(
                    "Sobol checkpoint is incompatible: effective sampler identity changed"
                ) from exc
            if prefix_matches:
                matches.append((sampler, dtype_name))
                if len(matches) > 1:
                    # A legacy prefix that aliases multiple precision profiles
                    # remains readable, but its continuation precision is not
                    # established by the persisted bytes.
                    return _SobolSamplerRestore(sampler=None, draw_dtype_name=None)

        if not matches:
            if profile_failures and len(profile_failures) == len(dtype_names):
                raise ValueError(
                    "Sobol checkpoint is incompatible: effective sampler identity changed"
                ) from profile_failures[-1]
            raise ValueError("Sobol checkpoint is incompatible: cached prefix diverges")
        sampler, dtype_name = matches[0]
        self._record_sobol_sampler(sampler.identity, sampler.version)
        return _SobolSamplerRestore(sampler=sampler, draw_dtype_name=dtype_name)

    def sample_sobol(self, n_samples: int, seed: int = 42) -> list[NormalizedVector]:
        if n_samples <= 0:
            return []

        _, generated = self.start_sobol_sampler(seed=seed, n_samples=n_samples)
        return generated

    def _new_sobol_sampler(
        self,
        *,
        identity: str,
        seed: int,
        draw_dtype_name: str | None = None,
    ) -> _SobolSampler:
        if identity == "torch.quasirandom.SobolEngine":
            if torch is None:
                raise RuntimeError("Torch Sobol sampler is unavailable")
            local_torch = require_torch()
            draw_dtype = (
                self._resolve_torch_draw_dtype(draw_dtype_name)
                if draw_dtype_name is not None
                else local_torch.get_default_dtype()
            )
            engine = local_torch.quasirandom.SobolEngine(
                self.dim,
                scramble=True,
                seed=seed,
            )
            # SobolEngine.__init__ materializes _first_point using Torch's
            # ambient default dtype. Rebuild it from the exact integer state
            # so a restored stream is portable across ambient dtype changes.
            first_point = (
                engine.quasi.to(dtype=local_torch.float64)
                .mul(2.0**-engine.MAXBIT)
                .to(dtype=draw_dtype)
                .reshape(1, -1)
            )
            engine._first_point = first_point
            version = str(getattr(local_torch, "__version__", "unknown"))
        elif identity == "scipy.stats.qmc.Sobol":
            import scipy  # type: ignore[import-not-found]
            from scipy.stats.qmc import Sobol  # type: ignore[import-not-found]

            engine = Sobol(d=self.dim, scramble=True, seed=seed)
            version = str(getattr(scipy, "__version__", "unknown"))
            draw_dtype = None
        elif identity == "python.random.Random":
            engine = random.Random(seed)
            version = platform.python_version()
            draw_dtype = None
        else:
            raise ValueError(f"Unknown Sobol sampler identity: {identity}")
        return _SobolSampler(
            identity=identity,
            version=version,
            dimension=self.dim,
            engine=engine,
            draw_dtype=draw_dtype,
        )

    def _supported_torch_draw_dtypes(self) -> list[str]:
        if torch is None:
            raise ValueError("Torch Sobol sampler is unavailable")
        local_torch = require_torch()
        current = str(local_torch.get_default_dtype())
        supported = [
            str(getattr(local_torch, name))
            for name in ("float16", "float32", "float64")
            if hasattr(local_torch, name)
        ]
        return [current, *(name for name in supported if name != current)]

    def _resolve_torch_draw_dtype(self, name: str) -> Any:
        if torch is None:
            raise ValueError("Torch Sobol sampler is unavailable")
        local_torch = require_torch()
        for attribute in ("float16", "float32", "float64"):
            dtype = getattr(local_torch, attribute, None)
            if dtype is not None and str(dtype) == name:
                return dtype
        raise ValueError(f"Unsupported Torch Sobol draw dtype: {name}")

    @staticmethod
    def _sobol_prefix_matches(
        sampler: _SobolSampler,
        expected_prefix: list[NormalizedVector],
    ) -> bool:
        chunk_size = 256
        for offset in range(0, len(expected_prefix), chunk_size):
            chunk_end = min(offset + chunk_size, len(expected_prefix))
            if sampler.draw(chunk_end - offset) != expected_prefix[offset:chunk_end]:
                return False
        return True

    def _record_sobol_sampler(self, identity: str, version: str) -> None:
        self._last_sobol_sampler_identity = identity
        self._last_sobol_sampler_version = version

    def to_botorch_bounds(self) -> Any:
        local_torch = require_torch()
        return local_torch.stack(
            [
                local_torch.zeros(self.dim, dtype=local_torch.float64),
                local_torch.ones(self.dim, dtype=local_torch.float64),
            ],
            dim=0,
        )
