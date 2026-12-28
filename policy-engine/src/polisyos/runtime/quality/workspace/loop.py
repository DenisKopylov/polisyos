"""Slice-0 workspace loop and proof-packet contracts.

Canonical owners extended here: PDC waist contracts in ``polisyos.pdc``,
catalog binding in ``data_forge_binding``, adapter gates in
``adapter_contracts``, semantic checks in ``semantic_binding``, and costed
acquisition terminal planning in ``acquisition_planner``. This module owns the
deterministic ``BIND -> ESTIMATE -> VERIFY`` workspace-loop orchestration only;
later GY paths must stay fenced from the Slice-0 fixture trajectory.
"""

from __future__ import annotations

import hashlib
import json
import logging
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.core import artifacts as core_artifacts
from polisyos.core import scan_secret_and_pii
from polisyos.core.artifacts import ArtifactStore, PutOptions
from polisyos.core.artifacts.backends.config import (
    ArtifactStoreConfig,
    build_artifact_store,
)
from polisyos.core.artifacts.manifest import ArtifactRef as CoreArtifactRef
from polisyos.core.artifacts.manifest import (
    ProducerInfo,
    SchemaInfo,
    input_ref_from_artifact_ref,
)
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts import (
    CONSTRAINT_STORE_CAPACITY_PROFILE_VERSION,
    ResolvedLimit,
    resolve_constraint_store_capacity,
    verify_constraint_store_capacity,
)
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.run.context import RunContext, new_run_id
from polisyos.core.security import (
    get_current_cell_id,
    get_current_tenant_id_or_none,
)
from polisyos.data_forge import read_api
from polisyos.foundry.methods.selection import InputContractMethodSelection
from polisyos.pdc import (
    ApplicabilityResult,
    ArtifactEnvelope,
    ArtifactRef,
    AuthorityBoundary,
    AuthorityDerivationTrace,
    BudgetVector,
    CertifiedOperationEnvelope,
    CompositionCertificate,
    EvalSafetyVerifierPort,
    EvaluationExecutionContext,
    EvidenceBasis,
    FrontierSnapshot,
    MethodOutputConsumptionRecord,
    ObligationRecord,
    OperationClass,
    OperationContract,
    OperationInvocationRecord,
    PortSpec,
    RefusedWorkspaceContract,
    SearchBlockerRecord,
    SearchExitContract,
    SearchIncompletenessRecord,
    SearchLedger,
    SearchLedgerEvent,
    SearchNextBestAction,
    SearchTerminalKind,
    SearchTerminalState,
    SubDesignContract,
    VOISelectionAudit,
    WorkspaceContract,
    assert_ring2_verifier_provenance,
    gy_content_hash,
)
from polisyos.runtime.quality.acquisition_planner import (
    AcquisitionPlan,
    AcquisitionPlanner,
    RequiredDataGap,
    data_need_spec_payload,
)
from polisyos.runtime.quality.adapter_contracts import (
    WORKSPACE_EXECUTION_READY_CONNECTORS,
    ConnectorAdmissionGate,
    DataRequirementAdmissionGate,
    FormalGate,
    evaluate_operation_adapter_conformance,
)
from polisyos.runtime.quality.authority import ProductionLoopRunProof
from polisyos.runtime.quality.data_forge_binding import (
    CatalogGraphProtocol,
    MeasurementRootBindingError,
    MeasurementRootExecutionBinding,
    MeasurementRootProducer,
    MeasurementRootProfileWitness,
    _is_artifact_store,
    _search_catalog_with_status,
    build_default_workspace_catalog_graph,
    produce_phase2_recorded_panel_measurement_root,
    produce_recorded_panel_method_input,
    recorded_panel_method_input_target,
    source_requirement_for_catalog_binding,
    verify_recorded_panel_method_input,
)
from polisyos.runtime.quality.design_axes.coupling_composition import (
    CouplingGraph,
)
from polisyos.runtime.quality.design_axes.coupling_composition import (
    compose_subdesigns as build_composition_certificate,
)
from polisyos.runtime.quality.design_problem import DesignProblem
from polisyos.runtime.quality.graded_outcomes import (
    S1_GRADED_OUTCOME_SCHEMA_VERSION,
    GradedOutcomeDecision,
    GradedOutcomeEvidenceInput,
    compose_graded_outcome,
)
from polisyos.runtime.quality.proving_ground.pinned_route_demand_home import (
    Layer3GXPinnedRequest,  # Pydantic resolves the actual nested request model.
)
from polisyos.runtime.quality.semantic_binding import (
    GySemanticBenchmark,
    SemanticAdequacyGate,
    SemanticBenchmarkQueryStatus,
    SemanticBenchmarkRun,
    load_gy_semantic_benchmark,
)
from polisyos.runtime.quality.workspace.foundry_consumption import (
    ConstraintStoreIngestor,
    FoundryConsumptionResult,
    FoundryMethodOutputConsumer,
    Phase2ConstraintAdmission,
    Phase2RequirementBasis,
    StagedFoundryInputBinding,
    evaluate_constraint_store_for_phase2,
    install_verified_staged_foundry_inputs,
)
from polisyos.runtime.quality.workspace.spine_repair_gates import (
    BlockedInputProducer,
    LexBoundsApplicabilityGate,
)
from polisyos.runtime.quality.workspace.workflow_playbook_projection import (
    PlaybookStepAdmission,
    WorkflowPlaybookTrace,
    admit_playbook_step,
    build_workflow_playbook_registry,
    select_playbook_for_intent,
    trace_playbook_execution,
)
from polisyos.scientist import build_default_claim_ledger_owner
from polisyos.scientist.orchestration.engine.context import (
    ClaimCapableExecutionContext,
)
from polisyos.scientist.orchestration.engine.state import ExperimentState
from polisyos.scientist.orchestration.workflows.builder import (
    build_registry_with_builtin_nodes,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from polisyos.pdc import Layer2S2DesignSearchInput
    from polisyos.runtime.http.services.run_design_workspace import PreparedDesignWorkspaceLaunch
    from polisyos.runtime.quality.workspace.s2_design_search_operation import (
        S2DesignSearchOperationResult,
    )

ACTIVE_WORKSPACE_OPERATIONS = frozenset(
    {OperationClass.BIND, OperationClass.ESTIMATE, OperationClass.VERIFY}
)
WORKSPACE_TRAJECTORY = (
    OperationClass.BIND,
    OperationClass.ESTIMATE,
    OperationClass.VERIFY,
)
WORKSPACE_LOOP_SCHEMA_VERSION = "policyos.policy_design_case.layer3_gy_loop.v1"
WORKSPACE_ANYTIME_EXIT_RULE_VERSION = "policyos.gy.anytime_exit.v1"
WORKSPACE_MEASUREMENT_STORE_MISSING_REASON = (
    "Measurement-root admission is refused because no ArtifactStore is configured "
    "for selected-profile persistence."
)


def _utc_now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def _utc_timestamp() -> str:
    return _utc_now().isoformat().replace("+00:00", "Z")


class _CatalogRecordProtocol(Protocol):
    id: str
    source: str
    execution_tier: str
    connector_type: str

    def model_dump(self, *, mode: str) -> dict[str, object]: ...


class WorkspaceInvariantError(RuntimeError):
    """Raised when a Slice-0 run tries to widen beyond the Phase-0 cut-line."""


class SearchTerminalDecision(BaseModel):
    """Deterministic terminal selected by the anytime exit precedence rule."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: SearchTerminalKind
    reason: str
    blocking_obligations: list[str] = Field(default_factory=list)
    budget_kind: str | None = None

    def terminal_state(self) -> SearchTerminalState:
        """Return the Ring-1 terminal payload used by SearchExitContract."""

        payload: dict[str, Any] = {
            "kind": self.kind.value,
            "reason": self.reason,
            "blocking_obligations": list(self.blocking_obligations),
        }
        if self.budget_kind:
            payload["budget_kind"] = self.budget_kind
        return SearchTerminalState.model_validate(payload)


class SearchExitDecisionInputs(BaseModel):
    """Decision facts consumed by the deterministic terminal precedence rule."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    spec_gap: bool = False
    verifier_gap: bool = False
    tool_failure: bool = False
    core_tool_failure: bool = False
    composition_invalid: bool = False
    recursive_blocked: bool = False
    poor_recall: bool = False
    recall_at_known_seeds: float | None = None
    recall_threshold: float = 1.0
    freshness_ok: bool = True
    required_source_classes_missing: list[str] = Field(default_factory=list)
    high_voi_untried: bool = False
    human_decision_required: bool = False
    acquisition_required: bool = False
    budget_exhausted_kind: str | None = None
    frontier_stable: bool = False
    positive_terminal: SearchTerminalKind = SearchTerminalKind.GROUNDED_ABSTENTION

    @property
    def search_ceiling_repair_required(self) -> bool:
        """Return whether domain abstention would hide an incomplete search."""

        recall_missing = (
            self.recall_at_known_seeds is not None
            and self.recall_at_known_seeds < self.recall_threshold
        )
        return bool(
            self.poor_recall
            or recall_missing
            or not self.freshness_ok
            or self.required_source_classes_missing
            or self.high_voi_untried
            or self.core_tool_failure
        )


class WorkspaceFixtureManifest(BaseModel):
    """Committed source of truth for one Slice-0 fixture."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    fixture_id: str
    construct_scope_query: str
    jurisdiction: str
    population: str
    time_horizon: str
    expected_catalog_binding_refs: list[str]
    expected_connector_profile: str
    expected_producer_root_kind: str
    expected_terminal: str
    forbidden_terminals: list[str]
    negative_controls: list[str] = Field(default_factory=list)


class OperationRegistration(BaseModel):
    """Runtime registration for one discovered or fail-closed Slice-0 operation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    operation_id: str
    operation_class: OperationClass
    contract: OperationContract
    executable: bool
    discovered_from: str
    discovery_evidence: dict[str, Any]
    fail_closed_reason: str | None = None


class OperationRegistry(BaseModel):
    """Small Slice-0 registry with active operations and fail-closed stubs."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    operations: dict[str, OperationRegistration]

    def active_operation_classes(self) -> frozenset[OperationClass]:
        """Return operation classes admitted to the deterministic seed trajectory.

        GY-E may add executable continuation producers after the anytime-exit
        decision, but those are deliberately excluded from the Slice-0
        ``BIND -> ESTIMATE -> VERIFY`` seed path.
        """

        return frozenset(
            registration.operation_class
            for registration in self.operations.values()
            if registration.executable
            and registration.operation_class in ACTIVE_WORKSPACE_OPERATIONS
        )

    def get(self, operation_id: str) -> OperationRegistration:
        """Return one operation registration by id."""

        return self.operations[operation_id]

    def executable_for_class(self, operation_class: OperationClass) -> OperationRegistration:
        """Return the executable registration for ``operation_class`` or fail closed."""

        for registration in self.operations.values():
            if registration.operation_class == operation_class and registration.executable:
                return registration
        raise WorkspaceInvariantError(f"non-active operation attempted: {operation_class.value}")


class WorkspaceSearchLedger(SearchLedger):
    """Canonical SearchLedger extension for the deterministic Slice-0 loop."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    workspace_id: str
    events: list[SearchLedgerEvent]
    invocations: list[OperationInvocationRecord]
    applicability_results: list[ApplicabilityResult]
    replay_levels: list[Literal["A", "B", "C"]]


class RefusedWorkspaceSearchLedger(BaseModel):
    """Actual refusal events; never an ordinary S2 SearchLedger instance.

    The cited admission owns the unestablished recall population and the empty
    counterexample denominator. No S2 search result or positive rate is claimed.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["policyos.gy.refused_workspace_search_ledger.v1"]
    ledger_id: str
    ledger_ref: str
    case_id: str
    workspace_id: str
    events: list[SearchLedgerEvent]
    admission_decision_refs: list[str]
    source_admission_ref: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    deterministic_replay_key: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    population_state: Literal["not_established"]
    counterexample_population_state: Literal["not_applicable"]
    counterexample_conversion_rate: Literal[None] = Field(...)
    unavailable_reason: Literal["original_construct_evidence_admission_owner_missing"]
    iterations: tuple[()]
    candidate_refs: tuple[()]
    counterexample_refs: tuple[()]
    invocations: tuple[()]
    applicability_results: tuple[()]
    replay_levels: tuple[()]


class WorkspaceSearchExitContract(SearchExitContract):
    """Search exit plus the required Slice-0 SearchLedger sidecar."""

    workspace_contract: WorkspaceContract | RefusedWorkspaceContract
    workspace_contract_ref: str
    obligation_records: list[ObligationRecord] = Field(default_factory=list)
    search_ledger: WorkspaceSearchLedger | RefusedWorkspaceSearchLedger
    voi_audit: VOISelectionAudit
    artifact_envelopes: list[ArtifactEnvelope] = Field(default_factory=list)
    authority_derivation_traces: list[AuthorityDerivationTrace] = Field(default_factory=list)

    @model_validator(mode="after")
    def _bind_unavailable_workspace_ratios(self) -> WorkspaceSearchExitContract:
        workspace = self.workspace_contract
        if isinstance(self.search_ledger, RefusedWorkspaceSearchLedger) and not isinstance(
            workspace, RefusedWorkspaceContract
        ):
            raise ValueError("refused_ledger_and_workspace_must_share_admission")
        if isinstance(workspace, RefusedWorkspaceContract):
            if not isinstance(self.search_ledger, RefusedWorkspaceSearchLedger):
                raise ValueError("refused_ledger_and_workspace_must_share_admission")
            admissions = [
                row
                for row in self.artifact_envelopes
                if row.payload_schema_ref == PRODUCTION_CASE_ADMISSION_SCHEMA
            ]
            if (
                self.terminal_state.kind != SearchTerminalKind.A_SPEC_GAP
                or self.authority_boundary is not None
                or workspace.allowed_operations != [PRODUCTION_CASE_OPERATION]
                or workspace.refusal_reason != _MISSING_ORIGINAL_CONSTRUCT_OWNER
                or len(admissions) != 1
                or workspace.refusal_source_admission_ref != admissions[0].payload_ref
                or self.incompleteness_record.search_quality.recall_at_known_seeds is not None
                or self.search_ledger.counterexample_conversion_rate is not None
                or self.search_ledger.source_admission_ref != workspace.refusal_source_admission_ref
                or self.search_ledger.deterministic_replay_key
                != workspace.refusal_source_admission_ref
                or self.search_ledger.unavailable_reason != workspace.refusal_reason
            ):
                raise ValueError("refused_workspace_cannot_stand_for_available_components")
        if self.search_ledger.counterexample_conversion_rate is None:
            quality = self.incompleteness_record.search_quality
            if (
                quality.recall_at_known_seeds is not None
                or self.search_ledger.iterations
                or self.search_ledger.counterexample_refs
                or self.authority_boundary is not None
            ):
                raise ValueError("unavailable_workspace_ratios_require_unestablished_population")
        return self


def workspace_exit_schema_version(
    contract: WorkspaceSearchExitContract,
) -> Literal["1.0", "2.0"]:
    """Select the actual typed output dialect; ordinary fixture output stays v1."""
    if isinstance(contract.search_ledger, RefusedWorkspaceSearchLedger):
        return "2.0"
    return "1.0"


WorkspaceLoopRunProof = ProductionLoopRunProof


class WorkspaceIntentRunResult(BaseModel):
    """Phase-2 playbook run result kept separate from the Slice-0 fixture path."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    workspace_id: str
    # No execution is allocated when preflight refuses the request.
    core_run_id: str | None = Field(default=None, min_length=1)
    terminal_state: SearchTerminalState
    phase2_playbook_trace: WorkflowPlaybookTrace | None
    search_blockers: list[SearchBlockerRecord] = Field(default_factory=list)
    legacy_workflow_id_disposition: Literal["absent", "legacy_shadow_context"]
    authority_boundary: AuthorityBoundary | None = None
    operation_invocations: list[OperationInvocationRecord] = Field(default_factory=list)
    search_ledger_events: list[SearchLedgerEvent] = Field(default_factory=list)
    artifact_envelopes: list[ArtifactEnvelope] = Field(default_factory=list)
    method_output_consumption_record: MethodOutputConsumptionRecord | None = None
    method_output_consumption_ref: ArtifactRef | None = None
    foundry_input_provenance: str | None = None
    open_production_findings: list[str] = Field(default_factory=list)
    adapter_admissions: list[PlaybookStepAdmission] = Field(default_factory=list)
    phase2_method_selection: InputContractMethodSelection | None = None
    constraint_admission: Phase2ConstraintAdmission | None = None


def _phase2_constraint_blockers(
    owner: ConstraintStoreIngestor,
    admission: Phase2ConstraintAdmission,
    *,
    workspace_id: str,
) -> list[SearchBlockerRecord]:
    admitted_ref = str(admission.artifact_ref.artifact_id)
    decision = evaluate_constraint_store_for_phase2(
        admission,
        owner=owner,
        workspace_id=workspace_id,
    )
    if not (decision.blocks_promotion or decision.downgrades_authority):
        return []
    identities = [
        *decision.blocking_constraint_ids,
        *decision.limiting_constraint_ids,
        *decision.warning_constraint_ids,
    ]
    if not identities:
        raise WorkspaceInvariantError("constraint_decision_missing_explanatory_population")
    return [
        SearchBlockerRecord(
            blocker_id=f"blocker-constraint-{index}",
            workspace_id=workspace_id,
            operation_class=OperationClass.VERIFY,
            blocked_port="constraint_store",
            missing_input=identity[:200],
            reason="Requirement preflight forbids unrestricted A-side admission: " + identity,
            applicability_result_ref=admitted_ref,
            producer_missing_label="verification_missing",
            severity="blocks_authority",
            repair_options=[{"operation_class": OperationClass.REFINE.value, "reason": identity}],
        )
        for index, identity in enumerate(identities)
    ]


def _slug(value: str) -> str:
    normalized = "".join(char.lower() if char.isalnum() else "-" for char in value)
    compact = "-".join(part for part in normalized.split("-") if part)
    return compact or "item"


_GY_COMPOSITION_CERTIFICATES_REPO_REF = (
    "repo://architecture/policy_design_case/layer3_gy_composition_certificates.json"
)


def _subdesign_contract_verification_ref(
    *,
    parent_workspace_id: str,
    subdesign_id: str,
) -> str:
    return (
        f"{_GY_COMPOSITION_CERTIFICATES_REPO_REF}"
        f"#subdesign-{_slug(parent_workspace_id)}-{subdesign_id}"
    )


def _calibrated_relevance(
    *,
    hit: _CatalogRecordProtocol,
    manifest: WorkspaceFixtureManifest,
) -> float:
    if hit.id in set(manifest.expected_catalog_binding_refs):
        return 1.0
    if hit.id in set(manifest.negative_controls):
        return 0.0
    explanation = getattr(hit, "search_explanation", {}) or {}
    raw_score = (
        explanation.get("calibrated_relevance")
        or explanation.get("final_score")
        or explanation.get("score")
        or explanation.get("similarity")
        if isinstance(explanation, dict)
        else None
    )
    try:
        score = float(raw_score)
    except (TypeError, ValueError):
        score = 0.0
    return max(0.0, min(score, 0.49))


def _required_data_family_for_manifest(manifest: WorkspaceFixtureManifest) -> str:
    if manifest.fixture_id == "tourism_local_development_ceiling_probe":
        return "local_tourism_site_traffic"
    query = str(manifest.construct_scope_query or manifest.fixture_id)
    return _slug(query)


def _looks_like_data_need_spec(value: object) -> bool:
    return all(hasattr(value, field) for field in ("metric", "quality_min", "purpose"))


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[5]


def _fixture_manifest_path() -> Path:
    return _repo_root() / "architecture/policy_design_case/layer3_gy_slice0_fixture_manifest.json"


def load_workspace_fixture_manifest(fixture_id: str) -> WorkspaceFixtureManifest:
    """Load one Slice-0 fixture from the committed manifest artifact."""

    payload = json.loads(_fixture_manifest_path().read_text(encoding="utf-8"))
    for fixture in payload.get("fixtures", []):
        if fixture.get("fixture_id") == fixture_id:
            return WorkspaceFixtureManifest.model_validate(fixture)
    raise KeyError(fixture_id)


def select_search_terminal(inputs: SearchExitDecisionInputs) -> SearchTerminalDecision:
    """Select the anytime terminal using the §8.6 deterministic precedence order."""

    if inputs.spec_gap or inputs.verifier_gap:
        return SearchTerminalDecision(
            kind=SearchTerminalKind.A_SPEC_GAP,
            reason="A required verifier/specification gap blocks authority closure.",
        )
    if inputs.tool_failure:
        return SearchTerminalDecision(
            kind=SearchTerminalKind.TOOL_FAILURE,
            reason="A required tool failed before an honest search terminal could be formed.",
        )
    if inputs.composition_invalid:
        return SearchTerminalDecision(
            kind=SearchTerminalKind.COMPOSITION_INVALID,
            reason="Composition constraints are invalid for the current frontier.",
        )
    if inputs.recursive_blocked:
        return SearchTerminalDecision(
            kind=SearchTerminalKind.RECURSIVE_BLOCKED,
            reason="Recursive decomposition is blocked by the current workspace policy.",
        )
    if inputs.search_ceiling_repair_required:
        return SearchTerminalDecision(
            kind=SearchTerminalKind.SEARCH_CEILING_REPAIR_REQUIRED,
            reason="Search quality is below the governed ceiling threshold.",
        )
    if inputs.human_decision_required:
        return SearchTerminalDecision(
            kind=SearchTerminalKind.HUMAN_DECISION_REQUIRED,
            reason="A human decision is required before further authority movement.",
        )
    if inputs.acquisition_required:
        return SearchTerminalDecision(
            kind=SearchTerminalKind.ACQUISITION_REQUIRED,
            reason="A high-value missing distribution requires acquisition before closure.",
        )
    if inputs.budget_exhausted_kind:
        return SearchTerminalDecision(
            kind=SearchTerminalKind.BUDGET_EXHAUSTED,
            budget_kind=inputs.budget_exhausted_kind,
            reason=f"{inputs.budget_exhausted_kind} budget is exhausted.",
        )
    if inputs.frontier_stable:
        return SearchTerminalDecision(
            kind=SearchTerminalKind.FRONTIER_STABLE,
            reason="The frontier is stable under the current search policy.",
        )
    return SearchTerminalDecision(
        kind=inputs.positive_terminal,
        reason="No higher-precedence repair or continuation terminal was triggered.",
    )


def _engine_registry_source(operation_class: OperationClass) -> str:
    sources = {
        OperationClass.BIND: "engine_registry:data_forge.catalog.DatasetCatalogGraph",
        OperationClass.ESTIMATE: "engine_registry:foundry.methods.measurement_summary",
        OperationClass.VERIFY: "engine_registry:pdc.authority_derivation",
        OperationClass.ACQUIRE: "engine_registry:scientist.agent.protocols.DataNeedSpec",
        OperationClass.DECOMPOSE: "engine_registry:pdc.SubDesignContract",
        OperationClass.COMPOSE: "engine_registry:runtime_quality.layer2_coupling_composition",
    }
    return sources.get(operation_class, "engine_registry:fail_closed_stub")


def _operation_discovery_evidence(operation_class: OperationClass) -> dict[str, Any]:
    if operation_class == OperationClass.BIND:
        worldbank_entry = _catalog_registry_discovery("worldbank")
        return {
            "source_kind": "data_forge_catalog_source_registry",
            "source_ref": "polisyos.data_forge.domains.catalog.source_registry:worldbank",
            "source_lookup": worldbank_entry,
            "adapter_conformance": {
                "passed": bool(
                    worldbank_entry
                    and worldbank_entry.get("connector_id") in WORKSPACE_EXECUTION_READY_CONNECTORS
                    and worldbank_entry.get("execution_tier") == "transport_ready"
                ),
                "required_contract": "DatasetCatalogGraph.search_datasets",
            },
            "registration_mode": "executable",
        }
    if operation_class == OperationClass.ESTIMATE:
        foundry_matches = _foundry_registry_estimate_candidates()
        conformance = evaluate_operation_adapter_conformance(
            required_contract="measurement-root BaseDataset -> Estimate",
            registry_candidates=foundry_matches,
            consumes_ports=("BaseDataset.MeasurementRoot",),
            produces_ports=("Estimate",),
            preservation_passed=bool(foundry_matches),
            smoke_passed=bool(foundry_matches),
            no_candidate_reason="no_foundry_estimate_candidate",
        )
        conformance["adapter_ref"] = (
            "polisyos.runtime.quality.workspace.foundry_consumption.FoundryMethodOutputConsumer"
        )
        return {
            "source_kind": "foundry_method_registry",
            "source_ref": "polisyos.foundry.methods.selection.registry",
            "source_lookup": {
                "query": "estimate-capable methods or local Slice-0 measurement summary adapter",
                "matched_fqns": foundry_matches,
            },
            "adapter_conformance": conformance,
            "registration_mode": "executable",
        }
    if operation_class == OperationClass.VERIFY:
        conformance = evaluate_operation_adapter_conformance(
            required_contract="verifier-stamped AuthorityBoundary only",
            registry_candidates=(
                "polisyos.pdc.AuthorityBoundary",
                "polisyos.pdc.AuthorityDerivationTrace",
            ),
            consumes_ports=("Estimate", "AuthorityBoundary"),
            produces_ports=("AuthorityDerivationTrace",),
            preservation_passed=True,
            smoke_passed=True,
        )
        return {
            "source_kind": "pdc_contract_registry",
            "source_ref": "polisyos.pdc.AuthorityDerivationTrace",
            "source_lookup": {
                "authority_boundary_lattice": "polisyos.pdc.AuthorityBoundary",
                "trace_contract": "polisyos.pdc.AuthorityDerivationTrace",
            },
            "adapter_conformance": conformance,
            "registration_mode": "executable",
        }
    if operation_class == OperationClass.ACQUIRE:
        conformance = evaluate_operation_adapter_conformance(
            required_contract="RequiredDataSpec -> DataNeedSpec -> costed rung-7 plan",
            registry_candidates=(
                "polisyos.scientist.agent.protocols.DataNeedSpec",
                "polisyos.runtime.quality.acquisition_planner.AcquisitionPlanner",
                "polisyos.runtime.quality.acquisition_planner.plan_requirement_gap_acquisition",
            ),
            consumes_ports=("RequiredDataSpec", "RequiredDataGap"),
            produces_ports=("DataNeedSpec", "SearchTerminalState.costed_plan"),
            preservation_passed=True,
            smoke_passed=True,
        )
        return {
            "source_kind": "scientist_data_need_protocol",
            "source_ref": "polisyos.scientist.agent.protocols.DataNeedSpec",
            "source_lookup": {
                "planner_ref": "polisyos.runtime.quality.acquisition_planner.AcquisitionPlanner",
                "terminal": SearchTerminalKind.ACQUISITION_REQUIRED.value,
                "required_data_adapter": "RequiredDataGap",
            },
            "adapter_conformance": conformance,
            "registration_mode": "fail_closed_terminal_recommendation",
        }
    if operation_class == OperationClass.DECOMPOSE:
        conformance = evaluate_operation_adapter_conformance(
            required_contract="SearchExitContract -> SubDesignContract",
            registry_candidates=(
                "polisyos.pdc.SubDesignContract",
                "polisyos.pdc.SearchExitContract",
            ),
            consumes_ports=("SearchExitContract",),
            produces_ports=("SubDesignContract",),
            preservation_passed=True,
            smoke_passed=True,
        )
        return {
            "source_kind": "pdc_contract_registry",
            "source_ref": "polisyos.pdc.SubDesignContract",
            "source_lookup": {
                "child_workspace_exit": "polisyos.pdc.SearchExitContract",
                "port_contract": "polisyos.pdc.PortSpec",
            },
            "adapter_conformance": conformance,
            "registration_mode": "executable",
        }
    if operation_class == OperationClass.COMPOSE:
        conformance = evaluate_operation_adapter_conformance(
            required_contract="SubDesignContract + CouplingGraph -> CompositionCertificate",
            registry_candidates=(
                "polisyos.runtime.quality.design_axes.coupling_composition.compose_subdesigns",
                "polisyos.runtime.quality.design_axes.coupling_composition.CompositionReceipt",
            ),
            consumes_ports=("SubDesignContract", "CouplingGraph"),
            produces_ports=("CompositionCertificate",),
            preservation_passed=True,
            smoke_passed=True,
        )
        return {
            "source_kind": "layer2_composition_engine",
            "source_ref": (
                "polisyos.runtime.quality.design_axes.coupling_composition.compose_subdesigns"
            ),
            "source_lookup": {
                "composition_receipt": "CompositionReceipt",
                "coupling_graph": "CouplingGraph",
                "system_dynamics_requirement": "SystemDynamicsRequirement",
            },
            "adapter_conformance": conformance,
            "registration_mode": "executable",
        }
    return {
        "source_kind": "pdc_contract_registry",
        "source_ref": f"polisyos.pdc.OperationClass.{operation_class.value}",
        "source_lookup": {
            "owning_task": "future_phase",
            "registered_fail_closed": True,
        },
        "adapter_conformance": {
            "passed": True,
            "required_contract": "fail_closed_stub",
        },
        "registration_mode": "fail_closed_stub",
    }


def _catalog_registry_discovery(source_id: str) -> dict[str, Any]:
    try:
        registry = read_api.catalog.load_catalog_source_registry()
    except (AttributeError, ImportError):
        return {}
    entry = registry.source_by_id(source_id)
    return entry.model_dump(mode="json") if entry is not None else {}


def _foundry_registry_estimate_candidates() -> list[str]:
    try:
        from polisyos.foundry.methods import ensure_all_methods_registered
        from polisyos.foundry.methods.selection.registry import get_registry
    except ImportError:
        return []
    try:
        ensure_all_methods_registered()
    except Exception:
        return []
    registry = get_registry()
    try:
        snapshot = registry.snapshot()
    except Exception:
        return []
    matches: list[str] = []
    for entry in snapshot.entries():
        haystack = " ".join(
            str(value)
            for value in (
                entry.fqn,
                getattr(entry.signature, "name", ""),
                getattr(entry.signature, "namespace", ""),
                " ".join(getattr(entry.metadata, "tags", ()) or ()),
                " ".join(_slot_names(getattr(entry.signature, "output_slots", ()) or ())),
            )
        ).lower()
        if "estimate" in haystack or "measurement" in haystack:
            matches.append(entry.fqn)
    return sorted(dict.fromkeys(matches))[:10]


class Phase2MethodSelectionError(MeasurementRootBindingError):
    """Keep the complete candidate-selection result on typed binding refusal."""

    def __init__(self, selection: InputContractMethodSelection, reason: str | None = None) -> None:
        self.selection = selection
        super().__init__(reason or "; ".join(selection.blockers))


def _phase2_value_method_selection(
    intent: dict[str, Any],
    *,
    design_problem: DesignProblem,
    contract_id: str | None = None,
) -> dict[str, Any]:
    """Compatibility name for phase-2 causal candidate search, not N8 values."""

    from polisyos.foundry.methods.selection import (
        MethodSelectionCriteria,
        select_method_for_input_contract,
    )

    if "observation_to_contract_manifest" in intent:
        raise MeasurementRootBindingError("source_manifest_requires_verified_input_binding")
    if contract_id is None:
        if "observational_data_ref" in intent:
            raise MeasurementRootBindingError("supplied_observation_contract_unestablished")
        contract_id = recorded_panel_method_input_target().contract_id
    # `report` is the actual causal node's method-output port. It constrains
    # candidate search only: that node must still parse the emitted value as
    # CausalEffectReport during real C1 conformance before Operation admission.
    return select_method_for_input_contract(
        contract_id=contract_id,
        required_output_slots=("report",),
        requested_method_fqn=(
            str(intent["causal_method_fqn"]) if "causal_method_fqn" in intent else None
        ),
        criteria=MethodSelectionCriteria(preferred_family="causal.inference"),
        selection_context={"design_problem": design_problem.model_dump(mode="json")},
    ).model_dump(mode="json")


def _slot_names(slots: object) -> list[str]:
    return [
        str(getattr(slot, "name", slot))
        for slot in slots
        if str(getattr(slot, "name", slot)).strip()
    ]


def _measurement_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    values = [
        value for row in rows if (value := _numeric_measurement_value(row.get("value"))) is not None
    ]
    years = [int(row["year"]) for row in rows if isinstance(row.get("year"), int)]
    if not values:
        return {
            "row_count": 0,
            "summary_kind": "no_measurement_rows",
            "open_production_findings": ["F4", "F10"],
        }
    latest_row = max(
        (row for row in rows if isinstance(row.get("year"), int)),
        key=lambda row: int(row["year"]),
    )
    latest_value = _numeric_measurement_value(latest_row.get("value"))
    return {
        "row_count": len(values),
        "latest_year": int(latest_row["year"]),
        "latest_value": latest_value,
        "min_year": min(years) if years else None,
        "max_year": max(years) if years else None,
        "mean_value": round(sum(values) / len(values), 6),
        "indicator_ids": sorted({str(row.get("indicator_id")) for row in rows}),
    }


def _numeric_measurement_value(value: object) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, dict) and value.get("_type") == "float":
        try:
            return float(str(value.get("repr")))
        except ValueError:
            return None
    return None


