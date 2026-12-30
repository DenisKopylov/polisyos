"""MZ identification source selection preserves provenance and input-order invariance."""

from __future__ import annotations

from polisyos.foundry.methods.catalog.causal._id_contracts import (
    IdentificationResult,
    IdentificationStatus,
    SourceDomain,
)
from polisyos.ir.analytics.causal_graph import CausalEdge, CausalGraphModel, EdgeMark, GraphType
from polisyos.ir.analytics.estimand import DistributionDomain, ProductNode


def _graph() -> CausalGraphModel:
    return CausalGraphModel(
        graph_type=GraphType.DAG,
        nodes=["Z", "X", "Y", "W"],
        edges=[CausalEdge(src="Z", dst="X"), CausalEdge(src="X", dst="Y")],
    )


def _bow_graph() -> CausalGraphModel:
    return CausalGraphModel(
        graph_type=GraphType.ADMG,
        nodes=["X", "Y"],
        edges=[
            CausalEdge(src="X", dst="Y", mark_src=EdgeMark.TAIL, mark_dst=EdgeMark.ARROW),
            CausalEdge(src="X", dst="Y", mark_src=EdgeMark.ARROW, mark_dst=EdgeMark.ARROW),
        ],
    )


def _domain(domain_id: str, dataset_ref: str) -> SourceDomain:
    return SourceDomain(
        domain_id=domain_id,
        z_interventions=frozenset({"X"}),
        dataset_ref=dataset_ref,
    )


def _run(
    domains: list[SourceDomain],
    *,
    graph: CausalGraphModel | None = None,
    dataset_ref: str | None = None,
) -> IdentificationResult:
    from polisyos.foundry.methods.catalog.causal.id_engine import mz_id_algorithm

    return mz_id_algorithm(
        treatment=frozenset({"X"}),
        outcome=frozenset({"Y"}),
        source_domains=domains,
        graph=_graph() if graph is None else graph,
        dataset_ref=dataset_ref,
    )


def _factor_graph(*, cross_component_parent: bool = False) -> CausalGraphModel:
    def directed(src: str, dst: str) -> CausalEdge:
        return CausalEdge(src=src, dst=dst, mark_src=EdgeMark.TAIL, mark_dst=EdgeMark.ARROW)

    def bidirected(src: str, dst: str) -> CausalEdge:
        return CausalEdge(src=src, dst=dst, mark_src=EdgeMark.ARROW, mark_dst=EdgeMark.ARROW)

    return CausalGraphModel(
        graph_type=GraphType.ADMG,
        nodes=["X1", "Y1", "X2", "Y2"],
        edges=[
            directed("X1", "Y1"),
            bidirected("X1", "Y1"),
            directed("X2", "Y2"),
            bidirected("X2", "Y2"),
            *([directed("X1", "Y2")] if cross_component_parent else []),
        ],
    )


def _factorized_run(
    domains: list[SourceDomain], *, cross_component_parent: bool = False
) -> IdentificationResult:
    from polisyos.foundry.methods.catalog.causal.id_engine import mz_id_algorithm

    return mz_id_algorithm(
        treatment=frozenset({"X1", "X2"}),
        outcome=frozenset({"Y1", "Y2"}),
        source_domains=domains,
        graph=_factor_graph(cross_component_parent=cross_component_parent),
    )


def test_equal_information_distinct_sources_refuse_after_real_pruning() -> None:
    source_a = _domain("source-a", "ds:a")
    source_b = _domain("source-b", "ds:b")
    irrelevant_trial = SourceDomain(
        domain_id="source-w", z_interventions=frozenset({"W"}), dataset_ref="ds:w"
    )
    domains = [source_a, source_a, source_b, irrelevant_trial]

    forward = _run(domains)
    reverse = _run(list(reversed(domains)))

    assert forward.status is IdentificationStatus.ORACLE_NEEDED
    assert reverse.status is IdentificationStatus.ORACLE_NEEDED
    assert forward == reverse
    assert forward.estimand_ast is None
    assert forward.metadata["limitation_reason"] == (
        "mz_equal_information_domain_estimands_disagree"
    )
    assert forward.metadata["candidate_domain_ids"] == ["source-a", "source-b"]
    assert len(forward.metadata["candidate_estimand_fingerprints"]) == 2
    assert "mz_id: tied top-ranked domains" in "\n".join(forward.trace)
    assert "omitted 2 duplicate or irrelevant source entries" in "\n".join(forward.trace)


