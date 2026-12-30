"""CausalEngine mixin extracted during Phase 4.1."""

from __future__ import annotations

from typing import TYPE_CHECKING

import polisyos.foundry.methods.catalog.causal.causal_engine.artifacts as _artifacts

from .conditional_law import _estimate_observed_law, _observed_law_node

if TYPE_CHECKING:
    from polisyos.core.artifacts import ArtifactRef
    from polisyos.foundry.methods.catalog.causal.protocols import HTEObservationalData
    from polisyos.ir.analytics.causal import CausalEffectReport

    from .artifacts import (
        Any,
        CausalGraphModel,
        CyclicExecutionBlock,
        DataReadinessBlockedError,
        DataReadinessReport,
        EstimandAST,
        ExecutorGraph,
        ExecutorNode,
        IdentificationResult,
        IdentificationStatus,
        _apply_government_phase1_requirements,
        _build_postrun_readiness_report,
        _coerce_mapping_like_data,
        _ensure_readiness_registry,
        _has_fallback_arrays,
        _infer_sample_size,
        _prepare_executor_state,
        _resolve_method_class,
        _resolve_survey_quality_inputs,
        _run_direct_readiness_diagnostics,
        _unknown_data_readiness_report,
        build_data_readiness_report,
        build_phase1_gate_summary,
        compile_estimand,
        dataclasses,
        is_government_dataset,
        load_phase1_flagship_dataset_ids,
        np,
        resolve_dataset_context,
    )

globals().update({name: getattr(_artifacts, name) for name in _artifacts.__all__})


_NATIVE_DML_METHOD = "causal.hte.double_ml"
_NATIVE_AIPW_METHOD = "causal.treatment_effects.aipw"
_SUPPORT_STRATA_PARAMETER = "support_strata_columns"
_POSITIVITY_METHODS = {"causal.diagnostics.positivity_check", "causal.diagnostics.positivity"}
_NATIVE_SCALAR_ESTIMANDS = {
    _NATIVE_AIPW_METHOD: ("aipw", "ATE"),
    _NATIVE_DML_METHOD: ("double_ml", "ATE_from_CATE"),
}


def _native_scalar_estimator(executor_graph: ExecutorGraph) -> ExecutorNode | None:
    return next(
        (node for node in executor_graph.nodes if node.method_fqn in _NATIVE_SCALAR_ESTIMANDS),
        None,
    )


def _native_estimation_failure(
    estimator: ExecutorNode,
    failed_node: ExecutorNode,
    data: dict[str, Any],
    error: Exception,
) -> CausalEffectReport:
    """Project an execution failure with the selected estimator's method and target."""
    from pydantic import ValidationError

    from polisyos.foundry.methods.catalog.causal._common import build_failure_report
    from polisyos.ir.analytics.causal import CausalMethod, EstimationStatus

    method, estimand = _NATIVE_SCALAR_ESTIMANDS[estimator.method_fqn]
    if estimator.method_fqn == _NATIVE_DML_METHOD:
        data = _artifacts._dml_observational_fields(data)
    treatment = _artifacts._coerce_aligned_vector(data.get("treatment"))
    outcome = _artifacts._coerce_aligned_vector(data.get("outcome"))
    n_treated = 0 if treatment is None else int(np.count_nonzero(treatment == 1))
    n_control = 0 if treatment is None else int(np.count_nonzero(treatment == 0))
    invalid_input = isinstance(error, (KeyError, ValidationError))
    reason = "invalid estimator input" if invalid_input else str(error)
    failed_fqn = f"{failed_node.method_fqn}@{failed_node.method_version}"
    return build_failure_report(
        method=CausalMethod(method),
        status=(
            EstimationStatus.INPUT_INVALID if invalid_input else EstimationStatus.NUMERICAL_FAILURE
        ),
        reason=f"{failed_fqn}: {reason}",
        estimand=estimand,
        sample_size=len(outcome) if outcome is not None else n_treated + n_control,
        n_treated=n_treated,
        n_control=n_control,
        pre_periods=0,
        post_periods=0,
        assumptions={},
        confidence_level=None,
        metadata={"failed_node_id": failed_node.node_id, "gate_eligible": False},
    )


