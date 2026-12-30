"""Exercise the measured search, finite value sets, and the fresh signed reader."""

from __future__ import annotations

import subprocess
import sys
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from typing import TYPE_CHECKING, Literal

import pytest
from pydantic import ValidationError

from polisyos.core.artifacts import (
    Ed25519Signer,
    FileSystemCAS,
    KeyPair,
    PutOptions,
    SchemaInfo,
    artifact_ref_for_manifest,
)
from polisyos.foundry.welfare import (
    SocialWeightProvenance,
    persist_social_weight_provenance,
)
from polisyos.ir import TimeFrequency
from polisyos.ir.kernel import TimeSemantics
from polisyos.runtime.quality.design_axes import value_choice_provenance as s8
from polisyos.runtime.quality.design_axes.value_comparison import (
    ValueComparisonBasis,
    ValueComparisonScenario,
    build_value_comparison_archive,
    comparison_artifact_selector,
    produce_value_comparison_basis,
    read_value_comparison,
)
from polisyos.scientist.methods.backtesting.windowed_measurement import (
    materialize_windowed_rate,
    read_windowed_rate,
)
from polisyos.scientist.policy_design import materialize_measured_decision, read_measured_decision
from tests._helpers.world_model_record import _build_record
from tests.unit.runtime.quality.test_design_axes_value_choice_provenance import (
    _authorized_schedule_payload,
    _guarded_signature_verifier,
)
from tests.unit.scientist.methods.search.test_measured_decision import (
    _COMPLETIONS,
    _observed,
    build_measured_case,
)

if TYPE_CHECKING:
    from pathlib import Path

    from polisyos.core.artifacts import ArtifactRef
    from polisyos.runtime.quality.design_axes.value_comparison import ValueComparison
    from polisyos.scientist.policy_design import MeasuredDecisionSelection

_CASE = "local_value_tradeoff"
_SCOPE = "scenario:municipal-service:timely-access"
_MANDATE = "local-protected-choice-mandate"
_PRINCIPAL = "local-elected-authorizer"
_CLAIMANT = "local-measurement-owner"
_MEASUREMENT_CONTEXT = "municipal"
_PLANNING_TIME = TimeSemantics(
    frequency=TimeFrequency.MONTH, start_date="2026-11-01", end_date="2026-12-31"
)


def _case(path: Path) -> tuple[FileSystemCAS, ValueComparisonBasis, MeasuredDecisionSelection]:
    store, world, _, _ = _build_record(path / "world")
    _, selection = build_measured_case(
        store, case_id=_CASE, rule_owner="local-service-owner", municipal=True
    )
    selection = selection.model_copy(update={"planning_time": _PLANNING_TIME})
    return (
        store,
        ValueComparisonBasis(
            case_id=_CASE,
            scope_ref=_SCOPE,
            world_model_ref=artifact_ref_for_manifest(store.get_manifest(world.record_ref)),
            measured_decision_ref=materialize_measured_decision(store, selection),
            criterion_ids=("overall", "small"),
            directions=("maximize", "maximize"),
        ),
        selection,
    )


def _signed_json(
    store: FileSystemCAS,
    payload: object,
    *,
    kind: str,
    schema: str,
    key: KeyPair,
    identity: str,
) -> str:
    ref = store.put_json(
        payload,
        PutOptions(
            kind=kind,
            media_type="application/json",
            schema=SchemaInfo(name=kind, version=schema),
        ),
    )
    existing = store.get_signature(ref.artifact_id)
    if existing is None:
        store.sign_artifact(
            ref.artifact_id, Ed25519Signer(key.private_key), signer_identity=identity
        )
    else:
        assert existing.signer_identity == identity
    return str(ref.artifact_id)


