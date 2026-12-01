"""Read-time projection for selected, source-bound income histograms."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from polisyos.core.artifacts import (
    ArtifactManifest,
    ArtifactRef,
    CoreJsonReadBoundsRefusalError,
    CoreJsonReadLimits,
    artifact_manifest_profile_sha256,
    artifact_ref_identity_key,
    read_core_json_artifact_bounded,
    validate_core_model_bounded_read,
)
from polisyos.core.contracts import (
    DistributionalHistogramBinPreview,
    DistributionalHistogramPreview,
    SimulationResultRef,
)
from polisyos.core.run.custody import read_runtime_invocation_attempts
from polisyos.foundry.execute import (
    ExecutionSourceAdmissionRefusal,
    ExecutionSourceBoundedReadRefusal,
    admit_execution_source_bounded,
)
from polisyos.ir import DiscreteDistributionSummary
from polisyos.runtime.http.services.adapters.core_run import (
    _terminal_workflow_output_refs,
    load_terminal_core_run_source,
)
from polisyos.scientist import (
    DistributionalIncomeUnit,
    DistributionalMeasurementBasis,
    resolve_distributional_income_unit,
)
from polisyos.scientist.compute import (
    BoundedMethodMetricSourceReader,
    MethodMetricSourceReadBudget,
)
from polisyos.scientist.orchestration.engine import (
    ExperimentState,
    WorkflowReport,
    WorkflowSpec,
    WorkflowStateFinalization,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping
    from pathlib import Path

    from polisyos.core.artifacts import ArtifactStore
    from polisyos.core.run.custody import RunInvocationAttempt
    from polisyos.core.security import AccessScope
    from polisyos.ir.kernel import MoneyUnit
    from polisyos.runtime.http.services.adapters.core_run import TerminalCoreRunSource
    from polisyos.runtime.http.services.run_index import IndexedRunRecord

_DISTRIBUTION_KIND = "ir.discrete_distribution_summary"
_DISTRIBUTION_SCHEMA = "ir.discrete_distribution_summary"
_DISTRIBUTION_SCHEMA_VERSION = "1.0"
_SIMULATION_COMPONENT_ID = "scientist.node_run_simulation@1.0.1"
_DISTRIBUTION_COMPONENT_ID = "scientist.node_run_distributional_analysis@1.0.0"
_SIMULATION_SOURCE_LIMIT = 16 * 1024 * 1024
_OWNER_SOURCE_LIMIT = 16 * 1024 * 1024
_MAX_SUMMARY_BYTES = 2_000_000
_MAX_BIN_COUNT = 256
_MAX_SAFE_INTEGER = 9_007_199_254_740_991


class DistributionalHistogramSourceLimitError(ValueError):
    """A selected histogram read exceeded its explicit bounded profile."""


class DistributionalHistogramOwnerError(ValueError):
    """The indexed run could not be reconciled with its terminal owner proof."""


class _BoundedModelReader:
    """Read a small set of typed Core JSON models under one aggregate byte cap."""

    def __init__(self, store: ArtifactStore, *, max_bytes: int) -> None:
        self._store = store
        self._max_bytes = max_bytes
        self._observed_bytes = 0
        self._loaded: dict[tuple[tuple[str, str, str, str | None], type[object]], object] = {}

    def load(self, model: type[object], ref: ArtifactRef) -> object:
        """Load one exact typed artifact and retain its byte transfer in the cap."""
        key = (artifact_ref_identity_key(ref), model)
        cached = self._loaded.get(key)
        if cached is not None:
            return cached
        remaining = self._max_bytes - self._observed_bytes
        if remaining < 1:
            raise DistributionalHistogramSourceLimitError("owner_source_size_limit")
        limits = CoreJsonReadLimits(
            max_bytes=min(4 * 1024 * 1024, remaining),
            max_depth=64,
            max_elements=200_000,
            max_manifest_bytes=min(512 * 1024, remaining),
        )
        try:
            bounded = read_core_json_artifact_bounded(self._store, ref, limits=limits)
        except CoreJsonReadBoundsRefusalError as exc:
            if exc.limit_name in {"max_bytes", "max_manifest_bytes"}:
                raise DistributionalHistogramSourceLimitError("owner_source_size_limit") from exc
            raise
        observed = bounded.observed_source_bytes
        if type(observed) is not int or observed < 0 or observed > remaining:
            raise DistributionalHistogramSourceLimitError("owner_source_size_limit")
        self._observed_bytes += observed
        value = validate_core_model_bounded_read(model, bounded)
        self._loaded[key] = value
        return value


@dataclass(frozen=True)
class DistributionalHistogramRunOwner:
    """Terminal, tenant-scoped workflow evidence needed by this read projection."""

    terminal: TerminalCoreRunSource
    workflow_spec_ref: ArtifactRef
    workflow_spec: WorkflowSpec
    workflow_report: WorkflowReport
    final_state: ExperimentState
    attempts: tuple[RunInvocationAttempt, ...]
    model_reader: _BoundedModelReader


def load_distributional_histogram_run_owner(
    *,
    store: ArtifactStore,
    core_runs_root: Path,
    indexed_run: IndexedRunRecord,
    expected_scope: AccessScope,
) -> DistributionalHistogramRunOwner:
    """Reconcile a cached run index row with its exact sealed Core workflow output."""
    run_id = indexed_run.run_id
    terminal = load_terminal_core_run_source(
        store=store,
        core_runs_root=core_runs_root,
        run_id=run_id,
    )
    if (
        indexed_run.details.status != "ok"
        or indexed_run.details.tenant_id != expected_scope.tenant_id
        or indexed_run.details.cell_id != expected_scope.cell_id
        or terminal.run_id != run_id
        or terminal.tenant_id != expected_scope.tenant_id
        or terminal.cell_id != expected_scope.cell_id
        or terminal.manifest.status != "ok"
        or terminal.manifest_ref != indexed_run.details.manifest_ref
        or terminal.workflow_finalization_ref is None
    ):
        raise DistributionalHistogramOwnerError("run_owner_identity_mismatch")

    final_state_ref, report_ref, tenant_scope_missing = _terminal_workflow_output_refs(
        store=store,
        run_dir=terminal.run_dir,
        run_id=run_id,
        tenant_id=expected_scope.tenant_id,
        cell_id=expected_scope.cell_id,
        expected_manifest_ref=terminal.manifest_ref,
    )
    if (
        tenant_scope_missing
        or indexed_run.experiment_state_ref != final_state_ref
        or indexed_run.workflow_report_ref != report_ref
        or indexed_run.details.workflow_report_ref != report_ref
    ):
        raise DistributionalHistogramOwnerError("run_terminal_selection_mismatch")

    reader = _BoundedModelReader(store, max_bytes=_OWNER_SOURCE_LIMIT)
    finalization = reader.load(WorkflowStateFinalization, terminal.workflow_finalization_ref)
    if not isinstance(finalization, WorkflowStateFinalization):
        raise DistributionalHistogramOwnerError("workflow_finalization_invalid")
    if (
        finalization.run_id != run_id
        or finalization.final_state_ref != final_state_ref
        or finalization.workflow_spec_ref.manifest_profile_sha256 is None
    ):
        raise DistributionalHistogramOwnerError("workflow_finalization_identity_mismatch")
    workflow_spec = reader.load(WorkflowSpec, finalization.workflow_spec_ref)
    workflow_report = reader.load(WorkflowReport, report_ref)
    final_state = reader.load(ExperimentState, final_state_ref)
    if not all(
        (
            isinstance(workflow_spec, WorkflowSpec),
            isinstance(workflow_report, WorkflowReport),
            isinstance(final_state, ExperimentState),
        )
    ):
        raise DistributionalHistogramOwnerError("workflow_terminal_payload_invalid")
    if (
        workflow_spec.workflow_id != finalization.workflow_id
        or workflow_report.workflow_id != finalization.workflow_id
        or workflow_report.run_id != run_id
        or final_state.run_id != run_id
        or terminal.manifest.outputs.count(final_state_ref) != 1
        or terminal.manifest.outputs.count(report_ref) != 1
    ):
        raise DistributionalHistogramOwnerError("workflow_terminal_identity_mismatch")
    attempts = read_runtime_invocation_attempts(
        store,
        terminal.trace_path,
        run_id=run_id,
        terminal_manifest_ref=terminal.manifest_ref,
        workflow_finalization_ref=terminal.workflow_finalization_ref,
    )
    return DistributionalHistogramRunOwner(
        terminal=terminal,
        workflow_spec_ref=finalization.workflow_spec_ref,
        workflow_spec=workflow_spec,
        workflow_report=workflow_report,
        final_state=final_state,
        attempts=tuple(attempts),
        model_reader=reader,
    )


def distributional_histogram_preview(
    *,
    store: ArtifactStore,
    selected_ref: ArtifactRef,
    selected_manifest: ArtifactManifest,
    expected_scope: AccessScope,
    resolve_run_owner: Callable[[str], DistributionalHistogramRunOwner | None],
) -> DistributionalHistogramPreview:
    """Build a descriptive histogram only from one currently selected run leaf."""
    if (
        selected_ref.kind != _DISTRIBUTION_KIND
        or selected_ref.media_type != "application/json"
        or selected_ref.manifest_profile_sha256 is None
        or selected_manifest.artifact_id != selected_ref.artifact_id
        or selected_manifest.kind != _DISTRIBUTION_KIND
        or selected_manifest.media_type != "application/json"
        or artifact_manifest_profile_sha256(selected_manifest)
        != selected_ref.manifest_profile_sha256
        or selected_manifest.artifact_schema is None
        or selected_manifest.artifact_schema.name != _DISTRIBUTION_SCHEMA
        or selected_manifest.artifact_schema.version != _DISTRIBUTION_SCHEMA_VERSION
    ):
        return _refusal("invalid_source", "measurement_basis_invalid")
    try:
        summary = _load_selected_summary(store, selected_ref)
    except DistributionalHistogramSourceLimitError:
        return _refusal("not_measured", "source_size_limit")
    except (TypeError, ValueError, CoreJsonReadBoundsRefusalError):
        return _refusal("invalid_source", "distribution_bins_invalid")

    raw_basis = summary.metadata.get("measurement_basis")
    if raw_basis is None:
        return _refusal("not_measured", "measurement_basis_absent")
    try:
        basis = DistributionalMeasurementBasis.model_validate(raw_basis)
    except (TypeError, ValueError):
        return _refusal("invalid_source", "measurement_basis_invalid")
    if (
        summary.metadata.get("scope") != "overall"
        or summary.metadata.get("run_id") != basis.run_id
        or summary.metadata.get("distribution_role") != basis.role
        or summary.outcome_name != "income"
        or basis.slot_id != "agents.income"
        or basis.tenant_id != expected_scope.tenant_id
        or basis.cell_id != expected_scope.cell_id
    ):
        return _refusal("invalid_source", "selected_run_identity_mismatch")
    try:
        owner = resolve_run_owner(basis.run_id)
    except DistributionalHistogramSourceLimitError:
        return _refusal("not_measured", "source_size_limit")
    if owner is None:
        return _refusal("not_measured", "selected_run_unavailable")
    if (
        owner.terminal.run_id != basis.run_id
        or owner.terminal.tenant_id != basis.tenant_id
        or owner.terminal.cell_id != basis.cell_id
        or owner.terminal.manifest.tenant_id != basis.tenant_id
        or owner.terminal.manifest.cell_id != basis.cell_id
    ):
        return _refusal("invalid_source", "selected_run_identity_mismatch")

    selected_key = artifact_ref_identity_key(selected_ref)
    if (
        sum(
            artifact_ref_identity_key(ref) == selected_key
            for ref in owner.terminal.manifest.outputs
        )
        != 1
    ):
        return _refusal("invalid_source", "leaf_not_selected_run_output")
    attempt_selection = _select_current_attempts(owner, selected_leaf_ref=selected_ref)
    if isinstance(attempt_selection, DistributionalHistogramPreview):
        return attempt_selection
    simulator, simulation_ref = attempt_selection

    try:
        source_projection = _admit_selected_income_source(
            store=store,
            selected_basis=basis,
            expected_scope=expected_scope,
            owner=owner,
            simulator=simulator,
            selected_simulation_ref=simulation_ref,
        )
    except DistributionalHistogramSourceLimitError:
        return _refusal("not_measured", "source_size_limit")
    except ExecutionSourceBoundedReadRefusal:
        return _refusal("not_measured", "source_size_limit")
    except (ExecutionSourceAdmissionRefusal, TypeError, ValueError):
        return _refusal("invalid_source", "execution_source_not_admitted")
    if source_projection is None:
        return _refusal("not_measured", "outcome_unit_not_established")
    expected_edges, expected_snapshot_ref, unit_id, unit = source_projection
    terminal_selection = owner.final_state.distributional_artifact_selection()
    terminal_leaf = (
        terminal_selection.baseline_income_distribution_ref
        if basis.role == "baseline"
        else terminal_selection.counterfactual_income_distribution_ref
    )
    if not _refs_match(terminal_leaf, selected_ref):
        return _refusal("invalid_source", "leaf_not_selected_run_output")
    if artifact_ref_identity_key(basis.source_snapshot_ref) != artifact_ref_identity_key(
        expected_snapshot_ref
    ):
        return _refusal("invalid_source", "source_snapshot_mismatch")
    if basis.unit_id != unit_id or basis.unit != unit:
        return _refusal("invalid_source", "measurement_basis_invalid")
    if not _exact_input_edges(selected_manifest.inputs, expected_edges):
        return _refusal("invalid_source", "source_edges_invalid")
    if not _valid_distribution_bins(summary):
        return _refusal("invalid_source", "distribution_bins_invalid")

    return DistributionalHistogramPreview(
        measurement_status="measured",
        reason_code="none",
        role=basis.role,
        slot_id=basis.slot_id,
        unit_id=unit_id,
        unit=unit,
        source_snapshot_ref=expected_snapshot_ref,
        sample_size=summary.sample_size,
        weighting_mode=summary.weighting_mode,
        bins=[
            DistributionalHistogramBinPreview(
                lower_edge=item.lower_edge,
                upper_edge=item.upper_edge,
                probability=item.probability,
            )
            for item in summary.bins
        ],
    )


def _load_selected_summary(
    store: ArtifactStore, selected_ref: ArtifactRef
) -> DiscreteDistributionSummary:
    """Read and validate one selected distribution leaf under a fixed cap."""
    try:
        bounded = read_core_json_artifact_bounded(
            store,
            selected_ref,
            limits=CoreJsonReadLimits(
                max_bytes=_MAX_SUMMARY_BYTES,
                max_depth=32,
                max_elements=100_000,
                max_manifest_bytes=512 * 1024,
            ),
        )
    except CoreJsonReadBoundsRefusalError as exc:
        if exc.limit_name in {"max_bytes", "max_manifest_bytes"}:
            raise DistributionalHistogramSourceLimitError("summary_source_size_limit") from exc
        raise
    if bounded.effective_ref != selected_ref:
        raise ValueError("distribution_leaf_profile_mismatch")
    return DiscreteDistributionSummary.model_validate(bounded.value, strict=True)


def _select_current_attempts(
    owner: DistributionalHistogramRunOwner,
    *,
    selected_leaf_ref: ArtifactRef,
) -> tuple[RunInvocationAttempt, ArtifactRef] | DistributionalHistogramPreview:
    """Choose latest simulation and analysis attempts before inspecting status."""
    simulation_nodes = [
        node for node in owner.workflow_spec.nodes if str(node.node_id) == _SIMULATION_COMPONENT_ID
    ]
    analysis_nodes = [
        node
        for node in owner.workflow_spec.nodes
        if str(node.node_id) == _DISTRIBUTION_COMPONENT_ID
    ]
    if len(simulation_nodes) != 1 or len(analysis_nodes) != 1:
        return _refusal("not_measured", "simulation_attempt_not_selected")
    simulation_node = simulation_nodes[0]
    analysis_node = analysis_nodes[0]

    def latest(node_alias: str, component_id: str) -> tuple[int, RunInvocationAttempt] | None:
        selected: list[tuple[int, RunInvocationAttempt]] = []
        for index, attempt in enumerate(owner.attempts):
            if attempt.basis.node_alias != node_alias:
                continue
            if (
                attempt.basis.workflow_spec_ref != owner.workflow_spec_ref
                or attempt.basis.component_id != component_id
            ):
                return None
            selected.append((index, attempt))
        return selected[-1] if selected else None

    simulation_selected = latest(simulation_node.alias, _SIMULATION_COMPONENT_ID)
    analysis_selected = latest(analysis_node.alias, _DISTRIBUTION_COMPONENT_ID)
    if simulation_selected is None:
        return _refusal("not_measured", "simulation_attempt_not_selected")
    if analysis_selected is None:
        return _refusal("not_measured", "distribution_attempt_not_selected")
    simulation_index, simulator = simulation_selected
    analysis_index, analyzer = analysis_selected
    if simulator.outcome is None or simulator.outcome.status != "ok":
        return _refusal("not_measured", "simulation_attempt_not_selected")
    if analyzer.outcome is None or analyzer.outcome.status != "ok":
        return _refusal("not_measured", "distribution_attempt_not_selected")
    if analyzer.outcome_ref is None or analyzer.outcome.outcome_state_ref is None:
        return _refusal("not_measured", "distribution_attempt_not_selected")
    if simulator.outcome_ref is None or simulator.outcome.outcome_state_ref is None:
        return _refusal("not_measured", "simulation_attempt_not_selected")
    if simulation_index >= analysis_index:
        return _refusal("not_measured", "simulation_attempt_not_selected")

    simulation_report = _one_node_report(
        owner.workflow_report,
        alias=simulation_node.alias,
        node_id=str(simulation_node.node_id),
    )
    analysis_report = _one_node_report(
        owner.workflow_report,
        alias=analysis_node.alias,
        node_id=str(analysis_node.node_id),
    )
    if simulation_report is None or not simulation_report[0]:
        return _refusal("not_measured", "simulation_attempt_not_selected")
    if analysis_report is None or not analysis_report[0]:
        return _refusal("not_measured", "distribution_attempt_not_selected")

    try:
        simulator_input_state = owner.model_reader.load(
            ExperimentState, simulator.basis.input_state_ref
        )
        simulator_state = owner.model_reader.load(
            ExperimentState, simulator.outcome.outcome_state_ref
        )
        analysis_input_state = owner.model_reader.load(
            ExperimentState, analyzer.basis.input_state_ref
        )
        analysis_state = owner.model_reader.load(
            ExperimentState, analyzer.outcome.outcome_state_ref
        )
    except DistributionalHistogramSourceLimitError:
        return _refusal("not_measured", "source_size_limit")
    except (TypeError, ValueError):
        return _refusal("invalid_source", "simulation_invocation_not_selected")
    if not all(
        isinstance(item, ExperimentState)
        for item in (
            simulator_input_state,
            simulator_state,
            analysis_input_state,
            analysis_state,
        )
    ):
        return _refusal("invalid_source", "simulation_invocation_not_selected")

    simulation_ref = simulator.outcome.output_refs
    simulation_ref = next(
        (
            ref
            for ref in simulation_ref
            if ref.kind == "foundry.simulation_result" and ref.manifest_profile_sha256 is not None
        ),
        None,
    )
    simulator_selection = simulator_state.distributional_artifact_selection()
    analysis_input_selection = analysis_input_state.distributional_artifact_selection()
    analysis_selection = analysis_state.distributional_artifact_selection()
    terminal_selection = owner.final_state.distributional_artifact_selection()
    baseline_output_ref = analysis_selection.baseline_income_distribution_ref
    counterfactual_output_ref = analysis_selection.counterfactual_income_distribution_ref
    if (
        simulation_ref is None
        or not _contains_ref(simulation_report[1], simulation_ref)
        or simulator_input_state.run_id != owner.terminal.run_id
        or simulator_state.run_id != owner.terminal.run_id
        or analysis_input_state.run_id != owner.terminal.run_id
        or analysis_state.run_id != owner.terminal.run_id
        or not _refs_match(simulator_selection.simulation_result_ref, simulation_ref)
        or not _refs_match(analysis_input_selection.simulation_result_ref, simulation_ref)
        or not _refs_match(terminal_selection.simulation_result_ref, simulation_ref)
    ):
        return _refusal("invalid_source", "simulation_invocation_not_selected")
    if (
        baseline_output_ref is None
        or counterfactual_output_ref is None
        or not _contains_ref(analyzer.outcome.output_refs, baseline_output_ref)
        or not _contains_ref(analyzer.outcome.output_refs, counterfactual_output_ref)
    ):
        return _refusal("not_measured", "distribution_attempt_not_selected")

    baseline_ref = analysis_selection.baseline_income_distribution_ref
    counterfactual_ref = analysis_selection.counterfactual_income_distribution_ref
    if baseline_ref is None or counterfactual_ref is None:
        return _refusal("not_measured", "distribution_attempt_not_selected")
    if (
        baseline_ref.kind != _DISTRIBUTION_KIND
        or baseline_ref.media_type != "application/json"
        or baseline_ref.manifest_profile_sha256 is None
        or counterfactual_ref.kind != _DISTRIBUTION_KIND
        or counterfactual_ref.media_type != "application/json"
        or counterfactual_ref.manifest_profile_sha256 is None
    ):
        return _refusal("invalid_source", "leaf_not_selected_run_output")
    if (
        not _contains_ref(analysis_report[1], baseline_ref)
        or not _contains_ref(analysis_report[1], counterfactual_ref)
        or not _refs_match(terminal_selection.baseline_income_distribution_ref, baseline_ref)
        or not _refs_match(
            terminal_selection.counterfactual_income_distribution_ref, counterfactual_ref
        )
    ):
        return _refusal("not_measured", "distribution_attempt_not_selected")
    if baseline_ref == counterfactual_ref:
        return _refusal("invalid_source", "distribution_bins_invalid")
    if selected_leaf_ref not in (baseline_ref, counterfactual_ref):
        return _refusal("invalid_source", "leaf_not_selected_run_output")
    return simulator, simulation_ref


def _admit_selected_income_source(
    *,
    store: ArtifactStore,
    selected_basis: DistributionalMeasurementBasis,
    expected_scope: AccessScope,
    owner: DistributionalHistogramRunOwner,
    simulator: RunInvocationAttempt,
    selected_simulation_ref: ArtifactRef,
) -> tuple[dict[str, ArtifactRef], ArtifactRef, str, MoneyUnit] | None:
    """Recompute Foundry admission, its current invocation edge, and typed unit."""
    source_budget = MethodMetricSourceReadBudget(
        max_bytes=_SIMULATION_SOURCE_LIMIT,
        max_manifest_bytes=512 * 1024,
    )
    source_reader = BoundedMethodMetricSourceReader(store, source_budget)
    admission = admit_execution_source_bounded(
        store,
        SimulationResultRef.model_validate(selected_simulation_ref.model_dump()),
        reader=source_reader,
    )
    if (
        admission.mode != "single_step_basis"
        or admission.basis is None
        or admission.basis_ref is None
        or admission.simulation_manifest.tenant_context is None
        or admission.simulation_manifest.tenant_context.tenant_id != expected_scope.tenant_id
        or admission.simulation_manifest.tenant_context.cell_id != expected_scope.cell_id
        or admission.simulation_result.state_snapshot_ref is None
        or simulator.outcome_ref is None
    ):
        raise ExecutionSourceAdmissionRefusal("execution_source_not_admitted")
    bounded_registry_reader = source_reader.semantic_input_reader()
    income_unit: DistributionalIncomeUnit | None = resolve_distributional_income_unit(
        bounded_registry_reader, admission.basis
    )
    if not source_budget.source_usage_established:
        raise ExecutionSourceBoundedReadRefusal(
            "execution_source_transfer_usage_not_established",
            observed_bytes=source_budget.observed_bytes,
            limit_bytes=source_budget.max_bytes,
        )
    if income_unit is None:
        return None
    baseline_ref = admission.basis.base_state_snapshot_ref
    simulated_ref = admission.simulation_result.state_snapshot_ref
    if (
        baseline_ref.manifest_profile_sha256 is None
        or simulated_ref.manifest_profile_sha256 is None
    ):
        raise ExecutionSourceAdmissionRefusal("execution_source_selected_snapshot_profile_missing")
    expected_edges = {
        "simulation_result": selected_simulation_ref,
        "baseline_state_snapshot": baseline_ref,
        "simulated_state_snapshot": simulated_ref,
        "execution_input_basis": admission.basis_ref,
        "simulation_invocation_outcome": simulator.outcome_ref,
        "outcome_slot_registry": income_unit.slot_registry_ref,
        "outcome_units_registry": income_unit.units_registry_ref,
    }
    expected_snapshot_ref = baseline_ref if selected_basis.role == "baseline" else simulated_ref
    if selected_basis.run_id != owner.terminal.run_id:
        raise ExecutionSourceAdmissionRefusal("execution_source_run_mismatch")
    return expected_edges, expected_snapshot_ref, income_unit.unit_id, income_unit.unit


def _exact_input_edges(edges: list[object], expected: Mapping[str, ArtifactRef]) -> bool:
    """Require exactly one direct profile-pinned manifest edge for each source role."""
    if len(edges) != len(expected):
        return False
    actual: dict[str, tuple[str, str | None]] = {}
    for edge in edges:
        role = getattr(edge, "role", None)
        artifact_id = getattr(edge, "artifact_id", None)
        profile = getattr(edge, "manifest_profile_sha256", None)
        if (
            not isinstance(role, str)
            or role in actual
            or artifact_id is None
            or not isinstance(profile, str)
        ):
            return False
        actual[role] = (str(artifact_id), profile)
    if actual.keys() != expected.keys():
        return False
    return all(
        actual[role] == (str(ref.artifact_id), ref.manifest_profile_sha256)
        and ref.manifest_profile_sha256 is not None
        for role, ref in expected.items()
    )


def _valid_distribution_bins(summary: DiscreteDistributionSummary) -> bool:
    """Apply the small chart's finite edge, order, count, and probability contract."""
    if (
        len(summary.bins) > _MAX_BIN_COUNT
        or summary.sample_size < 1
        or summary.sample_size > _MAX_SAFE_INTEGER
        or summary.weighting_mode not in {"uniform", "density_ratio"}
        or sum(item.sample_count for item in summary.bins) != summary.sample_size
    ):
        return False
    previous_upper: float | None = None
    probability = 0.0
    for index, item in enumerate(summary.bins):
        if (
            item.index != index
            or not _finite(item.lower_edge)
            or not _finite(item.upper_edge)
            or not _finite(item.probability)
            or item.lower_edge >= item.upper_edge
            or (previous_upper is not None and abs(previous_upper - item.lower_edge) > 1e-9)
        ):
            return False
        previous_upper = item.upper_edge
        probability += item.probability
    return abs(probability - 1.0) <= 1e-6


