"""Exercise an ordinary NL capacity selection through the durable worker and a fresh reader."""

from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from polisyos.core.artifacts import (
    ArtifactRef,
    ArtifactWriteOptions,
    FileSystemCAS,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
    validate_core_model_json_artifact,
)
from polisyos.core.contracts import DataSnapshot
from polisyos.core.security import CellSpec, CellTier, tenant_scope
from polisyos.data_forge.read_api.catalog import build_slice0_fixture_catalog_graph
from polisyos.fabric.connectors.base import ConnectionConfig
from polisyos.fabric.data_plane.orchestrator import run_orchestrated_ingestion
from polisyos.fabric.ingestion.ingestion_providers import resolve_ingestion_dependencies
from polisyos.ir import NCMSpec, persist_ncm_spec
from polisyos.runtime.http import dev_identity_middleware
from polisyos.runtime.http.security import build_fixture_identity_claims
from polisyos.runtime.http.services.adapters.core_run import (
    TerminalCoreRunSource,
    load_terminal_core_run_source,
)
from polisyos.runtime.http.services.run_paper_contracts import CapacityCandidateRunPaperCase
from polisyos.runtime.quality.capacity_candidate_handoff import (
    _CANON,
    _LEGACY_PRODUCER,
    _LEGACY_SCHEMA,
    CAPACITY_CANDIDATE_CONTEXT_KEY,
    CAPACITY_CANDIDATE_HANDOFF_KIND,
    CapacityCandidateSelection,
    read_capacity_candidate_binding,
    read_capacity_candidate_handoff,
    resolve_capacity_candidate_comparison,
)
from polisyos.runtime.quality.problem_framing import (
    FRAMING_CONTEXT_KEY,
    ProblemFramingReadback,
    ProblemFramingSelectionRequest,
)
from polisyos.runtime.quality.search_scale import (
    ScaleTrajectory,
    SearchScaleRequest,
    execute_search_scale,
    read_search_scale,
)
from polisyos.runtime.quality.substrate_registry import CatalogServingSourceSelection
from tests._helpers.capacity_paper_source_rights import (
    assert_capacity_paper_checks_current_source_rights,
)
from tests._helpers.control_worker import dispatch_one_control_job
from tests._helpers.runtime_http import build_runtime_api_env, close_runtime_api_env

_INTAKE = "/api/v1/control/runs/nl/framing"
_LAUNCH = "/api/v1/control/runs/nl"
_VALUES = {
    "staffed_hours": 50,
    "overall_capacity": 100,
    "protected_floor": 30,
    "north_capacity": 60,
    "south_capacity": 34,
}
_KNOWN_AT = datetime(2026, 12, 6, tzinfo=UTC)
_WORLD_SCOPE = "fictional records office"


