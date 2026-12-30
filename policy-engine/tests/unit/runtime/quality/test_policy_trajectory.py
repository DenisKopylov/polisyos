"""Exercise the signed finite trajectory through the ordinary subprocess reader."""

from __future__ import annotations

import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from polisyos.core.artifacts import (
    ArtifactRef,
    Ed25519Signer,
    KeyPair,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    artifact_ref_identity_key,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
    validate_core_model_json_artifact,
)
from polisyos.core.contracts import (
    CompileRequest,
    ExecPlan,
    ExecuteRequest,
    FoundryExecConfig,
    FoundryInputBindingsRef,
    ProgramGraph,
)
from polisyos.data_forge.read_api.legal import LegalCitationTarget
from polisyos.foundry import compile as compile_foundry
from polisyos.foundry.execute import admit_execution_source, load_state_snapshot
from polisyos.ir.governance import (
    ORDERED_POLICY_SPEC_SCHEMA_VERSION,
    InterventionSpec,
    MechanismBinding,
    PolicySpec,
    ScheduleSpec,
)
from polisyos.ir.trinity import load_trinity_bundle_artifact, persist_trinity_bundle_artifact
from polisyos.runtime.quality.legal_action_applicability import (
    LegalActionTarget,
    execute_legal_action_applicability,
    persist_legal_action_rule,
    read_legal_action_applicability,
)
from polisyos.runtime.quality.policy_delivery_incidence import (
    DeliveryCapacityBucket,
    OperatorCapacityPool,
    OperatorCapacityRequest,
    PolicyDeliveryCapacity,
    allocate_operator_capacity,
    persist_policy_delivery_capacity,
    read_policy_delivery_capacity,
)
from polisyos.runtime.quality.policy_trajectory import (
    PolicyTrajectoryRead,
    PolicyTrajectoryRequest,
    PolicyTrajectoryTrust,
    TrajectoryAlternative,
    TrajectoryCohort,
    TrajectoryCommitment,
    TrajectoryHistory,
    TrajectoryObservation,
    TrajectorySwitch,
    execute_policy_trajectory,
    persist_trajectory_history,
    persist_trajectory_observation,
    read_policy_trajectory,
)
from polisyos.runtime.quality.temporal_policy_baseline import (
    execute_temporal_policy_baseline,
    read_temporal_policy_baseline,
)
from polisyos.runtime.quality.world_model_record import (
    load_world_model_record,
    world_model_artifact_views,
)
from polisyos.scientist.policy_design.schema import (
    PolicyCandidateSchema,
    TargetPopulationSpec,
    persist_policy_candidate_schema,
)
from tests._helpers.candidate_mechanism_registry import _produce_baseline
from tests._helpers.legal_action_applicability import (
    LEGAL_OWNER,
    LEGAL_SCOPE,
    build_legal_action_fixture,
)
from tests._helpers.legal_corpus_review import LegalCorpusFixture, make_legal_corpus_fixture

if TYPE_CHECKING:
    from pathlib import Path

    from polisyos.core.artifacts import FileSystemCAS
    from polisyos.runtime.quality.legal_action_applicability import LegalActionTrust
    from polisyos.runtime.quality.policy_trajectory import TrajectoryPlan
    from polisyos.runtime.quality.temporal_policy_baseline import TemporalPolicyBaselineRead

_START = date(2026, 1, 31)
_MIDDLE = date(2026, 2, 1)
_SWITCH = date(2026, 2, 2)
_SETTLEMENT = date(2026, 2, 3)
_END = _START + timedelta(days=365)
_EARLY = datetime(2026, 1, 31, 8, tzinfo=UTC)
_REVIEW = datetime(2026, 2, 1, 12, tzinfo=UTC)
_OBSERVER = "controlled-local-duty-observer"


def _compile_rollout(
    store: FileSystemCAS,
    baseline: TemporalPolicyBaselineRead,
    identifier: str,
    *,
    first_start: int = 0,
    second_start: int,
    last_channel: str,
    last_start: int = 2,
    second_channel: str = "counter",
    second_group: str = "standard",
    stop_after_pilot: bool = False,
) -> tuple[TrajectoryAlternative, ArtifactRef]:
    world = load_world_model_record(store, baseline.request.world_ref)
    views = world_model_artifact_views(world)
    plan = validate_core_model_json_artifact(ExecPlan, store, baseline.request.exec_plan_ref)
    graph = validate_core_model_json_artifact(ProgramGraph, store, plan.program_ref)
    ir = ensure_ir_artifact_store(store)
    template = load_trinity_bundle_artifact(ir, graph.ir_ref)
    actions = (
        ("a", "priority", first_start, "counter", ".125"),
        ("b", second_group, second_start, second_channel, ".25"),
        ("c", "residents", last_start, last_channel, ".375"),
    )
    if stop_after_pilot:
        actions = (("a", "priority", 1, "counter", ".125"),)
    policy = PolicySpec(
        schema_version=ORDERED_POLICY_SPEC_SCHEMA_VERSION,
        policy_id=identifier,
        global_schedule=ScheduleSpec(start_step=0, duration_steps=1) if stop_after_pilot else None,
        interventions=[
            InterventionSpec.model_validate(
                {
                    "intervention_id": action,
                    "kind": "tax_subsidy",
                    "target": {"kind": "predicate", "field": "id", "operator": "==", "value": 0},
                    "schedule": {"start_step": start, "duration_steps": 1},
                    "priority": priority,
                    "target_population_type": group,
                    "target_region_ids": ["north"],
                    "measurement_expectations": {"delivery_channel": channel},
                    "params": {"rate": Decimal(rate)},
                }
            )
            for priority, (action, group, start, channel, rate) in enumerate(actions)
        ],
        mechanism_bindings=[
            MechanismBinding(
                binding_id=f"{action}_rollout",
                mechanism_id="tax_subsidy",
                intervention_ids=[action],
            )
            for action, *_ in actions
        ],
    )
    trinity = template.model_copy(update={"policy_spec": policy})
    candidate = persist_policy_candidate_schema(
        store,
        PolicyCandidateSchema(
            candidate_id=identifier,
            trinity_bundle=trinity,
            target_population=TargetPopulationSpec(
                population_id=world.population_scope,
                description="Selected local duty roster serving three observed cohorts.",
            ),
        ),
        inputs=[
            input_ref_from_artifact_ref(views.data_snapshot_ref, role="world_model_data_snapshot"),
            input_ref_from_artifact_ref(views.registry_bundle_ref, role="world_model_registry"),
        ],
        return_selected_profile=True,
    )
    trinity_ref = persist_trinity_bundle_artifact(
        ir, trinity, inputs=[input_ref_from_artifact_ref(candidate, role="policy_candidate")]
    )
    compiled = compile_foundry(
        store,
        CompileRequest(
            input_kind="trinity",
            policy_ref=trinity_ref,
            registry_bundle_ref=views.registry_bundle_ref,
            return_selected_profile=True,
        ),
    )
    assert compiled.ok and compiled.exec_plan_ref, compiled.notes
    return (
        TrajectoryAlternative(
            id=identifier,
            channels={action: channel for action, _, _, channel, _ in actions},
            execution=ExecuteRequest(
                exec_plan_ref=compiled.exec_plan_ref,
                registry_bundle_ref=views.registry_bundle_ref,
                input_bindings_ref=FoundryInputBindingsRef.model_validate(
                    views.input_bindings_ref.model_dump(mode="python")
                ),
                exec_config=FoundryExecConfig(max_steps=1, seed=23, deterministic=True),
                return_selected_profile=True,
            ),
        ),
        ArtifactRef.model_validate(trinity_ref.model_dump()),
    )


def _sign(store: FileSystemCAS, key: KeyPair, ref: ArtifactRef) -> ArtifactRef:
    store.sign_artifact(ref, Ed25519Signer(key.private_key), signer_identity=_OBSERVER)
    return ref


