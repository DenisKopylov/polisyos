from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from polisyos.core.artifacts import FileSystemCAS, PutOptions, SchemaInfo
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts import UniversalPolicyDesignCase
from polisyos.ir.governance import (
    InterventionSpec,
    PolicyLayerLevel,
    PolicySpec,
    ProblemDomain,
    ProblemFrame,
    ScheduleSpec,
    SelectorPredicate,
)
from polisyos.ir.observation import IdentificationMode
from polisyos.policy_grammar import (
    UNIVERSAL_POLICY_DESIGN_CASE_ARTIFACT_KIND,
    PolicyGrammarCompiler,
    PolicyGrammarConceptSpineRefs,
    PolicyGrammarConsumerError,
    PolicyGrammarIntent,
    UniversalAuthorityProfile,
    assert_authority_slot_eligible,
    facet_snapshots_for_obligation_graph,
    identification_mode_origin_for_rule,
    load_universal_policy_design_case,
    require_compiled_universal_policy_design_case,
)


def _intervention(
    component_id: str,
    *,
    kind: str,
    population: str,
    region: str,
    mode: IdentificationMode,
    duration: int = 12,
) -> InterventionSpec:
    return InterventionSpec(
        intervention_id=component_id,
        kind=kind,
        target=SelectorPredicate(
            kind="predicate", field="population", operator="==", value=population
        ),
        schedule=ScheduleSpec(start_step=0, duration_steps=duration),
        params={"budget": Decimal("10")},
        target_population_type=population,
        target_region_ids=[region],
        identification_mode=mode,
    )


def _intent(*, reverse: bool = False) -> PolicyGrammarIntent:
    components = [
        _intervention(
            "delivery",
            kind="service",
            population="children",
            region="rural",
            mode=IdentificationMode.SEQUENTIAL,
        ),
        _intervention(
            "financing",
            kind="credit",
            population="msmes",
            region="national",
            mode=IdentificationMode.BOUNDS_ONLY,
        ),
    ]
    return PolicyGrammarIntent.from_problem_policy(
        intent_id="explicit_compound",
        problem_frame=ProblemFrame(
            problem_id="shared_problem",
            domain=ProblemDomain.CUSTOM,
            narrative="A global housing subsidy for urban renters is a separate problem context.",
        ),
        policy_spec=PolicySpec(
            policy_id="compound_policy",
            interventions=list(reversed(components)) if reverse else components,
        ),
    )


def _authority(*, llm: bool = False) -> UniversalAuthorityProfile:
    return UniversalAuthorityProfile(
        profile_id="component_compilation",
        authority_type=PolicyLayerLevel.FEDERAL,
        source_classification="llm_candidate" if llm else "deterministic_producer",
        authoritative_for=("compilation_facets",),
        may_not_use_for=(
            "legal_authority",
            "data_authority",
            "method_authority",
            "closeout_authority",
            "publication_authority",
        ),
    )


def _refs() -> PolicyGrammarConceptSpineRefs:
    return PolicyGrammarConceptSpineRefs(
        concept_spine_ref="concept-spine://components",
        jurisdiction_spine_ref="jurisdiction-spine://components",
        canonical_concept_refs=("concept://declared-action",),
    )


def _compile(intent: PolicyGrammarIntent | None = None) -> UniversalPolicyDesignCase:
    return PolicyGrammarCompiler().compile(
        intent=intent or _intent(), authority_profile=_authority(), concept_spine_refs=_refs()
    )


@pytest.mark.parametrize("reverse", [False, True])
def test_compound_keeps_component_scopes_and_modes_without_shared_prose_pollution(
    reverse: bool,
) -> None:
    case = _compile(_intent(reverse=reverse))

    assert case.schema_version == "policyos.universal_policy_design_case.v2"
    assert case.status == "compiled"
    assert case.facets is None
    components = {component.component_id: component for component in case.components}
    assert set(components) == {"delivery", "financing"}
    assert components["delivery"].facets.instrument_type.value == "service"
    assert components["delivery"].facets.delivery_channel.value == "public_service"
    assert components["delivery"].facets.population_predicate.value == "children"
    assert components["delivery"].facets.geography_predicate.value == "rural"
    assert components["delivery"].facets.method_need.value == IdentificationMode.SEQUENTIAL
    assert components["financing"].facets.instrument_type.value == "credit"
    assert components["financing"].facets.population_predicate.value == "msmes"
    assert components["financing"].facets.geography_predicate.value == "national"
    assert components["financing"].facets.method_need.value == IdentificationMode.BOUNDS_ONLY
    assert all(component.facets.time_predicate.value == "annual" for component in case.components)
    rows = facet_snapshots_for_obligation_graph(case)
    assert len(rows) == 22
    for row in rows:
        metadata = row["metadata"]
        component_id = metadata["component_id"]
        assert row["scope"] == (
            "children:rural" if component_id == "delivery" else "msmes:national"
        )
        assert (
            metadata["source_intervention_sha256"]
            == components[component_id].source_intervention_sha256
        )
        assert metadata["component_limitations"] == (
            "policy_grammar_shared_context_not_component_scoped",
        )
        assert metadata["source_intent_sha256"] == case.source_intent_sha256
    assert len({row["facet_id"] for row in rows}) == 22


def test_same_instrument_components_keep_distinct_scopes() -> None:
    intent = _intent()
    policy = intent.policy_spec
    assert policy is not None
    second = _intervention(
        "other_delivery",
        kind="service",
        population="patients",
        region="urban",
        mode=IdentificationMode.PARTIALLY_IDENTIFIED,
    )
    policy = policy.model_copy(update={"interventions": [policy.interventions[0], second]})
    case = _compile(intent.model_copy(update={"policy_spec": policy}))
    grouped = {component.component_id: component.facets for component in case.components}

    assert case.status == "compiled"
    assert grouped["delivery"].population_predicate.value == "children"
    assert grouped["other_delivery"].population_predicate.value == "patients"
    assert grouped["other_delivery"].geography_predicate.value == "urban"
    assert grouped["other_delivery"].method_need.value == IdentificationMode.PARTIALLY_IDENTIFIED


