"""A registry proposal remains a candidate through persisted grammar readback."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from polisyos.core.artifacts import FileSystemCAS
from polisyos.ir.governance import (
    InterventionSpec,
    PolicyLayerLevel,
    PolicySpec,
    ScheduleSpec,
    SelectorPredicate,
)
from polisyos.policy_grammar import (
    MechanismCandidate,
    MechanismCandidateRegistry,
    MechanismFacetCandidate,
    MechanismParameterCandidates,
    PolicyGrammarCompiler,
    PolicyGrammarConceptSpineRefs,
    PolicyGrammarConsumerError,
    PolicyGrammarIntent,
    UniversalAuthorityProfile,
    facet_snapshots_for_obligation_graph,
    load_universal_policy_design_case,
)


def _entry(name: str, aliases: tuple[str, ...] = ()) -> MechanismCandidate:
    return MechanismCandidate(
        mechanism_id=name,
        aliases=aliases,
        operator_ref="operator:renovate",
        target_slot_ref="slot:building_efficiency",
        direct_effect_refs=("effect:insulation",),
        intended_effect_ref="effect:heating_cost",
        constraint_refs=("constraint:building_consent",),
        provenance_ref="statement:district-proposal",
        instrument_type="infrastructure",
        delivery_channel="infrastructure_project",
    )


def _registry() -> MechanismCandidateRegistry:
    return MechanismCandidateRegistry(
        registry_id="district-infrastructure",
        version="2026-01",
        entries=(
            *(_entry(f"mechanism_{i}") for i in range(20)),
            _entry(
                "district_retrofit",
                (
                    "building retrofit",
                    "модернизация здания",
                    "renovation",
                    "rénovation",
                    "refurbishment",
                    "обновление здания",
                    "insulation",
                    "building renewal",
                    "réhabilitation",
                ),
            ).model_copy(
                update={
                    "parameters": (
                        MechanismParameterCandidates(
                            parameter_id="insulation_material",
                            allowed_values=tuple(f"material_{index}" for index in range(9)),
                            source_ref="statement:material-options",
                        ),
                    )
                }
            ),
        ),
    )


def _action(identifier: str, kind: str) -> InterventionSpec:
    return InterventionSpec(
        intervention_id=identifier,
        kind=kind,
        target=SelectorPredicate(field="population", operator="==", value="children"),
        schedule=ScheduleSpec(start_step=0, duration_steps=12),
        params={"budget": Decimal("10")},
        target_population_type="children",
        target_region_ids=["national"],
    )


def _authority() -> UniversalAuthorityProfile:
    return UniversalAuthorityProfile(
        profile_id="candidate_registry_test",
        authority_type=PolicyLayerLevel.FEDERAL,
        source_classification="deterministic_producer",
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
        concept_spine_ref="concept:sample",
        jurisdiction_spine_ref="jurisdiction:sample",
        canonical_concept_refs=("concept:declared-action",),
    )


def _intent(*actions: InterventionSpec, alias: str | None = None) -> PolicyGrammarIntent:
    return PolicyGrammarIntent(
        intent_id="registered_mechanism",
        policy_spec=PolicySpec(policy_id="district_policy", interventions=list(actions)),
        mechanism_registry=_registry(),
        mechanism_ref=alias,
    )


def test_large_registry_aliases_and_persisted_candidate_are_bound(tmp_path: Path) -> None:
    registry = _registry()
    assert len(registry.entries) == 21
    assert registry.resolve("РЕАБИЛИТАЦИЯ") is None
    assert registry.resolve("модернизация здания") == registry.entries[-1]
    assert registry.resolve("rénovation") == registry.entries[-1]
    assert registry.entries[-1].parameters[0].allowed_values[-1] == "material_8"
    assert registry.resolve("partial building retrofit") is None
    copied = registry.model_copy(update={"entries": (_entry("different"),)})
    with pytest.raises(ValueError, match="without revalidation"):
        copied.resolve("district_retrofit")
    invalid = _entry("different").model_copy(update={"provenance_ref": ""})
    malformed = _registry().model_copy(update={"entries": (invalid,)})
    with pytest.raises(ValidationError, match="provenance_ref"):
        malformed.resolve("different")

    compiler = PolicyGrammarCompiler()
    english = _intent(_action("retrofit", "district_retrofit"), alias="building retrofit")
    russian = _intent(_action("retrofit", "district_retrofit"), alias="модернизация здания")
    first = compiler.compile(
        intent=english, authority_profile=_authority(), concept_spine_refs=_refs()
    )
    second = compiler.compile(
        intent=russian, authority_profile=_authority(), concept_spine_refs=_refs()
    )
    assert first.status == second.status == "candidate_unverified"
    assert first.facets == second.facets
    assert first.facets is not None
    assert first.facets.instrument_type.value == "infrastructure"
    assert first.facets.delivery_channel.value == "infrastructure_project"
    assert first.facets.instrument_type.derivation_rule_ref.endswith("candidate_projection.v1")
    assert first.source_intent_sha256 != second.source_intent_sha256

    store = FileSystemCAS(tmp_path / "cas")
    saved = compiler.compile_and_persist(
        store=store, intent=russian, authority_profile=_authority(), concept_spine_refs=_refs()
    )
    loaded = load_universal_policy_design_case(FileSystemCAS(tmp_path / "cas"), saved.artifact_ref)
    warning = next(x for x in loaded.blockers if x.code.endswith("candidate_unverified"))
    assert warning.details["operator_ref"] == "operator:renovate"
    assert warning.details["constraint_refs"] == ["constraint:building_consent"]
    assert warning.details["registry_version"] == "2026-01"
    assert warning.details["parameters"][0]["allowed_values"][-1] == "material_8"
    assert loaded.source_intent_sha256 == second.source_intent_sha256
    with pytest.raises(PolicyGrammarConsumerError, match="candidate_unverified"):
        facet_snapshots_for_obligation_graph(loaded)


def test_unknown_action_is_visible_without_becoming_another_action() -> None:
    compiler = PolicyGrammarCompiler()
    intent = _intent(_action("known", "service"), _action("unknown", "voucher_extension"))
    case = compiler.compile(
        intent=intent, authority_profile=_authority(), concept_spine_refs=_refs()
    )
    assert case.status == "candidate_unverified"
    assert [component.component_id for component in case.components] == ["known"]
    assert case.components[0].facets.instrument_type.value == "service"
    omission = next(
        blocker for blocker in case.blockers if blocker.code.endswith("mechanism_unknown")
    )
    assert omission.details == {"component_id": "unknown", "mechanism_ref": "voucher_extension"}
    with pytest.raises(PolicyGrammarConsumerError, match="candidate_unverified"):
        facet_snapshots_for_obligation_graph(case)

    all_unknown = _intent(_action("unknown", "voucher_extension"))
    refused = compiler.compile(
        intent=all_unknown, authority_profile=_authority(), concept_spine_refs=_refs()
    )
    assert refused.status == "blocked"
    assert refused.facets is None

    # Omission of an optional registry does not restore substring guessing.
    without_registry = intent.model_copy(update={"mechanism_registry": None})
    unregistered = compiler.compile(
        intent=without_registry, authority_profile=_authority(), concept_spine_refs=_refs()
    )
    assert unregistered.status == "blocked"
    assert unregistered.components == ()
    assert any(blocker.code.endswith("mechanism_unknown") for blocker in unregistered.blockers)


def test_open_facet_candidates_keep_unknown_projection_and_other_components(
    tmp_path: Path,
) -> None:
    extension = MechanismFacetCandidate(
        facet_ref="community:instrument_kind",
        value_ref="community:reciprocal_care",
        meaning_ref="concept:reciprocal-care-v1",
        source_refs=("statement:community-proposal",),
    )
    entry = _entry("community_exchange").model_copy(update={"facet_extensions": (extension,)})
    registry = MechanismCandidateRegistry(
        registry_id="community-vocabulary", version="1", entries=(entry,)
    )
    intent = _intent(_action("new", "community_exchange")).model_copy(
        update={"mechanism_registry": registry, "text": "A public service voucher."}
    )
    compiler = PolicyGrammarCompiler()
    store = FileSystemCAS(tmp_path / "cas")
    saved = compiler.compile_and_persist(
        store=store, intent=intent, authority_profile=_authority(), concept_spine_refs=_refs()
    )
    case = load_universal_policy_design_case(FileSystemCAS(tmp_path / "cas"), saved.artifact_ref)
    assert case.status == "candidate_unverified"
    assert case.schema_version == "policyos.universal_policy_design_case.v3"
    assert case.facets is None
    assert case.components == ()
    assert case.capability_reality_label == "verification_missing"
    assert len(case.candidate_facet_projections) == 1
    projection = case.candidate_facet_projections[0]
    assert projection.component_id == "new"
    assert projection.registry_id == "community-vocabulary"
    assert projection.registry_version == "1"
    assert projection.mechanism_id == "community_exchange"
    assert projection.source_intervention_sha256 is not None
    assert projection.missing_compatibility_facets == ()
    assert projection.facet_extensions[0].model_dump(mode="json", exclude_none=True) == (
        extension.model_dump(mode="json", exclude_none=True)
    )
    assert projection.status == "candidate_unverified"
    pending = next(
        row
        for row in case.blockers
        if row.code == "policy_grammar_candidate_facets_not_established"
    )
    assert pending.details["compatibility_status"] == "not_established"
    assert "missing_compatibility_facets" not in pending.details
    assert pending.details["facet_extensions"] == [extension.model_dump(mode="json")]
    assert pending.severity == "warning"
    with pytest.raises(PolicyGrammarConsumerError):
        facet_snapshots_for_obligation_graph(case)
    with pytest.raises(ValidationError, match="explicitly limited case"):
        type(case).model_validate({**case.model_dump(mode="python"), "status": "compiled"})
    with pytest.raises(ValidationError, match="limitation binding missing"):
        type(case).model_validate(
            {
                **case.model_dump(mode="python"),
                "blockers": tuple(row for row in case.blockers if row.code != pending.code),
            }
        )

    changed = extension.model_copy(update={"value_ref": "community:another-care-model"})
    changed_entry = entry.model_copy(update={"facet_extensions": (changed,)})
    changed_registry = MechanismCandidateRegistry(
        registry_id=registry.registry_id, version=registry.version, entries=(changed_entry,)
    )
    changed_intent = intent.model_copy(update={"mechanism_registry": changed_registry})
    changed_case = compiler.compile(
        intent=changed_intent, authority_profile=_authority(), concept_spine_refs=_refs()
    )
    assert case.source_intent_sha256 != changed_case.source_intent_sha256

    partial_intent = _intent(
        _action("known", "service"), _action("new", "community_exchange")
    ).model_copy(update={"mechanism_registry": registry})
    partial = compiler.compile(
        intent=partial_intent, authority_profile=_authority(), concept_spine_refs=_refs()
    )
    assert partial.status == "candidate_unverified"
    assert partial.schema_version == "policyos.universal_policy_design_case.v3"
    assert [component.component_id for component in partial.components] == ["known"]
    assert partial.candidate_facet_projections[0].component_id == "new"
    pending = next(
        row
        for row in partial.blockers
        if row.code == "policy_grammar_candidate_facets_not_established"
    )
    assert pending.severity == "warning"
    assert pending.details["component_id"] == "new"
    assert pending.details["facet_extensions"] == [extension.model_dump(mode="json")]
    with pytest.raises(PolicyGrammarConsumerError, match="candidate_unverified"):
        facet_snapshots_for_obligation_graph(partial)

    empty_entry = entry.model_copy(
        update={"instrument_type": None, "delivery_channel": None, "facet_extensions": ()}
    )
    empty_registry = MechanismCandidateRegistry(
        registry_id=registry.registry_id, version=registry.version, entries=(empty_entry,)
    )
    missing_only = compiler.compile(
        intent=intent.model_copy(update={"mechanism_registry": empty_registry}),
        authority_profile=_authority(),
        concept_spine_refs=_refs(),
    )
    assert missing_only.status == "blocked"
    assert not missing_only.candidate_facet_projections

    with pytest.raises(ValidationError, match="facet candidates must be distinct"):
        MechanismCandidate.model_validate(
            {**entry.model_dump(mode="python"), "facet_extensions": (extension, extension)}
        )


def test_declared_builtin_does_not_borrow_a_different_delivery_from_parameters() -> None:
    action = _action("known", "service").model_copy(
        update={"params": {"budget": Decimal("10"), "credit_reference": "unrelated"}}
    )
    case = PolicyGrammarCompiler().compile(
        intent=_intent(action), authority_profile=_authority(), concept_spine_refs=_refs()
    )
    assert case.status == "compiled"
    assert case.facets is not None
    assert case.facets.instrument_type.value == "service"
    assert case.facets.delivery_channel.value == "public_service"


def test_builtin_without_direct_delivery_keeps_context_as_candidate() -> None:
    action = _action("grant", "subsidy").model_copy(
        update={"params": {"budget": Decimal("10"), "voucher": "declared"}}
    )
    intent = _intent(action).model_copy(update={"mechanism_registry": None})
    case = PolicyGrammarCompiler().compile(
        intent=intent, authority_profile=_authority(), concept_spine_refs=_refs()
    )
    assert case.status == "candidate_unverified"
    assert case.facets is not None
    assert case.facets.instrument_type.value == "subsidy"
    assert case.facets.delivery_channel.value == "voucher"
    assert any(
        blocker.code == "policy_grammar_delivery_candidate_unverified" for blocker in case.blockers
    )
    with pytest.raises(PolicyGrammarConsumerError, match="candidate_unverified"):
        facet_snapshots_for_obligation_graph(case)


def test_rejects_registry_ambiguity_shadowing_and_wrong_action_binding() -> None:
    with pytest.raises(ValidationError, match="globally distinct"):
        MechanismCandidateRegistry(
            registry_id="ambiguous",
            version="1",
            entries=(_entry("one", ("shared",)), _entry("two", ("SHARED",))),
        )
    with pytest.raises(ValidationError, match="does not identify"):
        _intent(_action("retrofit", "service"), alias="модернизация здания")

    shadow = MechanismCandidateRegistry(
        registry_id="shadow", version="1", entries=(_entry("service"),)
    )
    intent = PolicyGrammarIntent(
        intent_id="shadowed",
        policy_spec=PolicySpec(policy_id="p", interventions=[_action("service", "service")]),
        mechanism_registry=shadow,
    )
    case = PolicyGrammarCompiler().compile(
        intent=intent, authority_profile=_authority(), concept_spine_refs=_refs()
    )
    assert case.status == "blocked"
    assert case.blockers[0].code == "policy_grammar_mechanism_shadows_builtin"
