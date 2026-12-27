from __future__ import annotations

from decimal import Decimal

import pytest

from polisyos.ir.kernel.values import CountValue, DurationValue, MoneyValue, RateValue
from polisyos.scientist.methods.search.contracts import CandidateProposal
from polisyos.scientist.methods.search.frontier import (
    materialize_candidate_proposal,
    policy_candidate_hash,
)
from polisyos.scientist.methods.search.pareto_registry import ParetoRegistry
from polisyos.scientist.methods.search.readiness import DecisionReadiness, DecisionReadinessContract
from polisyos.scientist.methods.search.strategies.adapter import StrategyAdapter
from polisyos.scientist.methods.search.strategies.random import RandomSearchStrategy
from polisyos.scientist.methods.search.transfer_context import (
    TransferContext,
    resolve_transfer_context,
)
from polisyos.scientist.policy_design.objectives import ObjectiveStack, PolicyEvaluationBundle
from polisyos.scientist.policy_design.output import (
    ChampionPolicyDossier,
    ConstraintSatisfactionEntry,
    ConstraintSatisfactionReport,
    SubgroupImpactReport,
    UncertaintyReport,
)
from polisyos.scientist.policy_design.schema import (
    BudgetPeriodCapacity,
    FallbackVariant,
    PolicyCandidateSchema,
)
from polisyos.scientist.policy_design.search import (
    HierarchicalSearchConfig,
    HierarchicalSearchCoordinator,
    PolicyParameterCodec,
    StructureCandidate,
    _canonicalize_structure_candidates,
    derive_phase2_parameter_bounds,
    policy_evaluation_basis_fingerprint,
    policy_program_fingerprint,
)
from polisyos.scientist.policy_design.translator import TranslatorInputBundle

from .test_phase_b_output import _candidate, _evaluation_vector


def _typed_policy_candidate(payload: dict) -> PolicyCandidateSchema:
    typed_payload = dict(payload)
    typed_payload.pop("candidate_hash", None)
    return PolicyCandidateSchema.model_validate(typed_payload)


def _candidate_identity_evaluation_vector(candidate: PolicyCandidateSchema):
    evaluation = _evaluation_vector(candidate)
    candidate_hash = policy_candidate_hash(candidate.model_dump(mode="json", exclude_none=True))
    return evaluation.model_copy(
        update={
            "metadata": {**evaluation.metadata, "candidate_hash": candidate_hash},
        }
    )


def _eligible_source_evaluation_vector(candidate: PolicyCandidateSchema):
    evaluation = _candidate_identity_evaluation_vector(candidate)
    expected_unit = "fixture-policy-unit"
    primary = {
        name: channel.model_copy(update={"expected_unit": expected_unit})
        for name, channel in evaluation.primary.items()
    }
    source = {
        "objective_channels": {name: channel.value for name, channel in primary.items()},
        "metric_units": {f"channel:primary:{name}": expected_unit for name in primary},
    }
    return evaluation.model_copy(update={"primary": primary, "score_source": source})


def test_generate_structure_candidates_includes_deterministic_variants() -> None:
    candidate = _candidate()
    fallback = candidate.model_copy(update={"candidate_id": "candidate_policy_fallback"})
    candidate = candidate.model_copy(
        update={
            "fallback_variants": [
                FallbackVariant(
                    variant_id="fallback_1",
                    trinity_bundle=fallback.trinity_bundle,
                    notes=[],
                )
            ]
        }
    )
    coordinator = HierarchicalSearchCoordinator(
        config=HierarchicalSearchConfig(
            enable_hybrid_seeds=False,
            require_explicit_parameter_bounds=False,
            allow_legacy_shadow_inferred_bounds=True,
        )
    )

    structures = coordinator.generate_structure_candidates(candidate)

    assert any(item.source == "deterministic_base" for item in structures)
    assert any(item.source == "fallback_variant" for item in structures)
    assert any(item.source == "rollout_mutation" for item in structures)


def test_fallback_structure_preserves_period_capacity_constraints() -> None:
    base = _candidate()
    capacity = BudgetPeriodCapacity(
        capacity_id="week_capacity",
        period_unit="week",
        period_index=0,
        amount=MoneyValue(amount=Decimal("20"), currency="USD", nominal_year=2026),
    )
    candidate = PolicyCandidateSchema.model_validate(
        base.model_copy(
            update={
                "schema_version": "1.1",
                "period_capacity_schedule": [capacity],
                "fallback_variants": [
                    FallbackVariant(
                        variant_id="fallback_capacity", trinity_bundle=base.trinity_bundle
                    )
                ],
            }
        ).model_dump(mode="python")
    )
    coordinator = HierarchicalSearchCoordinator(
        config=HierarchicalSearchConfig(
            enable_hybrid_seeds=False,
            require_explicit_parameter_bounds=False,
            allow_legacy_shadow_inferred_bounds=True,
        )
    )

    fallback = next(
        item
        for item in coordinator.generate_structure_candidates(candidate)
        if item.source == "fallback_variant"
    )
    assert fallback.candidate.schema_version == "1.1"
    assert fallback.candidate.period_capacity_schedule == [capacity]


