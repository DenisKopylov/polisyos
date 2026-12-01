"""DS16-C03 — the typed producer contract for readiness and scientific-depth values.

`DS4-C23` removed two surfaces that were **minting** authority: `PublicSectorReadiness`
composed a readiness verdict from local thresholds, regexes, dwell state and disputes,
and `ScientificDepth` invented remedies, acquisition refs, E-values, claim extinction,
cohort timelines and stress rankings. C23 performed containment only and registered the
producer binding as debt owned by DS16.

This module is that binding. Every member of the retired inventory resolves here to
exactly one disposition, and the disposition is **served**, never inferred by the client.

Why the contract is a refusal register
--------------------------------------
The eleven retired value families carry scoped refusals in the DS16 projection.
Causal sensitivity analysis can compute E-values on compatible effect scales, and
Scientist stress tests can produce reports for configured scenarios. Selected E-value
and finite scenario diagnostics can accompany the inventory when their sources
reopen. The stress-ranking refusal describes the availability of an ordering rule.

So the contract does not define value fields that the runtime would populate with
`null`. That shape is `contract_only` by construction and is exactly what the capability
reality check names. Instead every member is a **typed refusal**: a first-class served
record carrying the reason the value is absent and, where one exists, the surface that
legitimately owns the real data. The refusal is a value the runtime can and does supply.

This is also what makes C05's behavioural assertion writable. A discriminated `state`
gives the surface a *distinguishable* "no value" that is not an absent key — an optional
field is how "unavailable" silently becomes "zero" one slice later.

What was NOT minted
-------------------
`ScientificDepth` bound generated identifiability correctly (DS4-C23's own wording), and
`identifiability` is served today on `QuantityUncertainty` and `DecisionPacketEffectSize`.
It is therefore not a member of this inventory; it is recorded as the one value the
retired surface consumed honestly.
"""

from __future__ import annotations

import hashlib
import json
from enum import StrEnum
from math import isclose
from typing import TYPE_CHECKING, Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts import (
    ArtifactRef,
    artifact_ref_identity_key,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
    validate_core_model_json_artifact,
)
from polisyos.core.security import get_current_access_scope_or_none
from polisyos.core.trace import RunTerminality
from polisyos.runtime.http.permissions import RuntimePermission, permissions_for_roles
from polisyos.runtime.http.services.adapters.core_run import load_terminal_core_run_source
from polisyos.runtime.http.services.control.observational_source_access import (
    _reader_source_read_scope,
    _require_source_read_owner,
)
from polisyos.scientist.policy_design import SelectedFiniteStressScenarios

if TYPE_CHECKING:
    from polisyos.core.artifacts import ArtifactStore
    from polisyos.runtime.http.services.run_index import IndexedRunRecord
    from polisyos.scientist.orchestration.engine import ExperimentState

INVENTORY_VERSION = "ds16-c05.1"

# The retired surfaces, kept as identity so a disposition can never drift from the
# module it was recovered from. `bc1d01001` is the DS4-C23 containment commit.
RETIRED_READINESS_MODULE = (
    "apps/runtime-dashboard/src/features/runs/domain/publicSectorReadiness.ts"
)
RETIRED_SCIENTIFIC_MODULE = "apps/runtime-dashboard/src/features/runs/domain/scientificDepth.ts"
RETIREMENT_COMMIT = "bc1d01001"


class AuthorityValueId(StrEnum):
    """Every value family the retired surfaces minted, recovered from their source."""

    READINESS_COMPOSITE_VERDICT = "readiness.composite_verdict"
    READINESS_LENS_PROJECTION = "readiness.lens_projection"
    READINESS_FAIRNESS_AUDIT = "readiness.fairness_audit"
    READINESS_HARM_ASSESSMENT = "readiness.harm_assessment"
    READINESS_EMBARGO_OVERLAY = "readiness.embargo_overlay"
    READINESS_SLOW_REVIEW = "readiness.slow_review"
    READINESS_REVOCATION_LEDGER = "readiness.revocation_ledger"
    SCIENTIFIC_IDENTIFIABILITY_REMEDY = "scientific.identifiability_remedy"
    SCIENTIFIC_SENSITIVITY_E_VALUE = "scientific.sensitivity_e_value"
    SCIENTIFIC_COHORT_TIMELINE = "scientific.cohort_timeline"
    SCIENTIFIC_STRESS_RANKING = "scientific.stress_ranking"


