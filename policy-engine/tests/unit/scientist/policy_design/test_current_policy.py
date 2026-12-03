"""Current-policy reconstruction from exact law, roster and delivery artifacts."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from statistics import mean
from typing import TYPE_CHECKING

import pytest
from _helpers.current_policy import persist_district_access_fixture

from polisyos.core.artifacts import FileSystemCAS, KeyPair, PutOptions
from polisyos.scientist.policy_design.current_policy import (
    CurrentPolicyComparisonRead,
    compare_current_policy,
    read_current_policy_comparison,
)
from polisyos.scientist.policy_design.current_policy_inputs import (
    CurrentPolicyTrust,
    PolicyComparisonError,
    PolicyDeliveryRecord,
    load_current_policy_rule,
    persist_current_policy_input,
)

if TYPE_CHECKING:
    from pathlib import Path

    from _helpers.current_policy import DistrictAccessFixture

    from polisyos.scientist.policy_design.current_policy import CurrentPolicyComparisonRequest


@pytest.fixture
def district_access(tmp_path: Path) -> DistrictAccessFixture:
    return persist_district_access_fixture(FileSystemCAS(tmp_path))


def _compare(
    tmp_path: Path,
    fixture: DistrictAccessFixture,
    request: CurrentPolicyComparisonRequest | None = None,
) -> CurrentPolicyComparisonRead:
    ref = compare_current_policy(
        FileSystemCAS(tmp_path), request or fixture.request, trust=fixture.rules.trust
    )
    return read_current_policy_comparison(FileSystemCAS(tmp_path), ref, trust=fixture.rules.trust)


def test_same_norm_reconstructs_queue_from_event_pairs_and_exact_source_roles(
    tmp_path: Path, district_access: DistrictAccessFixture
) -> None:
    source = district_access
    observations = {record.case_id: record for record in source.journal.records}
    delays: dict[str, list[int]] = {"north": [], "south": []}
    for case in source.population.cases:
        observed_registration = observations[case.case_id].registered_on
        if case.scope.group == "resident" and case.scope.channel == "counter":
            if observed_registration is not None:
                delays[case.scope.district].append((observed_registration - case.arrived_on).days)
    result = _compare(tmp_path, source)
    assert result.status == "available"
    assert result.comparison is not None
    report = result.comparison
    assert report.current_rule == load_current_policy_rule(FileSystemCAS(tmp_path), source.rules.v1)
    assert report.measurement == source.measurement
    assert report.process == source.process
    assert report.observed_through == date(2026, 1, 25)
    assert report.journal_known_on == date(2026, 1, 26)
    assert not report.missing_slices
    assert len(report.queue_contrasts) == 1
    queue = report.queue_contrasts[0]
    assert (queue.stage, queue.group, queue.channel) == ("intake", "resident", "counter")
    assert (queue.first_district, queue.second_district) == ("north", "south")
    assert (
        (queue.first_mean_days, queue.second_mean_days)
        == (Decimal(mean(delays["north"])), Decimal(mean(delays["south"])))
        == (Decimal(8), Decimal(2))
    )
    assert (
        (queue.first_event_pairs, queue.second_event_pairs)
        == (len(delays["north"]), len(delays["south"]))
        == (220, 220)
    )
    assert (queue.first_open_cases, queue.second_open_cases) == (30, 30)
    assert {hypothesis.mechanism for hypothesis in report.hypotheses} == {
        "rule_design",
        "process_delivery",
        "measurement",
    }
    assert all(h.competing_explanation and h.discriminating_observation for h in report.hypotheses)
    manifest = FileSystemCAS(tmp_path).get_manifest(result.comparison_ref)
    assert {row.role for row in manifest.inputs or ()} >= {
        "enactment_catalog",
        "current_rule",
        "described_process",
        "source_population",
        "delivery_journal",
        "measurement_definition",
    }


def test_registration_denominator_moves_without_population_coverage(
    tmp_path: Path, district_access: DistrictAccessFixture
) -> None:
    source = district_access
    original = _compare(tmp_path, source)
    altered_records = []
    removed = 0
    for record in source.journal.records:
        if record.registered_on and not record.admitted_on and removed < 50:
            altered_records.append(PolicyDeliveryRecord(case_id=record.case_id))
            removed += 1
        else:
            altered_records.append(record)
    reduced_journal = source.journal.model_copy(
        update={"revision": "delivery-reduced-registration", "records": tuple(altered_records)}
    )
    reduced_request = source.request.model_copy(
        update={
            "journal_ref": persist_current_policy_input(FileSystemCAS(tmp_path), reduced_journal)
        }
    )
    reduced = _compare(tmp_path, source, reduced_request)
    assert original.comparison is not None
    assert reduced.comparison is not None
    before = original.comparison.scenarios[0].outcome
    after = reduced.comparison.scenarios[0].outcome
    assert removed == 50
    assert before.completed_per_registered.value == Decimal(600) / 800
    assert after.completed_per_registered.value == Decimal(600) / 750
    assert before.completed_per_population == after.completed_per_population
    assert before.completed_per_population.value == Decimal(600) / 1000
    assert after.completed_per_population.basis == "complete_local"

    # Suppress an entire channel without moving the aggregate KPI or name of the rule.
    assisted = {
        case.case_id for case in source.population.cases if case.scope.channel == "assisted"
    }
    partial_journal = source.journal.model_copy(
        update={
            "revision": "delivery-missing-assisted",
            "records": tuple(row for row in source.journal.records if row.case_id not in assisted),
        }
    )
    partial_request = source.request.model_copy(
        update={
            "journal_ref": persist_current_policy_input(FileSystemCAS(tmp_path), partial_journal)
        }
    )
    partial = _compare(tmp_path, source, partial_request)
    assert partial.status == "limited"
    assert "delivery_coverage_incomplete" in partial.reasons
    assert partial.comparison is not None
    incomplete = partial.comparison.scenarios[0].outcome
    assert incomplete.completed_per_registered.value == before.completed_per_registered.value
    assert incomplete.completed_per_registered.basis == "covered_cases_only"
    assert incomplete.completed_per_population.value == before.completed_per_population.value
    assert incomplete.completed_per_population.basis == "population_lower_bound"
    assert {(s.district, s.group, s.channel) for s in partial.comparison.missing_slices} == {
        ("north", "visitor", "assisted"),
        ("south", "visitor", "assisted"),
    }


def test_process_and_norm_edits_move_only_their_cases_and_editorial_is_stable(
    tmp_path: Path, district_access: DistrictAccessFixture
) -> None:
    source = district_access
    result = _compare(tmp_path, source)
    assert result.comparison is not None
    baseline, repair, widened, editorial = result.comparison.scenarios
    assert repair.disposition == "process_candidate"
    assert repair.rule_ref == baseline.rule_ref == source.rules.v1
    assert repair.stage_change is not None and repair.stage_change.stage == "intake"
    assert repair.next_action_roles == ("district intake manager",)
    targeted = {
        case.case_id
        for case in source.population.cases
        if (case.scope.district, case.scope.group, case.scope.channel)
        == ("north", "resident", "counter")
    }
    assert {row.case_id for row in repair.altered_cases} == targeted
    original = [row for row in source.journal.records if row.case_id in targeted]
    assert (
        repair.outcome.registered
        == baseline.outcome.registered + sum(row.registered_on is None for row in original)
        == 830
    )
    assert (
        repair.outcome.completed
        == baseline.outcome.completed + sum(row.completed_on is None for row in original)
        == 670
    )
    assert all(
        (row.scope.district, row.scope.group, row.scope.channel) == ("north", "resident", "counter")
        for row in repair.altered_cases
    )
    assert all(row.after.registered_on is not None for row in repair.altered_cases)
    assert all(
        row.before.registered_on is None or row.after.registered_on < row.before.registered_on
        for row in repair.altered_cases
    )
    assert widened.disposition == "normative_candidate"
    assert widened.groups_added == ("newcomer",)
    assert widened.next_action_roles == ("municipal legal reviewer",)
    assert widened.stage_change is None
    assert widened.actuation_before == widened.actuation_after
    assert widened.rule_ref != baseline.rule_ref
    independently_registered_newcomers = {
        case.case_id for case in source.population.cases if case.scope.group == "newcomer"
    } & {record.case_id for record in source.journal.records if record.registered_on}
    assert {row.case_id for row in widened.altered_cases} == independently_registered_newcomers
    assert (
        widened.outcome.completed
        == baseline.outcome.completed + len(independently_registered_newcomers)
        == 700
    )
    assert widened.outcome.registered == baseline.outcome.registered == 800
    assert {arm.measurement_version for arm in result.comparison.scenarios} == {"completion-v1"}
    assert editorial.disposition == "editorial_only"
    assert editorial.rule_ref != baseline.rule_ref
    assert (editorial.outcome, editorial.scoped_outcomes, editorial.altered_cases) == (
        baseline.outcome,
        baseline.scoped_outcomes,
        (),
    )

    # Remove the intake stage edit while preserving its old label, then try a material edit elsewhere.
    repair_input, widen_input, editorial_input = source.request.variants
    removed_input = repair_input.model_copy(
        update={"stage_change": None, "proposed_rule_ref": editorial_input.proposed_rule_ref}
    )
    assert repair_input.stage_change is not None
    relocate_input = repair_input.model_copy(
        update={
            "stage_change": repair_input.stage_change.model_copy(
                update={"stage": "delivery", "maximum_wait_days": 0}
            )
        }
    )
    removed = _compare(
        tmp_path,
        source,
        source.request.model_copy(
            update={"variants": (removed_input, widen_input, editorial_input)}
        ),
    )
    relocated = _compare(
        tmp_path,
        source,
        source.request.model_copy(
            update={"variants": (relocate_input, widen_input, editorial_input)}
        ),
    )
    assert removed.comparison is not None and relocated.comparison is not None
    assert not removed.comparison.scenarios[1].altered_cases
    assert removed.comparison.scenarios[1].outcome == baseline.outcome
    assert relocated.comparison.scenarios[1].next_action_roles == ("delivery manager",)
    assert relocated.comparison.scenarios[1].altered_cases
    assert all(
        row.before.registered_on == row.after.registered_on
        and row.before.completed_on != row.after.completed_on
        for row in relocated.comparison.scenarios[1].altered_cases
    )


def test_fresh_reader_rejects_same_title_draft_and_recomputes_an_unchanged_marked_result(
    tmp_path: Path, district_access: DistrictAccessFixture
) -> None:
    source = district_access
    result = _compare(tmp_path, source)
    assert result.comparison is not None
    store = FileSystemCAS(tmp_path)
    draft = load_current_policy_rule(store, source.rules.draft)
    assert draft.title == result.comparison.current_rule.title
    assert draft.text != result.comparison.current_rule.text
    wrong_edition = read_current_policy_comparison(
        store, result.comparison_ref, trust=source.rules.trust, selected_rule_ref=source.rules.draft
    )
    assert wrong_edition.status == "inapplicable"
    assert wrong_edition.comparison is None
    assert wrong_edition.reasons == ("current_policy_comparison_rule_inapplicable",)
    with pytest.raises(PolicyComparisonError, match="current_policy_claimed_edition_inapplicable"):
        compare_current_policy(
            store,
            source.request.model_copy(update={"current_rule_ref": source.rules.draft}),
            trust=source.rules.trust,
        )

    masquerading = result.comparison.model_dump(mode="json")
    masquerading["scenarios"][0]["outcome"]["completed"] += 1
    manifest = store.get_manifest(result.comparison_ref)
    forged = store.put_json(
        masquerading,
        PutOptions(
            kind=manifest.kind,
            media_type=manifest.media_type,
            schema=manifest.artifact_schema,
            producer=manifest.producer,
            inputs=manifest.inputs,
        ),
        return_selected_profile=True,
    )
    mismatched = read_current_policy_comparison(store, forged, trust=source.rules.trust)
    assert mismatched.status == "inapplicable"
    assert mismatched.reasons == ("current_policy_comparison_semantics_mismatch",)
    assert mismatched.comparison is None

    wrong_trust = CurrentPolicyTrust(
        issuer=source.rules.trust.issuer, public_key_pem=KeyPair.generate().public_pem().decode()
    )
    with pytest.raises(PolicyComparisonError, match="current_policy_catalog_signature_unverified"):
        compare_current_policy(store, source.request, trust=wrong_trust)


def test_late_and_incompatible_observations_retain_explicit_unknowns(
    tmp_path: Path, district_access: DistrictAccessFixture
) -> None:
    source = district_access
    before_arrival = _compare(
        tmp_path, source, source.request.model_copy(update={"known_on": date(2026, 1, 24)})
    )
    assert before_arrival.status == "limited"
    assert "journal_not_available_at_knowledge_cutoff" in before_arrival.reasons
    assert before_arrival.comparison is not None
    assert not before_arrival.comparison.queue_contrasts
    assert before_arrival.comparison.scenarios[0].outcome.completed_per_population.value is None
    incomparable = source.journal.model_copy(update={"measurement_version": "new-unit-v2"})
    mismatched = _compare(
        tmp_path,
        source,
        source.request.model_copy(
            update={
                "journal_ref": persist_current_policy_input(FileSystemCAS(tmp_path), incomparable),
            }
        ),
    )
    assert mismatched.status == "limited"
    assert "journal_measurement_version_incomparable" in mismatched.reasons
    assert mismatched.comparison is not None
    assert mismatched.comparison.measurement.version == "completion-v1"
    assert mismatched.comparison.scenarios[0].outcome.evidenced_cases == 0

    post_change = _compare(
        tmp_path,
        source,
        source.request.model_copy(
            update={
                "current_rule_ref": source.rules.v2,
                "effective_on": date(2026, 2, 1),
                "horizon_on": date(2026, 2, 1),
            }
        ),
    )
    assert post_change.status == "limited"
    assert "delivery_observations_span_other_rule_edition" in post_change.reasons
    assert post_change.comparison is not None
    assert post_change.comparison.queue_contrasts
    assert all(not item.comparable_scope for item in post_change.comparison.queue_contrasts)