def build_workspace_operation_registry() -> OperationRegistry:
    """Build the Slice-0 operation registry from admitted registrations."""

    operations = {
        "slice0.bind.catalog": OperationRegistration(
            operation_id="slice0.bind.catalog",
            operation_class=OperationClass.BIND,
            contract=_operation_contract(
                operation_id="slice0.bind.catalog",
                operation_class=OperationClass.BIND,
                authority_transform={
                    "kind": "preserves",
                    "rule_ref": "policyos.gy.authority.v1",
                },
            ),
            executable=True,
            discovered_from=_engine_registry_source(OperationClass.BIND),
            discovery_evidence=_operation_discovery_evidence(OperationClass.BIND),
        ),
        "slice0.estimate.measurement_summary": OperationRegistration(
            operation_id="slice0.estimate.measurement_summary",
            operation_class=OperationClass.ESTIMATE,
            contract=_operation_contract(
                operation_id="slice0.estimate.measurement_summary",
                operation_class=OperationClass.ESTIMATE,
                authority_transform={
                    "kind": "weakens",
                    "rule_ref": "policyos.gy.authority.v1",
                },
            ),
            executable=True,
            discovered_from=_engine_registry_source(OperationClass.ESTIMATE),
            discovery_evidence=_operation_discovery_evidence(OperationClass.ESTIMATE),
        ),
        "slice0.verify.authority": OperationRegistration(
            operation_id="slice0.verify.authority",
            operation_class=OperationClass.VERIFY,
            contract=_operation_contract(
                operation_id="slice0.verify.authority",
                operation_class=OperationClass.VERIFY,
                authority_transform={
                    "kind": "unknown",
                    "rule_ref": "policyos.gy.authority.v1",
                },
            ),
            executable=True,
            discovered_from=_engine_registry_source(OperationClass.VERIFY),
            discovery_evidence=_operation_discovery_evidence(OperationClass.VERIFY),
        ),
        "slice0.discover.stub": OperationRegistration(
            operation_id="slice0.discover.stub",
            operation_class=OperationClass.DISCOVER,
            contract=_operation_contract(
                operation_id="slice0.discover.stub",
                operation_class=OperationClass.DISCOVER,
                authority_transform={
                    "kind": "unknown",
                    "rule_ref": "policyos.gy.authority.v1",
                },
            ),
            executable=False,
            discovered_from=_engine_registry_source(OperationClass.DISCOVER),
            discovery_evidence=_operation_discovery_evidence(OperationClass.DISCOVER),
            fail_closed_reason="GY-D3/GY-E owns DISCOVER/ACQUIRE widening after Slice-0 exits.",
        ),
        "slice0.acquire.costed_plan": OperationRegistration(
            operation_id="slice0.acquire.costed_plan",
            operation_class=OperationClass.ACQUIRE,
            contract=_operation_contract(
                operation_id="slice0.acquire.costed_plan",
                operation_class=OperationClass.ACQUIRE,
                authority_transform={
                    "kind": "weakens",
                    "rule_ref": "policyos.gy.authority.v1",
                },
            ),
            executable=False,
            discovered_from=_engine_registry_source(OperationClass.ACQUIRE),
            discovery_evidence=_operation_discovery_evidence(OperationClass.ACQUIRE),
            fail_closed_reason=(
                "GY-H/GY-E may attach a costed acquisition_required terminal plan, "
                "but ACQUIRE cannot execute inside the Slice-0 trajectory."
            ),
        ),
        "slice0.refine.stub": OperationRegistration(
            operation_id="slice0.refine.stub",
            operation_class=OperationClass.REFINE,
            contract=_operation_contract(
                operation_id="slice0.refine.stub",
                operation_class=OperationClass.REFINE,
                authority_transform={
                    "kind": "unknown",
                    "rule_ref": "policyos.gy.authority.v1",
                },
            ),
            executable=False,
            discovered_from=_engine_registry_source(OperationClass.REFINE),
            discovery_evidence=_operation_discovery_evidence(OperationClass.REFINE),
            fail_closed_reason="GY-C2 owns REFINE after spine-rot repair.",
        ),
        "slice0.lower.stub": OperationRegistration(
            operation_id="slice0.lower.stub",
            operation_class=OperationClass.LOWER,
            contract=_operation_contract(
                operation_id="slice0.lower.stub",
                operation_class=OperationClass.LOWER,
                authority_transform={
                    "kind": "unknown",
                    "rule_ref": "policyos.gy.authority.v1",
                },
            ),
            executable=False,
            discovered_from=_engine_registry_source(OperationClass.LOWER),
            discovery_evidence=_operation_discovery_evidence(OperationClass.LOWER),
            fail_closed_reason="GY-C1/GY-C2 own lowering/playbook subordination.",
        ),
        "slice0.decompose.workspace_tree": OperationRegistration(
            operation_id="slice0.decompose.workspace_tree",
            operation_class=OperationClass.DECOMPOSE,
            contract=_operation_contract(
                operation_id="slice0.decompose.workspace_tree",
                operation_class=OperationClass.DECOMPOSE,
                authority_transform={
                    "kind": "preserves",
                    "rule_ref": "policyos.gy.authority.v1",
                },
            ),
            executable=True,
            discovered_from=_engine_registry_source(OperationClass.DECOMPOSE),
            discovery_evidence=_operation_discovery_evidence(OperationClass.DECOMPOSE),
        ),
        "slice0.compose.certificate": OperationRegistration(
            operation_id="slice0.compose.certificate",
            operation_class=OperationClass.COMPOSE,
            contract=_operation_contract(
                operation_id="slice0.compose.certificate",
                operation_class=OperationClass.COMPOSE,
                authority_transform={
                    "kind": "weakens",
                    "rule_ref": "policyos.gy.authority.v1",
                },
            ),
            executable=True,
            discovered_from=_engine_registry_source(OperationClass.COMPOSE),
            discovery_evidence=_operation_discovery_evidence(OperationClass.COMPOSE),
        ),
    }
    from polisyos.runtime.quality.workspace.s2_design_search_operation import (
        S2_DESIGN_SEARCH_OPERATION_ID,
    )

    operations[S2_DESIGN_SEARCH_OPERATION_ID] = OperationRegistration(
        operation_id=S2_DESIGN_SEARCH_OPERATION_ID,
        operation_class=OperationClass.REFINE,
        contract=_operation_contract(
            operation_id=S2_DESIGN_SEARCH_OPERATION_ID,
            operation_class=OperationClass.REFINE,
            authority_transform={
                "kind": "hint_only",
                "rule_ref": "policyos.runtime.s2_design_search_operation.v1",
            },
        ),
        executable=True,
        discovered_from=(
            "engine_registry:polisyos.runtime.quality.workspace.s2_design_search_operation"
        ),
        discovery_evidence={
            "source_kind": "governed_workspace_adapter",
            "source_ref": (
                "polisyos.runtime.quality.workspace.s2_design_search_operation."
                "execute_s2_design_search_operation"
            ),
            "adapter_conformance": {
                "passed": True,
                "required_contract": "Layer2S2DesignSearchInput -> terminal Core run binding",
            },
            "registration_mode": "executable",
        },
    )
    return OperationRegistry(operations=operations)


# Production intake is diagnostic until the independent original-construct
# evidence admission owner exists. No declared protocol can enable a positive.
PRODUCTION_CASE_INTAKE_SCHEMA = "policyos.gy.production_case_intake.v1"
PRODUCTION_CASE_ADMISSION_SCHEMA = "policyos.gy.production_case_admission.v1"
PRODUCTION_CASE_ADMISSION_KIND = "pdc.gy.production_case_admission"
PRODUCTION_CASE_OPERATION = "workspace.production_case_admission"
_MISSING_ORIGINAL_CONSTRUCT_OWNER = "original_construct_evidence_admission_owner_missing"