class _IndependentSigners:
    def __init__(self, store: FileSystemCAS, basis_ref: ArtifactRef, now: datetime) -> None:
        self.store = store
        self.authorizer_key = KeyPair.generate()
        self.claimant_key = KeyPair.generate()
        self.trust = s8.NormativeAuthorityTrust(
            epoch="local-value-test-trust",
            principals=(
                s8.NormativeAuthorityPrincipal(
                    identity=_PRINCIPAL,
                    public_key_pem=self.authorizer_key.public_pem().decode(),
                    decision_roles=("principal",),
                    authority_purposes=("value_schedule_for_ranking",),
                    case_ids=(_CASE,),
                    scope_refs=(_SCOPE,),
                    mandate_refs=(_MANDATE,),
                ),
                s8.NormativeAuthorityPrincipal(
                    identity=_CLAIMANT, public_key_pem=self.claimant_key.public_pem().decode()
                ),
            ),
        )
        archive = build_value_comparison_archive(
            store,
            owner=self.owner(store),
            basis_ref=basis_ref,
            case_id=_CASE,
            scope_ref=_SCOPE,
            evaluated_at=now,
        )
        self.archive_ref = _signed_json(
            store,
            archive.model_dump(mode="json"),
            kind=s8.NORMATIVE_FRONTIER_KIND,
            schema=s8.LAYER2_S8_VALUE_CHOICE_SCHEMA_VERSION,
            key=self.claimant_key,
            identity=_CLAIMANT,
        )

    def owner(self, store: FileSystemCAS) -> s8.NormativeValueScheduleOwner:
        return s8.NormativeValueScheduleOwner(
            store=store, trust=self.trust, signature_verifier=_guarded_signature_verifier(store)
        )

    def permit(
        self,
        *,
        effective: datetime,
        expires: datetime,
        first: float,
        second: float,
        selection: str,
        mandate: str = _MANDATE,
        status: Literal["authorized", "contested"] = "authorized",
    ) -> str:
        preference_ref = persist_social_weight_provenance(
            self.store,
            SocialWeightProvenance.model_validate(
                {
                    "provenance_id": f"local-choice:{first}:{effective.isoformat()}",
                    "social_weight_ref": f"local:weights:{first}:{second}",
                    "source_class": "governance_decision",
                    "chosen_by": [{"actor_id": _PRINCIPAL, "actor_role": "elected_body"}],
                    "mandate": {
                        "mandate_ref": mandate,
                        "mandate_type": "internal_governance",
                        "authority_scope": _SCOPE,
                        "jurisdiction": "UA-30",
                        "expires_at": expires,
                    },
                    "chosen_at": effective,
                    "valid_from": effective,
                    "valid_until": expires,
                    "affected_groups": [
                        {"group_id": f"local:{_MEASUREMENT_CONTEXT}:overall", "weight": first},
                        {"group_id": f"local:{_MEASUREMENT_CONTEXT}:small", "weight": second},
                    ],
                    "dissent": [
                        {"dissent_id": "local:objection", "summary": "Preserve access coverage."}
                    ],
                    "review_status": "approved",
                    "review_refs": ["local:independent-weight-review"],
                    "sponsor_disclosure_status": "none_disclosed",
                    "claim_refs": ["local:measured-rate"],
                }
            ),
        )
        schedule = s8.build_authorized_value_schedule(
            **_authorized_schedule_payload(
                schedule_id=f"local-schedule:{effective.date()}:{first}",
                case_id=_CASE,
                mandate_record_ref=mandate,
                principal_refs=[_PRINCIPAL],
                effective_at=effective,
                social_weight_provenance_refs=[
                    comparison_artifact_selector(
                        artifact_ref_for_manifest(self.store.get_manifest(preference_ref))
                    )
                ],
            )
        )
        schedule_ref = _signed_json(
            self.store,
            schedule.model_dump(mode="json"),
            kind=s8.NORMATIVE_SCHEDULE_KIND,
            schema=s8.LAYER2_S8_VALUE_CHOICE_SCHEMA_VERSION,
            key=self.claimant_key,
            identity=_CLAIMANT,
        )
        authorization = s8.NormativeAuthorizationRecord(
            authorizer_identity=_PRINCIPAL,
            authority_purpose="value_schedule_for_ranking",
            case_id=_CASE,
            scope_ref=_SCOPE,
            mandate_ref=mandate,
            decision_class_id="value_authorization",
            decision_role="principal",
            source_schedule_ref=schedule_ref,
            frontier_ref=self.archive_ref,
            selected_alternative_id=selection,
            status=status,
            effective_at=effective,
            expires_at=expires,
            rule_version_ref=s8.LAYER2_S8_VALUE_CHOICE_RULE_VERSION,
        )
        return _signed_json(
            self.store,
            authorization.model_dump(mode="json"),
            kind=s8.NORMATIVE_AUTHORIZATION_KIND,
            schema=s8.NORMATIVE_AUTHORIZATION_SCHEMA_VERSION,
            key=self.authorizer_key,
            identity=_PRINCIPAL,
        )


