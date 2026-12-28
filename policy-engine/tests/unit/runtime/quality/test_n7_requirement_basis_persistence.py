"""N7 compiler-basis persistence and replay bindings."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from pathlib import Path

    from polisyos.data_requirement import DataRequirementCompilationReport


def _compile_report(scenario_id: str) -> DataRequirementCompilationReport:
    from polisyos.data_requirement import DataRequirementCompiler

    return DataRequirementCompiler().compile_for_scenario(
        {
            "scenario_id": scenario_id,
            "text": "Assess a candidate public policy and identify the evidence it needs.",
            "domain": "public_policy",
        }
    )


def _compile_governed_source_report(scenario_id: str) -> DataRequirementCompilationReport:
    from pathlib import Path

    from polisyos.data_requirement import DataRequirementCompiler
    from polisyos.runtime.quality.capability_resolver import RequirementToCapabilityResolver

    return DataRequirementCompiler(
        capability_resolver=RequirementToCapabilityResolver.governed_fixture(
            Path(__file__).resolve().parents[4]
        ),
        require_capability_index=True,
    ).compile_for_scenario(
        {
            "scenario_id": scenario_id,
            "text": "Assess unemployment effects with the declared annual country scope.",
            "domain": "public_policy",
            "scope_profile": {
                "profile_id": f"scope:{scenario_id}",
                "jurisdiction": "USA",
                "population": "total_labor_force",
                "entity_scope": "country",
                "time_window": {"start": "2024-01-01", "end": "2024-12-31"},
                "time_role": "observation_time",
                "granularity": "annual",
                "required_constructs": ["labor.unemployment_rate"],
            },
        }
    )


def _compile_unverified_w6_report(scenario_id: str) -> DataRequirementCompilationReport:
    from datetime import UTC, datetime
    from pathlib import Path

    from polisyos.data_requirement import DataRequirementCompiler
    from polisyos.data_requirement.compiler import _ScenarioScopeProfile
    from polisyos.obligation_graph import (
        FacetSnapshot,
        ObligationCandidateInput,
        PriorityClass,
        SourceClass,
        compile_obligation_graph,
    )
    from polisyos.runtime.quality.capability_resolver import RequirementToCapabilityResolver

    graph = compile_obligation_graph(
        run_id=f"run-{scenario_id}",
        facets=(
            FacetSnapshot(
                facet_id="facet:unemployment-effect",
                facet_type="instrument_type",
                value="labor_market_support",
                concept_ref="concept://unemployment-effect",
                scope="USA",
                authority_profile="authority_profile.test",
                temporal_window="2024",
            ),
        ),
        candidate_sources=(
            ObligationCandidateInput(
                candidate_id="producer:unemployment-data",
                family="data",
                obligation_text="Acquire data to assess the unemployment effect.",
                source_class=SourceClass.PRODUCER_BLOCKER,
                source_ref="producer://unemployment-data",
                owner="team-runtime-quality",
                scope="USA",
                authority_profile="authority_profile.test",
                temporal_window="2024",
                remedy_path="acquire_unemployment_data",
                priority_hint=PriorityClass.MANDATORY,
                authority_allowance_passed=True,
                admissibility_passed=True,
                current_run_relevance_passed=True,
                material_public_risk_passed=True,
                marginal_assurance_value=2.0,
                expected_cost=1.0,
                reviewer_burden_minutes=2.0,
            ),
        ),
        generated_at=datetime(2026, 6, 1, tzinfo=UTC),
    )
    obligation_ref = graph.bundle_ledger[0].bundle_id
    return DataRequirementCompiler(
        capability_resolver=RequirementToCapabilityResolver.governed_fixture(
            Path(__file__).resolve().parents[4]
        ),
        require_capability_index=True,
    ).compile_for_claim_ledger(
        run_id=f"run-{scenario_id}",
        scenario_id=scenario_id,
        claim_ledger={
            "claims": [
                {
                    "claim_id": "claim:unemployment-effect",
                    "claim_family": "impact",
                    "claim_type": "impact",
                    "claim_use": "decision_support",
                    "text": "Estimate the unemployment effect of the proposed policy.",
                    "metadata": {"required_constructs": ["labor.unemployment_rate"]},
                    "obligation_refs": [obligation_ref],
                    "concept_spine_refs": ["concept://unemployment-effect"],
                    "authority_profile_refs": ["authority_profile.test"],
                }
            ]
        },
        facet_snapshots=(),
        obligation_graph=graph,
        scope_profile=_ScenarioScopeProfile(
            profile_id=f"scope:{scenario_id}",
            jurisdiction="USA",
            time_start="2024-01-01",
            time_end="2024-12-31",
            time_role="observation_time",
            granularity="annual",
            population="total_labor_force",
            entity_scope="country",
            required_constructs=("labor.unemployment_rate",),
        ),
    )


def test_n7_persists_exact_compiler_report_and_replay_rejects_binding_drift(
    tmp_path: Path,
) -> None:
    from polisyos.core.artifacts import FileSystemCAS
    from polisyos.runtime.quality.acquisition_planner import (
        persist_and_verify_data_requirement_compilation_report,
        validate_persisted_data_requirement_compilation_report,
    )

    store = FileSystemCAS(tmp_path / "compiler-report-cas")
    report = _compile_report("n7-basis-persistence")
    binding = persist_and_verify_data_requirement_compilation_report(
        store,
        report,
        expected_scenario_id="n7-basis-persistence",
    )

    assert binding.resolution == report.requirement_basis
    assert binding.producer_report_ref == report.producer_report_ref
    assert binding.input_content_hash == report.input_content_hash
    assert (
        validate_persisted_data_requirement_compilation_report(
            store,
            binding,
            expected_report=report,
        )
        == ()
    )

    forged_input = binding.model_copy(update={"input_content_hash": "sha256:" + "e" * 64})
    input_issues = validate_persisted_data_requirement_compilation_report(store, forged_input)
    assert "n7_compiler_report_binding_mismatch" in {issue["code"] for issue in input_issues}

    forged_digest = binding.model_copy(update={"compiler_report_digest": "sha256:" + "f" * 64})
    digest_issues = validate_persisted_data_requirement_compilation_report(store, forged_digest)
    assert "n7_compiler_report_digest_mismatch" in {issue["code"] for issue in digest_issues}


def test_n7_persists_genuine_legacy_fallback_without_w6_obligation_refs(
    tmp_path: Path,
) -> None:
    from polisyos.core.artifacts import FileSystemCAS, load_core_json_artifact
    from polisyos.data_requirement import DataRequirementCompilationReport, DataRequirementCompiler
    from polisyos.runtime.quality.acquisition_planner import (
        persist_and_verify_data_requirement_compilation_report,
        validate_persisted_data_requirement_compilation_report,
    )

    scenario_id = "n7-legacy-fallback-persistence"
    report = DataRequirementCompiler().compile_for_scenario(
        {
            "scenario_id": scenario_id,
            "text": "Identify a data panel for the policy evidence gap.",
            "domain": "public_policy",
            "expected_evidence_contract": {
                "admissible_data_source_families": ["custom_legacy_panel"]
            },
        }
    )

    assert report.metadata["fallback"] == "candidate_requirements_when_grammar_facets_unavailable"
    (legacy_spec,) = tuple(
        spec for spec in report.specs if spec.required_data_families == ("custom_legacy_panel",)
    )
    assert legacy_spec.source_requirement_refs == (
        f"legacy-scenario-contract:{scenario_id}:admissible_data_source_families",
    )
    assert legacy_spec.obligation_refs == ()

    store = FileSystemCAS(tmp_path / "legacy-fallback-cas")
    binding = persist_and_verify_data_requirement_compilation_report(
        store,
        report,
        expected_scenario_id=scenario_id,
    )
    reopened = DataRequirementCompilationReport.model_validate(
        load_core_json_artifact(store, binding.compiler_report_ref)
    )

    assert reopened.model_dump(mode="json") == report.model_dump(mode="json")
    assert (
        validate_persisted_data_requirement_compilation_report(
            store,
            binding,
            expected_report=report,
        )
        == ()
    )


def test_n7_present_malformed_or_foreign_compiler_basis_is_a_refusal(
    tmp_path: Path,
) -> None:
    from polisyos.core.artifacts import FileSystemCAS
    from polisyos.runtime.quality.acquisition_planner import (
        persist_and_verify_data_requirement_compilation_report,
    )

    store = FileSystemCAS(tmp_path / "compiler-report-cas")
    report = _compile_report("n7-basis-subject")

    with pytest.raises(TypeError, match="n7_compiler_report_untyped"):
        persist_and_verify_data_requirement_compilation_report(
            store,
            {"scenario_id": "n7-basis-subject"},
            expected_scenario_id="n7-basis-subject",
        )
    with pytest.raises(ValueError, match="n7_compiler_report_subject_or_input_binding_mismatch"):
        persist_and_verify_data_requirement_compilation_report(
            store,
            report,
            expected_scenario_id="foreign-scenario",
        )


def test_n7_keeps_independent_resolver_basis_but_refuses_w6_dependent_basis(
    tmp_path: Path,
) -> None:
    from polisyos.core.artifacts import FileSystemCAS, load_core_json_artifact
    from polisyos.data_requirement import DataRequirementCompilationReport
    from polisyos.runtime.quality.acquisition_planner import (
        persist_and_verify_data_requirement_compilation_report,
    )

    store = FileSystemCAS(tmp_path / "compiler-report-cas")
    independent = _compile_governed_source_report("n7-independent-resolver")
    assert independent.requirement_basis.source == "governed_capability_resolution"
    assert independent.requirement_basis.basis_grade == "recomputed"
    assert independent.metadata["obligation_selection"]["source_basis_status"] == (
        "not_established"
    )
    assert not any(spec.obligation_refs for spec in independent.specs)
    binding = persist_and_verify_data_requirement_compilation_report(
        store,
        independent,
        expected_scenario_id="n7-independent-resolver",
    )
    assert binding.resolution == independent.requirement_basis

    w6_report = _compile_unverified_w6_report("n7-unverified-w6")
    w6_rule = "policyos.data_requirement.unverified_obligation_source.v1"
    assert w6_report.requirement_basis.source == "governed_capability_resolution"
    assert w6_report.requirement_basis.basis_grade == "recomputed"
    assert w6_report.metadata["obligation_selection"]["source_basis_status"] == "not_established"
    assert w6_report.metadata["obligation_selection"]["source_basis_rule_version_ref"] == w6_rule
    (obligation_ref,) = tuple(
        w6_report.metadata["candidate_claim_obligation_refs"]["claims"][0]["obligation_refs"]
    )
    assert w6_report.metadata["candidate_claim_obligation_refs"]["claims"] == [
        {"claim_id": "claim:unemployment-effect", "obligation_refs": [obligation_ref]}
    ]
    assert w6_rule in w6_report.rule_version_refs
    assert not any(spec.obligation_refs for spec in w6_report.specs)
    w6_binding = persist_and_verify_data_requirement_compilation_report(
        store,
        w6_report,
        expected_scenario_id="n7-unverified-w6",
    )
    reopened_w6 = DataRequirementCompilationReport.model_validate(
        load_core_json_artifact(store, w6_binding.compiler_report_ref)
    )
    assert reopened_w6.requirement_basis == w6_report.requirement_basis
    assert reopened_w6.metadata["obligation_selection"]["source_basis_status"] == (
        "not_established"
    )
    assert (
        reopened_w6.metadata["candidate_claim_obligation_refs"]
        == w6_report.metadata["candidate_claim_obligation_refs"]
    )

    # This is the same real compiler input and content hash represented by the
    # current candidate-only report, with the old producer's W6 ref promoted
    # back into the requirement and basis source set.
    historical_payload = w6_report.model_dump(mode="json")
    historical_payload["specs"][0]["obligation_refs"] = [obligation_ref]
    historical_payload["subject_refs"].append(f"obligation:{obligation_ref}")
    historical_payload["requirement_basis"]["source_refs"].append(f"obligation:{obligation_ref}")
    historical = DataRequirementCompilationReport.model_validate(historical_payload)
    assert historical.input_content_hash == w6_report.input_content_hash
    with pytest.raises(
        ValueError,
        match="n7_compiler_report_w6_obligation_reference_not_admissible",
    ):
        persist_and_verify_data_requirement_compilation_report(
            store,
            historical,
            expected_scenario_id="n7-unverified-w6",
        )

    # Removing the requirement refs and candidate-ref projection still leaves
    # the compiler's typed graph ref and W6 input rule. Without the paired
    # source-rule binding, that original graph dependency remains ambiguous.
    stripped_payload = w6_report.model_dump(mode="json")
    selection = stripped_payload["metadata"]["obligation_selection"]
    selection.pop("source_basis_rule_version_ref")
    stripped_payload["metadata"].pop("candidate_claim_obligation_refs")
    stripped = DataRequirementCompilationReport.model_validate(stripped_payload)
    assert stripped.input_content_hash == w6_report.input_content_hash
    assert w6_rule in stripped.rule_version_refs
    assert selection["graph_ref"]
    with pytest.raises(ValueError, match="n7_compiler_report_w6_source_binding_missing"):
        persist_and_verify_data_requirement_compilation_report(
            store,
            stripped,
            expected_scenario_id="n7-unverified-w6",
        )

    relabeled_payload = w6_report.model_dump(mode="json")
    relabeled_payload["metadata"]["obligation_selection"]["source_basis_status"] = "recomputed"
    relabeled = DataRequirementCompilationReport.model_validate(relabeled_payload)
    assert relabeled.input_content_hash == w6_report.input_content_hash
    with pytest.raises(ValueError, match="n7_compiler_report_w6_source_basis_not_established"):
        persist_and_verify_data_requirement_compilation_report(
            store,
            relabeled,
            expected_scenario_id="n7-unverified-w6",
        )
