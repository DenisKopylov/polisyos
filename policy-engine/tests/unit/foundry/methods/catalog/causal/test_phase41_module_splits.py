from __future__ import annotations

import importlib
from pathlib import Path

import pytest


def test_causal_engine_split_modules_preserve_legacy_runtime_surface() -> None:
    runtime = importlib.import_module("polisyos.foundry.methods.catalog.causal.causal_engine")
    api = importlib.import_module("polisyos.foundry.methods.catalog.causal.causal_engine.api")
    artifacts = importlib.import_module(
        "polisyos.foundry.methods.catalog.causal.causal_engine.artifacts"
    )

    split_modules = {
        leaf: importlib.import_module(
            f"polisyos.foundry.methods.catalog.causal.causal_engine.{leaf}"
        )
        for leaf in ("discovery", "identification", "estimation", "sensitivity")
    }

    assert runtime.CausalEngine is api.CausalEngine
    assert runtime.DataReadinessBlockedError is artifacts.DataReadinessBlockedError
    assert "CausalEngine" not in vars(artifacts)
    assert all("CausalEngine" not in vars(module) for module in split_modules.values())


def test_causal_engine_dynamic_block_keeps_graph_binding_without_module_backfill() -> None:
    """Dynamic semantic refusals bind the graph through the composed engine instance."""
    from polisyos.foundry.methods.catalog.causal.causal_engine.artifacts import NegativeCertificate
    from polisyos.ir.analytics.causal_graph import (
        CausalEdge,
        CausalGraphModel,
        EdgeMark,
        GraphType,
    )

    api = importlib.import_module("polisyos.foundry.methods.catalog.causal.causal_engine.api")
    graph = CausalGraphModel(
        graph_type=GraphType.ADMG,
        nodes=["X", "Y", "Z"],
        edges=[
            CausalEdge(src="X", dst="Y", mark_src=EdgeMark.TAIL, mark_dst=EdgeMark.ARROW),
            CausalEdge(src="Y", dst="Z", mark_src=EdgeMark.TAIL, mark_dst=EdgeMark.ARROW),
            CausalEdge(src="Z", dst="X", mark_src=EdgeMark.TAIL, mark_dst=EdgeMark.ARROW),
        ],
        metadata={
            "well_posedness_spec": {
                "linear_system_matrix": [[0.0, 0.0, 1.0], [1.0, 0.0, 0.0], [0.0, 1.0, 0.0]],
                "linear_system_variables": ["X", "Y", "Z"],
            }
        },
    )

    engine = api.CausalEngine()
    result = engine.identify("X", "Y", graph, conditions=frozenset({"Z"}))

    assert isinstance(result, NegativeCertificate)
    assert result.blocking_type.value == "semantics_not_well_defined"
    assert result.quantitative_diagnostics["source_graph_ref"] == engine._graph_artifact_ref(graph)


def test_causal_engine_sibling_module_imports_are_direct_source_closure_edges(
    tmp_path: Path,
) -> None:
    """Qualified module imports avoid resolving children through opaque package exports."""
    ledger = importlib.import_module("polisyos.runtime.quality.confidence_ledger")
    ledger = importlib.import_module("polisyos.runtime.quality.confidence_ledger")

    # This fixture leaves the package and child unloaded. Its globals purge makes
    # package export inference unknown, but the explicit import is still a source edge.
    fixture = tmp_path / "opaque-package-repo"
    package_dir = fixture / "src/polisyos/opaque"
    package_dir.mkdir(parents=True)
    (fixture / "src/polisyos/__init__.py").write_text("", encoding="utf-8")
    (package_dir / "__init__.py").write_text(
        "for _name in tuple(globals()):\n"
        '    if _name != "__name__":\n'
        "        globals().pop(_name, None)\n"
        "del _name\n",
        encoding="utf-8",
    )
    (package_dir / "child.py").write_text("VALUE = 1\n", encoding="utf-8")
    entry = fixture / "src/polisyos/entry.py"
    entry.write_text("import polisyos.opaque.child as _child\n", encoding="utf-8")

    closure = dict(ledger._resolve_authority_import_closure(fixture, "polisyos.entry"))
    assert closure["polisyos.opaque"] == "src/polisyos/opaque/__init__.py"
    assert closure["polisyos.opaque.child"] == "src/polisyos/opaque/child.py"

    # A `from package import child` route still depends on the parent's namespace
    # and must not inherit the explicit dotted-import exemption.
    entry.write_text("from polisyos.opaque import child as _child\n", encoding="utf-8")
    with pytest.raises(ledger.ConfidenceLedgerError, match="unqualified package initializer route"):
        ledger._resolve_authority_import_closure(fixture, "polisyos.entry")


