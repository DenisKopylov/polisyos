"""Exercise the district-access calendar, real paired Foundry and cold comparison reading."""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from fractions import Fraction
from typing import TYPE_CHECKING

import pytest

from polisyos.core.artifacts import (
    ArtifactRef,
    Ed25519Signer,
    FileSystemCAS,
    KeyPair,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
)
from polisyos.core.compiler import CompileReport
from polisyos.core.contracts import CompileRequest, ExecPlanRef
from polisyos.core.contracts.execution_plan import ExecutionPlan, MethodDagNode
from polisyos.core.registry import build_default_registry_bundle
from polisyos.fabric.world import (
    WorldSnapshotFactWrite,
    WorldSnapshotNodeWrite,
    WorldSnapshotWriteRequest,
    write_world_snapshot,
)
from polisyos.foundry.compile.api import compile as compile_foundry
from polisyos.foundry.execute import admit_execution_source, load_state_snapshot
from polisyos.foundry.methods.catalog import ensure_causal_methods_registered
from polisyos.foundry.methods.catalog.causal.diagnostics import PolicyOverlapDiagnostic
from polisyos.ir.governance import MechanismBinding, ScheduleSpec
from polisyos.ir.trinity import persist_trinity_bundle_artifact
from polisyos.pdc import BranchMode, WorldModelLimitations
from polisyos.runtime.quality.substrate_registry import persist_substrate_registry
from polisyos.runtime.quality.temporal_policy_baseline import (
    TemporalPolicyBaselineRead,
    TemporalPolicyBaselineRequest,
    execute_temporal_policy_baseline,
    read_temporal_policy_baseline,
)
from polisyos.runtime.quality.world_model_record import build_world_model_record
from polisyos.scientist.orchestration.llm.cycle import persist_candidate_execution_plan
from polisyos.scientist.policy_design import compare_current_policy
from polisyos.scientist.policy_design.current_policy_inputs import (
    PolicyDeliveryJournal,
    PolicySlice,
    load_current_policy_catalog,
    load_current_policy_rule,
    persist_current_policy_input,
)
from polisyos.scientist.policy_design.schema import (
    PolicyCandidateSchema,
    TargetPopulationSpec,
    persist_policy_candidate_schema,
)
from tests._helpers import world_model_record as wm
from tests._helpers.current_policy import (
    persist_district_access_fixture,
    persist_district_access_rules,
)
from tests.unit.runtime.quality.test_intervention_atom_binding import _bundle, _intervention
from tools.ops_runners.runtime_cli import main as runtime_cli

if TYPE_CHECKING:
    from pathlib import Path

    from tests._helpers.current_policy import DistrictAccessFixture, DistrictAccessRules

_CASE = "district-access"
_SCOPE = PolicySlice(district="north", group="resident", channel="counter")
_EVENT = date(2026, 1, 26)
_JANUARY_28 = datetime(2026, 1, 28, 12, tzinfo=UTC)
_FEBRUARY_05 = datetime(2026, 2, 5, 12, tzinfo=UTC)
_EARLY_AT = "2026-01-27T12:00:00+00:00"
_LATE_AT = "2026-02-04T12:00:00+00:00"


@dataclass(frozen=True, slots=True)
class _Program:
    exec_plan_ref: ExecPlanRef
    record_ref: ArtifactRef


def _followup_report(
    store: FileSystemCAS, fixture: DistrictAccessFixture, *, late: bool
) -> ArtifactRef:
    source = fixture.journal
    prefix = "north-resident-counter-"
    registered_until = 224
    completed_ids = {f"{prefix}{index:03}" for index in (180, 181)}
    late_rows = {
        f"{prefix}{index:03}"
        for index in range(registered_until, 248 if late else registered_until)
    }
    records = []
    for row in source.records:
        if row.case_id.startswith(prefix):
            index = int(row.case_id.removeprefix(prefix))
            if index >= registered_until and row.case_id not in late_rows:
                continue
            if row.case_id in completed_ids:
                row = row.model_copy(update={"admitted_on": _EVENT, "completed_on": _EVENT})
            if 220 <= index < registered_until:
                row = row.model_copy(update={"registered_on": _EVENT})
        records.append(row)
    return persist_current_policy_input(
        store,
        PolicyDeliveryJournal(
            case_id=source.case_id,
            revision="late-jan26" if late else "initial-jan26",
            measurement_version=source.measurement_version,
            observed_through=_EVENT,
            known_on=date(2026, 2, 4) if late else date(2026, 1, 27),
            records=tuple(records),
        ),
    )


