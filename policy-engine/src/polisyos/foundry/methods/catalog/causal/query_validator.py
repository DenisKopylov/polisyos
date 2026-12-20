"""CausalQueryValidator — pre-flight validation of causal queries.

Validates a (graph, EstimandAST, DataKnowledgeBase?) triple before
identification and estimation begin. Returns a structured QueryValidationReport.

Design mirrors SchemaResolver: plain Python class, lazy imports, no @foundry_method.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from polisyos.ir.analytics.query_validation_report import (
    QueryValidationReport,
    ValidationError,
    ValidationWarning,
)

if TYPE_CHECKING:
    from polisyos.ir.analytics.causal import ProofBundle
    from polisyos.ir.analytics.causal_graph import CausalGraphModel
    from polisyos.ir.analytics.dynamic_causal_semantics import ForecastInterventionQuery
    from polisyos.ir.analytics.estimand import EstimandAST
    from polisyos.ir.analytics.knowledge_base import DataKnowledgeBase
    from polisyos.ir.analytics.recourse_manifold import (
        InterventionCostManifold,
        OptimalRecourseInterventionQuery,
    )


# ---------------------------------------------------------------------------
# Thresholds
# ---------------------------------------------------------------------------

_SMALL_SAMPLE_THRESHOLD: int = 100
_INFEASIBLE_SCORE_THRESHOLD: float = 0.3
_PARTIAL_SCORE_THRESHOLD: float = 1.0

# Heuristic pattern for S-node variable names added by tr_algorithm
_S_NODE_PATTERN: re.Pattern[str] = re.compile(r"^S(_\w+)?$")


# ---------------------------------------------------------------------------
# Validator
# ---------------------------------------------------------------------------


class CausalQueryValidator:
    """Validates a causal query against a graph and (optionally) a knowledge base.

    Checks performed:

    F2 structural (always):
      - Graph acyclicity for directed edges
      - treatment / outcome ∈ graph.nodes
      - treatment ≠ outcome
      - all EstimandAST variables ∈ graph.nodes (catches dangling S-nodes)

    F2 + F3 KB-gated (only when knowledge_base is provided):
      - required_datasets() ⊆ KB.all_dataset_refs()
      - domain labels in DistributionRefs consistent with KB entries
      - SideCondition feasibility per variable coverage in KB
      - overall KB feasibility score
      - sample-size warnings per DatasetEntry
    """

    def validate(
        self,
        graph: CausalGraphModel,
        estimand_ast: EstimandAST,
        knowledge_base: DataKnowledgeBase | None = None,
        proof_bundle: ProofBundle | None = None,
    ) -> QueryValidationReport:
        """Run all validation checks and return a structured report.

        Args:
            graph: Causal graph (DAG / CPDAG / PAG).
            estimand_ast: Symbolic estimand produced by the identification engine.
            knowledge_base: Optional data registry. If omitted, only structural
                checks (F2) are performed.

        Returns:
            QueryValidationReport with is_valid=True iff no errors were found.
        """
        errors: list[ValidationError] = []
        warnings: list[ValidationWarning] = []

        # F2 — structural checks (always)
        self._check_graph_acyclicity(graph, errors, warnings)
        self._check_treatment_in_graph(graph, estimand_ast, errors)
        self._check_outcome_in_graph(graph, estimand_ast, errors)
        self._check_treatment_not_equals_outcome(estimand_ast, errors)
        self._check_all_vars_in_graph(graph, estimand_ast, warnings)
        self._check_operator_contracts(estimand_ast, proof_bundle, errors, warnings)

        # F2 + F3 — KB-gated checks
        if knowledge_base is not None:
            self._check_datasets_present(estimand_ast, knowledge_base, errors)
            self._check_domain_labels_consistent(estimand_ast, knowledge_base, warnings)
            self._check_side_condition_feasibility(estimand_ast, knowledge_base, warnings)
            self._check_kb_coverage(estimand_ast, knowledge_base, errors, warnings)
            self._check_sample_sizes(knowledge_base, warnings)

        return QueryValidationReport(
            is_valid=len(errors) == 0,
            errors=tuple(errors),
            warnings=tuple(warnings),
            query_str=estimand_ast.query_str if hasattr(estimand_ast, "query_str") else "",
            checked_at=datetime.now(tz=UTC).isoformat(),
        )

    def validate_optimal_recourse_query(
        self,
        graph: CausalGraphModel,
        query: OptimalRecourseInterventionQuery,
        manifold: InterventionCostManifold,
        proof_bundle: ProofBundle | None = None,
    ) -> QueryValidationReport:
        """Validate the Stage 13.4 recourse query surface against graph/manifold contracts."""
        errors: list[ValidationError] = []
        warnings: list[ValidationWarning] = []

        self._check_graph_acyclicity(graph, errors, warnings)
        if query.target_outcome not in graph.nodes:
            errors.append(
                ValidationError(
                    code="RECOURSE_OUTCOME_MISSING",
                    message=(
                        f"Recourse target outcome '{query.target_outcome}' is not in the graph nodes."
                    ),
                    context={"variable": query.target_outcome},
                )
            )

        query_mutable = set(query.mutable_nodes)
        query_immutable = set(query.immutable_nodes)
        manifold_mutable = set(manifold.mutable_nodes)
        manifold_immutable = set(manifold.immutable_nodes)

        missing_query_nodes = sorted((query_mutable | query_immutable) - set(graph.nodes))
        if missing_query_nodes:
            errors.append(
                ValidationError(
                    code="RECOURSE_NODE_MISSING",
                    message="Recourse mutable/immutable nodes must be present in the graph.",
                    context={"missing_nodes": missing_query_nodes},
                )
            )
        if query_mutable - manifold_mutable:
            errors.append(
                ValidationError(
                    code="RECOURSE_MUTABLE_SCOPE_MISMATCH",
                    message="Query mutable_nodes must be covered by the intervention cost manifold.",
                    context={"missing_from_manifold": sorted(query_mutable - manifold_mutable)},
                )
            )
        if query_immutable - manifold_immutable:
            warnings.append(
                ValidationWarning(
                    code="RECOURSE_IMMUTABLE_SCOPE_MISMATCH",
                    message="Query immutable_nodes are not fully declared on the intervention cost manifold.",
                    context={"missing_from_manifold": sorted(query_immutable - manifold_immutable)},
                )
            )
        if query.semantics is not manifold.semantics:
            errors.append(
                ValidationError(
                    code="RECOURSE_SEMANTICS_MISMATCH",
                    message="Recourse query semantics must match the intervention cost manifold.",
                    context={
                        "query_semantics": query.semantics.value,
                        "manifold_semantics": manifold.semantics.value,
                    },
                )
            )
        if proof_bundle is not None and str(proof_bundle.readiness_cap) == "PROOF_ONLY":
            warnings.append(
                ValidationWarning(
                    code="RECOURSE_PROOF_ONLY",
                    message=(
                        "The recourse proof surface is capped at PROOF_ONLY; treat the query as "
                        "frontier/research-only even if the solver returns a candidate action."
                    ),
                    context={
                        "kill_rule_decision": getattr(proof_bundle, "kill_rule_decision", None),
                        "complexity_class": getattr(proof_bundle, "complexity_class", None),
                    },
                )
            )

        return QueryValidationReport(
            is_valid=len(errors) == 0,
            errors=tuple(errors),
            warnings=tuple(warnings),
            query_str=f"recourse:{query.target_outcome}",
            checked_at=datetime.now(tz=UTC).isoformat(),
        )

    def validate_forecast_intervention_query(
        self,
        graph: CausalGraphModel,
        query: ForecastInterventionQuery,
        knowledge_base: DataKnowledgeBase | None = None,
        proof_bundle: ProofBundle | None = None,
    ) -> QueryValidationReport:
        """Validate the forecast-as-treatment query surface before proof-kernel use."""

        from polisyos.ir.analytics.dynamic_causal_semantics import (
            ForecastSemanticsClass,
            ForecastUpdateOperatorKind,
        )

        errors: list[ValidationError] = []
        warnings: list[ValidationWarning] = []
        graph_nodes = set(graph.nodes)

        self._check_graph_acyclicity(graph, errors, warnings)

        if query.message_var not in graph_nodes:
            errors.append(
                ValidationError(
                    code="FORECAST_MESSAGE_NODE_MISSING",
                    message="Forecast message_var must be present in the graph.",
                    context={"message_var": query.message_var, "graph_nodes": sorted(graph_nodes)},
                )
            )
        if query.expectation_target not in graph_nodes:
            errors.append(
                ValidationError(
                    code="FORECAST_EXPECTATION_NODE_MISSING",
                    message="Forecast expectation_target must be present in the graph.",
                    context={"expectation_target": query.expectation_target},
                )
            )
        if query.outcome_target not in graph_nodes:
            errors.append(
                ValidationError(
                    code="FORECAST_OUTCOME_NODE_MISSING",
                    message="Forecast outcome_target must be present in the graph.",
                    context={"outcome_target": query.outcome_target},
                )
            )
        if (
            query.message_var in graph_nodes
            and query.expectation_target in graph_nodes
            and not _has_directed_edge(graph, query.message_var, query.expectation_target)
        ):
            errors.append(
                ValidationError(
                    code="FORECAST_EXPECTATION_EDGE_MISSING",
                    message=(
                        "Forecast-as-treatment requires the public message to be an allowed "
                        "cause of the post-announcement expectation process."
                    ),
                    context={
                        "message_var": query.message_var,
                        "expectation_target": query.expectation_target,
                    },
                )
            )
        if query.pre_announcement_window is None or query.post_announcement_window is None:
            errors.append(
                ValidationError(
                    code="FORECAST_WINDOW_MISSING",
                    message=(
                        "Forecast intervention queries require explicit pre- and "
                        "post-announcement windows."
                    ),
                    context={
                        "has_pre_window": query.pre_announcement_window is not None,
                        "has_post_window": query.post_announcement_window is not None,
                    },
                )
            )
        if (
            query.update_operator_kind is ForecastUpdateOperatorKind.UNKNOWN
            and query.decomposition_method is None
        ):
            errors.append(
                ValidationError(
                    code="FORECAST_UPDATE_OR_DECOMPOSITION_MISSING",
                    message=(
                        "Forecast intervention queries must declare either a belief update "
                        "operator or a recognized decomposition design."
                    ),
                    context={"update_operator_kind": query.update_operator_kind.value},
                )
            )
        if (
            query.hard_actions_same_window
            and query.semantics_class is not ForecastSemanticsClass.HYBRID
        ):
            errors.append(
                ValidationError(
                    code="FORECAST_HARD_ACTION_REQUIRES_HYBRID",
                    message=(
                        "A simultaneous hard policy action in the announcement window requires "
                        "semantics_class='hybrid'."
                    ),
                    context={"hard_actions_same_window": list(query.hard_actions_same_window)},
                )
            )
        if query.positivity_claimed is False:
            errors.append(
                ValidationError(
                    code="FORECAST_POSITIVITY_FAILED",
                    message="Forecast contrast support/positivity is explicitly marked failed.",
                    context={"message_var": query.message_var},
                )
            )
        elif query.positivity_claimed is None:
            warnings.append(
                ValidationWarning(
                    code="FORECAST_SUPPORT_UNVERIFIED",
                    message=(
                        "Forecast contrast support was not declared; certification should remain "
                        "oracle/frontier unless a support witness is attached."
                    ),
                    context={"message_var": query.message_var},
                )
            )
        if (
            query.continuous_time or query.event_history_required
        ) and query.censoring_assessed is not True:
            warnings.append(
                ValidationWarning(
                    code="FORECAST_CENSORING_UNVERIFIED",
                    message=(
                        "Continuous-time/event-history forecast queries should carry censoring "
                        "validity checks before claiming theorem-backed identification."
                    ),
                    context={"continuous_time": query.continuous_time},
                )
            )
        if knowledge_base is not None and query.required_observables:
            available = {
                variable
                for dataset in knowledge_base.datasets
                for variable in getattr(dataset, "variables", ())
            }
            missing = sorted(set(query.required_observables) - available)
            if missing:
                errors.append(
                    ValidationError(
                        code="FORECAST_OBSERVABLES_MISSING",
                        message=(
                            "Required forecast-intervention observables are absent from the "
                            "knowledge base."
                        ),
                        context={"missing_observables": missing},
                    )
                )
        _check_forecast_proof_bundle(query, proof_bundle, errors, warnings)

        return QueryValidationReport(
            is_valid=len(errors) == 0,
            errors=tuple(errors),
            warnings=tuple(warnings),
            query_str=query.query_str,
            checked_at=datetime.now(tz=UTC).isoformat(),
        )

    # ------------------------------------------------------------------
    # F2 structural checks
    # ------------------------------------------------------------------

    def _check_graph_acyclicity(
        self,
        graph: CausalGraphModel,
        errors: list[ValidationError],
        warnings: list[ValidationWarning],
    ) -> None:
        """Check that the directed subgraph contains no cycles."""
        from polisyos.foundry.methods.catalog.causal.admg_ops import topological_order
        from polisyos.ir.analytics.causal_graph import GraphType

        try:
            topological_order(graph)
        except ValueError as exc:
            detail = str(exc)
            if graph.graph_type is GraphType.DAG:
                errors.append(
                    ValidationError(
                        code="GRAPH_CYCLE",
                        message=(
                            "DAG contains a directed cycle in its contemporaneous edges. "
                            "Identification requires an acyclic graph."
                        ),
                        context={"detail": detail, "graph_type": graph.graph_type.value},
                    )
                )
            else:
                # CPDAG / PAG — orientation is uncertain; cycle may not be real
                warnings.append(
                    ValidationWarning(
                        code="GRAPH_CYCLE",
                        message=(
                            f"{graph.graph_type.value.upper()} contains a directed cycle in its "
                            "contemporaneous edges. For PAG/CPDAG this may reflect uncertain "
                            "orientation; verify the graph before proceeding."
                        ),
                        context={"detail": detail, "graph_type": graph.graph_type.value},
                    )
                )

    def _check_treatment_in_graph(
        self,
        graph: CausalGraphModel,
        estimand_ast: EstimandAST,
        errors: list[ValidationError],
    ) -> None:
        treatment = getattr(estimand_ast, "treatment", None)
        if treatment and treatment not in graph.nodes:
            errors.append(
                ValidationError(
                    code="TREATMENT_MISSING",
                    message=f"Treatment variable '{treatment}' is not in the graph nodes.",
                    context={"variable": treatment, "graph_nodes": sorted(graph.nodes)},
                )
            )

    def _check_outcome_in_graph(
        self,
        graph: CausalGraphModel,
        estimand_ast: EstimandAST,
        errors: list[ValidationError],
    ) -> None:
        outcome = getattr(estimand_ast, "outcome", None)
        if outcome and outcome not in graph.nodes:
            errors.append(
                ValidationError(
                    code="OUTCOME_MISSING",
                    message=f"Outcome variable '{outcome}' is not in the graph nodes.",
                    context={"variable": outcome, "graph_nodes": sorted(graph.nodes)},
                )
            )

    def _check_treatment_not_equals_outcome(
        self,
        estimand_ast: EstimandAST,
        errors: list[ValidationError],
    ) -> None:
        treatment = getattr(estimand_ast, "treatment", None)
        outcome = getattr(estimand_ast, "outcome", None)
        if treatment and outcome and treatment == outcome:
            errors.append(
                ValidationError(
                    code="TREATMENT_EQUALS_OUTCOME",
                    message=(
                        f"Treatment and outcome refer to the same variable '{treatment}'. "
                        "A variable cannot cause itself."
                    ),
                    context={"variable": treatment},
                )
            )

    def _check_all_vars_in_graph(
        self,
        graph: CausalGraphModel,
        estimand_ast: EstimandAST,
        warnings: list[ValidationWarning],
    ) -> None:
        """Warn for every estimand variable that is absent from the graph.

        S-node variables (matching ``^S(_\\w+)?$``) get the more specific
        code ``S_NODE_DANGLING`` for clearer transportability debugging.
        """
        all_vars: tuple[str, ...] = getattr(estimand_ast, "all_variables", ())
        graph_nodes = set(graph.nodes)
        for var in sorted(all_vars):
            if var not in graph_nodes:
                code = "S_NODE_DANGLING" if _S_NODE_PATTERN.match(var) else "UNKNOWN_VARIABLE"
                warnings.append(
                    ValidationWarning(
                        code=code,
                        message=(
                            f"Variable '{var}' appears in the estimand but is not in the graph."
                        ),
                        context={"variable": var},
                    )
                )

    # ------------------------------------------------------------------
    # F2 KB-gated structural checks
    # ------------------------------------------------------------------

    def _check_datasets_present(
        self,
        estimand_ast: EstimandAST,
        knowledge_base: DataKnowledgeBase,
        errors: list[ValidationError],
    ) -> None:
        """Verify every required dataset_ref is registered in the KB."""
        known = set(knowledge_base.all_dataset_refs())
        required: list[str] = (
            estimand_ast.required_datasets() if hasattr(estimand_ast, "required_datasets") else []
        )
        for ref in required:
            if ref not in known:
                errors.append(
                    ValidationError(
                        code="DATASET_MISSING",
                        message=(
                            f"Dataset '{ref}' is required by the estimand but not found "
                            "in the knowledge base."
                        ),
                        context={"dataset_ref": ref, "available_refs": sorted(known)},
                    )
                )

    def _check_domain_labels_consistent(
        self,
        estimand_ast: EstimandAST,
        knowledge_base: DataKnowledgeBase,
        warnings: list[ValidationWarning],
    ) -> None:
        """Warn when a DistributionRef's domain disagrees with its matched KB entry."""
        dist_refs = (
            estimand_ast.collect_distribution_refs()
            if hasattr(estimand_ast, "collect_distribution_refs")
            else []
        )
        # Build a lookup: dataset_ref → domain from KB
        kb_domain: dict[str, str] = {
            entry.dataset_ref: entry.domain.value for entry in knowledge_base.datasets
        }
        seen: set[tuple[str, str]] = set()  # avoid duplicate warnings
        for dr in dist_refs:
            ref = dr.dataset_ref
            if ref is None or ref not in kb_domain:
                continue
            key = (ref, dr.domain.value)
            if key in seen:
                continue
            seen.add(key)
            if kb_domain[ref] != dr.domain.value:
                warnings.append(
                    ValidationWarning(
                        code="DOMAIN_MISMATCH",
                        message=(
                            f"DistributionRef uses domain='{dr.domain.value}' for dataset "
                            f"'{ref}', but the KB entry has domain='{kb_domain[ref]}'."
                        ),
                        context={
                            "dataset_ref": ref,
                            "estimand_domain": dr.domain.value,
                            "kb_domain": kb_domain[ref],
                        },
                    )
                )

    # ------------------------------------------------------------------
    # F3 feasibility checks
    # ------------------------------------------------------------------

    def _check_side_condition_feasibility(
        self,
        estimand_ast: EstimandAST,
        knowledge_base: DataKnowledgeBase,
        warnings: list[ValidationWarning],
    ) -> None:
        """Check data sufficiency for each SideCondition in the estimand."""
        from polisyos.ir.analytics.estimand import SideConditionKind

        treatment = getattr(estimand_ast, "treatment", "")

        # Collect all side conditions: top-level + per-DistributionRef
        side_conditions: list = list(getattr(estimand_ast, "side_conditions", ()))
        dist_refs = (
            estimand_ast.collect_distribution_refs()
            if hasattr(estimand_ast, "collect_distribution_refs")
            else []
        )
        for dr in dist_refs:
            side_conditions.extend(dr.side_conditions)

        # For POSITIVITY/OVERLAP/CONSISTENCY: check treatment var coverage in KB
        treatment_covered = _treatment_covered_in_kb(treatment, knowledge_base)

        emitted_positivity = False
        emitted_support = False
        emitted_consistency = False
        for sc in side_conditions:
            if sc.kind in (SideConditionKind.POSITIVITY, SideConditionKind.OVERLAP):
                if sc.kind is SideConditionKind.POSITIVITY and not emitted_support:
                    assigned = sorted(
                        {
                            (name, value)
                            for distribution in dist_refs
                            for name, value in distribution.conditioning_values
                            if name in sc.variables
                        }
                    )
                    warnings.append(
                        ValidationWarning(
                            code="POSITIVITY_SUPPORT_UNVERIFIED",
                            message=(
                                "The knowledge base records variable coverage but has no "
                                "support witness for the assigned conditioning values."
                            ),
                            context={
                                "variables": list(sc.variables),
                                "conditioning_values": [
                                    {"variable": name, "value": value} for name, value in assigned
                                ],
                            },
                        )
                    )
                    emitted_support = True
                if not emitted_positivity and not treatment_covered:
                    warnings.append(
                        ValidationWarning(
                            code="POSITIVITY_DATA_ABSENT",
                            message=(
                                f"SideCondition '{sc.kind.value}' requires treatment "
                                f"variable '{treatment}' to be present in a source-domain "
                                "dataset, but no matching entry was found in the knowledge base."
                            ),
                            context={"treatment": treatment, "side_condition": sc.kind.value},
                        )
                    )
                    emitted_positivity = True

            elif sc.kind is SideConditionKind.CONSISTENCY:
                if not emitted_consistency and not treatment_covered:
                    warnings.append(
                        ValidationWarning(
                            code="CONSISTENCY_DATA_ABSENT",
                            message=(
                                f"SideCondition 'consistency' requires treatment variable "
                                f"'{treatment}' to be present in the knowledge base."
                            ),
                            context={"treatment": treatment},
                        )
                    )
                    emitted_consistency = True

            # SUTVA / NO_INTERFERENCE / TIME_STATIONARITY / EXCLUSION_RESTRICTION
            # are design assumptions — no data check needed; no warnings emitted.

    def _check_kb_coverage(
        self,
        estimand_ast: EstimandAST,
        knowledge_base: DataKnowledgeBase,
        errors: list[ValidationError],
        warnings: list[ValidationWarning],
    ) -> None:
        """Check overall feasibility score from the KB."""
        score, missing_refs = knowledge_base.score_estimand(estimand_ast)

        if score < _INFEASIBLE_SCORE_THRESHOLD:
            errors.append(
                ValidationError(
                    code="KB_INFEASIBLE",
                    message=(
                        f"Knowledge base feasibility score {score:.2f} is below the minimum "
                        f"threshold {_INFEASIBLE_SCORE_THRESHOLD:.2f}. The estimand cannot be "
                        "estimated from the available data."
                    ),
                    context={
                        "feasibility_score": score,
                        "missing_dataset_refs": missing_refs,
                    },
                )
            )
        elif score < _PARTIAL_SCORE_THRESHOLD:
            warnings.append(
                ValidationWarning(
                    code="KB_PARTIAL",
                    message=(
                        f"Knowledge base feasibility score {score:.2f} < 1.0. Some distributions "
                        "required by the estimand are only partially covered or available as "
                        "proxy data."
                    ),
                    context={
                        "feasibility_score": score,
                        "missing_dataset_refs": missing_refs,
                    },
                )
            )

    def _check_sample_sizes(
        self,
        knowledge_base: DataKnowledgeBase,
        warnings: list[ValidationWarning],
    ) -> None:
        """Warn for datasets whose sample size is below the minimum threshold."""
        for entry in knowledge_base.datasets:
            if entry.n_obs is not None and entry.n_obs < _SMALL_SAMPLE_THRESHOLD:
                warnings.append(
                    ValidationWarning(
                        code="SMALL_SAMPLE",
                        message=(
                            f"Dataset '{entry.dataset_ref}' has only {entry.n_obs} observations "
                            f"(minimum recommended: {_SMALL_SAMPLE_THRESHOLD}). Estimates may be "
                            "unreliable."
                        ),
                        context={
                            "dataset_ref": entry.dataset_ref,
                            "n_obs": entry.n_obs,
                            "threshold": _SMALL_SAMPLE_THRESHOLD,
                        },
                    )
                )

    def _check_operator_contracts(
        self,
        estimand_ast: EstimandAST,
        proof_bundle: ProofBundle | None,
        errors: list[ValidationError],
        warnings: list[ValidationWarning],
    ) -> None:
        """Validate operator-valued estimand scaffolding before compilation."""

        operator_targets = _collect_operator_targets(estimand_ast.root)
        operator_applies = _collect_operator_applies(estimand_ast.root)
        if not operator_targets and not operator_applies:
            return

        allowed_scopes: dict[str, set[str]] = {
            "conditional_mean_embedding_operator": {"backdoor", "frontdoor", "iv", "proximal"},
            "counterfactual_probe_operator": {"backdoor", "frontdoor"},
            "policy_derivative_operator": set(),
        }

        for node in operator_targets:
            if node.probe_space_ref.kind == "rkhs" and not node.probe_space_ref.kernel_ref:
                errors.append(
                    ValidationError(
                        code="OPERATOR_KERNEL_MISSING",
                        message=(
                            "Operator-valued targets with RKHS probe spaces require "
                            "`probe_space_ref.kernel_ref`."
                        ),
                        context={"space_id": node.probe_space_ref.space_id},
                    )
                )
            if node.codomain_space_ref.kind == "rkhs" and not node.codomain_space_ref.kernel_ref:
                errors.append(
                    ValidationError(
                        code="OPERATOR_CODOMAIN_KERNEL_MISSING",
                        message=(
                            "Operator-valued targets with RKHS codomain spaces require "
                            "`codomain_space_ref.kernel_ref`."
                        ),
                        context={"space_id": node.codomain_space_ref.space_id},
                    )
                )
            if node.probe_space_ref.bounded_evaluation is False:
                errors.append(
                    ValidationError(
                        code="OPERATOR_UNBOUNDED_PROBE_SPACE",
                        message=(
                            "Operator-valued targets require probe spaces with bounded "
                            "evaluation for the current compiler scaffold."
                        ),
                        context={"space_id": node.probe_space_ref.space_id},
                    )
                )
            if node.operator_regularization is None:
                warnings.append(
                    ValidationWarning(
                        code="OPERATOR_REGULARIZATION_MISSING",
                        message=(
                            "Operator-valued target does not declare `operator_regularization`; "
                            "rate guarantees will remain under-specified."
                        ),
                        context={"operator_semantics": node.operator_semantics},
                    )
                )
            if (
                node.operator_semantics == "conditional_mean_embedding_operator"
                and node.probe_space_ref.characteristic is not True
            ):
                warnings.append(
                    ValidationWarning(
                        code="OPERATOR_CHARACTERISTIC_PROBE_RECOMMENDED",
                        message=(
                            "Conditional mean embedding operators are safest with a "
                            "characteristic probe-space kernel."
                        ),
                        context={"space_id": node.probe_space_ref.space_id},
                    )
                )
            if (
                node.operator_semantics
                in {
                    "conditional_mean_embedding_operator",
                    "counterfactual_probe_operator",
                }
                and node.codomain_space_ref.universal is False
            ):
                warnings.append(
                    ValidationWarning(
                        code="OPERATOR_CODOMAIN_UNIVERSALITY_MISSING",
                        message=(
                            "The selected codomain space is not marked universal; "
                            "approximation guarantees may degrade."
                        ),
                        context={"space_id": node.codomain_space_ref.space_id},
                    )
                )
            if node.identification_scope not in allowed_scopes.get(node.operator_semantics, set()):
                errors.append(
                    ValidationError(
                        code="OPERATOR_SCOPE_UNSUPPORTED",
                        message=(
                            f"operator_semantics='{node.operator_semantics}' is not currently "
                            f"supported for identification_scope='{node.identification_scope}'."
                        ),
                        context={
                            "operator_semantics": node.operator_semantics,
                            "identification_scope": node.identification_scope,
                        },
                    )
                )

        if getattr(estimand_ast, "object_kind", "scalar") == "operator":
            if proof_bundle is None:
                warnings.append(
                    ValidationWarning(
                        code="OPERATOR_LIFT_REQUIRES_PROOF",
                        message=(
                            "Full operator targets require a ProofBundle with a uniform probe-class "
                            "contract before B-layer compilation can claim a whole-space lift."
                        ),
                        context={"object_kind": estimand_ast.object_kind},
                    )
                )
            elif not proof_bundle.operator_lift_allowed:
                errors.append(
                    ValidationError(
                        code="OPERATOR_LIFT_UNCERTIFIED",
                        message=(
                            "The provided ProofBundle does not certify operator lift for the "
                            "requested probe class. Compile an audit-basis `operator_apply` "
                            "query instead."
                        ),
                        context={
                            "operator_lift_scope": proof_bundle.operator_lift_scope,
                            "failure_reason": proof_bundle.operator_lift_failure_reason,
                        },
                    )
                )
            elif not proof_bundle.uniform_probe_class_ref:
                warnings.append(
                    ValidationWarning(
                        code="OPERATOR_PROBE_CLASS_MISSING",
                        message=(
                            "The ProofBundle allows operator lift but does not declare "
                            "`uniform_probe_class_ref`; audit replay will be weaker."
                        ),
                        context={"operator_lift_scope": proof_bundle.operator_lift_scope},
                    )
                )

        for node in operator_applies:
            if not node.probe_ref.strip():
                errors.append(
                    ValidationError(
                        code="OPERATOR_PROBE_REF_EMPTY",
                        message="Operator applications require a non-empty `probe_ref`.",
                        context={},
                    )
                )


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------