def _oracle() -> tuple[set[str], Fraction]:
    cases = {
        "fast": (Fraction(9, 10), Fraction(1, 4)),
        "balanced": (Fraction(8, 10), Fraction(2, 4)),
        "access": (Fraction(7, 10), Fraction(3, 4)),
    }
    feasible = {
        name
        for name, (overall, group) in cases.items()
        if overall >= Fraction(65, 100) and group >= Fraction(2, 4)
    }
    left, right = cases["access"], cases["balanced"]
    advantage_in_small = left[1] - right[1]
    disadvantage_in_overall = right[0] - left[0]
    return feasible, advantage_in_small / (advantage_in_small + disadvantage_in_overall)


def _project_in_new_process(
    tmp_path: Path,
    ref: ArtifactRef,
    trust: s8.NormativeAuthorityTrust,
    authorization_ref: str,
    *,
    scenario_weight: str | None = None,
) -> ValueComparison:
    from polisyos.runtime.quality.design_axes.value_comparison import ValueComparison

    ref_file = tmp_path / "comparison-ref.json"
    ref_file.write_text(ref.model_dump_json())
    trust_file = tmp_path / "comparison-trust.json"
    trust_file.write_text(trust.model_dump_json())
    args = [
        sys.executable,
        "-B",
        "-m",
        "tools.ops_runners.runtime_cli",
        "scientist",
        "compare-policy-values",
        "--cas-root",
        str(tmp_path / "world/cas"),
        "--basis-ref",
        str(ref_file),
        "--trust-config",
        str(trust_file),
        "--case-id",
        _CASE,
        "--scope-ref",
        _SCOPE,
        "--authorization-ref",
        authorization_ref,
    ]
    if scenario_weight is not None:
        args.extend(("--scenario-weight", scenario_weight))
    child = subprocess.run(args, text=True, capture_output=True, check=False)  # noqa: S603
    assert child.returncode == 0, child.stderr
    return ValueComparison.model_validate_json(child.stdout)


