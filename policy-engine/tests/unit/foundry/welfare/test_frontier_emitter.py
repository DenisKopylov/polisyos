from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

# ruff: noqa: S101
import pytest

from polisyos.core.artifacts import input_ref_from_artifact_ref
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.foundry.welfare.frontier_emitter import (
    AlternativeOutcome,
    ObjectiveSpec,
    UnselectedWelfareFrontierEmission,
    UnselectedWelfareFrontierSurface,
    WelfareFrontierEmission,
    WelfareFrontierError,
    assert_welfare_publication_not_scalar_only,
    build_welfare_frontier_surface,
    emit_welfare_frontier,
    load_unselected_welfare_frontier,
    load_welfare_frontier_emission,
    persist_welfare_frontier_emission,
)
from polisyos.foundry.welfare.social_weight_provenance import (
    AffectedGroupWeight,
    SocialWeightMandate,
    SocialWeightProvenance,
    ValueChoiceActor,
    load_social_weight_provenance,
    persist_social_weight_provenance,
)

if TYPE_CHECKING:
    from pathlib import Path


def _objectives() -> tuple[ObjectiveSpec, ...]:
    return (
        ObjectiveSpec(objective_id="employment", label="Employment gain", direction="maximize"),
        ObjectiveSpec(objective_id="fiscal_cost", label="Fiscal cost", direction="minimize"),
        ObjectiveSpec(
            objective_id="low_income_gain",
            label="Low-income welfare gain",
            direction="maximize",
        ),
    )


def _outcomes() -> tuple[AlternativeOutcome, ...]:
    return (
        AlternativeOutcome(
            alternative_id="targeted_credit",
            label="Targeted credit support",
            objective_values={
                "employment": 10.0,
                "fiscal_cost": 20.0,
                "low_income_gain": 8.0,
            },
            claim_refs=("claim:welfare:1",),
            welfare_bound_refs=("cas://welfare-bound/targeted-credit",),
            social_weight_ref="swr://policy.welfare/test@1.0.0#abc",
        ),
        AlternativeOutcome(
            alternative_id="broad_subsidy",
            label="Broad subsidy",
            objective_values={
                "employment": 12.0,
                "fiscal_cost": 25.0,
                "low_income_gain": 7.0,
            },
            claim_refs=("claim:welfare:1",),
            welfare_bound_refs=("cas://welfare-bound/broad-subsidy",),
            social_weight_ref="swr://policy.welfare/test@1.0.0#abc",
        ),
        AlternativeOutcome(
            alternative_id="cash_transfer",
            label="Cash transfer",
            objective_values={
                "employment": 8.0,
                "fiscal_cost": 15.0,
                "low_income_gain": 9.0,
            },
            claim_refs=("claim:welfare:1",),
            welfare_bound_refs=("cas://welfare-bound/cash-transfer",),
            social_weight_ref="swr://policy.welfare/test@1.0.0#abc",
        ),
        AlternativeOutcome(
            alternative_id="untargeted_credit",
            label="Untargeted credit",
            objective_values={
                "employment": 9.0,
                "fiscal_cost": 22.0,
                "low_income_gain": 6.0,
            },
            claim_refs=("claim:welfare:1",),
            welfare_bound_refs=("cas://welfare-bound/untargeted-credit",),
            social_weight_ref="swr://policy.welfare/test@1.0.0#abc",
        ),
    )


def _provenance() -> SocialWeightProvenance:
    return SocialWeightProvenance(
        provenance_id="swp-public-budget-2026",
        social_weight_ref="swr://policy.welfare/test@1.0.0#abc",
        source_class="governance_decision",
        chosen_by=(
            ValueChoiceActor(
                actor_id="agency:treasury",
                actor_role="public_authority",
                display_name="Treasury policy board",
            ),
        ),
        mandate=SocialWeightMandate(
            mandate_ref="mandate://budget-act/2026/section-4",
            mandate_type="statutory",
            authority_scope="distributional welfare weights for this budget cycle",
            expires_at=datetime(2027, 5, 24, tzinfo=UTC),
        ),
        chosen_at=datetime(2026, 5, 24, tzinfo=UTC),
        valid_from=datetime(2026, 5, 24, tzinfo=UTC),
        valid_until=datetime(2027, 5, 24, tzinfo=UTC),
        affected_groups=(
            AffectedGroupWeight(group_id="low_income", weight=2.0),
            AffectedGroupWeight(group_id="fixed_income", weight=1.4),
        ),
        dissent=(
            {
                "dissent_id": "dissent:small-business-panel",
                "summary": "SME panel preferred broad subsidy despite weaker low-income gains.",
                "affected_group_ids": ("small_business",),
            },
        ),
        review_status="approved",
        review_refs=("review://welfare-weights/2026-05-24",),
        sponsor_disclosure_status="none_disclosed",
        claim_refs=("claim:welfare:1",),
    )


