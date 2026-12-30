"""Circuit 1: Symbolic / Identification benchmark — the primary benchmark.

Loads all graphs from the gold-suite, runs each through the PolicyOS
identification stack, measures time / memory / proof-step count, and
compares with y0 (if installed) for identifiability agreement.

Usage
-----
    # Run standalone:
    python benchmarks/symbolic/run_symbolic_benchmark.py

    # Run with y0 comparison:
    python benchmarks/symbolic/run_symbolic_benchmark.py --y0-compare

    # Output JSON report:
    python benchmarks/symbolic/run_symbolic_benchmark.py --json report.json

Bar
---
    100% correctness required.
    Any false-positive identification (claimed IDENTIFIED, truth: HEDGE_FOUND)
    is a release blocker and will cause a non-zero exit code.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from fractions import Fraction
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

# ---------------------------------------------------------------------------
# Path bootstrap (works when run directly OR from pytest)
# ---------------------------------------------------------------------------

_BENCH_ROOT = Path(__file__).resolve().parent.parent
_SRC = _BENCH_ROOT.parent / "src"
for _p in [str(_SRC), str(_BENCH_ROOT.parent)]:
    if _p not in sys.path:
        sys.path.insert(0, _p)

# ---------------------------------------------------------------------------
# Imports below the path bootstrap are installed through a function so direct
# script execution keeps its existing source-tree import behavior without
# suppressing E402.
# ---------------------------------------------------------------------------


def _install_runner_imports() -> None:
    """Load runner dependencies after the standalone path bootstrap."""
    global BenchmarkCase, BenchmarkCircuit, BenchmarkHarness, BenchmarkReport, CaseResult
    global build_mediator_trial_graph, check_joint_trial_reference
    global build_preflight, build_report_payload, print_preflight
    global BenchmarkMode, acceptance_gaps, dependency_status, resolve_mode
    global canon, is_rule_subsequence, latex_from_result, make_admg
    global make_bidirected_edge, make_dag, make_directed_edge, rule_names_from_result, y0_available
    global _build_amn_for_ast, apply_ctf_rule1, apply_ctf_rule2, apply_ctf_rule3
    global build_ctf_selection_diagram, ctf_transportability, cyclic_id_algorithm
    global CtfQuery, IdentificationResult, IdentificationStatus, SourceDomain
    global id_algorithm, id_star_algorithm
    global idc_algorithm, idc_star_algorithm, mz_id_algorithm, z_id_algorithm
    global _recanting_witness_check, RecoverabilityStatus, full_law_identify, recoverability_test
    global apply_sigma_rule1, apply_sigma_rule2, apply_sigma_rule3, CheckTransportability
    global CausalEdge, CausalGraphModel, EdgeMark, GraphType, ContextProfile, IncomeLevel
    global CounterfactualNode, DistributionDomain, DistributionRef, EstimandAST
    global DynamicReductionStatus, DynamicSemanticsAttachment, ProofBundle, WellPosednessStatus
    global NestedCounterfactualNode, MissingnessKind, build_mgraph, extract_mgraph_metadata
    global BlockingType, NegativeCertificate, SNode, SNodeOrigin, TransportabilityResult
    global TransportabilityStatus, TransportMode, SelectionDiagram, IRProofStep
    global build_selection_diagram

    from benchmarks.capability_wins.demo_multi_source_transport import (
        build_mediator_trial_graph,
        check_joint_trial_reference,
    )
    from benchmarks.harness import (
        BenchmarkCase,
        BenchmarkCircuit,
        BenchmarkHarness,
        BenchmarkReport,
        CaseResult,
    )
    from benchmarks.reporting import build_preflight, build_report_payload, print_preflight
    from benchmarks.runtime import BenchmarkMode, acceptance_gaps, dependency_status, resolve_mode
    from benchmarks.symbolic._helpers import (
        canon,
        is_rule_subsequence,
        latex_from_result,
        make_admg,
        make_bidirected_edge,
        make_dag,
        make_directed_edge,
        rule_names_from_result,
        y0_available,
    )
    from polisyos.foundry.methods.catalog.causal.ctf_calculus import (
        _build_amn_for_ast,
        apply_ctf_rule1,
        apply_ctf_rule2,
        apply_ctf_rule3,
    )
    from polisyos.foundry.methods.catalog.causal.ctf_transport import (
        build_ctf_selection_diagram,
        ctf_transportability,
    )
    from polisyos.foundry.methods.catalog.causal.cyclic_id import cyclic_id_algorithm
    from polisyos.foundry.methods.catalog.causal.id_engine import (
        CtfQuery,
        IdentificationResult,
        IdentificationStatus,
        SourceDomain,
        id_algorithm,
        id_star_algorithm,
        idc_algorithm,
        idc_star_algorithm,
        mz_id_algorithm,
        z_id_algorithm,
    )
    from polisyos.foundry.methods.catalog.causal.path_specific import _recanting_witness_check
    from polisyos.foundry.methods.catalog.causal.recoverability_engine import (
        RecoverabilityStatus,
        full_law_identify,
    )
    from polisyos.foundry.methods.catalog.causal.recoverability_engine import (
        test_recoverability as recoverability_test,
    )
    from polisyos.foundry.methods.catalog.causal.sigma_calculus import (
        apply_sigma_rule1,
        apply_sigma_rule2,
        apply_sigma_rule3,
    )
    from polisyos.foundry.methods.catalog.causal.transport_check import CheckTransportability
    from polisyos.ir.analytics.causal import ProofBundle
    from polisyos.ir.analytics.causal_graph import CausalEdge, CausalGraphModel, EdgeMark, GraphType
    from polisyos.ir.analytics.context import ContextProfile, IncomeLevel
    from polisyos.ir.analytics.dynamic_causal_semantics import (
        DynamicReductionStatus,
        DynamicSemanticsAttachment,
        WellPosednessStatus,
    )
    from polisyos.ir.analytics.estimand import (
        CounterfactualNode,
        DistributionDomain,
        DistributionRef,
        EstimandAST,
        NestedCounterfactualNode,
    )
    from polisyos.ir.analytics.evidence_bundle import ProofStep as IRProofStep
    from polisyos.ir.analytics.mgraph import MissingnessKind, build_mgraph, extract_mgraph_metadata
    from polisyos.ir.analytics.negative_certificate import BlockingType, NegativeCertificate
    from polisyos.ir.analytics.transportability import (
        SelectionDiagram,
        SNode,
        SNodeOrigin,
        TransportabilityResult,
        TransportabilityStatus,
        TransportMode,
        build_selection_diagram,
    )


_install_runner_imports()

CIRCUIT = BenchmarkCircuit.SYMBOLIC

# ---------------------------------------------------------------------------
# Helpers shared with gold suite
# ---------------------------------------------------------------------------

_IS_IDENTIFIED = IdentificationStatus.IDENTIFIED
_IS_HEDGE = IdentificationStatus.HEDGE_FOUND


def _edge(src: str, dst: str, *, bidirected: bool = False) -> CausalEdge:
    if bidirected:
        return make_bidirected_edge(src, dst)
    return make_directed_edge(src, dst)


def _dag(edges: list[tuple[str, str]], *, extra_nodes: tuple[str, ...] = ()) -> CausalGraphModel:
    return make_dag(edges, extra_nodes=extra_nodes)


def _admg(
    nodes: list[str],
    edges: list[CausalEdge],
    *,
    metadata: dict | None = None,
) -> CausalGraphModel:
    return make_admg(nodes, edges, metadata=metadata)


def _source_context() -> ContextProfile:
    return ContextProfile(
        context_id="DE",
        income_level=IncomeLevel.HIGH,
        institutional_quality=0.85,
    )


def _target_context() -> ContextProfile:
    return ContextProfile(
        context_id="UA",
        income_level=IncomeLevel.LOWER_MIDDLE,
        institutional_quality=0.35,
    )


def _transport_result(
    diagram: SelectionDiagram,
    *,
    treatment: str,
    outcome: str,
    params: dict | None = None,
) -> TransportabilityResult:
    payload = _transport_payload(diagram, treatment=treatment, outcome=outcome, params=params)
    return TransportabilityResult.model_validate(payload["transport_result"])


def _transport_payload(
    diagram: SelectionDiagram,
    *,
    treatment: str,
    outcome: str,
    params: dict | None = None,
) -> dict[str, Any]:
    return CheckTransportability.pure_step(
        {
            "selection_diagram": diagram.model_dump(mode="json"),
            "query_treatment": treatment,
            "query_outcome": outcome,
        },
        params or {},
    )


# ---------------------------------------------------------------------------
# Case-builder helpers
# ---------------------------------------------------------------------------


def _id_case(
    name: str,
    runner: Callable[[], object],
    expected_status: IdentificationStatus,
    expected_formula: str | None,
    expected_trace: tuple[str, ...],
    tags: tuple[str, ...] = (),
) -> BenchmarkCase:
    """Build a BenchmarkCase for a standard id_algorithm / idc_algorithm result."""
    gt_identifiable = expected_status is _IS_IDENTIFIED

    def checker(result: object) -> bool:
        if result.status is not expected_status:
            raise AssertionError(
                f"expected status={expected_status.value}, got={result.status.value}"
            )
        if expected_formula is not None:
            got = canon(result.estimand_ast.to_latex()) if result.estimand_ast else None
            want = canon(expected_formula)
            if got != want:
                raise AssertionError(f"formula mismatch:\n  want: {want}\n  got : {got}")
        if expected_trace and not is_rule_subsequence(result, expected_trace):
            actual = rule_names_from_result(result)
            raise AssertionError(
                f"trace subsequence mismatch:\n  want: {expected_trace}\n  got : {actual}"
            )
        if expected_status is _IS_HEDGE and result.hedge_certificate is None:
            raise AssertionError("HEDGE_FOUND but no hedge_certificate")
        return True

    def formula_ok(result: object) -> bool:
        if expected_formula is None:
            return True
        got = canon(result.estimand_ast.to_latex()) if result.estimand_ast else None
        return got == canon(expected_formula)

    return BenchmarkCase(
        name=f"id::{name}",
        circuit=CIRCUIT,
        runner=runner,
        checker=checker,
        proof_step_extractor=rule_names_from_result,
        is_identifiable_ground_truth=gt_identifiable,
        is_identifiable_extractor=lambda r: r.status is _IS_IDENTIFIED,
        formula_correct_extractor=formula_ok,
        tags=("id", *tags),
    )


def _idc_case(
    name: str,
    runner: Callable[[], object],
    expected_formula: str,
) -> BenchmarkCase:
    def checker(result: object) -> bool:
        if result.status is not _IS_IDENTIFIED:
            raise AssertionError(f"IDC expected IDENTIFIED, got={result.status.value}")
        got = canon(result.estimand_ast.to_latex()) if result.estimand_ast else None
        want = canon(expected_formula)
        if got != want:
            raise AssertionError(f"formula mismatch:\n  want: {want}\n  got : {got}")
        if not is_rule_subsequence(result, ("IDC_DECOMPOSE", "IDC_POSITIVITY")):
            raise AssertionError(f"missing IDC trace steps, got: {rule_names_from_result(result)}")
        return True

    return BenchmarkCase(
        name=f"idc::{name}",
        circuit=CIRCUIT,
        runner=runner,
        checker=checker,
        proof_step_extractor=rule_names_from_result,
        is_identifiable_ground_truth=True,
        is_identifiable_extractor=lambda r: r.status is _IS_IDENTIFIED,
        formula_correct_extractor=lambda r: canon(
            r.estimand_ast.to_latex() if r.estimand_ast else None
        )
        == canon(expected_formula),
        tags=("idc",),
    )


def _id_star_case(
    name: str,
    runner: Callable[[], object],
    expected_status: IdentificationStatus,
    expected_query: str,
    expected_root_type: type | None = None,
    check_trace: bool = True,
) -> BenchmarkCase:
    gt_identifiable = expected_status is _IS_IDENTIFIED

    def checker(result: object) -> bool:
        if result.status is not expected_status:
            raise AssertionError(
                f"ID* expected status={expected_status.value}, got={result.status.value}"
            )
        if canon(result.query_str) != canon(expected_query):
            raise AssertionError(
                f"query_str mismatch:\n  want: {canon(expected_query)}\n"
                f"  got : {canon(result.query_str)}"
            )
        if expected_status is _IS_IDENTIFIED:
            if result.estimand_ast is None:
                raise AssertionError("IDENTIFIED but no estimand_ast")
            if expected_root_type is not None and not isinstance(
                result.estimand_ast.root, expected_root_type
            ):
                raise AssertionError(
                    f"root type: want {expected_root_type.__name__}, "
                    f"got {type(result.estimand_ast.root).__name__}"
                )
            if check_trace and not is_rule_subsequence(
                result, ("ID_STAR_STEP1", "ID_STAR_STEP2", "ID_STAR_STEP3", "ID_STAR_STEP5")
            ):
                raise AssertionError(f"missing ID* trace, got: {rule_names_from_result(result)}")
        else:
            if result.hedge_certificate is None:
                raise AssertionError("non-identified ID* but no hedge_certificate")
        return True

    return BenchmarkCase(
        name=f"id_star::{name}",
        circuit=CIRCUIT,
        runner=runner,
        checker=checker,
        proof_step_extractor=rule_names_from_result,
        is_identifiable_ground_truth=gt_identifiable,
        is_identifiable_extractor=lambda r: r.status is _IS_IDENTIFIED,
        tags=("id_star",),
    )


def _check_bow_cross_world_oracle() -> None:
    # U determines factual X. The two Y mechanisms permute the X=1 response
    # across U strata while keeping both observed and all assigned laws equal.
    thresholds = (
        ((2, 2, 4), (1, 6, 7), (6, 6, 4)),
        ((2, 2, 4), (7, 6, 1), (6, 6, 4)),
    )

    def joint_law(
        table: tuple[tuple[int, ...], ...], x: int | None, y: int | None
    ) -> Counter[tuple[int, int]]:
        counts: Counter[tuple[int, int]] = Counter()
        for u in range(3):
            assigned_x = u if x is None else x
            for v in range(1, 9):
                outcome = int(v <= table[assigned_x][u]) if y is None else y
                counts[assigned_x, outcome] += 1
        return counts

    for x in (None, 0, 1, 2):
        for y in (None, 0, 1):
            if joint_law(thresholds[0], x, y) != joint_law(thresholds[1], x, y):
                raise AssertionError(f"bow oracle laws differ under the assignment {(x, y)}")

    same_arm = []
    opposite_arm = []
    for table in thresholds:
        observed = joint_law(table, None, None)
        if Fraction(sum(observed[x, 1] for x in range(3)), 24) != Fraction(1, 2) or Fraction(
            joint_law(table, 1, None)[1, 1], 24
        ) != Fraction(7, 12):
            raise AssertionError("bow oracle changed the common observed or assigned risk")
        same_arm.append(Fraction(observed[1, 1], 8))
        opposite_arm.append(Fraction(sum(v <= table[1][0] for v in range(1, 9)), 8))
    if same_arm != [Fraction(3, 4)] * 2 or opposite_arm != [Fraction(1, 8), Fraction(7, 8)]:
        raise AssertionError("bow oracle must agree on factual X=1 and disagree on Y(1) for X=0")


def _check_unconfounded_joint_outcome_oracle() -> None:
    # X is independent of four equally likely response types. Equal single-
    # world laws allow different couplings, even when X causally affects Y.
    models = (((1, 0, 0, 0), (1, 1, 1, 0)), ((1, 0, 0, 0), (0, 1, 1, 1)))

    def joint_law(
        model: tuple[tuple[int, ...], ...], assigned_x: int | None, assigned_y: int | None
    ) -> Counter[tuple[int, int]]:
        counts: Counter[tuple[int, int]] = Counter()
        for natural_x in (0, 1):
            x = natural_x if assigned_x is None else assigned_x
            for response in model[x]:
                y = response if assigned_y is None else assigned_y
                counts[x, y] += 1
        return counts

    for x in (None, 0, 1):
        for y in (None, 0, 1):
            if joint_law(models[0], x, y) != joint_law(models[1], x, y):
                raise AssertionError(f"joint-outcome oracle disagrees on the assigned law {(x, y)}")

    # PNS is the (Y(1)=1, Y(0)=0) cell of the joint outcome law.
    pns = [
        Fraction(sum(y1 == 1 and y0 == 0 for y0, y1 in zip(ref, target, strict=True)), len(ref))
        for ref, target in models
    ]
    if pns != [Fraction(1, 2), Fraction(3, 4)]:
        raise AssertionError("joint-outcome oracle must distinguish the PNS cell")
    pn = [
        mass / Fraction(sum(target), len(target))
        for mass, (_, target) in zip(pns, models, strict=True)
    ]
    if pn != [Fraction(2, 3), Fraction(1)]:
        raise AssertionError("joint-outcome oracle must distinguish PN among treated respondents")


def _joint_coupling_case(
    name: str,
    runner: Callable[[], IdentificationResult | NegativeCertificate],
    expected_query: str,
) -> BenchmarkCase:
    def checker(result: IdentificationResult | NegativeCertificate) -> bool:
        _check_unconfounded_joint_outcome_oracle()
        if (
            not isinstance(result, IdentificationResult)
            or result.status is not IdentificationStatus.ORACLE_NEEDED
            or result.estimand_ast is not None
            or result.hedge_certificate is not None
            or result.required_distributions
            or canon(result.query_str) != canon(expected_query)
            or result.metadata.get("limitation") != "joint_counterfactual_coupling_unverified"
            or not is_rule_subsequence(
                result, ("ID_STAR_STEP1", "ID_STAR_STEP2", "ID_STAR_JOINT_COUPLING_ORACLE_REQUIRED")
            )
        ):
            status = (
                result.status.value
                if isinstance(result, IdentificationResult)
                else type(result).__name__
            )
            raise AssertionError(f"{name} requires a verified joint law (observed {status})")
        return True

    return BenchmarkCase(
        name=name,
        circuit=CIRCUIT,
        runner=runner,
        checker=checker,
        proof_step_extractor=rule_names_from_result,
        is_identifiable_ground_truth=False,
        is_identifiable_extractor=lambda result: (
            isinstance(result, IdentificationResult) and result.status is _IS_IDENTIFIED
        ),
        tags=(name.split("::", 1)[0], "symbolic_frontier_control"),
    )


def _ett_case(
    family: str,
    name: str,
    graph: CausalGraphModel,
    *,
    factual_x: int,
    conditioning: tuple[str, ...] = (),
    identifiable: bool,
) -> BenchmarkCase:
    algorithm = id_star_algorithm if family == "id_star" else idc_star_algorithm
    query = CtfQuery(
        outcome="Y",
        intervention=(("X", 1.0),),
        evidence=(("X", float(factual_x)),),
        conditioning=conditioning,
        kind="ett",
    )
    same_arm = factual_x == 1
    expected_status = _IS_IDENTIFIED if same_arm else IdentificationStatus.ORACLE_NEEDED

    def checker(result: IdentificationResult) -> bool:
        expected_query = f"P(Y_{{X=1}} | {', '.join((f'X={factual_x}', *conditioning))})"
        if result.status is not expected_status or canon(result.query_str) != canon(expected_query):
            raise AssertionError(f"{family} ETT changed the requested assignment or status")
        if result.hedge_certificate is not None:
            raise AssertionError(f"{family} ETT emitted an unsupported hedge")
        rules = rule_names_from_result(result)
        ast = result.estimand_ast
        if same_arm:
            if ast is None or not isinstance(ast.root, DistributionRef):
                raise AssertionError(f"{family} consistency requires an observed distribution")
            leaf = ast.root
            if (
                rules != ["CTF_CONSISTENCY"]
                or leaf.domain is not DistributionDomain.SOURCE
                or leaf.variables != ("Y",)
                or leaf.conditioning != ("X", *conditioning)
                or leaf.conditioning_values != (("X", 1.0),)
                or leaf.intervention_set
                or leaf.event is not None
                or result.required_distributions != [leaf]
                or [condition.kind.value for condition in ast.side_conditions]
                != ["consistency", "positivity"]
            ):
                raise AssertionError(f"{family} consistency changed the factual condition X=1")
            return True

        if ast is not None or result.required_distributions or "CTF_CONSISTENCY" in rules:
            raise AssertionError(f"{family} opposite-world query emitted a factual law")
        if family == "id_star":
            if (
                rules
                != ["ID_STAR_STEP1", "ID_STAR_STEP2", "ID_STAR_JOINT_COUPLING_ORACLE_REQUIRED"]
                or result.metadata.get("limitation") != "joint_counterfactual_coupling_unverified"
                or result.proof_steps[-1].antecedent_vars != ("X", "Y")
                or result.proof_steps[-1].consequent_vars != ("Y",)
            ):
                raise AssertionError(
                    "ID* must refuse the mixed-world district before Layer-2 reduction"
                )
        elif (
            rules != ["IDC_STAR_CONFLICTING_EVENT_ORACLE_REQUIRED"]
            or result.metadata.get("limitation") != "conflicting_event_joint_binding_unavailable"
            or result.proof_steps[0].antecedent_vars != ("X",)
        ):
            raise AssertionError("IDC* must expose the missing joint-event binding for X")
        if not identifiable:
            _check_bow_cross_world_oracle()
        else:
            # With an unconfounded X→Y graph, exchangeability and positivity
            # identify Y(1)|X=0 from the same observed law as Y(1).
            observational = id_algorithm(
                treatment=frozenset({"X"}), outcome=frozenset({"Y"}), graph=graph
            )
            if observational.status is not _IS_IDENTIFIED or canon(
                latex_from_result(observational)
            ) != canon(r"P(Y \mid X)"):
                raise AssertionError("unconfounded oracle must identify the treatment response")
        return True

    return BenchmarkCase(
        name=f"{family}::{name}",
        circuit=CIRCUIT,
        runner=lambda: algorithm(query, graph),
        checker=checker,
        proof_step_extractor=rule_names_from_result,
        is_identifiable_ground_truth=identifiable,
        is_identifiable_extractor=lambda result: result.status is _IS_IDENTIFIED,
        tags=(family, "symbolic_frontier_control"),
    )


def _transport_id_case(
    family: str,
    name: str,
    runner: Callable[[], IdentificationResult],
    expected_status: IdentificationStatus,
    expected_formula: str | None,
    expected_trace: tuple[str, ...] | tuple[tuple[str, ...], ...],
    *,
    expected_factors: tuple[DistributionRef, ...] = (),
    identifiable_from_inputs: bool | None = None,
    check_reference: Callable[[], None] | None = None,
    expected_limitation: str | None = None,
) -> BenchmarkCase:
    if identifiable_from_inputs is None:
        identifiable_from_inputs = {_IS_IDENTIFIED: True, _IS_HEDGE: False}.get(expected_status)

    def checker(result: IdentificationResult) -> bool:
        if check_reference is not None:
            check_reference()
        if result.status is not expected_status:
            raise AssertionError(
                f"{family} expected status={expected_status.value}, got={result.status.value}"
            )
        ast = result.estimand_ast
        formula = latex_from_result(result)
        if canon(formula) != canon(expected_formula):
            raise AssertionError(f"{family} expected formula {expected_formula!r}, got {formula!r}")
        if expected_status is _IS_IDENTIFIED:
            if ast is None or result.hedge_certificate is not None:
                raise AssertionError(f"{family} requires a positive estimand without a hedge")
            if expected_factors:
                factors = ast.collect_distribution_refs()
                if result.required_distributions != factors:
                    raise AssertionError(f"{family} required distributions disagree with the AST")
                if (
                    tuple(factor.model_copy(update={"side_conditions": ()}) for factor in factors)
                    != expected_factors
                ):
                    raise AssertionError(
                        f"{family} selected the wrong probability laws: {factors!r}"
                    )
        elif ast is not None or result.required_distributions:
            raise AssertionError(f"{family} unresolved query emitted a positive distribution law")
        if (result.hedge_certificate is not None) != (expected_status is _IS_HEDGE):
            raise AssertionError(f"{family} hedge certificate disagrees with the expected status")
        if expected_limitation and result.metadata.get("limitation_reason") != expected_limitation:
            raise AssertionError(f"{family} unresolved joint law has the wrong limitation")

        expected_trace_options = (
            expected_trace
            if expected_trace and isinstance(expected_trace[0], tuple)
            else (expected_trace,)
        )
        if expected_trace and not any(
            is_rule_subsequence(result, trace_option) for trace_option in expected_trace_options
        ):
            raise AssertionError(
                f"{family} trace mismatch:\n  want: {expected_trace}\n"
                f"  got : {rule_names_from_result(result)}"
            )
        return True

    return BenchmarkCase(
        name=f"{family}::{name}",
        circuit=CIRCUIT,
        runner=runner,
        checker=checker,
        proof_step_extractor=rule_names_from_result,
        is_identifiable_ground_truth=identifiable_from_inputs,
        is_identifiable_extractor=lambda r: r.status is _IS_IDENTIFIED,
        tags=(family,),
    )


def _transport_case(
    name: str,
    runner: Callable[[], object],
    expected_status: TransportabilityStatus,
    expected_mode: TransportMode,
    expected_fragment: str | None,
) -> BenchmarkCase:
    def checker(result: TransportabilityResult) -> bool:
        if result.status is not expected_status:
            raise AssertionError(
                f"transport expected status={expected_status.value}, got={result.status.value}"
            )
        if result.transport_mode is not expected_mode:
            raise AssertionError(
                f"transport mode: want={expected_mode.value}, got={result.transport_mode.value}"
            )
        if expected_fragment is not None:
            if result.transport_formula is None:
                raise AssertionError("transport_formula is None, expected formula fragment")
            if expected_fragment not in result.transport_formula.formula_str:
                raise AssertionError(
                    f"fragment '{expected_fragment}' not in formula "
                    f"'{result.transport_formula.formula_str}'"
                )
        return True

    # Transport cases are not directly comparable via IdentificationStatus
    return BenchmarkCase(
        name=f"transport::{name}",
        circuit=CIRCUIT,
        runner=runner,
        checker=checker,
        tags=("transport",),
    )


def _partial_graph_case(graph_type: GraphType) -> BenchmarkCase:
    is_pag = graph_type is GraphType.PAG
    mark = EdgeMark.CIRCLE if is_pag else EdgeMark.TAIL
    graph = CausalGraphModel(
        graph_type=graph_type,
        nodes=["X", "Y"],
        edges=[CausalEdge(src="X", dst="Y", mark_src=mark, mark_dst=mark)],
    )
    source = _source_context()
    params = (
        {"pag_identification_policy": "probabilistic", "pag_max_dag_samples": 20} if is_pag else {}
    )

    def diagram(base_graph: CausalGraphModel) -> SelectionDiagram:
        return SelectionDiagram(
            base_graph=base_graph,
            s_nodes=[],
            source_context=source,
            target_context=source.model_copy(deep=True),
            context_distance=0.0,
        )

    def runner() -> dict[str, Any]:
        return _transport_payload(diagram(graph), treatment="X", outcome="Y", params=params)

    def checker(payload: dict[str, Any]) -> bool:
        result = TransportabilityResult.model_validate(payload["transport_result"])
        proof = ProofBundle.model_validate(payload["proof_bundle"])
        reason = "partial_graph_completion_semantics_not_established"
        policy_trace = (
            "pag_policy_effective:probabilistic;origin:not_established"
            if is_pag
            else "pag_policy_input:absent"
        )
        if (
            result.status is not TransportabilityStatus.UNSUPPORTED
            or result.source_graph_type is not graph_type
            or result.unsupported_reason != reason
            or result.query != "P*(Y|do(X))"
            or result.transport_mode is not TransportMode.NONE
            or result.transport_formula is not None
            or result.estimand_ast is not None
            or result.final_confidence != 0.0
            or any(
                field is not None
                for field in (
                    result.pag_identification_policy,
                    result.id_confidence_under_pag,
                    result.pag_dag_sample_size,
                    result.pag_transportable_count,
                )
            )
            or policy_trace not in result.identification_trace
            or proof.proof_status != "oracle_needed"
            or proof.completeness_regime != "sound_incomplete"
            or proof.query_ref != result.query
            or proof.proof_trace != result.identification_trace
            or proof.metadata.get("reason") != reason
            or "negative_certificate" in payload
            or "recovery_plan" in payload
        ):
            raise AssertionError(
                f"{graph_type.value} must expose its typed graph-admission refusal"
            )

        # These two admitted DAG completions agree on the binary observed joint.
        # Their emitted outcome factors give different treatment-arm risks.
        observed_counts = ((4, 1), (1, 4))
        marginal = Fraction(sum(row[1] for row in observed_counts), 10)
        risks = []
        for arrow, expected_conditions in ((("X", "Y"), ("X",)), (("Y", "X"), ())):
            completion = _dag([arrow])
            admitted = _transport_result(diagram(completion), treatment="X", outcome="Y")
            resolved = id_algorithm(
                treatment=frozenset({"X"}), outcome=frozenset({"Y"}), graph=completion
            )
            ast = resolved.estimand_ast
            if (
                admitted.status is not TransportabilityStatus.IDENTIFIED
                or resolved.status is not _IS_IDENTIFIED
                or ast is None
                or not isinstance(ast.root, DistributionRef)
                or ast.root.variables != ("Y",)
                or ast.root.conditioning != expected_conditions
                or ast.root.intervention_set
            ):
                raise AssertionError("resolved graph must yield its orientation-specific law")
            risks.append(
                tuple(Fraction(row[1], sum(row)) for row in observed_counts)
                if ast.root.conditioning
                else (marginal, marginal)
            )
        if risks != [(Fraction(1, 5), Fraction(4, 5)), (Fraction(1, 2), Fraction(1, 2))]:
            raise AssertionError("graph completions must disagree on the target treatment law")
        return True

    return BenchmarkCase(
        name=f"transport::{graph_type.value}_completion_unavailable",
        circuit=CIRCUIT,
        runner=runner,
        checker=checker,
        tags=("transport", "symbolic_frontier_control"),
    )


def _ctf_transport_case(
    name: str,
    runner: Callable[[], object],
    kind: str,  # "identified" or "negative"
    expected_query: str | None,
    expected_trace: tuple[str, ...],
) -> BenchmarkCase:
    gt_identifiable = kind == "identified"

    def checker(result: object) -> bool:
        if kind == "negative":
            if not isinstance(result, NegativeCertificate):
                raise AssertionError(
                    f"CTF transport expected NegativeCertificate, got {type(result).__name__}"
                )
            if result.blocking_type is not BlockingType.S_NODE_UNRESOLVED:
                raise AssertionError(
                    f"blocking_type: want S_NODE_UNRESOLVED, got {result.blocking_type}"
                )
            if result.partial_bounds is None:
                raise AssertionError("expected partial_bounds, got None")
            return True

        # kind == "identified"
        if result.status is not _IS_IDENTIFIED:
            raise AssertionError(f"CTF transport expected IDENTIFIED, got {result.status.value}")
        if expected_query is not None and canon(result.query_str) != canon(expected_query):
            raise AssertionError(
                f"query_str mismatch:\n  want: {canon(expected_query)}\n"
                f"  got : {canon(result.query_str)}"
            )
        if expected_trace and not is_rule_subsequence(result, expected_trace):
            raise AssertionError(
                f"CTF transport trace mismatch:\n  want: {expected_trace}\n"
                f"  got : {rule_names_from_result(result)}"
            )
        return True

    def is_id_pred(result: object) -> bool:
        if isinstance(result, NegativeCertificate):
            return False
        return result.status is _IS_IDENTIFIED

    return BenchmarkCase(
        name=f"ctf_transport::{name}",
        circuit=CIRCUIT,
        runner=runner,
        checker=checker,
        proof_step_extractor=lambda r: rule_names_from_result(r)
        if not isinstance(r, NegativeCertificate)
        else [],
        is_identifiable_ground_truth=gt_identifiable,
        is_identifiable_extractor=is_id_pred,
        tags=("ctf_transport",),
    )


def _ctf_reduction_case(name: str, *, shift_outcome: bool) -> BenchmarkCase:
    graph = _dag([], extra_nodes=("X", "Y"))
    source_ref = "source-observations"
    domains = [
        SourceDomain(
            domain_id="observations",
            s_nodes=frozenset({"Y"}) if shift_outcome else frozenset(),
            dataset_ref=source_ref,
        )
    ]
    query = CtfQuery(outcome="Y", intervention=(("X", 1.0),), kind="single_world")

    def runner() -> IdentificationResult | NegativeCertificate:
        return ctf_transportability(
            query, build_ctf_selection_diagram(graph=graph, source_domains=domains), domains
        )

    def checker(result: IdentificationResult | NegativeCertificate) -> bool:
        if not isinstance(result, IdentificationResult) or result.status is not _IS_IDENTIFIED:
            raise AssertionError("the disconnected action must reduce to an outcome law")
        ast = result.estimand_ast
        if ast is None or not isinstance(ast.root, DistributionRef):
            raise AssertionError("the disconnected action requires a single observational leaf")
        leaf = ast.root
        expected_domain = DistributionDomain.TARGET if shift_outcome else DistributionDomain.SOURCE
        rules = rule_names_from_result(result)
        if (
            leaf.domain is not expected_domain
            or leaf.variables != ("Y",)
            or leaf.conditioning
            or leaf.intervention_set
            or leaf.dataset_ref != (None if shift_outcome else source_ref)
            or result.required_distributions != [leaf]
            or ("CTF_TARGET_OBSERVATION_REQUIRED" in rules) != shift_outcome
            or ("CTF_TRANSPORT_EXACT" in rules) == shift_outcome
            or not is_rule_subsequence(result, ("CTF_TRANSPORT_START", "CTF_R3"))
        ):
            raise AssertionError("transport reduction must retain which population supplies Y")
        return True

    return BenchmarkCase(
        name=name,
        circuit=CIRCUIT,
        runner=runner,
        checker=checker,
        proof_step_extractor=rule_names_from_result,
        is_identifiable_ground_truth=None if shift_outcome else True,
        is_identifiable_extractor=lambda result: (
            isinstance(result, IdentificationResult) and result.status is _IS_IDENTIFIED
        ),
        tags=("ctf_transport", "symbolic_frontier_control"),
    )


def _cyclic_frontier_case(name: str, coefficient: Fraction | None) -> BenchmarkCase:
    def feedback_update(value: float) -> float:
        # The two-equation update A=B, B=clip(2A) reduces to this scalar map.
        return min(1.0, max(-1.0, 2.0 * value))

    matrix = [[0.0, 0.5], [float(coefficient), 0.0]] if coefficient is not None else None
    spec = (
        {"linear_system_variables": ["A", "B"], "linear_system_matrix": matrix}
        if matrix is not None
        else {"update_fn": feedback_update}
    )
    graph = _admg(
        ["A", "B"], [_edge("A", "B"), _edge("B", "A")], metadata={"well_posedness_spec": spec}
    )

    def checker(result: IdentificationResult) -> bool:
        if (
            result.status is not IdentificationStatus.ORACLE_NEEDED
            or result.estimand_ast is not None
            or result.hedge_certificate is not None
            or result.required_distributions
        ):
            raise AssertionError("a cyclic frontier must withhold the formula and the hedge")
        dynamic = DynamicSemanticsAttachment.model_validate(result.metadata["dynamic_semantics"])
        certificate = dynamic.markov_criterion_certificate
        witness = dynamic.well_posedness_witness
        evidence = witness.evidence
        if (
            dynamic.reduction_status is not DynamicReductionStatus.BLOCKED
            or certificate.source_graph_ref is not None
            or certificate.separation_claim.holds is not False
            or certificate.separation_claim.x_set != ("A",)
            or certificate.separation_claim.y_set != ("B",)
            or witness.status is not WellPosednessStatus.HEURISTIC_BLOCKED
            or dynamic.scope_statement.covered_families
        ):
            raise AssertionError("cyclic proof must bind the unresolved A→B reduction")

        limitations = set(result.metadata["frontier_sketch"]["known_limitations"])
        if (
            not {"sigma_separation_failed", "source_graph_artifact_binding_unavailable"}
            <= limitations
        ):
            raise AssertionError("cyclic frontier lost graph admission or sigma limitations")
        specific_trace: tuple[str, ...] = ()
        if coefficient is None:
            if any(feedback_update(point) != point for point in (-1.0, 0.0, 1.0)):
                raise AssertionError("nonlinear oracle must exhibit three distinct fixed points")
            if (
                witness.method != "numerical_sampling"
                or witness.confidence != "approximate"
                or evidence.get("proof_status") != "not_established"
                or evidence.get("well_posed") is not False
                or evidence.get("intervention_well_posed") is not None
                or evidence.get("solver_spec_digest") is not None
                or "solver_spec_content_identity_unavailable" not in limitations
            ):
                raise AssertionError("multiple numerical fixed points require a bounded witness")
            specific_trace = ("CYCLIC_FIXED_POINT_UNCERTAIN",)
        else:
            unique = 1 - Fraction(1, 2) * coefficient != 0
            if (
                witness.method != "exact_linear"
                or witness.confidence != "exact"
                or evidence.get("proof_status") != ("proved" if unique else "refuted")
                or evidence.get("well_posed") is not unique
                or evidence.get("intervention_well_posed") is not True
                or evidence.get("solver_spec_digest") is None
                or evidence.get("linear_system_profile")
                != {
                    "variables": ["A", "B"],
                    "matrix": matrix,
                    "equation_convention": "row=target,column=parent",
                }
            ):
                raise AssertionError(
                    "linear witness disagrees with det(I−A) and residual uniqueness"
                )
            if not unique:
                specific_trace = ("CYCLIC_NEGATIVE_IDENTITY_UNAVAILABLE",)

        expected_trace = (
            "CYCLIC_START",
            "CYCLIC_SCC",
            "CYCLIC_WELL_POSED",
            "CYCLIC_SIGMA_WARN",
            *specific_trace,
            "CYCLIC_FRONTIER_BOUNDARY",
        )
        if not is_rule_subsequence(result, expected_trace):
            raise AssertionError(f"cyclic trace does not support the witness: {result.proof_steps}")
        return True

    return BenchmarkCase(
        name=name,
        circuit=CIRCUIT,
        runner=lambda: cyclic_id_algorithm(frozenset({"A"}), frozenset({"B"}), graph),
        checker=checker,
        proof_step_extractor=rule_names_from_result,
        is_identifiable_extractor=lambda r: r.status is _IS_IDENTIFIED,
        tags=("cyclic", "symbolic_frontier_control"),
    )


def _mgraph_case(
    name: str,
    runner: Callable[[], object],
    expected_status: RecoverabilityStatus | IdentificationStatus,
    expected_formula: str | None,
    extra_checks: dict[str, object] | None = None,
) -> BenchmarkCase:
    # M-graph cases use either RecoverabilityStatus or IdentificationStatus
    is_recoverable = (
        expected_status is RecoverabilityStatus.RECOVERABLE or expected_status is _IS_IDENTIFIED
    )

    def checker(result: object) -> bool:
        if result.status != expected_status:
            raise AssertionError(f"mgraph expected status={expected_status}, got={result.status}")
        if expected_formula is not None:
            got = canon(latex_from_result(result))
            want = canon(expected_formula)
            if got != want:
                raise AssertionError(f"mgraph formula mismatch:\n  want: {want}\n  got : {got}")
        extra = extra_checks or {}
        if "blocking_r_nodes" in extra and result.blocking_r_nodes != extra["blocking_r_nodes"]:
            raise AssertionError(
                f"blocking_r_nodes: want={extra['blocking_r_nodes']}, got={result.blocking_r_nodes}"
            )
        if "rule_subsequence" in extra and not is_rule_subsequence(
            result, extra["rule_subsequence"]
        ):
            raise AssertionError(
                f"mgraph trace mismatch:\n  want: {extra['rule_subsequence']}\n"
                f"  got : {rule_names_from_result(result)}"
            )
        if extra.get("has_hedge") and (
            not hasattr(result, "hedge_certificate") or result.hedge_certificate is None
        ):
            raise AssertionError("expected hedge_certificate, got None")
        return True

    return BenchmarkCase(
        name=f"mgraph::{name}",
        circuit=CIRCUIT,
        runner=runner,
        checker=checker,
        proof_step_extractor=rule_names_from_result,
        is_identifiable_ground_truth=is_recoverable,
        is_identifiable_extractor=lambda r: (
            r.status is RecoverabilityStatus.RECOVERABLE or r.status is _IS_IDENTIFIED
        ),
        tags=("mgraph",),
    )


def _proof_trace_case(
    name: str, runner: Callable[[], object], expected_trace: tuple[str, ...]
) -> BenchmarkCase:
    def checker(result: object) -> bool:
        if not is_rule_subsequence(result, expected_trace):
            raise AssertionError(
                f"proof trace mismatch:\n  want: {expected_trace}\n"
                f"  got : {rule_names_from_result(result)}"
            )
        return True

    return BenchmarkCase(
        name=f"trace::{name}",
        circuit=CIRCUIT,
        runner=runner,
        checker=checker,
        proof_step_extractor=rule_names_from_result,
        tags=("trace",),
    )


_MISSING = object()  # sentinel for getattr checks in rule-application cases


def _sigma_calculus_case(
    name: str,
    runner: Callable[[], object],
    expected_rule_name: str,
    expected_attrs: dict[str, object],
) -> BenchmarkCase:
    """Benchmark case for a single sigma-calculus rule application.

    ``runner`` should return ``(rewritten_ref, step)`` or ``None``.
    """

    def checker(result: object) -> bool:
        if result is None:
            raise AssertionError(f"sigma {name}: rule did not apply (returned None)")
        rewritten, step = result
        if rewritten is None:
            raise AssertionError(f"sigma {name}: rewritten ref is None")
        if step is None:
            raise AssertionError(f"sigma {name}: proof step is None")
        if step.rule_name != expected_rule_name:
            raise AssertionError(
                f"sigma {name}: want rule_name={expected_rule_name!r}, got={step.rule_name!r}"
            )
        for attr, want in expected_attrs.items():
            got = getattr(rewritten, attr, _MISSING)
            if got is _MISSING:
                raise AssertionError(f"sigma {name}: rewritten has no attribute {attr!r}")
            if got != want:
                raise AssertionError(f"sigma {name}: rewritten.{attr}: want={want!r}, got={got!r}")
        return True

    def step_extractor(result: object) -> list[str]:
        if result is None:
            return []
        _, step = result
        return [step.rule_name] if step else []

    return BenchmarkCase(
        name=f"sigma::{name}",
        circuit=CIRCUIT,
        runner=runner,
        checker=checker,
        proof_step_extractor=step_extractor,
        tags=("sigma",),
    )


def _ctf_calculus_case(
    name: str,
    runner: Callable[[], object],
    expected_rule_name: str,
    expected_attrs: dict[str, object],
) -> BenchmarkCase:
    """Benchmark case for a single CTF-calculus rule application.

    ``runner`` should return ``(rewritten_node, step)`` or ``None``.
    """

    def checker(result: object) -> bool:
        if result is None:
            raise AssertionError(f"ctf {name}: rule did not apply (returned None)")
        rewritten, step = result
        if rewritten is None:
            raise AssertionError(f"ctf {name}: rewritten node is None")
        if step is None:
            raise AssertionError(f"ctf {name}: proof step is None")
        if step.rule_name != expected_rule_name:
            raise AssertionError(
                f"ctf {name}: want rule_name={expected_rule_name!r}, got={step.rule_name!r}"
            )
        for attr, want in expected_attrs.items():
            got = getattr(rewritten, attr, _MISSING)
            if got is _MISSING:
                raise AssertionError(f"ctf {name}: rewritten has no attribute {attr!r}")
            if got != want:
                raise AssertionError(f"ctf {name}: rewritten.{attr}: want={want!r}, got={got!r}")
        return True

    def step_extractor(result: object) -> list[str]:
        if result is None:
            return []
        _, step = result
        return [step.rule_name] if step else []

    return BenchmarkCase(
        name=f"ctf_calculus::{name}",
        circuit=CIRCUIT,
        runner=runner,
        checker=checker,
        proof_step_extractor=step_extractor,
        tags=("ctf_calculus",),
    )


def _recanting_witness_case(
    name: str,
    runner: Callable[[], object],
    expected_has_witness: bool,
) -> BenchmarkCase:
    """Benchmark case for the recanting-witness check.

    ``runner`` returns ``(has_witness: bool, witnesses: list)``.
    A false positive (has_witness=True when expected=False) is a blocker.
    """

    def checker(result: object) -> bool:
        has_witness, witnesses = result
        if has_witness != expected_has_witness:
            raise AssertionError(
                f"recanting_witness {name}: "
                f"want has_witness={expected_has_witness}, got={has_witness} "
                f"(witnesses={witnesses})"
            )
        if not expected_has_witness and witnesses:
            raise AssertionError(
                f"recanting_witness {name}: expected no witnesses, got={witnesses}"
            )
        return True

    return BenchmarkCase(
        name=f"recanting::{name}",
        circuit=CIRCUIT,
        runner=runner,
        checker=checker,
        # Treat "has_witness=False" as "identifiable" for false-positive tracking:
        # a false positive would be claiming a witness exists when there is none.
        is_identifiable_ground_truth=not expected_has_witness,
        is_identifiable_extractor=lambda r: not r[0],
        tags=("recanting",),
    )


# ---------------------------------------------------------------------------
# Gold cases — mirroring test_symbolic_gold_suite.py
# ---------------------------------------------------------------------------


def _build_id_cases() -> list[BenchmarkCase]:
    return [
        _id_case(
            "direct_dag",
            lambda: id_algorithm(
                treatment=frozenset({"X"}),
                outcome=frozenset({"Y"}),
                graph=_dag([("X", "Y")]),
            ),
            _IS_IDENTIFIED,
            r"P(Y \mid X)",
            ("G_FORMULA",),
        ),
        _id_case(
            "mediated_dag",
            lambda: id_algorithm(
                treatment=frozenset({"X"}),
                outcome=frozenset({"Y"}),
                graph=_dag([("X", "M"), ("M", "Y")]),
            ),
            _IS_IDENTIFIED,
            r"\sum_{M} P(M \mid X) \cdot P(Y \mid M)",
            ("G_FORMULA",),
        ),
        _id_case(
            "backdoor_dag",
            lambda: id_algorithm(
                treatment=frozenset({"X"}),
                outcome=frozenset({"Y"}),
                graph=_dag([("Z", "X"), ("Z", "Y"), ("X", "Y")]),
            ),
            _IS_IDENTIFIED,
            r"\sum_{Z} P(Z) \cdot P(Y \mid X, Z)",
            ("G_FORMULA",),
        ),
        _id_case(
            "ancestral_collapse",
            lambda: id_algorithm(
                treatment=frozenset({"X"}),
                outcome=frozenset({"Y"}),
                graph=_dag([("X", "Y")], extra_nodes=("W",)),
            ),
            _IS_IDENTIFIED,
            r"P(Y \mid X)",
            ("ANCESTRAL_COLLAPSE", "G_FORMULA"),
        ),
        _id_case(
            "napkin_observed_confounder",
            lambda: id_algorithm(
                treatment=frozenset({"X"}),
                outcome=frozenset({"Y"}),
                graph=_dag([("U", "X"), ("U", "Y"), ("X", "M"), ("M", "Y")]),
            ),
            _IS_IDENTIFIED,
            r"\sum_{M, U} P(U) \cdot P(M \mid X) \cdot P(Y \mid M, U)",
            ("G_FORMULA",),
        ),
        _id_case(
            "frontdoor_admg",
            lambda: id_algorithm(
                treatment=frozenset({"X"}),
                outcome=frozenset({"Y"}),
                graph=_admg(
                    ["X", "M", "Y"],
                    [_edge("X", "M"), _edge("M", "Y"), _edge("X", "Y", bidirected=True)],
                ),
            ),
            _IS_IDENTIFIED,
            r"\sum_{M} P(M \mid X) \cdot \sum_{X} P(Y \mid M, X) \cdot P(X)",
            ("FRONTDOOR",),
            tags=("frontdoor",),
        ),
        _id_case(
            "bow_arc_hedge",
            lambda: id_algorithm(
                treatment=frozenset({"X"}),
                outcome=frozenset({"Y"}),
                graph=_admg(
                    ["X", "Y"],
                    [_edge("X", "Y"), _edge("X", "Y", bidirected=True)],
                ),
            ),
            _IS_HEDGE,
            None,
            ("HEDGE",),
            tags=("hedge",),
        ),
        _id_case(
            "confounded_backdoor_hedge",
            lambda: id_algorithm(
                treatment=frozenset({"X"}),
                outcome=frozenset({"Y"}),
                graph=_admg(
                    ["X", "Y", "Z"],
                    [
                        _edge("Z", "X"),
                        _edge("Z", "Y"),
                        _edge("X", "Y"),
                        _edge("X", "Y", bidirected=True),
                    ],
                ),
            ),
            _IS_HEDGE,
            None,
            ("C_COMPONENT", "HEDGE"),
            tags=("hedge",),
        ),
    ]


def _build_idc_cases() -> list[BenchmarkCase]:
    return [
        _idc_case(
            "backdoor",
            lambda: idc_algorithm(
                treatment=frozenset({"X"}),
                outcome=frozenset({"Y"}),
                conditions=frozenset({"Z"}),
                graph=_dag([("Z", "X"), ("Z", "Y"), ("X", "Y")]),
            ),
            r"\frac{P(Z) \cdot P(Y \mid X, Z)}{P(Z)}",
        ),
        _idc_case(
            "mediated",
            lambda: idc_algorithm(
                treatment=frozenset({"X"}),
                outcome=frozenset({"Y"}),
                conditions=frozenset({"M"}),
                graph=_dag([("X", "M"), ("M", "Y")]),
            ),
            r"\frac{P(M \mid X) \cdot P(Y \mid M)}{P(M \mid X)}",
        ),
        _idc_case(
            "two_conditions",
            lambda: idc_algorithm(
                treatment=frozenset({"X"}),
                outcome=frozenset({"Y"}),
                conditions=frozenset({"W", "Z"}),
                graph=_dag([("Z", "X"), ("W", "Y"), ("Z", "Y"), ("X", "Y")]),
            ),
            r"\frac{P(W) \cdot P(Z) \cdot P(Y \mid W, X, Z)}{P(W, Z)}",
        ),
    ]


def _build_id_star_cases() -> list[BenchmarkCase]:
    bow = _admg(["X", "Y"], [_edge("X", "Y"), _edge("X", "Y", bidirected=True)])
    return [
        _id_star_case(
            "single_world_backdoor",
            lambda: id_star_algorithm(
                CtfQuery(
                    outcome="Y",
                    intervention=(("X", 1.0),),
                    conditioning=("Z",),
                    kind="single_world",
                ),
                _admg(
                    ["X", "Y", "Z"],
                    [_edge("Z", "X"), _edge("Z", "Y"), _edge("X", "Y")],
                ),
            ),
            _IS_IDENTIFIED,
            "P(Y_{X=1} | Z)",
            CounterfactualNode,
        ),
        _ett_case(
            "id_star",
            "same_arm_ett",
            _admg(["X", "Y", "Z"], [_edge("Z", "X"), _edge("Z", "Y"), _edge("X", "Y")]),
            factual_x=1,
            identifiable=True,
        ),
        _joint_coupling_case(
            "id_star::pn_without_coupling",
            lambda: id_star_algorithm(
                CtfQuery(
                    outcome="Y",
                    intervention=(("X", 1.0),),
                    evidence=(("Y", 1.0),),
                    kind="pn",
                ),
                _admg(["X", "Y"], [_edge("X", "Y")]),
            ),
            "P(Y_{X=0} | X=1, Y=1)",
        ),
        _joint_coupling_case(
            "id_star::joint_outcomes_without_coupling",
            lambda: id_star_algorithm(
                CtfQuery(
                    outcome="Y",
                    intervention=(("X", 1.0),),
                    reference_intervention=(("X", 0.0),),
                    kind="pns",
                ),
                _dag([("X", "Y")]),
            ),
            "P(Y_{X=1}, Y_{X=0})",
        ),
        _id_star_case(
            "nested",
            lambda: id_star_algorithm(
                CtfQuery(
                    outcome="Y",
                    intervention=(("X", 1.0),),
                    kind="nested",
                ),
                _admg(["X", "Y"], [_edge("X", "Y")]),
            ),
            _IS_IDENTIFIED,
            "P(Y_{X=1})",
            NestedCounterfactualNode,
        ),
        # Negative cases — bow arc
        _id_star_case(
            "bow_arc_single_world_negative",
            lambda: id_star_algorithm(
                CtfQuery(outcome="Y", intervention=(("X", 1.0),), kind="single_world"),
                bow,
            ),
            _IS_HEDGE,
            "P(Y_{X=1})",
            None,
            check_trace=False,
        ),
        _ett_case("id_star", "bow_same_arm_ett", bow, factual_x=1, identifiable=True),
        _ett_case("id_star", "bow_opposite_arm_ett", bow, factual_x=0, identifiable=False),
    ]


def _build_idc_star_cases() -> list[BenchmarkCase]:
    bow = _admg(["X", "Y"], [_edge("X", "Y"), _edge("X", "Y", bidirected=True)])
    return [
        _ett_case(
            "idc_star",
            "same_arm_ett_with_z",
            _admg(["X", "Y", "Z"], [_edge("Z", "X"), _edge("Z", "Y"), _edge("X", "Y")]),
            factual_x=1,
            conditioning=("Z",),
            identifiable=True,
        ),
        _joint_coupling_case(
            "idc_star::pn_without_coupling",
            lambda: idc_star_algorithm(
                CtfQuery(
                    outcome="Y",
                    intervention=(("X", 1.0),),
                    evidence=(("X", 1.0), ("Y", 1.0)),
                    kind="pn",
                ),
                _admg(["X", "Y"], [_edge("X", "Y")]),
            ),
            "P(Y_{X=0} | X=1, Y=1)",
        ),
        _ett_case("idc_star", "bow_same_arm_ett", bow, factual_x=1, identifiable=True),
        _ett_case("idc_star", "bow_opposite_arm_ett", bow, factual_x=0, identifiable=False),
        _ett_case(
            "idc_star",
            "unconfounded_opposite_arm_ett",
            _dag([("X", "Y")]),
            factual_x=0,
            identifiable=True,
        ),
    ]


def _build_z_id_cases() -> list[BenchmarkCase]:
    # The same observational bow holds across the exact, joint and proxy trials.
    graph = build_mediator_trial_graph()

    def run_trial(regime: frozenset[str], trial_ref: str | None = "trial") -> IdentificationResult:
        return z_id_algorithm(
            treatment=frozenset({"X"}),
            outcome=frozenset({"Y"}),
            z_interventions=regime,
            graph=graph,
            dataset_ref="observations",
            experimental_dataset_ref=trial_ref,
        )

    return [
        _transport_id_case(
            "z_id",
            "mediator_uses_observations",
            lambda: z_id_algorithm(
                treatment=frozenset({"X"}),
                outcome=frozenset({"Y"}),
                z_interventions=frozenset({"M"}),
                graph=_dag([("X", "M"), ("M", "Y")]),
                dataset_ref="observations",
                experimental_dataset_ref="trial",
            ),
            _IS_IDENTIFIED,
            r"\sum_{M} P(M \mid X) \cdot P(Y \mid M)",
            ("G_FORMULA",),
            expected_factors=(
                DistributionRef(
                    domain=DistributionDomain.SOURCE,
                    variables=("M",),
                    conditioning=("X",),
                    dataset_ref="observations",
                ),
                DistributionRef(
                    domain=DistributionDomain.SOURCE,
                    variables=("Y",),
                    conditioning=("M",),
                    dataset_ref="observations",
                ),
            ),
        ),
        _transport_id_case(
            "z_id",
            "exact_treatment_trial",
            lambda: run_trial(frozenset({"X"})),
            _IS_IDENTIFIED,
            r"P(Y \mid do(X))",
            ("Z_EXACT_TRIAL",),
            expected_factors=(
                DistributionRef(
                    domain=DistributionDomain.EXPERIMENTAL,
                    variables=("Y",),
                    intervention_set=("X",),
                    dataset_ref="trial",
                ),
            ),
        ),
        _transport_id_case(
            "z_id",
            "joint_trial_with_observations_needs_derivation",
            lambda: run_trial(frozenset({"X", "M"})),
            IdentificationStatus.ORACLE_NEEDED,
            None,
            ("ORACLE",),
            identifiable_from_inputs=True,
            check_reference=check_joint_trial_reference,
            expected_limitation="z_experimental_derivation_unsupported",
        ),
        _transport_id_case(
            "z_id",
            "mediator_trial_cannot_supply_treatment_only_law",
            lambda: run_trial(frozenset({"M"})),
            IdentificationStatus.ORACLE_NEEDED,
            None,
            (),
        ),
        _transport_id_case(
            "z_id",
            "exact_trial_requires_its_ref",
            lambda: run_trial(frozenset({"X"}), trial_ref=None),
            IdentificationStatus.ORACLE_NEEDED,
            None,
            (),
        ),
        _transport_id_case(
            "z_id",
            "no_z_falls_back_to_dag_id",
            lambda: z_id_algorithm(
                treatment=frozenset({"X"}),
                outcome=frozenset({"Y"}),
                z_interventions=frozenset(),
                graph=_dag([("X", "Y")]),
            ),
            _IS_IDENTIFIED,
            r"P(Y \mid X)",
            ("G_FORMULA",),
        ),
        _transport_id_case(
            "z_id",
            "bow_arc_with_irrelevant_z_not_false_positive",
            lambda: z_id_algorithm(
                treatment=frozenset({"X"}),
                outcome=frozenset({"Y"}),
                z_interventions=frozenset({"Z"}),
                graph=_admg(
                    ["X", "Y", "Z"],
                    [_edge("X", "Y"), _edge("X", "Y", bidirected=True)],
                ),
            ),
            _IS_HEDGE,
            None,
            ("HEDGE",),
        ),
    ]


def _build_mz_id_cases() -> list[BenchmarkCase]:
    return [
        _transport_id_case(
            "mz_id",
            "single_exact_trial_domain",
            lambda: mz_id_algorithm(
                treatment=frozenset({"X"}),
                outcome=frozenset({"Y"}),
                source_domains=[
                    SourceDomain(
                        domain_id="d1", z_interventions=frozenset({"X"}), dataset_ref="trial"
                    ),
                ],
                graph=_dag([("X", "Y")]),
            ),
            _IS_IDENTIFIED,
            r"P(Y \mid do(X))",
            ("Z_EXACT_TRIAL",),
            expected_factors=(
                DistributionRef(
                    domain=DistributionDomain.EXPERIMENTAL,
                    variables=("Y",),
                    intervention_set=("X",),
                    dataset_ref="trial",
                ),
            ),
        ),
        _transport_id_case(
            "mz_id",
            "single_selection_domain",
            lambda: mz_id_algorithm(
                treatment=frozenset({"X"}),
                outcome=frozenset({"Y"}),
                source_domains=[SourceDomain(domain_id="d1", s_nodes=frozenset({"X"}))],
                graph=_dag([("X", "Y")]),
            ),
            _IS_IDENTIFIED,
            r"P(Y \mid X)",
            (("S_AUGMENT", "C_COMPONENT"), ("S_AUGMENT", "G_FORMULA")),
        ),
        _transport_id_case(
            "mz_id",
            "bow_arc_no_domains_hedge",
            lambda: mz_id_algorithm(
                treatment=frozenset({"X"}),
                outcome=frozenset({"Y"}),
                source_domains=[],
                graph=_admg(
                    ["X", "Y"],
                    [_edge("X", "Y"), _edge("X", "Y", bidirected=True)],
                ),
            ),
            _IS_HEDGE,
            None,
            ("HEDGE",),
        ),
    ]


def _build_transport_cases() -> list[BenchmarkCase]:
    return [
        _transport_case(
            "direct",
            lambda: _transport_result(
                build_selection_diagram(
                    _source_context().model_copy(update={"context_id": "A"}),
                    _source_context().model_copy(update={"context_id": "A"}),
                    CausalGraphModel(
                        graph_type=GraphType.DAG,
                        nodes=["tax_rate", "gdp_growth"],
                        edges=[CausalEdge(src="tax_rate", dst="gdp_growth")],
                    ),
                ),
                treatment="tax_rate",
                outcome="gdp_growth",
            ),
            TransportabilityStatus.IDENTIFIED,
            TransportMode.DIRECT,
            None,
        ),
        _transport_case(
            "frontdoor_like",
            lambda: _transport_result(
                build_selection_diagram(
                    _source_context(),
                    _target_context(),
                    CausalGraphModel(
                        graph_type=GraphType.DAG,
                        nodes=["tax_rate", "tax_compliance", "gdp_growth"],
                        edges=[
                            CausalEdge(src="tax_rate", dst="tax_compliance"),
                            CausalEdge(src="tax_compliance", dst="gdp_growth"),
                        ],
                    ),
                ),
                treatment="tax_rate",
                outcome="gdp_growth",
            ),
            TransportabilityStatus.IDENTIFIED,
            TransportMode.TRANSPORT_FORMULA,
            "P*(gdp_growth|do(tax_rate))",
        ),
        _partial_graph_case(GraphType.CPDAG),
        _partial_graph_case(GraphType.PAG),
    ]


def _build_ctf_transport_cases() -> list[BenchmarkCase]:
    _s_node_y = SNode(
        target_variable="Y",
        context_dimension="mechanism_shift",
        source_value=0.0,
        target_value=1.0,
        delta=1.0,
        severity="medium",
    )
    return [
        _joint_coupling_case(
            "ctf_transport::pn_without_coupling",
            lambda: ctf_transportability(
                CtfQuery(
                    outcome="Y",
                    intervention=(("X", 1.0),),
                    evidence=(("Y", 1.0),),
                    kind="pn",
                ),
                build_ctf_selection_diagram(
                    graph=_dag([("X", "Y")]),
                    s_nodes=[_s_node_y],
                ),
            ),
            "P(Y_{X=0} | X=1, Y=1)",
        ),
        _ctf_reduction_case("ctf_transport::target_observation_unbound", shift_outcome=True),
        _ctf_transport_case(
            "bow_arc_negative",
            lambda: ctf_transportability(
                CtfQuery(outcome="Y", intervention=(("X", 1.0),), kind="single_world"),
                build_ctf_selection_diagram(
                    graph=_admg(
                        ["X", "Y"],
                        [_edge("X", "Y"), _edge("X", "Y", bidirected=True)],
                    ),
                    s_nodes=[_s_node_y],
                ),
            ),
            "negative",
            None,
            (),
        ),
    ]


def _build_cyclic_cases() -> list[BenchmarkCase]:
    return [
        _cyclic_frontier_case("cyclic::exact_linear_unbound", Fraction(1, 4)),
        _cyclic_frontier_case("cyclic::numerical_multiple_fixed_points", None),
    ]


def _build_mgraph_cases() -> list[BenchmarkCase]:
    return [
        _mgraph_case(
            "mcar",
            lambda: recoverability_test(
                query_vars=frozenset({"X", "Y"}),
                graph=build_mgraph(
                    substantive_vars=["X", "Y"],
                    directed_edges=[("X", "Y")],
                    missingness_map={"X": MissingnessKind.MCAR},
                ),
                mgraph_meta=extract_mgraph_metadata(
                    build_mgraph(
                        substantive_vars=["X", "Y"],
                        directed_edges=[("X", "Y")],
                        missingness_map={"X": MissingnessKind.MCAR},
                    )
                ),
            ),
            RecoverabilityStatus.RECOVERABLE,
            r"P(X^{\text{obs}} \mid R_X=1) \cdot P(Y^{\text{obs}} \mid X)",
        ),
        _mgraph_case(
            "mar",
            lambda: recoverability_test(
                query_vars=frozenset({"X", "Y"}),
                graph=build_mgraph(
                    substantive_vars=["X", "Y"],
                    directed_edges=[("Y", "R_X")],
                    missingness_map={"X": MissingnessKind.MAR},
                ),
                mgraph_meta=extract_mgraph_metadata(
                    build_mgraph(
                        substantive_vars=["X", "Y"],
                        directed_edges=[("Y", "R_X")],
                        missingness_map={"X": MissingnessKind.MAR},
                    )
                ),
            ),
            RecoverabilityStatus.RECOVERABLE,
            r"P(X^{\text{obs}} \mid R_X=1) \cdot P(Y^{\text{obs}} \mid X)",
        ),
        _mgraph_case(
            "mnar",
            lambda: recoverability_test(
                query_vars=frozenset({"X", "Y"}),
                graph=build_mgraph(
                    substantive_vars=["X", "Y"],
                    directed_edges=[("X", "Y")],
                    missingness_map={"X": MissingnessKind.MNAR},
                ),
                mgraph_meta=extract_mgraph_metadata(
                    build_mgraph(
                        substantive_vars=["X", "Y"],
                        directed_edges=[("X", "Y")],
                        missingness_map={"X": MissingnessKind.MNAR},
                    )
                ),
            ),
            RecoverabilityStatus.NOT_RECOVERABLE,
            None,
            extra_checks={
                "blocking_r_nodes": frozenset({"R_X"}),
            },
        ),
        _mgraph_case(
            "full_law_stage2_hedge",
            lambda: full_law_identify(
                treatment=frozenset({"X"}),
                outcome=frozenset({"Y"}),
                graph=build_mgraph(
                    substantive_vars=["X", "Y"],
                    directed_edges=[("X", "Y")],
                    bidirected_edges=[("X", "Y")],
                    missingness_map={"X": MissingnessKind.MCAR},
                ),
                mgraph_meta=extract_mgraph_metadata(
                    build_mgraph(
                        substantive_vars=["X", "Y"],
                        directed_edges=[("X", "Y")],
                        bidirected_edges=[("X", "Y")],
                        missingness_map={"X": MissingnessKind.MCAR},
                    )
                ),
            ),
            _IS_HEDGE,
            None,
            extra_checks={
                "has_hedge": True,
                "rule_subsequence": ("FULL_LAW_STAGE1_PASS", "HEDGE", "FULL_LAW_STAGE2"),
            },
        ),
    ]


def _build_proof_trace_cases() -> list[BenchmarkCase]:
    return [
        _proof_trace_case(
            "id_direct",
            lambda: id_algorithm(
                treatment=frozenset({"X"}),
                outcome=frozenset({"Y"}),
                graph=_dag([("X", "Y")]),
            ),
            ("G_FORMULA",),
        ),
        _proof_trace_case(
            "id_frontdoor",
            lambda: id_algorithm(
                treatment=frozenset({"X"}),
                outcome=frozenset({"Y"}),
                graph=_admg(
                    ["X", "M", "Y"],
                    [_edge("X", "M"), _edge("M", "Y"), _edge("X", "Y", bidirected=True)],
                ),
            ),
            ("FRONTDOOR",),
        ),
        _proof_trace_case(
            "idc",
            lambda: idc_algorithm(
                treatment=frozenset({"X"}),
                outcome=frozenset({"Y"}),
                conditions=frozenset({"Z"}),
                graph=_dag([("Z", "X"), ("Z", "Y"), ("X", "Y")]),
            ),
            ("IDC_DECOMPOSE", "IDC_POSITIVITY"),
        ),
        _proof_trace_case(
            "id_star_single_world",
            lambda: id_star_algorithm(
                CtfQuery(
                    outcome="Y",
                    intervention=(("X", 1.0),),
                    kind="single_world",
                ),
                _admg(["X", "Y"], [_edge("X", "Y")]),
            ),
            ("ID_STAR_STEP1", "ID_STAR_STEP2", "ID_STAR_STEP3", "ID_STAR_STEP5"),
        ),
        _ctf_reduction_case("trace::ctf_transport_source_reduction", shift_outcome=False),
        _cyclic_frontier_case("trace::cyclic_singular_unbound", Fraction(2)),
    ]


def _build_sigma_calculus_cases() -> list[BenchmarkCase]:
    return [
        _sigma_calculus_case(
            "rule1_conditioning_drop",
            lambda: (
                apply_sigma_rule1(
                    DistributionRef(
                        domain=DistributionDomain.SOURCE,
                        variables=("Y",),
                        intervention_set=("X",),
                        conditioning=("Z",),
                    ),
                    _dag([("X", "Y"), ("Z", "X")]),
                    frozenset({"Z"}),
                    frozenset({"Z"}),
                )
                or (None, None)
            ),
            "SIGMA_R1",
            {"conditioning": ()},
        ),
        _sigma_calculus_case(
            "rule2_intervention_to_conditioning",
            lambda: (
                apply_sigma_rule2(
                    DistributionRef(
                        domain=DistributionDomain.SOURCE,
                        variables=("Y",),
                        intervention_set=("X", "Z"),
                        conditioning=(),
                    ),
                    _dag([("Z", "X"), ("X", "Y")]),
                    frozenset({"Z"}),
                    frozenset({"Z"}),
                )
                or (None, None)
            ),
            "SIGMA_R2",
            {"intervention_set": ("X",), "conditioning": ("Z",)},
        ),
        _sigma_calculus_case(
            "rule3_intervention_removal",
            lambda: (
                apply_sigma_rule3(
                    DistributionRef(
                        domain=DistributionDomain.SOURCE,
                        variables=("Y",),
                        intervention_set=("X", "Z"),
                        conditioning=(),
                    ),
                    _dag([("X", "Y"), ("Z", "X")]),
                    frozenset({"Z"}),
                    frozenset({"Z"}),
                )
                or (None, None)
            ),
            "SIGMA_R3",
            {"intervention_set": ("X",)},
        ),
    ]


def _build_ctf_calculus_cases() -> list[BenchmarkCase]:
    def _ctf_node1() -> tuple[CounterfactualNode | None, IRProofStep | None]:
        node = CounterfactualNode(
            variable="Y",
            intervention={"X": 1.0},
            conditioning=("Z",),
            world_index=0,
        )
        ast = EstimandAST(
            query_str="P(Y_{X=1}|Z)",
            root=node,
            treatment="X",
            outcome="Y",
            all_variables=("X", "Y", "Z"),
            identification_method="ctf",
        )
        amn, _ = _build_amn_for_ast(ast, _dag([("X", "Y"), ("Z", "X")]))
        return apply_ctf_rule1(node, amn, frozenset({"Z"})) or (None, None)

    def _ctf_node2() -> tuple[CounterfactualNode | None, IRProofStep | None]:
        node = CounterfactualNode(
            variable="Y",
            intervention={"X": 1.0, "Z": 1.0},
            conditioning=(),
            world_index=0,
        )
        ast = EstimandAST(
            query_str="P(Y_{X=1,Z=1})",
            root=node,
            treatment="X",
            outcome="Y",
            all_variables=("X", "Y", "Z"),
            identification_method="ctf",
        )
        amn, _ = _build_amn_for_ast(ast, _dag([("Z", "X"), ("X", "Y")]))
        return apply_ctf_rule2(node, amn, frozenset({"Z"})) or (None, None)

    def _ctf_node3() -> tuple[CounterfactualNode | None, IRProofStep | None]:
        node = CounterfactualNode(
            variable="Y",
            intervention={"X": 1.0, "Z": 1.0},
            conditioning=(),
            world_index=0,
        )
        ast = EstimandAST(
            query_str="P(Y_{X=1,Z=1})",
            root=node,
            treatment="X",
            outcome="Y",
            all_variables=("X", "Y", "Z"),
            identification_method="ctf",
        )
        amn, _ = _build_amn_for_ast(ast, _dag([("X", "Y"), ("Z", "X")]))
        return apply_ctf_rule3(node, amn, frozenset({"Z"})) or (None, None)

    return [
        _ctf_calculus_case(
            "rule1_conditioning_drop",
            _ctf_node1,
            "CTF_R1",
            {"conditioning": ()},
        ),
        _ctf_calculus_case(
            "rule2_intervention_to_conditioning",
            _ctf_node2,
            "CTF_R2",
            {"intervention": {"X": 1.0}, "conditioning": ("Z",)},
        ),
        _ctf_calculus_case(
            "rule3_intervention_removal",
            _ctf_node3,
            "CTF_R3",
            {"intervention": {"X": 1.0}},
        ),
    ]


def _build_recanting_witness_cases() -> list[BenchmarkCase]:
    return [
        _recanting_witness_case(
            "clean_dag_no_witness",
            lambda: _recanting_witness_check(
                "T",
                "Y",
                ("M",),
                {"T": ["M"], "M": ["Y"], "Y": []},
            ),
            expected_has_witness=False,
        ),
        _recanting_witness_case(
            "recanting_path_has_witness",
            lambda: _recanting_witness_check(
                "T",
                "Y",
                ("M",),
                {"T": ["M", "Y"], "M": ["Y"], "Y": []},
            ),
            expected_has_witness=True,
        ),
    ]


# ---------------------------------------------------------------------------
# y0 comparison
# ---------------------------------------------------------------------------

# Reference cases for y0 comparison.
# Each tuple: (name, treatment, outcome, directed_edges, bidirected_edges, expected_identifiable)
_Y0_REFERENCE_CASES: list[tuple[str, frozenset, frozenset, list, list, bool]] = [
    (
        "direct_dag",
        frozenset({"X"}),
        frozenset({"Y"}),
        [("X", "Y")],
        [],
        True,
    ),
    (
        "mediated_dag",
        frozenset({"X"}),
        frozenset({"Y"}),
        [("X", "M"), ("M", "Y")],
        [],
        True,
    ),
    (
        "backdoor_dag",
        frozenset({"X"}),
        frozenset({"Y"}),
        [("Z", "X"), ("Z", "Y"), ("X", "Y")],
        [],
        True,
    ),
    (
        "frontdoor_admg",
        frozenset({"X"}),
        frozenset({"Y"}),
        [("X", "M"), ("M", "Y")],
        [("X", "Y")],
        True,
    ),
    (
        "bow_arc_hedge",
        frozenset({"X"}),
        frozenset({"Y"}),
        [("X", "Y")],
        [("X", "Y")],
        False,
    ),
    (
        "confounded_backdoor_hedge",
        frozenset({"X"}),
        frozenset({"Y"}),
        [("Z", "X"), ("Z", "Y"), ("X", "Y")],
        [("X", "Y")],
        False,
    ),
]


def _run_y0_comparison(report: BenchmarkReport) -> dict[str, Any]:
    """Compare identifiability verdicts with y0 on key gold-suite cases.

    Runs _y0_check_case() against _Y0_REFERENCE_CASES and asserts that
    PolicyOS and y0 agree on identifiability status.  Returns a summary dict.
    """
    if not y0_available():
        return {"skipped": True, "reason": "y0 not installed"}

    agreements = 0
    disagreements: list[str] = []
    errors: list[str] = []

    for name, treatment, outcome, directed, bidirected, expected_id in _Y0_REFERENCE_CASES:
        cmp = _y0_check_case(
            treatment=treatment,
            outcome=outcome,
            directed_edges=directed,
            bidirected_edges=bidirected,
            expected_identifiable=expected_id,
        )
        if cmp is None:
            # y0 became unavailable mid-run
            break
        if "error" in cmp:
            errors.append(f"{name}: {cmp['error']}")
        elif cmp.get("agreed"):
            agreements += 1
        else:
            disagreements.append(f"{name}: PolicyOS={expected_id}, y0={cmp.get('y0_identifiable')}")

    return {
        "skipped": False,
        "comparable_cases": len(_Y0_REFERENCE_CASES),
        "agreements": agreements,
        "disagreements": disagreements,
        "errors": errors,
        "all_agreed": len(disagreements) == 0 and len(errors) == 0,
    }


def _y0_check_case(
    treatment: frozenset[str],
    outcome: frozenset[str],
    directed_edges: list[tuple[str, str]],
    bidirected_edges: list[tuple[str, str]],
    expected_identifiable: bool,
) -> dict[str, Any] | None:
    """Run y0 identification on a simple graph and return agreement status.

    Returns None if y0 is not available.
    """
    if not y0_available():
        return None

    try:
        from y0.dsl import P, Variable
        from y0.graph import NxMixedGraph

        y0_identify = None
        y0_identify_outcomes = None
        y0_identification_cls = None
        try:
            from y0.algorithm.identify.api import identify_outcomes as y0_identify_outcomes
        except Exception:
            y0_identify_outcomes = None
        try:
            from y0.algorithm.identify import identify as y0_identify
        except Exception:
            y0_identify = None
        try:
            from y0.algorithm.identify.utils import Identification as Y0Identification

            y0_identification_cls = Y0Identification
        except Exception:
            y0_identification_cls = None

        g = NxMixedGraph.from_edges(
            directed=directed_edges,
            undirected=[(u, v) for u, v in bidirected_edges],
        )
        # Build a simple query: P(Y | do(X)) where Y and X are the first elements
        y_var = Variable(next(iter(outcome)))
        x_var = Variable(next(iter(treatment)))
        query = P(y_var @ x_var)

        try:
            if y0_identify_outcomes is not None:
                y0_result = y0_identify_outcomes(
                    graph=g,
                    treatments=x_var,
                    outcomes=y_var,
                )
            elif y0_identify is not None and y0_identification_cls is not None:
                identification = y0_identification_cls.from_expression(graph=g, query=query)
                y0_result = y0_identify(identification)
            elif y0_identify is not None:
                y0_result = y0_identify(query, g)
            else:
                raise RuntimeError("y0 identify API unavailable")
            y0_identifiable = y0_result is not None
        except Exception:
            y0_identifiable = False

        agreed = y0_identifiable == expected_identifiable
        return {
            "y0_identifiable": y0_identifiable,
            "policy_os_identifiable": expected_identifiable,
            "agreed": agreed,
        }
    except Exception as exc:
        return {"error": str(exc)}


# ---------------------------------------------------------------------------
# JSON report serialisation
# ---------------------------------------------------------------------------


def _symbolic_case_evidence(case: CaseResult) -> dict[str, Any]:
    result = case.result_payload
    if isinstance(result, dict) and "transport_result" in result:
        transport = result["transport_result"]
        proof = result.get("proof_bundle", {})
        return {
            "status": transport["status"],
            "query": transport["query"],
            "source_graph_type": transport["source_graph_type"],
            "limitation": transport["unsupported_reason"],
            "proof_status": proof.get("proof_status"),
            "proof_completeness": proof.get("completeness_regime"),
            "proof_trace": proof.get("proof_trace"),
        }
    if not isinstance(result, IdentificationResult):
        return {}
    ast = result.estimand_ast
    hedge = result.hedge_certificate
    return {
        "status": result.status.value,
        "query": result.query_str,
        "algorithm_version": result.algorithm_version,
        "estimand_ast": ast.model_dump(mode="json") if ast is not None else None,
        "required_distributions": [
            factor.model_dump(mode="json") for factor in result.required_distributions
        ],
        "proof_rules": case.proof_steps,
        "hedge": (
            {
                "treatment": sorted(hedge.treatment),
                "outcome": sorted(hedge.outcome),
                "forest": sorted(hedge.hedge_forest),
                "root": sorted(hedge.hedge_root),
                "witness": sorted(hedge.c_component_witness),
            }
            if hedge is not None
            else None
        ),
        "limitation": (
            result.metadata.get("limitation")
            or result.metadata.get("limitation_reason")
            or result.metadata.get("frontier_reason")
            or (
                "CTF_TARGET_OBSERVATION_REQUIRED"
                if "CTF_TARGET_OBSERVATION_REQUIRED" in case.proof_steps
                else None
            )
        ),
        "dynamic_semantics": result.metadata.get("dynamic_semantics"),
        "frontier_limitations": result.metadata.get("frontier_sketch", {}).get("known_limitations"),
    }


def _symbolic_obligation_resolved(evidence: dict[str, Any]) -> bool:
    return evidence.get("status") in {"identified", "hedge_found"} and not evidence.get(
        "limitation"
    )


def _report_to_dict(
    report: BenchmarkReport,
    *,
    mode: BenchmarkMode,
    preflight: dict[str, Any],
    y0_summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    blockers = [b.name for b in report.blocker_cases()]
    registered = _build_cases()
    evidence_cases = {case.name for case in _claim_replay_cases(registered)}
    selected_evidence = {
        case.name: _symbolic_case_evidence(case)
        for case in report.cases
        if case.name in evidence_cases
    }
    release_checks = {
        "full_registered_selection": Counter(case.name for case in report.cases)
        == Counter(case.name for case in registered),
        "all_cases_passed_within_budget": (
            report.n_total() > 0
            and report.n_passed() == report.n_total()
            and not report.n_over_budget()
        ),
        "native_frontier_obligations_resolved": selected_evidence.keys() == evidence_cases
        and all(_symbolic_obligation_resolved(evidence) for evidence in selected_evidence.values()),
    }
    return build_report_payload(
        report,
        suite_id="symbolic",
        mode=mode.value,
        preflight=preflight,
        sub_circuit="symbolic",
        proof_class="frontier_correctness",
        release_gate_results={"checks": release_checks, "passes_all": all(release_checks.values())},
        case_details_builder=lambda case: (
            {"identification_evidence": selected_evidence[case.name]}
            if case.name in selected_evidence
            else {}
        ),
        extra={
            "blocker_false_positives": blockers,
            "is_blocker": len(blockers) > 0,
            "y0_summary": y0_summary,
        },
    )


def _write_stdout_line(line: str) -> None:
    """Write one CLI line with the same newline behavior as ``print``."""
    sys.stdout.write(f"{line}\n")


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------


def _build_transport_id_cases() -> list[BenchmarkCase]:
    return [*_build_z_id_cases(), *_build_mz_id_cases()]


def _build_cases() -> list[BenchmarkCase]:
    return [
        *_build_id_cases(),
        *_build_idc_cases(),
        *_build_id_star_cases(),
        *_build_idc_star_cases(),
        *_build_transport_id_cases(),
        *_build_transport_cases(),
        *_build_ctf_transport_cases(),
        *_build_cyclic_cases(),
        *_build_mgraph_cases(),
        *_build_proof_trace_cases(),
        *_build_sigma_calculus_cases(),
        *_build_ctf_calculus_cases(),
        *_build_recanting_witness_cases(),
    ]


def _claim_replay_cases(cases: list[BenchmarkCase]) -> list[BenchmarkCase]:
    tags = {"z_id", "mz_id", "symbolic_frontier_control"}
    return [case for case in cases if tags.intersection(case.tags)]


def build_harness() -> BenchmarkHarness:
    """Build a BenchmarkHarness pre-loaded with all symbolic gold cases."""
    harness = BenchmarkHarness()
    harness.register_many(_build_cases())
    return harness


def check_symbolic_claim_report(payload: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    """Reconcile the report and replay the registered experimental and frontier controls."""
    verified_experimental_ids: list[str] = []
    verified_frontier_ids: list[str] = []
    limitations: list[dict[str, Any]] = []
    verification = {
        "verified_experimental_id_case_ids": verified_experimental_ids,
        "verified_symbolic_frontier_case_ids": verified_frontier_ids,
        "symbolic_frontier_limitations": limitations,
    }
    if payload.get("suite_id") != "symbolic":
        return verification, "symbolic report identifies the wrong suite"
    cases = _build_cases()
    expected_ids = {case.name for case in cases}
    rows = payload.get("cases")
    if not isinstance(rows, list):
        return verification, "symbolic claim requires the full registered case report"

    reported: dict[str, dict[str, Any]] = {}
    for row in rows:
        case_id = row.get("case_id") if isinstance(row, dict) else None
        if not isinstance(case_id, str) or case_id != row.get("name") or case_id in reported:
            return (
                verification,
                "symbolic case report contains a malformed or duplicate case identity",
            )
        reported[case_id] = row

    if reported.keys() != expected_ids:
        missing = sorted(expected_ids - reported.keys())
        unexpected = sorted(reported.keys() - expected_ids)
        return verification, (
            "symbolic case selection differs from the registry "
            f"(missing={missing}, extra={unexpected})"
        )
    passed = sum(row.get("verdict") == "PASS" for row in rows)
    if payload.get("n_total") != len(rows) or payload.get("n_passed") != passed:
        return verification, "symbolic report totals disagree with the full registered case report"

    harness = BenchmarkHarness()
    selected = _claim_replay_cases(cases)
    selected_frontier_ids = {
        case.name for case in selected if "symbolic_frontier_control" in case.tags
    }
    harness.register_many(selected)
    for case in harness.run(circuit=CIRCUIT).cases:
        if not case.passed or case.runtime_budget_exceeded:
            error = case.error_msg or "over budget"
            return verification, f"current symbolic replay failed for {case.name}: {error}"
        row = reported[case.name]
        evidence = _symbolic_case_evidence(case)
        if (
            not evidence
            or row.get("status") != "passed"
            or row.get("verdict") != "PASS"
            or row.get("identification_evidence") != evidence
            or row.get("is_identifiable_gt") is not case.is_identifiable_gt
            or row.get("is_identifiable_pred") is not case.is_identifiable_pred
        ):
            return verification, (
                f"reported identification evidence differs from current replay for {case.name}"
            )
        if case.name in selected_frontier_ids:
            verified_frontier_ids.append(case.name)
        else:
            verified_experimental_ids.append(case.name)
        if not _symbolic_obligation_resolved(evidence):
            limitations.append(
                {
                    "case_id": case.name,
                    "status": evidence["status"],
                    "is_identifiable_ground_truth": case.is_identifiable_gt,
                    "reason": evidence.get("limitation"),
                    "proof_rules": case.proof_steps,
                }
            )
    if any(row.get("status") != "passed" or row.get("verdict") != "PASS" for row in rows):
        return verification, "symbolic case report requires an in-budget pass for every case"
    if limitations:
        return verification, "symbolic completeness requires verified resolution of frontier limits"
    release_gate = payload.get("release_gate_results")
    if not isinstance(release_gate, dict) or release_gate.get("passes_all") is not True:
        return verification, "symbolic release gate requires an explicit pass"
    return verification, None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Circuit 1 — Symbolic / Identification benchmark")
    parser.add_argument(
        "--y0-compare",
        action="store_true",
        help="Include y0 comparison (requires y0 >=0.2 installed)",
    )
    parser.add_argument(
        "--json",
        metavar="FILE",
        help="Write full JSON report to FILE",
    )
    parser.add_argument(
        "--tags",
        nargs="*",
        metavar="TAG",
        help="Run only cases with these tags (e.g. id idc hedge frontdoor)",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress per-case output; print only the summary",
    )
    parser.add_argument(
        "--mode",
        choices=[mode.value for mode in BenchmarkMode],
        default=None,
        help="Benchmark strictness mode (default: smoke or $BENCH_MODE)",
    )
    args = parser.parse_args(argv)

    mode = resolve_mode(args.mode)
    comparator_status = {
        "y0": "available" if y0_available() else "missing",
    }
    preflight = build_preflight(
        mode=mode.value,
        data_source="symbolic_gold_suite",
        dependency_status={"python_modules": dependency_status(["numpy", "y0"])},
        comparator_status=comparator_status,
        degraded_reasons=[]
        if comparator_status["y0"] == "available"
        else ["y0 comparator unavailable"],
    )
    print_preflight(preflight)

    gaps = acceptance_gaps(
        mode,
        require_modules={"y0": comparator_status["y0"] == "available"},
    )
    if gaps:
        _write_stdout_line("Symbolic acceptance preflight failed:")
        for gap in gaps:
            _write_stdout_line(f"  - {gap}")
        return 2

    harness = build_harness()
    report = harness.run(
        circuit=BenchmarkCircuit.SYMBOLIC,
        tags=args.tags or None,
    )

    harness.print_report(report, verbose=not args.quiet)

    y0_summary: dict[str, Any] | None = None
    if args.y0_compare:
        y0_summary = _run_y0_comparison(report)
        _write_stdout_line("\n--- y0 comparison ---")
        _write_stdout_line(json.dumps(y0_summary, indent=2))

    if args.json:
        report_dict = _report_to_dict(report, mode=mode, preflight=preflight, y0_summary=y0_summary)
        path = Path(args.json)
        path.write_text(json.dumps(report_dict, indent=2), encoding="utf-8")
        _write_stdout_line(f"\nJSON report written to: {path}")

    # Non-zero exit code if there are blockers (false positives)
    blockers = report.blocker_cases()
    if blockers:
        _write_stdout_line(
            f"\nEXIT 1: {len(blockers)} false-positive identification(s) — release blocker"
        )
        return 1

    n_failed = report.n_total() - report.n_passed()
    if n_failed > 0:
        _write_stdout_line(f"\nEXIT 2: {n_failed} case(s) failed (but no false positives)")
        return 2

    return 0


if __name__ == "__main__":
    sys.exit(main())
