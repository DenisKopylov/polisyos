"""Shared local policy fixture for current-practice and Foundry baseline tests."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from polisyos.core.artifacts import ArtifactRef, Ed25519Signer, FileSystemCAS, KeyPair
from polisyos.scientist.policy_design.current_policy import (
    CurrentPolicyComparisonRequest,
    PolicyStageChange,
    PolicyVariant,
)
from polisyos.scientist.policy_design.current_policy_inputs import (
    CurrentPolicyTrust,
    PolicyDeliveryJournal,
    PolicyDeliveryRecord,
    PolicyMeasurement,
    PolicyPopulation,
    PolicyPopulationCase,
    PolicyProcess,
    PolicyProcessStage,
    PolicyRuleCatalog,
    PolicyRuleEdition,
    PolicyRuleRevision,
    PolicySlice,
    load_current_policy_rule,
    persist_current_policy_input,
)


@dataclass(frozen=True)
class DistrictAccessRules:
    """Exact selections issued by the local exercise's law custodian."""

    catalog_ref: ArtifactRef
    trust: CurrentPolicyTrust
    v1: ArtifactRef
    v2: ArtifactRef
    draft: ArtifactRef


def persist_district_access_rules(
    store: FileSystemCAS,
    *,
    second_known_on: date = date(2026, 1, 21),
    second_effective_on: date = date(2026, 2, 1),
    key: KeyPair | None = None,
) -> DistrictAccessRules:
    """Save three same-titled editions, with two enacted attestations and one draft."""
    editions: list[PolicyRuleEdition] = []
    for revision, groups, amount, text, adopted, effective, known in (
        (
            "v1",
            ("resident",),
            "0.25",
            "Residents qualify after registration. The standard funding share is one quarter.",
            date(2026, 1, 1),
            date(2026, 1, 1),
            date(2026, 1, 2),
        ),
        (
            "v2",
            ("resident", "newcomer"),
            "0.50",
            "Residents and newcomers qualify after registration. The funding share is one half.",
            date(2026, 1, 20),
            second_effective_on,
            second_known_on,
        ),
        (
            "draft",
            ("resident", "newcomer", "visitor"),
            "0.75",
            "Residents, newcomers and visitors qualify. The funding share is three quarters.",
            None,
            second_effective_on,
            date(2026, 1, 20),
        ),
    ):
        rule_ref = persist_current_policy_input(
            store,
            PolicyRuleRevision(
                case_id="district-access",
                revision=revision,
                title="District Access Rule",
                text=text,
                eligible_groups=groups,
                actuation_value=Decimal(amount),
            ),
        )
        editions.append(
            PolicyRuleEdition(
                rule_ref=rule_ref,
                state="enacted" if adopted else "draft",
                adopted_on=adopted,
                effective_on=effective,
                known_on=known,
            )
        )
    catalog_ref = persist_current_policy_input(
        store, PolicyRuleCatalog(case_id="district-access", editions=tuple(editions))
    )
    key = key or KeyPair.generate()
    issuer = "district-access-exercise-legal-custodian"
    store.sign_artifact(catalog_ref, Ed25519Signer(key.private_key), signer_identity=issuer)
    trust = CurrentPolicyTrust(issuer=issuer, public_key_pem=key.public_pem().decode("ascii"))
    return DistrictAccessRules(
        catalog_ref=catalog_ref,
        trust=trust,
        v1=editions[0].rule_ref,
        v2=editions[1].rule_ref,
        draft=editions[2].rule_ref,
    )


@dataclass(frozen=True)
class DistrictAccessFixture:
    """One fixed local roster and a delivery record for each of its cases."""

    rules: DistrictAccessRules
    request: CurrentPolicyComparisonRequest
    population: PolicyPopulation
    journal: PolicyDeliveryJournal
    process: PolicyProcess
    measurement: PolicyMeasurement


