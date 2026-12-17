"""Validation-report contracts used when IR payload repair or schema checks fail."""

from __future__ import annotations

import difflib
import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from polisyos.ir.artifacts import ArtifactStore, InputRef  # noqa: TC001
from polisyos.ir.artifacts.contracts import ArtifactOwnerDeclaration, CanonInfo
from polisyos.ir.artifacts.io import _get_owned_json_artifact, _put_owned_json_artifact
from polisyos.ir.migrations.base import (
    CompatibilityMode,
    IRRepresentationRegistration,
    ResolvedSchemaAdmission,
    register_ir_representation,
    register_schema_version,
)
from polisyos.ir.model_layer.canon import CanonSpec, CanonViolation
from polisyos.ir.registry.refs import ValidationReportRef

if TYPE_CHECKING:
    from collections.abc import Iterable


class ValidationIssue(BaseModel):
    """Represent one normalized validation failure that governance/reporting can persist."""

    loc: list[str | int]
    message: str
    error_type: str
    input_value: Any | None = None
    path: str | None = None
    code: str | None = None
    expected: Any | None = None
    actual: Any | None = None
    severity: str | None = None
    model_config = ConfigDict(extra="forbid")


Phase5ComponentStatus = Literal["pass", "warn", "fail", "blocked", "not_applicable", "not_run"]
Phase5ValidationVerdict = Literal["pass", "warn", "fail", "blocked"]
Phase5Readiness = Literal["ready", "monitor", "restricted", "blocked"]
Phase5Currentness = Literal["recomputed", "not_established"]
Phase5ReissueStatus = Literal[
    "not_requested",
    "prior_basis_unestablished",
    "prior_target_mismatch",
    "rules_changed_same_inputs",
    "same_rules_same_inputs",
    "input_basis_changed",
    "reissue_basis_not_established",
]


class Phase5ArtifactIdentity(BaseModel):
    """Preserve a selected immutable artifact view in a Phase-5 basis."""

    model_config = ConfigDict(extra="forbid", strict=True)

    artifact_id: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    kind: str = Field(min_length=1)
    media_type: str = Field(min_length=1)
    manifest_profile_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")


class Phase5SelectedInput(BaseModel):
    """Bind one role, exact selected artifact view, content, and manifest time."""

    model_config = ConfigDict(extra="forbid", strict=True)

    role: str = Field(min_length=1)
    artifact: Phase5ArtifactIdentity
    payload_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    manifest_created_at: str = Field(min_length=1)
    schema_name: str | None = None
    schema_version: str | None = None
    producer_component: str | None = None
    producer_version: str | None = None

    @field_validator("manifest_created_at")
    @classmethod
    def _require_aware_manifest_time(cls, value: str) -> str:
        """Require a parseable time with an explicit UTC offset."""
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError("manifest_created_at must include a timezone")
        return value


class Phase5InvocationBasis(BaseModel):
    """Identify the exact live Engine invocation that produced a Phase-5 report."""

    model_config = ConfigDict(extra="forbid", strict=True)

    run_id: str = Field(min_length=1)
    attempt_id: str = Field(min_length=1)
    attempt_basis: Phase5SelectedInput
    workflow_spec: Phase5SelectedInput
    input_state: Phase5SelectedInput
    node_alias: str = Field(min_length=1)
    component_id: str = Field(min_length=1)
    source_basis_id: str = Field(min_length=1)


class Phase5AuthorityBasis(BaseModel):
    """Bound the narrow technical purpose and limits of this assessment."""

    model_config = ConfigDict(extra="forbid", strict=True)

    purpose: Literal["phase5.publication_preflight"] = "phase5.publication_preflight"
    authoritative_for: Literal["phase5_gate_assessment_for_bound_target_at_evaluation_time"] = (
        "phase5_gate_assessment_for_bound_target_at_evaluation_time"
    )
    may_not_use_for: list[
        Literal[
            "institutional_approval",
            "legal_validity",
            "source_truth",
            "future_currentness",
            "publication_without_consumer_recheck",
        ]
    ] = Field(
        default_factory=lambda: [
            "institutional_approval",
            "legal_validity",
            "source_truth",
            "future_currentness",
            "publication_without_consumer_recheck",
        ]
    )


