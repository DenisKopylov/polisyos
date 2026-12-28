"""Exercise the served comparison using compiler, Foundry, and N5 artifacts."""

from __future__ import annotations

import json
import subprocess
import sys
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import pytest

from polisyos.core.artifacts import (
    ArtifactRef,
    FileSystemCAS,
    PutOptions,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
)
from polisyos.core.canon import CanonSpec
from polisyos.core.compiler.report import CompileReport
from polisyos.core.contracts.execution_plan import ExecutionPlan, MethodDagNode
from polisyos.core.contracts.foundry import CompileRequest
from polisyos.core.registry import build_default_registry_bundle
from polisyos.foundry.compile.api import compile as compile_foundry
from polisyos.foundry.methods.catalog import ensure_causal_methods_registered
from polisyos.foundry.methods.catalog.causal.diagnostics import PolicyOverlapDiagnostic
from polisyos.ir.analytics.ncm import ExogenousSpec, NCMSpec, persist_ncm_spec
from polisyos.ir.governance.policy_spec import MechanismBinding
from polisyos.ir.governance.schedule import ScheduleSpec
from polisyos.ir.trinity import persist_trinity_bundle_artifact
from polisyos.pdc import WorldModelLimitations, WorldModelRecord
from polisyos.runtime.quality.generation_cycle import (
    GenerationCycleError,
    load_joint_simulation_result,
)
from polisyos.runtime.quality.n5_modelwise_program_comparison import (
    ModelwiseComparisonRead,
    ModelwiseProgramComparison,
    ModelwiseProgramRequest,
    _read_slots,
    execute_modelwise_program,
    read_modelwise_program,
)
from polisyos.runtime.quality.substrate_registry import persist_substrate_registry
from polisyos.runtime.quality.world_model_record import (
    PolicySlotBinding,
    build_world_model_record,
    load_world_model_record,
    world_model_artifact_views,
    world_model_record_content_hash,
)
from polisyos.scientist.orchestration.llm.cycle import persist_candidate_execution_plan
from polisyos.scientist.policy_design.schema import (
    PolicyCandidateSchema,
    TargetPopulationSpec,
    persist_policy_candidate_schema,
)
from tests._helpers import world_model_record as world_fixture
from tests.unit.runtime.quality.test_intervention_atom_binding import _bundle, _intervention
from tests.unit.runtime.quality.test_l05_causal_structure_qualification import _equation
from tools.ops_runners.runtime_cli import main as runtime_cli

_OUTCOME = "risk"
_VARIABLES = {"agents.income": "income", "government.balance": "balance"}
_POPULATION = "wartime_msme"
_Selection = tuple[Path, FileSystemCAS, ModelwiseProgramRequest, ModelwiseProgramRequest]


def _structures() -> tuple[NCMSpec, ...]:
    equations = [
        _equation("z"),
        _equation("income", intercept=2, coefficients={"z": 1.0}),
        _equation("balance", intercept=2, coefficients={"z": -1.0}),
        _equation("mediator", intercept=-2, coefficients={"income": 1.0}),
    ]
    risks = (
        _equation(_OUTCOME, intercept=-0.25, coefficients={"z": 0.25, "income": 0.25}),
        _equation(_OUTCOME, intercept=0.25, coefficients={"z": 0.75, "mediator": -0.25}),
        _equation(_OUTCOME, intercept=-0.75, coefficients={"income": 0.5}),
    )
    structures = []
    for risk in risks:
        member = [*equations, risk]
        structures.append(
            NCMSpec(
                endogenous_vars=[equation.variable for equation in member],
                exogenous_specs=[
                    ExogenousSpec(
                        variable=equation.exogenous, associated_endogenous=equation.variable
                    )
                    for equation in member
                ],
                structural_equations=member,
                is_acyclic=True,
                independence_model="dag_markov",
                fit_method="finite_observational_equivalence",
            )
        )
    return tuple(structures)


