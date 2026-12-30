"""ACQ-01 regression coverage for the N7 requirement handoff."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, cast

import pytest

import polisyos.runtime.quality.generation_cycle as generation_cycle_module
import polisyos.runtime.quality.joint_simulation_horizon as n5_horizon
from polisyos.core.artifacts import ArtifactID as CASArtifactID
from polisyos.core.artifacts import (
    ArtifactManifest,
    ArtifactStore,
    ArtifactWriteOptions,
    FileSystemCAS,
    VerificationReport,
)
from polisyos.core.artifacts import ArtifactRef as CASArtifactRef
from polisyos.core.artifacts import InputRef as CASInputRef
from polisyos.core.canon import CanonSpec
from polisyos.data_requirement import (
    CAPABILITY_REQUIREMENT_RESOLUTION_SCHEMA_VERSION,
    DataQualityMinimums,
    DataRequirementCompilationReport,
    DataRequirementScope,
    DataRequirementSpec,
)
from polisyos.pdc import gy_content_hash
from polisyos.runtime.quality.acquisition_planner import (
    AcquisitionAffectedRegion,
    AcquisitionCaptureProvenance,
    AcquisitionOwnerArtifact,
    AcquisitionReceipt,
    AcquisitionWorldSnapshot,
    RecordedAcquisitionOwnerGateway,
    value_input_world_knowledge_requirement_gap,
)
from polisyos.runtime.quality.cycle_substrate import build_cycle_substrate_context
from polisyos.runtime.quality.data_forge_binding import MeasurementRootExecutionBinding
from polisyos.runtime.quality.design_problem import (
    DESIGN_PROBLEM_V3_SCHEMA_VERSION,
    CandidateLever,
    CandidateLeverSpace,
    DesignObjective,
    DesignProblem,
    DesignStakeholder,
    EvidenceAcquisitionNeeds,
    JurisdictionTimeSemantics,
    NLProvenance,
    OutcomeOfInterest,
)
from polisyos.runtime.quality.generation_cycle import (
    CandidateGroundingObservation,
    GenerationCycleController,
    JointSimulationPort,
    SimulationPortObservation,
    ValuePortObservation,
)
from polisyos.runtime.quality.substrate_registry import (
    SubstrateCoverage,
    SubstrateLayer,
    SubstrateRegistration,
    SubstrateRegistry,
    SubstrateSchemaRegime,
    SubstrateTrustTier,
    build_substrate_registry,
    build_substrate_registry_entry,
)
from polisyos.scientist.orchestration.engine.budget import BudgetLimit, BudgetState

REPO_ROOT = Path(os.environ.get("POLISYOS_TEST_REPO_ROOT", Path(__file__).resolve().parents[3]))
_ACQ01_ROUTE_STORE_UNSPECIFIED = object()
_ACQ01_ROUTE_VALUE_PORT_UNSPECIFIED = object()
_ACQ01_ROUTE_EXECUTION_BINDING_UNSPECIFIED = object()


class _RecordingN5Controller(n5_horizon.JointSimulationHorizonController):
    """Record requests while retaining the canonical N5 controller lifecycle."""

    def __init__(self) -> None:
        super().__init__()
        self.requests: list[Any] = []

    def run(self, request: Any) -> Any:
        self.requests.append(request)
        return super().run(request)


class _BaseOnlyArtifactStore:
    """Expose the base store contract while withholding raw manifest bytes."""

    def __init__(self, store: ArtifactStore) -> None:
        self._store = store
        self.read_calls: int = 0

    def has(self, artifact_id: CASArtifactID | CASArtifactRef) -> bool:
        self.read_calls += 1
        return self._store.has(artifact_id)

    def get_bytes(self, artifact_id: CASArtifactID | CASArtifactRef) -> bytes:
        self.read_calls += 1
        return self._store.get_bytes(artifact_id)

    def get_manifest(self, artifact_id: CASArtifactID | CASArtifactRef) -> ArtifactManifest:
        self.read_calls += 1
        return self._store.get_manifest(artifact_id)

    def put_bytes(
        self,
        data: bytes,
        opts: ArtifactWriteOptions,
        *,
        return_selected_profile: bool = False,
    ) -> CASArtifactRef:
        return self._store.put_bytes(data, opts, return_selected_profile=return_selected_profile)

    def put_json(
        self,
        obj: object,
        opts: ArtifactWriteOptions,
        canon_spec: CanonSpec | None = None,
        *,
        return_selected_profile: bool = False,
    ) -> CASArtifactRef:
        return self._store.put_json(
            obj,
            opts,
            canon_spec,
            return_selected_profile=return_selected_profile,
        )

    def verify(self, artifact_id: CASArtifactID | CASArtifactRef) -> VerificationReport:
        self.read_calls += 1
        return self._store.verify(artifact_id)

    def iter_artifact_ids(self) -> list[CASArtifactID]:
        self.read_calls += 1
        return self._store.iter_artifact_ids()


def _contract_testing_measurement_root_binding(
    tmp_path: Path,
) -> MeasurementRootExecutionBinding:
    """Build a test-only binding from a persisted, selected execution scope."""

    from tests._helpers.measurement_execution_binding import (
        measurement_execution_binding,
    )

    return measurement_execution_binding(tmp_path)


def _empty_data_requirement_compilation_report(
    *,
    run_id: str,
    scenario_id: str | None = None,
) -> DataRequirementCompilationReport:
    """Return the compiler's versioned report shape for an empty basis."""

    return DataRequirementCompilationReport(
        run_id=run_id,
        scenario_id=scenario_id,
        specs=(),
        capability_resolution_schema_version=(CAPABILITY_REQUIREMENT_RESOLUTION_SCHEMA_VERSION),
        capability_requirement_resolutions=(),
    )


def _assert_n7_has_no_grounding_result(
    receipt: Mapping[str, Any],
    *,
    cycle: Any,
    expected_grounding_status: Literal["grounding_unavailable", "grounding_gap"] = (
        "grounding_unavailable"
    ),
    expected_cycle_grounding_issue_codes: tuple[str, ...] = (
        "generation_result_problem_scope_unestablished",
    ),
) -> None:
    """Keep owner writes distinct from both receipt and re-entry grounding."""

    assert receipt["status"] == "completed_no_results"
    rows = receipt["grounding_rederivations"]
    assert len(rows) == 1
    assert tuple(rows[0]["issue_codes"]) == ("generation_result_problem_scope_unestablished",)
    assert cycle.grounding.status == expected_grounding_status
    assert tuple(cycle.grounding.issue_codes) == expected_cycle_grounding_issue_codes


def _problem(
    *,
    problem_id: str = "acq_case",
    statement: str = "Ground firm survival with an owner-backed data source.",
    domain: str = "generic_policy",
    runtime_hints: dict[str, Any] | None = None,
) -> DesignProblem:
    return DesignProblem(
        design_problem_id=problem_id,
        problem_statement=statement,
        domain=domain,
        nl_provenance=NLProvenance(
            raw_request=statement,
            source_surface="test_acq_01",
        ),
        authority_profile={
            "requester_authority": "research_lab",
            "requested_authority_level": "research",
            "mandate": "test-only acquisition handoff",
        },
        jurisdiction_time=JurisdictionTimeSemantics(
            region="UA",
            valid_time="2026",
            as_of="2026-09-21",
            policy_time="2026",
            data_time="2026",
        ),
        objectives=[
            DesignObjective(
                objective_id="firm_survival",
                description="Improve firm survival",
                metric_id="firm_survival",
            )
        ],
        stakeholders=[
            DesignStakeholder(
                stakeholder_id="firms",
                name="Firms",
                role="target_population",
            )
        ],
        outcome_of_interest=OutcomeOfInterest(
            target_variable="firm_survival",
            metric_id="firm_survival",
            estimand="average_treatment_effect",
        ),
        candidate_lever_space=CandidateLeverSpace(
            allowed_operator_kinds=["grant"],
            candidate_levers=[
                CandidateLever(
                    lever_id="grant",
                    operator_kind="grant",
                    instrument="Targeted grant",
                    target_slot="government_balance",
                )
            ],
        ),
        evidence_acquisition_needs=EvidenceAcquisitionNeeds(),
        runtime_hints=runtime_hints or {},
    )


