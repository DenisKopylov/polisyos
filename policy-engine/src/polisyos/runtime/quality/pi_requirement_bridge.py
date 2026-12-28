"""Bind a PI frame's candidate domain to a persisted requirement report."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from polisyos.core import artifacts, canon
from polisyos.core.security import (
    get_current_access_scope_or_none,
    get_current_cell_id,
    get_current_tenant_id_or_none,
)
from polisyos.data_requirement import DataRequirementCompiler
from polisyos.runtime.quality.acquisition_planner import (
    AcquisitionRequirementBasisBinding,
    persist_and_verify_data_requirement_compilation_report,
    validate_persisted_data_requirement_compilation_report,
)
from polisyos.scientist.agent import LLMPIAgent, ProblemFrame

if TYPE_CHECKING:
    from polisyos.core.artifacts import ArtifactStore
    from polisyos.data_requirement import DataRequirementCompilationReport


_SOURCE_KIND = "scientist.pi_frame_requirement_source"
_SOURCE_SCHEMA = "polisyos.scientist.PIFrameRequirementSource"
_SOURCE_VERSION = "1.0"


class PIRequirementTransferError(ValueError):
    """Expose a typed refusal without promoting the PI candidate to authority."""

    def __init__(self, code: str) -> None:
        self.code = code
        self.failure = {
            "code": code,
            "layer": "nl_pipeline",
            "phase": "bind_pi_data_requirements",
            "retryable": False,
            "next_action": "Reopen the original PI candidate and its domain resolution.",
        }
        super().__init__(code)


class PIFrameRequirementSource(BaseModel):
    """Exact candidate inputs consumed by the PI requirement bridge."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["polisyos.pi_frame_requirement_source.v1"] = (
        "polisyos.pi_frame_requirement_source.v1"
    )
    frame_id: str = Field(min_length=1, strict=True)
    problem_statement: str = Field(min_length=1, strict=True)
    original_request: str = Field(min_length=1, strict=True)
    domain: str = Field(min_length=1, strict=True)
    tenant_id: str = Field(min_length=1, strict=True)
    cell_id: str | None
    created_at: AwareDatetime
    frame_status: Literal["candidate_unverified", "unparsed"]
    domain_resolution: dict[str, Any]
    source_provenance: Literal["consumer_asserted"] = "consumer_asserted"
    authoritative_for: tuple[()] = ()
    may_not_use_for: tuple[Literal["domain_semantic_support"], Literal["source_authority"]] = (
        "domain_semantic_support",
        "source_authority",
    )