class AuthoritySurface(StrEnum):
    """Which retired surface owned the value.

    Server-supplied so a consumer never has to parse a value id to decide where a
    member belongs. Deriving the partition on the client would be a locally computed
    routing decision over authority data, which is the class of thing this slice exists
    to keep off the glass.
    """

    READINESS = "readiness"
    SCIENTIFIC = "scientific"


class ValueRefusalCode(StrEnum):
    """Why a value is refused. Every code is a property of the VALUE, never of effort."""

    NO_RUNTIME_COMPOSITION_RULE = "no_runtime_composition_rule"
    """No governed rule composes this value; composing one on the surface is the C23 sin."""

    NO_RUNTIME_ESTIMATOR = "no_runtime_estimator"
    """The projection has no selected result from an estimator for this value."""

    ANALYSIS_NOT_RUNTIME_RESIDENT = "analysis_not_runtime_resident"
    """The analysis exists offline only; serving it would establish a new capability."""

    NO_RUNTIME_PRODUCER = "no_runtime_producer"
    """The projection has no selected result from a producer for this value."""

    OWNED_BY_ANOTHER_SURFACE = "owned_by_another_surface"
    """Real data exists and is already served by a different, named owner."""


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RefusedAuthorityValue(_StrictModel):
    """A served, first-class refusal. The absence itself is the supplied value."""

    value_id: AuthorityValueId
    surface: AuthoritySurface
    state: Literal["refused"] = "refused"
    refusal_code: ValueRefusalCode
    reason: str = Field(min_length=1)
    retired_from: str = Field(min_length=1)
    owner_surface: str | None = None

    @model_validator(mode="after")
    def _owner_is_named_only_when_owned(self) -> Self:
        owned = self.refusal_code is ValueRefusalCode.OWNED_BY_ANOTHER_SURFACE
        if owned and not self.owner_surface:
            raise ValueError("owned_by_another_surface must name the owning surface")
        if not owned and self.owner_surface is not None:
            raise ValueError("only owned_by_another_surface may name an owning surface")
        return self


class SuppliedAuthorityValue(_StrictModel):
    """A value the runtime genuinely computes.

    The inventory holds none today. The variant exists so that a future supplied value
    slots in without a contract change, and so the discriminated union the surface reads
    is the same shape before and after.
    """

    value_id: AuthorityValueId
    surface: AuthoritySurface
    state: Literal["supplied"] = "supplied"
    metric_id: str = Field(min_length=1)
    point: float | None = None


AuthorityValue = Annotated[
    RefusedAuthorityValue | SuppliedAuthorityValue,
    Field(discriminator="state"),
]


class RunStressScenarioProjection(_StrictModel):
    """The selected Level5 finite diagnostic for this run."""

    schema_version: Literal["polisyos.runtime.workflow_stress_refutation_projection.v1"]
    predicate_status: Literal["recomputed"]
    score_status: Literal["available"]
    score_profile: Literal["finite_binary_scenario_v1"]
    score_reason: str = Field(min_length=1)
    robustness_score: float = Field(ge=0.0, le=1.0, allow_inf_nan=False)
    total_scenarios_evaluated: int = Field(ge=1)
    passed_count: int = Field(ge=0)
    intent_ref: ArtifactRef
    report_ref: ArtifactRef
    scenario_evidence: SelectedFiniteStressScenarios

    @model_validator(mode="after")
    def _verify_owner_read_shape(self) -> Self:
        if (
            self.report_ref.kind != "scientist.stress_test_report"
            or self.intent_ref.kind != "runtime.control_job_payload.workflow_run"
            or self.scenario_evidence.plan_ref.kind != "scientist.adversarial_plan"
            or self.scenario_evidence.outcome_basis_ref.kind != "scientist.stress_outcome_basis"
            or self.total_scenarios_evaluated != len(self.scenario_evidence.cases)
            or self.passed_count > self.total_scenarios_evaluated
        ):
            raise ValueError("selected_stress_projection_binding_invalid")
        for ref in (
            self.report_ref,
            self.intent_ref,
            self.scenario_evidence.plan_ref,
            self.scenario_evidence.outcome_basis_ref,
        ):
            if ref.manifest_profile_sha256 is None or ref.media_type != "application/json":
                raise ValueError("selected_stress_projection_profile_missing")
        return self


