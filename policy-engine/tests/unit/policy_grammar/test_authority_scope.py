from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from polisyos.core.artifacts import FileSystemCAS
from polisyos.core.contracts import UniversalPolicyDesignCase
from polisyos.ir.governance import InterventionSpec, PolicySpec, ScheduleSpec, SelectorPredicate
from polisyos.ir.observation import IdentificationMode
from polisyos.obligation_graph import ObligationGraphCompileError, compile_obligation_graph
from polisyos.policy_grammar import (
    PolicyGrammarCompiler,
    PolicyGrammarConceptSpineRefs,
    PolicyGrammarConsumerError,
    PolicyGrammarIntent,
    UniversalAuthorityProfile,
    assert_authority_slot_eligible,
    facet_snapshots_for_obligation_graph,
    load_universal_policy_design_case,
)

_PROTECTED_PURPOSES = (
    "legal_authority",
    "data_authority",
    "method_authority",
    "closeout_authority",
    "publication_authority",
)


def _compile_and_reopen(
    tmp_path: Path, intent: PolicyGrammarIntent, *, request_protected: bool = False
) -> UniversalPolicyDesignCase:
    store = FileSystemCAS(tmp_path / "cas")
    compiler = PolicyGrammarCompiler()
    saved = compiler.compile_and_persist(
        store=store,
        intent=intent,
        authority_profile=UniversalAuthorityProfile(
            profile_id="requested_authorities",
            authority_type="federal",
            authoritative_for=(
                "compilation_facets",
                "projection_diagnostic",
                *(_PROTECTED_PURPOSES if request_protected else ()),
            ),
        ),
        concept_spine_refs=PolicyGrammarConceptSpineRefs(
            concept_spine_ref="concept-spine://scope",
            jurisdiction_spine_ref="jurisdiction-spine://scope",
            canonical_concept_refs=("concept://scope",),
        ),
    )
    return load_universal_policy_design_case(store, saved.artifact_ref)


def _legacy_authority_view(case: UniversalPolicyDesignCase) -> UniversalPolicyDesignCase:
    """Represent an old envelope which claimed protected authority."""
    envelope = case.authority_envelope.model_copy(
        update={
            "authoritative_for": (
                "compilation_facets",
                "projection_diagnostic",
                *_PROTECTED_PURPOSES,
            ),
            "may_not_use_for": (),
        }
    )
    return case.model_copy(update={"authority_envelope": envelope})


def test_unknown_scope_stays_visible_to_real_consumers_and_cannot_authorize(
    tmp_path: Path,
) -> None:
    case = _compile_and_reopen(
        tmp_path,
        PolicyGrammarIntent(
            intent_id="scope",
            text="Create a national concessional credit programme for MSMEs in 2026 to preserve employment.",
        ),
    )
    assert case.status == "compiled"
    assert any(
        blocker.code == "policy_grammar_facet_choice_not_scoped"
        and blocker.details["semantic_scope_provenance"] == "not_established"
        for blocker in case.blockers
    )
    rows = facet_snapshots_for_obligation_graph(case)
    graph = compile_obligation_graph(run_id="scope", facets=rows, source_case=case)
    assert graph.facets
    assert all(
        facet.metadata["semantic_scope_provenance"] == "not_established" for facet in graph.facets
    )

    # A consumer cannot erase any limitation marker, even all at once, when
    # reconciling its projection to the selected source case.
    limitation_fields = {
        "grammar_limitations",
        "grammar_limitation_messages",
        "grammar_limitation_details",
        "semantic_scope_provenance",
    }
    for removed in (*({name} for name in limitation_fields), limitation_fields):
        altered_rows = [
            {
                **row,
                "metadata": (
                    {key: value for key, value in row["metadata"].items() if key not in removed}
                    if index == 0
                    else row["metadata"]
                ),
            }
            for index, row in enumerate(rows)
        ]
        with pytest.raises(ObligationGraphCompileError, match="grammar_facet_limitation_mismatch"):
            compile_obligation_graph(run_id="scope", facets=altered_rows, source_case=case)
    forged_scope = [
        {**row, "metadata": {**row["metadata"], "semantic_scope_provenance": "recomputed"}}
        for row in rows
    ]
    with pytest.raises(ObligationGraphCompileError, match="grammar_facet_limitation_mismatch"):
        compile_obligation_graph(run_id="scope", facets=forged_scope, source_case=case)

    # Candidate compilation and diagnostic projections remain usable.
    for purpose in ("compilation_facets", "projection_diagnostic"):
        assert assert_authority_slot_eligible(case, purpose) is case
    legacy = _legacy_authority_view(case)
    for purpose in _PROTECTED_PURPOSES:
        with pytest.raises(PolicyGrammarConsumerError, match=r"scope.*not established"):
            assert_authority_slot_eligible(legacy, purpose)
    warning = next(
        item for item in case.blockers if item.code == "policy_grammar_facet_choice_not_scoped"
    )
    warning.details.pop("semantic_scope_provenance")
    with pytest.raises(PolicyGrammarConsumerError, match=r"scope.*not established"):
        assert_authority_slot_eligible(legacy, "legal_authority")