def test_small_policy_program_front_is_complete_and_canonical() -> None:
    from decimal import Decimal

    actions = tuple(
        (operator, amount) for operator in ("seed", "match", "direct") for amount in (1, 2)
    )
    programs = tuple((action,) for action in actions) + tuple(
        (left, right) for left in actions for right in actions
    )
    assert len(programs) == 42

    def make_candidate(
        program: tuple[tuple[str, int], ...], *, candidate_id: str, policy_id: str
    ) -> PolicyCandidateSchema:
        base = _candidate()
        template = base.trinity_bundle.policy_spec.interventions[0]
        interventions = [
            template.model_copy(
                update={
                    "intervention_id": f"step_{position}_{operator}_{amount}",
                    "kind": operator,
                    "params": {"amount": Decimal(amount)},
                    "priority": position,
                }
            )
            for position, (operator, amount) in enumerate(program)
        ]
        policy = base.trinity_bundle.policy_spec.model_copy(
            update={
                "policy_id": policy_id,
                "interventions": interventions,
                "parameters": [],
                "mechanism_bindings": [],
                "temporal_constraints": [],
            }
        )
        trinity = base.trinity_bundle.model_copy(update={"policy_spec": policy})
        generated = PolicyCandidateSchema.from_trinity_bundle(trinity, candidate_id=candidate_id)
        return generated.model_copy(update={"target_population": base.target_population})

    def exact_oracle(
        program: tuple[tuple[str, int], ...],
    ) -> tuple[bool, int | None]:
        resource = 3
        seeds = 0
        benefit = 0
        for operator, amount in program:
            if operator == "match" and seeds == 0:
                return False, None
            if amount > resource:
                return False, None
            resource -= amount
            if operator == "seed":
                seeds += amount
            elif operator == "match":
                benefit += 2 * amount + seeds
            else:
                benefit += amount
        return True, benefit

    def compiled_program(candidate: PolicyCandidateSchema) -> tuple[tuple[str, int], ...]:
        return tuple(
            (intervention.kind, int(intervention.params["amount"]))
            for intervention in candidate.trinity_bundle.policy_spec.interventions
        )

    base_candidate = make_candidate(
        programs[0], candidate_id="candidate_program_base", policy_id="policy_program_base"
    )
    changed_order = make_candidate(
        (("match", 2), ("seed", 1)),
        candidate_id="candidate_program_changed_order",
        policy_id="policy_program_changed_order",
    )
    changed_parameter = make_candidate(
        (("seed", 2), ("match", 2)),
        candidate_id="candidate_program_changed_parameter",
        policy_id="policy_program_changed_parameter",
    )
    identity_alias = make_candidate(
        programs[0], candidate_id="candidate_program_alias", policy_id="policy_program_alias"
    ).model_copy(update={"implementation_notes": ["different explanatory wording"]})
    assert policy_program_fingerprint(identity_alias) == policy_program_fingerprint(base_candidate)
    best_candidate = make_candidate(
        (("seed", 1), ("match", 2)),
        candidate_id="candidate_program_known_best",
        policy_id="policy_program_known_best",
    )
    assert policy_program_fingerprint(changed_order) != policy_program_fingerprint(best_candidate)
    assert policy_program_fingerprint(changed_parameter) != policy_program_fingerprint(
        best_candidate
    )

    variants = [
        FallbackVariant(variant_id="alias_base", trinity_bundle=identity_alias.trinity_bundle),
        *[
            FallbackVariant(
                variant_id=f"program_{index:02d}",
                trinity_bundle=make_candidate(
                    program, candidate_id=f"candidate_{index:02d}", policy_id=f"policy_{index:02d}"
                ).trinity_bundle,
            )
            for index, program in enumerate(programs[1:], start=1)
        ],
        FallbackVariant(
            variant_id="alias_known_best", trinity_bundle=best_candidate.trinity_bundle
        ),
    ]
    catalog = base_candidate.model_copy(update={"fallback_variants": variants})
    coordinator = HierarchicalSearchCoordinator(
        config=HierarchicalSearchConfig(
            max_structure_candidates=42,
            enable_hybrid_seeds=False,
            require_explicit_parameter_bounds=False,
            allow_legacy_shadow_inferred_bounds=True,
        )
    )
    structures = coordinator.generate_structure_candidates(
        catalog,
        structure_validator=lambda candidate: exact_oracle(compiled_program(candidate))[0],
    )
    by_program = {compiled_program(item.candidate): item for item in structures}
    oracle_results = {program: exact_oracle(program) for program in programs}

    assert set(by_program) == set(programs)
    assert len(by_program) == 42
    assert {program: item.accepted for program, item in by_program.items()} == {
        program: result[0] for program, result in oracle_results.items()
    }
    assert all(
        item.program_fingerprint == policy_program_fingerprint(item.candidate)
        for item in structures
    )
    assert len({item.program_fingerprint for item in structures}) == 42
    assert by_program[(("match", 1), ("seed", 1))].accepted is False
    with pytest.raises(ValueError, match="program_fingerprint_mismatch"):
        StructureCandidate(
            structure_id="tampered-program-binding",
            candidate=base_candidate,
            candidate_hash=base_candidate.candidate_hash(),
            program_fingerprint="sha256:" + "0" * 64,
            policy_family="test-family",
            source="negative-control",
        )
    assert by_program[(("direct", 2), ("direct", 2))].accepted is False
    assert by_program[(("seed", 1), ("match", 2))].accepted is True
    feasible_scores = {
        program: result[1]
        for program, result in oracle_results.items()
        if result[0] and result[1] is not None
    }
    best_program = max(feasible_scores, key=feasible_scores.__getitem__)
    assert best_program == (("seed", 1), ("match", 2))
    assert feasible_scores[best_program] == 5
    assert by_program[(("seed", 1), ("match", 2))].equivalent_candidate_ids
    assert by_program[(("seed", 1), ("match", 2))].equivalent_candidate_hashes

    reordered_catalog = catalog.model_copy(
        update={"fallback_variants": list(reversed(catalog.fallback_variants))}
    )
    reordered = coordinator.generate_structure_candidates(
        reordered_catalog,
        structure_validator=lambda candidate: exact_oracle(compiled_program(candidate))[0],
    )
    assert {item.program_fingerprint for item in reordered} == {
        item.program_fingerprint for item in structures
    }
    assert {compiled_program(item.candidate): item.accepted for item in reordered} == {
        program: exact_oracle(program)[0] for program in programs
    }