def test_signed_revisions_reverse_preference_without_changing_limits(tmp_path: Path) -> None:
    store, request, _ = _case(tmp_path)
    ref = produce_value_comparison_basis(store, basis=request)
    now = datetime.now(UTC)
    signers = _IndependentSigners(store, ref, now)
    previous = signers.permit(
        effective=now - timedelta(days=4),
        expires=now - timedelta(days=2),
        first=0.2,
        second=0.8,
        selection="access",
    )
    current = signers.permit(
        effective=now - timedelta(days=2),
        expires=now + timedelta(days=2),
        first=0.8,
        second=0.2,
        selection="balanced",
    )
    fresh = FileSystemCAS(tmp_path / "world/cas")
    common = {
        "owner": signers.owner(fresh),
        "basis_ref": ref,
        "case_id": _CASE,
        "scope_ref": _SCOPE,
    }
    old = read_value_comparison(
        fresh,
        **common,
        evaluated_at=now - timedelta(days=3),
        authorization_ref=previous,
    )
    new = _project_in_new_process(tmp_path, ref, signers.trust, current)
    feasible, oracle_weight = _oracle()
    assert set(old.admissible_alternative_ids) == set(new.admissible_alternative_ids) == feasible
    assert set(old.frontier_alternative_ids) == set(new.frontier_alternative_ids) == feasible
    assert new.sensitivity[0].upper_difference_switch_weight == pytest.approx(float(oracle_weight))
    assert new.sensitivity[0].lower_difference_switch_weight == pytest.approx(float(oracle_weight))
    assert old.authorization_status == new.authorization_status == "authorized", (
        old.limitations,
        new.limitations,
    )
    assert old.authorized_alternative_id == "access"
    assert new.authorized_alternative_id == "balanced"
    assert old.preference is not None and new.preference is not None
    assert old.preference.schedule_ref != new.preference.schedule_ref
    assert new.preference.provenance.dissent[0].dissent_id == "local:objection"
    assert old.world_model_ref == new.world_model_ref == request.world_model_ref
    assert old.planning_time == new.planning_time == _PLANNING_TIME
    assert new.evidence_cutoff.date().isoformat() == "2025-02-15"
    fast = next(item for item in new.alternatives if item.alternative_id == "fast")
    floor = next(bound for bound in fast.limits["primary"] if bound.constraint_id == "small_floor")
    assert fast.limit_status == "violated" and str(floor.measured) == "0.25"
    assert str(floor.threshold) == "0.5"

    scenario = _project_in_new_process(
        tmp_path,
        ref,
        signers.trust,
        current,
        scenario_weight=".2",
    )
    assert scenario.possible_preferred_alternative_ids == ("access",)
    assert scenario.authorized_alternative_id is None
    assert scenario.authorization_status == "blocked"
    assert scenario.frontier_alternative_ids == new.frontier_alternative_ids

    stale = read_value_comparison(fresh, **common, evaluated_at=now, authorization_ref=previous)
    assert stale.authorization_status == "blocked"
    assert "p20_normative_authorization_stale" in stale.limitations

    disputed_ref = signers.permit(
        effective=now - timedelta(days=2),
        expires=now + timedelta(days=2),
        first=0.8,
        second=0.2,
        selection="balanced",
        status="contested",
    )
    disputed = read_value_comparison(
        fresh,
        **common,
        evaluated_at=now,
        authorization_ref=disputed_ref,
    )
    assert disputed.preference is not None
    assert disputed.preference.provenance.dissent == new.preference.provenance.dissent
    assert disputed.authorized_alternative_id is None
    assert "value_comparison_preference_contested" in disputed.limitations

    for overrides in (
        {"mandate": "unappointed-mandate"},
        {"selection": "access"},
    ):
        permission = signers.permit(
            **{
                "effective": now - timedelta(days=1),
                "expires": now + timedelta(days=1),
                "first": 0.8,
                "second": 0.2,
                "selection": "balanced",
                **overrides,
            }
        )
        refused = read_value_comparison(
            fresh,
            **common,
            evaluated_at=now,
            authorization_ref=permission,
            scenario_weight=0.8,
        )
        assert refused.authorization_status == "blocked"
        assert refused.authorized_alternative_id is None
        assert refused.possible_preferred_alternative_ids == ("balanced",)

    with pytest.raises(ValidationError, match="finite non-negative number"):
        signers.permit(
            effective=now - timedelta(days=1),
            expires=now + timedelta(days=1),
            first=1.1,
            second=-0.1,
            selection="balanced",
        )

    with pytest.raises(ValueError, match="scope_mismatch"):
        read_value_comparison(
            fresh,
            **{**common, "scope_ref": "other"},
            evaluated_at=now,
            authorization_ref=current,
        )
    print(
        f"oracle_switch={oracle_weight}; front={new.frontier_alternative_ids}; "
        f"historical={old.authorized_alternative_id}; current={new.authorized_alternative_id}; "
        f"blocked_small_group={floor.measured}<{floor.threshold}; "
        "edited_mandate_expiry_weight_and_selection=blocked"
    )


def _replace_small_group(
    store: FileSystemCAS,
    selection: MeasuredDecisionSelection,
    *,
    policy: str,
    completions: int,
) -> MeasuredDecisionSelection:
    small = _observed(
        store,
        "small",
        completions,
        selection.measurement_definitions["small"],
        context=_MEASUREMENT_CONTEXT,
        cohort_end=selection.cohort_end,
    )
    overall = _observed(
        store,
        "overall",
        _COMPLETIONS[policy][0],
        selection.measurement_definitions["overall"],
        context=_MEASUREMENT_CONTEXT,
        cohort_end=selection.cohort_end,
        subgroup_completions=completions,
    )
    return selection.model_copy(
        update={
            "alternatives": {
                **selection.alternatives,
                policy: {"overall": overall, "small": small},
            }
        }
    )