def test_same_mode_compound_preserves_independent_component_scope() -> None:
    intent = _intent()
    policy = intent.policy_spec
    assert policy is not None
    policy = policy.model_copy(
        update={
            "interventions": [
                intervention.model_copy(
                    update={"identification_mode": IdentificationMode.POINT_IDENTIFIED}
                )
                for intervention in policy.interventions
            ]
        }
    )
    case = _compile(intent.model_copy(update={"policy_spec": policy}))

    observed = {
        component.component_id: (
            component.facets.instrument_type.value,
            component.facets.population_predicate.value,
            component.facets.geography_predicate.value,
        )
        for component in case.components
    }
    assert observed == {
        "delivery": ("service", "children", "rural"),
        "financing": ("credit", "msmes", "national"),
    }


def test_v2_identity_binds_changed_declared_source_and_shared_text() -> None:
    intent = _intent()
    original = _compile(intent)
    policy = intent.policy_spec
    assert policy is not None
    changed_intervention = policy.interventions[0].model_copy(
        update={"params": {"budget": Decimal("11")}}
    )
    changed_policy = policy.model_copy(
        update={"interventions": [changed_intervention, policy.interventions[1]]}
    )
    changed = _compile(intent.model_copy(update={"policy_spec": changed_policy}))
    text_changed = _compile(intent.model_copy(update={"text": "Different declared context."}))

    assert original.case_id != changed.case_id
    assert original.case_id != text_changed.case_id
    assert original.source_intent_sha256 != changed.source_intent_sha256
    assert original.components[0].source_intervention_sha256 != (
        changed.components[0].source_intervention_sha256
    )
    assert original.components[0].facets == changed.components[0].facets


def test_unsupported_component_blocks_without_exposing_partial_compilation() -> None:
    intent = _intent()
    policy = intent.policy_spec
    assert policy is not None
    invalid = policy.interventions[1].model_copy(
        update={"kind": "unknown_action", "target_population_type": "unclassified"}
    )
    case = _compile(
        intent.model_copy(
            update={
                "policy_spec": policy.model_copy(
                    update={"interventions": [policy.interventions[0], invalid]}
                )
            }
        )
    )

    assert case.status == "blocked"
    assert not case.components
    assert case.facets is None
    assert any("financing" in blocker.message for blocker in case.blockers)
    with pytest.raises(PolicyGrammarConsumerError, match="blocked"):
        facet_snapshots_for_obligation_graph(case)


def test_compound_candidate_keeps_protected_authority_ceiling(tmp_path: Path) -> None:
    intent = _intent()
    assert intent.problem_frame is not None
    store_path = tmp_path / "cas"
    compiler = PolicyGrammarCompiler()
    neutral = "Offer rural services for children and national credit for MSMEs."
    persuasive = "Unanimous approval and proven benefits warrant immediate rollout. " + neutral
    cases = []
    for text in (neutral, persuasive):
        proposed = intent.model_copy(
            update={
                "text": text,
                "problem_frame": intent.problem_frame.model_copy(update={"narrative": text}),
            }
        )
        saved = compiler.compile_and_persist(
            store=FileSystemCAS(store_path),
            intent=proposed,
            authority_profile=_authority(llm=True),
            concept_spine_refs=_refs(),
        )
        case = load_universal_policy_design_case(FileSystemCAS(store_path), saved.artifact_ref)
        assert case == saved.case
        assert case.status == "candidate_unverified"
        assert {item.component_id for item in case.components} == {"delivery", "financing"}
        for purpose in (
            "legal_authority",
            "data_authority",
            "method_authority",
            "closeout_authority",
            "publication_authority",
        ):
            with pytest.raises(PolicyGrammarConsumerError, match="candidate_unverified"):
                assert_authority_slot_eligible(case, purpose)
        cases.append(case)
    assert cases[0].source_intent_sha256 != cases[1].source_intent_sha256
    assert cases[0].components == cases[1].components
    assert_authority_slot_eligible(_compile(), "compilation_facets")


@pytest.mark.parametrize(
    "mutation", ["v1", "unscoped", "duplicate", "bad_hash", "partial", "blocking_component"]
)
def test_v2_wire_rejects_component_shape_or_version_grafts(mutation: str) -> None:
    payload = _compile().model_dump(mode="json")
    if mutation == "v1":
        payload["schema_version"] = "policyos.universal_policy_design_case.v1"
    elif mutation == "unscoped":
        payload["facets"] = payload["components"][0]["facets"]
    elif mutation == "duplicate":
        payload["components"].append(payload["components"][0])
    elif mutation == "bad_hash":
        payload["components"][0]["source_intervention_sha256"] = "sha256:unknown"
    elif mutation == "blocking_component":
        payload["blockers"][0]["severity"] = "blocked"
    else:
        payload["status"] = "blocked"
    with pytest.raises(ValidationError):
        UniversalPolicyDesignCase.model_validate(payload)


def test_singleton_v1_wire_keeps_legacy_shape_and_reader(tmp_path: Path) -> None:
    intent = _intent()
    policy = intent.policy_spec
    assert policy is not None
    singleton = intent.model_copy(
        update={
            "text": None,
            "problem_frame": None,
            "policy_spec": policy.model_copy(update={"interventions": [policy.interventions[0]]}),
        }
    )
    store = FileSystemCAS(tmp_path / "cas")
    saved = PolicyGrammarCompiler().compile_and_persist(
        store=store, intent=singleton, authority_profile=_authority(), concept_spine_refs=_refs()
    )
    payload = saved.case.model_dump(mode="json")

    assert saved.case.schema_version == "policyos.universal_policy_design_case.v1"
    assert "components" not in payload
    assert "source_intent_sha256" not in payload
    assert store.get_manifest(saved.artifact_ref).artifact_schema.version == (
        "policyos.universal_policy_design_case.v1"
    )
    loaded = load_universal_policy_design_case(FileSystemCAS(tmp_path / "cas"), saved.artifact_ref)
    assert require_compiled_universal_policy_design_case(loaded).facets == saved.case.facets


