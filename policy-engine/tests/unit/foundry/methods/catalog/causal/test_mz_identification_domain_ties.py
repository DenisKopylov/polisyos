"""MZ identification ties do not depend on source-domain input order."""

from __future__ import annotations

from polisyos.foundry.methods.catalog.causal._id_contracts import (
    IdentificationResult,
    IdentificationStatus,
    SourceDomain,
)
from polisyos.ir.analytics.causal_graph import CausalEdge, CausalGraphModel, GraphType
from polisyos.ir.analytics.estimand import (
    DistributionDomain,
    DistributionRef,
    EstimandAST,
)


def _graph() -> CausalGraphModel:
    return CausalGraphModel(
        graph_type=GraphType.DAG,
        nodes=["X", "Y"],
        edges=[CausalEdge(src="X", dst="Y")],
    )


def _identified_result(dataset_ref: str | None) -> IdentificationResult:
    distribution = DistributionRef(
        domain=DistributionDomain.SOURCE,
        variables=("Y",),
        conditioning=("X",),
        dataset_ref=dataset_ref,
    )
    ast = EstimandAST(
        query_str="P*(Y|do(X))",
        root=distribution,
        treatment="X",
        outcome="Y",
        all_variables=("X", "Y"),
        identification_method="test_backdoor",
    )
    return IdentificationResult(
        status=IdentificationStatus.IDENTIFIED,
        estimand_ast=ast,
        hedge_certificate=None,
        trace=["identified candidate"],
        required_distributions=[distribution],
        query_str="P*(Y|do(X))",
    )


def _run(monkeypatch, domains: list[SourceDomain]) -> IdentificationResult:
    from polisyos.foundry.methods.catalog.causal.id_engine import transport

    monkeypatch.setattr(transport, "_prune_source_domains", lambda _outcome, _graph, items: items)
    monkeypatch.setattr(
        transport,
        "z_id_algorithm",
        lambda **kwargs: _identified_result(kwargs["dataset_ref"]),
    )
    return transport.mz_id_algorithm(
        treatment=frozenset({"X"}),
        outcome=frozenset({"Y"}),
        source_domains=domains,
        graph=_graph(),
    )


def test_equal_information_distinct_source_formulas_refuse_independent_of_order(
    monkeypatch,
) -> None:
    domains = [
        SourceDomain(domain_id="source-a", z_interventions=frozenset({"X"}), dataset_ref="ds:a"),
        SourceDomain(domain_id="source-b", z_interventions=frozenset({"X"}), dataset_ref="ds:b"),
    ]
    forward = _run(monkeypatch, domains)
    reverse = _run(monkeypatch, list(reversed(domains)))

    assert forward.status is IdentificationStatus.ORACLE_NEEDED
    assert reverse.status is IdentificationStatus.ORACLE_NEEDED
    assert forward.estimand_ast is None and reverse.estimand_ast is None
    assert forward.metadata["limitation_reason"] == (
        "mz_equal_information_domain_estimands_disagree"
    )
    assert forward == reverse
    assert forward.metadata["candidate_domain_ids"] == ["source-a", "source-b"]
    assert len(forward.metadata["candidate_estimand_fingerprints"]) == 2
    assert "mz_id: tied top-ranked domains" in "\n".join(forward.trace)


def test_equal_formula_tie_uses_a_stable_representative(monkeypatch) -> None:
    domains = [
        SourceDomain(
            domain_id="source-b", z_interventions=frozenset({"X"}), dataset_ref="ds:shared"
        ),
        SourceDomain(
            domain_id="source-a", z_interventions=frozenset({"X"}), dataset_ref="ds:shared"
        ),
    ]
    forward = _run(monkeypatch, domains)
    reverse = _run(monkeypatch, list(reversed(domains)))

    assert forward.status is IdentificationStatus.IDENTIFIED
    assert reverse.status is IdentificationStatus.IDENTIFIED
    assert forward == reverse
    assert forward.metadata["mz_source_domain_selection"]["selected_domain_id"] == "source-a"
    assert forward.metadata["mz_source_domain_selection"]["candidate_domain_ids"] == [
        "source-a",
        "source-b",
    ]


def test_multi_study_fusion_does_not_promote_disagreeing_tied_sources(monkeypatch) -> None:
    from polisyos.foundry.methods.catalog.causal.data_fusion import multi_study_fusion
    from polisyos.foundry.methods.catalog.causal.id_engine import transport
    from polisyos.ir.analytics.data_fusion import FusionDataset

    monkeypatch.setattr(transport, "_prune_source_domains", lambda _outcome, _graph, items: items)
    monkeypatch.setattr(
        transport,
        "z_id_algorithm",
        lambda **kwargs: _identified_result(kwargs["dataset_ref"]),
    )

    result = multi_study_fusion(
        datasets=[
            FusionDataset(
                domain_id="source-a",
                dataset_ref="ds:a",
                n_obs=100,
                available_interventions=("X",),
            ),
            FusionDataset(
                domain_id="source-b",
                dataset_ref="ds:b",
                n_obs=100,
                available_interventions=("X",),
            ),
        ],
        graph=_graph(),
        treatment="X",
        outcome="Y",
    )

    assert result.is_identified is False
    assert result.fusion_formula_latex is None
    assert result.warnings and "status=oracle_needed" in result.warnings[0]