def test_structure_aliases_keep_individual_admission_decisions() -> None:
    base = PolicyCandidateSchema.from_trinity_bundle(
        _candidate().trinity_bundle, candidate_id="candidate_main"
    )
    alternate = base.trinity_bundle.model_copy(
        update={
            "policy_spec": base.trinity_bundle.policy_spec.model_copy(
                update={"parameters": [], "mechanism_bindings": []}
            )
        }
    )
    variants = [
        FallbackVariant(variant_id=variant_id, trinity_bundle=alternate)
        for variant_id in ("refused", "permitted", "permitted_again")
    ]
    coordinator = HierarchicalSearchCoordinator(
        config=HierarchicalSearchConfig(enable_hybrid_seeds=False)
    )
    for order in (variants, list(reversed(variants))):
        catalog = base.model_copy(update={"fallback_variants": order})
        generated = coordinator.generate_structure_candidates(
            catalog,
            structure_validator=lambda item: item.metadata.get("fallback_variant_id") != "refused",
        )
        items = [item for item in generated if item.source == "fallback_variant"]
        assert len(items) == 2
        assert (
            len({(item.program_fingerprint, item.evaluation_basis_fingerprint) for item in items})
            == 1
        )
        assert {item.accepted for item in items} == {False, True}
        admitted = next(item for item in items if item.accepted)
        refused = next(item for item in items if not item.accepted)
        assert refused.candidate.candidate_id == "candidate_main_refused"
        assert {admitted.candidate.candidate_id, *admitted.equivalent_candidate_ids} == {
            "candidate_main_permitted",
            "candidate_main_permitted_again",
        }
        assert refused.candidate_hash not in admitted.equivalent_candidate_hashes


def test_structure_catalog_reversal_preserves_evidence_depth_variants() -> None:
    base = _candidate()

    def candidate_variant(
        *,
        candidate_id: str,
        policy_id: str,
        evidence_depth: str,
        implementation_notes: list[str],
        lineage: dict[str, str] | None = None,
    ) -> PolicyCandidateSchema:
        policy = base.trinity_bundle.policy_spec.model_copy(update={"policy_id": policy_id})
        return base.model_copy(
            update={
                "candidate_id": candidate_id,
                "trinity_bundle": base.trinity_bundle.model_copy(update={"policy_spec": policy}),
                "metadata": {"evidence_depth": evidence_depth, **(lineage or {})},
                "implementation_notes": implementation_notes,
            }
        )

    single_study = candidate_variant(
        candidate_id="candidate_single_study",
        policy_id="policy_single_study",
        evidence_depth="single_study",
        implementation_notes=["Initial explanatory wording."],
    )
    single_study_alias = candidate_variant(
        candidate_id="candidate_single_study_alias",
        policy_id="policy_single_study_alias",
        evidence_depth="single_study",
        implementation_notes=["Rephrased explanation."],
        lineage={
            "fallback_variant_id": "fallback_alias",
            "parent_candidate_hash": "sha256:" + "a" * 64,
        },
    )
    replicated = candidate_variant(
        candidate_id="candidate_replicated",
        policy_id="policy_replicated",
        evidence_depth="replicated",
        implementation_notes=["Same executable action with stronger evidence."],
    )

    def structure(candidate: PolicyCandidateSchema) -> StructureCandidate:
        return StructureCandidate(
            structure_id=candidate.candidate_id,
            candidate=candidate,
            candidate_hash=candidate.candidate_hash(),
            policy_family="same-policy-family",
            source="catalog_fixture",
        )

    assert policy_program_fingerprint(single_study) == policy_program_fingerprint(
        single_study_alias
    )
    assert policy_program_fingerprint(single_study) == policy_program_fingerprint(replicated)
    assert policy_evaluation_basis_fingerprint(single_study) != policy_evaluation_basis_fingerprint(
        replicated
    )

    forward = _canonicalize_structure_candidates(
        [structure(single_study), structure(single_study_alias), structure(replicated)],
        max_candidates=3,
    )
    reverse = _canonicalize_structure_candidates(
        [structure(replicated), structure(single_study_alias), structure(single_study)],
        max_candidates=3,
    )

    def catalog_semantics(candidates: list[StructureCandidate]) -> dict[tuple[str, str], str]:
        return {
            (item.program_fingerprint, item.evaluation_basis_fingerprint): item.candidate.metadata[
                "evidence_depth"
            ]
            for item in candidates
        }

    assert len(forward) == len(reverse) == 2
    assert (
        catalog_semantics(forward)
        == catalog_semantics(reverse)
        == {
            (
                policy_program_fingerprint(single_study),
                policy_evaluation_basis_fingerprint(single_study),
            ): "single_study",
            (
                policy_program_fingerprint(replicated),
                policy_evaluation_basis_fingerprint(replicated),
            ): "replicated",
        }
    )
    assert all(item.equivalent_candidate_ids for item in [forward[0], reverse[1]])


