"""Public analytics normative arbitration module API."""

from __future__ import annotations

import math
from enum import Enum
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.ir.analytics._owner_admission import (
    OwnedJSONRepresentation as _OwnedJSONRepresentation,
)
from polisyos.ir.analytics._owner_admission import (
    declare_model_owner as _declare_model_owner,
)
from polisyos.ir.analytics._owner_admission import (
    owner_profile_for_spec as _owner_profile_for_spec,
)
from polisyos.ir.artifacts import ArtifactStore, InputRef  # noqa: TC001
from polisyos.ir.artifacts.io import _get_owned_json_artifact, _put_owned_json_artifact
from polisyos.ir.migrations.base import CompatibilityMode as _CompatibilityMode
from polisyos.ir.model_layer.canon import CanonSpec
from polisyos.ir.registry.refs import NormativeArbitrationResultRef

if TYPE_CHECKING:
    from polisyos.ir.governance.problem_frame import NormativeArbitrationPolicy
else:
    from polisyos.ir.governance.problem_frame import NormativeArbitrationPolicy


class ArbitrationOption(str, Enum):
    """Arbitration option public type."""

    BASELINE = "baseline"
    PROPOSAL = "proposal"
    INDETERMINATE = "indeterminate"


class NormativeModelCompleteness(str, Enum):
    """Normative model completeness public type."""

    COMPLETE = "complete"
    PARTIAL = "partial"


class NormativeAuditStatus(str, Enum):
    """Normative audit status public type."""

    SATISFIED = "satisfied"
    VIOLATED = "violated"
    UNEVALUATED = "unevaluated"


class OptionOutcomeMatrix(BaseModel):
    """Option outcome matrix data model."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    option: ArbitrationOption
    binding_values: dict[str, float] = Field(default_factory=dict)
    notes: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_binding_values(self) -> OptionOutcomeMatrix:
        for key, value in self.binding_values.items():
            if not math.isfinite(value):
                raise ValueError(f"binding_values.{key} must be finite")
        return self


class StakeholderUtilitySummary(BaseModel):
    """Record one stakeholder's supplied baseline and proposal utility values.

    The summary carries the reported utility delta, welfare weight, and notes;
    it validates that numeric values are finite but does not derive or authorize
    the values.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    stakeholder_id: str
    baseline_utility: float = 0.0
    proposal_utility: float = 0.0
    delta_utility: float = 0.0
    welfare_weight: float = Field(default=1.0, ge=0.0)
    weighted_welfare_delta: float | None = Field(
        default=None,
        allow_inf_nan=False,
        exclude_if=lambda value: value is None,
        description="Sum of the separately weighted utility term deltas.",
    )
    notes: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_numbers(self) -> StakeholderUtilitySummary:
        for value in (
            self.baseline_utility,
            self.proposal_utility,
            self.delta_utility,
            self.welfare_weight,
        ):
            if not math.isfinite(value):
                raise ValueError("stakeholder utility summary values must be finite")
        return self


class RightsAuditEntry(BaseModel):
    """Record a right's reported comparison status for one stakeholder.

    The entry carries the comparison rule, optional binding reference, threshold,
    observed value, and notes; it records an audit result rather than establishing
    the authority of the right or its evidence.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    right_id: str
    stakeholder_id: str
    binding_ref: str | None = None
    status: NormativeAuditStatus
    compare_to: str
    operator: str
    threshold: float | int | str | bool | None = None
    observed_value: float | int | str | bool | None = None
    notes: list[str] = Field(default_factory=list)


class HardConstraintAuditEntry(BaseModel):
    """Record the reported evaluation status and values for one hard constraint.

    Operator, threshold, proposal value, baseline value, and notes are supplied
    by the evaluating workflow; this data model does not evaluate the constraint.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    constraint_id: str
    status: NormativeAuditStatus
    operator: str | None = None
    threshold: float | int | str | bool | None = None
    proposal_value: float | int | str | bool | None = None
    baseline_value: float | int | str | bool | None = None
    notes: list[str] = Field(default_factory=list)


class PolicyOutcome(BaseModel):
    """Policy outcome public type."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    policy: NormativeArbitrationPolicy
    selected_option: ArbitrationOption
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    rationale: str
    metrics: dict[str, float | int | str | bool | None] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)


class ResidualDissent(BaseModel):
    """Residual dissent public type."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    policy: NormativeArbitrationPolicy
    preferred_option: ArbitrationOption
    rationale: str