def _exact_risk(model: int, observed_z: int, income: Fraction) -> Fraction:
    delta = income - 2
    return (
        (1 + observed_z + delta) / 4,
        (1 + 3 * observed_z - delta) / 4,
        (1 + 2 * delta) / 4,
    )[model]


@pytest.fixture
def selection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Selection:
    """Persist one native shared graph, its scoped input, and three exact models."""
    original, _ = build_modelwise_selection(tmp_path, monkeypatch)
    return original


def build_modelwise_selection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    structures: tuple[NCMSpec, ...] | None = None,
    evidence_rows: tuple[dict[str, float], ...] | None = None,
    other_population: str | None = None,
    outcome: str = _OUTCOME,
) -> tuple[_Selection, ModelwiseProgramRequest | None]:
    """Compile the same native arms against candidate SCM and population variants."""
    store = FileSystemCAS(tmp_path / "cas")
    world_fixture._write_fabric_world_snapshot(tmp_path)
    monkeypatch.setattr(
        world_fixture,
        "FABRIC_PAYLOAD",
        {
            **world_fixture.FABRIC_PAYLOAD,
            "agents": {
                **{key: val[:1] for key, val in world_fixture.FABRIC_PAYLOAD["agents"].items()},
                "income": [2.0],
            },
            "government_balance": 2.0,
        },
    )
    snapshot_ref = world_fixture._data_snapshot_ref(store)
    registry = build_default_registry_bundle(store, return_selected_profile=True)
    model_spec = world_fixture._model_spec(snapshot_ref, registry.bundle_ref).model_copy(
        update={"calibrated": False, "calibration_ref": None}
    )
    interventions = [
        _intervention(
            intervention_id=arm,
            schedule=ScheduleSpec(start_step=0, duration_steps=1),
            params={"rate": Decimal(rate)},
        )
        for arm, rate in (("enacted", "0.25"), ("alternative", "0.5"))
    ]
    trinity = _bundle(interventions[0])
    policy = trinity.policy_spec.model_copy(
        update={
            "interventions": interventions,
            "mechanism_bindings": [
                MechanismBinding(
                    binding_id=f"{spec.intervention_id}_binding",
                    mechanism_id=spec.kind,
                    intervention_ids=[spec.intervention_id],
                )
                for spec in interventions
            ],
        }
    )
    trinity = trinity.model_copy(update={"model_spec": model_spec, "policy_spec": policy})
    ir = ensure_ir_artifact_store(store)
    candidate_ref = persist_policy_candidate_schema(
        store,
        PolicyCandidateSchema(
            candidate_id="finite_modelwise_comparison",
            trinity_bundle=trinity,
            target_population=TargetPopulationSpec(
                population_id=_POPULATION, description="Two synthetic equally weighted strata."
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
    # The shared compiled package also checks whether it has policy overlap evidence.
    # The controlled strata carry no policy weights, so this diagnostic holds empiric scope.
    ensure_causal_methods_registered()
    signature = PolicyOverlapDiagnostic.signature
    plan_ref, exact_trinity_ref = persist_candidate_execution_plan(
        store,
        ExecutionPlan(
            plan_id="modelwise-policy-overlap",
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
            policy_ref=exact_trinity_ref,
            registry_bundle_ref=registry.bundle_ref,
            method_execution_plan_ref=plan_ref,
            return_selected_profile=True,
        ),
    )
    assert compiled.ok, compiled
    report = CompileReport.model_validate(
        load_core_json_artifact(store, compiled.compile_report_ref)
    )
    assert report.program_graph_ref is not None
    models = tuple(
        ArtifactRef.model_validate(persist_ncm_spec(ir, structure).model_dump(mode="python"))
        for structure in (_structures() if structures is None else structures)
    )
    substrate = world_fixture._substrate_registry()
    substrate_ref = persist_substrate_registry(store, substrate)
    data_forge_binding = world_fixture._write_data_forge_binding(tmp_path)
    skg = world_fixture._skg_ref(tmp_path)
    graph_ref = report.program_graph_ref

    def world_ref(
        model_refs: tuple[ArtifactRef, ...], population_scope: str = _POPULATION
    ) -> ArtifactRef:
        return build_world_model_record(
            store,
            fabric_world_ref=world_fixture._fabric_ref(tmp_path),
            data_forge_snapshot_binding_path=data_forge_binding,
            data_snapshot_ref=snapshot_ref,
            model_spec=model_spec,
            skg_causal_prior_ref=skg,
            substrate_registry=substrate,
            substrate_registry_artifact_ref=substrate_ref,
            registry_bundle_artifact_ref=registry.bundle_ref,
            region_or_jurisdiction="UA-30",
            population_scope=population_scope,
            policy_domain="fiscal_credit",
            valid_time_scope="2026-05-24/2026-12-31",
            tx_time_scope="2026-05-24T12:00:00+00:00",
            resolution="firm_month",
            branch_mode=world_fixture.BranchMode.OBSERVED,
            policy_slot_ids=tuple(_VARIABLES),
            producer_ref="test.modelwise_program_comparison",
            program_graph_refs=(str(graph_ref.artifact_id),),
            program_graph_view_refs=(graph_ref,),
            ncm_refs=tuple(str(ref.artifact_id) for ref in model_refs),
            ncm_view_refs=model_refs,
            candidate_only=True,
            limitations=WorldModelLimitations(admissibility_blockers=("controlled_local_fixture",)),
            return_selected_profile=True,
            select_foundry_input_profiles=True,
        ).record_ref

    observed_risks = tuple(
        tuple(_exact_risk(index, z, Fraction(2 + z)) for z in (0, 1)) for index in range(3)
    )
    assert observed_risks == ((Fraction(1, 4), Fraction(3, 4)),) * 3
    evidence = tuple(
        {
            "z": float(z),
            "income": float(2 + z),
            "balance": float(2 - z),
            "mediator": float(z),
            _OUTCOME: float(risk),
        }
        for z, risk in enumerate(observed_risks[0])
    )
    request = ModelwiseProgramRequest(
        world_ref=world_ref(models[:2]),
        compile_report_ref=compiled.compile_report_ref,
        model_refs=models[:2],
        enacted_ids=("enacted",),
        alternative_ids=("alternative",),
        population_scope=_POPULATION,
        outcome=outcome,
        outcome_unit="probability",
        variable_map=_VARIABLES,
        evidence_rows=evidence if evidence_rows is None else evidence_rows,
        seed=23,
    )
    held = request.model_copy(update={"world_ref": world_ref(models), "model_refs": models})
    sibling = (
        request.model_copy(
            update={
                "world_ref": world_ref(models[:2], other_population),
                "population_scope": other_population,
            }
        )
        if other_population is not None
        else None
    )
    return (tmp_path, store, request, held), sibling


def _read_in_new_process(path: Path, ref_path: Path) -> ModelwiseComparisonRead:
    completed = subprocess.run(
        (
            sys.executable,
            "-B",
            "-m",
            "tools.ops_runners.runtime_cli",
            "scientist",
            "n5-compare-models",
            "--cas-root",
            str(path / "cas"),
            "--read",
            str(ref_path),
        ),
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    return ModelwiseComparisonRead.model_validate_json(completed.stdout)


def test_compiled_family_serves_exact_independent_contrasts(
    selection: _Selection, capsys: pytest.CaptureFixture[str]
) -> None:
    path, _, request, _ = selection
    request_json = path / "request.json"
    ref_json = path / "ref.json"
    request_json.write_text(request.model_dump_json(), encoding="utf-8")
    command = [
        "scientist",
        "n5-compare-models",
        "--cas-root",
        str(path / "cas"),
        "--request",
        str(request_json),
    ]
    assert runtime_cli(command) == 0
    result = ModelwiseComparisonRead.model_validate_json(capsys.readouterr().out)
    assert runtime_cli(command) == 0
    repeated = ModelwiseComparisonRead.model_validate_json(capsys.readouterr().out)
    # Native execution metrics and environment receipts have occurrence identities.
    assert repeated.model_dump(exclude={"comparison_ref"}) == result.model_dump(
        exclude={"comparison_ref"}
    )
    ref_json.write_text(result.comparison_ref.model_dump_json(), encoding="utf-8")
    fresh_read = _read_in_new_process(path, ref_json)
    assert fresh_read == result
    (path / "fresh-comparison.json").write_text(
        fresh_read.model_dump_json(indent=2), encoding="utf-8"
    )
    (path / "repeat-comparison.json").write_text(
        repeated.model_dump_json(indent=2), encoding="utf-8"
    )
    assert result.comparison_ref.manifest_profile_sha256
    assert result.authority == "candidate_k_sim_only"
    assert result.enacted_writes == {"agents.income": 2.5, "government.balance": 1.5}
    assert result.alternative_writes == {"agents.income": 3.0, "government.balance": 1.0}
    assert (result.population_scope, result.outcome, result.horizon) == (
        _POPULATION,
        _OUTCOME,
        "one_static_step",
    )
    assert tuple(row.model_ref for row in result.contrasts) == request.model_refs
    assert tuple(row.effect for row in result.contrasts) == (0.125, -0.125)
    for index, row in enumerate(result.contrasts):
        assert row.enacted == sum(_exact_risk(index, z, Fraction(5, 2)) for z in (0, 1)) / 2
        assert row.alternative == sum(_exact_risk(index, z, Fraction(3)) for z in (0, 1)) / 2
    assert result.structural_range == (-0.125, 0.125)


def test_third_structure_and_program_actuation_change_only_their_basis(
    selection: _Selection,
) -> None:
    path, store, original, held = selection

    def run(**update: object) -> ModelwiseComparisonRead:
        request = held.model_copy(update=update)
        return read_modelwise_program(store, execute_modelwise_program(store, request))

    baseline = run(world_ref=original.world_ref, model_refs=original.model_refs)
    assert baseline.structural_range == (-0.125, 0.125)
    admitted = run()
    assert admitted.structural_range == (-0.125, 0.25)
    assert admitted.contrasts[:2] == baseline.contrasts
    assert tuple(row.effect for row in admitted.contrasts) == (0.125, -0.125, 0.25)
    assert tuple(row.strata[0].alternative for row in admitted.contrasts) == (0.5, 0.0, 0.75)
    repeat = run()
    assert repeat.model_dump(exclude={"comparison_ref"}) == admitted.model_dump(
        exclude={"comparison_ref"}
    )
    assert admitted.compile_report_ref == baseline.compile_report_ref
    assert admitted.world_ref != baseline.world_ref
    assert admitted.enacted_writes == baseline.enacted_writes
    assert admitted.alternative_writes == baseline.alternative_writes
    repeated = run(replications=3)
    assert repeated.contrasts == admitted.contrasts
    assert repeated.structural_range == admitted.structural_range
    empty = run(enacted_ids=())
    assert empty.enacted_writes == {}
    assert tuple(row.enacted for row in empty.contrasts) == (0.5,) * 3
    assert (
        tuple(tuple(point.enacted for point in row.strata) for row in empty.contrasts)
        == ((0.25, 0.75),) * 3
    )
    assert tuple(row.alternative for row in empty.contrasts) == (0.625, 0.375, 0.75)
    changed = run(enacted_ids=("alternative",))
    assert changed.enacted_writes == admitted.alternative_writes
    assert tuple(row.enacted for row in changed.contrasts) == (0.625, 0.375, 0.75)
    assert changed.structural_range == (0.0, 0.0)
    assert tuple(row.effect for row in changed.contrasts) == (0.0,) * 3
    persisted = ModelwiseProgramComparison.model_validate(
        load_core_json_artifact(store, admitted.comparison_ref)
    )
    assert len(persisted.n5_runs) == 3 * 2 * 2
    assert all(run.result_ref.manifest_profile_sha256 for run in persisted.n5_runs)

    single = load_joint_simulation_result(persisted.n5_runs[0].result_ref, store=store)
    initial_sampling = single.trajectory_for("joint", ("enacted",)).points[0].replication_sampling
    assert initial_sampling is not None
    assert initial_sampling.status == "standard_error_not_estimated"
    assert initial_sampling.outcomes_standard_error[_OUTCOME] is None
    repeated_comparison = ModelwiseProgramComparison.model_validate(
        load_core_json_artifact(store, repeated.comparison_ref)
    )
    first = load_joint_simulation_result(repeated_comparison.n5_runs[0].result_ref, store=store)
    point = first.trajectory_for("joint", ("enacted",)).points[0]
    assert point.replication_sampling is not None
    assert point.replication_sampling.replicate_count == 3
    assert point.replication_sampling.outcomes_standard_error[_OUTCOME] == 0

    # Retain the comparison and provenance roles but substitute the other arm's output.
    first_run, second_run, *rest = persisted.n5_runs
    wrong_run = first_run.model_copy(update={"result_ref": second_run.result_ref})
    wrong = persisted.model_copy(update={"n5_runs": (wrong_run, second_run, *rest)})
    manifest = store.get_manifest(admitted.comparison_ref)
    first_role = "n5:0:0:enacted"
    wrong_ref = store.put_json(
        wrong,
        PutOptions(
            kind=manifest.kind,
            media_type=manifest.media_type,
            schema=manifest.artifact_schema,
            inputs=[
                input_ref_from_artifact_ref(second_run.result_ref, role=first_role)
                if edge.role == first_role
                else edge
                for edge in manifest.inputs
            ],
        ),
        canon_spec=CanonSpec(forbid_floats=False, forbid_nan_inf=True),
        return_selected_profile=True,
    )
    with pytest.raises(GenerationCycleError, match="joint_simulation_"):
        read_modelwise_program(store, wrong_ref)
    (path / "held-and-controls.json").write_text(
        json.dumps(
            {
                "two_scm_baseline": baseline.model_dump(mode="json"),
                "held_scm": admitted.model_dump(mode="json"),
                "held_scm_repeat": repeat.model_dump(mode="json"),
                "increased_replications": repeated.model_dump(mode="json"),
                "empty_control": empty.model_dump(mode="json"),
                "changed_enacted_program": changed.model_dump(mode="json"),
                "initial_sampling": initial_sampling.model_dump(mode="json"),
                "retained_sampling": point.replication_sampling.model_dump(mode="json"),
            },
            indent=2,
        ),
        encoding="utf-8",
    )


def test_profileless_scm_fails_closed(selection: _Selection) -> None:
    _, store, original, held = selection
    models = original.model_refs
    profileless = models[1].model_copy(update={"manifest_profile_sha256": None})
    request = original.model_copy(update={"model_refs": (models[0], profileless)})
    with pytest.raises(
        ValueError, match=r"modelwise_program_selected_source_required:ir\.ncm_spec"
    ):
        execute_modelwise_program(store, request)
    with pytest.raises(ValueError, match="modelwise_program_scm_denominator_mismatch"):
        execute_modelwise_program(store, held.model_copy(update={"model_refs": models}))


def test_modelwise_registered_slot_requires_a_selected_snapshot_layout(
    selection: _Selection,
) -> None:
    _, store, request, _ = selection
    world = load_world_model_record(store, request.world_ref)
    views = world_model_artifact_views(world)
    selected = world.slot_binding("agents.income")
    assert selected is not None
    changed = world.model_copy(
        update={
            "policy_slot_map": tuple(
                PolicySlotBinding.model_validate(
                    item.model_dump(mode="python") | {"state_path": None}
                )
                if item.slot_id == "agents.income"
                else item
                for item in world.policy_slot_map
            )
        }
    )
    changed = changed.model_copy(update={"content_hash": world_model_record_content_hash(changed)})
    checked = WorldModelRecord.model_validate(changed.model_dump(mode="json"))

    with pytest.raises(ValueError, match="modelwise_program_registered_scalar_layout_unresolved"):
        _read_slots(
            store,
            checked,
            views.bound_state_snapshot_ref,
            ("agents.income",),
        )
