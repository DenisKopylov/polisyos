"""Run bounded symbolic controls for a treatment-only trial in multi-study fusion.

The registry and trial share one synthetic graph with a latent bow. An exact
treatment arm supplies the outcome law. A joint arm can identify that law when
the registry supplies mediator weights. The native fusion route leaves that
derivation unresolved, as it does the joint arm without the registry.

Usage
-----
    python benchmarks/capability_wins/demo_multi_source_transport.py
    python benchmarks/capability_wins/demo_multi_source_transport.py --json report.json
"""

from __future__ import annotations

import argparse
import json
import sys
from fractions import Fraction
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from polisyos.ir.analytics.causal_graph import CausalGraphModel
    from polisyos.ir.analytics.data_fusion import FusionResult

_BENCH_ROOT = Path(__file__).resolve().parent.parent.parent
_SRC = _BENCH_ROOT / "src"
for _p in [str(_SRC), str(_BENCH_ROOT)]:
    if _p not in sys.path:
        sys.path.insert(0, _p)

from benchmarks.harness import (  # noqa: E402
    BenchmarkCase,
    BenchmarkCircuit,
    BenchmarkHarness,
    BenchmarkReport,
)
from benchmarks.reporting import (  # noqa: E402
    build_preflight,
    build_report_payload,
    print_preflight,
)
from benchmarks.runtime import resolve_mode  # noqa: E402

CIRCUIT = BenchmarkCircuit.CAPABILITY_WINS
_TRIAL_REF = "randomized_trial"
_REGISTRY_REF = "clinical_registry"


def build_mediator_trial_graph() -> CausalGraphModel:
    """Build the shared ADMG for the exact trial and joint-regime controls."""
    from polisyos.ir.analytics.causal_graph import CausalEdge, CausalGraphModel, EdgeMark, GraphType

    return CausalGraphModel(
        graph_type=GraphType.ADMG,
        nodes=["X", "M", "Y"],
        edges=[
            CausalEdge(src="X", dst="Y", mark_src=EdgeMark.TAIL, mark_dst=EdgeMark.ARROW),
            CausalEdge(src="X", dst="Y", mark_src=EdgeMark.ARROW, mark_dst=EdgeMark.ARROW),
            CausalEdge(src="X", dst="M", mark_src=EdgeMark.TAIL, mark_dst=EdgeMark.ARROW),
            CausalEdge(src="M", dst="Y", mark_src=EdgeMark.TAIL, mark_dst=EdgeMark.ARROW),
        ],
    )


def check_joint_trial_reference() -> None:
    """Check two common-population SCMs with matched joint experimental laws."""
    # Factual X=U with U fair. M uses its own disturbance. At fixed X and M,
    # an independent uniform outcome disturbance is thresholded by U and X.
    # Both models share that mechanism and differ only in the law of M|X.
    weights = ((Fraction(1, 5), Fraction(4, 5)), (Fraction(2, 5), Fraction(3, 5)))
    joint_risks = tuple(
        tuple(
            Fraction(
                sum(
                    v <= 1 + 8 * m + (2 * x - 1) * (2 * u - 1) for u in (0, 1) for v in range(1, 11)
                ),
                20,
            )
            for m in (0, 1)
        )
        for x in (0, 1)
    )
    if joint_risks != ((Fraction(1, 10), Fraction(9, 10)),) * 2:
        raise AssertionError("both arm profiles must supply the same joint outcome law")
    risks = tuple(
        tuple(joint_risks[x][0] * (1 - profile[x]) + joint_risks[x][1] * profile[x] for x in (0, 1))
        for profile in weights
    )
    if risks != ((Fraction(13, 50), Fraction(37, 50)), (Fraction(21, 50), Fraction(29, 50))):
        raise AssertionError("the treatment-only law must depend on which mediator law is supplied")


