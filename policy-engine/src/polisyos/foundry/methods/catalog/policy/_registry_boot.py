"""Public policy registry boot module API."""

from __future__ import annotations

from collections.abc import Sequence

from .accounting import PeriodFlowToStock
from .evaluation import (
    BudgetImpactEstimator,
    ExAnteSimulationEstimator,
    ExAnteUsdSimulationEstimator,
    PolicyScorecardEstimator,
)
from .frontier import (
    FiscalMultiplierEstimator,
    FoundationModelPolicyAnalysisEstimator,
    KrusellSmithLiteEstimator,
    MeanFieldEquilibriumEstimator,
    OptimalLinearTaxEstimator,
    SufficientStatisticsWelfareEstimator,
)
from .mcda import (
    AHPEstimator,
    ELECTREEstimator,
    RankStabilityEstimator,
    RobustAHPEstimator,
    RobustELECTREEstimator,
    RobustTOPSISEstimator,
    TOPSISEstimator,
)

# Freeze both profiles only after the built-in methods have loaded.
from .restricted_executable_profile import TRUSTED_EXANTE_NUMPY_PROFILES as _EXANTE_PROFILES
from .welfare import (
    AtkinsonSWFEstimator,
    CostBenefitAnalysisEstimator,
    CostEffectivenessEstimator,
    RawlsianSWFEstimator,
    SenCapabilityEstimator,
    StateDependentInverseSocialWeightsEstimator,
    UtilitarianSWFEstimator,
)


def register_policy_methods() -> Sequence[type]:
    """Register policy methods."""
    return (
        CostBenefitAnalysisEstimator,
        CostEffectivenessEstimator,
        SufficientStatisticsWelfareEstimator,
        StateDependentInverseSocialWeightsEstimator,
        UtilitarianSWFEstimator,
        RawlsianSWFEstimator,
        AtkinsonSWFEstimator,
        SenCapabilityEstimator,
        BudgetImpactEstimator,
        PolicyScorecardEstimator,
        ExAnteSimulationEstimator,
        ExAnteUsdSimulationEstimator,
        FoundationModelPolicyAnalysisEstimator,
        FiscalMultiplierEstimator,
        KrusellSmithLiteEstimator,
        OptimalLinearTaxEstimator,
        MeanFieldEquilibriumEstimator,
        TOPSISEstimator,
        AHPEstimator,
        ELECTREEstimator,
        RankStabilityEstimator,
        RobustTOPSISEstimator,
        RobustAHPEstimator,
        RobustELECTREEstimator,
        PeriodFlowToStock,
    )


__all__ = ["register_policy_methods"]