def test_build_parameter_search_spec_extracts_bounds_and_paths() -> None:
    coordinator = HierarchicalSearchCoordinator(
        config=HierarchicalSearchConfig(
            enable_hybrid_seeds=False,
            require_explicit_parameter_bounds=False,
            allow_legacy_shadow_inferred_bounds=True,
        )
    )
    spec = coordinator.build_parameter_search_spec(_candidate())

    assert "tax_rate" in spec.parameter_paths
    assert any(
        bound.name == "tax_rate" and bound.lower == 0.05 and bound.upper == 0.2
        for bound in spec.search_space.bounds
    )
    assert any(bound.name.startswith("schedule::") for bound in spec.search_space.bounds)


def test_explicit_schedule_search_reuses_referenced_parameter_bounds() -> None:
    coordinator = HierarchicalSearchCoordinator(
        config=HierarchicalSearchConfig(
            enable_hybrid_seeds=False,
            require_explicit_parameter_bounds=True,
        )
    )

    spec = coordinator.build_parameter_search_spec(_candidate())

    assert any(
        bound.name == "schedule::schedule_tax_rate" and bound.lower == 0.05 and bound.upper == 0.2
        for bound in spec.search_space.bounds
    )


@pytest.mark.parametrize("exemplar", [1, CountValue(value=1), DurationValue(value=1, unit="day")])
def test_declared_parameter_codec_rejects_fractional_or_boolean_counts(exemplar) -> None:
    codec = PolicyParameterCodec({"step": "slot"}, {"step": exemplar})
    for invalid in (1.5, True, Decimal("1.00000000000000000001")):
        with pytest.raises(ValueError, match="policy_search_integer_required"):
            codec.decode({"step": invalid}, template={"slot": exemplar})
    changed = codec.decode({"step": 2.0}, template={"slot": exemplar})["slot"]
    assert type(changed) is type(exemplar)
    assert (changed if type(changed) is int else changed.value) == 2
    if isinstance(changed, DurationValue):
        assert type(changed.value) is int and changed.unit == "day"


def test_declared_parameter_codec_preserves_continuous_choices_and_units() -> None:
    money = MoneyValue(amount=Decimal("1"), currency="EUR", nominal_year=2025)
    rate = RateValue(value=Decimal("1"), base="percent")
    codec = PolicyParameterCodec(
        {"amount": "amount", "rate": "rate"}, {"amount": money, "rate": rate}
    )
    template = {"amount": money, "rate": rate}
    for value in (1, 1.5, 2):
        changed = codec.decode({"amount": value, "rate": 0.29}, template=template)
        assert changed["amount"] == MoneyValue(
            amount=Decimal(str(value)), currency="EUR", nominal_year=2025
        )
        assert changed["rate"] == RateValue(value=Decimal("29"), base="percent")
        assert codec.encode(changed) == {"amount": value, "rate": 0.29}
    assert template["amount"].amount == 1 and template["rate"].value == 1
    with pytest.raises(ValueError, match="rate out of range"):
        codec.decode({"rate": 1.1}, template=template)
    with pytest.raises(ValueError, match="policy_search_decimal_precision_loss"):
        codec.encode(
            {
                **template,
                "amount": MoneyValue(
                    amount=Decimal("9007199254740993.01"), currency="EUR", nominal_year=2025
                ),
            }
        )


@pytest.mark.parametrize(
    ("exemplar", "other"),
    [
        (DurationValue(value=1, unit="day"), {"value": 1, "unit": "month"}),
        (DurationValue(value=1, unit="day"), {"value": True, "unit": "day"}),
        (CountValue(value=1, label="people"), {"value": 1, "label": "households"}),
        (MoneyValue(amount=1, currency="EUR"), {"amount": "1", "currency": "USD"}),
        (
            MoneyValue(amount=1, currency="EUR", nominal_year=2025),
            {"amount": "1", "currency": "EUR"},
        ),
        (CountValue(value=1), None),
    ],
)
def test_declared_parameter_codec_refuses_anonymous_or_relabelled_units(exemplar, other) -> None:
    codec = PolicyParameterCodec({"quantity": "slot"}, {"quantity": exemplar})
    with pytest.raises(ValueError, match="policy_search_quantity_"):
        codec.encode({"slot": other})
    with pytest.raises(ValueError, match="policy_search_numeric_value_required"):
        codec.decode({"quantity": "unmeasured"}, template={"slot": exemplar})