def test_emit_frontier_separates_pareto_facts_from_value_choice() -> None:
    emission = emit_welfare_frontier(
        claim_refs=("claim:welfare:1",),
        objectives=_objectives(),
        outcomes=_outcomes(),
        social_weight_provenance=_provenance(),
        selected_alternative_id="targeted_credit",
        generated_at=datetime(2026, 5, 24, tzinfo=UTC),
    )

    assert emission.frontier.frontier_alternative_ids == (
        "targeted_credit",
        "broad_subsidy",
        "cash_transfer",
    )
    assert emission.frontier.dominated_alternative_ids == ("untargeted_credit",)
    assert emission.frontier.dominance["untargeted_credit"].dominated_by == ("targeted_credit",)
    assert emission.frontier.authoritative_for == ("pareto_frontier_fact",)
    assert "value_choice_authority" in emission.frontier.may_not_use_for

    assert emission.value_choice.selected_alternative_id == "targeted_credit"
    assert emission.value_choice.frontier_id == emission.frontier.frontier_id
    assert emission.value_choice.social_weight_provenance_id == "swp-public-budget-2026"
    assert emission.value_choice.authoritative_for == ("value_choice_record",)
    assert "pareto_frontier_fact" in emission.value_choice.may_not_use_for
    assert emission.value_choice.rejected_nondominated_alternative_ids == (
        "broad_subsidy",
        "cash_transfer",
    )

    dumped = emission.model_dump(mode="json")
    assert "scalar_welfare_aggregate" not in dumped
    assert emission.audit_trail.claim_refs == ("claim:welfare:1",)
    assert set(emission.audit_trail.welfare_bound_refs) == {
        "cas://welfare-bound/targeted-credit",
        "cas://welfare-bound/broad-subsidy",
        "cas://welfare-bound/cash-transfer",
        "cas://welfare-bound/untargeted-credit",
    }


def test_public_surface_exposes_frontier_and_blocks_scalar_only_payload() -> None:
    emission = emit_welfare_frontier(
        claim_refs=("claim:welfare:1",),
        objectives=_objectives(),
        outcomes=_outcomes(),
        social_weight_provenance=_provenance(),
        selected_alternative_id="targeted_credit",
    )

    with pytest.raises(WelfareFrontierError, match="scalar_welfare_aggregate_without_frontier"):
        assert_welfare_publication_not_scalar_only({"welfare_score": 0.72})

    surface = build_welfare_frontier_surface(emission, audience="public")
    assert_welfare_publication_not_scalar_only(surface.model_dump(mode="json"))
    assert surface.audience == "public"
    assert surface.authority_role == "projection_only"
    assert surface.frontier.frontier_id == emission.frontier.frontier_id
    assert surface.value_choice.selected_alternative_id == "targeted_credit"
    assert surface.social_weight_provenance.review_status == "approved"
    assert surface.scalar_aggregate is None
    assert "scalar_welfare_authority" in surface.may_not_use_for


def test_emit_frontier_keeps_requested_choice_unselected_without_provenance() -> None:
    emission = emit_welfare_frontier(
        claim_refs=("claim:welfare:1",),
        objectives=_objectives(),
        outcomes=_outcomes(),
        social_weight_provenance=None,
        selected_alternative_id="targeted_credit",
    )

    assert isinstance(emission, UnselectedWelfareFrontierEmission)
    assert emission.decision_status == "review_required"
    assert emission.value_choice_candidate.selected_alternative_id is None
    assert emission.value_choice_candidate.proposed_alternative_id == "targeted_credit"
    assert emission.value_choice_candidate.review_reason_codes == (
        "social_weight_provenance_missing",
    )
    assert "value_choice_authority" in emission.may_not_use_for
    surface = build_welfare_frontier_surface(emission, audience="reviewer")
    assert isinstance(surface, UnselectedWelfareFrontierSurface)
    assert surface.decision_status == "review_required"
    assert surface.value_choice_candidate.selected_alternative_id is None
    assert surface.frontier.frontier_alternative_ids