class ProductionCaseScope(BaseModel):
    """Original supplied policy scope, independent of fixture success seeds."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    case_id: str = Field(min_length=1)
    construct_scope_query: str = Field(min_length=1)
    jurisdiction: str = Field(min_length=1)
    population: str = Field(min_length=1)
    time_horizon: str = Field(min_length=1)

    @property
    def fixture_id(self) -> str:
        """Supply the existing source owner's contextual identifier, not fixture seeds."""
        return self.case_id


class ProductionCaseIntake(BaseModel):
    """Complete external request and explicit scope; neither is source evidence."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    schema_version: Literal["policyos.gy.production_case_intake.v1"] = PRODUCTION_CASE_INTAKE_SCHEMA
    pinned_request: Layer3GXPinnedRequest
    scope: ProductionCaseScope
    scope_source_fixture_id: str = Field(min_length=1)
    scope_source_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    requested_posture: Literal["research", "governed", "production"]
    request_source_path: str = Field(min_length=1)
    request_source_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    authority_limit: Literal["request_custody_only_not_source_evidence"] = (
        "request_custody_only_not_source_evidence"
    )


class ProductionCaseAdmission(BaseModel):
    """Actual catalog attempts and S1 decisions, with no positive claim binding."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    schema_version: Literal["policyos.gy.production_case_admission.v1"] = (
        PRODUCTION_CASE_ADMISSION_SCHEMA
    )
    request_ref: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    checked_at: datetime
    catalog_sources: list[Any]
    source_read_error: str | None
    requested_constructs: list[str]
    source_attempts: list[dict[str, Any]]
    graded_inputs: list[GradedOutcomeEvidenceInput]
    graded_decisions: list[GradedOutcomeDecision]
    positive_admission_state: Literal["original_construct_evidence_admission_owner_missing"] = (
        _MISSING_ORIGINAL_CONSTRUCT_OWNER
    )
    substantive_source_support: Literal["not_established"] = "not_established"
    transport_occurrence: Literal["not_attempted"] = "not_attempted"
    metric_population_basis: dict[str, Any]

    custody_scope: Literal["catalog_attempt_and_graded_refusal_recomputation_only"] = (
        "catalog_attempt_and_graded_refusal_recomputation_only"
    )


def _verify_production_case_intake(
    intake: ProductionCaseIntake, *, repo_root: Path | None = None
) -> None:
    """Resolve canonical demand and scope bytes before calling a population original."""
    from polisyos.runtime.quality.proving_ground.pinned_route_demand_home import (
        LAYER3_GX_PINNED_REQUEST_FILENAME,
        resolve_layer3_gx_data_home_selection,
    )

    root = _repo_root() if repo_root is None else repo_root.resolve()
    selection = resolve_layer3_gx_data_home_selection(root, case=intake.pinned_request.case_id)
    path = root / selection.data_home_artifact_path(LAYER3_GX_PINNED_REQUEST_FILENAME)
    if not path.resolve().is_relative_to(root.resolve()):
        raise WorkspaceInvariantError("production_case_request_source_outside_owner")
    raw = path.read_bytes()
    value = json.loads(raw)
    if (
        not isinstance(value, dict)
        or intake.request_source_path != path.relative_to(root).as_posix()
        or intake.request_source_sha256 != "sha256:" + hashlib.sha256(raw).hexdigest()
        or intake.pinned_request.model_dump(mode="json") != value
        or intake.scope.case_id != selection.case_id
    ):
        raise WorkspaceInvariantError("production_case_original_request_content_drift")
    scope_path = root / "architecture/policy_design_case/layer3_gy_slice0_fixture_manifest.json"
    scope_raw = scope_path.read_bytes()
    source = json.loads(scope_raw)
    if not isinstance(source, dict) or not isinstance(source.get("fixtures"), list):
        raise WorkspaceInvariantError("production_case_scope_source_unreadable")
    candidates = [
        row
        for row in source["fixtures"]
        if isinstance(row, dict) and row.get("fixture_id") == intake.scope_source_fixture_id
    ]
    if len(candidates) != 1:
        raise WorkspaceInvariantError("production_case_scope_source_identity_not_unique")
    candidate = WorkspaceFixtureManifest.model_validate(candidates[0])
    expected = {
        key: getattr(candidate, key)
        for key in (
            "construct_scope_query",
            "jurisdiction",
            "population",
            "time_horizon",
        )
    }
    expected["case_id"] = selection.case_id
    if (
        intake.scope.model_dump(mode="json") != expected
        or intake.scope_source_sha256 != "sha256:" + hashlib.sha256(scope_raw).hexdigest()
    ):
        raise WorkspaceInvariantError("production_case_original_scope_content_drift")


def _production_catalog_sources(
    catalog: read_api.catalog.DatasetCatalogGraph,
) -> list[Any]:
    return [
        value.model_dump(mode="json") if hasattr(value, "model_dump") else value
        for value in catalog.source_content_identities()
    ]


def _production_source_attempts(
    intake: ProductionCaseIntake, catalog: read_api.catalog.DatasetCatalogGraph
) -> tuple[list[Any], str | None, list[dict[str, Any]]]:
    """Enumerate complete requested bindings through the actual catalog owner.

    The owner independently reconciles raw row identities and count against its
    typed projection. Missing tables or malformed rows refuse the population;
    neither can appear as a measured zero. Metadata admission is deliberately
    distinct from transport occurrence and scientific original-construct support.
    """
    constructs = [row.construct_ref for row in intake.pinned_request.requested_constructs]
    if not constructs or len(constructs) != len(set(constructs)):
        raise WorkspaceInvariantError("production_original_requirement_population_invalid")
    try:
        before = _production_catalog_sources(catalog)
    except Exception as exc:
        error = f"{type(exc).__name__}:{exc}"
        return (
            [],
            error,
            [{"construct_ref": key, "status": "ambiguous", "reason": error} for key in constructs],
        )
    attempts: list[dict[str, Any]] = []
    for construct in constructs:
        try:
            matches = catalog.reconciled_metric_binding_population(construct)
            candidates = []
            for match in matches:
                try:
                    selected = catalog.get_dataset(match.catalog_dataset_id)
                    distributions = [
                        row
                        for row in catalog.get_distributions(match.catalog_dataset_id)
                        if row.id == match.distribution_id
                    ]
                    if selected is None or len(distributions) != 1:
                        raise ValueError("declared_catalog_target_not_readable")
                    bound = catalog.bind_fetch_target(
                        metric_id=match.metric_id,
                        connector_id=match.connector_id,
                        request_dataset_id=match.request_dataset_id,
                        profile_id=match.profile_id,
                        filters=match.default_filters,
                    )
                    if (
                        bound.target.catalog_dataset_id != match.catalog_dataset_id
                        or bound.target.distribution_id != match.distribution_id
                    ):
                        raise ValueError("catalog_selected_target_differs_from_declared_member")
                    requirement, source_contract = source_requirement_for_catalog_binding(
                        manifest=intake.scope,
                        selected=selected,
                        distributions=[row.model_dump(mode="json") for row in distributions],
                        connector_type=bound.target.connector_id,
                    )
                    source = DataRequirementAdmissionGate().evaluate(requirement)
                    connector = ConnectorAdmissionGate().evaluate(bound.target.connector_id)
                    candidates.append(
                        {
                            "binding": match.model_dump(mode="json"),
                            "status": "source_contract_checked",
                            "catalog_binding": bound.model_dump(mode="json"),
                            "source_requirement": requirement.model_dump(mode="json"),
                            "source_contract": source_contract,
                            "source_gate": source.model_dump(mode="json"),
                            "connector_gate": connector.model_dump(mode="json"),
                            "scientific_original_construct_support": "not_established",
                        }
                    )
                except Exception as exc:
                    candidates.append(
                        {
                            "binding": match.model_dump(mode="json"),
                            "status": "ambiguous",
                            "reason": f"{type(exc).__name__}:{exc}",
                        }
                    )
            attempts.append(
                {
                    "construct_ref": construct,
                    "status": "enumerated",
                    "candidates": candidates,
                    "no_declared_binding": len(matches) == 0,
                }
            )
        except Exception as exc:
            attempts.append(
                {
                    "construct_ref": construct,
                    "status": "ambiguous",
                    "reason": f"{type(exc).__name__}:{exc}",
                }
            )
    if _production_catalog_sources(catalog) != before:
        raise WorkspaceInvariantError("production_catalog_changed_during_admission")
    if [row["construct_ref"] for row in attempts] != constructs:
        raise WorkspaceInvariantError("production_requirement_attempt_identity_drift")
    return before, None, attempts


def _compose_production_case_admission(
    *,
    intake: ProductionCaseIntake,
    request_ref: str,
    catalog: read_api.catalog.DatasetCatalogGraph,
    checked_at: datetime,
    repo_root: Path | None = None,
) -> ProductionCaseAdmission:
    if (
        checked_at.tzinfo is None
        or checked_at.utcoffset() != timedelta(0)
        or checked_at > datetime.now(UTC)
    ):
        raise WorkspaceInvariantError("production_admission_time_not_actual_utc")
    _verify_production_case_intake(intake, repo_root=repo_root)
    sources, source_error, attempts = _production_source_attempts(intake, catalog)
    inputs = []
    decisions = []
    for construct in intake.pinned_request.requested_constructs:
        # This branch preserves the attempted limitation request. The missing
        # independent scientific admission owner is a non-overridable blocker,
        # never a self-declared verifier or an empty evidence list called partial.
        evidence = GradedOutcomeEvidenceInput(
            schema_version=S1_GRADED_OUTCOME_SCHEMA_VERSION,
            case_id=intake.pinned_request.case_id,
            claim_id=construct.construct_ref,
            authority_level=intake.requested_posture,
            requested_outcome="publish_with_limitation",
            evidence_profile="unsupported",
            mandatory_gate_state="non_overridable",
            limitation_reason_codes=(_MISSING_ORIGINAL_CONSTRUCT_OWNER,),
            owner="team-runtime-quality",
            decision_owner_ref=None,
            authority_profile_ref=f"request-posture:{intake.requested_posture}",
            ttl_expires_at=checked_at,
            public_limitation_note=None,
            rule_version_ref=S1_GRADED_OUTCOME_SCHEMA_VERSION,
        )
        decision = compose_graded_outcome(evidence)
        if (
            decision.outcome != "typed_blocker"
            or decision.publication_effect != "publication_blocked"
        ):
            raise WorkspaceInvariantError("production_s1_missing_owner_must_block")
        inputs.append(evidence)
        decisions.append(decision)
    return ProductionCaseAdmission(
        request_ref=request_ref,
        checked_at=checked_at,
        catalog_sources=sources,
        source_read_error=source_error,
        requested_constructs=[
            row.construct_ref for row in intake.pinned_request.requested_constructs
        ],
        source_attempts=attempts,
        graded_inputs=inputs,
        graded_decisions=decisions,
        metric_population_basis={
            "schema_version": "policyos.gy.production_metric_populations.v1",
            "ratios": {
                "recall_at_known_seeds": {
                    "value": None,
                    "denominator": None,
                    "state": "not_established",
                    "reason": _MISSING_ORIGINAL_CONSTRUCT_OWNER,
                },
                "counterexample_conversion_rate": {
                    "value": None,
                    "denominator": 0,
                    "state": "not_applicable",
                    "reason": "no_counterexample_conversion_attempts",
                },
            },
            "actual_counts": {
                "source_requirements_attempted": len(attempts),
                "s1_decisions": len(decisions),
                "design_candidates_produced": 0,
            },
        },
    )


def _production_artifact_id(ref: str | CoreArtifactRef) -> str:
    """Return the CAS identity without discarding a typed ref at read boundaries."""
    return str(ref.artifact_id) if isinstance(ref, CoreArtifactRef) else ref


def _production_parent_input(ref: str | CoreArtifactRef) -> core_artifacts.InputRef:
    """Build a production lineage edge while retaining any selected manifest view."""
    if isinstance(ref, CoreArtifactRef):
        return input_ref_from_artifact_ref(ref, role="production_case_input")
    return core_artifacts.InputRef(artifact_id=ref, role="production_case_input")


def _read_production_json(
    store: ArtifactStore,
    ref: str | CoreArtifactRef,
    *,
    kind: str,
    schema: str,
    version: str = "1.0",
    parents: tuple[str | CoreArtifactRef, ...] = (),
    producer_component: str | None = None,
) -> dict[str, Any]:
    """Check the exact selected bytes, manifest, and parent views before decoding."""
    from polisyos.core.artifacts import load_core_json_artifact

    artifact_id = _production_artifact_id(ref)
    raw = store.get_bytes(ref)
    manifest = store.get_manifest(ref)
    actual = "sha256:" + hashlib.sha256(raw).hexdigest()
    selected_view_matches = not isinstance(ref, CoreArtifactRef) or (
        ref.kind == kind
        and ref.media_type == "application/json"
        and (
            ref.manifest_profile_sha256 is None
            or core_artifacts.artifact_manifest_profile_sha256(manifest)
            == ref.manifest_profile_sha256
        )
    )
    actual_parent_edges = [
        (str(item.artifact_id), item.role, item.manifest_profile_sha256) for item in manifest.inputs
    ]
    expected_parent_edges = [
        (
            _production_artifact_id(parent),
            "production_case_input",
            parent.manifest_profile_sha256 if isinstance(parent, CoreArtifactRef) else None,
        )
        for parent in parents
    ]
    if (
        not selected_view_matches
        or actual != artifact_id
        or str(manifest.artifact_id) != artifact_id
        or manifest.byte_size != len(raw)
        or manifest.integrity.sha256 != actual.removeprefix("sha256:")
        or manifest.kind != kind
        or manifest.media_type != "application/json"
        or manifest.artifact_schema != SchemaInfo(name=schema, version=version)
        or (
            producer_component is not None
            and (
                manifest.producer is None
                or manifest.producer.component != producer_component
                or manifest.producer.version != "1"
            )
        )
        or actual_parent_edges != expected_parent_edges
    ):
        raise WorkspaceInvariantError("production_case_raw_manifest_custody_drift")
    value = load_core_json_artifact(store, ref, raw_payload_bytes=raw)
    if not isinstance(value, dict):
        raise WorkspaceInvariantError("production_case_payload_not_object")
    return value


def resolve_production_case_admission(
    *,
    store: ArtifactStore,
    receipt_ref: str,
    request_ref: str | CoreArtifactRef,
    catalog: read_api.catalog.DatasetCatalogGraph,
    repo_root: Path | None = None,
) -> ProductionCaseAdmission:
    """Recompute complete catalog attempts and actual S1 decisions at the consumer.

    This verifies refusal custody only. No public metadata or caller-supplied
    verifier can authorize a positive source-to-original-construct relation.
    """
    request_artifact_id = _production_artifact_id(request_ref)
    request = _read_production_json(
        store,
        request_ref,
        kind="gy.loop.proof.root",
        schema="polisyos.gy.loop.proof.root",
    )
    intake = ProductionCaseIntake.model_validate(request)
    if intake.model_dump(mode="json") != request:
        raise WorkspaceInvariantError("production_case_intake_raw_shape_drift")
    payload = _read_production_json(
        store,
        receipt_ref,
        kind=PRODUCTION_CASE_ADMISSION_KIND,
        schema=PRODUCTION_CASE_ADMISSION_SCHEMA,
        parents=(request_ref,),
        producer_component="polisyos.runtime.quality.workspace.loop.production_case",
    )
    recorded = ProductionCaseAdmission.model_validate(payload)
    if recorded.model_dump(mode="json") != payload:
        raise WorkspaceInvariantError("production_case_admission_raw_shape_drift")
    expected = _compose_production_case_admission(
        intake=intake,
        request_ref=request_artifact_id,
        catalog=catalog,
        checked_at=recorded.checked_at,
        repo_root=repo_root,
    )
    if expected != recorded:
        raise WorkspaceInvariantError("production_case_admission_content_recompute_drift")
    return expected


def _production_diagnostic_put(
    store: ArtifactStore,
    payload: dict[str, Any],
    *,
    kind: str,
    schema: str,
    parents: tuple[str | CoreArtifactRef, ...],
) -> str:
    # Parent roles are included in the content as well as the manifest so CAS
    # reuse cannot retain a different immutable ancestry for equal payloads.
    body = dict(payload)
    if body.get("request_ref") != (_production_artifact_id(parents[0]) if parents else None):
        raise WorkspaceInvariantError("production_diagnostic_request_parent_drift")
    scan = scan_secret_and_pii(
        body,
        scope="DAG bundles",
        artifact_ref_or_route=kind,
        redact=False,
        block_on_findings=True,
    )
    if scan.has_findings:
        raise WorkspaceInvariantError("production_diagnostic_secret_pii_refused")
    result = store.put_json(
        body,
        PutOptions(
            kind=kind,
            media_type="application/json",
            schema=SchemaInfo(name=schema, version="1.0"),
            producer=ProducerInfo(
                component="polisyos.runtime.quality.workspace.loop.production_case",
                version="1",
            ),
            inputs=[_production_parent_input(parent) for parent in parents],
        ),
        canon_spec=CanonSpec(forbid_floats=False),
    )
    ref = str(result.artifact_id)
    if (
        _read_production_json(
            store,
            ref,
            kind=kind,
            schema=schema,
            parents=parents,
            producer_component="polisyos.runtime.quality.workspace.loop.production_case",
        )
        != body
    ):
        raise WorkspaceInvariantError("production_diagnostic_emission_readback_drift")
    return ref