def test_numeric_search_does_not_replace_a_boolean_switch_with_a_fraction() -> None:
    codec = PolicyParameterCodec({"enabled": "enabled"}, {"enabled": True})
    with pytest.raises(ValueError, match="policy_search_boolean_requires_categorical"):
        codec.decode({"enabled": 1.5}, template={"enabled": True})
    with pytest.raises(ValueError, match="policy_search_boolean_requires_categorical"):
        codec.encode({"enabled": True})

    trinity = _integer_parameter_candidate(0, 1, False).trinity_bundle
    policy = trinity.policy_spec
    parameter = policy.parameters[0].model_copy(update={"default_value": False})
    action = policy.interventions[0].model_copy(update={"params": {"count": False}})
    candidate = PolicyCandidateSchema.from_trinity_bundle(
        trinity.model_copy(
            update={
                "policy_spec": policy.model_copy(
                    update={
                        "parameters": [parameter],
                        "interventions": [action, *policy.interventions[1:]],
                    }
                )
            }
        )
    )
    with pytest.raises(ValueError, match="policy_search_boolean_requires_categorical"):
        HierarchicalSearchCoordinator().build_parameter_search_spec(candidate)


def test_declared_parameter_codec_duration_search_has_discrete_steps() -> None:
    trinity = _integer_parameter_candidate(1, 3, False).trinity_bundle
    policy = trinity.policy_spec
    duration = DurationValue(value=1, unit="day")
    parameter = policy.parameters[0].model_copy(update={"default_value": duration})
    action = policy.interventions[0].model_copy(update={"params": {"count": duration}})
    candidate = PolicyCandidateSchema.from_trinity_bundle(
        trinity.model_copy(
            update={
                "policy_spec": policy.model_copy(
                    update={
                        "parameters": [parameter],
                        "interventions": [action, *policy.interventions[1:]],
                    }
                )
            }
        )
    )
    spec = HierarchicalSearchCoordinator().build_parameter_search_spec(candidate)
    assert len(spec.search_space.bounds) == 2
    assert all(bound.dtype.name == "INTEGER" for bound in spec.search_space.bounds)


def _integer_parameter_candidate(
    lower: int, upper: int, typed_count: bool
) -> PolicyCandidateSchema:
    default = CountValue(value=lower, label="eligible units") if typed_count else lower
    trinity = _candidate().trinity_bundle
    policy = trinity.policy_spec
    parameter = policy.parameters[0].model_copy(
        update={
            "param_id": "eligibility_count",
            "param_path": "count",
            "default_value": default,
            "min_value": lower,
            "max_value": upper,
        }
    )
    intervention = policy.interventions[0].model_copy(update={"params": {"count": default}})
    policy = policy.model_copy(
        update={
            "parameters": [parameter],
            "interventions": [intervention, *policy.interventions[1:]],
        }
    )
    return PolicyCandidateSchema.from_trinity_bundle(
        trinity.model_copy(update={"policy_spec": policy})
    )


@pytest.mark.parametrize("typed_count", [False, True], ids=["integer", "count"])
def test_integer_parameter_proposals_survive_codec_and_wire(typed_count: bool) -> None:
    lower, upper = 2**53 - 4, 2**53 - 1
    candidate = _integer_parameter_candidate(lower, upper, typed_count)
    coordinator = HierarchicalSearchCoordinator(
        config=HierarchicalSearchConfig(enable_hybrid_seeds=False)
    )
    spec = coordinator.build_parameter_search_spec(candidate)
    codec = PolicyParameterCodec(spec.parameter_paths, spec.template_values)
    adapter = StrategyAdapter(
        RandomSearchStrategy(spec.search_space, seed=1),
        spec.search_space,
        codec=codec,
        canonical_template=candidate,
    )
    context = {"candidate_template": candidate.as_search_payload()}

    evaluated = []
    for _ in range(2):
        proposal = adapter.generate_proposal([], None, context)
        reopened = CandidateProposal.model_validate_json(proposal.model_dump_json())
        evaluated.append(materialize_candidate_proposal(reopened))

    # Python RNG seed 1 and a three-unit span choose the offsets (0, 3), (2, 1).
    first, second = evaluated
    assert codec.encode(first) == {"eligibility_count": lower, "schedule::param_schedule_1": upper}
    assert codec.encode(second) == {
        "eligibility_count": lower + 2,
        "schedule::param_schedule_1": lower + 1,
    }
    assert first["candidate_hash"] != second["candidate_hash"]
    assert codec.encode(context["candidate_template"]) == {
        "eligibility_count": lower,
        "schedule::param_schedule_1": lower,
    }
    if typed_count:
        assert first["trinity_bundle"]["policy_spec"]["interventions"][0]["params"]["count"] == {
            "value": lower,
            "label": "eligible units",
        }
        assert second["parameter_schedule"][0]["scheduled_value"] == {
            "value": lower + 1,
            "label": "eligible units",
        }

    # The local codec preserves the integers. The proposal wire separately
    # enforces its safe JSON range at the coordinator's preflight.
    exact_local = {
        "eligibility_count": 2**53 + 1,
        "schedule::param_schedule_1": 2**53 + 3,
    }
    assert codec.encode(codec.decode(exact_local, template=context["candidate_template"])) == (
        exact_local
    )