class RunSensitivityDiagnosticProjection(_StrictModel):
    """E-value for the selected completed binary TMLE diagnostic."""

    schema_version: Literal["polisyos.runtime.run_sensitivity_diagnostic_projection.v1"] = (
        "polisyos.runtime.run_sensitivity_diagnostic_projection.v1"
    )
    authority_purpose: Literal["diagnostic_candidate_only"]
    predicate_status: Literal["recomputed"] = "recomputed"
    method_fqn: Literal["causal.treatment_effects.tmle@1.0.0"]
    effect_scale: Literal["risk_ratio"]
    profile: Literal["selected_binary_tmle_risk_ratio.v1"]
    risk_ratio: float = Field(gt=0.0, allow_inf_nan=False)
    e_value: float = Field(ge=1.0, allow_inf_nan=False)
    result_ref: ArtifactRef
    observation_ref: ArtifactRef
    estimand_ref: ArtifactRef
    method_result_ref: ArtifactRef
    method_evidence_ref: ArtifactRef
    base_sensitivity_ref: ArtifactRef
    causal_completion_ref: ArtifactRef
    diagnostic_completion_ref: ArtifactRef


class RunAuthorityProjection(_StrictModel):
    """The complete disposition of the DS4-C23 inventory for one run.

    Completeness is enforced, not documented: a value silently dropped is the exact
    failure this slice exists to close, so the projection refuses to exist unless every
    `AuthorityValueId` is dispositioned exactly once.
    """

    run_id: str = Field(min_length=1)
    inventory_version: str = Field(min_length=1)
    retirement_commit: str = Field(min_length=1)
    values: tuple[AuthorityValue, ...]
    stress_scenarios: RunStressScenarioProjection | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    sensitivity_diagnostic: RunSensitivityDiagnosticProjection | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _inventory_is_complete_and_unique(self) -> Self:
        seen = [value.value_id for value in self.values]
        if len(seen) != len(set(seen)):
            raise ValueError("authority value inventory contains a duplicate member")
        if set(seen) != set(AuthorityValueId):
            missing = sorted(member.value for member in set(AuthorityValueId) - set(seen))
            raise ValueError(f"authority value inventory is incomplete: {missing}")
        return self


