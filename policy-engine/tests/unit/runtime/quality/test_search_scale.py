"""Exercise connected and modular search at the native numerical boundary."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from itertools import product
from typing import TYPE_CHECKING

from polisyos.core.artifacts import (
    ArtifactRef,
    FileSystemCAS,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
    validate_core_model_json_artifact,
)
from polisyos.core.contracts.fabric import DataSnapshot, DataSnapshotRef
from polisyos.foundry.methods.causal import NCMEngineMethod
from polisyos.ir.analytics.ncm import ExogenousSpec, NCMSpec, StructuralEquation, persist_ncm_spec
from polisyos.runtime.quality.search_scale import (
    _CANON,
    _PRODUCER,
    ScaleOutcomePoint,
    ScalePopulationOutcome,
    ScaleProfile,
    ScaleProposal,
    ScaleTrajectory,
    SearchScaleRequest,
    _bundle,
    _edges,
    _graph,
    _key,
    _kind,
    _put,
    _read,
    _read_trajectory,
    _ScaleOutput,
    _trajectory,
    execute_search_scale,
    read_search_scale,
)
from polisyos.scientist.policy_design import FiniteProgramBudget

if TYPE_CHECKING:
    from pathlib import Path

    import pytest

_DENSE = ("desk", "outreach")
_MODULAR = ("center_hours", "remote_hours")
_OUTCOMES = (
    ScaleOutcomePoint(period=1, overall="total_first", protected="group_first"),
    ScaleOutcomePoint(period=2, overall="total_second", protected="group_second"),
)


def make_scale_case(
    store: FileSystemCAS,
    *,
    side: tuple[int, int],
    disconnected: bool = False,
    snapshot_ref: DataSnapshotRef | None = None,
) -> SearchScaleRequest:
    """Produce a reproducible finite program family and selected symbolic model."""
    dependencies = {
        "desk": {},
        "outreach": {},
        "center_hours": {},
        "remote_hours": {},
        "screened": {"desk": 2} if disconnected else {"desk": 2, "outreach": 1},
        "matched": ({"outreach": 4} if disconnected else {"desk": 1, "outreach": 3, "screened": 1}),
        "center_access": {"center_hours": 2},
        "remote_access": {"remote_hours": 3},
        "total_first": {"screened": 1, "center_access": 1, "remote_access": 1},
        "group_first": {"matched": 1, "remote_access": 1},
        "total_second": {"total_first": 1, "matched": 1},
        "group_second": {"group_first": 1, "center_access": 1},
    }
    selected = persist_ncm_spec(
        ensure_ir_artifact_store(store),
        NCMSpec(
            endogenous_vars=list(dependencies),
            exogenous_specs=[
                ExogenousSpec(variable=f"u_{node}", associated_endogenous=node)
                for node in dependencies
            ],
            structural_equations=[
                StructuralEquation(
                    variable=node,
                    parents=list(coefficients),
                    exogenous=f"u_{node}",
                    equation_type="linear",
                    equation_params={"coefficients": coefficients},
                )
                for node, coefficients in dependencies.items()
            ],
            independence_model="dag_markov",
            fit_method="symbolic_controlled_local",
        ),
        inputs=(
            [input_ref_from_artifact_ref(snapshot_ref, role="observed_population")]
            if snapshot_ref is not None
            else None
        ),
    )
    proposals = tuple(
        ScaleProposal(
            label=f"{channels[0]}:{left}:{right}",
            do={channels[0]: left, channels[1]: right},
            resource_units=left + right,
        )
        for channels in (_DENSE, _MODULAR)
        for left, right in product(range(1, side[0] + 1), range(1, side[1] + 1))
    )
    return SearchScaleRequest(
        profile=ScaleProfile(
            world_scope="controlled municipal access",
            model_ref=ArtifactRef.model_validate(selected.model_dump(mode="python")),
            known_at=datetime(2026, 12, 3, tzinfo=UTC),
            evidence=dict.fromkeys(dependencies, 0.0),
            outcome_path=_OUTCOMES,
            protected_minimum=9,
            seed=23,
            budget=FiniteProgramBudget(
                joint_trials=len(proposals),
                work_units=2 * len(proposals),
                protected_trials=2,
                wall_seconds=480,
            ),
            attempts_per_program=2,
            tariff_microcredits_per_attempt=7,
        ),
        proposals=(
            *proposals,
            proposals[0].model_copy(update={"label": "same program in other words"}),
        ),
    )


def scale_oracle(proposal: ScaleProposal) -> tuple[tuple[float, float], tuple[float, float]]:
    """Independently compute the two finite periods for the selected original model."""
    do = proposal.do
    desk, outreach = do.get("desk", 0), do.get("outreach", 0)
    center, remote = do.get("center_hours", 0), do.get("remote_hours", 0)
    return (
        (2 * desk + outreach + 2 * center + 3 * remote, 3 * desk + 4 * outreach + 3 * remote),
        (
            5 * desk + 5 * outreach + 2 * center + 3 * remote,
            3 * desk + 4 * outreach + 2 * center + 3 * remote,
        ),
    )


def test_scale_population_outcome_bindings_are_explicit_stable_and_unbounded(
    tmp_path: Path,
) -> None:
    import pytest

    request = make_scale_case(FileSystemCAS(tmp_path), side=(1, 1))
    original = request.profile.model_dump(mode="python")
    assert all(not point.population_outcomes for point in request.profile.outcome_path)
    assert all("population_outcomes" not in point for point in original["outcome_path"])

    bindings = tuple(
        ScalePopulationOutcome(metric_id=f"output_{index}", population_id=f"district_{index}")
        for index in range(4)
    )
    populated = {
        **original,
        "outcome_path": [
            {
                **point.model_dump(mode="python"),
                "population_outcomes": bindings,
            }
            for point in request.profile.outcome_path
        ],
    }
    profile = ScaleProfile.model_validate(populated)
    assert len(profile.outcome_path[0].population_outcomes) == 4
    reordered = ScaleProfile.model_validate(
        {
            **populated,
            "outcome_path": [
                {
                    **point.model_dump(mode="python"),
                    "population_outcomes": tuple(reversed(bindings)),
                }
                for point in request.profile.outcome_path
            ],
        }
    )
    assert reordered == profile
    assert _key(reordered, "candidate") == _key(profile, "candidate")

    duplicate_population = (*bindings[:-1], bindings[0])
    with pytest.raises(ValueError, match="scale_outcome_population_outputs_must_be_distinct"):
        ScaleOutcomePoint(
            period=1,
            overall="total_first",
            protected="group_first",
            population_outcomes=duplicate_population,
        )
    with pytest.raises(ValueError, match="scale_outcome_population_outputs_must_be_distinct"):
        ScaleOutcomePoint(
            period=1,
            overall="total_first",
            protected="group_first",
            population_outcomes=(
                ScalePopulationOutcome(metric_id="total_first", population_id="district_0"),
            ),
        )

    period_specific_metrics = {
        **populated,
        "outcome_path": [
            populated["outcome_path"][0],
            {
                **request.profile.outcome_path[1].model_dump(mode="python"),
                "population_outcomes": tuple(
                    ScalePopulationOutcome(
                        metric_id=f"period_two_output_{index}", population_id=f"district_{index}"
                    )
                    for index in range(4)
                ),
            },
        ],
    }
    assert (
        len(
            ScaleProfile.model_validate(period_specific_metrics).outcome_path[1].population_outcomes
        )
        == 4
    )

    changed_bindings = (
        *bindings[:-1],
        ScalePopulationOutcome(metric_id="output_3", population_id="changed_district"),
    )
    inconsistent = {
        **populated,
        "outcome_path": [
            populated["outcome_path"][0],
            {
                **request.profile.outcome_path[1].model_dump(mode="python"),
                "population_outcomes": changed_bindings,
            },
        ],
    }
    with pytest.raises(
        ValueError, match="scale_outcome_population_outputs_must_be_stable_across_periods"
    ):
        ScaleProfile.model_validate(inconsistent)


def test_legacy_trajectory_read_does_not_change_the_historical_bytes(tmp_path: Path) -> None:
    from hashlib import sha256

    store = FileSystemCAS(tmp_path)
    request = make_scale_case(store, side=(1, 1))
    proposal = request.proposals[0]
    candidate = f"sha256:{'a' * 64}"
    model, _, _ = _graph(store, request.profile)
    payload = _trajectory(request.profile, model, proposal, candidate).model_dump(mode="json")
    assert "population_values" not in payload
    kind = _kind("trajectory")
    ref = store.put_json(
        payload,
        PutOptions(
            kind=kind,
            media_type="application/json",
            schema=SchemaInfo(name=kind, version="1.0"),
            producer=ProducerInfo(component=_PRODUCER.component, version="1.0"),
            inputs=[input_ref_from_artifact_ref(request.profile.model_ref, role="model")],
        ),
        canon_spec=_CANON,
        return_selected_profile=True,
    )
    before = store.get_bytes(ref)

    parsed = _read_trajectory(
        store,
        ref,
        request.profile,
        model,
        candidate,
        proposal,
    )

    after = store.get_bytes(ref)
    assert "population_values" not in json.loads(after)
    assert parsed.population_values == ()
    assert "population_values" not in parsed.model_dump(mode="json")
    assert sha256(before).digest() == sha256(after).digest()


def test_trajectory_reader_recomputes_population_values_with_current_manifest(
    tmp_path: Path,
) -> None:
    import pytest

    store = FileSystemCAS(tmp_path)
    request = make_scale_case(store, side=(1, 1))
    raw_profile = request.profile.model_dump(mode="python")
    bindings = (
        ScalePopulationOutcome(metric_id="matched", population_id="north"),
        ScalePopulationOutcome(metric_id="screened", population_id="south"),
    )
    raw_profile["outcome_path"] = [
        {
            **point.model_dump(mode="python"),
            "population_outcomes": bindings,
        }
        for point in request.profile.outcome_path
    ]
    profile = ScaleProfile.model_validate(raw_profile)
    model, _, _ = _graph(store, profile)
    proposal = request.proposals[0]
    candidate = f"sha256:{'b' * 64}"
    correct = _trajectory(profile, model, proposal, candidate)
    valid_ref = _put(store, "trajectory", correct, {"model": profile.model_ref})
    assert store.verify(valid_ref).ok
    reordered_values = tuple(
        dict(reversed(tuple(values.items()))) for values in correct.population_values
    )
    same_semantics = correct.model_copy(update={"population_values": reordered_values})
    reordered_ref = _put(store, "trajectory", same_semantics, {"model": profile.model_ref})
    assert reordered_ref == valid_ref
    assert _read_trajectory(store, reordered_ref, profile, model, candidate, proposal) == correct

    tampered_values = tuple(
        {"north": values["south"], "south": values["north"]} for values in correct.population_values
    )
    assert all(values["north"] != values["south"] for values in correct.population_values)
    tampered = correct.model_copy(update={"population_values": tampered_values})
    tampered_ref = _put(store, "trajectory", tampered, {"model": profile.model_ref})
    manifest = store.get_manifest(tampered_ref)
    assert manifest.artifact_schema.version == manifest.producer.version == "2.0"
    assert store.verify(tampered_ref).ok
    loaded = _read(store, "trajectory", tampered_ref, ScaleTrajectory, {"model": profile.model_ref})
    assert loaded.population_values == tampered_values
    assert tuple(tuple(values) for values in loaded.population_values) == tuple(
        tuple(values) for values in correct.population_values
    )
    assert tuple(set(values) for values in loaded.population_values) == tuple(
        set(values) for values in correct.population_values
    )
    with pytest.raises(ValueError, match="scale_trajectory_values_changed"):
        _read_trajectory(store, tampered_ref, profile, model, candidate, proposal)


def _terminal_ids(
    store: FileSystemCAS, ref: ArtifactRef
) -> dict[tuple[tuple[str, float], ...], str]:
    from polisyos.core.artifacts import load_core_json_artifact

    reader = read_search_scale(store, ref)
    output = {}
    for candidate, selected in reader.terminal_results.items():
        trace = load_core_json_artifact(store, selected)
        output[tuple(sorted(trace["do"].items()))] = candidate
    return output


def test_search_scale_reconciles_real_attempts_cache_and_complete_small_frontier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FileSystemCAS(tmp_path)
    request = make_scale_case(store, side=(2, 2))
    engine = NCMEngineMethod.pure_step
    numerical_dispatches = 0

    def interrupted_once(*args, **kwargs):
        nonlocal numerical_dispatches
        result = engine(*args, **kwargs)
        numerical_dispatches += 1
        if numerical_dispatches == 1:
            raise TimeoutError("controlled interruption after native execution")
        return result

    monkeypatch.setattr(NCMEngineMethod, "pure_step", staticmethod(interrupted_once))
    ref = execute_search_scale(store, request)
    reader = read_search_scale(FileSystemCAS(tmp_path), ref)
    assert reader.status == "complete"
    assert reader.counts is not None
    assert reader.counts.proposals == 9
    assert reader.counts.unique_programs == reader.counts.completed_new_trajectories == 8
    assert reader.counts.physical_attempts == numerical_dispatches == 9
    assert reader.counts.interrupted_attempts == reader.counts.repeated_attempts == 1
    assert reader.counts.physical_cost_microcredits == 63
    assert reader.topology == {"connected": 4, "modular": 4}

    rows = []
    ids = _terminal_ids(store, ref)
    for proposal in request.proposals[:-1]:
        outcome, group = scale_oracle(proposal)[1]
        if group >= request.profile.protected_minimum:
            identity = ids[tuple(sorted(proposal.do.items()))]
            rows.append((identity, (-outcome, -group, proposal.resource_units)))
    wanted = {
        i
        for i, current in rows
        if not any(
            j != i and other != current and all(a <= b for a, b in zip(other, current, strict=True))
            for j, other in rows
        )
    }
    assert set(reader.frontier) == wanted

    warm_ref = execute_search_scale(store, request.model_copy(update={"reuse_from": ref}))
    warm = read_search_scale(FileSystemCAS(tmp_path), warm_ref)
    assert warm.counts is not None
    assert warm.counts.cache_reads == 8
    assert warm.counts.physical_attempts == warm.counts.physical_cost_microcredits == 0
    assert warm.terminal_results == reader.terminal_results
    assert warm.frontier == reader.frontier

    switched_request = make_scale_case(store, side=(2, 2), disconnected=True)
    switched_ref = execute_search_scale(
        store, switched_request.model_copy(update={"reuse_from": ref})
    )
    switched = read_search_scale(FileSystemCAS(tmp_path), switched_ref)
    assert switched.counts is not None
    assert switched.counts.reader_programs == 8
    assert switched.counts.physical_attempts == 8
    assert switched.counts.cache_reads == 0
    assert switched.topology == {"modular": 8}
    assert switched.terminal_results != warm.terminal_results
    (tmp_path / "selected-small-oracle.json").write_text(
        json.dumps(
            {
                "request": request.model_dump(mode="json"),
                "oracle_frontier": sorted(wanted),
                "first_scope": reader.model_dump(mode="json"),
                "cache_scope": warm.model_dump(mode="json"),
                "switched_model_scope": switched.model_dump(mode="json"),
            },
            indent=2,
        ),
        encoding="utf-8",
    )


def test_search_scale_keeps_a_pre_screen_exclusion_out_of_confirmed_infeasibility(
    tmp_path: Path,
) -> None:
    from polisyos.runtime.quality.search_scale import _read, _ScaleOutput

    store = FileSystemCAS(tmp_path)
    request = make_scale_case(store, side=(1, 1))
    proposals = (
        *request.proposals,
        ScaleProposal(label="no-outcome-path", do={"unmodelled_slot": 1.0}, resource_units=0),
    )
    budget = request.profile.budget.model_copy(
        update={"joint_trials": request.profile.budget.joint_trials + 1}
    )
    request = request.model_copy(
        update={
            "proposals": proposals,
            "profile": request.profile.model_copy(update={"budget": budget}),
        }
    )

    result_ref = execute_search_scale(store, request)
    result = read_search_scale(FileSystemCAS(tmp_path), result_ref)

    assert result.status == "complete"
    assert result.counts is not None
    assert result.counts.unique_programs == 3
    assert result.counts.excluded_programs == 1
    assert result.counts.scheduled_programs == 2
    assert result.counts.confirmed_infeasible <= result.counts.reader_programs
    assert result.reason == "finite_space_examined"

    selection = _bundle(store, result_ref)
    output = _read(store, "received", selection.received, _ScaleOutput)
    excluded_trials = [trial for trial in output.run.trials if trial.status == "excluded"]
    assert len(excluded_trials) == result.counts.excluded_programs == 1
    assert excluded_trials[0].joint_result_ref is None
    altered_trials = tuple(
        trial.model_copy(update={"reasons": ("substituted_exclusion_basis",)})
        if trial.status == "excluded"
        else trial
        for trial in output.run.trials
    )
    altered_output = output.model_copy(
        update={"run": output.run.model_copy(update={"trials": altered_trials})}
    )
    altered_received = _put(
        store,
        "received",
        altered_output,
        {"planned": selection.planned, "calculated": selection.calculated},
    )
    altered_selection = selection.model_copy(update={"received": altered_received})
    altered_ref = _put(store, "selection", altered_selection, altered_selection.sources())

    refused = read_search_scale(FileSystemCAS(tmp_path), altered_ref)
    assert refused.status == "unreconciled"
    assert refused.reason == "scale_exclusion_basis_changed"
    assert refused.counts is None
    assert refused.frontier == ()


def test_v1_pre_screen_status_remains_history_only_and_reason_substitution_is_refused(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path)
    request = make_scale_case(store, side=(1, 1))
    proposals = (
        *request.proposals,
        ScaleProposal(label="no-outcome-path", do={"unmodelled_slot": 1.0}, resource_units=0),
    )
    budget = request.profile.budget.model_copy(
        update={"joint_trials": request.profile.budget.joint_trials + 1}
    )
    request = request.model_copy(
        update={
            "proposals": proposals,
            "profile": request.profile.model_copy(update={"budget": budget}),
        }
    )
    selected_ref = execute_search_scale(store, request)
    selected = _bundle(store, selected_ref)
    output = _read(
        store,
        "received",
        selected.received,
        _ScaleOutput,
        {"planned": selected.planned, "calculated": selected.calculated},
    )
    legacy_payload = output.model_dump(mode="json")
    row = next(row for row in legacy_payload["run"]["trials"] if row["status"] == "excluded")
    row["status"] = "infeasible"

    def put_v1_received(payload: dict[str, object]):
        kind = _kind("received")
        return store.put_json(
            payload,
            PutOptions(
                kind=kind,
                media_type="application/json",
                schema=SchemaInfo(name=kind, version="1.0"),
                producer=ProducerInfo(component=_PRODUCER.component, version="1.0"),
                inputs=_edges({"planned": selected.planned, "calculated": selected.calculated}),
            ),
            canon_spec=_CANON,
            return_selected_profile=True,
        )

    old_received = put_v1_received(legacy_payload)
    assert store.verify(old_received).ok
    assert store.get_manifest(old_received).artifact_schema == SchemaInfo(
        name=_kind("received"), version="1.0"
    )
    old_selection = selected.model_copy(update={"received": old_received})
    old_ref = _put(store, "selection", old_selection, old_selection.sources())

    history_read = read_search_scale(FileSystemCAS(tmp_path), old_ref)
    assert history_read.status == "legacy_history_only"
    assert history_read.legacy_history is not None
    assert history_read.legacy_history.authority == "history_only"
    assert history_read.legacy_history.source_schema == f"{_kind('received')}@1.0"
    assert history_read.legacy_history.artifact_payload == legacy_payload
    assert history_read.counts is None
    assert history_read.frontier == ()
    assert history_read.terminal_results == {}

    tampered_payload = legacy_payload.copy()
    tampered_payload["run"] = {**legacy_payload["run"]}
    tampered_payload["run"]["trials"] = [
        {**trial, "reasons": ["substituted exclusion reason"]}
        if trial["status"] == "infeasible" and trial["joint_result_ref"] is None
        else trial
        for trial in legacy_payload["run"]["trials"]
    ]
    tampered_received = put_v1_received(tampered_payload)
    tampered_selection = selected.model_copy(update={"received": tampered_received})
    tampered_ref = _put(store, "selection", tampered_selection, tampered_selection.sources())

    refused = read_search_scale(FileSystemCAS(tmp_path), tampered_ref)
    assert refused.status == "unreconciled"
    assert refused.reason == "scale_legacy_exclusion_replay_mismatch"
    assert refused.legacy_history is not None
    assert refused.legacy_history.artifact_payload == tampered_payload
    assert refused.counts is None
    assert refused.frontier == ()
    assert refused.terminal_results == {}


def test_scale_withholds_counts_if_duplicate_replaces_terminal(tmp_path: Path) -> None:
    from polisyos.runtime.quality.search_scale import _read, _ScaleCalculations, _ScaleOutput

    store = FileSystemCAS(tmp_path)
    ref = execute_search_scale(store, make_scale_case(store, side=(2, 2)))
    before = _bundle(store, ref)
    attempts = _read(store, "calculated", before.calculated, _ScaleCalculations)
    repeated = attempts.attempts[0].model_copy(update={"sequence": attempts.attempts[-1].sequence})
    altered_attempts = attempts.model_copy(update={"attempts": (*attempts.attempts[:-1], repeated)})
    assert len(altered_attempts.attempts) == len(attempts.attempts)
    altered_calc = _put(store, "calculated", altered_attempts, {"planned": before.planned})
    unchanged_projection = _read(store, "received", before.received, _ScaleOutput)
    altered_received = _put(
        store,
        "received",
        unchanged_projection,
        {"planned": before.planned, "calculated": altered_calc},
    )
    altered = before.model_copy(update={"calculated": altered_calc, "received": altered_received})
    wrong = _put(store, "selection", altered, altered.sources())
    refused = read_search_scale(FileSystemCAS(tmp_path), wrong)
    assert refused.status == "unreconciled"
    assert refused.reason == "scale_repeated_or_unbound_terminal"
    assert refused.counts is None
    assert refused.frontier == ()
    assert refused.terminal_results == {}


def test_scale_withholds_source_bound_counts_after_observation_is_lost(tmp_path: Path) -> None:
    import pytest

    from polisyos.fabric.connectors.base import ConnectionConfig
    from polisyos.fabric.data_plane.orchestrator import run_orchestrated_ingestion

    csv = tmp_path / "observations.csv"
    csv.write_text("category,period,count\nprotected,1,0\n", encoding="utf-8")
    cas = tmp_path / "cas"
    store = FileSystemCAS(cas)
    capture = run_orchestrated_ingestion(
        connector_manifest={
            "datasets": [{"connector_id": "files.tabular", "dataset_id": csv.stem}]
        },
        source="local observation",
        license_name="local rehearsal",
        cas_root=cas,
        connection_config=ConnectionConfig(url=csv.as_uri()),
    )
    assert capture.status == "completed" and capture.data_snapshot_ref is not None
    snapshot_ref = capture.data_snapshot_ref
    snapshot = validate_core_model_json_artifact(DataSnapshot, store, snapshot_ref)
    unbound = make_scale_case(store, side=(1, 1))
    request = make_scale_case(store, side=(1, 1), snapshot_ref=snapshot_ref)
    assert request.profile.model_ref.artifact_id == unbound.profile.model_ref.artifact_id
    assert (
        request.profile.model_ref.manifest_profile_sha256
        != unbound.profile.model_ref.manifest_profile_sha256
    )
    assert store.get_manifest(request.profile.model_ref.artifact_id).inputs == []
    selection = execute_search_scale(store, request)
    original = read_search_scale(FileSystemCAS(cas), selection)
    assert original.status == "complete" and original.counts is not None
    assert original.counts.physical_attempts == 2

    # Preserve selectors, model bytes and results while removing the observed payload alone.
    store._paths(snapshot.data_ref.artifact_id)[0].unlink()
    fresh = FileSystemCAS(cas)
    assert fresh.has(snapshot_ref) and fresh.has(request.profile.model_ref) and fresh.has(selection)
    assert all(fresh.has(ref) for ref in original.terminal_results.values())
    refused = read_search_scale(fresh, selection)
    assert refused.status == "unreconciled"
    assert refused.reason == "scale_model_input_unreadable"
    assert refused.authority == "candidate_only"
    assert refused.counts is None
    assert refused.frontier == ()
    assert refused.terminal_results == {}
    with pytest.raises(ValueError, match="scale_model_input_unreadable"):
        execute_search_scale(fresh, request)