def _frame(
    client: Any,
    hours: int,
    model_id: str,
    previous: ArtifactRef | None = None,
    protected_minimum: int = 31,
    district_ids: tuple[str, ...] = ("north", "south"),
) -> ProblemFramingReadback:
    excerpt = f"The fictional QA office has {hours} staffed hours for the candidate week."
    measurement_excerpt = "Record completed checks per eligible batch in the trial."
    question = (
        f"{excerpt} Compare overall capacity and a protected-cohort minimum "
        "spanning North and South. "
        f"{measurement_excerpt}"
    )
    payload: dict[str, object] = {
        "question": question,
        "language": "en",
        "frames": [
            {
                "frame_id": "allocation",
                "source_excerpt": excerpt,
                "problem_statement": excerpt,
                "domain": "records_office_qa",
                "objectives": [
                    {
                        "objective_id": "overall_service_capacity",
                        "description": "Estimate overall service slots across the framed districts",
                        "metric_id": "overall_capacity",
                        "direction": "maximize",
                    }
                ],
                "target_population": [
                    {
                        "population_id": district_id,
                        "name": district_id.title(),
                        "eligibility": (
                            "QA-ready batches in this district during the candidate week; "
                            "the protected cohort spans both districts and is not a third district"
                        ),
                    }
                    for district_id in district_ids
                ],
                "jurisdiction_time": {
                    "region": "fictional office",
                    "valid_time": "2026-12-07",
                    "as_of": "2026-12-06T00:00:00Z",
                    "policy_time": "2026-11-02",
                    "data_time": "2026-11-22",
                },
                "outcome": {
                    "target_variable": "overall_capacity",
                    "metric_id": "overall_capacity",
                    "estimand": "Overall service slots under declared staffing",
                    "direction": "maximize",
                },
                "measurement_version": "allocated_slots_v1",
                "candidate_lever_space": {
                    "allowed_operator_kinds": ["staffing_adjustment"],
                    "candidate_levers": [
                        {
                            "lever_id": "staffed_hours",
                            "operator_kind": "staffing_adjustment",
                            "instrument": "weekly rota",
                            "target_slot": "staffed_hours",
                        }
                    ],
                },
                "evidence_needs": [
                    {
                        "need_id": "ledger",
                        "question": "Which weekly ledger covers both groups?",
                        "required_for": "capacity inputs",
                    }
                ],
                "unknowns": [
                    {
                        "unknown_id": "completions",
                        "question": "Will they complete that many checks?",
                        "next_work": "Observe used slots and same-week completions.",
                    }
                ],
                "capacity_parameters": {"staffed_hours": str(hours)},
                "capacity_profile": {
                    "model_artifact_id": model_id,
                    "world_scope": _WORLD_SCOPE,
                    "known_at": _KNOWN_AT.isoformat(),
                    "protected_minimum": str(protected_minimum),
                    "evidence": {key: str(value) for key, value in _VALUES.items()},
                    "outcome_path": [[1, "overall_capacity", "protected_floor"]],
                    "population_outcomes": [
                        {
                            "period": 1,
                            "metric_id": "north_capacity",
                            "population_id": "north",
                        },
                        {
                            "period": 1,
                            "metric_id": "south_capacity",
                            "population_id": "south",
                        },
                    ],
                },
            }
        ],
    }
    frames = payload["frames"]
    assert isinstance(frames, list)
    measurement = deepcopy(frames[0])
    # Future completions are a hard unknown for the measurement question.
    # The allocation question asks only how many places can be offered.
    frames[0]["unknowns"] = []
    measurement.pop("capacity_parameters")
    measurement.pop("capacity_profile")
    measurement.update(
        frame_id="measurement",
        source_excerpt=measurement_excerpt,
        problem_statement=measurement_excerpt,
        measurement_version="completed_checks_per_eligible_v1",
    )
    frames.append(measurement)
    if previous is not None:
        payload["previous_revision_ref"] = previous.model_dump(mode="json")
    response = client.post(_INTAKE, json=payload)
    assert response.status_code == 200, response.text
    return ProblemFramingReadback.model_validate(response.json())


def _snapshot(tmp_path: Path, store: FileSystemCAS) -> ArtifactRef:
    source = tmp_path / "weekly-ledger.csv"
    source.write_text("group,eligible,completed\nNorth,75,66\nSouth,45,30\n", encoding="utf-8")
    capture = run_orchestrated_ingestion(
        connector_manifest={
            "datasets": [{"connector_id": "files.tabular", "dataset_id": source.stem}]
        },
        source="original fictional weekly QA ledger",
        license_name="local rehearsal",
        cas_root=store.root,
        connection_config=ConnectionConfig(url=source.as_uri()),
        ingestion_dependencies=resolve_ingestion_dependencies(store_factory=lambda _: store),
    )
    assert capture.status == "completed" and capture.data_snapshot_ref is not None
    return ArtifactRef.model_validate(capture.data_snapshot_ref.model_dump(mode="json"))


def _capacity_model(*, slots_per_hour: int = 2) -> NCMSpec:
    values = _VALUES
    return NCMSpec.model_validate(
        {
            "endogenous_vars": list(values),
            "exogenous_specs": [
                {"variable": f"u_{name}", "associated_endogenous": name} for name in values
            ],
            "structural_equations": [
                {
                    "variable": name,
                    "parents": [] if name == "staffed_hours" else ["staffed_hours"],
                    "exogenous": f"u_{name}",
                    "equation_type": "linear",
                    "equation_params": (
                        {"coefficients": {}, "intercept": value}
                        if name == "staffed_hours"
                        else {
                            "coefficients": {
                                "staffed_hours": (
                                    slots_per_hour
                                    if name in {"overall_capacity", "south_capacity"}
                                    else 1
                                )
                            },
                            "intercept": {
                                "overall_capacity": 0,
                                "protected_floor": -20,
                                "north_capacity": 10,
                                "south_capacity": -66,
                            }[name],
                        }
                    ),
                }
                for name, value in values.items()
            ],
            "fit_method": "declared_capacity_identity",
            "independence_model": "dag_markov",
        }
    )


