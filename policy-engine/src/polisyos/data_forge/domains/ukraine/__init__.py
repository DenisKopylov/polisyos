"""Ukraine domain assets for Data Forge."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING

_PROVIDER_PACKAGE = "polisyos.data_forge.domains.ukraine"

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "UKRAINE_ASSET_GROUP": (_PROVIDER_PACKAGE + ".assets", "UKRAINE_ASSET_GROUP"),
    "UKRAINE_DEMOGRAPHY_DONOR_POOL_KEY": (
        _PROVIDER_PACKAGE + ".assets",
        "UKRAINE_DEMOGRAPHY_DONOR_POOL_KEY",
    ),
    "UKRAINE_DEMOGRAPHY_PRIORS_KEY": (
        _PROVIDER_PACKAGE + ".assets",
        "UKRAINE_DEMOGRAPHY_PRIORS_KEY",
    ),
    "UKRAINE_DEMOGRAPHY_SOURCE_INVENTORY_KEY": (
        _PROVIDER_PACKAGE + ".assets",
        "UKRAINE_DEMOGRAPHY_SOURCE_INVENTORY_KEY",
    ),
    "UKRAINE_DEMOGRAPHY_TARGETS_KEY": (
        _PROVIDER_PACKAGE + ".assets",
        "UKRAINE_DEMOGRAPHY_TARGETS_KEY",
    ),
    "UKRAINE_NORMALIZED_SOURCES_KEY": (
        _PROVIDER_PACKAGE + ".assets",
        "UKRAINE_NORMALIZED_SOURCES_KEY",
    ),
    "UKRAINE_RAW_SOURCES_KEY": (_PROVIDER_PACKAGE + ".assets", "UKRAINE_RAW_SOURCES_KEY"),
    "UKRAINE_READINESS_KEY": (_PROVIDER_PACKAGE + ".assets", "UKRAINE_READINESS_KEY"),
    "UKRAINE_SOURCE_CONFIG_KEY": (_PROVIDER_PACKAGE + ".assets", "UKRAINE_SOURCE_CONFIG_KEY"),
    "UKRAINE_STATIC_AGING_INPUTS_KEY": (
        _PROVIDER_PACKAGE + ".assets",
        "UKRAINE_STATIC_AGING_INPUTS_KEY",
    ),
    "REAL_BACKTEST_BUNDLE_CONTRACT_FQN": (
        _PROVIDER_PACKAGE + ".contracts",
        "REAL_BACKTEST_BUNDLE_CONTRACT_FQN",
    ),
    "RealBacktestBundleContract": (_PROVIDER_PACKAGE + ".contracts", "RealBacktestBundleContract"),
    "DemographyRoleProjection": (_PROVIDER_PACKAGE + ".demography", "DemographyRoleProjection"),
    "DemographySourceEvidence": (_PROVIDER_PACKAGE + ".demography", "DemographySourceEvidence"),
    "DemographySourceRequest": (_PROVIDER_PACKAGE + ".demography", "DemographySourceRequest"),
    "HistoricalLayoutRequest": (_PROVIDER_PACKAGE + ".demography", "HistoricalLayoutRequest"),
    "InventorySourceRequest": (_PROVIDER_PACKAGE + ".demography", "InventorySourceRequest"),
    "SourceResolutionRefusalError": (
        _PROVIDER_PACKAGE + ".demography",
        "SourceResolutionRefusalError",
    ),
    "UkraineDemographyArtifacts": (_PROVIDER_PACKAGE + ".demography", "UkraineDemographyArtifacts"),
    "load_demography_artifacts": (_PROVIDER_PACKAGE + ".demography", "load_demography_artifacts"),
    "load_donor_pool": (_PROVIDER_PACKAGE + ".demography", "load_donor_pool"),
    "load_reconciled_targets": (_PROVIDER_PACKAGE + ".demography", "load_reconciled_targets"),
    "load_transition_priors": (_PROVIDER_PACKAGE + ".demography", "load_transition_priors"),
    "UkraineReadinessSummary": (_PROVIDER_PACKAGE + ".shadow", "UkraineReadinessSummary"),
    "UkraineShadowArtifact": (_PROVIDER_PACKAGE + ".shadow", "UkraineShadowArtifact"),
    "UkraineShadowBundle": (_PROVIDER_PACKAGE + ".shadow", "UkraineShadowBundle"),
    "UkraineShadowDiff": (_PROVIDER_PACKAGE + ".shadow", "UkraineShadowDiff"),
    "UkraineSourceSummary": (_PROVIDER_PACKAGE + ".shadow", "UkraineSourceSummary"),
    "compare_ukraine_shadow_bundles": (
        _PROVIDER_PACKAGE + ".shadow",
        "compare_ukraine_shadow_bundles",
    ),
    "load_ukraine_shadow_bundle": (_PROVIDER_PACKAGE + ".shadow", "load_ukraine_shadow_bundle"),
    "UkraineLexPreShardDiff": (_PROVIDER_PACKAGE + ".sharding", "UkraineLexPreShardDiff"),
    "UkraineLexPreShardSummary": (_PROVIDER_PACKAGE + ".sharding", "UkraineLexPreShardSummary"),
    "UkraineLexShardEntry": (_PROVIDER_PACKAGE + ".sharding", "UkraineLexShardEntry"),
    "UkraineLexShardPassSummary": (_PROVIDER_PACKAGE + ".sharding", "UkraineLexShardPassSummary"),
    "compare_lex_pre_shard_summaries": (
        _PROVIDER_PACKAGE + ".sharding",
        "compare_lex_pre_shard_summaries",
    ),
    "infer_lex_snapshot_label": (_PROVIDER_PACKAGE + ".sharding", "infer_lex_snapshot_label"),
    "lex_pre_shard_index": (_PROVIDER_PACKAGE + ".sharding", "lex_pre_shard_index"),
    "lex_pre_shard_pass_name": (_PROVIDER_PACKAGE + ".sharding", "lex_pre_shard_pass_name"),
    "load_lex_pre_shard_summary": (_PROVIDER_PACKAGE + ".sharding", "load_lex_pre_shard_summary"),
    "build_static_aging_state": (_PROVIDER_PACKAGE + ".static_aging", "build_static_aging_state"),
}

_LAZY_MODULE_EXPORTS: dict[str, str] = {
    "assets": _PROVIDER_PACKAGE + ".assets",
    "contracts": _PROVIDER_PACKAGE + ".contracts",
    "demography": _PROVIDER_PACKAGE + ".demography",
    "manifests": _PROVIDER_PACKAGE + ".manifests",
    "models": _PROVIDER_PACKAGE + ".models",
    "shadow": _PROVIDER_PACKAGE + ".shadow",
    "sharding": _PROVIDER_PACKAGE + ".sharding",
    "static_aging": _PROVIDER_PACKAGE + ".static_aging",
}

__all__ = [
    "REAL_BACKTEST_BUNDLE_CONTRACT_FQN",
    "UKRAINE_ASSET_GROUP",
    "UKRAINE_DEMOGRAPHY_DONOR_POOL_KEY",
    "UKRAINE_DEMOGRAPHY_PRIORS_KEY",
    "UKRAINE_DEMOGRAPHY_SOURCE_INVENTORY_KEY",
    "UKRAINE_DEMOGRAPHY_TARGETS_KEY",
    "UKRAINE_NORMALIZED_SOURCES_KEY",
    "UKRAINE_RAW_SOURCES_KEY",
    "UKRAINE_READINESS_KEY",
    "UKRAINE_SOURCE_CONFIG_KEY",
    "UKRAINE_STATIC_AGING_INPUTS_KEY",
    "DemographyRoleProjection",
    "DemographySourceEvidence",
    "DemographySourceRequest",
    "HistoricalLayoutRequest",
    "InventorySourceRequest",
    "RealBacktestBundleContract",
    "SourceResolutionRefusalError",
    "UkraineDemographyArtifacts",
    "UkraineLexPreShardDiff",
    "UkraineLexPreShardSummary",
    "UkraineLexShardEntry",
    "UkraineLexShardPassSummary",
    "UkraineReadinessSummary",
    "UkraineShadowArtifact",
    "UkraineShadowBundle",
    "UkraineShadowDiff",
    "UkraineSourceSummary",
    "build_static_aging_state",
    "compare_lex_pre_shard_summaries",
    "compare_ukraine_shadow_bundles",
    "infer_lex_snapshot_label",
    "lex_pre_shard_index",
    "lex_pre_shard_pass_name",
    "load_demography_artifacts",
    "load_donor_pool",
    "load_lex_pre_shard_summary",
    "load_reconciled_targets",
    "load_transition_priors",
    "load_ukraine_shadow_bundle",
]


def __getattr__(name: str) -> object:
    """Resolve the historical compatibility surface to its original provider."""
    is_module = name in _LAZY_MODULE_EXPORTS
    if is_module:
        module_name = _LAZY_MODULE_EXPORTS[name]
        export_name = name
    elif name in _LAZY_EXPORTS:
        module_name, export_name = _LAZY_EXPORTS[name]
    else:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = import_module(module_name)
    value = module
    if not is_module:
        value = getattr(module, export_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    """List the compatibility surface without importing its providers."""
    return sorted({*globals(), *_LAZY_EXPORTS, *_LAZY_MODULE_EXPORTS})


if TYPE_CHECKING:
    from .assets import (
        UKRAINE_ASSET_GROUP,
        UKRAINE_DEMOGRAPHY_DONOR_POOL_KEY,
        UKRAINE_DEMOGRAPHY_PRIORS_KEY,
        UKRAINE_DEMOGRAPHY_SOURCE_INVENTORY_KEY,
        UKRAINE_DEMOGRAPHY_TARGETS_KEY,
        UKRAINE_NORMALIZED_SOURCES_KEY,
        UKRAINE_RAW_SOURCES_KEY,
        UKRAINE_READINESS_KEY,
        UKRAINE_SOURCE_CONFIG_KEY,
        UKRAINE_STATIC_AGING_INPUTS_KEY,
    )
    from .contracts import REAL_BACKTEST_BUNDLE_CONTRACT_FQN, RealBacktestBundleContract
    from .demography import (
        DemographyRoleProjection,
        DemographySourceEvidence,
        DemographySourceRequest,
        HistoricalLayoutRequest,
        InventorySourceRequest,
        SourceResolutionRefusalError,
        UkraineDemographyArtifacts,
        load_demography_artifacts,
        load_donor_pool,
        load_reconciled_targets,
        load_transition_priors,
    )
    from .shadow import (
        UkraineReadinessSummary,
        UkraineShadowArtifact,
        UkraineShadowBundle,
        UkraineShadowDiff,
        UkraineSourceSummary,
        compare_ukraine_shadow_bundles,
        load_ukraine_shadow_bundle,
    )
    from .sharding import (
        UkraineLexPreShardDiff,
        UkraineLexPreShardSummary,
        UkraineLexShardEntry,
        UkraineLexShardPassSummary,
        compare_lex_pre_shard_summaries,
        infer_lex_snapshot_label,
        lex_pre_shard_index,
        lex_pre_shard_pass_name,
        load_lex_pre_shard_summary,
    )
    from .static_aging import build_static_aging_state
