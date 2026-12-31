"""Compose the real test-owned WDI execution port for served experiments."""

from __future__ import annotations

import hashlib
import os
import tempfile
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import perf_counter, process_time, sleep
from traceback import TracebackException
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    import pytest

    from polisyos.core.artifacts import ArtifactRef
    from polisyos.data_forge.domains.catalog.knowledge.acquisition_authority import (
        CanonicalAcquisitionAuthority,
    )
    from polisyos.runtime.http.services.acquisition_action_service import (
        AcquisitionActionService,
        CandidateExperimentCurrentActionProjection,
        CandidateExperimentRouteMutationRequest,
    )
    from polisyos.runtime.http.services.acquisition_surface_execution import (
        WorldBankWDIAcquisitionExecutionPort,
    )
    from polisyos.runtime.http.services.control.run_lifecycle import (
        ControlPlaneService,
        VerifiedAcquisitionActionOutcome,
    )
    from polisyos.runtime.http.services.control_plane_store import (
        AcquisitionActionHeadRecord,
        ControlJobRecord,
    )
    from polisyos.runtime.http.services.control_registry_providers import (
        ControlRegistryProviders,
    )
    from polisyos.runtime.quality.acquisition_evaluation import CandidateExperimentTerminalHistory
    from polisyos.runtime.quality.acquisition_route_loop import (
        VerifiedCandidateExperimentOrigin,
    )
    from polisyos.runtime.quality.acquisition_timing import CandidateAcquisitionTimeLimits
    from polisyos.runtime.quality.acquisition_world_growth import (
        AcquisitionCandidateSourceRoute,
        AcquisitionWorldGrowthBridge,
        AcquisitionWorldGrowthConfig,
    )
    from polisyos.runtime.quality.epoch_deployment import EpochDeployment
    from polisyos.scientist.orchestration.engine import BudgetMiddleware
    from tests._helpers.lane01_wdi_profiles import CandidateWDIProfile