class Phase5ValidationBasis(BaseModel):
    """Record the current rules, selected evidence, time, attempt, and authority limits."""

    model_config = ConfigDict(extra="forbid", strict=True)

    basis_version: Literal["phase5.validation_basis.v1"] = "phase5.validation_basis.v1"
    assessment: Phase5Currentness
    reason_code: str | None = None
    limitation_codes: list[str] = Field(default_factory=list)
    rule_version: str = Field(min_length=1)
    taxonomy_version: str = Field(min_length=1)
    evaluated_at: str = Field(min_length=1)
    evaluation_time_role: Literal["runtime_evaluation"] = "runtime_evaluation"
    authority: Phase5AuthorityBasis = Field(default_factory=Phase5AuthorityBasis)
    target: Phase5SelectedInput | None = None
    candidate_target_payload_sha256: str | None = Field(
        default=None, pattern=r"^sha256:[0-9a-f]{64}$"
    )
    inline_target_payload_sha256: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    selected_inputs: list[Phase5SelectedInput] = Field(default_factory=list)
    source_state_sha256: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    invocation: Phase5InvocationBasis | None = None

    @field_validator("evaluated_at")
    @classmethod
    def _require_aware_evaluation_time(cls, value: str) -> str:
        """Require an evaluation time with an explicit UTC offset."""
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError("evaluated_at must include a timezone")
        return value

    @model_validator(mode="after")
    def _require_complete_recomputed_basis(self) -> Phase5ValidationBasis:
        """Only complete, persisted, attempt-bound inputs may be called recomputed."""
        if self.assessment == "recomputed":
            if (
                self.reason_code is not None
                or self.target is None
                or self.invocation is None
                or self.source_state_sha256 is None
            ):
                raise ValueError("recomputed Phase-5 basis is incomplete")
        elif not self.reason_code:
            raise ValueError("not-established Phase-5 basis requires a reason_code")
        return self


class Phase5ReissueComparison(BaseModel):
    """Compare a fresh basis with an audit-only prior report without reusing its verdict."""

    model_config = ConfigDict(extra="forbid", strict=True)

    status: Phase5ReissueStatus = "not_requested"
    prior_report: Phase5ArtifactIdentity | None = None
    prior_rule_version: str | None = None
    prior_taxonomy_version: str | None = None


class Phase5GateComponent(BaseModel):
    """One Phase-5 gate component projected into the additive ValidationReport v3 surface."""

    name: str
    status: Phase5ComponentStatus
    required: bool = True
    evidence_refs: list[str] = Field(default_factory=list)
    blockers: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    summary: str | None = None
    model_config = ConfigDict(extra="forbid")


class Phase5GateWaiver(BaseModel):
    """Explicit waiver for a Phase-5 gate component."""

    component: str
    reason: str
    approver: str
    expires_at: str
    evidence_refs: list[str] = Field(default_factory=list)
    model_config = ConfigDict(extra="forbid")


class ValidationReport(BaseModel):
    """Bundle issue summaries, optional repair notes, and diffs for a failed validation pass."""

    contract_id: ClassVar[str] = "scientist.validation_report.v3"

    schema_version: str = "3.0"
    error_summary: str
    issues: list[ValidationIssue]
    fairness_audit: dict[str, Any] | None = None
    repair_attempt: str | None = None
    diff_before_after: str | None = None
    normalized_payload: dict[str, Any] | None = None
    verdict: Phase5ValidationVerdict = "pass"
    readiness: Phase5Readiness = "ready"
    artifact_ref: str | None = None
    artifact_kind: str | None = None
    phase5_components: list[Phase5GateComponent] = Field(default_factory=list)
    phase5_basis: Phase5ValidationBasis | None = None
    phase5_reissue: Phase5ReissueComparison | None = None
    gate_failures: list[str] = Field(default_factory=list)
    evidence_refs: list[str] = Field(default_factory=list)
    judge_verdict_ref: str | None = None
    advisor_consensus: dict[str, Any] | None = None
    waivers: list[Phase5GateWaiver] = Field(default_factory=list)
    generated_for: str | None = None
    generated_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    model_config = ConfigDict(extra="forbid")


def _json_dump(payload: object) -> list[str]:
    text = json.dumps(payload, ensure_ascii=True, indent=2, sort_keys=True)
    return text.splitlines()


def diff_payloads(before: object, after: object) -> str:
    """Render a unified diff so repair loops can compare pre- and post-validation payloads."""
    before_lines = _json_dump(before)
    after_lines = _json_dump(after)
    diff = difflib.unified_diff(
        before_lines,
        after_lines,
        fromfile="before",
        tofile="after",
        lineterm="",
    )
    return "\n".join(diff)