@pytest.mark.parametrize("typed_count", [False, True], ids=["integer", "count"])
def test_policy_search_refuses_unsafe_integer_bounds_before_evaluation(typed_count: bool) -> None:
    candidate = _integer_parameter_candidate(2**53 + 1, 2**53 + 4, typed_count)
    coordinator = HierarchicalSearchCoordinator(
        config=HierarchicalSearchConfig(enable_hybrid_seeds=False)
    )
    structure = StructureCandidate(
        structure_id=candidate.candidate_id,
        candidate=candidate,
        candidate_hash=candidate.candidate_hash(),
        policy_family="test_policy",
        source="test",
    )
    with pytest.raises(
        ValueError,
        match="policy_search_integer_bounds_outside_safe_json_range:eligibility_count",
    ):
        coordinator.run_parameter_search(
            structure,
            loop_id="unsafe_integer_space",
            stage_a_evaluator=lambda *_: pytest.fail("unsafe axis reached Stage A"),
            stage_b_evaluator=lambda *_: pytest.fail("unsafe axis reached Stage B"),
        )


def test_phase2_bounds_distinguish_adjacent_large_integers() -> None:
    lower, upper = 2**53 + 1, 2**53 + 4
    accepted = derive_phase2_parameter_bounds(
        workspace_id="ws-exact-integer",
        invocation_id="invoke-exact-integer",
        default=lower,
        lower=lower,
        upper=upper,
    )
    assert accepted.blocker is None
    assert accepted.frontier_payload["bounds"] == {"lower": lower, "upper": upper}
    assert accepted.applicability.checked_preconditions[0]["lower_observed"] == lower

    reversed_bounds = derive_phase2_parameter_bounds(
        workspace_id="ws-exact-integer",
        invocation_id="invoke-reversed-integer",
        default=lower,
        lower=lower,
        upper=lower - 1,
    )
    assert reversed_bounds.blocker is not None
    assert reversed_bounds.applicability.failed_preconditions[0]["reason"] == (
        "lower_bound_exceeds_upper_bound"
    )


def test_phase2_parameter_search_blocks_missing_explicit_bounds() -> None:
    candidate = _candidate()
    parameter = candidate.trinity_bundle.policy_spec.parameters[0].model_copy(
        update={"min_value": None, "max_value": None}
    )
    policy_spec = candidate.trinity_bundle.policy_spec.model_copy(
        update={"parameters": [parameter]}
    )
    candidate = candidate.model_copy(
        update={
            "trinity_bundle": candidate.trinity_bundle.model_copy(
                update={"policy_spec": policy_spec}
            ),
            "parameter_schedule": [],
        }
    )
    coordinator = HierarchicalSearchCoordinator(
        config=HierarchicalSearchConfig(
            enable_hybrid_seeds=False,
            require_explicit_parameter_bounds=True,
        )
    )

    with pytest.raises(ValueError, match="no default zero may be used"):
        coordinator.build_parameter_search_spec(candidate)


def test_default_parameter_search_blocks_missing_bounds_instead_of_inference() -> None:
    candidate = _candidate()
    parameter = candidate.trinity_bundle.policy_spec.parameters[0].model_copy(
        update={"min_value": None, "max_value": None}
    )
    policy_spec = candidate.trinity_bundle.policy_spec.model_copy(
        update={"parameters": [parameter]}
    )
    candidate = candidate.model_copy(
        update={
            "trinity_bundle": candidate.trinity_bundle.model_copy(
                update={"policy_spec": policy_spec}
            ),
            "parameter_schedule": [],
        }
    )
    coordinator = HierarchicalSearchCoordinator(
        config=HierarchicalSearchConfig(enable_hybrid_seeds=False)
    )

    with pytest.raises(ValueError, match="no default zero may be used"):
        coordinator.build_parameter_search_spec(candidate)


def test_legacy_inferred_bounds_require_explicit_shadow_opt_in() -> None:
    coordinator = HierarchicalSearchCoordinator(
        config=HierarchicalSearchConfig(
            enable_hybrid_seeds=False,
            require_explicit_parameter_bounds=False,
        )
    )

    with pytest.raises(ValueError, match="legacy-shadow/candidate-only"):
        coordinator.build_parameter_search_spec(_candidate())


def test_build_optimizer_objective_spec_derives_multi_objective_surface() -> None:
    candidate = _candidate()
    coordinator = HierarchicalSearchCoordinator(
        config=HierarchicalSearchConfig(enable_hybrid_seeds=False)
    )

    spec = coordinator.build_optimizer_objective_spec(candidate)
    template = ObjectiveStack().evaluate(PolicyEvaluationBundle(candidate=candidate))
    expected_names = list(
        dict.fromkeys(
            [
                *template.primary.keys(),
                *template.secondary.keys(),
                *template.penalties.keys(),
            ]
        )
    )

    assert spec.objective_names == expected_names
    assert len(spec.constraint_extractors) == len(template.hard_constraints)
    assert set(spec.frontier_projection_names) == set(
        template.frontier_objectives("global_feasible")
    )


def test_parameter_search_persists_identity_bound_candidates_without_source_promotion(
    tmp_path,
) -> None:
    candidate = _candidate()
    registry = ParetoRegistry(tmp_path / "registry")
    coordinator = HierarchicalSearchCoordinator(
        pareto_registry=registry,
        config=HierarchicalSearchConfig(
            enable_hybrid_seeds=False,
            max_parameter_iterations=3,
            require_explicit_parameter_bounds=False,
            allow_legacy_shadow_inferred_bounds=True,
        ),
    )
    structure = coordinator.generate_structure_candidates(candidate)[0]

    result = coordinator.run_parameter_search(
        structure,
        loop_id="loop_search",
        stage_b_evaluator=lambda candidate_payload, context: {
            "simulation_results": {
                "gdp_change": float(
                    candidate_payload["trinity_bundle"]["policy_spec"]["interventions"][0][
                        "params"
                    ]["rate"]
                )
            },
            "policy_evaluation": _evaluation_vector(
                _typed_policy_candidate(candidate_payload)
            ).model_dump(mode="json"),
        },
    )

    snapshot = registry.get_snapshot("loop_search")
    assert result.iterations_completed >= 1
    assert snapshot.entries
    assert snapshot.frontiers["global_feasible"] == []
    assert all(
        entry.evaluation.metadata["candidate_hash"] == entry.candidate_hash
        and policy_candidate_hash(entry.candidate_proposal) == entry.candidate_hash
        for entry in snapshot.entries.values()
    )


