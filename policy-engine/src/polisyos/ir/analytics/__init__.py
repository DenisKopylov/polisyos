"""Curated lazy facade for analytics IR contracts.

The stable compatibility boundary for broad consumers is still
``polisyos.ir``. This package-level facade is intentionally narrower: it
re-exports the most common analytics contracts without mirroring every symbol
from every analytics module. The export manifest declares the supported
contracts and operations for this facade.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

from polisyos.ir.api import ANALYTICS_FACADE_EXPORTS, lazy_dir, resolve_lazy_export

if TYPE_CHECKING:
    from polisyos.ir.analytics.backtest import BacktestReport as BacktestReport
    from polisyos.ir.analytics.backtest import (
        load_backtest_report_candidate as load_backtest_report_candidate,
    )
    from polisyos.ir.analytics.backtest_pooling import (
        BacktestFixedUnitTransform as BacktestFixedUnitTransform,
    )
    from polisyos.ir.analytics.backtest_pooling import (
        BacktestPoolingMeasure as BacktestPoolingMeasure,
    )
    from polisyos.ir.analytics.backtest_pooling import (
        BacktestPoolingMember as BacktestPoolingMember,
    )
    from polisyos.ir.analytics.backtest_pooling import (
        BacktestPoolingPolicy as BacktestPoolingPolicy,
    )
    from polisyos.ir.analytics.backtest_pooling import (
        BacktestPoolingPolicyRef as BacktestPoolingPolicyRef,
    )
    from polisyos.ir.analytics.backtest_pooling import (
        BacktestPoolingProjection as BacktestPoolingProjection,
    )
    from polisyos.ir.analytics.backtest_pooling import (
        SelectedDefinitionRef as SelectedDefinitionRef,
    )
    from polisyos.ir.analytics.backtest_pooling import (
        load_backtest_pooling_policy as load_backtest_pooling_policy,
    )
    from polisyos.ir.analytics.backtest_pooling import (
        pooling_policy_edge as pooling_policy_edge,
    )
    from polisyos.ir.analytics.backtest_pooling import (
        project_backtest_pooling as project_backtest_pooling,
    )
    from polisyos.ir.analytics.backtest_pooling import (
        read_selected_inputs as read_selected_inputs,
    )
    from polisyos.ir.analytics.backtest_pooling import (
        verify_pooling_policy_edge as verify_pooling_policy_edge,
    )
    from polisyos.ir.analytics.causal import (
        load_data_readiness_report as load_data_readiness_report,
    )
    from polisyos.ir.analytics.causal_graph import (
        causal_graph_reconciliation_source_matches as causal_graph_reconciliation_source_matches,
    )
    from polisyos.ir.analytics.causal_graph import graph_content_sha256 as graph_content_sha256
    from polisyos.ir.analytics.distributional import (
        CohortDimension as CohortDimension,
    )
    from polisyos.ir.analytics.distributional import CohortImpact as CohortImpact
    from polisyos.ir.analytics.distributional import (
        modeled_cohort_denominator_metadata as modeled_cohort_denominator_metadata,
    )
    from polisyos.ir.analytics.distributional import (
        reconcile_modeled_cohort_denominator as reconcile_modeled_cohort_denominator,
    )
    from polisyos.ir.analytics.estimand import EstimandAST as EstimandAST
    from polisyos.ir.analytics.estimand import load_estimand_ast as load_estimand_ast
    from polisyos.ir.analytics.fairness_audit_report import (
        FairnessAuditReport as FairnessAuditReport,
    )
    from polisyos.ir.analytics.fairness_audit_report import (
        load_fairness_audit_report as load_fairness_audit_report,
    )
    from polisyos.ir.analytics.partial_identification import (
        BoundMethod as BoundMethod,
    )
    from polisyos.ir.analytics.partial_identification import (
        BoundsBundle as BoundsBundle,
    )
    from polisyos.ir.analytics.partial_identification import (
        BoundSoundnessLevel as BoundSoundnessLevel,
    )
    from polisyos.ir.analytics.sensitivity import (
        BinaryRiskSensitivityCandidate as BinaryRiskSensitivityCandidate,
    )
    from polisyos.ir.analytics.sensitivity import (
        BinaryRiskSensitivityResult as BinaryRiskSensitivityResult,
    )
    from polisyos.ir.analytics.sensitivity import SensitivityResult as SensitivityResult
    from polisyos.ir.analytics.sensitivity import load_sensitivity_result as load_sensitivity_result
    from polisyos.ir.analytics.sensitivity import (
        persist_sensitivity_result as persist_sensitivity_result,
    )
    from polisyos.ir.analytics.sensitivity import (
        validate_binary_event_estimand as validate_binary_event_estimand,
    )
    from polisyos.ir.analytics.strategic import StrategicFallbackMode as StrategicFallbackMode
    from polisyos.ir.analytics.strategic import (
        load_strategic_closure_summary as load_strategic_closure_summary,
    )
    from polisyos.ir.analytics.strategic import (
        load_strategic_selection_evidence as load_strategic_selection_evidence,
    )
    from polisyos.ir.analytics.strategic import (
        scope_strategic_diagnostics as scope_strategic_diagnostics,
    )
    from polisyos.ir.analytics.transportability import (
        transportability_candidate_query_sha256 as transportability_candidate_query_sha256,
    )
    from polisyos.ir.analytics.uncertainty import (
        MethodOutputBindingIdentity as MethodOutputBindingIdentity,
    )
    from polisyos.ir.analytics.uncertainty import (
        UncertaintyCompatibilityError as UncertaintyCompatibilityError,
    )
    from polisyos.ir.analytics.uncertainty import UncertaintyJoinHandoff as UncertaintyJoinHandoff
    from polisyos.ir.analytics.uncertainty import UncertaintyJoinSource as UncertaintyJoinSource
    from polisyos.ir.analytics.uncertainty import (
        prepare_uncertainty_join as prepare_uncertainty_join,
    )

__all__ = sorted(ANALYTICS_FACADE_EXPORTS)


def __getattr__(name: str) -> object:
    if name not in ANALYTICS_FACADE_EXPORTS:
        try:
            module = importlib.import_module(f"{__name__}.{name}")
        except ModuleNotFoundError as exc:
            if exc.name != f"{__name__}.{name}":
                raise
        else:
            globals()[name] = module
            return module
    return resolve_lazy_export(
        name,
        namespace=globals(),
        exports=ANALYTICS_FACADE_EXPORTS,
    )


def __dir__() -> list[str]:
    return lazy_dir(globals(), ANALYTICS_FACADE_EXPORTS)