def _search(
    store: FileSystemCAS,
    snapshot: ArtifactRef,
    frames: tuple[ProblemFramingReadback, ...],
    *,
    protected_minimum: int = 31,
    extra_input: ArtifactRef | None = None,
    slots_per_hour: int = 2,
    district_bindings: tuple[tuple[str, str], ...] = (
        ("north_capacity", "north"),
        ("south_capacity", "south"),
    ),
) -> tuple[ArtifactRef, dict[float, str]]:
    model = persist_ncm_spec(
        ensure_ir_artifact_store(store),
        _capacity_model(slots_per_hour=slots_per_hour),
        inputs=[
            input_ref_from_artifact_ref(snapshot, role="observation"),
            *(
                input_ref_from_artifact_ref(frame.revision_ref, role=f"frame_{index}")
                for index, frame in enumerate(frames)
            ),
            *([input_ref_from_artifact_ref(extra_input, role="extra")] if extra_input else []),
        ],
    )
    search = execute_search_scale(
        store,
        SearchScaleRequest.model_validate(
            {
                "profile": {
                    "world_scope": _WORLD_SCOPE,
                    "model_ref": model.model_dump(mode="json"),
                    "known_at": _KNOWN_AT,
                    "evidence": _VALUES,
                    "outcome_path": [
                        {
                            "period": 1,
                            "overall": "overall_capacity",
                            "protected": "protected_floor",
                            "population_outcomes": [
                                {"metric_id": metric_id, "population_id": population_id}
                                for metric_id, population_id in district_bindings
                            ],
                        }
                    ],
                    "protected_minimum": protected_minimum,
                    "seed": 23,
                    "budget": {
                        "joint_trials": 2,
                        "work_units": 2,
                        "protected_trials": 0,
                        "wall_seconds": 25,
                    },
                    "tariff_microcredits_per_attempt": 1,
                },
                "proposals": [
                    {"label": str(count), "do": {"staffed_hours": count}, "resource_units": count}
                    for count in (50, 51)
                ],
            }
        ),
    )
    result = read_search_scale(store, search)
    assert result.status == "complete"
    return search, {
        validate_core_model_json_artifact(ScaleTrajectory, store, ref).do["staffed_hours"]: arm
        for arm, ref in result.terminal_results.items()
    }