def test_emit_frontier_rejects_expired_value_choice_mandate() -> None:
    provenance = _provenance().model_copy(
        update={
            "valid_until": datetime(2026, 6, 1, tzinfo=UTC),
            "mandate": _provenance().mandate.model_copy(
                update={"expires_at": datetime(2026, 6, 1, tzinfo=UTC)}
            ),
        }
    )

    emission = emit_welfare_frontier(
        claim_refs=("claim:welfare:1",),
        objectives=_objectives(),
        outcomes=_outcomes(),
        social_weight_provenance=provenance,
        selected_alternative_id="targeted_credit",
        generated_at=datetime(2026, 6, 2, tzinfo=UTC),
    )

    assert isinstance(emission, UnselectedWelfareFrontierEmission)
    assert emission.value_choice_candidate.selected_alternative_id is None
    assert (
        "social_weight_provenance_out_of_scope"
        in emission.value_choice_candidate.review_reason_codes
    )


def test_surface_downgrades_selection_after_mandate_expiry() -> None:
    provenance = _provenance().model_copy(
        update={
            "valid_until": datetime(2026, 6, 1, tzinfo=UTC),
            "mandate": _provenance().mandate.model_copy(
                update={"expires_at": datetime(2026, 6, 1, tzinfo=UTC)}
            ),
        }
    )
    emission = emit_welfare_frontier(
        claim_refs=("claim:welfare:1",),
        objectives=_objectives(),
        outcomes=_outcomes(),
        social_weight_provenance=provenance,
        selected_alternative_id="targeted_credit",
        generated_at=datetime(2026, 5, 24, tzinfo=UTC),
    )

    assert isinstance(emission, WelfareFrontierEmission)
    surface = build_welfare_frontier_surface(
        emission,
        audience="reviewer",
        as_of=datetime(2026, 6, 2, tzinfo=UTC),
    )

    assert isinstance(surface, UnselectedWelfareFrontierSurface)
    assert surface.value_choice_candidate.selected_alternative_id is None
    assert surface.value_choice_candidate.proposed_alternative_id == "targeted_credit"
    assert (
        "social_weight_provenance_out_of_scope"
        in surface.value_choice_candidate.review_reason_codes
    )


def test_emit_frontier_without_selection_preserves_unranked_options() -> None:
    emission = emit_welfare_frontier(
        claim_refs=("claim:welfare:1",),
        objectives=_objectives(),
        outcomes=_outcomes(),
        social_weight_provenance=_provenance(),
        selected_alternative_id=None,
        generated_at=datetime(2026, 5, 24, tzinfo=UTC),
    )

    assert isinstance(emission, UnselectedWelfareFrontierEmission)
    assert emission.value_choice_candidate.selected_alternative_id is None
    assert emission.value_choice_candidate.proposed_alternative_id is None
    assert emission.value_choice_candidate.review_reason_codes == ("selection_not_requested",)
    assert emission.frontier.frontier_alternative_ids == (
        "targeted_credit",
        "broad_subsidy",
        "cash_transfer",
    )


def test_emit_frontier_keeps_pending_value_review_unselected() -> None:
    pending = _provenance().model_copy(update={"review_status": "pending_review"})
    emission = emit_welfare_frontier(
        claim_refs=("claim:welfare:1",),
        objectives=_objectives(),
        outcomes=_outcomes(),
        social_weight_provenance=pending,
        selected_alternative_id="targeted_credit",
        generated_at=datetime(2026, 5, 24, tzinfo=UTC),
    )

    assert isinstance(emission, UnselectedWelfareFrontierEmission)
    assert emission.value_choice_candidate.selected_alternative_id is None
    assert emission.value_choice_candidate.review_reason_codes == ("social_weight_review_required",)


def test_unselected_frontier_has_distinct_versioned_cas_readback(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path)
    emission = emit_welfare_frontier(
        claim_refs=("claim:welfare:1",),
        objectives=_objectives(),
        outcomes=_outcomes(),
        social_weight_provenance=None,
        selected_alternative_id="targeted_credit",
        generated_at=datetime(2026, 5, 24, tzinfo=UTC),
    )

    assert isinstance(emission, UnselectedWelfareFrontierEmission)
    ref = persist_welfare_frontier_emission(store, emission)
    loaded = load_unselected_welfare_frontier(store, ref)

    assert ref.kind == "foundry.unselected_welfare_frontier"
    assert loaded.schema_version == "policyos.foundry.welfare.unselected_frontier.v1"
    assert loaded.decision_status == "review_required"
    assert loaded.value_choice_candidate.selected_alternative_id is None
    assert loaded.frontier.frontier_id == emission.frontier.frontier_id
    with pytest.raises(ValueError):
        WelfareFrontierEmission.model_validate(loaded.model_dump(mode="json"))
    with pytest.raises(ValueError):
        load_welfare_frontier_emission(store, ref)