def _persist_v1_trajectory_fixture(
    store: FileSystemCAS,
    history: TrajectoryHistory,
    alternatives: tuple[TrajectoryAlternative, ...],
    *,
    initial_id: str,
    observer: KeyPair,
    trust: PolicyTrajectoryTrust,
    as_of: datetime = _EARLY,
) -> tuple[ArtifactRef, PolicyTrajectoryTrust]:
    """Persist an original v1 trajectory receipt over a v1 capacity and signed history."""
    capacity = read_policy_delivery_capacity(store, history.capacity_ref)
    if capacity.operator_pools:
        raise ValueError("trajectory_v1_fixture_requires_no_shared_capacity_pools")
    legacy_capacity = store.put_json(
        {
            "case_id": capacity.case_id,
            "district": capacity.district,
            "revision": f"{capacity.revision}-v1-fixture",
            "evidence_status": capacity.evidence_status,
            "unit": capacity.unit,
            "buckets": [
                {
                    "start_on": bucket.start_on.isoformat(),
                    "until_on": bucket.until_on.isoformat(),
                    "channel": bucket.channel,
                    "slots": bucket.slots,
                    "incumbent_slots": bucket.incumbent_slots,
                    "operator_minutes_per_delivery": bucket.operator_minutes_per_delivery,
                }
                for bucket in capacity.buckets
            ],
        },
        PutOptions(
            kind="runtime.quality.policy_delivery_capacity",
            media_type="application/json",
            producer=ProducerInfo(
                component="polisyos.runtime.quality.policy_delivery_incidence",
                version="policy-delivery-incidence.v1",
            ),
            schema=SchemaInfo(
                name="polisyos.runtime.quality.policy_delivery_capacity", version="1.0"
            ),
            inputs=[],
        ),
        return_selected_profile=True,
    )
    legacy_history = history.model_copy(update={"capacity_ref": legacy_capacity})
    history_ref = _sign(store, observer, persist_trajectory_history(store, legacy_history))
    legacy_trust = trust.model_copy(update={"history_key_pem": observer.public_pem().decode()})
    request = PolicyTrajectoryRequest(
        history_ref=history_ref,
        as_of=as_of,
        initial_id=initial_id,
        alternatives=alternatives,
    )
    v2_ref = execute_policy_trajectory(store, request, trust=legacy_trust)
    v2_payload = load_core_json_artifact(store, v2_ref)
    v2_payload.pop("rule_version", None)
    v2_payload["request"].pop("required_delivery_capacities", None)
    v2_payload["projection"].pop("rule_version", None)
    for plan in (
        *v2_payload["projection"]["plans"],
        v2_payload["projection"]["selected_path"],
    ):
        plan.pop("required_delivery_capacities", None)
        for day in plan["calendar"]:
            day.pop("available_operator_minutes", None)
            day.pop("operator_pool_usage", None)
    receipt_inputs = list(store.get_manifest(v2_ref).inputs)
    ref = store.put_json(
        v2_payload,
        PutOptions(
            kind="runtime.quality.policy_trajectory",
            media_type="application/json",
            producer=ProducerInfo(
                component="polisyos.runtime.quality.policy_trajectory", version="1.0"
            ),
            schema=SchemaInfo(name="polisyos.runtime.quality.policy_trajectory", version="1.0"),
            inputs=receipt_inputs,
        ),
        return_selected_profile=True,
    )
    return ref, legacy_trust


def _cli(
    root: Path,
    store: FileSystemCAS,
    trust_path: Path,
    payload: PolicyTrajectoryRequest | ArtifactRef,
    name: str,
) -> PolicyTrajectoryRead:
    mode = "request" if isinstance(payload, PolicyTrajectoryRequest) else "read"
    body = root / f"{name}.{mode}.json"
    body.write_text(payload.model_dump_json(indent=2) + "\n", encoding="utf-8")
    process = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "tools.ops_runners.runtime_cli",
            "scientist",
            "compare-policy-trajectories",
            "--cas-root",
            str(store.root),
            "--trust",
            str(trust_path),
            "--" + mode,
            str(body),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    (root / f"{name}.stderr.txt").write_text(process.stderr, encoding="utf-8")
    assert process.returncode == 0, process.stderr
    (root / f"{name}.output.json").write_text(process.stdout, encoding="utf-8")
    return PolicyTrajectoryRead.model_validate_json(process.stdout)


def _replay_signature(read: PolicyTrajectoryRead) -> dict[str, object]:
    """Compare replayed evidence while omitting evaluator wall-clock measurements."""
    payload = read.model_dump(mode="json")
    run = payload["alternative_comparison"]["run"]
    run.pop("elapsed_ns")
    for trial in run["trials"]:
        trial.pop("duration_ns")
        trial.pop("completed_ns")
    return payload


def _controlled_history(
    store: FileSystemCAS, baseline: TemporalPolicyBaselineRead, baseline_ref: ArtifactRef
) -> TrajectoryHistory:
    capacity = persist_policy_delivery_capacity(
        store,
        PolicyDeliveryCapacity(
            case_id=baseline.case_id,
            district=baseline.request.scope.district,
            revision="selected-counter-and-remote-roster",
            buckets=tuple(
                DeliveryCapacityBucket(
                    start_on=day,
                    until_on=day + timedelta(days=1),
                    channel=channel,
                    slots=gross,
                    incumbent_slots=incumbents,
                    operator_minutes_per_delivery=minutes,
                    available_operator_minutes=(gross - incumbents) * minutes,
                )
                for day in (_START, _MIDDLE, _SWITCH)
                for channel, gross, incumbents, minutes in (
                    ("counter", 12, 2, 15),
                    ("remote", 7, 0, 5),
                )
            ),
        ),
    )
    return TrajectoryHistory(
        case_id=baseline.case_id,
        scope=baseline.request.scope,
        jurisdiction=LEGAL_SCOPE.jurisdiction,
        start_on=_START,
        until_on=_END,
        complete_through=_END - timedelta(days=1),
        available_at=_EARLY - timedelta(days=1),
        currency=baseline.currency_unit,
        world_ref=baseline.request.world_ref,
        capacity_ref=capacity,
        capacity_basis="observed_local_ledger",
        incumbent_ref=baseline_ref,
        cohorts=tuple(
            TrajectoryCohort(
                id=action,
                release_action=action,
                group=group,
                territory="north",
                people=people,
                eligible_on=_MIDDLE if action == "c" else ready,
                first_ready_on=ready,
                due_on=due,
            )
            for action, group, people, ready, due in (
                ("a", "priority", 8, _START, _START),
                ("b", "standard", 6, _START, _MIDDLE),
                ("c", "residents", 7, _SWITCH, _SWITCH),
            )
        ),
        commitments=(
            TrajectoryCommitment(
                id="incumbent-vendor",
                group="resident",
                incurred_on=_START - timedelta(days=1),
                due_on=_SWITCH,
                amount_minor=1200,
            ),
            TrajectoryCommitment(
                id="second-shift",
                group="standard",
                release_action="b",
                due_on=_SETTLEMENT,
                amount_minor=500,
            ),
        ),
        maximum_wait_days=0,
        signal_id="independent-counter-pressure",
        switch_requirement_id="notice_rule",
        switch_purpose=LEGAL_SCOPE.purpose,
        switch_recipient=LEGAL_SCOPE.recipient,
        switch_audience=LEGAL_SCOPE.audience,
        change_cost_minor=200,
    )


def _full_path(path: TrajectoryPlan) -> tuple[tuple, ...]:
    return tuple(
        (
            row.on,
            row.started_actions,
            tuple((part.cohort_id, part.channel, part.people) for part in row.delivery),
            row.waiting_people,
            row.used_slots,
            row.operator_minutes,
            row.cost_minor,
        )
        for row in path.calendar[:4]
    )