class NormativeProvenance(BaseModel):
    """Normative provenance public type."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    trinity_bundle_ref: str | None = None
    distributional_report_ref: str | None = None
    legal_report_ref: str | None = None
    metrics_ref: str | None = None
    simulation_result_ref: str | None = None
    uncertainty_refs: list[str] = Field(default_factory=list)


class TradeoffCertificate(BaseModel):
    """Tradeoff certificate public type."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    selected_policy: NormativeArbitrationPolicy
    selected_option: ArbitrationOption
    winners: list[str] = Field(default_factory=list)
    losers: list[str] = Field(default_factory=list)
    residual_dissent: list[ResidualDissent] = Field(default_factory=list)
    rights_violations: list[str] = Field(default_factory=list)
    hard_constraint_violations: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class NormativeArbitrationResult(BaseModel):
    """Represent a proposal-versus-baseline normative arbitration result.

    The result groups option outcomes, stakeholder utilities, rights and hard-
    constraint audit rows, policy outcomes, the selected policy and option,
    dissent, trade-off summary, provenance, and warnings. Validation checks that
    the selected policy and baseline/proposal options are represented; the record
    does not itself grant legal or institutional authority.
    """

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        json_schema_extra={
            "title": "NormativeArbitrationResult",
            "description": "Formal value-conflict arbitration output for proposal vs baseline.",
        },
    )

    schema_version: str = Field("1.0", pattern=r"^\d+\.\d+$")
    comparison_mode: str = "proposal_vs_baseline"
    model_completeness: NormativeModelCompleteness = NormativeModelCompleteness.PARTIAL
    option_matrix: list[OptionOutcomeMatrix] = Field(default_factory=list, min_length=2)
    per_stakeholder_utility: list[StakeholderUtilitySummary] = Field(default_factory=list)
    rights_audit: list[RightsAuditEntry] = Field(default_factory=list)
    hard_constraint_audit: list[HardConstraintAuditEntry] = Field(default_factory=list)
    policy_outcomes: list[PolicyOutcome] = Field(default_factory=list, min_length=1)
    selected_policy: NormativeArbitrationPolicy
    selected_option: ArbitrationOption
    winners: list[str] = Field(default_factory=list)
    losers: list[str] = Field(default_factory=list)
    residual_dissent: list[ResidualDissent] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    tradeoff_certificate: TradeoffCertificate
    provenance: NormativeProvenance = Field(default_factory=NormativeProvenance)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_selected_policy(self) -> NormativeArbitrationResult:
        policy_ids = {item.policy for item in self.policy_outcomes}
        if self.selected_policy not in policy_ids:
            raise ValueError("selected_policy must be present in policy_outcomes")
        option_ids = {item.option for item in self.option_matrix}
        if (
            ArbitrationOption.BASELINE not in option_ids
            or ArbitrationOption.PROPOSAL not in option_ids
        ):
            raise ValueError("option_matrix must include baseline and proposal entries")
        return self


_NORMATIVE_ARBITRATION_RESULT_OWNER = _declare_model_owner(
    NormativeArbitrationResult,
    contract_id="ir.analytics.normative_arbitration_result.owner.v1",
    dto_fqn="polisyos.ir.analytics.normative_arbitration.NormativeArbitrationResult",
    abi_key="ir.analytics.normative_arbitration_result.dto-abi.v1",
    registry_key="ir.normative_arbitration_result",
    kind="ir.normative_arbitration_result",
    media_type="application/json",
    purpose="normative_arbitration_result",
    policy_revision="ir.analytics.normative_arbitration_result.admission.v1",
    accepted_wire_policies=(("ir.analytics.normative_arbitration_result.wire-law", "1"),),
    payload_version_field="schema_version",
    validate_profile=_owner_profile_for_spec(
        CanonSpec(forbid_floats=False),
        profile_ref=None,
    ),
    representations=(
        _OwnedJSONRepresentation(
            schema_name="ir.normative_arbitration_result",
            schema_version="1.0",
            payload_version="1.0",
            wire_policy_ref="ir.analytics.normative_arbitration_result.wire-law",
            wire_policy_revision="1",
            profile_ref=None,
            compatibility=_CompatibilityMode.NONE,
            notes=(
                (
                    "Exact owner-bound normative arbitration result tuple"
                    "; unknown history remains opaque."
                ),
            ),
            readable=True,
            writable=True,
            current=True,
            default_write=True,
            readable_from=(),
        ),
    ),
)


def persist_normative_arbitration_result(
    store: ArtifactStore,
    result: NormativeArbitrationResult,
    *,
    inputs: list[InputRef] | None = None,
    schema_name: str = "ir.normative_arbitration_result",
    schema_version: str = "1.0",
) -> NormativeArbitrationResultRef:
    """Persist normative arbitration result through its declared artifact owner."""
    ref = _put_owned_json_artifact(
        store,
        result.model_dump(mode="json"),
        owner=_NORMATIVE_ARBITRATION_RESULT_OWNER,
        schema_name=schema_name,
        schema_version=schema_version,
        inputs=inputs,
        canon_spec=CanonSpec(forbid_floats=False),
    )
    return NormativeArbitrationResultRef.model_validate(ref)


def load_normative_arbitration_result(
    store: ArtifactStore,
    ref: NormativeArbitrationResultRef,
) -> NormativeArbitrationResult:
    """Load a normative arbitration result after exact owner admission."""
    return _get_owned_json_artifact(
        store,
        ref,
        owner=_NORMATIVE_ARBITRATION_RESULT_OWNER,
    )


__all__ = [
    "ArbitrationOption",
    "HardConstraintAuditEntry",
    "NormativeArbitrationResult",
    "NormativeAuditStatus",
    "NormativeModelCompleteness",
    "NormativeProvenance",
    "OptionOutcomeMatrix",
    "PolicyOutcome",
    "ResidualDissent",
    "RightsAuditEntry",
    "StakeholderUtilitySummary",
    "TradeoffCertificate",
    "load_normative_arbitration_result",
    "persist_normative_arbitration_result",
]