def _write_world(
    root: Path, snapshot: str, published_at: str, refs: tuple[ArtifactRef, ...]
) -> None:
    valid_at = "2026-01-26T00:00:00+00:00"
    nodes = tuple(
        WorldSnapshotNodeWrite(
            node_id=f"{ref.kind}:{ref.artifact_id.hex}",
            kind=ref.kind,
            label=_CASE,
            artifact_id=str(ref.artifact_id),
            props_ref=ref.manifest_profile_sha256,
        )
        for ref in refs
    )
    facts = tuple(
        WorldSnapshotFactWrite(
            fact_id=f"{node.node_id}:kind",
            schema_version="1.0",
            subject_id=node.node_id,
            predicate_id="world.kind",
            object_value=node.kind,
            target_id=None,
            valid_time=valid_at,
            tx_time=published_at,
            provenance_json={"case": _CASE},
            trust_json=None,
            legal_json=None,
            segment_id=f"{node.node_id}:segment",
        )
        for node in nodes
    )
    write_world_snapshot(
        root / "fabric-world.duckdb",
        WorldSnapshotWriteRequest(
            snapshot_root=root / "fabric-world",
            snapshot_id=snapshot,
            branch_name="main",
            as_of_valid_time=valid_at,
            as_of_tx_time=published_at,
            provenance={"case": _CASE},
            nodes=nodes,
            facts=facts,
        ),
    )


def _compile_world(
    root: Path,
    store: FileSystemCAS,
    snapshot: str,
    published_at: str,
) -> _Program:
    snapshot_ref = wm._data_snapshot_ref(store, snapshot_id=snapshot)
    registry = build_default_registry_bundle(store, return_selected_profile=True)
    model_spec = wm._model_spec(snapshot_ref, registry.bundle_ref).model_copy(
        update={
            "model_id": "district_access_funding_v1",
            "calibrated": False,
            "calibration_ref": None,
        }
    )
    rates = (("v1", "0.25"), ("v2", "0.5"), ("draft", "0.75"), ("practice", "0.8125"))
    interventions = [
        _intervention(
            intervention_id=identifier,
            schedule=ScheduleSpec(start_step=0, duration_steps=1),
            target_population_type=_SCOPE.group,
            target_region_ids=[_SCOPE.district],
            params={"rate": Decimal(rate)},
        )
        for identifier, rate in rates
    ]
    template = _bundle(interventions[0])
    policy = template.policy_spec.model_copy(
        update={
            "interventions": interventions,
            "mechanism_bindings": [
                MechanismBinding(
                    binding_id=f"{spec.intervention_id}_funding",
                    mechanism_id=spec.kind,
                    intervention_ids=[spec.intervention_id],
                )
                for spec in interventions
            ],
        }
    )
    trinity = template.model_copy(update={"model_spec": model_spec, "policy_spec": policy})
    ir = ensure_ir_artifact_store(store)
    candidate_ref = persist_policy_candidate_schema(
        store,
        PolicyCandidateSchema(
            candidate_id="district_access_temporal_funding",
            trinity_bundle=trinity,
            target_population=TargetPopulationSpec(
                population_id=_SCOPE.group,
                description="Controlled cohort for the district access funding comparison.",
            ),
        ),
        inputs=[
            input_ref_from_artifact_ref(snapshot_ref, role="world_model_data_snapshot"),
            input_ref_from_artifact_ref(registry.bundle_ref, role="world_model_registry"),
        ],
        return_selected_profile=True,
    )
    trinity_ref = ArtifactRef.model_validate(
        persist_trinity_bundle_artifact(
            ir,
            trinity,
            inputs=[input_ref_from_artifact_ref(candidate_ref, role="policy_candidate")],
        ).model_dump(mode="python")
    )
    ensure_causal_methods_registered()
    signature = PolicyOverlapDiagnostic.signature
    plan_ref, exact_trinity = persist_candidate_execution_plan(
        store,
        ExecutionPlan(
            plan_id="district-access-overlap",
            method_dag=[
                MethodDagNode(
                    node_id="policy_overlap",
                    method_fqn=signature.fqn,
                    method_version=signature.version,
                    backend=signature.execution_backend.value,
                    reads_slots=sorted(slot.name for slot in signature.input_slots),
                    writes_slots=sorted(slot.name for slot in signature.output_slots),
                )
            ],
        ),
        trinity_ref,
    )
    compiled = compile_foundry(
        store,
        CompileRequest(
            schema_version="1.2",
            input_kind="trinity",
            policy_ref=exact_trinity,
            method_execution_plan_ref=plan_ref,
            registry_bundle_ref=registry.bundle_ref,
            return_selected_profile=True,
        ),
    )
    assert compiled.ok and compiled.exec_plan_ref is not None
    compilation = CompileReport.model_validate(
        load_core_json_artifact(store, compiled.compile_report_ref)
    )
    graph = compilation.program_graph_ref
    assert graph is not None
    substrate = wm._substrate_registry()
    result = build_world_model_record(
        store,
        fabric_world_ref=wm._fabric_ref(
            root,
            snapshot_id=snapshot,
            as_of_valid_time="2026-01-26T00:00:00+00:00",
            as_of_tx_time=published_at,
        ),
        data_forge_snapshot_binding_path=wm._write_data_forge_binding(
            root, snapshot_id=snapshot, published_at=published_at
        ),
        data_snapshot_ref=snapshot_ref,
        model_spec=model_spec,
        skg_causal_prior_ref=wm._skg_ref(root, snapshot_id=snapshot),
        substrate_registry=substrate,
        substrate_registry_artifact_ref=persist_substrate_registry(store, substrate),
        registry_bundle_artifact_ref=registry.bundle_ref,
        region_or_jurisdiction=_SCOPE.district,
        population_scope=_SCOPE.group,
        policy_domain=_CASE,
        valid_time_scope="2026-01-01/2026-02-05",
        tx_time_scope=published_at,
        resolution="district_channel_day",
        branch_mode=BranchMode.OBSERVED,
        policy_slot_ids=("agents.income", "government.balance"),
        producer_ref="test.district_access_temporal_baseline",
        program_graph_refs=(str(graph.artifact_id),),
        program_graph_view_refs=(graph,),
        candidate_only=True,
        limitations=WorldModelLimitations(admissibility_blockers=("controlled_local_fixture",)),
        return_selected_profile=True,
        select_foundry_input_profiles=True,
    )
    return _Program(compiled.exec_plan_ref, result.record_ref)


