"""Compatibility surface for the split causal identification engine."""

from __future__ import annotations

import dataclasses as dataclasses
import hashlib as hashlib
from typing import Any, Literal

# Transport, counterfactual and API depend on the previously loaded siblings.
import polisyos.foundry.methods.catalog.causal.id_engine.core as _core
import polisyos.foundry.methods.catalog.causal.id_engine.core as core

# isort: split
import polisyos.foundry.methods.catalog.causal.id_engine.transport as _transport
import polisyos.foundry.methods.catalog.causal.id_engine.transport as transport

# isort: split
import polisyos.foundry.methods.catalog.causal.id_engine.counterfactual as _counterfactual
import polisyos.foundry.methods.catalog.causal.id_engine.counterfactual as counterfactual

# isort: split
import polisyos.foundry.methods.catalog.causal.id_engine.api as _api
import polisyos.foundry.methods.catalog.causal.id_engine.api as api

# isort: split
from .._id_contracts import (
    CtfQuery,
    DistributionRef,
    EstimandAST,
    HedgeCertificate,
    IdentificationResult,
    IdentificationStatus,
    ProofStep,
    RequiredDataSpec,
    SourceDomain,
)
from .core import (
    CausalEdge,
    CausalGraphModel,
    ConditionalInterventionNode,
    CounterfactualNode,
    CrossWorldNode,
    DistributionDomain,
    EdgeMark,
    GraphType,
    ModifiedTreatmentPolicyNode,
    NestedCounterfactualNode,
    ProductNode,
    RatioNode,
    SideCondition,
    SideConditionKind,
    StochasticInterventionNode,
    StochasticPolicy,
    SumNode,
    ancestors,
    c_components,
    canonical_scalar_selection_diagram,
    descendants,
    do_operator,
    extract_bidirected_edges,
    extract_directed_edges,
    find_hedge,
    find_thicket,
    graph_content_sha256,
    id_algorithm,
    id_with_oracle_fallback,
    idc_algorithm,
    induced_subgraph,
    m_separation,
    make_frontdoor_estimand,
    make_z_transport_estimand,
    resolve_s_node_by_adjustment,
    topological_order,
    tr_algorithm,
)
from .core import (
    _c_forest_roots as _c_forest_roots,
)
from .core import (
    _check_hedge_condition as _check_hedge_condition,
)
from .core import (
    _collect_y0_distribution_refs as _collect_y0_distribution_refs,
)
from .core import (
    _dag_g_formula as _dag_g_formula,
)
from .core import (
    _detect_frontdoor_mediator as _detect_frontdoor_mediator,
)
from .core import (
    _dosearch_oracle_needed as _dosearch_oracle_needed,
)
from .core import (
    _internal_proof_step_to_ir as _internal_proof_step_to_ir,
)
from .core import (
    _make_conditional_dist as _make_conditional_dist,
)
from .core import (
    _native_query_admission_issue as _native_query_admission_issue,
)
from .core import (
    _native_query_refusal_result as _native_query_refusal_result,
)
from .core import (
    _oracle_dosearch as _oracle_dosearch,
)
from .core import (
    _oracle_y0 as _oracle_y0,
)
from .core import (
    _pag_id_algorithm as _pag_id_algorithm,
)
from .core import (
    _query_text as _query_text,
)
from .core import (
    _query_var_label as _query_var_label,
)
from .core import (
    _rebind_result_query as _rebind_result_query,
)
from .core import (
    _s_trim_lemma as _s_trim_lemma,
)
from .core import (
    _step5_formula as _step5_formula,
)
from .core import (
    _step6_formula as _step6_formula,
)
from .core import (
    _validate_static_admg as _validate_static_admg,
)
from .core import (
    _validate_static_id_graph as _validate_static_id_graph,
)
from .core import (
    _wrap_root as _wrap_root,
)
from .core import (
    _y0_expression_to_node as _y0_expression_to_node,
)
from .core import (
    _y0_oracle_needed as _y0_oracle_needed,
)
from .core import (
    _z_transport_direct_pass as _z_transport_direct_pass,
)
from .counterfactual import (
    _build_counterfactual_graph as _build_counterfactual_graph,
)
from .counterfactual import (
    _counterfactual_ast as _counterfactual_ast,
)
from .counterfactual import (
    _counterfactual_conflicts as _counterfactual_conflicts,
)
from .counterfactual import (
    _counterfactual_negative_certificate as _counterfactual_negative_certificate,
)
from .counterfactual import (
    _ctf_bidirected_neighbors as _ctf_bidirected_neighbors,
)
from .counterfactual import (
    _ctf_c_components as _ctf_c_components,
)
from .counterfactual import (
    _ctf_choose_merge_target as _ctf_choose_merge_target,
)
from .counterfactual import (
    _ctf_has_same_confounders as _ctf_has_same_confounders,
)
from .counterfactual import (
    _ctf_is_not_self_intervened as _ctf_is_not_self_intervened,
)
from .counterfactual import (
    _ctf_lemma24_holds as _ctf_lemma24_holds,
)
from .counterfactual import (
    _ctf_markov_pillow as _ctf_markov_pillow,
)
from .counterfactual import (
    _ctf_node_base as _ctf_node_base,
)
from .counterfactual import (
    _ctf_node_intervention as _ctf_node_intervention,
)
from .counterfactual import (
    _ctf_node_name as _ctf_node_name,
)
from .counterfactual import (
    _ctf_nodes_attain_same_value as _ctf_nodes_attain_same_value,
)
from .counterfactual import (
    _ctf_nodes_have_same_domain as _ctf_nodes_have_same_domain,
)
from .counterfactual import (
    _ctf_parents as _ctf_parents,
)
from .counterfactual import (
    _ctf_parents_attain_same_values as _ctf_parents_attain_same_values,
)
from .counterfactual import (
    _ctf_reduction_treatment as _ctf_reduction_treatment,
)
from .counterfactual import (
    _ctf_self_intervention_value as _ctf_self_intervention_value,
)
from .counterfactual import (
    _ctf_sort_key as _ctf_sort_key,
)
from .counterfactual import (
    _ctf_world_lookup as _ctf_world_lookup,
)
from .counterfactual import (
    _CtfWorldSpec as _CtfWorldSpec,
)
from .counterfactual import (
    _format_assignment as _format_assignment,
)
from .counterfactual import (
    _format_counterfactual_head as _format_counterfactual_head,
)
from .counterfactual import (
    _format_counterfactual_query_str as _format_counterfactual_query_str,
)
from .counterfactual import (
    _format_cross_world_query_str as _format_cross_world_query_str,
)
from .counterfactual import (
    _has_bidirected_edge as _has_bidirected_edge,
)
from .counterfactual import (
    _infer_reference_intervention as _infer_reference_intervention,
)
from .counterfactual import (
    _make_world_specs as _make_world_specs,
)
from .counterfactual import (
    _merge_counterfactual_nodes as _merge_counterfactual_nodes,
)
from .counterfactual import (
    _normalize_counterfactual_query as _normalize_counterfactual_query,
)
from .counterfactual import (
    _normalized_counterfactual_query_str as _normalized_counterfactual_query_str,
)
from .counterfactual import (
    _NormalizedCtfQuery as _NormalizedCtfQuery,
)
from .counterfactual import (
    _reduce_counterfactual_graph as _reduce_counterfactual_graph,
)
from .counterfactual import (
    _sorted_assignments as _sorted_assignments,
)
from .counterfactual import (
    id_star_algorithm,
    idc_star_algorithm,
)
from .transport import (
    _DYNAMIC_GFORMULA as _DYNAMIC_GFORMULA,
)
from .transport import (
    _JOINT_FACTOR_DECOMPOSE as _JOINT_FACTOR_DECOMPOSE,
)
from .transport import (
    _MULTI_OUTCOME_SHARED_CCOMP as _MULTI_OUTCOME_SHARED_CCOMP,
)
from .transport import (
    _SID_CONDITIONAL as _SID_CONDITIONAL,
)
from .transport import (
    _SID_DAG_POLICY as _SID_DAG_POLICY,
)
from .transport import (
    _SID_POLICY_WRAP as _SID_POLICY_WRAP,
)
from .transport import (
    _SID_SHIFT as _SID_SHIFT,
)
from .transport import (
    _SID_SIGMA_FALLBACK as _SID_SIGMA_FALLBACK,
)
from .transport import (
    SourceDomainSpec,
    augment_with_s_nodes,
    conditional_intervention_id,
    dynamic_intervention_id,
    joint_id_algorithm,
    multi_outcome_id,
    mz_id_algorithm,
    sid_algorithm,
    z_id_algorithm,
)
from .transport import (
    _attempt_sigma_policy_identification as _attempt_sigma_policy_identification,
)
from .transport import (
    _make_policy_estimand_ast as _make_policy_estimand_ast,
)
from .transport import (
    _mz_factorize_by_c_component as _mz_factorize_by_c_component,
)
from .transport import (
    _normalize_source_domains as _normalize_source_domains,
)
from .transport import (
    _policy_metadata as _policy_metadata,
)
from .transport import (
    _policy_side_conditions as _policy_side_conditions,
)
from .transport import (
    _prune_source_domains as _prune_source_domains,
)
from .transport import (
    _resolve_selection_targets as _resolve_selection_targets,
)