def test_equal_formula_sources_choose_stable_representative_after_real_pruning() -> None:
    domains = [_domain("source-b", "ds:shared"), _domain("source-a", "ds:shared")]

    forward = _run(domains)
    reverse = _run(list(reversed(domains)))

    assert forward.status is IdentificationStatus.IDENTIFIED
    assert reverse.status is IdentificationStatus.IDENTIFIED
    assert forward == reverse
    assert forward.metadata["mz_source_domain_selection"]["selected_domain_id"] == "source-a"
    assert forward.metadata["mz_source_domain_selection"]["candidate_domain_ids"] == [
        "source-a",
        "source-b",
    ]
    assert forward.required_distributions[0].domain is DistributionDomain.EXPERIMENTAL
    assert forward.required_distributions[0].dataset_ref == "ds:shared"
    assert forward.required_distributions[0].intervention_set == ("X",)


def test_explicit_source_refs_override_shared_default_and_preserve_disagreement() -> None:
    result = _run(
        [_domain("source-a", "ds:a"), _domain("source-b", "ds:b")],
        dataset_ref="ds:shared",
    )

    assert result.status is IdentificationStatus.ORACLE_NEEDED
    assert result.metadata["limitation_reason"] == (
        "mz_equal_information_domain_estimands_disagree"
    )
    trace = "\n".join(result.trace)
    assert "dataset_ref='ds:a'" in trace
    assert "dataset_ref='ds:b'" in trace
    assert "dataset_ref='ds:shared'" not in trace


def test_shared_source_ref_is_used_when_domains_omit_explicit_refs() -> None:
    domains = [
        SourceDomain(domain_id="source-b", z_interventions=frozenset({"X"})),
        SourceDomain(domain_id="source-a", z_interventions=frozenset({"X"})),
    ]

    result = _run(domains, dataset_ref="ds:shared")

    assert result.status is IdentificationStatus.IDENTIFIED
    assert result.metadata["mz_source_domain_selection"]["selected_domain_id"] == "source-a"
    assert result.metadata["mz_source_domain_selection"]["dataset_ref"] == "ds:shared"
    assert "ds:shared" in result.estimand_ast.required_datasets()


def test_different_terminal_failures_return_order_independent_oracle_needed() -> None:
    labelings = [
        ("a-bare", "z-experimental"),
        ("z-bare", "a-experimental"),
    ]
    for bare_id, experiment_id in labelings:
        domains = [
            SourceDomain(domain_id=bare_id, dataset_ref=f"ds:{bare_id}"),
            SourceDomain(
                domain_id=experiment_id,
                z_interventions=frozenset({"X"}),
            ),
        ]

        forward = _run(domains, graph=_bow_graph())
        reverse = _run(list(reversed(domains)), graph=_bow_graph())

        assert forward.status is IdentificationStatus.ORACLE_NEEDED
        assert reverse.status is IdentificationStatus.ORACLE_NEEDED
        assert forward == reverse
        assert forward.metadata["limitation_reason"] == "mz_source_domain_failures_disagree"
        assert forward.metadata["candidate_failure_statuses"] == [
            IdentificationStatus.HEDGE_FOUND.value,
            IdentificationStatus.ORACLE_NEEDED.value,
        ]
        assert len(forward.metadata["candidate_failure_records"]) == 2
        records = {
            record["status"]: record for record in forward.metadata["candidate_failure_records"]
        }
        assert records[IdentificationStatus.HEDGE_FOUND.value]["evidence"]["hedge"][
            "c_component_witness"
        ] == ["Y"]
        assert any(
            "HEDGE detected" in line
            for line in records[IdentificationStatus.HEDGE_FOUND.value]["evidence"]["trace_tail"]
        )
        assert (
            records[IdentificationStatus.ORACLE_NEEDED.value]["evidence"]["limitation_reason"]
            == "z_exact_experimental_law_missing"
        )
        assert "refusing to select a failure by source order" in "\n".join(forward.trace)


def test_data_fusion_engine_refuses_distinct_sources_in_both_orders() -> None:
    from polisyos.foundry.methods.catalog.causal.data_fusion import DataFusionEngine

    datasets = [
        {
            "domain_id": "source-a",
            "dataset_ref": "ds:a",
            "n_obs": 100,
            "available_interventions": ["X"],
        },
        {
            "domain_id": "source-b",
            "dataset_ref": "ds:b",
            "n_obs": 100,
            "available_interventions": ["X"],
        },
    ]

    def run(ordered: list[dict[str, object]]) -> dict[str, object]:
        output = DataFusionEngine.pure_step(
            {"graph": _graph()},
            {
                "mode": "multi_study",
                "treatment": "X",
                "outcome": "Y",
                "datasets": ordered,
            },
        )
        return output["fusion_result"]

    forward = run(datasets)
    reverse = run(list(reversed(datasets)))

    assert forward["is_identified"] is False
    assert reverse["is_identified"] is False
    assert forward["fusion_formula_latex"] is None
    assert reverse["fusion_formula_latex"] is None
    assert forward["warnings"] == reverse["warnings"]