_READINESS_REFUSALS: tuple[tuple[AuthorityValueId, ValueRefusalCode, str, str | None], ...] = (
    (
        AuthorityValueId.READINESS_COMPOSITE_VERDICT,
        ValueRefusalCode.NO_RUNTIME_COMPOSITION_RULE,
        "No governed artifact defines how a readiness verdict is composed. The retired "
        "surface derived one from local thresholds, regexes, dwell state and disputes; "
        "the inputs are served by their own owners, the composition rule does not exist.",
        None,
    ),
    (
        AuthorityValueId.READINESS_LENS_PROJECTION,
        ValueRefusalCode.OWNED_BY_ANOTHER_SURFACE,
        "Stakeholder-lens projection is audience mapping, owned by the DS0/DS3 audience "
        "grammar. DS16 references that grammar and may not re-derive it.",
        "atlas audience mapping (DS0/DS3)",
    ),
    (
        AuthorityValueId.READINESS_FAIRNESS_AUDIT,
        ValueRefusalCode.ANALYSIS_NOT_RUNTIME_RESIDENT,
        "Fairness analysis is resident in the offline scientist and foundry packages and "
        "has no presence in the HTTP runtime. Serving it would establish an analysis "
        "capability, which this slice explicitly does not claim.",
        None,
    ),
    (
        AuthorityValueId.READINESS_HARM_ASSESSMENT,
        ValueRefusalCode.ANALYSIS_NOT_RUNTIME_RESIDENT,
        "Harm assessment is resident in the offline scientist and foundry packages and "
        "has no presence in the HTTP runtime. Serving it would establish an analysis "
        "capability, which this slice explicitly does not claim.",
        None,
    ),
    (
        AuthorityValueId.READINESS_EMBARGO_OVERLAY,
        ValueRefusalCode.NO_RUNTIME_PRODUCER,
        "No embargo concept exists anywhere in the source tree under any name; the "
        "retired overlay was constructed entirely on the surface.",
        None,
    ),
    (
        AuthorityValueId.READINESS_SLOW_REVIEW,
        ValueRefusalCode.NO_RUNTIME_PRODUCER,
        "Slow-review requirements were derived from browser dwell state held in local "
        "storage. Dwell time is interaction state and never became a runtime value.",
        None,
    ),
    (
        AuthorityValueId.READINESS_REVOCATION_LEDGER,
        ValueRefusalCode.NO_RUNTIME_PRODUCER,
        "No revocation ledger exists. The one 'revocation' token in the served schema is "
        "a step-up authentication class on a reissue endpoint, an unrelated concept.",
        None,
    ),
)

_SCIENTIFIC_REFUSALS: tuple[tuple[AuthorityValueId, ValueRefusalCode, str, str | None], ...] = (
    (
        AuthorityValueId.SCIENTIFIC_IDENTIFIABILITY_REMEDY,
        ValueRefusalCode.NO_RUNTIME_ESTIMATOR,
        "Identifiability state is served on QuantityUncertainty and was bound correctly "
        "by the retired surface. The run projection has no selected "
        "identification-remedy result. A dataset, RCT, or instrument recommendation "
        "requires a verified decision-specific causal diagnosis, its assumptions, and "
        "source evidence bound to that candidate remedy.",
        None,
    ),
    (
        AuthorityValueId.SCIENTIFIC_SENSITIVITY_E_VALUE,
        ValueRefusalCode.NO_RUNTIME_ESTIMATOR,
        "This projection has no selected E-value estimate for the run. "
        "Causal sensitivity analysis can compute E-values for compatible effect scales.",
        None,
    ),
    (
        AuthorityValueId.SCIENTIFIC_COHORT_TIMELINE,
        ValueRefusalCode.ANALYSIS_NOT_RUNTIME_RESIDENT,
        "Cohort transition analysis is resident offline and is not served per run; the "
        "retired timeline interpolated shares that no runtime computation produced.",
        None,
    ),
    (
        AuthorityValueId.SCIENTIFIC_STRESS_RANKING,
        ValueRefusalCode.NO_RUNTIME_PRODUCER,
        "This projection has no selected stress ranking for the run. "
        "Scientist stress tests can produce reports for configured scenarios.",
        None,
    ),
)


def _refusal(
    value_id: AuthorityValueId,
    code: ValueRefusalCode,
    reason: str,
    owner_surface: str | None,
) -> RefusedAuthorityValue:
    readiness = value_id.value.startswith("readiness.")
    return RefusedAuthorityValue(
        owner_surface=owner_surface,
        reason=" ".join(reason.split()),
        refusal_code=code,
        retired_from=RETIRED_READINESS_MODULE if readiness else RETIRED_SCIENTIFIC_MODULE,
        surface=AuthoritySurface.READINESS if readiness else AuthoritySurface.SCIENTIFIC,
        value_id=value_id,
    )


def authority_value_dispositions() -> tuple[AuthorityValue, ...]:
    """The inventory's dispositions, independent of any run."""

    return tuple(
        _refusal(value_id, code, reason, owner)
        for value_id, code, reason, owner in (*_READINESS_REFUSALS, *_SCIENTIFIC_REFUSALS)
    )


