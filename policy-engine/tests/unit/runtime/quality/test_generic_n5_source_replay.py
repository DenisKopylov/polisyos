"""Exercise generic N5 source replay under an issued current worker scope."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal, cast

import pytest

from polisyos.core.artifacts import ArtifactRef, ArtifactStore, load_core_json_artifact
from polisyos.runtime.quality.cycle_substrate import (
    CycleSubstrateContextArtifactOwner,
    VerifiedNLJobScope,
)
from polisyos.runtime.quality.design_generation import ShadowGeneratedCandidate
from polisyos.runtime.quality.design_problem import DesignProblem
from polisyos.runtime.quality.generation_cycle import (
    GenerationCycleController,
    JointSimulationPort,
)
from polisyos.runtime.quality.generation_source import GenerationSourceRepository
from polisyos.runtime.quality.generic_simulation_admission import (
    GenericCycleN5RequestProfileV1,
    GenericCycleSimulationAdmissionOwner,
    GenericCycleSimulationContextHandoffV1,
    GenericCycleSimulationN5InputV1,
    GenericCycleSimulationProfileV1,
)

_REPO_ROOT = Path(__file__).resolve().parents[4]
_ZERO_HASH = "sha256:" + "0" * 64
_SOURCE_MISSING_CANDIDATE = "generic_cycle_simulation_n4_candidate_not_in_source"


@dataclass(frozen=True, slots=True)
class _LiveGenericN5Case:
    """One complete owner profile and source attached to a real worker lease."""

    store: ArtifactStore
    problem: DesignProblem
    owner: GenericCycleSimulationAdmissionOwner
    context_owner: CycleSubstrateContextArtifactOwner
    verified_scope: VerifiedNLJobScope
    handoff: GenericCycleSimulationContextHandoffV1
    source_ref: ArtifactRef
    source_run_id: str
    input_ref: ArtifactRef
    input_record: GenericCycleSimulationN5InputV1
    candidate: ShadowGeneratedCandidate
    currentness: Callable[[], bool]


def _profile_with_v1_n5_request(
    profile: GenericCycleSimulationProfileV1,
) -> GenericCycleSimulationProfileV1:
    """Retain a real fixture profile while selecting its non-materializing N5 contract."""
    from polisyos.pdc import gy_content_hash

    prior = profile.n5
    n5 = GenericCycleN5RequestProfileV1(
        budget_ref=prior.budget_ref,
        horizon=prior.horizon,
        baseline_state=dict(prior.baseline_state),
        comparator_refs=tuple(prior.comparator_refs),
        seed=prior.seed,
        replications=prior.replications,
    )
    fields = profile.model_dump(mode="python", exclude={"content_hash"})
    fields["profile_id"] = f"{profile.profile_id}-scoped-replay"
    fields["n5"] = n5
    draft = GenericCycleSimulationProfileV1.model_construct(**fields, content_hash=_ZERO_HASH)
    payload = draft.model_dump(mode="json", exclude={"content_hash"})
    return GenericCycleSimulationProfileV1.model_validate(
        {**payload, "content_hash": gy_content_hash(payload)}
    )


@contextmanager
def _live_generic_n5_case(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[_LiveGenericN5Case]:
    """Build profile, handoff, and N4 source under a real simulate-only worker lease."""
    from polisyos.runtime.quality import design_generation as n4
    from polisyos.runtime.quality.cycle_substrate import cycle_job_design_problem_ref
    from polisyos.runtime.quality.generic_simulation_admission import (
        GenericCycleSimulationN5InputV1,
    )
    from tests.unit.remediation.test_acq_01 import _acq01_verified_job_execution
    from tests.unit.runtime.http import test_control_service_di as control_service_di
    from tests.unit.runtime.quality.test_generic_n5_v3_binding import (
        _prepare_generic_facade_owner_case,
    )

    prepared = asyncio.run(
        _prepare_generic_facade_owner_case(tmp_path / "complete-profile", monkeypatch)
    )
    problem = prepared["problem"]
    profile = _profile_with_v1_n5_request(prepared["handoff"].profile)
    store = cast("ArtifactStore", prepared["store"])
    candidate = prepared["candidate"]
    fixture_tenant_id = str(prepared["tenant_id"])
    fixture_cell_id = str(prepared["cell_id"])
    if type(problem) is not DesignProblem or type(candidate) is not ShadowGeneratedCandidate:
        raise AssertionError("generic_n5_complete_fixture_untyped")

    original_fixture_claims = control_service_di._fixture_claims
    monkeypatch.setattr(
        control_service_di,
        "_fixture_claims",
        lambda: original_fixture_claims(
            tenant_id=fixture_tenant_id,
            cell_id=fixture_cell_id,
        ),
    )
    with _acq01_verified_job_execution(tmp_path / "live-worker", problem) as job:
        scope = job.verified_scope
        if type(scope) is not VerifiedNLJobScope or not (
            scope._was_issued_by_verified_nl_execution_owner
        ):
            raise AssertionError("generic_n5_live_worker_scope_not_issued")
        owner = GenericCycleSimulationAdmissionOwner(profiles=(profile,), store=store)
        context_owner = CycleSubstrateContextArtifactOwner(
            store=store,
            control_store=job.service._control_store,
        )
        offer = owner.admit_context(
            generic_simulation_profile_id=profile.profile_id,
            problem=problem,
            job_id=scope.job_id,
            run_id=scope.run_id,
            tenant_id=scope.tenant_id,
            cell_id=scope.cell_id,
            verified_nl_job_scope=scope,
        )
        handoff = owner.persist_handoff(
            offer=offer,
            problem=problem,
            job_id=scope.job_id,
            run_id=scope.run_id,
            tenant_id=scope.tenant_id,
            cell_id=scope.cell_id,
            verified_nl_job_scope=scope,
            context_owner=context_owner,
            repo_root=_REPO_ROOT,
        )

        def currentness() -> bool:
            try:
                resolved = owner.resolve_handoff(
                    handoff=handoff,
                    problem=problem,
                    verified_nl_job_scope=scope,
                    context_owner=context_owner,
                    repo_root=_REPO_ROOT,
                )
            except (OSError, RuntimeError, TypeError, ValueError):
                return False
            return resolved == handoff

        if not currentness():
            raise AssertionError("generic_n5_live_handoff_not_current")

        source_run_id = f"{scope.run_id}-n4-source"
        unavailable = n4.GenerationUnderAResult(
            status="generation_unavailable",
            design_problem_ref=cycle_job_design_problem_ref(problem),
            model_id="synthetic-generic-n5-source",
            preflight=n4.ModelProfilePreflight(
                status="gateway_unavailable",
                model_id="synthetic-generic-n5-source",
            ),
            diversity_report=n4.GenerationDiversityReport(
                min_required=1,
                candidate_count=0,
                unique_diversity_key_count=0,
            ),
        )
        organ = replace(
            unavailable.as_organ_run(),
            cycle_substrate_context=handoff.context,
        )
        source_ref = GenerationSourceRepository(store).persist_ref(
            run_id=source_run_id,
            cycle_index=0,
            problem=problem,
            organ=organ,
            execution_scope="contract_testing",
            job_id=scope.job_id,
            expected_run_id=scope.run_id,
            tenant_id=scope.tenant_id,
            cell_id=scope.cell_id,
            context_job_ref=handoff.context_job_ref,
            profile_ref=handoff.profile_ref,
        )
        input_ref = owner.persist_n5_input(
            handoff=handoff,
            source_ref=source_ref,
            source_run_id=source_run_id,
            child_profile_family_ref=None,
            child_profile_set_ref=None,
            problem=problem,
            cycle_index=0,
            candidate_id=candidate.candidate_id,
            candidate_atom_hash=candidate.atom.content_hash,
            outcome_variable=problem.outcome_of_interest.target_variable,
        )
        input_record = GenericCycleSimulationN5InputV1.model_validate(
            load_core_json_artifact(store, input_ref)
        )
        yield _LiveGenericN5Case(
            store=store,
            problem=problem,
            owner=owner,
            context_owner=context_owner,
            verified_scope=scope,
            handoff=handoff,
            source_ref=source_ref,
            source_run_id=source_run_id,
            input_ref=input_ref,
            input_record=input_record,
            candidate=candidate,
            currentness=currentness,
        )


def assert_generic_n5_consumers_replay_scoped_source_before_using_candidate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    call_site: Literal["request_builder", "controller"],
    tenant_id: str,
    cell_id: str,
    expected_reason: str,
) -> None:
    """Assert real currentness and source replay for the legacy six-case matrix.

    A matching tenant/cell request reaches the persisted N4 source and refuses
    the candidate because the source contains no such candidate. A changed
    tenant or cell is refused by the live N5 owner binding before source access;
    the lower-level source owner separately enforces manifest scope on reads.
    """
    if call_site not in {"request_builder", "controller"}:
        raise ValueError("generic_n5_replay_call_site_invalid")
    matching_scope = tenant_id == "tenant-scoped" and cell_id == "generic-n5-cell"
    legacy_reason = (
        _SOURCE_MISSING_CANDIDATE if matching_scope else "generation_source_owner_profile_mismatch"
    )
    if expected_reason != legacy_reason:
        raise AssertionError("generic_n5_replay_matrix_expectation_changed")

    with _live_generic_n5_case(tmp_path, monkeypatch) as case:
        port_handoff = case.handoff
        if not matching_scope:
            port_handoff = case.handoff.model_copy(
                update={
                    "tenant_id": case.verified_scope.tenant_id + "-foreign"
                    if tenant_id != "tenant-scoped"
                    else case.verified_scope.tenant_id,
                    "cell_id": case.verified_scope.cell_id + "-foreign"
                    if cell_id != "generic-n5-cell"
                    else case.verified_scope.cell_id,
                }
            )

            # Verify the original source-owner rejection independently. The
            # current worker checks reject this handoff even before this read.
            with pytest.raises(ValueError, match=expected_reason):
                GenerationSourceRepository(case.store).load(
                    case.source_ref,
                    run_id=case.source_run_id,
                    expected_run_id=case.verified_scope.run_id,
                    expected_job_id=case.verified_scope.job_id,
                    expected_tenant_id=port_handoff.tenant_id,
                    expected_cell_id=port_handoff.cell_id,
                    context_job_ref=case.handoff.context_job_ref,
                    profile_ref=case.handoff.profile_ref,
                )

        loads: list[tuple[str | None, str | None]] = []
        original_load = GenerationSourceRepository.load

        def recording_load(
            repository: GenerationSourceRepository,
            ref: ArtifactRef | str,
            *,
            run_id: str,
            expected_run_id: str | None = None,
            expected_job_id: str | None = None,
            expected_tenant_id: str | None = None,
            expected_cell_id: str | None = None,
            context_job_ref: ArtifactRef | None = None,
            profile_ref: ArtifactRef | None = None,
            n4_child_profile_family_ref: ArtifactRef | None = None,
        ) -> object:
            loads.append((expected_tenant_id, expected_cell_id))
            return original_load(
                repository,
                ref,
                run_id=run_id,
                expected_run_id=expected_run_id,
                expected_job_id=expected_job_id,
                expected_tenant_id=expected_tenant_id,
                expected_cell_id=expected_cell_id,
                context_job_ref=context_job_ref,
                profile_ref=profile_ref,
                n4_child_profile_family_ref=n4_child_profile_family_ref,
            )

        monkeypatch.setattr(GenerationSourceRepository, "load", recording_load)
        port = JointSimulationPort(
            repo_root=_REPO_ROOT,
            cycle_substrate_context=case.handoff.context,
            artifact_store=case.store,
            generic_cycle_simulation_admission_owner=case.owner,
            generic_cycle_simulation_handoff=port_handoff,
        )

        if call_site == "request_builder":
            if matching_scope:
                with pytest.raises(ValueError, match=_SOURCE_MISSING_CANDIDATE):
                    port._build_generic_cycle_simulation_request(
                        candidate=case.candidate,
                        problem=case.problem,
                        input_record=case.input_record,
                        input_ref=case.input_ref,
                        currentness_resolver=case.currentness,
                    )
                assert len(loads) == 1
                assert loads[0] == (
                    case.verified_scope.tenant_id,
                    case.verified_scope.cell_id,
                )
            else:
                with pytest.raises(
                    ValueError,
                    match="generic_cycle_simulation_n5_job_binding_mismatch",
                ):
                    port._build_generic_cycle_simulation_request(
                        candidate=case.candidate,
                        problem=case.problem,
                        input_record=case.input_record,
                        input_ref=case.input_ref,
                        currentness_resolver=case.currentness,
                    )
                assert loads == []
            return

        controller = GenerationCycleController(
            repo_root=_REPO_ROOT,
            artifact_store=case.store,
            authority_scope="contract_testing",
            cycle_substrate_context=case.handoff.context,
            simulation_port=port,
            candidate_cycle_context_artifact_owner=case.context_owner,
            candidate_cycle_verified_nl_job_scope=case.verified_scope,
            generic_cycle_simulation_admission_owner=case.owner,
            generic_cycle_simulation_handoff=port_handoff,
            generic_cycle_simulation_currentness_resolver=case.currentness,
        )
        controller._begin_source_run(case.source_run_id)
        controller._generic_n4_source_refs_by_cycle[0] = case.source_ref
        controller._generic_cycle_simulation_current_problem = case.problem
        observation = controller._run_generic_cycle_simulation_n5(
            candidate=case.candidate,
            problem=case.problem,
            cycle_index=0,
        )
        assert observation.status == "simulation_blocked"
        assert observation.authority_blockers == (
            "generic_cycle_simulation_n5_refused"
            if matching_scope
            else "generic_cycle_simulation_verified_worker_scope_not_established",
        )
        if matching_scope:
            assert _SOURCE_MISSING_CANDIDATE in str(observation.diagnostics.get("detail"))
            assert len(loads) == 1
            assert loads[0] == (
                case.verified_scope.tenant_id,
                case.verified_scope.cell_id,
            )
        else:
            assert "generic_cycle_simulation_verified_worker_scope_not_established" in str(
                observation.diagnostics.get("detail")
            )
            assert loads == []