def _treatment_covered_in_kb(treatment: str, knowledge_base: DataKnowledgeBase) -> bool:
    """Return True if treatment variable appears in any source-domain KB dataset."""
    if not treatment:
        return True  # no treatment to check
    from polisyos.ir.analytics.estimand import DistributionDomain

    for entry in knowledge_base.datasets:
        if entry.domain is DistributionDomain.SOURCE and treatment in entry.variables:
            return True
    return False


def _has_directed_edge(graph: CausalGraphModel, src: str, dst: str) -> bool:
    from polisyos.ir.analytics.causal_graph import EdgeMark

    return any(
        edge.src == src
        and edge.dst == dst
        and edge.mark_src is EdgeMark.TAIL
        and edge.mark_dst is EdgeMark.ARROW
        for edge in graph.edges
    )


def _check_forecast_proof_bundle(
    query: ForecastInterventionQuery,
    proof_bundle: ProofBundle | None,
    errors: list[ValidationError],
    warnings: list[ValidationWarning],
) -> None:
    if proof_bundle is None:
        warnings.append(
            ValidationWarning(
                code="FORECAST_PROOF_BUNDLE_MISSING",
                message=(
                    "Forecast intervention validation ran without a ProofBundle; only query "
                    "shape was checked."
                ),
                context={},
            )
        )
        return
    dynamic_semantics = proof_bundle.dynamic_semantics
    if dynamic_semantics is None or dynamic_semantics.forecast_intervention is None:
        warnings.append(
            ValidationWarning(
                code="FORECAST_DYNAMIC_SEMANTICS_MISSING",
                message=(
                    "The provided ProofBundle does not carry a forecast_intervention dynamic "
                    "attachment."
                ),
                context={"proof_status": proof_bundle.proof_status},
            )
        )
        return
    attachment = dynamic_semantics.forecast_intervention
    if attachment.announcement_node != query.message_var:
        errors.append(
            ValidationError(
                code="FORECAST_PROOF_MESSAGE_MISMATCH",
                message="Forecast proof attachment announcement_node does not match the query.",
                context={
                    "query_message_var": query.message_var,
                    "proof_announcement_node": attachment.announcement_node,
                },
            )
        )
    if attachment.intervention_time != query.announcement_time:
        errors.append(
            ValidationError(
                code="FORECAST_PROOF_TIME_MISMATCH",
                message="Forecast proof attachment intervention_time does not match the query.",
                context={
                    "query_announcement_time": query.announcement_time,
                    "proof_intervention_time": attachment.intervention_time,
                },
            )
        )
    if attachment.semantics_class is not query.semantics_class:
        errors.append(
            ValidationError(
                code="FORECAST_PROOF_SEMANTICS_MISMATCH",
                message="Forecast proof attachment semantics_class does not match the query.",
                context={
                    "query_semantics_class": query.semantics_class.value,
                    "proof_semantics_class": attachment.semantics_class.value,
                },
            )
        )
    if attachment.proof_status == "oracle_needed":
        warnings.append(
            ValidationWarning(
                code="FORECAST_PROOF_ORACLE_NEEDED",
                message=("Forecast proof attachment is still at the oracle/frontier boundary."),
                context={"implementation_coverage": proof_bundle.implementation_coverage},
            )
        )
    elif attachment.proof_status == "non_identified":
        errors.append(
            ValidationError(
                code="FORECAST_PROOF_NON_IDENTIFIED",
                message="Forecast proof attachment marks the intervention as non-identified.",
                context={"blocking_reasons": list(attachment.blocking_reasons)},
            )
        )