def issues_from_validation_error(error: ValidationError) -> list[ValidationIssue]:
    """Convert a Pydantic ``ValidationError`` into stable ``ValidationIssue`` records."""
    issues: list[ValidationIssue] = []
    for entry in error.errors():
        loc = list(entry.get("loc", ()))
        issues.append(
            ValidationIssue(
                loc=loc,
                message=entry.get("msg", ""),
                error_type=entry.get("type", ""),
                input_value=entry.get("input"),
                path=".".join(str(part) for part in loc),
                code=entry.get("type", ""),
                actual=entry.get("input"),
                severity="error",
            )
        )
    return issues


def summarize_issues(issues: Iterable[ValidationIssue]) -> str:
    """Collapse the first few validation issues into a short operator-facing summary."""
    issues_list = list(issues)
    if not issues_list:
        return "No validation issues."
    lines = [f"{len(issues_list)} validation issue(s)."]
    for issue in issues_list[:5]:
        loc = ".".join(str(part) for part in issue.loc) or "<root>"
        lines.append(f"{loc}: {issue.message}")
    return " ".join(lines)


def build_validation_report(
    error: ValidationError,
    *,
    before: object | None = None,
    after: object | None = None,
    repair_attempt: str | None = None,
) -> ValidationReport:
    """Build validation report."""
    issues = issues_from_validation_error(error)
    diff_text = None
    if before is not None or after is not None:
        diff_text = diff_payloads(before or {}, after or {})
    return ValidationReport(
        error_summary=summarize_issues(issues),
        issues=issues,
        verdict="fail" if issues else "pass",
        readiness="blocked" if issues else "ready",
        repair_attempt=repair_attempt,
        diff_before_after=diff_text,
    )


_OWNER_SCHEMA_NAME = "polisyos.scientist.validation_report"
_OWNER_SCHEMA_VERSION = "3.0"
_OWNER_SCHEMA_VERSION_V2 = "2.0"
_OWNER_WIRE_POLICY_V2 = ("ir.owner.validationreport.wire", "1")
_OWNER_WIRE_POLICY = ("ir.owner.validationreport.wire", "2")


def _owner_payload_version(payload: object) -> str:
    """Require an embedded source version; a DTO default is not historical evidence."""
    if not isinstance(payload, dict):
        raise TypeError("Owned ValidationReport payload must be a JSON object")
    version = payload.get("schema_version")
    if type(version) is not str or not version.strip():
        raise ValueError("Owned ValidationReport payload requires an explicit schema_version")
    return version


def _validate_owner_source(payload: object, admission: ResolvedSchemaAdmission) -> ValidationReport:
    """Validate bytes only under this owner exact registered source representation."""
    registration = admission.source_registration
    if registration.schema_name != _OWNER_SCHEMA_NAME:
        raise ValueError("Owned ValidationReport source has the wrong schema name")
    if registration.payload_version != _owner_payload_version(payload):
        raise ValueError("Owned ValidationReport payload version disagrees with its representation")
    return ValidationReport.model_validate(payload)


def _project_owner_source(
    source: ValidationReport,
    admission: ResolvedSchemaAdmission,
) -> ValidationReport:
    """Preserve the validated source value when no semantic projection is declared."""
    if not isinstance(source, ValidationReport):
        raise TypeError("Owned ValidationReport source was not validated by its owner")
    if admission.source_registration.payload_version != source.schema_version:
        raise ValueError("Owned ValidationReport projection would change the source version")
    return source


def _validate_owner_profile(
    profile: CanonInfo,
    registration: IRRepresentationRegistration,
) -> bool:
    """Accept only the canonical profile used by this family real writer."""
    expected = CanonInfo.from_spec(CanonSpec(forbid_floats=False))
    return registration.profile_ref is None and profile == expected


_validationreport_owner_v2 = ArtifactOwnerDeclaration(
    contract_id="scientist.validation_report.v2",
    dto_fqn="polisyos.ir.governance.validation.ValidationReport",
    abi_key="polisyos.scientist.validation_report",
    registry_key="polisyos.scientist.validation_report",
    kind="scientist.validation_report",
    media_type="application/json",
    purpose="scientist.validation_report.typed_consumer.audit_only",
    policy_revision="scientist.validation_report.v2.owner-admission.v1",
    accepted_wire_policies=(_OWNER_WIRE_POLICY_V2,),
    payload_version_of=_owner_payload_version,
    validate_source=_validate_owner_source,
    project_for_consumer=_project_owner_source,
    validate_profile=_validate_owner_profile,
)