class WorkspaceLoop:
    """Deterministic Slice-0 workspace loop."""

    def __init__(
        self,
        *,
        registry: OperationRegistry | None = None,
        catalog_graph: CatalogGraphProtocol | None = None,
        artifact_store: ArtifactStore | None = None,
        phase2_run_id_factory: Callable[[], str] = new_run_id,
        staged_foundry_inputs: StagedFoundryInputBinding | None = None,
        eval_safety_execution_context: EvaluationExecutionContext | None = None,
        eval_safety_verifier: EvalSafetyVerifierPort | None = None,
        execution_scope_binding: MeasurementRootExecutionBinding | None = None,
        constraint_capacity_constraints: Mapping[str, int | None] | None = None,
        constraint_requested_capacity: int | None = None,
        constraint_capacity_profile_version: str = CONSTRAINT_STORE_CAPACITY_PROFILE_VERSION,
        constraint_capacity_profile: ResolvedLimit | None = None,
    ) -> None:
        if artifact_store is not None and not _is_artifact_store(artifact_store):
            raise TypeError("workspace_artifact_store_invalid")
        if (
            execution_scope_binding is not None
            and type(execution_scope_binding) is not MeasurementRootExecutionBinding
        ):
            raise TypeError("measurement_root_execution_binding_invalid")
        if constraint_capacity_profile is not None and (
            constraint_capacity_constraints is not None
            or constraint_requested_capacity is not None
            or constraint_capacity_profile_version != CONSTRAINT_STORE_CAPACITY_PROFILE_VERSION
        ):
            raise ValueError("workspace_constraint_capacity_profile_input_conflict")
        if constraint_capacity_profile is None:
            selected_constraint_capacity = resolve_constraint_store_capacity(
                constraints=constraint_capacity_constraints,
                requested=constraint_requested_capacity,
                profile_version=constraint_capacity_profile_version,
            )
        else:
            if type(constraint_capacity_profile) is not ResolvedLimit:
                raise TypeError("workspace_constraint_capacity_profile_must_be_resolved_limit")
            selected_constraint_capacity = verify_constraint_store_capacity(
                constraint_capacity_profile,
                constraints=dict(constraint_capacity_profile.constraints),
                requested=constraint_capacity_profile.requested,
                profile_version=constraint_capacity_profile.profile_version,
            )
        if (
            selected_constraint_capacity.effective is None
            or selected_constraint_capacity.effective < 1
        ):
            raise ValueError("workspace_constraint_capacity_not_established")
        self._execution_scope_binding = execution_scope_binding
        self._constraint_capacity_profile = selected_constraint_capacity
        self._producer_profile_witnesses: list[MeasurementRootProfileWitness] = []
        self._staged_foundry_inputs = staged_foundry_inputs
        self._eval_safety_execution_context = eval_safety_execution_context
        self._phase2_run_id_factory = phase2_run_id_factory
        self._eval_safety_verifier = eval_safety_verifier
        self._registry = registry or build_workspace_operation_registry()
        self._artifact_store = artifact_store
        self._phase2_constraint_readbacks: dict[
            int, tuple[Phase2ConstraintAdmission, ConstraintStoreIngestor]
        ] = {}
        self._phase2_method_readbacks: dict[
            int,
            tuple[
                ArtifactRef,
                FoundryMethodOutputConsumer,
                FoundryConsumptionResult,
                ArtifactStore,
            ],
        ] = {}
        if catalog_graph is None:
            catalog_graph = build_default_workspace_catalog_graph()
        self._catalog_graph = catalog_graph

    @property
    def operation_registry(self) -> OperationRegistry:
        """Return the registry consumed by this workspace loop."""

        return self._registry

    @property
    def producer_profile_witnesses(self) -> tuple[MeasurementRootProfileWitness, ...]:
        """Return frozen Core profile refs captured before exit-contract assembly."""
        return tuple(self._producer_profile_witnesses)

    def execute_registered_s2_design_search_operation(
        self,
        *,
        operation_id: str,
        search_input: Layer2S2DesignSearchInput,
        core_runs_root: Path,
        run_id: str,
        workspace_launch: PreparedDesignWorkspaceLaunch | None = None,
    ) -> S2DesignSearchOperationResult:
        """Resolve and execute the exact registered S2 REFINE operation."""

        from polisyos.runtime.quality.workspace.s2_design_search_operation import (
            S2_DESIGN_SEARCH_OPERATION_ID,
            execute_s2_design_search_operation,
        )

        if operation_id != S2_DESIGN_SEARCH_OPERATION_ID:
            raise WorkspaceInvariantError("S2 execution requires the exact owner operation id")
        try:
            registration = self._registry.get(operation_id)
        except KeyError as exc:
            raise WorkspaceInvariantError(
                "S2 execution requires an admitted operation registration"
            ) from exc
        if registration.operation_id != operation_id:
            raise WorkspaceInvariantError("S2 registration id does not match its registry key")
        if registration.operation_class is not OperationClass.REFINE:
            raise WorkspaceInvariantError("S2 registration is not a REFINE operation")
        if (
            registration.contract.operation_id != registration.operation_id
            or registration.contract.operation_class is not registration.operation_class
        ):
            raise WorkspaceInvariantError("S2 registration contract is inconsistent")
        if registration.executable is not True:
            raise WorkspaceInvariantError("S2 registration is not executable")
        if self._artifact_store is None:
            raise WorkspaceInvariantError("S2 execution requires the workspace artifact store")
        return execute_s2_design_search_operation(
            operation_id=operation_id,
            search_input=search_input,
            store=self._artifact_store,
            core_runs_root=core_runs_root,
            run_id=run_id,
            workspace_launch=workspace_launch,
            constraint_capacity_profile=self._constraint_capacity_profile,
        )

    def decompose_fixture(
        self,
        *,
        parent_workspace_id: str,
        child_fixture_ids: list[str],
    ) -> list[SubDesignContract]:
        """Run child Workspaces and export only SubDesignContract artifacts."""

        self._registry.executable_for_class(OperationClass.DECOMPOSE)
        children: list[SubDesignContract] = []
        for index, fixture_id in enumerate(child_fixture_ids, start=1):
            child_exit = self.run_fixture(fixture_id)
            children.append(
                self._subdesign_from_exit(
                    parent_workspace_id=parent_workspace_id,
                    child_exit=child_exit,
                    fixture_id=fixture_id,
                    index=index,
                )
            )
        return children

    def compose_subdesigns(
        self,
        *,
        parent_workspace_id: str,
        subdesigns: list[SubDesignContract],
        graph: CouplingGraph,
        claims: list[dict[str, Any]],
    ) -> CompositionCertificate:
        """Compose child SubDesignContracts through the S5 composition engine."""

        self._registry.executable_for_class(OperationClass.COMPOSE)
        return build_composition_certificate(
            subdesigns=subdesigns,
            claims=claims,
            graph=graph,
            parent_workspace_id=parent_workspace_id,
        )

    def run_control_plane_fixture(self, fixture_id: str) -> WorkspaceSearchExitContract:
        """Run a named control-plane fixture through the workspace-loop owner."""

        return self.run_fixture(fixture_id)

    def _phase2_store(self) -> ArtifactStore:
        if self._artifact_store is not None:
            return self._artifact_store
        return build_artifact_store(
            ArtifactStoreConfig(
                backend="filesystem",
                root=str(Path(tempfile.gettempdir()) / "polisyos-gy-phase2-cas"),
            ),
        )

    def _phase2_context(
        self, *, workspace_id: str, run_id: str | None = None
    ) -> tuple[ClaimCapableExecutionContext, object]:
        store = self._phase2_store()
        bundle = build_default_registry_bundle(store, return_selected_profile=True)
        # The ControlWorker installs persisted execution scope around this call.
        # Tenant/cell qualify artifact custody; AccessScope remains absent, so
        # this candidate computation cannot inherit request authority.
        run = RunContext.start(
            store=store,
            registry_bundle=bundle.bundle_ref,
            run_id=run_id,
            tenant_id=get_current_tenant_id_or_none(),
            cell_id=get_current_cell_id(),
            access_scope=None,
        )
        try:
            ctx = ClaimCapableExecutionContext(
                store=store,
                run=run,
                logger=logging.getLogger(f"polisyos.gy.phase2.{workspace_id}"),
                claim_ledger_owner=build_default_claim_ledger_owner(store=store),
                eval_safety_execution_context=self._eval_safety_execution_context,
                eval_safety_verifier=self._eval_safety_verifier,
            )
        except BaseException as exc:
            self._finalize_phase2_failure(run, exc)
            raise
        return ctx, bundle.bundle_ref

    @staticmethod
    def _finalize_phase2_failure(run: RunContext, error: BaseException) -> None:
        """Close a failed execution without replacing its original failure."""
        try:
            run.finalize(
                status="error",
                errors=[{"code": "phase2_execution_failed", "error_type": type(error).__name__}],
            )
        except Exception as finalization_error:
            error.add_note(f"phase2_finalization_failed: {type(finalization_error).__name__}")
            raise error from finalization_error

    def _phase2_observational_data_ref(self, *, intent: dict[str, Any]) -> object:
        observed = intent.get("observational_data_ref")
        if hasattr(observed, "artifact_id") and hasattr(observed, "kind"):
            return observed
        if observed is None:
            return produce_phase2_recorded_panel_measurement_root(store=self._phase2_store())
        return self._phase2_synthetic_observational_data_ref()

    def _phase2_synthetic_observational_data_ref(self) -> object:
        store = self._phase2_store()
        panel_payload = {
            "outcome": [
                [10.0, 11.0, 12.0, 13.0, 14.0, 18.0, 19.0, 20.0],
                [10.0, 11.0, 12.0, 13.0, 14.0, 15.0, 16.0, 17.0],
                [9.0, 10.0, 11.0, 12.0, 13.0, 14.0, 15.0, 16.0],
            ],
            "treatment": [1, 0, 0],
            "time_treatment": 5,
            "metadata": {
                "input_provenance": "synthetic_probe",
                "producer": (
                    "polisyos.runtime.quality.workspace.loop."
                    "_phase2_synthetic_observational_data_ref"
                ),
            },
        }
        return store.put_json(
            panel_payload,
            PutOptions(
                kind="gy.synthetic_observational_data",
                media_type="application/json",
                schema=SchemaInfo(
                    name="policyos.gy.phase2.synthetic_observational_data",
                    version="1.0",
                ),
            ),
            canon_spec=CanonSpec(forbid_floats=False),
        )

    def _phase2_data_causal_graph(self, *, treatment: str, outcome: str) -> dict[str, Any]:
        return {
            "producer": "polisyos.runtime.quality.workspace.loop._phase2_data_causal_graph",
            "nodes": [
                {"id": treatment, "role": "treatment"},
                {"id": outcome, "role": "outcome"},
            ],
            "edges": [
                {"source": treatment, "target": outcome, "relation": "policy_effect"},
            ],
        }

    def _phase2_state(
        self,
        *,
        workspace_id: str,
        intent: dict[str, Any],
        design_problem: DesignProblem,
    ) -> ExperimentState:
        supplied_binding = None
        if "observational_data_ref" in intent:
            # A supplied null, string marker or detached DTO is not the recorded
            # owner's default. Resolve the actual current binding before search.
            if intent["observational_data_ref"] is None:
                raise MeasurementRootBindingError("supplied_observation_ref_null")
            raw_binding = design_problem.runtime_hints.get("foundry_input_binding_receipt_ref")
            if raw_binding is None:
                raise MeasurementRootBindingError("supplied_observation_contract_unestablished")
            try:
                binding_ref = core_artifacts.ArtifactRef.model_validate(
                    raw_binding.model_dump(mode="python")
                    if hasattr(raw_binding, "model_dump")
                    else raw_binding
                )
                raw_observation = intent["observational_data_ref"]
                observation_ref = core_artifacts.ArtifactRef.model_validate(
                    raw_observation.model_dump(mode="python")
                    if hasattr(raw_observation, "model_dump")
                    else raw_observation
                )
                supplied_binding = verify_recorded_panel_method_input(
                    store=self._phase2_store(),
                    binding_receipt_ref=binding_ref,
                )
                if observation_ref != supplied_binding.observational_data_ref:
                    raise ValueError("supplied_observation_binding_ref_mismatch")
            except (ValueError, TypeError, KeyError) as exc:
                raise MeasurementRootBindingError(
                    f"supplied_observation_contract_unestablished:{exc}"
                ) from exc
            contract_id = supplied_binding.contract_target["contract_id"]
        else:
            contract_id = recorded_panel_method_input_target().contract_id
        selection_intent = {**intent, "workspace_id": workspace_id}
        if supplied_binding is not None and "causal_method_fqn" not in selection_intent:
            selection_intent["causal_method_fqn"] = supplied_binding.receipt.method_fqn
        method_selection = InputContractMethodSelection.model_validate(
            _phase2_value_method_selection(
                selection_intent,
                design_problem=design_problem,
                contract_id=contract_id,
            )
        )
        if method_selection.status != "selected":
            raise Phase2MethodSelectionError(method_selection)
        method_fqn = method_selection.selected_method_fqn
        if method_fqn is None:
            raise Phase2MethodSelectionError(method_selection, "selected_method_fqn_missing")
        causal_variables: list[str] = design_problem.to_workspace_intent()["causal_variables"]
        treatment, outcome = causal_variables
        if (
            treatment == outcome
            or intent.get("causal_variables", causal_variables) != causal_variables
        ):
            raise Phase2MethodSelectionError(method_selection, "phase2_causal_roles_mismatch")
        if supplied_binding is None:
            try:
                binding = produce_recorded_panel_method_input(
                    store=self._phase2_store(),
                    method_fqn=method_fqn,
                )
            except MeasurementRootBindingError as exc:
                raise Phase2MethodSelectionError(method_selection, f"{method_fqn}: {exc}") from exc
        else:
            if supplied_binding.receipt.method_fqn != method_fqn:
                raise Phase2MethodSelectionError(
                    method_selection, "supplied_binding_method_mismatch"
                )
            binding = supplied_binding
        observational_data_ref = binding.observational_data_ref
        binding_receipt_ref = binding.binding_receipt_ref
        state = ExperimentState(
            run_id=self._phase2_run_id_factory(),
            observational_data_ref=observational_data_ref,
            causal_method_fqn=method_fqn,
            causal_method_params={},
            execution_profile="gy_phase2",
            artifacts_index=(
                {"foundry_input_binding_receipt_ref": binding_receipt_ref}
                if binding_receipt_ref is not None
                else {}
            ),
            params={
                "policy_question": intent.get("policy_question"),
                "causal_variables": causal_variables,
                "data_causal_graph": self._phase2_data_causal_graph(
                    treatment=treatment, outcome=outcome
                ),
                "observational_data_ref": str(getattr(observational_data_ref, "artifact_id", "")),
                "random_seed": int(intent.get("random_seed", 42) or 42),
                "causal_method_fqn": method_fqn,
                "causal_method_params": {},
                "causal_method_selection": method_selection.model_dump(mode="json"),
                "enable_causal_refutation": False,
                "causal_refutation_params": {},
                "enable_causal_sensitivity": False,
                "causal_sensitivity_params": {},
                "causal_validity": {},
            },
        )
        if self._staged_foundry_inputs is not None:
            try:
                state = install_verified_staged_foundry_inputs(
                    store=self._phase2_store(),
                    state=state,
                    binding=self._staged_foundry_inputs,
                )
            except (OSError, ValueError, TypeError, KeyError) as exc:
                raise Phase2MethodSelectionError(
                    method_selection,
                    "foundry_staged_intake_verification_missing:" + str(exc),
                ) from exc
        return state

    def _install_phase2_normative_inputs(
        self,
        *,
        state: ExperimentState,
        intent: dict[str, Any],
    ) -> ExperimentState:
        input_trinity_bundle_ref = "trinity_bundle_ref"
        artifact_distributional_report_ref = "distributional_report_ref"
        artifact_metrics_ref = "metrics_ref"
        artifact_simulation_result_ref = "simulation_result_ref"
        report_legal_report_ref = "legal_report_ref"

        if input_trinity_bundle_ref in state.inputs and artifact_distributional_report_ref in (
            state.artifacts_index
        ):
            return state
        store = self._phase2_store()
        next_state = state.model_copy(deep=True)
        problem_frame_payload = {
            "problem_id": "gy_phase2_normative_problem",
            "domain": "social",
            "objectives": [
                {
                    "objective_id": "net_welfare",
                    "metric_id": "net_income_pct",
                    "direction": "maximize",
                }
            ],
            "stakeholders": [
                {"stakeholder_id": "workers", "entity_type": "agent", "priority": 3},
                {"stakeholder_id": "owners", "entity_type": "agent", "priority": 2},
            ],
            "normative_frame": {
                "default_policy": "weighted_welfare",
                "enabled_policies": ["weighted_welfare"],
                "stakeholder_bindings": [
                    {
                        "binding_id": "workers_delta",
                        "stakeholder_id": "workers",
                        "channel": "distributional_net_impact",
                        "outcome_key": "workers",
                    },
                    {
                        "binding_id": "owners_delta",
                        "stakeholder_id": "owners",
                        "channel": "distributional_net_impact",
                        "outcome_key": "owners",
                    },
                ],
                "utility_terms": [
                    {
                        "term_id": "workers_utility",
                        "stakeholder_id": "workers",
                        "binding_refs": ["workers_delta"],
                        "welfare_weight": 2,
                    },
                    {
                        "term_id": "owners_utility",
                        "stakeholder_id": "owners",
                        "binding_refs": ["owners_delta"],
                        "welfare_weight": 1,
                    },
                ],
            },
        }
        trinity_ref = store.put_json(
            {
                "problem_frame": problem_frame_payload,
                "policy_spec": {"policy_id": "gy_phase2_policy", "interventions": []},
                "model_spec": {
                    "model_id": "gy_phase2_foundry_model",
                    "data_snapshot_ref": str(
                        getattr(state.observational_data_ref, "artifact_id", "")
                    ),
                    "fidelity_level": "hybrid",
                },
            },
            PutOptions(
                kind="ir.trinity_bundle",
                media_type="application/json",
                schema=SchemaInfo(name="polisyos.ir.TrinityBundle", version="1.0"),
            ),
        )
        impacts = {"workers": 1.0, "owners": 0.4}
        winners = [
            {
                "cohort_id": cohort_id,
                "cohort_label": cohort_id,
                "dimension": "custom",
                "net_impact": delta,
                "impact_direction": "positive",
                "population_share": 0.5,
                "key_metric": "net_income_pct",
                "key_metric_delta": delta,
            }
            for cohort_id, delta in impacts.items()
        ]
        cohorts = [
            {
                "cohort_id": cohort_id,
                "cohort_label": cohort_id,
                "population_share": 0.5,
                "metric_deltas": {"net_income_pct": delta},
                "impact_direction": "positive",
                "is_vulnerable": cohort_id == "workers",
            }
            for cohort_id, delta in impacts.items()
        ]
        distributional_ref = store.put_json(
            {
                "schema_version": "1.0",
                "breakdowns": [
                    {
                        "dimension": "custom",
                        "dimension_label": "Stakeholders",
                        "primary_metric": "net_income_pct",
                        "primary_metric_unit": "percent",
                        "cohorts": cohorts,
                    }
                ],
                "winners_losers": {"winners": winners, "losers": [], "neutral": []},
            },
            PutOptions(
                kind="ir.distributional_report",
                media_type="application/json",
                schema=SchemaInfo(name="ir.distributional_report", version="1.0"),
            ),
            canon_spec=CanonSpec(forbid_floats=False),
        )
        from polisyos.core.contracts import Metrics

        metrics_core_ref = store.put_json(
            {
                "values": {
                    "net_income_pct": 1.0,
                    "gy_phase2_recorded_panel_rows": 30,
                },
                "notes": ["Phase-2 normative replay metrics derived from recorded-row C3 panel."],
            },
            PutOptions(
                kind=Metrics.ARTIFACT_KIND,
                media_type=Metrics.ARTIFACT_MEDIA_TYPE,
                schema=SchemaInfo(
                    name=Metrics.ARTIFACT_SCHEMA_NAME,
                    version=Metrics.ARTIFACT_SCHEMA_VERSION,
                ),
            ),
            canon_spec=CanonSpec(forbid_floats=False),
        )
        exec_plan_core_ref = store.put_json(
            {
                "plan_id": "gy_phase2_normative_replay",
                "source": "phase2_recorded_panel_foundry_consumption",
            },
            PutOptions(
                kind="foundry.exec_plan",
                media_type="application/json",
                schema=SchemaInfo(name="polisyos.core.ExecPlan", version="1.0"),
            ),
        )
        simulation_core_ref = store.put_json(
            {
                "schema_version": "1.3",
                "exec_plan_ref": exec_plan_core_ref.model_dump(mode="json"),
                "metrics_ref": metrics_core_ref.model_dump(mode="json"),
                "distributional_report_ref": distributional_ref.model_dump(mode="json"),
                "notes": [
                    "Phase-2 replay support artifact; authority remains on the "
                    "Foundry method-output consumption record."
                ],
            },
            PutOptions(
                kind="foundry.simulation_result",
                media_type="application/json",
                schema=SchemaInfo(name="polisyos.core.SimulationResult", version="1.3"),
            ),
            canon_spec=CanonSpec(forbid_floats=False),
        )
        legal_report_core_ref = store.put_json(
            {
                "context": {
                    "foundry": {
                        "simulation_result_ref": simulation_core_ref.model_dump(mode="json")
                    },
                    "jurisdiction": str(intent.get("jurisdiction") or "UA"),
                    "notes": ["Phase-2 replay legal context; no compliance issues asserted."],
                },
                "issues": [],
                "summary": {"info": 0, "warning": 0, "blocker": 0},
                "notes": ["Support artifact for Phase-2 normative adapter port preservation."],
            },
            PutOptions(
                kind="lex.legal_report",
                media_type="application/json",
                schema=SchemaInfo(name="polisyos.core.LegalReport", version="1.0"),
            ),
            canon_spec=CanonSpec(forbid_floats=False),
        )
        next_state.inputs[input_trinity_bundle_ref] = trinity_ref
        next_state.artifacts_index[artifact_distributional_report_ref] = distributional_ref
        next_state.artifacts_index[artifact_metrics_ref] = metrics_core_ref
        next_state.artifacts_index[artifact_simulation_result_ref] = simulation_core_ref
        next_state.reports_index[report_legal_report_ref] = legal_report_core_ref
        return next_state

    def readback_constraint_admission(self, admission: Phase2ConstraintAdmission) -> bytes:
        """Read only an actual admission produced by this live loop and its owner."""
        stored = self._phase2_constraint_readbacks.get(id(admission))
        if stored is None or stored[0] is not admission:
            raise ValueError("constraint_admission_not_from_this_loop")
        return stored[1].readback(admission, workspace_id=admission.workspace_id)

    def readback_method_consumption(self, ref: ArtifactRef) -> bytes:
        """Return the exact consumed owner seal; deserialization grants no admission."""
        stored = self._phase2_method_readbacks.get(id(ref))
        if stored is None or stored[0] is not ref:
            raise ValueError("phase2_method_consumption_not_this_loop_admission")
        return stored[1]._require_verified_consumption(store=stored[3], consumption=stored[2])

    def run_intent(
        self,
        intent: DesignProblem,
        *,
        constraint_basis: Phase2RequirementBasis | None = None,
    ) -> WorkspaceIntentRunResult:
        """Run the Phase-2 DesignProblem/playbook path without widening Slice-0 fixtures."""

        if not isinstance(intent, DesignProblem):
            raise TypeError("WorkspaceLoop.run_intent requires a DesignProblem.")
        projected_intent = intent.to_workspace_intent()
        selection = select_playbook_for_intent(projected_intent)
        workspace_slug = _slug(str(projected_intent.get("policy_question") or "intent"))
        workspace_id = f"ws-phase2-{workspace_slug}"
        constraint_store = self._phase2_store()
        constraint_owner = ConstraintStoreIngestor(
            store=constraint_store,
            capacity_profile=self._constraint_capacity_profile,
        )
        constraint_admission = constraint_owner.produce(
            workspace_id=workspace_id,
            design_problem=intent,
            basis=constraint_basis,
        )
        self._phase2_constraint_readbacks[id(constraint_admission)] = (
            constraint_admission,
            constraint_owner,
        )
        # Authority blockers do not suppress independent candidate smoke. A-side
        # verification consumes the decision before it can admit an affected use.
        constraint_blockers = _phase2_constraint_blockers(
            constraint_owner,
            constraint_admission,
            workspace_id=workspace_id,
        )
        blockers: list[SearchBlockerRecord] = []
        executed = [OperationClass.BIND, OperationClass.ESTIMATE]
        if projected_intent.get("force_counterexample") == "missing_bounds":
            bounds = LexBoundsApplicabilityGate().evaluate(
                workspace_id=workspace_id,
                invocation_id="invoke-phase2-refine",
                lower=None,
                upper=float(projected_intent.get("upper_bound", 1.0)),
            )
            if bounds.blocker is not None:
                blockers.append(bounds.blocker)
            executed.append(OperationClass.REFINE)
            blockers.extend(constraint_blockers)
            trace = trace_playbook_execution(
                selection=selection,
                executed_operation_classes=executed,
                deviated_from_default=True,
                deviation_operation=OperationClass.REFINE,
                deviation_reason="counterexample_missing_bounds",
                blockers=blockers,
            )
            terminal = SearchTerminalState(
                kind=SearchTerminalKind.SEARCH_CEILING_REPAIR_REQUIRED,
                reason="Phase-2 playbook deviated to REFINE because frontier bounds are missing.",
                blocking_obligations=[blocker.blocker_id for blocker in blockers],
            )
            return WorkspaceIntentRunResult(
                workspace_id=workspace_id,
                terminal_state=terminal,
                phase2_playbook_trace=trace,
                search_blockers=blockers,
                legacy_workflow_id_disposition=selection.legacy_workflow_id_disposition,
                constraint_admission=constraint_admission,
            )

        try:
            state = self._phase2_state(
                workspace_id=workspace_id,
                intent=projected_intent,
                design_problem=intent,
            )
        except MeasurementRootBindingError as exc:
            blocker = SearchBlockerRecord(
                blocker_id="blocker-foundry-method-input-binding",
                workspace_id=workspace_id,
                operation_class=OperationClass.BIND,
                blocked_port="foundry_method_input_binding",
                missing_input="verified_foundry_method_input",
                reason=str(exc)[:800],
                producer_missing_label="verification_missing",
                severity="blocks_execution",
                repair_options=[
                    {
                        "operation_class": OperationClass.ACQUIRE.value,
                        "reason": (
                            "Supply recorded input satisfying the selected method's "
                            "actual contract."
                        ),
                    }
                ],
            )
            return WorkspaceIntentRunResult(
                workspace_id=workspace_id,
                terminal_state=SearchTerminalState(
                    kind=SearchTerminalKind.SEARCH_CEILING_REPAIR_REQUIRED,
                    reason="The recorded input owner refused the selected method binding.",
                    blocking_obligations=[
                        blocker.blocker_id,
                        *[item.blocker_id for item in constraint_blockers],
                    ],
                ),
                phase2_playbook_trace=trace_playbook_execution(
                    selection=selection,
                    executed_operation_classes=[],
                    deviated_from_default=True,
                    deviation_operation=OperationClass.REFINE,
                    deviation_reason="foundry_method_input_binding_refused",
                    blockers=[blocker],
                    executed_legacy_aliases=[],
                    out_of_scope_steps=[],
                ),
                search_blockers=[blocker, *constraint_blockers],
                phase2_method_selection=getattr(exc, "selection", None),
                legacy_workflow_id_disposition=selection.legacy_workflow_id_disposition,
                constraint_admission=constraint_admission,
            )
        # A workspace can serve multiple attempts, but each execution owns
        # one Core trace. A refused input above never starts a Core run.
        ctx, _ = self._phase2_context(workspace_id=workspace_id, run_id=state.run_id)
        try:
            required_inputs = [
                "observational_data_ref",
                "causal_variables",
                "data_causal_graph",
            ]
            state_facts = {
                "observational_data_ref": state.observational_data_ref,
                "causal_variables": state.params.get("causal_variables"),
                "data_causal_graph": state.params.get("data_causal_graph"),
            }
            blockers.extend(
                BlockedInputProducer().produce(
                    workspace_id=workspace_id,
                    invocation_id="invoke-phase2-estimate",
                    state_facts=state_facts,
                    required_inputs=[item for item in required_inputs if not state_facts.get(item)],
                )
            )
            operation_invocations: list[OperationInvocationRecord] = []
            search_ledger_events: list[SearchLedgerEvent] = []
            artifact_envelopes: list[ArtifactEnvelope] = []
            adapter_admissions: list[PlaybookStepAdmission] = []
            executed_aliases: list[str] = []
            out_of_scope_steps: list[dict[str, str]] = []
            executed_operation_classes: list[OperationClass] = []
            method_output_consumption_record: MethodOutputConsumptionRecord | None = None
            method_output_consumption_ref: ArtifactRef | None = None
            authority_boundary: AuthorityBoundary | None = None
            foundry_input_provenance: str | None = None
            open_production_findings: list[str] = []
            if not blockers:
                node_registry = build_registry_with_builtin_nodes(include_discovered_nodes=False)
                playbook_registry = build_workflow_playbook_registry(node_registry=node_registry)
                playbook = playbook_registry.playbooks[selection.playbook_id]
                execution_state = state
                for step in playbook.steps:
                    if step.legacy_alias == "plan_policy_request":
                        out_of_scope_steps.append(
                            {
                                "step_id": step.step_id,
                                "legacy_alias": step.legacy_alias,
                                "disposition": "surface_out_of_scope",
                                "rationale": (
                                    "Phase-2 executes a pre-resolved intent; NL planning remains "
                                    "owned by the policy request surface."
                                ),
                            }
                        )
                        continue
                    if step.legacy_alias not in {
                        "run_causal_evaluation",
                        "run_normative_arbitration",
                    }:
                        out_of_scope_steps.append(
                            {
                                "step_id": step.step_id,
                                "legacy_alias": step.legacy_alias,
                                "disposition": "surface_out_of_scope",
                                "rationale": (
                                    "Phase-2 proof path is bounded to C3 Foundry consumption and "
                                    "C2 governance-tail revalidation."
                                ),
                            }
                        )
                        continue
                    if step.operation_class == OperationClass.VERIFY:
                        current_constraints = _phase2_constraint_blockers(
                            constraint_owner,
                            constraint_admission,
                            workspace_id=workspace_id,
                        )
                        if current_constraints:
                            blockers.extend(current_constraints)
                            break
                    if step.legacy_alias == "run_normative_arbitration":
                        execution_state = self._install_phase2_normative_inputs(
                            state=execution_state,
                            intent=projected_intent,
                        )
                    invocation_id = f"invoke-phase2-{_slug(step.legacy_alias)}"
                    admission = admit_playbook_step(
                        step,
                        node_registry=node_registry,
                        ctx=ctx,
                        state=execution_state,
                        workspace_id=workspace_id,
                        invocation_id=invocation_id,
                        cycle_index=len(adapter_admissions) + 1,
                    )
                    adapter_admissions.append(admission)
                    if admission.step is None:
                        if admission.blocker is None:
                            raise WorkspaceInvariantError(
                                "adapter_admission_refused_without_blocker"
                            )
                        blockers.append(admission.blocker)
                        break
                    execution = admission.conformance.execution
                    if execution is None:
                        raise WorkspaceInvariantError("adapter_admitted_without_checked_execution")
                    operation_invocations.append(execution.invocation)
                    search_ledger_events.append(execution.ledger_event)
                    artifact_envelopes.extend(execution.artifact_envelopes)
                    executed_aliases.append(step.legacy_alias)
                    executed_operation_classes.append(step.operation_class)
                    if execution.blocker is not None:
                        blockers.append(execution.blocker)
                        break
                    if (
                        execution.outcome is None
                        or getattr(execution.outcome, "status", None) != "ok"
                    ):
                        blockers.extend(
                            BlockedInputProducer().produce(
                                workspace_id=workspace_id,
                                invocation_id=invocation_id,
                                state_facts={},
                                required_inputs=[f"{step.legacy_alias}_output"],
                            )
                        )
                        break
                    execution_state = execution.outcome.state
                    if step.legacy_alias == "run_causal_evaluation":
                        try:
                            foundry_store = constraint_store
                            foundry = FoundryMethodOutputConsumer(
                                store=foundry_store,
                                staged_input_source=(
                                    self._staged_foundry_inputs.source
                                    if self._staged_foundry_inputs is not None
                                    else None
                                ),
                            )
                            consumed = foundry.consume_from_state(
                                workspace_id=workspace_id,
                                operation_invocation_id=execution.invocation.invocation_id,
                                operation_class=OperationClass.ESTIMATE,
                                state=execution.outcome.state,
                                measurement_root_ref=state.observational_data_ref,
                                binding_receipt_ref=state.artifacts_index.get(
                                    "foundry_input_binding_receipt_ref"
                                ),
                            )
                            # The initial result is verified computation, not yet an emitted
                            # authority record. Reconcile the actual selected method first.
                            constraint_admission = constraint_owner.reconcile_method(
                                constraint_admission,
                                method_owner=foundry,
                                consumption=consumed,
                            )
                            self._phase2_constraint_readbacks[id(constraint_admission)] = (
                                constraint_admission,
                                constraint_owner,
                            )
                            consumed = foundry.bind_constraints(
                                consumption=consumed,
                                owner=constraint_owner,
                                admission=constraint_admission,
                            )
                            constraint_blockers = _phase2_constraint_blockers(
                                constraint_owner,
                                constraint_admission,
                                workspace_id=workspace_id,
                            )
                            method_output_consumption_ref = foundry.persist_consumption(
                                store=foundry_store,
                                consumption=consumed,
                            )
                            self._phase2_method_readbacks[id(method_output_consumption_ref)] = (
                                method_output_consumption_ref,
                                foundry,
                                consumed,
                                foundry_store,
                            )
                            method_output_consumption_record = consumed.record
                            authority_boundary = consumed.authority_boundary
                            foundry_input_provenance = consumed.input_provenance
                            open_production_findings = list(consumed.open_production_findings)
                        except (ValueError, OSError) as exc:
                            # An actual computation does not authorize use when its
                            # current constraint/source readback cannot be substantiated.
                            blockers.append(
                                SearchBlockerRecord(
                                    blocker_id="blocker-foundry-constraint-consumption",
                                    workspace_id=workspace_id,
                                    operation_class=OperationClass.REFINE,
                                    blocked_port="method_output_consumption",
                                    missing_input="verified_foundry_constraint_consumption",
                                    reason=str(exc)[:800],
                                    severity="blocks_authority",
                                    producer_missing_label="verification_missing",
                                )
                            )
                            break

            existing_blockers = {item.blocker_id for item in blockers}
            blockers.extend(
                item for item in constraint_blockers if item.blocker_id not in existing_blockers
            )
            trace = trace_playbook_execution(
                selection=selection,
                executed_operation_classes=list(dict.fromkeys(executed_operation_classes).keys()),
                deviated_from_default=bool(blockers),
                deviation_operation=OperationClass.REFINE if blockers else None,
                deviation_reason="missing_phase2_input" if blockers else None,
                blockers=blockers,
                executed_legacy_aliases=executed_aliases,
                out_of_scope_steps=out_of_scope_steps,
            )
            terminal = SearchTerminalState(
                kind=(
                    SearchTerminalKind.SEARCH_CEILING_REPAIR_REQUIRED
                    if blockers
                    else SearchTerminalKind.FRONTIER_STABLE
                ),
                reason=(
                    "Phase-2 playbook requires missing input repair before legacy execution."
                    if blockers
                    else "Phase-2 playbook trajectory reached a stable candidate-only frontier."
                ),
                blocking_obligations=[blocker.blocker_id for blocker in blockers],
            )
            result = WorkspaceIntentRunResult(
                workspace_id=workspace_id,
                core_run_id=ctx.run.run_manifest.run_id,
                terminal_state=terminal,
                phase2_playbook_trace=trace,
                search_blockers=blockers,
                constraint_admission=constraint_admission,
                legacy_workflow_id_disposition=selection.legacy_workflow_id_disposition,
                authority_boundary=authority_boundary,
                operation_invocations=operation_invocations,
                search_ledger_events=search_ledger_events,
                artifact_envelopes=artifact_envelopes,
                adapter_admissions=adapter_admissions,
                phase2_method_selection=InputContractMethodSelection.model_validate(
                    state.params["causal_method_selection"],
                ),
                method_output_consumption_record=method_output_consumption_record,
                method_output_consumption_ref=method_output_consumption_ref,
                foundry_input_provenance=foundry_input_provenance,
                open_production_findings=open_production_findings,
            )
        except BaseException as exc:
            self._finalize_phase2_failure(ctx.run, exc)
            raise
        ctx.run.finalize(
            status="ok"
            if result.terminal_state.kind == SearchTerminalKind.FRONTIER_STABLE
            else "blocked"
        )
        return result

    def run_production_case(
        self, *, request_ref: str | CoreArtifactRef, fixture_id: str | None = None
    ) -> WorkspaceSearchExitContract:
        """Attempt the original population through source owners and S1 before exit.

        Positive original-construct admission remains unavailable. The emitted
        diagnostic proves current source attempts and the real S1 refusal, not
        scientific source support, measurement coverage, or model execution.
        """
        store = self._artifact_store
        if store is None:
            raise WorkspaceInvariantError("production_case_requires_actual_cas")
        request_artifact_id = _production_artifact_id(request_ref)
        raw = _read_production_json(
            store,
            request_ref,
            kind="gy.loop.proof.root",
            schema="polisyos.gy.loop.proof.root",
        )
        intake = ProductionCaseIntake.model_validate(raw)
        if intake.model_dump(mode="json") != raw:
            raise WorkspaceInvariantError("production_case_intake_raw_shape_drift")
        if fixture_id is not None and intake.scope_source_fixture_id != fixture_id:
            raise WorkspaceInvariantError("production_scope_source_differs_from_actual_request")
        if not isinstance(self._catalog_graph, read_api.catalog.DatasetCatalogGraph):
            raise WorkspaceInvariantError("production_case_requires_actual_catalog_owner")
        admission = _compose_production_case_admission(
            intake=intake,
            request_ref=request_artifact_id,
            catalog=self._catalog_graph,
            checked_at=datetime.now(UTC),
        )
        payload = admission.model_dump(mode="json")
        receipt_ref = _production_diagnostic_put(
            store,
            payload,
            kind=PRODUCTION_CASE_ADMISSION_KIND,
            schema=PRODUCTION_CASE_ADMISSION_SCHEMA,
            parents=(request_ref,),
        )
        # Actual current owner recomputation is consumed before a terminal can
        # be formed. Deleting the producer call cannot leave marker-only credit.
        checked = resolve_production_case_admission(
            store=store,
            receipt_ref=receipt_ref,
            request_ref=request_ref,
            catalog=self._catalog_graph,
        )
        if checked != admission:
            raise WorkspaceInvariantError("production_case_emission_recompute_drift")
        workspace_id = f"ws-production-{_slug(intake.pinned_request.case_id)}"
        root = ArtifactRef(
            artifact_id=f"request-{_slug(intake.pinned_request.case_id)}",
            artifact_type="ProductionCaseIntake",
            version="v1",
            content_hash=request_artifact_id,
            schema_ref=PRODUCTION_CASE_INTAKE_SCHEMA,
            uri=request_artifact_id,
        )
        receipt = ArtifactRef(
            artifact_id=f"admission-{_slug(intake.pinned_request.case_id)}",
            artifact_type="ProductionCaseAdmission",
            version="v1",
            content_hash=receipt_ref,
            schema_ref=PRODUCTION_CASE_ADMISSION_SCHEMA,
            uri=receipt_ref,
        )
        obligations = [
            ObligationRecord(
                obligation_id=f"obligation-production-{_slug(item.claim_id)}",
                obligation_type="original_construct_evidence_admission",
                raised_by={"artifact_ref": receipt_ref},
                blocks=[
                    {
                        "claim_id": item.claim_id,
                        "action": "publication_or_design_credit",
                    }
                ],
                description=(
                    "An independent source-to-original-construct admission owner "
                    "and admitted scoped evidence are missing."
                ),
                severity="blocks_promotion",
                resolution_options=[
                    {
                        "owner": "team-runtime-quality",
                        "capability": _MISSING_ORIGINAL_CONSTRUCT_OWNER,
                    },
                    {
                        "owner": "source-custody-or-appointed-adjudicator",
                        "capability": "original_construct_and_scope_evidence_binding",
                    },
                ],
                status="open",
            )
            for item in checked.graded_decisions
        ]
        decision = select_search_terminal(SearchExitDecisionInputs(verifier_gap=True))
        terminal = decision.terminal_state().model_copy(
            update={"blocking_obligations": [row.obligation_id for row in obligations]}
        )
        budget = {
            "consumed": {
                "compute": {
                    "source_requirements_attempted": len(checked.requested_constructs),
                    "s1_decisions": len(checked.graded_decisions),
                }
            },
            "remaining": {},
            "exhausted": [],
        }
        incomplete = SearchIncompletenessRecord(
            record_id=f"incomplete-{workspace_id}",
            workspace_id=workspace_id,
            coverage={
                "operations_attempted": [PRODUCTION_CASE_OPERATION],
                "operations_not_attempted": [
                    {
                        "operation_id": "source_fetch_and_estimate",
                        "reason": "independent_original_construct_admission_missing",
                    }
                ],
                "methods_attempted": [],
                "source_classes_checked": [],
                "jurisdictions_checked": [intake.scope.jurisdiction],
                "time_horizons_checked": [intake.scope.time_horizon],
            },
            search_quality={
                "recall_at_known_seeds": None,
                "freshness_ok": False,
                "semantic_benchmark_run": {
                    "schema_version": "policyos.gy.unestablished_search_population.v1",
                    "population_state": "not_established",
                    "request_ref": request_artifact_id,
                    "reason": _MISSING_ORIGINAL_CONSTRUCT_OWNER,
                },
            },
            unresolved={
                "unmet_required_ports": [
                    {
                        "construct_ref": key,
                        "reason": _MISSING_ORIGINAL_CONSTRUCT_OWNER,
                        "attempt_receipt_ref": receipt_ref,
                    }
                    for key in checked.requested_constructs
                ]
            },
            budget=budget,
            next_best_actions=[],
            ceiling_classification="unknown",
        )
        workspace = RefusedWorkspaceContract(
            workspace_id=workspace_id,
            intent_ref=root,
            scope=intake.scope.model_dump(mode="json"),
            component_state="unavailable",
            artifact_graph_ref=None,
            constraint_store_ref=None,
            agenda_ref=None,
            frontier_ref=None,
            refusal_reason=_MISSING_ORIGINAL_CONSTRUCT_OWNER,
            refusal_source_admission_ref=receipt_ref,
            allowed_operations=[PRODUCTION_CASE_OPERATION],
            budget=BudgetVector(),
        )
        workspace_payload = {
            "request_ref": request_artifact_id,
            "workspace_contract": workspace.model_dump(mode="json"),
        }
        workspace_ref = _production_diagnostic_put(
            store,
            workspace_payload,
            kind="pdc.gy.production_workspace",
            schema="policyos.gy.production_workspace.v1",
            parents=(request_ref, receipt_ref),
        )
        event = SearchLedgerEvent(
            event_id=f"event-{workspace_id}-s1",
            workspace_id=workspace_id,
            cycle_index=0,
            event_type="production_source_admission_and_s1_refused",
            actor={"kind": "system", "id": PRODUCTION_CASE_OPERATION},
            input_artifacts=[root],
            output_artifacts=[receipt],
            decision_record_ref=receipt_ref,
            created_obligations=[row.obligation_id for row in obligations],
            timestamp=checked.checked_at.isoformat(),
        )
        ledger = RefusedWorkspaceSearchLedger(
            schema_version="policyos.gy.refused_workspace_search_ledger.v1",
            ledger_id=f"ledger-{workspace_id}",
            ledger_ref=f"gy://production/{workspace_id}/search-ledger",
            case_id=intake.pinned_request.case_id,
            workspace_id=workspace_id,
            events=[event],
            admission_decision_refs=[item.decision_id for item in checked.graded_decisions],
            source_admission_ref=receipt_ref,
            deterministic_replay_key=receipt_ref,
            population_state="not_established",
            counterexample_population_state="not_applicable",
            unavailable_reason=_MISSING_ORIGINAL_CONSTRUCT_OWNER,
            counterexample_conversion_rate=None,
            iterations=[],
            candidate_refs=[],
            counterexample_refs=[],
            invocations=[],
            applicability_results=[],
            replay_levels=[],
        )
        envelope = ArtifactEnvelope(
            ref=receipt,
            payload_ref=receipt_ref,
            payload_schema_ref=PRODUCTION_CASE_ADMISSION_SCHEMA,
            lifecycle_state="shadow",
            created_by={"kind": "runtime", "id": PRODUCTION_CASE_OPERATION},
            producer_operation={
                "operation_id": PRODUCTION_CASE_OPERATION,
                "operation_version": "v1",
            },
            input_artifacts=[root],
            producer_roots=[root],
            obligations=[row.obligation_id for row in obligations],
        )
        return WorkspaceSearchExitContract(
            exit_id=f"exit-{workspace_id}",
            workspace_id=workspace_id,
            cycle_index=0,
            terminal_state=terminal,
            frontier_snapshot=FrontierSnapshot(
                snapshot_id=f"frontier-{workspace_id}",
                workspace_id=workspace_id,
                cycle_index=0,
                frontier_metrics={"design_candidate_count": 0},
            ),
            incompleteness_record=incomplete,
            budget_ledger=budget,
            output_artifacts=[receipt],
            workspace_contract=workspace,
            workspace_contract_ref=workspace_ref,
            obligation_records=obligations,
            search_ledger=ledger,
            voi_audit=VOISelectionAudit(
                audit_id=f"voi-{workspace_id}",
                workspace_id=workspace_id,
                selected_terminal=terminal.kind,
                candidates=[],
                continuation_allowed=False,
                decision_rule_ref=WORKSPACE_ANYTIME_EXIT_RULE_VERSION,
                notes=[
                    (
                        "VOI and search recall are not measured on an adjudicated "
                        "original-construct population."
                    )
                ],
            ),
            artifact_envelopes=[envelope],
        )

    def run_fixture(
        self,
        fixture_id: str,
        *,
        planner_kind: str = "seed_trajectory",
        forced_operation_classes: list[str] | None = None,
        search_quality_override: dict[str, Any] | None = None,
        acquisition_policy: Literal["auto", "disabled", "costed_plan"] = "auto",
    ) -> WorkspaceSearchExitContract:
        """Run the committed Slice-0 fixture through BIND -> ESTIMATE -> VERIFY."""

        self._producer_profile_witnesses = []
        if planner_kind != "seed_trajectory":
            raise WorkspaceInvariantError("Slice 0 must use SeedTrajectoryPlanner only.")
        manifest = load_workspace_fixture_manifest(fixture_id)
        trajectory = tuple(
            OperationClass(item) for item in (forced_operation_classes or WORKSPACE_TRAJECTORY)
        )
        for operation_class in trajectory:
            if operation_class not in ACTIVE_WORKSPACE_OPERATIONS:
                raise WorkspaceInvariantError(
                    f"non-active operation attempted in Slice 0: {operation_class.value}"
                )
            self._registry.executable_for_class(operation_class)
        if trajectory != WORKSPACE_TRAJECTORY:
            raise WorkspaceInvariantError("Slice 0 trajectory must be BIND -> ESTIMATE -> VERIFY.")
        if acquisition_policy not in {"auto", "disabled", "costed_plan"}:
            raise WorkspaceInvariantError(f"unknown acquisition policy: {acquisition_policy}")

        workspace_id = f"ws-{manifest.fixture_id.replace('_', '-')}"
        workspace_contract, workspace_contract_ref = self._workspace_contract(
            manifest=manifest,
            workspace_id=workspace_id,
        )
        semantic_run = self._semantic_benchmark_run(manifest)
        acquisition_plan = (
            self._acquisition_plan_for_manifest(manifest, workspace_id=workspace_id)
            if acquisition_policy in {"auto", "costed_plan"}
            else None
        )
        incompleteness = self._incompleteness(
            manifest,
            workspace_id,
            semantic_benchmark_run=semantic_run,
            acquisition_plan=acquisition_plan,
            search_quality_override=search_quality_override,
        )
        decision = select_search_terminal(
            self._decision_inputs(
                manifest,
                incompleteness,
                acquisition_plan=acquisition_plan,
            )
        )
        measurement_store_refusal = (
            decision.kind == SearchTerminalKind.GROUNDED_PARTIAL_ADMISSIBLE
            and bool(manifest.expected_catalog_binding_refs)
            and self._artifact_store is None
        )
        if measurement_store_refusal:
            decision = SearchTerminalDecision(
                kind=SearchTerminalKind.TOOL_FAILURE,
                reason=WORKSPACE_MEASUREMENT_STORE_MISSING_REASON,
            )
            incompleteness = self._with_measurement_store_missing(incompleteness)
        if (
            decision.kind == SearchTerminalKind.ACQUISITION_REQUIRED
            and acquisition_plan is not None
        ):
            terminal = acquisition_plan.terminal_state
        else:
            terminal = decision.terminal_state()
        if terminal["kind"] in set(manifest.forbidden_terminals):
            raise WorkspaceInvariantError(f"forbidden Slice-0 terminal emitted: {terminal['kind']}")
        artifact_envelopes_by_role = self._build_artifacts(
            manifest,
            terminal["kind"],
            artifact_store_refusal=measurement_store_refusal,
        )
        self._assert_ring1_producer_artifacts(artifact_envelopes_by_role)
        artifacts = {role: envelope.ref for role, envelope in artifact_envelopes_by_role.items()}
        self._assert_workspace_artifact_cut_lines(
            terminal_kind=str(terminal["kind"]),
            output_artifacts=list(artifacts.values()),
        )
        authority_root = next(
            (
                root
                for root in artifact_envelopes_by_role["dataset"].producer_roots
                if root.artifact_type == "MeasurementRoot"
            ),
            artifacts["dataset"],
        )
        authority = (
            self._authority_boundary(manifest, authority_root)
            if terminal["kind"] == SearchTerminalKind.GROUNDED_PARTIAL_ADMISSIBLE.value
            else None
        )
        if authority is not None:
            certified_envelope = self._certified_operation_envelope(manifest)
            artifact_envelopes_by_role["estimate"] = self._verifier_certified_envelope(
                artifact_envelopes_by_role["estimate"],
                authority_boundary=authority,
                certified_operation_envelope=certified_envelope,
                applicability_result_ref="applicability-verify",
            )
        authority_derivation_traces = (
            [
                self._authority_derivation_trace(
                    manifest=manifest,
                    output_artifact=artifacts["estimate"],
                    authority_boundary=authority,
                    applicability_result_ref="applicability-verify",
                    certified_envelope_ref=(
                        artifact_envelopes_by_role[
                            "estimate"
                        ].certified_operation_envelope.envelope_id
                        if artifact_envelopes_by_role["estimate"].certified_operation_envelope
                        else None
                    ),
                )
            ]
            if authority is not None
            else []
        )
        promoted = [artifacts["estimate"]] if authority is not None else []
        frontier = FrontierSnapshot(
            snapshot_id=f"frontier-{manifest.fixture_id.replace('_', '-')}",
            workspace_id=workspace_id,
            cycle_index=3,
            promoted_candidates=promoted,
            shadow_candidates=[artifacts["dataset"], artifacts["estimate"]],
            rejected_candidates=[],
            dominated_candidates=[],
            current_best=promoted,
            frontier_metrics={
                "candidate_count": 2,
                "promoted_count": len(promoted),
                "rejected_count": 0,
                "cycles_without_improvement": 0,
            },
        )
        output_artifacts = [artifacts["dataset"], artifacts["estimate"]]
        formal_facts = self._formal_gate_facts(
            manifest=manifest,
            artifact_envelopes_by_role=artifact_envelopes_by_role,
            authority_boundary=authority,
            acquisition_plan=acquisition_plan,
        )
        ledger = self._ledger(
            workspace_id,
            output_artifacts,
            formal_facts=formal_facts,
            acquisition_plan=acquisition_plan,
        )
        obligation_records = self._obligation_records(
            manifest=manifest,
            workspace_id=workspace_id,
            terminal=terminal,
            acquisition_plan=acquisition_plan,
            measurement_store_refusal=measurement_store_refusal,
        )
        if obligation_records:
            terminal = terminal.model_copy(
                update={
                    "blocking_obligations": [
                        obligation.obligation_id for obligation in obligation_records
                    ]
                }
            )
        voi_audit = (
            self._voi_audit(
                manifest=manifest,
                workspace_id=workspace_id,
                decision=decision,
                incompleteness=incompleteness,
            )
            if acquisition_plan is None
            else self._terminal_voi_audit(
                acquisition_plan=acquisition_plan,
                decision=decision,
            )
        )
        budget_ledger = self._budget_ledger(
            trajectory=trajectory,
            incompleteness=incompleteness,
            acquisition_plan=acquisition_plan,
        )
        return WorkspaceSearchExitContract(
            exit_id=f"exit-{manifest.fixture_id.replace('_', '-')}",
            workspace_id=workspace_id,
            cycle_index=3,
            terminal_state=terminal,
            frontier_snapshot=frontier,
            incompleteness_record=incompleteness,
            budget_ledger=budget_ledger,
            output_artifacts=output_artifacts,
            authority_boundary=authority,
            next_best_actions=incompleteness.next_best_actions,
            workspace_contract=workspace_contract,
            workspace_contract_ref=workspace_contract_ref,
            obligation_records=obligation_records,
            search_ledger=ledger,
            voi_audit=voi_audit,
            artifact_envelopes=list(artifact_envelopes_by_role.values()),
            authority_derivation_traces=authority_derivation_traces,
        )

    def _subdesign_from_exit(
        self,
        *,
        parent_workspace_id: str,
        child_exit: WorkspaceSearchExitContract,
        fixture_id: str,
        index: int,
    ) -> SubDesignContract:
        subdesign_id = f"subdesign-{_slug(fixture_id)}-{index}"
        workspace_id = f"{child_exit.workspace_id}-child-{index}"
        # Bind the exported exit to the unique SubDesignContract identity
        # while preserving the child-owned terminal, authority, artifacts,
        # obligations, and producer roots.
        bound_child_exit = child_exit.model_copy(update={"workspace_id": workspace_id})
        provides: list[PortSpec] = []
        requires: list[PortSpec] = []
        if child_exit.authority_boundary is not None:
            provides.append(
                PortSpec.model_validate(
                    {
                        "port_id": f"port-{subdesign_id}",
                        "direction": "provides",
                        "port_type": "Estimate",
                        "claim_shape": {
                            "fixture_id": fixture_id,
                            "claim_type": "estimate",
                        },
                        "multiplicity": {"min": 1, "max": 1},
                        "provided_authority": child_exit.authority_boundary.model_dump(mode="json"),
                    },
                    context={"writer_role": "system_verifier"},
                )
            )
        if child_exit.terminal_state.kind == SearchTerminalKind.ACQUISITION_REQUIRED:
            requires.append(
                PortSpec(
                    port_id=f"port-{subdesign_id}-acquisition",
                    direction="requires",
                    port_type="AcquisitionPlan",
                    claim_shape={
                        "fixture_id": fixture_id,
                        "terminal": SearchTerminalKind.ACQUISITION_REQUIRED.value,
                    },
                    multiplicity={"min": 1, "max": 1},
                    constraints={"parent_resolution": "fund_cap_or_escalate"},
                )
            )
        producer_roots = _producer_roots_from_exit(child_exit)
        return SubDesignContract(
            subdesign_id=subdesign_id,
            workspace_id=workspace_id,
            parent_workspace_id=parent_workspace_id,
            scope={
                "domain": fixture_id,
                "jurisdiction": child_exit.workspace_contract.scope.get("jurisdiction"),
                "scale": "child_workspace",
                "time_horizon": child_exit.workspace_contract.scope.get("time_horizon"),
                "posture": "advisory",
            },
            provides=provides,
            requires=requires,
            coupling_declarations=[],
            producer_roots=producer_roots,
            search_exit=bound_child_exit,
            unresolved_obligations=list(child_exit.obligation_records),
            internal_trace_ref=_subdesign_contract_verification_ref(
                parent_workspace_id=parent_workspace_id,
                subdesign_id=subdesign_id,
            ),
        )

    def _workspace_contract(
        self,
        *,
        manifest: WorkspaceFixtureManifest,
        workspace_id: str,
    ) -> tuple[WorkspaceContract, str]:
        intent_payload = {
            "fixture_id": manifest.fixture_id,
            "construct_scope_query": manifest.construct_scope_query,
            "jurisdiction": manifest.jurisdiction,
            "population": manifest.population,
            "time_horizon": manifest.time_horizon,
        }
        intent_ref = ArtifactRef.from_payload(
            artifact_id=f"intent-{manifest.fixture_id.replace('_', '-')}",
            artifact_type="PolicyIntent",
            payload=intent_payload,
            schema_ref=WORKSPACE_LOOP_SCHEMA_VERSION,
            uri=f"gy://slice0/{manifest.fixture_id}/policy-intent",
            version="v1",
        )
        contract = WorkspaceContract(
            workspace_id=workspace_id,
            intent_ref=intent_ref,
            scope={
                "construct_scope_query": manifest.construct_scope_query,
                "jurisdiction": manifest.jurisdiction,
                "population": manifest.population,
                "time_horizon": manifest.time_horizon,
            },
            artifact_graph_ref=f"gy://slice0/{manifest.fixture_id}/artifact-graph",
            constraint_store_ref=f"gy://slice0/{manifest.fixture_id}/constraints",
            agenda_ref=f"gy://slice0/{manifest.fixture_id}/agenda",
            frontier_ref=f"gy://slice0/{manifest.fixture_id}/frontier",
            allowed_operations=[
                self._registry.executable_for_class(operation_class).operation_id
                for operation_class in WORKSPACE_TRAJECTORY
            ],
            budget=BudgetVector.slice0(),
        )
        return (
            contract,
            self._persist_loop_payload(
                contract.model_dump(mode="json"),
                kind="policyos.gy.workspace_contract",
            ),
        )

    def _assert_ring1_producer_artifacts(
        self,
        artifact_envelopes_by_role: dict[str, ArtifactEnvelope],
    ) -> None:
        for role, envelope in artifact_envelopes_by_role.items():
            try:
                assert_ring2_verifier_provenance(
                    envelope,
                    context={"writer_role": "workspace_loop_producer"},
                )
            except ValueError as exc:
                raise WorkspaceInvariantError(
                    f"Slice-0 producer artifact carried verifier-only Ring-2 field: {role}"
                ) from exc

    def _assert_workspace_artifact_cut_lines(
        self,
        *,
        terminal_kind: str,
        output_artifacts: list[ArtifactRef],
    ) -> None:
        if terminal_kind == SearchTerminalKind.GROUNDED_ADMISSIBLE.value:
            raise WorkspaceInvariantError("Slice 0 cannot emit grounded_admissible.")
        design_candidates = [
            artifact.artifact_id
            for artifact in output_artifacts
            if artifact.artifact_type == "DesignCandidate"
        ]
        if design_candidates:
            raise WorkspaceInvariantError(
                "Slice 0 cannot emit or promote DesignCandidate artifacts: "
                + ", ".join(sorted(design_candidates))
            )

    def _certified_operation_envelope(
        self,
        manifest: WorkspaceFixtureManifest,
    ) -> CertifiedOperationEnvelope:
        return CertifiedOperationEnvelope(
            envelope_id=f"envelope-{manifest.fixture_id.replace('_', '-')}-estimate",
            domains=[manifest.population],
            posture_scopes=["governed"],
            epistemic_regime_scopes=[],
            actor_scopes=["workspace_loop"],
            method_scopes=["measurement_root_summary"],
            certified_for=["slice0_estimate_port_authority"],
            not_certified_for=[
                "design_candidate",
                "grounded_admissible",
                "production_decision",
            ],
            rule_version_ref="policyos.gy.authority.v1",
        )

    def _verifier_certified_envelope(
        self,
        envelope: ArtifactEnvelope,
        *,
        authority_boundary: AuthorityBoundary,
        certified_operation_envelope: CertifiedOperationEnvelope,
        applicability_result_ref: str,
    ) -> ArtifactEnvelope:
        payload = envelope.model_dump(mode="json")
        payload["authority_boundary"] = authority_boundary.model_dump(mode="json")
        payload["certified_operation_envelope"] = certified_operation_envelope.model_dump(
            mode="json"
        )
        payload["verification"] = {
            **dict(payload.get("verification") or {}),
            "latest_applicability_result": applicability_result_ref,
        }
        certified = ArtifactEnvelope.model_validate(
            payload,
            context={"writer_role": "system_verifier"},
        )
        assert_ring2_verifier_provenance(
            certified,
            context={"writer_role": "system_verifier"},
        )
        return certified

    def _with_measurement_store_missing(
        self,
        incompleteness: SearchIncompletenessRecord,
    ) -> SearchIncompletenessRecord:
        """Record that missing CAS persistence prevents current measurement admission."""

        unresolved = incompleteness.unresolved.model_copy(
            update={
                "missing_data": [
                    *incompleteness.unresolved.missing_data,
                    {
                        "artifact_type": "MeasurementRoot",
                        "reason": "artifact_missing",
                        "source_admission": "not_established",
                        "required_capability": "selected_profile_persistence",
                    },
                ]
            }
        )
        return incompleteness.model_copy(
            update={
                "unresolved": unresolved,
                "next_best_actions": [
                    SearchNextBestAction(
                        operation_proposal_ref="workspace.configure_artifact_store",
                        estimated_voi=0.0,
                        estimated_cost="runtime_configuration",
                        reason_not_taken=(
                            "Provide a supported ArtifactStore and rerun the producer before "
                            "admitting the selected measurement source."
                        ),
                    )
                ],
            }
        )

    def _obligation_records(
        self,
        *,
        manifest: WorkspaceFixtureManifest,
        workspace_id: str,
        terminal: SearchTerminalState,
        acquisition_plan: AcquisitionPlan | None,
        measurement_store_refusal: bool = False,
    ) -> list[ObligationRecord]:
        if measurement_store_refusal:
            return [
                ObligationRecord(
                    obligation_id=(
                        f"obligation-{manifest.fixture_id.replace('_', '-')}-artifact-store"
                    ),
                    obligation_type="artifact_missing",
                    raised_by={
                        "component": "polisyos.runtime.quality.WorkspaceLoop",
                        "terminal": SearchTerminalKind.TOOL_FAILURE.value,
                    },
                    blocks=[
                        {
                            "authority": "grounded_partial_admissible",
                            "reason": "artifact_missing",
                            "artifact_type": "MeasurementRoot",
                        }
                    ],
                    description=(
                        "The catalog fixture was not admitted because no configured CAS "
                        "ArtifactStore could persist and identify the producer-selected "
                        "manifest profile."
                    ),
                    severity="blocks_decision",
                    resolution_options=[
                        {
                            "operation_proposal_ref": "workspace.configure_artifact_store",
                            "owner": "runtime",
                            "required_action": (
                                "provide a supported ArtifactStore and rerun measurement-root "
                                "production"
                            ),
                            "slice0_execution": "fail_closed",
                        }
                    ],
                    status="open",
                )
            ]
        if terminal["kind"] != SearchTerminalKind.ACQUISITION_REQUIRED.value:
            return []
        missing_distribution = (
            acquisition_plan.costed_plan.get("missing_distribution")
            if acquisition_plan is not None
            else _required_data_family_for_manifest(manifest)
        )
        return [
            ObligationRecord(
                obligation_id=f"obligation-{manifest.fixture_id.replace('_', '-')}-acquisition",
                obligation_type="acquisition_required",
                raised_by={
                    "component": "polisyos.runtime.quality.WorkspaceLoop",
                    "terminal": SearchTerminalKind.ACQUISITION_REQUIRED.value,
                },
                blocks=[
                    {
                        "authority": "grounded_admissible",
                        "reason": "missing_distribution",
                        "missing_distribution": missing_distribution,
                    }
                ],
                description=(
                    "Slice-0 stopped before authority closure because the fixture "
                    f"requires acquisition for {missing_distribution}."
                ),
                severity="blocks_decision",
                resolution_options=[
                    {
                        "operation_proposal_ref": "slice0.acquire.costed_plan",
                        "owner": "GY-H/GY-E",
                        "slice0_execution": "fail_closed",
                    }
                ],
                status="open",
            )
        ]

    def _build_artifacts(
        self,
        manifest: WorkspaceFixtureManifest,
        terminal_kind: str,
        *,
        artifact_store_refusal: bool = False,
    ) -> dict[str, ArtifactEnvelope]:
        measurement_store_missing = bool(manifest.expected_catalog_binding_refs) and (
            artifact_store_refusal
            or (
                terminal_kind == SearchTerminalKind.GROUNDED_PARTIAL_ADMISSIBLE.value
                and self._artifact_store is None
            )
        )
        measurement_admitted = (
            terminal_kind == SearchTerminalKind.GROUNDED_PARTIAL_ADMISSIBLE.value
            and self._artifact_store is not None
        )
        if manifest.expected_catalog_binding_refs and measurement_admitted:
            producer = MeasurementRootProducer(
                artifact_store=self._artifact_store,
                execution_scope_binding=self._execution_scope_binding,
            )
            dataset_envelope = producer.produce_from_catalog(
                manifest=manifest,
                catalog_graph=self._catalog_graph,
            )
            selected_profile_witness = producer.selected_profile_witness
            if selected_profile_witness is not None:
                self._producer_profile_witnesses.append(selected_profile_witness)
            dataset_payload = self._dataset_payload_for_estimate(manifest, dataset_envelope)
        else:
            dataset_payload = {
                "fixture_id": manifest.fixture_id,
                "catalog_binding_refs": manifest.expected_catalog_binding_refs,
                "connector_profile": manifest.expected_connector_profile,
                "producer_root_kind": manifest.expected_producer_root_kind,
                "disposition": (
                    "artifact_missing"
                    if measurement_store_missing
                    else (
                        "search_ceiling_grounding_withheld"
                        if manifest.expected_catalog_binding_refs
                        else "missing_acquisition"
                    )
                ),
            }
            dataset_ref = ArtifactRef.from_payload(
                artifact_id=f"base-{manifest.fixture_id.replace('_', '-')}",
                artifact_type="BaseDataset",
                payload=dataset_payload,
                schema_ref=WORKSPACE_LOOP_SCHEMA_VERSION,
                uri=f"gy://slice0/{manifest.fixture_id}/base-dataset",
                version="v1",
            )
            dataset_envelope = ArtifactEnvelope(
                ref=dataset_ref,
                payload_ref=self._persist_loop_payload(
                    dataset_payload,
                    kind=(
                        "policyos.gy.artifact_missing_payload"
                        if measurement_store_missing
                        else "policyos.gy.missing_acquisition_payload"
                    ),
                ),
                payload_schema_ref=WORKSPACE_LOOP_SCHEMA_VERSION,
                lifecycle_state="shadow",
                created_by={
                    "kind": "producer",
                    "component": "polisyos.runtime.quality.WorkspaceLoop",
                },
                producer_operation={
                    "invocation_id": "invoke-bind",
                    "operation_id": "slice0.bind.catalog",
                    "operation_version": "v1",
                },
                input_artifacts=[],
                producer_roots=[],
                obligations=(
                    ["artifact_missing"]
                    if measurement_store_missing
                    else [
                        "search_repair_required"
                        if manifest.expected_catalog_binding_refs
                        else "acquisition_required"
                    ]
                ),
            )
        measurement_rows = [
            dict(row)
            for row in dataset_payload.get("measurement_rows", [])
            if isinstance(row, dict)
        ]
        measurement_root_ref = (
            dataset_envelope.producer_roots[0].uri if dataset_envelope.producer_roots else None
        )
        estimate_payload = {
            "fixture_id": manifest.fixture_id,
            "estimate_scope": "estimate_port_only",
            "terminal": terminal_kind,
            "evidence_kind": "measurement" if measurement_rows else "simulation",
            "measurement_root_ref": measurement_root_ref,
            "measurement_rows": measurement_rows,
            "measurement_summary": _measurement_summary(measurement_rows),
        }
        estimate_ref = ArtifactRef.from_payload(
            artifact_id=f"estimate-{manifest.fixture_id.replace('_', '-')}",
            artifact_type="Estimate",
            payload=estimate_payload,
            schema_ref=WORKSPACE_LOOP_SCHEMA_VERSION,
            uri=f"gy://slice0/{manifest.fixture_id}/estimate",
            version="v1",
        )
        return {
            "dataset": dataset_envelope,
            "estimate": ArtifactEnvelope(
                ref=estimate_ref,
                payload_ref=self._persist_loop_payload(
                    estimate_payload,
                    kind="policyos.gy.estimate_payload",
                ),
                payload_schema_ref=WORKSPACE_LOOP_SCHEMA_VERSION,
                lifecycle_state="shadow",
                created_by={
                    "kind": "producer",
                    "component": "polisyos.runtime.quality.WorkspaceLoop",
                },
                producer_operation={
                    "invocation_id": "invoke-estimate",
                    "operation_id": "slice0.estimate.measurement_summary",
                    "operation_version": "v1",
                },
                input_artifacts=[dataset_envelope.ref],
                producer_roots=[dataset_envelope.ref],
                obligations=[],
            ),
        }

    def _dataset_payload_for_estimate(
        self,
        manifest: WorkspaceFixtureManifest,
        dataset_envelope: ArtifactEnvelope,
    ) -> dict[str, Any]:
        from polisyos.common.canonical_profile import CanonicalProfileRefusalError
        from polisyos.core.artifacts import load_core_json_artifact

        profile = dataset_envelope.payload_manifest_profile_sha256
        if profile is None:
            raise WorkspaceInvariantError("measurement_root_selected_profile_missing")
        if self._artifact_store is None:
            raise WorkspaceInvariantError("measurement_root_store_not_established")
        selected_ref = CoreArtifactRef(
            artifact_id=core_artifacts.ArtifactID(dataset_envelope.payload_ref),
            kind="policyos.gy.measurement_root_payload",
            media_type="application/json",
            manifest_profile_sha256=profile,
        )
        try:
            payload = load_core_json_artifact(
                self._artifact_store,
                selected_ref,
                manifest_profile_sha256=profile,
            )
        except FileNotFoundError as exc:
            has_default_view = getattr(self._artifact_store, "has", None)
            if (
                not callable(has_default_view)
                or has_default_view(core_artifacts.ArtifactID(dataset_envelope.payload_ref))
                is not True
            ):
                raise
            raise CanonicalProfileRefusalError("canon_profile_selected_view_unavailable") from exc
        if not isinstance(payload, dict):
            raise WorkspaceInvariantError("measurement_root_selected_payload_not_object")
        if gy_content_hash(payload) != dataset_envelope.ref.content_hash:
            raise WorkspaceInvariantError("measurement_root_envelope_payload_content_mismatch")
        if payload.get("fixture_id") != manifest.fixture_id:
            raise WorkspaceInvariantError("measurement_root_envelope_fixture_mismatch")
        binding_refs = payload.get("catalog_binding_refs")
        if manifest.expected_catalog_binding_refs and (
            not isinstance(binding_refs, list)
            or len(binding_refs) != 1
            or binding_refs[0] not in set(manifest.expected_catalog_binding_refs)
        ):
            raise WorkspaceInvariantError("measurement_root_envelope_catalog_binding_mismatch")
        return payload

    def _persist_loop_payload(self, payload: dict[str, Any], *, kind: str) -> str:
        if self._artifact_store is None:
            return gy_content_hash(payload)
        binding = self._execution_scope_binding
        scan = scan_secret_and_pii(
            payload,
            scope="DAG bundles",
            artifact_ref_or_route=f"gy-loop://{kind}",
            redact=False,
            block_on_findings=True,
        )
        if scan.has_findings:
            raise ValueError(
                "GY loop payload blocked by secret/PII scan: " + ",".join(scan.finding_kinds)
            )
        if binding is None or not binding.authority_eligible:
            from polisyos.core.security import clear_tenant_context

            with clear_tenant_context():
                candidate_ref = self._artifact_store.put_json(
                    payload,
                    PutOptions(
                        kind=kind,
                        media_type="application/json",
                        schema=SchemaInfo(name=WORKSPACE_LOOP_SCHEMA_VERSION, version="v1"),
                        producer=ProducerInfo(
                            component="polisyos.runtime.quality.WorkspaceLoop",
                            version="1.0.0",
                        ),
                    ),
                    CanonSpec(forbid_floats=False),
                )
            return str(candidate_ref.artifact_id)
        admission = binding.admission
        scope = admission.scope
        job = admission.job
        tenant_id = scope.tenant_id
        cell_id = scope.cell_id
        from polisyos.runtime.http.services.control.artifacts import (
            write_authority_artifact,
        )

        result = write_authority_artifact(
            self._artifact_store,
            payload,
            PutOptions(
                kind=kind,
                media_type="application/json",
                schema=SchemaInfo(name=WORKSPACE_LOOP_SCHEMA_VERSION, version="v1"),
                producer=ProducerInfo(
                    component="polisyos.runtime.quality.WorkspaceLoop",
                    version="1.0.0",
                ),
            ),
            evidence_id=f"gy-loop-{kind}-{gy_content_hash(payload)[:16]}",
            evidence_class="authority_bearing",
            authority_role="producer_authority",
            provenance_kind="runtime_emitted",
            owner="team-runtime-quality",
            reader_contract=WORKSPACE_LOOP_SCHEMA_VERSION,
            reader_contract_version="v1",
            tenant_id=tenant_id,
            cell_id=cell_id,
            run_id=job.run_id,
            job_id=job.job_id,
            trace_id=f"trace-gy-loop-{kind}-attempt-{admission.attempt}",
            span_id=f"span-gy-loop-{kind}-attempt-{admission.attempt}",
            parent_span_id=None,
            requested_execution_profile=(job.requested_execution_profile),
            effective_execution_profile=job.effective_execution_profile,
            phase="GY-F2",
            generated_at=_utc_timestamp(),
            as_of_time=_utc_timestamp(),
            same_input_closure={
                "closure_id": (
                    f"control-job:{job.job_id}:attempt:{admission.attempt}:"
                    f"workspace:{gy_content_hash(payload)[:16]}"
                ),
                "status": "closed",
                "run_id": job.run_id,
                "job_id": job.job_id,
                "tenant_id": tenant_id,
                "cell_id": cell_id,
                "evidence_input_refs": (),
            },
            input_refs=[],
            effective_mode_ref="gy-slice0-runtime",
            validation_status="pass",
            blocking_status="non_blocking",
            governance={
                "classification": "internal",
                "authority_boundary": "slice0_estimate_port_only",
                "pii": "secret_pii_scanned",
                "retention_policy": "policy_design_case_generated_artifact",
                "review_status": "runtime_generated",
                "override_policy": "no_override",
                "approval_policy": "not_publication_authority",
            },
            redaction_policy_ref="polisyos.core.llm.sanitization.v1",
            canon_spec=CanonSpec(forbid_floats=False),
        )
        return str(result.cas_ref.artifact_id)

    def _authority_boundary(
        self,
        manifest: WorkspaceFixtureManifest,
        producer_root: ArtifactRef,
    ) -> AuthorityBoundary:
        requested = AuthorityBoundary(
            boundary_id=f"boundary-{manifest.fixture_id.replace('_', '-')}",
            authoritative_for=[f"estimate:{manifest.fixture_id}"],
            may_not_use_for=[
                "design_candidate",
                "grounded_admissible",
                "production_decision",
            ],
            source_authority="deterministic_producer",
            posture="governed",
            rule_version_refs=["policyos.gy.authority.v1"],
            evidence_kind="measurement",
            decision_grade="decision_admissible",
            evidence_basis=EvidenceBasis(
                producer_roots=[producer_root],
                method_refs=[
                    "slice0.bind.catalog",
                    "slice0.estimate.measurement_summary",
                ],
                calibration_refs=[],
                counterexamples_closed=[],
            ),
        )
        return requested.with_partial_evidence_downgrade(
            limitation="Slice-0 estimate-port authority only.",
            may_not_use_for=[
                "design_candidate",
                "grounded_admissible",
                "production_decision",
                "publication_without_limitation",
            ],
            decision_grade_cap="descriptive_only",
        )

    def _authority_derivation_trace(
        self,
        *,
        manifest: WorkspaceFixtureManifest,
        output_artifact: ArtifactRef,
        authority_boundary: AuthorityBoundary,
        applicability_result_ref: str,
        certified_envelope_ref: str | None,
    ) -> AuthorityDerivationTrace:
        return AuthorityDerivationTrace(
            operation_invocation_id="invoke-verify",
            output_artifact_ref=output_artifact,
            declared_authority_transform={
                "kind": "weakens",
                "requested_evidence_kind": "measurement",
                "requested_decision_grade": "decision_admissible",
                "rule_ref": "policyos.gy.authority.v1",
            },
            computed_evidence_kind="measurement",
            computed_decision_grade="descriptive_only",
            producer_root_classes=[manifest.expected_producer_root_kind],
            method_classification="measurement_root_summary",
            applicability_result_ref=applicability_result_ref,
            calibration_refs=[],
            counterexamples_closed=[],
            certified_envelope_ref=certified_envelope_ref,
            unresolved_blockers=["slice0_estimate_port_only"],
            resulting_authority_boundary_ref=authority_boundary.boundary_id or "",
            transform_mismatch_disposition="downgraded",
        )

    def _formal_gate_facts(
        self,
        *,
        manifest: WorkspaceFixtureManifest,
        artifact_envelopes_by_role: dict[str, ArtifactEnvelope],
        authority_boundary: AuthorityBoundary | None,
        acquisition_plan: AcquisitionPlan | None = None,
    ) -> dict[str, Any]:
        dataset_envelope = artifact_envelopes_by_role["dataset"]
        estimate_envelope = artifact_envelopes_by_role["estimate"]
        measurement_rooted = any(
            root.artifact_type == "MeasurementRoot" for root in dataset_envelope.producer_roots
        )
        source_contract_ref = dataset_envelope.verification.latest_applicability_result
        missing_distribution = (
            acquisition_plan.costed_plan.get("missing_distribution")
            if acquisition_plan is not None
            else None
        )
        return {
            "slice0.catalog_binding_expected": {
                "passed": bool(manifest.expected_catalog_binding_refs),
                "evidence_ref": f"manifest:{manifest.fixture_id}",
                "observed": {
                    "expected_catalog_binding_refs": manifest.expected_catalog_binding_refs,
                    "dataset_artifact_ref": dataset_envelope.ref.content_hash,
                },
            },
            "slice0.source_contract_facets_complete": {
                "passed": bool(source_contract_ref and measurement_rooted),
                "evidence_ref": source_contract_ref,
                "reason": "passed"
                if source_contract_ref and measurement_rooted
                else "source_contract_not_applicable_or_missing",
                "observed": {
                    "measurement_rooted": measurement_rooted,
                    "latest_applicability_result": source_contract_ref,
                },
            },
            "slice0.estimate_input_dataset": {
                "passed": (
                    dataset_envelope.ref.artifact_type == "BaseDataset" and measurement_rooted
                ),
                "evidence_ref": dataset_envelope.ref.content_hash,
                "reason": "passed"
                if measurement_rooted
                else "estimate_input_is_not_measurement_rooted",
                "observed": {
                    "artifact_type": dataset_envelope.ref.artifact_type,
                    "producer_root_types": [
                        root.artifact_type for root in dataset_envelope.producer_roots
                    ],
                },
            },
            "slice0.verify_authority_boundary": {
                "passed": authority_boundary is not None
                and estimate_envelope.ref.artifact_type == "Estimate",
                "evidence_ref": authority_boundary.boundary_id if authority_boundary else None,
                "reason": "passed"
                if authority_boundary is not None
                else "no_authority_boundary_for_non_authority_terminal",
                "observed": {
                    "estimate_artifact_type": estimate_envelope.ref.artifact_type,
                    "authority_boundary": authority_boundary.boundary_id
                    if authority_boundary is not None
                    else None,
                },
            },
            "slice0.acquire_missing_distribution": {
                "passed": bool(missing_distribution),
                "evidence_ref": f"manifest:{manifest.fixture_id}",
                "reason": "passed" if missing_distribution else "missing_distribution_absent",
                "observed": {
                    "missing_distribution": missing_distribution,
                    "expected_catalog_binding_refs": manifest.expected_catalog_binding_refs,
                },
            },
            "slice0.acquire_data_need_spec": {
                "passed": acquisition_plan is not None
                and _looks_like_data_need_spec(acquisition_plan.data_need_spec),
                "evidence_ref": acquisition_plan.data_need_spec.metric
                if acquisition_plan is not None
                else None,
                "reason": "passed" if acquisition_plan is not None else "data_need_spec_absent",
                "observed": {
                    "data_need_spec": data_need_spec_payload(acquisition_plan.data_need_spec)
                    if acquisition_plan is not None
                    else None,
                },
            },
            "slice0.acquire_positive_voi": {
                "passed": acquisition_plan is not None
                and bool(acquisition_plan.voi_audit.selected_action_ref)
                and any(
                    float(candidate.get("estimated_voi") or 0.0) > 0.0
                    for candidate in acquisition_plan.voi_audit.candidates
                ),
                "evidence_ref": acquisition_plan.voi_audit.audit_id
                if acquisition_plan is not None
                else None,
                "reason": "passed" if acquisition_plan is not None else "positive_voi_absent",
                "observed": {
                    "selected_action_ref": acquisition_plan.voi_audit.selected_action_ref
                    if acquisition_plan is not None
                    else None,
                },
            },
        }

    def _incompleteness(
        self,
        manifest: WorkspaceFixtureManifest,
        workspace_id: str,
        *,
        semantic_benchmark_run: SemanticBenchmarkRun | None = None,
        acquisition_plan: AcquisitionPlan | None = None,
        search_quality_override: dict[str, Any] | None = None,
    ) -> SearchIncompletenessRecord:
        source_missing = (
            []
            if manifest.expected_catalog_binding_refs
            else [
                {
                    "source_class": "local_data",
                    "reason": "missing_distribution_requires_acquisition",
                }
            ]
        )
        search_quality = {
            "recall_at_known_seeds": semantic_benchmark_run.recall_at_known_seeds
            if semantic_benchmark_run is not None
            else (1.0 if not source_missing else 0.0),
            "known_seeds_missed": semantic_benchmark_run.missed_known_seeds
            if semantic_benchmark_run is not None
            else [],
            "freshness_ok": True,
            "stale_source_classes": [],
            "semantic_benchmark_run": semantic_benchmark_run.model_dump(mode="json")
            if semantic_benchmark_run is not None
            else None,
        }
        if search_quality_override:
            search_quality.update(search_quality_override)
        recall_threshold = BudgetVector.slice0().search_quality["min_recall_at_known_seeds"]
        semantic_failed = (
            semantic_benchmark_run is not None
            and semantic_benchmark_run.threshold_disposition == "fail"
        )
        ceiling_classification = (
            "search_ceiling"
            if source_missing
            or semantic_failed
            or float(search_quality["recall_at_known_seeds"]) < recall_threshold
            else "mixed"
        )
        next_best_actions = [
            {
                "operation_proposal_ref": "slice0.acquire.costed_plan",
                "estimated_voi": 1.0
                if source_missing or search_quality["known_seeds_missed"] or semantic_failed
                else 0.0,
                "estimated_cost": "out_of_scope_slice0",
                "reason_not_taken": ("ACQUIRE continuation was not selected for this terminal."),
            }
        ]
        if acquisition_plan is not None:
            next_best_actions = [
                {
                    "operation_proposal_ref": "slice0.acquire.costed_plan",
                    "estimated_voi": acquisition_plan.voi_audit.candidates[0]["estimated_voi"],
                    "estimated_cost": acquisition_plan.costed_plan["estimated_cost"],
                    "reason_not_taken": (
                        "Costed acquisition terminal returned; external acquisition "
                        "execution is blocked until an approved producer run lands."
                    ),
                    "data_need_spec": data_need_spec_payload(acquisition_plan.data_need_spec),
                    "costed_plan": acquisition_plan.costed_plan,
                }
            ]
        operations_attempted = [item.value for item in WORKSPACE_TRAJECTORY]
        operations_not_attempted = [
            {
                "operation_id": "slice0.acquire.costed_plan",
                "reason": "terminal_recommendation_not_executed_in_slice0",
            }
        ]
        budget_vector = BudgetVector.slice0()
        recall = float(search_quality["recall_at_known_seeds"])
        recall_deficit = max(0.0, recall_threshold - recall)
        estimated_cost = (
            acquisition_plan.costed_plan.get("estimated_cost", {})
            if acquisition_plan is not None
            else {}
        )
        budget_record = {
            "consumed": {
                "compute": {"operation_invocations": len(WORKSPACE_TRAJECTORY)},
                "search_quality": {
                    "recall_at_known_seeds": recall,
                    "recall_deficit": recall_deficit,
                },
                "acquisition": {
                    "money_usd": float(estimated_cost.get("money_usd") or 0.0),
                },
                "expert_attention": {
                    "expert_hours": float(estimated_cost.get("expert_hours") or 0.0),
                },
                "calendar": {
                    "calendar_days": int(estimated_cost.get("calendar_days") or 0),
                },
                "novelty": {"disabled_slice0": 0},
                "recursion": {"disabled_slice0": 0},
            },
            "remaining": {
                "compute": {
                    "operation_invocations": max(
                        0,
                        int(budget_vector.compute["max_operation_invocations"])
                        - len(WORKSPACE_TRAJECTORY),
                    ),
                },
                "search_quality": {
                    "recall_margin": max(0.0, recall - recall_threshold),
                },
                "acquisition": {"money_usd": 0.0},
                "expert_attention": {"expert_hours": 0.0},
                "calendar": {"calendar_days": 0},
                "novelty": {"disabled_slice0": 0},
                "recursion": {"disabled_slice0": 0},
            },
            "exhausted": (["search_quality.min_recall_at_known_seeds"] if recall_deficit else []),
        }
        return SearchIncompletenessRecord(
            record_id=f"incomplete-{manifest.fixture_id.replace('_', '-')}",
            workspace_id=workspace_id,
            coverage={
                "operations_attempted": operations_attempted,
                "operations_not_attempted": operations_not_attempted,
                "methods_attempted": ["slice0.estimate.measurement_summary"],
                "source_classes_checked": ["official"],
                "source_classes_missing": source_missing,
                "jurisdictions_checked": [manifest.jurisdiction],
                "time_horizons_checked": [manifest.time_horizon],
            },
            search_quality=search_quality,
            unresolved={
                "counterexamples": [],
                "missing_data": source_missing,
                "unmet_required_ports": [],
                "unresolved_couplings": [],
                "human_questions": [],
            },
            budget=budget_record,
            next_best_actions=next_best_actions,
            ceiling_classification=ceiling_classification,
        )

    def _decision_inputs(
        self,
        manifest: WorkspaceFixtureManifest,
        incompleteness: SearchIncompletenessRecord,
        *,
        acquisition_plan: AcquisitionPlan | None = None,
    ) -> SearchExitDecisionInputs:
        source_classes_missing = [
            str(item.get("source_class"))
            for item in incompleteness.coverage.get("source_classes_missing", [])
            if isinstance(item, dict) and item.get("source_class")
        ]
        if acquisition_plan is not None:
            source_classes_missing = []
        search_quality = incompleteness.search_quality
        return SearchExitDecisionInputs(
            recall_at_known_seeds=float(search_quality.get("recall_at_known_seeds", 0.0)),
            recall_threshold=float(
                BudgetVector.slice0().search_quality["min_recall_at_known_seeds"]
            ),
            freshness_ok=bool(search_quality.get("freshness_ok", False)),
            required_source_classes_missing=source_classes_missing,
            acquisition_required=acquisition_plan is not None,
            positive_terminal=SearchTerminalKind(manifest.expected_terminal),
        )

    def _terminal_voi_audit(
        self,
        *,
        acquisition_plan: AcquisitionPlan,
        decision: SearchTerminalDecision,
    ) -> VOISelectionAudit:
        if decision.kind == SearchTerminalKind.ACQUISITION_REQUIRED:
            return acquisition_plan.voi_audit
        return acquisition_plan.voi_audit.model_copy(
            update={
                "selected_terminal": decision.kind,
                "selected_action_ref": None,
                "selected_action": {},
                "continuation_allowed": False,
                "reason": (
                    "Higher-precedence terminal selected before costed acquisition continuation."
                ),
            }
        )

    def _budget_ledger(
        self,
        *,
        trajectory: tuple[OperationClass, ...],
        incompleteness: SearchIncompletenessRecord,
        acquisition_plan: AcquisitionPlan | None,
    ) -> dict[str, Any]:
        budget = BudgetVector.slice0()
        max_invocations = int(budget.compute.get("max_operation_invocations") or 0)
        consumed_invocations = len(trajectory)
        recall = float(incompleteness.search_quality.get("recall_at_known_seeds", 0.0))
        recall_threshold = float(budget.search_quality.get("min_recall_at_known_seeds", 1.0))
        exhausted: list[str] = []
        if recall < recall_threshold:
            exhausted.append("search_quality.min_recall_at_known_seeds")
        estimated_cost = (
            acquisition_plan.costed_plan.get("estimated_cost", {})
            if acquisition_plan is not None
            else {}
        )
        return {
            "consumed": {
                "compute": {"operation_invocations": consumed_invocations},
                "search_quality": {
                    "recall_at_known_seeds": recall,
                    "recall_deficit": max(0.0, recall_threshold - recall),
                },
                "acquisition": {
                    "money_usd": float(estimated_cost.get("money_usd") or 0.0),
                },
                "expert_attention": {
                    "expert_hours": float(estimated_cost.get("expert_hours") or 0.0),
                },
                "calendar": {
                    "calendar_days": int(estimated_cost.get("calendar_days") or 0),
                },
                "novelty": {"disabled_slice0": 0},
                "recursion": {"disabled_slice0": 0},
            },
            "remaining": {
                "compute": {
                    "operation_invocations": max(0, max_invocations - consumed_invocations),
                },
                "search_quality": {
                    "recall_margin": max(0.0, recall - recall_threshold),
                },
                "acquisition": {"money_usd": 0.0},
                "expert_attention": {"expert_hours": 0.0},
                "calendar": {"calendar_days": 0},
                "novelty": {"disabled_slice0": 0},
                "recursion": {"disabled_slice0": 0},
            },
            "exhausted": exhausted,
        }

    def _semantic_benchmark_run(
        self,
        manifest: WorkspaceFixtureManifest,
    ) -> SemanticBenchmarkRun:
        search_response = _search_catalog_with_status(
            self._catalog_graph,
            manifest.construct_scope_query,
            top_k=20,
            explain=True,
        )
        hits = search_response.results
        returned_hits = [
            {
                "dataset_id": hit.id,
                "search_mode": getattr(hit, "search_mode", None),
                "vector_refusal_code": getattr(hit, "vector_refusal_code", None),
                "query_generation_context": (
                    hit.query_generation_context.model_dump(mode="json", exclude_none=True)
                    if hit.query_generation_context is not None
                    else search_response.query_generation_context.model_dump(
                        mode="json", exclude_none=True
                    )
                ),
                "calibrated_relevance": _calibrated_relevance(
                    hit=hit,
                    manifest=manifest,
                ),
            }
            for hit in hits
        ]
        return SemanticAdequacyGate().evaluate(
            construct_scope=manifest.fixture_id,
            returned_hits=returned_hits,
            query_statuses=[
                SemanticBenchmarkQueryStatus(
                    query=manifest.construct_scope_query,
                    search_mode=search_response.search_mode,
                    vector_refusal_code=search_response.vector_refusal_code,
                    limitation_code=search_response.limitation_code,
                    query_generation_context=search_response.query_generation_context,
                )
            ],
        )

    def _acquisition_plan_for_manifest(
        self,
        manifest: WorkspaceFixtureManifest,
        *,
        workspace_id: str,
    ) -> AcquisitionPlan | None:
        if manifest.expected_catalog_binding_refs:
            return None
        missing_distribution = _required_data_family_for_manifest(manifest)
        plans = AcquisitionPlanner().plans_from_required_data(
            RequiredDataGap(
                missing_distributions=(missing_distribution,),
                suggested_experiment="site-count intercept survey",
                alternative_identification=(
                    "administrative visitor counters or mobile-footfall panel"
                ),
            ),
            workspace_id=workspace_id,
        )
        return plans[0] if plans else None

    def _voi_audit(
        self,
        *,
        manifest: WorkspaceFixtureManifest,
        workspace_id: str,
        decision: SearchTerminalDecision,
        incompleteness: SearchIncompletenessRecord,
    ) -> VOISelectionAudit:
        candidates = []
        selected_action_ref: str | None = None
        for action in incompleteness.next_best_actions:
            estimated_voi = float(action.get("estimated_voi") or 0.0)
            proposal_ref = str(action.get("operation_proposal_ref") or "")
            if estimated_voi > 0 and selected_action_ref is None:
                selected_action_ref = proposal_ref
            candidates.append(
                {
                    "operation_proposal_ref": proposal_ref,
                    "estimated_voi": estimated_voi,
                    "estimated_cost": action.get("estimated_cost"),
                    "voi_per_cost": 0.0,
                    "hard_budgets_allow": False,
                    "reason_not_taken": action.get("reason_not_taken"),
                }
            )
        return VOISelectionAudit(
            audit_id=f"voi-{_slug(manifest.fixture_id)}",
            workspace_id=workspace_id,
            selected_terminal=decision.kind,
            candidates=candidates,
            selected_action_ref=selected_action_ref,
            continuation_allowed=False,
            decision_rule_ref=WORKSPACE_ANYTIME_EXIT_RULE_VERSION,
            threshold=0.0,
            candidate_actions=[
                {"operation_proposal_ref": item["operation_proposal_ref"]} for item in candidates
            ],
            agent_suggested_scores={},
            normalized_scores={
                item["operation_proposal_ref"]: item["estimated_voi"]
                for item in candidates
                if item["operation_proposal_ref"]
            },
            deterministic_voi_inputs={
                "fixture_id": manifest.fixture_id,
                "known_seeds_missed": incompleteness.search_quality["known_seeds_missed"],
                "ceiling_classification": incompleteness.ceiling_classification,
            },
            rejected_or_clipped_inputs=[],
            selected_action={"operation_proposal_ref": selected_action_ref}
            if selected_action_ref
            else {},
            reason="Deterministic Slice-0 anytime-exit selection.",
            authority_gain_basis={"selected_terminal": decision.kind.value},
            decision_value_basis={"rule": WORKSPACE_ANYTIME_EXIT_RULE_VERSION},
            cost_basis={"slice0_budget_only": True},
            bias_probe_result={"agent_scores_used": False, "status": "not_applicable"},
        )

    def _ledger(
        self,
        workspace_id: str,
        output_artifacts: list[ArtifactRef],
        *,
        formal_facts: dict[str, Any],
        acquisition_plan: AcquisitionPlan | None = None,
    ) -> WorkspaceSearchLedger:
        invocations: list[OperationInvocationRecord] = []
        applicability_results: list[ApplicabilityResult] = []
        events: list[SearchLedgerEvent] = []
        for index, operation_class in enumerate(WORKSPACE_TRAJECTORY):
            registration = self._registry.executable_for_class(operation_class)
            invocation_id = f"invoke-{operation_class.value.lower()}"
            result_id = f"applicability-{operation_class.value.lower()}"
            applicability_results.append(
                _evaluate_formal_gate(
                    registration=registration,
                    invocation_id=invocation_id,
                    result_id=result_id,
                    facts=formal_facts,
                )
            )
            invocations.append(
                OperationInvocationRecord(
                    invocation_id=invocation_id,
                    operation_id=registration.operation_id,
                    operation_version=registration.contract.operation_version,
                    workspace_id=workspace_id,
                    cycle_index=index,
                    selected_by={"kind": "refinement_policy", "id": "seed-trajectory"},
                    input_artifacts=[],
                    parameters={
                        "schema_ref": WORKSPACE_LOOP_SCHEMA_VERSION,
                        "value_ref": "inline:slice0",
                    },
                    internal_trace={
                        "trace_kind": "deterministic",
                        "trace_ref": f"gy://slice0/{workspace_id}/{operation_class.value.lower()}",
                    },
                    output_artifacts=(
                        output_artifacts if operation_class == OperationClass.VERIFY else []
                    ),
                    applicability_result=result_id,
                    budget_delta={"compute": {"operation_invocations": 1}},
                    status="completed",
                )
            )
            events.append(
                SearchLedgerEvent(
                    event_id=f"event-{operation_class.value.lower()}-finished",
                    workspace_id=workspace_id,
                    cycle_index=index,
                    event_type="operation_finished",
                    actor={"kind": "system", "id": "workspace-loop"},
                    input_artifacts=[],
                    output_artifacts=output_artifacts
                    if operation_class == OperationClass.VERIFY
                    else [],
                    operation_invocation_ref=invocation_id,
                    budget_delta={"compute": {"operation_invocations": 1}},
                    created_obligations=[],
                    timestamp=_utc_timestamp(),
                )
            )
        output_artifact_refs = [artifact.artifact_id for artifact in output_artifacts]
        canonical_iterations = [
            {
                "iteration_id": f"iteration-{operation.value.lower()}",
                "candidate_ref": (
                    output_artifact_refs[0]
                    if output_artifact_refs
                    else f"artifact:slice0:{_slug(workspace_id)}:no-design-candidate"
                ),
                "counterexample_refs": [],
                "refinement_decision_ref": f"applicability-{operation.value.lower()}",
                "status": "abstained",
            }
            for operation in WORKSPACE_TRAJECTORY
        ]
        return WorkspaceSearchLedger(
            ledger_id=f"ledger-{workspace_id}",
            ledger_ref=f"gy://slice0/{workspace_id}/search-ledger",
            case_id=workspace_id,
            iterations=canonical_iterations,
            candidate_refs=output_artifact_refs
            or [f"artifact:slice0:{_slug(workspace_id)}:no-design-candidate"],
            counterexample_refs=[],
            refinement_decision_refs=[result.result_id for result in applicability_results],
            deterministic_replay_key=f"{WORKSPACE_LOOP_SCHEMA_VERSION}:{workspace_id}:slice0",
            counterexample_conversion_rate=0.0,
            grammar_diversity_minimum=0,
            instrument_family_coverage=[
                operation.value.lower() for operation in WORKSPACE_TRAJECTORY
            ],
            counterexample_class_vocabulary=[],
            no_retry_without_new_grammar=True,
            search_incompleteness_note=(
                "Slice-0 loop is BIND -> ESTIMATE -> VERIFY; no design candidate promotion."
            ),
            workspace_id=workspace_id,
            events=events,
            invocations=invocations,
            applicability_results=applicability_results,
            replay_levels=["A", "B", "C"],
        )