def build_run_authority_projection(
    run_id: str,
    *,
    stress_scenarios: RunStressScenarioProjection | None = None,
    sensitivity_diagnostic: RunSensitivityDiagnosticProjection | None = None,
) -> RunAuthorityProjection:
    """Produce the complete disposition of the retired inventory for one run.

    Every member is dispositioned for every run. The projection's own validator refuses
    an incomplete inventory, so a value cannot be dropped by omission.
    """

    values = authority_value_dispositions()
    if sensitivity_diagnostic is not None:
        values = tuple(
            value.model_copy(
                update={
                    "reason": (
                        "The selected E-value serves sensitivity diagnostics. "
                        "Governed decisions require independently admitted effect evidence."
                    )
                }
            )
            if isinstance(value, RefusedAuthorityValue)
            and value.value_id is AuthorityValueId.SCIENTIFIC_SENSITIVITY_E_VALUE
            else value
            for value in values
        )
    return RunAuthorityProjection(
        inventory_version=INVENTORY_VERSION,
        retirement_commit=RETIREMENT_COMMIT,
        run_id=run_id,
        values=values,
        stress_scenarios=stress_scenarios,
        sensitivity_diagnostic=sensitivity_diagnostic,
    )


_BINARY_SENSITIVITY_NODE = "scientist.node_run_binary_risk_sensitivity@1.0.0"
_CAUSAL_EVALUATION_NODE = "scientist.node_run_causal_evaluation@2.0.0"
_TMLE_METHOD = "causal.treatment_effects.tmle@1.0.0"


def _binary_sensitivity_inputs(state: ExperimentState) -> tuple[ArtifactRef, ...]:
    observation_ref = state.observational_data_ref
    if observation_ref is None:
        raise ValueError("binary_sensitivity_observation_not_selected")
    return (
        observation_ref,
        state.inputs["causal_binary_event_estimand_ref"],
        state.artifacts_index["causal_method_result_ref"],
        state.artifacts_index["causal_method_evidence_ref"],
        state.artifacts_index["sensitivity_result_ref"],
    )