def _collect_operator_targets(node) -> list:
    from polisyos.ir.analytics.estimand import (
        ConditionalInterventionNode,
        CounterfactualNode,
        CrossWorldNode,
        CtfInterventionNode,
        DistributionLawNode,
        DistributionRef,
        EdgeInterventionNode,
        ExpectationNode,
        IntegralNode,
        ModifiedTreatmentPolicyNode,
        NestedCounterfactualNode,
        NuisanceNode,
        OperatorApplyNode,
        OperatorTargetNode,
        PathSpecificNode,
        ProductNode,
        ProxyAdjustmentNode,
        RatioNode,
        RecoveredDistNode,
        StochasticInterventionNode,
        SumNode,
    )

    if isinstance(node, OperatorTargetNode):
        return [node]
    if isinstance(node, OperatorApplyNode):
        return _collect_operator_targets(node.operator)
    if isinstance(node, SumNode):
        return _collect_operator_targets(node.operand)
    if isinstance(node, ProductNode):
        collected: list = []
        for factor in node.factors:
            collected.extend(_collect_operator_targets(factor))
        return collected
    if isinstance(node, RatioNode):
        return _collect_operator_targets(node.numerator) + _collect_operator_targets(
            node.denominator
        )
    if isinstance(node, IntegralNode):
        return _collect_operator_targets(node.operand)
    if isinstance(node, EdgeInterventionNode):
        return _collect_operator_targets(node.inner_node) if node.inner_node is not None else []
    if isinstance(node, ModifiedTreatmentPolicyNode):
        return _collect_operator_targets(node.inner_node) if node.inner_node is not None else []
    if isinstance(
        node, (StochasticInterventionNode, ConditionalInterventionNode, ProxyAdjustmentNode)
    ):
        return _collect_operator_targets(node.inner_do_node)
    if isinstance(node, NestedCounterfactualNode):
        return _collect_operator_targets(node.inner_counterfactual)
    if isinstance(node, CrossWorldNode):
        collected = []
        for world in node.worlds:
            collected.extend(_collect_operator_targets(world))
        return collected
    if isinstance(node, CtfInterventionNode):
        return _collect_operator_targets(node.ctf_context)
    if isinstance(
        node,
        (
            DistributionRef,
            NuisanceNode,
            ExpectationNode,
            DistributionLawNode,
            PathSpecificNode,
            RecoveredDistNode,
            CounterfactualNode,
        ),
    ):
        return []
    return []