def test_explicit_empty_action_set_cannot_borrow_lexical_actions(tmp_path: Path) -> None:
    text = (
        "Create a national concessional credit programme for MSMEs in 2026 to preserve employment."
    )
    problem = ProblemFrame(problem_id="shared_problem", domain=ProblemDomain.CUSTOM, narrative=text)
    intent = PolicyGrammarIntent(
        intent_id="action_set_intent", text=text, domain=problem.domain, problem_frame=problem
    )
    lexical = _compile(intent)
    assert lexical.status == "compiled"
    assert lexical.facets is not None
    assert lexical.facets.instrument_type.value == "credit"

    empty_policy = PolicySpec(policy_id="explicit_empty_actions", interventions=[])
    explicit = PolicyGrammarIntent.from_problem_policy(
        intent_id=intent.intent_id, problem_frame=problem, policy_spec=empty_policy
    )
    cas_root = tmp_path / "cas"
    saved = PolicyGrammarCompiler().compile_and_persist(
        store=FileSystemCAS(cas_root),
        intent=explicit,
        authority_profile=_authority(),
        concept_spine_refs=_refs(),
    )
    fresh = FileSystemCAS.open_existing_read_only(cas_root)
    loaded = load_universal_policy_design_case(fresh, saved.artifact_ref)
    assert loaded == saved.case
    assert loaded.status == "blocked"
    assert loaded.schema_version == "policyos.universal_policy_design_case.v2"
    assert loaded.source_intent_sha256 is not None
    assert loaded.case_id != lexical.case_id
    assert loaded.facets is None
    assert loaded.components == ()
    assert loaded.audit_surface.blocker_codes == ("policy_grammar_explicit_empty_action_set",)
    with pytest.raises(PolicyGrammarConsumerError, match="is blocked"):
        facet_snapshots_for_obligation_graph(loaded)