def read_run_sensitivity_diagnostic(
    run: IndexedRunRecord, *, store: ArtifactStore
) -> RunSensitivityDiagnosticProjection | None:
    """Reopen the same-run candidate diagnostic from its selected Core evidence.

    Args:
        run: The indexed run after Runtime's tenant access check.
        store: Runtime's enforcing artifact reader.

    Returns:
        The recomputed diagnostic when its producer and selected support can be reopened.
    """
    scope = get_current_access_scope_or_none()
    if (
        scope is None
        or run.source_kind != "core_run"
        or run.summary.run_terminality != RunTerminality.TERMINAL
        or run.trace_path is None
        or run.experiment_state_ref is None
        or run.experiment_state_ref.manifest_profile_sha256 is None
        or run.workflow_report_ref is None
        or not scope.cell_id
        or not (scope.user_sub or scope.spiffe_id)
        or (scope.tenant_id, scope.cell_id) != (run.details.tenant_id, run.details.cell_id)
        or RuntimePermission.RUNS_VIEW not in permissions_for_roles(scope.roles)
        or not any(ref.kind == "ir.sensitivity_result" for ref in run.details.root_artifacts)
    ):
        return None

    from polisyos.core.run.custody import read_runtime_invocation_attempts
    from polisyos.ir.analytics import (
        BinaryRiskSensitivityResult,
        CausalEffectReport,
        CausalMethod,
        EstimationStatus,
        SensitivityResult,
        load_sensitivity_result,
        validate_binary_event_estimand,
    )
    from polisyos.ir.registry import CausalSensitivityResultRef
    from polisyos.scientist.orchestration.engine import ExperimentState, WorkflowSpec

    try:
        _require_source_read_owner(store, _reader_source_read_scope(scope.tenant_id, scope.cell_id))
        state = validate_core_model_json_artifact(ExperimentState, store, run.experiment_state_ref)
        if state.run_id != run.run_id:
            return None
        result_ref = state.artifacts_index["binary_risk_sensitivity_result_ref"]
        sources = _binary_sensitivity_inputs(state)
        if any(
            ref.manifest_profile_sha256 is None or ref.media_type != "application/json"
            for ref in (result_ref, *sources)
        ):
            return None
        observation_ref, estimand_ref, method_result_ref, method_evidence_ref, base_ref = sources

        terminal = load_terminal_core_run_source(
            store=store, core_runs_root=run.run_dir.parent, run_id=run.run_id
        )
        if (
            terminal.manifest_ref != run.details.manifest_ref
            or terminal.workflow_finalization_ref is None
            or (terminal.tenant_id, terminal.cell_id) != (scope.tenant_id, scope.cell_id)
        ):
            return None
        finalization = load_core_json_artifact(store, terminal.workflow_finalization_ref)
        if (
            not isinstance(finalization, dict)
            or ArtifactRef.model_validate(finalization.get("final_state_ref"))
            != run.experiment_state_ref
        ):
            return None
        workflow_ref = ArtifactRef.model_validate(finalization.get("workflow_spec_ref"))
        terminal_outputs = tuple(map(artifact_ref_identity_key, terminal.manifest.outputs))
        result_identity = artifact_ref_identity_key(result_ref)
        if terminal_outputs.count(result_identity) != 1:
            return None

        attempts = read_runtime_invocation_attempts(
            store,
            terminal.trace_path,
            run_id=run.run_id,
            terminal_manifest_ref=terminal.manifest_ref,
            workflow_finalization_ref=terminal.workflow_finalization_ref,
        )
        leaves = [
            (index, attempt)
            for index, attempt in enumerate(attempts)
            if attempt.basis.component_id == _BINARY_SENSITIVITY_NODE
            and attempt.basis.node_alias == "run_binary_risk_sensitivity"
            and attempt.basis.workflow_spec_ref == workflow_ref
        ]
        if not leaves:
            return None
        leaf_index, leaf = leaves[-1]
        if (
            leaf.basis.implementation_identity is None
            or leaf.outcome is None
            or leaf.outcome.status != "ok"
            or leaf.outcome_ref is None
            or tuple(map(artifact_ref_identity_key, leaf.outcome.output_refs)) != (result_identity,)
        ):
            return None
        leaf_input = validate_core_model_json_artifact(
            ExperimentState, store, leaf.basis.input_state_ref
        )
        if leaf_input.run_id != run.run_id or _binary_sensitivity_inputs(leaf_input) != sources:
            return None
        causal_outputs = set(map(artifact_ref_identity_key, sources[2:]))
        causal_attempts = [
            (index, attempt)
            for index, attempt in enumerate(attempts)
            if attempt.basis.component_id == _CAUSAL_EVALUATION_NODE
            and attempt.basis.node_alias == "run_causal_evaluation"
            and attempt.basis.workflow_spec_ref == workflow_ref
        ]
        if not causal_attempts:
            return None
        causal_index, causal = causal_attempts[-1]
        if (
            causal_index >= leaf_index
            or causal.basis.implementation_identity is None
            or causal.outcome_ref is None
            or causal.outcome is None
            or causal.outcome.status != "ok"
            or not causal_outputs.issubset(
                map(artifact_ref_identity_key, causal.outcome.output_refs)
            )
        ):
            return None
        causal_input = validate_core_model_json_artifact(
            ExperimentState, store, causal.basis.input_state_ref
        )
        if (
            causal_input.run_id != run.run_id
            or causal_input.observational_data_ref != observation_ref
        ):
            return None

        from polisyos.scientist.orchestration.engine import (
            matches_retained_binary_sensitivity_component_identity,
        )

        workflow = validate_core_model_json_artifact(WorkflowSpec, store, workflow_ref)
        for attempt in (causal, leaf):
            selected = [node for node in workflow.nodes if node.alias == attempt.basis.node_alias]
            if (
                len(selected) != 1
                or str(selected[0].node_id) != attempt.basis.component_id
                or not matches_retained_binary_sensitivity_component_identity(
                    attempt.basis,
                    attempt.basis.component_id,
                    selected[0].params,
                )
            ):
                return None

        ir_store = ensure_ir_artifact_store(store)
        result = load_sensitivity_result(
            ir_store, CausalSensitivityResultRef.model_validate(result_ref.model_dump(mode="json"))
        )
        if not isinstance(result, BinaryRiskSensitivityResult):
            return None
        candidate = result.binary_risk_candidate
        selected_basis = tuple(
            ArtifactRef.model_validate(ref.model_dump(mode="json"))
            for ref in (
                candidate.observational_data_ref,
                candidate.estimand_ref,
                candidate.method_result_ref,
                candidate.method_evidence_ref,
            )
        )
        if candidate.run_id != run.run_id or selected_basis != sources[:4]:
            return None
        manifest = store.get_manifest(result_ref)
        base_edges = [edge for edge in manifest.inputs if edge.role == "causal_base_sensitivity"]
        if base_edges != [input_ref_from_artifact_ref(base_ref, role="causal_base_sensitivity")]:
            return None

        validate_binary_event_estimand(
            ir_store, candidate.estimand_ref, candidate.observational_data_ref
        )
        if not store.verify(observation_ref).ok:
            return None
        base = load_sensitivity_result(
            ir_store, CausalSensitivityResultRef.model_validate(base_ref.model_dump(mode="json"))
        )
        if type(base) is not SensitivityResult or base.schema_version != "1.0":
            return None
        evidence = load_core_json_artifact(store, method_evidence_ref)
        if (
            not isinstance(evidence, dict)
            or evidence.get("method_fqn") != _TMLE_METHOD
            or evidence.get("result_ref") != str(method_result_ref.artifact_id)
            or evidence.get("method_result_ref") != method_result_ref.model_dump(mode="json")
        ):
            return None
        method = load_core_json_artifact(store, method_result_ref)
        if not isinstance(method, dict):
            return None
        report = CausalEffectReport.model_validate(method.get("report"))
        if (
            report.method is not CausalMethod.TMLE
            or report.status is not EstimationStatus.SUCCESS
            or report.point_estimate is None
            or not isclose(
                candidate.risk_treated - candidate.risk_control,
                report.point_estimate,
                rel_tol=0.0,
                abs_tol=1e-12,
            )
        ):
            return None

        return RunSensitivityDiagnosticProjection(
            authority_purpose=candidate.authority_purpose,
            method_fqn=_TMLE_METHOD,
            effect_scale=candidate.effect_scale,
            profile=candidate.profile,
            risk_ratio=candidate.risk_ratio,
            e_value=candidate.e_value,
            result_ref=result_ref,
            observation_ref=observation_ref,
            estimand_ref=estimand_ref,
            method_result_ref=method_result_ref,
            method_evidence_ref=method_evidence_ref,
            base_sensitivity_ref=base_ref,
            causal_completion_ref=causal.outcome_ref,
            diagnostic_completion_ref=leaf.outcome_ref,
        )
    except (KeyError, OSError, RuntimeError, TypeError, ValueError):
        return None


def authority_value_inventory_artifact() -> dict[str, object]:
    """The persisted, content-addressed form of the contract.

    Run-independent by construction: the dispositions are properties of the values, not
    of any run, so the artifact would be a lie if a run id could change it.
    """

    dispositions = [value.model_dump(mode="json") for value in authority_value_dispositions()]
    payload: dict[str, object] = {
        "inventory_version": INVENTORY_VERSION,
        "member_count": len(dispositions),
        "retired_modules": [RETIRED_READINESS_MODULE, RETIRED_SCIENTIFIC_MODULE],
        "retirement_commit": RETIREMENT_COMMIT,
        "values": dispositions,
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {**payload, "content_sha256": f"sha256:{digest}"}