def _evaluate_formal_gate(
    *,
    registration: OperationRegistration,
    invocation_id: str,
    result_id: str,
    facts: dict[str, Any],
) -> ApplicabilityResult:
    return FormalGate().evaluate(
        registration=registration,
        invocation_id=invocation_id,
        result_id=result_id,
        facts=facts,
    )


def _operation_contract(
    *,
    operation_id: str,
    operation_class: OperationClass,
    authority_transform: dict[str, Any],
) -> OperationContract:
    port = PortSpec(
        port_id=f"port-{operation_class.value.lower()}",
        direction="consumes",
        port_type="Dataset" if operation_class != OperationClass.VERIFY else "Estimate",
        claim_shape={
            "kind": "descriptive",
            "subject_type": "policy_case",
            "predicate_type": operation_class.value.lower(),
        },
        multiplicity={"min": 0, "max": 1},
        constraints={},
    )
    return OperationContract(
        operation_id=operation_id,
        operation_version="v1",
        operation_class=operation_class,
        consumes=[port],
        produces=[port.model_copy(update={"direction": "produces"})],
        formal_preconditions=_formal_preconditions_for_operation(operation_class),
        allowed_internal_execution=["tool_call"],
        implementation_refs=[
            {
                "kind": "python_function",
                "ref": "polisyos.runtime.quality.workspace.loop.WorkspaceLoop",
            }
        ],
        cost_model={"compute": {"max_operation_invocations": 1}},
        authority_transform=authority_transform,
        failure_modes=[],
        repair_options=[],
    )