def test_real_factorization_refuses_equal_rank_component_disagreement_independent_of_order() -> (
    None
):
    domains = [
        SourceDomain(domain_id="source-a", z_interventions=frozenset({"X1"}), dataset_ref="ds:a"),
        SourceDomain(domain_id="source-a2", z_interventions=frozenset({"X1"}), dataset_ref="ds:a2"),
        SourceDomain(domain_id="source-b", z_interventions=frozenset({"X2"}), dataset_ref="ds:b"),
    ]

    forward = _factorized_run(domains)
    reverse = _factorized_run(list(reversed(domains)))

    assert forward.status is IdentificationStatus.ORACLE_NEEDED
    assert reverse.status is IdentificationStatus.ORACLE_NEEDED
    assert forward == reverse
    assert forward.estimand_ast is None
    assert forward.metadata["limitation_reason"] == "mz_factorized_component_estimands_disagree"
    assert forward.metadata["candidate_domain_ids"] == ["source-a", "source-a2"]
    assert forward.metadata["c_component"] == ["X1", "Y1"]


def test_factorization_equivalent_component_sources_choose_stable_representative() -> None:
    domains = [
        SourceDomain(domain_id="source-a2", z_interventions=frozenset({"X1"}), dataset_ref="ds:a"),
        SourceDomain(domain_id="source-a", z_interventions=frozenset({"X1"}), dataset_ref="ds:a"),
        SourceDomain(domain_id="source-b", z_interventions=frozenset({"X2"}), dataset_ref="ds:b"),
    ]

    forward = _factorized_run(domains)
    reverse = _factorized_run(list(reversed(domains)))

    assert forward.status is IdentificationStatus.IDENTIFIED
    assert reverse.status is IdentificationStatus.IDENTIFIED
    assert forward == reverse
    assert forward.estimand_ast is not None
    assert isinstance(forward.estimand_ast.root, ProductNode)
    assert [
        (ref.dataset_ref, ref.domain, ref.variables, ref.conditioning, ref.intervention_set)
        for ref in forward.required_distributions
    ] == [
        ("ds:a", DistributionDomain.EXPERIMENTAL, ("Y1",), (), ("X1",)),
        ("ds:b", DistributionDomain.EXPERIMENTAL, ("Y2",), (), ("X2",)),
    ]
    selections = [step for step in forward.proof_steps if step.rule_name == "S_DOMAIN_SELECT"]
    assert [(step.antecedent_vars, step.consequent_vars) for step in selections] == [
        (("X1", "Y1"), ("Y1",)),
        (("X2", "Y2"), ("Y2",)),
    ]
    assert "Domain 'source-a' selected" in selections[0].applied_to_graph_state
    assert [step.rule_name for step in forward.proof_steps] == [
        "S_DOMAIN_SELECT",
        "Z_EXACT_TRIAL",
        "S_DOMAIN_SELECT",
        "Z_EXACT_TRIAL",
        "MZ_FACTORIZE",
    ]
    assert forward.metadata["mz_factorized_domain_selections"] == [
        {
            "domain_id": "source-a",
            "dataset_ref": "ds:a",
            "c_component": ["X1", "Y1"],
            "z_interventions": ["X1"],
        },
        {
            "domain_id": "source-b",
            "dataset_ref": "ds:b",
            "c_component": ["X2", "Y2"],
            "z_interventions": ["X2"],
        },
    ]


def test_factorization_refuses_after_only_a_cross_component_parent_is_added() -> None:
    domains = [
        SourceDomain(domain_id="source-a", z_interventions=frozenset({"X1"}), dataset_ref="ds:a"),
        SourceDomain(domain_id="source-b", z_interventions=frozenset({"X2"}), dataset_ref="ds:b"),
    ]

    assert _factorized_run(domains).status is IdentificationStatus.IDENTIFIED
    connected = _factorized_run(domains, cross_component_parent=True)

    assert connected.status is IdentificationStatus.ORACLE_NEEDED
    assert connected.estimand_ast is None
    assert connected.hedge_certificate is None
    assert "cross-component parents require a kernel derivation" in "\n".join(connected.trace)


def test_factorization_does_not_strip_other_interventions_from_the_available_law() -> None:
    source_b = SourceDomain(
        domain_id="source-b", z_interventions=frozenset({"X2"}), dataset_ref="ds:b"
    )
    exact = SourceDomain(
        domain_id="source-a", z_interventions=frozenset({"X1"}), dataset_ref="ds:a"
    )
    joint = SourceDomain(
        domain_id="source-a", z_interventions=frozenset({"X1", "Y2"}), dataset_ref="ds:a"
    )

    assert _factorized_run([exact, source_b]).status is IdentificationStatus.IDENTIFIED
    unresolved = _factorized_run([joint, source_b])

    assert unresolved.status is IdentificationStatus.ORACLE_NEEDED
    assert unresolved.estimand_ast is None
    assert unresolved.hedge_certificate is None
    assert "c-component ['X1', 'Y1'] not identified" in "\n".join(unresolved.trace)