def _assert_wait_limit_on_unserved_tail(
    store: FileSystemCAS,
    history: TrajectoryHistory,
    observer: KeyPair,
    trust: PolicyTrajectoryTrust,
    mass: TrajectoryAlternative,
    staged: TrajectoryAlternative,
) -> None:
    """An unserved queue can exceed its wait limit before the service deadline."""
    capacity_ref = persist_policy_delivery_capacity(
        store,
        PolicyDeliveryCapacity(
            case_id=history.case_id,
            district=history.scope.district,
            revision="fully-reserved-counter",
            buckets=tuple(
                DeliveryCapacityBucket(
                    start_on=day,
                    until_on=day + timedelta(days=1),
                    channel="counter",
                    slots=2,
                    incumbent_slots=2,
                )
                for day in (_START, _MIDDLE, _SWITCH)
            ),
        ),
    )
    cohorts = tuple(
        row.model_copy(
            update={
                "first_ready_on": _START if row.release_action == "b" else _SWITCH,
                "due_on": _END,
            }
        )
        for row in history.cohorts
    )
    tail = history.model_copy(
        update={
            "until_on": _SETTLEMENT,
            "complete_through": _SWITCH,
            "capacity_ref": capacity_ref,
            "commitments": (),
            "cohorts": cohorts,
            "maximum_wait_days": 1,
        }
    )
    selected = _sign(store, observer, persist_trajectory_history(store, tail))
    request = PolicyTrajectoryRequest(
        history_ref=selected,
        as_of=_EARLY,
        initial_id=mass.id,
        alternatives=(mass, staged),
    )
    result = execute_policy_trajectory(store, request, trust=trust)
    replay = read_policy_trajectory(store, result, trust=trust)
    early, later = replay.plans
    assert [day.waiting_people for day in early.calendar] == [6, 6, 21]
    assert [day.waiting_people for day in later.calendar] == [0, 6, 21]
    assert all(not day.delivery for plan in replay.plans for day in plan.calendar)
    assert early.maximum_observed_wait_days == 2
    assert early.plan_status == replay.selected_path.plan_status == "infeasible"
    assert "waiting_or_access_limit_exceeded" in early.limitations
    assert later.maximum_observed_wait_days == 1
    assert later.plan_status == "conditional"
    assert "waiting_or_access_limit_exceeded" not in later.limitations
    assert "unserved_cohort_tail" in later.limitations

    # The elapsed age is known at the opening of day three, even if its
    # capacity row was lost. A missing row is not evidence of zero slots.
    capacity = read_policy_delivery_capacity(store, capacity_ref)
    gap_ref = persist_policy_delivery_capacity(
        store, capacity.model_copy(update={"buckets": capacity.buckets[:-1]})
    )
    gap = tail.model_copy(update={"capacity_ref": gap_ref})
    gap_history = _sign(store, observer, persist_trajectory_history(store, gap))
    gap_request = request.model_copy(update={"history_ref": gap_history})
    gap_result = execute_policy_trajectory(store, gap_request, trust=trust)
    with_gap = read_policy_trajectory(store, gap_result, trust=trust)
    assert with_gap.selected_path.maximum_observed_wait_days == 2
    assert with_gap.selected_path.plan_status == "infeasible"
    assert "delivery_bucket_unestablished" in with_gap.selected_path.limitations
    assert "waiting_or_access_limit_exceeded" in with_gap.selected_path.limitations
    assert with_gap.plans[1].plan_status == "conditional"
    assert "delivery_bucket_unestablished" in with_gap.plans[1].limitations

    # Earlier loss makes later queue ages conditional: the missing service
    # could have cleared the waiting cohort. No service is invented in the ledger.
    early_gap_ref = persist_policy_delivery_capacity(
        store, capacity.model_copy(update={"buckets": capacity.buckets[1:]})
    )
    early_gap = tail.model_copy(update={"capacity_ref": early_gap_ref})
    early_gap_history = _sign(store, observer, persist_trajectory_history(store, early_gap))
    early_request = request.model_copy(update={"history_ref": early_gap_history})
    early_ref = execute_policy_trajectory(store, early_request, trust=trust)
    uncertain = read_policy_trajectory(store, early_ref, trust=trust).selected_path
    assert uncertain.maximum_observed_wait_days == 0
    assert uncertain.plan_status == "conditional"
    assert "delivery_bucket_unestablished" in uncertain.limitations
    assert "waiting_or_access_limit_exceeded" not in uncertain.limitations
    assert all(not day.delivery for day in uncertain.calendar)


def _assert_four_week_capacity(
    tmp_path: Path,
    trust_path: Path,
    store: FileSystemCAS,
    baseline: TemporalPolicyBaselineRead,
    history: TrajectoryHistory,
    observer: KeyPair,
    trust: PolicyTrajectoryTrust,
    mass: TrajectoryAlternative,
) -> None:
    """Total spare capacity cannot cover a peak before a later release."""
    shared_mass, _ = _compile_rollout(
        store,
        baseline,
        "simultaneous_shared_pool",
        second_start=0,
        last_channel="counter",
        second_channel="remote",
    )
    deferred, _ = _compile_rollout(
        store,
        baseline,
        "second_week_shared_pool",
        second_start=7,
        last_channel="counter",
        second_channel="remote",
    )
    last = _START + timedelta(days=27)
    cohorts = tuple(
        row.model_copy(
            update={
                "first_ready_on": _START + timedelta(days=14 if row.id == "c" else 0),
                "due_on": last,
            }
        )
        for row in history.cohorts
    )

    def replay(
        *,
        missing_week: bool,
        staff_capacity_missing: bool = False,
        contest_first_day: bool = False,
    ) -> PolicyTrajectoryRead:
        capacity = PolicyDeliveryCapacity(
            case_id=history.case_id,
            district=history.scope.district,
            revision="four-weeks",
            buckets=tuple(
                DeliveryCapacityBucket(
                    start_on=_START + timedelta(days=i),
                    until_on=_START + timedelta(days=i + 1),
                    channel="counter",
                    slots={0: 14, 1: 8 if contest_first_day else 0, 7: 6, 14: 7, 21: 14}.get(i, 0),
                    operator_minutes_per_delivery=60,
                    available_operator_minutes=None,
                    operator_pool_id=None if staff_capacity_missing else "district-operators",
                    operator_allocation_priority=(None if staff_capacity_missing else 0),
                )
                for i in range(28)
                if not (missing_week and 7 <= i < 14)
            )
            + tuple(
                DeliveryCapacityBucket(
                    start_on=_START + timedelta(days=i),
                    until_on=_START + timedelta(days=i + 1),
                    channel="remote",
                    slots={0: 6, 1: 6 if contest_first_day else 0, 7: 6}.get(i, 0),
                    operator_minutes_per_delivery=60,
                    available_operator_minutes=None,
                    operator_pool_id=None if staff_capacity_missing else "district-operators",
                    operator_allocation_priority=(
                        None if staff_capacity_missing else 0 if contest_first_day else 1
                    ),
                )
                for i in range(28)
                if not (missing_week and 7 <= i < 14)
            ),
            operator_pools=(
                ()
                if staff_capacity_missing
                else tuple(
                    OperatorCapacityPool(
                        pool_id="district-operators",
                        start_on=_START + timedelta(days=i),
                        until_on=_START + timedelta(days=i + 1),
                        available_minutes={
                            0: 600,
                            1: 840 if contest_first_day else 0,
                            7: 360,
                            14: 420,
                            21: 840,
                        }.get(i, 0),
                    )
                    for i in range(28)
                    if not (missing_week and 7 <= i < 14)
                )
            ),
        )
        ledger = history.model_copy(
            update={
                "capacity_ref": persist_policy_delivery_capacity(store, capacity),
                "complete_through": last,
                "until_on": last + timedelta(days=1),
                "cohorts": cohorts,
                "commitments": (),
                "maximum_wait_days": 2,
            }
        )
        request = PolicyTrajectoryRequest(
            history_ref=_sign(store, observer, persist_trajectory_history(store, ledger)),
            as_of=_EARLY,
            initial_id=shared_mass.id,
            alternatives=(shared_mass, deferred),
            required_delivery_capacities=("service_slot", "operator_minute"),
        )
        result = execute_policy_trajectory(store, request, trust=trust)
        return read_policy_trajectory(store, result, trust=trust)

    full = replay(missing_week=False)
    partial = replay(missing_week=True)
    unknown_staff = replay(missing_week=False, staff_capacity_missing=True)
    # Equal priority across two channels cannot justify choosing the ten
    # recipients on day one. All fourteen can be served on day two.
    contested, unaffected = replay(missing_week=False, contest_first_day=True).plans
    assert contested.plan_status == "conditional"
    assert "operator_pool_allocation_unestablished" in contested.limitations
    assert "waiting_or_access_limit_exceeded" not in contested.limitations
    assert not contested.calendar[0].delivery
    assert contested.calendar[0].waiting_people == 14
    usage = contested.calendar[0].operator_pool_usage[0]
    assert usage.allocation_status == "not_established"
    assert usage.used_minutes == 0 and usage.queued_people == 14
    assert sum(item.people for item in contested.calendar[1].delivery) == 14
    assert contested.calendar[1].operator_pool_usage[0].used_minutes == 840
    assert unaffected.plan_status == "feasible"
    assert full.capacity_ref != partial.capacity_ref
    assert full.result_ref != partial.result_ref
    # Reopen both versions out of order after the second week was removed.
    # A fresh process must recover the exact ledger selected by each receipt.
    missing = _cli(tmp_path, store, trust_path, partial.result_ref, "week-two-missing")
    complete = _cli(tmp_path, store, trust_path, full.result_ref, "four-weeks-original")
    assert _replay_signature(missing) == _replay_signature(partial)
    assert _replay_signature(complete) == _replay_signature(full)
    immediate, staged = complete.plans
    assert len(immediate.calendar) == len(staged.calendar) == 28
    assert immediate.total_available_slots == staged.total_available_slots == 53
    assert cohorts[0].people * 60 == 480
    assert cohorts[1].people * 60 == 360
    assert cohorts[0].people * 60 + cohorts[1].people * 60 == 840
    assert immediate.plan_status == "infeasible"
    assert immediate.maximum_observed_wait_days == 7
    assert staged.plan_status == "feasible"
    assert staged.maximum_observed_wait_days == 0
    assert staged.calendar[7].started_actions == ("b",)
    assert staged.calendar[0].available_operator_minutes == 600
    assert staged.calendar[7].available_operator_minutes == 360
    assert staged.calendar[7].operator_minutes == 360
    assert immediate.calendar[0].operator_minutes == 600
    assert immediate.calendar[7].operator_minutes == 240
    assert immediate.calendar[0].operator_pool_usage[0].used_minutes == 600
    assert immediate.calendar[0].operator_pool_usage[0].queued_people == 4
    assert staged.calendar[7].operator_pool_usage[0].used_minutes == 360
    assert sum(day.used_slots for day in staged.calendar) == 21
    overloaded, unverified = missing.plans
    assert overloaded.plan_status == "infeasible"
    assert unverified.plan_status == "conditional"
    assert "delivery_bucket_unestablished" in unverified.limitations
    assert "waiting_or_access_limit_exceeded" not in unverified.limitations
    unknown_staged = unknown_staff.plans[1]
    assert unknown_staged.plan_status == "conditional"
    assert "operator_capacity_unestablished" in unknown_staged.limitations

    # Reuse the same real Foundry and trajectory path for the 41-place,
    # 28-day comparison, with every release on the counter channel.
    immediate_41, _ = _compile_rollout(
        store,
        baseline,
        "simultaneous_41_places",
        second_start=0,
        last_channel="counter",
        second_channel="counter",
    )
    staged_41, _ = _compile_rollout(
        store,
        baseline,
        "second_week_41_places",
        second_start=7,
        last_channel="counter",
        second_channel="counter",
    )

    def replay_41(*, missing_week: bool) -> PolicyTrajectoryRead:
        capacity_41 = PolicyDeliveryCapacity(
            case_id=history.case_id,
            district=history.scope.district,
            revision="41-places-28-days",
            buckets=tuple(
                DeliveryCapacityBucket(
                    start_on=_START + timedelta(days=day),
                    until_on=_START + timedelta(days=day + 1),
                    channel="counter",
                    slots={0: 8, 7: 6, 14: 7, 21: 20}.get(day, 0),
                    operator_minutes_per_delivery=15,
                )
                for day in range(28)
                if not (missing_week and 7 <= day < 14)
            ),
        )
        one_channel_history = history.model_copy(
            update={
                "capacity_ref": persist_policy_delivery_capacity(store, capacity_41),
                "complete_through": _START + timedelta(days=27),
                "until_on": _START + timedelta(days=28),
                "cohorts": cohorts,
                "commitments": (),
                "maximum_wait_days": 2,
            }
        )
        request = PolicyTrajectoryRequest(
            history_ref=_sign(
                store, observer, persist_trajectory_history(store, one_channel_history)
            ),
            as_of=_EARLY,
            initial_id=immediate_41.id,
            alternatives=(immediate_41, staged_41),
        )
        result_ref = execute_policy_trajectory(store, request, trust=trust)
        return read_policy_trajectory(store, result_ref, trust=trust)

    full_41 = replay_41(missing_week=False)
    immediate_41_plan, staged_41_plan = full_41.plans
    assert immediate_41_plan.total_available_slots == staged_41_plan.total_available_slots == 41
    assert immediate_41_plan.maximum_observed_wait_days == 7
    assert staged_41_plan.maximum_observed_wait_days == 0
    assert full_41.selected_id == immediate_41.id
    comparison = full_41.alternative_comparison
    assert comparison.action_selection_claim == "none"
    assert comparison.frontier_ids == (staged_41.id,)
    assert comparison.native_result_refs == {
        immediate_41.id: immediate_41_plan.native_result_ref,
        staged_41.id: staged_41_plan.native_result_ref,
    }
    trials = {row.candidate_id: row for row in comparison.run.trials}
    assert trials[immediate_41.id].status == "infeasible"
    assert trials[staged_41.id].status == "feasible"
    assert trials[immediate_41.id].model_values[comparison.model_id]["maximum_queue_wait_days"] == 7
    assert trials[staged_41.id].model_values[comparison.model_id]["maximum_queue_wait_days"] == 0
    assert trials[staged_41.id].model_values[comparison.model_id]["completed_by_due_people"] == 21

    incomplete_41 = replay_41(missing_week=True)
    incomplete_comparison = incomplete_41.alternative_comparison
    incomplete_trials = {row.candidate_id: row for row in incomplete_comparison.run.trials}
    assert incomplete_trials[staged_41.id].status == "limited"
    assert staged_41.id not in incomplete_comparison.frontier_ids
    assert incomplete_comparison.frontier_ids == ()

    trust_path = tmp_path / "trajectory-comparison-trust.json"
    trust_path.write_text(trust.model_dump_json(), encoding="utf-8")
    fresh = _cli(
        tmp_path,
        store,
        trust_path,
        full_41.result_ref,
        "four-week-41-place-comparison",
    )
    fresh_comparison = fresh.alternative_comparison
    fresh_trials = {row.candidate_id: row for row in fresh_comparison.run.trials}
    assert fresh.selected_id == immediate_41.id
    assert fresh_comparison.frontier_ids == (staged_41.id,)
    assert fresh_comparison.native_result_refs == comparison.native_result_refs
    assert {candidate_id: trial.model_values for candidate_id, trial in fresh_trials.items()} == {
        candidate_id: trial.model_values for candidate_id, trial in trials.items()
    }