def test_unambiguous_declared_case_remains_available_for_compilation(tmp_path: Path) -> None:
    case = _compile_and_reopen(
        tmp_path,
        PolicyGrammarIntent(
            intent_id="scope",
            text="Create a national concessional credit programme for MSMEs in 2026.",
        ),
    )
    assert case.status == "compiled"
    assert not any(blocker.severity == "warning" for blocker in case.blockers)
    assert assert_authority_slot_eligible(case, "compilation_facets") is case
    legacy = _legacy_authority_view(case)
    for purpose in _PROTECTED_PURPOSES:
        with pytest.raises(PolicyGrammarConsumerError, match="compilation-only"):
            assert_authority_slot_eligible(legacy, purpose)
    rows = facet_snapshots_for_obligation_graph(case)
    assert compile_obligation_graph(run_id="scope", facets=rows, source_case=case).facets
    forged = [
        {**row, "metadata": {**row["metadata"], "semantic_scope_provenance": "recomputed"}}
        for row in rows
    ]
    with pytest.raises(ObligationGraphCompileError, match="grammar_facet_limitation_mismatch"):
        compile_obligation_graph(run_id="scope", facets=forged, source_case=case)


def test_producer_withholds_requested_authority_in_persisted_case_and_audit(tmp_path: Path) -> None:
    case = _compile_and_reopen(
        tmp_path,
        PolicyGrammarIntent(
            intent_id="withheld",
            text="Create a national concessional credit programme for MSMEs in 2026.",
        ),
        request_protected=True,
    )
    assert case.schema_version == "policyos.universal_policy_design_case.v2"
    assert case.status == "compiled"
    assert set(case.authority_profile.authoritative_for) >= set(_PROTECTED_PURPOSES)
    assert not set(case.authority_envelope.authoritative_for) & set(_PROTECTED_PURPOSES)
    assert set(case.authority_envelope.may_not_use_for) >= set(_PROTECTED_PURPOSES)
    assert case.audit_surface.authoritative_for == case.authority_envelope.authoritative_for
    assert case.audit_surface.may_not_use_for == case.authority_envelope.may_not_use_for
    assert any(
        item.code == "policy_grammar_protected_authority_not_established"
        and set(item.details["withheld_purposes"]) == set(_PROTECTED_PURPOSES)
        for item in case.blockers
    )
    assert assert_authority_slot_eligible(case, "compilation_facets") is case
    for purpose in _PROTECTED_PURPOSES:
        with pytest.raises(PolicyGrammarConsumerError, match="may_not_use_for"):
            assert_authority_slot_eligible(case, purpose)


def test_component_limitations_are_bound_to_their_source_case(tmp_path: Path) -> None:
    def intervention(name: str, kind: str, population: str, region: str) -> InterventionSpec:
        return InterventionSpec(
            intervention_id=name,
            kind=kind,
            target=SelectorPredicate(
                kind="predicate", field="population", operator="==", value=population
            ),
            schedule=ScheduleSpec(start_step=0, duration_steps=12),
            params={"budget": Decimal("10")},
            target_population_type=population,
            target_region_ids=[region],
            identification_mode=IdentificationMode.SEQUENTIAL,
        )

    case = _compile_and_reopen(
        tmp_path,
        PolicyGrammarIntent(
            intent_id="compound_scope",
            policy_spec=PolicySpec(
                policy_id="compound",
                description="Shared context requires further interpretation.",
                interventions=[
                    intervention("service", "service", "children", "rural"),
                    intervention("credit", "credit", "msmes", "national"),
                ],
            ),
        ),
    )
    assert case.status == "compiled" and len(case.components) == 2
    rows = facet_snapshots_for_obligation_graph(case)
    graph = compile_obligation_graph(run_id="component_scope", facets=rows, source_case=case)
    assert len(graph.facets) == 22
    for field in ("component_limitations", "component_limitation_messages"):
        changed = [
            {
                **row,
                "metadata": {key: value for key, value in row["metadata"].items() if key != field},
            }
            for row in rows
        ]
        with pytest.raises(ObligationGraphCompileError, match="grammar_facet_limitation_mismatch"):
            compile_obligation_graph(run_id="component_scope", facets=changed, source_case=case)