def test_persisted_emission_round_trips_claim_bound_audit_trail(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path)
    emission = emit_welfare_frontier(
        claim_refs=("claim:welfare:1",),
        objectives=_objectives(),
        outcomes=_outcomes(),
        social_weight_provenance=_provenance(),
        selected_alternative_id="targeted_credit",
        generated_at=datetime(2026, 5, 24, tzinfo=UTC),
    )

    ref = persist_welfare_frontier_emission(store, emission)
    loaded = load_welfare_frontier_emission(store, ref)

    assert ref.kind == "foundry.welfare_frontier_emission"
    assert loaded.frontier.frontier_id == emission.frontier.frontier_id
    assert loaded.audit_trail.claim_refs == ("claim:welfare:1",)
    assert loaded.social_weight_provenance.provenance_id == "swp-public-budget-2026"


@pytest.mark.parametrize(
    ("case", "chosen_at", "valid_from", "valid_until", "mandate_expires_at", "selected"),
    [
        (
            "current",
            datetime(2026, 6, 1, tzinfo=UTC),
            datetime(2026, 6, 1, tzinfo=UTC),
            datetime(2026, 7, 1, tzinfo=UTC),
            datetime(2026, 7, 1, tzinfo=UTC),
            True,
        ),
        (
            "expired",
            datetime(2026, 4, 1, tzinfo=UTC),
            datetime(2026, 4, 1, tzinfo=UTC),
            datetime(2026, 5, 1, tzinfo=UTC),
            datetime(2026, 5, 1, tzinfo=UTC),
            False,
        ),
        (
            "future",
            datetime(2026, 7, 1, tzinfo=UTC),
            datetime(2026, 7, 1, tzinfo=UTC),
            datetime(2026, 8, 1, tzinfo=UTC),
            datetime(2026, 8, 1, tzinfo=UTC),
            False,
        ),
    ],
)
def test_temporal_value_choice_windows_survive_cas_readback(
    tmp_path: Path,
    case: str,
    chosen_at: datetime,
    valid_from: datetime,
    valid_until: datetime,
    mandate_expires_at: datetime,
    selected: bool,
) -> None:
    """Only a current mandate supports selection after CAS round-trip on June 10."""
    evaluation_time = datetime(2026, 6, 10, tzinfo=UTC)
    base = _provenance()
    provenance = base.model_copy(
        update={
            "provenance_id": f"swp-public-budget-{case}",
            "chosen_at": chosen_at,
            "valid_from": valid_from,
            "valid_until": valid_until,
            "mandate": base.mandate.model_copy(update={"expires_at": mandate_expires_at}),
        }
    )
    store = FileSystemCAS(tmp_path / case)
    provenance_ref = persist_social_weight_provenance(store, provenance)
    loaded_provenance = load_social_weight_provenance(store, provenance_ref)

    assert store.verify(provenance_ref).ok
    assert loaded_provenance == provenance
    emission = emit_welfare_frontier(
        claim_refs=("claim:welfare:1",),
        objectives=_objectives(),
        outcomes=_outcomes(),
        social_weight_provenance=loaded_provenance,
        selected_alternative_id="targeted_credit",
        generated_at=evaluation_time,
    )
    provenance_input = input_ref_from_artifact_ref(
        provenance_ref, role="social_weight_provenance"
    )
    emission_ref = persist_welfare_frontier_emission(
        store,
        emission,
        inputs=[provenance_input],
    )
    assert store.verify(emission_ref).ok
    assert store.get_manifest(emission_ref).inputs == [provenance_input]

    if selected:
        assert isinstance(emission, WelfareFrontierEmission)
        loaded = load_welfare_frontier_emission(store, emission_ref)
        assert loaded.model_dump(mode="json") == emission.model_dump(mode="json")
        assert loaded.value_choice.decision_status == "approved"
        assert loaded.value_choice.selected_alternative_id == "targeted_credit"
        surface = build_welfare_frontier_surface(loaded, audience="public", as_of=evaluation_time)
    else:
        assert isinstance(emission, UnselectedWelfareFrontierEmission)
        loaded = load_unselected_welfare_frontier(store, emission_ref)
        assert loaded.model_dump(mode="json") == emission.model_dump(mode="json")
        assert loaded.value_choice_candidate.selected_alternative_id is None
        assert (
            "social_weight_provenance_out_of_scope"
            in loaded.value_choice_candidate.review_reason_codes
        )
        surface = build_welfare_frontier_surface(loaded, audience="public", as_of=evaluation_time)
        assert isinstance(surface, UnselectedWelfareFrontierSurface)
        assert surface.value_choice_candidate.selected_alternative_id is None
        assert "value_choice_authority" in surface.may_not_use_for

    assert surface.authority_role == "projection_only"
    assert surface.authoritative_for == ()