def _trial_regime_case(
    name: str,
    *,
    graph: CausalGraphModel,
    regime: tuple[str, ...] | None,
    include_registry: bool = True,
    expect_identified: bool,
    identifiable_from_inputs: bool | None = None,
) -> BenchmarkCase:
    def runner() -> FusionResult:
        from polisyos.foundry.methods.catalog.causal.data_fusion import multi_study_fusion
        from polisyos.ir.analytics.data_fusion import FusionDataset

        datasets = []
        if include_registry:
            datasets.append(
                FusionDataset(dataset_ref=_REGISTRY_REF, domain_id="registry", n_obs=5000)
            )
        if regime is not None:
            datasets.append(
                FusionDataset(
                    dataset_ref=_TRIAL_REF,
                    domain_id="trial",
                    n_obs=1200,
                    available_interventions=regime,
                )
            )
        return multi_study_fusion(datasets=datasets, graph=graph, treatment="X", outcome="Y")

    def checker(result: FusionResult) -> bool:
        if regime == ("X", "M"):
            check_joint_trial_reference()
        if result.is_identified != expect_identified:
            raise AssertionError(f"Unexpected identification disposition: {result.warnings}")
        if expect_identified:
            if (
                result.fusion_formula_latex != r"P(Y \mid do(X))"
                or result.required_datasets != (_TRIAL_REF,)
                or result.required_interventions != ("X",)
                or "Z_EXACT_TRIAL" not in result.proof_steps
            ):
                raise AssertionError(f"Expected the treatment-only law from the trial: {result}")
        elif (
            result.fusion_formula_latex is not None
            or result.required_datasets
            or result.required_interventions
        ):
            raise AssertionError(f"Unresolved regime emitted identifying support: {result}")
        return True

    return BenchmarkCase(
        name=f"capability::multi_source::{name}",
        circuit=CIRCUIT,
        runner=runner,
        checker=checker,
        proof_step_extractor=lambda result: list(result.proof_steps),
        is_identifiable_ground_truth=identifiable_from_inputs,
        is_identifiable_extractor=lambda result: result.is_identified,
        tags=("multi_source", "exact_trial", "symbolic"),
    )


def build_multi_source_transport_harness() -> BenchmarkHarness:
    """Build matched regime controls using the same graph and dataset references."""
    graph = build_mediator_trial_graph()
    harness = BenchmarkHarness()
    harness.register_many(
        [
            _trial_regime_case(
                "exact_trial_alone",
                graph=graph,
                regime=("X",),
                include_registry=False,
                expect_identified=True,
                identifiable_from_inputs=True,
            ),
            _trial_regime_case(
                "registry_and_exact_trial",
                graph=graph,
                regime=("X",),
                expect_identified=True,
                identifiable_from_inputs=True,
            ),
            _trial_regime_case(
                "registry_and_joint_trial",
                graph=graph,
                regime=("X", "M"),
                expect_identified=False,
                identifiable_from_inputs=True,
            ),
            _trial_regime_case(
                "joint_trial_without_registry",
                graph=graph,
                regime=("X", "M"),
                include_registry=False,
                expect_identified=False,
                identifiable_from_inputs=False,
            ),
            _trial_regime_case(
                "registry_and_proxy_trial", graph=graph, regime=("M",), expect_identified=False
            ),
            _trial_regime_case(
                "registry_without_trial", graph=graph, regime=None, expect_identified=False
            ),
        ],
    )
    return harness


def _report_to_dict(
    report: BenchmarkReport, *, mode: str, preflight: dict[str, Any]
) -> dict[str, Any]:
    return build_report_payload(
        report,
        suite_id="capability_multi_source",
        mode=mode,
        preflight=preflight,
        sub_circuit="multi_source_transport",
        include_case_payload=True,
        dataset_regime="synthetic_declared_experimental_regimes",
        benchmark_family="symbolic_exact_trial_controls",
        proof_class="capability_gap",
        evidence_bundle_complete=False,
        public_claim_eligible=False,
        release_gate_results={
            "checks": {
                "symbolic_control_cases_passed": (
                    report.n_total() > 0
                    and report.n_passed() == report.n_total()
                    and not report.n_over_budget()
                ),
                "complementary_source_laws_verified": False,
            },
            "passes_all": False,
        },
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Circuit 4 — Exact trial controls for multi-study fusion"
    )
    parser.add_argument("--mode", choices=("smoke", "acceptance"))
    parser.add_argument("--json", metavar="FILE")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)
    mode = resolve_mode(args.mode).value
    preflight = build_preflight(mode=mode, data_source="synthetic_trial_regimes")
    print_preflight(preflight)

    harness = build_multi_source_transport_harness()
    report = harness.run(circuit=CIRCUIT)
    harness.print_report(report, verbose=not args.quiet)

    if args.json:
        Path(args.json).write_text(
            json.dumps(_report_to_dict(report, mode=mode, preflight=preflight), indent=2),
            encoding="utf-8",
        )
        sys.stdout.write(f"\nJSON report written to: {args.json}\n")

    return 1 if report.n_total() - report.n_passed() > 0 else 0


if __name__ == "__main__":
    sys.exit(main())