def test_interference_split_module_preserves_legacy_runtime_surface() -> None:
    runtime = importlib.import_module("polisyos.foundry.methods.catalog.causal.interference")
    api = importlib.import_module("polisyos.foundry.methods.catalog.causal.interference.api")

    assert runtime.NetworkAIPWEstimator is api.NetworkAIPWEstimator
    assert runtime.InterferenceIdentificationResult is api.InterferenceIdentificationResult


def test_id_engine_split_modules_preserve_legacy_runtime_surface() -> None:
    runtime = importlib.import_module("polisyos.foundry.methods.catalog.causal.id_engine")
    api = importlib.import_module("polisyos.foundry.methods.catalog.causal.id_engine.api")
    core = importlib.import_module("polisyos.foundry.methods.catalog.causal.id_engine.core")
    counterfactual = importlib.import_module(
        "polisyos.foundry.methods.catalog.causal.id_engine.counterfactual"
    )
    transport = importlib.import_module(
        "polisyos.foundry.methods.catalog.causal.id_engine.transport"
    )
    contracts = importlib.import_module("polisyos.foundry.methods.catalog.causal._id_contracts")
    ledger = importlib.import_module("polisyos.runtime.quality.confidence_ledger")

    for child in (core, transport, counterfactual, api):
        child_name = child.__name__.rsplit(".", 1)[-1]
        assert vars(runtime)[child_name] is child
        candidate = ledger._source_module_import_route_candidate(
            ledger._loaded_policy_engine_root(),
            runtime.__name__,
            child_name,
            directory_entries={},
            source_index=ledger._AuthorityImportClosureSourceIndex({}, {}),
            discovery_only=True,
        )
        assert candidate.route == ("module", child.__name__, None)
        assert candidate.binding_basis == "direct"
        assert not candidate.package_initializer_effect_unknown

    assert runtime.id_algorithm is api.id_algorithm
    assert runtime.IdentificationResult is core.IdentificationResult
    assert runtime._internal_proof_step_to_ir is core._internal_proof_step_to_ir

    owners = {
        contracts: (
            "CtfQuery",
            "HedgeCertificate",
            "IdentificationResult",
            "IdentificationStatus",
            "ProofStep",
            "RequiredDataSpec",
            "SourceDomain",
        ),
        counterfactual: (
            "_counterfactual_ast",
            "_normalize_counterfactual_query",
            "id_star_algorithm",
            "idc_star_algorithm",
        ),
        core: (
            "id_algorithm",
            "id_with_oracle_fallback",
            "idc_algorithm",
            "tr_algorithm",
        ),
        transport: (
            "conditional_intervention_id",
            "dynamic_intervention_id",
            "multi_outcome_id",
            "mz_id_algorithm",
            "sid_algorithm",
            "z_id_algorithm",
        ),
    }
    for owner, names in owners.items():
        for name in names:
            assert getattr(runtime, name) is getattr(owner, name)


def test_causal_engine_split_has_no_deferred_api_import_cycle() -> None:
    """The split mixins depend on a leaf helper contract, not the composed API."""
    from tools.quality.validation.decomposition_preflight import collect_import_graph

    api = "polisyos.foundry.methods.catalog.causal.causal_engine.api"
    split_leaves = {
        "polisyos.foundry.methods.catalog.causal.causal_engine.discovery",
        "polisyos.foundry.methods.catalog.causal.causal_engine.identification",
    }
    cycles = collect_import_graph()["cycles"]

    assert not [
        cycle
        for cycle in cycles
        if api in cycle["modules"] and split_leaves.intersection(cycle["modules"])
    ]