def _open_in_new_process(
    root: Path, ref: ArtifactRef, trust_path: Path
) -> TemporalPolicyBaselineRead:
    ref_file = root / "past-selected-ref.json"
    ref_file.write_text(ref.model_dump_json(), encoding="utf-8")
    completed = subprocess.run(
        (
            sys.executable,
            "-B",
            "-m",
            "tools.ops_runners.runtime_cli",
            "scientist",
            "compare-policy-history",
            "--cas-root",
            str(root / "cas"),
            "--trust",
            str(trust_path),
            "--read",
            str(ref_file),
        ),
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr + completed.stdout
    return TemporalPolicyBaselineRead.model_validate_json(completed.stdout)


def _assert_table(comparison: TemporalPolicyBaselineRead, rates: tuple[Fraction, ...]) -> None:
    dates_and_costs = [
        (day.toordinal(), period.enacted.daily_cost)
        for period in comparison.periods
        for day in (
            date.fromordinal(value)
            for value in range(period.start_on.toordinal(), period.until_on.toordinal())
        )
    ]
    expected_costs = tuple(2 * rate for rate in rates)
    assert dates_and_costs == list(
        zip(
            (date(2026, 1, 31).toordinal() + index for index in range(len(rates))),
            expected_costs,
            strict=True,
        )
    )
    assert comparison.enacted_cost == sum(expected_costs)
    assert comparison.enacted_recipient_gain == sum(expected_costs)
    for period in comparison.periods:
        assert period.continued_practice.daily_cost == Fraction(13, 8)
        assert period.empty_intervention.daily_cost == 0
        assert period.enacted.daily_recipient_gain == period.enacted.daily_cost
        if period.draft_scenario is not None:
            assert period.draft_scenario.daily_cost == Fraction(3, 2)


def _catalog_variant(
    store: FileSystemCAS, rules: DistrictAccessRules, key: KeyPair, *, accepted_rate: Decimal
) -> ArtifactRef:
    original = load_current_policy_rule(store, rules.v1)
    variant = persist_current_policy_input(
        store, original.model_copy(update={"actuation_value": accepted_rate})
    )
    catalog = load_current_policy_catalog(store, rules.catalog_ref, trust=rules.trust)
    editions = tuple(
        edition.model_copy(update={"rule_ref": variant})
        if edition.rule_ref == rules.v1
        else edition
        for edition in catalog.editions
    )
    ref = persist_current_policy_input(store, catalog.model_copy(update={"editions": editions}))
    store.sign_artifact(ref, Ed25519Signer(key.private_key), signer_identity=rules.trust.issuer)
    return ref


def test_enacted_calendar_late_observation_and_replay_use_native_paired_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        wm,
        "FABRIC_PAYLOAD",
        {
            **wm.FABRIC_PAYLOAD,
            "agents": {
                **{key: val[:1] for key, val in wm.FABRIC_PAYLOAD["agents"].items()},
                "income": [2.0],
            },
            "government_balance": 8.0,
        },
    )
    store = FileSystemCAS(tmp_path / "cas")
    key = KeyPair.generate()
    rules = persist_district_access_rules(store, key=key)
    fixture = persist_district_access_fixture(store, rules=rules)
    reconstruction_ref = compare_current_policy(store, fixture.request, trust=rules.trust)
    first_report = _followup_report(store, fixture, late=False)
    last_report = _followup_report(store, fixture, late=True)
    shared_refs = (
        fixture.request.population_ref,
        fixture.request.measurement_ref,
        fixture.request.journal_ref,
        first_report,
    )
    old_snapshot = "district-january-initial"
    _write_world(tmp_path, old_snapshot, _EARLY_AT, shared_refs)
    old_world = _compile_world(tmp_path, store, old_snapshot, _EARLY_AT)
    request = TemporalPolicyBaselineRequest(
        catalog_ref=rules.catalog_ref,
        reconstruction_ref=reconstruction_ref,
        world_ref=old_world.record_ref,
        exec_plan_ref=old_world.exec_plan_ref,
        scope=_SCOPE,
        known_at=_JANUARY_28,
        state_on=date(2026, 1, 28),
        start_on=date(2026, 1, 31),
        until_on=date(2026, 2, 3),
        continued_practice_id="practice",
        draft_rule_ref=rules.draft,
        seed=23,
    )
    request_path = tmp_path / "request.json"
    request_path.write_text(request.model_dump_json(indent=2), encoding="utf-8")
    trust_path = tmp_path / "local-trust.json"
    trust_path.write_text(rules.trust.model_dump_json(), encoding="utf-8")
    capsys.readouterr()
    assert (
        runtime_cli(
            [
                "scientist",
                "compare-policy-history",
                "--cas-root",
                str(tmp_path / "cas"),
                "--trust",
                str(trust_path),
                "--request",
                str(request_path),
            ]
        )
        == 0
    )
    historical = TemporalPolicyBaselineRead.model_validate_json(capsys.readouterr().out)
    _assert_table(historical, (Fraction(1, 4), Fraction(1, 2), Fraction(1, 2)))
    assert historical.last_confirmed is not None
    assert historical.last_confirmed.release_ref == fixture.request.journal_ref
    assert historical.last_confirmed.possible_completed == (180, 180)
    assert historical.conditional_current_estimate.release_ref == first_report
    assert historical.conditional_current_estimate.possible_completed == (182, 208)
    assert historical.periods[0].draft_scenario is None
    assert historical.periods[-1].draft_edition is not None
    assert historical.periods[-1].draft_edition.rule_ref == rules.draft
    for period in historical.periods:
        native = admit_execution_source(store, period.enacted.result_ref)
        assert native.basis is not None
        assert native.basis.request.exec_config.seed == request.seed
        state_ref = native.simulation_result.state_snapshot_ref
        assert state_ref is not None
        snapshot = load_state_snapshot(store, snapshot_ref=state_ref)
        assert float(snapshot.government_balance) == 8 - period.enacted.daily_cost

    late_snapshot = "district-february-report"
    _write_world(tmp_path, late_snapshot, _LATE_AT, (*shared_refs, last_report))
    late_world = _compile_world(tmp_path, store, late_snapshot, _LATE_AT)
    moved = persist_district_access_rules(
        store, key=key, second_effective_on=date(2026, 2, 2), second_known_on=date(2026, 2, 4)
    )
    later_request = request.model_copy(
        update={
            "catalog_ref": moved.catalog_ref,
            "world_ref": late_world.record_ref,
            "exec_plan_ref": late_world.exec_plan_ref,
            "known_at": _FEBRUARY_05,
            "state_on": _FEBRUARY_05.date(),
            "previous_comparison_ref": historical.comparison_ref,
        }
    )
    current = read_temporal_policy_baseline(
        store,
        execute_temporal_policy_baseline(store, later_request, trust=rules.trust),
        trust=rules.trust,
    )
    _assert_table(current, (Fraction(1, 4), Fraction(1, 4), Fraction(1, 2)))
    assert current.last_confirmed == historical.last_confirmed
    assert current.conditional_current_estimate.release_ref == last_report
    assert current.conditional_current_estimate.possible_completed == (182, 184)
    assert current.change_since_previous is not None
    assert (
        current.change_since_previous.previous_estimate == historical.conditional_current_estimate
    )
    assert current.change_since_previous.change_in_enacted_cost == Fraction(-1, 2)
    assert _open_in_new_process(tmp_path, historical.comparison_ref, trust_path) == historical

    unavailable = request.model_copy(update={"catalog_ref": moved.catalog_ref})
    still_v1 = read_temporal_policy_baseline(
        store,
        execute_temporal_policy_baseline(store, unavailable, trust=rules.trust),
        trust=rules.trust,
    )
    _assert_table(still_v1, (Fraction(1, 4),) * 3)
    pointed = still_v1.periods[-1]
    assert pointed.rule_edition.rule_ref == rules.v1
    assert pointed.draft_edition is not None and pointed.draft_edition.rule_ref == rules.draft
    old_rule = load_current_policy_rule(store, rules.v1)
    draft_rule = load_current_policy_rule(store, rules.draft)
    assert draft_rule.title == old_rule.title and draft_rule.text != old_rule.text

    with pytest.raises(ValueError, match="temporal_policy_stale_world_view"):
        execute_temporal_policy_baseline(
            store, request.model_copy(update={"known_at": _FEBRUARY_05}), trust=rules.trust
        )
    with pytest.raises(ValueError, match="temporal_policy_future_world_view"):
        execute_temporal_policy_baseline(
            store,
            later_request.model_copy(
                update={
                    "known_at": _JANUARY_28,
                    "state_on": _JANUARY_28.date(),
                    "previous_comparison_ref": None,
                }
            ),
            trust=rules.trust,
        )
    false_terms = _catalog_variant(store, rules, key, accepted_rate=Decimal("0.375"))
    with pytest.raises(ValueError, match="temporal_policy_foundry_rule_terms_mismatch"):
        execute_temporal_policy_baseline(
            store, request.model_copy(update={"catalog_ref": false_terms}), trust=rules.trust
        )

    for name, comparison in (
        ("historical", historical),
        ("current", current),
        ("draft-only-future", still_v1),
    ):
        (tmp_path / f"{name}.json").write_text(
            comparison.model_dump_json(indent=2), encoding="utf-8"
        )
    independent = {
        "case": _CASE,
        "profile": "v32-local-pdc-current-policy-20261203",
        "scope": _SCOPE.model_dump(),
        "opening_treasury": "8",
        "opening_recipient": "2",
        "days": ["2026-01-31", "2026-02-01", "2026-02-02"],
        "base_cost": ["1/2", "1", "1"],
        "shifted_cost": ["1/2", "1/2", "1"],
        "unavailable_enactment_cost": ["1/2"] * 3,
        "unchanged_practice_cost": "13/8",
        "empty_intervention_cost": "0",
        "draft_scenario_cost": "3/2",
        "confirmed": 180,
        "early_population": 250,
        "latest_completed": 182,
        "early_unreported": 26,
        "late_unreported": 2,
    }
    (tmp_path / "independent-calendar.json").write_text(
        json.dumps(independent, indent=2), encoding="utf-8"
    )
