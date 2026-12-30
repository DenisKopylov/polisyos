"""N7 ACQ-01 bridge regressions with compiler-owned WDI evidence."""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest


@pytest.mark.parametrize(
    ("case", "expected_family", "compiled_geography", "expected_refusal"),
    [
        ("positive", "gdp_per_capita", "DE", None),
        (
            "wrong_metric",
            "unemployment_rate",
            "DE",
            "measurement_requirement_metric_mismatch",
        ),
        ("wrong_scope", "gdp_per_capita", "PL", "measurement_requirement_scope_mismatch"),
        ("missing_compiler_report", "gdp_per_capita", "DE", "n7_compiler_report_readback_failed"),
    ],
    ids=("positive", "wrong-metric", "wrong-scope", "removed-compiler-cas"),
)
def test_n7_controller_rebuilds_wdi_context_from_persisted_compiler_basis(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    expected_family: str,
    compiled_geography: str,
    expected_refusal: str | None,
) -> None:
    """The N7 controller consumes its persisted compiler report and preserves limits."""

    from polisyos.core.artifacts import load_core_json_artifact
    from polisyos.data_requirement import DataRequirementCompilationReport
    from polisyos.pdc import gy_content_hash
    from polisyos.runtime.quality.acquisition_planner import (
        AcquisitionReceipt,
        RecordedAcquisitionOwnerGateway,
        l1_variable_availability_requirement_gap,
        validate_persisted_data_requirement_compilation_report,
    )
    from polisyos.runtime.quality.data_state_substrate import L1VariableAvailability
    from polisyos.runtime.quality.design_problem import (
        DESIGN_PROBLEM_V3_SCHEMA_VERSION,
        DesignProblem,
    )
    from polisyos.runtime.quality.generation_cycle import (
        GenerationCycleController,
        GenerationCycleError,
        ValuePortObservation,
    )
    from polisyos.runtime.quality.substrate_registry import (
        build_substrate_registry_from_existing_catalogs,
        catalog_serving_source_scope,
        require_catalog_source_registry_binding,
    )
    from polisyos.scientist.orchestration.engine.budget import BudgetLimit, BudgetState
    from tests._helpers import selected_substrate_source_context
    from tests._helpers.catalog_source_admission import _write_substrate_catalog_fixture
    from tests.unit.remediation.test_acq_01 import (
        _acq01_verified_job_execution,
        _compiled_data_requirement_spec,
        _ContextRecordingSimulation,
        _fixture_candidate,
        _FixtureAcquisitionGrounding,
        _problem,
        _published_worldbank_owner,
        _real_acq01_before_context,
        _real_acq01_route,
    )

    problem_id = f"acq01_compiled_wdi_{case}"
    scope_profile = {
        "profile_id": f"{problem_id}-scope",
        "jurisdiction": compiled_geography,
        "time_window": {"start": "2020", "end": "2020"},
        "time_role": "observation_time",
        "granularity": "annual",
    }
    problem = _problem(
        problem_id=problem_id,
        statement="Examine synthetic GDP per capita observations for German firms in 2020.",
        domain="fiscal_credit",
        runtime_hints={"n7_scope_profile": scope_profile},
    )
    lever = problem.candidate_lever_space.candidate_levers[0].model_copy(
        update={"target_slot": "agents.income"}
    )
    problem = problem.model_copy(
        update={
            "schema_version": DESIGN_PROBLEM_V3_SCHEMA_VERSION,
            "jurisdiction_time": problem.jurisdiction_time.model_copy(
                update={"region": "DE", "valid_time": "2020", "data_time": "2020"}
            ),
            "candidate_lever_space": problem.candidate_lever_space.model_copy(
                update={"candidate_levers": [lever]}
            ),
        }
    )
    problem = DesignProblem.model_validate(problem.model_dump(mode="python"))
    assert "n7_data_requirement_specs" not in problem.runtime_hints

    with (
        _acq01_verified_job_execution(tmp_path, problem) as job,
        _published_worldbank_owner(
            tmp_path / "published-wdi", monkeypatch, artifact_store=job.store
        ) as selected_owner,
    ):
        store = job.store
        verified_scope = job.verified_scope
        execution_scope_binding = job.execution_scope_binding
        context_owner = job.context_owner
        source = selected_owner.catalog_source
        _write_substrate_catalog_fixture(source.repo_root)
        with catalog_serving_source_scope(source):
            registry = build_substrate_registry_from_existing_catalogs(source.repo_root)
            require_catalog_source_registry_binding(source.repo_root, registry, source)
        # Keep the problem and the pre-write world fixed in Germany even when
        # the compiled requirement deliberately asks for another country.
        prior_context = _real_acq01_before_context(
            tmp_path / "prior-context",
            problem,
            artifact_store=store,
            selected_registry=registry,
            world_model_scope={
                "region_or_jurisdiction": problem.jurisdiction_time.region,
                "valid_time_scope": problem.jurisdiction_time.valid_time,
                "policy_domain": problem.domain,
                "population_scope": "firms",
            },
        )
        candidate = _fixture_candidate(
            problem,
            world_ref=prior_context.world_model_record.world_model_record_id,
            target_world_slots=("agents.income",),
            candidate_id="candidate_metric_test",
        )
        compiler_spec = _compiled_data_requirement_spec(problem, family=expected_family)

        def reject_unselected_catalog(*_args: Any, **_kwargs: Any) -> None:
            pytest.fail("N7 discarded its selected publisher in favor of an ambient catalog.")

        monkeypatch.setattr(
            selected_substrate_source_context,
            "select_substrate_source_context",
            reject_unselected_catalog,
        )
        with (
            _real_acq01_route(
                tmp_path / "selected-wdi-route",
                problem,
                candidate_content_hash=candidate.atom.content_hash,
                requirement_ref=compiler_spec.requirement_id,
                target_world_slots=("agents.income",),
                artifact_store=store,
                execution_scope_binding=execution_scope_binding,
                prior_context=prior_context,
                # Keep the *requested* family on the dependency edge while
                # the actual fetched measurement stays GDP per capita. This
                # exercises the measurement check, including a mislabeled write.
                compiled_requirement_family=expected_family,
                data_spec_override=compiler_spec,
                selected_metric="gdp_per_capita",
                selected_owner=selected_owner,
            ) as route,
            catalog_serving_source_scope(route.catalog_source),
        ):
            gateway = RecordedAcquisitionOwnerGateway(
                artifacts_by_requirement={
                    compiler_spec.requirement_id: route.owner_artifact,
                }
            )
            gateway.catalog = route.catalog
            gateway.providers = route.providers

            class _CandidatePort:
                async def __call__(self, current: Any, *, cycle_index: int) -> Any:
                    del cycle_index
                    return SimpleNamespace(
                        status="generated",
                        design_problem_ref=gy_content_hash(current.model_dump(mode="json")),
                        candidates=(candidate,),
                        surrogate_rankings=(
                            SimpleNamespace(
                                candidate_id=candidate.candidate_id,
                                score=0.2,
                                voi_estimate=0.2,
                            ),
                        ),
                        grounding_dispositions=(),
                    )

            class _AvailabilityValuePort:
                def __call__(
                    self,
                    *,
                    candidate: Any,
                    problem: Any,
                    **_kwargs: Any,
                ) -> ValuePortObservation:
                    gap = l1_variable_availability_requirement_gap(
                        candidate_id=candidate.candidate_id,
                        candidate_content_hash=candidate.atom.content_hash,
                        design_problem_ref=gy_content_hash(problem.model_dump(mode="json")),
                        availability=L1VariableAvailability(
                            variable_id=expected_family,
                            status="unavailable",
                            dataset_count=0,
                            metric_binding_count=0,
                            observation_count=0,
                            coverage_ref=(
                                "repo://production_data/dataset_catalog.duckdb"
                                f"#variable/{expected_family}"
                            ),
                        ),
                        authority_level=(problem.authority_profile.requested_authority_level),
                    )
                    # L1 names the unavailable variable. The value port emits
                    # the same routing code for every missing panel.
                    driver = "acquire_data:value_panel_data_missing"
                    return ValuePortObservation(
                        status="value_blocked",
                        candidate_id=candidate.candidate_id,
                        authority_blockers=(driver,),
                        reason=("The selected L1 owner reports the variable unavailable."),
                        decision_grade="blocked",
                        acquisition_requirement=gap,
                    )

            simulation = _ContextRecordingSimulation(pending_n5=True)
            controller = GenerationCycleController(
                generation_port=_CandidatePort(),
                grounding_port=_FixtureAcquisitionGrounding(
                    issue_code="acquire_data:value_panel_data_missing"
                ),
                simulation_port=simulation,
                value_port=_AvailabilityValuePort(),
                acquisition_owner_gateway=gateway,
                repo_root=route.catalog_source.repo_root,
                artifact_store=store,
                cycle_substrate_context=prior_context,
                candidate_cycle_context_artifact_owner=context_owner,
                candidate_cycle_verified_nl_job_scope=verified_scope,
                measurement_root_execution_binding=execution_scope_binding,
                authority_scope="contract_testing",
            )
            simulation.controller = controller
            prior_context_ref = controller._persist_resolve_and_bind_cycle_substrate_context(
                prior_context,
                previous_problem=problem,
                problem=problem,
            )
            prior_readback = context_owner.resolve_for_current_job(
                prior_context_ref,
                problem=problem,
                repo_root=route.catalog_source.repo_root,
                verified_nl_job_scope=verified_scope,
            )
            assert prior_readback.context == prior_context
            assert controller._cycle_substrate_context == prior_context
            prior_context = controller._cycle_substrate_context

            observed_reentry_errors: list[GenerationCycleError] = []
            if case == "missing_compiler_report":
                original_reentry = controller._reenter_cycle_after_n7_acquisition
                original_get_bytes = type(store).get_bytes

                def reenter_without_compiler_report(
                    current_problem: Any,
                    **kwargs: Any,
                ) -> Any:
                    receipt = kwargs["acquisition_receipt"]
                    basis_binding = receipt.requirement_basis_binding
                    assert basis_binding is not None
                    report_ref = basis_binding.compiler_report_ref
                    report_payload = load_core_json_artifact(store, report_ref)
                    removed_report["ref"] = report_ref
                    removed_report["payload"] = report_payload

                    def get_bytes_without_report(
                        selected_store: Any,
                        ref: Any,
                        *args: Any,
                        **read_kwargs: Any,
                    ) -> bytes:
                        selected_id = getattr(ref, "artifact_id", ref)
                        if selected_store is store and str(selected_id) == str(
                            report_ref.artifact_id
                        ):
                            raise FileNotFoundError("compiler report CAS bytes removed")
                        return original_get_bytes(selected_store, ref, *args, **read_kwargs)

                    monkeypatch.setattr(type(store), "get_bytes", get_bytes_without_report)
                    try:
                        return original_reentry(current_problem, **kwargs)
                    except GenerationCycleError as exc:
                        observed_reentry_errors.append(exc)
                        raise

                removed_report: dict[str, Any] = {}
                monkeypatch.setattr(
                    controller,
                    "_reenter_cycle_after_n7_acquisition",
                    reenter_without_compiler_report,
                )
            elif case in {"wrong_metric", "wrong_scope"}:
                original_rebuild = controller._rebuild_n7_acq01_route_context

                def capture_rebuild_error(*args: Any, **kwargs: Any) -> Any:
                    try:
                        return original_rebuild(*args, **kwargs)
                    except GenerationCycleError as exc:
                        observed_reentry_errors.append(exc)
                        raise

                monkeypatch.setattr(
                    controller,
                    "_rebuild_n7_acq01_route_context",
                    capture_rebuild_error,
                )

            run = asyncio.run(
                controller.run(
                    problem,
                    budget_state=BudgetState(
                        limits={"run": BudgetLimit(key="run", max_usd=Decimal("5.0"))}
                    ),
                    min_cycles=1,
                    max_cycles=1,
                )
            )
            assert len(run.acquisition_receipts) == 1, (
                run.blocked_reason,
                run.cycles[0].counterexample.diagnostic.code,
            )
            receipt = AcquisitionReceipt.model_validate(run.acquisition_receipts[0])
            assert len(receipt.owner_artifacts) == 1
            assert receipt.owner_artifacts[0].content_hash == route.owner_artifact.content_hash
            assert receipt.owner_artifacts[0].requirement_ref == compiler_spec.requirement_id
            assert receipt.requirement_basis_binding is not None
            assert route.owner_artifact.requirement_ref == compiler_spec.requirement_id
            assert receipt.requirement_basis_binding.scenario_id == problem.design_problem_id
            assert receipt.requirement_basis_binding.compiler_report_ref.kind == (
                "runtime.data_requirement_compilation_report"
            )

            if case == "missing_compiler_report":
                assert removed_report
                persisted_report = DataRequirementCompilationReport.model_validate(
                    removed_report["payload"]
                )
                binding = receipt.requirement_basis_binding
                report_ref = removed_report["ref"]
                assert report_ref == binding.compiler_report_ref
                assert persisted_report.metadata.get("producer") == "data_requirement_compiler"
                assert persisted_report.scenario_id == binding.scenario_id
                assert persisted_report.producer_report_ref == binding.producer_report_ref
                assert persisted_report.input_content_hash == binding.input_content_hash
                assert persisted_report.requirement_basis == binding.resolution
                assert (
                    tuple(spec.model_dump(mode="json") for spec in persisted_report.specs)
                    == receipt.compiled_requirement_specs
                )
                # Receipt validation reads the compiler artifact first.
                assert run.terminal_status == "blocked"
                assert run.blocked_reason == "n7_receipt_invalid"
                assert len(observed_reentry_errors) == 1
                assert expected_refusal in str(observed_reentry_errors[0])
                assert len(simulation.observations) == 1
                assert controller._candidate_cycle_context_job_ref == prior_context_ref
                assert controller._cycle_substrate_context is prior_context
                problems = validate_persisted_data_requirement_compilation_report(
                    store, receipt.requirement_basis_binding, require_selected_writer_profile=True
                )
                assert [problem["code"] for problem in problems] == [expected_refusal]
            else:
                compiler_report_payload = load_core_json_artifact(
                    store, receipt.requirement_basis_binding.compiler_report_ref
                )
                compiler_report = DataRequirementCompilationReport.model_validate(
                    compiler_report_payload
                )
                assert compiler_report.metadata.get("producer") == "data_requirement_compiler"
                assert compiler_report.scenario_id == problem.design_problem_id
                binding = receipt.requirement_basis_binding
                assert compiler_report.producer_report_ref == binding.producer_report_ref
                assert compiler_report.input_content_hash == binding.input_content_hash
                assert compiler_report.requirement_basis == binding.resolution
                assert (
                    validate_persisted_data_requirement_compilation_report(
                        store, receipt.requirement_basis_binding
                    )
                    == ()
                )
                receipt_specs = tuple(receipt.compiled_requirement_specs)
                report_specs = tuple(spec.model_dump(mode="json") for spec in compiler_report.specs)
                assert report_specs == receipt_specs
                selected_specs = tuple(
                    spec
                    for spec in compiler_report.specs
                    if spec.requirement_id == route.owner_artifact.requirement_ref
                )
                assert len(selected_specs) == 1
                selected_spec = selected_specs[0]
                assert selected_spec.model_dump(mode="json") == compiler_spec.model_dump(
                    mode="json"
                )
                assert selected_spec.required_data_families == (expected_family,)
                assert selected_spec.metadata["scope_profile"]["jurisdiction"] == compiled_geography
                assert selected_spec.metadata["scope_profile"]["time_role"] == "observation_time"
                assert store.verify(route.data_snapshot_ref).ok
                assert store.verify(route.evidence.measurement_root_ref).ok

                if expected_refusal is None:
                    assert run.synthetic is True
                    assert run.blocked_reason is None
                    assert run.cycles[0].simulation.status == "simulation_pending_n5"
                    assert len(simulation.observations) == 2
                    before, after = simulation.observations
                    assert before[0] is prior_context
                    assert after[0] is controller._cycle_substrate_context
                    assert after[0] is not prior_context
                    assert after[0].world_model_record.world_model_record_id == after[1]
                    assert after[1] == route.world_build.record.world_model_record_id
                    assert controller._candidate_cycle_context_job_ref is not None
                    assert controller._candidate_cycle_context_job_ref != prior_context_ref

                    old_denials = set(prior_context.may_not_use_for)
                    assert old_denials
                    measurement_denials = {
                        "unverified_measurement_requirement:catalog_resolution_is_candidate_only",
                        "unverified_measurement_requirement:"
                        "catalog_quality_score_is_source_asserted",
                        "unverified_measurement_requirement:"
                        "worldbank_indicator_id_may_be_request_fallback",
                    }
                    assert old_denials.issubset(after[0].may_not_use_for)
                    assert measurement_denials.issubset(after[0].may_not_use_for)
                    readback = context_owner.resolve_for_current_job(
                        controller._candidate_cycle_context_job_ref,
                        problem=problem,
                        repo_root=route.catalog_source.repo_root,
                        verified_nl_job_scope=verified_scope,
                    )
                    assert readback.context == after[0]
                    assert old_denials.issubset(readback.context.may_not_use_for)
                    assert measurement_denials.issubset(readback.context.may_not_use_for)
                else:
                    assert run.terminal_status == "blocked"
                    assert run.blocked_reason == "n7_acq01_measurement_root_custody_invalid"
                    assert len(observed_reentry_errors) == 1
                    assert expected_refusal in str(observed_reentry_errors[0])
                    assert len(simulation.observations) == 1
                    assert controller._candidate_cycle_context_job_ref == prior_context_ref
                    assert controller._cycle_substrate_context is prior_context