def test_shared_operator_capacity_refuses_equal_priority_cut() -> None:
    """A shared pool never invents which equal-priority channel receives the last minutes."""
    requests = tuple(
        OperatorCapacityRequest(
            item=channel,
            channel=channel,
            minutes=60,
            priority=0,
            ready_on=_START,
            stable_id=channel,
        )
        for channel in ("counter", "remote")
    )
    allocation = allocate_operator_capacity(60, requests)
    assert allocation.served == ()
    assert allocation.queued == requests
    assert allocation.used_minutes == 0
    assert not allocation.priority_established


def test_shared_operator_capacity_spends_one_budget_across_channels() -> None:
    """A declared channel priority makes one 60-minute pool allocate deterministically."""
    requests = tuple(
        OperatorCapacityRequest(
            item=channel,
            channel=channel,
            minutes=60,
            priority=priority,
            ready_on=_START,
            stable_id=channel,
        )
        for channel, priority in (("counter", 0), ("remote", 1))
    )
    allocation = allocate_operator_capacity(60, requests)
    assert tuple(row.item for row in allocation.served) == ("counter",)
    assert tuple(row.item for row in allocation.queued) == ("remote",)
    assert allocation.used_minutes == 60
    assert allocation.priority_established


def test_independent_operator_pools_keep_separate_budgets() -> None:
    """Separate channel pools can each use their own minute budget."""
    allocations = tuple(
        allocate_operator_capacity(
            60,
            (
                OperatorCapacityRequest(
                    item=channel,
                    channel=channel,
                    minutes=60,
                    priority=None,
                    ready_on=_START,
                    stable_id=channel,
                ),
            ),
        )
        for channel in ("counter", "remote")
    )
    assert tuple(row.used_minutes for row in allocations) == (60, 60)
    assert all(len(row.served) == 1 and row.priority_established for row in allocations)