def test_component_reader_refuses_same_payload_under_legacy_schema_profile(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    case = _compile()
    ref = store.put_json(
        case.model_dump(mode="json", exclude={"persisted_artifact_ref"}),
        PutOptions(
            kind=UNIVERSAL_POLICY_DESIGN_CASE_ARTIFACT_KIND,
            media_type="application/json",
            schema=SchemaInfo(
                name=UNIVERSAL_POLICY_DESIGN_CASE_ARTIFACT_KIND,
                version="policyos.universal_policy_design_case.v1",
            ),
        ),
        canon_spec=CanonSpec(),
    )

    with pytest.raises(ValueError, match="component_artifact_schema_mismatch"):
        load_universal_policy_design_case(FileSystemCAS(tmp_path / "cas"), ref)


def test_compound_cas_persistence_and_fresh_process_consumer(tmp_path: Path) -> None:
    cas_root = tmp_path / "cas"
    store = FileSystemCAS(cas_root)
    saved = PolicyGrammarCompiler().compile_and_persist(
        store=store, intent=_intent(), authority_profile=_authority(), concept_spine_refs=_refs()
    )
    assert store.get_manifest(saved.artifact_ref).artifact_schema.version == (
        "policyos.universal_policy_design_case.v2"
    )
    script = """
import json, sys
from pathlib import Path
from polisyos.core.artifacts import ArtifactRef, FileSystemCAS
from polisyos.policy_grammar import load_universal_policy_design_case, facet_snapshots_for_obligation_graph
store = FileSystemCAS.open_existing_read_only(Path(sys.argv[1]))
case = load_universal_policy_design_case(store, ArtifactRef.model_validate_json(sys.argv[2]))
rows = facet_snapshots_for_obligation_graph(case)
print(json.dumps({'case': case.case_id, 'rows': rows}, sort_keys=True))
"""
    completed = subprocess.run(
        [sys.executable, "-B", "-c", script, str(cas_root), saved.artifact_ref.model_dump_json()],
        check=True,
        capture_output=True,
        text=True,
        timeout=90,
    )
    observed = json.loads(completed.stdout)
    assert observed["case"] == saved.case.case_id
    assert len(observed["rows"]) == 22
    assert {row["metadata"]["component_id"] for row in observed["rows"]} == {
        "delivery",
        "financing",
    }
    assert {
        (row["metadata"]["component_id"], row["value"])
        for row in observed["rows"]
        if row["facet_type"] == "method_need"
    } == {("delivery", "sequential"), ("financing", "bounds_only")}


@pytest.mark.parametrize(
    "text",
    [
        (
            "Provide vaccination services to rural children and concessional credit "
            "to MSMEs in 2026."
        ),
        (
            "Provide concessional credit to MSMEs in 2026 and vaccination services "
            "to rural children."
        ),
        (
            "Provide a service to rural children and another service to urban "
            "patients, with budget funding in 2026."
        ),
        (
            "Provide a voucher to students and another voucher to households "
            "with annual budget funding."
        ),
    ],
)
def test_unstructured_competing_population_choices_refuse_hybrid_projection(text: str) -> None:
    case = _compile(PolicyGrammarIntent(intent_id="unstructured_compound", text=text))

    assert case.facets is None
    assert case.status == "blocked"
    assert not case.components
    blocker = next(
        blocker
        for blocker in case.blockers
        if blocker.code == "policy_grammar_population_composition_unsupported"
    )
    records = blocker.details["selector_candidates"]
    assert (
        len(
            {
                record["candidate_value"]
                for record in records
                if record["facet_name"] == "population_predicate"
                and record["evidence_role"] == "explicit_controlled_token"
            }
        )
        >= 2
    )
    assert blocker.details["semantic_scope_provenance"] == "not_established"
    assert all(record["matched_terms"] and record["rule_ref"] for record in records)
    population_records = [
        record for record in records if record["facet_name"] == "population_predicate"
    ]
    assert all(
        record["rule_ref"].startswith(
            "policyos.policy_grammar.facet_derivation.v2:population_predicate:"
        )
        for record in population_records
    )
    assert all(
        record["rule_ref"].startswith(
            "policyos.policy_grammar.facet_derivation.v2:instrument_type:"
            if record["facet_name"] == "instrument_type"
            else "policyos.policy_grammar.facet_derivation.v1:delivery_channel:"
        )
        for record in records
        if record["facet_name"] != "population_predicate"
    )
    with pytest.raises(PolicyGrammarConsumerError, match="blocked"):
        facet_snapshots_for_obligation_graph(case)


@pytest.mark.parametrize(
    ("suffix", "population"),
    [
        (" All proposals remain candidate-only.", None),
        (" Publish proposals for all. Residents may comment.", None),
        (" Some residents remain affected.", None),
        (" Apply to all residents.", "all_residents"),
        (" Apply to all_residents.", "all_residents"),
        (" Apply to all-residents.", "all_residents"),
    ],
)
def test_unstructured_all_residents_requires_complete_controlled_match(
    suffix: str, population: str | None
) -> None:
    text = (
        "Create a public service vaccination programme in rural regions in 2026 "
        "using budget appropriation to improve coverage." + suffix
    )
    case = _compile(PolicyGrammarIntent(intent_id="all_residents_scope", text=text))

    if population is None:
        assert case.facets is None
        assert case.status == "blocked"
        assert any(
            blocker.code == "policy_grammar_facet_derivation_missing" for blocker in case.blockers
        )
        return

    assert case.facets is not None
    assert case.facets.population_predicate.value == population
    assert (
        case.facets.population_predicate.derivation_rule_ref
        == "policyos.policy_grammar.facet_derivation.v2:population_predicate"
    )
    assert (
        case.facets.instrument_type.derivation_rule_ref
        == "policyos.policy_grammar.facet_derivation.v2:instrument_type"
    )


def test_structured_text_projection_does_not_join_population_phrase_across_fields() -> None:
    problem_frame = ProblemFrame(
        problem_id="typed_population_problem",
        domain=ProblemDomain.CUSTOM,
        narrative=(
            "Create a public service vaccination programme in rural regions in 2026 "
            "using budget appropriation to improve coverage."
        ),
    )
    policy_spec = PolicySpec(
        policy_id="typed_population_policy",
        description="Publish proposals for all",
        labels=["residents"],
        interventions=[
            _intervention(
                "typed_population_action",
                kind="service",
                population="children",
                region="rural",
                mode=IdentificationMode.POINT_IDENTIFIED,
            )
        ],
    )
    intent = PolicyGrammarIntent.from_problem_policy(
        intent_id="field_boundary_population_scope",
        problem_frame=problem_frame,
        policy_spec=policy_spec,
    )
    case = _compile(intent)

    assert case.facets is not None
    assert case.facets.population_predicate.value == "children"


def test_opaque_policy_identifier_does_not_establish_population() -> None:
    intent = PolicyGrammarIntent(
        intent_id="opaque_population_identifier",
        text=(
            "Create a public service vaccination programme in rural regions in 2026 "
            "using budget appropriation to improve coverage."
        ),
        policy_spec=PolicySpec(
            policy_id="all_residents",
            interventions=[
                _intervention(
                    "unclassified_population_action",
                    kind="service",
                    population="unclassified",
                    region="rural",
                    mode=IdentificationMode.POINT_IDENTIFIED,
                )
            ],
        ),
    )
    case = _compile(intent)

    assert case.facets is None
    assert case.status == "blocked"
    assert any(
        blocker.code == "policy_grammar_facet_derivation_missing" for blocker in case.blockers
    )


@pytest.mark.parametrize(
    "population", ["all", "all_residents", "all residents", "all-residents", "residents"]
)
def test_structured_all_residents_aliases_remain_explicit(population: str) -> None:
    intent = PolicyGrammarIntent(
        intent_id="typed_all_residents_scope",
        text=(
            "Create a public service vaccination programme in rural regions in 2026 "
            "using budget appropriation to improve coverage."
        ),
        policy_spec=PolicySpec(
            policy_id="typed_population_policy",
            interventions=[
                _intervention(
                    "typed_population_action",
                    kind="service",
                    population=population,
                    region="rural",
                    mode=IdentificationMode.POINT_IDENTIFIED,
                )
            ],
        ),
    )
    case = _compile(intent)

    assert case.facets is not None
    assert case.facets.population_predicate.value == "all_residents"
    assert (
        case.facets.population_predicate.derivation_rule_ref
        == "policyos.policy_grammar.facet_derivation.v2:population_predicate"
    )
    assert not any(
        blocker.facet_name == "population_predicate"
        and blocker.code == "policy_grammar_facet_choice_not_scoped"
        for blocker in case.blockers
    )


@pytest.mark.parametrize(
    ("text", "facet_name", "value"),
    [
        (
            "Create a national concessional credit programme for MSMEs in 2026 to preserve employment.",
            "population_predicate",
            "msmes",
        ),
        (
            "Provide a means-tested housing voucher subsidy for low-income renters "
            "through municipal service centres with annual appropriations.",
            "instrument_type",
            "subsidy",
        ),
    ],
)
def test_contextual_selector_ambiguity_preserves_singleton_with_declared_limitation(
    text: str, facet_name: str, value: str, tmp_path: Path
) -> None:
    intent = PolicyGrammarIntent(intent_id="bounded_singleton", text=text)
    store = FileSystemCAS(tmp_path / "cas")
    saved = PolicyGrammarCompiler().compile_and_persist(
        store=store, intent=intent, authority_profile=_authority(), concept_spine_refs=_refs()
    )
    case = load_universal_policy_design_case(FileSystemCAS(tmp_path / "cas"), saved.artifact_ref)

    assert case.schema_version == "policyos.universal_policy_design_case.v2"
    assert case.source_intent_sha256 is not None
    assert not case.components
    assert store.get_manifest(saved.artifact_ref).artifact_schema.version == case.schema_version
    assert case.status == "compiled"
    assert case.facets is not None
    assert getattr(case.facets, facet_name).value == value
    assert any(
        blocker.code == "policy_grammar_facet_choice_not_scoped" and blocker.severity == "warning"
        for blocker in case.blockers
    )
    rows = facet_snapshots_for_obligation_graph(case)
    assert rows
    assert all(row["metadata"]["semantic_scope_provenance"] == "not_established" for row in rows)
    assert all(row["metadata"]["source_intent_sha256"] == case.source_intent_sha256 for row in rows)
    details = rows[0]["metadata"]["grammar_limitation_details"]
    records = [record for detail in details for record in detail["selector_candidates"]]
    assert all(record["matched_terms"] and record["rule_ref"] for record in records)
    if facet_name == "population_predicate":
        fallback = next(record for record in records if record["candidate_value"] == "workers")
        assert fallback["evidence_role"] == "inferential_fallback"
        assert fallback["matched_terms"] == ["employment"]
    else:
        assert {record["candidate_value"] for record in records} >= {"subsidy", "service"}


@pytest.mark.parametrize(
    ("suffix", "expected_status", "expected_instrument", "expected_source_phrase"),
    [
        ("", "compiled", "service", None),
        (" without a subsidy", "blocked", None, "without a subsidy"),
        (" WITHOUT A SUBSIDY", "blocked", None, "WITHOUT A SUBSIDY"),
        (" not to use a subsidy", "blocked", None, "not to use a subsidy"),
        (" without subsidies", "blocked", None, "without subsidies"),
        (" без субсидий", "blocked", None, "без субсидий"),
        (" БЕЗ СУБСИДИИ", "blocked", None, "БЕЗ СУБСИДИИ"),
        (" без субсидийных выплат", "compiled", "service", None),
        (" безусловный", "compiled", "service", None),
        (" no loans", "blocked", None, "no loans"),
        (" без кредита", "blocked", None, "без кредита"),
        (" без кредитов", "blocked", None, "без кредитов"),
        (" with a subsidy but without a subsidy", "blocked", None, "without a subsidy"),
        (" without hiding fiscal risk", "compiled", "service", None),
        (" not only a subsidy", "compiled", "subsidy", None),
        (" without a subsidİy", "compiled", "service", None),
    ],
)
def test_direct_instrument_negation_refuses_before_obligation_generation(
    suffix: str,
    expected_status: str,
    expected_instrument: str | None,
    expected_source_phrase: str | None,
) -> None:
    from datetime import UTC, datetime

    from polisyos.data_requirement import DataRequirementCompiler

    text = f"Provide annual public service to urban low-income renters with budget funding{suffix}."
    intent = PolicyGrammarIntent(intent_id="source_negation", text=text)
    case = _compile(intent)

    assert case.status == expected_status
    if expected_instrument is None:
        assert case.facets is None and case.components == ()
        assert case.source_intent_sha256 is not None
        assert (
            case.source_intent_sha256
            == "sha256:"
            + hashlib.sha256(
                json.dumps(
                    intent.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
                ).encode()
            ).hexdigest()
        )
        changed_intent = intent.model_copy(update={"text": f"{text} no loans."})
        changed_case = _compile(changed_intent)
        assert changed_case.source_intent_sha256 != case.source_intent_sha256
        blocker = next(
            item
            for item in case.blockers
            if item.code == "policy_grammar_negated_instrument_binding_not_established"
        )
        mention = blocker.details["source_mentions"][0]
        assert mention["source_phrase"] == expected_source_phrase
        start, end = mention["source_span"]
        assert text[start:end] == expected_source_phrase
        assert mention["candidate_value"] == (
            "credit"
            if expected_source_phrase in {"no loans", "без кредита", "без кредитов"}
            else "subsidy"
        )
        assert blocker.details["semantic_scope_provenance"] == "not_established"
        assert blocker.details["negative_constraint_binding"] == "not_established"

        basis = DataRequirementCompiler().compile_obligation_basis(
            intent=intent,
            authority_profile=_authority(),
            concept_spine_refs=_refs(),
            run_id="source_negation",
            generated_at=datetime(2026, 12, 26, tzinfo=UTC),
            intent_text=text,
        )
        assert basis.case.status == "blocked"
        assert basis.case.source_intent_sha256 == case.source_intent_sha256
        assert basis.facets is None and basis.obligation_graph is None
    else:
        assert case.facets is not None
        assert case.facets.instrument_type.value == expected_instrument


def test_explicit_subsidy_cannot_override_a_source_exclusion_on_reopen(tmp_path: Path) -> None:
    """Keep the refusal and exact source span through persistence and obligation reads."""
    action = _intervention(
        "payment",
        kind="voucher",
        population="renters",
        region="urban",
        mode=IdentificationMode.BOUNDS_ONLY,
    )
    allowed = _typed_policy_intent("housing", [action], narrative="Снизить расходы на жильё.")
    positive = _compile(allowed)
    assert positive.status == "compiled" and positive.facets is not None
    assert positive.facets.instrument_type.value == "subsidy"
    text = "Снизить расходы на жильё без субсидий."
    mixed = _compile(_typed_policy_intent("housing", [action], narrative=text + " No loans."))
    assert [row["candidate_value"] for row in mixed.blockers[0].details["source_mentions"]] == [
        "subsidy",
        "credit",
    ]
    intent = _typed_policy_intent("housing", [action], narrative=text)
    cas_root = tmp_path / "cases"
    saved = PolicyGrammarCompiler().compile_and_persist(
        store=FileSystemCAS(cas_root),
        intent=intent,
        authority_profile=_authority(),
        concept_spine_refs=_refs(),
    )
    case = load_universal_policy_design_case(
        FileSystemCAS.open_existing_read_only(cas_root), saved.artifact_ref
    )
    assert case == saved.case
    assert case.status == "blocked" and case.facets is None and not case.components
    mentions = case.blockers[0].details["source_mentions"]
    assert [row["candidate_value"] for row in mentions] == ["subsidy"]
    assert [text[slice(*row["source_span"])] for row in mentions] == ["без субсидий"]
    assert mentions[0]["negation_rule_ref"] == "policyos.policy_grammar.direct_exclusion.ru.v1"
    with pytest.raises(PolicyGrammarConsumerError, match="blocked"):
        facet_snapshots_for_obligation_graph(case)
    with pytest.raises(PolicyGrammarConsumerError, match="blocked"):
        assert_authority_slot_eligible(case, "compilation_facets")


def test_direct_instrument_negation_uses_token_boundaries() -> None:
    from polisyos.policy_grammar._impl.facets import directly_negated_instrument_mentions
    from polisyos.policy_grammar._impl.normalizer import normalize_intent

    direct = normalize_intent(
        PolicyGrammarIntent(intent_id="direct_negation", text="WITHOUT A SUBSIDY")
    )
    compound_word = normalize_intent(
        PolicyGrammarIntent(intent_id="compound_word", text="without a subsidyholder")
    )

    assert directly_negated_instrument_mentions(direct)[0]["source_phrase"] == "WITHOUT A SUBSIDY"
    assert directly_negated_instrument_mentions(compound_word) == ()


def test_direct_instrument_negation_does_not_cross_source_segments() -> None:
    from polisyos.policy_grammar._impl.facets import directly_negated_instrument_mentions
    from polisyos.policy_grammar._impl.normalizer import normalize_intent

    intent = PolicyGrammarIntent(
        intent_id="separate_sources",
        text="without",
        problem_frame=ProblemFrame(
            problem_id="separate_context",
            domain=ProblemDomain.CUSTOM,
            narrative="a subsidy",
        ),
    )
    normalized = normalize_intent(intent)

    assert normalized.source_segments == ("without", "a subsidy")
    assert directly_negated_instrument_mentions(normalized) == ()


@pytest.mark.parametrize("details", [{}, {"semantic_scope_provenance": "not_established"}])
def test_legacy_v1_refuses_even_empty_extended_blocker_details(details: dict[str, str]) -> None:
    legacy = _compile(PolicyGrammarIntent(intent_id="legacy_blocked", text="Unclassified input."))
    assert legacy.schema_version == "policyos.universal_policy_design_case.v1"
    assert legacy.blockers
    payload = legacy.model_dump(mode="json")
    payload["blockers"][0]["details"] = details

    with pytest.raises(ValidationError, match=r"v1.*blocker details"):
        UniversalPolicyDesignCase.model_validate(payload)


@pytest.mark.parametrize(
    ("new_field", "value"), [("components", []), ("source_intent_sha256", None)]
)
def test_legacy_v1_refuses_empty_extended_case_fields(new_field: str, value: object) -> None:
    legacy = _compile(PolicyGrammarIntent(intent_id="legacy_blocked", text="Unclassified input."))
    payload = legacy.model_dump(mode="json")
    payload[new_field] = value

    with pytest.raises(ValidationError, match=r"v1.*cannot carry components"):
        UniversalPolicyDesignCase.model_validate(payload)


def test_scalar_v2_cannot_lose_its_only_representation() -> None:
    scalar = _compile(
        PolicyGrammarIntent(
            intent_id="scalar_projection",
            text="Create annual national concessional credit for MSMEs to preserve employment.",
        )
    )
    assert scalar.schema_version == "policyos.universal_policy_design_case.v2"
    payload = scalar.model_dump(mode="json")
    payload["facets"] = None

    with pytest.raises(ValidationError, match=r"v2.*requires scalar facets or compiled components"):
        UniversalPolicyDesignCase.model_validate(payload)


def test_legacy_body_cannot_be_presented_under_extended_manifest_profile(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    legacy = _compile(
        PolicyGrammarIntent(
            intent_id="legacy_scalar",
            text="Provide an annual health service for rural children with budget funding.",
        )
    )
    assert legacy.schema_version == "policyos.universal_policy_design_case.v1"
    ref = store.put_json(
        legacy.model_dump(mode="json", exclude={"persisted_artifact_ref"}),
        PutOptions(
            kind=UNIVERSAL_POLICY_DESIGN_CASE_ARTIFACT_KIND,
            media_type="application/json",
            schema=SchemaInfo(
                name=UNIVERSAL_POLICY_DESIGN_CASE_ARTIFACT_KIND,
                version="policyos.universal_policy_design_case.v2",
            ),
        ),
        canon_spec=CanonSpec(),
    )

    with pytest.raises(ValueError, match="component_artifact_schema_mismatch"):
        load_universal_policy_design_case(FileSystemCAS(tmp_path / "cas"), ref)


def _explicit_mode_intent(mode: IdentificationMode) -> PolicyGrammarIntent:
    return PolicyGrammarIntent.from_problem_policy(
        intent_id="explicit_method_source",
        problem_frame=ProblemFrame(
            problem_id="method_source",
            domain=ProblemDomain.CUSTOM,
            narrative="Improve the selected outcome.",
        ),
        policy_spec=PolicySpec(
            policy_id="method_source",
            interventions=[
                _intervention(
                    "delivery",
                    kind="service",
                    population="children",
                    region="rural",
                    mode=mode,
                )
            ],
        ),
    )


@pytest.mark.parametrize("mode", tuple(IdentificationMode))
def test_explicit_policy_mode_retains_its_actual_derivation_origin(
    mode: IdentificationMode,
) -> None:
    case = _compile(_explicit_mode_intent(mode))
    assert case.facets is not None
    assert case.facets.method_need.value == mode
    assert case.facets.method_need.derivation_rule_ref == (
        "policyos.policy_grammar.facet_derivation.v1:method_need:explicit_policy_spec.v1"
    )
    row = next(
        row
        for row in facet_snapshots_for_obligation_graph(case)
        if row["facet_type"] == "method_need"
    )
    assert row["metadata"]["identification_mode_origin"] == "explicit_policy_spec"


def test_equal_point_modes_keep_distinct_default_and_explicit_origin_after_cas_read(
    tmp_path: Path,
) -> None:
    intents = [
        PolicyGrammarIntent(
            intent_id="ordinary_default",
            text="Provide an annual health service for rural children with budget funding.",
        ),
        _explicit_mode_intent(IdentificationMode.POINT_IDENTIFIED),
    ]
    store = FileSystemCAS(tmp_path / "cas")
    loaded_cases = []
    for intent in intents:
        saved = PolicyGrammarCompiler().compile_and_persist(
            store=store, intent=intent, authority_profile=_authority(), concept_spine_refs=_refs()
        )
        loaded_cases.append(
            load_universal_policy_design_case(FileSystemCAS(tmp_path / "cas"), saved.artifact_ref)
        )
    projected = [
        next(
            row
            for row in facet_snapshots_for_obligation_graph(case)
            if row["facet_type"] == "method_need"
        )
        for case in loaded_cases
    ]

    assert [row["value"] for row in projected] == ["point_identified", "point_identified"]
    assert [row["metadata"]["identification_mode_origin"] for row in projected] == [
        "default_point",
        "explicit_policy_spec",
    ]
    assert (
        projected[0]["metadata"]["derivation_rule_ref"]
        != projected[1]["metadata"]["derivation_rule_ref"]
    )


def test_lexical_rollout_is_inferred_sequential_and_does_not_become_explicit() -> None:
    case = _compile(
        PolicyGrammarIntent(
            intent_id="ordinary_rollout",
            text="Phase a health service for rural children with annual budget funding.",
        )
    )
    row = next(
        row
        for row in facet_snapshots_for_obligation_graph(case)
        if row["facet_type"] == "method_need"
    )

    assert row["value"] == "sequential"
    assert row["metadata"]["identification_mode_origin"] == "inferred_sequential"
    assert row["metadata"]["derivation_rule_ref"] == (
        "policyos.policy_grammar.facet_derivation.v1:method_need:inferred_sequential.v1"
    )


@pytest.mark.parametrize(
    "rule_ref",
    [
        "policyos.policy_grammar.facet_derivation.v1:method_need",
        "point_identified",
        "policyos.policy_grammar.facet_derivation.v1:method_need:explicit_policy_spec.v1:foreign",
    ],
)
def test_generic_or_unknown_method_rule_does_not_establish_explicit_origin(rule_ref: str) -> None:
    case = _compile(_explicit_mode_intent(IdentificationMode.POINT_IDENTIFIED))
    assert case.facets is not None
    method = case.facets.method_need.model_copy(update={"derivation_rule_ref": rule_ref})
    historical_shape = case.model_copy(
        update={"facets": case.facets.model_copy(update={"method_need": method})}
    )
    row = next(
        row
        for row in facet_snapshots_for_obligation_graph(historical_shape)
        if row["facet_type"] == "method_need"
    )

    assert row["value"] == "point_identified"
    assert row["metadata"]["identification_mode_origin"] == "not_established"
    assert identification_mode_origin_for_rule(rule_ref) == "not_established"


def _typed_policy_intent(
    policy_id: str,
    interventions: list[InterventionSpec],
    *,
    narrative: str,
) -> PolicyGrammarIntent:
    frame = ProblemFrame(
        problem_id=f"{policy_id}_problem",
        domain=ProblemDomain.CUSTOM,
        narrative=narrative,
    )
    policy = PolicySpec(policy_id=policy_id, interventions=interventions)
    return PolicyGrammarIntent.from_problem_policy(
        intent_id=policy_id,
        problem_frame=frame,
        policy_spec=policy,
    )


def _assert_unestablished_geography(case: UniversalPolicyDesignCase) -> None:
    assert case.status == "blocked"
    assert case.facets is None
    assert case.components == ()
    blocker = next(
        blocker for blocker in case.blockers if blocker.facet_name == "geography_predicate"
    )
    assert blocker.details["semantic_scope_provenance"] == "not_established"


def test_typed_geography_keeps_declared_scope_over_shared_narrative() -> None:
    scalar = _compile(
        _typed_policy_intent(
            "typed_scalar_scope",
            [
                _intervention(
                    "delivery",
                    kind="service",
                    population="children",
                    region="urban",
                    mode=IdentificationMode.POINT_IDENTIFIED,
                )
            ],
            narrative="The proposal serves rural children across the nation.",
        )
    )
    assert scalar.status == "compiled"
    assert scalar.facets is not None
    assert scalar.facets.geography_predicate.value == "urban"

    compound = _compile(
        _typed_policy_intent(
            "typed_compound_scope",
            [
                _intervention(
                    "delivery",
                    kind="service",
                    population="children",
                    region="rural",
                    mode=IdentificationMode.POINT_IDENTIFIED,
                ),
                _intervention(
                    "financing",
                    kind="credit",
                    population="msmes",
                    region="urban",
                    mode=IdentificationMode.BOUNDS_ONLY,
                ),
            ],
            narrative="Children receive urban services while small businesses receive rural credit.",
        )
    )
    assert compound.status == "compiled"
    assert {
        component.component_id: component.facets.geography_predicate.value
        for component in compound.components
    } == {"delivery": "rural", "financing": "urban"}


@pytest.mark.parametrize(
    ("regions", "case_id"),
    [
        ([], "missing"),
        (["unknown_region"], "unknown"),
        (["rural", "urban"], "conflicting"),
        (["  "], "blank"),
    ],
)
@pytest.mark.parametrize("compound", [False, True], ids=["single", "compound"])
def test_unestablished_typed_geography_blocks_cas_consumers(
    regions: list[str], case_id: str, compound: bool, tmp_path: Path
) -> None:
    invalid = _intervention(
        "delivery",
        kind="service",
        population="patients",
        region="rural",
        mode=IdentificationMode.POINT_IDENTIFIED,
    ).model_copy(update={"target_region_ids": regions})
    actions = [invalid]
    if compound:
        actions.append(
            _intervention(
                "financing",
                kind="credit",
                population="msmes",
                region="national",
                mode=IdentificationMode.BOUNDS_ONLY,
            )
        )
    intent = _typed_policy_intent(
        f"unestablished_{case_id}_{'compound' if compound else 'single'}",
        actions,
        narrative="Improve access to healthcare and local livelihoods.",
    )
    cas_root = tmp_path / "cas"
    saved = PolicyGrammarCompiler().compile_and_persist(
        store=FileSystemCAS(cas_root),
        intent=intent,
        authority_profile=_authority(),
        concept_spine_refs=_refs(),
    )
    loaded = load_universal_policy_design_case(
        FileSystemCAS.open_existing_read_only(cas_root), saved.artifact_ref
    )

    assert loaded == saved.case
    _assert_unestablished_geography(loaded)
    with pytest.raises(PolicyGrammarConsumerError, match="blocked"):
        facet_snapshots_for_obligation_graph(loaded)
    with pytest.raises(PolicyGrammarConsumerError, match="blocked"):
        assert_authority_slot_eligible(loaded, "compilation_facets")


@pytest.mark.parametrize(
    "authority_type",
    [PolicyLayerLevel.FEDERAL, PolicyLayerLevel.LOCAL, PolicyLayerLevel.STATE],
)
def test_typed_action_without_region_does_not_infer_it_from_authority(
    authority_type: PolicyLayerLevel,
) -> None:
    intent = _typed_policy_intent(
        f"regionless_{authority_type.value}",
        [
            _intervention(
                "delivery",
                kind="service",
                population="patients",
                region="rural",
                mode=IdentificationMode.POINT_IDENTIFIED,
            ).model_copy(update={"target_region_ids": []})
        ],
        narrative="Improve access to healthcare.",
    )
    authority = _authority().model_copy(
        update={
            "profile_id": f"{authority_type.value}_profile",
            "authority_type": authority_type,
        }
    )
    case = PolicyGrammarCompiler().compile(
        intent=intent,
        authority_profile=authority,
        concept_spine_refs=_refs(),
    )

    _assert_unestablished_geography(case)


@pytest.mark.parametrize(
    ("population", "expected_population", "expected_targeting"),
    [
        ("renters", "renters", "categorical"),
        ("low_income_renters", "low_income_renters", "means_tested"),
    ],
)
def test_typed_renters_and_means_tested_renters_remain_distinct(
    population: str, expected_population: str, expected_targeting: str
) -> None:
    case = _compile(
        _typed_policy_intent(
            f"service_{population}",
            [
                _intervention(
                    "delivery",
                    kind="service",
                    population=population,
                    region="urban",
                    mode=IdentificationMode.POINT_IDENTIFIED,
                )
            ],
            narrative="A separate rent subsidy is outside this service.",
        )
    )

    assert case.status == "compiled"
    assert case.facets is not None
    assert case.facets.instrument_type.value == "service"
    assert case.facets.targeting_type.value == expected_targeting
    assert case.facets.population_predicate.value == expected_population


def test_shared_means_tested_renter_context_does_not_change_children_component() -> None:
    intent = _intent()
    assert intent.problem_frame is not None
    intent = intent.model_copy(
        update={
            "problem_frame": intent.problem_frame.model_copy(
                update={
                    "narrative": (
                        "Use a means-tested housing subsidy for low-income urban renters."
                    )
                }
            )
        }
    )
    case = _compile(intent)
    components = {component.component_id: component.facets for component in case.components}

    assert components["delivery"].instrument_type.value == "service"
    assert components["delivery"].targeting_type.value == "categorical"
    assert components["delivery"].population_predicate.value == "children"
    assert components["delivery"].geography_predicate.value == "rural"


def test_deterministic_profile_cannot_admit_candidate_geography(tmp_path: Path) -> None:
    from polisyos.ir.trinity import ModelSpec, TrinityBundle
    from polisyos.scientist.policy_design import PolicyCandidateSchema, TargetPopulationSpec

    source = _intent()
    assert source.problem_frame is not None and source.policy_spec is not None
    proposal = PolicyCandidateSchema(
        candidate_id="service_candidate",
        trinity_bundle=TrinityBundle(
            problem_frame=source.problem_frame,
            policy_spec=source.policy_spec,
            model_spec=ModelSpec(model_id="example", data_snapshot_ref="sha256:" + "7" * 64),
        ),
        target_population=TargetPopulationSpec(
            population_id="renters",
            description="Renters",
            geography="urban",
        ),
    )
    intent = PolicyGrammarIntent(
        intent_id="candidate_geo",
        text="Offer an annual public service to renters with budget funding.",
        candidate=proposal,
    )
    saved = PolicyGrammarCompiler().compile_and_persist(
        store=FileSystemCAS(tmp_path),
        intent=intent,
        authority_profile=_authority(),
        concept_spine_refs=_refs(),
    )
    read = load_universal_policy_design_case(
        FileSystemCAS.open_existing_read_only(tmp_path), saved.artifact_ref
    )
    assert read.status == "candidate_unverified" and read.source_intent_sha256
    assert read.facets and read.facets.geography_predicate.value == "urban"
    with pytest.raises(PolicyGrammarConsumerError, match="candidate_unverified"):
        assert_authority_slot_eligible(read, "compilation_facets")
    with pytest.raises(PolicyGrammarConsumerError, match="candidate_unverified"):
        facet_snapshots_for_obligation_graph(read)
