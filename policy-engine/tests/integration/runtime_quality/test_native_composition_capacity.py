"""Execute and re-open a selected native composition beyond the legacy roster size."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from typing import TYPE_CHECKING

import pytest

from polisyos.core.artifacts import (
    CoreJsonReadBoundsRefusalError,
    CoreJsonReadLimits,
    PutOptions,
    load_core_json_artifact,
    validate_core_model_json_artifact,
)
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts import ExecPlan, ExecuteRequest, resolve_limit
from polisyos.foundry.execute import create_program_graph_actuation_selection
from polisyos.ir.trinity import ModelSpec
from polisyos.runtime.quality.candidate_mechanism_registry import (
    execute_candidate_mechanism_registry,
    read_candidate_mechanism_registry,
)
from polisyos.runtime.quality.design_axes import executed_composition as owner
from polisyos.runtime.quality.design_axes.composition_capacity import (
    NATIVE_COMPOSITION_OPERATION,
    NATIVE_COMPOSITION_UNIT,
)
from polisyos.runtime.quality.design_search_portfolio import (
    DesignSearchMetric,
    DesignSearchProgram,
    DesignSearchRead,
    DesignSearchRequest,
    _compile_input,
    execute_design_search_portfolio,
    read_design_search_portfolio,
)
from polisyos.runtime.quality.temporal_policy_baseline import read_temporal_policy_baseline
from polisyos.runtime.quality.world_model_record import (
    load_world_model_record,
    world_model_artifact_views,
)
from polisyos.scientist.policy_design import FiniteProgramAxis, FiniteProgramBudget
from tests._helpers.candidate_mechanism_registry import build_candidate_mechanism_case
from tests._helpers.design_search_portfolio import (
    ACCESS,
    BURDEN,
    FLOOR,
    _compile_program,
    _decision,
    _measurement,
    _policy,
)
from tests._helpers.policy_package import _action

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.integration


def _profile(count: int):
    return resolve_limit(
        operation=NATIVE_COMPOSITION_OPERATION,
        unit=NATIVE_COMPOSITION_UNIT,
        constraints={"executor": count},
        profile_version="native-composition-41.v1",
    )


def test_forty_one_native_participants_roundtrip_and_reject_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = build_candidate_mechanism_case(
        tmp_path,
        incomes=(8.0, 16.0),
        additional_objectives=(
            {
                "objective_id": "burden",
                "description": "Limit burden.",
                "metric_id": BURDEN,
                "direction": "minimize",
            },
        ),
    )
    store = case.store
    baseline = read_temporal_policy_baseline(store, case.request.baseline_ref, trust=case.trust)
    world = load_world_model_record(store, baseline.request.world_ref)
    views = world_model_artifact_views(world)
    model = ModelSpec.model_validate(load_core_json_artifact(store, views.model_spec_ref))
    target = {"kind": "predicate", "field": "id", "operator": "==", "value": 0}
    policy = _policy(
        "forty_one_measures",
        *(_action(f"step{i:02}", i, target, ".001") for i in range(41)),
    )
    registry_ref = asyncio.run(
        execute_candidate_mechanism_registry(
            store,
            case.request.model_copy(update={"grammar_refs": (case.persist_grammar(policy),)}),
            trust=case.trust,
        )
    )
    registry = read_candidate_mechanism_registry(store, registry_ref, trust=case.trust)
    assert len(registry.candidates) == 1
    candidate = registry.candidates[0]
    report_ref = _compile_program(case, candidate.policy, views, model)
    prepared = _compile_input(
        store,
        candidate=candidate,
        case_id=case.problem.design_problem_id,
        report_ref=report_ref,
        world=world,
        seed=0,
    )
    assert prepared is not None and prepared.request is not None

    # The same compiled plan can still select one action and persist/read the
    # unprofiled historical schema without an enlarged roster.
    plan = validate_core_model_json_artifact(ExecPlan, store, prepared.request.exec_plan_ref)
    single_selection = create_program_graph_actuation_selection(
        store,
        program_ref=plan.program_ref,
        exec_plan_ref=prepared.request.exec_plan_ref,
        selected_intervention_ids=("step00",),
    )
    single_request = ExecuteRequest.model_validate(
        {
            **prepared.request.model_dump(mode="python"),
            "schema_version": "1.1",
            "actuation_selection_ref": single_selection,
        }
    )
    single_execution, single_ref = owner.execute_composed_program(
        store, single_request, candidate_ref=candidate.candidate_id
    )
    assert single_execution.ok and single_ref is not None
    single = owner.read_executed_composition(store, single_ref)
    assert len(single.participants) == 1 and single.composition_limit is None
    assert store.get_manifest(single_ref).artifact_schema.version == "1.0"

    calls: list[object] = []
    with monkeypatch.context() as guard:
        guard.setattr(owner, "execute", lambda *_args, **_kwargs: calls.append(True))
        with pytest.raises(ValueError, match="composition_participant_profile_required"):
            owner.execute_composed_program(
                store, prepared.request, candidate_ref=candidate.candidate_id
            )
        with pytest.raises(ValueError, match="composition_participant_budget_exceeded"):
            owner.execute_composed_program(
                store,
                prepared.request,
                candidate_ref=candidate.candidate_id,
                composition_limit=_profile(40),
            )
        tiny = CoreJsonReadLimits(
            max_bytes=1, max_depth=128, max_elements=1_000_000, max_manifest_bytes=256_000
        )
        with pytest.raises(CoreJsonReadBoundsRefusalError):
            owner.execute_composed_program(
                store,
                prepared.request,
                candidate_ref=candidate.candidate_id,
                composition_limit=_profile(41),
                direct_read_limits=tiny,
            )
    assert not calls

    definitions = {
        metric: _measurement(store, metric, baseline.measurement_version)
        for metric in (ACCESS, BURDEN, FLOOR)
    }
    decision_ref = _decision(case, definitions, scenario_worlds=(baseline.request.world_ref,))
    binding = world.slot_binding("agents.income")
    assert binding is not None
    metrics = tuple(
        DesignSearchMetric(
            metric_id=metric,
            definition_ref=definitions[metric],
            slot_id="agents.income",
            slot_unit=binding.unit,
            population_ref="resident",
            population_positions=positions,
            threshold=threshold,
        )
        for metric, positions, threshold in (
            (ACCESS, (), 10.8),
            (BURDEN, (0,), 10.8),
            (FLOOR, (0,), 9.6),
        )
    )
    search_request = DesignSearchRequest(
        registry_ref=registry_ref,
        world_ref=baseline.request.world_ref,
        decision_ref=decision_ref,
        model_worlds={"controlled": baseline.request.world_ref},
        axes=(
            FiniteProgramAxis(metric_id=ACCESS, unit="ratio", direction="maximize"),
            FiniteProgramAxis(metric_id=BURDEN, unit="ratio", direction="minimize"),
        ),
        metrics=metrics,
        programs=(
            DesignSearchProgram(
                candidate_id=candidate.candidate_id, compile_reports={"controlled": report_ref}
            ),
        ),
        budget=FiniteProgramBudget(joint_trials=1, work_units=1),
    )
    selected = _profile(41)
    direct_limits = CoreJsonReadLimits(
        max_bytes=8_000_000,
        max_depth=128,
        max_elements=1_000_000,
        max_manifest_bytes=256_000,
    )
    search_ref = execute_design_search_portfolio(
        store,
        search_request,
        trust=case.trust,
        composition_limit=selected,
        direct_read_limits=direct_limits,
    )
    with pytest.raises(ValueError, match="composition_participant_profile_mismatch"):
        read_design_search_portfolio(store, search_ref, trust=case.trust)
    search = read_design_search_portfolio(
        store,
        search_ref,
        trust=case.trust,
        composition_limit=selected,
        direct_read_limits=direct_limits,
    )
    assert search.composition_read_limit == selected
    ref_path, trust_path, limit_path = (
        tmp_path / "search-ref.json",
        tmp_path / "trust.json",
        tmp_path / "composition-limit.json",
    )
    ref_path.write_text(search_ref.model_dump_json(), encoding="utf-8")
    trust_path.write_text(case.trust.model_dump_json(), encoding="utf-8")
    limit_path.write_text(selected.model_dump_json(), encoding="utf-8")
    direct_path = tmp_path / "composition-direct-read-limits.json"
    direct_path.write_text(
        json.dumps(
            {
                "max_bytes": direct_limits.max_bytes,
                "max_depth": direct_limits.max_depth,
                "max_elements": direct_limits.max_elements,
                "max_manifest_bytes": direct_limits.max_manifest_bytes,
            }
        ),
        encoding="utf-8",
    )
    cli = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "tools.ops_runners.runtime_cli",
            "scientist",
            "search-policy-designs",
            "--cas-root",
            str(store.root),
            "--trust",
            str(trust_path),
            "--read",
            str(ref_path),
            "--composition-limit",
            str(limit_path),
            "--composition-direct-read-limits",
            str(direct_path),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )
    assert cli.returncode == 0, cli.stderr
    assert DesignSearchRead.model_validate_json(cli.stdout) == search
    ref = search.composition_refs[candidate.candidate_id]["controlled"]
    with pytest.raises(ValueError, match="composition_participant_profile_mismatch"):
        owner.read_executed_composition(store, ref)
    with pytest.raises(ValueError, match="composition_participant_profile_mismatch"):
        owner.read_executed_composition(store, ref, composition_limit=_profile(42))
    result = owner.read_executed_composition(
        store, ref, composition_limit=selected, direct_read_limits=direct_limits
    )
    assert len(result.participants) == 41
    assert result.certificate is not None and len(result.certificate.input_subdesigns) == 41
    assert result.composition_limit == selected
    evidence = search.composition_evidence[candidate.candidate_id]["controlled"]
    assert evidence.selected_rows_status == "consumer_asserted"
    assert evidence.direct_artifact_reads == "consumer_asserted_bounded_per_artifact"
    assert evidence.dependent_source_reads == "not_established"
    assert evidence.interaction_coverage == "not_established"
    assert evidence.certificate_verdict == result.certificate.verdict

    # A changed observer mask may be replayed as an assertion, never as
    # independently verified scope or a stronger composition certificate.
    altered_mask = load_core_json_artifact(store, ref)
    prior_rows = altered_mask["participants"][0]["selected_rows"]
    altered_mask["participants"][0]["selected_rows"] = [1]
    assert prior_rows != [1]
    manifest = store.get_manifest(ref)
    mask_ref = store.put_json(
        altered_mask,
        PutOptions(
            kind=manifest.kind,
            media_type=manifest.media_type,
            schema=manifest.artifact_schema,
            producer=manifest.producer,
            inputs=manifest.inputs,
        ),
        canon_spec=CanonSpec(forbid_floats=False, exclude_none=False),
        return_selected_profile=True,
    )
    altered = owner.read_executed_composition(
        store, mask_ref, composition_limit=selected, direct_read_limits=direct_limits
    )
    assert altered.participants[0].selected_rows == (1,)
    assert (
        owner.composition_evidence_reading(
            altered, direct_read_limits=direct_limits, include_obligation_codes=True
        )
        == evidence
    )
    assert "unresolved_obligation_codes" not in owner.composition_evidence_reading(
        altered, direct_read_limits=direct_limits
    ).model_dump(mode="json")

    changed = load_core_json_artifact(store, ref)
    changed["participants"].pop(20)
    manifest = store.get_manifest(ref)
    forged = store.put_json(
        changed,
        PutOptions(
            kind=manifest.kind,
            media_type=manifest.media_type,
            schema=manifest.artifact_schema,
            producer=manifest.producer,
            inputs=manifest.inputs,
        ),
        canon_spec=CanonSpec(forbid_floats=False, exclude_none=False),
        return_selected_profile=True,
    )
    with pytest.raises(ValueError, match="participant_denominator_mismatch"):
        owner.read_executed_composition(store, forged, composition_limit=selected)