def test_selected_trajectory_has_a_qualified_future_only_switch(tmp_path: Path) -> None:
    """Traverse all selected arms, then change actual observation and authority conditions."""
    store, opening_ref, incumbent_trust = _produce_baseline(tmp_path, (8.0, 16.0), "counter")
    initial_baseline = read_temporal_policy_baseline(store, opening_ref, trust=incumbent_trust)
    baseline_ref = execute_temporal_policy_baseline(
        store,
        initial_baseline.request.model_copy(update={"until_on": _END}),
        trust=incumbent_trust,
    )
    baseline = read_temporal_policy_baseline(store, baseline_ref, trust=incumbent_trust)
    mass, _ = _compile_rollout(
        store, baseline, "simultaneous", second_start=0, last_channel="counter"
    )
    staged, staged_source = _compile_rollout(
        store, baseline, "staged", second_start=1, last_channel="counter"
    )
    adapted, adapted_source = _compile_rollout(
        store, baseline, "adapted", second_start=1, last_channel="remote"
    )
    reversed_order, _ = _compile_rollout(
        store,
        baseline,
        "reversed_order",
        first_start=1,
        second_start=0,
        last_channel="counter",
    )
    stopped, _ = _compile_rollout(
        store,
        baseline,
        "stop_after_pilot",
        second_start=1,
        last_channel="counter",
        stop_after_pilot=True,
    )
    history = _controlled_history(store, baseline, baseline_ref)
    observer = KeyPair.generate()
    history_ref = _sign(store, observer, persist_trajectory_history(store, history))
    observation = TrajectoryObservation(
        history_ref=history_ref,
        source_kind="observation",
        signal_id=history.signal_id,
        measured_at=_EARLY - timedelta(hours=1),
        received_at=_REVIEW - timedelta(hours=4),
        verified_at=_REVIEW - timedelta(hours=3),
        lower=72,
        upper=76,
    )
    observation_ref = _sign(store, observer, persist_trajectory_observation(store, observation))
    switch_target = LegalActionTarget(
        step_id="c", policy_ref=adapted_source, requirement_id="notice_rule", scope=LEGAL_SCOPE
    )
    neighbor = switch_target.model_copy(update={"policy_ref": staged_source})
    legal = build_legal_action_fixture(
        store,
        targets=(switch_target, neighbor),
        as_of=_SWITCH,
        known_at=_REVIEW,
        tmp_path=tmp_path / "controlled-legal-sources",
    )
    trust = PolicyTrajectoryTrust(
        incumbent=incumbent_trust,
        legal=legal.trust,
        history_owner=_OBSERVER,
        history_key_pem=observer.public_pem().decode(),
    )
    legacy_ref, legacy_trust = _persist_v1_trajectory_fixture(
        store,
        history,
        (mass, staged),
        initial_id=mass.id,
        observer=observer,
        trust=trust,
    )
    legacy = read_policy_trajectory(store, legacy_ref, trust=legacy_trust)
    legacy_payload = load_core_json_artifact(store, legacy_ref)
    assert legacy.rule_version == "policy-trajectory.v1"
    assert legacy.alternative_comparison.action_selection_claim == "none"
    assert set(legacy.alternative_comparison.native_result_refs) == {mass.id, staged.id}
    assert "rule_version" not in legacy_payload
    assert "required_delivery_capacities" not in legacy_payload["request"]
    assert "rule_version" not in legacy_payload["projection"]
    assert "required_delivery_capacities" not in legacy_payload["projection"]["selected_path"]
    assert all(
        "available_operator_minutes" not in day and "operator_pool_usage" not in day
        for day in legacy_payload["projection"]["selected_path"]["calendar"]
    )
    legacy_dump = legacy.model_dump(mode="json")
    assert "required_delivery_capacities" not in legacy_dump["request"]
    assert "required_delivery_capacities" not in legacy_dump["selected_path"]
    assert all(
        "available_operator_minutes" not in day and "operator_pool_usage" not in day
        for day in legacy_dump["selected_path"]["calendar"]
    )

    receipt_inputs = list(store.get_manifest(legacy_ref).inputs)
    forged_v1_projection = load_core_json_artifact(store, legacy_ref)
    forged_v1_projection["projection"]["selected_path"]["calendar"][0]["operator_pool_usage"] = []
    forged_v1_ref = store.put_json(
        forged_v1_projection,
        PutOptions(
            kind="runtime.quality.policy_trajectory",
            media_type="application/json",
            producer=ProducerInfo(
                component="polisyos.runtime.quality.policy_trajectory", version="1.0"
            ),
            schema=SchemaInfo(name="polisyos.runtime.quality.policy_trajectory", version="1.0"),
            inputs=receipt_inputs,
        ),
        return_selected_profile=True,
    )
    with pytest.raises(ValueError, match="trajectory_v1_receipt_shape_invalid"):
        read_policy_trajectory(store, forged_v1_ref, trust=legacy_trust)

    # This exact history was signed once above. Reuse its immutable receipt.
    v2_capacity_history_ref = history_ref
    wrong_capacity_payload = load_core_json_artifact(store, legacy_ref)
    wrong_capacity_payload["request"]["history_ref"] = v2_capacity_history_ref.model_dump(
        mode="json"
    )
    wrong_capacity_inputs = [
        input_ref_from_artifact_ref(v2_capacity_history_ref, role="history"),
        *receipt_inputs[1:],
    ]
    wrong_capacity_ref = store.put_json(
        wrong_capacity_payload,
        PutOptions(
            kind="runtime.quality.policy_trajectory",
            media_type="application/json",
            producer=ProducerInfo(
                component="polisyos.runtime.quality.policy_trajectory", version="1.0"
            ),
            schema=SchemaInfo(name="polisyos.runtime.quality.policy_trajectory", version="1.0"),
            inputs=wrong_capacity_inputs,
        ),
        return_selected_profile=True,
    )
    with pytest.raises(ValueError, match="trajectory_v1_capacity_version_not_admitted"):
        read_policy_trajectory(store, wrong_capacity_ref, trust=legacy_trust)
    _assert_wait_limit_on_unserved_tail(store, history, observer, trust, mass, staged)
    trust_path = tmp_path / "trust.json"
    trust_path.write_text(trust.model_dump_json(indent=2) + "\n", encoding="utf-8")
    _assert_four_week_capacity(
        tmp_path, trust_path, store, baseline, history, observer, trust, mass
    )
    order_comparison_request = PolicyTrajectoryRequest(
        history_ref=history_ref,
        as_of=_EARLY,
        alternatives=(staged, reversed_order),
        initial_id=staged.id,
    )
    order_comparison = _cli(
        tmp_path, store, trust_path, order_comparison_request, "action-order-comparison"
    )
    forward, reverse = order_comparison.plans
    assert forward.total_available_slots == reverse.total_available_slots == 51
    assert forward.incurred_cost_minor == reverse.incurred_cost_minor
    assert forward.calendar[0].started_actions == ("a",)
    assert forward.calendar[1].started_actions == ("b",)
    assert reverse.calendar[0].started_actions == ("b",)
    assert reverse.calendar[1].started_actions == ("a",)
    assert len(forward.calendar[0].delivery) == 1
    assert forward.calendar[0].delivery[0].cohort_id == "a"
    assert forward.calendar[0].delivery[0].people == 8
    assert len(reverse.calendar[0].delivery) == 1
    assert reverse.calendar[0].delivery[0].cohort_id == "b"
    assert reverse.calendar[0].delivery[0].people == 6
    assert forward.plan_status == "feasible"
    assert forward.timely_access_by_group == {
        "priority": (8, 8),
        "standard": (6, 6),
        "residents": (7, 7),
    }
    assert reverse.plan_status == "infeasible"
    assert reverse.limitations == ("waiting_or_access_limit_exceeded",)
    assert reverse.timely_access_by_group == {
        "priority": (0, 8),
        "standard": (6, 6),
        "residents": (7, 7),
    }
    assert (
        _cli(tmp_path, store, trust_path, order_comparison.result_ref, "fresh-order-comparison")
        == order_comparison
    )
    opening = PolicyTrajectoryRequest(
        history_ref=history_ref,
        as_of=_EARLY,
        alternatives=(mass, staged, adapted, stopped),
        initial_id="staged",
        switching=TrajectorySwitch(
            target_id="adapted",
            earliest_on=_SWITCH,
            decision_deadline=_REVIEW + timedelta(hours=11),
            threshold=70,
        ),
        observation_refs=(observation_ref,),
        legal_ref=legal.ref,
    )
    first = _cli(tmp_path, store, trust_path, opening, "opening")
    first_payload = load_core_json_artifact(store, first.result_ref)
    assert first.rule_version == "policy-trajectory.v2"
    assert first_payload["rule_version"] == "policy-trajectory.v2"
    assert first_payload["projection"]["rule_version"] == "policy-trajectory.v2"
    assert first_payload["request"]["required_delivery_capacities"] == ["service_slot"]
    selected_payload = first_payload["projection"]["selected_path"]
    assert selected_payload["required_delivery_capacities"] == ["service_slot"]
    assert all(
        "available_operator_minutes" in day and day["operator_pool_usage"] == []
        for day in selected_payload["calendar"]
    )
    assert all(
        plan["required_delivery_capacities"] == ["service_slot"]
        and all(
            "available_operator_minutes" in day
            and "operator_pool_usage" in day
            and day["operator_pool_usage"] == []
            for day in plan["calendar"]
        )
        for plan in first_payload["projection"]["plans"]
    )
    assert first.selected_id == "staged"
    assert first.decision.reasons == ("signpost_unavailable_at_decision",)
    assert first.decision.observation is None
    assert first.capacity_ref == history.capacity_ref
    simultaneous, staggered, precomputed_adapted, stop_path = first.plans
    assert [path.plan_status for path in first.plans] == [
        "infeasible",
        "feasible",
        "feasible",
        "infeasible",
    ]
    assert simultaneous.limitations == ("waiting_or_access_limit_exceeded",)
    assert [path.total_available_slots for path in first.plans] == [51, 51, 51, 51]
    assert [path.maximum_observed_wait_days for path in first.plans] == [1, 0, 0, 0]
    assert [path.peak_used_slots for path in first.plans] == [12, 10, 10, 10]
    assert [path.peak_operator_minutes for path in first.plans] == [150, 120, 120, 120]
    assert len({artifact_ref_identity_key(path.native_result_ref) for path in first.plans}) == 4
    for path in first.plans:
        assert len(path.calendar) == 365
        assert path.calendar[-1].on == _END - timedelta(days=1)
        assert all(
            row.new_slots == row.incumbent_slots == row.used_slots == row.cost_minor == 0
            and not row.started_actions
            and not row.delivery
            for row in path.calendar[4:]
        )
    actual_opening_income = []
    for path in first.plans:
        native = admit_execution_source(store, path.native_result_ref)
        state_ref = native.simulation_result.state_snapshot_ref
        assert state_ref is not None
        state = load_state_snapshot(store, snapshot_ref=state_ref)
        actual_opening_income.append(float(state.agents.income[0]))
    assert actual_opening_income == [11.25, 9.0, 9.0, 9.0]
    assert first.incumbent_ref == baseline_ref
    assert first.incumbent_scope == baseline.request.scope
    assert first.incumbent_last_confirmed == baseline.last_confirmed
    assert first.incumbent_conditional_estimate == baseline.conditional_current_estimate
    assert first.incumbent_periods == tuple(
        (entry.start_on, entry.until_on, entry.rule_edition.rule_ref) for entry in baseline.periods
    )
    assert _full_path(simultaneous) == (
        (_START, ("a", "b"), (("a", "counter", 8), ("b", "counter", 2)), 4, 12, 150, 0),
        (_MIDDLE, (), (("b", "counter", 4),), 0, 6, 60, 0),
        (_SWITCH, ("c",), (("c", "counter", 7),), 0, 9, 105, 1200),
        (_SETTLEMENT, (), (), 0, 0, 0, 500),
    )
    assert _full_path(staggered) == (
        (_START, ("a",), (("a", "counter", 8),), 0, 10, 120, 0),
        (_MIDDLE, ("b",), (("b", "counter", 6),), 0, 8, 90, 0),
        (_SWITCH, ("c",), (("c", "counter", 7),), 0, 9, 105, 1200),
        (_SETTLEMENT, (), (), 0, 0, 0, 500),
    )
    assert stop_path.remaining_by_cohort == {"a": 0, "b": 6, "c": 7}
    assert stop_path.calendar[0].started_actions == ("a",)
    assert stop_path.calendar[0].delivery[0].served_on == _START
    assert stop_path.incurred_cost_minor == 1200
    assert stop_path.calendar[2].cost_minor == 1200
    assert stop_path.first_start_reversible
    assert not simultaneous.first_start_reversible and staggered.first_start_reversible
    assert staggered.calendar[1].delivery[0].access_wait_days == 1
    assert staggered.calendar[2].delivery[0].access_wait_days == 1
    assert staggered.timely_access_by_group == {
        "priority": (8, 8),
        "standard": (6, 6),
        "residents": (7, 7),
    }
    assert staggered.program_ref == staged_source
    assert precomputed_adapted.program_ref == adapted_source

    revision = opening.model_copy(update={"as_of": _REVIEW, "previous_ref": first.result_ref})
    second = _cli(tmp_path, store, trust_path, revision, "transition")
    assert second.selected_id == "adapted"
    assert second.decision.state == "modeled_switch"
    assert second.decision.effective_on == _SWITCH
    assert second.decision.selected_observation_ref == observation_ref
    assert second.decision.selected_legal_ref == legal.ref
    assert second.decision.external_legal_owner == LEGAL_OWNER
    assert second.decision.observation == observation
    assert second.incumbent_periods == first.incumbent_periods
    assert second.incumbent_conditional_estimate == first.incumbent_conditional_estimate
    assert second.decision.retained_commitments == history.commitments
    assert _full_path(second.selected_path) == (
        (_START, ("a",), (("a", "counter", 8),), 0, 10, 120, 0),
        (_MIDDLE, ("b",), (("b", "counter", 6),), 0, 8, 90, 0),
        (_SWITCH, ("c",), (("c", "remote", 7),), 0, 9, 35, 1400),
        (_SETTLEMENT, (), (), 0, 0, 0, 500),
    )
    assert second.selected_path.incurred_cost_minor - first.selected_path.incurred_cost_minor == 200
    assert _cli(tmp_path, store, trust_path, second.result_ref, "fresh-transition") == second
    assert _cli(tmp_path, store, trust_path, first.result_ref, "fresh-opening") == first

    blocked = _cli(
        tmp_path, store, trust_path, revision.model_copy(update={"legal_ref": None}), "no-act"
    )
    assert blocked.decision.reasons == ("switching_authority_unestablished",)
    assert blocked.decision.selected_observation_ref == observation_ref
    assert blocked.selected_id == "staged"
    assert blocked.selected_path == first.selected_path

    neighbor_authority = execute_legal_action_applicability(
        store, legal.request.model_copy(update={"targets": (neighbor,)}), trust=legal.trust
    )
    unrelated = read_legal_action_applicability(store, neighbor_authority, trust=legal.trust)
    assert unrelated.actions[0].status == "admissible"
    wrong_revision = revision.model_copy(update={"legal_ref": neighbor_authority})
    wrong = execute_policy_trajectory(store, wrong_revision, trust=trust)
    wrong_read = read_policy_trajectory(store, wrong, trust=trust)
    assert wrong_read.decision.reasons == ("switching_authority_unestablished",)
    assert wrong_read.selected_path == first.selected_path
    (tmp_path / "neighbor-authority.output.json").write_text(
        wrong_read.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )

    noisy = observation.model_copy(
        update={"measured_at": _REVIEW - timedelta(hours=6), "lower": 68, "upper": 73}
    )
    noisy_ref = _sign(store, observer, persist_trajectory_observation(store, noisy))
    noisy_request = revision.model_copy(update={"observation_refs": (observation_ref, noisy_ref)})
    noisy_result = _cli(tmp_path, store, trust_path, noisy_request, "noisy")
    assert noisy_result.decision.reasons == ("signpost_interval_crosses_threshold",)
    assert noisy_result.decision.selected_observation_ref == noisy_ref
    assert noisy_result.selected_path == first.selected_path

    forecast = observation.model_copy(update={"source_kind": "forecast"})
    forecast_ref = _sign(store, observer, persist_trajectory_observation(store, forecast))
    forecast_request = revision.model_copy(
        update={"observation_refs": (forecast_ref,), "previous_ref": None}
    )
    foreseen = execute_policy_trajectory(store, forecast_request, trust=trust)
    forecast_read = read_policy_trajectory(store, foreseen, trust=trust)
    assert forecast_read.decision.reasons == ("forecast_or_latent_signpost",)
    assert forecast_read.selected_id == first.selected_id
    assert _full_path(forecast_read.selected_path) == _full_path(first.selected_path)
    (tmp_path / "forecast.output.json").write_text(
        forecast_read.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )

    incomplete = history.model_copy(
        update={
            "incumbent_ref": None,
            "capacity_basis": "planned_capacity",
            "complete_through": _MIDDLE,
        }
    )
    incomplete_ref = _sign(store, observer, persist_trajectory_history(store, incomplete))
    incomplete_signpost = observation.model_copy(update={"history_ref": incomplete_ref})
    incomplete_signpost_ref = _sign(
        store, observer, persist_trajectory_observation(store, incomplete_signpost)
    )
    incomplete_request = revision.model_copy(
        update={
            "history_ref": incomplete_ref,
            "alternatives": (staged, adapted),
            "observation_refs": (incomplete_signpost_ref,),
            "previous_ref": None,
        }
    )
    incomplete_result = execute_policy_trajectory(store, incomplete_request, trust=trust)
    incomplete_read = read_policy_trajectory(store, incomplete_result, trust=trust)
    assert incomplete_read.decision.reasons == ("operating_basis_unestablished",)
    assert incomplete_read.selected_path.plan_status == "conditional"
    assert set(incomplete_read.selected_path.limitations) == {
        "capacity_planned_only",
        "end_of_horizon_censoring",
        "incumbent_scope_unestablished",
    }
    assert incomplete_read.incumbent_scope is None
    (tmp_path / "incomplete-basis.output.json").write_text(
        incomplete_read.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )

    receipt_manifest = store.get_manifest(second.result_ref)
    rebound = store.put_json(
        load_core_json_artifact(store, second.result_ref),
        PutOptions(
            kind=second.result_ref.kind,
            media_type=second.result_ref.media_type,
            schema=receipt_manifest.artifact_schema,
            producer=receipt_manifest.producer,
            inputs=receipt_manifest.inputs[:-1],
        ),
        return_selected_profile=True,
    )
    assert rebound.artifact_id == second.result_ref.artifact_id
    assert rebound.manifest_profile_sha256 != second.result_ref.manifest_profile_sha256
    with pytest.raises(ValueError, match="trajectory_receipt_selected_lineage_mismatch"):
        read_policy_trajectory(store, rebound, trust=trust)