def test_n7_selected_catalog_refuses_conflicting_regime_version(tmp_path: Path) -> None:
    """Rebuild with a changed data-catalog regime while retaining the code-owned epoch."""
    from polisyos.runtime.quality.substrate_registry import (
        SubstrateRegistryError,
        default_substrate_catalog_paths,
        load_l5_catalog_authority,
    )
    from tests._helpers.catalog_source_admission import _write_substrate_catalog_fixture

    _write_substrate_catalog_fixture(tmp_path, include_graphs=False)
    paths = default_substrate_catalog_paths(tmp_path)
    correct = load_l5_catalog_authority(paths, repo_root=tmp_path)
    expected = correct.latest_schema_regime()
    epoch_path = paths.epoch_schema_regime_registry_path
    assert epoch_path is not None

    data_registry = json.loads(paths.schema_regime_registry_path.read_bytes())
    epoch_registry = json.loads(epoch_path.read_bytes())
    regime_id = expected.schema_regime_id
    data_registry["regimes"][regime_id] = dict(epoch_registry["regimes"][regime_id])
    data_registry["regimes"][regime_id]["source_version"] = "wrong-owner-version"
    paths.schema_regime_registry_path.write_text(json.dumps(data_registry), encoding="utf-8")

    with pytest.raises(SubstrateRegistryError) as failure:
        load_l5_catalog_authority(paths, repo_root=tmp_path)
    assert failure.value.code == "l5_schema_regime_owner_sources_disagree"
    assert regime_id in str(failure.value)