def test_parameter_search_uses_transfer_warm_start_without_mixing_seed_only_entries(
    tmp_path,
) -> None:
    candidate = _candidate().model_copy(update={"candidate_id": "seed_candidate"})
    seed_only_candidate = _candidate().model_copy(update={"candidate_id": "seed_only_candidate"})
    registry = ParetoRegistry(tmp_path / "registry")
    seed_payload = candidate.model_dump(mode="json", exclude_none=True)
    source_context = TransferContext(
        task_family="policy",
        domain="fiscal",
        run_id="loop_source",
        tenant_hash="tenant-a",
    )
    registry.update(
        "loop_source",
        candidate_hash=policy_candidate_hash(seed_payload),
        evaluation=_eligible_source_evaluation_vector(candidate),
        candidate_id=candidate.candidate_id,
        policy_family="core_family",
        seed_payload=seed_payload,
        transfer_context=source_context,
    )
    seed_only_payload = seed_only_candidate.model_dump(mode="json", exclude_none=True)
    registry.update(
        "loop_source",
        candidate_hash=policy_candidate_hash(seed_only_payload),
        evaluation=_candidate_identity_evaluation_vector(seed_only_candidate),
        candidate_id=seed_only_candidate.candidate_id,
        policy_family="core_family",
        seed_payload=seed_only_payload,
        seed_only=True,
        transfer_context=source_context,
    )
    coordinator = HierarchicalSearchCoordinator(
        pareto_registry=registry,
        config=HierarchicalSearchConfig(
            enable_hybrid_seeds=False,
            max_parameter_iterations=2,
            require_explicit_parameter_bounds=False,
            allow_legacy_shadow_inferred_bounds=True,
        ),
    )
    structure = coordinator.generate_structure_candidates(candidate)[0]
    target_context = resolve_transfer_context(
        candidate=structure.candidate,
        context={"domain": "labor", "tenant_hash": "tenant-a"},
        run_id="loop_target",
    )
    source_bundle = registry.get_seed_bundle(target_context)
    assert [entry.candidate_id for entry in source_bundle.entries] == ["seed_candidate"]
    assert source_bundle.entries[0].seed_only is True

    result = coordinator.run_parameter_search(
        structure,
        loop_id="loop_target",
        initial_context={"domain": "labor", "tenant_hash": "tenant-a"},
        stage_b_evaluator=lambda candidate_payload, context: {
            "simulation_results": {"gdp_change": 0.1},
            "policy_evaluation": _evaluation_vector(
                _typed_policy_candidate(candidate_payload)
            ).model_dump(mode="json"),
        },
    )

    snapshot = registry.get_snapshot("loop_target", transfer_context=target_context)
    assert result.telemetry["frontier_seed_count"] == 1
    assert result.telemetry["cross_domain_seed_count"] >= 1
    assert snapshot.entries
    assert snapshot.frontiers["global_feasible"] == []
    assert all(entry.seed_only is False for entry in snapshot.entries.values())
    warm_start_records = [entry for entry in result.history if entry.iteration < 0]
    assert [entry.candidate["candidate_id"] for entry in warm_start_records] == ["seed_candidate"]
    assert warm_start_records[0].score_status.value == "not_established"
    assert warm_start_records[0].objective_value is None
    assert warm_start_records[0].is_promising is False


def test_parameter_search_transfer_excludes_seed_only_source_entries(tmp_path) -> None:
    candidate = _candidate().model_copy(update={"candidate_id": "seed_only_candidate"})
    seed_payload = candidate.model_dump(mode="json", exclude_none=True)
    source_context = TransferContext(
        task_family="policy",
        domain="fiscal",
        run_id="loop_seed_only",
        tenant_hash="tenant-a",
    )
    registry = ParetoRegistry(tmp_path / "registry")
    registry.update(
        "loop_seed_only",
        candidate_hash=policy_candidate_hash(seed_payload),
        evaluation=_candidate_identity_evaluation_vector(candidate),
        candidate_id=candidate.candidate_id,
        policy_family="core_family",
        seed_payload=seed_payload,
        seed_only=True,
        transfer_context=source_context,
    )
    target_context = resolve_transfer_context(
        candidate=candidate,
        context={"domain": "labor", "tenant_hash": "tenant-a"},
        run_id="loop_target",
    )

    bundle = registry.get_seed_bundle(target_context)

    assert bundle.entries == []