def test_repeal_does_not_reopen_trajectory_without_scoped_successor(tmp_path: Path) -> None:
    """A repeal leaves the old option unresolved; a separately scoped successor permits a new suffix."""
    store, opening_ref, incumbent_trust = _produce_baseline(tmp_path, (8.0, 16.0), "counter")
    initial_baseline = read_temporal_policy_baseline(store, opening_ref, trust=incumbent_trust)
    baseline_ref = execute_temporal_policy_baseline(
        store,
        initial_baseline.request.model_copy(update={"until_on": _END}),
        trust=incumbent_trust,
    )
    baseline = read_temporal_policy_baseline(store, baseline_ref, trust=incumbent_trust)

    effective_on = date(2026, 4, 23)
    decision_at = datetime(2026, 4, 22, 12, tzinfo=UTC)
    late_start = (effective_on - _START).days
    staged, _ = _compile_rollout(
        store,
        baseline,
        "staged_late",
        second_start=1,
        last_channel="counter",
        last_start=late_start,
    )
    successor, successor_source = _compile_rollout(
        store,
        baseline,
        "successor_late",
        second_start=1,
        last_channel="remote",
        last_start=late_start,
    )

    history = _controlled_history(store, baseline, baseline_ref)
    prior_capacity = read_policy_delivery_capacity(store, history.capacity_ref)
    late_capacity = tuple(
        DeliveryCapacityBucket(
            start_on=effective_on,
            until_on=effective_on + timedelta(days=1),
            channel=channel,
            slots=slots,
            incumbent_slots=incumbents,
            operator_minutes_per_delivery=minutes,
            available_operator_minutes=(slots - incumbents) * minutes,
        )
        for channel, slots, incumbents, minutes in (
            ("counter", 12, 2, 15),
            ("remote", 7, 0, 5),
        )
    )
    capacity_ref = persist_policy_delivery_capacity(
        store,
        PolicyDeliveryCapacity(
            case_id=prior_capacity.case_id,
            district=prior_capacity.district,
            revision="late-successor-comparison",
            buckets=(*prior_capacity.buckets, *late_capacity),
            operator_pools=prior_capacity.operator_pools,
        ),
    )
    history = history.model_copy(
        update={
            "capacity_ref": capacity_ref,
            "cohorts": tuple(
                row.model_copy(update={"due_on": effective_on}) if row.id == "c" else row
                for row in history.cohorts
            ),
            "commitments": (
                history.commitments[0].model_copy(
                    update={"due_on": effective_on + timedelta(days=1)}
                ),
                history.commitments[1].model_copy(
                    update={"due_on": effective_on + timedelta(days=2)}
                ),
            ),
        }
    )
    observer = KeyPair.generate()
    history_ref = _sign(store, observer, persist_trajectory_history(store, history))
    observation = TrajectoryObservation(
        history_ref=history_ref,
        source_kind="observation",
        signal_id=history.signal_id,
        measured_at=_EARLY - timedelta(hours=1),
        received_at=decision_at - timedelta(hours=2),
        verified_at=decision_at - timedelta(hours=1),
        lower=72,
        upper=76,
    )
    observation_ref = _sign(store, observer, persist_trajectory_observation(store, observation))

    target = LegalActionTarget(
        step_id="c",
        policy_ref=successor_source,
        requirement_id="notice_rule",
        scope=LEGAL_SCOPE,
    )
    source_corpus = make_legal_corpus_fixture(
        tmp_path / "legal-corpus",
        store=store,
        start=date(2026, 1, 1),
        population=LEGAL_SCOPE.population,
        purpose=LEGAL_SCOPE.purpose,
    )
    repeal_corpus = LegalCorpusFixture(
        source=source_corpus.source,
        profile=source_corpus.profile,
        request=source_corpus.request.model_copy(update={"end": _END}),
        review_ref=source_corpus.review_ref,
        versions=source_corpus.versions,
    )
    repeal_only = build_legal_action_fixture(
        store,
        targets=(target,),
        as_of=effective_on,
        known_at=decision_at,
        blocked_steps=("c",),
        tmp_path=tmp_path / "repeal-only-docket",
        corpus=repeal_corpus,
    )
    repeal_action = read_legal_action_applicability(
        store, repeal_only.ref, trust=repeal_only.trust
    ).actions[0]
    assert repeal_action.source_status == "repealed"
    assert repeal_action.status == "inapplicable"
    assert repeal_action.effect_status == "repealed"
    assert not repeal_action.act_refs

    successor_version = source_corpus.source.version(
        "notice-successor",
        target=LegalCitationTarget(
            act_id="notice-act", version_id="n4", provision_id="section-8", language="en"
        ),
        level="statute",
        quote="The successor notice requirement applies from the new commencement date.",
        starts=date(2026, 4, 20),
        known=date(2026, 4, 10),
        dependencies=source_corpus.versions["notice_v1"].dependencies,
    )
    successor_requirements = tuple(
        requirement.model_copy(update={"versions": (*requirement.versions, successor_version)})
        if requirement.requirement_id == "notice_rule"
        else requirement
        for requirement in source_corpus.profile.requirements
    )
    successor_profile = source_corpus.profile.model_copy(
        update={"requirements": successor_requirements}
    )
    successor_request = source_corpus.request.model_copy(
        update={
            "profile_ref": source_corpus.source.sign_profile(successor_profile),
            "relation_refs": (*source_corpus.request.relation_refs, successor_version.relation_ref),
            "end": _END,
        }
    )
    successor_corpus = LegalCorpusFixture(
        source=source_corpus.source,
        profile=successor_profile,
        request=successor_request,
        review_ref=source_corpus.review_ref,
        versions={**source_corpus.versions, "successor": successor_version},
    )
    independently_supported = build_legal_action_fixture(
        store,
        targets=(target,),
        as_of=effective_on,
        known_at=decision_at,
        tmp_path=tmp_path / "successor-docket",
        corpus=successor_corpus,
    )
    successor_action = read_legal_action_applicability(
        store, independently_supported.ref, trust=independently_supported.trust
    ).actions[0]
    assert successor_action.status == "admissible"
    assert successor_action.effect_status == "effective"
    assert successor_action.competence_status == "verified"
    assert successor_action.relation_ref == successor_version.relation_ref
    assert successor_action.act_refs
    assert successor_action.external_owner == LEGAL_OWNER

    wrong_scope_target = target.model_copy(
        update={"scope": LEGAL_SCOPE.model_copy(update={"territory": "south"})}
    )
    wrong_scope = build_legal_action_fixture(
        store,
        targets=(wrong_scope_target,),
        as_of=effective_on,
        known_at=decision_at,
        tmp_path=tmp_path / "wrong-scope-docket",
        corpus=successor_corpus,
    )
    wrong_scope_action = read_legal_action_applicability(
        store, wrong_scope.ref, trust=wrong_scope.trust
    ).actions[0]
    assert wrong_scope_action.status == "conditional"
    assert wrong_scope_action.reason == "legal_action_corpus_scope_mismatch"

    trajectory_trust = PolicyTrajectoryTrust(
        incumbent=incumbent_trust,
        legal=independently_supported.trust,
        history_owner=_OBSERVER,
        history_key_pem=observer.public_pem().decode(),
    )
    opening = PolicyTrajectoryRequest(
        history_ref=history_ref,
        as_of=_EARLY,
        alternatives=(staged, successor),
        initial_id=staged.id,
        switching=TrajectorySwitch(
            target_id=successor.id,
            earliest_on=effective_on,
            decision_deadline=decision_at + timedelta(hours=1),
            threshold=70,
        ),
        observation_refs=(observation_ref,),
    )
    opening_ref = execute_policy_trajectory(store, opening, trust=trajectory_trust)
    opening_read = read_policy_trajectory(store, opening_ref, trust=trajectory_trust)
    assert opening_read.selected_id == staged.id
    assert opening_read.decision.reasons == ("signpost_unavailable_at_decision",)

    late_request = opening.model_copy(
        update={"as_of": decision_at, "previous_ref": opening_ref, "legal_ref": repeal_only.ref}
    )
    repeal_trust = trajectory_trust.model_copy(update={"legal": repeal_only.trust})
    repeal_ref = execute_policy_trajectory(store, late_request, trust=repeal_trust)
    repeal_read = read_policy_trajectory(store, repeal_ref, trust=repeal_trust)
    assert repeal_read.selected_id == staged.id
    assert repeal_read.decision.reasons == ("switching_authority_unestablished",)
    assert repeal_read.selected_path == opening_read.selected_path

    successor_request = late_request.model_copy(update={"legal_ref": independently_supported.ref})
    successor_ref = execute_policy_trajectory(store, successor_request, trust=trajectory_trust)
    successor_read = read_policy_trajectory(store, successor_ref, trust=trajectory_trust)
    assert successor_read.selected_id == successor.id
    assert successor_read.decision.state == "modeled_switch"
    assert successor_read.decision.effective_on == effective_on
    assert successor_read.decision.selected_legal_ref == independently_supported.ref
    assert successor_read.decision.external_legal_owner == LEGAL_OWNER
    assert (
        successor_read.decision.next_step == "review_the_candidate_suffix_with_the_operating_owner"
    )
    assert successor_read.decision.retained_commitments == history.commitments
    assert successor_read.request.history_ref == history_ref
    assert tuple(
        row for row in successor_read.selected_path.calendar if row.on < effective_on
    ) == tuple(row for row in opening_read.selected_path.calendar if row.on < effective_on)
    assert read_policy_trajectory(store, opening_ref, trust=trajectory_trust) == opening_read
    assert read_policy_trajectory(store, repeal_ref, trust=repeal_trust) == repeal_read

    wrong_scope_request = late_request.model_copy(update={"legal_ref": wrong_scope.ref})
    wrong_scope_trust = trajectory_trust.model_copy(update={"legal": wrong_scope.trust})
    wrong_scope_ref = execute_policy_trajectory(store, wrong_scope_request, trust=wrong_scope_trust)
    wrong_scope_read = read_policy_trajectory(store, wrong_scope_ref, trust=wrong_scope_trust)
    assert wrong_scope_read.selected_id == staged.id
    assert wrong_scope_read.decision.reasons == ("switching_authority_unestablished",)
    assert wrong_scope_read.selected_path == opening_read.selected_path