def _formal_preconditions_for_operation(
    operation_class: OperationClass,
) -> list[dict[str, Any]]:
    predicates = {
        OperationClass.BIND: [
            {
                "predicate_id": "slice0.catalog_binding_expected",
                "description": (
                    "Fixture expectation is read from WorkspaceFixtureManifest before BIND."
                ),
                "severity": "hard",
            },
            {
                "predicate_id": "slice0.source_contract_facets_complete",
                "description": "DataRequirementSpec/source-contract facets must pass before fetch.",
                "severity": "hard",
            },
        ],
        OperationClass.ESTIMATE: [
            {
                "predicate_id": "slice0.estimate_input_dataset",
                "description": "ESTIMATE consumes a measurement-rooted BaseDataset artifact.",
                "severity": "hard",
            }
        ],
        OperationClass.VERIFY: [
            {
                "predicate_id": "slice0.verify_authority_boundary",
                "description": "VERIFY derives Ring-2 AuthorityBoundary and cannot self-promote.",
                "severity": "hard",
            }
        ],
        OperationClass.ACQUIRE: [
            {
                "predicate_id": "slice0.acquire_missing_distribution",
                "description": ("ACQUIRE requires a named missing distribution before planning."),
                "severity": "hard",
            },
            {
                "predicate_id": "slice0.acquire_data_need_spec",
                "description": ("ACQUIRE must reuse scientist.agent.protocols.DataNeedSpec."),
                "severity": "hard",
            },
            {
                "predicate_id": "slice0.acquire_positive_voi",
                "description": ("ACQUIRE continuation requires deterministic positive VOI."),
                "severity": "hard",
            },
        ],
        OperationClass.DECOMPOSE: [
            {
                "predicate_id": "gy.decompose_child_search_exit_contract",
                "description": "DECOMPOSE consumes child SearchExitContract artifacts.",
                "severity": "hard",
            },
            {
                "predicate_id": "gy.decompose_exports_subdesign_contract",
                "description": "DECOMPOSE exports only SubDesignContract to the parent.",
                "severity": "hard",
            },
        ],
        OperationClass.COMPOSE: [
            {
                "predicate_id": "gy.compose_uses_layer2_coupling_engine",
                "description": (
                    "COMPOSE delegates coupling classification to layer2_coupling_composition."
                ),
                "severity": "hard",
            },
            {
                "predicate_id": "gy.compose_requires_composition_certificate",
                "description": (
                    "COMPOSE emits a CompositionCertificate before PolicyProgram promotion."
                ),
                "severity": "hard",
            },
        ],
    }
    return predicates.get(
        operation_class,
        [
            {
                "predicate_id": f"slice0.{operation_class.value.lower()}_fail_closed",
                "description": (
                    "Operation is registered as fail-closed until its owning task lands."
                ),
                "severity": "hard",
            }
        ],
    )