def test_partial_overlap_asks_for_one_group_contrast_and_never_relaxes_the_floor(
    tmp_path: Path,
) -> None:
    store, request, selection = _case(tmp_path)
    uncertain = materialize_measured_decision(
        store,
        _replace_small_group(store, selection, policy="access", completions=2),
    )
    spread = request.model_copy(
        update={
            "scenarios": (
                ValueComparisonScenario(
                    scenario_id="lower-access", availability="evaluated", decision_ref=uncertain
                ),
            )
        }
    )
    now = datetime.now(UTC)

    def read_selected(basis: ValueComparisonBasis) -> ValueComparison:
        ref = produce_value_comparison_basis(store, basis=basis)
        fresh = FileSystemCAS(tmp_path / "world/cas")
        return read_value_comparison(
            fresh,
            owner=s8.NormativeValueScheduleOwner(store=fresh),
            basis_ref=ref,
            case_id=_CASE,
            scope_ref=_SCOPE,
            evaluated_at=now,
            scenario_weight=0.6,
        )

    conflict = read_selected(spread)
    assert conflict.conditional_order_status == "incomparable"
    assert conflict.possible_preferred_alternative_ids == ("access", "balanced")
    access = next(row for row in conflict.alternatives if row.alternative_id == "access")
    assert access.value_set is not None
    assert access.value_set.width == pytest.approx((0, 0.25))
    observation = conflict.next_observation
    assert observation is not None
    assert observation.criterion.population_ref == f"local:{_MEASUREMENT_CONTEXT}:small"
    assert observation.weighted_difference_bounds == pytest.approx((-0.06, 0.04))
    # The measured small-group difference must offset a 0.1 aggregate disadvantage.
    assert observation.left_wins_if_benefit_difference_above == pytest.approx(0.6 * 0.1 / 0.4)
    assert observation.right_wins_if_benefit_difference_below == pytest.approx(0.6 * 0.1 / 0.4)

    equal_average = materialize_measured_decision(
        store,
        _replace_small_group(store, selection, policy="balanced", completions=1),
    )
    lost = read_selected(request.model_copy(update={"measured_decision_ref": equal_average}))
    balanced = next(row for row in lost.alternatives if row.alternative_id == "balanced")
    assert balanced.value_set is not None and balanced.value_set.lower == (0.8, 0.25)
    assert balanced.limit_status == "violated"
    assert lost.frontier_alternative_ids == ("access",)

    moved_horizon = materialize_measured_decision(
        store,
        selection.model_copy(
            update={"planning_time": _PLANNING_TIME.model_copy(update={"end_date": "2027-01-31"})}
        ),
    )
    later_as_of = selection.as_of + timedelta(days=1)
    later_observations = {
        candidate: {
            metric: materialize_windowed_rate(
                store,
                read_windowed_rate(store, ref).selection.model_copy(update={"as_of": later_as_of}),
            )
            for metric, ref in observations.items()
        }
        for candidate, observations in selection.alternatives.items()
    }
    moved_cutoff = materialize_measured_decision(
        store,
        selection.model_copy(update={"as_of": later_as_of, "alternatives": later_observations}),
    )
    assert read_measured_decision(store, moved_cutoff).admissible_alternative_ids == (
        conflict.admissible_alternative_ids
    )
    for scenario_id, decision_ref in (
        ("shifted-horizon", moved_horizon),
        ("shifted-cutoff", moved_cutoff),
    ):
        with pytest.raises(ValueError, match="scenario_scope_mismatch"):
            read_selected(
                spread.model_copy(
                    update={
                        "scenarios": (
                            ValueComparisonScenario(
                                scenario_id=scenario_id,
                                availability="evaluated",
                                decision_ref=decision_ref,
                            ),
                        )
                    }
                )
            )

    for availability in ("sample_only", "timeout", "unknown"):
        limited = read_selected(
            spread.model_copy(
                update={
                    "scenarios": (
                        ValueComparisonScenario(
                            scenario_id="lower-access",
                            availability=availability,
                            decision_ref=uncertain if availability == "sample_only" else None,
                        ),
                    )
                }
            )
        )
        assert limited.conditional_order_status == "limited"
        assert limited.authorized_alternative_id is None
        assert limited.frontier_alternative_ids == ()
        assert f"scenario:lower-access:{availability}" in limited.limitations
    print(
        f"uncertain_front={conflict.frontier_alternative_ids}; subgroup_step={observation.criterion.metric_id}; "
        f"contrast_threshold={observation.left_wins_if_benefit_difference_above}; "
        "unchanged_average_subgroup_loss=blocked; sample_only_timeout_unknown=limited; "
        "changed_planning_horizon_or_evidence_cutoff=refused"
    )
