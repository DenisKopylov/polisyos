"""Exercise the bounded exploratory ledger and the reversible Fabric scenario owner."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from polisyos.core.artifacts import (
    ArtifactRef,
    Ed25519Signer,
    Ed25519Verifier,
    FileSystemCAS,
    KeyPair,
    PutOptions,
    ensure_ir_artifact_store,
)
from polisyos.fabric.world.store import (
    get_world_branch,
    list_world_snapshots,
)
from polisyos.ir import ExogenousSpec, NCMSpec, StructuralEquation, persist_ncm_spec
from polisyos.runtime.quality.exploratory_monitoring import (
    ExploratoryHypothesis,
    ExploratoryMonitoringError,
    ExploratoryMonitoringPlan,
    ExploratoryMonitoringRequest,
    ExploratoryMonitoringTrust,
    ExploratoryOutcomeJournal,
    MonitoringLookWindow,
    MonitoringScope,
    MonitoringSigner,
    PairedOutcome,
    execute_exploratory_monitoring,
    persist_exploratory_outcome_journal,
    persist_exploratory_plan,
    read_exploratory_monitoring,
)
from polisyos.runtime.quality.world_learning import (
    ScenarioWarrant,
    ScenarioWithdrawal,
    WorldLearningAuthority,
    WorldLearningContext,
    WorldLearningRequest,
    WorldLearningTrust,
    execute_world_learning,
    persist_scenario_warrant,
    persist_scenario_withdrawal,
    read_world_learning,
)
from polisyos.runtime.quality.world_model_record import (
    BranchMode,
    WorldModelLimitations,
    build_world_model_record,
    load_world_model_record,
)
from tests._helpers.world_model_record import _build_record, _substrate_registry

if TYPE_CHECKING:
    from polisyos.runtime.quality.world_model_record import WorldModelBuildResult

_BASE_TIME = datetime(2026, 6, 1, tzinfo=UTC)


def _policy(store: FileSystemCAS, edition: int = 1) -> ArtifactRef:
    return store.put_json(
        {"version": edition, "programme": "controlled-public-service"},
        PutOptions(kind="fixture.policy", media_type="application/json"),
        return_selected_profile=True,
    )


def _sign(store: FileSystemCAS, ref: ArtifactRef, key: KeyPair, identity: str) -> ArtifactRef:
    if store.has_signature(ref):
        verifier = Ed25519Verifier(strict_identity=True)
        verifier.load_trusted_key_pem(key.public_pem(), identity=identity)
        assert store.verify_signature(ref, verifier).ok
    else:
        store.sign_artifact(ref, Ed25519Signer(key.private_key), signer_identity=identity)
    return ref


def _monitoring_plan(
    store: FileSystemCAS,
    policy: ArtifactRef,
    windows: tuple[MonitoringLookWindow, ...],
    ids: tuple[str, ...],
    *,
    scope_population: str = "priority",
) -> tuple[ExploratoryMonitoringPlan, ArtifactRef, ExploratoryMonitoringTrust, dict[str, KeyPair]]:
    keys = {role: KeyPair.generate() for role in ("designer", "reference", "current")}
    authorities = {
        role: MonitoringSigner(identity=role, public_key_pem=key.public_pem().decode())
        for role, key in keys.items()
    }
    trust = ExploratoryMonitoringTrust(
        designer=authorities["designer"],
        reference_holder=authorities["reference"],
        current_holder=authorities["current"],
    )
    plan = ExploratoryMonitoringPlan(
        scope=MonitoringScope(
            policy_ref=policy, population=scope_population, measurement_system="instrument-a"
        ),
        plan_id="paired-outcomes",
        registered_at=windows[0].start - timedelta(days=1),
        windows=windows,
        hypotheses=tuple(
            ExploratoryHypothesis(
                hypothesis_id=item,
                rivals=("service-shift", "shared-calendar-effect"),
                next_observation_cost_minor=4700,
                currency="UAH",
            )
            for item in ids
        ),
        pairs_per_hypothesis=12,
        alpha_basis_points=800,
    )
    ref = _sign(store, persist_exploratory_plan(store, plan), keys["designer"], "designer")
    return plan, ref, trust, keys


def _journals(
    store: FileSystemCAS,
    plan: ExploratoryMonitoringPlan,
    plan_ref: ArtifactRef,
    number: int,
    rows: dict[str, tuple[PairedOutcome, ...]],
    keys: dict[str, KeyPair],
    *,
    changed: bool = False,
) -> ExploratoryMonitoringRequest:
    refs = {}
    for side in ("reference", "current"):
        journal = ExploratoryOutcomeJournal(
            plan_ref=plan_ref,
            scope=plan.scope,
            side=side,
            look=number,
            window=plan.windows[number - 1],
            sealed_at=plan.windows[number - 1].end,
            measurement_revision="v1",
            selection_process="policy_induced" if changed and side == "current" else "unchanged",
            rows=rows[side],
        )
        refs[side] = _sign(
            store, persist_exploratory_outcome_journal(store, journal), keys[side], side
        )
    return ExploratoryMonitoringRequest.model_validate(
        {
            "operation": {
                "kind": "look",
                "plan_ref": plan_ref,
                "reference_ref": refs["reference"],
                "current_ref": refs["current"],
            }
        }
    )


@pytest.mark.integration
def test_complete_look_traverses_native_hypothesis_ledger(tmp_path: Path) -> None:
    """Complete looks spend risk and old reads retain their original decision."""
    store = FileSystemCAS(tmp_path / "cas")
    windows = tuple(
        MonitoringLookWindow(
            start=_BASE_TIME + timedelta(days=i), end=_BASE_TIME + timedelta(days=i + 1)
        )
        for i in range(2)
    )
    plan, plan_ref, trust, keys = _monitoring_plan(
        store, _policy(store), windows, ("attendance", "completion", "queue", "retention")
    )
    registration = ExploratoryMonitoringRequest.model_validate(
        {"operation": {"kind": "register", "plan_ref": plan_ref}}
    )
    rows = {}
    for side in ("reference", "current"):
        rows[side] = tuple(
            PairedOutcome(
                hypothesis_id=h.hypothesis_id,
                pair_id=f"panel-first-{n}",
                value=int(side == "current" and h.hypothesis_id == "attendance"),
            )
            for h in plan.hypotheses
            for n in range(12)
        )
    operation = _journals(store, plan, plan_ref, 1, rows, keys)
    with pytest.raises(ExploratoryMonitoringError, match="preregistration_not_committed"):
        execute_exploratory_monitoring(store, operation, trust=trust)
    execute_exploratory_monitoring(store, registration, trust=trust)
    changed = _journals(store, plan, plan_ref, 1, rows, keys, changed=True)
    with pytest.raises(ExploratoryMonitoringError, match="observation_process_unqualified"):
        execute_exploratory_monitoring(store, changed, trust=trust)

    selected = execute_exploratory_monitoring(store, operation, trust=trust)
    opened = read_exploratory_monitoring(FileSystemCAS(store.root), selected, trust=trust)
    assert opened.observed_test_denominator == 4
    assert opened.planned_test_denominator == 8
    assert opened.hypotheses[0].p_value_fraction == "1/2048"
    assert opened.hypotheses[0].adjusted_q_fraction == "1/256"
    assert opened.hypotheses[0].candidate
    assert all(not row.candidate for row in opened.hypotheses[1:])
    assert opened.hypothesis_ledger_ref is not None
    assert opened.hypothesis_ledger is not None
    assert opened.hypothesis_ledger.entries[0].admission_state == "candidate_unverified"
    with pytest.raises(ExploratoryMonitoringError, match="look_or_selected_source_mismatch"):
        execute_exploratory_monitoring(store, operation, trust=trust)
    repeated = _journals(store, plan, plan_ref, 2, rows, keys)
    with pytest.raises(ExploratoryMonitoringError, match="missing_or_repeated_pair_identity"):
        execute_exploratory_monitoring(store, repeated, trust=trust)
    fresh_rows = {
        role: tuple(
            row.model_copy(update={"pair_id": row.pair_id.replace("first", "second")})
            for row in group
        )
        for role, group in rows.items()
    }
    second = _journals(store, plan, plan_ref, 2, fresh_rows, keys)
    second_ref = execute_exploratory_monitoring(store, second, trust=trust)
    after = read_exploratory_monitoring(FileSystemCAS(store.root), second_ref, trust=trust)
    assert after.cumulative_candidates == 2
    assert after.prior_ref == selected
    assert after.remaining_looks == 0
    assert read_exploratory_monitoring(store, selected, trust=trust) == opened


def _ncm(store: FileSystemCAS, outcome: str, coefficient: int) -> ArtifactRef:
    spec = NCMSpec(
        endogenous_vars=["delivery", outcome],
        exogenous_specs=[
            ExogenousSpec(variable="u_delivery", associated_endogenous="delivery"),
            ExogenousSpec(variable="u_outcome", associated_endogenous=outcome),
        ],
        structural_equations=[
            StructuralEquation(
                variable="delivery",
                parents=[],
                exogenous="u_delivery",
                equation_type="linear",
                equation_params={"intercept": 0, "coefficients": {}},
            ),
            StructuralEquation(
                variable=outcome,
                parents=["delivery"],
                exogenous="u_outcome",
                equation_type="linear",
                equation_params={"intercept": 0, "coefficients": {"delivery": coefficient}},
            ),
        ],
        is_acyclic=True,
        markov_condition_verified=True,
        independence_model="dag_markov",
        fit_method="symbolic",
    )
    ncm_ref = persist_ncm_spec(ensure_ir_artifact_store(store), spec)
    return ArtifactRef.model_validate(ncm_ref.model_dump(mode="python"))


def _learning_world(
    store: FileSystemCAS, path: Path, outcome: str, population: str
) -> tuple[WorldModelBuildResult, ArtifactRef, ArtifactRef]:
    _, observed, model_spec, _ = _build_record(path, artifact_store=store)
    world = observed.record
    binding_path = world.data_forge_binding_ref.binding_path
    assert binding_path is not None
    original = _ncm(store, outcome, 2)
    proposal = _ncm(store, outcome, 7)
    observed_version = build_world_model_record(
        store,
        fabric_world_ref=world.fabric_world_ref,
        data_forge_snapshot_binding_path=binding_path,
        data_snapshot_ref=observed.data_snapshot_ref,
        model_spec=model_spec,
        skg_causal_prior_ref=world.skg_causal_prior_ref,
        substrate_registry=_substrate_registry(),
        region_or_jurisdiction=world.region_or_jurisdiction,
        population_scope=population,
        policy_domain=world.policy_domain,
        valid_time_scope=world.valid_time_scope,
        tx_time_scope=world.tx_time_scope,
        resolution=world.resolution,
        branch_mode=BranchMode.OBSERVED,
        policy_slot_ids=tuple(slot.slot_id for slot in world.policy_slot_map),
        producer_ref="test.world_learning_observed_basis",
        required_substrate_families=("firm_fundamentals",),
        ncm_refs=(str(original.artifact_id),),
        ncm_view_refs=(original,),
        limitations=WorldModelLimitations(admissibility_blockers=("local_controlled_world",)),
        candidate_only=True,
        return_selected_profile=True,
    )
    return observed_version, original, proposal


def _scenario_sources(
    store: FileSystemCAS,
    context: WorldLearningContext,
    original: ArtifactRef,
    proposal: ArtifactRef,
    *,
    reviewed_at: datetime | None = None,
) -> tuple[WorldLearningTrust, ArtifactRef, KeyPair]:
    reviewer, withdrawer = KeyPair.generate(), KeyPair.generate()
    trust = WorldLearningTrust(
        context=context,
        reviewer=WorldLearningAuthority(
            identity="scenario-reviewer", public_key_pem=reviewer.public_pem().decode()
        ),
        withdrawal_authority=WorldLearningAuthority(
            identity="scenario-withdrawer", public_key_pem=withdrawer.public_pem().decode()
        ),
    )
    warrant = ScenarioWarrant(
        context=context,
        basis_model_ref=original,
        proposal_model_ref=proposal,
        factual_values={"delivery": 0, context.metric_id: 0},
        interventions={"delivery": 1},
        alternatives=("calibration-only change", "delivery context changed"),
        next_independent_observation="reviewed matched legacy and new registry delivery",
        observation_cost_minor_units=9000,
        reviewed_at=reviewed_at or context.as_of + timedelta(days=1),
    )
    scenario = _sign(
        store,
        persist_scenario_warrant(store, warrant),
        reviewer,
        trust.reviewer.identity,
    )
    return trust, scenario, withdrawer


def _world_request(
    context: WorldLearningContext, kind: str, ref: ArtifactRef | None
) -> WorldLearningRequest:
    return WorldLearningRequest.model_validate(
        {
            "context": context,
            "operation": {"kind": kind, **({"source_ref": ref} if ref is not None else {})},
        }
    )


@pytest.mark.integration
def test_versioned_scenario_is_scoped_replayed_and_withdrawn(tmp_path: Path) -> None:
    """A signed structural edit changes live scenario influence without writing observed state."""
    store = FileSystemCAS(tmp_path / "cas")
    observed, basis, proposal = _learning_world(store, tmp_path, "timely_access", "priority")
    context = WorldLearningContext(
        world_ref=observed.record_ref,
        policy_ref=_policy(store),
        population="priority",
        metric_id="timely_access",
        as_of=_BASE_TIME,
    )
    trust, warrant, withdrawer = _scenario_sources(store, context, basis, proposal)
    root = Path(observed.record.fabric_world_ref.snapshot_root)
    main_before = get_world_branch(root, "main")
    other = context.model_copy(update={"metric_id": "other_metric"})
    wrong = execute_world_learning(store, _world_request(other, "scenario", warrant), trust=trust)
    assert read_world_learning(store, wrong, trust=trust).status == "refused"
    assert len(list_world_snapshots(root)) == 1
    request = _world_request(context, "scenario", warrant)
    scenario = execute_world_learning(store, request, trust=trust)
    result = read_world_learning(FileSystemCAS(store.root), scenario, trust=trust)
    assert result.status == "scenario"
    assert result.current_influence == "candidate_scenario"
    assert result.current_simulation_world_ref == result.world_ref
    assert float(result.current_simulated_value or "nan") == 7
    assert result.branch is not None
    assert result.comparison is not None
    assert float(result.comparison.basis) == 2
    assert float(result.comparison.candidate) == 7
    assert result.world_ref is not None
    assert load_world_model_record(store, result.world_ref).branch_mode == BranchMode.SCENARIO
    assert get_world_branch(root, "main") == main_before
    assert len(list_world_snapshots(root)) == 2
    assert execute_world_learning(store, request, trust=trust) == scenario
    selected = ScenarioWithdrawal(
        context=context,
        scenario_result_ref=scenario,
        reason="scope no longer required",
        reviewed_at=context.as_of + timedelta(days=2),
    )
    withdrawal = _sign(
        store,
        persist_scenario_withdrawal(store, selected),
        withdrawer,
        trust.withdrawal_authority.identity,
    )
    request = _world_request(context, "withdraw", withdrawal)
    withdrawn_ref = execute_world_learning(store, request, trust=trust)
    fresh = FileSystemCAS(store.root)
    withdrawn = read_world_learning(fresh, withdrawn_ref, trust=trust)
    assert withdrawn.status == "withdrawn"
    assert withdrawn.world_ref == context.world_ref
    assert withdrawn.current_simulation_world_ref == context.world_ref
    assert float(withdrawn.current_simulated_value or "nan") == 2
    before_retry = get_world_branch(root, result.branch)
    assert execute_world_learning(fresh, request, trust=trust) == withdrawn_ref
    assert get_world_branch(root, result.branch) == before_retry
    historic = read_world_learning(fresh, scenario, trust=trust)
    assert historic.comparison == result.comparison
    assert historic.world_ref == result.world_ref
    assert historic.current_influence == "withdrawn"
    assert historic.current_simulation_world_ref == context.world_ref
    assert float(historic.current_simulated_value or "nan") == 2
    assert get_world_branch(root, "main") == main_before
