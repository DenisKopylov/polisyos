"""Prove package applicability, actual removed effects, and scoped evidence loss."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from fractions import Fraction
from itertools import combinations, permutations
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from pydantic import TypeAdapter

from polisyos.core.artifacts import (
    ArtifactRef,
    CoreJsonReadLimits,
    Ed25519Signer,
    FileSystemCAS,
    KeyPair,
    PutOptions,
    SchemaInfo,
    load_core_json_artifact,
)
from polisyos.core.canon import CanonSpec
from polisyos.runtime.quality.design_axes.executed_composition import (
    read_executed_composition,
)
from polisyos.runtime.quality.policy_delivery_incidence import (
    OperatorCapacityPool,
    persist_policy_delivery_capacity,
    read_policy_delivery_capacity,
)
from polisyos.runtime.quality.policy_package import (
    PackageMandateProfile,
    PackageMandateSigner,
    PolicyPackageChoiceRequest,
    PolicyPackageMandate,
    PolicyPackageMandatedRead,
    PolicyPackageMandateRequest,
    PolicyPackagePartyView,
    PolicyPackageRead,
    PolicyPackageReaderRequest,
    PolicyPackageRequest,
    PolicyPackageTrust,
    execute_policy_package,
    persist_mandated_policy_package,
    persist_policy_package_mandate,
    persist_policy_package_mandate_profile,
    persist_policy_package_reader_request,
    read_mandated_policy_package,
    read_policy_package,
    read_policy_package_party_view,
    read_restricted_policy_package_choice,
    recompute_restricted_policy_package_choice,
)
from tests._helpers.policy_package import MAJORITY, ORDERS, build_policy_package_case

if TYPE_CHECKING:
    from polisyos.runtime.quality.policy_package import PackageArmReading
    from tests._helpers.policy_package import PackageCase

_NAMES = ("capacity_clash", "capacity_dependency", *ORDERS)


def _fixture(
    root: Path,
) -> tuple[FileSystemCAS, dict[str, PolicyPackageRequest], PolicyPackageTrust]:
    fixture = build_policy_package_case(root)
    _export_fixture(root, fixture)
    return fixture.store, fixture.requests, fixture.trust


def _export_fixture(root: Path, fixture: PackageCase) -> None:
    (root / "trust.json").write_text(fixture.trust.model_dump_json(indent=2))
    for name, request in fixture.requests.items():
        (root / f"{name}-request.json").write_text(request.model_dump_json(indent=2))
    (root / "docket-notices.json").write_bytes(
        TypeAdapter(tuple[ArtifactRef, ...]).dump_json(fixture.legal.docket.notice_refs)
    )


def _cli(root: Path, selector: str, path: Path) -> PolicyPackageRead:
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "tools.ops_runners.runtime_cli",
            "scientist",
            "review-policy-package",
            "--cas-root",
            str(root / "cas"),
            "--trust",
            str(root / "trust.json"),
            selector,
            str(path),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=240,
    )
    assert result.returncode == 0, result.stderr
    return PolicyPackageRead.model_validate_json(result.stdout)


def _arms(result: PolicyPackageRead) -> dict[tuple[str, ...], PackageArmReading]:
    return {
        row.measures: row
        for row in (result.baseline, *result.singletons, *result.pairs, result.full)
    }


def _latent_oracle() -> dict[tuple[str, ...], int]:
    all_outcomes = {}
    for size in range(len(MAJORITY) + 1):
        for selected in permutations(MAJORITY, size):
            amount = Fraction(8)
            for action in selected:
                if action in ("a", "b") or amount >= Fraction("10.125"):
                    amount *= Fraction(9, 8)
            all_outcomes[selected] = int(amount >= Fraction("10.8"))
    return all_outcomes


def _assert_operator_budgets(
    store: FileSystemCAS, request: PolicyPackageRequest, trust: PolicyPackageTrust
) -> None:
    """Keep the same 80-person residue and vary only its declared staffing."""
    calendar = read_policy_delivery_capacity(store, request.capacity_ref)
    (bucket,) = calendar.buckets
    assert bucket.available_slots == 100
    staffed = bucket.model_copy(
        update={"operator_minutes_per_delivery": 2, "available_operator_minutes": 159}
    )
    shared = bucket.model_copy(
        update={"operator_minutes_per_delivery": 2, "operator_pool_id": "shared"}
    )
    peer = shared.model_copy(update={"channel": "mobile"})
    pool = OperatorCapacityPool(
        pool_id="shared", start_on=bucket.start_on, until_on=bucket.until_on, available_minutes=200
    )

    def replay(changes: dict[str, object]) -> PolicyPackageRead:
        ref = persist_policy_delivery_capacity(store, calendar.model_copy(update=changes))
        selection = request.model_copy(update={"capacity_ref": ref})
        result = execute_policy_package(store, selection, trust=trust)
        return read_policy_package(FileSystemCAS(store.root), result, trust=trust)

    dedicated = replay({"revision": "staff-159", "buckets": (staffed,)})
    assert dedicated.rule_version == "local_selected_package.v2"
    assert dedicated.capacity_evaluation == "slots_and_operator_minutes.v2"
    assert dedicated.capacity_limit == 79
    assert dedicated.residual.service_slots_used == 80
    assert dedicated.residual.resource_state == "exceeded"
    assert dedicated.residual.status == "blocked"
    assert all(arm.status == "limited" for arm in dedicated.singletons)
    assert all(arm.modeled_status == "admissible" for arm in dedicated.singletons)
    assert all(
        "native_selected_rows_consumer_asserted" in arm.reasons for arm in dedicated.singletons
    )

    from polisyos.runtime.quality.policy_package import _PRODUCER, _inputs, _read_package_receipt

    current = _read_package_receipt(store, dedicated.result_ref)
    original = current.model_copy(update={"rule_version": "local_selected_package.v1"})

    def historical_manifest(*, current_rule: bool) -> ArtifactRef:
        selected = current if current_rule else original
        return store.put_json(
            selected.model_dump(mode="json"),
            PutOptions(
                kind=selected.ARTIFACT_KIND,
                media_type=selected.ARTIFACT_MEDIA_TYPE,
                schema=SchemaInfo(name=selected.ARTIFACT_SCHEMA_NAME, version="1.0"),
                producer=_PRODUCER,
                inputs=_inputs(selected),
            ),
            return_selected_profile=True,
        )

    old_ref = historical_manifest(current_rule=False)
    old = read_policy_package(FileSystemCAS(store.root), old_ref, trust=trust)
    assert old.rule_version == "local_selected_package.v1"
    assert old.capacity_evaluation == "physical_slots_only.v1"
    assert old.capacity_limit == 100
    assert old.capacity_limitation == "package_historical_capacity_requires_reissue"
    assert old.residual.status == "limited"
    assert old.recalculation_required
    with pytest.raises(ValueError, match="package_historical_capacity_requires_reissue"):
        read_restricted_policy_package_choice(
            store,
            PolicyPackageChoiceRequest(search_ref=request.search_ref, package_refs=(old_ref,)),
            trust=trust,
        )
    with pytest.raises(ValueError, match="package_selected_receipt_owner_or_inputs_mismatch"):
        read_policy_package(store, historical_manifest(current_rule=True), trust=trust)
    assert read_policy_package(store, dedicated.result_ref, trust=trust) == dedicated

    unresolved = replay(
        {"revision": "staff-shared", "buckets": (shared, peer), "operator_pools": (pool,)}
    )
    assert unresolved.capacity_limit is None
    assert unresolved.capacity_limitation == "shared_operator_pool_requires_joint_schedule"
    assert unresolved.residual.service_slots_used == 80
    assert unresolved.residual.resource_state == "unavailable"
    assert unresolved.residual.status == "limited"
    assert unresolved.capacity_limitation in unresolved.residual.reasons


def _duplicate_participant(store: FileSystemCAS, ref: ArtifactRef) -> None:
    original = read_executed_composition(store, ref)
    first, _, *tail = original.participants
    forged = original.model_copy(update={"participants": (first, first, *tail)})
    assert forged.candidate_ref == original.candidate_ref
    assert len(forged.participants) == len(original.participants)
    manifest = store.get_manifest(ref)
    mutant = store.put_json(
        forged.model_dump(mode="json"),
        PutOptions(
            kind=manifest.kind,
            media_type=manifest.media_type,
            schema=manifest.artifact_schema,
            producer=manifest.producer,
            inputs=manifest.inputs,
        ),
        return_selected_profile=True,
    )
    with pytest.raises(
        ValueError, match="composition_active_native_participant_denominator_mismatch"
    ):
        read_executed_composition(store, mutant)


def _selected_notice(
    root: Path, store: FileSystemCAS, result: PolicyPackageRead, name: str
) -> ArtifactRef:
    notices = TypeAdapter(tuple[ArtifactRef, ...]).validate_json(
        (root / "docket-notices.json").read_bytes()
    )
    for ref in notices:
        data = load_core_json_artifact(store, ref)
        target = data["target"]
        if (
            target["step_id"] == name
            and ArtifactRef.model_validate(target["policy_ref"]) == result.policy_ref
        ):
            return ref
    raise AssertionError(f"signed notice unavailable for {name}")


def _lose_notice(
    root: Path, store: FileSystemCAS, original: PolicyPackageRead, ref_path: Path
) -> PolicyPackageRead:
    notice = _selected_notice(root, store, original, "b")
    path, _ = store._paths(notice.artifact_id)
    parked = root / "notice-held-for-controlled-falsifier"
    assert not parked.exists()
    path.rename(parked)
    try:
        reread = _cli(root, "--read", ref_path)
    finally:
        parked.rename(path)
    assert reread.result_ref == original.result_ref
    assert (reread.full.status, reread.full.service_slots_used) == ("limited", 1)
    assert original.full.modeled_status == "admissible"
    assert reread.full.modeled_status == "limited"
    assert reread.residual.measures == ("a", "c")
    assert (reread.residual.status, reread.residual.service_slots_used) == ("limited", 0)
    assert "native_selected_rows_consumer_asserted" in reread.residual.reasons
    assert reread.held_measures == ("b",)
    assert reread.lost_service_slots == 1
    assert reread.legal[1].status in ("conditional", "unavailable")
    assert reread.legal[0] == original.legal[0]
    assert reread.legal[2] == original.legal[2]
    assert reread.request.legal_refs == original.request.legal_refs
    return reread


@pytest.mark.integration
def test_fresh_package_review_binds_capacity_hidden_orders_and_executable_residue(
    tmp_path: Path,
) -> None:
    """Compare all three-node subsets, fail closed on source loss, and verify the actual scopes."""
    retained = os.environ.get("POLISYOS_L0806_EVIDENCE_ROOT")
    root = Path(retained) if retained is not None else tmp_path
    if retained is not None:
        store = FileSystemCAS(root / "cas")
        requests = {
            name: PolicyPackageRequest.model_validate_json(
                (root / f"{name}-request.json").read_bytes()
            )
            for name in _NAMES
        }
        trust = PolicyPackageTrust.model_validate_json((root / "trust.json").read_bytes())
    else:
        store, requests, trust = _fixture(root)
    ref_paths = {name: root / f"{name}-ref.json" for name in requests}
    results = {}
    for name, request in requests.items():
        if name == "capacity_clash":
            initial = _cli(root, "--request", root / f"{name}-request.json")
            ref_paths[name].write_text(initial.result_ref.model_dump_json(indent=2))
            results[name] = _cli(root, "--read", ref_paths[name])
            assert results[name] == initial
        else:
            ref = execute_policy_package(store, request, trust=trust)
            ref_paths[name].write_text(ref.model_dump_json(indent=2))
            results[name] = read_policy_package(FileSystemCAS(root / "cas"), ref, trust=trust)
        (root / f"{name}-read.json").write_text(results[name].model_dump_json(indent=2))

    main = results["capacity_clash"]
    assert main.capacity_limit == 100
    from polisyos.runtime.quality.design_search_portfolio import (
        _portfolio_inputs,
        _PortfolioRecord,
        _put,
        read_design_search_portfolio,
    )

    search = read_design_search_portfolio(store, main.request.search_ref, trust=trust.search_trust)
    resource_metric = main.request.resource_metric_id
    assert search.measurement_counts
    assert main.baseline.measurement_counts[resource_metric] == (0, 121)
    assert main.full.measurement_counts[resource_metric] == (120, 121)
    assert main.residual.measurement_counts[resource_metric] == (80, 121)

    historical_search = _PortfolioRecord(
        request=search.request,
        run=search.run,
        rule_version="policyos.runtime.design_search_portfolio.v1",
    )
    historical_ref = _put(store, historical_search, _portfolio_inputs(historical_search))
    historical_request = requests["capacity_clash"].model_copy(
        update={"search_ref": historical_ref}
    )
    with pytest.raises(ValueError, match="design_search_historical_portfolio_requires_reissue"):
        execute_policy_package(store, historical_request, trust=trust)

    assert tuple(arm.service_slots_used for arm in main.singletons) == (40,) * 3
    assert tuple(arm.service_slots_used for arm in main.pairs) == (80,) * 3
    assert main.baseline.status == "admissible"
    assert all(arm.status == "limited" for arm in (*main.singletons, *main.pairs))
    assert all(arm.modeled_status == "admissible" for arm in (*main.singletons, *main.pairs))
    assert main.authority_guard_rule == "native_scope_guard.v1"
    assert all(
        "native_selected_rows_consumer_asserted" in arm.reasons
        for arm in (*main.singletons, *main.pairs)
    )
    assert (main.full.status, main.full.service_slots_used, main.full.resource_state) == (
        "blocked",
        120,
        "exceeded",
    )
    assert (main.residual.status, main.residual.service_slots_used, main.lost_service_slots) == (
        "limited",
        80,
        40,
    )
    _assert_operator_budgets(store, main.request, trust)
    assert main.residual.measures == ("a", "b")
    assert main.residual.composition_ref != main.full.composition_ref
    assert all(arm.hard_bounds[0].status == "compliant" for arm in _arms(main).values())
    assert all(row.status == "admissible" for row in main.legal)
    assert main.full.composition_ref is not None
    _duplicate_participant(store, main.full.composition_ref)

    dependent = results["capacity_dependency"]
    assert dependent.full.service_slots_used == 120
    assert dependent.singletons[1].unresolved_prerequisites == {"b": ("a",)}
    assert dependent.singletons[1].composition_ref is None
    assert (dependent.residual.measures, dependent.held_measures) == (("c",), ("a", "b"))
    assert dependent.residual.service_slots_used == 40
    assert dependent.lost_service_slots == 80

    forward, reverse = (results[name] for name in ORDERS)
    oracle = _latent_oracle()
    assert {key: value for key, value in oracle.items() if value} == {
        ("a", "b", "c"): 1,
        ("b", "a", "c"): 1,
    }
    for outcome, order in ((forward, MAJORITY), (reverse, ("c", "a", "b"))):
        for subset, arm in _arms(outcome).items():
            selected_order = tuple(item for item in order if item in subset)
            assert arm.service_slots_used == oracle[selected_order]
        assert outcome.full.status == "limited"
        assert outcome.full.modeled_status == "admissible"
        assert "native_causal_interaction_coverage_not_established" in outcome.full.reasons
        assert (
            tuple(row.additional_service_slots for row in outcome.pairwise_interactions) == (0,) * 3
        )
        assert outcome.triple_interaction is not None
        assert outcome.triple_interaction.additional_service_slots == oracle[order]
    assert forward.full.active_plan_nodes != reverse.full.active_plan_nodes

    blocked_link = _lose_notice(root, store, forward, ref_paths[ORDERS[0]])
    assert blocked_link.lost_interactions == (forward.triple_interaction,)
    repeated = _cli(root, "--read", ref_paths[ORDERS[0]])
    assert repeated == forward
    (root / "latent-forward-missing-notice.json").write_text(blocked_link.model_dump_json(indent=2))
    (root / "independent-oracle.json").write_text(
        json.dumps(
            {
                "capacity": {
                    "+".join(rows): 40 * len(rows)
                    for size in range(4)
                    for rows in combinations(MAJORITY, size)
                },
                "latent_order_completions": {
                    "+".join(order): result for order, result in oracle.items()
                },
            },
            indent=2,
            sort_keys=True,
        )
    )


@pytest.mark.integration
def test_restricted_choice_reopens_complete_package_reads_and_abstains_on_capacity_loss(
    tmp_path: Path,
) -> None:
    """Select only from native legal residues and withdraw selection when capacity evidence is lost."""
    from polisyos.runtime.quality.policy_package import (
        _candidate_scope_reasons,
        _validate_choice_review_scope,
    )

    store, requests, trust = _fixture(tmp_path)
    first = requests["capacity_clash"]
    assert first.removed_measures == ("c",)
    _validate_choice_review_scope(first.search_ref, tuple(requests.values()))
    changed_model_scope = first.model_copy(update={"model_id": "alternate", "removed_measures": ()})
    assert _candidate_scope_reasons((first, changed_model_scope)) == (
        "requested_restrictions_differ_across_selected_models",
    )
    assert (
        _candidate_scope_reasons((first, first.model_copy(update={"model_id": "alternate"}))) == ()
    )
    for changed in (
        first.model_copy(update={"capacity_ref": first.search_ref}),
        first.model_copy(
            update={"legal_scope": first.legal_scope.model_copy(update={"purpose": "different"})}
        ),
        first.model_copy(update={"as_of": first.as_of + timedelta(days=1)}),
        first.model_copy(update={"known_at": first.known_at + timedelta(seconds=1)}),
    ):
        with pytest.raises(ValueError, match="package_choice_review_scope_mismatch"):
            _validate_choice_review_scope(first.search_ref, (first, changed))

    package_refs = tuple(
        execute_policy_package(store, request, trust=trust)
        for _, request in sorted(requests.items())
    )
    choice_request = PolicyPackageChoiceRequest(
        search_ref=first.search_ref,
        package_refs=package_refs,
    )
    observed = read_restricted_policy_package_choice(store, choice_request, trust=trust)
    assert observed.status == "abstain_research"
    assert observed.selected_candidate_id is None
    assert observed.reasons == ("candidate_residual_evidence_is_limited_or_contested",)
    old = [model.residual for row in observed.candidates for model in row.model_readings]
    assert len(old) == len(requests)
    assert all("native_selected_rows_consumer_asserted" in arm.reasons for arm in old)
    assert (
        sum("native_causal_interaction_coverage_not_established" in arm.reasons for arm in old) == 3
    )
    assert all(arm.single_actuation is None for arm in old)
    joint = recompute_restricted_policy_package_choice(store, choice_request, trust=trust)
    assert joint.choice.status == "abstain_research"
    assert joint.choice.selected_candidate_id is None
    assert all(
        model.residual.single_actuation is None and model.residual.status == "limited"
        for row in joint.choice.candidates
        for model in row.model_readings
        if len(model.residual.active_plan_nodes) > 1
    )

    # Issue a distinct scoped review for the four real, nonempty programs.
    restricted_refs = tuple(
        execute_policy_package(
            store, request.model_copy(update={"removed_measures": ("b", "c")}), trust=trust
        )
        for _, request in sorted(requests.items())
    )
    choice_request = PolicyPackageChoiceRequest(
        search_ref=first.search_ref, package_refs=restricted_refs
    )
    replay = recompute_restricted_policy_package_choice(store, choice_request, trust=trust)
    choice = replay.choice
    assert replay.replay_ref.manifest_profile_sha256 is not None
    residuals = [model.residual for row in choice.candidates for model in row.model_readings]
    assert len(residuals) == len(requests)
    assert all(
        arm.measures == ("a",)
        and arm.single_actuation is not None
        and arm.single_actuation.selected_rows
        and arm.single_actuation.composition_ref == arm.composition_ref
        for arm in residuals
    )
    assert any(arm.service_slots_used and arm.service_slots_used > 0 for arm in residuals)
    assert "candidate_review_has_no_publication_authority" in choice.limitations
    reopened = FileSystemCAS(store.root)
    assert (
        read_restricted_policy_package_choice(reopened, choice_request, trust=trust).status
        == "abstain_research"
    )
    assert (
        recompute_restricted_policy_package_choice(
            reopened, choice_request, trust=trust, expected_replay_ref=replay.replay_ref
        ).choice
        == choice
    )
    # Even an otherwise internally consistent catalog entry cannot approve
    # different rows of the same cardinality.
    payload = load_core_json_artifact(reopened, replay.replay_ref)
    assert payload["verification_context"].startswith("sha256:")
    assert b"PUBLIC KEY" not in reopened.get_bytes(replay.replay_ref)
    # A different read profile cannot inherit this exact receipt,
    # even if the limits are generous enough for the same outcome.
    other_limits = CoreJsonReadLimits(
        max_bytes=2**27, max_elements=2**23, max_manifest_bytes=2**20, max_depth=300
    )
    with pytest.raises(ValueError, match="package_choice_replay_verification_context_mismatch"):
        recompute_restricted_policy_package_choice(
            reopened,
            choice_request,
            trust=trust.model_copy(update={"composition_direct_read_limits": other_limits}),
            expected_replay_ref=replay.replay_ref,
        )
    # Removing the selected historical run must fail before a deterministic
    # rerun can recreate its bytes. Use a real, fresh reader over the same CAS.
    selected = residuals[0].single_actuation
    assert selected is not None
    blob, _ = store._paths(selected.composition_ref.artifact_id)
    held_run = tmp_path / "withheld-composition-witness"
    blob.rename(held_run)
    try:
        with pytest.raises(ValueError, match="package_choice_replay_witness_unavailable"):
            recompute_restricted_policy_package_choice(
                FileSystemCAS(store.root),
                choice_request,
                trust=trust,
                expected_replay_ref=replay.replay_ref,
            )
        assert not blob.exists()
    finally:
        held_run.rename(blob)
    raw = payload["choice"]
    witness = raw["candidates"][0]["model_readings"][0]["residual"]["single_actuation"]
    witness["selected_rows"] = [n + 1 for n in witness["selected_rows"]]
    original = store.get_manifest(replay.replay_ref)
    forged = store.put_json(
        payload,
        PutOptions(
            kind=original.kind,
            media_type=original.media_type,
            schema=original.artifact_schema,
            producer=original.producer,
            inputs=original.inputs,
        ),
        canon_spec=CanonSpec(forbid_floats=False, exclude_none=False),
        return_selected_profile=True,
    )
    with pytest.raises(ValueError, match="package_choice_replay_result_mismatch"):
        recompute_restricted_policy_package_choice(
            reopened, choice_request, trust=trust, expected_replay_ref=forged
        )

    assert choice.search_ref == first.search_ref
    assert choice.status in {"candidate_for_review", "baseline_retained", "pareto_frontier"}
    assert choice.missing_candidate_model_pairs == ()
    assert {row.candidate_id for row in choice.candidates} == {
        request.candidate_id for request in requests.values()
    }
    assert choice.baseline_by_model.keys() == {"controlled"}
    assert all(row.model_readings for row in choice.candidates)
    assert all(
        model.capacity_evaluation == "slots_and_operator_minutes.v2"
        for row in choice.candidates
        for model in row.model_readings
    )
    assert all(
        set(model.residual.objective_values) == {axis.metric_id for axis in choice.axes}
        and model.residual.hard_bounds
        and model.legal
        for row in choice.candidates
        for model in row.model_readings
    )
    assert set(choice.declared_objective_weights) == {axis.metric_id for axis in choice.axes}
    options = {}
    if choice.baseline_by_model and all(
        row.status == "admissible" for row in choice.baseline_by_model.values()
    ):
        options["baseline"] = choice.baseline_by_model
    options.update(
        {
            f"candidate:{row.candidate_id}": {
                model.model_id: model.residual for model in row.model_readings
            }
            for row in choice.candidates
            if row.status == "admissible"
        }
    )

    def dominates(left: dict[str, PackageArmReading], right: dict[str, PackageArmReading]) -> bool:
        strict = False
        for model_id in choice.baseline_by_model:
            for axis in choice.axes:
                left_value = left[model_id].objective_values[axis.metric_id]
                right_value = right[model_id].objective_values[axis.metric_id]
                if axis.direction == "maximize":
                    if left_value < right_value:
                        return False
                    strict = strict or left_value > right_value
                else:
                    if left_value > right_value:
                        return False
                    strict = strict or left_value < right_value
        return strict

    expected_frontier = tuple(
        option_id
        for option_id in sorted(options)
        if not any(
            other_id != option_id and dominates(options[other_id], options[option_id])
            for other_id in options
        )
    )
    assert choice.frontier_option_ids == expected_frontier
    assert "wait_measurement_and_delay_cost_not_established" in choice.limitations
    assert "reversibility_and_operational_authority_not_established" in choice.limitations

    # A complete ledger with an unidentified share must not look like a
    # complete choice. No missing candidate or missing source explains this.
    calendar = read_policy_delivery_capacity(store, first.capacity_ref)
    (bucket,) = calendar.buckets
    counter = bucket.model_copy(update={"operator_pool_id": "staff"})
    mobile = counter.model_copy(update={"channel": "mobile"})
    pool = OperatorCapacityPool(
        pool_id="staff",
        start_on=bucket.start_on,
        until_on=bucket.until_on,
        available_minutes=100,
    )
    shared = persist_policy_delivery_capacity(
        store,
        calendar.model_copy(
            update={
                "revision": "shared-staff",
                "buckets": (counter, mobile),
                "operator_pools": (pool,),
            }
        ),
    )
    shared_refs = tuple(
        execute_policy_package(
            store, request.model_copy(update={"capacity_ref": shared}), trust=trust
        )
        for _, request in sorted(requests.items())
    )
    scarce = read_restricted_policy_package_choice(
        FileSystemCAS(store.root),
        choice_request.model_copy(update={"package_refs": shared_refs}),
        trust=trust,
    )
    assert not scarce.missing_candidate_model_pairs
    assert scarce.status == "abstain_research"
    assert scarce.selected_candidate_id is None
    assert all(
        model.capacity_limit is None
        and model.capacity_limitation == "shared_operator_pool_requires_joint_schedule"
        and model.capacity_evaluation == "slots_and_operator_minutes.v2"
        for row in scarce.candidates
        for model in row.model_readings
    )

    partial = recompute_restricted_policy_package_choice(
        store,
        choice_request.model_copy(update={"package_refs": restricted_refs[:-1]}),
        trust=trust,
    ).choice
    assert partial.status == "abstain_research"
    assert partial.selected_candidate_id is None
    assert len(partial.missing_candidate_model_pairs) == 1

    capacity_path, _ = store._paths(first.capacity_ref.artifact_id)
    held_capacity = tmp_path / "capacity-held-for-choice-falsifier"
    assert capacity_path.exists() and not held_capacity.exists()
    capacity_path.rename(held_capacity)
    try:
        without_capacity = recompute_restricted_policy_package_choice(
            store, choice_request, trust=trust
        ).choice
    finally:
        held_capacity.rename(capacity_path)
    assert without_capacity.status == "abstain_research"
    assert without_capacity.selected_candidate_id is None
    assert any(
        reason == "candidate_residual_evidence_is_limited_or_contested"
        for reason in without_capacity.reasons
    )

    with pytest.raises(ValueError, match="extra_forbidden"):
        PolicyPackageChoiceRequest.model_validate(
            {
                **choice_request.model_dump(mode="python"),
                "selected_candidate_id": next(iter(choice.candidates)).candidate_id,
                "objective_weights": {choice.axes[0].metric_id: 999},
            }
        )


def _mandate_inputs(tmp_path: Path, *, include_reverse: bool) -> tuple[Path, Path]:
    """Reopen supplied evidence or produce the needed packages in an isolated local CAS."""
    evidence_root = os.environ.get("POLISYOS_L0806_EVIDENCE_ROOT")
    cas_root = os.environ.get("POLISYOS_L1102_CAS_ROOT")
    if evidence_root is not None or cas_root is not None:
        if not evidence_root or not cas_root:
            raise ValueError("Supply both L08.06 evidence and a disposable L11.02 CAS")
        return Path(evidence_root), Path(cas_root)

    store, requests, trust = _fixture(tmp_path)
    names = (
        ("capacity_dependency", "latent_reverse") if include_reverse else ("capacity_dependency",)
    )
    for name in names:
        ref = execute_policy_package(store, requests[name], trust=trust)
        read = read_policy_package(FileSystemCAS(tmp_path / "cas"), ref, trust=trust)
        (tmp_path / f"{name}-ref.json").write_text(ref.model_dump_json())
        (tmp_path / f"{name}-read.json").write_text(read.model_dump_json())
    return tmp_path, tmp_path / "cas"


@pytest.mark.integration
def test_independent_mandates_compose_with_role_scoped_cli_reads(tmp_path: Path) -> None:
    """Prove two configured issuers can share a stage without sharing evidence custody."""
    root, cas_root = _mandate_inputs(tmp_path, include_reverse=True)
    proof_root = Path(os.environ.get("POLISYOS_L1102_EVIDENCE_OUT", tmp_path / "l11-02-proof"))
    proof_root.mkdir(parents=True, exist_ok=True)
    store = FileSystemCAS(cas_root)
    base_trust = PolicyPackageTrust.model_validate_json((root / "trust.json").read_bytes())
    base_ref = ArtifactRef.model_validate_json((root / "capacity_dependency-ref.json").read_bytes())
    base = PolicyPackageRead.model_validate_json(
        (root / "capacity_dependency-read.json").read_bytes()
    )
    assert base.result_ref == base_ref
    reverse_ref = ArtifactRef.model_validate_json((root / "latent_reverse-ref.json").read_bytes())
    reverse_read = PolicyPackageRead.model_validate_json(
        (root / "latent_reverse-read.json").read_bytes()
    )
    assert base.full.active_plan_nodes != reverse_read.full.active_plan_nodes
    assert base.policy_ref != reverse_read.policy_ref
    evaluated_at = datetime.now(UTC).replace(microsecond=0)
    grant_from = evaluated_at.date()
    grant_until = grant_from + timedelta(days=14)
    issued_at = evaluated_at - timedelta(minutes=5)
    appointment_from = grant_from - timedelta(days=30)
    appointment_until = grant_from + timedelta(days=365)

    registrar_id = "l11-local-mandate-registrar"
    party_a_id = "training-org-a"
    party_b_id = "training-org-b"
    registrar_key = KeyPair.generate()
    party_a_key = KeyPair.generate()
    party_b_key = KeyPair.generate()
    appointments = (
        PackageMandateSigner(
            party_id=party_a_id,
            signer_identity="l11-training-org-a",
            public_key_pem=party_a_key.public_pem().decode("ascii"),
            scope=base.request.legal_scope,
            measures=("a", "c"),
            valid_from=appointment_from,
            valid_until=appointment_until,
            max_service_slots=80,
        ),
        PackageMandateSigner(
            party_id=party_b_id,
            signer_identity="l11-training-org-b",
            public_key_pem=party_b_key.public_pem().decode("ascii"),
            scope=base.request.legal_scope,
            measures=("b",),
            valid_from=appointment_from,
            valid_until=appointment_until,
            max_service_slots=40,
            required_order=(("a", "b"),),
        ),
    )
    assert len({registrar_key.key_id, party_a_key.key_id, party_b_key.key_id}) == 3
    profile = PackageMandateProfile(profile_id="l11-local-two-orgs", appointments=appointments)
    profile_ref = persist_policy_package_mandate_profile(store, profile)
    store.sign_artifact(
        profile_ref,
        Ed25519Signer(registrar_key.private_key),
        signer_identity=registrar_id,
    )
    trust_data = base_trust.model_dump(mode="python")
    trust_data.update(
        mandate_profile_ref=profile_ref,
        mandate_profile_identity=registrar_id,
        mandate_profile_public_key_pem=registrar_key.public_pem().decode("ascii"),
    )
    trust = PolicyPackageTrust.model_validate(trust_data)
    trust_path = proof_root / "trust.json"
    trust_path.write_text(trust.model_dump_json(indent=2))

    def signed_grant(
        *,
        party_id: str,
        mandate_id: str,
        measures: tuple[str, ...],
        basis: tuple[ArtifactRef, ...],
        max_slots: int,
        order: tuple[tuple[str, str], ...],
        key: KeyPair,
        identity: str,
    ) -> ArtifactRef:
        mandate = PolicyPackageMandate(
            record_type="grant",
            mandate_id=mandate_id,
            party_id=party_id,
            package_ref=base_ref,
            policy_ref=base.policy_ref,
            scope=base.request.legal_scope,
            measures=measures,
            valid_from=grant_from,
            valid_until=grant_until,
            max_service_slots=max_slots,
            required_order=order,
            basis_refs=basis,
            issued_at=issued_at,
            effective_from=grant_from,
        )
        ref = persist_policy_package_mandate(store, mandate)
        store.sign_artifact(ref, Ed25519Signer(key.private_key), signer_identity=identity)
        return ref

    grant_a_ref = signed_grant(
        party_id=party_a_id,
        mandate_id="grant-org-a-2026-07-08",
        measures=("a", "c"),
        basis=(base.request.legal_refs["a"], base.request.legal_refs["c"]),
        max_slots=80,
        order=(),
        key=party_a_key,
        identity="l11-training-org-a",
    )
    grant_b_ref = signed_grant(
        party_id=party_b_id,
        mandate_id="grant-org-b-2026-07-08",
        measures=("b",),
        basis=(base.request.legal_refs["b"],),
        max_slots=40,
        order=(("a", "b"),),
        key=party_b_key,
        identity="l11-training-org-b",
    )
    original_signatures = (
        (grant_a_ref, store.get_signature_bytes(grant_a_ref)),
        (grant_b_ref, store.get_signature_bytes(grant_b_ref)),
    )

    def run_cli(selector: str, payload: Path, reader_request: Path | None = None) -> str:
        command = [
            sys.executable,
            "-B",
            "-m",
            "tools.ops_runners.runtime_cli",
            "scientist",
            "review-policy-package",
            "--cas-root",
            str(cas_root),
            "--trust",
            str(trust_path),
            selector,
            str(payload),
        ]
        if reader_request is not None:
            command.extend(("--reader-request", str(reader_request)))
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=False,
            timeout=240,
        )
        assert result.returncode == 0, result.stderr
        return result.stdout

    mandate_request = PolicyPackageMandateRequest(
        source_package_ref=base_ref,
        mandate_refs=(grant_a_ref, grant_b_ref),
        evaluated_at=evaluated_at,
    )
    mandate_request_path = proof_root / "two-party-request.json"
    mandate_request_path.write_text(mandate_request.model_dump_json(indent=2))
    initial = PolicyPackageMandatedRead.model_validate_json(
        run_cli("--request", mandate_request_path)
    )
    initial_ref_path = proof_root / "initial-mandated-ref.json"
    initial_ref_path.write_text(initial.result_ref.model_dump_json(indent=2))
    assert initial.source_package_ref == base_ref
    assert initial.mandate_profile_ref == profile_ref
    assert initial.package == base
    assert initial.package.policy_ref == base.policy_ref
    assert initial.mandate_review.joint_stage == ()
    assert initial.mandate_review.joint_status == "limited"
    assert initial.mandate_review.joint_service_slots is None
    assert not initial.mandate_review.separately_executable
    assert "native_arm_scope_or_authority_not_established" in initial.mandate_review.reasons
    a_reading = next(row for row in initial.mandate_review.parties if row.party_id == party_a_id)
    b_reading = next(row for row in initial.mandate_review.parties if row.party_id == party_b_id)
    assert a_reading.basis_refs == (base.request.legal_refs["a"], base.request.legal_refs["c"])
    assert b_reading.basis_refs == (base.request.legal_refs["b"],)

    def signed_reader(
        party_id: str,
        key: KeyPair,
        identity: str,
        package_ref: ArtifactRef,
        at: datetime,
        nonce: str,
    ) -> tuple[ArtifactRef, Path]:
        request = PolicyPackageReaderRequest(
            package_ref=package_ref,
            party_id=party_id,
            requested_at=at,
            expires_at=at + timedelta(hours=2),
            nonce=nonce,
        )
        ref = persist_policy_package_reader_request(store, request)
        store.sign_artifact(ref, Ed25519Signer(key.private_key), signer_identity=identity)
        path = proof_root / f"{party_id}-{nonce}-reader-ref.json"
        path.write_text(ref.model_dump_json(indent=2))
        return ref, path

    foreign_key = KeyPair.generate()
    foreign_claims = (
        (party_a_id, "l11-training-org-a", "stolen-a", "package_party_signature_unverified"),
        ("unappointed-org", "l11-unappointed", "foreign", "package_party_signer_not_configured"),
    )
    for claimed_party, claimed_identity, nonce, error in foreign_claims:
        foreign_ref, _ = signed_reader(
            claimed_party,
            foreign_key,
            claimed_identity,
            initial.result_ref,
            evaluated_at,
            nonce,
        )
        with pytest.raises(ValueError, match=error):
            read_policy_package_party_view(store, initial.result_ref, foreign_ref, trust=trust)

    a_reader_ref, a_reader_path = signed_reader(
        party_a_id,
        party_a_key,
        "l11-training-org-a",
        initial.result_ref,
        evaluated_at,
        "approved-a",
    )
    b_reader_ref, b_reader_path = signed_reader(
        party_b_id,
        party_b_key,
        "l11-training-org-b",
        initial.result_ref,
        evaluated_at,
        "approved-b",
    )
    with pytest.raises(ValueError, match="package_reader_request_expired"):
        read_policy_package_party_view(
            store,
            initial.result_ref,
            a_reader_ref,
            trust=trust,
            now=evaluated_at + timedelta(hours=3),
        )
    a_view = PolicyPackagePartyView.model_validate_json(
        run_cli("--read", initial_ref_path, a_reader_path)
    )
    b_view = PolicyPackagePartyView.model_validate_json(
        run_cli("--read", initial_ref_path, b_reader_path)
    )
    assert a_view.result_ref == b_view.result_ref == initial.result_ref
    assert a_view.policy_ref == b_view.policy_ref == base.policy_ref
    assert a_view.mandate_profile_ref == b_view.mandate_profile_ref == profile_ref
    assert a_view.joint_stage == b_view.joint_stage == ()
    assert a_view.basis_refs == (
        base.request.legal_refs["a"],
        base.request.legal_refs["c"],
    )
    assert b_view.basis_refs == (base.request.legal_refs["b"],)
    assert all(left != right for left in a_view.basis_refs for right in b_view.basis_refs)

    scoped_cas_reports = {}
    for label, view, excluded in (
        ("org-a", a_view, (*b_view.basis_refs, *b_view.mandate_refs, b_view.reader_request_ref)),
        ("org-b", b_view, (*a_view.basis_refs, *a_view.mandate_refs, a_view.reader_request_ref)),
    ):
        selected_refs = (
            *view.basis_refs,
            view.policy_ref,
            view.mandate_profile_ref,
            view.result_ref,
            *view.mandate_refs,
            view.reader_request_ref,
        )
        export_path = proof_root / f"{label}-scoped-export"
        report = store.export_subgraph(selected_refs, export_path, compress=False)
        local_reader = FileSystemCAS(proof_root / f"{label}-reader-cas")
        imported = local_reader.import_subgraph(export_path, verify_integrity=True)
        assert imported.verification_failed == []
        assert imported.imported_artifacts == len(selected_refs)
        for allowed_ref in selected_refs:
            local_reader.get_manifest(allowed_ref)
        for forbidden_ref in excluded:
            with pytest.raises((FileNotFoundError, KeyError)):
                local_reader.get_manifest(forbidden_ref)
        scoped_cas_reports[label] = {
            "exported": report.exported_artifacts,
            "imported": imported.imported_artifacts,
            "allowed_refs": [ref.model_dump(mode="json") for ref in selected_refs],
            "excluded_refs_absent": True,
        }

    withdrawal = PolicyPackageMandate(
        record_type="withdrawal",
        mandate_id="withdraw-org-b-after-initial-review",
        party_id=party_b_id,
        package_ref=base_ref,
        policy_ref=base.policy_ref,
        scope=base.request.legal_scope,
        issued_at=evaluated_at + timedelta(hours=1),
        effective_from=(evaluated_at + timedelta(days=1)).date(),
        withdraws_ref=grant_b_ref,
    )
    withdrawal_ref = persist_policy_package_mandate(store, withdrawal)
    store.sign_artifact(
        withdrawal_ref,
        Ed25519Signer(party_b_key.private_key),
        signer_identity="l11-training-org-b",
    )
    after_withdrawal_request = PolicyPackageMandateRequest(
        source_package_ref=initial.result_ref,
        mandate_refs=(withdrawal_ref,),
        evaluated_at=evaluated_at + timedelta(days=1),
    )
    after_request_path = proof_root / "withdrawal-request.json"
    after_request_path.write_text(after_withdrawal_request.model_dump_json(indent=2))
    after_withdrawal = PolicyPackageMandatedRead.model_validate_json(
        run_cli("--request", after_request_path)
    )
    assert after_withdrawal.package == initial.package
    assert after_withdrawal.mandate_review.joint_stage == ()
    assert after_withdrawal.mandate_review.joint_status == "limited"
    assert not after_withdrawal.mandate_review.separately_executable
    after_a = next(
        row for row in after_withdrawal.mandate_review.parties if row.party_id == party_a_id
    )
    after_b = next(
        row for row in after_withdrawal.mandate_review.parties if row.party_id == party_b_id
    )
    assert after_a.status == "active" and after_a.basis_refs == a_reading.basis_refs
    assert after_b.status == "withdrawn" and after_b.basis_refs == ()
    after_ref_path = proof_root / "after-withdrawal-ref.json"
    after_ref_path.write_text(after_withdrawal.result_ref.model_dump_json(indent=2))
    with pytest.raises(ValueError, match="package_reader_request_edition_or_inputs_mismatch"):
        read_policy_package_party_view(
            store, after_withdrawal.result_ref, b_reader_ref, trust=trust
        )

    b_after_ref, _ = signed_reader(
        party_b_id,
        party_b_key,
        "l11-training-org-b",
        after_withdrawal.result_ref,
        evaluated_at + timedelta(days=1),
        "after-withdrawal-b",
    )
    with pytest.raises(ValueError, match="package_reader_party_mandate_not_current"):
        read_policy_package_party_view(
            store,
            after_withdrawal.result_ref,
            b_after_ref,
            trust=trust,
            now=evaluated_at + timedelta(days=1),
        )
    reverse_request = PolicyPackageMandateRequest(
        source_package_ref=reverse_ref,
        mandate_refs=(grant_a_ref, grant_b_ref),
        evaluated_at=evaluated_at,
    )
    reverse_mandated_ref = persist_mandated_policy_package(store, reverse_request, trust=trust)
    with pytest.raises(ValueError, match="package_mandate_exact_edition_mismatch"):
        read_mandated_policy_package(store, reverse_mandated_ref, trust=trust)
    assert (
        tuple((ref, store.get_signature_bytes(ref)) for ref, _ in original_signatures)
        == original_signatures
    )

    proof = {
        "source_package_ref": base_ref.model_dump(mode="json"),
        "source_policy_ref": base.policy_ref.model_dump(mode="json"),
        "mandate_profile_ref": profile_ref.model_dump(mode="json"),
        "registrar_identity": registrar_id,
        "party_ids": [party_a_id, party_b_id],
        "party_mandate_refs": [
            grant_a_ref.model_dump(mode="json"),
            grant_b_ref.model_dump(mode="json"),
        ],
        "initial_mandated_ref": initial.result_ref.model_dump(mode="json"),
        "initial_joint_stage": initial.mandate_review.joint_stage,
        "shared_policy_ref": base.policy_ref.model_dump(mode="json"),
        "party_views": [a_view.model_dump(mode="json"), b_view.model_dump(mode="json")],
        "scoped_cas": scoped_cas_reports,
        "withdrawal_ref": withdrawal_ref.model_dump(mode="json"),
        "post_withdrawal_ref": after_withdrawal.result_ref.model_dump(mode="json"),
        "post_withdrawal_party_status": {party_a_id: after_a.status, party_b_id: after_b.status},
        "reverse_order": reverse_read.full.active_plan_nodes,
        "forward_order": base.full.active_plan_nodes,
        "unchanged_party_signatures": True,
    }
    (proof_root / "independent-mandate-proof.json").write_text(json.dumps(proof, indent=2))


@pytest.mark.integration
def test_signed_grant_deadline_expires_only_dependent_branch_with_fresh_reader(
    tmp_path: Path,
) -> None:
    """Recompute a short signed deadline and reopen the still-active party's branch."""
    root, cas_root = _mandate_inputs(tmp_path, include_reverse=False)
    proof_root = Path(os.environ.get("POLISYOS_L1102_EVIDENCE_OUT", tmp_path / "l11-02-proof"))
    proof_root.mkdir(parents=True, exist_ok=True)
    store = FileSystemCAS(cas_root)
    base_trust = PolicyPackageTrust.model_validate_json((root / "trust.json").read_bytes())
    base_ref = ArtifactRef.model_validate_json((root / "capacity_dependency-ref.json").read_bytes())
    base = PolicyPackageRead.model_validate_json(
        (root / "capacity_dependency-read.json").read_bytes()
    )
    evaluated_at = datetime.now(UTC).replace(microsecond=0)
    later_at = evaluated_at + timedelta(days=1)
    starts_on = evaluated_at.date()
    expires_on = later_at.date()
    appointment_from = starts_on - timedelta(days=30)
    appointment_until = starts_on + timedelta(days=365)
    registrar_key = KeyPair.generate()
    party_a_key = KeyPair.generate()
    party_b_key = KeyPair.generate()
    registrar_id = "l11-window-registrar"
    party_a_id = "training-org-a"
    party_b_id = "training-org-b"
    profile = PackageMandateProfile(
        profile_id="l11-short-deadline-profile",
        appointments=(
            PackageMandateSigner(
                party_id=party_a_id,
                signer_identity="l11-window-org-a",
                public_key_pem=party_a_key.public_pem().decode("ascii"),
                scope=base.request.legal_scope,
                measures=("a", "c"),
                valid_from=appointment_from,
                valid_until=appointment_until,
                max_service_slots=80,
            ),
            PackageMandateSigner(
                party_id=party_b_id,
                signer_identity="l11-window-org-b",
                public_key_pem=party_b_key.public_pem().decode("ascii"),
                scope=base.request.legal_scope,
                measures=("b",),
                valid_from=appointment_from,
                valid_until=appointment_until,
                max_service_slots=40,
                required_order=(("a", "b"),),
            ),
        ),
    )
    profile_ref = persist_policy_package_mandate_profile(store, profile)
    store.sign_artifact(
        profile_ref,
        Ed25519Signer(registrar_key.private_key),
        signer_identity=registrar_id,
    )
    trust_data = base_trust.model_dump(mode="python")
    trust_data.update(
        mandate_profile_ref=profile_ref,
        mandate_profile_identity=registrar_id,
        mandate_profile_public_key_pem=registrar_key.public_pem().decode("ascii"),
    )
    trust = PolicyPackageTrust.model_validate(trust_data)

    def signed_grant(
        party_id: str,
        mandate_id: str,
        measures: tuple[str, ...],
        basis: tuple[ArtifactRef, ...],
        max_slots: int,
        order: tuple[tuple[str, str], ...],
        key: KeyPair,
        identity: str,
        valid_until: date,
    ) -> ArtifactRef:
        mandate = PolicyPackageMandate(
            record_type="grant",
            mandate_id=mandate_id,
            party_id=party_id,
            package_ref=base_ref,
            policy_ref=base.policy_ref,
            scope=base.request.legal_scope,
            measures=measures,
            valid_from=starts_on,
            valid_until=valid_until,
            max_service_slots=max_slots,
            required_order=order,
            basis_refs=basis,
            issued_at=evaluated_at,
            effective_from=starts_on,
        )
        ref = persist_policy_package_mandate(store, mandate)
        store.sign_artifact(ref, Ed25519Signer(key.private_key), signer_identity=identity)
        return ref

    grant_a_ref = signed_grant(
        party_a_id,
        "org-a-window-one",
        ("a", "c"),
        (base.request.legal_refs["a"], base.request.legal_refs["c"]),
        80,
        (),
        party_a_key,
        "l11-window-org-a",
        starts_on + timedelta(days=14),
    )
    original_b_ref = signed_grant(
        party_b_id,
        "org-b-window-original",
        ("b",),
        (base.request.legal_refs["b"],),
        40,
        (("a", "b"),),
        party_b_key,
        "l11-window-org-b",
        starts_on + timedelta(days=14),
    )
    initial_ref = persist_mandated_policy_package(
        store,
        PolicyPackageMandateRequest(
            source_package_ref=base_ref,
            mandate_refs=(grant_a_ref, original_b_ref),
            evaluated_at=evaluated_at,
        ),
        trust=trust,
    )
    short_b_ref = signed_grant(
        party_b_id,
        "org-b-window-short-replacement",
        ("b",),
        (base.request.legal_refs["b"],),
        40,
        (("a", "b"),),
        party_b_key,
        "l11-window-org-b",
        expires_on,
    )
    withdrawal = PolicyPackageMandate(
        record_type="withdrawal",
        mandate_id="org-b-withdraw-original-at-new-window",
        party_id=party_b_id,
        package_ref=base_ref,
        policy_ref=base.policy_ref,
        scope=base.request.legal_scope,
        issued_at=evaluated_at,
        effective_from=expires_on,
        withdraws_ref=original_b_ref,
    )
    withdrawal_ref = persist_policy_package_mandate(store, withdrawal)
    store.sign_artifact(
        withdrawal_ref,
        Ed25519Signer(party_b_key.private_key),
        signer_identity="l11-window-org-b",
    )
    revised_ref = persist_mandated_policy_package(
        store,
        PolicyPackageMandateRequest(
            source_package_ref=initial_ref,
            mandate_refs=(withdrawal_ref, short_b_ref),
            evaluated_at=later_at,
        ),
        trust=trust,
    )
    revised = read_mandated_policy_package(store, revised_ref, trust=trust)
    assert revised.predecessor_ref == initial_ref
    assert revised.package == base
    assert original_b_ref != short_b_ref
    assert expires_on < starts_on + timedelta(days=14)
    assert revised.mandate_review.evaluated_at == later_at
    assert revised.mandate_review.joint_stage == ()
    assert revised.mandate_review.joint_status == "limited"
    party_a = next(row for row in revised.mandate_review.parties if row.party_id == party_a_id)
    party_b = next(row for row in revised.mandate_review.parties if row.party_id == party_b_id)
    assert party_a.status == "active"
    assert party_a.basis_refs == (
        base.request.legal_refs["a"],
        base.request.legal_refs["c"],
    )
    assert party_b.status == "withdrawn" and party_b.basis_refs == ()
    assert not revised.mandate_review.separately_executable

    reader_request = PolicyPackageReaderRequest(
        package_ref=revised_ref,
        party_id=party_a_id,
        requested_at=later_at,
        expires_at=later_at + timedelta(hours=2),
        nonce="fresh-reader-after-b-window-change",
    )
    reader_ref = persist_policy_package_reader_request(store, reader_request)
    store.sign_artifact(
        reader_ref,
        Ed25519Signer(party_a_key.private_key),
        signer_identity="l11-window-org-a",
    )
    fresh_view = read_policy_package_party_view(
        store, revised_ref, reader_ref, trust=trust, now=later_at
    )
    assert fresh_view.party_status == "active"
    assert fresh_view.basis_refs == party_a.basis_refs
    assert fresh_view.joint_stage == ()

    proof = {
        "source_package_ref": base_ref.model_dump(mode="json"),
        "same_policy_ref": base.policy_ref.model_dump(mode="json"),
        "predecessor_ref": initial_ref.model_dump(mode="json"),
        "revised_ref": revised_ref.model_dump(mode="json"),
        "old_b_grant_ref": original_b_ref.model_dump(mode="json"),
        "short_b_grant_ref": short_b_ref.model_dump(mode="json"),
        "old_b_valid_until": (starts_on + timedelta(days=14)).isoformat(),
        "new_b_valid_until": expires_on.isoformat(),
        "evaluated_at": later_at.isoformat(),
        "withdrawal_ref": withdrawal_ref.model_dump(mode="json"),
        "party_status": {party_a_id: party_a.status, party_b_id: party_b.status},
        "fresh_reader_ref": reader_ref.model_dump(mode="json"),
        "fresh_reader_basis": [ref.model_dump(mode="json") for ref in fresh_view.basis_refs],
    }
    (proof_root / "grant-window-proof.json").write_text(json.dumps(proof, indent=2))