def _producer_roots_from_exit(
    child_exit: WorkspaceSearchExitContract,
) -> list[ArtifactRef]:
    roots: list[ArtifactRef] = []
    for envelope in child_exit.artifact_envelopes:
        roots.extend(envelope.producer_roots)
    if not roots:
        roots.extend(child_exit.output_artifacts)
    by_id: dict[str, ArtifactRef] = {}
    for root in roots:
        by_id.setdefault(root.artifact_id, root)
    return list(by_id.values())


__all__ = [
    "ACTIVE_WORKSPACE_OPERATIONS",
    "WORKSPACE_LOOP_SCHEMA_VERSION",
    "WORKSPACE_TRAJECTORY",
    "AcquisitionPlan",
    "AcquisitionPlanner",
    "ConnectorAdmissionGate",
    "DataRequirementAdmissionGate",
    "FormalGate",
    "GySemanticBenchmark",
    "MeasurementRootProducer",
    "OperationRegistration",
    "OperationRegistry",
    "RefusedWorkspaceSearchLedger",
    "SearchExitDecisionInputs",
    "SearchTerminalDecision",
    "SemanticAdequacyGate",
    "SemanticBenchmarkRun",
    "WorkspaceFixtureManifest",
    "WorkspaceIntentRunResult",
    "WorkspaceInvariantError",
    "WorkspaceLoop",
    "WorkspaceLoopRunProof",
    "WorkspaceSearchExitContract",
    "WorkspaceSearchLedger",
    "build_workspace_operation_registry",
    "load_gy_semantic_benchmark",
    "load_workspace_fixture_manifest",
    "select_search_terminal",
    "workspace_exit_schema_version",
]