class PIRequirementBinding(BaseModel):
    """Refs for a candidate source and its selected, independently reopened report."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["polisyos.pi_requirement_binding.v1"] = (
        "polisyos.pi_requirement_binding.v1"
    )
    source_ref: artifacts.ArtifactRef
    requirement_binding: AcquisitionRequirementBasisBinding
    tenant_context: artifacts.ArtifactTenantContextInfo
    domain_status: Literal["unknown", "candidate", "contested"]
    source_provenance: Literal["consumer_asserted"] = "consumer_asserted"
    authoritative_for: tuple[()] = ()
    may_not_use_for: tuple[Literal["domain_semantic_support"], Literal["source_authority"]] = (
        "domain_semantic_support",
        "source_authority",
    )


def _trusted_owner(
    tenant_context: artifacts.ArtifactTenantContextInfo,
) -> artifacts.ArtifactTenantContextInfo:
    if type(tenant_context) is not artifacts.ArtifactTenantContextInfo:
        raise PIRequirementTransferError("pi_requirement_owner_missing")
    tenant_id = tenant_context.tenant_id
    cell_id = tenant_context.cell_id
    access_scope = get_current_access_scope_or_none()
    if (
        not isinstance(tenant_id, str)
        or not tenant_id.strip()
        or tenant_id != tenant_id.strip()
        or (cell_id is not None and (not isinstance(cell_id, str) or not cell_id.strip()))
        or (cell_id is not None and cell_id != cell_id.strip())
        or get_current_tenant_id_or_none() != tenant_id
        or get_current_cell_id() != cell_id
        or (
            access_scope is not None
            and (access_scope.tenant_id != tenant_id or access_scope.cell_id != cell_id)
        )
    ):
        raise PIRequirementTransferError("pi_requirement_owner_mismatch")
    return artifacts.ArtifactTenantContextInfo(tenant_id=tenant_id, cell_id=cell_id)


def _scoped_store(
    store: ArtifactStore, *, tenant_context: artifacts.ArtifactTenantContextInfo
) -> ArtifactStore:
    try:
        guarded = artifacts.with_ambient_ownership_enforcement_if_supported(store)
        checker = getattr(guarded, "has_scoped_read_owner", None)
        admitted = callable(checker) and checker(
            tenant_id=tenant_context.tenant_id, cell_id=tenant_context.cell_id
        )
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError) as exc:
        raise PIRequirementTransferError("pi_requirement_store_scope_not_established") from exc
    if admitted is not True:
        raise PIRequirementTransferError("pi_requirement_store_scope_not_established")
    return guarded


def _frame_source(
    problem_frame: ProblemFrame,
    *,
    tenant_context: artifacts.ArtifactTenantContextInfo,
    expected_request: str,
    expected_domain_hint: str | None,
) -> PIFrameRequirementSource:
    try:
        resolution = LLMPIAgent.read_domain_resolution(problem_frame)
        if problem_frame.context["original_request"] != expected_request:
            raise PIRequirementTransferError("pi_original_request_mismatch")
        if resolution["user_hint"] != expected_domain_hint:
            raise PIRequirementTransferError("pi_domain_hint_mismatch")
        return PIFrameRequirementSource(
            frame_id=problem_frame.frame_id,
            problem_statement=problem_frame.problem_statement,
            original_request=problem_frame.context["original_request"],
            domain=problem_frame.domain,
            tenant_id=tenant_context.tenant_id,
            cell_id=tenant_context.cell_id,
            created_at=problem_frame.created_at,
            frame_status=problem_frame.context["frame_status"],
            domain_resolution=resolution,
        )
    except PIRequirementTransferError:
        raise
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise PIRequirementTransferError(
            str(getattr(exc, "code", "pi_frame_source_invalid"))
        ) from exc


def _compile_source(
    source: PIFrameRequirementSource, *, source_ref: artifacts.ArtifactRef
) -> DataRequirementCompilationReport:
    resolution = source.domain_resolution
    scenario: dict[str, Any] = {
        "scenario_id": source.frame_id,
        "text": source.original_request,
        "domain": "custom",
        "context": {"pi_source_sha256": str(source_ref.artifact_id)},
    }
    if resolution["status"] != "unknown":
        scenario["domain_identity"] = {"name": source.domain}
    return DataRequirementCompiler().compile_for_pi_scenario(
        scenario,
        pi_domain_resolution=resolution,
        pi_frame_status=source.frame_status,
    )


def _load_source(
    store: ArtifactStore,
    source_ref: artifacts.ArtifactRef,
    *,
    tenant_context: artifacts.ArtifactTenantContextInfo,
) -> PIFrameRequirementSource:
    if (
        source_ref.kind != _SOURCE_KIND
        or source_ref.media_type != "application/json"
        or source_ref.manifest_profile_sha256 is None
    ):
        raise PIRequirementTransferError("pi_frame_source_profile_mismatch")
    try:
        manifest = store.get_manifest(source_ref)
        schema = manifest.artifact_schema
        if (
            manifest.kind != _SOURCE_KIND
            or manifest.media_type != "application/json"
            or schema is None
            or schema.name != _SOURCE_SCHEMA
            or schema.version != _SOURCE_VERSION
            or manifest.tenant_context != tenant_context
        ):
            raise PIRequirementTransferError("pi_frame_source_manifest_mismatch")
        payload = artifacts.load_core_json_artifact(store, source_ref)
        return PIFrameRequirementSource.model_validate(payload)
    except PIRequirementTransferError:
        raise
    except (OSError, LookupError, RuntimeError, TypeError, ValueError) as exc:
        raise PIRequirementTransferError("pi_frame_source_unreadable") from exc


def verify_pi_requirement_binding(
    store: ArtifactStore,
    problem_frame: ProblemFrame,
    binding: PIRequirementBinding,
    *,
    tenant_context: artifacts.ArtifactTenantContextInfo,
    expected_request: str,
    expected_domain_hint: str | None,
) -> PIRequirementBinding:
    """Reopen both selected artifacts and replay their candidate source relation."""
    owner = _trusted_owner(tenant_context)
    store = _scoped_store(store, tenant_context=owner)
    try:
        binding = PIRequirementBinding.model_validate(
            binding.model_dump(mode="python", warnings=False)
        )
    except (AttributeError, TypeError, ValueError) as exc:
        raise PIRequirementTransferError("pi_requirement_binding_invalid") from exc
    if binding.tenant_context != owner:
        raise PIRequirementTransferError("pi_requirement_owner_mismatch")
    source = _frame_source(
        problem_frame,
        tenant_context=owner,
        expected_request=expected_request,
        expected_domain_hint=expected_domain_hint,
    )
    reopened = _load_source(store, binding.source_ref, tenant_context=owner)
    if source != reopened:
        raise PIRequirementTransferError("pi_frame_source_mismatch")
    if binding.domain_status != source.domain_resolution["status"]:
        raise PIRequirementTransferError("pi_domain_status_mismatch")
    try:
        expected = _compile_source(source, source_ref=binding.source_ref)
        issues = validate_persisted_data_requirement_compilation_report(
            store,
            binding.requirement_binding,
            expected_report=expected,
            require_selected_writer_profile=True,
            tenant_context=owner,
        )
        report_manifest = store.get_manifest(binding.requirement_binding.compiler_report_ref)
    except (OSError, LookupError, RuntimeError, TypeError, ValueError) as exc:
        raise PIRequirementTransferError("pi_requirement_report_unreadable") from exc
    if issues:
        raise PIRequirementTransferError("pi_requirement_report_mismatch")
    if report_manifest.tenant_context != owner:
        raise PIRequirementTransferError("pi_requirement_owner_mismatch")
    metadata = expected.metadata.get("scenario_domain_resolution")
    if (
        not isinstance(metadata, dict)
        or metadata.get("status") != binding.domain_status
        or metadata.get("pi_source_sha256") != str(binding.source_ref.artifact_id)
        or metadata.get("authoritative_for") != []
    ):
        raise PIRequirementTransferError("pi_requirement_domain_binding_mismatch")
    return binding


def persist_pi_requirement_binding(
    store: ArtifactStore,
    problem_frame: ProblemFrame,
    *,
    tenant_context: artifacts.ArtifactTenantContextInfo,
    expected_request: str,
    expected_domain_hint: str | None,
) -> PIRequirementBinding:
    """Persist and reopen a PI source and its candidate-only compiler report."""
    owner = _trusted_owner(tenant_context)
    store = _scoped_store(store, tenant_context=owner)
    source = _frame_source(
        problem_frame,
        tenant_context=owner,
        expected_request=expected_request,
        expected_domain_hint=expected_domain_hint,
    )
    spec = canon.CanonSpec(forbid_floats=False, exclude_none=False)
    options = artifacts.PutOptions(
        kind=_SOURCE_KIND,
        media_type="application/json",
        schema=artifacts.SchemaInfo(name=_SOURCE_SCHEMA, version=_SOURCE_VERSION),
        canon=artifacts.CanonInfo.from_spec(spec),
        tenant_context=owner,
    )
    try:
        source_ref = store.put_json(source, options, canon_spec=spec, return_selected_profile=True)
    except (OSError, LookupError, RuntimeError, TypeError, ValueError) as exc:
        raise PIRequirementTransferError("pi_frame_source_persist_failed") from exc
    try:
        report = _compile_source(source, source_ref=source_ref)
    except (LookupError, RuntimeError, TypeError, ValueError) as exc:
        raise PIRequirementTransferError("pi_requirement_compile_refused") from exc
    try:
        requirement_binding = persist_and_verify_data_requirement_compilation_report(
            store,
            report,
            expected_scenario_id=source.frame_id,
            tenant_context=owner,
        )
    except (OSError, LookupError, RuntimeError, TypeError, ValueError) as exc:
        raise PIRequirementTransferError("pi_requirement_report_persist_failed") from exc
    binding = PIRequirementBinding(
        source_ref=source_ref,
        requirement_binding=requirement_binding,
        tenant_context=owner,
        domain_status=source.domain_resolution["status"],
    )
    return verify_pi_requirement_binding(
        store,
        problem_frame,
        binding,
        tenant_context=owner,
        expected_request=expected_request,
        expected_domain_hint=expected_domain_hint,
    )