@pytest.mark.asyncio
async def test_n7_caller_specs_and_runtime_hints_are_unbound_not_compiler_basis(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Persist each caller-spec refusal against the same selected compiler report."""
    from polisyos.runtime.quality.acquisition_planner import (
        load_acquisition_planner_report,
        validate_persisted_data_requirement_compilation_report,
    )
    from tests.unit.runtime.quality.test_generation_cycle import (
        _CgfGenerationPort,
        _DataGapValuePort,
    )

    def unexpected_effect(*_args: object, **_kwargs: object) -> None:
        pytest.fail("the requirement planning check must not execute acquisition or N5")

    monkeypatch.setattr(generation_cycle_module, "run_acquisition_closed_loop", unexpected_effect)
    monkeypatch.setattr(n5_horizon.JointSimulationHorizonController, "run", unexpected_effect)

    async def produce_cycle(
        problem: DesignProblem,
    ) -> generation_cycle_module.GenerationCycleRecord:
        producer = GenerationCycleController(
            generation_port=_CgfGenerationPort(),
            value_port=_DataGapValuePort(),
        )
        run = await producer.run(
            problem,
            budget_state=BudgetState(limits={"run": BudgetLimit(key="run", max_usd=Decimal("5"))}),
            max_cycles=1,
        )
        (cycle,) = run.cycles
        assert cycle.terminal_kind == "acquisition_required"
        assert cycle.value_port.acquisition_requirement is not None
        return cycle

    store = FileSystemCAS(tmp_path / "requirements-cas")
    planner = GenerationCycleController(
        repo_root=tmp_path,
        artifact_store=store,
        authority_scope="contract_testing",
        measurement_root_execution_binding=_contract_testing_measurement_root_binding(tmp_path),
    )
    problem = _problem(
        runtime_hints={
            "n7_world_snapshot": {"world_ref": "fixture://acq-01/spec-ingress"},
        },
    )
    cycle = await produce_cycle(problem)
    source_gap = cycle.value_port.acquisition_requirement
    assert source_gap is not None
    planned = planner._plan_n7_requirement_gap_if_requested(problem, cycle=cycle)
    assert planned is not None
    assert planned.basis.unbound_input_fields == ()
    assert planned.basis.routing_limitation_code is None
    assert planned.basis.routed_source_gap == source_gap
    assert planned.report.status != "blocked"
    (selected_spec,) = planned.basis.specs
    assert isinstance(selected_spec, DataRequirementSpec)
    (record,) = planned.report.acquisition_records
    assert record.compiled_requirement_ref == selected_spec.requirement_id
    assert source_gap.requirement_gap_id in record.scenario_requirement_refs
    assert selected_spec.required_data_families == ("firm_survival",)
    compiler_binding = planned.report.requirement_basis_binding
    assert compiler_binding is not None

    reader = FileSystemCAS.open_existing_read_only(store.root)
    assert load_acquisition_planner_report(reader, planned.report_ref) == planned.report
    assert (
        validate_persisted_data_requirement_compilation_report(
            reader,
            compiler_binding,
            expected_report=planned.basis.compilation_report,
            require_selected_writer_profile=True,
        )
        == ()
    )
    supplied_spec = selected_spec.model_copy(
        update={
            "requirement_id": "data-requirement:caller-substitute",
            "required_data_families": ("caller_substitute",),
        }
    ).model_dump(mode="json")

    for input_path in (
        "acquisition_request.data_requirement_specs",
        "acquisition_request.compiled_requirement_specs",
        "runtime_hints.n7_data_requirement_specs",
    ):
        namespace, field = input_path.split(".")
        if namespace == "runtime_hints":
            supplied_problem = problem.model_copy(
                update={"runtime_hints": {**problem.runtime_hints, field: [supplied_spec]}}
            )
            # Rebuild the selected cycle for the new problem hash so the
            # refusal isolates the raw hint from a foreign-subject refusal.
            supplied_cycle = await produce_cycle(supplied_problem)
        else:
            supplied_problem = problem
            strategy_payload = cycle.revision_request.strategy_payload
            supplied_request = {**strategy_payload["acquisition_request"], field: [supplied_spec]}
            supplied_cycle = cycle.model_copy(
                update={
                    "revision_request": cycle.revision_request.model_copy(
                        update={
                            "strategy_payload": {
                                **strategy_payload,
                                "acquisition_request": supplied_request,
                            }
                        }
                    )
                }
            )

        refused = planner._plan_n7_requirement_gap_if_requested(
            supplied_problem, cycle=supplied_cycle
        )
        assert refused is not None
        assert refused.basis.unbound_input_fields == (input_path,)
        assert refused.basis.routed_source_gap == supplied_cycle.value_port.acquisition_requirement
        assert refused.basis.routed_compiler_gaps == ()
        assert refused.basis.specs == planned.basis.specs
        assert refused.basis.capability_resolutions == planned.basis.capability_resolutions
        assert refused.basis.compilation_report == planned.basis.compilation_report
        assert refused.report.requirement_basis_binding == compiler_binding
        persisted = load_acquisition_planner_report(reader, refused.report_ref)
        assert persisted == refused.report
        assert persisted.status == "blocked"
        assert persisted.basis_limitation_code == "unbound_requirement_input_refused"
        assert persisted.acquisition_records == ()
        assert refused.cost_basis is None
        assert (
            planner._run_n7_acquisition_if_requested(
                supplied_problem, cycle=supplied_cycle, planned_route=refused
            )
            is None
        )


def test_n7_without_cycle_bound_source_gap_never_calls_owner_gateway(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from tests._helpers.candidate_cycle_source_profile import (
        build_candidate_cycle_substrate_route_inputs,
        complete_candidate_cycle_catalog_source,
    )

    inputs = build_candidate_cycle_substrate_route_inputs(
        tmp_path / "unbound-source", include_owner_slot_manifest=True
    )
    problem = _problem()

    def unexpected_gateway(_problem: DesignProblem) -> object:
        raise AssertionError("an unbound request must fail before owner use")

    cycle = SimpleNamespace(
        selected_candidate_ref="unbound-candidate",
        terminal_kind="acquisition_required",
        cycle_index=0,
        revision_request=SimpleNamespace(strategy_payload={"acquisition_request": {}}),
    )

    with complete_candidate_cycle_catalog_source(inputs.root, monkeypatch) as prepared:
        _, source, _ = prepared
        controller = GenerationCycleController(
            repo_root=inputs.root,
            catalog_serving_source=source,
            artifact_store=FileSystemCAS(tmp_path / "unbound-request-cas"),
            authority_scope="contract_testing",
            measurement_root_execution_binding=_contract_testing_measurement_root_binding(tmp_path),
        )
        monkeypatch.setattr(controller, "_n7_owner_gateway", unexpected_gateway)
        planned = controller._plan_n7_requirement_gap_if_requested(problem, cycle=cycle)
        assert planned is not None and planned.report.status == "blocked"
        assert planned.report.acquisition_records == ()
        assert controller._run_n7_acquisition_if_requested(problem, cycle=cycle) is None


def test_n7_typed_gap_and_spec_aliases_cannot_replace_compiler_output() -> None:
    gap = value_input_world_knowledge_requirement_gap(claim_ref="claim:acq")
    controller = GenerationCycleController()

    basis = controller._n7_data_requirement_basis_with_report(
        _problem(),
        acquisition_request={
            "requirement_gap": gap.model_dump(mode="json"),
            "data_requirement_specs": ({"source": "must-not-replace-gap"},),
            "compiled_requirement_specs": ({"source": "stale-alias"},),
        },
    )

    assert basis.specs == tuple(basis.compilation_report.specs)
    assert gap not in basis.specs
    assert basis.unbound_input_fields == (
        "acquisition_request.requirement_gap",
        "acquisition_request.data_requirement_specs",
        "acquisition_request.compiled_requirement_specs",
    )


def test_n7_fallback_handoff_preserves_statement_domain_scope_and_resolver(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _ResolverPort:
        def resolve(self, _query: object) -> object:
            return object()

    resolver = _ResolverPort()
    captured: list[tuple[object, dict[str, Any]]] = []

    class _RecordingCompiler:
        def __init__(self, *, capability_resolver: object | None = None) -> None:
            captured.append((capability_resolver, {}))

        def compile_for_scenario(
            self, scenario: dict[str, Any]
        ) -> DataRequirementCompilationReport:
            resolver_arg, _ = captured[-1]
            captured[-1] = (resolver_arg, scenario)
            return _empty_data_requirement_compilation_report(
                run_id="acq01-fallback-report",
                scenario_id=str(scenario["scenario_id"]),
            )

    monkeypatch.setattr(generation_cycle_module, "DataRequirementCompiler", _RecordingCompiler)
    controller = GenerationCycleController(capability_resolver=resolver)
    scope_a = {
        "profile_id": "pilot:ua:2026",
        "jurisdiction": "UA",
        "time_window": {"start": "2026-01-01", "end": "2026-12-31"},
    }
    scope_b = {
        "profile_id": "pilot:pl:2027",
        "jurisdiction": "PL",
        "time_window": {"start": "2027-01-01", "end": "2027-12-31"},
    }

    controller._n7_data_requirement_specs(
        _problem(
            statement="Ground employment retention for Ukrainian firms.",
            domain="fiscal_policy",
        ),
        acquisition_request={
            "required_data_families": ("firm_panel",),
            "scope_profile": scope_a,
        },
    )
    controller._n7_data_requirement_specs(
        _problem(
            statement="Ground school attendance for Polish districts.",
            domain="education_policy",
        ),
        acquisition_request={
            "required_data_families": ("attendance_panel",),
            "scope_profile": scope_b,
        },
    )

    assert len(captured) == 2
    assert all(item[0] is resolver for item in captured)
    first, second = (item[1] for item in captured)
    assert first["text"] != second["text"]
    assert first["domain"] != second["domain"]
    assert first["scope_profile"] == scope_a
    assert second["scope_profile"] == scope_b


def test_n7_empty_report_short_circuits_after_real_family_compile(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    actual_reports: list[DataRequirementCompilationReport] = []
    actual_compiler_resolvers: list[object | None] = []
    real_compiler = generation_cycle_module.DataRequirementCompiler

    class _ObservedRealCompiler:
        def __init__(self, *, capability_resolver: object | None = None) -> None:
            actual_compiler_resolvers.append(capability_resolver)
            self._delegate = real_compiler(capability_resolver=capability_resolver)

        def compile_for_scenario(
            self, scenario: Mapping[str, Any]
        ) -> DataRequirementCompilationReport:
            report = self._delegate.compile_for_scenario(scenario)
            actual_reports.append(report)
            return report

    monkeypatch.setattr(generation_cycle_module, "DataRequirementCompiler", _ObservedRealCompiler)
    selected_binding = _contract_testing_measurement_root_binding(tmp_path)
    controller = GenerationCycleController(
        repo_root=tmp_path,
        artifact_store=FileSystemCAS(tmp_path / "empty-report-cas"),
        measurement_root_execution_binding=selected_binding,
        authority_scope="contract_testing",
    )
    problem = _problem(
        runtime_hints={"n7_world_snapshot": {"world_ref": "fixture://acq-01/empty-report"}}
    )
    acquisition_request = {"required_data_families": ("unresolved_family",)}

    # The actual compiler keeps this requested family as a data requirement.
    # Compile a separate empty declaration below with its own persisted input binding.
    actual_specs, actual_resolutions = controller._n7_data_requirement_basis(
        problem,
        acquisition_request=acquisition_request,
    )
    assert actual_compiler_resolvers == [None]
    assert len(actual_reports) == 1
    actual_report = actual_reports[0]
    assert actual_report.capability_resolution_schema_version == (
        CAPABILITY_REQUIREMENT_RESOLUTION_SCHEMA_VERSION
    )
    assert actual_report.capability_requirement_resolutions == ()
    assert len(actual_specs) == 1
    assert actual_specs[0].required_data_families == ("unresolved_family",)
    assert actual_resolutions == ()

    empty_request = {"required_data_families": ()}
    empty_specs, empty_resolutions = controller._n7_data_requirement_basis(
        problem,
        acquisition_request=empty_request,
    )
    assert actual_compiler_resolvers == [None, None]
    assert len(actual_reports) == 2
    assert actual_reports[1].input_content_hash != actual_report.input_content_hash
    assert actual_reports[1].capability_resolution_schema_version == (
        CAPABILITY_REQUIREMENT_RESOLUTION_SCHEMA_VERSION
    )
    assert actual_reports[1].capability_requirement_resolutions == ()
    assert empty_specs == ()
    assert empty_resolutions == ()

    def _unexpected_closed_loop(**_kwargs: object) -> object:
        raise AssertionError("empty specs and resolutions must not mint an acquisition receipt")

    monkeypatch.setattr(
        generation_cycle_module,
        "run_acquisition_closed_loop",
        _unexpected_closed_loop,
    )
    cycle = SimpleNamespace(
        terminal_kind="acquisition_required",
        cycle_index=0,
        revision_request=SimpleNamespace(strategy_payload={"acquisition_request": empty_request}),
    )

    assert controller._run_n7_acquisition_if_requested(problem, cycle=cycle) is None
    assert actual_compiler_resolvers == [None, None, None]
    assert len(actual_reports) == 3
    assert actual_reports[2].specs == actual_reports[2].capability_requirement_resolutions == ()


class _FixtureGenerationPort:
    async def __call__(self, problem: DesignProblem, *, cycle_index: int) -> Any:
        del cycle_index
        candidate = _fixture_candidate(problem, world_ref="world://before/acq-01")
        return SimpleNamespace(
            status="generated",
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


class _FixtureAcquisitionGrounding:
    def __init__(self, *, issue_code: str = "acquire_data:fixture_panel") -> None:
        self.issue_code = issue_code

    def __call__(
        self,
        *,
        candidate: Any,
        problem: DesignProblem,
        cycle_index: int,
        generation_result: Any | None = None,
    ) -> CandidateGroundingObservation:
        del problem, cycle_index, generation_result
        return CandidateGroundingObservation(
            candidate_id=str(candidate.candidate_id),
            status="grounding_gap",
            grounding_score=0.1,
            issue_codes=(self.issue_code,),
            current_valid=False,
        )


class _Acq01MacroContextGrounding:
    """Bind the candidate's missing macro-context route to its real test inputs."""

    def __init__(self, *, case: Any, route: Any) -> None:
        from polisyos.runtime.quality.acquisition_planner import (
            grounding_coverage_requirement_gap,
            persist_and_verify_data_requirement_compilation_report,
        )

        self._case = case
        self._route = route
        self._gap_builder = grounding_coverage_requirement_gap
        self.issue_code = f"acquire_data:{case.data_spec.required_data_families[0]}"
        self.compiler_report_binding = persist_and_verify_data_requirement_compilation_report(
            route.store,
            case.compiler_report,
            expected_scenario_id=case.problem.design_problem_id,
        )
        self.report_ref: CASArtifactRef | None = None

    def __call__(
        self,
        *,
        candidate: Any,
        problem: DesignProblem,
        cycle_index: int,
        generation_result: Any | None = None,
    ) -> CandidateGroundingObservation:
        del cycle_index
        candidate_id = str(candidate.candidate_id)
        candidate_hash = generation_cycle_module._candidate_content_hash(candidate)
        problem_ref = gy_content_hash(problem.model_dump(mode="json"))
        generation_problem_ref = getattr(generation_result, "design_problem_ref", None)
        candidate_problem_ref = getattr(candidate.atom, "problem_frame_ref", None)
        if (
            candidate_id != self._case.candidate.candidate_id
            or candidate_hash
            != generation_cycle_module._candidate_content_hash(self._case.candidate)
            or problem_ref != gy_content_hash(self._case.problem.model_dump(mode="json"))
            or generation_problem_ref != problem_ref
            or candidate_problem_ref != problem_ref
        ):
            raise AssertionError("acq01_macro_context_grounding_subject_mismatch")

        measurement_root_ref = self._route.evidence.measurement_root_ref
        data_snapshot_ref = self._route.data_snapshot_ref
        evidence_refs = (
            f"cas://{measurement_root_ref.artifact_id}",
            f"cas://{data_snapshot_ref.artifact_id}",
        )
        payload = {
            "schema_version": "test.policyos.acq01.macro_context_grounding.v1",
            "authority_purpose": "candidate_routing_only",
            "authority_scope": "contract_testing",
            "claim_evidence_use_allowed": False,
            "candidate_binding": {
                "candidate_id": candidate_id,
                "candidate_content_hash": candidate_hash,
            },
            "design_problem_ref": problem_ref,
            "grounding_status": "grounding_gap",
            "issue_codes": [self.issue_code],
            "required_macro_context": {
                "construct_ref": "construct:economic.gdp",
                "compiled_requirement_ref": self._case.data_spec.requirement_id,
                "compiled_requirement_family": self._case.data_spec.required_data_families[0],
                "compiler_report_schema_version": self._case.compiler_report.schema_version,
                "compiler_input_content_hash": self._case.compiler_report.input_content_hash,
                "compiler_report_ref": self.compiler_report_binding.compiler_report_ref.model_dump(
                    mode="json"
                ),
                "compiler_report_digest": self.compiler_report_binding.compiler_report_digest,
                "basis_source": self._case.compiler_report.requirement_basis.source,
                "basis_grade": self._case.compiler_report.requirement_basis.basis_grade,
            },
            "observed_source_context": {
                "measurement_root_ref": measurement_root_ref.model_dump(mode="json"),
                "data_snapshot_ref": data_snapshot_ref.model_dump(mode="json"),
                "source_requirement_ref": self._route.source_requirement.requirement_id,
                "dataset_id": self._route.plan.dataset_id,
            },
            "evidence_refs": [
                measurement_root_ref.model_dump(mode="json"),
                data_snapshot_ref.model_dump(mode="json"),
            ],
            "causal_scope": {
                "macro_context_is_employment_outcome": False,
                "gdp_to_employment_causal_effect_claimed": False,
            },
            "source_authority_status": "not_established",
            "source_currentness_status": "not_established",
        }
        report_ref = self._route.store.put_json(
            payload,
            ArtifactWriteOptions(
                kind="test.policyos.acq01.macro_context_grounding_report",
                media_type="application/json",
            ),
            return_selected_profile=True,
        )
        self.report_ref = report_ref
        report_locator = f"cas://{report_ref.artifact_id}"
        requirement = self._gap_builder(
            candidate_id=candidate_id,
            candidate_content_hash=candidate_hash,
            design_problem_ref=problem_ref,
            issue_codes=(self.issue_code,),
            evidence_refs=evidence_refs,
            authority_level=problem.authority_profile.requested_authority_level,
            grounding_report_ref=report_locator,
        )
        return CandidateGroundingObservation(
            candidate_id=candidate_id,
            status="grounding_gap",
            grounding_score=0.1,
            issue_codes=(self.issue_code,),
            evidence_refs=evidence_refs,
            current_valid=False,
            report_ref=report_locator,
            acquisition_requirement=requirement,
        )


class _WorldBoundSimulation:
    def __init__(self, *, pending_n5: bool = False) -> None:
        self.pending_n5 = pending_n5
        # These are WMR refs presented to the callback, not proof that N5 ran.
        self.world_refs: list[str] = []

    def __call__(
        self,
        *,
        candidate: Any,
        problem: DesignProblem,
        cycle_index: int,
    ) -> SimulationPortObservation:
        del problem, cycle_index
        atom = candidate.atom
        from polisyos.runtime.quality.intervention_atom_binding import (
            InterventionAtomBinding,
        )

        assert isinstance(atom, InterventionAtomBinding)
        world_ref = str(atom.world_model_record_ref)
        self.world_refs.append(world_ref)
        if self.pending_n5:
            return SimulationPortObservation(
                candidate_id=str(candidate.candidate_id),
                status="simulation_pending_n5",
                authority_blockers=("fixture_n5_not_executed",),
                diagnostics={"reason": "preflight_does_not_execute_n5"},
            )
        return SimulationPortObservation(
            candidate_id=str(candidate.candidate_id),
            status="joint_simulated",
            simulation_ref=f"fixture-simulation:{world_ref}",
            k_world_ref_before=world_ref,
            k_world_ref_after=world_ref,
        )


class _PendingFixtureValue:
    def __call__(
        self,
        *,
        candidate: Any,
        simulation: SimulationPortObservation,
        problem: DesignProblem,
        cycle_index: int,
    ) -> ValuePortObservation:
        del simulation, problem, cycle_index
        return ValuePortObservation(
            status="value_pending_n8",
            candidate_id=str(candidate.candidate_id),
            reason="fixture acquisition test leaves N8 pending",
        )


def _fixture_candidate(
    problem: DesignProblem,
    *,
    world_ref: str,
    target_world_slots: tuple[str, ...] = ("fixture_panel",),
    candidate_id: str = "candidate_fixture_panel",
) -> Any:
    """Return a content-valid canonical atom for the bounded ACQ fixture."""

    from polisyos.runtime.quality.intervention_atom_binding import (
        InterventionAtomBinding,
        intervention_atom_content_hash,
    )
    from tools.quality.validation import (
        check_layer3_gy_design_generation_contract as n4_contract,
    )

    payload = json.loads(
        (
            REPO_ROOT / "architecture/policy_design_case/layer3_gy_design_generation_contract.json"
        ).read_text(encoding="utf-8")
    )
    raw_candidate = n4_contract.first_shadow_bound_recorded_candidate(payload)
    atom = InterventionAtomBinding.model_validate(raw_candidate["atom"])
    atom = atom.model_copy(
        update={
            "problem_frame_ref": gy_content_hash(problem.model_dump(mode="json")),
            "target_world_slots": target_world_slots,
            "normalized_from": None,
            "world_model_record_ref": world_ref,
        }
    )
    atom = atom.model_copy(
        update={
            "atom_id": (
                f"atom_{intervention_atom_content_hash(atom).removeprefix('sha256:')[:16]}"
            ),
            "content_hash": intervention_atom_content_hash(atom),
        }
    )
    atom = InterventionAtomBinding.model_validate(atom.model_dump(mode="python"))
    return SimpleNamespace(
        candidate_id=candidate_id,
        atom=atom,
        intervention_atoms=(atom,),
        diversity_key=("grant", "firms", "fixture", "baseline"),
    )


def test_n7_reentry_candidate_is_accepted_by_real_n5_request_builder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The re-entry shell supplies a canonical atom to the existing N5 seam."""

    problem = _problem(
        problem_id="acq_01_n5_shape",
        runtime_hints={
            "joint_simulation_resource": "method_registry_estimator",
            "joint_simulation_budget_ref": "budget://acq-01/n5-shape",
            "joint_simulation_horizon": {"start": 0, "end": 1, "step": 1},
        },
    )
    registry = _fixture_world_registry(include_candidate_l2=True)
    selected_l2_hashes = tuple(
        entry.entry_content_hash for entry in registry.entries if entry.layer is SubstrateLayer.L2
    )
    assert len(selected_l2_hashes) == 1
    world = generation_cycle_module._build_boundary_world_model_record(
        repo_root=REPO_ROOT,
        problem=problem,
        outcome="firm_survival",
        policy_slot_ids=("fixture_panel",),
        substrate_registry=registry,
        selected_registry_entry_hashes=selected_l2_hashes,
    )
    candidate = _fixture_candidate(problem, world_ref=world.world_model_record_id)
    port = JointSimulationPort(repo_root=REPO_ROOT)
    monkeypatch.setattr(
        port,
        "_boundary_world_model_record",
        lambda *, candidate, problem: world,
    )

    request = port._build_joint_simulation_request(candidate=candidate, problem=problem)

    assert request.intervention_atoms == (candidate.atom,)


def _fixture_data_requirement_spec() -> DataRequirementSpec:
    return DataRequirementSpec(
        requirement_id="data-requirement:fixture-panel",
        claim_id="claim-fixture-panel",
        required_data_families=("fixture_panel",),
        scope=DataRequirementScope(
            population="firms",
            geography="UA",
            time="annual",
            time_role="observation_time",
        ),
        recency_horizon="P90D",
        lineage_strictness="strict",
        quality_minima=DataQualityMinimums(min_quality_score=0.8, min_completeness=0.95),
        missingness_tolerance=0.02,
        transformation_tolerance="none",
        admissibility_predicates=("source_family_matches_compiled_requirement",),
        mandatory_facets=("source_contract_ref", "lineage_refs"),
        concept_spine_refs=("concept:firm",),
        authority_profile_refs=("authority_profile.research",),
    )


def _compiled_data_requirement_spec(
    problem: DesignProblem,
    *,
    family: str,
) -> DataRequirementSpec:
    """Return one exact compiler output for the controlled source-family fixture."""

    basis = GenerationCycleController()._n7_data_requirement_basis_with_report(
        problem,
        acquisition_request={"driver": f"acquire_data:{family}"},
    )
    matches = tuple(
        spec
        for spec in basis.specs
        if type(spec) is DataRequirementSpec and spec.required_data_families == (family,)
    )
    if len(matches) != 1:
        raise AssertionError("controlled_compiler_family_must_resolve_to_one_spec")
    return matches[0]


def _fixture_controller_reentry_case(
    tmp_path: Path,
    *,
    owner_binding_mode: Literal["valid", "foreign_hash", "foreign_target_slots"] = "valid",
) -> Any:
    """Build a compiled, owner-backed controller route through actual N5."""

    from polisyos.runtime.quality.acquisition_planner import grounding_coverage_requirement_gap

    problem = _problem(
        problem_id=f"acq_01_controller_reentry_{owner_binding_mode}",
        runtime_hints={
            "joint_simulation_resource": "method_registry_estimator",
            "joint_simulation_budget_ref": "budget://acq-01/controller-reentry",
            "joint_simulation_horizon": {"start": 0, "end": 1, "step": 1},
            "joint_simulation_baseline_state": {"firm_survival": 1.0},
            "joint_simulation_variable_map": {"firm_survival": "stock:0"},
            "joint_simulation_engine_plan": {
                "method_fqn": "simulation.system_dynamics.stock_flow@1.0.0",
                "system_dynamics_state": {
                    "initial_stocks": [1.0, 0.0],
                    "flow_matrix": [[0.0, 0.1], [0.0, 0.0]],
                    "exogenous_inflows": [0.0, 0.0],
                },
                "system_dynamics_params": {"dt": 1.0},
            },
        },
    )
    registry = _fixture_world_registry(include_candidate_l2=True)
    selected_entry_hashes = tuple(
        entry.entry_content_hash for entry in registry.entries if entry.layer is SubstrateLayer.L2
    )
    if len(selected_entry_hashes) != 1:
        raise AssertionError("fixture_controller_reentry_requires_one_l2_entry")
    world = generation_cycle_module._build_boundary_world_model_record(
        repo_root=REPO_ROOT,
        problem=problem,
        outcome="firm_survival",
        policy_slot_ids=("fixture_panel",),
        substrate_registry=registry,
        selected_registry_entry_hashes=selected_entry_hashes,
    )
    context = build_cycle_substrate_context(
        design_problem_ref=gy_content_hash(problem.model_dump(mode="json")),
        domain=problem.domain,
        substrate_registry=registry,
        selected_registry_entry_hashes=selected_entry_hashes,
        world_model_record=world,
        intervention_substrate=None,
        candidate_levers=(),
        transport_context=None,
        source_pack_content_hash=None,
        substrate_input_content_hash=None,
    )
    candidate = _fixture_candidate(problem, world_ref=world.world_model_record_id)
    data_spec = _compiled_data_requirement_spec(problem, family="fixture_panel")

    class _BoundGenerationPort:
        async def __call__(self, current: DesignProblem, *, cycle_index: int) -> Any:
            del cycle_index
            selected = _fixture_candidate(
                current,
                world_ref=world.world_model_record_id,
                candidate_id=candidate.candidate_id,
            )
            return SimpleNamespace(
                status="generated",
                candidates=(selected,),
                surrogate_rankings=(
                    SimpleNamespace(
                        candidate_id=selected.candidate_id,
                        score=0.2,
                        voi_estimate=0.2,
                    ),
                ),
                grounding_dispositions=(),
            )

    class _BoundGroundingPort:
        def __call__(
            self,
            *,
            candidate: Any,
            problem: DesignProblem,
            cycle_index: int,
            generation_result: Any | None = None,
        ) -> CandidateGroundingObservation:
            del cycle_index, generation_result
            issue_codes = ("acquire_data:fixture_panel",)
            report_ref = f"test://{problem.design_problem_id}/grounding-report"
            requirement = grounding_coverage_requirement_gap(
                candidate_id=str(candidate.candidate_id),
                candidate_content_hash=generation_cycle_module._candidate_content_hash(candidate),
                design_problem_ref=gy_content_hash(problem.model_dump(mode="json")),
                issue_codes=issue_codes,
                evidence_refs=(),
                authority_level=problem.authority_profile.requested_authority_level,
                grounding_report_ref=report_ref,
            )
            return CandidateGroundingObservation(
                candidate_id=str(candidate.candidate_id),
                status="grounding_gap",
                grounding_score=0.1,
                issue_codes=issue_codes,
                current_valid=False,
                report_ref=report_ref,
                acquisition_requirement=requirement,
            )

    binding_hash = (
        candidate.atom.content_hash
        if owner_binding_mode != "foreign_hash"
        else "sha256:" + "f" * 64
    )
    binding_slots = (
        ("fixture_panel", "forged_panel")
        if owner_binding_mode == "foreign_target_slots"
        else tuple(candidate.atom.target_world_slots)
    )
    owner_artifact = _fixture_owner_artifact(
        data_spec.requirement_id,
        candidate_content_hash=binding_hash,
        target_world_slots=binding_slots,
    )
    store = FileSystemCAS(tmp_path / "fixture-controller-reentry-cas")
    n5 = _RecordingN5Controller()
    simulation = JointSimulationPort(
        controller=n5,
        repo_root=tmp_path,
        cycle_substrate_context=context,
        artifact_store=store,
    )
    controller = GenerationCycleController(
        generation_port=_BoundGenerationPort(),
        grounding_port=_BoundGroundingPort(),
        simulation_port=simulation,
        value_port=_PendingFixtureValue(),
        acquisition_owner_gateway=RecordedAcquisitionOwnerGateway(
            artifacts_by_requirement={data_spec.requirement_id: owner_artifact}
        ),
        repo_root=tmp_path,
        artifact_store=store,
        cycle_substrate_context=context,
        measurement_root_execution_binding=_contract_testing_measurement_root_binding(tmp_path),
        authority_scope="contract_testing",
    )
    return SimpleNamespace(
        problem=problem,
        candidate=candidate,
        data_spec=data_spec,
        context=context,
        controller=controller,
        n5=n5,
        simulation=simulation,
        store=store,
        owner_artifact=owner_artifact,
    )


def _acq01_source_requirement_id(problem_id: str) -> str:
    from polisyos.runtime.quality.data_forge_binding import _gy_slug

    return f"req-{_gy_slug(problem_id)}"


def _fixture_registration(*, source_id: str, snapshot_id: str) -> SubstrateRegistration:
    return SubstrateRegistration(
        source_id=source_id,
        family_id="fixture_panel",
        layer=SubstrateLayer.L1,
        coverage=SubstrateCoverage(
            coverage_score=0.9,
            coverage_kind="recorded_owner_response",
            coverage_rule_ref="test://coverage/fixture_panel",
            dataset_count=1,
            metric_binding_count=1,
            observation_count=1,
        ),
        trust_tier=SubstrateTrustTier(
            tier="recorded",
            trust_cap=0.8,
            trust_multiplier=0.8,
            authority_ref="test://trust/fixture_panel",
        ),
        identification_mode="observed_panel",
        schema_regime=SubstrateSchemaRegime(
            schema_regime_id="manifest:fixture_panel",
            authority_ref="test://schema/fixture_panel",
        ),
        data_version="2026-09-22",
        snapshot_id=snapshot_id,
        source_snapshot_id=snapshot_id,
        provenance_refs=(f"test://provenance/{source_id}",),
        authority_refs=("test://authority/fixture_panel",),
    )


def _fixture_world_registry(*, include_candidate_l2: bool = False) -> Any:
    baseline = _fixture_registration(
        source_id="baseline.fixture_panel",
        snapshot_id="baseline:fixture_panel",
    )
    entries = [build_substrate_registry_entry(baseline)]
    if include_candidate_l2:
        candidate_prior = SubstrateRegistration(
            source_id="candidate.acq01.fixture_panel_l2",
            family_id="fixture_panel_causal_prior_candidate",
            layer=SubstrateLayer.L2,
            coverage=SubstrateCoverage(
                coverage_score=0.0,
                coverage_kind="acq01.explicit_candidate_l2_prior",
                coverage_rule_ref="test://coverage/acq-01/candidate-l2-not-authority",
                dataset_count=0,
                metric_binding_count=0,
                observation_count=0,
            ),
            trust_tier=SubstrateTrustTier(
                tier="candidate_only",
                trust_cap=0.0,
                trust_multiplier=0.0,
                min_coverage=0.0,
                max_coverage=1.0,
                authority_ref="test://authority/acq-01/candidate-l2-not-authority",
            ),
            identification_mode="causal_prior_candidate",
            schema_regime=SubstrateSchemaRegime(
                schema_regime_id="acq01_candidate_l2_fixture_v1",
                authority_ref="test://schema/acq-01/candidate-l2-not-authority",
                source_version="fixture-v1",
            ),
            data_version="acq01-candidate-l2-fixture-v1",
            snapshot_id="acq01-candidate-l2-fixture-v1",
            source_snapshot_id="acq01-candidate-l2-fixture-v1",
            provenance_refs=("test://acq-01/candidate-l2-prior",),
            authority_refs=("test://acq-01/candidate-l2-not-authority",),
        )
        entries.append(build_substrate_registry_entry(candidate_prior))
    return build_substrate_registry(
        tuple(entries),
        producer_ref="tests.unit.remediation.test_acq_01",
        source_catalog_refs=("test://acq-01/fixture-catalog",),
    )


def _fixture_owner_artifact(
    requirement_ref: str,
    *,
    candidate_content_hash: str | None = None,
    target_world_slots: tuple[str, ...] = ("fixture_panel",),
) -> AcquisitionOwnerArtifact:
    owner_response = {
        "owner_response_kind": "recorded_local_fixture_owner_response",
        "source_id": "fixture.owner_panel",
        "family_id": "fixture_panel",
        "snapshot_id": "fixture:fixture_panel:2026-09-22",
    }
    registration = _fixture_registration(
        source_id="fixture.owner_panel",
        snapshot_id="fixture:fixture_panel:2026-09-22",
    )
    payload = {
        "owner_response_kind": "real_owner_capture",
        "owner_response": owner_response,
        "raw_owner_response_hash": gy_content_hash(owner_response),
        "acquired_substrate_registrations": [registration.model_dump(mode="json")],
        "candidate_bindings": [
            {
                "candidate_id": "candidate_fixture_panel",
                "candidate_content_hash": (candidate_content_hash or "sha256:" + "1" * 64),
                "target_world_slots": list(target_world_slots),
            }
        ],
    }
    return AcquisitionOwnerArtifact.from_payload(
        owner_component="fabric.ingestion",
        requirement_ref=requirement_ref,
        artifact_ref="fixture://owner/fixture-panel",
        payload=payload,
        cost_usd=0.0,
        quality={"capture": "local_fixture_owner"},
        rights={"license": "test-fixture-only"},
        binding_refs=("candidate_fixture_panel",),
        journal_ref="journal://acq-01/fixture-panel",
        capture_provenance=AcquisitionCaptureProvenance.from_owner_response(
            owner_component="fabric.ingestion",
            owner_endpoint="fixture.owner_panel.acquire",
            owner_request={"requirement_ref": requirement_ref},
            owner_response=payload,
            captured_at=datetime(2026, 9, 22, tzinfo=UTC),
            capture_mode="local_substrate_owner",
        ),
    )


@contextmanager
def _published_worldbank_owner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    artifact_store: ArtifactStore,
    geography: str = "DE",
    metric: str = "gdp_per_capita",
    time_start: str = "2020",
    time_end: str = "2020",
) -> Iterator[Any]:
    """Resolve and fetch one bounded publisher-fixture WDI source."""
    from polisyos.core.contracts.control import DataNeed, DataResolveRequest
    from polisyos.data_forge.domains.catalog.batch import graph_builder
    from polisyos.data_forge.domains.catalog.batch.normalizer import normalize_worldbank
    from polisyos.fabric.connectors.sources.world_bank import WorldBankConnector
    from polisyos.fabric.retrieval.service import RetrievalService
    from tests.unit.fabric.test_retrieval_fetch_custody import (
        _build_full_published_catalog_fixture,
        build_worldbank_fetch_owner,
    )

    publisher_root = tmp_path / "published-catalog"
    publisher_root.mkdir(parents=True, exist_ok=True)
    actual_fetch = WorldBankConnector.fetch
    # The existing connector cassette supplies a second, genuinely distinct
    # WDI target for the same-problem requirement-ID collision control.
    with build_worldbank_fetch_owner(
        tmp_path / "alternate-recorded-source", artifact_store=artifact_store
    ) as recorded:
        alternate_record = recorded.catalog_record.model_copy(deep=True)
        if metric == "gdp":
            # The recorded owner has two genuine country rows. Bind this test's
            # declared single-country request to that country in the catalog
            # fixture rather than accepting an unfiltered US+DE payload.
            alternate_record = alternate_record.model_copy(
                update={
                    "distributions": [
                        distribution.model_copy(
                            update={"default_filters": {"country": [geography]}}
                        )
                        for distribution in alternate_record.distributions
                    ]
                }
            )
        alternate_plan = recorded.plan.model_copy(deep=True)
        alternate_rows = tuple(
            row
            for page in sorted(recorded.http_responses)
            for row in recorded.http_responses[page][1]
        )
    with monkeypatch.context() as publisher_patch:
        build_graph = graph_builder.build_graph

        def build_graph_with_normalized_wdi(*, records: Any, **kwargs: Any) -> Any:
            # The shared publisher fixture constructs graph rows directly. Preserve
            # the license from its actual harvested WDI row through the canonical
            # normalizer before the graph and currentness receipts are produced.
            raw_path = publisher_root / "snapshot/datasets/raw/worldbank/snapshot/payload.jsonl"
            raw_rows = [json.loads(line) for line in raw_path.read_text().splitlines()]
            selected = [row for row in raw_rows if row.get("id") == "NY.GDP.PCAP.PP.CD"]
            if len(selected) != 1:
                raise AssertionError("published_wdi_harvest_not_unique")
            normalized = normalize_worldbank(selected[0])
            if not normalized.access.license:
                raise AssertionError("normalized_wdi_license_missing")

            def retain_normalized_source_facet() -> Iterator[Any]:
                matched = 0
                for record in records:
                    if (
                        record.source == normalized.source
                        and record.source_dataset_id == normalized.source_dataset_id
                    ):
                        matched += 1
                        record = record.model_copy(
                            update={
                                "license": normalized.license,
                                "access": record.access.model_copy(
                                    update={"license": normalized.access.license}
                                ),
                            }
                        )
                    yield record
                if matched != 1:
                    raise AssertionError("published_wdi_graph_record_not_unique")
                yield alternate_record

            return build_graph(records=retain_normalized_source_facet(), **kwargs)

        publisher_patch.setattr(graph_builder, "build_graph", build_graph_with_normalized_wdi)
        publisher = _build_full_published_catalog_fixture(publisher_root, publisher_patch)
        try:
            from contextlib import closing

            from polisyos.data_forge.read_api.catalog import DatasetCatalogGraph
            from polisyos.runtime.quality.substrate_registry import (
                CatalogServingSourceSelection,
                require_catalog_serving_graph_binding,
                resolve_catalog_serving_source,
            )

            selection = CatalogServingSourceSelection(
                snapshot_root=publisher.snapshot_root,
                source_owner_root=publisher_root,
                catalog_run_profile="prod_full",
            )
            source = resolve_catalog_serving_source(
                publisher_root,
                selection=selection,
                requested_profile=selection.catalog_run_profile,
            )
            with (
                closing(
                    DatasetCatalogGraph(
                        source.database_path,
                        source.index_dir,
                        overlay_path=source.overlay_path,
                    )
                ) as graph,
                monkeypatch.context() as fetch_patch,
            ):
                require_catalog_serving_graph_binding(graph, source)
                # The publisher fixture controls its fetch edge while building.
                # Reentry exercises the real connector with its own recorded edge.
                fetch_patch.setattr(WorldBankConnector, "fetch", actual_fetch)
                with build_worldbank_fetch_owner(
                    tmp_path / "worldbank-transport", artifact_store=artifact_store
                ) as transport:
                    rows = graph._store._con.execute(
                        "SELECT DISTINCT country_code, year, value FROM ds_observations "
                        "WHERE raw_variable = ? ORDER BY country_code, year",
                        ["NY.GDP.PCAP.PP.CD"],
                    ).fetchall()
                    if metric == "gdp_per_capita" and not rows:
                        raise AssertionError("published_wdi_observations_missing")
                    old_request = WorldBankConnector._request_json

                    async def request_json(
                        session: Any, url: str, *, params: Any, connector_id: str
                    ):
                        indicator_id = url.split("/indicator/", 1)[-1]
                        if indicator_id not in {
                            "NY.GDP.PCAP.PP.CD",
                            "NY.GDP.MKTP.CD",
                        }:
                            return await old_request(
                                session, url, params=params, connector_id=connector_id
                            )
                        country_path = url.split("/country/", 1)[1].split("/indicator/", 1)[0]
                        countries = set(country_path.upper().split(";"))
                        if indicator_id == "NY.GDP.PCAP.PP.CD":
                            selected_rows = [
                                (country, year, value)
                                for country, year, value in rows
                                if "ALL" in countries or country in countries
                            ]
                        else:
                            iso2_by_iso3 = {"USA": "US", "DEU": "DE"}
                            iso2_to_iso3 = {value: key for key, value in iso2_by_iso3.items()}
                            requested_iso3 = {
                                iso2_to_iso3.get(country, country) for country in countries
                            }
                            selected_rows = [
                                (
                                    iso2_by_iso3[str(row["countryiso3code"])],
                                    int(row["date"]),
                                    float(row["value"]),
                                )
                                for row in alternate_rows
                                if row.get("countryiso3code") in iso2_by_iso3
                                and ("ALL" in countries or row["countryiso3code"] in requested_iso3)
                            ]
                        date_range = params.get("date")
                        if date_range:
                            start, _, end = str(date_range).partition(":")
                            first, last = int(start), int(end or start)
                            selected_rows = [
                                row for row in selected_rows if first <= row[1] <= last
                            ]
                        page = int(params.get("page", "1"))
                        per_page = int(params.get("per_page", "1000"))
                        pages = max(1, (len(selected_rows) + per_page - 1) // per_page)
                        page_rows = selected_rows[(page - 1) * per_page : page * per_page]
                        iso3 = {
                            "UA": "UKR",
                            "DE": "DEU",
                            "PL": "POL",
                            "RO": "ROU",
                            "MD": "MDA",
                            "US": "USA",
                        }
                        indicator_name = (
                            "GDP per capita, PPP (synthetic fixture)"
                            if indicator_id == "NY.GDP.PCAP.PP.CD"
                            else "GDP (current US$) (synthetic fixture)"
                        )
                        result = [
                            {
                                "indicator": {
                                    "id": indicator_id,
                                    "value": indicator_name,
                                },
                                "country": {"id": country, "value": country},
                                "countryiso3code": iso3[country],
                                "date": str(year),
                                "value": value,
                                "unit": "",
                                "decimal": 0,
                            }
                            for country, year, value in page_rows
                        ]
                        body = [{"page": page, "pages": pages, "total": len(selected_rows)}, result]
                        return body, {"ETag": '"published-fixture-1"'}, json.dumps(body).encode()

                    fetch_patch.setattr(
                        WorldBankConnector, "_request_json", staticmethod(request_json)
                    )
                    service = RetrievalService(
                        curated_dir=tmp_path,
                        artifact_store=artifact_store,
                        dataset_catalog=graph,
                        providers=transport.providers,
                    )
                    need = DataNeed(
                        metric=metric,
                        geography=geography,
                        time_start=time_start,
                        time_end=time_end,
                        granularity="annual",
                        quality_min=0.7,
                    )
                    resolved = service.resolve(
                        DataResolveRequest(
                            data_needs=[need], mode="fastlane", allow_explore_fallback=False
                        ),
                        run_profile="prod_full",
                    )
                    if len(resolved.fetch_plans) != 1:
                        raise AssertionError(f"published_wdi_plan_not_unique:{resolved.warnings}")
                    plan = resolved.fetch_plans[0]
                    expected_plan = (
                        (
                            "gdp_per_capita",
                            "NY.GDP.PCAP.PP.CD",
                            "worldbank.wdi",
                            "worldbank_wdi",
                        )
                        if metric == "gdp_per_capita"
                        else ("gdp", "NY.GDP.MKTP.CD", "worldbank.wdi", "worldbank_wdi")
                    )
                    if (
                        plan.metric_id,
                        plan.dataset_id,
                        plan.connector_id,
                        plan.profile_id,
                    ) != expected_plan:
                        raise AssertionError("published_wdi_plan_identity_mismatch")
                    # The Catalog fallback returns an unfiltered plan. Submit the
                    # need's explicit country to the actual connector and bind
                    # that exact scoped tuple through the Catalog owner.
                    default_countries = tuple(plan.filters.get("country", ()))
                    if default_countries and need.geography not in default_countries:
                        raise AssertionError("published_wdi_default_country_scope_mismatch")
                    plan = plan.model_copy(update={"filters": {"country": [need.geography]}})
                    graph.bind_fetch_target(
                        metric_id=plan.metric_id,
                        connector_id=plan.connector_id,
                        request_dataset_id=plan.dataset_id,
                        profile_id=plan.profile_id,
                        filters=plan.filters,
                    )
                    yield SimpleNamespace(
                        catalog_source=source,
                        service=service,
                        graph=graph,
                        providers=transport.providers,
                        store=artifact_store,
                        plan=plan,
                        alternate_plan=alternate_plan,
                        data_need=need,
                        observations=tuple(rows),
                    )
        finally:
            publisher.producer_graph.close()
            publisher.close()


@contextmanager
def _real_acq01_route(
    tmp_path: Path,
    problem: DesignProblem,
    *,
    candidate_content_hash: str,
    candidate_id: str = "candidate_metric_test",
    target_world_slots: tuple[str, ...] = ("agents.income",),
    requirement_ref: str = "data-requirement:acq-01-file-tabular",
    artifact_store: Any | None = None,
    execution_scope_binding: Any | None = None,
    prior_context: Any | None = None,
    selected_metric: str | None = None,
    selected_owner: Any | None = None,
    data_spec_override: DataRequirementSpec | None = None,
    compiled_requirement_family: str | None = None,
    world_model_scope: Mapping[str, str] | None = None,
) -> Any:
    """Build an exact local-file route or use an already selected served owner.

    This fixture deliberately stops at the owner-produced route payload. The
    default local route binds ``metric.test`` to its recorded CSV catalog, and
    ``gdp`` to its recorded WDI catalog. The CSV path installs an explicit
    test-only source registry entry matching that exact corpus and profile; it
    does not establish production source currentness. Served-catalog tests
    supply their selected source owner explicitly.
    """

    from polisyos.core.contracts.control import DataNeed, DataResolveRequest
    from polisyos.core.registry import build_default_registry_bundle
    from polisyos.runtime.quality.data_forge_binding import (
        MeasurementRootProducer,
        build_fabric_measurement_requirement,
        persist_measurement_root_data_snapshot,
        resolve_measurement_root_evidence,
    )
    from polisyos.runtime.quality.substrate_registry import (
        SubstrateCoverage,
        SubstrateLayer,
        SubstrateRegistration,
        default_substrate_catalog_paths,
        load_l5_catalog_authority,
        persist_measurement_root_substrate_registry,
        persist_substrate_registry,
        register_substrate_entry,
        require_catalog_serving_source_unchanged,
    )
    from polisyos.runtime.quality.world_model_record import (
        BranchMode,
        build_world_model_record,
    )
    from tests._helpers.selected_substrate_source_context import (
        select_substrate_source_context,
    )
    from tests._helpers.world_model_record import (
        _fabric_ref,
        _model_spec,
        _skg_ref,
        _substrate_registry,
        _write_data_forge_binding,
        _write_fabric_world_snapshot,
    )
    from tests.unit.fabric.test_retrieval_fetch_custody import (
        build_recorded_file_fetch_owner,
        build_worldbank_fetch_owner,
    )

    family = compiled_requirement_family or (
        selected_metric if selected_metric is not None else "metric.test"
    )
    if data_spec_override is None:
        data_spec = _fixture_data_requirement_spec().model_copy(
            update={
                "requirement_id": requirement_ref,
                "claim_id": f"claim:{requirement_ref.removeprefix('data-requirement:')}",
                "required_data_families": (family,),
            }
        )
    else:
        expected_compiled_family = compiled_requirement_family or family
        if (
            data_spec_override.requirement_id != requirement_ref
            or data_spec_override.required_data_families != (expected_compiled_family,)
        ):
            raise ValueError("acq01_fixture_compiled_data_spec_binding_mismatch")
        data_spec = data_spec_override.model_copy(deep=True)
    if prior_context is not None:
        from polisyos.runtime.quality.cycle_substrate import revalidate_cycle_substrate_context

        prior_context = revalidate_cycle_substrate_context(prior_context)
        if (
            prior_context.design_problem_ref != gy_content_hash(problem.model_dump(mode="json"))
            or prior_context.domain != problem.domain
        ):
            raise ValueError("acq01_fixture_prior_context_problem_mismatch")
    tmp_path.mkdir(parents=True, exist_ok=True)
    capture_root = tmp_path / "capture"
    source_owner: Any = nullcontext(selected_owner)
    if selected_owner is None and (selected_metric or family) == "gdp":

        @contextmanager
        def direct_worldbank_owner() -> Iterator[Any]:
            with build_worldbank_fetch_owner(
                capture_root,
                artifact_store=artifact_store,
            ) as owner:
                yield owner

        source_owner = direct_worldbank_owner()
    elif selected_owner is None:

        @contextmanager
        def registered_recorded_file_owner() -> Iterator[Any]:
            from polisyos.data_forge.domains.catalog.knowledge.types import DatasetCoverage
            from polisyos.data_forge.domains.catalog.registry import (
                CatalogSourceRegistryEntry,
                CatalogSourceRegistrySpec,
            )
            from polisyos.data_forge.read_api import catalog as catalog_api
            from polisyos.fabric.connectors.contracts import (
                ConnectorSchemaContract,
                DataSchema,
                FieldSpec,
                GeoGranularity,
                MeasurementObservationRoleMap,
                SchemaType,
                SchemaVersion,
                TimeGranularity,
                make_schema_id,
            )
            from polisyos.fabric.connectors.sources._contracts import (
                build_builtin_contract_registry,
            )
            from polisyos.fabric.connectors.sources.file_tabular import FileTabularConnector

            with build_recorded_file_fetch_owner(
                capture_root,
                canonicalize_catalog_source=True,
                with_catalog_profile=True,
                catalog_update_frequency="per_test_run",
                catalog_observation_rows=[
                    {
                        "row_id": "acq01-ua-firms-2026",
                        "country_code": "UA",
                        "cohort_code": "Firms",
                        "year": 2026,
                        "metric_id": family,
                        "value": 0.5,
                        "unit": "index",
                    }
                ],
                catalog_coverage=DatasetCoverage(
                    countries=["UA"],
                    time_start="2026",
                    time_end="2026",
                    granularity="annual",
                ),
                catalog_variables=[
                    "country_code",
                    "cohort_code",
                    "year",
                    "metric_id",
                    "value",
                    "unit",
                ],
                catalog_license="CC0-1.0",
            ) as owner:
                source_registry = CatalogSourceRegistrySpec(
                    sources=(
                        CatalogSourceRegistryEntry(
                            source_id="recorded_file",
                            family="files",
                            wave="T",
                            endpoint=str(owner.csv_path.resolve(strict=True)),
                            connector_id=owner.plan.connector_id,
                            profile_id=owner.plan.profile_id,
                            execution_tier="transport_ready",
                            run_lane="empirical",
                            publish_blocking=False,
                            update_frequency="per_test_run",
                        ),
                    )
                )
                measurement_contract = ConnectorSchemaContract(
                    contract_id="fixture.acq01.recorded_file_measurement",
                    connector_id=FileTabularConnector.connector_id,
                    dataset_id="*",
                    schema=DataSchema(
                        schema_id=make_schema_id(
                            FileTabularConnector.connector_id, str(owner.csv_path)
                        ),
                        version=SchemaVersion(1, 0, 0),
                        fields=(
                            FieldSpec(name="row_id", data_type=SchemaType.STRING, nullable=False),
                            FieldSpec(
                                name="country_code", data_type=SchemaType.STRING, nullable=False
                            ),
                            FieldSpec(
                                name="cohort_code", data_type=SchemaType.STRING, nullable=False
                            ),
                            FieldSpec(name="year", data_type=SchemaType.INT64, nullable=False),
                            FieldSpec(
                                name="metric_id", data_type=SchemaType.STRING, nullable=False
                            ),
                            FieldSpec(name="value", data_type=SchemaType.FLOAT64, nullable=False),
                            FieldSpec(name="unit", data_type=SchemaType.STRING, nullable=False),
                        ),
                        primary_key=("row_id",),
                        grain_dims=("country_code", "cohort_code", "year", "metric_id"),
                        time_dimension="year",
                        time_granularity=TimeGranularity.ANNUAL,
                        geo_dimension="country_code",
                        geo_granularity=GeoGranularity.COUNTRY,
                        required_completeness=1.0,
                    ),
                    measurement_observation_roles=MeasurementObservationRoleMap(
                        value_field="value",
                        metric_field="metric_id",
                        metric_value_source="catalog_metric_id",
                        geography_code_system="iso3166_alpha2",
                        population_field="cohort_code",
                        unit_field="unit",
                        time_role="observation_time",
                        period_basis="calendar_year",
                    ),
                    min_completeness=1.0,
                    created_by="fixture.acq01",
                )
                contract_registry = build_builtin_contract_registry()
                contract_registry.register(measurement_contract)
                providers_registry = owner.providers.registry
                original_contracts = providers_registry._contract_registry
                original_validation_mode = providers_registry._contract_validation_mode
                providers_registry.configure_contracts(contract_registry)
                try:
                    with pytest.MonkeyPatch.context() as registry_patch:
                        registry_patch.setattr(
                            catalog_api,
                            "load_catalog_source_registry",
                            lambda path=None: source_registry,
                        )
                        yield owner
                finally:
                    providers_registry.configure_contracts(
                        original_contracts, validation_mode=original_validation_mode
                    )

        source_owner = registered_recorded_file_owner()
    with source_owner as owner:
        if artifact_store is not None and owner.store is not artifact_store:
            raise ValueError("acq01_fixture_selected_store_mismatch")
        if selected_metric is not None and selected_metric != owner.plan.metric_id:
            raise ValueError("acq01_fixture_selected_metric_mismatch")
        if selected_owner is not None:
            resolved = owner.service.resolve(
                DataResolveRequest(
                    data_needs=[getattr(owner, "data_need", DataNeed(metric=owner.plan.metric_id))],
                    mode="fastlane",
                    catalog_run_profile="prod_full",
                )
            )
            plans = list(resolved.fetch_plans)
            if len(plans) != 1 or any(
                getattr(plans[0], name) != getattr(owner.plan, name)
                for name in ("metric_id", "connector_id", "dataset_id", "profile_id")
            ):
                raise ValueError("acq01_fixture_selected_served_plan_mismatch")
            plans = [owner.plan]
        else:
            expected_owner_metric = selected_metric or family
            if owner.plan.metric_id != expected_owner_metric:
                raise ValueError("acq01_fixture_direct_owner_metric_mismatch")
            direct_binding = owner.graph.bind_fetch_target(
                metric_id=owner.plan.metric_id,
                connector_id=owner.plan.connector_id,
                request_dataset_id=owner.plan.dataset_id,
                profile_id=owner.plan.profile_id,
                filters=owner.plan.filters,
            )
            if direct_binding is None:
                raise ValueError("acq01_fixture_direct_plan_not_graph_bound")
            plans = [owner.plan]
        execution = owner.service.execute_fetch_plans(
            plans,
            persist_payload=True,
            allow_fallback=False,
        )
        if len(execution.previews) != 1:
            raise ValueError("acq01_fixture_exact_owner_plan_did_not_produce_one_preview")
        preview = execution.previews[0]
        assert preview.fetch_receipt_ref is not None
        assert preview.metric.payload_ref is not None

        catalog_binding = owner.graph.bind_fetch_target(
            metric_id=owner.plan.metric_id,
            connector_id=preview.metric.connector_id,
            request_dataset_id=preview.metric.dataset_id,
            profile_id=owner.plan.profile_id,
            filters=owner.plan.filters,
        )
        source_requirement = build_fabric_measurement_requirement(
            catalog=owner.graph,
            catalog_binding=catalog_binding,
            design_problem=problem,
        )
        data_spec = data_spec.model_copy(
            update={"source_requirement_refs": (source_requirement.requirement_id,)}
        )
        store = owner.store
        from tests._helpers.measurement_execution_binding import (
            measurement_execution_binding,
        )

        if execution_scope_binding is None:
            execution_scope_binding = measurement_execution_binding(tmp_path)
        measurement_root = MeasurementRootProducer(
            artifact_store=store,
            execution_scope_binding=execution_scope_binding,
        ).produce_from_fabric_fetch(
            fetch_receipt_ref=preview.fetch_receipt_ref,
            catalog=owner.graph,
            providers=owner.providers,
            design_problem=problem,
            source_requirement=source_requirement,
        )
        evidence = resolve_measurement_root_evidence(
            store=store,
            measurement_root=measurement_root,
            catalog=owner.graph,
            providers=owner.providers,
            execution_scope_binding=execution_scope_binding,
        )
        data_snapshot_ref = persist_measurement_root_data_snapshot(
            store=store,
            evidence=evidence,
            execution_scope_binding=execution_scope_binding,
        )
        snapshot_id = str(evidence.payload.payload_ref.artifact_id)

        baseline_registry = (
            prior_context.substrate_registry if prior_context is not None else _substrate_registry()
        )
        baseline_registry_ref = persist_substrate_registry(store, baseline_registry)
        selected_source = getattr(owner, "catalog_source", None)
        if selected_source is None:
            source_workspace = tmp_path / "selected-substrate-source-workspace"
            source_workspace.mkdir()
            source_context = select_substrate_source_context(
                REPO_ROOT,
                workspace_root=source_workspace,
            )
            source_owner_root = source_context.require_source_owner_root(REPO_ROOT)
            l5_authority = load_l5_catalog_authority(
                default_substrate_catalog_paths(source_owner_root),
                repo_root=source_owner_root,
            )
            assert source_context.source_use == "candidate_test_input_only"
            assert source_context.manifest_ref == (
                "repo://production_data/manifest.json#production_data_root_manifest"
            )
        else:
            # Keep the WDI fetch, substrate registry and measurement-root grant
            # on the same catalog and epoch roots throughout the candidate route.
            require_catalog_serving_source_unchanged(selected_source)
            l5_authority = load_l5_catalog_authority(
                selected_source.substrate_paths,
                repo_root=selected_source.repo_root,
                source_owner_root=selected_source.source_owner_root,
            )
        registration = SubstrateRegistration(
            source_id="acquisition:acq-01-file-tabular",
            family_id=family,
            layer=SubstrateLayer.L4,
            coverage=SubstrateCoverage(
                coverage_score=0.42,
                coverage_kind="acquisition_receipt.coverage",
                coverage_rule_ref="receipt://acq-01/file-tabular#coverage",
                dataset_count=1,
                metric_binding_count=1,
                observation_count=evidence.payload.observed_row_count,
            ),
            trust_tier=l5_authority.trust_tiers["weak_anchor"],
            identification_mode="bounds_only",
            schema_regime=l5_authority.latest_schema_regime(),
            data_version="file-tabular-fixture-v1",
            snapshot_id=snapshot_id,
            source_snapshot_id=snapshot_id,
            provenance_refs=(f"cas://{evidence.measurement_root_ref.artifact_id}",),
            authority_refs=(l5_authority.measurement_registry_ref,),
        )
        admission = persist_measurement_root_substrate_registry(
            store,
            baseline_registry=baseline_registry,
            registration=registration,
            l5_authority=l5_authority,
            evidence=evidence,
            baseline_registry_ref=baseline_registry_ref,
            execution_scope_binding=execution_scope_binding,
        )
        # N7's accepted world write creates the runtime registry projection
        # that the receipt hashes.  Persist that exact projection while
        # retaining the canonical measurement-root admission as its evidence
        # and lineage source.
        route_registry = register_substrate_entry(
            baseline_registry,
            registration,
            producer_ref="polisyos.runtime.quality.acquisition_planner.N7",
        )
        route_registry_ref = persist_substrate_registry(
            store,
            route_registry,
            inputs=admission.input_refs,
        )

        world_root = tmp_path / "fresh-world"
        world_root.mkdir(parents=True, exist_ok=True)
        _write_fabric_world_snapshot(world_root, snapshot_id=snapshot_id)
        data_forge_binding_path = _write_data_forge_binding(
            world_root,
            snapshot_id=snapshot_id,
        )
        prior_world = prior_context.world_model_record if prior_context is not None else None
        if prior_world is None:
            registry_ref = build_default_registry_bundle(store).bundle_ref
        else:
            from polisyos.core.registry import load_registry_bundle_content
            from polisyos.runtime.quality.world_model_record import world_model_artifact_views

            registry_ref = world_model_artifact_views(prior_world).registry_bundle_ref
            # ACQ-01 route v1 carries the bundle ID through ModelSpec but has
            # no field for its selected manifest profile. Refuse rather than
            # silently re-resolve a different default at reentry.
            if registry_ref.manifest_profile_sha256 is not None:
                raise ValueError("acq01_fixture_prior_registry_profile_unrepresentable")
            selected = load_registry_bundle_content(store, registry_ref)
            if selected.bundle_ref != registry_ref:
                raise ValueError("acq01_fixture_prior_registry_view_mismatch")
        model_spec = _model_spec(data_snapshot_ref, registry_ref)
        policy_slots = (
            tuple(row.slot_id for row in prior_world.policy_slot_map)
            if prior_world is not None
            else tuple(dict.fromkeys(("agents.income", "government.balance", *target_world_slots)))
        )
        if not set(target_world_slots).issubset(policy_slots):
            raise ValueError("acq01_fixture_target_not_in_prior_world")
        scope_overrides = world_model_scope or {}
        region = (
            prior_world.region_or_jurisdiction
            if prior_world is not None
            else scope_overrides.get("region_or_jurisdiction", "UA-30")
        )
        population = (
            prior_world.population_scope
            if prior_world is not None
            else scope_overrides.get("population_scope", "recorded_file_tabular_fixture")
        )
        domain = (
            prior_world.policy_domain
            if prior_world is not None
            else scope_overrides.get("policy_domain", "fiscal_credit")
        )
        valid_time = (
            prior_world.valid_time_scope if prior_world is not None else "2026-09-22/2026-09-22"
        )
        if prior_world is None:
            valid_time = scope_overrides.get("valid_time_scope", valid_time)
        tx_time = (
            prior_world.tx_time_scope if prior_world is not None else "2026-09-22T00:00:00+00:00"
        )
        resolution = prior_world.resolution if prior_world is not None else "row"
        branch_mode = prior_world.branch_mode if prior_world is not None else BranchMode.OBSERVED
        world_build = build_world_model_record(
            store,
            fabric_world_ref=_fabric_ref(world_root, snapshot_id=snapshot_id),
            data_forge_snapshot_binding_path=data_forge_binding_path,
            data_snapshot_ref=data_snapshot_ref,
            model_spec=model_spec,
            registry_bundle_artifact_ref=registry_ref,
            skg_causal_prior_ref=_skg_ref(world_root, snapshot_id=snapshot_id),
            substrate_registry=route_registry,
            region_or_jurisdiction=region,
            population_scope=population,
            policy_domain=domain,
            valid_time_scope=valid_time,
            tx_time_scope=tx_time,
            resolution=resolution,
            branch_mode=branch_mode,
            policy_slot_ids=policy_slots,
            producer_ref="tests.unit.remediation.test_acq_01.real_route",
            required_substrate_families=(family,),
            substrate_registry_artifact_ref=route_registry_ref,
            _loaded_substrate_registry=route_registry,
        )
        if (
            prior_world is not None
            and world_build.record.policy_slot_map != prior_world.policy_slot_map
        ):
            raise ValueError("acq01_fixture_prior_slot_binding_mismatch")
        selected_entry_hashes = tuple(
            entry.entry_content_hash
            for entry in route_registry.entries
            if entry.family_id == family
        )
        context = build_cycle_substrate_context(
            design_problem_ref=gy_content_hash(problem.model_dump(mode="json")),
            domain=problem.domain,
            substrate_registry=route_registry,
            selected_registry_entry_hashes=selected_entry_hashes,
            world_model_record=world_build.record,
            intervention_substrate=None,
            candidate_levers=(),
            transport_context=None,
            source_pack_content_hash=None,
            substrate_input_content_hash=None,
        )
        captured_fetch = {
            "plan": preview.metric.plan_id,
            "payload_ref": preview.metric.payload_ref.model_dump(mode="json"),
            "fetch_receipt_ref": preview.fetch_receipt_ref.model_dump(mode="json"),
            "catalog_binding_ref": evidence.catalog_binding_ref.model_dump(mode="json"),
        }
        owner_response = {
            "owner_response_kind": "fabric_fetch_capture",
            "captured_fetches": [captured_fetch],
        }
        payload = {
            "owner_response_kind": "real_owner_capture",
            "owner_response": owner_response,
            "raw_owner_response_hash": gy_content_hash(owner_response),
            "acquired_substrate_registrations": [registration.model_dump(mode="json")],
            "candidate_bindings": [
                {
                    "candidate_id": candidate_id,
                    "candidate_content_hash": candidate_content_hash,
                    "target_world_slots": list(target_world_slots),
                }
            ],
            "acq01_route": {
                "route_schema_version": "policyos.runtime.acq01_route.v1",
                "capture_store_root": str(store.root),
                "measurement_root": measurement_root.model_dump(mode="json"),
                "data_snapshot_ref": data_snapshot_ref.model_dump(mode="json"),
                "registry_ref": route_registry_ref.model_dump(mode="json"),
                "baseline_registry_ref": baseline_registry_ref.model_dump(mode="json"),
                "registry": route_registry.model_dump(mode="json"),
                "build_inputs": {
                    "fabric_world_ref": _fabric_ref(
                        world_root,
                        snapshot_id=snapshot_id,
                    ).model_dump(mode="json"),
                    "data_forge_snapshot_binding_path": str(data_forge_binding_path),
                    "data_snapshot_ref": data_snapshot_ref.model_dump(mode="json"),
                    "model_spec": model_spec.model_dump(mode="json"),
                    "skg_causal_prior_ref": _skg_ref(
                        world_root,
                        snapshot_id=snapshot_id,
                    ).model_dump(mode="json"),
                    "region_or_jurisdiction": region,
                    "population_scope": population,
                    "policy_domain": domain,
                    "valid_time_scope": valid_time,
                    "tx_time_scope": tx_time,
                    "resolution": resolution,
                    "branch_mode": branch_mode.value,
                    "policy_slot_ids": list(policy_slots),
                    "producer_ref": "tests.unit.remediation.test_acq_01.real_route",
                    "data_forge_role": "academic",
                    "required_substrate_families": [family],
                },
            },
        }
        owner_artifact = AcquisitionOwnerArtifact.from_payload(
            owner_component="fabric.retrieval",
            requirement_ref=data_spec.requirement_id,
            artifact_ref="owner-capture://acq-01/file-tabular",
            payload=payload,
            cost_usd=0.0,
            quality={"owner_endpoint": "RetrievalService.resolve/execute_fetch_plans"},
            rights={"recording": "owner_response_replay_only"},
            binding_refs=(data_spec.requirement_id, candidate_id),
            journal_ref="journal://n7/acq-01/file-tabular",
            capture_provenance=AcquisitionCaptureProvenance.from_owner_response(
                owner_component="fabric.retrieval",
                owner_endpoint="RetrievalService.resolve/execute_fetch_plans",
                owner_request={"requirement_ref": data_spec.requirement_id},
                owner_response=payload,
                captured_at=datetime(2026, 9, 22, tzinfo=UTC),
                capture_mode="local_substrate_owner",
            ),
        )
        yield SimpleNamespace(
            data_spec=data_spec,
            source_requirement=source_requirement,
            plan=owner.plan,
            data_need=getattr(owner, "data_need", None),
            owner_artifact=owner_artifact,
            store=store,
            measurement_root=measurement_root,
            evidence=evidence,
            data_snapshot_ref=data_snapshot_ref,
            admission=admission,
            execution_scope_binding=execution_scope_binding,
            registry_ref=route_registry_ref,
            world_build=world_build,
            context=context,
            catalog=owner.graph,
            catalog_source=getattr(owner, "catalog_source", None),
            providers=owner.providers,
        )


def test_wdi_requirement_scope_checks_rows_and_complete_annual_denominator() -> None:
    """Requested filters cannot stand in for actual metric, geography, and years."""
    from polisyos.runtime.quality.data_forge_binding import (
        FabricMeasurementRootBindingError,
        _validate_wdi_requirement_rows,
    )

    requirement = _fixture_data_requirement_spec()
    rows = [
        {"country_code": "DEU", "indicator_id": "NY.GDP.PCAP.PP.CD", "year": year, "value": 1.0}
        for year in (2020, 2021)
    ]
    arguments = {
        "requirement": requirement,
        "geography": "DE",
        "start": "2020",
        "end": "2021",
        "dataset_id": "NY.GDP.PCAP.PP.CD",
    }
    _validate_wdi_requirement_rows(rows, **arguments)
    _validate_wdi_requirement_rows(
        rows, **{**arguments, "start": "2020-01-01", "end": "2021-12-31"}
    )
    for start, end, reason in (
        ("2020-12-31", "2020-01-01", "time_order_invalid"),
        ("2020-06-01", "2021-12-31", "partial_year_not_established"),
        ("2020-01-01", "2021-06-30", "partial_year_not_established"),
        ("0000", "2021", "time_unresolved"),
    ):
        with pytest.raises(FabricMeasurementRootBindingError, match=reason):
            _validate_wdi_requirement_rows(rows, **{**arguments, "start": start, "end": end})
    mutations = (
        ([{**rows[0], "indicator_id": "other"}, rows[1]], "scope_mismatch"),
        ([{**rows[0], "country_code": "POL"}, rows[1]], "scope_mismatch"),
        ([rows[0], {**rows[1], "year": 2022}], "scope_mismatch"),
        ([rows[0], rows[0]], "scope_mismatch"),
        ([rows[0]], "coverage_incomplete"),
        ([rows[0], {**rows[1], "value": float("nan")}], "coverage_incomplete"),
        ([rows[0], {**rows[1], "value": 10**1000}], "coverage_incomplete"),
    )
    for altered, reason in mutations:
        with pytest.raises(FabricMeasurementRootBindingError, match=reason):
            _validate_wdi_requirement_rows(altered, **arguments)

    # The connector can fill a missing raw indicator from the request. This
    # bounded row check cannot turn that fallback into independent source truth.
    from polisyos.fabric.connectors.sources.world_bank import normalize_worldbank_records

    raw_rows = [
        {"countryiso3code": "DEU", "date": str(year), "value": 1.0} for year in (2020, 2021)
    ]
    normalized = normalize_worldbank_records(raw_rows, "NY.GDP.PCAP.PP.CD")
    assert all("indicator" not in row for row in raw_rows)
    _validate_wdi_requirement_rows(normalized, **arguments)


def test_acq01_published_wdi_fetch_produces_same_job_measurement_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Resolve current fixture data through Fabric and the fenced measurement owner."""
    import asyncio

    from polisyos.core import artifacts
    from polisyos.core.artifacts import load_core_json_artifact
    from polisyos.core.contracts import DataSnapshot
    from polisyos.core.contracts.control import NaturalLanguageRunRequest
    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.data_requirement.compiler import DataRequirementCompiler
    from polisyos.runtime.http.execution_policy import RuntimePrincipal
    from polisyos.runtime.quality.data_forge_binding import (
        FabricMeasurementRootBindingError,
        MeasurementRootProducer,
        _validate_compiled_fabric_measurement_binding,
        bind_measurement_root_execution_scope,
        build_fabric_measurement_requirement,
        persist_measurement_root_data_snapshot,
        resolve_measurement_root_evidence,
    )
    from tests._helpers.runtime_http import _build_control_service, _valid_intake_for_mode
    from tests.unit.runtime.http.control_service_test_support import bound_nl_authorization_proof
    from tests.unit.runtime.http.test_control_service_di import _fixture_claims

    problem = _problem(
        problem_id="acq01_published_wdi",
        statement="Examine synthetic GDP per capita observations.",
        domain="fiscal_credit",
    )
    problem = problem.model_copy(
        update={
            "jurisdiction_time": problem.jurisdiction_time.model_copy(
                update={"region": "DE", "data_time": "2020"}
            ),
        }
    )
    tenant_id, cell_id = "tenant-fixture", "cell-fixture"
    store = FileSystemCAS(tmp_path / "cas").for_tenant(tenant_id, cell_id)
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        service = _build_control_service(tmp_path / "control", artifact_store=store)
    try:
        request = NaturalLanguageRunRequest(
            request=problem.nl_provenance.raw_request,
            llm_model="simulated-qwen",
            context={
                "evaluation_safety_attempt": _valid_intake_for_mode("simulate_only").model_dump(
                    mode="json"
                )
            },
            max_iterations=1,
        )
        claims = _fixture_claims()
        launch = asyncio.run(
            service.launch_nl_run(
                request,
                principal=RuntimePrincipal.from_user_claims(claims),
                authorization_proof=bound_nl_authorization_proof(claims, request),
            )
        )
        lease = service._control_store.lease_next_job(
            worker_id="acq01-measurement", lease_seconds=600
        )
        assert lease is not None and lease.job_id == launch.job_id
        with service._control_store.job_execution_fence(
            job_id=lease.job_id, worker_id=lease.lease_owner, attempt=lease.attempt
        ):
            admission = service._control_store.current_execution_job_admission()
            with service._install_execution_scope(admission.scope):
                binding = bind_measurement_root_execution_scope(
                    admission=admission, job=admission.job, execution_scope=admission.scope
                )
                assert binding.authority_eligible
                with _published_worldbank_owner(
                    tmp_path / "selected-owner", monkeypatch, artifact_store=store
                ) as owner:
                    execution = owner.service.execute_fetch_plans(
                        [owner.plan], persist_payload=True, allow_fallback=False
                    )
                    assert len(execution.previews) == 1
                    preview = execution.previews[0]
                    assert preview.fetch_receipt_ref is not None
                    plan = owner.plan
                    catalog_binding = owner.graph.bind_fetch_target(
                        metric_id=plan.metric_id,
                        connector_id=plan.connector_id,
                        request_dataset_id=plan.dataset_id,
                        profile_id=plan.profile_id,
                        filters=plan.filters,
                    )
                    source_requirement = build_fabric_measurement_requirement(
                        catalog=owner.graph,
                        catalog_binding=catalog_binding,
                        design_problem=problem,
                    )
                    producer = MeasurementRootProducer(
                        artifact_store=store, execution_scope_binding=binding
                    )
                    measurement_root = producer.produce_from_fabric_fetch(
                        fetch_receipt_ref=preview.fetch_receipt_ref,
                        catalog=owner.graph,
                        providers=owner.providers,
                        design_problem=problem,
                        source_requirement=source_requirement,
                    )
                    evidence = resolve_measurement_root_evidence(
                        store=store,
                        measurement_root=measurement_root,
                        catalog=owner.graph,
                        providers=owner.providers,
                        execution_scope_binding=binding,
                    )
                    snapshot_ref = persist_measurement_root_data_snapshot(
                        store=store, evidence=evidence, execution_scope_binding=binding
                    )
                    assert evidence.payload.design_problem == problem
                    assert evidence.payload.observed_row_count == sum(
                        country == "DE" and year == 2020
                        for country, year, _value in owner.observations
                    )
                    snapshot = DataSnapshot.model_validate(
                        load_core_json_artifact(store, snapshot_ref)
                    )
                    assert snapshot.data_ref == evidence.payload.payload_ref
                    assert evidence.payload.source_requirement.required_data_families == (
                        "worldbank",
                    )
                    root_manifest = store.get_manifest(evidence.measurement_root_ref)
                    expected_input = artifacts.input_ref_from_artifact_ref(
                        preview.fetch_receipt_ref, role="fabric_fetch"
                    )
                    assert expected_input.manifest_profile_sha256 is not None
                    assert root_manifest.inputs == [expected_input]
                    assert root_manifest.authority is not None
                    authority_ref = artifacts.resolve_authority_envelope_ref(
                        store, root_manifest.authority
                    )
                    assert store.get_manifest(authority_ref).inputs == [expected_input]

                    def compile_requirement(
                        *, family: str, geography: str, year: str, granularity: str = "annual"
                    ) -> Any:
                        report = DataRequirementCompiler().compile_for_scenario(
                            {
                                "scenario_id": problem.design_problem_id,
                                "text": problem.problem_statement,
                                "domain": problem.domain,
                                "expected_evidence_contract": {
                                    "admissible_data_source_families": [family]
                                },
                                "scenario_profile": {
                                    "profile_id": "fixture-scope",
                                    "jurisdiction": geography,
                                    "time_window": {"start": year, "end": year},
                                    "time_role": "observation_time",
                                    "granularity": granularity,
                                },
                            }
                        )
                        assert len(report.specs) == 1
                        return report.specs[0]

                    requirement = compile_requirement(
                        family="gdp_per_capita", geography="DE", year="2020"
                    )
                    assert (
                        source_requirement.requirement_id not in requirement.source_requirement_refs
                    )
                    join_args = {
                        "store": store,
                        "evidence": evidence,
                        "catalog": owner.graph,
                        "providers": owner.providers,
                        "execution_scope_binding": binding,
                    }
                    limitations = _validate_compiled_fabric_measurement_binding(
                        requirement=requirement, **join_args
                    )
                    assert "catalog_resolution_is_candidate_only" in limitations
                    assert "worldbank_indicator_id_may_be_request_fallback" in limitations
                    year_frequency = compile_requirement(
                        family="gdp_per_capita", geography="DE", year="2020", granularity="Y"
                    )
                    assert (
                        _validate_compiled_fabric_measurement_binding(
                            requirement=year_frequency, **join_args
                        )
                        == limitations
                    )
                    for family, geography, year, reason in (
                        ("unemployment_rate", "DE", "2020", "metric_mismatch"),
                        ("gdp_per_capita", "PL", "2020", "scope_mismatch"),
                        ("gdp_per_capita", "DE", "2021", "scope_mismatch"),
                    ):
                        wrong = compile_requirement(family=family, geography=geography, year=year)
                        with pytest.raises(FabricMeasurementRootBindingError, match=reason):
                            _validate_compiled_fabric_measurement_binding(
                                requirement=wrong, **join_args
                            )

                    alternate = owner.alternate_plan
                    assert alternate.metric_id == "gdp"
                    assert alternate.dataset_id != plan.dataset_id
                    other_execution = owner.service.execute_fetch_plans(
                        [alternate], persist_payload=True, allow_fallback=False
                    )
                    assert len(other_execution.previews) == 1
                    other_receipt = other_execution.previews[0].fetch_receipt_ref
                    assert other_receipt is not None
                    other_binding = owner.graph.bind_fetch_target(
                        metric_id=alternate.metric_id,
                        connector_id=alternate.connector_id,
                        request_dataset_id=alternate.dataset_id,
                        profile_id=alternate.profile_id,
                        filters=alternate.filters,
                    )
                    other_source_requirement = build_fabric_measurement_requirement(
                        catalog=owner.graph,
                        catalog_binding=other_binding,
                        design_problem=problem,
                    )
                    assert (
                        other_source_requirement.requirement_id == source_requirement.requirement_id
                    )
                    assert other_source_requirement != source_requirement
                    other_root = producer.produce_from_fabric_fetch(
                        fetch_receipt_ref=other_receipt,
                        catalog=owner.graph,
                        providers=owner.providers,
                        design_problem=problem,
                        source_requirement=other_source_requirement,
                    )
                    other_evidence = resolve_measurement_root_evidence(
                        store=store,
                        measurement_root=other_root,
                        catalog=owner.graph,
                        providers=owner.providers,
                        execution_scope_binding=binding,
                    )
                    with pytest.raises(
                        FabricMeasurementRootBindingError,
                        match="measurement_requirement_metric_mismatch",
                    ):
                        _validate_compiled_fabric_measurement_binding(
                            **{**join_args, "evidence": other_evidence},
                            requirement=requirement,
                        )

                    altered = source_requirement.model_copy(
                        update={"required_data_families": ("different-source",)}
                    )
                    with pytest.raises(
                        FabricMeasurementRootBindingError,
                        match="measurement_root_source_requirement_mismatch",
                    ):
                        producer.produce_from_fabric_fetch(
                            fetch_receipt_ref=preview.fetch_receipt_ref,
                            catalog=owner.graph,
                            providers=owner.providers,
                            design_problem=problem,
                            source_requirement=altered,
                        )
    finally:
        service.close()


def _real_acq01_before_context(
    tmp_path: Path,
    problem: DesignProblem,
    *,
    artifact_store: Any | None = None,
    selected_registry: SubstrateRegistry | None = None,
    additional_policy_slot_ids: tuple[str, ...] = (),
    world_model_scope: Mapping[str, str] | None = None,
) -> Any:
    """Build the content-bound pre-acquisition context from existing owners."""

    from polisyos.runtime.quality.world_model_record import build_world_model_record
    from tests._helpers.world_model_record import (
        _build_record,
        _fabric_ref,
        _skg_ref,
        _substrate_registry,
        _write_data_forge_binding,
    )

    owner_root = tmp_path / "before"
    store, world_build, model_spec, registry_bundle_ref = _build_record(
        owner_root,
        artifact_store=artifact_store,
    )
    from polisyos.runtime.quality.substrate_registry import persist_substrate_registry

    registry = selected_registry if selected_registry is not None else _substrate_registry()
    if additional_policy_slot_ids or world_model_scope or selected_registry is not None:
        prior = world_build.record
        scope = world_model_scope or {}
        world_build = build_world_model_record(
            store,
            fabric_world_ref=_fabric_ref(owner_root),
            data_forge_snapshot_binding_path=_write_data_forge_binding(owner_root),
            data_snapshot_ref=world_build.data_snapshot_ref,
            model_spec=model_spec,
            skg_causal_prior_ref=_skg_ref(owner_root),
            substrate_registry=registry,
            region_or_jurisdiction=scope.get(
                "region_or_jurisdiction", prior.region_or_jurisdiction
            ),
            population_scope=scope.get("population_scope", prior.population_scope),
            policy_domain=scope.get("policy_domain", prior.policy_domain),
            valid_time_scope=scope.get("valid_time_scope", prior.valid_time_scope),
            tx_time_scope=prior.tx_time_scope,
            resolution=prior.resolution,
            branch_mode=prior.branch_mode,
            policy_slot_ids=tuple(
                dict.fromkeys(
                    (
                        *(binding.slot_id for binding in prior.policy_slot_map),
                        *additional_policy_slot_ids,
                    )
                )
            ),
            producer_ref="tests.unit.remediation.test_acq_01.real_before_context",
            required_substrate_families=tuple(
                dict.fromkeys(entry.family_id for entry in registry.entries)
            ),
            substrate_registry_artifact_ref=(
                prior.substrate_registry_ref.registry_artifact_ref
                if selected_registry is None
                else persist_substrate_registry(store, registry)
            ),
            registry_bundle_artifact_ref=registry_bundle_ref,
            _loaded_substrate_registry=registry,
        )
    selected_entry_hashes = tuple(entry.entry_content_hash for entry in registry.entries)
    return build_cycle_substrate_context(
        design_problem_ref=gy_content_hash(problem.model_dump(mode="json")),
        domain=problem.domain,
        substrate_registry=registry,
        selected_registry_entry_hashes=selected_entry_hashes,
        world_model_record=world_build.record,
        intervention_substrate=None,
        candidate_levers=(),
        transport_context=None,
        source_pack_content_hash=None,
        substrate_input_content_hash=None,
    )


def _real_acq01_inputs(
    tmp_path: Path,
    *,
    problem_id: str,
    extra_runtime_hints: dict[str, Any] | None = None,
) -> Any:
    data_spec = _fixture_data_requirement_spec().model_copy(
        update={
            "requirement_id": "data-requirement:acq-01-file-tabular",
            "claim_id": "claim:acq-01-file-tabular",
            "required_data_families": ("metric.test",),
            "source_requirement_refs": (_acq01_source_requirement_id(problem_id),),
        }
    )
    runtime_hints = {"n7_data_requirement_specs": (data_spec,)}
    runtime_hints.update(extra_runtime_hints or {})
    problem = _problem(problem_id=problem_id, runtime_hints=runtime_hints)
    before_context = _real_acq01_before_context(tmp_path, problem)
    candidate = _fixture_candidate(
        problem,
        world_ref=before_context.world_model_record.world_model_record_id,
        target_world_slots=("agents.income",),
        candidate_id="candidate_metric_test",
    )
    return SimpleNamespace(
        data_spec=data_spec,
        problem=problem,
        before_context=before_context,
        candidate=candidate,
    )


def _real_acq01_macro_context_case(
    tmp_path: Path,
    *,
    problem_id: str = "acq_01_real_ports",
    artifact_store: Any | None = None,
    scope_in_request: bool = False,
    selected_registry: SubstrateRegistry | None = None,
) -> Any:
    """Build the employment case with a compiler-grounded nominal-GDP context need."""

    from polisyos.data_requirement import DATA_REQUIREMENT_COMPILATION_SCHEMA_VERSION
    from polisyos.runtime.quality.capability_resolver import RequirementToCapabilityResolver
    from polisyos.runtime.quality.intervention_atom_binding import (
        intervention_atom_content_hash,
    )

    source_family = "wdi_nominal_gdp_annual"
    runtime_hints = {
        "joint_simulation_resource": "method_registry_estimator",
        "joint_simulation_budget_ref": "budget://acq-01/real-ports",
        "joint_simulation_horizon": {"start": 0, "end": 1, "step": 1},
        "joint_simulation_baseline_state": {"employment_retention": 1.0},
        "joint_simulation_variable_map": {"employment_retention": "stock:0"},
        "n7_scope_profile": {
            "profile_id": f"{problem_id}-macro-context-v1",
            "jurisdiction": "US",
            "population": "national_economy",
            "entity_scope": "country",
            "time_window": {"start": "2022-01-01", "end": "2022-12-31"},
            "time_role": "observation_time",
            "granularity": "annual",
            "required_constructs": ["economic.gdp"],
        },
        "joint_simulation_engine_plan": {
            "method_fqn": "simulation.system_dynamics.stock_flow@1.0.0",
            "system_dynamics_state": {
                "initial_stocks": [1.0, 0.0],
                "flow_matrix": [[0.0, 0.1], [0.0, 0.0]],
                "exogenous_inflows": [0.0, 0.0],
            },
            "system_dynamics_params": {"dt": 1.0},
        },
    }
    request_scope = runtime_hints.pop("n7_scope_profile") if scope_in_request else None
    problem = _problem(
        problem_id=problem_id,
        statement=(
            "Assess a synthetic U.S. tax-relief candidate for employment retention. "
            "Acquire 2022 U.S. nominal GDP as separate macro context; it is not the "
            "employment outcome or a causal effect on jobs."
        ),
        domain="fiscal_credit",
        runtime_hints=runtime_hints,
    )
    problem = problem.model_copy(
        update={
            "schema_version": DESIGN_PROBLEM_V3_SCHEMA_VERSION,
            "jurisdiction_time": problem.jurisdiction_time.model_copy(
                update={
                    "region": "US",
                    "valid_time": "2022",
                    "as_of": "2022-12-31",
                    "policy_time": "2022",
                    "data_time": "2022",
                }
            ),
            "objectives": (
                DesignObjective(
                    objective_id="employment_retention",
                    description="Retain employment in the synthetic scenario.",
                    metric_id="employment_retention",
                ),
            ),
            "stakeholders": (
                DesignStakeholder(
                    stakeholder_id="us_residents",
                    name="U.S. national economy",
                    role="target_population",
                ),
            ),
            "outcome_of_interest": OutcomeOfInterest(
                target_variable="employment_retention",
                metric_id="employment_retention",
                estimand="average_treatment_effect",
            ),
            "candidate_lever_space": CandidateLeverSpace(
                allowed_operator_kinds=["tax_relief_rate"],
                candidate_levers=[
                    CandidateLever(
                        lever_id="tax_relief_rate",
                        operator_kind="tax_relief_rate",
                        instrument="Temporary tax relief",
                        target_slot="global.tax_rate",
                    )
                ],
            ),
        }
    )
    problem = DesignProblem.model_validate(problem.model_dump(mode="python"))

    resolver = RequirementToCapabilityResolver.governed_fixture(REPO_ROOT)
    compiler_controller = GenerationCycleController(
        capability_resolver=resolver,
        repo_root=REPO_ROOT,
    )
    acquisition_request: dict[str, Any] = {"driver": f"acquire_data:{source_family}"}
    if request_scope is not None:
        acquisition_request["scope_profile"] = request_scope
    compiled_basis = compiler_controller._n7_data_requirement_basis_with_report(
        problem,
        acquisition_request=acquisition_request,
    )
    if (
        compiled_basis.unbound_input_fields
        or compiled_basis.compilation_report.schema_version
        != DATA_REQUIREMENT_COMPILATION_SCHEMA_VERSION
        or compiled_basis.compilation_report.requirement_basis.source
        != "governed_capability_resolution"
        or compiled_basis.compilation_report.requirement_basis.basis_grade != "recomputed"
        or len(compiled_basis.specs) != 1
        or len(compiled_basis.capability_resolutions) != 1
    ):
        raise AssertionError("acq01_macro_context_compiler_basis_not_governed")
    data_spec = compiled_basis.specs[0]
    resolution = compiled_basis.capability_resolutions[0]
    if (
        type(data_spec) is not DataRequirementSpec
        or data_spec.required_data_families != (source_family,)
        or data_spec.metadata.get("construct_ref") != "construct:economic.gdp"
        or data_spec.metadata.get("capability_binding", {}).get("construct_ref")
        != "construct:economic.gdp"
        or resolution.query.construct != "economic.gdp"
        or resolution.candidate_discovery is None
        or resolution.candidate_discovery.satisfies_claim_evidence
    ):
        raise AssertionError("acq01_macro_context_compiler_denominator_mismatch")

    before_context = _real_acq01_before_context(
        tmp_path / "nominal-gdp-before",
        problem,
        artifact_store=artifact_store,
        selected_registry=selected_registry,
        additional_policy_slot_ids=("global.tax_rate",),
        world_model_scope={
            "region_or_jurisdiction": "US",
            "population_scope": "national_economy",
            "policy_domain": "fiscal_credit",
            "valid_time_scope": "2022",
        },
    )
    candidate = _fixture_candidate(
        problem,
        world_ref=before_context.world_model_record.world_model_record_id,
        target_world_slots=("global.tax_rate",),
        candidate_id="candidate_us_tax_relief",
    )
    atom = candidate.atom
    assignment = atom.causal_do_expr.assignments[0].model_copy(
        update={"value": 1, "value_expr": None}
    )
    expression_payload = {
        **atom.causal_do_expr.expression_payload,
        "assignments": [assignment.model_dump(mode="json")],
    }
    causal_do_expr = atom.causal_do_expr.model_copy(
        update={
            "assignments": (assignment,),
            "expression_payload": expression_payload,
        }
    )
    direct_effect_bundle = atom.direct_effect_bundle.model_copy(
        update={
            "mechanism_config_overrides": {
                **atom.direct_effect_bundle.mechanism_config_overrides,
                "joint_simulation_engine_variable": "exogenous_inflows.0",
            }
        }
    )
    intended_downstream_estimand = atom.intended_downstream_estimand.model_copy(
        update={"target_population": "US"}
    )
    atom = atom.model_copy(
        update={
            "causal_do_expr": causal_do_expr,
            "direct_effect_bundle": direct_effect_bundle,
            "intended_downstream_estimand": intended_downstream_estimand,
        }
    )
    atom_content_hash = intervention_atom_content_hash(atom)
    atom = atom.model_copy(
        update={
            "atom_id": f"atom_{atom_content_hash.removeprefix('sha256:')[:16]}",
            "content_hash": atom_content_hash,
        }
    )
    candidate.atom = atom
    candidate.intervention_atoms = (atom,)
    return SimpleNamespace(
        problem=problem,
        data_spec=data_spec,
        compiler_report=compiled_basis.compilation_report,
        request_scope=request_scope,
        capability_resolver=resolver,
        before_context=before_context,
        candidate=candidate,
    )


@contextmanager
def _acq01_verified_job_execution(tmp_path: Path, problem: DesignProblem) -> Iterator[Any]:
    """Hold one real simulate-only worker lease while exercising N7 context ownership."""

    import asyncio

    from polisyos.core.artifacts import FileSystemCAS
    from polisyos.core.contracts.control import NaturalLanguageRunRequest
    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.runtime.http.execution_policy import RuntimePrincipal
    from polisyos.runtime.quality.cycle_substrate import CycleSubstrateContextArtifactOwner
    from polisyos.runtime.quality.data_forge_binding import bind_measurement_root_execution_scope
    from tests._helpers.runtime_http import _build_control_service, _valid_intake_for_mode
    from tests.unit.runtime.http.control_service_test_support import bound_nl_authorization_proof
    from tests.unit.runtime.http.test_control_service_di import _fixture_claims

    claims = _fixture_claims()
    tenant_id, cell_id = claims.tenant_id, claims.cell_id
    assert tenant_id is not None and cell_id is not None
    store = FileSystemCAS(tmp_path / "verified-job-cas").for_tenant(tenant_id, cell_id)
    simulation_patch = pytest.MonkeyPatch()
    simulation_patch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    try:
        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
            service = _build_control_service(
                tmp_path / "verified-job-service",
                artifact_store=store,
                repo_root=REPO_ROOT,
            )
    except BaseException:
        simulation_patch.undo()
        raise
    try:
        assert service._artifact_store is store
        request = NaturalLanguageRunRequest(
            request=problem.nl_provenance.raw_request,
            llm_model="simulated-qwen",
            context={
                "evaluation_safety_attempt": _valid_intake_for_mode("simulate_only").model_dump(
                    mode="json"
                )
            },
            max_iterations=1,
        )
        launch = asyncio.run(
            service.launch_nl_run(
                request,
                principal=RuntimePrincipal.from_user_claims(claims),
                authorization_proof=bound_nl_authorization_proof(claims, request),
            )
        )
        lease = service._control_store.lease_next_job(
            worker_id="acq01-context-owner", lease_seconds=600
        )
        assert lease is not None and lease.job_id == launch.job_id
        with service._control_store.job_execution_fence(
            job_id=lease.job_id,
            worker_id=lease.lease_owner,
            attempt=lease.attempt,
        ):
            admission = service._control_store.current_execution_job_admission()
            assert admission.job.job_id == lease.job_id == launch.job_id
            assert admission.job.run_id == launch.run_id
            assert admission.job.state == "running"
            assert admission.job.lease_owner == lease.lease_owner
            assert admission.job.attempt == lease.attempt
            assert (admission.scope.tenant_id, admission.scope.cell_id) == (tenant_id, cell_id)
            with service._install_execution_scope(admission.scope):
                payload = service._load_control_nl_job_payload(admission.job)
                payload = service._payload_for_execution_scope(
                    payload,
                    job=admission.job,
                    execution_scope=admission.scope,
                )
                manifest_ref, manifest = service._resolve_capability_manifest_for_execution(
                    job=admission.job,
                    admission=admission,
                    execution_scope=admission.scope,
                )
                intent_binding = service._bind_control_job_execution_intent(
                    job=admission.job,
                    admission=admission,
                    execution_scope=admission.scope,
                    payload=payload,
                    capability_manifest_ref=manifest_ref,
                    capability_manifest=manifest,
                )
                assert intent_binding is not None
                verified_scope = intent_binding["_verified_nl_job_scope"]
                assert verified_scope._was_issued_by_verified_nl_execution_owner
                assert (
                    verified_scope.job_id,
                    verified_scope.run_id,
                    verified_scope.tenant_id,
                    verified_scope.cell_id,
                    verified_scope.worker_id,
                    verified_scope.attempt,
                ) == (
                    lease.job_id,
                    launch.run_id,
                    tenant_id,
                    cell_id,
                    lease.lease_owner,
                    lease.attempt,
                )
                request_snapshot = payload.get("nl_request_snapshot")
                assert isinstance(request_snapshot, Mapping)
                persisted_request = request_snapshot.get("request")
                assert isinstance(persisted_request, Mapping)
                assert NaturalLanguageRunRequest.model_validate(persisted_request) == request
                persisted_intent = payload.get("execution_intent_binding")
                assert isinstance(persisted_intent, Mapping)
                assert persisted_intent.get("intent_digest") == intent_binding.get("intent_digest")
                assert intent_binding.get("intent_band") == "simulate_only_attempt"
                assert intent_binding.get("canonical_mode") == "simulate_only"
                execution_scope_binding = bind_measurement_root_execution_scope(
                    admission=admission,
                    job=admission.job,
                    execution_scope=admission.scope,
                )
                assert execution_scope_binding.authority_eligible
                assert execution_scope_binding.admission is admission
                context_owner = CycleSubstrateContextArtifactOwner(
                    store=store,
                    control_store=service._control_store,
                )
                assert context_owner._store is service._artifact_store is store
                try:
                    yield SimpleNamespace(
                        store=store,
                        service=service,
                        context_owner=context_owner,
                        verified_scope=verified_scope,
                        execution_scope_binding=execution_scope_binding,
                        lease=lease,
                        job_id=lease.job_id,
                    )
                finally:
                    service._control_store.complete_job(
                        job_id=admission.job.job_id,
                        run_id=admission.job.run_id,
                    )
    finally:
        try:
            service.close()
        finally:
            simulation_patch.undo()


def test_acq01_verified_job_context_owner_reuses_selected_nl_job(
    tmp_path: Path,
) -> None:
    """Persisted initial context carries the exact served job owner and request."""

    problem = _problem(problem_id="acq01_verified_job_context", domain="fiscal_credit")
    lever = problem.candidate_lever_space.candidate_levers[0].model_copy(
        update={"target_slot": "agents.income"}
    )
    problem = problem.model_copy(
        update={
            "schema_version": DESIGN_PROBLEM_V3_SCHEMA_VERSION,
            "jurisdiction_time": problem.jurisdiction_time.model_copy(update={"region": "UA-30"}),
            "candidate_lever_space": problem.candidate_lever_space.model_copy(
                update={"candidate_levers": [lever]}
            ),
        }
    )
    problem = DesignProblem.model_validate(problem.model_dump(mode="python"))
    with _acq01_verified_job_execution(tmp_path, problem) as job:
        context = _real_acq01_before_context(
            tmp_path / "owner-bound-context",
            problem,
            artifact_store=job.store,
        )
        controller = GenerationCycleController(
            authority_scope="contract_testing",
            repo_root=REPO_ROOT,
            artifact_store=job.store,
            cycle_substrate_context=context,
            candidate_cycle_context_artifact_owner=job.context_owner,
            candidate_cycle_verified_nl_job_scope=job.verified_scope,
            measurement_root_execution_binding=job.execution_scope_binding,
        )
        context_job_ref = controller._persist_resolve_and_bind_cycle_substrate_context(
            context,
            previous_problem=problem,
            problem=problem,
        )
        assert controller._candidate_cycle_context_job_ref == context_job_ref
        manifest = job.store.get_manifest(context_job_ref)
        assert manifest.tenant_context is not None
        assert (manifest.tenant_context.tenant_id, manifest.tenant_context.cell_id) == (
            job.verified_scope.tenant_id,
            job.verified_scope.cell_id,
        )
        selected = job.context_owner.resolve_for_current_job(
            context_job_ref,
            problem=problem,
            repo_root=REPO_ROOT,
            verified_nl_job_scope=job.verified_scope,
        )
        assert selected.job_id == job.lease.job_id == job.job_id
        assert selected.run_id == job.verified_scope.run_id
        assert selected.tenant_id == job.verified_scope.tenant_id
        assert selected.cell_id == job.verified_scope.cell_id
        assert selected.problem.model_dump(mode="json") == problem.model_dump(mode="json")
        assert selected.context.model_dump(mode="json") == context.model_dump(mode="json")
        current = job.service._control_store.current_execution_job_admission()
        assert current.job.state == "running"
        assert current.job.attempt == job.lease.attempt
        assert current.scope.tenant_id == job.verified_scope.tenant_id
        assert current.scope.cell_id == job.verified_scope.cell_id


class _ContextRecordingSimulation(_WorldBoundSimulation):
    def __init__(self, *, pending_n5: bool = False) -> None:
        super().__init__(pending_n5=pending_n5)
        self.controller: GenerationCycleController | None = None
        self.observations: list[tuple[Any, str]] = []

    def __call__(
        self,
        *,
        candidate: Any,
        problem: DesignProblem,
        cycle_index: int,
    ) -> SimulationPortObservation:
        context = self.controller._cycle_substrate_context if self.controller else None
        self.observations.append((context, str(candidate.atom.world_model_record_ref)))
        return super().__call__(candidate=candidate, problem=problem, cycle_index=cycle_index)


def _build_acq01_real_route_controller(
    *,
    case: Any,
    route: Any,
    simulation: Any,
    repo_root: Path,
    authority_scope: str = "contract_testing",
    artifact_store: object = _ACQ01_ROUTE_STORE_UNSPECIFIED,
    value_port: Any = _ACQ01_ROUTE_VALUE_PORT_UNSPECIFIED,
    grounding_port: Any | None = None,
    capability_resolver: Any | None = None,
    context_owner: Any | None = None,
    verified_scope: Any | None = None,
    measurement_root_execution_binding: Any = _ACQ01_ROUTE_EXECUTION_BINDING_UNSPECIFIED,
    revision_policy: generation_cycle_module.RevisionPolicy | None = None,
    proxy_score: float = 0.2,
) -> GenerationCycleController:
    class _RouteGenerationPort:
        async def __call__(self, current: DesignProblem, *, cycle_index: int) -> Any:
            del cycle_index
            return SimpleNamespace(
                status="generated",
                design_problem_ref=gy_content_hash(current.model_dump(mode="json")),
                candidates=(case.candidate,),
                surrogate_rankings=(
                    SimpleNamespace(
                        candidate_id=case.candidate.candidate_id,
                        score=proxy_score,
                        voi_estimate=0.2,
                    ),
                ),
                grounding_dispositions=(),
            )

    gateway = RecordedAcquisitionOwnerGateway(
        artifacts_by_requirement={
            case.data_spec.requirement_id: route.owner_artifact,
        }
    )
    gateway.catalog = route.catalog
    gateway.providers = route.providers
    selected_store = (
        route.store if artifact_store is _ACQ01_ROUTE_STORE_UNSPECIFIED else artifact_store
    )
    selected_value_port = (
        _PendingFixtureValue() if value_port is _ACQ01_ROUTE_VALUE_PORT_UNSPECIFIED else value_port
    )
    if len(case.data_spec.required_data_families) != 1:
        raise ValueError("acq01_fixture_data_family_must_be_unique")
    family = case.data_spec.required_data_families[0]
    selected_measurement_root_binding = (
        route.execution_scope_binding
        if measurement_root_execution_binding is _ACQ01_ROUTE_EXECUTION_BINDING_UNSPECIFIED
        and authority_scope == "contract_testing"
        else None
        if measurement_root_execution_binding is _ACQ01_ROUTE_EXECUTION_BINDING_UNSPECIFIED
        else measurement_root_execution_binding
    )
    controller = GenerationCycleController(
        generation_port=_RouteGenerationPort(),
        revision_policy=revision_policy,
        grounding_port=grounding_port
        or _FixtureAcquisitionGrounding(issue_code=f"acquire_data:{family}"),
        simulation_port=simulation,
        value_port=selected_value_port,
        acquisition_owner_gateway=gateway,
        capability_resolver=capability_resolver,
        artifact_store=(
            cast("ArtifactStore | None", selected_store)
            if authority_scope == "contract_testing"
            else None
        ),
        repo_root=repo_root,
        cycle_substrate_context=case.before_context,
        measurement_root_execution_binding=selected_measurement_root_binding,
        candidate_cycle_context_artifact_owner=context_owner,
        candidate_cycle_verified_nl_job_scope=verified_scope,
        authority_scope=authority_scope,
    )
    if isinstance(simulation, _ContextRecordingSimulation):
        simulation.controller = controller
    return controller


def _assert_acq01_compiler_planner_preflight(
    *,
    case: Any,
    route: Any,
    repo_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    context_owner: Any,
    verified_scope: Any,
) -> tuple[Any, Any, _Acq01MacroContextGrounding]:
    """Prove compiler, owner custody, and re-entry without invoking physical N5."""

    import asyncio

    from polisyos.core.artifacts import load_core_json_artifact
    from polisyos.runtime.quality.acquisition_planner import (
        data_requirement_compilation_report_digest,
    )

    grounding = _Acq01MacroContextGrounding(case=case, route=route)
    simulation = _WorldBoundSimulation(pending_n5=True)
    controller = _build_acq01_real_route_controller(
        case=case,
        route=route,
        simulation=simulation,
        repo_root=repo_root,
        grounding_port=grounding,
        capability_resolver=case.capability_resolver,
        context_owner=context_owner,
        verified_scope=verified_scope,
    )
    context_job_ref = controller._persist_resolve_and_bind_cycle_substrate_context(
        case.before_context,
        previous_problem=case.problem,
        problem=case.problem,
    )
    assert controller._candidate_cycle_context_job_ref == context_job_ref
    prior_context_readback = context_owner.resolve_for_current_job(
        context_job_ref,
        problem=case.problem,
        repo_root=repo_root,
        verified_nl_job_scope=verified_scope,
    )
    assert prior_context_readback.context.model_dump(mode="json") == (
        case.before_context.model_dump(mode="json")
    )
    budget_state = BudgetState(limits={"run": BudgetLimit(key="run", max_usd=Decimal("5.0"))})
    cycle, cycle_summaries = asyncio.run(
        controller._run_cycle(
            case.problem,
            cycle_index=0,
            budget_state=budget_state,
            previous_cycle=None,
            stable_design_problem_ref=gy_content_hash(case.problem.model_dump(mode="json")),
        )
    )
    assert cycle.terminal_kind == "acquisition_required"
    assert cycle.simulation.status == "simulation_pending_n5"
    assert cycle.simulation.cycle_substrate_context_job_ref == context_job_ref
    assert cycle.simulation.simulation_result_ref is None
    assert cycle.simulation.world_model_record is None
    assert cycle.simulation.k_world_ref_before is None
    assert cycle.simulation.k_world_ref_after is None
    assert len(simulation.world_refs) == 1
    assert simulation.world_refs == [str(case.candidate.atom.world_model_record_ref)]
    assert cycle.grounding.acquisition_requirement is not None
    gap = cycle.grounding.acquisition_requirement
    assert cycle.grounding.report_ref is not None
    assert gap.metadata["source"] == "cgf_grounding_coverage"
    assert gap.metadata["authority_purpose"] == "routing_only"
    assert gap.metadata["satisfaction_status"] == "unsatisfied"
    assert gap.metadata["candidate_binding"]["candidate_id"] == case.candidate.candidate_id
    assert gap.metadata["candidate_binding"]["candidate_content_hash"] == (
        generation_cycle_module._candidate_content_hash(case.candidate)
    )
    assert gap.metadata["candidate_binding"]["design_problem_ref"] == gy_content_hash(
        case.problem.model_dump(mode="json")
    )
    assert gap.metadata["issue_codes"] == [grounding.issue_code]
    assert set(gap.metadata["evidence_refs"]) == set(cycle.grounding.evidence_refs)
    cov_report = load_core_json_artifact(route.store, grounding.report_ref)
    assert cov_report["authority_scope"] == "contract_testing"
    assert cov_report["claim_evidence_use_allowed"] is False
    assert cov_report["candidate_binding"]["candidate_content_hash"] == (
        generation_cycle_module._candidate_content_hash(case.candidate)
    )
    assert cov_report["design_problem_ref"] == gy_content_hash(case.problem.model_dump(mode="json"))
    assert cov_report["required_macro_context"]["construct_ref"] == "construct:economic.gdp"
    assert cov_report["required_macro_context"]["compiled_requirement_ref"] == (
        case.data_spec.requirement_id
    )
    compiler_ref = cov_report["required_macro_context"]["compiler_report_ref"]
    assert compiler_ref["artifact_id"] == str(
        grounding.compiler_report_binding.compiler_report_ref.artifact_id
    )
    assert grounding.compiler_report_binding.compiler_report_digest == (
        data_requirement_compilation_report_digest(case.compiler_report)
    )
    assert cov_report["causal_scope"] == {
        "macro_context_is_employment_outcome": False,
        "gdp_to_employment_causal_effect_claimed": False,
    }
    assert cov_report["source_authority_status"] == "not_established"
    assert cov_report["source_currentness_status"] == "not_established"

    planned = controller._plan_n7_requirement_gap_if_requested(case.problem, cycle=cycle)
    assert planned is not None
    assert planned.basis.unbound_input_fields == ()
    assert planned.basis.routing_limitation_code is None
    assert planned.basis.routed_source_gap == gap
    assert planned.basis.compilation_report.schema_version == (case.compiler_report.schema_version)
    assert planned.basis.compilation_report.input_content_hash == (
        case.compiler_report.input_content_hash
    )
    assert planned.basis.compilation_report.requirement_basis.source == (
        "governed_capability_resolution"
    )
    assert planned.basis.compilation_report.requirement_basis.basis_grade == "recomputed"
    assert planned.basis.specs == (case.data_spec,)
    assert len(planned.basis.capability_resolutions) == 1
    resolution = planned.basis.capability_resolutions[0]
    assert resolution.query.construct == "economic.gdp"
    assert resolution.candidate_discovery is not None
    assert resolution.candidate_discovery.satisfies_claim_evidence is False
    route_records = tuple(
        record
        for record in planned.report.acquisition_records
        if gap.requirement_gap_id in record.scenario_requirement_refs
    )
    assert len(route_records) == 1
    assert route_records[0].compiled_requirement_ref == case.data_spec.requirement_id
    assert planned.report.requirement_basis_binding.compiler_report_ref == (
        grounding.compiler_report_binding.compiler_report_ref
    )

    # A caller-provided spec is never added to, or substituted for, the actual
    # compiler denominator. The planner persists a refusal with no owner route.
    raw_request = dict(cycle.revision_request.strategy_payload["acquisition_request"])
    raw_request["data_requirement_specs"] = [case.data_spec.model_dump(mode="json")]
    strategy_payload = dict(cycle.revision_request.strategy_payload)
    strategy_payload["acquisition_request"] = raw_request
    raw_revision = cycle.revision_request.model_copy(update={"strategy_payload": strategy_payload})
    raw_cycle = cycle.model_copy(update={"revision_request": raw_revision})
    refused = controller._plan_n7_requirement_gap_if_requested(case.problem, cycle=raw_cycle)
    assert refused is not None
    assert refused.basis.unbound_input_fields == ("acquisition_request.data_requirement_specs",)
    assert refused.basis.specs == (case.data_spec,)
    assert refused.report.status == "blocked"
    assert refused.report.basis_limitation_code == "unbound_requirement_input_refused"
    assert refused.report.acquisition_records == ()
    assert refused.cost_basis is None

    # Without the explicit supported construct, the same family driver is only
    # a consumer-asserted selector; it cannot create a governed source mapping.
    raw_hints = dict(case.problem.runtime_hints)
    raw_hints.pop("n7_scope_profile")
    no_construct_problem = case.problem.model_copy(update={"runtime_hints": raw_hints})
    issue_only = GenerationCycleController(
        capability_resolver=case.capability_resolver,
        repo_root=repo_root,
    )._n7_data_requirement_basis_with_report(
        no_construct_problem,
        acquisition_request={"driver": grounding.issue_code},
    )
    assert issue_only.compilation_report.schema_version == case.compiler_report.schema_version
    assert issue_only.compilation_report.requirement_basis.source == (
        "explicit_scenario_family_declaration"
    )
    assert issue_only.compilation_report.requirement_basis.basis_grade == "consumer_asserted"
    assert issue_only.capability_resolutions == ()
    assert issue_only.specs
    assert all(
        spec.metadata.get("construct_ref") is None
        for spec in issue_only.specs
        if isinstance(spec, DataRequirementSpec)
    )

    assert type(controller._simulation_port) is _WorldBoundSimulation
    receipt = controller._run_n7_acquisition_if_requested(
        case.problem,
        cycle=cycle,
        planned_route=planned,
    )
    assert receipt is not None

    from polisyos import fabric as fabric_module
    from polisyos.runtime.quality import data_forge_binding as binding_module

    actual_projection = fabric_module.project_data_requirement_to_catalog_needs
    projection_observations: list[dict[str, Any]] = []

    def selected_fields(value: object, fields: tuple[str, ...]) -> dict[str, object] | None:
        if not isinstance(value, Mapping):
            return None
        return {field: value.get(field) for field in fields}

    def observe_projection(*, compiled_requirement_spec: object) -> Any:
        needs, report = actual_projection(compiled_requirement_spec=compiled_requirement_spec)
        payload = (
            compiled_requirement_spec if isinstance(compiled_requirement_spec, Mapping) else {}
        )
        spec_scope = payload.get("scope")
        metadata = payload.get("metadata")
        metadata = metadata if isinstance(metadata, Mapping) else {}
        profile = metadata.get("scope_profile")
        raw_resolutions = payload.get("capability_requirement_resolutions", ())
        if not isinstance(raw_resolutions, (list, tuple)):
            raw_resolutions = ()
        projection_observations.append(
            {
                "requirement_id": payload.get("requirement_id"),
                "scope": selected_fields(
                    spec_scope,
                    ("population", "geography", "time", "time_role", "jurisdiction"),
                ),
                "scope_profile": selected_fields(
                    profile,
                    (
                        "profile_id",
                        "jurisdiction",
                        "time_window",
                        "time_role",
                        "granularity",
                        "population",
                        "entity_scope",
                        "required_constructs",
                    ),
                ),
                "resolution_queries": tuple(
                    {
                        "profile_id": row.get("scope_profile_id"),
                        "query": selected_fields(
                            row.get("query"),
                            (
                                "construct",
                                "source_family_alias",
                                "geography",
                                "time_window",
                            ),
                        ),
                        "candidates": tuple(
                            {
                                "capability_ref": candidate.get("capability_ref"),
                                "construct_ref": candidate.get("construct_ref"),
                                "content_digest": candidate.get("content_digest"),
                                "source_asset_count": (
                                    len(candidate["source_assets"])
                                    if isinstance(candidate.get("source_assets"), (list, tuple))
                                    else None
                                ),
                                "fetch_bindings": tuple(
                                    selected_fields(
                                        binding,
                                        ("connector_id", "dataset_id", "metric_id", "profile_id"),
                                    )
                                    for binding in (
                                        candidate.get("fetch_bindings")
                                        if isinstance(
                                            candidate.get("fetch_bindings"), (list, tuple)
                                        )
                                        else ()
                                    )
                                ),
                            }
                            for candidate in (
                                row.get("candidates")
                                if isinstance(row.get("candidates"), (list, tuple))
                                else ()
                            )
                            if isinstance(candidate, Mapping)
                        ),
                    }
                    for row in raw_resolutions
                    if isinstance(row, Mapping)
                ),
                "needs": tuple(
                    {
                        "metric": need.metric,
                        "geography": need.geography,
                        "time_start": need.time_start,
                        "time_end": need.time_end,
                        "granularity": need.granularity,
                    }
                    for need in needs
                ),
                "disposition": report.get("disposition"),
                "reason_codes": report.get("reason_codes"),
            }
        )
        return needs, report

    original_rows_validator = binding_module._validate_wdi_requirement_rows
    row_validation_observations: list[dict[str, Any]] = []

    def observe_wdi_rows(
        data: object,
        *,
        requirement: DataRequirementSpec,
        geography: str,
        start: str,
        end: str,
        dataset_id: str,
    ) -> None:
        if hasattr(data, "to_dict"):
            rows = data.to_dict(orient="records")
        elif hasattr(data, "to_pylist"):
            rows = data.to_pylist()
        elif isinstance(data, (list, tuple)):
            rows = list(data)
        else:
            rows = None
        country = binding_module.read_api.catalog.normalize_country_code(geography)
        scope = requirement.scope.model_dump(mode="json")
        scope_profile = requirement.metadata.get("scope_profile")
        row_validation_observations.append(
            {
                "requirement_id": requirement.requirement_id,
                "requirement_scope": selected_fields(
                    scope,
                    ("population", "geography", "time", "time_role", "jurisdiction"),
                ),
                "scope_profile": selected_fields(
                    scope_profile,
                    (
                        "profile_id",
                        "jurisdiction",
                        "time_window",
                        "time_role",
                        "granularity",
                        "population",
                        "entity_scope",
                        "required_constructs",
                    ),
                ),
                "geography_argument": geography,
                "normalized_country": country,
                "time_window": {"start": start, "end": end},
                "dataset_id": dataset_id,
                "data_type": f"{type(data).__module__}.{type(data).__qualname__}",
                "row_count": None if rows is None else len(rows),
                "row_types": (
                    tuple(type(row).__name__ for row in rows[:3]) if rows is not None else None
                ),
                "row_summaries": tuple(
                    {
                        key: row.get(key)
                        for key in (
                            "country_code",
                            "countryiso3code",
                            "indicator_id",
                            "year",
                            "date",
                            "value",
                        )
                        if isinstance(row, Mapping) and key in row
                    }
                    for row in (rows[:3] if rows is not None else ())
                ),
            }
        )
        return original_rows_validator(
            data,
            requirement=requirement,
            geography=geography,
            start=start,
            end=end,
            dataset_id=dataset_id,
        )

    monkeypatch.setattr(
        fabric_module,
        "project_data_requirement_to_catalog_needs",
        observe_projection,
    )
    monkeypatch.setattr(
        binding_module,
        "_validate_wdi_requirement_rows",
        observe_wdi_rows,
    )
    try:
        reentered, _reentered_summaries = controller._reenter_cycle_after_n7_acquisition(
            case.problem,
            cycle=cycle,
            cycle_summaries=cycle_summaries,
            acquisition_receipt=receipt,
            budget_state=budget_state,
            stable_design_problem_ref=gy_content_hash(case.problem.model_dump(mode="json")),
        )
    except generation_cycle_module.GenerationCycleError as exc:
        cause_chain: list[dict[str, str | None]] = []
        cause: BaseException | None = exc
        for _ in range(3):
            if cause is None:
                break
            cause_chain.append(
                {
                    "type": type(cause).__name__,
                    "code": getattr(cause, "code", None),
                    "message": str(cause)[:240],
                }
            )
            cause = cause.__cause__
        pytest.fail(
            "ACQ-01 post-custody re-entry preflight failed: "
            f"causes={cause_chain!r}, projections={projection_observations!r}, "
            f"row_validation={row_validation_observations!r}",
            pytrace=False,
        )

    expected_need = {
        "metric": "gdp",
        "geography": "US",
        "time_start": "2022-01-01",
        "time_end": "2022-12-31",
        "granularity": "annual",
    }
    assert any(
        observation["disposition"] == "candidate_only"
        and isinstance(observation["scope_profile"], Mapping)
        and observation["scope_profile"].get("profile_id") == "acq_01_real_ports-macro-context-v1"
        and observation["needs"] == (expected_need,)
        for observation in projection_observations
    )
    assert row_validation_observations
    validated_rows = row_validation_observations[-1]
    assert validated_rows["requirement_scope"]["jurisdiction"] == "US"
    assert validated_rows["scope_profile"]["profile_id"] == ("acq_01_real_ports-macro-context-v1")
    assert validated_rows["geography_argument"] == "US"
    assert validated_rows["normalized_country"] == "US"
    assert validated_rows["time_window"] == {"start": "2022-01-01", "end": "2022-12-31"}
    assert validated_rows["dataset_id"] == "NY.GDP.MKTP.CD"
    assert validated_rows["row_count"] == 1
    assert len(validated_rows["row_summaries"]) == 1
    assert validated_rows["row_summaries"][0]["country_code"] == "USA"
    assert validated_rows["row_summaries"][0]["indicator_id"] == "NY.GDP.MKTP.CD"
    assert validated_rows["row_summaries"][0]["year"] == 2022

    receipt_wire = receipt.model_dump(mode="json")
    _assert_n7_has_no_grounding_result(receipt_wire, cycle=reentered)
    assert len(simulation.world_refs) == 2
    assert simulation.world_refs[0] == str(case.candidate.atom.world_model_record_ref)
    assert simulation.world_refs[1] == str(route.world_build.record.world_model_record_id)
    assert simulation.world_refs[1] != simulation.world_refs[0]
    assert reentered.simulation.status == "simulation_pending_n5"
    assert reentered.simulation.simulation_result_ref is None
    assert reentered.simulation.world_model_record is None
    assert reentered.simulation.k_world_ref_before is None
    assert reentered.simulation.k_world_ref_after is None
    assert reentered.grounding.status == "grounding_unavailable"
    assert reentered.grounding.issue_codes == ("generation_result_problem_scope_unestablished",)
    return cycle, planned, grounding


def _receipt_with_route_measurement_profile(
    receipt: AcquisitionReceipt,
    *,
    profile_sha256: str | None,
) -> AcquisitionReceipt:
    """Rebuild one locally captured route with a selected-profile mutation."""

    route_artifacts = tuple(
        artifact
        for artifact in receipt.owner_artifacts
        if isinstance(artifact.payload.get("acq01_route"), dict)
    )
    if len(route_artifacts) != 1:
        raise AssertionError("expected exactly one captured ACQ-01 route")
    route_artifact = route_artifacts[0]
    changed_payload = json.loads(json.dumps(route_artifact.payload))
    changed_payload["acq01_route"]["measurement_root"]["payload_manifest_profile_sha256"] = (
        profile_sha256
    )
    capture = route_artifact.capture_provenance
    if capture is None:
        raise AssertionError("route fixture must retain capture provenance")
    changed_capture = AcquisitionCaptureProvenance.from_owner_response(
        owner_component=capture.owner_component,
        owner_endpoint=capture.owner_endpoint,
        owner_request={"requirement_ref": route_artifact.requirement_ref},
        owner_response=changed_payload,
        captured_at=capture.captured_at,
        capture_mode=capture.capture_mode,
        network_call=capture.network_call,
    )
    changed_artifact = AcquisitionOwnerArtifact.from_payload(
        owner_component=route_artifact.owner_component,
        requirement_ref=route_artifact.requirement_ref,
        artifact_ref=route_artifact.artifact_ref,
        payload=changed_payload,
        cost_usd=route_artifact.cost_usd,
        quality=route_artifact.quality,
        rights=route_artifact.rights,
        binding_refs=route_artifact.binding_refs,
        journal_ref=route_artifact.journal_ref,
        ingested=route_artifact.ingested,
        capture_provenance=changed_capture,
    )
    receipt_data = receipt.model_dump(mode="python")
    receipt_data["owner_artifacts"] = tuple(
        changed_artifact if artifact.artifact_ref == route_artifact.artifact_ref else artifact
        for artifact in receipt.owner_artifacts
    )
    receipt_data["content_hash"] = ""
    return AcquisitionReceipt.model_validate(receipt_data)


def _receipt_with_acq01_route_value(
    receipt: AcquisitionReceipt,
    route_value: object,
) -> AcquisitionReceipt:
    """Rebind the persisted route fixture after changing its typed route value."""

    route_artifacts = tuple(
        artifact
        for artifact in receipt.owner_artifacts
        if isinstance(artifact.payload, Mapping) and "acq01_route" in artifact.payload
    )
    if len(route_artifacts) != 1:
        raise AssertionError("expected exactly one captured ACQ-01 route")
    route_artifact = route_artifacts[0]
    changed_payload = dict(route_artifact.payload)
    changed_payload["acq01_route"] = route_value
    capture = route_artifact.capture_provenance
    if capture is None:
        raise AssertionError("route fixture must retain capture provenance")
    changed_capture = AcquisitionCaptureProvenance.from_owner_response(
        owner_component=capture.owner_component,
        owner_endpoint=capture.owner_endpoint,
        owner_request={"requirement_ref": route_artifact.requirement_ref},
        owner_response=changed_payload,
        captured_at=capture.captured_at,
        capture_mode=capture.capture_mode,
        network_call=capture.network_call,
    )
    changed_artifact = AcquisitionOwnerArtifact.from_payload(
        owner_component=route_artifact.owner_component,
        requirement_ref=route_artifact.requirement_ref,
        artifact_ref=route_artifact.artifact_ref,
        payload=changed_payload,
        cost_usd=route_artifact.cost_usd,
        quality=route_artifact.quality,
        rights=route_artifact.rights,
        binding_refs=route_artifact.binding_refs,
        journal_ref=route_artifact.journal_ref,
        ingested=route_artifact.ingested,
        capture_provenance=changed_capture,
    )
    receipt_data = receipt.model_dump(mode="python")
    receipt_data["owner_artifacts"] = tuple(
        changed_artifact if item.artifact_ref == route_artifact.artifact_ref else item
        for item in receipt.owner_artifacts
    )
    receipt_data["content_hash"] = ""
    return AcquisitionReceipt.model_validate(receipt_data)


def _assert_n7_world_model_record_semantics(actual: Any, expected: Any) -> None:
    """Compare every stable WMR field while allowing reconstruction time to advance."""

    actual_projection = actual.model_dump(mode="json")
    expected_projection = expected.model_dump(mode="json")
    actual_created_at = datetime.fromisoformat(actual_projection.pop("created_at"))
    expected_created_at = datetime.fromisoformat(expected_projection.pop("created_at"))
    assert actual_projection == expected_projection
    assert actual.world_model_record_id == expected.world_model_record_id
    assert actual.content_hash == expected.content_hash
    assert actual_created_at >= expected_created_at


def test_production_n7_acq01_route_requires_scope_before_route_cas_and_n5(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Separate missing production storage from the isolated scope refusal."""

    import asyncio

    with _published_macro_context_case(tmp_path, monkeypatch) as (case, route, job):
        grounding = _Acq01MacroContextGrounding(case=case, route=route)
        simulation = _ContextRecordingSimulation()
        controller = _build_acq01_real_route_controller(
            case=case,
            route=route,
            simulation=simulation,
            repo_root=tmp_path,
            authority_scope="production",
            grounding_port=grounding,
            capability_resolver=case.capability_resolver,
            context_owner=job.context_owner,
            verified_scope=job.verified_scope,
        )
        assert controller._n7_runtime_artifact_store() is None
        assert grounding.compiler_report_binding.compiler_report_ref
        no_production_store = asyncio.run(
            controller.run(
                case.problem,
                budget_state=BudgetState(
                    limits={"run": BudgetLimit(key="run", max_usd=Decimal("5.0"))}
                ),
                max_cycles=1,
            )
        )
        assert no_production_store.cycles[0].counterexample.diagnostic.code == (
            "n6.acquisition.n7_compiler_report_persistence_unavailable"
        )
        assert no_production_store.cycles[0].acquisition_receipt is None
        assert len(simulation.observations) == 1
        assert simulation.observations[0][0] is case.before_context
        assert (
            simulation.observations[0][1]
            == case.before_context.world_model_record.world_model_record_id
        )

        # Keep the same real compiler basis and supported store, removing only
        # the execution binding so the scope gate is observed independently.
        scope_simulation = _ContextRecordingSimulation()
        scope_controller = _build_acq01_real_route_controller(
            case=case,
            route=route,
            simulation=scope_simulation,
            repo_root=tmp_path,
            grounding_port=grounding,
            capability_resolver=case.capability_resolver,
            context_owner=job.context_owner,
            verified_scope=job.verified_scope,
            measurement_root_execution_binding=None,
        )
        assert scope_controller._n7_runtime_artifact_store() is route.store
        assert scope_controller._measurement_root_execution_binding is None
        missing_scope = asyncio.run(
            scope_controller.run(
                case.problem,
                budget_state=BudgetState(
                    limits={"run": BudgetLimit(key="run", max_usd=Decimal("5.0"))}
                ),
                max_cycles=1,
            )
        )
        assert missing_scope.cycles[0].counterexample.diagnostic.code == (
            "n6.acquisition.n7_execution_scope_not_established"
        )
        assert missing_scope.cycles[0].acquisition_receipt is None
        assert len(scope_simulation.observations) == 1
        assert scope_simulation.observations[0][0] is case.before_context


def test_n7_acq01_route_context_helper_refuses_production_scope_with_valid_route(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The local route cannot rebuild a WMR outside explicit contract testing."""

    with _published_macro_context_case(tmp_path, monkeypatch) as (case, route, job):
        from polisyos.runtime.quality.acquisition_planner import run_acquisition_closed_loop
        from polisyos.runtime.quality.substrate_registry import catalog_serving_source_scope

        grounding = _Acq01MacroContextGrounding(case=case, route=route)
        with catalog_serving_source_scope(route.catalog_source):
            replay_controller = _build_acq01_real_route_controller(
                case=case,
                route=route,
                simulation=_WorldBoundSimulation(pending_n5=True),
                repo_root=tmp_path,
                grounding_port=grounding,
                capability_resolver=case.capability_resolver,
                context_owner=job.context_owner,
                verified_scope=job.verified_scope,
            )
        context_job_ref = replay_controller._persist_resolve_and_bind_cycle_substrate_context(
            case.before_context,
            previous_problem=case.problem,
            problem=case.problem,
        )
        assert replay_controller._candidate_cycle_context_job_ref == context_job_ref
        producer_prior_context = replay_controller._cycle_substrate_context
        assert producer_prior_context.content_hash == case.before_context.content_hash

        world = case.before_context.world_model_record
        world_snapshot = AcquisitionWorldSnapshot(
            world_ref=case.before_context.world_model_record_content_hash,
            world_model_record_ref=case.before_context.world_model_record_content_hash,
            known_slots=tuple(binding.slot_id for binding in world.policy_slot_map),
            dependency_index={
                case.data_spec.required_data_families[0]: (case.candidate.candidate_id,)
            },
            substrate_registry=case.before_context.substrate_registry.model_dump(mode="json"),
        )
        receipt = run_acquisition_closed_loop(
            run_id=f"n7-cycle:{case.problem.design_problem_id}:0",
            acquisition_request={"driver": grounding.issue_code, "cycle_index": 0},
            data_requirement_specs=(case.data_spec,),
            capability_requirement_resolutions=(
                case.compiler_report.capability_requirement_resolutions
            ),
            world_snapshot=world_snapshot,
            design_problem=case.problem,
            owner_gateway=RecordedAcquisitionOwnerGateway(
                artifacts_by_requirement={case.data_spec.requirement_id: route.owner_artifact}
            ),
            artifact_store=route.store,
            requirement_basis_binding=grounding.compiler_report_binding,
        )
        assert receipt.status == "completed_no_results"
        route_payload = route.owner_artifact.payload["acq01_route"]
        assert isinstance(route_payload, dict)
        assert any(
            artifact.payload.get("acq01_route") == route_payload
            for artifact in receipt.owner_artifacts
        )
        assert (
            receipt.grown_world_before_ref == producer_prior_context.world_model_record_content_hash
        )
        assert replay_controller._cycle_substrate_context.content_hash == (
            producer_prior_context.content_hash
        )

        # No-result receipts do not trigger N6 cycle re-entry. The direct N7
        # owner receipt still exercises the persisted route consumer below.
        contract_context = replay_controller._rebuild_n7_acq01_route_context(
            case.problem,
            acquisition_receipt=receipt,
            candidate_id=case.candidate.candidate_id,
            candidate_content_hash=case.candidate.atom.content_hash,
            target_world_slots=tuple(case.candidate.atom.target_world_slots),
        )
        assert contract_context is not None

        # The reader needs the canonical Core JSON/raw-manifest capability,
        # not one concrete backend. Exercise a real non-filesystem wrapper.
        from polisyos.core import artifacts
        from polisyos.core.artifacts.backends.caching_store import CachingArtifactStore

        original_store = replay_controller._artifact_store
        original_context_owner = replay_controller._candidate_cycle_context_artifact_owner
        cache_local = artifacts.FileSystemCAS(tmp_path / "route-cache")
        cached_store = CachingArtifactStore(remote=route.store, local=cache_local)
        from polisyos.runtime.quality.cycle_substrate import CycleSubstrateContextArtifactOwner

        cached_context_owner = CycleSubstrateContextArtifactOwner(
            store=cached_store,
            control_store=original_context_owner._control_store,
            context_admission_verifier=original_context_owner._context_admission_verifier,
        )
        assert not isinstance(cached_store, artifacts.FileSystemCAS)
        assert isinstance(cached_store, artifacts.ArtifactStore)
        assert isinstance(cached_store, artifacts.CoreJSONArtifactStore)
        try:
            replay_controller._artifact_store = cached_store
            replay_controller._candidate_cycle_context_artifact_owner = cached_context_owner
            cached_context = replay_controller._rebuild_n7_acq01_route_context(
                case.problem,
                acquisition_receipt=receipt,
                candidate_id=case.candidate.candidate_id,
                candidate_content_hash=case.candidate.atom.content_hash,
                target_world_slots=tuple(case.candidate.atom.target_world_slots),
            )
            assert cached_context is not None
            assert (
                cached_context.world_model_record.world_model_record_id
                == contract_context.world_model_record.world_model_record_id
            )

            # This proxy implements every required base ArtifactStore operation,
            # but deliberately lacks the optional raw-manifest read capability.
            base_store_only = SimpleNamespace(
                has=route.store.has,
                get_bytes=route.store.get_bytes,
                get_manifest=route.store.get_manifest,
                put_bytes=route.store.put_bytes,
                put_json=route.store.put_json,
                verify=route.store.verify,
                iter_artifact_ids=route.store.iter_artifact_ids,
            )
            assert isinstance(base_store_only, artifacts.ArtifactStore)
            assert not isinstance(base_store_only, artifacts.CoreJSONArtifactStore)
            replay_controller._artifact_store = base_store_only
            with pytest.raises(generation_cycle_module.GenerationCycleError) as no_raw_manifest:
                replay_controller._rebuild_n7_acq01_route_context(
                    case.problem,
                    acquisition_receipt=receipt,
                    candidate_id=case.candidate.candidate_id,
                    candidate_content_hash=case.candidate.atom.content_hash,
                    target_world_slots=tuple(case.candidate.atom.target_world_slots),
                )
            assert no_raw_manifest.value.code == "n7_acq01_route_cas_ref_invalid"
        finally:
            replay_controller._artifact_store = original_store
            replay_controller._candidate_cycle_context_artifact_owner = original_context_owner
            close = getattr(cache_local, "close", None)
            if callable(close):
                close()

        # Exercise the actual receipt consumer, not a removed private marker helper.
        for nonroute_value in (None, "route-marker", ["not", "a", "route"]):
            nonroute_receipt = _receipt_with_acq01_route_value(receipt, nonroute_value)
            assert (
                replay_controller._rebuild_n7_acq01_route_context(
                    case.problem,
                    acquisition_receipt=nonroute_receipt,
                    candidate_id=case.candidate.candidate_id,
                    candidate_content_hash=case.candidate.atom.content_hash,
                    target_world_slots=tuple(case.candidate.atom.target_world_slots),
                )
                is None
            )
        empty_mapping_receipt = _receipt_with_acq01_route_value(receipt, {})
        with pytest.raises(generation_cycle_module.GenerationCycleError) as empty_route:
            replay_controller._rebuild_n7_acq01_route_context(
                case.problem,
                acquisition_receipt=empty_mapping_receipt,
                candidate_id=case.candidate.candidate_id,
                candidate_content_hash=case.candidate.atom.content_hash,
                target_world_slots=tuple(case.candidate.atom.target_world_slots),
            )
        assert empty_route.value.code == "n7_acq01_route_schema_mismatch"
        selected_profile = route.measurement_root.payload_manifest_profile_sha256
        assert selected_profile is not None
        assert route.evidence.measurement_root_ref.manifest_profile_sha256 == selected_profile
        assert route.admission.input_refs[0].manifest_profile_sha256 == selected_profile
        snapshot_manifest = route.store.get_manifest(route.data_snapshot_ref)
        snapshot_root_inputs = tuple(
            item for item in snapshot_manifest.inputs if item.role == "measurement_root"
        )
        assert snapshot_root_inputs == (
            CASInputRef(
                artifact_id=route.evidence.measurement_root_ref.artifact_id,
                role="measurement_root",
                manifest_profile_sha256=selected_profile,
            ),
        )
        route_payload = route.owner_artifact.payload["acq01_route"]
        registry_ref = CASArtifactRef.model_validate(route_payload["registry_ref"])
        registry_manifest = route.store.get_manifest(registry_ref)
        registry_root_inputs = tuple(
            item for item in registry_manifest.inputs if item.role == "measurement_root"
        )
        assert registry_root_inputs == snapshot_root_inputs
        assert (
            contract_context.world_model_record.world_model_record_id
            != case.before_context.world_model_record.world_model_record_id
        )

        profileless_receipt = _receipt_with_route_measurement_profile(receipt, profile_sha256=None)
        with pytest.raises(generation_cycle_module.GenerationCycleError) as missing_profile:
            replay_controller._rebuild_n7_acq01_route_context(
                case.problem,
                acquisition_receipt=profileless_receipt,
                candidate_id=case.candidate.candidate_id,
                candidate_content_hash=case.candidate.atom.content_hash,
                target_world_slots=tuple(case.candidate.atom.target_world_slots),
            )
        assert missing_profile.value.code == "n7_acq01_measurement_root_custody_invalid"

        production_controller = _build_acq01_real_route_controller(
            case=case,
            route=route,
            simulation=_WorldBoundSimulation(),
            repo_root=tmp_path,
            authority_scope="production",
        )
        # Give the direct-helper probe the exact fixture-selected store, so a
        # missing-store refusal cannot make the scope property appear to pass.
        production_controller._artifact_store = route.store
        with pytest.raises(
            generation_cycle_module.GenerationCycleError,
            match="n7_acq01_route_contract_testing_only",
        ):
            production_controller._rebuild_n7_acq01_route_context(
                case.problem,
                acquisition_receipt=receipt,
                candidate_id=case.candidate.candidate_id,
                candidate_content_hash=case.candidate.atom.content_hash,
                target_world_slots=tuple(case.candidate.atom.target_world_slots),
            )


def test_n7_acq01_real_measurement_root_delta_builds_fresh_wmr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unbound job cannot adopt a delta that standalone N5 can compute."""

    import asyncio

    from polisyos.runtime.quality.substrate_registry import catalog_serving_source_scope

    with (
        _published_macro_context_case(tmp_path, monkeypatch) as (case, route, job),
        catalog_serving_source_scope(route.catalog_source),
    ):
        grounding = _Acq01MacroContextGrounding(case=case, route=route)
        simulation = _WorldBoundSimulation(pending_n5=True)
        controller = _build_acq01_real_route_controller(
            case=case,
            route=route,
            simulation=simulation,
            repo_root=route.catalog_source.repo_root,
            grounding_port=grounding,
            capability_resolver=case.capability_resolver,
            context_owner=job.context_owner,
            verified_scope=job.verified_scope,
        )
        run = asyncio.run(
            controller.run(
                case.problem,
                budget_state=BudgetState(
                    limits={"run": BudgetLimit(key="run", max_usd=Decimal("5.0"))}
                ),
                max_cycles=1,
            )
        )

        receipt_data = run.acquisition_receipts[0]
        receipt = AcquisitionReceipt.model_validate(receipt_data)
        assert run.synthetic is True
        _assert_n7_has_no_grounding_result(
            receipt_data,
            cycle=run.cycles[0],
            expected_grounding_status="grounding_gap",
            expected_cycle_grounding_issue_codes=(grounding.issue_code,),
        )
        assert route.world_build.data_snapshot_ref == route.data_snapshot_ref
        assert route.world_build.record.simulation_model_ref.data_snapshot_ref == str(
            route.data_snapshot_ref.artifact_id
        )
        # Without a persisted prior context the controller must refuse this
        # transition. Exercise the independent numerical consumer below.
        assert run.terminal_status == "blocked"
        assert run.blocked_reason == "n7_acq01_prior_context_owner_binding_missing"
        assert simulation.world_refs == [
            case.before_context.world_model_record.world_model_record_id
        ]
        assert receipt.status == "completed_no_results"
        assert controller._cycle_substrate_context.content_hash == case.before_context.content_hash
        grown_context = route.context
        assert grown_context.content_hash != case.before_context.content_hash
        assert (
            grown_context.world_model_record.world_model_record_id
            == route.world_build.record.world_model_record_id
        )
        from polisyos.runtime.quality.generation_cycle import load_joint_simulation_result
        from polisyos.runtime.quality.intervention_atom_binding import (
            InterventionAtomBinding,
            intervention_atom_content_hash,
        )

        grown_atom = case.candidate.atom.model_copy(
            update={
                "world_model_record_ref": grown_context.world_model_record.world_model_record_id
            }
        )
        grown_atom_hash = intervention_atom_content_hash(grown_atom)
        grown_atom = InterventionAtomBinding.model_validate(
            grown_atom.model_copy(
                update={
                    "atom_id": f"atom_{grown_atom_hash.removeprefix('sha256:')[:16]}",
                    "content_hash": grown_atom_hash,
                }
            ).model_dump(mode="python")
        )
        grown_candidate = SimpleNamespace(
            candidate_id=case.candidate.candidate_id,
            atom=grown_atom,
            intervention_atoms=(grown_atom,),
        )
        assert grown_atom.content_hash != case.candidate.atom.content_hash
        post_n7_port = JointSimulationPort(
            repo_root=tmp_path,
            artifact_store=route.store,
            cycle_substrate_context=grown_context,
        )
        post_n7_simulation = post_n7_port(
            candidate=grown_candidate,
            problem=case.problem,
            cycle_index=run.cycles[0].cycle_index,
        )
        assert post_n7_simulation.status == "joint_simulated"
        assert post_n7_simulation.simulation_result_ref is not None
        assert post_n7_simulation.world_model_record is not None
        assert (
            post_n7_simulation.world_model_record.content_hash
            == grown_context.world_model_record.content_hash
        )
        persisted = load_joint_simulation_result(
            post_n7_simulation.simulation_result_ref,
            store=route.store,
            expected_world_model_record_content_hash=grown_context.world_model_record.content_hash,
            expected_atom_ids=(grown_atom.intervention_id,),
            expected_selected_outcomes=("employment_retention",),
        )
        assert (
            persisted.world_model_record_content_hash
            == grown_context.world_model_record.content_hash
        )

        # Losing the persisted snapshot after the owner write prevents the
        # same route reader from rebuilding a consumer context for N5.
        lost_record_port = JointSimulationPort(
            repo_root=tmp_path,
            artifact_store=route.store,
            cycle_substrate_context=case.before_context,
        )
        lost_record_controller = _build_acq01_real_route_controller(
            case=case,
            route=route,
            simulation=lost_record_port,
            repo_root=tmp_path,
            grounding_port=grounding,
            capability_resolver=case.capability_resolver,
            context_owner=job.context_owner,
            verified_scope=job.verified_scope,
        )
        route_snapshot_manifest = route.store._manifest_path_for_ref(
            route.data_snapshot_ref.artifact_id,
            route.data_snapshot_ref.manifest_profile_sha256,
        )
        saved_manifest = route_snapshot_manifest.read_bytes()
        try:
            route_snapshot_manifest.unlink()
            with pytest.raises(generation_cycle_module.GenerationCycleError) as lost_snapshot:
                lost_record_controller._rebuild_n7_acq01_route_context(
                    case.problem,
                    acquisition_receipt=receipt,
                    candidate_id=case.candidate.candidate_id,
                    candidate_content_hash=case.candidate.atom.content_hash,
                    target_world_slots=tuple(case.candidate.atom.target_world_slots),
                )
        finally:
            route_snapshot_manifest.write_bytes(saved_manifest)
        assert lost_snapshot.value.code == "n7_acq01_route_cas_ref_invalid"
        assert lost_record_port._candidate_execution_started is False


@pytest.mark.parametrize(
    "selected_store_kind",
    ["missing", "foreign_store", "unsupported_store"],
)
def test_n7_acq01_route_requires_controller_selected_store(
    tmp_path: Path,
    selected_store_kind: str,
) -> None:
    """A hashed v1 path cannot override or bypass the selected CAS capability."""

    case = _real_acq01_inputs(tmp_path, problem_id="acq_01_foreign_selected_store")
    with _real_acq01_route(
        tmp_path,
        case.problem,
        candidate_content_hash=case.candidate.atom.content_hash,
    ) as route:
        historical_hash = route.owner_artifact.content_hash
        assert route.owner_artifact.payload["acq01_route"]["capture_store_root"] == str(  # noqa: S101
            route.store.root
        )
        foreign_store = FileSystemCAS(tmp_path / "foreign-selected-store")
        selected_store = (
            None
            if selected_store_kind == "missing"
            else object()
            if selected_store_kind == "unsupported_store"
            else foreign_store
        )
        expected_error = (
            "n7_acq01_route_store_not_supplied"
            if selected_store_kind == "missing"
            else "n7_acq01_route_cas_ref_invalid"
        )
        receipt = _real_acq01_route_receipt(case=case, route=route)
        controller = _build_acq01_real_route_controller(
            case=case,
            route=route,
            simulation=_WorldBoundSimulation(),
            repo_root=tmp_path,
            artifact_store=selected_store,
        )

        with pytest.raises(
            generation_cycle_module.GenerationCycleError,
            match=expected_error,
        ):
            controller._rebuild_n7_acq01_route_context(
                case.problem,
                acquisition_receipt=receipt,
                candidate_id=case.candidate.candidate_id,
                candidate_content_hash=case.candidate.atom.content_hash,
                target_world_slots=tuple(case.candidate.atom.target_world_slots),
            )

        assert route.owner_artifact.content_hash == historical_hash  # noqa: S101


def _real_acq01_route_receipt(*, case: Any, route: Any) -> AcquisitionReceipt:
    """Persist a test-owner receipt for the direct N7 route consumer tests."""

    from polisyos.runtime.quality.acquisition_planner import run_acquisition_closed_loop

    world = case.before_context.world_model_record
    family = case.data_spec.required_data_families[0]
    world_snapshot = AcquisitionWorldSnapshot(
        world_ref=case.before_context.world_model_record_content_hash,
        world_model_record_ref=case.before_context.world_model_record_content_hash,
        known_slots=tuple(binding.slot_id for binding in world.policy_slot_map),
        dependency_index={family: (case.candidate.candidate_id,)},
        substrate_registry=case.before_context.substrate_registry.model_dump(mode="json"),
    )
    return run_acquisition_closed_loop(
        run_id=f"n7-cycle:{case.problem.design_problem_id}:0",
        acquisition_request={"driver": f"acquire_data:{family}", "cycle_index": 0},
        data_requirement_specs=(case.data_spec,),
        world_snapshot=world_snapshot,
        design_problem=case.problem,
        owner_gateway=RecordedAcquisitionOwnerGateway(
            artifacts_by_requirement={case.data_spec.requirement_id: route.owner_artifact}
        ),
        artifact_store=route.store,
    )


def _published_macro_route_receipt(*, case: Any, route: Any, grounding: Any) -> AcquisitionReceipt:
    """Persist a compiler-bound receipt for the published WDI route fixture."""

    from polisyos.runtime.quality.acquisition_planner import run_acquisition_closed_loop

    world = case.before_context.world_model_record
    family = case.data_spec.required_data_families[0]
    world_snapshot = AcquisitionWorldSnapshot(
        world_ref=case.before_context.world_model_record_content_hash,
        world_model_record_ref=case.before_context.world_model_record_content_hash,
        known_slots=tuple(binding.slot_id for binding in world.policy_slot_map),
        dependency_index={family: (case.candidate.candidate_id,)},
        substrate_registry=case.before_context.substrate_registry.model_dump(mode="json"),
    )
    return run_acquisition_closed_loop(
        run_id=f"n7-cycle:{case.problem.design_problem_id}:0",
        acquisition_request={"driver": grounding.issue_code, "cycle_index": 0},
        data_requirement_specs=(case.data_spec,),
        capability_requirement_resolutions=(
            case.compiler_report.capability_requirement_resolutions
        ),
        world_snapshot=world_snapshot,
        design_problem=case.problem,
        owner_gateway=RecordedAcquisitionOwnerGateway(
            artifacts_by_requirement={case.data_spec.requirement_id: route.owner_artifact}
        ),
        artifact_store=route.store,
        requirement_basis_binding=grounding.compiler_report_binding,
    )


def _published_macro_route_controller(
    *,
    case: Any,
    route: Any,
    job: Any,
    simulation: Any,
    repo_root: Path,
    grounding: Any,
) -> GenerationCycleController:
    """Build a route consumer bound to the exact verified test job and WDI source."""

    from polisyos.runtime.quality.substrate_registry import catalog_serving_source_scope

    with catalog_serving_source_scope(route.catalog_source):
        controller = _build_acq01_real_route_controller(
            case=case,
            route=route,
            simulation=simulation,
            repo_root=repo_root,
            grounding_port=grounding,
            capability_resolver=case.capability_resolver,
            context_owner=job.context_owner,
            verified_scope=job.verified_scope,
        )
    controller._persist_resolve_and_bind_cycle_substrate_context(
        case.before_context,
        previous_problem=case.problem,
        problem=case.problem,
    )
    return controller


def test_n7_acq01_route_consumer_rebuilds_fresh_context_for_downstream_n5(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The N7 receipt consumer rebuilds a content-bound WMR for downstream N5."""

    with _published_macro_context_case(tmp_path, monkeypatch) as (case, route, job):
        grounding = _Acq01MacroContextGrounding(case=case, route=route)
        controller = _published_macro_route_controller(
            case=case,
            route=route,
            job=job,
            simulation=_WorldBoundSimulation(),
            repo_root=tmp_path,
            grounding=grounding,
        )
        receipt = _published_macro_route_receipt(
            case=case,
            route=route,
            grounding=grounding,
        )
        after = controller._rebuild_n7_acq01_route_context(
            case.problem,
            acquisition_receipt=receipt,
            candidate_id=case.candidate.candidate_id,
            candidate_content_hash=case.candidate.atom.content_hash,
            target_world_slots=tuple(case.candidate.atom.target_world_slots),
        )

        assert after is not None
        assert after is not case.before_context
        _assert_n7_world_model_record_semantics(
            after.world_model_record,
            route.world_build.record,
        )
        assert after.content_hash != case.before_context.content_hash
        assert {
            "grounding_authority",
            "transport_authority",
            "promotion_authority",
        }.issubset(after.may_not_use_for)
        assert after.world_model_record.world_model_record_id == (
            route.world_build.record.world_model_record_id
        )


@contextmanager
def _published_macro_context_case(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    scope_in_request: bool = False,
    historical_unranked: bool = False,
) -> Iterator[tuple[Any, Any, Any]]:
    """Admit the publisher's exact read sources for the pre-write and grown world."""
    from polisyos.runtime.quality.substrate_registry import catalog_serving_source_scope

    initial_case = _real_acq01_macro_context_case(
        tmp_path / "initial-problem",
        scope_in_request=scope_in_request,
    )
    from polisyos.runtime.quality.substrate_registry import (
        build_substrate_registry_from_existing_catalogs,
        require_catalog_source_registry_binding,
    )
    from tests._helpers.catalog_source_admission import _write_substrate_catalog_fixture

    with (
        _acq01_verified_job_execution(tmp_path, initial_case.problem) as job,
        _published_worldbank_owner(
            tmp_path / "published-worldbank-owner",
            monkeypatch,
            artifact_store=job.store,
            geography="US",
            metric="gdp",
            time_start="2022",
            time_end="2022",
        ) as selected_owner,
    ):
        source = selected_owner.catalog_source
        _write_substrate_catalog_fixture(source.repo_root)
        with catalog_serving_source_scope(source):
            registry = build_substrate_registry_from_existing_catalogs(source.repo_root)
            require_catalog_source_registry_binding(source.repo_root, registry, source)
        case = _real_acq01_macro_context_case(
            tmp_path / "job-scoped-case",
            artifact_store=job.store,
            selected_registry=registry,
            scope_in_request=scope_in_request,
        )
        if scope_in_request:
            assert not any(key.startswith("n7_") for key in case.problem.runtime_hints)
        assert case.problem.model_dump(mode="json") == initial_case.problem.model_dump(mode="json")
        assert case.compiler_report.input_content_hash == (
            initial_case.compiler_report.input_content_hash
        )
        assert not {
            "n7_data_requirement_specs",
            "data_requirement_specs",
            "compiled_requirement_specs",
        }.intersection(case.problem.runtime_hints)
        assert case.compiler_report.requirement_basis.source == "governed_capability_resolution"
        assert case.compiler_report.requirement_basis.basis_grade == "recomputed"
        assert case.data_spec.required_data_families == ("wdi_nominal_gdp_annual",)
        if historical_unranked:
            case.candidate.candidate_id = "candidate_" + case.candidate.atom.content_hash[7:23]

        with _real_acq01_route(
            tmp_path,
            case.problem,
            candidate_content_hash=case.candidate.atom.content_hash,
            candidate_id=case.candidate.candidate_id,
            target_world_slots=tuple(case.candidate.atom.target_world_slots),
            requirement_ref=case.data_spec.requirement_id,
            artifact_store=job.store,
            execution_scope_binding=job.execution_scope_binding,
            selected_metric="gdp",
            selected_owner=selected_owner,
            prior_context=case.before_context,
            data_spec_override=case.data_spec,
            compiled_requirement_family="wdi_nominal_gdp_annual",
            world_model_scope={
                "region_or_jurisdiction": "US",
                "population_scope": "national_economy",
                "policy_domain": "fiscal_credit",
                "valid_time_scope": "2022",
            },
        ) as route:
            yield case, route, job


def test_acq01_macro_context_compiler_to_planner_preflight(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The actual N7 planner binds the compiler denominator before any physical N5."""

    from polisyos.runtime.quality.substrate_registry import catalog_serving_source_scope

    with (
        _published_macro_context_case(tmp_path, monkeypatch) as (case, route, job),
        catalog_serving_source_scope(route.catalog_source),
    ):
        _assert_acq01_compiler_planner_preflight(
            case=case,
            route=route,
            repo_root=route.catalog_source.repo_root,
            monkeypatch=monkeypatch,
            context_owner=job.context_owner,
            verified_scope=job.verified_scope,
        )


def test_acq01_raw_n5_without_profile_handoff_refuses_before_n7_reentry(
    tmp_path: Path,
) -> None:
    """A real raw N5 result cannot join a job-owned context without a profile handoff."""

    class _CapturingRawN5Port(JointSimulationPort):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self.observations: list[SimulationPortObservation] = []

        def __call__(self, **kwargs: Any) -> SimulationPortObservation:
            observation = super().__call__(**kwargs)
            self.observations.append(observation)
            return observation

    class _N8CallProbe:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def __call__(
            self,
            *,
            candidate: Any,
            simulation: SimulationPortObservation,
            problem: DesignProblem,
            cycle_index: int,
        ) -> ValuePortObservation:
            del simulation, problem, cycle_index
            self.calls.append(str(candidate.candidate_id))
            return ValuePortObservation(
                status="value_pending_n8",
                candidate_id=str(candidate.candidate_id),
                reason="negative control must stop before N8",
            )

    initial_case = _real_acq01_macro_context_case(tmp_path / "initial-problem")
    with _acq01_verified_job_execution(tmp_path, initial_case.problem) as job:
        case = _real_acq01_macro_context_case(
            tmp_path / "job-scoped-case",
            artifact_store=job.store,
        )
        assert case.problem.model_dump(mode="json") == initial_case.problem.model_dump(mode="json")

        n5 = _RecordingN5Controller()
        raw_n5 = _CapturingRawN5Port(
            controller=n5,
            repo_root=tmp_path,
            cycle_substrate_context=case.before_context,
            artifact_store=job.store,
        )
        n8 = _N8CallProbe()
        controller = GenerationCycleController(
            simulation_port=raw_n5,
            value_port=n8,
            repo_root=tmp_path,
            artifact_store=job.store,
            cycle_substrate_context=case.before_context,
            candidate_cycle_context_artifact_owner=job.context_owner,
            candidate_cycle_verified_nl_job_scope=job.verified_scope,
            measurement_root_execution_binding=job.execution_scope_binding,
            authority_scope="contract_testing",
        )
        context_job_ref = controller._persist_resolve_and_bind_cycle_substrate_context(
            case.before_context,
            previous_problem=case.problem,
            problem=case.problem,
        )
        assert controller._candidate_cycle_context_job_ref == context_job_ref
        assert raw_n5._candidate_simulation_handoff is None
        assert raw_n5._generic_cycle_simulation_handoff is None

        selected_job = job.context_owner.resolve_for_current_job(
            context_job_ref,
            problem=case.problem,
            repo_root=tmp_path,
            verified_nl_job_scope=job.verified_scope,
        )
        assert selected_job.job_id == job.lease.job_id == job.job_id
        assert selected_job.run_id == job.verified_scope.run_id
        assert selected_job.tenant_id == job.verified_scope.tenant_id
        assert selected_job.cell_id == job.verified_scope.cell_id
        assert selected_job.context.model_dump(mode="json") == (
            case.before_context.model_dump(mode="json")
        )

        state = {
            "selected_candidate": case.candidate,
            "problem": case.problem,
            "cycle_index": 0,
            "budget_state": BudgetState(
                limits={"run": BudgetLimit(key="run", max_usd=Decimal("5.0"))}
            ),
            "rankings": {case.candidate.candidate_id: (0.2, 0.2)},
        }
        with pytest.raises(generation_cycle_module.GenerationCycleError) as refusal:
            controller._joint_value_node_impl(state)

        assert refusal.value.code == "generation_cycle_context_job_ref_n5_handoff_missing"
        assert len(n5.requests) == 1
        assert len(raw_n5.observations) == 1
        assert n8.calls == []
        simulation = raw_n5.observations[0]
        assert simulation.status == "joint_simulated"
        assert simulation.simulation_result_ref is not None
        assert simulation.world_model_record is not None
        assert (
            simulation.world_model_record.content_hash
            == case.before_context.world_model_record_content_hash
        )
        assert simulation.candidate_simulation_context_job_ref is None
        assert simulation.generic_context_job_ref is None
        assert simulation.cycle_substrate_context_job_ref is None
        assert "n5_execution_request_provenance_not_established" in simulation.authority_blockers

        request = n5.requests[0]
        assert request.world_model_record == case.before_context.world_model_record
        assert request.world_model_record_ref == (
            case.before_context.world_model_record.world_model_record_id
        )
        assert request.selected_outcomes == ("employment_retention",)
        assert request.engine_plan[0].method_fqn == "simulation.system_dynamics.stock_flow@1.0.0"
        assert request.engine_plan[0].variable_map["global.tax_rate"] == "exogenous_inflows.0"
        assert request.engine_plan[0].variable_map["employment_retention"] == "stock:0"
        assert request.baseline_state["employment_retention"] == 1.0
        assert request.seed == 0 and request.replications == 1

        manifest = job.store.get_manifest(simulation.simulation_result_ref)
        assert manifest.kind == "polisyos.runtime.joint_simulation_result"
        persisted_n5 = generation_cycle_module.load_joint_simulation_result(
            simulation.simulation_result_ref,
            store=job.store,
            expected_world_model_record_content_hash=(
                case.before_context.world_model_record_content_hash
            ),
            expected_atom_ids=tuple(atom.intervention_id for atom in request.intervention_atoms),
        )
        assert persisted_n5.schema_version == (
            n5_horizon.JOINT_SIMULATION_HORIZON_NUMERIC_TOLERANCE_SCHEMA_VERSION
        )
        assert persisted_n5.diagnostics["requested_replications"] == 1
        assert persisted_n5.diagnostics["replication_seeds"] == [0]

        engine_input = case.problem.runtime_hints["joint_simulation_engine_plan"]
        engine_state = engine_input["system_dynamics_state"]
        engine_params = engine_input["system_dynamics_params"]
        initial_stocks = tuple(float(value) for value in engine_state["initial_stocks"])
        flow_matrix = tuple(
            tuple(float(value) for value in row) for row in engine_state["flow_matrix"]
        )
        exogenous_inflows = tuple(float(value) for value in engine_state["exogenous_inflows"])
        dt = float(engine_params["dt"])
        intervention_inflow = float(case.candidate.atom.causal_do_expr.assignments[0].value)
        baseline_transition = (
            max(
                0.0,
                initial_stocks[0]
                + dt * flow_matrix[1][0] * initial_stocks[1]
                - dt * flow_matrix[0][1] * initial_stocks[0],
            ),
            max(
                0.0,
                initial_stocks[1]
                + dt * flow_matrix[0][1] * initial_stocks[0]
                - dt * flow_matrix[1][0] * initial_stocks[1]
                + dt * exogenous_inflows[1],
            ),
        )
        intervention_transition = (
            max(
                0.0,
                initial_stocks[0]
                + dt * flow_matrix[1][0] * initial_stocks[1]
                - dt * flow_matrix[0][1] * initial_stocks[0]
                + dt * intervention_inflow,
            ),
            baseline_transition[1],
        )
        assert initial_stocks == (1.0, 0.0)
        assert flow_matrix == ((0.0, 0.1), (0.0, 0.0))
        assert exogenous_inflows == (0.0, 0.0)
        assert dt == 1.0
        assert intervention_inflow == 1.0
        assert baseline_transition == pytest.approx((0.9, 0.1), rel=1e-12, abs=1e-12)
        assert intervention_transition == pytest.approx((1.9, 0.1), rel=1e-12, abs=1e-12)
        assert {trajectory.run_level for trajectory in persisted_n5.trajectories} == {
            "individual",
            "joint",
        }
        for trajectory in persisted_n5.trajectories:
            assert trajectory.method_fqn == "simulation.system_dynamics.stock_flow@1.0.0"
            point = next(item for item in trajectory.points if item.step == 1)
            actual_stocks = tuple(float(value) for value in point.engine_state["stock_values"])
            assert actual_stocks == pytest.approx(
                intervention_transition,
                rel=1e-12,
                abs=1e-12,
            )
            assert point.outcomes["employment_retention"] == pytest.approx(
                intervention_transition[0],
                rel=1e-12,
                abs=1e-12,
            )
            assert point.effect["employment_retention"] == pytest.approx(
                intervention_transition[0] - request.baseline_state["employment_retention"],
                rel=1e-12,
                abs=1e-12,
            )


@pytest.mark.parametrize("mutation", ["before_ref", "delta_hash"])
def test_n7_acq01_reentry_rejects_tampered_receipt_world_binding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
) -> None:
    """Receipt world refs and delta hashes remain bound to the revalidated CAS route."""

    with _published_macro_context_case(tmp_path, monkeypatch) as (case, route, job):
        grounding = _Acq01MacroContextGrounding(case=case, route=route)
        controller = _published_macro_route_controller(
            case=case,
            route=route,
            job=job,
            simulation=_WorldBoundSimulation(),
            repo_root=tmp_path,
            grounding=grounding,
        )
        receipt = _published_macro_route_receipt(
            case=case,
            route=route,
            grounding=grounding,
        )
        tampered = receipt.model_copy(
            update={
                "grown_world_before_ref": (
                    "sha256:" + "f" * 64
                    if mutation == "before_ref"
                    else receipt.grown_world_before_ref
                ),
                "grown_world_delta_hash": (
                    "sha256:" + "e" * 64
                    if mutation == "delta_hash"
                    else receipt.grown_world_delta_hash
                ),
            }
        )
        controller._cycle_substrate_context = case.before_context
        with pytest.raises(
            generation_cycle_module.GenerationCycleError,
            match="n7_acq01_registry_binding_invalid",
        ):
            controller._rebuild_n7_acq01_route_context(
                case.problem,
                acquisition_receipt=tampered,
                candidate_id=case.candidate.candidate_id,
                candidate_content_hash=case.candidate.atom.content_hash,
                target_world_slots=tuple(case.candidate.atom.target_world_slots),
            )


def test_n7_acq01_reentry_rejects_registry_version_content_mismatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A version string forged over unchanged registry bytes cannot pass N7."""

    with _published_macro_context_case(tmp_path, monkeypatch) as (case, route, job):
        grounding = _Acq01MacroContextGrounding(case=case, route=route)
        controller = _published_macro_route_controller(
            case=case,
            route=route,
            job=job,
            simulation=_WorldBoundSimulation(),
            repo_root=tmp_path,
            grounding=grounding,
        )
        receipt = _published_macro_route_receipt(
            case=case,
            route=route,
            grounding=grounding,
        )
        route_payload = dict(route.owner_artifact.payload)
        route_projection = dict(route_payload["acq01_route"])
        inline_registry = dict(route_projection["registry"])
        forged_version = "substrate_version_" + "f" * 16
        inline_registry["substrate_version_id"] = forged_version
        route_projection["registry"] = inline_registry
        route_payload["acq01_route"] = route_projection
        forged_owner = route.owner_artifact.model_copy(
            update={
                "payload": route_payload,
                "content_hash": gy_content_hash(route_payload),
            }
        )
        outcomes = list(receipt.world_write_outcomes)
        outcomes[0] = outcomes[0].model_copy(
            update={
                "substrate_version_after": forged_version,
                "world_ref_after": f"s0://substrate-registry/{forged_version}",
            }
        )
        tampered = receipt.model_copy(
            update={
                "owner_artifacts": (forged_owner,),
                "world_write_outcomes": tuple(outcomes),
                "grown_world_after_ref": f"s0://substrate-registry/{forged_version}",
            }
        )
        controller._cycle_substrate_context = case.before_context
        import polisyos.runtime.quality.substrate_registry as substrate_registry_module

        original_loader = substrate_registry_module.load_substrate_registry

        def forged_loader(store: Any, ref: Any) -> Any:
            loaded = original_loader(store, ref)
            registry_ref = route_projection["registry_ref"]["artifact_id"]
            if str(ref.artifact_id) == registry_ref:
                return loaded.model_copy(update={"substrate_version_id": forged_version})
            return loaded

        monkeypatch.setattr(
            substrate_registry_module,
            "load_substrate_registry",
            forged_loader,
        )
        with pytest.raises(
            generation_cycle_module.GenerationCycleError,
            match="n7_acq01_registry_binding_invalid",
        ):
            controller._rebuild_n7_acq01_route_context(
                case.problem,
                acquisition_receipt=tampered,
                candidate_id=case.candidate.candidate_id,
                candidate_content_hash=case.candidate.atom.content_hash,
                target_world_slots=tuple(case.candidate.atom.target_world_slots),
            )


def test_n7_acq01_reentry_does_not_dispatch_gateway_source_echo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Canonical replay ignores an untrusted same-ID source echo from the gateway.

    The canonical producer/replay mismatch witness remains covered by
    ``test_n9_measurement_rechecks_source_requirement_and_problem``; this ACQ
    route falsifier proves that a gateway echo cannot carry this gate.
    """

    from polisyos.runtime.quality.data_forge_binding import (
        _fabric_measurement_envelope,
        _measurement_root_evidence_fingerprint,
        _validate_resolved_measurement_root_evidence,
        resolve_measurement_root_evidence,
    )

    with _published_macro_context_case(tmp_path, monkeypatch) as (case, route, job):
        grounding = _Acq01MacroContextGrounding(case=case, route=route)
        controller = _published_macro_route_controller(
            case=case,
            route=route,
            job=job,
            simulation=_WorldBoundSimulation(),
            repo_root=tmp_path,
            grounding=grounding,
        )
        gateway = controller._acquisition_owner_gateway
        receipt = _published_macro_route_receipt(
            case=case,
            route=route,
            grounding=grounding,
        )
        canonical_resolver = resolve_measurement_root_evidence
        invoked = False

        def altered_resolver(**kwargs: Any) -> Any:
            nonlocal invoked
            invoked = True
            evidence = canonical_resolver(**kwargs)
            source = evidence.payload.source_requirement
            altered_source = source.model_copy(
                update={
                    "scope": source.scope.model_copy(update={"geography": "ZZ"}),
                }
            )
            altered_payload = evidence.payload.model_copy(
                update={"source_requirement": altered_source}
            )
            execution_scope_binding = kwargs["execution_scope_binding"]
            altered_envelope = _fabric_measurement_envelope(
                altered_payload,
                evidence.envelope.payload_ref,
                execution_scope_binding=execution_scope_binding,
            )
            altered_fingerprint = _measurement_root_evidence_fingerprint(
                envelope=altered_envelope,
                payload=altered_payload,
                measurement_root_ref=evidence.measurement_root_ref,
                fetch_receipt_ref=evidence.fetch_receipt_ref,
                catalog_binding_ref=evidence.catalog_binding_ref,
            )
            altered = evidence.model_copy(
                update={
                    "envelope": altered_envelope,
                    "payload": altered_payload,
                    "evidence_fingerprint": altered_fingerprint,
                }
            )
            _validate_resolved_measurement_root_evidence(
                altered,
                store=kwargs["store"],
                execution_scope_binding=execution_scope_binding,
            )
            return altered

        def replay() -> Any:
            context = controller._rebuild_n7_acq01_route_context(
                case.problem,
                acquisition_receipt=receipt,
                candidate_id=case.candidate.candidate_id,
                candidate_content_hash=case.candidate.atom.content_hash,
                target_world_slots=tuple(case.candidate.atom.target_world_slots),
            )
            assert context is not None
            return context

        # A canonical replay carries additional measurement restrictions absent
        # from the raw owner context. Compare two replays of the same receipt.
        baseline = replay()
        gateway.resolve_measurement_root_evidence = altered_resolver
        rebuilt = replay()

        assert invoked is False
        assert rebuilt.content_hash == baseline.content_hash
        _assert_n7_world_model_record_semantics(
            rebuilt.world_model_record, route.world_build.record
        )
        assert set(case.before_context.may_not_use_for).issubset(rebuilt.may_not_use_for)
        assert {
            "unverified_measurement_requirement:catalog_quality_score_is_source_asserted",
            "unverified_measurement_requirement:source_agreement_not_replayed_at_candidate_consumption",
            "unverified_measurement_requirement:candidate_measurement_authority_not_established",
        }.issubset(rebuilt.may_not_use_for)


def test_n7_acq01_measurement_root_rejects_same_id_altered_source_requirement(
    tmp_path: Path,
) -> None:
    """The real MeasurementRoot producer rejects same-ID source drift."""

    from polisyos.runtime.quality.data_forge_binding import (
        FabricMeasurementRootBindingError,
        MeasurementRootProducer,
    )

    case = _real_acq01_inputs(tmp_path, problem_id="acq_01_source_requirement_drift")
    from tests._helpers.measurement_execution_binding import (
        measurement_execution_binding,
    )

    execution_scope_binding = measurement_execution_binding(tmp_path)
    with _real_acq01_route(
        tmp_path,
        case.problem,
        candidate_content_hash=case.candidate.atom.content_hash,
    ) as route:
        source_requirement = route.evidence.payload.source_requirement
        altered_source_requirement = source_requirement.model_copy(
            update={
                "scope": source_requirement.scope.model_copy(update={"geography": "ZZ"}),
            }
        )
        assert altered_source_requirement.requirement_id == source_requirement.requirement_id
        with pytest.raises(
            FabricMeasurementRootBindingError,
            match="measurement_root_source_requirement_mismatch",
        ):
            MeasurementRootProducer(
                artifact_store=route.store,
                execution_scope_binding=execution_scope_binding,
            ).produce_from_fabric_fetch(
                fetch_receipt_ref=route.evidence.payload.fetch_receipt_ref,
                catalog=route.catalog,
                providers=route.providers,
                design_problem=case.problem,
                source_requirement=altered_source_requirement,
            )


def test_n7_grounding_fails_closed_without_structural_dependency_membership() -> None:
    """A policy target slot cannot replace a missing data dependency edge."""

    from polisyos.runtime.quality.acquisition_planner import (
        _rederive_grounding_for_affected_region,
    )

    region = AcquisitionAffectedRegion(
        source_slots=("metric.test",),
        neighborhood_slots=("metric.test",),
        dependency_index={"metric.test": ("candidate_other",)},
        design_ids=("candidate_fixture_panel",),
        rederived_design_ids=("candidate_fixture_panel",),
        revalidation_stages={"candidate_fixture_panel": ("grounding",)},
        over_approximation_basis="test_dependency_membership",
    )
    rows = _rederive_grounding_for_affected_region(
        world=AcquisitionWorldSnapshot(world_ref="world://dependency-negative"),
        world_after_ref="world://dependency-negative/after",
        affected_region=region,
        owner_artifacts=(
            _fixture_owner_artifact(
                _fixture_data_requirement_spec().requirement_id,
                target_world_slots=("agents.income",),
            ),
        ),
        design_problem=_problem(problem_id="acq_01_dependency_negative"),
    )

    assert len(rows) == 1
    assert rows[0].status == "grounding_unavailable"
    assert rows[0].issue_codes == ("candidate_not_in_dependency_index",)


@pytest.mark.asyncio
async def test_n7_owner_write_without_acq01_route_context_blocks_second_n5(
    tmp_path: Path,
) -> None:
    """A generic owner write cannot re-enter N5 without a rebuilt route context."""

    case = _fixture_controller_reentry_case(tmp_path)

    run = await case.controller.run(
        case.problem,
        budget_state=BudgetState(limits={"run": BudgetLimit(key="run", max_usd=Decimal("5.0"))}),
        max_cycles=1,
    )

    assert len(run.acquisition_receipts) == 1
    cycle = run.cycles[0]
    receipt = run.acquisition_receipts[0]
    assert run.blocked_reason == "n7_reentry_current_world_context_unavailable"
    assert receipt["grown_world_after_ref"] != case.context.world_model_record_content_hash
    assert receipt["world_write_outcomes"][0]["status"] == "written"
    assert len(case.n5.requests) == 1
    assert case.n5.requests[0].world_model_record_ref == (
        case.context.world_model_record.world_model_record_id
    )
    assert cycle.simulation.status == "simulation_blocked"
    assert cycle.grounding.status == "grounding_gap"
    assert cycle.selected_candidate_content_hash == run.candidate_summaries[0].content_hash
    assert cycle.selected_candidate_content_hash == case.candidate.atom.content_hash

    # No N7 re-entry occurred, so the original N4 identity remains current.
    case.controller._restore_source_run(run)
    assert case.controller._source_expected_identities == [
        (
            run.design_problem_ref,
            case.candidate.candidate_id,
            case.candidate.atom.content_hash,
        )
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("binding_mode", "expected_error"),
    [
        pytest.param("foreign_hash", "n7_reentry_candidate_binding_mismatch", id="foreign_hash"),
        pytest.param(
            "foreign_target_slots",
            "n7_reentry_candidate_target_world_slots_mismatch",
            id="foreign_target_slots",
        ),
    ],
)
async def test_n7_reentry_rejects_semantically_foreign_owner_binding(
    tmp_path: Path,
    binding_mode: Literal["foreign_hash", "foreign_target_slots"],
    expected_error: str,
) -> None:
    """A real write with an altered occurrence must never trigger a second N5."""

    case = _fixture_controller_reentry_case(tmp_path, owner_binding_mode=binding_mode)
    run = await case.controller.run(
        case.problem,
        budget_state=BudgetState(limits={"run": BudgetLimit(key="run", max_usd=Decimal("5.0"))}),
        max_cycles=1,
    )

    assert run.terminal_status == "blocked"
    assert run.blocked_reason == expected_error
    assert len(run.acquisition_receipts) == 1
    assert run.acquisition_receipts[0]["world_write_outcomes"][0]["status"] == "written"
    assert len(case.n5.requests) == 1
    assert case.controller._cycle_substrate_context.content_hash == case.context.content_hash
    assert run.cycles[0].selected_candidate_content_hash == case.candidate.atom.content_hash


@pytest.mark.asyncio
async def test_n7_reentry_does_not_run_n5_from_registry_only_world_ref(
    tmp_path: Path,
) -> None:
    """A registry URI cannot substitute for a content-bound WMR/context."""

    from polisyos.runtime.quality.acquisition_planner import (
        grounding_coverage_requirement_gap,
    )

    problem = _problem(
        problem_id="acq_01_registry_only_reentry",
        runtime_hints={
            "joint_simulation_resource": "method_registry_estimator",
            "joint_simulation_budget_ref": "budget://acq-01/registry-only-reentry",
            "joint_simulation_horizon": {"start": 0, "end": 1, "step": 1},
        },
    )
    data_spec = _compiled_data_requirement_spec(problem, family="fixture_panel")
    assert data_spec.required_data_families == ("fixture_panel",)
    registry = _fixture_world_registry(include_candidate_l2=True)
    selected_l2_hashes = tuple(
        entry.entry_content_hash for entry in registry.entries if entry.layer is SubstrateLayer.L2
    )
    assert len(selected_l2_hashes) == 1
    world = generation_cycle_module._build_boundary_world_model_record(
        repo_root=REPO_ROOT,
        problem=problem,
        outcome="firm_survival",
        policy_slot_ids=("fixture_panel",),
        substrate_registry=registry,
        selected_registry_entry_hashes=selected_l2_hashes,
    )
    problem_ref = gy_content_hash(problem.model_dump(mode="json"))
    context = build_cycle_substrate_context(
        design_problem_ref=problem_ref,
        domain=problem.domain,
        substrate_registry=registry,
        selected_registry_entry_hashes=selected_l2_hashes,
        world_model_record=world,
        intervention_substrate=None,
        candidate_levers=(),
        transport_context=None,
        source_pack_content_hash=None,
        substrate_input_content_hash=None,
    )
    assert {
        "grounding_authority",
        "transport_authority",
        "promotion_authority",
    }.issubset(context.may_not_use_for)

    class _BoundFixtureGenerationPort:
        async def __call__(self, current: DesignProblem, *, cycle_index: int) -> Any:
            del cycle_index
            candidate = _fixture_candidate(
                current,
                world_ref=world.world_model_record_id,
            )
            return SimpleNamespace(
                status="generated",
                candidates=(candidate,),
                surrogate_rankings=(
                    SimpleNamespace(
                        candidate_id=candidate.candidate_id,
                        score=0.95,
                        voi_estimate=0.95,
                    ),
                ),
                grounding_dispositions=(),
            )

    class _CandidateBoundFixtureGrounding:
        def __call__(
            self,
            *,
            candidate: Any,
            problem: DesignProblem,
            cycle_index: int,
            generation_result: Any | None = None,
        ) -> CandidateGroundingObservation:
            del generation_result
            observation = _FixtureAcquisitionGrounding(issue_code="acquire_data:fixture_panel")(
                candidate=candidate,
                problem=problem,
                cycle_index=cycle_index,
            )
            report_ref = f"test://acq-01/{problem.design_problem_id}/grounding-report"
            requirement = grounding_coverage_requirement_gap(
                candidate_id=str(candidate.candidate_id),
                candidate_content_hash=generation_cycle_module._candidate_content_hash(candidate),
                design_problem_ref=gy_content_hash(problem.model_dump(mode="json")),
                issue_codes=observation.issue_codes,
                evidence_refs=observation.evidence_refs,
                authority_level=problem.authority_profile.requested_authority_level,
                grounding_report_ref=report_ref,
            )
            return observation.model_copy(
                update={"report_ref": report_ref, "acquisition_requirement": requirement}
            )

    n5 = _RecordingN5Controller()
    simulation_port = JointSimulationPort(
        controller=n5,
        repo_root=tmp_path,
        cycle_substrate_context=context,
        artifact_store=FileSystemCAS(tmp_path / "n5-result-store"),
    )
    controller = GenerationCycleController(
        generation_port=_BoundFixtureGenerationPort(),
        grounding_port=_CandidateBoundFixtureGrounding(),
        simulation_port=simulation_port,
        value_port=_PendingFixtureValue(),
        acquisition_owner_gateway=RecordedAcquisitionOwnerGateway(
            artifacts_by_requirement={
                data_spec.requirement_id: _fixture_owner_artifact(
                    data_spec.requirement_id,
                    candidate_content_hash=_fixture_candidate(
                        problem,
                        world_ref=world.world_model_record_id,
                    ).atom.content_hash,
                )
            }
        ),
        repo_root=tmp_path,
        cycle_substrate_context=context,
        measurement_root_execution_binding=_contract_testing_measurement_root_binding(tmp_path),
        authority_scope="contract_testing",
    )

    run = await controller.run(
        problem,
        budget_state=BudgetState(limits={"run": BudgetLimit(key="run", max_usd=Decimal("5.0"))}),
        min_cycles=1,
        max_cycles=1,
    )

    cycle = run.cycles[0]
    receipt = cycle.acquisition_receipt
    assert receipt is not None
    _assert_n7_has_no_grounding_result(
        receipt,
        cycle=cycle,
        expected_grounding_status="grounding_gap",
        expected_cycle_grounding_issue_codes=("acquire_data:fixture_panel",),
    )
    selected_gap = cycle.grounding.acquisition_requirement
    assert selected_gap is not None
    receipt_specs = tuple(
        DataRequirementSpec.model_validate(spec) for spec in receipt["compiled_requirement_specs"]
    )
    assert receipt_specs == (data_spec,)
    routed_records = receipt["planner_report"]["acquisition_records"]
    assert len(routed_records) == 1
    routed_record = routed_records[0]
    assert routed_record["requirement_family"] == "data_requirement"
    assert routed_record["compiled_requirement_ref"] == data_spec.requirement_id
    assert selected_gap.requirement_gap_id in routed_record["scenario_requirement_refs"]
    assert data_spec.requirement_id in routed_record["scenario_requirement_refs"]
    assert "fixture_panel" in routed_record["scenario_requirement_refs"]
    candidate_binding = selected_gap.metadata["candidate_binding"]
    assert candidate_binding["candidate_id"] == cycle.selected_candidate_ref
    assert candidate_binding["candidate_content_hash"] == cycle.selected_candidate_content_hash
    assert candidate_binding["design_problem_ref"] == cycle.design_problem_ref
    grown_world_ref = receipt["grown_world_after_ref"]
    assert grown_world_ref.startswith("s0://substrate-registry/")
    assert grown_world_ref != context.world_model_record_content_hash
    assert grown_world_ref != context.world_model_record.world_model_record_id
    # The initial N5 request uses the selected before-context WMR. Its current
    # engine-plan limitation is independent of the post-acquisition refusal.
    assert len(n5.requests) == 1
    assert n5.requests[0].world_model_record_ref == context.world_model_record.world_model_record_id
    assert n5.requests[0].world_model_record.content_hash == context.world_model_record.content_hash
    assert cycle.simulation.status == "simulation_blocked"
    assert "method_registry_fqn_missing" in cycle.simulation.authority_blockers
    # A blocked initial N5 call may still persist a result receipt. The
    # registry-only reentry below is the no-side-effect case: it must be
    # rejected before another N5 request or result is produced.

    registry_only_candidate = _fixture_candidate(
        problem,
        world_ref=grown_world_ref,
        candidate_id=str(cycle.selected_candidate_ref),
    )
    reentry_observation = simulation_port(
        candidate=registry_only_candidate,
        problem=problem,
        cycle_index=cycle.cycle_index,
    )
    assert reentry_observation.status == "simulation_blocked"
    assert reentry_observation.authority_blockers == ("world_identity_unresolved",)
    assert reentry_observation.diagnostics["reason"] == "world_identity_unresolved"
    assert reentry_observation.simulation_ref is None
    assert len(n5.requests) == 1


@pytest.mark.asyncio
async def test_n7_acq01_reentry_rejects_self_labeled_grounding_mapping(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mapping that labels itself canonical cannot substitute for the owner DTO."""

    case = _fixture_controller_reentry_case(tmp_path)
    invoked: list[bool] = []
    malformed_present_result = {
        "type": "AcquisitionGroundingRederivation",
        "design_id": case.candidate.candidate_id,
        "source_slots": (),
        "status": "grounding_unavailable",
        "grounding_score": 0.0,
        "report_ref": None,
        "evidence_refs": (),
        "issue_codes": (),
    }

    def return_self_labeled_mapping(*args: Any, **kwargs: Any) -> object:
        invoked.append(True)
        return malformed_present_result

    monkeypatch.setattr(
        generation_cycle_module,
        "_n7_rederived_grounding_for_candidate",
        return_self_labeled_mapping,
    )
    run = await case.controller.run(
        case.problem,
        budget_state=BudgetState(limits={"run": BudgetLimit(key="run", max_usd=Decimal("5.0"))}),
        max_cycles=1,
    )

    assert run.blocked_reason == "n7_receipt_invalid"
    assert len(run.acquisition_receipts) == 1
    assert invoked == [True]
    # The valid receipt reaches the controller gate after initial N5; the
    # self-label cannot trigger a second simulation or cycle re-entry.
    assert len(case.n5.requests) == 1


def test_n7_core_json_readers_preserve_base_store_refusal_boundary(
    tmp_path: Path,
) -> None:
    """Real CoreJSON readers work; base-only stores refuse before reading."""

    from polisyos.common.canonical_profile import CanonicalProfileRefusalError
    from polisyos.core.artifacts.backends.caching_store import CachingArtifactStore
    from polisyos.runtime.quality.data_forge_binding import (
        FabricMeasurementRootBindingError,
        MeasurementRootBindingError,
        resolve_fabric_measurement_root,
        resolve_measurement_root_evidence,
        verify_recorded_panel_method_input,
    )

    case = _real_acq01_inputs(tmp_path, problem_id="acq_01_core_json_store_boundary")
    with _real_acq01_route(
        tmp_path,
        case.problem,
        candidate_content_hash=case.candidate.atom.content_hash,
    ) as route:
        reader_store = CachingArtifactStore(
            remote=route.store,
            local=FileSystemCAS(tmp_path / "core-json-reader-cache"),
            write_through=True,
        )
        real_evidence = resolve_measurement_root_evidence(
            store=reader_store,
            measurement_root=route.measurement_root,
            catalog=route.catalog,
            providers=route.providers,
            execution_scope_binding=route.execution_scope_binding,
        )
        assert real_evidence == route.evidence

        base_only = _BaseOnlyArtifactStore(reader_store)
        with pytest.raises(FabricMeasurementRootBindingError) as evidence_refusal:
            resolve_measurement_root_evidence(
                store=base_only,
                measurement_root=route.measurement_root,
                catalog=route.catalog,
                providers=route.providers,
                execution_scope_binding=route.execution_scope_binding,
            )
        assert evidence_refusal.value.code == "measurement_root_custody_unresolved"
        assert base_only.read_calls == 0

        selected_profile = route.measurement_root.payload_manifest_profile_sha256
        assert selected_profile is not None
        with pytest.raises(CanonicalProfileRefusalError) as resolver_refusal:
            resolve_fabric_measurement_root(
                store=base_only,
                source_artifact_id=route.measurement_root.payload_ref,
                manifest_profile_sha256=selected_profile,
                catalog=route.catalog,
                providers=route.providers,
                execution_scope_binding=route.execution_scope_binding,
            )
        assert resolver_refusal.value.code == "canon_profile_raw_manifest_unavailable"
        assert base_only.read_calls == 0

        recorded_binding_ref = CASArtifactRef(
            artifact_id=route.evidence.measurement_root_ref.artifact_id,
            kind="runtime.recorded_panel_method_binding",
            media_type="application/json",
        )
        with pytest.raises(MeasurementRootBindingError) as recorded_refusal:
            verify_recorded_panel_method_input(
                store=base_only,
                binding_receipt_ref=recorded_binding_ref,
            )
        assert str(recorded_refusal.value) == "recorded_binding_unreadable"
        assert base_only.read_calls == 0


def test_acq01_fixture_reuses_selected_store_and_prior_owner_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fixture preserves selected inputs without claiming N7 reentry."""
    from polisyos.core.artifacts.store import FileSystemCAS
    from tests._helpers.measurement_execution_binding import measurement_execution_binding

    problem = _problem(problem_id="acq01_selected_owner_fixture")
    store = FileSystemCAS(tmp_path / "selected-cas")
    prior = _real_acq01_before_context(tmp_path, problem, artifact_store=store)
    candidate = _fixture_candidate(
        problem,
        world_ref=prior.world_model_record.world_model_record_id,
        target_world_slots=("agents.income",),
        candidate_id="candidate_metric_test",
    )
    binding = measurement_execution_binding(tmp_path)
    with _real_acq01_route(
        tmp_path,
        problem,
        candidate_content_hash=candidate.atom.content_hash,
        artifact_store=store,
        execution_scope_binding=binding,
        prior_context=prior,
        selected_metric="gdp",
    ) as route:
        assert route.store is store
        assert route.execution_scope_binding is binding
        payload = route.owner_artifact.payload["acq01_route"]
        assert payload["build_inputs"]["required_substrate_families"] == ["gdp"]
        assert payload["build_inputs"]["policy_slot_ids"] == [
            row.slot_id for row in prior.world_model_record.policy_slot_map
        ]
        for field in (
            "region_or_jurisdiction",
            "population_scope",
            "policy_domain",
            "valid_time_scope",
            "tx_time_scope",
            "resolution",
            "branch_mode",
        ):
            assert getattr(route.world_build.record, field) == getattr(
                prior.world_model_record, field
            )
        assert route.world_build.record.policy_slot_map == prior.world_model_record.policy_slot_map
        assert store.get_bytes(route.data_snapshot_ref)
        assert store.get_bytes(route.registry_ref)

    with (
        pytest.raises(ValueError, match="acq01_fixture_selected_metric_mismatch"),
        _real_acq01_route(
            tmp_path / "wrong",
            problem,
            candidate_content_hash=candidate.atom.content_hash,
            selected_metric="not-the-catalog-metric",
        ),
    ):
        raise AssertionError("the mismatched selected metric must refuse before fetch")

    foreign_problem = _problem(problem_id="acq01_foreign_problem")
    with (
        pytest.raises(ValueError, match="acq01_fixture_prior_context_problem_mismatch"),
        _real_acq01_route(
            tmp_path / "foreign",
            foreign_problem,
            candidate_content_hash=candidate.atom.content_hash,
            artifact_store=store,
            prior_context=prior,
            selected_metric="gdp",
        ),
    ):
        raise AssertionError("the foreign problem must refuse before fetch")

    # Build a real alternate registry with the same slot IDs and a different
    # binding. The producer mutation changes the actual selected bundle, not
    # the prior-world declaration; the full-slot comparison must refuse.
    from polisyos.core.registry import build_registry_bundle
    from polisyos.ir.kernel import (
        DEFAULT_CONSTRAINT_REGISTRY,
        DEFAULT_MECHANISM_REGISTRY,
        DEFAULT_MERGE_RULE_REGISTRY,
        DEFAULT_METRIC_REGISTRY,
        DEFAULT_SELECTOR_FIELD_REGISTRY,
        DEFAULT_SLOT_REGISTRY,
        DEFAULT_UNITS_REGISTRY,
        SlotKind,
    )
    from polisyos.runtime.quality import world_model_record as world_owner

    slots = dict(DEFAULT_SLOT_REGISTRY.slots)
    original_slot = slots["agents.income"]
    other_kind = SlotKind.FLOW if original_slot.kind != SlotKind.FLOW else SlotKind.STOCK
    slots["agents.income"] = original_slot.model_copy(update={"kind": other_kind})
    altered_registry = DEFAULT_SLOT_REGISTRY.model_copy(update={"slots": slots})
    alternate = build_registry_bundle(
        store,
        slot_registry=altered_registry,
        merge_registry=DEFAULT_MERGE_RULE_REGISTRY,
        mechanism_registry=DEFAULT_MECHANISM_REGISTRY,
        constraint_registry=DEFAULT_CONSTRAINT_REGISTRY,
        selector_field_registry=DEFAULT_SELECTOR_FIELD_REGISTRY,
        metric_registry=DEFAULT_METRIC_REGISTRY,
        units_registry=DEFAULT_UNITS_REGISTRY,
    )
    real_world_build = world_owner.build_world_model_record

    def build_with_wrong_slots(*args: Any, **kwargs: Any) -> Any:
        kwargs["model_spec"] = kwargs["model_spec"].model_copy(
            update={"registry_bundle_ref": str(alternate.bundle_ref.artifact_id)}
        )
        kwargs["registry_bundle_artifact_ref"] = alternate.bundle_ref
        built = real_world_build(*args, **kwargs)
        assert [row.slot_id for row in built.record.policy_slot_map] == [
            row.slot_id for row in prior.world_model_record.policy_slot_map
        ]
        assert built.record.policy_slot_map != prior.world_model_record.policy_slot_map
        return built

    with monkeypatch.context() as local:
        local.setattr(world_owner, "build_world_model_record", build_with_wrong_slots)
        with (
            pytest.raises(ValueError, match="acq01_fixture_prior_slot_binding_mismatch"),
            _real_acq01_route(
                tmp_path / "wrong-slots",
                problem,
                candidate_content_hash=candidate.atom.content_hash,
                artifact_store=store,
                execution_scope_binding=binding,
                prior_context=prior,
                selected_metric="gdp",
            ),
        ):
            raise AssertionError("the changed same-ID slot binding must refuse")