@pytest.mark.integration
def test_exact_capacity_handoff_survives_revision_and_withdraws_after_source_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The two native arms survive restart while a mismatched arm or missing basis refuses."""
    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
    monkeypatch.setenv("POLISYOS_CONTROL_STATE_STORE_BACKEND", "sqlite")
    monkeypatch.setenv("POLISYOS_CONTROL_SQLITE_PATH", str(tmp_path / "control.sqlite3"))
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    monkeypatch.setenv("POLISYOS_CACHE_HOME", str(tmp_path / "cache"))
    cell = CellSpec(tier=CellTier.SHARED, region="us-gov-west-1").cell_id
    author = build_fixture_identity_claims().model_copy(update={"cell_id": cell})
    monkeypatch.setattr(dev_identity_middleware, "build_fixture_identity_claims", lambda: author)
    catalog = tmp_path / "catalog"
    build_slice0_fixture_catalog_graph(catalog)
    env = build_runtime_api_env(
        tmp_path,
        app_kwargs={
            "catalog_source_selection": CatalogServingSourceSelection(
                snapshot_root=catalog,
                source_owner_root=catalog,
                database_relative_path=Path("catalog.duckdb"),
                catalog_run_profile="prod_full",
            ),
        },
    )
    try:
        client = env["client"]
        service = env["app"].state._control_service
        tenant = author.tenant_id
        with tenant_scope(None, tenant_id=tenant, cell_id=cell):
            store = FileSystemCAS(env["cas_root"], tenant_id=tenant, cell_id=cell)
            model_id = str(
                persist_ncm_spec(
                    ensure_ir_artifact_store(store),
                    _capacity_model(),
                ).artifact_id
            )
        first = _frame(client, 50, model_id)
        second = _frame(client, 51, model_id, first.revision_ref)
        restriction_changed = _frame(
            client, 50, model_id, second.revision_ref, protected_minimum=30
        )
        deleted_district = _frame(
            client,
            50,
            model_id,
            restriction_changed.revision_ref,
            protected_minimum=30,
            district_ids=("north",),
        )
        independent = _frame(client, 50, model_id)
        assert independent.revision_ref != first.revision_ref
        assert independent.revision.original_question == first.revision.original_question
        assert independent.revision.actor_subject == first.revision.actor_subject
        assert first.frame_scope_refs["allocation"] != second.frame_scope_refs["allocation"]
        assert first.frame_scope_refs["measurement"] == second.frame_scope_refs["measurement"]
        with tenant_scope(None, tenant_id=tenant, cell_id=cell):
            snapshot = _snapshot(tmp_path, store)
            search_ref, programs = _search(store, snapshot, (first, second))
            threshold_changed_search, threshold_changed_programs = _search(
                store,
                snapshot,
                (first, second, restriction_changed),
                protected_minimum=30,
            )
            original_counts = read_search_scale(store, search_ref).counts
            relaxed_counts = read_search_scale(store, threshold_changed_search).counts
            assert original_counts is not None and relaxed_counts is not None
            assert (
                original_counts.proposals,
                original_counts.confirmed_infeasible,
                original_counts.confirmed_feasible,
            ) == (2, 1, 1)
            assert (
                relaxed_counts.proposals,
                relaxed_counts.confirmed_infeasible,
                relaxed_counts.confirmed_feasible,
            ) == (2, 0, 2)
            request_frame = ProblemFramingSelectionRequest(
                revision_ref=second.revision_ref,
                frame_id="allocation",
                frame_scope_ref=second.frame_scope_refs["allocation"],
            )
            foreign_root_search, foreign_programs = _search(
                store,
                snapshot,
                (first, second, independent),
            )
            with pytest.raises(ValueError, match="capacity_candidate_model_framing_family_changed"):
                resolve_capacity_candidate_comparison(
                    store,
                    framing=request_frame,
                    snapshot_ref=snapshot,
                    tenant_id=tenant,
                    cell_id=cell,
                    selection=CapacityCandidateSelection(
                        search_ref=foreign_root_search,
                        selected_program_id=foreign_programs[51],
                    ),
                )
            changed_cut, changed_programs = _search(
                store,
                snapshot,
                (first, second),
                protected_minimum=35,
            )
            with pytest.raises(ValueError, match="capacity_candidate_assumption_profile_changed"):
                resolve_capacity_candidate_comparison(
                    store,
                    framing=request_frame,
                    snapshot_ref=snapshot,
                    tenant_id=tenant,
                    cell_id=cell,
                    selection=CapacityCandidateSelection(
                        search_ref=changed_cut,
                        selected_program_id=changed_programs[51],
                    ),
                )
            changed_model, other_programs = _search(
                store,
                snapshot,
                (first, second),
                slots_per_hour=3,
            )
            with pytest.raises(ValueError, match="capacity_candidate_assumption_profile_changed"):
                resolve_capacity_candidate_comparison(
                    store,
                    framing=request_frame,
                    snapshot_ref=snapshot,
                    tenant_id=tenant,
                    cell_id=cell,
                    selection=CapacityCandidateSelection(
                        search_ref=changed_model,
                        selected_program_id=other_programs[51],
                    ),
                )
            deleted_source_search, deleted_source_programs = _search(
                store,
                snapshot,
                (first, second, restriction_changed, deleted_district),
                protected_minimum=30,
            )
            with pytest.raises(
                ValueError,
                match="capacity_candidate_population_outcome_binding_required",
            ):
                resolve_capacity_candidate_comparison(
                    store,
                    framing=ProblemFramingSelectionRequest(
                        revision_ref=deleted_district.revision_ref,
                        frame_id="allocation",
                        frame_scope_ref=deleted_district.frame_scope_refs["allocation"],
                    ),
                    snapshot_ref=snapshot,
                    tenant_id=tenant,
                    cell_id=cell,
                    selection=CapacityCandidateSelection(
                        search_ref=deleted_source_search,
                        selected_program_id=deleted_source_programs[50],
                    ),
                )
            unapproved = validate_core_model_json_artifact(DataSnapshot, store, snapshot).data_ref
            extra_input_ref, extra_programs = _search(
                store,
                snapshot,
                (first, second),
                extra_input=unapproved,
            )
            with pytest.raises(
                ValueError, match="capacity_candidate_model_input_outside_source_basis"
            ):
                resolve_capacity_candidate_comparison(
                    store,
                    framing=request_frame,
                    snapshot_ref=snapshot,
                    tenant_id=tenant,
                    cell_id=cell,
                    selection=CapacityCandidateSelection(
                        search_ref=extra_input_ref,
                        selected_program_id=extra_programs[51],
                    ),
                )

        def dispatch(
            frame: ProblemFramingReadback,
            hours: int | None,
            *,
            selected_search: ArtifactRef = search_ref,
            selected_programs: dict[float, str] = programs,
        ) -> Any:
            context = {
                FRAMING_CONTEXT_KEY: {
                    "revision_ref": frame.revision_ref.model_dump(mode="json"),
                    "frame_id": "allocation",
                    "frame_scope_ref": frame.frame_scope_refs["allocation"],
                },
            }
            if hours is not None:
                context[CAPACITY_CANDIDATE_CONTEXT_KEY] = {
                    "search_ref": selected_search.model_dump(mode="json"),
                    "selected_program_id": selected_programs[hours],
                }
            response = client.post(
                _LAUNCH,
                headers={"Idempotency-Key": uuid4().hex},
                json={
                    "request": frame.revision.submission.question,
                    "execution_profile": "dev",
                    "llm_model": "Qwen/Qwen3-235B-A22B-Instruct-2507-FP8",
                    "max_iterations": 1,
                    "data_source": {"data_snapshot_ref": snapshot.model_dump(mode="json")},
                    "context": context,
                },
            )
            assert response.status_code == 200, response.text
            job_id = response.json()["job_id"]
            dispatch_one_control_job(
                store=service._control_store,
                handler=service._process_control_job,
                expected_job_id=job_id,
            )
            return service._control_store.get_job(job_id)

        blocked = client.post(
            _LAUNCH,
            headers={"Idempotency-Key": uuid4().hex},
            json={
                "request": second.revision.submission.question,
                "execution_profile": "dev",
                "llm_model": "Qwen/Qwen3-235B-A22B-Instruct-2507-FP8",
                "max_iterations": 1,
                "data_source": {"data_snapshot_ref": snapshot.model_dump(mode="json")},
                "context": {
                    FRAMING_CONTEXT_KEY: {
                        "revision_ref": second.revision_ref.model_dump(mode="json"),
                        "frame_id": "measurement",
                        "frame_scope_ref": second.frame_scope_refs["measurement"],
                    },
                },
            },
        )
        assert blocked.status_code == 422, blocked.text
        assert blocked.json()["code"] == "nl_framing_selection_not_current"
        assert blocked.headers["X-Control-Pre-Admission-Outcome"] == "not_created"
        wrong_arm = dispatch(second, 50)
        assert wrong_arm.state == "failed", wrong_arm
        assert (wrong_arm.error_message or "").startswith("nl_capacity_candidate_not_admitted:")
        assert "candidate_proposal_ref" not in wrong_arm.progress
        original = dispatch(first, 50)
        changed = dispatch(second, 51)
        threshold_changed = dispatch(
            restriction_changed,
            50,
            selected_search=threshold_changed_search,
            selected_programs=threshold_changed_programs,
        )
        legacy = dispatch(first, None)
        assert (
            original.state
            == changed.state
            == threshold_changed.state
            == legacy.state
            == "completed"
        ), (original, changed, threshold_changed, legacy)
        assert "capacity_candidate_handoff_ref" not in legacy.progress
        served_job = client.get(f"/api/v1/control/jobs/{changed.job_id}")
        assert served_job.status_code == 200, served_job.text
        assert served_job.json()["progress"]["producer_cost_projection_status"] == "reconciled"

        reader = author.model_copy(update={"sub": "fixture-second-reader"})
        monkeypatch.setattr(
            dev_identity_middleware, "build_fixture_identity_claims", lambda: reader
        )
        original_url = f"/api/v1/runs/{original.progress['core_run_id']}"
        revised_url = f"/api/v1/runs/{changed.progress['core_run_id']}"
        first_paper = client.get(f"{original_url}/paper")
        revised_paper = client.get(f"{revised_url}/paper")
        assert first_paper.status_code == revised_paper.status_code == 200, (
            first_paper.text,
            revised_paper.text,
        )
        for report, access in ((first_paper, original_url), (revised_paper, revised_url)):
            packet = report.json()
            case = packet["case_record"]
            assert case["availability"] == "candidate_capacity"
            assert case["authority_purpose"] == "candidate_only"
            assert case["measurement_basis"] == {
                "mode": "assumptions_only",
                "measured_input_count": 0,
                "assumed_input_count": len(_VALUES),
                "equation_derivation": "not_established",
                "source_currentness": "not_established",
            }
            for invalid in (
                {"mode": "declared_inputs_matched"},
                {"measured_input_count": 1},
                {"assumed_input_count": 0},
                {"assumed_input_count": True},
                {"assumed_input_count": -1},
                {"source_currentness": "recomputed"},
                {"equation_derivation": "established"},
            ):
                with pytest.raises(ValueError):
                    CapacityCandidateRunPaperCase.model_validate(
                        {**case, "measurement_basis": {**case["measurement_basis"], **invalid}}
                    )
            assert "snapshot_derivation_not_established" in case["comparison"]["limits"]
            missing = deepcopy(case)
            missing["comparison"]["limits"].remove("snapshot_derivation_not_established")
            with pytest.raises(ValueError, match="capacity_candidate_review_limits_missing"):
                CapacityCandidateRunPaperCase.model_validate(missing)
            assert case["capacity_handoff_ref"]["kind"] == CAPACITY_CANDIDATE_HANDOFF_KIND
            assert any(
                row["artifact_ref"] == case["capacity_handoff_ref"]
                for row in packet["artifact_links"]
            )
            assert client.get(
                f"{access}/case-inspection", params=packet["replay_pins"]
            ).content == (report.content)
        old_pins = first_paper.json()["replay_pins"]
        (tmp_path / "capacity-paper.json").write_text(
            json.dumps({"original": first_paper.json(), "revised": revised_paper.json()}, indent=2),
            encoding="utf-8",
        )
        assert client.get(f"{original_url}/paper", params=old_pins).content == first_paper.content
        assert client.get(f"{revised_url}/paper", params=old_pins).status_code == 409
        assert_capacity_paper_checks_current_source_rights(
            env,
            reader_claims=reader,
            ledger_path=tmp_path / "weekly-ledger.csv",
            snapshot_ref=snapshot,
            paper=first_paper.json(),
            monkeypatch=monkeypatch,
        )

        with tenant_scope(None, tenant_id=tenant, cell_id=cell):
            fresh = FileSystemCAS(env["cas_root"], tenant_id=tenant, cell_id=cell)
            terminals = [
                load_terminal_core_run_source(
                    store=fresh,
                    core_runs_root=service._core_runs_root,
                    run_id=job.progress["core_run_id"],
                )
                for job in (original, changed, threshold_changed, legacy)
            ]
            refs = [
                ArtifactRef.model_validate(job.progress["capacity_candidate_handoff_ref"])
                for job in (original, changed, threshold_changed)
            ]
            assert all(ref.kind == CAPACITY_CANDIDATE_HANDOFF_KIND for ref in refs)
            assert len(terminals[3].manifest.outputs) == 1
            old, new, relaxed = [
                read_capacity_candidate_handoff(fresh, terminal, ref)
                for terminal, ref in zip(terminals[:3], refs, strict=True)
            ]
            current_manifest = fresh.get_manifest(refs[0])
            assert (
                current_manifest.artifact_schema.version == current_manifest.producer.version == "3"
            )
            retained = old.model_dump(mode="json")
            retained["comparison"]["limits"].remove("snapshot_derivation_not_established")

            def write_retained(
                *, version: str = "3", payload: dict[str, Any] | None = None
            ) -> tuple[TerminalCoreRunSource, ArtifactRef]:
                schema = (
                    _LEGACY_SCHEMA
                    if version == "1"
                    else current_manifest.artifact_schema.model_copy(update={"version": version})
                )
                producer = (
                    _LEGACY_PRODUCER
                    if version == "1"
                    else current_manifest.producer.model_copy(update={"version": version})
                )
                selected = fresh.put_json(
                    retained if payload is None else payload,
                    ArtifactWriteOptions(
                        kind=refs[0].kind,
                        media_type=refs[0].media_type,
                        schema=schema,
                        producer=producer,
                        inputs=list(current_manifest.inputs),
                        tenant_context=current_manifest.tenant_context,
                    ),
                    canon_spec=_CANON,
                    return_selected_profile=True,
                )
                source = terminals[0]
                manifest = source.manifest.model_copy(
                    update={"outputs": [old.proposal_ref, selected]}
                )
                return replace(source, manifest=manifest), selected

            with pytest.raises(ValueError, match="capacity_candidate_retained_limits_changed"):
                read_capacity_candidate_handoff(fresh, *write_retained())
            with pytest.raises(
                ValueError, match="capacity_candidate_legacy_population_outcomes_forbidden"
            ):
                read_capacity_candidate_binding(fresh, *write_retained(version="2"))
            with pytest.raises(
                ValueError, match="capacity_candidate_legacy_population_outcomes_forbidden"
            ):
                read_capacity_candidate_binding(fresh, *write_retained(version="1"))
            old_shaped = old.model_dump(mode="json")
            for trajectory_payload in (
                old_shaped["comparison"]["selected"],
                *old_shaped["comparison"]["alternatives"],
            ):
                trajectory_payload.pop("population_values", None)
            for point_payload in old_shaped["comparison"]["outcome_path"]:
                point_payload.pop("population_outcomes", None)
            previous = read_capacity_candidate_binding(
                fresh, *write_retained(version="2", payload=old_shaped)
            )
            assert not previous.comparison.selected.population_values

            assert old.comparison.selected.values == ((100, 30),)
            assert new.comparison.selected.values == ((102, 31),)
            assert relaxed.comparison.selected.values == ((100, 30),)
            assert old.comparison.selected.population_values == ({"north": 60, "south": 34},)
            assert new.comparison.selected.population_values == ({"north": 61, "south": 36},)
            assert relaxed.comparison.selected.population_values == ({"north": 60, "south": 34},)
            assert (
                sum(old.comparison.selected.population_values[0].values())
                != old.comparison.selected.values[0][0]
            )
            assert old.comparison.selected.values[0][1] == 30
            assert old.authority_purpose == new.authority_purpose == "candidate_only"
            assert old.frame_scope_ref != new.frame_scope_ref
            assert old.data_snapshot_ref == new.data_snapshot_ref == snapshot
            from polisyos.runtime.quality.generation_source import GenerationSourceRepository

            load_selected = GenerationSourceRepository.load_candidate_proposal_for_served_job

            def with_unresolved_group(
                repository: GenerationSourceRepository, *args: Any, **kwargs: Any
            ) -> Any:
                proposal = load_selected(repository, *args, **kwargs)
                copied = proposal.model_copy(deep=True)
                levers = copied.problem.candidate_lever_space.candidate_levers
                levers.append(levers[0].model_copy(update={"lever_id": "shared_staff"}))
                return copied

            with monkeypatch.context() as changed_group:
                changed_group.setattr(
                    GenerationSourceRepository,
                    "load_candidate_proposal_for_served_job",
                    with_unresolved_group,
                )
                with pytest.raises(ValueError, match="capacity_candidate_program_review_required"):
                    read_capacity_candidate_handoff(fresh, terminals[0], refs[0])
            assert read_capacity_candidate_handoff(fresh, terminals[0], refs[0]) == old
            source_data = validate_core_model_json_artifact(DataSnapshot, fresh, snapshot)
            fresh._paths(source_data.data_ref.artifact_id)[0].unlink()
            assert read_capacity_candidate_binding(fresh, terminals[0], refs[0]) == old
            with pytest.raises(ValueError, match="capacity_candidate_search_unreconciled"):
                read_capacity_candidate_handoff(fresh, terminals[0], refs[0])
        for surface, reason in (
            ("paper", "run_paper_source_invalid"),
            ("case-inspection", "case_inspection_source_invalid"),
        ):
            refused = client.get(f"{original_url}/{surface}", params=old_pins)
            assert refused.status_code == 409 and refused.json()["code"] == reason
    finally:
        close_runtime_api_env(env)
