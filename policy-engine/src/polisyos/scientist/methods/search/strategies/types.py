"""Core data models for advanced search strategies."""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from enum import Enum
from typing import Any
from uuid import uuid4

from polisyos.scientist.methods.search.objective import (
    ObjectiveScoreAdmission,
    ObjectiveScoreAssessment,
    ObjectiveScoreStatus,
    ObjectiveValue,
    _validate_objective_score_state,
    score_assessment_matches_source,
)

NormalizedVector = tuple[float, ...]


class ParameterType(str, Enum):
    """Parameter type for search-space encoding."""

    CONTINUOUS = "continuous"
    INTEGER = "integer"
    CATEGORICAL = "categorical"
    LOG_CONTINUOUS = "log_continuous"


class AcquisitionType(str, Enum):
    """Supported acquisition functions."""

    EI = "expected_improvement"
    UCB = "upper_confidence_bound"
    PI = "probability_of_improvement"
    QEI = "q_expected_improvement"
    EHVI = "expected_hypervolume_improvement"
    QEHVI = "q_expected_hypervolume_improvement"


class EvaluationStatus(str, Enum):
    """Evaluation completion status."""

    SUCCESS = "success"
    STAGE_A_REJECT = "stage_a_reject"
    STAGE_B_ERROR = "stage_b_error"


@dataclass(frozen=True, slots=True)
class ParameterBounds:
    """Bounds specification for one search-space parameter."""

    name: str
    lower: float = 0.0
    upper: float = 1.0
    dtype: ParameterType = ParameterType.CONTINUOUS
    log_scale: bool = False
    categories: tuple[Any, ...] | None = None

    @classmethod
    def explicit(
        cls,
        *,
        name: str,
        lower: float | int | None,
        upper: float | int | None,
        dtype: ParameterType = ParameterType.CONTINUOUS,
        log_scale: bool = False,
        categories: tuple[Any, ...] | None = None,
    ) -> ParameterBounds:
        """Build bounds for GY/serious paths where missing values may not default."""

        if lower is None or upper is None:
            raise ValueError(f"Explicit bounds required for '{name}'")
        if dtype == ParameterType.INTEGER:
            lower_value = lower if type(lower) is int else float(lower)
            upper_value = upper if type(upper) is int else float(upper)
            if (
                (type(lower_value) is not int and not math.isfinite(lower_value))
                or (type(upper_value) is not int and not math.isfinite(upper_value))
            ):
                raise ValueError(f"Finite explicit bounds required for '{name}'")
            return cls(
                name=name,
                lower=lower_value,
                upper=upper_value,
                dtype=dtype,
                log_scale=log_scale,
                categories=categories,
            )

        lower_float = float(lower)
        upper_float = float(upper)
        if not math.isfinite(lower_float) or not math.isfinite(upper_float):
            raise ValueError(f"Finite explicit bounds required for '{name}'")
        return cls(
            name=name,
            lower=lower_float,
            upper=upper_float,
            dtype=dtype,
            log_scale=log_scale,
            categories=categories,
        )

    def __post_init__(self) -> None:
        if self.dtype == ParameterType.CATEGORICAL:
            if not self.categories or len(self.categories) < 2:
                raise ValueError(
                    f"Categorical parameter '{self.name}' requires at least two categories"
                )
            return
        if self.lower >= self.upper:
            raise ValueError(f"Invalid bounds for '{self.name}': lower >= upper")
        if self.log_scale and self.lower <= 0:
            raise ValueError(f"Log-scale parameter '{self.name}' requires lower > 0")


@dataclass(slots=True)
class Evaluation:
    """Normalized evaluation record for strategy training."""

    candidate_id: str
    params: dict[str, Any]
    params_normalized: NormalizedVector
    objectives: list[ObjectiveValue]
    scalar_score: float | None
    stage_a_passed: bool
    stage_b_result: dict[str, Any] | None = None
    status: EvaluationStatus = EvaluationStatus.SUCCESS
    timestamp: datetime | None = field(default_factory=lambda: datetime.now(UTC))
    wall_time_seconds: float = 0.0
    provenance_ref: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    score_status: ObjectiveScoreStatus = ObjectiveScoreStatus.NOT_ESTABLISHED
    score_assessment: ObjectiveScoreAssessment | None = None
    score_admission: ObjectiveScoreAdmission | None = None

    def __post_init__(self) -> None:
        if self.score_admission is not None:
            self.score_status = self.score_admission.status
            if self.score_status is not ObjectiveScoreStatus.AVAILABLE:
                self.scalar_score = None
            elif self.score_admission.reported_assessment != self.score_assessment:
                self.score_status = ObjectiveScoreStatus.NOT_ESTABLISHED
                self.scalar_score = None
            elif self.score_assessment is not None:
                self.scalar_score = self.score_assessment.value
        elif self.score_assessment is None:
            if self.score_status is ObjectiveScoreStatus.AVAILABLE:
                self.score_status = ObjectiveScoreStatus.NOT_ESTABLISHED
        else:
            self.score_status = self.score_assessment.status
            if self.score_status is ObjectiveScoreStatus.AVAILABLE:
                self.scalar_score = self.score_assessment.value
        _validate_objective_score_state(self.scalar_score, self.score_status)

    @property
    def is_valid(self) -> bool:
        """True when execution succeeded and its scalar score has a recomputable basis."""
        return (
            self.status is EvaluationStatus.SUCCESS
            and self.stage_a_passed
            and self.score_status is ObjectiveScoreStatus.AVAILABLE
            and score_assessment_matches_source(self.score_assessment, self.stage_b_result)
            and self.scalar_score is not None
            and math.isfinite(self.scalar_score)
        )


@dataclass(slots=True)
class PolicyCandidate:
    """Candidate suggested by strategy."""

    candidate_id: str = field(default_factory=lambda: str(uuid4())[:8])
    params: dict[str, Any] = field(default_factory=dict)
    params_normalized: NormalizedVector | None = None
    semantic: dict[str, Any] = field(default_factory=lambda: {"interventions": []})
    acquisition_value: float | None = None
    predicted_mean: float | None = None
    predicted_std: float | None = None
    source_strategy: str = "unknown"
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Convert to SearchController-compatible payload."""
        return {
            **self.params,
            "semantic": self.semantic,
            "_strategy_metadata": {
                "candidate_id": self.candidate_id,
                "acquisition_value": self.acquisition_value,
                "predicted_mean": self.predicted_mean,
                "predicted_std": self.predicted_std,
                "source": self.source_strategy,
                **self.metadata,
            },
        }


@dataclass(slots=True)
class StrategyState:
    """Serializable strategy state for checkpointing/warm start."""

    strategy_name: str
    iteration: int
    rng_state: dict[str, Any]
    model_state: bytes | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_artifact(self) -> bytes:
        payload = asdict(self)
        if payload["model_state"] is not None:
            payload["model_state"] = payload["model_state"].hex()
        return json.dumps(payload, sort_keys=True, default=str).encode("utf-8")

    @classmethod
    def from_artifact(cls, data: bytes) -> StrategyState:
        payload = json.loads(data.decode("utf-8"))
        model_state = payload.get("model_state")
        payload["model_state"] = bytes.fromhex(model_state) if model_state else None
        return cls(**payload)
