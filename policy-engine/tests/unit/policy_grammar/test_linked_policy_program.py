"""Connected policy fragments retain topology and bounded authority on readback."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from polisyos.core.artifacts import FileSystemCAS
from polisyos.core.contracts.resource_policy import resolve_limit
from polisyos.ir.governance import (
    InterventionSpec,
    PolicyCompositionPlan,
    PolicyLayerLevel,
    PolicyLayerSpec,
    PolicySpec,
    ScheduleSpec,
    SelectorPredicate,
)
from polisyos.ir.governance.policy_spec import PolicyProgram, PolicyProgramLink, PolicyProgramPart
from polisyos.ir.loading.portfolio import (
    PolicyPortfolio,
    PortfolioResourceCapacity,
    PortfolioResourceDemand,
    PortfolioResourceDimension,
    PortfolioResourcePlan,
    PortfolioResourcePool,
)
from polisyos.policy_grammar import (
    MechanismCandidate,
    MechanismCandidateRegistry,
    MechanismFacetCandidate,
    PolicyGrammarCompiler,
    PolicyGrammarConceptSpineRefs,
    PolicyGrammarConsumerError,
    UniversalAuthorityProfile,
    facet_snapshots_for_obligation_graph,
    persist_universal_policy_design_case,
)
from polisyos.policy_grammar._impl.compiler import (
    _PROGRAM_CANDIDATE_FACET_SCHEMA_VERSION,
    _PROGRAM_MANIFEST_KIND,
    _PROGRAM_SCHEMA_VERSION,
    _PROGRAM_SOURCE_KIND,
    _PROGRAM_SOURCE_VERSION,
    _persist_program_json,
    _program_manifest_inputs,
    _program_source_payload,
)


def _action(i: int, *, kind: str = "service") -> InterventionSpec:
    return InterventionSpec(
        intervention_id=f"action_{i:03d}",
        kind=kind,
        target=SelectorPredicate(field="population", operator="==", value="children"),
        schedule=ScheduleSpec(start_step=0, duration_steps=12),
        params={"budget": Decimal("40")},
        target_population_type="children",
        target_region_ids=["national"],
    )


def _part(part: int, actions: list[InterventionSpec]) -> PolicyProgramPart:
    return PolicyProgramPart(
        part_id=f"part_{part:03d}",
        policy=PolicySpec(policy_id=f"policy_{part:03d}", interventions=actions),
    )


def _link(i: int, j: int, *, relation: str = "execution") -> PolicyProgramLink:
    return PolicyProgramLink.model_validate(
        {
            "link_id": f"link_{i:03d}_{j:03d}_{relation}",
            "source_intervention_id": f"action_{i:03d}",
            "target_intervention_id": f"action_{j:03d}",
            "relation": relation,
            "source_ref": "source:declared-program",
        }
    )


def _program() -> PolicyProgram:
    return PolicyProgram(
        program_id="district_program",
        version_tag="1",
        source_ref="user:declared-program",
        expected_part_ids=("part_000", "part_001", "part_002"),
        parts=(
            _part(0, [_action(0), _action(1)]),
            _part(1, [_action(2), _action(3)]),
            _part(2, [_action(4)]),
        ),
        links=(_link(0, 1), _link(1, 2), _link(2, 3), _link(3, 4), _link(4, 0, relation="causal")),
    )


def _authority() -> UniversalAuthorityProfile:
    return UniversalAuthorityProfile(
        profile_id="program_candidate",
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


def _resources(amount: str = "40") -> PortfolioResourcePlan:
    dimension = PortfolioResourceDimension(kind="quantity", unit="places")
    return PortfolioResourcePlan(
        covered_policy_ids=[f"policy_{i:03d}" for i in range(3)],
        pools=[
            PortfolioResourcePool(
                resource_ref="office-places",
                owner_ref="local-office",
                resource_kind="renewable",
                dimension=dimension,
                period_unit="month",
                period_origin_ref="calendar-2026-01",
                capacities=[PortfolioResourceCapacity(period_index=0, amount="100")],
            )
        ],
        demands=[
            PortfolioResourceDemand(
                demand_id=f"demand-{i}",
                policy_id=f"policy_{i:03d}",
                resource_ref="office-places",
                owner_ref="local-office",
                dimension=dimension,
                period_unit="month",
                period_origin_ref="calendar-2026-01",
                period_start=0,
                period_count=1,
                amount_per_period=amount,
            )
            for i in range(3)
        ],
    )


def test_five_actions_persist_and_reopen_with_program_binding(tmp_path: Path) -> None:
    program = _program()
    assert program.execution_order() == tuple(f"action_{i:03d}" for i in range(5))
    original = [action for _, action in program.iter_interventions()]
    flat = PolicySpec(
        schema_version="1.1",
        policy_id="equivalent_flat",
        interventions=[
            action.model_copy(
                update={
                    "execution_prerequisites": []
                    if index == 0
                    else [original[index - 1].intervention_id]
                }
            )
            for index, action in enumerate(original)
        ],
    )
    assert [row.model_dump(exclude={"execution_prerequisites"}) for row in flat.interventions] == [
        row.model_dump(exclude={"execution_prerequisites"}) for row in original
    ]
    flat_edges = {
        (predecessor, row.intervention_id)
        for row in flat.interventions
        for predecessor in row.execution_prerequisites
    }
    linked_edges = {
        (link.source_intervention_id, link.target_intervention_id)
        for link in program.links
        if link.relation == "execution"
    }
    assert flat_edges == linked_edges

    store = FileSystemCAS(tmp_path / "cas")
    compiler = PolicyGrammarCompiler()
    result = compiler.compile_and_persist_program(
        store=store, program=program, authority_profile=_authority(), concept_spine_refs=_refs()
    )
    reopened = compiler.read_program(
        store=FileSystemCAS(tmp_path / "cas"), artifact_ref=result.artifact_ref
    )
    assert reopened.program == program
    assert isinstance(reopened.program.parts[0].policy.interventions[0].params["budget"], Decimal)
    assert reopened.manifest.status == "candidate_unverified"
    assert len(reopened.parts) == 3
    for part in reopened.parts:
        assert part.case.status == "candidate_unverified"
        assert any(
            blocker.code == "policy_grammar_program_joint_not_established"
            and blocker.details["program_sha256"] == reopened.manifest.program_sha256
            for blocker in part.case.blockers
        )
        with pytest.raises(PolicyGrammarConsumerError, match="candidate_unverified"):
            facet_snapshots_for_obligation_graph(part.case)

    changed = program.model_copy(update={"links": program.links[1:]})
    changed_ref = _persist_program_json(
        store, _program_source_payload(changed), _PROGRAM_SOURCE_KIND, _PROGRAM_SOURCE_VERSION
    )
    altered = result.manifest.model_copy(update={"program_ref": changed_ref})
    altered_ref = _persist_program_json(
        store,
        altered.model_dump(mode="json"),
        _PROGRAM_MANIFEST_KIND,
        _PROGRAM_SCHEMA_VERSION,
        inputs=_program_manifest_inputs(altered),
    )
    with pytest.raises(ValueError, match="source_digest_mismatch"):
        compiler.read_program(store=store, artifact_ref=altered_ref)

    bad_parts = (
        result.manifest.parts[0].model_copy(update={"case_ref": result.manifest.parts[1].case_ref}),
        *result.manifest.parts[1:],
    )
    swapped = result.manifest.model_copy(update={"parts": bad_parts})
    swapped_ref = _persist_program_json(
        store,
        swapped.model_dump(mode="json"),
        _PROGRAM_MANIFEST_KIND,
        _PROGRAM_SCHEMA_VERSION,
        inputs=_program_manifest_inputs(swapped),
    )
    with pytest.raises(ValueError, match="case_mismatch"):
        compiler.read_program(store=store, artifact_ref=swapped_ref)


def test_shared_resource_conflict_blocks_combined_program_and_survives_readback(
    tmp_path: Path,
) -> None:
    program = _program()
    plan = _resources()
    portfolio = PolicyPortfolio(
        portfolio_id="district_program",
        policies=[part.policy for part in program.parts],
        resource_plan=plan,
    )
    for pair in (
        {"policy_000", "policy_001"},
        {"policy_000", "policy_002"},
        {"policy_001", "policy_002"},
    ):
        assert portfolio.assess_combination(pair).status == "valid"

    compiler = PolicyGrammarCompiler()
    store = FileSystemCAS(tmp_path / "cas")
    saved = compiler.compile_and_persist_program(
        store=store,
        program=program,
        authority_profile=_authority(),
        concept_spine_refs=_refs(),
        resource_plan=plan,
    )
    reopened = compiler.read_program(
        store=FileSystemCAS(tmp_path / "cas"), artifact_ref=saved.artifact_ref
    )
    assert reopened.manifest.status == "blocked"
    assert reopened.manifest.resource_assessment is not None
    assert reopened.manifest.resource_assessment.status == "invalid"
    assert reopened.manifest.resource_assessment.shortage == Decimal("20")

    fits = compiler.compile_and_persist_program(
        store=store,
        program=program,
        authority_profile=_authority(),
        concept_spine_refs=_refs(),
        resource_plan=_resources("30"),
    )
    assert fits.manifest.resource_assessment is not None
    assert fits.manifest.resource_assessment.status == "valid"
    assert fits.manifest.status == "candidate_unverified"
    assert (
        compiler.read_program(store=store, artifact_ref=fits.artifact_ref).manifest == fits.manifest
    )

    missing = plan.model_copy(update={"covered_policy_ids": ["policy_000"]})
    with pytest.raises(ValidationError):
        compiler.assess_program_resources(program=program, resource_plan=missing)


def test_resource_plan_accepts_more_than_inline_portfolio_capacity() -> None:
    parts = tuple(_part(i, [_action(i)]) for i in range(21))
    program = PolicyProgram(
        program_id="many_parts",
        version_tag="1",
        source_ref="source:many-parts",
        expected_part_ids=tuple(part.part_id for part in parts),
        parts=parts,
    )
    original = _resources()
    template = original.demands[0]
    plan = original.model_copy(
        update={
            "covered_policy_ids": [part.policy.policy_id for part in parts],
            "demands": [
                template.model_copy(
                    update={
                        "demand_id": f"request-{i}",
                        "policy_id": part.policy.policy_id,
                        "amount_per_period": Decimal("6"),
                    }
                )
                for i, part in enumerate(parts)
            ],
        }
    )
    assessment = PolicyGrammarCompiler().assess_program_resources(
        program=program, resource_plan=plan
    )
    assert assessment.status == "invalid"
    assert assessment.shortage == Decimal("26")
    missing = plan.model_copy(
        update={
            "covered_policy_ids": plan.covered_policy_ids[:-1],
            "demands": plan.demands[:-1],
        }
    )
    assert (
        PolicyGrammarCompiler()
        .assess_program_resources(program=program, resource_plan=missing)
        .reason
        == "resource_policy_coverage_missing"
    )


def test_resource_arithmetic_profile_is_replayed_from_trusted_caller(tmp_path: Path) -> None:
    compiler = PolicyGrammarCompiler()
    store = FileSystemCAS(tmp_path / "cas")
    limit = resolve_limit(
        operation="policy_program_resource_arithmetic",
        unit="digits",
        constraints={"executor": 1},
        profile_version="v2",
    )
    result = compiler.compile_and_persist_program(
        store=store,
        program=_program(),
        authority_profile=_authority(),
        concept_spine_refs=_refs(),
        resource_plan=_resources(),
        resource_limit=limit,
    )
    assessment = result.manifest.resource_assessment
    assert assessment is not None
    assert assessment.status == "not_established"
    assert assessment.reason == "resource_arithmetic_digit_budget_exceeded"
    assert assessment.arithmetic_digit_budget == 1
    with pytest.raises(ValueError, match="resource_profile_mismatch"):
        compiler.read_program(store=store, artifact_ref=result.artifact_ref)
    reopened = compiler.read_program(
        store=store, artifact_ref=result.artifact_ref, resource_limit=limit
    )
    assert reopened.manifest.resource_assessment == assessment
    unavailable = resolve_limit(
        operation="policy_program_resource_arithmetic",
        unit="digits",
        constraints={"executor": None},
    )
    assert (
        compiler.assess_program_resources(
            program=_program(), resource_plan=_resources(), resource_limit=unavailable
        ).reason
        == "policy_program_resource_limit_unavailable"
    )
    wrong_unit = resolve_limit(
        operation="policy_program_resource_arithmetic", unit="bytes", constraints={"executor": 1}
    )
    with pytest.raises(ValueError, match="scope_mismatch"):
        compiler.assess_program_resources(
            program=_program(), resource_plan=_resources(), resource_limit=wrong_unit
        )
    empty_store = FileSystemCAS(tmp_path / "wrong-unit-cas")
    with pytest.raises(ValueError, match="scope_mismatch"):
        compiler.compile_and_persist_program(
            store=empty_store,
            program=_program(),
            authority_profile=_authority(),
            concept_spine_refs=_refs(),
            resource_plan=_resources(),
            resource_limit=wrong_unit,
        )
    assert empty_store.iter_artifact_ids() == []


def test_program_rejects_missing_fragment_and_cycle_with_path() -> None:
    program = _program()
    with pytest.raises(ValidationError, match="part_inventory_incomplete"):
        PolicyProgram.model_validate(
            program.model_copy(update={"parts": program.parts[:-1]}).model_dump()
        )
    cycle = program.model_copy(update={"links": (*program.links, _link(4, 0))})
    with pytest.raises(ValidationError, match="execution_cycle:action_000->action_001"):
        PolicyProgram.model_validate(cycle.model_dump())


def test_unknown_part_preserves_other_part_candidates_without_authority(tmp_path: Path) -> None:
    base = _program()
    unknown = _part(2, [_action(4, kind="voucher_extension")])
    program = base.model_copy(update={"parts": (*base.parts[:2], unknown)})
    compiler = PolicyGrammarCompiler()
    store = FileSystemCAS(tmp_path / "cas")
    saved = compiler.compile_and_persist_program(
        store=store, program=program, authority_profile=_authority(), concept_spine_refs=_refs()
    )
    reopened = compiler.read_program(store=store, artifact_ref=saved.artifact_ref)
    assert reopened.manifest.status == "blocked"
    assert [part.case.status for part in reopened.parts] == [
        "candidate_unverified",
        "candidate_unverified",
        "blocked",
    ]
    assert reopened.parts[0].case.components
    assert reopened.parts[2].case.facets is None
    with pytest.raises(PolicyGrammarConsumerError):
        facet_snapshots_for_obligation_graph(reopened.parts[0].case)


def test_open_facet_extension_survives_program_cas_and_readback(tmp_path: Path) -> None:
    base = _program()
    unknown = _part(2, [_action(4, kind="community_exchange")])
    program = base.model_copy(update={"parts": (*base.parts[:2], unknown)})
    extension = MechanismFacetCandidate(
        facet_ref="community:delivery_kind",
        value_ref="community:reciprocal_care",
        source_refs=("statement:care-proposal",),
    )
    mechanism = MechanismCandidate(
        mechanism_id="community_exchange",
        operator_ref="operator:share",
        target_slot_ref="slot:care_capacity",
        direct_effect_refs=("effect:care_access",),
        intended_effect_ref="effect:wellbeing",
        provenance_ref="statement:care-proposal",
        facet_extensions=(extension,),
    )
    registry = MechanismCandidateRegistry(
        registry_id="community", version="1", entries=(mechanism,)
    )
    compiler = PolicyGrammarCompiler()
    store = FileSystemCAS(tmp_path / "cas")
    saved = compiler.compile_and_persist_program(
        store=store,
        program=program,
        authority_profile=_authority(),
        concept_spine_refs=_refs(),
        mechanism_registry=registry,
    )
    reopened = compiler.read_program(
        store=FileSystemCAS(tmp_path / "cas"), artifact_ref=saved.artifact_ref
    )
    assert reopened.program == program
    assert reopened.manifest.schema_version == "policyos.policy_program_grammar.v3"
    assert reopened.manifest.status == "candidate_unverified"
    assert reopened.manifest.mechanism_registry == registry
    assert [part.case.status for part in reopened.parts] == [
        "candidate_unverified",
        "candidate_unverified",
        "candidate_unverified",
    ]
    candidate_case = reopened.parts[2].case
    assert candidate_case.facets is None and not candidate_case.components
    assert candidate_case.candidate_facet_projections[0].component_id == "action_004"
    assert candidate_case.candidate_facet_projections[0].facet_extensions[0].value_ref == (
        "community:reciprocal_care"
    )
    pending = next(
        row
        for row in reopened.parts[2].case.blockers
        if row.code == "policy_grammar_candidate_facets_not_established"
    )
    assert pending.details["facet_extensions"] == [
        extension.model_dump(mode="json", exclude_none=True)
    ]
    assert pending.details["compatibility_status"] == "not_established"
    assert reopened.parts[0].case.components
    with pytest.raises(PolicyGrammarConsumerError, match="candidate_unverified"):
        facet_snapshots_for_obligation_graph(candidate_case)
    with pytest.raises(PolicyGrammarConsumerError):
        facet_snapshots_for_obligation_graph(reopened.parts[0].case)

    # A self-consistent changed candidate remains only a claim. Program readback
    # must recompute the case against the exact registered source snapshot.
    changed_case = candidate_case.model_dump(mode="python", exclude={"persisted_artifact_ref"})
    changed_case["candidate_facet_projections"][0]["facet_extensions"][0]["value_ref"] = (
        "community:substituted-care"
    )
    for row in changed_case["blockers"]:
        if row["code"] == "policy_grammar_candidate_facets_not_established":
            row["details"]["facet_extensions"][0]["value_ref"] = "community:substituted-care"
    altered_case = type(candidate_case).model_validate(changed_case)
    altered_case_ref = persist_universal_policy_design_case(
        store=store, case=altered_case, return_selected_profile=True
    ).artifact_ref
    altered_parts = (
        *saved.manifest.parts[:2],
        saved.manifest.parts[2].model_copy(update={"case_ref": altered_case_ref}),
    )
    altered_manifest = saved.manifest.model_copy(update={"parts": altered_parts})
    altered_ref = _persist_program_json(
        store,
        altered_manifest.model_dump(mode="json"),
        _PROGRAM_MANIFEST_KIND,
        _PROGRAM_CANDIDATE_FACET_SCHEMA_VERSION,
        inputs=_program_manifest_inputs(altered_manifest),
    )
    with pytest.raises(ValueError, match="case_mismatch"):
        compiler.read_program(store=store, artifact_ref=altered_ref)


@pytest.mark.parametrize("protected", [False, True])
def test_old_program_candidate_facets_replay_without_rewriting_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, protected: bool
) -> None:
    """Reopen both old program schemas and then create a distinct current version."""
    base = _program()
    program = base.model_copy(
        update={"parts": (*base.parts[:2], _part(2, [_action(4, kind="community_exchange")]))}
    )
    registry = MechanismCandidateRegistry(
        registry_id="community",
        version="1",
        entries=(
            MechanismCandidate(
                mechanism_id="community_exchange",
                operator_ref="operator:share",
                target_slot_ref="slot:care",
                direct_effect_refs=("effect:care",),
                intended_effect_ref="effect:wellbeing",
                provenance_ref="statement:care",
                facet_extensions=(
                    MechanismFacetCandidate(
                        facet_ref="community:mode",
                        value_ref="community:care",
                        source_refs=("statement:care",),
                    ),
                ),
            ),
        ),
    )
    authority = _authority()
    if protected:
        authority = UniversalAuthorityProfile.model_validate(
            {
                **authority.model_dump(mode="python"),
                "authoritative_for": ("compilation_facets", "legal_authority"),
                "may_not_use_for": tuple(
                    value for value in authority.may_not_use_for if value != "legal_authority"
                ),
            }
        )
    compiler = PolicyGrammarCompiler()
    store = FileSystemCAS(tmp_path / "cas")

    def compile_old(**kwargs: object):
        return compiler._compile(**kwargs, legacy_candidate_facets=True)

    with monkeypatch.context() as old:
        old.setattr(compiler, "compile", compile_old)
        historical = compiler.compile_and_persist_program(
            store=store,
            program=program,
            authority_profile=authority,
            concept_spine_refs=_refs(),
            mechanism_registry=registry,
        )
    assert historical.manifest.schema_version == (
        "policyos.policy_program_grammar.v2" if protected else "policyos.policy_program_grammar.v1"
    )
    historical_bytes = store.get_bytes(historical.artifact_ref)
    read_old = compiler.read_program(store=store, artifact_ref=historical.artifact_ref)
    assert read_old.manifest.status == "blocked"
    assert read_old.parts[2].case.status == "blocked"
    assert not read_old.parts[2].case.candidate_facet_projections
    assert store.get_bytes(historical.artifact_ref) == historical_bytes

    current = compiler.compile_and_persist_program(
        store=store,
        program=program,
        authority_profile=authority,
        concept_spine_refs=_refs(),
        mechanism_registry=registry,
    )
    assert current.manifest.schema_version == "policyos.policy_program_grammar.v3"
    assert current.artifact_ref != historical.artifact_ref
    read_current = compiler.read_program(store=store, artifact_ref=current.artifact_ref)
    assert read_current.parts[2].case.status == "candidate_unverified"
    assert read_current.parts[2].case.candidate_facet_projections
    assert "legal_authority" not in read_current.parts[2].case.authority_envelope.authoritative_for
    assert store.get_bytes(historical.artifact_ref) == historical_bytes


def test_numeric_string_and_decimal_have_distinct_program_identities(tmp_path: Path) -> None:
    program = _program()
    action = (
        program.parts[0].policy.interventions[0].model_copy(update={"params": {"budget": "40"}})
    )
    part = program.parts[0].model_copy(
        update={
            "policy": program.parts[0].policy.model_copy(
                update={"interventions": [action, program.parts[0].policy.interventions[1]]}
            )
        }
    )
    text_budget = program.model_copy(update={"parts": (part, *program.parts[1:])})
    assert program.model_dump(mode="json") == text_budget.model_dump(mode="json")
    store = FileSystemCAS(tmp_path / "cas")
    compiler = PolicyGrammarCompiler()
    numeric = compiler.compile_and_persist_program(
        store=store, program=program, authority_profile=_authority(), concept_spine_refs=_refs()
    )
    text = compiler.compile_and_persist_program(
        store=store, program=text_budget, authority_profile=_authority(), concept_spine_refs=_refs()
    )
    assert numeric.manifest.program_sha256 != text.manifest.program_sha256
    reopened = compiler.read_program(store=store, artifact_ref=text.artifact_ref)
    assert reopened.program.parts[0].policy.interventions[0].params["budget"] == "40"


def test_decimal_paths_replay_independently_of_mapping_order(tmp_path: Path) -> None:
    base = _program()

    def with_parameters(parameters: dict[str, object]) -> PolicyProgram:
        first = base.parts[0].policy.interventions[0].model_copy(update={"params": parameters})
        policy = base.parts[0].policy.model_copy(
            update={"interventions": [first, base.parts[0].policy.interventions[1]]}
        )
        part = base.parts[0].model_copy(update={"policy": policy})
        return base.model_copy(update={"parts": (part, *base.parts[1:])})

    first = with_parameters({"z": Decimal("2"), "a": Decimal("1")})
    reordered = with_parameters({"a": Decimal("1"), "z": Decimal("2")})
    compiler = PolicyGrammarCompiler()
    store = FileSystemCAS(tmp_path / "cas")
    saved = compiler.compile_and_persist_program(
        store=store, program=first, authority_profile=_authority(), concept_spine_refs=_refs()
    )
    same = compiler.compile_and_persist_program(
        store=store, program=reordered, authority_profile=_authority(), concept_spine_refs=_refs()
    )
    assert saved.manifest.program_sha256 == same.manifest.program_sha256
    reopened = compiler.read_program(store=store, artifact_ref=saved.artifact_ref)
    assert reopened.program == first


def test_each_part_binds_the_full_registry_snapshot_without_copying_its_contents(
    tmp_path: Path,
) -> None:
    entry = MechanismCandidate(
        mechanism_id="another_mechanism",
        operator_ref="operator:change",
        target_slot_ref="slot:change",
        direct_effect_refs=("effect:direct",),
        intended_effect_ref="effect:intended",
        provenance_ref="statement:one",
        instrument_type="service",
        delivery_channel="public_service",
    )
    registry = MechanismCandidateRegistry(
        registry_id="open-mechanisms", version="1", entries=(entry,)
    )
    changed = MechanismCandidateRegistry(
        registry_id="open-mechanisms",
        version="1",
        entries=(entry.model_copy(update={"provenance_ref": "statement:two"}),),
    )
    compiler = PolicyGrammarCompiler()
    store = FileSystemCAS(tmp_path / "cas")
    one = compiler.compile_and_persist_program(
        store=store,
        program=_program(),
        authority_profile=_authority(),
        concept_spine_refs=_refs(),
        mechanism_registry=registry,
    )
    two = compiler.compile_and_persist_program(
        store=store,
        program=_program(),
        authority_profile=_authority(),
        concept_spine_refs=_refs(),
        mechanism_registry=changed,
    )
    read_one = compiler.read_program(store=store, artifact_ref=one.artifact_ref)
    read_two = compiler.read_program(store=store, artifact_ref=two.artifact_ref)
    assert one.manifest.program_sha256 == two.manifest.program_sha256
    assert (
        read_one.parts[0].case.source_intent_sha256 != read_two.parts[0].case.source_intent_sha256
    )
    for read in (read_one, read_two):
        warning = next(
            item
            for item in read.parts[0].case.blockers
            if item.code == "policy_grammar_program_joint_not_established"
        )
        assert str(warning.details["registry_sha256"]).startswith("sha256:")


def test_unsupported_type_loss_is_refused_before_any_artifact(tmp_path: Path) -> None:
    program = _program()
    action = (
        program.parts[0]
        .policy.interventions[0]
        .model_copy(update={"params": {"budget": ("one", "two")}})
    )
    part = program.parts[0].model_copy(
        update={
            "policy": program.parts[0].policy.model_copy(
                update={"interventions": [action, program.parts[0].policy.interventions[1]]}
            )
        }
    )
    unsupported = program.model_copy(update={"parts": (part, *program.parts[1:])})
    store = FileSystemCAS(tmp_path / "cas")
    with pytest.raises(ValueError, match="source_type_not_preserved"):
        PolicyGrammarCompiler().compile_and_persist_program(
            store=store,
            program=unsupported,
            authority_profile=_authority(),
            concept_spine_refs=_refs(),
        )


def test_one_hundred_one_actions_and_seventeen_layers() -> None:
    parts = []
    for part in range(17):
        policy_id = f"policy_{part:03d}"
        policy = PolicySpec(
            policy_id=policy_id,
            interventions=[_action(i) for i in range(part * 6, min(part * 6 + 6, 101))],
            composition=PolicyCompositionPlan(
                composition_id=f"composition_{part:03d}",
                base_policy_id=policy_id,
                layers=[
                    PolicyLayerSpec(
                        layer_id=f"layer_{part:03d}",
                        level=PolicyLayerLevel.LOCAL,
                        jurisdiction_id=f"district_{part:03d}",
                        policy_id=policy_id,
                        version_tag="1",
                        precedence=part,
                    )
                ],
            ),
        )
        parts.append(PolicyProgramPart(part_id=f"part_{part:03d}", policy=policy))
    program = PolicyProgram(
        program_id="large_program",
        version_tag="1",
        source_ref="source:large-program",
        expected_part_ids=tuple(part.part_id for part in parts),
        parts=tuple(parts),
        links=tuple(_link(i, i + 1) for i in range(100)),
    )
    assert len(tuple(program.iter_interventions())) == 101
    assert program.execution_order() == tuple(f"action_{i:03d}" for i in range(101))
    assert (
        sum(
            len(part.policy.composition.layers) for part in program.parts if part.policy.composition
        )
        == 17
    )
    first_layer = parts[0].policy.composition.layers[0]
    other = parts[-1].policy.composition
    assert other is not None
    conflict = other.model_copy(
        update={
            "layers": [
                first_layer.model_copy(
                    update={"jurisdiction_id": "other", "policy_id": parts[-1].policy.policy_id}
                )
            ]
        }
    )
    altered = parts[-1].model_copy(
        update={"policy": parts[-1].policy.model_copy(update={"composition": conflict})}
    )
    payload = program.model_copy(update={"parts": (*parts[:-1], altered)}).model_dump()
    with pytest.raises(ValidationError, match="layer_definition_conflict"):
        PolicyProgram.model_validate(payload)