def _collect_operator_applies(node) -> list:
    from polisyos.ir.analytics.estimand import (
        ConditionalInterventionNode,
        CounterfactualNode,
        CrossWorldNode,
        CtfInterventionNode,
        DistributionLawNode,
        DistributionRef,
        EdgeInterventionNode,
        ExpectationNode,
        IntegralNode,
        ModifiedTreatmentPolicyNode,
        NestedCounterfactualNode,
        NuisanceNode,
        OperatorApplyNode,
        PathSpecificNode,
        ProductNode,
        ProxyAdjustmentNode,
        RatioNode,
        RecoveredDistNode,
        StochasticInterventionNode,
        SumNode,
    )

    if isinstance(node, OperatorApplyNode):
        return [node, *_collect_operator_applies(node.operator)]
    if isinstance(node, SumNode):
        return _collect_operator_applies(node.operand)
    if isinstance(node, ProductNode):
        collected: list = []
        for factor in node.factors:
            collected.extend(_collect_operator_applies(factor))
        return collected
    if isinstance(node, RatioNode):
        return _collect_operator_applies(node.numerator) + _collect_operator_applies(
            node.denominator
        )
    if isinstance(node, IntegralNode):
        return _collect_operator_applies(node.operand)
    if isinstance(node, EdgeInterventionNode):
        return _collect_operator_applies(node.inner_node) if node.inner_node is not None else []
    if isinstance(node, ModifiedTreatmentPolicyNode):
        return _collect_operator_applies(node.inner_node) if node.inner_node is not None else []
    if isinstance(
        node, (StochasticInterventionNode, ConditionalInterventionNode, ProxyAdjustmentNode)
    ):
        return _collect_operator_applies(node.inner_do_node)
    if isinstance(node, NestedCounterfactualNode):
        return _collect_operator_applies(node.inner_counterfactual)
    if isinstance(node, CrossWorldNode):
        collected = []
        for world in node.worlds:
            collected.extend(_collect_operator_applies(world))
        return collected
    if isinstance(node, CtfInterventionNode):
        return _collect_operator_applies(node.ctf_context)
    if isinstance(
        node,
        (
            DistributionRef,
            NuisanceNode,
            ExpectationNode,
            DistributionLawNode,
            PathSpecificNode,
            RecoveredDistNode,
            CounterfactualNode,
        ),
    ):
        return []
    return []


__all__ = ["CausalQueryValidator"]