def _one_node_report(
    report: WorkflowReport,
    *,
    alias: str,
    node_id: str,
) -> tuple[bool, list[ArtifactRef]] | None:
    matches = [record for record in report.nodes if record.alias == alias]
    if len(matches) != 1 or matches[0].node_id != node_id:
        return None
    return matches[0].status == "ok", matches[0].artifacts


def _refs_match(actual: ArtifactRef | None, expected: ArtifactRef) -> bool:
    return actual is not None and artifact_ref_identity_key(actual) == artifact_ref_identity_key(
        expected
    )


def _contains_ref(refs: Iterable[object], expected: ArtifactRef | None) -> bool:
    if expected is None:
        return False
    expected_key = artifact_ref_identity_key(expected)
    return any(
        isinstance(ref, ArtifactRef) and artifact_ref_identity_key(ref) == expected_key
        for ref in refs
    )


def _finite(value: float) -> bool:
    return math.isfinite(value)


def _refusal(
    status: Literal["not_measured", "invalid_source"],
    reason: str,
) -> DistributionalHistogramPreview:
    """Return a strict refusal that withholds every measurement value."""
    return DistributionalHistogramPreview(
        measurement_status=status,
        reason_code=reason,
        role=None,
        slot_id=None,
        unit_id=None,
        unit=None,
        source_snapshot_ref=None,
        sample_size=None,
        weighting_mode=None,
        bins=[],
    )


__all__ = [
    "DistributionalHistogramOwnerError",
    "DistributionalHistogramRunOwner",
    "DistributionalHistogramSourceLimitError",
    "distributional_histogram_preview",
    "load_distributional_histogram_run_owner",
]