def test_parameter_search_does_not_promote_infeasible_candidates_to_feasible_frontier(
    tmp_path,
) -> None:
    candidate = _candidate()
    registry = ParetoRegistry(tmp_path / "registry")
    coordinator = HierarchicalSearchCoordinator(
        pareto_registry=registry,
        config=HierarchicalSearchConfig(
            enable_hybrid_seeds=False,
            max_parameter_iterations=2,
            require_explicit_parameter_bounds=False,
            allow_legacy_shadow_inferred_bounds=True,
        ),
    )
    structure = coordinator.generate_structure_candidates(candidate)[0]

    result = coordinator.run_parameter_search(
        structure,
        loop_id="loop_infeasible",
        stage_b_evaluator=lambda candidate_payload, context: {
            "simulation_results": {"gdp_change": 0.1},
            "policy_evaluation": _evaluation_vector(_typed_policy_candidate(candidate_payload))
            .model_copy(update={"feasible": False, "blocking_reasons": ["budget_cap"]})
            .model_dump(mode="json"),
        },
    )

    snapshot = registry.get_snapshot("loop_infeasible")
    assert result.iterations_completed >= 1
    assert snapshot.entries
    assert snapshot.frontiers["global_feasible"] == []
    assert all(entry.evaluation.feasible is False for entry in snapshot.entries.values())


@pytest.mark.parametrize("gateway_available", [True, False], ids=["available", "absent"])
def test_generate_structure_candidates_marks_hybrid_seeds_as_deterministic(
    monkeypatch,
    gateway_available: bool,
) -> None:
    class GatewayCallSpy:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        def generate(self, **kwargs: object) -> None:
            self.calls.append(kwargs)
            raise AssertionError("deterministic hybrid seed generation must not call the gateway")

    client = GatewayCallSpy()
    candidate = _candidate()
    coordinator = HierarchicalSearchCoordinator(
        config=HierarchicalSearchConfig(enable_hybrid_seeds=True, max_hybrid_seeds=2),
    )
    monkeypatch.setattr(
        "polisyos.scientist.policy_design.search.create_traced_gateway_client",
        lambda **kwargs: client if gateway_available else None,
    )

    structures = coordinator.generate_structure_candidates(candidate)
    hybrid = [item for item in structures if item.source == "hybrid_seed_deterministic"]

    assert len(hybrid) == 2
    assert len({item.candidate_hash for item in hybrid}) == len(hybrid)
    assert all(item.metadata["hybrid_gateway_available"] is gateway_available for item in hybrid)
    assert {item.candidate.metadata["hybrid_seed_type"] for item in hybrid} == {
        "transport_surface",
        "evidence_surface",
    }
    assert all(
        item.candidate.transport_assumptions
        for item in hybrid
        if item.candidate.metadata["hybrid_seed_type"] == "transport_surface"
    )
    assert all(
        item.candidate.evidence_assumptions
        for item in hybrid
        if item.candidate.metadata["hybrid_seed_type"] == "evidence_surface"
    )
    assert client.calls == []


def test_narrative_search_does_not_mutate_readiness_or_frontier(tmp_path) -> None:
    candidate = _candidate()
    registry = ParetoRegistry(tmp_path / "registry")
    coordinator = HierarchicalSearchCoordinator(
        pareto_registry=registry,
        config=HierarchicalSearchConfig(enable_hybrid_seeds=False),
    )
    readiness = DecisionReadinessContract(
        readiness_level=DecisionReadiness.RECOMMENDATION_READY,
        required_judges_passed=["structural"],
        required_uncertainty_bounds={},
        mandatory_human_gate=False,
        assumptions_must_be_surfaced=["Elasticity remains stable in the policy horizon."],
        expiry_conditions=["freshness_violation"],
        evidence_depth_required="replicated",
    )
    bundle = TranslatorInputBundle(
        dossier=ChampionPolicyDossier(
            candidate_id=candidate.candidate_id,
            candidate_hash=candidate.candidate_hash(),
            readiness_level=DecisionReadiness.RECOMMENDATION_READY.value,
            executive_summary="Candidate candidate_policy is assessed at recommendation_ready.",
            objective_summary={"policy_value": 1.0},
            constraint_summary=[
                ConstraintSatisfactionEntry(
                    constraint_name="policy_budget_constraint",
                    status="near_binding",
                )
            ],
            subgroup_harms=[],
            surfaced_assumptions=readiness.assumptions_must_be_surfaced,
            uncertainty_summary={"statistical": 0.2},
            transport_summary={},
            governance_summary={},
            stress_summary={},
        ),
        readiness_contract=readiness,
        constraint_report=ConstraintSatisfactionReport(
            candidate_id=candidate.candidate_id,
            feasible=True,
            constraints=[
                ConstraintSatisfactionEntry(
                    constraint_name="policy_budget_constraint",
                    status="near_binding",
                )
            ],
        ),
        subgroup_report=SubgroupImpactReport(candidate_id=candidate.candidate_id),
        uncertainty_report=UncertaintyReport(
            candidate_id=candidate.candidate_id,
            readiness_level=DecisionReadiness.RECOMMENDATION_READY.value,
            uncertainties={"statistical": 0.2},
            binding_types=[],
        ),
    )

    before = registry.get_snapshot("loop_narrative")
    variants = coordinator.run_narrative_search([(candidate.candidate_hash(), bundle)])
    after = registry.get_snapshot("loop_narrative")

    assert variants
    assert bundle.readiness_contract.readiness_level == DecisionReadiness.RECOMMENDATION_READY
    assert before.entries == after.entries