# Preserve the established order for consumers of the public export roster.
__all__ = [
    "annotations",
    "core",
    "Any",
    "CausalEdge",
    "CausalGraphModel",
    "ConditionalInterventionNode",
    "CounterfactualNode",
    "CrossWorldNode",
    "CtfQuery",
    "DistributionDomain",
    "DistributionRef",
    "EdgeMark",
    "EstimandAST",
    "GraphType",
    "HedgeCertificate",
    "IdentificationResult",
    "IdentificationStatus",
    "Literal",
    "ModifiedTreatmentPolicyNode",
    "NestedCounterfactualNode",
    "ProductNode",
    "ProofStep",
    "RatioNode",
    "RequiredDataSpec",
    "SideCondition",
    "SideConditionKind",
    "SourceDomain",
    "StochasticInterventionNode",
    "StochasticPolicy",
    "SumNode",
    "ancestors",
    "c_components",
    "canonical_scalar_selection_diagram",
    "dataclasses",
    "descendants",
    "do_operator",
    "extract_bidirected_edges",
    "extract_directed_edges",
    "find_hedge",
    "find_thicket",
    "graph_content_sha256",
    "hashlib",
    "id_algorithm",
    "id_with_oracle_fallback",
    "idc_algorithm",
    "induced_subgraph",
    "m_separation",
    "make_frontdoor_estimand",
    "make_z_transport_estimand",
    "resolve_s_node_by_adjustment",
    "topological_order",
    "tr_algorithm",
    "transport",
    "SourceDomainSpec",
    "augment_with_s_nodes",
    "conditional_intervention_id",
    "dynamic_intervention_id",
    "joint_id_algorithm",
    "multi_outcome_id",
    "mz_id_algorithm",
    "sid_algorithm",
    "z_id_algorithm",
    "counterfactual",
    "id_star_algorithm",
    "idc_star_algorithm",
    "api",
]
