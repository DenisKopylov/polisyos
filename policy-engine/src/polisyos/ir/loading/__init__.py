"""Owner-curated lazy facade for IR loading and source-citation contracts."""

from __future__ import annotations

from typing import TYPE_CHECKING

from polisyos.ir.api import LOADING_FACADE_EXPORTS, lazy_dir, resolve_lazy_export

if TYPE_CHECKING:
    from polisyos.ir.loading.citations import (
        AnchorKind as AnchorKind,
    )
    from polisyos.ir.loading.citations import (
        CitationRef as CitationRef,
    )
    from polisyos.ir.loading.citations import (
        DocumentRef as DocumentRef,
    )
    from polisyos.ir.loading.citations import (
        FragmentLocator as FragmentLocator,
    )
    from polisyos.ir.loading.fact_log import (
        Fact as Fact,
    )
    from polisyos.ir.loading.fact_log import (
        FactBatch as FactBatch,
    )
    from polisyos.ir.loading.fact_log import (
        FactLegal as FactLegal,
    )
    from polisyos.ir.loading.fact_log import (
        FactPIIEntity as FactPIIEntity,
    )
    from polisyos.ir.loading.fact_log import (
        FactProvenance as FactProvenance,
    )
    from polisyos.ir.loading.fact_log import (
        FactSegmentManifest as FactSegmentManifest,
    )
    from polisyos.ir.loading.fact_log import (
        FactTrust as FactTrust,
    )
    from polisyos.ir.loading.fact_log import (
        build_fact_id as build_fact_id,
    )
    from polisyos.ir.loading.loaders import load_trinity as load_trinity
    from polisyos.ir.loading.norm_pack import NormPack as NormPack
    from polisyos.ir.loading.portfolio import (
        DEFAULT_RESOURCE_ARITHMETIC_DIGIT_BUDGET as DEFAULT_RESOURCE_ARITHMETIC_DIGIT_BUDGET,
    )
    from polisyos.ir.loading.portfolio import MAX_PORTFOLIO_POLICIES as MAX_PORTFOLIO_POLICIES
    from polisyos.ir.loading.portfolio import InteractionMode as InteractionMode
    from polisyos.ir.loading.portfolio import PolicyPortfolio as PolicyPortfolio
    from polisyos.ir.loading.portfolio import (
        PortfolioBenefitValidationError as PortfolioBenefitValidationError,
    )
    from polisyos.ir.loading.portfolio import (
        PortfolioCombinationAssessment as PortfolioCombinationAssessment,
    )
    from polisyos.ir.loading.portfolio import PortfolioResourceCapacity as PortfolioResourceCapacity
    from polisyos.ir.loading.portfolio import PortfolioResourceDemand as PortfolioResourceDemand
    from polisyos.ir.loading.portfolio import (
        PortfolioResourceDimension as PortfolioResourceDimension,
    )
    from polisyos.ir.loading.portfolio import PortfolioResourcePlan as PortfolioResourcePlan
    from polisyos.ir.loading.portfolio import PortfolioResourcePool as PortfolioResourcePool
    from polisyos.ir.loading.portfolio import (
        _assess_portfolio_roster as assess_portfolio_roster,  # noqa: F401
    )
    from polisyos.ir.loading.portfolio import (
        _normalize_portfolio_benefits as normalize_portfolio_benefits,  # noqa: F401
    )
    from polisyos.ir.loading.portfolio import (
        _resolve_resource_arithmetic_budget as resolve_resource_arithmetic_budget,  # noqa: F401
    )

__all__ = sorted(LOADING_FACADE_EXPORTS)


def __getattr__(name: str) -> object:
    return resolve_lazy_export(name, namespace=globals(), exports=LOADING_FACADE_EXPORTS)


def __dir__() -> list[str]:
    return lazy_dir(globals(), LOADING_FACADE_EXPORTS)