def test_trajectory_switch_uses_a_replayed_scoped_exception(tmp_path: Path) -> None:
    store, baseline_ref, incumbent_trust = _produce_baseline(tmp_path, (8.0, 16.0), "counter")
    baseline = read_temporal_policy_baseline(store, baseline_ref, trust=incumbent_trust)
    staged, _ = _compile_rollout(
        store, baseline, "staged", second_start=2, second_group="residents", last_channel="remote"
    )
    adapted, adapted_source = _compile_rollout(
        store,
        baseline,
        "adapted",
        second_start=2,
        second_channel="remote",
        second_group="residents",
        last_channel="counter",
    )
    full_history = _controlled_history(store, baseline, baseline_ref)
    history = full_history.model_copy(
        update={
            "until_on": _SETTLEMENT,
            "complete_through": _SWITCH,
            "commitments": full_history.commitments[:1],
            "switch_requirement_id": "notice_exception",
            "cohorts": tuple(
                cohort.model_copy(
                    update={
                        "group": "residents",
                        "eligible_on": _SWITCH,
                        "first_ready_on": _SWITCH,
                        "due_on": _SWITCH,
                    }
                )
                if cohort.id == "b"
                else cohort
                for cohort in full_history.cohorts
            ),
        }
    )
    observer = KeyPair.generate()
    history_ref = _sign(store, observer, persist_trajectory_history(store, history))
    observation = TrajectoryObservation(
        history_ref=history_ref,
        source_kind="observation",
        signal_id=history.signal_id,
        measured_at=_EARLY - timedelta(hours=1),
        received_at=_REVIEW - timedelta(hours=4),
        verified_at=_REVIEW - timedelta(hours=3),
        lower=72,
        upper=76,
    )
    observation_ref = _sign(store, observer, persist_trajectory_observation(store, observation))
    target = LegalActionTarget(
        step_id="b",
        policy_ref=adapted_source,
        requirement_id=history.switch_requirement_id,
        scope=LEGAL_SCOPE,
    )
    legal = build_legal_action_fixture(
        store,
        targets=(target, target.model_copy(update={"step_id": "c"})),
        as_of=_SWITCH,
        known_at=_REVIEW,
        blocked_steps=("b",),
    )
    trust = PolicyTrajectoryTrust(
        incumbent=incumbent_trust,
        legal=legal.trust,
        history_owner=_OBSERVER,
        history_key_pem=observer.public_pem().decode(),
    )
    opening = PolicyTrajectoryRequest(
        history_ref=history_ref,
        as_of=_EARLY,
        alternatives=(staged, adapted),
        initial_id=staged.id,
        switching=TrajectorySwitch(
            target_id=adapted.id, earliest_on=_SWITCH, decision_deadline=_REVIEW, threshold=70
        ),
        observation_refs=(observation_ref,),
    )
    original_ref = execute_policy_trajectory(store, opening, trust=trust)
    original = read_policy_trajectory(store, original_ref, trust=trust)
    revision = opening.model_copy(update={"as_of": _REVIEW, "previous_ref": original_ref})

    def review(legal_ref: ArtifactRef, legal_trust: LegalActionTrust) -> PolicyTrajectoryRead:
        current_trust = trust.model_copy(update={"legal": legal_trust})
        request = revision.model_copy(update={"legal_ref": legal_ref})
        ref = execute_policy_trajectory(store, request, trust=current_trust)
        return read_policy_trajectory(store, ref, trust=current_trust)

    no_act = review(legal.ref, legal.trust)
    assert no_act.decision.reasons == ("switching_authority_unestablished",)
    assert no_act.selected_path == original.selected_path

    window = legal.rule.windows[0].model_copy(
        update={
            "requires_act": False,
            "requires_notice": False,
            "continuing_appointment_required": False,
        }
    )
    rule = legal.rule.model_copy(update={"windows": (window,)})
    rule_ref = legal.reviewer.sign(store, persist_legal_action_rule(store, rule))
    act_rules = legal.docket.rule_refs[1:]
    docket_ref, exception_trust = legal.publish(
        legal.docket.model_copy(update={"rule_refs": (rule_ref, *act_rules)})
    )
    exception_request = legal.request.model_copy(update={"docket_ref": docket_ref})
    exception_ref = execute_legal_action_applicability(
        store, exception_request, trust=exception_trust
    )
    applicability = read_legal_action_applicability(store, exception_ref, trust=exception_trust)
    finding, act_finding = applicability.actions
    assert finding.status == "admissible"
    assert finding.rule_ref == rule_ref
    assert finding.transition == window
    assert not finding.act_refs
    assert act_finding.status == "admissible"
    assert act_finding.act_refs == legal.docket.act_refs

    removed_docket, removed_trust = legal.publish(
        legal.docket.model_copy(update={"rule_refs": act_rules})
    )
    removed_ref = execute_legal_action_applicability(
        store, legal.request.model_copy(update={"docket_ref": removed_docket}), trust=removed_trust
    )
    removed = review(removed_ref, removed_trust)
    assert removed.decision.reasons == ("switching_authority_unestablished",)
    assert removed.decision.selected_observation_ref == observation_ref
    assert removed.selected_path == original.selected_path

    result = review(exception_ref, exception_trust)
    assert result.decision.state == "modeled_switch"
    assert result.rule_version == "policy-trajectory.v4"
    assert result.selected_id == adapted.id
    assert result.decision.effective_on == _SWITCH
    assert result.decision.selected_legal_ref == exception_ref
    assert result.decision.external_legal_owner == LEGAL_OWNER
    assert result.decision.retained_commitments == history.commitments
    assert result.decision.next_step == "review_the_candidate_suffix_with_the_operating_owner"
    assert result.selected_path.calendar[:2] == original.selected_path.calendar[:2]
    assert {part.cohort_id: part.channel for part in result.selected_path.calendar[2].delivery} == {
        "b": "remote",
        "c": "counter",
    }
    assert "protected_action_authorization" in result.authority_boundary.may_not_use_for

    exception_only_ref = execute_legal_action_applicability(
        store, exception_request.model_copy(update={"targets": (target,)}), trust=exception_trust
    )
    missing_act_finding = review(exception_only_ref, exception_trust)
    assert missing_act_finding.rule_version == "policy-trajectory.v4"
    assert missing_act_finding.decision.reasons == ("switching_authority_unestablished",)
    assert missing_act_finding.decision.next_step == "obtain_qualified_transition_act"
    assert missing_act_finding.decision.external_legal_owner is None
    assert missing_act_finding.selected_path == original.selected_path

    exception_trajectory_trust = trust.model_copy(update={"legal": exception_trust})
    trust_path = tmp_path / "exception-trust.json"
    trust_path.write_text(exception_trajectory_trust.model_dump_json(), encoding="utf-8")
    reopened = _cli(tmp_path, store, trust_path, result.result_ref, "exception-replay")
    assert reopened.model_dump(mode="json") == result.model_dump(mode="json")

    # The old act-only rule would have retained the incumbent with the same
    # reason and owner. Reopen that prior receipt shape over the exception inputs.
    assert no_act.rule_version == "policy-trajectory.v2"
    payload = load_core_json_artifact(store, no_act.result_ref)
    payload["request"]["legal_ref"] = exception_ref.model_dump(mode="json")
    manifest = store.get_manifest(no_act.result_ref)
    historical_ref = store.put_json(
        payload,
        PutOptions(
            kind=no_act.result_ref.kind,
            media_type=no_act.result_ref.media_type,
            producer=manifest.producer,
            schema=manifest.artifact_schema,
            inputs=[
                input_ref_from_artifact_ref(exception_ref, role=edge.role)
                if edge.role == "legal_applicability"
                else edge
                for edge in manifest.inputs
            ],
        ),
        return_selected_profile=True,
    )
    historical = read_policy_trajectory(store, historical_ref, trust=exception_trajectory_trust)
    assert historical.decision == no_act.decision
    assert historical.selected_path == original.selected_path
