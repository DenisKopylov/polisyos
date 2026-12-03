"""Stable backtesting facade for replay, masking, challenge suites, and trust scoring.

Core evaluator/orchestrator exports are imported eagerly because they are pure
Python and define the standard replay contract. Composition replay helpers are
lazy-loaded to avoid importing cross-graph reconciliation dependencies unless a
benchmark explicitly audits fragment composition.
"""

from __future__ import annotations

import importlib
from typing import Any

from .adversarial import (
    ABSTRACTION_LEAKAGE_SUITE_ID,
    MULTIPLICITY_DISCLOSURE_SUITE_ID,
    PHASE_D4_ROTATION_GROUP,
    STRATEGIC_GAMING_SUITE_ID,
    AdversarialGenerator,
    AdversarialScenario,
    ChallengeCase,
    ChallengeCaseResult,
    ChallengeSuiteResult,
    run_phase_d4_challenge_suites,
)
from .evaluator import PredictionEvaluator
from .masking import OutcomeMasker
from .orchestrator import BacktestOrchestrator
from .plan import HistoricalValidationPlan, MaskingStrategy, PredictionSource
from .trust_scorer import TrustScorer

__all__ = [
    "ABSTRACTION_LEAKAGE_SUITE_ID",
    "MULTIPLICITY_DISCLOSURE_SUITE_ID",
    "PHASE_D4_ROTATION_GROUP",
    "STRATEGIC_GAMING_SUITE_ID",
    "AdversarialGenerator",
    "AdversarialScenario",
    "BacktestOrchestrator",
    "ChallengeCase",
    "ChallengeCaseResult",
    "ChallengeSuiteResult",
    "CALIBRATION_RULE_ID",
    "CalibrationRuleBinding",
    "ForecastMethodParams",
    "ForecastOwner",
    "ForecastOwnerRequest",
    "ForecastOwnerResult",
    "ForecastTemporalRoles",
    "TrainHoldoutSplit",
    "run_forecast_owner",
    "CompositionReplayResult",
    "HistoricalValidationPlan",
    "MaskingStrategy",
    "OutcomeMasker",
    "PredictionEvaluator",
    "PredictionSource",
    "TemporalEvaluationResult",
    "TemporalThresholds",
    "TrustScorer",
    "WindowedRateObservationRef",
    "build_temporal_backtest_report",
    "evaluate_temporal_safe_rejection",
    "evaluate_temporal_trajectory",
    "load_backtest_report_for_consumption",
    "replay_fragment_composition_case",
    "read_windowed_rate",
    "read_windowed_cohort_members",
    "run_phase_d4_challenge_suites",
    "summarize_temporal_evaluations",
]


def __getattr__(name: str) -> Any:
    """Resolve optional backtesting helpers on first access."""
    if name in {
        "WindowedRateObservationRef",
        "read_windowed_cohort_members",
        "read_windowed_rate",
    }:
        module = importlib.import_module(
            "polisyos.scientist.methods.backtesting.windowed_measurement"
        )
        value = getattr(module, name)
        globals()[name] = value
        return value
    if name == "load_backtest_report_for_consumption":
        module = importlib.import_module("polisyos.scientist.methods.backtesting.native_replay")
        value = getattr(module, name)
        globals()[name] = value
        return value
    if name in {
        "CALIBRATION_RULE_ID",
        "CalibrationRuleBinding",
        "ForecastMethodParams",
        "ForecastOwner",
        "ForecastOwnerRequest",
        "ForecastOwnerResult",
        "ForecastTemporalRoles",
        "TrainHoldoutSplit",
        "run_forecast_owner",
    }:
        module = importlib.import_module("polisyos.scientist.methods.backtesting.forecast_owner")
        value = getattr(module, name)
        globals()[name] = value
        return value
    if name in {"CompositionReplayResult", "replay_fragment_composition_case"}:
        module = importlib.import_module(
            "polisyos.scientist.methods.backtesting.composition_bridge"
        )
        value = getattr(module, name)
        globals()[name] = value
        return value
    if name in {
        "TemporalThresholds",
        "TemporalEvaluationResult",
        "evaluate_temporal_trajectory",
        "evaluate_temporal_safe_rejection",
        "summarize_temporal_evaluations",
        "build_temporal_backtest_report",
    }:
        module = importlib.import_module("polisyos.scientist.methods.backtesting.temporal")
        value = getattr(module, name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