class CausalEngineEstimationMixin:
    def compile(
        self,
        identification_result: IdentificationResult,
        *,
        graph: CausalGraphModel | None = None,
        n_obs: int | None = None,
        covariate_dim: int | None = None,
        run_id: str | None = None,
        use_cross_fitting: bool = True,
        data_readiness_report: Any | None = None,
    ) -> ExecutorGraph:
        """Compile an IdentificationResult into an ExecutorGraph.

        Requires that identification_result.status == IDENTIFIED and
        identification_result.estimand_ast is not None.
        """
        if identification_result.status != IdentificationStatus.IDENTIFIED:
            raise ValueError(
                f"Cannot compile non-identified result (status={identification_result.status})"
            )
        if identification_result.estimand_ast is None:
            raise ValueError("IdentificationResult has no estimand_ast to compile")
        if (
            graph is not None
            and identification_result.source_graph_ref is not None
            and self._graph_artifact_ref(graph) != identification_result.source_graph_ref
        ):
            raise ValueError("identification_graph_binding_mismatch")

        identification_metadata = dict(getattr(identification_result, "metadata", {}) or {})
        _, executor_graph = compile_estimand(
            identification_result.estimand_ast,
            run_id=run_id or "",
            n_obs=n_obs,
            covariate_dim=covariate_dim,
            use_cross_fitting=use_cross_fitting,
            knowledge_base=self._kb,
            proof_steps=tuple(identification_result.proof_steps),
            causal_graph=graph,
            identification_metadata=identification_metadata,
            recoverability_certificate=(identification_metadata.get("recoverability_certificate")),
            data_readiness=(
                data_readiness_report
                if data_readiness_report is not None
                else identification_metadata.get("data_readiness_report")
            ),
        )
        return executor_graph

    def _inject_diagnostic_nodes(
        self,
        executor_graph: ExecutorGraph,
        ast: EstimandAST | None,
    ) -> ExecutorGraph:
        """Inject PositivityDiagnostic (always) and SupportMismatchDiagnostic (transport shape).

        Nodes are appended only if not already present; result is a new frozen ExecutorGraph.
        """
        if ast is None:
            return executor_graph

        from polisyos.foundry.methods.catalog.causal.estimand_compiler import (
            EstimandShape,
            classify_estimand,
        )

        shape = classify_estimand(ast)
        if shape == EstimandShape.COUNTERFACTUAL_IDENTIFIED:
            return executor_graph
        existing_fqns = {n.method_fqn for n in executor_graph.nodes}
        new_nodes: list[ExecutorNode] = []

        if "causal.diagnostics.positivity" not in existing_fqns:
            new_nodes.append(
                ExecutorNode(
                    node_id=f"diag_positivity_{executor_graph.run_id}",
                    method_fqn="causal.diagnostics.positivity",
                    method_version="1.0.0",
                    params={},
                    depends_on=(),
                    reads_slots=(),
                    writes_slots=(),
                    is_nuisance=False,
                    dataset_ref=None,
                    skip_if_failed=(),
                )
            )

        if shape == EstimandShape.TRANSPORT_REWEIGHT and (
            "causal.diagnostics.support_mismatch" not in existing_fqns
        ):
            new_nodes.append(
                ExecutorNode(
                    node_id=f"diag_support_{executor_graph.run_id}",
                    method_fqn="causal.diagnostics.support_mismatch",
                    method_version="1.0.0",
                    params={},
                    depends_on=(),
                    reads_slots=(),
                    writes_slots=(),
                    is_nuisance=False,
                    dataset_ref=None,
                    skip_if_failed=(),
                )
            )

        if not new_nodes:
            return executor_graph
        return dataclasses.replace(executor_graph, nodes=(*executor_graph.nodes, *new_nodes))

    def _execute_cyclic_block(
        self,
        block: CyclicExecutionBlock,
        state: dict[str, Any],
    ) -> dict[str, Any]:
        """Execute a cyclic fixed-point block with simple Picard iteration."""
        if self._registry is None:
            raise RuntimeError("CausalEngine has no registry; cannot execute cyclic blocks.")

        cycle_keys = tuple(block.params.get("cycle_state_keys", ()))
        if not cycle_keys:
            cycle_keys = tuple(sorted(state.keys())[:2])

        current_state = dict(state)
        previous_vector: np.ndarray | None = None
        inner_outputs: dict[str, Any] = {}
        last_report: Any = None
        converged = False
        iterations = 0

        for iteration in range(block.max_iterations):
            iterations = iteration + 1
            for inner in block.inner_nodes:
                fqn_full = f"{inner.method_fqn}@{inner.method_version}"
                try:
                    method_cls = _resolve_method_class(self._registry, fqn_full)
                    output = method_cls.pure_step(current_state, inner.params)
                except Exception as exc:
                    inner_outputs[f"{block.node_id}:{inner.node_id}:{iteration}"] = {
                        "warnings": [f"inner cyclic node {fqn_full} failed: {exc}"],
                    }
                    continue
                inner_outputs[f"{block.node_id}:{inner.node_id}:{iteration}"] = output
                if isinstance(output, dict):
                    current_state.update(output)
                    if "report" in output:
                        last_report = output["report"]

            current_vector = np.asarray(
                [float(current_state.get(key, 0.0)) for key in cycle_keys],
                dtype=float,
            )
            if previous_vector is not None:
                delta = float(np.max(np.abs(current_vector - previous_vector)))
                if delta < block.convergence_tol:
                    converged = True
                    break
            previous_vector = current_vector
        else:
            converged = False

        block_output: dict[str, Any] = {
            "convergence_reached": converged,
            "n_iterations": iterations,
            "cycle_state": {key: current_state.get(key) for key in cycle_keys},
            "inner_outputs": inner_outputs,
            "warnings": (
                []
                if converged
                else ["CyclicExecutionBlock did not converge within the iteration budget."]
            ),
        }
        if last_report is not None:
            block_output["report"] = last_report
        return block_output

    def estimate(
        self,
        executor_graph: ExecutorGraph,
        data_dict: dict[str, Any],
        *,
        report_dependencies: dict[str, Any] | None = None,
        observational_fetch_ref: ArtifactRef | None = None,
    ) -> tuple[Any, dict[str, Any]]:
        """Execute the graph for a scalar effect or a candidate observed law.

        The observed law uses the exact stored Fabric fetch selected by the
        compiled node. Its result is available in node_outputs and never fills
        the scalar effect slot.

        Walks executor_graph.nodes in topological order (respecting depends_on).
        Nuisance nodes are executed first (via nuisance_schedule), then primary nodes.

        Returns
        -------
        (CausalEffectReport | None, node_outputs)
            node_outputs contains method outputs, including sensitivity and
            diagnostic results and execution failures for the native scalar paths.
        """
        from polisyos.ir.analytics.causal import CausalEffectReport, EstimationStatus

        law_node = _observed_law_node(executor_graph)
        if law_node is not None:
            output = _estimate_observed_law(
                law_node,
                data_dict=data_dict,
                source_ref=observational_fetch_ref,
                store=self._artifact_store,
                registry=self._registry,
            )
            return None, {law_node.node_id: output}

        if self._registry is None:
            raise RuntimeError("CausalEngine has no registry; cannot estimate.")

        state: dict[str, Any] = dict(data_dict)
        node_outputs: dict[str, dict[str, Any]] = {}

        # Topological order: nuisance_schedule first, then remaining nodes
        ordered_ids: list[str] = list(executor_graph.nuisance_schedule)
        for node in executor_graph.nodes:
            if node.node_id not in ordered_ids:
                ordered_ids.append(node.node_id)

        node_map = {n.node_id: n for n in executor_graph.nodes}
        last_report: Any = None
        failed_nodes: set[str] = set()
        native_estimator = _native_scalar_estimator(executor_graph)
        dml_input: HTEObservationalData | None = None

        for node_id in ordered_ids:
            node = node_map.get(node_id)
            if node is None:
                continue

            # G5: skip if a required predecessor failed
            if any(dep in failed_nodes for dep in getattr(node, "skip_if_failed", ())):
                continue

            # Merge outputs of dependencies into state
            for dep_id in node.depends_on:
                if dep_id in node_outputs:
                    state.update(node_outputs[dep_id])

            if isinstance(node, CyclicExecutionBlock):
                try:
                    output = self._execute_cyclic_block(node, state)
                    node_outputs[node_id] = output
                    if "report" in output:
                        last_report = output["report"]
                except Exception as exc:
                    failed_nodes.add(node_id)
                    if not getattr(node, "is_nuisance", False):
                        try:
                            from polisyos.ir.analytics.causal import CausalMethod

                            last_report = CausalEffectReport(
                                method=getattr(CausalMethod, "AIPW", "unknown"),
                                status=EstimationStatus.NUMERICAL_FAILURE,
                                estimand="unknown",
                                point_estimate=float("nan"),
                                confidence_interval=(-1e12, 1e12),
                                inference_method="none",
                                notes=f"Cyclic block {node_id} failed: {exc}",
                            )
                        except Exception:
                            pass
                        break
                continue

            if (
                dml_input is None
                and native_estimator is not None
                and native_estimator.method_fqn == _NATIVE_DML_METHOD
                and node.method_fqn in _POSITIVITY_METHODS
            ):
                try:
                    dml_input = _prepare_executor_state(native_estimator, state)
                except Exception as exc:
                    report = _native_estimation_failure(
                        native_estimator, native_estimator, state, exc
                    )
                    node_outputs[native_estimator.node_id] = {
                        "report": report,
                        "warnings": [report.status_reason],
                    }
                    return report, node_outputs

            fqn_full = f"{node.method_fqn}@{node.method_version}"
            try:
                method_cls = _resolve_method_class(self._registry, fqn_full)
                if dml_input is not None and node.method_fqn in _POSITIVITY_METHODS:
                    method_state = _artifacts._dml_positivity_payload(dml_input)
                elif dml_input is not None and node is native_estimator:
                    method_state = dml_input
                else:
                    method_state = _prepare_executor_state(node, state)
                method_params = node.params
                if (
                    native_estimator is not None
                    and native_estimator.method_fqn == _NATIVE_AIPW_METHOD
                    and node.method_fqn in _POSITIVITY_METHODS
                    and node_id in native_estimator.depends_on
                ):
                    from polisyos.foundry.methods.catalog.causal._observed_overlap import (
                        normalize_support_strata_columns,
                    )

                    declared = normalize_support_strata_columns(
                        native_estimator.params.get(_SUPPORT_STRATA_PARAMETER)
                    )
                    if (
                        _SUPPORT_STRATA_PARAMETER in method_params
                        and normalize_support_strata_columns(
                            method_params[_SUPPORT_STRATA_PARAMETER]
                        )
                        != declared
                    ):
                        raise ValueError("positivity_comparison_resolution_conflicts_with_aipw")
                    if declared is not None:
                        method_params = {**method_params, _SUPPORT_STRATA_PARAMETER: declared}
                output = method_cls.pure_step(method_state, method_params)
                node_outputs[node_id] = output
                if "report" in output:
                    report = output["report"]
                    if native_estimator is None or node_id == native_estimator.node_id:
                        last_report = report
                    if (
                        isinstance(report, CausalEffectReport)
                        and report.status is not EstimationStatus.SUCCESS
                    ):
                        failed_nodes.add(node_id)
                elif "twin_network_result" in output:
                    last_report = output["twin_network_result"]
                    if report_dependencies is not None and isinstance(method_state, dict):
                        scm_spec = method_state.get("scm_spec")
                        if scm_spec is not None:
                            report_dependencies["scm_spec"] = scm_spec
                elif "envelope" in output and last_report is None:
                    last_report = output["envelope"]
            except Exception as exc:
                from polisyos.foundry.methods.catalog.causal.gcm_fit import (
                    _SelectedGCMGraphRefusal,
                )

                if isinstance(exc, (_SelectedGCMGraphRefusal, _artifacts._TwinBindingError)):
                    raise
                failed_nodes.add(node_id)
                if node.is_nuisance:
                    continue
                if native_estimator is None:
                    break
                if node_id == native_estimator.node_id or node_id in native_estimator.depends_on:
                    last_report = _native_estimation_failure(native_estimator, node, data_dict, exc)
                    node_outputs[node_id] = {
                        "report": last_report,
                        "warnings": [last_report.status_reason],
                    }
                    break
                if last_report is None:
                    break
                node_outputs[node_id] = {"warnings": [f"{fqn_full} failed ({type(exc).__name__})"]}

        return last_report, node_outputs

    def _diagnostic_only_executor_graph(self, executor_graph: ExecutorGraph) -> ExecutorGraph:
        """Reduce an executor graph to diagnostic nodes for readiness preflight."""
        diagnostic_nodes = tuple(
            node
            for node in executor_graph.nodes
            if str(getattr(node, "method_fqn", "")).startswith("causal.diagnostics.")
        )
        nuisance_schedule = tuple(
            node_id
            for node_id in executor_graph.nuisance_schedule
            if any(node.node_id == node_id for node in diagnostic_nodes)
        )
        return dataclasses.replace(
            executor_graph,
            nodes=diagnostic_nodes,
            nuisance_schedule=nuisance_schedule,
        )

    def _run_readiness_preflight(
        self,
        *,
        executor_graph: ExecutorGraph,
        data_dict: dict[str, Any] | None,
        sample_size: int | None,
        fallback_data_available: bool,
        recoverability_certificate: dict[str, Any] | None = None,
        missingness_assessment: Any | None = None,
    ) -> tuple[DataReadinessReport, dict[str, Any]]:
        """Build readiness from diagnostic nodes before any estimator executes."""
        dataset_context = resolve_dataset_context(data_dict)
        flagship_ids = set(load_phase1_flagship_dataset_ids())
        government_dataset = is_government_dataset(
            dataset_context,
            flagship_dataset_ids=flagship_ids,
        )
        survey_quality_certificate, survey_quality_certificate_ref = _resolve_survey_quality_inputs(
            data_dict,
            artifact_store=self._artifact_store,
        )
        phase1_gate_summary = (
            build_phase1_gate_summary(self._artifact_store) if government_dataset else None
        )
        base_report = build_data_readiness_report(
            sample_size=sample_size,
            measurement_quality="unknown",
            fallback_data_available=fallback_data_available,
            recoverability_certificate=recoverability_certificate,
            missingness_assessment=missingness_assessment,
            survey_quality_certificate=survey_quality_certificate,
            survey_quality_certificate_ref=survey_quality_certificate_ref,
            phase1_gate_summary=phase1_gate_summary,
        )
        base_report = _apply_government_phase1_requirements(
            base_report,
            government_dataset=government_dataset,
            survey_quality_certificate_present=survey_quality_certificate is not None,
            phase1_gate_summary=phase1_gate_summary,
        )
        if data_dict is None or self._registry is None:
            return base_report, {}

        diagnostic_graph = self._diagnostic_only_executor_graph(executor_graph)
        if not diagnostic_graph.nodes:
            # Counterfactual/twin-network executors intentionally skip G2 diagnostic
            # injection, so the absence of diagnostic nodes is not itself a blocker.
            return (
                base_report,
                {},
            )
        try:
            diagnostic_data = data_dict
            native_estimator = _native_scalar_estimator(executor_graph)
            if native_estimator is not None and native_estimator.method_fqn == _NATIVE_DML_METHOD:
                sample_size = None
                dml_input = _prepare_executor_state(native_estimator, data_dict)
                sample_size = len(dml_input.outcome)
                diagnostic_data = {**data_dict, **_artifacts._dml_positivity_payload(dml_input)}
            _, diagnostic_outputs = self.estimate(diagnostic_graph, diagnostic_data)
        except Exception:
            return (
                _unknown_data_readiness_report(
                    sample_size=sample_size,
                    fallback_data_available=fallback_data_available,
                    reason="diagnostic_execution_failed",
                ),
                {},
            )
        resolved_report = _build_postrun_readiness_report(
            node_outputs=diagnostic_outputs,
            sample_size=sample_size,
            fallback_data_available=fallback_data_available,
            recoverability_certificate=recoverability_certificate,
            missingness_assessment=missingness_assessment,
            survey_quality_certificate=survey_quality_certificate,
            survey_quality_certificate_ref=survey_quality_certificate_ref,
            phase1_gate_summary=phase1_gate_summary,
            government_dataset=government_dataset,
        )
        return (
            resolved_report
            or _unknown_data_readiness_report(
                sample_size=sample_size,
                fallback_data_available=fallback_data_available,
                reason="diagnostic_outputs_unverified",
            ),
            diagnostic_outputs,
        )

    def _resolve_direct_estimation_readiness(
        self,
        *,
        data: Any,
        treatment: str | frozenset[str],
        outcome: str | frozenset[str],
    ) -> DataReadinessReport:
        """Verify readiness for direct estimator wrappers using concrete diagnostics."""
        data_dict = _coerce_mapping_like_data(data)
        sample_size = _infer_sample_size(data_dict)
        fallback_data_available = _has_fallback_arrays(data_dict, treatment, outcome)
        dataset_context = resolve_dataset_context(data_dict)
        flagship_ids = set(load_phase1_flagship_dataset_ids())
        government_dataset = is_government_dataset(
            dataset_context,
            flagship_dataset_ids=flagship_ids,
        )
        survey_quality_certificate, survey_quality_certificate_ref = _resolve_survey_quality_inputs(
            data_dict,
            artifact_store=self._artifact_store,
        )
        phase1_gate_summary = (
            build_phase1_gate_summary(self._artifact_store) if government_dataset else None
        )
        base_report = build_data_readiness_report(
            sample_size=sample_size,
            measurement_quality="unknown",
            fallback_data_available=fallback_data_available,
            survey_quality_certificate=survey_quality_certificate,
            survey_quality_certificate_ref=survey_quality_certificate_ref,
            phase1_gate_summary=phase1_gate_summary,
        )
        base_report = _apply_government_phase1_requirements(
            base_report,
            government_dataset=government_dataset,
            survey_quality_certificate_present=survey_quality_certificate is not None,
            phase1_gate_summary=phase1_gate_summary,
        )
        if base_report.decision == "block":
            return base_report
        registry = _ensure_readiness_registry(self._registry)
        if registry is None:
            return _unknown_data_readiness_report(
                sample_size=sample_size,
                fallback_data_available=fallback_data_available,
                reason="diagnostic_registry_unavailable",
            )

        diagnostic_outputs, status = _run_direct_readiness_diagnostics(
            registry=registry,
            data=data,
            data_dict=data_dict,
            treatment=treatment,
            outcome=outcome,
        )
        report = _build_postrun_readiness_report(
            node_outputs=diagnostic_outputs,
            sample_size=sample_size,
            fallback_data_available=fallback_data_available,
            survey_quality_certificate=survey_quality_certificate,
            survey_quality_certificate_ref=survey_quality_certificate_ref,
            phase1_gate_summary=phase1_gate_summary,
            government_dataset=government_dataset,
        )
        if report is not None and report.decision == "block":
            return report
        if status["positivity"] != "verified":
            return _unknown_data_readiness_report(
                sample_size=sample_size,
                fallback_data_available=fallback_data_available,
                reason=status["positivity"],
            )
        if status["support_required"] and status["support"] != "verified":
            return _unknown_data_readiness_report(
                sample_size=sample_size,
                fallback_data_available=fallback_data_available,
                reason=status["support"],
            )
        if report is None:
            return _unknown_data_readiness_report(
                sample_size=sample_size,
                fallback_data_available=fallback_data_available,
                reason="diagnostic_outputs_unverified",
            )
        return report

    def _require_estimation_readiness(
        self,
        *,
        data: Any,
        treatment: str | frozenset[str],
        outcome: str | frozenset[str],
    ) -> DataReadinessReport:
        """Block direct estimator wrappers before execution when readiness is insufficient."""
        readiness = self._resolve_direct_estimation_readiness(
            data=data,
            treatment=treatment,
            outcome=outcome,
        )
        if readiness.decision in {"block", "unknown"}:
            raise DataReadinessBlockedError(
                readiness,
                reason=(
                    "Estimation path blocked by DataReadinessReport before execution: "
                    f"{readiness.decision}"
                ),
            )
        return readiness


__all__ = ["CausalEngineEstimationMixin"]