_validationreport_owner = ArtifactOwnerDeclaration(
    contract_id="scientist.validation_report.v3",
    dto_fqn="polisyos.ir.governance.validation.ValidationReport",
    abi_key="polisyos.scientist.validation_report",
    registry_key="polisyos.scientist.validation_report",
    kind="scientist.validation_report",
    media_type="application/json",
    purpose="scientist.validation_report.typed_consumer",
    policy_revision="scientist.validation_report.v3.owner-admission.v1",
    accepted_wire_policies=(_OWNER_WIRE_POLICY_V2, _OWNER_WIRE_POLICY),
    payload_version_of=_owner_payload_version,
    validate_source=_validate_owner_source,
    project_for_consumer=_project_owner_source,
    validate_profile=_validate_owner_profile,
)


register_schema_version(
    _OWNER_SCHEMA_NAME,
    _OWNER_SCHEMA_VERSION_V2,
    compatibility=CompatibilityMode.NONE,
    notes=("Historical ValidationReport v2 is readable for audit only.",),
)
register_schema_version(
    _OWNER_SCHEMA_NAME,
    _OWNER_SCHEMA_VERSION,
    compatibility=CompatibilityMode.NONE,
    notes=("ValidationReport v3 carries the strict Phase-5 source basis.",),
)
register_ir_representation(
    registry_key=_validationreport_owner.registry_key,
    owner_ref=_validationreport_owner_v2.contract_id,
    dto_abi=_validationreport_owner.dto_fqn,
    wire_policy_ref=_OWNER_WIRE_POLICY_V2[0],
    wire_policy_revision=_OWNER_WIRE_POLICY_V2[1],
    schema_name=_OWNER_SCHEMA_NAME,
    schema_version=_OWNER_SCHEMA_VERSION_V2,
    payload_version=_OWNER_SCHEMA_VERSION_V2,
    profile_ref=None,
    readable=True,
    writable=False,
    current=True,
    default_write=False,
)
register_ir_representation(
    registry_key=_validationreport_owner.registry_key,
    owner_ref=_validationreport_owner.contract_id,
    dto_abi=_validationreport_owner.dto_fqn,
    wire_policy_ref=_OWNER_WIRE_POLICY[0],
    wire_policy_revision=_OWNER_WIRE_POLICY[1],
    schema_name=_OWNER_SCHEMA_NAME,
    schema_version=_OWNER_SCHEMA_VERSION,
    payload_version=_OWNER_SCHEMA_VERSION,
    profile_ref=None,
    readable=True,
    writable=True,
    current=True,
    default_write=True,
)


def persist_validation_report(
    store: ArtifactStore,
    report: ValidationReport,
    *,
    inputs: list[InputRef] | None = None,
    schema_name: str = "polisyos.scientist.validation_report",
    schema_version: str | None = None,
) -> ValidationReportRef:
    """Persist a source-validated ValidationReport under its exact owned representation."""
    selected_version = schema_version or report.schema_version
    if selected_version != report.schema_version:
        raise ValueError("ValidationReport payload and selected schema versions must match")
    selected = _put_owned_json_artifact(
        store,
        report.model_dump(mode="json"),
        owner=_validationreport_owner,
        schema_name=schema_name,
        schema_version=selected_version,
        inputs=inputs,
        canon_spec=CanonSpec(forbid_floats=False),
    )
    return ValidationReportRef.model_validate(selected)


def _validation_report_owner_for_selected_manifest(
    store: ArtifactStore, ref: ValidationReportRef
) -> ArtifactOwnerDeclaration[Any, Any]:
    """Choose the report owner from the exact selected manifest, before payload access."""
    if ref.manifest_profile_sha256 is None:
        raise CanonViolation("ir_owned_artifact_selected_profile_not_established")
    manifest = store.get_manifest(ref)
    schema = getattr(manifest, "artifact_schema", None)
    schema_name = getattr(schema, "name", None)
    schema_version = getattr(schema, "version", None)
    if (
        getattr(manifest, "kind", None) != _validationreport_owner.kind
        or getattr(manifest, "media_type", None) != _validationreport_owner.media_type
        or schema_name != _OWNER_SCHEMA_NAME
    ):
        raise CanonViolation("ir_owned_artifact_manifest_identity_mismatch")
    if schema_version == _OWNER_SCHEMA_VERSION:
        return _validationreport_owner
    if schema_version == _OWNER_SCHEMA_VERSION_V2:
        return _validationreport_owner_v2
    raise CanonViolation("ir_owned_artifact_representation_unregistered")


def load_validation_report(store: ArtifactStore, ref: ValidationReportRef) -> ValidationReport:
    """Read an exact selected report with its versioned owner; v2 remains audit-only."""
    owner = _validation_report_owner_for_selected_manifest(store, ref)
    return _get_owned_json_artifact(store, ref, owner=owner)