def _run_current_action_with_profile_best_effort(
    operation: Callable[[], object],
    *,
    profile_path: Path | None,
) -> object:
    """Profile one test-owned call without changing its return or exception."""
    if profile_path is None:
        return operation()

    import cProfile
    import io
    import json
    import pstats
    import sys

    def write_status(payload: dict[str, object]) -> None:
        try:
            profile_path.mkdir(parents=True, exist_ok=True)
            (profile_path / "status.json").write_text(
                json.dumps(payload, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
        except Exception:
            # Diagnostics must not replace the exercised operation's outcome.
            return

    if sys.getprofile() is not None:
        write_status(
            {
                "status": "SKIP",
                "reason": "existing_profiler_active",
                "profile_output": None,
                "top25_output": None,
            }
        )
        return operation()

    profiler = cProfile.Profile()

    def write_profile(*, outcome: str, exception_type: str | None = None) -> None:
        try:
            profile_path.mkdir(parents=True, exist_ok=True)
            profile_file = profile_path / "current-action.pstats"
            top25_file = profile_path / "current-action-top25.txt"
            profiler.dump_stats(str(profile_file))
            output = io.StringIO()
            stats = pstats.Stats(profiler, stream=output)
            stats.strip_dirs().sort_stats(pstats.SortKey.CUMULATIVE).print_stats(25)
            top25_file.write_text(output.getvalue(), encoding="utf-8")
            write_status(
                {
                    "status": "PROFILED",
                    "outcome": outcome,
                    "exception_type": exception_type,
                    "total_calls": stats.total_calls,
                    "primitive_calls": stats.prim_calls,
                    "profile_output": profile_file.name,
                    "top25_output": top25_file.name,
                }
            )
        except Exception as exc:
            write_status(
                {
                    "status": "ERROR",
                    "reason": "diagnostic_write_failed",
                    "exception_type": type(exc).__name__,
                }
            )

    profiler.enable()
    profiler_disabled = False
    try:
        try:
            result = operation()
        finally:
            profiler.disable()
            profiler_disabled = True
    except BaseException as exc:
        if profiler_disabled:
            write_profile(outcome="raised", exception_type=type(exc).__name__)
        raise
    else:
        write_profile(outcome="returned")
        return result


@dataclass(frozen=True)
class CandidateExperimentServedExecutionOwner:
    """Actual fixture-owned execution owners and controlled WDI calls."""

    bridge: AcquisitionWorldGrowthBridge
    port: WorldBankWDIAcquisitionExecutionPort
    selection: AcquisitionCandidateSourceRoute
    transport_calls: list[tuple[str, str, dict[str, str]]]
    execution_calls: list[CandidateExperimentExecutionCall]


@dataclass(frozen=True)
class CandidateExperimentExecutionCall:
    """Test-only timing and exception evidence for one real port call."""

    action_phase_ref: str
    origin_head_ref: str | None
    origin_head_phase: str | None
    elapsed_wall_seconds: float
    elapsed_cpu_seconds: float
    stage_calls: tuple[CandidateExperimentExecutionStageCall, ...]
    exception_chain: str | None


@dataclass(frozen=True)
class CandidateExperimentExecutionStageCall:
    """Elapsed time for one named call inside the real execution method."""

    stage: str
    elapsed_wall_seconds: float
    elapsed_cpu_seconds: float
    raised_type: str | None


CandidateExperimentTerminalVerificationStage = Literal[
    "terminal_persist",
    "owner_full_revalidation",
    "evaluation_owner_revalidation",
    "reentry_action_context",
    "candidate_source_selection",
    "phase_chain_replay",
    "verified_prior_history_replay",
    "reentry_history_replay",
    "terminal_frontier_cas",
    "terminal_history_replay",
    "control_store_advance",
    "control_store_head_read_before_insert",
    "control_store_head_readback",
    "control_store_insert",
]

_CANDIDATE_TERMINAL_VERIFICATION_STAGES: tuple[
    CandidateExperimentTerminalVerificationStage, ...
] = (
    "terminal_persist",
    "owner_full_revalidation",
    "evaluation_owner_revalidation",
    "reentry_action_context",
    "candidate_source_selection",
    "phase_chain_replay",
    "verified_prior_history_replay",
    "reentry_history_replay",
    "terminal_frontier_cas",
    "terminal_history_replay",
    "control_store_advance",
    "control_store_head_read_before_insert",
    "control_store_head_readback",
    "control_store_insert",
)


@dataclass
class CandidateExperimentTerminalVerificationStageTotals:
    """Bounded primitive timings for one named terminal-verification stage."""

    calls: int = 0
    failures: int = 0
    elapsed_wall_seconds: float = 0.0
    elapsed_cpu_seconds: float = 0.0
    max_wall_seconds: float = 0.0


@dataclass
class CandidateExperimentTerminalVerificationStats:
    """Aggregate at most the fixed stage set, without retaining call arguments."""

    stages: dict[
        CandidateExperimentTerminalVerificationStage,
        CandidateExperimentTerminalVerificationStageTotals,
    ] = field(default_factory=dict)

    def record(
        self,
        stage: CandidateExperimentTerminalVerificationStage,
        *,
        elapsed_wall_seconds: float,
        elapsed_cpu_seconds: float,
        failed: bool,
    ) -> None:
        """Accumulate wall/CPU time and count for one fixed label."""
        if stage not in _CANDIDATE_TERMINAL_VERIFICATION_STAGES:
            raise ValueError("candidate_terminal_verification_stage_invalid")
        totals = self.stages.setdefault(stage, CandidateExperimentTerminalVerificationStageTotals())
        totals.calls += 1
        totals.failures += int(failed)
        totals.elapsed_wall_seconds += elapsed_wall_seconds
        totals.elapsed_cpu_seconds += elapsed_cpu_seconds
        totals.max_wall_seconds = max(totals.max_wall_seconds, elapsed_wall_seconds)


def _observe_candidate_terminal_verification_stage(
    stage: CandidateExperimentTerminalVerificationStage,
    operation: Callable[..., object],
    stats: CandidateExperimentTerminalVerificationStats,
) -> Callable[..., object]:
    """Time one call while preserving its exact result or exception."""

    def observed(*args: object, **kwargs: object) -> object:
        started_wall = perf_counter()
        started_cpu = process_time()
        failed = False
        try:
            return operation(*args, **kwargs)
        except BaseException:
            failed = True
            raise
        finally:
            stats.record(
                stage,
                elapsed_wall_seconds=max(0.0, perf_counter() - started_wall),
                elapsed_cpu_seconds=max(0.0, process_time() - started_cpu),
                failed=failed,
            )

    return observed


def _candidate_terminal_verification_timing_payload(
    stats: CandidateExperimentTerminalVerificationStats,
) -> dict[str, object]:
    """Render a bounded, reference-free one-line diagnostic payload."""
    return {
        "schema_version": "polisyos.test.candidate_terminal_verification_timing.v1",
        "nested_spans_overlap": True,
        "stages": {
            stage: {
                "calls": totals.calls,
                "failures": totals.failures,
                "wall_seconds": round(totals.elapsed_wall_seconds, 3),
                "cpu_seconds": round(totals.elapsed_cpu_seconds, 3),
                "max_wall_seconds": round(totals.max_wall_seconds, 3),
            }
            for stage in _CANDIDATE_TERMINAL_VERIFICATION_STAGES
            if (totals := stats.stages.get(stage)) is not None
        },
    }


def _emit_candidate_terminal_verification_timing(
    stats: CandidateExperimentTerminalVerificationStats,
) -> None:
    """Print aggregate timing only when a terminal stage was observed."""
    if not stats.stages:
        return
    import json

    print(
        "CANDIDATE_TERMINAL_VERIFICATION_TIMING "
        + json.dumps(_candidate_terminal_verification_timing_payload(stats), sort_keys=True),
        flush=True,
    )


def _dispatch_with_terminal_timing(
    monkeypatch: pytest.MonkeyPatch,
    *,
    control_store: object,
    dispatch: Callable[[], str],
) -> str:
    """Keep observation active through publication and drop it before fresh reads."""
    stats = CandidateExperimentTerminalVerificationStats()
    _install_candidate_terminal_verification_observers(
        monkeypatch, control_store=control_store, stats=stats
    )
    try:
        return dispatch()
    finally:
        with suppress(OSError):
            _emit_candidate_terminal_verification_timing(stats)


def _install_candidate_terminal_verification_observers(
    monkeypatch: pytest.MonkeyPatch,
    *,
    control_store: object,
    stats: CandidateExperimentTerminalVerificationStats,
) -> None:
    """Observe only bounded owner calls and the terminal action-head SQL cut."""
    from polisyos.runtime.http.services.control.run_lifecycle import (
        AcquisitionRouteLoopAuthoritySink,
    )
    from polisyos.runtime.quality import (
        acquisition_evaluation_dispatch,
        acquisition_evaluation_history,
        candidate_acquisition_action,
        candidate_source_reentry_history,
    )

    stage_targets: tuple[tuple[object, str, CandidateExperimentTerminalVerificationStage], ...] = (
        (AcquisitionRouteLoopAuthoritySink, "persist_terminal", "terminal_persist"),
        (
            acquisition_evaluation_dispatch,
            "_revalidate_candidate_experiment_reentry_owner",
            "owner_full_revalidation",
        ),
        (
            acquisition_evaluation_dispatch.CandidateExperimentEvaluationCurrentOwner,
            "revalidate",
            "evaluation_owner_revalidation",
        ),
        (
            candidate_acquisition_action,
            "_current_candidate_experiment_reentry_action_context",
            "reentry_action_context",
        ),
        (
            candidate_acquisition_action,
            "_candidate_experiment_source_selection",
            "candidate_source_selection",
        ),
        (
            AcquisitionRouteLoopAuthoritySink,
            "_verified_candidate_experiment_phase_chain",
            "phase_chain_replay",
        ),
        (
            acquisition_evaluation_dispatch,
            "_candidate_experiment_verified_prior_history",
            "verified_prior_history_replay",
        ),
        (
            candidate_source_reentry_history,
            "verify_candidate_experiment_source_reentry_history",
            "reentry_history_replay",
        ),
        (
            acquisition_evaluation_dispatch,
            "candidate_experiment_terminal_frontier_cas",
            "terminal_frontier_cas",
        ),
        (
            acquisition_evaluation_history,
            "verify_candidate_experiment_terminal_history",
            "terminal_history_replay",
        ),
    )
    for target, attribute, stage in stage_targets:
        original = getattr(target, attribute)
        monkeypatch.setattr(
            target,
            attribute,
            _observe_candidate_terminal_verification_stage(stage, original, stats),
        )

    from polisyos.runtime.http.resilience import GuardedDependencyProxy

    # Locate the SQL owner for instrumentation only. The actual dispatch
    # still enters through all runtime guards and observes their deadlines.
    while type(control_store) is GuardedDependencyProxy:
        control_store = control_store._target
    store_type = type(control_store)
    original_advance = store_type.advance_acquisition_action_head
    original_head_read = store_type.get_acquisition_action_head
    original_execute = store_type._execute
    active: list[bool] = [False]
    head_read_index: list[int] = [0]

    def observe_advance(store: object, *args: object, **kwargs: object) -> object:
        if store is not control_store:
            return original_advance(store, *args, **kwargs)
        active[0] = True
        head_read_index[0] = 0
        observed = _observe_candidate_terminal_verification_stage(
            "control_store_advance", original_advance, stats
        )
        try:
            return observed(store, *args, **kwargs)
        finally:
            active[0] = False

    def observe_head_read(store: object, *args: object, **kwargs: object) -> object:
        if store is control_store and active[0]:
            head_read_index[0] += 1
            stage: CandidateExperimentTerminalVerificationStage = (
                "control_store_head_read_before_insert"
                if head_read_index[0] == 1
                else "control_store_head_readback"
            )
            return _observe_candidate_terminal_verification_stage(stage, original_head_read, stats)(
                store, *args, **kwargs
            )
        return original_head_read(store, *args, **kwargs)

    def observe_execute(store: object, sql: str, params: tuple[object, ...]) -> object:
        if (
            store is control_store
            and active[0]
            and "INSERT INTO runtime_acquisition_action_heads" in sql
        ):
            return _observe_candidate_terminal_verification_stage(
                "control_store_insert", original_execute, stats
            )(store, sql, params)
        return original_execute(store, sql, params)

    monkeypatch.setattr(store_type, "advance_acquisition_action_head", observe_advance)
    monkeypatch.setattr(store_type, "get_acquisition_action_head", observe_head_read)
    monkeypatch.setattr(store_type, "_execute", observe_execute)


@dataclass(frozen=True)
class CandidateExperimentDispatchFailureNode:
    """Bounded identity and message for one dispatch exception or cause."""

    exception_type: str
    code: str | None
    message: str
    traceback_tail: tuple[CandidateExperimentDispatchFrame, ...]
    deadline_phase_seconds: tuple[tuple[str, float], ...] = ()


@dataclass(frozen=True)
class CandidateExperimentDispatchFrame:
    """One traceback frame without locals or source payloads."""

    filename: str
    line_number: int
    function: str


@dataclass(frozen=True)
class CandidateExperimentDispatchFailure:
    """Bounded exception chain and traceback tail from the real evaluation dispatcher."""

    chain: tuple[CandidateExperimentDispatchFailureNode, ...]


@dataclass(frozen=True)
class CandidateExperimentSourceBasisPreparationObservation:
    """Bounded result flags from the real live source-basis preparer."""

    predicate_provenance: str
    reason_codes: tuple[str, ...]
    inputs_present: bool
    intent_ref_present: bool
    intent_present: bool


def _candidate_experiment_dispatch_failure(
    exc: BaseException,
) -> CandidateExperimentDispatchFailure:
    """Capture bounded error identity without retaining frames, locals, or artifact contents."""
    from polisyos.runtime.quality.acquisition_timing import AcquisitionDeadlineExceededError

    chain: list[CandidateExperimentDispatchFailureNode] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(chain) < 8:
        seen.add(id(current))
        current_type = type(current)
        try:
            message = str(current)[:512]
        except BaseException:
            message = "<exception message unavailable>"
        code: str | None = None
        instance_namespace = BaseException.__getattribute__(current, "__dict__")
        class_namespace = type.__getattribute__(current_type, "__dict__")
        for attribute in ("error_code", "code", "reason_code"):
            candidate_code = instance_namespace.get(attribute)
            if candidate_code is None:
                candidate_code = class_namespace.get(attribute)
            if type(candidate_code) is str:
                code = candidate_code[:128]
                break
        phase_seconds: tuple[tuple[str, float], ...] = ()
        if type(current) is AcquisitionDeadlineExceededError:
            elapsed = current.diagnostic.get("worker_phase_elapsed_seconds")
            if type(elapsed) is dict:
                phase_seconds = tuple(
                    (name[:40], seconds)
                    for name, seconds in tuple(elapsed.items())[:8]
                    if type(name) is str and type(seconds) is float
                )
        chain.append(
            CandidateExperimentDispatchFailureNode(
                deadline_phase_seconds=phase_seconds,
                exception_type=f"{current_type.__module__}.{current_type.__qualname__}"[:256],
                code=code,
                message=message,
                traceback_tail=_candidate_experiment_dispatch_frames(current),
            )
        )
        explicit_cause = current.__cause__
        current = explicit_cause if explicit_cause is not None else current.__context__

    return CandidateExperimentDispatchFailure(chain=tuple(chain))


def _candidate_experiment_dispatch_frames(
    exc: BaseException,
) -> tuple[CandidateExperimentDispatchFrame, ...]:
    """Keep only the last eight location frames for one exception-chain member."""
    frames: deque[CandidateExperimentDispatchFrame] = deque(maxlen=8)
    tb = BaseException.__getattribute__(exc, "__traceback__")
    while tb is not None:
        code = tb.tb_frame.f_code
        frames.append(
            CandidateExperimentDispatchFrame(
                filename=Path(code.co_filename).name[:128],
                line_number=tb.tb_lineno,
                function=code.co_name[:128],
            )
        )
        tb = tb.tb_next
    return tuple(frames)


def _observe_candidate_experiment_dispatch(
    dispatch: Callable[..., object],
    failures: list[CandidateExperimentDispatchFailure],
) -> Callable[..., object]:
    """Wrap a dynamic dispatcher, recording bounded failures and re-raising unchanged."""

    def observed_dispatch(*args: object, **kwargs: object) -> object:
        try:
            return dispatch(*args, **kwargs)
        except BaseException as exc:
            with suppress(BaseException):
                failures.append(_candidate_experiment_dispatch_failure(exc))
            # Diagnostic capture is best-effort and cannot replace the dispatch exception.
            raise

    return observed_dispatch


def _observe_candidate_experiment_source_basis_preparation(
    prepare: Callable[..., object],
    observations: list[CandidateExperimentSourceBasisPreparationObservation],
) -> Callable[..., object]:
    """Record only the bounded status returned by the live basis preparer."""

    def observed_prepare(*args: object, **kwargs: object) -> object:
        result = prepare(*args, **kwargs)
        with suppress(BaseException):
            if type(result) is tuple and len(result) == 3:
                prepared, intent_ref, intent = result
                provenance = getattr(prepared, "predicate_provenance", None)
                raw_reasons = getattr(prepared, "reason_codes", ())
                if type(provenance) is not str:
                    provenance = "<unavailable>"
                if type(raw_reasons) is tuple:
                    reasons = tuple(
                        code[:256] if type(code) is str else "<non-string>"
                        for code in raw_reasons[:8]
                    )
                else:
                    reasons = ("<unavailable>",)
                observations.append(
                    CandidateExperimentSourceBasisPreparationObservation(
                        predicate_provenance=provenance[:128],
                        reason_codes=reasons,
                        inputs_present=getattr(prepared, "inputs", None) is not None,
                        intent_ref_present=intent_ref is not None,
                        intent_present=intent is not None,
                    )
                )
        return result

    return observed_prepare


@dataclass(frozen=True)
class CandidateExperimentServedExecutionResult:
    """HTTP, worker, terminal, and selected evaluation from one served experiment."""

    job_id: str
    response_body: dict[str, object]
    response_digest: str
    request_head: AcquisitionActionHeadRecord
    request_projection: CandidateExperimentCurrentActionProjection
    final_job: ControlJobRecord
    final_outcome: VerifiedAcquisitionActionOutcome
    terminal_history: CandidateExperimentTerminalHistory
    terminal_ref: ArtifactRef
    current_action: CandidateExperimentCurrentActionProjection
    interrupted_job: ControlJobRecord | None
    interrupted_outcome: VerifiedAcquisitionActionOutcome | None
    attempts: tuple[int, ...]
    standard_invocation_units_before: int
    standard_invocation_units_after_interrupted: int | None
    standard_invocation_units_after: int
    source_basis_preparations: tuple[CandidateExperimentSourceBasisPreparationObservation, ...]
    execution_owner: CandidateExperimentServedExecutionOwner


def _standard_invocation_units(*, control: ControlPlaneService, run_id: str) -> int:
    """Count actual standard physical N5 reservations under the selected run profile."""
    snapshot = control._llm_producer_settlement_store.snapshot_safe()
    profile = snapshot.invocation_profiles.get(run_id)
    if profile is None:
        raise AssertionError("candidate experiment run quota profile missing")
    reservations = tuple(
        row
        for row in snapshot.invocation_reservations.values()
        if row.run_id == run_id
        and row.profile_digest == profile.profile_digest
        and row.purpose == "standard"
    )
    return sum(row.units for row in reservations)


def _experiment_outcomes(
    *, control: ControlPlaneService, origin: VerifiedCandidateExperimentOrigin
) -> tuple[VerifiedAcquisitionActionOutcome, ...]:
    """Read current action heads through the lifecycle owner and this verified source read."""
    return control.acquisition_route_sink.experiment_action_outcomes(
        tenant_id=origin.tenant_id,
        cell_id=origin.cell_id,
        run_id=origin.run_id,
        source_job_id=origin.source_job_id,
        route_id=origin.route_id,
        verified_origin=origin,
    )


def _assert_candidate_experiment_source_change_between_cuts_is_refused(
    *,
    control: ControlPlaneService,
    origin: VerifiedCandidateExperimentOrigin,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Change the reopened real source after cut one and require cut-two refusal."""
    from dataclasses import replace

    import pytest

    from polisyos.runtime.http.services.control.run_lifecycle import (
        AcquisitionRouteLoopAuthoritySink,
    )
    from polisyos.runtime.quality.acquisition_route_loop import AcquisitionRouteLoop

    original_resolve_source = AcquisitionRouteLoop._resolve_candidate_experiment_source
    original_once = AcquisitionRouteLoopAuthoritySink._experiment_action_outcomes_once
    source_reads: list[str] = []
    completed_cuts: list[tuple[VerifiedAcquisitionActionOutcome, ...]] = []
    source_changed_after_first_cut = False

    with monkeypatch.context() as changed_between_cuts:

        def return_changed_source(self, *, run_id: str, **kwargs: object):
            nonlocal source_changed_after_first_cut
            current = original_resolve_source(self, run_id=run_id, **kwargs)
            source_reads.append(run_id)
            if not source_changed_after_first_cut:
                return current
            changed_hash = "sha256:" + "0" * 64
            if current.request_content_hash == changed_hash:
                changed_hash = "sha256:" + "1" * 64
            return replace(current, request_content_hash=changed_hash)

        def record_completed_cut(owner, **kwargs):
            nonlocal source_changed_after_first_cut
            result = original_once(owner, **kwargs)
            completed_cuts.append(result)
            if len(completed_cuts) == 1:
                source_changed_after_first_cut = True
            return result

        changed_between_cuts.setattr(
            AcquisitionRouteLoop, "_resolve_candidate_experiment_source", return_changed_source
        )
        changed_between_cuts.setattr(
            AcquisitionRouteLoopAuthoritySink,
            "_experiment_action_outcomes_once",
            record_completed_cut,
        )
        with pytest.raises(ValueError, match="candidate_experiment_source_changed"):
            _experiment_outcomes(control=control, origin=origin)

    if len(completed_cuts) != 1:
        raise AssertionError("candidate experiment source change was not between history cuts")
    if not source_reads or any(run_id != origin.run_id for run_id in source_reads):
        raise AssertionError("candidate experiment lifecycle did not reopen its selected source")


def _assert_candidate_experiment_phase_reuse_controls(
    *,
    control: ControlPlaneService,
    action_service: AcquisitionActionService,
    origin: VerifiedCandidateExperimentOrigin,
    outcome: VerifiedAcquisitionActionOutcome,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise fail-closed phase reuse controls against live fixture owners."""
    from dataclasses import replace

    import pytest

    from polisyos.core.artifacts.ownership import ArtifactOwnershipError
    from polisyos.runtime.quality.acquisition_route_loop import (
        AcquisitionCandidateExperimentPhaseReceipt,
    )

    sink = control.acquisition_route_sink
    head = outcome.head
    phase = outcome.latest_receipt
    if type(phase) is not AcquisitionCandidateExperimentPhaseReceipt:
        raise AssertionError("candidate experiment requested phase was not typed")

    with pytest.raises(ValueError, match="candidate_experiment_action_source_scope_mismatch"):
        sink.experiment_action_outcomes(
            tenant_id=origin.tenant_id,
            cell_id=origin.cell_id,
            run_id=origin.run_id,
            source_job_id=origin.source_job_id,
            route_id=origin.route_id,
            verified_origin=replace(origin, cell_id=origin.cell_id + "-foreign"),
        )

    _assert_candidate_experiment_source_change_between_cuts_is_refused(
        control=control,
        origin=origin,
        monkeypatch=monkeypatch,
    )

    store = control._control_store
    with monkeypatch.context() as changed_head:

        def missing_current_head(*args, **kwargs):
            return None

        changed_head.setattr(store, "get_acquisition_action_head", missing_current_head)
        with pytest.raises(ValueError, match="acquisition_action_generation_head_changed"):
            _experiment_outcomes(control=control, origin=origin)

    original_get_by_receipt = store.get_acquisition_action_head_by_receipt
    wrong_profiles: list[str] = []
    with monkeypatch.context() as wrong_selected_profile:

        def select_wrong_ancestor_profile(*args, **kwargs):
            row = original_get_by_receipt(*args, **kwargs)
            if row is None or row.receipt_ref != head.receipt_ref:
                return row
            wrong = "sha256:" + "0" * 64
            if row.receipt_manifest_profile_sha256 == wrong:
                wrong = "sha256:" + "1" * 64
            wrong_profiles.append(wrong)
            return replace(row, receipt_manifest_profile_sha256=wrong)

        wrong_selected_profile.setattr(
            store, "get_acquisition_action_head_by_receipt", select_wrong_ancestor_profile
        )
        with pytest.raises(ArtifactOwnershipError):
            _experiment_outcomes(control=control, origin=origin)
    if len(wrong_profiles) != 1 or wrong_profiles[0] == head.receipt_manifest_profile_sha256:
        raise AssertionError("candidate experiment wrong selected profile was not exercised")

    artifact_store = control._artifact_store
    decision_id = str(phase.authority_decision_ref.artifact_id)
    original_get_manifest = artifact_store.get_manifest
    removed_manifest_reads: list[str] = []
    with monkeypatch.context() as removed_decision:

        def deny_decision_manifest(ref, *args, **kwargs):
            if str(getattr(ref, "artifact_id", ref)) == decision_id:
                removed_manifest_reads.append(decision_id)
                raise FileNotFoundError("signed PA2 decision removed")
            return original_get_manifest(ref, *args, **kwargs)

        removed_decision.setattr(artifact_store, "get_manifest", deny_decision_manifest)
        with pytest.raises(FileNotFoundError, match="signed PA2 decision removed"):
            _experiment_outcomes(control=control, origin=origin)
    if removed_manifest_reads != [decision_id]:
        raise AssertionError("candidate experiment signed PA2 removal control missed its reader")

    signature = artifact_store.get_signature(decision_id)
    provider = action_service._authority_provider
    verifier = provider._deployment.acquisition_authority.verifier
    revoked_key_ids = verifier._revoked_key_ids
    if signature is None or type(revoked_key_ids) is not set or signature.key_id in revoked_key_ids:
        raise AssertionError("candidate experiment PA2 verifier inputs were not established")
    revoked_key_ids.add(signature.key_id)
    try:
        with pytest.raises(ValueError, match="candidate_experiment_pa2_decision_not_verified"):
            _experiment_outcomes(control=control, origin=origin)
    finally:
        revoked_key_ids.remove(signature.key_id)


def _assert_candidate_experiment_prefix_controls(
    *,
    control: ControlPlaneService,
    origin: VerifiedCandidateExperimentOrigin,
    outcome: VerifiedAcquisitionActionOutcome,
) -> None:
    """Prove an in-flight action consumes exactly its verified terminal prefix."""
    from dataclasses import replace

    import pytest

    from polisyos.runtime.quality.acquisition_route_loop import (
        AcquisitionCandidateExperimentPhaseReceipt,
    )

    if not origin.candidate_terminal_history_chain:
        raise AssertionError("candidate experiment prefix control requires a prior terminal")
    if outcome.head.action_generation != len(origin.candidate_terminal_history_chain) + 1:
        raise AssertionError("candidate experiment in-flight generation lost its selected prefix")
    if type(outcome.latest_receipt) is not AcquisitionCandidateExperimentPhaseReceipt:
        raise AssertionError("candidate experiment prefixed action is not an in-flight phase")
    assert outcome.phase_chain

    previous_prefix = origin.candidate_terminal_history_chain[:-1]
    wrong_previous = origin.candidate_terminal_history_chain[-1]
    selected_ref = wrong_previous.terminal_ref
    wrong_profile = "sha256:" + "0" * 64
    if selected_ref.manifest_profile_sha256 == wrong_profile:
        wrong_profile = "sha256:" + "1" * 64
    wrong_previous = replace(
        wrong_previous,
        terminal_ref=selected_ref.model_copy(update={"manifest_profile_sha256": wrong_profile}),
    )
    previous_prefix = (*previous_prefix, wrong_previous)
    wrong_origin = replace(
        origin,
        current_terminal_history=wrong_previous,
        candidate_terminal_history_chain=previous_prefix,
    )
    with pytest.raises(ValueError, match="candidate_experiment_action_prefix_mismatch"):
        control.acquisition_route_sink.experiment_action_outcomes(
            tenant_id=wrong_origin.tenant_id,
            cell_id=wrong_origin.cell_id,
            run_id=wrong_origin.run_id,
            source_job_id=wrong_origin.source_job_id,
            route_id=wrong_origin.route_id,
            verified_origin=wrong_origin,
        )


def _assert_public_terminal_reader_reopens_source(
    *,
    control: ControlPlaneService,
    origin: VerifiedCandidateExperimentOrigin,
    head: AcquisitionActionHeadRecord,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep the standalone terminal reader fail closed when its source disappears."""
    import pytest

    store = control._artifact_store
    source_id = origin.source_payload_ref
    original_get_bytes = store.get_bytes
    source_reads: list[str] = []
    unavailable = FileNotFoundError("selected candidate source removed")

    with monkeypatch.context() as removed_source:

        def deny_source(ref, *args, **kwargs):
            if str(getattr(ref, "artifact_id", ref)) == source_id:
                source_reads.append(source_id)
                raise unavailable
            return original_get_bytes(ref, *args, **kwargs)

        removed_source.setattr(store, "get_bytes", deny_source)
        with pytest.raises(ValueError) as refused:
            control.acquisition_route_sink.verify_action_head(head)
    assert str(refused.value) in {
        "source_artifact_unverified",
        "candidate_experiment_source_not_current",
    }
    failure: BaseException | None = refused.value
    while failure is not None and failure is not unavailable:
        failure = failure.__cause__
    assert failure is unavailable
    if source_reads != [source_id]:
        raise AssertionError("standalone terminal history did not reopen its selected source")


def _terminal_projection_expectations(
    *, terminal_history: CandidateExperimentTerminalHistory
) -> tuple[str, str, object, str | None]:
    """Derive public status and disposition from the persisted terminal receipt."""
    terminal = terminal_history.terminal
    status = "completed"
    disposition = "new"
    blocker_reason = None
    if terminal.terminal_outcome == "candidate_blocked":
        status = "blocked"
        disposition = "blocked"
        blocker_reason = terminal.blocker_reason
    elif terminal.selected_evaluation is None:
        basis = terminal_history.selected_basis
        if (
            terminal.terminal_outcome != "candidate_reentry_completed"
            or basis is None
            or not basis.reason_codes
        ):
            raise AssertionError(
                "candidate experiment completed without evaluation or selected-basis reasons"
            )
        disposition = "blocked"
        blocker_reason = "; ".join(basis.reason_codes)
    elif terminal.terminal_outcome == "candidate_evaluation_retained":
        disposition = "retained"
    return status, disposition, terminal.selected_evaluation, blocker_reason


def _dispatch_crash_probe_once(
    *, control: ControlPlaneService, expected_job_id: str, lease_seconds: int
) -> str:
    """Deliver one job through the actual ControlWorker with a short test lease."""
    from polisyos.runtime.http.services.control_worker import ControlWorker
    from tests._helpers.control_worker import stop_embedded_control_worker

    stop_embedded_control_worker(control)
    selected: list[str] = []

    def handle(job: ControlJobRecord) -> None:
        selected.append(job.job_id)
        if job.job_id != expected_job_id:
            raise AssertionError(
                f"expected candidate experiment job {expected_job_id}, received {job.job_id}"
            )
        control._process_control_job(job)

    worker = ControlWorker(
        store=control._control_store,
        handler=handle,
        worker_id=f"candidate-experiment-crash-probe-{uuid4().hex[:12]}",
        lease_seconds=lease_seconds,
    )
    try:
        dispatched = worker.dispatch_once()
    finally:
        worker.stop()
    if not dispatched or selected != [expected_job_id]:
        raise AssertionError(
            "candidate experiment crash probe did not dispatch exactly its requested job"
        )
    return expected_job_id


def bind_candidate_test_execution_port_factory(
    *,
    monkeypatch: pytest.MonkeyPatch,
    control_service: ControlPlaneService,
    fixture_port: WorldBankWDIAcquisitionExecutionPort,
) -> None:
    """Bind one fixture port while preserving the native factory for other controls."""
    from polisyos.runtime.http.services import acquisition_surface_execution

    previous_builder = acquisition_surface_execution.build_production_world_bank_wdi_execution_port
    owner = control_service

    def build_current_test_port(
        *,
        control_service: ControlPlaneService,
        world_growth_config: AcquisitionWorldGrowthConfig | None = None,
        epoch_deployment: EpochDeployment | None = None,
    ) -> WorldBankWDIAcquisitionExecutionPort | None:
        if control_service is owner:
            return fixture_port
        return previous_builder(
            control_service=control_service,
            world_growth_config=world_growth_config,
            epoch_deployment=epoch_deployment,
        )

    monkeypatch.setattr(
        acquisition_surface_execution,
        "build_production_world_bank_wdi_execution_port",
        build_current_test_port,
    )


def _candidate_experiment_fresh_registry_providers(
    control: ControlPlaneService,
) -> ControlRegistryProviders:
    """Rebuild store-bound discovery providers while retaining declared registry inputs."""
    from polisyos.runtime.http.services.control_registry_providers import (
        resolve_control_registry_providers,
    )

    previous = control._registry_providers
    previous_store_providers = tuple(
        provider
        for provider in previous.capability_discovery_providers
        if callable(getattr(provider, "bind_artifact_store", None))
    )
    retained_discovery_providers = tuple(
        provider
        for provider in previous.capability_discovery_providers
        if not callable(getattr(provider, "bind_artifact_store", None))
    )
    for owner_name in (
        "capability_live_operation_registry",
        "capability_conformance_verifier",
    ):
        owner = getattr(previous, owner_name)
        if owner is not None and callable(getattr(owner, "bind_artifact_store", None)):
            raise AssertionError(
                f"candidate experiment fresh runtime has no builder for store-bound {owner_name}"
            )
    fresh = resolve_control_registry_providers(
        connectors=previous.connectors,
        source_profiles=previous.source_profiles,
        binding_profiles=previous.binding_profiles,
        model_profiles=previous.model_profiles,
        gy_catalog_graph=previous.gy_catalog_graph,
        capability_discovery_providers=retained_discovery_providers,
        capability_live_operation_registry=previous.capability_live_operation_registry,
        capability_conformance_verifier=previous.capability_conformance_verifier,
        capability_resolver=previous.capability_resolver,
        catalog_run_profile=previous.catalog_run_profile,
        catalog_source_selection=previous.catalog_source_selection,
        source_progress_readers=previous.source_progress_readers,
        candidate_unpriced_policy_bindings=previous.candidate_unpriced_policy_bindings,
        candidate_unpriced_policy_templates=previous.candidate_unpriced_policy_templates,
    )
    previous_store_provider_ids = {id(provider) for provider in previous_store_providers}
    fresh_store_providers = {
        id(provider)
        for provider in fresh.capability_discovery_providers
        if callable(getattr(provider, "bind_artifact_store", None))
    }
    if previous is fresh or previous_store_provider_ids & fresh_store_providers:
        raise AssertionError("candidate experiment fresh runtime reused bound discovery providers")
    return fresh


def _candidate_experiment_issuer_port(
    *, fixture_root: Path, artifact_store, subsequent_attempt_ids: tuple[str, ...] = ()
):
    """Build once, then reopen the same test-owned WDI issuer for retained retries."""
    from types import SimpleNamespace

    from polisyos.data_forge.domains.catalog.knowledge.acquisition_authority import (
        DEFAULT_ACQUISITION_AUTHORITY_REGISTRY,
    )
    from polisyos.data_forge.read_api import catalog
    from polisyos.runtime.http.services import acquisition_surface_execution
    from tests._helpers.lane01_candidate_action_served import (
        build_candidate_experiment_issuer_port,
    )

    repo_root = fixture_root / "repo"
    registry_path = repo_root / DEFAULT_ACQUISITION_AUTHORITY_REGISTRY
    if not registry_path.is_file():
        if subsequent_attempt_ids:
            from tests._helpers.lane01_wdi_profiles import (
                UNEMPLOYMENT_PROFILE,
                build_fixture_wdi_authority,
            )

            authority, entry = build_fixture_wdi_authority(
                repo_root,
                UNEMPLOYMENT_PROFILE,
                subsequent_attempt_ids=tuple(subsequent_attempt_ids),
            )
            registry = catalog.AcquisitionAuthorityRegistry.model_validate_json(
                registry_path.read_bytes()
            )
            port = acquisition_surface_execution.WorldBankWDIAcquisitionExecutionPort(
                authority=authority,
                registry=registry,
                provision=authority.provision,
                provision_content_sha256=authority.provision_content_sha256,
                runtime_state_root=fixture_root / "runtime",
                artifact_store=artifact_store,
            )
            return SimpleNamespace(authority=authority, entry=entry, registry=registry, port=port)
        return build_candidate_experiment_issuer_port(
            tmp_path=fixture_root,
            artifact_store=artifact_store,
        )
    authority = catalog.CanonicalAcquisitionAuthority.from_provision(
        repo_root=repo_root,
        baseline_path=repo_root / "catalog" / "catalog.duckdb",
    )
    registry = catalog.AcquisitionAuthorityRegistry.model_validate_json(registry_path.read_bytes())
    if len(registry.entries) != 1:
        raise AssertionError("candidate experiment fixture authority is not unique")
    entry = registry.entries[0]
    port = acquisition_surface_execution.WorldBankWDIAcquisitionExecutionPort(
        authority=authority,
        registry=registry,
        provision=authority.provision,
        provision_content_sha256=authority.provision_content_sha256,
        runtime_state_root=fixture_root / "runtime",
        artifact_store=artifact_store,
    )
    return SimpleNamespace(authority=authority, entry=entry, registry=registry, port=port)


def _candidate_experiment_policy_owner(
    *,
    control,
    fixture_root: Path,
    run_id: str,
    subsequent_attempt_ids: tuple[str, ...] = (),
):
    """Compose the shared test-owned WDI issuer and current quota template."""
    from decimal import Decimal
    from types import SimpleNamespace

    from polisyos.fabric.connectors.profiles import SourceProfileRegistry
    from polisyos.runtime.quality.acquisition_unpriced_candidate_policy import (
        CandidateUnpricedExperimentPolicyTemplate,
    )
    from tests._helpers import acquisition_served_history as served

    issuer = _candidate_experiment_issuer_port(
        fixture_root=fixture_root,
        artifact_store=control._artifact_store,
        subsequent_attempt_ids=tuple(subsequent_attempt_ids),
    )
    quota_profile = control._llm_producer_settlement_store.snapshot_safe().invocation_profiles[
        run_id
    ]
    template_fields: dict[str, object] = {}
    if subsequent_attempt_ids:
        template_fields = {
            "schema_version": "polisyos.runtime.candidate_unpriced_policy_template.v2",
            "subsequent_attempt_ids": tuple(subsequent_attempt_ids),
        }
    template = CandidateUnpricedExperimentPolicyTemplate(
        tenant_id=served.TENANT,
        cell_id=served.CELL,
        authority_entry_id=issuer.entry.entry_id,
        authority_registry_sha256=issuer.registry.content_sha256,
        authority_provision_sha256=issuer.authority.provision_content_sha256,
        attempt_id=issuer.port._provision.live_harness_receipts[0].attempt_id,
        max_http_response_bytes=65_536,
        max_http_decompressed_bytes=65_536,
        max_http_timeout_seconds=15.0,
        max_standard_n5_invocations=quota_profile.total_units - quota_profile.protected_units,
        max_metered_reentry_usd=Decimal("1.00"),
        **template_fields,
    )
    return SimpleNamespace(
        issuer=issuer,
        template=template,
        source_profiles=SourceProfileRegistry.get_instance(),
    )


def _candidate_experiment_reopened_policy_owner(
    *, control: ControlPlaneService, policy_owner: object
) -> object:
    """Reopen the fixture issuer against the fresh Runtime's artifact store."""
    from types import SimpleNamespace

    from polisyos.data_forge.read_api import catalog
    from polisyos.runtime.http.services.acquisition_surface_execution import (
        WorldBankWDIAcquisitionExecutionPort,
    )

    issuer = getattr(policy_owner, "issuer", None)
    previous = getattr(issuer, "authority", None)
    if type(previous) is not catalog.CanonicalAcquisitionAuthority:
        raise AssertionError("candidate experiment fresh reader lacks its canonical issuer")
    authority = catalog.CanonicalAcquisitionAuthority.from_provision(
        repo_root=previous.repo_root,
        baseline_path=previous.baseline_path,
        l5_measurement_registry_path=previous.l5_path,
    )
    registry = catalog.AcquisitionAuthorityRegistry.model_validate_json(
        authority.registry_path.read_bytes()
    )
    if (
        authority.provision_content_sha256 != previous.provision_content_sha256
        or registry != issuer.registry
    ):
        raise AssertionError("candidate experiment fresh reader issuer changed")
    port = WorldBankWDIAcquisitionExecutionPort(
        authority=authority,
        registry=registry,
        provision=authority.provision,
        provision_content_sha256=authority.provision_content_sha256,
        runtime_state_root=Path(control._cas_root),
        artifact_store=control._artifact_store,
    )
    return SimpleNamespace(
        issuer=SimpleNamespace(authority=authority, registry=registry, port=port),
        template=policy_owner.template,
        source_profiles=policy_owner.source_profiles,
    )


@contextmanager
def _candidate_experiment_reopened_runtime(
    *,
    control: ControlPlaneService,
    trust: object,
    monkeypatch: pytest.MonkeyPatch,
    reopened_settlement_store: BudgetMiddleware | None = None,
) -> Iterator[tuple[object, ControlPlaneService, Path, Path]]:
    """Open a second real runtime over the selected CAS and SQLite owners."""
    from fastapi.testclient import TestClient

    from polisyos.runtime.http import deployment_security as security
    from polisyos.runtime.http.app import create_runtime_api_app
    from polisyos.runtime.http.container import RuntimeContainerOverrides
    from polisyos.runtime.http.dependencies import build_runtime_api_context
    from tests._helpers.control_worker import stop_embedded_control_worker

    resolver = control._policy_resolver
    if resolver.state_store_backend != "sqlite":
        raise AssertionError(
            "candidate experiment fresh runtime requires the selected SQLite owner"
        )
    sqlite_path = control._resolve_control_sqlite_path()
    cas_root = Path(control._cas_root)
    core_runs_root = Path(control._core_runs_root)
    providers = control._registry_providers
    fresh_providers = _candidate_experiment_fresh_registry_providers(control)
    context_owner = control._cycle_substrate_context_admission_owner
    if context_owner is None:
        raise AssertionError("candidate experiment fresh runtime lost configured source profiles")

    with monkeypatch.context() as runtime_environment:
        runtime_environment.setenv("POLISYOS_EXECUTION_PROFILE", resolver.default_profile)
        runtime_environment.setenv("POLISYOS_CONTROL_WORKER_BACKEND", resolver.worker_backend)
        runtime_environment.setenv("POLISYOS_CONTROL_STATE_STORE_BACKEND", "sqlite")
        runtime_environment.setenv("POLISYOS_CONTROL_SQLITE_PATH", str(sqlite_path))
        runtime_context = build_runtime_api_context(
            cas_root=cas_root,
            core_runs_root=core_runs_root,
        )
        app = create_runtime_api_app(
            cas_root=cas_root,
            core_runs_root=core_runs_root,
            deployment_security=security.build_deployment_security(
                security.DeploymentSecurityConfig.from_mapping(trust.raw)
            ),
            enable_security_middlewares=True,
            enable_csrf_protection=False,
            container_overrides=RuntimeContainerOverrides(
                runtime_api_context=runtime_context,
                control_registry_providers=fresh_providers,
                llm_producer_settlement_store=reopened_settlement_store,
            ),
            candidate_simulation_profiles=tuple(context_owner.profiles),
            candidate_simulation_model_declarations=tuple(context_owner.model_declarations),
            repo_root=control._repo_root,
            catalog_source_selection=providers.catalog_source_selection,
            catalog_run_profile=providers.catalog_run_profile,
        )
        with TestClient(app) as client:
            reopened_control = client.app.state._control_service
            if (
                reopened_control is control
                or reopened_control._artifact_store is control._artifact_store
                or reopened_control._control_store is control._control_store
                or reopened_control._diagnostic_event_log is control._diagnostic_event_log
                or reopened_control._registry_providers is not fresh_providers
                or Path(reopened_control._cas_root) != cas_root
                or Path(reopened_control._core_runs_root) != core_runs_root
                or reopened_control._resolve_control_sqlite_path() != sqlite_path
            ):
                raise AssertionError("candidate experiment runtime did not reopen the same inputs")
            stop_embedded_control_worker(reopened_control)
            yield client, reopened_control, sqlite_path, cas_root


def _require_distinct_new_candidate_result(
    *,
    terminal_outcome: str,
    reentry_result_ref: ArtifactRef | None,
    current_result_ref: ArtifactRef | None,
    prior_result_refs: tuple[ArtifactRef, ...],
) -> None:
    """Fence retained-result removal controls to a genuinely new current blob."""
    from polisyos.core import artifacts

    if (
        terminal_outcome != "candidate_reentry_completed"
        or reentry_result_ref is None
        or current_result_ref is None
        or reentry_result_ref.manifest_profile_sha256 is None
        or current_result_ref.manifest_profile_sha256 is None
        or artifacts.artifact_ref_identity_key(reentry_result_ref)
        != artifacts.artifact_ref_identity_key(current_result_ref)
    ):
        raise AssertionError("candidate experiment distinct current result not established")
    if any(
        str(prior.artifact_id) == str(current_result_ref.artifact_id) for prior in prior_result_refs
    ):
        # Distinct profiles can select the SAME underlying CAS blob. Protect
        # retained bytes by artifact ID as well as the full current identity.
        raise AssertionError("candidate experiment removal would touch a retained result")


@contextmanager
def _candidate_experiment_reopened_execution_owner(
    *,
    reader: object,
    origin: VerifiedCandidateExperimentOrigin,
    policy_owner: object,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[VerifiedCandidateExperimentOrigin]:
    """Bind the fixture issuer and route to the reader's own storage and Control."""
    from dataclasses import replace

    from polisyos.runtime.quality.acquisition_evaluation import _candidate_model_values_same

    reader_control = reader.app.state._control_service
    reader_action_service = reader.app.state._acquisition_action_service
    reader_policy_owner = _candidate_experiment_reopened_policy_owner(
        control=reader_control, policy_owner=policy_owner
    )
    reader_origin = reader_action_service._candidate_experiment_loop(
        tenant_id=origin.tenant_id, cell_id=origin.cell_id, run_id=origin.run_id
    )._resolve_candidate_experiment_source(
        run_id=origin.run_id, historical_policy_ref=origin.policy_ref
    )
    if not _candidate_model_values_same(
        reader_origin,
        replace(
            origin,
            current_action_head=None,
            current_terminal_history=None,
            candidate_terminal_history_chain=(),
        ),
    ):
        raise AssertionError("candidate experiment fresh reader source changed")

    with candidate_experiment_served_execution_owner(
        action_service=reader_action_service,
        origin=reader_origin,
        policy_owner=reader_policy_owner,
        monkeypatch=monkeypatch,
    ) as owner:
        yield reader_origin
        if owner.transport_calls:
            raise AssertionError("candidate experiment fresh GET attempted source transport")


def _read_candidate_experiment_with_reopened_owner(
    *,
    control: ControlPlaneService,
    trust: object,
    origin: VerifiedCandidateExperimentOrigin,
    policy_owner: object,
    terminal_head: AcquisitionActionHeadRecord,
    terminal_history: CandidateExperimentTerminalHistory,
    monkeypatch: pytest.MonkeyPatch,
    fresh_reader_observer: Callable[..., None] | None = None,
    reopened_settlement_store: BudgetMiddleware | None = None,
    require_new_result: bool = False,
) -> CandidateExperimentCurrentActionProjection:
    """Replay terminal action state through an independent app and storage owner."""
    import sqlite3

    from polisyos.core import artifacts
    from polisyos.runtime.http.services.acquisition_action_service import (
        CandidateExperimentRouteProjection,
    )
    from polisyos.runtime.quality.acquisition_evaluation import (
        CandidateExperimentTerminalHistory,
    )
    from polisyos.runtime.quality.joint_simulation_horizon import JointSimulationHorizonController
    from tests._helpers import acquisition_served_history as served

    with _candidate_experiment_reopened_runtime(
        control=control,
        trust=trust,
        monkeypatch=monkeypatch,
        reopened_settlement_store=reopened_settlement_store,
    ) as (reader, reader_control, sqlite_path, _cas_root):
        reader_store = reader_control._artifact_store

        def forbid_n5(*_args: object, **_kwargs: object) -> object:
            raise AssertionError("candidate experiment fresh GET attempted to run N5")

        with (
            _candidate_experiment_reopened_execution_owner(
                reader=reader, origin=origin, policy_owner=policy_owner, monkeypatch=monkeypatch
            ) as reader_origin,
            monkeypatch.context() as read_only_guard,
        ):
            read_only_guard.setattr(JointSimulationHorizonController, "run", forbid_n5)
            path = f"/api/v1/runs/{origin.run_id}/candidate-acquisition-experiment"

            def read_headers() -> dict[str, str]:
                return {
                    "Authorization": trust.authorization_header("acquisition-operator"),
                    "X-Tenant-ID": served.TENANT,
                }

            def read_current_action() -> CandidateExperimentCurrentActionProjection:
                response = reader.get(path, headers=read_headers())
                if response.status_code != 200:
                    raise AssertionError(response.text)
                return CandidateExperimentRouteProjection.model_validate(
                    response.json()
                ).current_action

            reopened_outcomes = _experiment_outcomes(
                control=reader_control,
                origin=reader_origin,
            )
            if not reopened_outcomes:
                raise AssertionError("candidate experiment terminal history not reopened")
            reopened_history = reopened_outcomes[-1].candidate_experiment_terminal_history
            if (
                type(reopened_history) is not CandidateExperimentTerminalHistory
                or reopened_history.head != terminal_head
                or reopened_history.terminal_ref != terminal_history.terminal_ref
                or reopened_history.phase_chain != terminal_history.phase_chain
                or reopened_history.terminal.selected_evaluation
                != terminal_history.terminal.selected_evaluation
            ):
                raise AssertionError("candidate experiment independent history changed")

            selected_action = read_current_action()
            expected_result_ref = None
            if (
                reopened_history.evaluation is None
                and reopened_history.reentry is not None
                and reopened_history.selected_basis is not None
                and reopened_history.selected_basis.basis_role == "blocked"
            ):
                expected_result_ref = reopened_history.reentry.n5_result_ref
            if expected_result_ref is not None:
                visible_result = selected_action.candidate_n5_result
                if visible_result is None or artifacts.artifact_ref_identity_key(
                    visible_result.result_body.artifact_ref
                ) != artifacts.artifact_ref_identity_key(expected_result_ref):
                    raise AssertionError(
                        "candidate experiment fresh GET omitted exact reentry result"
                    )
            terminal_ref = artifacts.profile_bound_ref(reader_store, reopened_history.terminal_ref)
            phase_heads = []
            for phase in reopened_history.phase_chain:
                phase_head = reader_control._control_store.get_acquisition_action_head_by_receipt(
                    tenant_id=terminal_head.tenant_id,
                    cell_id=terminal_head.cell_id,
                    run_id=terminal_head.run_id,
                    source_job_id=terminal_head.source_job_id,
                    route_id=terminal_head.route_id,
                    action_generation=terminal_head.action_generation,
                    receipt_ref=phase.receipt_ref,
                )
                if phase_head is None or phase_head.receipt_manifest_profile_sha256 is None:
                    raise AssertionError(
                        "candidate experiment exact SQL-selected phase profile missing"
                    )
                if phase.receipt_ref == str(reopened_history.terminal_ref.artifact_id):
                    phase_ref = artifacts.profile_bound_ref(
                        reader_store,
                        reopened_history.terminal_ref,
                    )
                else:
                    phase_ref = artifacts.profile_bound_ref(
                        reader_store,
                        artifacts.ArtifactRef(
                            artifact_id=artifacts.ArtifactID.model_validate(phase.receipt_ref),
                            kind=("runtime_quality.acquisition_candidate_experiment_phase_receipt"),
                            media_type="application/json",
                            manifest_profile_sha256=phase_head.receipt_manifest_profile_sha256,
                        ),
                    )
                if phase_ref.manifest_profile_sha256 != phase_head.receipt_manifest_profile_sha256:
                    raise AssertionError("candidate experiment selected phase ref profile mismatch")
                phase_heads.append((phase, phase_head, phase_ref))
            refresh_count = sum(
                phase.receipt.receipt_phase == "authorization_refreshed"
                for phase, _, _ in phase_heads
            )
            expected_phases = (
                "requested",
                *("authorization_refreshed" for _ in range(refresh_count)),
                "executing",
                "outcome_selected",
                "candidate_input_reentry_pending",
                "terminal",
            )
            if (
                tuple(phase.receipt.receipt_phase for phase, _, _ in phase_heads) != expected_phases
                or len(phase_heads) != terminal_head.head_generation
                or phase_heads[-1][1] != terminal_head
            ):
                raise AssertionError("candidate experiment full selected phase chain changed")
            expected_status, expected_disposition, expected_evaluation, expected_reason = (
                _terminal_projection_expectations(terminal_history=reopened_history)
            )
            if (
                selected_action.status != expected_status
                or selected_action.job_state != "completed"
                or selected_action.job_id != terminal_head.job_id
                or selected_action.receipt_phase != "terminal"
                or selected_action.terminal_outcome != reopened_history.terminal.terminal_outcome
                or selected_action.evaluation_disposition != expected_disposition
                or selected_action.selected_evaluation != expected_evaluation
                or selected_action.blocker_reason != expected_reason
                or selected_action.selected_receipt_ref != terminal_ref
                or selected_action.selected_receipt_ref.manifest_profile_sha256
                != terminal_head.receipt_manifest_profile_sha256
            ):
                raise AssertionError("candidate experiment independent terminal GET mismatch")

            if require_new_result:
                prior_result_refs = []
                for prior in reopened_history.origin.candidate_terminal_history_chain:
                    for evaluation in (prior.evaluation, prior.reentry_evaluation):
                        if evaluation is not None and evaluation.selected.n5_result_ref is not None:
                            prior_result_refs.append(evaluation.selected.n5_result_ref)
                    if prior.reentry is not None and prior.reentry.n5_result_ref is not None:
                        prior_result_refs.append(prior.reentry.n5_result_ref)
                current_result = selected_action.candidate_n5_result
                reentry = reopened_history.reentry
                reentry_evaluation = reopened_history.reentry_evaluation
                if (
                    reentry is None
                    or reentry_evaluation is None
                    or reentry_evaluation.selected.n5_result_ref != reentry.n5_result_ref
                ):
                    raise AssertionError("candidate experiment new result reentry not established")
                _require_distinct_new_candidate_result(
                    terminal_outcome=reopened_history.terminal.terminal_outcome,
                    reentry_result_ref=reentry.n5_result_ref,
                    current_result_ref=(
                        current_result.result_body.artifact_ref
                        if current_result is not None
                        else None
                    ),
                    prior_result_refs=tuple(prior_result_refs),
                )

            if fresh_reader_observer is not None:
                fresh_reader_observer(
                    client=reader,
                    control=reader_control,
                    history=reopened_history,
                    origin=reopened_history.origin,
                    headers=read_headers(),
                )

            wrong_profile = "sha256:" + "0" * 64
            wrong_profile_head = phase_heads[-2][1]
            selected_profile = wrong_profile_head.receipt_manifest_profile_sha256
            if not selected_profile or wrong_profile == selected_profile:
                raise AssertionError("candidate experiment ancestor profile is not testable")
            head_scope = (
                wrong_profile_head.tenant_id,
                wrong_profile_head.cell_id,
                wrong_profile_head.run_id,
                wrong_profile_head.source_job_id,
                wrong_profile_head.route_id,
                wrong_profile_head.action_generation,
                wrong_profile_head.head_generation,
            )
            selected_row_sql = (
                "SELECT * FROM runtime_acquisition_action_heads "
                "WHERE tenant_id = ? AND cell_id = ? AND run_id = ? "
                "AND source_job_id = ? AND route_id = ? "
                "AND action_generation = ? AND head_generation = ?"
            )
            with sqlite3.connect(sqlite_path) as connection:
                row_preimage = connection.execute(selected_row_sql, head_scope).fetchone()
                if row_preimage is None:
                    raise AssertionError("candidate experiment selected ancestor disappeared")
                updated = connection.execute(
                    "UPDATE runtime_acquisition_action_heads "
                    "SET receipt_manifest_profile_sha256 = ? "
                    "WHERE tenant_id = ? AND cell_id = ? AND run_id = ? "
                    "AND source_job_id = ? AND route_id = ? "
                    "AND action_generation = ? AND head_generation = ? "
                    "AND receipt_manifest_profile_sha256 = ?",
                    (wrong_profile, *head_scope, selected_profile),
                ).rowcount
            if updated != 1:
                raise AssertionError(
                    "candidate experiment wrong-profile control missed selected ancestor"
                )
            try:
                wrong_profile_response = reader.get(path, headers=read_headers())
            finally:
                with sqlite3.connect(sqlite_path) as connection:
                    restored = connection.execute(
                        "UPDATE runtime_acquisition_action_heads "
                        "SET receipt_manifest_profile_sha256 = ? "
                        "WHERE tenant_id = ? AND cell_id = ? AND run_id = ? "
                        "AND source_job_id = ? AND route_id = ? "
                        "AND action_generation = ? AND head_generation = ? "
                        "AND receipt_manifest_profile_sha256 = ?",
                        (selected_profile, *head_scope, wrong_profile),
                    ).rowcount
                    restored_row = connection.execute(selected_row_sql, head_scope).fetchone()
                if restored != 1 or restored_row != row_preimage:
                    raise AssertionError(
                        "candidate experiment wrong-profile control did not restore selected ancestor"
                    )
            if wrong_profile_response.status_code != 409:
                raise AssertionError(
                    "candidate experiment wrong-profile reader did not fail closed: "
                    f"{wrong_profile_response.status_code} {wrong_profile_response.text}"
                )
            wrong_profile_code = wrong_profile_response.json().get("code")
            if not isinstance(wrong_profile_code, str) or not wrong_profile_code:
                raise AssertionError("candidate experiment wrong-profile refusal was untyped")

            terminal_evaluation = reopened_history.evaluation
            if terminal_evaluation is not None:
                if terminal_evaluation.selected.n5_result_ref is None:
                    raise AssertionError("candidate experiment selected N5 result ref missing")
                result_ref = terminal_evaluation.selected.n5_result_ref
            elif reopened_history.terminal.terminal_outcome == "candidate_blocked":
                prior = next(
                    (
                        item
                        for item in reversed(
                            reopened_history.origin.candidate_terminal_history_chain
                        )
                        if item.reentry is not None
                    ),
                    None,
                )
                if (
                    reopened_history.terminal.blocker_reason
                    != "candidate_experiment_input_change_not_established"
                    or prior is None
                    or prior.reentry_evaluation is None
                    or prior.reentry.n5_result_ref is None
                    or prior.reentry_evaluation.selected.n5_result_ref
                    != prior.reentry.n5_result_ref
                ):
                    raise AssertionError("candidate experiment prior candidate result ref missing")
                result_ref = prior.reentry.n5_result_ref
                visible_prior = selected_action.prior_candidate_n5_result
                if (
                    visible_prior is None
                    or visible_prior.prior_action_ref != prior.terminal.candidate_action_ref
                    or visible_prior.prior_action_generation != prior.head.action_generation
                    or visible_prior.n5_result.result_body.artifact_ref != result_ref
                ):
                    raise AssertionError("candidate experiment fresh GET omitted prior result")
            else:
                # A blocked basis may still retain the actual candidate-only
                # result in its verified source reentry. It is deliberately
                # not a selected evaluation, but its bytes remain required for
                # exact historical replay and the fresh-reader removal control.
                reentry = reopened_history.reentry
                selected_basis = reopened_history.selected_basis
                if (
                    reopened_history.terminal.terminal_outcome != "candidate_reentry_completed"
                    or selected_basis is None
                    or selected_basis.basis_role != "blocked"
                    or reopened_history.terminal.selected_evaluation is not None
                    or reentry is None
                    or reentry.n5_result_ref is None
                ):
                    raise AssertionError(
                        "candidate experiment blocked reentry N5 result ref missing"
                    )
                result_ref = reentry.n5_result_ref
            result_blob_path, _result_manifest_path = reader_store._paths(
                artifacts.ArtifactID.model_validate(result_ref.artifact_id)
            )
            result_payload = result_blob_path.read_bytes()
            result_mode = result_blob_path.stat().st_mode
            result_digest = hashlib.sha256(result_payload).hexdigest()
            result_blob_path.unlink()
            try:
                missing_result_response = reader.get(path, headers=read_headers())
                permitted_statuses = (
                    {409, 503}
                    if reopened_history.terminal.terminal_outcome == "candidate_blocked"
                    else {409}
                )
                if missing_result_response.status_code not in permitted_statuses:
                    raise AssertionError(
                        "candidate experiment missing selected N5 result did not fail closed: "
                        f"{missing_result_response.status_code} {missing_result_response.text}"
                    )
                missing_result_code = missing_result_response.json().get("code")
                if not isinstance(missing_result_code, str) or not missing_result_code:
                    raise AssertionError("candidate experiment missing-result refusal was untyped")
                if (
                    missing_result_response.status_code == 503
                    and missing_result_code != "candidate_experiment_n5_result_storage_unavailable"
                ):
                    raise AssertionError(
                        "candidate experiment missing-result 503 was misclassified"
                    )
            finally:
                descriptor, restore_name = tempfile.mkstemp(
                    prefix=f"{result_blob_path.name}.restore-", dir=result_blob_path.parent
                )
                with os.fdopen(descriptor, "wb") as restore_stream:
                    restore_stream.write(result_payload)
                    restore_stream.flush()
                    os.fsync(restore_stream.fileno())
                os.chmod(restore_name, result_mode)
                os.replace(restore_name, result_blob_path)
                if hashlib.sha256(result_blob_path.read_bytes()).hexdigest() != result_digest:
                    raise AssertionError(
                        "candidate experiment removal control did not restore bytes"
                    )

            restored_action = read_current_action()
            if (
                restored_action.status != expected_status
                or restored_action.evaluation_disposition != expected_disposition
                or restored_action.selected_evaluation != expected_evaluation
                or restored_action.blocker_reason != expected_reason
                or restored_action.selected_receipt_ref != terminal_ref
            ):
                raise AssertionError("candidate experiment restored result lost positive selection")
            if expected_result_ref is not None:
                restored_result = restored_action.candidate_n5_result
                if restored_result is None or artifacts.artifact_ref_identity_key(
                    restored_result.result_body.artifact_ref
                ) != artifacts.artifact_ref_identity_key(expected_result_ref):
                    raise AssertionError(
                        "candidate experiment restored GET lost exact reentry result"
                    )
            if reopened_history.terminal.terminal_outcome == "candidate_blocked":
                restored_prior = restored_action.prior_candidate_n5_result
                if (
                    restored_prior is None
                    or restored_prior.prior_action_ref != prior.terminal.candidate_action_ref
                    or restored_prior.n5_result.result_body.artifact_ref != result_ref
                ):
                    raise AssertionError("candidate experiment restored GET lost prior result")
            return restored_action


def annual_source_time_limits() -> CandidateAcquisitionTimeLimits:
    """Choose the explicit local worker budget for annual-source evidence replay.

    The annual integration profile includes long reentry and terminal-history
    checks. These limits are test-only and remain independently configurable.
    """
    from polisyos.runtime.quality.acquisition_timing import CandidateAcquisitionTimeLimits

    configured = os.environ.get("POLISYOS_TEST_ANNUAL_SOURCE_TIME_LIMITS")
    if configured is not None:
        return CandidateAcquisitionTimeLimits.model_validate_json(configured)
    return CandidateAcquisitionTimeLimits(
        operation_timeout_seconds=14400.0, reentry_timeout_seconds=5400.0
    )


def run_candidate_experiment_served_execution(
    *,
    values: Mapping[str, object],
    origin: VerifiedCandidateExperimentOrigin,
    request: CandidateExperimentRouteMutationRequest,
    decision_ref: str,
    policy_owner: object,
    monkeypatch: pytest.MonkeyPatch,
    before_first_delivery: Callable[[CandidateExperimentServedExecutionOwner, str], None]
    | None = None,
    recover_worker_crash: bool = False,
    fresh_runtime_recovery: Callable[..., str] | None = None,
    wdi_response_value: float | None = None,
    source_profile: CandidateWDIProfile | None = None,
    wdi_response_bytes: bytes | None = None,
    fresh_reader_observer: Callable[..., None] | None = None,
    current_action_profile_path: Path | None = None,
    expected_admission_phase: Literal["requested", "authorization_refreshed"] = "requested",
    require_new_result: bool = False,
    time_limits: CandidateAcquisitionTimeLimits | None = None,
) -> CandidateExperimentServedExecutionResult:
    """Execute a replayed candidate action through HTTP, the real worker and fresh GET.

    ``before_first_delivery`` runs after the execute POST and its requested head
    have been read back, immediately before the worker claims the queued job.
    Recovery mode is reserved for a test-owned one-shot ``KeyboardInterrupt``
    at a durable writer boundary. ``expected_admission_phase`` explicitly opts
    into a verified pre-effect authorization refresh; ordinary callers continue
    to require the original requested phase. By default, the second delivery reclaims the
    same job through the original service after the first worker lease expires.
    An explicit ``fresh_runtime_recovery`` callback can instead reopen the
    runtime, perform the lease-expired retry there, and return the reclaimed
    job ID.
    """
    from polisyos.core import artifacts
    from polisyos.runtime.http.services.acquisition_action_service import (
        AcquisitionActionService,
        CandidateExperimentRouteExecutionRequest,
        CandidateExperimentRouteProjection,
    )
    from polisyos.runtime.http.services.control.run_lifecycle import ControlPlaneService
    from polisyos.runtime.http.services.control_plane_store import ControlJobRecord
    from polisyos.runtime.quality.acquisition_evaluation import CandidateExperimentTerminalHistory
    from polisyos.runtime.quality.acquisition_route_loop import (
        AcquisitionCandidateExperimentPhaseReceipt,
        AcquisitionCandidateExperimentTerminalReceipt,
    )
    from tests._helpers import acquisition_served_history as served
    from tests._helpers.control_worker import dispatch_one_control_job

    if expected_admission_phase not in {"requested", "authorization_refreshed"}:
        raise ValueError("candidate_experiment_expected_admission_phase_invalid")
    control = values["control"]
    client, trust = values["client"], values["trust"]
    action_service = values["action_service"]
    if type(action_service) is not AcquisitionActionService:
        raise TypeError("candidate_experiment_served_action_service_untyped")
    if type(control) is not ControlPlaneService or action_service.control_service is not control:
        raise TypeError("candidate_experiment_served_control_owner_mismatch")
    if recover_worker_crash and before_first_delivery is None:
        raise ValueError("candidate_experiment_crash_probe_hook_missing")
    if fresh_runtime_recovery is not None and not recover_worker_crash:
        raise ValueError("candidate_experiment_fresh_runtime_recovery_without_crash_probe")

    store = control._artifact_store
    units_before = _standard_invocation_units(control=control, run_id=origin.run_id)
    execute_path = (
        f"/api/v1/runs/{origin.run_id}/candidate-acquisition-experiment/{origin.route_id}/execute"
    )
    execute_route = "/api/v1/runs/{run_id}/candidate-acquisition-experiment/{route_id}/execute"
    get_path = f"/api/v1/runs/{origin.run_id}/candidate-acquisition-experiment"

    def read_headers() -> dict[str, str]:
        return {
            "Authorization": trust.authorization_header("acquisition-operator"),
            "X-Tenant-ID": served.TENANT,
        }

    body = CandidateExperimentRouteExecutionRequest(
        request=request,
        decision_ref=decision_ref,
    ).model_dump(mode="json")
    interrupted_job: ControlJobRecord | None = None
    interrupted_outcome: VerifiedAcquisitionActionOutcome | None = None
    interrupted_units: int | None = None
    interrupted_transport_call_count: int | None = None
    dispatch_failures: list[CandidateExperimentDispatchFailure] = []
    source_basis_preparations: list[CandidateExperimentSourceBasisPreparationObservation] = []
    attempts: tuple[int, ...]

    with candidate_experiment_served_execution_owner(
        action_service=action_service,
        origin=origin,
        policy_owner=policy_owner,
        monkeypatch=monkeypatch,
        wdi_response_value=wdi_response_value,
        source_profile=source_profile,
        wdi_response_bytes=wdi_response_bytes,
        time_limits=time_limits,
    ) as execution_owner:
        response, response_digest = trust.post(
            client,
            execute_path,
            body,
            route=execute_route,
        )
        if response.status_code not in {200, 202}:
            try:
                diagnostic_origin = action_service._resolve_candidate_experiment_origin(
                    tenant_id=origin.tenant_id,
                    cell_id=origin.cell_id,
                    run_id=origin.run_id,
                )
                execution_owner.port.preflight_candidate_experiment(origin=diagnostic_origin)
            except Exception as diagnostic_error:
                raise AssertionError(response.text) from diagnostic_error
            raise AssertionError(response.text)
        response_body = response.json()
        job_id = str(response_body["job_id"])
        expected_job_id = AcquisitionActionService._candidate_experiment_job_id(origin, request)
        if job_id != expected_job_id or response_body.get("authority_decision_ref") != decision_ref:
            raise AssertionError("candidate experiment execute response identity mismatch")

        request_outcomes = _experiment_outcomes(control=control, origin=origin)
        if not request_outcomes or request_outcomes[-1].head.job_id != job_id:
            raise AssertionError("candidate experiment requested head not published")
        request_outcome = request_outcomes[-1]
        request_head = request_outcome.head
        if request_head.action_generation == 1 and not origin.candidate_terminal_history_chain:
            _assert_candidate_experiment_phase_reuse_controls(
                control=control,
                action_service=action_service,
                origin=origin,
                outcome=request_outcome,
                monkeypatch=monkeypatch,
            )
        elif origin.candidate_terminal_history_chain:
            _assert_candidate_experiment_prefix_controls(
                control=control,
                origin=origin,
                outcome=request_outcome,
            )
        admission_receipt = request_outcome.latest_receipt
        if (
            type(admission_receipt) is not AcquisitionCandidateExperimentPhaseReceipt
            or request_head.receipt_phase != expected_admission_phase
            or admission_receipt.receipt_phase != expected_admission_phase
            or admission_receipt.job_id != job_id
            or admission_receipt.action_generation != request_head.action_generation
            or str(admission_receipt.authority_decision_ref.artifact_id) != decision_ref
            or admission_receipt.coarse_phase != "requested"
            or admission_receipt.recovery_state != "none"
            or not request_head.receipt_manifest_profile_sha256
            or not request_outcome.phase_chain
            or request_outcome.phase_chain[-1].receipt_ref != request_head.receipt_ref
            or request_outcome.phase_chain[-1].receipt != admission_receipt
        ):
            raise AssertionError("candidate experiment admitted receipt profile/identity mismatch")

        before_delivery_response = client.get(get_path, headers=read_headers())
        if before_delivery_response.status_code != 200:
            raise AssertionError(before_delivery_response.text)
        before_delivery_projection = CandidateExperimentRouteProjection.model_validate(
            before_delivery_response.json()
        )
        request_action = before_delivery_projection.current_action
        expected_request_ref = artifacts.profile_bound_ref(
            store,
            artifacts.ArtifactRef(
                artifact_id=artifacts.ArtifactID.model_validate(request_head.receipt_ref),
                kind="runtime_quality.acquisition_candidate_experiment_phase_receipt",
                media_type="application/json",
                manifest_profile_sha256=request_head.receipt_manifest_profile_sha256,
            ),
        )
        if (
            request_action.status != "in_progress"
            or request_action.job_id != job_id
            or request_action.receipt_phase != expected_admission_phase
            or request_action.action_generation != request_head.action_generation
            or request_action.selected_receipt_ref != expected_request_ref
            or request_action.selected_receipt_ref.manifest_profile_sha256
            != request_head.receipt_manifest_profile_sha256
        ):
            raise AssertionError("candidate experiment requested head fresh readback mismatch")

        if before_first_delivery is not None:
            before_first_delivery(execution_owner, job_id)

        profiled_current_action = False

        def dispatch_with_execution_observer(dispatch: Callable[[], str]) -> str:
            from polisyos.runtime.quality import (
                acquisition_evaluation_dispatch,
                candidate_source_basis,
            )

            original_execute = execution_owner.port.execute_candidate_experiment
            original_dispatch = (
                acquisition_evaluation_dispatch.dispatch_candidate_experiment_evaluation
            )
            original_prepare_source_basis = (
                candidate_source_basis.prepare_live_candidate_experiment_source_basis_values
            )
            observed_dispatch = _observe_candidate_experiment_dispatch(
                original_dispatch,
                dispatch_failures,
            )
            observed_prepare_source_basis = _observe_candidate_experiment_source_basis_preparation(
                original_prepare_source_basis,
                source_basis_preparations,
            )

            def observe_execute_candidate_experiment(
                *,
                origin: VerifiedCandidateExperimentOrigin,
                action_phase_ref: str,
            ):
                nonlocal profiled_current_action

                from polisyos.runtime.http.services import acquisition_surface_execution
                from polisyos.runtime.quality import (
                    acquisition_unpriced_candidate_policy,
                    candidate_acquisition_action,
                )

                stage_calls: list[CandidateExperimentExecutionStageCall] = []
                origin_head = origin.current_action_head
                origin_head_ref = origin_head.receipt_ref if origin_head is not None else None
                origin_head_phase = origin_head.receipt_phase if origin_head is not None else None
                profile_before_port = None
                if current_action_profile_path is not None:
                    import sys

                    profile_before_port = sys.getprofile()
                original_current_action_stage: object | None = None

                def time_stage(
                    stage_scope: pytest.MonkeyPatch,
                    *,
                    target: object,
                    attribute: str,
                    label: str,
                ) -> None:
                    nonlocal original_current_action_stage

                    original_stage = getattr(target, attribute)
                    if attribute == "_current_candidate_experiment_action":
                        original_current_action_stage = original_stage

                    def observed_stage(*args: object, **kwargs: object):
                        nonlocal profiled_current_action

                        stage_started_wall = perf_counter()
                        stage_started_cpu = process_time()
                        if (
                            current_action_profile_path is not None
                            and attribute == "execute_live_catalog_acquisition"
                            and profiled_current_action
                            and sys.getprofile() is not profile_before_port
                        ):
                            raise AssertionError(
                                "candidate action profiler escaped into catalog execution"
                            )
                        try:
                            if (
                                attribute == "_current_candidate_experiment_action"
                                and current_action_profile_path is not None
                                and not profiled_current_action
                            ):
                                profiled_current_action = True
                                result = _run_current_action_with_profile_best_effort(
                                    lambda: original_stage(*args, **kwargs),
                                    profile_path=current_action_profile_path,
                                )
                            else:
                                result = original_stage(*args, **kwargs)
                        except BaseException as exc:
                            stage_calls.append(
                                CandidateExperimentExecutionStageCall(
                                    stage=label,
                                    elapsed_wall_seconds=(perf_counter() - stage_started_wall),
                                    elapsed_cpu_seconds=process_time() - stage_started_cpu,
                                    raised_type=type(exc).__name__,
                                )
                            )
                            raise
                        stage_calls.append(
                            CandidateExperimentExecutionStageCall(
                                stage=label,
                                elapsed_wall_seconds=perf_counter() - stage_started_wall,
                                elapsed_cpu_seconds=process_time() - stage_started_cpu,
                                raised_type=None,
                            )
                        )
                        return result

                    stage_scope.setattr(target, attribute, observed_stage)

                started_wall = perf_counter()
                started_cpu = process_time()
                with monkeypatch.context() as stages:
                    stage_targets = (
                        (execution_owner.port, "preflight_candidate_experiment"),
                        (
                            candidate_acquisition_action,
                            "_candidate_experiment_source_selection",
                        ),
                        (
                            execution_owner.bridge,
                            "preflight_candidate_experiment_evaluation",
                        ),
                        (
                            candidate_acquisition_action,
                            "_current_candidate_experiment_action",
                        ),
                        (
                            execution_owner.bridge,
                            "prepare_candidate_experiment_source_budget_window",
                        ),
                        (control, "build_candidate_experiment_source_budget_observer"),
                        (execution_owner.port, "_candidate_experiment_binding"),
                        (
                            execution_owner.port,
                            "_current_candidate_experiment_authorization",
                        ),
                        (
                            acquisition_unpriced_candidate_policy,
                            "reconcile_candidate_unpriced_work",
                        ),
                        (execution_owner.port, "_runtime_artifact_store_root"),
                        (execution_owner.port, "_reserve_first_fresh"),
                        (execution_owner.port, "_claim_reserved_binding"),
                        (acquisition_surface_execution, "execute_live_catalog_acquisition"),
                        (execution_owner.bridge, "admit_candidate_experiment"),
                    )
                    for stage_target, attribute in stage_targets:
                        time_stage(
                            stages,
                            target=stage_target,
                            attribute=attribute,
                            label=attribute.removeprefix("_")
                            if attribute.startswith("_")
                            else attribute,
                        )
                    try:
                        result = original_execute(
                            origin=origin,
                            action_phase_ref=action_phase_ref,
                        )
                    except BaseException as exc:
                        execution_owner.execution_calls.append(
                            CandidateExperimentExecutionCall(
                                action_phase_ref=action_phase_ref,
                                origin_head_ref=origin_head_ref,
                                origin_head_phase=origin_head_phase,
                                elapsed_wall_seconds=perf_counter() - started_wall,
                                elapsed_cpu_seconds=process_time() - started_cpu,
                                stage_calls=tuple(stage_calls),
                                exception_chain="".join(
                                    TracebackException.from_exception(
                                        exc,
                                        capture_locals=False,
                                    ).format(chain=True)
                                ),
                            )
                        )
                        raise
                if current_action_profile_path is not None and profiled_current_action:
                    if sys.getprofile() is not profile_before_port:
                        raise AssertionError("candidate action profiler escaped its stage")
                    if (
                        original_current_action_stage is not None
                        and candidate_acquisition_action._current_candidate_experiment_action
                        is not original_current_action_stage
                    ):
                        raise AssertionError("candidate action stage wrapper escaped the port")
                execution_owner.execution_calls.append(
                    CandidateExperimentExecutionCall(
                        action_phase_ref=action_phase_ref,
                        origin_head_ref=origin_head_ref,
                        origin_head_phase=origin_head_phase,
                        elapsed_wall_seconds=perf_counter() - started_wall,
                        elapsed_cpu_seconds=process_time() - started_cpu,
                        stage_calls=tuple(stage_calls),
                        exception_chain=None,
                    )
                )
                return result

            with monkeypatch.context() as observed:
                observed.setattr(
                    execution_owner.port,
                    "execute_candidate_experiment",
                    observe_execute_candidate_experiment,
                )
                observed.setattr(
                    acquisition_evaluation_dispatch,
                    "dispatch_candidate_experiment_evaluation",
                    observed_dispatch,
                )
                observed.setattr(
                    candidate_source_basis,
                    "prepare_live_candidate_experiment_source_basis_values",
                    observed_prepare_source_basis,
                )
                if time_limits is None:
                    return dispatch()
                # The catalog port returns before the terminal owner and head
                # are selected. Observe the complete delivery, not just the port.
                return _dispatch_with_terminal_timing(
                    observed, control_store=control._control_store, dispatch=dispatch
                )

        if recover_worker_crash:
            crashed = False
            try:
                dispatch_with_execution_observer(
                    lambda: _dispatch_crash_probe_once(
                        control=control,
                        expected_job_id=job_id,
                        lease_seconds=10 if fresh_runtime_recovery is not None else 1,
                    )
                )
            except KeyboardInterrupt:
                crashed = True
            if not crashed:
                failed_job = control._control_store.get_job(job_id)
                dispatch_failure_summary = tuple(
                    tuple(
                        {
                            "exception_type": node.exception_type,
                            "code": node.code,
                            "message": node.message[:256],
                            "traceback_tail": tuple(
                                (
                                    frame.filename,
                                    frame.line_number,
                                    frame.function,
                                )
                                for frame in node.traceback_tail[-4:]
                            ),
                        }
                        for node in failure.chain[:4]
                    )
                    for failure in dispatch_failures[-2:]
                )
                execution_call_summary = tuple(
                    {
                        "origin_head_phase": observation.origin_head_phase,
                        "stages": tuple(
                            (stage.stage, stage.raised_type)
                            for stage in observation.stage_calls[-12:]
                        ),
                    }
                    for observation in execution_owner.execution_calls[-3:]
                )
                raise AssertionError(
                    "candidate experiment crash hook did not interrupt delivery; "
                    f"job_state={getattr(failed_job, 'state', 'missing')} "
                    f"attempt={getattr(failed_job, 'attempt', 'missing')} "
                    f"error_code={getattr(failed_job, 'error_code', None)} "
                    f"error_type={getattr(failed_job, 'error_type', None)}; "
                    f"dispatch_failures_total={len(dispatch_failures)} "
                    f"last_failures={dispatch_failure_summary!r}; "
                    f"execution_calls_total={len(execution_owner.execution_calls)} "
                    f"last_calls={execution_call_summary!r}"
                )
            interrupted_job = control._control_store.get_job(job_id)
            if (
                type(interrupted_job) is not ControlJobRecord
                or interrupted_job.state != "running"
                or interrupted_job.attempt != 1
                or interrupted_job.lease_expires_at is None
            ):
                raise AssertionError(
                    f"candidate experiment interrupted job state not preserved: {interrupted_job!r}"
                )
            interrupted_outcomes = _experiment_outcomes(control=control, origin=origin)
            if (
                not interrupted_outcomes
                or interrupted_outcomes[-1].head.job_id != job_id
                or interrupted_outcomes[-1].head.receipt_phase != "candidate_input_reentry_pending"
            ):
                raise AssertionError("candidate experiment crash changed its pending action head")
            interrupted_outcome = interrupted_outcomes[-1]
            interrupted_units = _standard_invocation_units(control=control, run_id=origin.run_id)
            interrupted_transport_call_count = len(execution_owner.transport_calls)
            expiry = interrupted_job.lease_expires_at + timedelta(milliseconds=25)
            if fresh_runtime_recovery is None:
                remaining = (expiry - datetime.now(UTC)).total_seconds()
                if remaining > 0:
                    sleep(remaining)
                dispatched = dispatch_with_execution_observer(
                    lambda: dispatch_one_control_job(
                        store=control._control_store,
                        handler=control._process_control_job,
                        expected_job_id=job_id,
                    )
                )
            else:
                dispatched = fresh_runtime_recovery(
                    control=control,
                    origin=origin,
                    job_id=job_id,
                    interrupted_job=interrupted_job,
                    interrupted_outcome=interrupted_outcome,
                    interrupted_units=interrupted_units,
                    interrupted_transport_call_count=interrupted_transport_call_count,
                    retry_expiry=expiry,
                    execution_owner=execution_owner,
                )
            if dispatched != job_id:
                raise AssertionError("candidate experiment retry did not reclaim requested job")
            attempts = (interrupted_job.attempt, 2)
        else:
            dispatched = dispatch_with_execution_observer(
                lambda: dispatch_one_control_job(
                    store=control._control_store,
                    handler=control._process_control_job,
                    expected_job_id=job_id,
                )
            )
            if dispatched != job_id:
                raise AssertionError("candidate experiment worker did not dispatch requested job")
            attempts = (1,)

        final_job = control._control_store.get_job(job_id)
        if type(final_job) is not ControlJobRecord or final_job.state != "completed":
            observations = execution_owner.execution_calls
            if observations:
                call_details = "\n".join(
                    (
                        f"execute_candidate_experiment call {index}: "
                        f"action_phase_ref={observation.action_phase_ref} "
                        f"origin_head_ref={observation.origin_head_ref} "
                        f"origin_head_phase={observation.origin_head_phase} "
                        f"wall={observation.elapsed_wall_seconds:.6f}s "
                        f"cpu={observation.elapsed_cpu_seconds:.6f}s\n"
                        f"stages: {
                            '; '.join(
                                f'{stage.stage}='
                                f'{stage.elapsed_wall_seconds:.6f}s/'
                                f'{stage.elapsed_cpu_seconds:.6f}cpu'
                                + (f' raised={stage.raised_type}' if stage.raised_type else '')
                                for stage in observation.stage_calls
                            )
                            or 'none'
                        }"
                        + (
                            f"\n{observation.exception_chain.rstrip()}"
                            if observation.exception_chain is not None
                            else " (returned successfully)"
                        )
                    )
                    for index, observation in enumerate(observations, start=1)
                )
            else:
                call_details = "execute_candidate_experiment was not entered"
            job_state = (
                f"job_id={getattr(final_job, 'job_id', job_id)} "
                f"state={getattr(final_job, 'state', 'missing')} "
                f"attempt={getattr(final_job, 'attempt', 'missing')} "
                f"error_code={getattr(final_job, 'error_code', None)} "
                f"error_type={getattr(final_job, 'error_type', None)}"
            )
            raise AssertionError(
                f"candidate experiment worker did not complete: {job_state}\n{call_details}"
                + (f"\ndispatch failures: {dispatch_failures!r}" if dispatch_failures else "")
                + (
                    f"\nsource-basis preparations: {source_basis_preparations!r}"
                    if source_basis_preparations
                    else ""
                )
            )
        if time_limits is not None:
            timing = final_job.progress.get("candidate_acquisition_timing")
            if (
                not isinstance(timing, dict)
                or timing.get("job_id") != job_id
                or timing.get("attempt") != final_job.attempt
                or any(timing.get(k) != v for k, v in time_limits.model_dump().items())
            ):
                raise AssertionError("candidate experiment did not preserve its timing profile")
        if recover_worker_crash and final_job.attempt != 2:
            raise AssertionError("candidate experiment retry did not advance the worker attempt")
        final_outcomes = _experiment_outcomes(control=control, origin=origin)
        if not final_outcomes or final_outcomes[-1].head.job_id != job_id:
            raise AssertionError("candidate experiment terminal head missing")
        final_outcome = final_outcomes[-1]
        terminal_history = final_outcome.candidate_experiment_terminal_history
        if (
            type(final_outcome.latest_receipt) is not AcquisitionCandidateExperimentTerminalReceipt
            or type(terminal_history) is not CandidateExperimentTerminalHistory
            or final_outcome.head.receipt_phase != "terminal"
            or terminal_history.head != final_outcome.head
            or terminal_history.terminal != final_outcome.latest_receipt
        ):
            raise AssertionError("candidate experiment terminal history not established")
        _assert_public_terminal_reader_reopens_source(
            control=control,
            origin=origin,
            head=final_outcome.head,
            monkeypatch=monkeypatch,
        )

        after_response = client.get(get_path, headers=read_headers())
        if after_response.status_code != 200:
            raise AssertionError(after_response.text)
        public_projection = CandidateExperimentRouteProjection.model_validate(after_response.json())
        current_action = public_projection.current_action
        terminal = terminal_history.terminal
        (
            expected_status,
            expected_disposition,
            expected_evaluation,
            expected_blocker_reason,
        ) = _terminal_projection_expectations(terminal_history=terminal_history)
        if (
            current_action.status != expected_status
            or current_action.job_state != "completed"
            or current_action.job_id != job_id
            or current_action.receipt_phase != "terminal"
            or current_action.terminal_outcome != terminal.terminal_outcome
            or current_action.evaluation_disposition != expected_disposition
            or current_action.selected_evaluation != expected_evaluation
            or current_action.blocker_reason != expected_blocker_reason
        ):
            raise AssertionError("candidate experiment fresh terminal GET did not resolve")
        current_action = _read_candidate_experiment_with_reopened_owner(
            control=control,
            trust=trust,
            origin=origin,
            policy_owner=policy_owner,
            terminal_head=final_outcome.head,
            terminal_history=terminal_history,
            monkeypatch=monkeypatch,
            fresh_reader_observer=fresh_reader_observer,
            require_new_result=require_new_result,
        )
        units_after = _standard_invocation_units(control=control, run_id=origin.run_id)
        if recover_worker_crash and units_after != interrupted_units:
            raise AssertionError("candidate experiment retry repeated standard N5 invocations")
        if recover_worker_crash and interrupted_transport_call_count != len(
            execution_owner.transport_calls
        ):
            raise AssertionError("candidate experiment retry repeated source acquisition")

    if recover_worker_crash:
        if interrupted_job is None or interrupted_outcome is None or interrupted_units is None:
            raise AssertionError("candidate experiment interrupted attempt was not captured")
    else:
        interrupted_job = None
        interrupted_outcome = None
        interrupted_units = None

    return CandidateExperimentServedExecutionResult(
        job_id=job_id,
        response_body=response_body,
        response_digest=response_digest,
        request_head=request_head,
        request_projection=request_action,
        final_job=final_job,
        final_outcome=final_outcome,
        terminal_history=terminal_history,
        terminal_ref=terminal_history.terminal_ref,
        current_action=current_action,
        interrupted_job=interrupted_job,
        interrupted_outcome=interrupted_outcome,
        attempts=attempts,
        standard_invocation_units_before=units_before,
        standard_invocation_units_after_interrupted=interrupted_units,
        standard_invocation_units_after=units_after,
        source_basis_preparations=tuple(source_basis_preparations),
        execution_owner=execution_owner,
    )


@contextmanager
def candidate_experiment_served_execution_owner(
    *,
    action_service: AcquisitionActionService,
    origin: VerifiedCandidateExperimentOrigin,
    policy_owner: object,
    monkeypatch: pytest.MonkeyPatch,
    wdi_response_value: float | None = None,
    source_profile: CandidateWDIProfile | None = None,
    wdi_response_bytes: bytes | None = None,
    time_limits: CandidateAcquisitionTimeLimits | None = None,
) -> Iterator[CandidateExperimentServedExecutionOwner]:
    """Install a real WDI port and exact source route for one served experiment.

    The WDI authority, registry, provision, source profile, and candidate policy
    template come from the same test-owned policy issuer. The bridge binds to the
    existing Control, CAS, event, and action-head owners. The supported fixture
    transport supplies a declared synthetic WDI response and rejects external
    network access; this helper does not run N5.
    """
    from polisyos.runtime.http.services.acquisition_action_service import (
        AcquisitionActionService as AcquisitionActionServiceType,
    )
    from polisyos.runtime.http.services.acquisition_surface_execution import (
        WorldBankWDIAcquisitionExecutionPort,
    )
    from polisyos.runtime.http.services.control.run_lifecycle import (
        ControlPlaneService as ControlPlaneServiceType,
    )
    from polisyos.runtime.quality.acquisition_route_loop import (
        VerifiedCandidateExperimentOrigin as VerifiedCandidateExperimentOriginType,
    )
    from polisyos.runtime.quality.acquisition_world_growth import AcquisitionWorldGrowthConfig
    from tests._helpers import lane01_candidate_action_served
    from tests._helpers.lane01_candidate_action_served import _transport

    if type(action_service) is not AcquisitionActionServiceType:
        raise TypeError("candidate_experiment_test_action_service_untyped")
    control = action_service.control_service
    if type(control) is not ControlPlaneServiceType:
        raise TypeError("candidate_experiment_test_control_service_untyped")
    if type(origin) is not VerifiedCandidateExperimentOriginType:
        raise TypeError("candidate_experiment_test_origin_untyped")

    issuer = getattr(policy_owner, "issuer", None)
    template = getattr(policy_owner, "template", None)
    source_profiles = getattr(policy_owner, "source_profiles", None)
    if issuer is None or template is None or source_profiles is None:
        raise TypeError("candidate_experiment_test_policy_owner_incomplete")
    authority = getattr(issuer, "authority", None)
    registry = getattr(issuer, "registry", None)
    issuer_port = getattr(issuer, "port", None)
    if (
        authority is None
        or registry is None
        or type(issuer_port) is not WorldBankWDIAcquisitionExecutionPort
        or issuer_port._authority is not authority
        or issuer_port._registry != registry
        or issuer_port._provision != authority.provision
        or issuer_port._artifact_store is not control._artifact_store
        or issuer_port._executor is not None
        or template.authority_registry_sha256 != registry.content_sha256
        or template.authority_provision_sha256 != authority.provision_content_sha256
    ):
        raise TypeError("candidate_experiment_test_wdi_issuer_owner_mismatch")

    providers = control._registry_providers
    if (
        providers.source_profiles is not source_profiles
        or template not in providers.candidate_unpriced_policy_templates
        or providers.candidate_unpriced_policy_bindings
    ):
        raise ValueError("candidate_experiment_test_policy_owner_not_current")

    bridge = _build_candidate_experiment_world_growth_bridge(
        control_service=control,
        authority=authority,
    )
    port = WorldBankWDIAcquisitionExecutionPort(
        world_growth_bridge=bridge,
        authority=authority,
        registry=registry,
        provision=authority.provision,
        provision_content_sha256=authority.provision_content_sha256,
        runtime_state_root=Path(control._cas_root),
        artifact_store=control._artifact_store,
    )
    previous_execution_port = action_service._execution_port
    previous_production_port = action_service._production_execution_port

    with monkeypatch.context() as scoped:
        if wdi_response_value is not None and wdi_response_bytes is not None:
            raise ValueError("candidate_test_transport_response_inputs_ambiguous")
        if wdi_response_value is not None:
            original_fixture_response = lane01_candidate_action_served.fixture_wdi_response
            scoped.setattr(
                lane01_candidate_action_served,
                "fixture_wdi_response",
                lambda profile: original_fixture_response(profile, value=wdi_response_value),
            )

        bind_candidate_test_execution_port_factory(
            monkeypatch=scoped,
            control_service=control,
            fixture_port=port,
        )
        transport_calls = _transport(
            scoped,
            source_profile=source_profile or lane01_candidate_action_served.UNEMPLOYMENT_PROFILE,
            response_body=wdi_response_bytes,
        )
        try:
            action_service._execution_port = port
            action_service._production_execution_port = port
            from polisyos.runtime.quality.candidate_acquisition_action import (
                _candidate_experiment_source_selection,
            )

            selection = _candidate_experiment_source_selection(bridge, origin)
            if (
                selection.tenant_id != origin.tenant_id
                or selection.cell_id != origin.cell_id
                or selection.run_id != origin.run_id
                or selection.route_id != origin.route_id
                or selection.candidate_digest != origin.policy_scope.candidate_digest
            ):
                raise ValueError("candidate_experiment_test_selection_scope_mismatch")
            bridge.config = AcquisitionWorldGrowthConfig(
                candidate_source_routes=(selection,), candidate_time_limits=time_limits
            )
            yield CandidateExperimentServedExecutionOwner(
                bridge=bridge,
                port=port,
                selection=selection,
                transport_calls=transport_calls,
                execution_calls=[],
            )
        finally:
            action_service._execution_port = previous_execution_port
            action_service._production_execution_port = previous_production_port


def _build_candidate_experiment_world_growth_bridge(
    *,
    control_service: ControlPlaneService,
    authority: CanonicalAcquisitionAuthority,
) -> AcquisitionWorldGrowthBridge:
    """Build the served bridge against its runtime's selected repository root."""
    from polisyos.runtime.quality.acquisition_world_growth import (
        AcquisitionWorldGrowthBridge as Bridge,
    )
    from polisyos.runtime.quality.acquisition_world_growth import (
        AcquisitionWorldGrowthConfig,
    )

    return Bridge(
        config=AcquisitionWorldGrowthConfig(candidate_source_routes=()),
        repo_root=Path(control_service._repo_root).resolve(),
        runtime_root=Path(control_service._cas_root),
        authority=authority,
        artifact_store=control_service._artifact_store,
        event_log=control_service._diagnostic_event_log,
        epoch_deployment=None,
        promotion_runtime=control_service._promotion_runtime,
        cycle_substrate_context_admission_owner=(
            control_service._cycle_substrate_context_admission_owner
        ),
        control_store=control_service._control_store,
        action_head_sink=control_service.acquisition_route_sink,
        source_control_service=control_service,
    )