def persist_district_access_fixture(
    store: FileSystemCAS,
    *,
    rules: DistrictAccessRules | None = None,
) -> DistrictAccessFixture:
    """Supply matched districts, three delivery channels and 1,000 stable cases."""
    rules = rules or persist_district_access_rules(store)
    population_rows = []
    journal_rows = []
    start = date(2026, 1, 1)
    for district in ("north", "south"):
        for group, channel, total, registered, completed, wait_days in (
            ("resident", "counter", 250, 220, 180, 8 if district == "north" else 2),
            ("resident", "online", 150, 130, 120, 1),
            ("newcomer", "counter", 25, 25, 0, 2),
            ("newcomer", "online", 25, 25, 0, 1),
            ("visitor", "assisted", 50, 0, 0, 0),
        ):
            scope = PolicySlice(district=district, group=group, channel=channel)
            for index in range(total):
                case_id = f"{district}-{group}-{channel}-{index:03}"
                population_rows.append(
                    PolicyPopulationCase(case_id=case_id, scope=scope, arrived_on=start)
                )
                registered_on = start + timedelta(days=wait_days) if index < registered else None
                admitted_on = (
                    registered_on + timedelta(days=1)
                    if registered_on is not None and index < completed
                    else None
                )
                completed_on = admitted_on + timedelta(days=9) if admitted_on is not None else None
                journal_rows.append(
                    PolicyDeliveryRecord(
                        case_id=case_id,
                        registered_on=registered_on,
                        admitted_on=admitted_on,
                        completed_on=completed_on,
                    )
                )
    population = PolicyPopulation(
        case_id="district-access", revision="roster-1", cases=tuple(population_rows)
    )
    journal = PolicyDeliveryJournal(
        case_id="district-access",
        revision="delivery-1",
        measurement_version="completion-v1",
        observed_through=date(2026, 1, 25),
        known_on=date(2026, 1, 26),
        records=tuple(journal_rows),
    )
    process = PolicyProcess(
        case_id="district-access",
        revision="published-process-1",
        stages=(
            PolicyProcessStage(stage="intake", planned_days=2, owner="district intake manager"),
            PolicyProcessStage(stage="eligibility", planned_days=1, owner="eligibility lead"),
            PolicyProcessStage(stage="delivery", planned_days=9, owner="delivery manager"),
        ),
        normative_review_owner="municipal legal reviewer",
    )
    measurement = PolicyMeasurement(case_id="district-access", version="completion-v1")
    base = load_current_policy_rule(store, rules.v1)
    widened = persist_current_policy_input(
        store,
        PolicyRuleRevision(
            case_id=base.case_id,
            revision="candidate-eligibility",
            title=base.title,
            text=(
                "Residents and newcomers qualify after registration. "
                "The standard funding share is one quarter."
            ),
            eligible_groups=("resident", "newcomer"),
            actuation_value=base.actuation_value,
        ),
    )
    editorial = persist_current_policy_input(
        store,
        base.model_copy(
            update={
                "revision": "candidate-editorial",
                "text": "Registration precedes resident eligibility. Standard funding is 25 percent.",
            }
        ),
    )
    request = CurrentPolicyComparisonRequest(
        profile="v32-local-pdc-current-policy-20261203",
        case_id="district-access",
        catalog_ref=rules.catalog_ref,
        current_rule_ref=rules.v1,
        process_ref=persist_current_policy_input(store, process),
        population_ref=persist_current_policy_input(store, population),
        journal_ref=persist_current_policy_input(store, journal),
        measurement_ref=persist_current_policy_input(store, measurement),
        effective_on=date(2026, 1, 25),
        known_on=date(2026, 1, 26),
        horizon_on=date(2026, 1, 25),
        variants=(
            PolicyVariant(
                variant_id="repair-intake",
                label="Capped north counter intake waiting",
                starts_on=start,
                stage_change=PolicyStageChange(
                    stage="intake",
                    maximum_wait_days=2,
                    district="north",
                    channel="counter",
                    group="resident",
                ),
            ),
            PolicyVariant(
                variant_id="widen-eligibility",
                label="Include newcomers under revised eligibility",
                starts_on=start,
                proposed_rule_ref=widened,
            ),
            PolicyVariant(
                variant_id="edit-wording",
                label="Clarify administrative wording",
                starts_on=start,
                proposed_rule_ref=editorial,
            ),
        ),
    )
    return DistrictAccessFixture(rules, request, population, journal, process, measurement)
